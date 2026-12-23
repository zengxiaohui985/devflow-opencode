"""按前端入口增量维护本地 Markdown，并生成本需求的独立交付快照。"""
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
import unicodedata
from urllib.parse import quote


def require(ok, message):
    if not ok:
        raise ValueError(message)


def guard(path):
    for p in (*reversed(path.parents), path):
        try:
            info = p.lstat()
        except FileNotFoundError:
            continue
        require(not stat.S_ISLNK(info.st_mode) and not
                getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT,
                f"拒绝链接或联接：{p}")
        require(not (p / ".git").exists(), f"拒绝写入 Git 仓库：{p}")
    return path


def read(path):
    guard(path)
    if not path.exists():
        return None
    require(path.is_file(), f"不是普通文件：{path}")
    return path.read_bytes()


def digest(data):
    return hashlib.sha256(data).hexdigest() if data is not None else None


def segment(value):
    require(value not in ("", ".", ".."), "路径段不能为空、. 或 ..")
    label = quote(value, safe="-._~{}", encoding="utf-8")
    # 保留中文和常见路径参数，仅转义文件系统不支持或有歧义的字符。
    if re.fullmatch(r"[\w.{}~-]+", value):
        label = value
    if re.match(r"(?i)^(con|prn|aux|nul|com[1-9]|lpt[1-9])(?:\.|$)", label) or label.startswith("."):
        label = f"%{ord(label[0]):02X}" + label[1:]
    if label.endswith("."):
        label = label[:-1] + "%2E"
    return label


def identity(item, library):
    require(isinstance(item, dict), "接口项必须是对象")
    proxy, method, uri = (item[k] for k in ("proxy", "method", "path"))
    require(all(isinstance(x, str) for x in (proxy, method, uri)), "入口三元组必须为字符串")
    method = method.upper()
    require(re.fullmatch(r"[\w.-]+", proxy) and re.fullmatch(r"[A-Z]+", method),
            "代理名或 HTTP 方法不合法")
    require(re.fullmatch(r"/[^?#\\\s|`\x00-\x1f]*", uri), "仅允许不含查询串的相对路径")
    parts = [segment(x) for x in uri.strip("/").split("/")] if uri != "/" else []
    require("//" not in uri, "不能使用网络地址")
    if uri.endswith("/"):
        parts.append("%00")
    target = library.joinpath(segment(proxy), *parts[:-1], f"{method}-{parts[-1]}.md")
    return (proxy, method, uri), target


def heading(key):
    return f"代理工程：`{key[0]}`\n\n接口：`{key[1]} {key[2]}`"


def parse(raw, key):
    title, _, rest = raw.decode("utf-8").replace("\r\n", "\n").partition("\n")
    prefix = "\n" + heading(key) + "\n\n"
    require(title.startswith("# ") and rest.startswith(prefix), f"文件归属或入口不符：{key}")
    return title[2:], rest[len(prefix):].strip()


def validate(body, key, change):
    require(body and "\x00" not in body and not re.search(r"^#{1,3} ", body, re.M),
            f"正文为空或存在额外的上级标题：{key}")
    if change == "删除":
        require(body.startswith("已删除") and "\n" not in body, "删除只保留一行停用说明")
        return
    require(body.startswith("#### 基础信息\n"), "正文必须从基础信息开始")
    headings = re.findall(r"^#### (.+)$", body, re.M)
    require(headings == ["基础信息", "请求参数", "响应参数", "报文示例", "备注说明"],
            f"接口章节不完整或顺序错误：{key}")
    require(all(x.strip() for x in re.split(r"^#### .+$", body, flags=re.M)[1:]),
            f"存在空小节：{key}")
    for field, expected in [("接口路径（URI）", key[2]), ("请求方式（Method）", key[1])]:
        values = re.findall(r"^\|\s*" + field + r"\s*\|\s*([^|]+)\|\s*$", body, re.M)
        require([v.strip().strip("`") for v in values] == [expected], f"{field} 与入口不一致：{key}")
    fences = re.split(r"^```([^\n]*)$", body, flags=re.M)
    require((len(fences) - 1) % 4 == 0, "示例代码块未闭合")
    for i in range(1, len(fences), 4):
        require(not fences[i + 2].strip(), "示例结束标记格式错误")
        if fences[i].strip().lower() == "json":
            json.loads(fences[i + 1])


def line(value, field):
    require(isinstance(value, str) and value.strip() and not any(c in value for c in "\r\n|<>"),
            f"{field} 必须是非空单行文本")
    return value.strip()


def maintain(item, key, previous):
    change = item["change"]
    require(change in ("新增", "修改", "废弃", "删除"), "无效变更类型")
    require(item["sha256"] == digest(previous), f"单篇已变化，请重新检查：{key}")
    if previous is None:
        require("edits" not in item, "首次创建或补建需完整正文")
        name, body = item["name"], item["body"]
    else:
        name, body = parse(previous, key)
        name = item.get("name", name)
        if change == "删除":
            require("edits" not in item, "删除时只传停用说明")
            body = item["body"]
        else:
            require("body" not in item, "已有接口仅接受局部 edits")
            edits = item.get("edits", [])
            require(isinstance(edits, list), "edits 必须是数组")
            for edit in edits:
                old, new = edit["old"], edit["new"]
                require(isinstance(old, str) and old and isinstance(new, str) and body.count(old) == 1,
                        f"编辑片段不存在或不唯一：{key}")
                body = body.replace(old, new, 1)
    name = line(name, "名称")
    require(isinstance(body, str), "正文须为 Markdown 文本")
    body = body.replace("\r\n", "\n").strip()
    validate(body, key, change)
    if previous is not None and (name, body) == parse(previous, key):
        return previous, name, body
    data = f"# {name}\n\n{heading(key)}\n\n{body}\n".encode()
    return data, name, body

def render(entries):
    history = ["| 版本号 | 日期 | 作者 | 扼要说明 |", "| :--- | :--- | :--- | :--- |"]
    toc, content = [], []
    proxy = None
    group = 0
    for key, name, body, item in sorted(entries, key=lambda x: x[0]):
        if proxy != key[0]:
            group += 1
            number = 0
            proxy = key[0]
            content.append(f"## {group}. {proxy}")
        number += 1
        title = f"{group}.{number} 接口名称：{name}（{item['change']}）"
        anchor = f"api-{group}-{number}"
        toc.append(f"- [{proxy} · {title}](#{anchor})")
        content.append(f'<a id="{anchor}"></a>\n\n### {title}')
        if item["change"] == "删除":
            content.append(f"`{key[1]} {key[2]}`")
        content.append(body)
        fields = [line(item.get(k, "—"), k) for k in ("version", "date", "author")]
        summary = line(item["summary"], "变更摘要")
        history.append("| " + " | ".join(fields + [f"{proxy} `{key[1]} {key[2]}`：{summary}"]) + " |")
    return ("\n\n".join(["# 接口文档", "## 变更历史", "\n".join(history),
                         "## 目录", "\n".join(toc), *content]) + "\n").encode()


def write(path, before, after):
    require(read(path) == before, f"文件已变化：{path}")
    if before == after:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    guard(path)
    f = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
    tmp = Path(f.name)
    try:
        with f:
            f.write(after)
        require(read(path) == before, f"写入前文件已变化：{path}")
        if before is None:
            os.link(tmp, path)
        else:
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def publish(changes):
    written = []
    try:
        for path, before, after in changes:
            write(path, before, after)
            if after != before:
                written.append((path, before, after))
            require(read(path) == after, f"回读失败：{path}")
    except BaseException:
        for path, before, after in reversed(written):
            if read(path) == after:
                if before is None:
                    path.unlink()
                else:
                    write(path, after, before)
        raise


def run(operation, library, task, request):
    configured = Path(os.environ.get("DEVFLOW_API_DOCS", ""))
    require(configured.is_absolute() and configured.resolve() == library and
            not library.is_relative_to(task.parent) and not task.parent.is_relative_to(library),
            "接口库须与 DEVFLOW_API_DOCS 一致且独立于需求工作区")
    require((guard(task / "task.json").is_file() or guard(task / "task.yaml").is_file())
            and not task.name.startswith(".pending-"),
            "需要已定名的任务目录")
    require(operation in ("inspect", "merge"), "未知动作")
    items = request["interfaces"]
    require(isinstance(items, list) and items, "没有入口时不要执行合并")
    target = task / "04-delivery" / "接口文档.md"
    before = read(target)
    paths, entries, changes, results = set(), [], [], []
    for item in items:
        key, file = identity(item, library)
        normalized = unicodedata.normalize("NFC", str(file)).casefold()
        require(normalized not in paths, f"重复入口或文件名冲突：{key}")
        paths.add(normalized)
        raw = read(file)
        if raw is not None:
            parse(raw, key)
        result = {"proxy": key[0], "method": key[1], "path": key[2],
                  "file": str(file), "sha256": digest(raw)}
        results.append(result)
        if operation == "merge":
            data, name, body = maintain(item, key, raw)
            changes.append((file, raw, data))
            entries.append((key, name, body, item))
            outcome = ("创建" if item["change"] == "新增" else "补建") if raw is None else (
                "沿用" if raw == data else "更新")
            result.update(action=outcome, sha256=digest(data))
    if operation == "merge":
        require(request["output_sha256"] == digest(before), "合并件已变化，需重新核实归属和版本")
        if before is not None and guard(task / "task.json").is_file():
            delivery = json.loads((task / "task.json").read_bytes()).get("delivery_state") or {}
            history = delivery.get("last_api_output_sha256") or (delivery.get("api_merge") or {}).get("output_sha256")
            require(history == digest(before), "合并件与任务历史摘要不符或归属不明，禁止覆盖")
        output = render(entries)
        publish([*changes, (target, before, output)])
        before = output
    return {"interfaces": results, "count": len(results), "output": str(target),
            "output_sha256": digest(before)}


if __name__ == "__main__":
    try:
        action, root = sys.argv[1:]
        payload = json.loads(sys.stdin.buffer.read().decode("utf-8-sig"))
        print(json.dumps(run(action, Path(root), Path.cwd(), payload), ensure_ascii=False))
    except (OSError, ValueError, KeyError, TypeError) as exc:
        sys.exit(f"接口文档未完成：{exc}")
