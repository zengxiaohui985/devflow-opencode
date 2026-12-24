"""DevFlow Insights：只读分析本地 OpenCode 主会话和子会话，生成离线报告。"""
import argparse
from collections import Counter, defaultdict
from contextlib import closing
from datetime import datetime
from html import escape
import os
from pathlib import Path
import re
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


# 命令、错误在 SQLite 函数内归类，查询结果不返回其原文，不读取工具输出或对话正文。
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
           CASE WHEN json_extract(data,'$.tool') IN ('read','write','edit')
                THEN coalesce(json_extract(data,'$.state.input.filePath'),
                              json_extract(data,'$.state.input.file_path')) END file,
           CASE WHEN json_extract(data,'$.state.status')='error'
                THEN error_group(json_extract(data,'$.tool'), json_extract(data,'$.state.error')) END problem,
           CASE WHEN json_extract(data,'$.tool')='bash'
                THEN coalesce(json_extract(data,'$.state.metadata.exit'),
                              json_extract(data,'$.state.metadata.exitCode')) END exit_code,
           CASE WHEN json_extract(data,'$.tool')='bash'
                THEN state_cmd(json_extract(data,'$.state.input.command')) END state_op,
           CASE WHEN json_extract(data,'$.tool')='bash'
                THEN git_cmd_group(json_extract(data,'$.state.input.command')) END git_op,
           CASE WHEN json_extract(data,'$.tool') IN ('grep','glob')
                THEN search_scope(json_extract(data,'$.state.input.path'), ?) END search_area,
           CASE WHEN json_extract(data,'$.tool')='devflow_state_record'
                 AND json_extract(data,'$.state.status')='completed'
                 AND json_extract(data,'$.state.input.payload.agent')='devflow-delivery'
                THEN api_docs_outcome(json_extract(data,'$.state.input.payload.result.api_docs_status')) END api_outcome,
           json_extract(data,'$.state.input.offset') off, json_extract(data,'$.state.input.limit') lim
      FROM part WHERE session_id=? AND json_extract(data,'$.type')='tool'
"""

STATE_CMD_RE = re.compile(
    r"""devflow_workspace\.py["']?\s+(?:(state)\s+(init|inspect|dispatch|record|user-event|repair-log)|(root|now|finalize|snapshot|fetch|report|api-docs|git-branch))\b"""
)
GIT_SUBCMD_RE = re.compile(r"(?:^|[;&|]\s*)git(?:\.exe)?\s+(?:-C\s+\S+\s+)?([a-z-]+)\b", re.I)
API_OUTCOME_WHITELIST = {"completed", "not_applicable", "blocked", "failed", "stopped", "not_requested"}
STATE_WRITE_OPS = {"state:init", "state:dispatch", "state:record", "state:user-event", "state:repair-log"}
STATE_TOOLS = {op.replace("state:", "devflow_state_").replace("-", "_"): op
               for op in STATE_WRITE_OPS | {"state:inspect"}}
STATE_EXIT_LABELS = {
    1: "状态退出码 1（内部异常）",
    2: "状态退出码 2（校验/前提）",
    3: "状态退出码 3（版本冲突）",
    4: "状态退出码 4（锁冲突）",
    5: "状态退出码 5（状态/日志冲突）",
    6: "状态退出码 6（旧版格式）",
}


def state_cmd(command):
    # 仅返回固定枚举标签，不回传任何命令行、路径或 JSON 负载。
    if not command:
        return None
    m = STATE_CMD_RE.search(str(command))
    if not m:
        return None
    if m.group(1) == "state":
        return f"state:{m.group(2)}"
    return f"workspace:{m.group(3)}"


def git_cmd_group(command):
    # 仅返回固定 Git 命令分类，不回传命令原文、参数或分支名。
    if not command:
        return None
    m = GIT_SUBCMD_RE.search(str(command))
    if not m:
        return None
    sub = m.group(1).lower()
    if sub in ("status", "diff", "log", "rev-parse", "rev-list", "branch", "ls-remote", "ls-files",
               "merge-base", "remote", "show-ref", "config", "check-ref-format"):
        return "只读查询"
    if sub in ("fetch", "pull"):
        return "拉取/远程同步"
    if sub in ("switch", "checkout"):
        return "切换/建分支"
    if sub in ("add", "commit"):
        return "暂存/提交"
    if sub == "push":
        return "推送"
    return "其他 Git 命令"


def _norm_path(raw):
    text = str(raw or "").strip().replace("\\", "/")
    while "//" in text:
        text = text.replace("//", "/")
    return text.rstrip("/")


def search_scope(path, session_dir):
    # 仅返回固定范围枚举，绝不回传路径、工程名或关键词。
    if not path or not str(path).strip():
        return "默认目录（未指定）"
    norm = _norm_path(path)
    low = norm.lower()
    if any(seg in low for seg in ("/01-requirement", "/02-design", "/03-review", "/04-delivery", "/.pending-")):
        return "任务工作区"
    is_abs = norm.startswith("/") or bool(re.match(r"^[a-zA-Z]:(?:/|$)", norm))
    if not is_abs:
        parts = [p for p in norm.split("/") if p and p != "."]
        return "其他工程目录" if ".." in parts else "当前启动仓"
    if session_dir:
        base = _norm_path(session_dir).lower()
        if low == base or low.startswith(base + "/"):
            return "当前启动仓"
        return "其他工程目录"
    return "外部/未知绝对路径"


def api_docs_outcome(status):
    return status if isinstance(status, str) and status in API_OUTCOME_WHITELIST else None


def error_group(tool, error):
    # 固定标签，原始错误可能包含整条命令、凭据或文件内容，不能进入报告。
    if tool in STATE_TOOLS and isinstance(error, str):
        match = re.match(r"^\s*(?:Error:\s*)?DevFlow exit=([1-6]):", error)
        if match:
            return STATE_EXIT_LABELS[int(match[1])]
    text = str(error or "").lower()
    for label, clues in (
        ("授权被拒提示", ("rejected permission", "rejects permission", "permission rejected",
                         "permission request was denied", "拒绝授权")),
        ("权限受限提示", ("permission denied", "access is denied", "operation not permitted",
                         "eacces", "拒绝访问", "权限不足")),
        ("超时提示", ("timeout", "timed out", "超时")),
        ("取消或中断", ("cancelled", "canceled", "aborted", "取消", "中断")),
        ("命令不可用", ("command not found", "not recognized", "不是内部或外部命令", "无法将")),
        ("路径或文件不存在", ("enoent", "no such file", "cannot find the path", "file not found",
                              "找不到指定", "路径不存在")),
        ("语法或引号提示", ("syntax error", "unexpected token", "parsererror", "unexpected eof",
                           "语法错误", "缺少终止符")),
        ("编辑匹配失败", ("oldstring not found", "multiple matches", "no match found")),
    ):
        if any(clue in text for clue in clues):
            return label
    return "原因不明"


def file_group(path):
    if not path:
        return "路径缺失"
    name = str(path).replace("\\", "/").rsplit("/", 1)[-1].lower()
    if name in ("task.yaml", "task.json", "flow-log.md"):
        return name
    if name.endswith((".md", ".docx", ".pdf", ".rst", ".txt", ".html")):
        return "其他文档 / HTML"
    if name.endswith((".yaml", ".yml", ".xml", ".properties", ".json", ".toml", ".ini")):
        return "配置 / XML"
    if name.endswith((".java", ".kt", ".py", ".go", ".rs", ".js", ".ts", ".vue", ".tsx", ".jsx",
                      ".cs", ".cpp", ".c", ".php", ".sh", ".ps1", ".sql", ".css")):
        return "代码 / 脚本"
    return "其他文件"


def count_tool(stat, row):
    stat["calls"] += 1
    stat["errors"] += row["status"] == "error"
    stat["nonzero"] += (row["status"] == "completed" and
                        isinstance(row["exit_code"], int) and row["exit_code"] != 0)
    if interval := span(row):
        ms = interval[1] - interval[0]
        stat["ms"] += ms
        stat["longest"] = max(stat["longest"], ms)
        stat["timed"] += 1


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
    db.create_function("error_group", 2, error_group)
    db.create_function("state_cmd", 1, state_cmd)
    db.create_function("git_cmd_group", 1, git_cmd_group)
    db.create_function("search_scope", 2, search_scope)
    db.create_function("api_docs_outcome", 1, api_docs_outcome)
    tree = family(db, root)
    session_cols = {row["name"] for row in db.execute("PRAGMA table_info(session)")}
    root_dir = None
    if "directory" in session_cols:
        row = db.execute("SELECT directory FROM session WHERE id=?", (root,)).fetchone()
        if row and row["directory"]:
            root_dir = row["directory"]
    agents, tools = defaultdict(Counter), defaultdict(Counter)
    per_role, files = defaultdict(Counter), defaultdict(Counter)
    git_ops, search_scopes, api_outcomes = defaultdict(Counter), defaultdict(Counter), Counter()
    session_messages, session_tool_times = defaultdict(list), defaultdict(list)
    issues, slow = Counter(), []
    yaml_writes, yaml_messages, yaml_only = defaultdict(list), defaultdict(list), defaultdict(list)
    state_tools, state_messages, state_only = defaultdict(list), defaultdict(list), defaultdict(list)
    models, own = defaultdict(set), defaultdict(list)
    dispatches, active, questions = [], [], []
    warnings = Counter()
    for sid, session in tree.items():
        messages = {m["id"]: m for m in db.execute(MESSAGES, (sid,))}
        waits, reads = defaultdict(list), set()
        operations = defaultdict(Counter)
        fallback = session["agent"] or "未知角色"
        for t in db.execute(TOOLS, (root_dir, sid)):
            mid, name = t["message_id"], t["tool"] or "未知工具"
            role = (messages[mid]["agent"] if mid in messages else None) or fallback
            count_tool(tools[name], t)
            count_tool(per_role[role, name], t)
            agents[role]["tools"] += 1
            if name == "devflow_git_prepare_branch":
                count_tool(git_ops[role, "安全建分支工具"], t)
            elif name == "devflow_review_git_snapshot":
                count_tool(git_ops[role, "评审只读快照"], t)
            elif t["git_op"]:
                count_tool(git_ops[role, t["git_op"]], t)
            if name in ("grep", "glob") and t["search_area"]:
                count_tool(search_scopes[role, name, t["search_area"]], t)
            if t["api_outcome"]:
                api_outcomes[t["api_outcome"]] += 1
            session_tool_times[sid].append(t["start"])
            group = "—"
            if name in ("read", "edit", "write"):
                group = file_group(t["file"])
                file_stat = files[role, group]
                file_stat[name] += 1
                count_tool(file_stat, t)
            writing_yaml = group == "task.yaml" and name in ("edit", "write")
            if writing_yaml:
                agents[role]["yaml_ok"] += t["status"] == "completed"
            sop = STATE_TOOLS.get(name, t["state_op"])
            if name == "devflow_root" or sop == "workspace:root":
                agents[role]["root_calls"] += 1
                sop = "workspace:root"
            is_state_cli = bool(sop and sop.startswith("state:"))
            if is_state_cli:
                agents[role]["state_calls"] += 1
                if sop == "state:inspect":
                    agents[role]["state_inspect"] += 1
                elif sop in STATE_WRITE_OPS:
                    agents[role]["state_writes"] += 1
                    if t["status"] == "completed" and (t["exit_code"] in (0, None)):
                        agents[role]["state_ok"] += 1
            if writing_yaml:
                operations[mid]["yaml"] += 1
            elif is_state_cli:
                operations[mid]["state"] += 1
            else:
                operations[mid]["other"] += 1
            issue = t["problem"]
            if t["status"] == "completed" and isinstance(t["exit_code"], int) and t["exit_code"]:
                if is_state_cli and t["exit_code"] in STATE_EXIT_LABELS:
                    issue = STATE_EXIT_LABELS[t["exit_code"]]
                else:
                    issue = f'非零退出码 {t["exit_code"]}'
            if issue:
                issues[role, name, sop or group, issue] += 1
            interval = span(t)
            if interval:
                ms = interval[1] - interval[0]
                if writing_yaml:
                    yaml_writes[role].append(interval)
                if is_state_cli:
                    state_tools[role].append(interval)
                if name not in ("task", "question"):
                    slow.append((ms, interval[0], role, name, sop or group, issue or t["status"] or "未知"))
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
            session_messages[sid].append(m)
            role = m["agent"] or fallback
            stat = agents[role]
            models[role].add(m["model"] or "未知模型")
            stat["messages"] += 1
            stat["errors"] += m["failed"]
            has_yaml = operations[mid]["yaml"] > 0
            only_yaml = has_yaml and not operations[mid]["other"] and not operations[mid]["state"]
            has_state = operations[mid]["state"] > 0
            only_state = has_state and not operations[mid]["other"] and not operations[mid]["yaml"]
            stat["yaml_messages"] += has_yaml
            stat["yaml_only"] += only_yaml
            stat["state_messages"] += has_state
            stat["state_only"] += only_state
            interval = span(m)
            if interval:
                active.append(interval)
                segments = list(remaining(interval, waits[mid]))
                own[role].extend(segments)
                if has_yaml:
                    yaml_messages[role].extend(segments)
                if only_yaml:
                    yaml_only[role].extend(segments)
                if has_state:
                    state_messages[role].extend(segments)
                if only_state:
                    state_only[role].extend(segments)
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
        for key, spans in (("yaml_tool_ms", yaml_writes), ("yaml_message_ms", yaml_messages),
                           ("yaml_only_ms", yaml_only), ("state_tool_ms", state_tools),
                           ("state_message_ms", state_messages), ("state_only_ms", state_only)):
            if spans[role]:
                stat[key] = duration(spans[role])
    calls, seen = [], set()
    sorted_dispatches = sorted(dispatches, key=lambda item: item[0]["start"] or 0)
    by_child = defaultdict(list)
    for idx, (t, role, linked) in enumerate(sorted_dispatches):
        if linked and span(t):
            by_child[t["child"]].append((idx, span(t)))
    round_metrics = defaultdict(Counter)
    unattributed = Counter()
    for child_sid, windows in by_child.items():
        for m in session_messages.get(child_sid, []):
            ts, te = m["start"], m["end"]
            if not (isinstance(ts, int) and isinstance(te, int) and 0 < ts <= te):
                unattributed["messages"] += 1
                for k in ("input", "cached", "output"):
                    if isinstance(m[k], int) and m[k] >= 0:
                        unattributed[k] += m[k]
                continue
            matched = [idx for idx, (a, b) in windows if a <= ts and te <= b]
            if len(matched) == 1:
                rm = round_metrics[matched[0]]
                for k in ("input", "cached", "output"):
                    if isinstance(m[k], int) and m[k] >= 0:
                        rm[k] += m[k]
                        rm[k + "_samples"] += 1
            else:
                unattributed["messages"] += 1
                for k in ("input", "cached", "output"):
                    if isinstance(m[k], int) and m[k] >= 0:
                        unattributed[k] += m[k]
        for ts in session_tool_times.get(child_sid, []):
            if not isinstance(ts, int) or ts <= 0:
                unattributed["tools"] += 1
                continue
            matched = [idx for idx, (a, b) in windows if a <= ts <= b]
            if len(matched) == 1:
                round_metrics[matched[0]]["tools"] += 1
            else:
                unattributed["tools"] += 1
    for idx, (t, role, linked) in enumerate(sorted_dispatches):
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
        rm = round_metrics[idx]
        calls.append((t["start"], role, t["target"] or "未知角色", action, t["status"],
                      interval[1] - interval[0] if interval else None,
                      rm["tools"] if linked and interval else None,
                      rm["input"] if rm["input_samples"] else None,
                      rm["cached"] if rm["cached_samples"] else None,
                      rm["output"] if rm["output_samples"] else None))
    return dict(agents=agents, tools=tools, models=models, calls=calls, warnings=warnings,
                per_role=per_role, files=files, issues=issues, slow=sorted(slow, reverse=True)[:15],
                git_ops=git_ops, search_scopes=search_scopes, api_outcomes=api_outcomes,
                unattributed=unattributed,
                children=len(tree)-1, active=duration(active), questions=duration(questions))


def stamp(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M:%S") if ms else "—"


def elapsed(ms):
    if ms is None:
        return "—"
    if ms < 1000:
        return f"{ms}毫秒"
    minutes, seconds = divmod(ms, 60000)
    return (f"{minutes}分 " if minutes else "") + f"{seconds / 1000:.2f}秒"


def ratio(n, d):
    return f"{n / d:.1%}" if d else "—"


def table(headers, rows):
    def line(tag, cells):
        return "<tr>" + "".join(f"<{tag}>{escape(str(v))}</{tag}>" for v in cells) + "</tr>"
    return ('<div class="scroll"><table><thead>' + line("th", headers.split()) +
            "</thead><tbody>" + "".join(line("td", row) for row in rows) + "</tbody></table></div>")


def diagnostics(result, roles):
    state_rows = []
    for role, s in roles:
        counts = result["files"].get((role, "task.yaml"))
        if counts:
            state_rows.append((role, counts["read"], counts["edit"] + counts["write"],
                               s["yaml_ok"], elapsed(s.get("yaml_tool_ms")), s["yaml_messages"],
                               elapsed(s.get("yaml_message_ms")), s["yaml_only"],
                               elapsed(s.get("yaml_only_ms"))))
    state = table("角色 读 写入尝试 成功 写工具占用 相关消息 相关时长 仅写消息 仅写相关时长",
                  state_rows) if state_rows else "<p>未观察到直接操作 task.yaml 的记录。</p>"
    cli_rows = []
    for role, s in roles:
        if s["state_calls"] or s["root_calls"]:
            cli_rows.append((role, s["root_calls"], s["state_calls"], s["state_inspect"], s["state_writes"],
                             s["state_ok"], elapsed(s.get("state_tool_ms")), s["state_messages"],
                             elapsed(s.get("state_message_ms")), s["state_only"],
                             elapsed(s.get("state_only_ms"))))
    cli_state = table("角色 root查询 状态调用 inspect查询 写转移尝试 写成功 工具占用 相关消息 相关时长 仅状态消息 仅状态时长",
                      cli_rows) if cli_rows else "<p>未观察到 state 状态脚本调用记录。</p>"
    files = table("角色 文件类别 read edit write 失败 累计占用", (
        (role, group, s["read"], s["edit"], s["write"], s["errors"], elapsed(s.get("ms")))
        for (role, group), s in sorted(result["files"].items())))
    cross = table("角色 工具 次数 工具报错 完成但非零 已计时 累计占用 最长一次", (
        (role, name, s["calls"], s["errors"], s["nonzero"], s["timed"],
         elapsed(s.get("ms")), elapsed(s.get("longest")))
        for (role, name), s in sorted(result["per_role"].items(),
                                     key=lambda row: (row[0][0], -row[1]["calls"], row[0][1]))))
    errors = table("角色 工具 文件类别 错误线索 次数", (
        (*key, n) for key, n in result["issues"].most_common()
    )) if result["issues"] else "<p>未观察到工具报错或已完成命令的非零退出码。</p>"
    slow = table("开始时间 角色 工具 文件类别 状态或线索 占用", (
        (stamp(start), role, name, group, status, elapsed(ms))
        for ms, start, role, name, group, status in result["slow"]))
    search_tbl = table("角色 工具 搜索范围 次数 失败 累计占用 最长一次", (
        (role, name, area, s["calls"], s["errors"], elapsed(s.get("ms")), elapsed(s.get("longest")))
        for (role, name, area), s in sorted(result.get("search_scopes", {}).items(),
                                            key=lambda row: (-row[1]["calls"], row[0]))
    )) if result.get("search_scopes") else "<p>未观察到 grep / glob 搜索记录。</p>"
    git_tbl = table("角色 Git分类 次数 失败 完成但非零 累计占用 最长一次", (
        (role, cat, s["calls"], s["errors"], s["nonzero"], elapsed(s.get("ms")), elapsed(s.get("longest")))
        for (role, cat), s in sorted(result.get("git_ops", {}).items(),
                                     key=lambda row: (-row[1]["ms"], -row[1]["calls"], row[0]))
    )) if result.get("git_ops") else "<p>未观察到 Git 命令或安全建分支工具调用记录。</p>"
    api_rows = [(k, n) for k, n in result.get("api_outcomes", Counter()).most_common()]
    api_tools_ms = sum(result["tools"].get(t, {}).get("ms", 0) for t in ("devflow_api_inspect", "devflow_api_merge"))
    api_tools_calls = sum(result["tools"].get(t, {}).get("calls", 0) for t in ("devflow_api_inspect", "devflow_api_merge"))
    api_summary = (table("接口文档结果 次数", api_rows) if api_rows else "<p>未观察到交付接口文档结果记录。</p>") + (
        f"<p>API 工具（devflow_api_inspect / devflow_api_merge）累计调用 {api_tools_calls} 次，占用 {elapsed(api_tools_ms)}。"
        "说明：api_docs 与 collect 在同一次交付子任务中执行，当前数据库不单独拆分两者耗时。</p>"
    )
    return f"""
<h2>task.yaml · 时间花在写入，还是发起写入的消息？</h2>{state}
<p>写入尝试含 edit、write，成功只看工具完成状态。写工具占用按角色合并重叠区间，可能含授权等待，不等于磁盘耗时。
相关消息指调用过这些写工具的 AI 消息；仅写消息是其中没有其他工具的子集。相关时长沿用角色自身口径，包含生成、网络和工具等待，不代表可节省的时间。三列时长不能相加。</p>
<h2>状态脚本调用 · 确定性状态机指标</h2>{cli_state}
<p>task.json 由状态脚本维护。root 只读定位工作区，单列且不计入状态调用和时长；inspect 为状态查询。写转移含 init/dispatch/record/user-event/repair-log，按工具完成状态和可用退出码统计。</p>
<h2>搜索范围分布（脱敏估算）</h2>{search_tbl}
<p>按 grep / glob 的目录参数在内存归类，不输出路径、工程名或关键词。缺少会话目录字段时绝对路径归为“外部/未知绝对路径”。</p>
<h2>Git 操作分类</h2>{git_tbl}
<p>按固定枚举归类 bash 中的 git 命令与 devflow_git_prepare_branch，不输出命令原文或分支名。工具总耗时可能含网络或权限等待。</p>
<h2>交付接口文档归因</h2>{api_summary}
<h2>文件操作分布</h2>{files}
<p>按文件名或扩展名归类，包含失败尝试。task.json、旧 task.yaml 和 flow-log.md 仅按同名识别。只统计直接 read / edit / write，不猜测命令、补丁或外部脚本内部的读写。</p>
<h2>异常与退出码</h2>{errors}
<p>状态工具报错优先识别退出码 1–6，其他按固定关键词归类，每次失败只归一类。Bash 已完成但非零单列，例如搜索无结果也可能返回非零。未记录的原因不推断。</p>
<h2>最慢的 15 次工具调用</h2>{slow}
<p>按单次占用排序，排除 task、question。没有独立授权时间时，不能从时长推断是否在等授权。</p>
<details><summary>各角色的工具调用明细</summary>{cross}</details>"""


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
    dispatch = table("开始时间 派发角色 目标角色 子会话 状态 时长 工具数 本轮输入 本轮缓存读 本轮输出", (
        (stamp(start), role, target, reuse, status, elapsed(ms),
         tcount if tcount is not None else "—",
         f"{rin:,}" if rin is not None else "—",
         f"{rcache:,}" if rcache is not None else "—",
         f"{rout:,}" if rout is not None else "—")
        for start, role, target, reuse, status, ms, tcount, rin, rcache, rout in calls
    )) if calls else "<p>无 task 派发记录。</p>"
    unattr = result.get("unattributed", Counter())
    if unattr.get("messages") or unattr.get("tools"):
        dispatch += (f'<p>未归因到单轮派发的子会话记录：AI 消息 {unattr["messages"]} 条，工具 {unattr["tools"]} 次'
                     '（因派发区间重叠或缺少有效时间戳，未重复计入各轮）。</p>')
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
summary{{cursor:pointer;color:#126963;font-weight:600;margin:18px 0 10px}}
</style><small>DEVFLOW / INSIGHTS</small><h1>会话性能分析</h1>
<p>本机时间 · {datetime.now():%Y-%m-%d %H:%M:%S} 生成 · 单个主会话及全部后代</p>
<section>{summary}</section><ul>{warnings}</ul>
<h2>角色耗时</h2>{times}
<p>消息覆盖时长取已完成时间段的并集，含工具和提问等待，不含消息间空档。自身时长从每条 AI 消息扣除 task 和 question 区间后按角色去重，仍含其他工具、网络等，并非纯推理耗时。角色并行时不能相加。缺失时间不计入。AI 消息数不等于服务端请求数。</p>
{diagnostics(result, roles)}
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
