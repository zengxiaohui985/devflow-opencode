#!/usr/bin/env python3
"""根据结构化 JSON 生成单仓库代码报告或独立 SQL 汇总报告。"""

from __future__ import annotations

import argparse
import html
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any


SEVERITIES = (
    "Blocker",
    "Major",
    "Minor",
    "Needs manual confirmation",
)
CONCLUSIONS = (
    "评审不通过",
    "暂停，等待开发者确认",
    "评审通过，但存在建议修改项",
    "评审通过",
)
REQUIRED_FIELDS = (
    "requirement_id",
    "repository_name",
    "development_branch",
    "review_time",
    "issues",
    "review_conclusion",
)
ISSUE_FIELDS = (
    "severity",
    "file",
    "line",
    "title",
    "description",
    "evidence",
    "basis",
    "impact",
    "suggestion",
)
PLACEHOLDER_PATTERN = re.compile(r"\{\{([A-Z0-9_]+)\}\}")
UNSAFE_FILENAME_PATTERN = re.compile(r"[\\/:*?\"<>|\x00-\x1f]+")


def escaped(value: Any) -> str:
    return html.escape(str(value), quote=True)


def check_fields(item, fields, prefix=""):
    if not isinstance(item, dict):
        raise ValueError(f"{prefix or '报告数据'}必须是对象")
    for key in fields:
        value = item.get(key)
        label = prefix + key
        if key == "issues":
            if not isinstance(value, list):
                raise ValueError("issues 必须是数组")
            continue
        if key in ("requirement_id", "line") and type(value) is int and value > 0:
            continue
        if not isinstance(value, str) or not value.strip() or "\x00" in value:
            raise ValueError(f"{label} 必须是非空文本")
        if key == "line":
            match = re.fullmatch(r"([1-9][0-9]*)(?:-([1-9][0-9]*))?", value)
            if not match or (match[2] and int(match[2]) < int(match[1])):
                raise ValueError(f"{label} 需要正整数行号或升序行号范围")


def validate_header(data, fields):
    check_fields(data, fields)
    try:
        stamp = datetime.strptime(data["review_time"], "%Y-%m-%d %H:%M:%S")
        if stamp.strftime("%Y-%m-%d %H:%M:%S") != data["review_time"]:
            raise ValueError
    except ValueError:
        raise ValueError("review_time 必须是有效的 YYYY-MM-DD HH:MM:SS 时间") from None
    if data["review_conclusion"] not in CONCLUSIONS:
        raise ValueError("review_conclusion 不是允许的评审结论")


def validate(data):
    validate_header(data, REQUIRED_FIELDS)
    groups = {level: [] for level in SEVERITIES}
    for index, issue in enumerate(data["issues"]):
        prefix = f"issues[{index}]."
        check_fields(issue, ISSUE_FIELDS, prefix)
        if issue["severity"] not in groups:
            raise ValueError(prefix + "severity 不是允许的问题级别")
        locations = issue.get("related_locations", [])
        if not isinstance(locations, list):
            raise ValueError(prefix + "related_locations 必须是数组")
        for i, location in enumerate(locations):
            check_fields(location, ("file", "line"), f"{prefix}related_locations[{i}].")
        groups[issue["severity"]].append(issue)

    expected = expected_conclusion(data["issues"])
    if data["review_conclusion"] != expected:
        raise ValueError(f"review_conclusion 与问题级别不一致，预期为“{expected}”")
    return groups


def expected_conclusion(issues: list[dict[str, Any]]) -> str:
    levels = {issue["severity"] for issue in issues}
    if "Blocker" in levels or "Major" in levels:
        return "评审不通过"
    if "Needs manual confirmation" in levels:
        return "暂停，等待开发者确认"
    if "Minor" in levels:
        return "评审通过，但存在建议修改项"
    return "评审通过"


def render_summary(groups: dict[str, list[dict[str, Any]]]) -> str:
    labels = {
        "Blocker": "阻断级",
        "Major": "严重",
        "Minor": "一般",
        "Needs manual confirmation": "需人工确认",
    }
    cards = []
    for severity in SEVERITIES:
        cards.append(
            f'<div class="summary-card {severity_class(severity)}">'
            f'<span class="summary-label">{escaped(labels[severity])}</span>'
            f'<strong>{len(groups[severity])}</strong></div>'
        )
    total = sum(len(items) for items in groups.values())
    cards.append(
        '<div class="summary-card total"><span class="summary-label">总计</span>'
        f"<strong>{total}</strong></div>"
    )
    return "".join(cards)


def severity_class(severity: str) -> str:
    return {
        "Blocker": "blocker",
        "Major": "major",
        "Minor": "minor",
        "Needs manual confirmation": "manual",
    }[severity]


def render_issue(issue: dict[str, Any]) -> str:
    locations = dict.fromkeys(
        (loc["file"], str(loc["line"])) for loc in [issue, *issue.get("related_locations", [])]
    )
    positions = "<br>".join(f"{escaped(file)}:{escaped(line)}" for file, line in locations)
    return f"""
<article class="issue-card {severity_class(issue['severity'])}">
  <div class="issue-header">
    <span class="badge {severity_class(issue['severity'])}">{escaped(issue['severity'])}</span>
    <strong>{escaped(issue['title'])}</strong>
  </div>
  <div class="location">{positions}</div>
  <dl>
    <dt>问题说明</dt><dd>{escaped(issue['description'])}</dd>
    <dt>代码证据</dt><dd><pre>{escaped(issue['evidence'])}</pre></dd>
    <dt>规范或设计依据</dt><dd>{escaped(issue['basis'])}</dd>
    <dt>可能造成的影响</dt><dd>{escaped(issue['impact'])}</dd>
    <dt>修改建议</dt><dd>{escaped(issue['suggestion'])}</dd>
  </dl>
</article>
"""


def render_details(groups: dict[str, list[dict[str, Any]]]) -> str:
    if not any(groups.values()):
        return '<p class="empty">未发现需要报告的问题。</p>'

    labels = {
        "Blocker": "阻断级问题",
        "Major": "严重问题",
        "Minor": "一般问题",
        "Needs manual confirmation": "需人工确认",
    }
    sections = []
    for severity in SEVERITIES:
        items = groups[severity]
        content = "".join(render_issue(item) for item in items)
        if not content:
            content = '<p class="empty">无。</p>'
        sections.append(
            f'<section class="issue-group"><h3>{labels[severity]}</h3>{content}</section>'
        )
    return "".join(sections)


def conclusion_class(conclusion: str) -> str:
    return {
        "评审不通过": "fail",
        "暂停，等待开发者确认": "pause",
        "评审通过，但存在建议修改项": "advice",
        "评审通过": "pass",
    }[conclusion]


def render(data, groups, template):
    replacements = {
        "REQUIREMENT_ID": escaped(data["requirement_id"]),
        "REPOSITORY_NAME": escaped(data["repository_name"]),
        "DEVELOPMENT_BRANCH": escaped(data["development_branch"]),
        "REVIEW_TIME": escaped(data["review_time"]),
        "ISSUE_SUMMARY": render_summary(groups),
        "ISSUE_DETAILS": render_details(groups),
        "REVIEW_CONCLUSION": escaped(data["review_conclusion"]),
        "CONCLUSION_CLASS": conclusion_class(data["review_conclusion"]),
        "REPORT_META": report_metadata(data),
    }
    return fill_template(template, replacements, {"REPOSITORY_NAME": 3, "REVIEW_TIME": 2})


def report_metadata(data):
    context = data.get("_devflow")
    if not context:
        return ""
    meta = dict(context, review_conclusion=data["review_conclusion"],
                counts={s: sum(i["severity"] == s for i in data["issues"]) for s in SEVERITIES})
    if data.get("report_type", "code") == "code" and data.get("api_contract_impact") is not None:
        impact = data["api_contract_impact"]
        if impact not in ("changed", "unchanged", "unknown"):
            raise ValueError(f"api_contract_impact 必须为 changed/unchanged/unknown：{impact}")
        meta["api_contract_impact"] = impact
        reason = data.get("api_contract_reason")
        meta["api_contract_reason"] = str(reason).strip()[:300] if isinstance(reason, str) else ""
    raw = json.dumps(meta, ensure_ascii=False, sort_keys=True).replace("<", "\\u003c")
    return '<script type="application/json" id="devflow-report-meta">' + raw + '</script>'


def fill_template(template, replacements, counts):
    # 只扫描原始模板一次。证据中的 {{REVIEW_CONCLUSION}} 等文本不参与替换。
    keys = PLACEHOLDER_PATTERN.findall(template)
    missing = replacements.keys() - set(keys)
    unknown = set(keys) - replacements.keys()
    if missing or unknown:
        raise ValueError(f"模板字段错误，缺少 {sorted(missing)}，未知 {sorted(unknown)}")
    for key in replacements:
        expected = counts.get(key, 1)
        if keys.count(key) != expected:
            raise ValueError(f"模板字段 {key} 出现次数异常")
    return PLACEHOLDER_PATTERN.sub(lambda m: replacements[m[1]], template)


def safe_component(value: Any) -> str:
    component = UNSAFE_FILENAME_PATTERN.sub("_", str(value).strip())
    component = component.replace("..", "_").strip(" .")
    if not component:
        raise ValueError("文件名组成部分不能为空")
    return component


def report_filename(data):
    stamp = datetime.strptime(data["review_time"], "%Y-%m-%d %H:%M:%S")
    if data.get("report_type") == "sql":
        return f"SQL评审报告_#{safe_component(data['requirement_id'])}_{stamp:%Y%m%d-%H%M%S}.html"
    return (
        f"{safe_component(data['repository_name'])}_"
        f"{safe_component(data['development_branch'])}_"
        f"#{safe_component(data['requirement_id'])}_{stamp:%Y%m%d-%H%M%S}.html"
    )


def verify_output(path, data, expected):
    raw = path.read_bytes()
    if raw != expected:
        raise ValueError(f"写入内容与渲染结果不一致：{path}")
    content = raw.decode("utf-8")
    for label in ("基本信息", "问题汇总", "问题明细", "评审结论"):
        if content.count(f"<h2>{label}</h2>") != 1:
            raise ValueError(f"报告章节异常：{label}")
    total = len(data["issues"])
    if content.count('<article class="issue-card ') != total:
        raise ValueError("报告问题总数与明细不一致")
    cards = re.findall(r'<div class="summary-card (\w+)"><span class="summary-label">[^<]+</span>'
                       r'<strong>(\d+)</strong></div>', content)
    expected_cards = []
    for level in SEVERITIES:
        count = content.count(f'<article class="issue-card {severity_class(level)}">')
        if count != sum(issue["severity"] == level for issue in data["issues"]):
            raise ValueError(f"{level} 统计与明细不一致")
        expected_cards.append((severity_class(level), str(count)))
    if cards != expected_cards + [("total", str(total))]:
        raise ValueError("问题汇总与明细不一致")
    conclusion = data["review_conclusion"]
    if f'<div class="conclusion {conclusion_class(conclusion)}">{escaped(conclusion)}</div>' not in content:
        raise ValueError("报告结论与输入不一致")
    if not content.strip().endswith("</html>"):
        raise ValueError("HTML 模板不完整")


def validate_sql(data):
    validate_header(data, ("requirement_id", "review_time", "issues", "review_conclusion"))
    if "repository_name" in data or "development_branch" in data:
        raise ValueError("SQL 报告不能混入代码仓库字段")
    files = data.get("sql_files")
    if not isinstance(files, list) or not files:
        raise ValueError("sql_files 需要至少一个已评审文件")
    issues = {}
    for n, issue in enumerate(data["issues"]):
        check_fields(issue, ("id", "severity", "basis", "title", "description", "impact", "suggestion"),
                     f"issues[{n}].")
        if issue["severity"] not in SEVERITIES or issue["id"] in issues:
            raise ValueError(f"issues[{n}] 级别无效或 id 重复")
        issues[issue["id"]] = issue

    names, referenced = set(), set()
    for n, file in enumerate(files):
        prefix = f"sql_files[{n}]"
        check_fields(file, ("file", "dialect"), prefix + ".")
        name = file["file"].casefold()
        if not name.endswith(".sql") or "/" in name or "\\" in name or name in names:
            raise ValueError(f"{prefix}.file 必须是唯一的 SQL 文件名")
        names.add(name)
        statements = file.get("statements")
        if not isinstance(statements, list) or not statements:
            raise ValueError(f"{prefix}.statements 不能为空")
        previous = 0
        for index, stmt in enumerate(statements):
            key = f"{prefix}.statements[{index}]"
            check_fields(stmt, ("line", "title", "sql"), key + ".")
            start, *end = map(int, str(stmt["line"]).split("-"))
            last = end[0] if end else start
            if start < previous or last - start + 1 != len(stmt["sql"].splitlines()):
                raise ValueError(f"{key}.line 与 SQL 原文行数或顺序不符")
            previous = last
            refs = stmt.get("issue_ids")
            if not isinstance(refs, list) or not all(isinstance(i, str) and i in issues for i in refs):
                raise ValueError(f"{key}.issue_ids 缺失或引用了未知问题")
            if len(refs) != len(set(refs)):
                raise ValueError(f"{key}.issue_ids 重复")
            referenced.update(refs)
    if referenced != issues.keys():
        raise ValueError("存在未定位到 SQL 语句的问题")
    expected = expected_conclusion(data["issues"])
    if data["review_conclusion"] != expected:
        raise ValueError(f"review_conclusion 与 SQL 问题级别不一致，预期为“{expected}”")
    return issues


def sql_counts(issues):
    pending = sum(i["severity"] == SEVERITIES[-1] for i in issues)
    return f"{len(issues) - pending} 个已确认问题，{pending} 项待确认"


def sql_statement(stmt, number, issues):
    items = sorted((issues[i] for i in stmt["issue_ids"]), key=lambda i: SEVERITIES.index(i["severity"]))
    level = items[0]["severity"] if items else None
    badge = "待确认" if level == SEVERITIES[-1] else level or "通过"
    head = f"""
<details open>
  <summary><span class="badge {severity_class(level) if level else 'pass'}">{badge}</span>
    语句 {number} · {escaped(stmt['title'])}</summary>
  <div class="location">第 {escaped(stmt['line'])} 行</div>
  <pre><code>{escaped(stmt['sql'])}</code></pre>"""
    if not items:
        return head + '<p class="quiet">本条适用检查项已通过，无需改动。</p></details>'
    rows = []
    for issue in items:
        pending = issue["severity"] == SEVERITIES[-1]
        rows.append(f"""
<tr class="{severity_class(issue['severity'])}">
  <td data-label="检查项"><b>{escaped(issue['title'])}</b><br>{escaped(issue['basis'])}</td>
  <td data-label="结果">{'无法确认' if pending else '命中'}</td>
  <td data-label="级别">{'—' if pending else issue['severity']}</td>
  <td data-label="建议或所需依据">{escaped(issue['suggestion'])}</td>
</tr>""")
    facts = "".join(
        f'<p class="facts"><b>{escaped(i["title"])}：</b>{escaped(i["description"])}'
        f'<br><b>业务影响：</b>{escaped(i["impact"])}</p>' for i in items)
    return head + """
<table>
  <colgroup><col style="width:29%"><col style="width:16%"><col style="width:15%"><col></colgroup>
  <thead><tr><th>检查项</th><th>结果</th><th>级别</th><th>建议或所需依据</th></tr></thead>
  <tbody>""" + "".join(rows) + "</tbody></table>" + facts + "</details>"


def render_sql(data, issues, template):
    menu, sections, pending = [], [], []
    locations = {key: [] for key in issues}
    for n, file in enumerate(data["sql_files"], 1):
        name = escaped(file["file"])
        statements = file["statements"]
        sections.append(f'<h3 id="f{n}">{name} · {escaped(file["dialect"])}</h3>')
        ids = set()
        for number, stmt in enumerate(statements, 1):
            for key in stmt["issue_ids"]:
                ids.add(key)
                locations[key].append(f'<a href="#f{n}">{name}:{escaped(stmt["line"])}</a>')
            sections.append(sql_statement(stmt, number, issues))
        counts = sql_counts([issues[i] for i in ids])
        menu.append(f'<a href="#f{n}">{name}<span>{len(statements)} 条语句 · {counts}</span></a>')
    for key, issue in issues.items():
        if issue["severity"] == SEVERITIES[-1]:
            pending.append(f'<li><b>{escaped(issue["title"])}：</b>{escaped(issue["suggestion"])}'
                           f'<br>{"、".join(locations[key])}</li>')
    cards = []
    labels = ("阻断 / Blocker", "严重 / Major", "建议 / Minor", "待确认（单列）")
    for level, label in zip(SEVERITIES, labels):
        count = sum(i["severity"] == level for i in issues.values())
        cards.append(f'<div class="summary-card {severity_class(level)}">'
                     f'<span class="summary-label">{label}</span><strong>{count}</strong></div>')
    total = sum(len(file["statements"]) for file in data["sql_files"])
    return fill_template(template, {
        "REQUIREMENT_ID": escaped(data["requirement_id"]),
        "REVIEW_TIME": escaped(data["review_time"]),
        "OVERVIEW": f"{len(menu)} 个文件，{total} 条语句 · 同一问题跨语句仅计一次",
        "ISSUE_SUMMARY": "".join(cards),
        "FILES": "".join(menu),
        "STATEMENTS": "".join(sections),
        "PENDING": ("<section><h2>待确认项</h2><ul>" + "".join(pending) + "</ul></section>") if pending else "",
        "CONCLUSION_CLASS": conclusion_class(data["review_conclusion"]),
        "REPORT_META": report_metadata(data),
        "REVIEW_CONCLUSION": escaped(data["review_conclusion"]),
        "COUNTS": sql_counts(data["issues"]),
    }, {"REQUIREMENT_ID": 2})


def verify_sql(path, data, issues, expected):
    raw = path.read_bytes()
    if raw != expected:
        raise ValueError("SQL 报告回读内容不一致")
    content = raw.decode("utf-8")
    labels = ["文件概览", "逐条审查"]
    if any(i["severity"] == SEVERITIES[-1] for i in data["issues"]):
        labels.append("待确认项")
    if re.findall(r"<h2>(.*?)</h2>", content) != labels + ["评审结论"] or not content.strip().endswith("</html>"):
        raise ValueError("SQL 报告章节错误")
    statements = [s for file in data["sql_files"] for s in file["statements"]]
    if (content.count('<h3 id="f') != len(data["sql_files"])
            or content.count("<details open>") != len(statements)
            or re.findall(r"<pre><code>(.*?)</code></pre>", content, re.S) != [escaped(s["sql"]) for s in statements]):
        raise ValueError("SQL 文件或语句不完整")
    for level in SEVERITIES:
        cls = severity_class(level)
        match = re.search(f'<div class="summary-card {cls}"><span[^>]*>[^<]*</span><strong>([0-9]+)</strong>', content)
        rows = sum(issues[i]["severity"] == level for s in statements for i in s["issue_ids"])
        if (not match or int(match[1]) != sum(i["severity"] == level for i in data["issues"])
                or content.count(f'<tr class="{cls}">') != rows):
            raise ValueError(f"SQL 报告 {level} 统计错误")
    conclusion = data["review_conclusion"]
    if f'<div class="conclusion {conclusion_class(conclusion)}">{escaped(conclusion)}</div>' not in content:
        raise ValueError("SQL 报告结论不一致")


def generate(data, directory):
    if not isinstance(data, dict):
        raise ValueError("报告数据必须是对象")
    assets = Path(__file__).resolve().parents[1] / "assets"
    kind = data.get("report_type", "code")
    if kind == "sql":
        findings = validate_sql(data)
        template = (assets / "sql-review-report-template.html").read_text(encoding="utf-8")
        rendered = render_sql(data, findings, template)
    elif kind == "code" and "sql_files" not in data:
        groups = validate(data)
        template = (assets / "review-report-template.html").read_text(encoding="utf-8")
        rendered = render(data, groups, template)
    else:
        raise ValueError("report_type 与报告数据不匹配")
    output = rendered.encode("utf-8")
    target = directory / report_filename(data)
    directory.mkdir(parents=True, exist_ok=True)
    # 同目录临时文件先回读校验。建立硬链接时原子拒绝重名，保证不覆盖旧报告。
    temp = NamedTemporaryFile(dir=directory, prefix=".review-", mode="wb", delete=False)
    temp_path = Path(temp.name)
    try:
        with temp:
            temp.write(output)
        if kind == "sql":
            verify_sql(temp_path, data, findings, output)
        else:
            verify_output(temp_path, data, output)
        try:
            target.hardlink_to(temp_path)
        except FileExistsError:
            raise FileExistsError(f"报告已存在，禁止覆盖：{target}") from None
    finally:
        temp_path.unlink(missing_ok=True)
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--input", required=True, help="UTF-8 JSON 文件路径，- 表示标准输入")
    parser.add_argument("--output-dir", required=True, help="报告保存目录")
    args = parser.parse_args()
    try:
        if not args.output_dir.strip():
            raise ValueError("--output-dir 不能为空")
        raw = sys.stdin.buffer.read() if args.input == "-" else Path(args.input).read_bytes()
        data = json.loads(raw.decode("utf-8"))
        target = generate(data, Path(args.output_dir).expanduser().resolve())
        print(target)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"render_review_report.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
