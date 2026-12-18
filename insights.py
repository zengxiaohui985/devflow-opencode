"""DevFlow Insights：只读分析本地 OpenCode 主会话和子会话，生成离线报告。"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from html import escape
import os
from pathlib import Path
import sqlite3
import sys


def database_path(explicit):
    path = explicit or os.getenv("OPENCODE_DB")
    if path:
        return Path(path).expanduser().resolve()
    data = Path(os.getenv("XDG_DATA_HOME") or Path.home() / ".local/share")
    return (data / "opencode/opencode.db").resolve()


def connect(path):
    if not path.is_file():
        raise ValueError("找不到数据库，请运行 opencode db path，然后用 --db 指定其绝对路径。")
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=3)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA query_only=ON")
    return db


def check_schema(db):
    for table, required in {
        "session": {"id", "parent_id", "time_created", "time_updated", "agent", "title"},
        "message": {"id", "session_id", "data"},
        "part": {"message_id", "session_id", "data"},
    }.items():
        columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})")}
        if not required <= columns:
            raise ValueError(f"不是兼容的 OpenCode 数据库：{table} 缺少 {sorted(required - columns)}")
    db.execute("SELECT json_extract('{}', '$.test')")


def sessions(db, limit, devflow, search):
    return db.execute("""
        SELECT id, time_updated, agent,
               (SELECT count(*) FROM session c WHERE c.parent_id=s.id) AS children
          FROM session s WHERE parent_id IS NULL AND (?=0 OR agent='devflow-orchestrator')
           AND (?='' OR instr(lower(title),lower(?))>0)
         ORDER BY time_updated DESC LIMIT ?
    """, (devflow, search, search, limit)).fetchall()


def family(db, root):
    rows = db.execute("""
        WITH RECURSIVE tree(id) AS (
            SELECT id FROM session WHERE id=? AND parent_id IS NULL
            UNION SELECT s.id FROM session s JOIN tree t ON s.parent_id=t.id
        )
        SELECT s.id, s.agent, s.parent_id FROM session s JOIN tree t ON t.id=s.id
        ORDER BY s.time_created, s.id
    """, (root,)).fetchall()
    if not rows:
        raise ValueError("没有匹配的主会话，请用 --list 查看完整 ID。")
    return {row["id"]: row for row in rows}


# 仅提取计量和关联字段；不取提示词、回答、工具正文、命令或文件内容。
MESSAGES = """
    SELECT id, json_extract(data,'$.agent') agent, json_extract(data,'$.modelID') model,
           json_extract(data,'$.time.created') start, json_extract(data,'$.time.completed') end,
           json_extract(data,'$.tokens.input') input, json_extract(data,'$.tokens.output') output,
           json_extract(data,'$.tokens.reasoning') reasoning,
           json_extract(data,'$.tokens.cache.read') cached,
           json_extract(data,'$.tokens.cache.write') written,
           json_type(data,'$.error') IS NOT NULL failed
      FROM message WHERE session_id=? AND json_extract(data,'$.role')='assistant'
"""
TOOLS = """
    SELECT message_id, json_extract(data,'$.tool') tool, json_extract(data,'$.state.status') status,
           json_extract(data,'$.state.time.start') start, json_extract(data,'$.state.time.end') end,
           json_extract(data,'$.state.metadata.sessionId') child,
           json_extract(data,'$.state.input.task_id') requested,
           json_extract(data,'$.state.input.subagent_type') target,
           CASE WHEN json_extract(data,'$.tool')='read'
                THEN json_extract(data,'$.state.input.filePath') END file,
           json_extract(data,'$.state.input.offset') off, json_extract(data,'$.state.input.limit') lim
      FROM part WHERE session_id=? AND json_extract(data,'$.type')='tool'
"""


def span(row):
    a, b = row["start"], row["end"]
    if isinstance(a, int) and isinstance(b, int) and 0 < a <= b:
        return a, b
    return None


def duration(intervals):
    """合并重叠时间段；并行任务不会重复计时。"""
    end = total = 0
    for a, b in sorted(intervals):
        total += max(0, b - max(end, a))
        end = max(end, b)
    return total


def remaining(interval, waits):
    start, end = interval
    for a, b in sorted(waits):
        if a >= end:
            break
        if start < a:
            yield start, a
        start = max(start, b)
    if start < end:
        yield start, end


def analyze(db, root):
    tree = family(db, root)
    agents, tools = defaultdict(Counter), defaultdict(Counter)
    models, own = defaultdict(set), defaultdict(list)
    dispatches, active, questions = [], [], []
    warnings = Counter()
    for sid, session in tree.items():
        messages = {m["id"]: m for m in db.execute(MESSAGES, (sid,))}
        waits, reads = defaultdict(list), set()
        fallback = session["agent"] or "未知角色"
        for t in db.execute(TOOLS, (sid,)):
            mid, name = t["message_id"], t["tool"] or "未知工具"
            role = (messages[mid]["agent"] if mid in messages else None) or fallback
            tool = tools[name]
            tool["calls"] += 1
            agents[role]["tools"] += 1
            tool["errors"] += t["status"] == "error"
            interval = span(t)
            if interval:
                ms = interval[1] - interval[0]
                tool["ms"] += ms
                tool["longest"] = max(tool["longest"], ms)
                tool["timed"] += 1
                if name in ("task", "question"):
                    waits[mid].append(interval)
                if name == "question":
                    questions.append(interval)
            else:
                warnings["工具记录缺少有效起止时间，未计时"] += 1
            if name == "read" and t["status"] == "completed" and t["file"]:
                key = (t["file"], t["off"], t["lim"])
                agents[role]["repeat"] += key in reads
                reads.add(key)
            if name == "task":
                child = t["child"]
                linked = child in tree and tree[child]["parent_id"] == sid
                if not linked:
                    warnings["派发与子会话无法对应，未推断复用"] += 1
                dispatches.append((t, role, linked))
        for mid, m in messages.items():
            role = m["agent"] or fallback
            stat = agents[role]
            models[role].add(m["model"] or "未知模型")
            stat["messages"] += 1
            stat["errors"] += m["failed"]
            interval = span(m)
            if interval:
                active.append(interval)
                own[role].extend(remaining(interval, waits[mid]))
            else:
                warnings["AI 消息缺少有效起止时间，未计时"] += 1
            for key in ("input", "output", "reasoning", "cached", "written"):
                if isinstance(m[key], int) and m[key] >= 0:
                    stat[key] += m[key]
                    stat[key + "_samples"] += 1
            if all(isinstance(m[k], int) and m[k] >= 0 for k in ("input", "cached", "written")):
                base = m["input"] + m["cached"] + m["written"]
                if base:
                    stat["base"] += base
                    stat["cache_tokens"] += m["cached"]
                    stat["samples"] += 1
                    stat["hits"] += m["cached"] > 0
    if not agents:
        raise ValueError("该会话尚无可分析的 AI 消息或工具记录。")
    for role, stat in agents.items():
        stat["own"] = duration(own[role])
    calls, seen = [], set()
    for t, role, linked in sorted(dispatches, key=lambda item: item[0]["start"] or 0):
        child = t["child"]
        action = "无法关联"
        if linked:
            if t["requested"] and t["requested"] != child:
                action = "请求与返回 ID 不同"
            elif child in seen:
                action = "复用"
            else:
                action = "首次观察"
            seen.add(child)
        interval = span(t)
        calls.append((t["start"], role, t["target"] or "未知角色", action, t["status"],
                      interval[1] - interval[0] if interval else None))
    return dict(agents=agents, tools=tools, models=models, calls=calls, warnings=warnings,
                children=len(tree)-1, active=duration(active), questions=duration(questions))


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S") if ms else "—"


def elapsed(ms):
    if ms is None:
        return "—"
    minutes, seconds = divmod(ms, 60000)
    return (f"{minutes}分 " if minutes else "") + f"{seconds / 1000:.2f}秒"


def ratio(n, d):
    return f"{n / d:.1%}" if d else "—"


def table(headers, rows):
    def line(tag, cells):
        return "<tr>" + "".join(f"<{tag}>{escape(str(v))}</{tag}>" for v in cells) + "</tr>"
    return ('<div class="scroll"><table><thead>' + line("th", headers.split()) +
            "</thead><tbody>" + "".join(line("td", row) for row in rows) + "</tbody></table></div>")


def render(result):
    roles = sorted(result["agents"].items(), key=lambda item: -item[1]["own"])
    tools = sorted(result["tools"].items(), key=lambda item: -item[1]["ms"])
    calls = result["calls"]
    cards = [
        ("消息覆盖时长", elapsed(result["active"])),
        ("子会话", result["children"]),
        ("派发 / 观察到复用", f'{len(calls)} / {sum(c[3] == "复用" for c in calls)}'),
        ("工具调用", sum(t["calls"] for _, t in tools)),
        ("提问工具占用", elapsed(result["questions"])),
    ]
    summary = "".join(f"<div>{k}<strong>{v}</strong></div>" for k, v in cards)
    warnings = "".join(f"<li>{escape(k)}：{v}</li>" for k, v in result["warnings"].items())
    times = table("角色 自身时长 AI消息 错误消息 工具调用 同范围重读 模型", (
        (role, elapsed(s["own"]), s["messages"], s["errors"], s["tools"], s["repeat"],
         "、".join(sorted(result["models"][role]))) for role, s in roles))
    keys = ("input", "output", "reasoning", "cached", "written")
    tokens = table("角色 输入 输出 推理 缓存读 缓存写 读取占比 有读取的消息", (
        (role, *(f"{s[k]:,}" if s[k+"_samples"] else "—" for k in keys),
         ratio(s["cache_tokens"], s["base"]), f'{s["hits"]} / {s["samples"]}')
        for role, s in roles))
    usage = table("工具 次数 失败 已计时 累计占用 最长一次", (
        (name, s["calls"], s["errors"], s["timed"], elapsed(s.get("ms")), elapsed(s.get("longest")))
        for name, s in tools))
    dispatch = table("开始时间 派发角色 目标角色 子会话 状态 时长", (
        (stamp(start), role, target, reuse, status, elapsed(ms))
        for start, role, target, reuse, status, ms in calls)) if calls else "<p>无 task 派发记录。</p>"
    return f"""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none';style-src 'unsafe-inline'">
<title>DevFlow Insights · 会话分析</title><style>
body{{margin:auto;max-width:1140px;padding:3vw 4vw 6vw;background:#f3f6fc;color:#182b45;
font:15px/1.65 system-ui,'Microsoft YaHei',sans-serif}}h1{{margin:0;font-size:28px}}
small{{color:#176a69;letter-spacing:2px;font-weight:700}}h2{{font-size:19px;margin:28px 0 10px}}
section{{display:grid;grid-template-columns:repeat(auto-fit,minmax(175px,1fr));gap:10px}}
section div,.scroll{{background:white;border:1px solid #dce5ef;border-radius:10px}}
section div{{padding:14px;color:#506480}}strong{{display:block;color:#126963;font-size:21px}}
.scroll{{overflow:auto}}table{{width:100%;border-collapse:collapse;white-space:nowrap}}
th,td{{text-align:right;padding:10px 15px;border-bottom:1px solid #edf1f6;font-variant-numeric:tabular-nums}}
th:first-child,td:first-child{{text-align:left}}th{{background:#1d3959;color:white;font-weight:500}}
tr:last-child td{{border:0}}p{{font-size:14px;color:#506480}}li{{color:#974515}}
</style><small>DEVFLOW / INSIGHTS</small><h1>会话性能分析</h1>
<p>本机时间 · {datetime.now():%Y-%m-%d %H:%M:%S} 生成 · 单个主会话及全部后代</p>
<section>{summary}</section><ul>{warnings}</ul>
<h2>角色耗时</h2>{times}
<p>消息覆盖时长取已完成时间段的并集，含工具和提问等待，不含消息间空档。自身时长从每条 AI 消息扣除 task 和 question 区间后按角色去重，仍含其他工具、网络等，并非纯推理耗时。角色并行时不能相加。缺失时间不计入。AI 消息数不等于服务端请求数。</p>
<h2>Token 与缓存</h2>{tokens}
<p>各列独立汇总已记录值，不直接相加。读取占比 = 缓存读 ÷（输入 + 缓存读 + 缓存写），按 OpenCode 分列口径估算；仅统计三项均有记录、分母为正的消息。最后一列为有缓存读取的消息数 / 有效样本数。零值不能证明服务端缓存未命中，— 表示无数据。</p>
<h2>子任务派发</h2>{dispatch}
<p>根据实际返回的子会话 ID 和父子关系核对复用。首次观察不代表新建；会话复用不等于模型缓存命中。提问工具占用不是全部人工等待时间。</p>
<h2>工具调用</h2>{usage}
<p>累计占用含并行时间，不能与角色耗时相加。重读指同一会话成功读取相同路径、起点和行数的额外次数，可能包含修改后的必要复查。</p></html>"""


def select_root(db, args):
    if args.session:
        return args.session
    rows = sessions(db, args.limit, args.devflow, args.search)
    if not rows:
        raise ValueError("没有匹配的主会话，请确认数据库、筛选条件或 Windows 登录用户。")
    print("序号  最近更新（本机时间）   子会话  角色 / 主会话 ID")
    for i, row in enumerate(rows, 1):
        print(f'{i:>4}  {stamp(row["time_updated"])}  {row["children"]:>5}   '
              f'{row["agent"] or "未知角色"} / {row["id"]}')
    if args.list or not sys.stdin.isatty():
        return None
    choice = input("选择序号生成报告，回车退出：").strip()
    if not choice:
        return None
    if not choice.isdecimal() or not 1 <= int(choice) <= len(rows):
        raise ValueError("序号超出范围。")
    return rows[int(choice) - 1]["id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="OpenCode 数据库路径，默认使用 OPENCODE_DB 或标准数据目录")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list", action="store_true", help="仅列出会话，不生成报告")
    mode.add_argument("--session", help="直接分析指定主会话 ID")
    parser.add_argument("--devflow", action="store_true", help="列表只显示 DevFlow 总指挥")
    parser.add_argument("--search", default="", help="按主会话标题关键词筛选，不打印标题")
    parser.add_argument("--limit", type=int, default=20, help="列表条数，默认 20")
    parser.add_argument("--output", type=Path, help="新 HTML 文件路径，默认写入用户目录下的 DevFlow-Insights")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit 必须为正数")
    if args.session and (args.devflow or args.search):
        parser.error("--session 不与列表筛选混用")
    if args.output and (args.list or args.output.suffix.lower() != ".html"):
        parser.error("--output 仅用于生成 .html 报告")
    with closing(connect(database_path(args.db))) as db:
        check_schema(db)
        root = select_root(db, args)
        if root is None:
            return
        # 选择后再开启一致性快照，避免交互等待时一直持有读事务。
        db.execute("BEGIN")
        result = analyze(db, root)
    page = render(result)
    output = args.output or Path.home() / "DevFlow-Insights" / f"session-{datetime.now():%Y%m%d-%H%M%S-%f}.html"
    output = output.expanduser().absolute()
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as report:
        report.write(page)
    print(f'消息覆盖 {elapsed(result["active"])}，子会话 {result["children"]} 个，派发 {len(result["calls"])} 次。')
    print(f"报告已保存：{output}")


if __name__ == "__main__":
    try:
        main()
    except FileExistsError as exc:
        sys.exit(f"目标已存在，未覆盖：{exc.filename}")
    except sqlite3.Error as exc:
        sys.exit(f"数据库读取失败：{exc}。请核对路径、读取权限及 SQLite JSON 支持。")
    except (ValueError, OSError, EOFError, OverflowError) as exc:
        sys.exit(f"分析未完成：{exc}")
