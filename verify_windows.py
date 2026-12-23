"""Windows 验收：只用临时安装和本地夹具，不调用更新器或写用户变量。"""
from contextlib import closing, redirect_stdout
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch
import venv

KIT = Path(__file__).resolve().parent
sys.path[:0] = [str(KIT), str(KIT / "tests")]
import install
import insights


class VerificationError(Exception):
    """只包含可分享的固定诊断；宿主错误和本机路径不进入报告。"""


def require(ok, message):
    if not ok:
        raise VerificationError(message)


def offline(*names):
    suite = unittest.defaultTestLoader.loadTestsFromNames(names)
    results = unittest.TestResult()
    with redirect_stdout(io.StringIO()):
        suite.run(results)
    errors = results.errors + results.failures
    if errors:
        for test, detail in errors:
            print(f"本机诊断（分享前请脱敏）：{test.id()}\n{detail[-900:]}")
        raise VerificationError("失败：" + "、".join(test.id() for test, _ in errors))
    require(results.testsRun == len(names) and not results.skipped, "用例缺失或跳过")
    return f"{results.testsRun} 项"


def isolated_env(base):
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("OPENCODE_", "DEVFLOW_", "XDG_", "GIT_"))}
    for name in ("CONFIG", "DATA", "CACHE", "STATE"):
        env[f"XDG_{name}_HOME"] = str(base / name)
    env.update(DEVFLOW_WORKSPACE=str(base / "需求 空间"), DEVFLOW_API_DOCS=str(base / "接口库"),
               GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0",
               GIT_ALLOW_PROTOCOL="file", NO_COLOR="1", NO_PROXY="127.0.0.1,localhost",
               OPENCODE_DISABLE_MODELS_FETCH="true", OPENCODE_DISABLE_AUTOUPDATE="true",
               OPENCODE_DISABLE_DEFAULT_PLUGINS="true", OPENCODE_DISABLE_EXTERNAL_SKILLS="true",
               OPENCODE_DISABLE_CLAUDE_CODE="true", npm_config_offline="true")
    return env


def bind(base, kb, python=None):
    cfg = base / "CONFIG/opencode"
    with patch.object(sys, "executable", str(python or sys.executable)):
        files = install.payload(cfg, projects=[base / "工程A", base / "工程B"], knowledge=kb)
    with redirect_stdout(io.StringIO()):
        install.sync_files(cfg, files, lambda: None, update=(cfg / "devflow-managed.json").exists(),
                           knowledge=kb)
    require(not install.validate_files(cfg, files), "安装文件不完整")
    require(install.select_knowledge(cfg, None) == kb, "知识库绑定不一致")
    return cfg


def links(base):
    kb = base / "知识库"
    cfg = bind(base, kb)
    junction = kb / "alias"
    if os.name == "nt":
        # 只传固定相对名称，不把 Windows 用户目录拼接到命令行。
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", "alias", "templates"],
                       cwd=kb, check=True, capture_output=True, timeout=15)
    else:
        junction.symlink_to(kb / "templates", target_is_directory=True)
    (kb / "copy.md").hardlink_to(kb / "templates/隐藏.md")
    import devflow_workspace as helper
    with patch.object(helper, "__file__", str(cfg / "scripts/devflow_workspace.py")):
        for path in ("alias/隐藏.md", "copy.md", "templates/隐藏.md", "standards/a.md",
                     ".local/x.md", "../a.md", "D:/a.md", r"dir\INDEX.md", "NUL.md", "CON.md"):
            try:
                helper.read_knowledge(dict(rel_path=path, offset=1, limit=10))
            except ValueError as exc:
                require("KB_INVALID_PATH" in str(exc), "未按路径策略拒绝：" + path)
            else:
                raise VerificationError("非法路径被放行：" + path)
    return "目录联接" if os.name == "nt" else "符号链接替代，仅开发自测"


def cli(base, *args, timeout=90):
    return subprocess.run([shutil.which("opencode"), "--pure", *args], cwd=base / "工程A",
                          stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout,
                          encoding="utf-8", errors="replace")


def check_isolation(base):
    p = cli(base, "debug", "paths")
    require(p.returncode == 0, "无法检查 OpenCode 目录")
    for name in ("config", "data", "cache", "state"):
        match = re.search(rf"^{name}\s+(.+)$", p.stdout, re.M)
        expected = Path(os.environ[f"XDG_{name.upper()}_HOME"]) / "opencode"
        require(match and Path(match[1].strip()).resolve() == expected.resolve(),
                "宿主未使用独立 " + name + " 目录，停止此项")


def probe(base, name, params, denied=None):
    p = cli(base, "debug", "agent", "devflow-design", "--tool", name, "--params",
            json.dumps(params, ensure_ascii=False))
    if denied:
        require(p.returncode != 0 and denied in p.stderr + p.stdout
                and "PRIVATE_KB_FIXTURE" not in p.stdout + p.stderr, name + " 未得到预期拒绝：" + denied)
        return
    require(p.returncode == 0, name + " 调用失败")
    return json.loads(p.stdout)["result"]["output"]


def host(base):
    check_isolation(base)
    kb = base / "知识库"
    alt = base / "备用库"
    alt.mkdir()
    (alt / "INDEX.md").write_text("OTHER", encoding="utf-8")
    args = dict(rel_path="INDEX.md", offset=1, limit=1)
    # 只移动本次新建的 venv，真实解释器与用户安装不受影响。
    env = base / "venv"
    venv.EnvBuilder(with_pip=False).create(env)
    python = env / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    require(python.is_file(), "临时解释器不可用")
    bind(base, kb, python)
    require(json.loads(probe(base, "devflow_kb_read", args))["content"] == "PRIMARY", "初次读取错误")
    env.rename(base / "retired")
    probe(base, "devflow_kb_read", args, "install.py --update")
    bind(base, alt)
    require(json.loads(probe(base, "devflow_kb_read", args))["content"] == "OTHER", "重绑后读取错误")
    bind(base, None)
    probe(base, "devflow_kb_read", args, "KB_UNCONFIGURED")
    bind(base, kb)
    for folder in (kb, base):
        for tool, pattern in (("grep", "PRIVATE_"), ("glob", "*.md")):
            probe(base, tool, dict(path=str(folder), pattern=pattern), "rule which prevents")
    for tool, pattern in (("grep", "BUSINESS_"), ("glob", "*.java")):
        require("Demo.java" in probe(base, tool, dict(path=str(base / "工程B"), pattern=pattern)),
                "同级工程搜索未命中：" + tool)


def host_errors(base):
    check_isolation(base)
    cfg = bind(base, base / "知识库")
    # 仅在临时副本注入 1、3–6；2 由真实 inspect 校验不存在的工作区产生。
    script = cfg / "scripts/devflow_workspace.py"
    original = script.rename(script.with_name("original.py"))
    script.write_text("""import sys, runpy
from pathlib import Path
if sys.argv[1:3] == ["state", "inspect"] and sys.argv[3][-1] in "13456":
    print("PRIVATE_ERROR_FIXTURE timeout", file=sys.stderr)
    sys.exit(int(sys.argv[3][-1]))
runpy.run_path(str(Path(__file__).with_name("original.py")), run_name="__main__")
""", encoding="utf-8")
    calls = [{"name": "devflow_root", "arguments": "{}"}]
    for code in range(1, 7):
        args = dict(workspace=str(base / "需求 空间" / f"PRIVATE_PATH_{code}"))
        calls.append(dict(name="devflow_state_inspect", arguments=json.dumps(args)))

    class LocalModel(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            tools = [item.get("function", {}).get("name") for item in body.get("tools", [])]
            answer = {"role": "assistant"}
            if "devflow_state_inspect" in tools and not self.server.sent:
                self.server.sent = True
                answer["tool_calls"] = [dict(index=i, id=f"fixture{i}", type="function", function=f)
                                        for i, f in enumerate(calls)]
            else:
                answer["content"] = "done"
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for delta, finish in ((answer, None), ({}, "tool_calls" if "tool_calls" in answer else "stop")):
                msg = dict(id="fixture", model="local", object="chat.completion.chunk", created=1750000000,
                           choices=[dict(index=0, delta=delta, finish_reason=finish)])
                self.wfile.write(("data: " + json.dumps(msg) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    db_path = base / "session/DATA/opencode/opencode.db"
    with HTTPServer(("127.0.0.1", 0), LocalModel) as server:
        server.sent = False
        provider = dict(npm="@ai-sdk/openai-compatible", name="fixture", models={"local": {"name": "local"}},
                        options=dict(apiKey="dummy", baseURL=f"http://127.0.0.1:{server.server_port}/v1"))
        config = dict(enabled_providers=["fixture"], provider={"fixture": provider})
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            with patch.dict(os.environ, OPENCODE_CONFIG_CONTENT=json.dumps(config)):
                p = cli(base, "run", "--agent", install.PRIMARY, "--model", "fixture/local",
                        "--format", "json", "DevFlow 本机隔离验收")
            require(p.returncode == 0 and server.sent, "本机模拟模型调用未完成")
            ids = {event["sessionID"] for line in p.stdout.splitlines() if line.startswith("{")
                   and (event := json.loads(line)).get("type") == "tool_use"}
            require(len(ids) == 1, "未识别唯一的工具会话")
        finally:
            server.shutdown()
            original.replace(script)
    with closing(insights.connect(db_path)) as db:
        insights.check_schema(db)
        data = insights.analyze(db, ids.pop())
    issues = data["issues"]
    require(sum(issues.values()) == 6 and {row[-1] for row in issues} == set(insights.STATE_EXIT_LABELS.values()),
            "退出码分类或去重不符")
    stats = data["agents"][install.PRIMARY]
    require(stats["root_calls"] == 1 and stats["state_calls"] == 6, "root 与状态调用计数不符")
    html = insights.render(data)
    require(not any(x in html for x in ("PRIVATE_ERROR_", "PRIVATE_PATH_", "DevFlow exit=", str(base))),
            "报告中包含夹具原文")
    return "真实 CLI 与数据库；2 真实校验，1、3–6 临时注入"


def prepare(base):
    for name in ("工程A", "工程B", "需求 空间", "知识库/templates"):
        (base / name).mkdir(parents=True)
    (base / "工程B/Demo.java").write_text("BUSINESS_TEST", encoding="utf-8")
    (base / "知识库/INDEX.md").write_text("PRIMARY", encoding="utf-8")
    (base / "知识库/templates/隐藏.md").write_text("PRIVATE_KB_FIXTURE", encoding="utf-8")


def main():
    if os.name != "nt" and sys.argv[1:] != ["--self-test"]:
        sys.exit("请在 Windows 真机运行 Verify-Windows.cmd。")
    if sys.version_info < (3, 10):
        sys.exit("需要 Python 3.10+")
    from test_structured_tools import ToolTests
    from test_state import StateMachineTests
    from test_install import InstallTests
    from test_insights import InsightsTest
    rows = []

    def run(label, check, needs=()):
        missing = [x for x in needs if not shutil.which(x)]
        print("正在检查：" + label, flush=True)
        if missing:
            status, detail = "未执行", "缺少 " + ", ".join(missing)
        else:
            try:
                detail = check() or ""
                status = "通过"
            except Exception as exc:
                status = "失败"
                detail = str(exc) if isinstance(exc, VerificationError) else type(exc).__name__
                print("本机诊断（分享前请脱敏）：", str(exc)[:300])
        rows.append((status, label, detail))
        print(status, detail, flush=True)

    def suite(label, cls, names, *needs):
        run(label, lambda: offline(*(f"{cls.__module__}.{cls.__name__}.test_{n}" for n in names.split())), needs)

    info = [platform.system() + " " + platform.release(), "Python " + platform.python_version()]
    if shutil.which("git"):
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=KIT, capture_output=True)
        if head.returncode == 0 and re.fullmatch(rb"[a-f0-9]+", head.stdout.strip()):
            info.append("HEAD " + head.stdout.strip().decode())
    with tempfile.TemporaryDirectory(prefix="df-") as tmp:
        base = Path(tmp).resolve()
        prepare(base)
        with patch.dict(os.environ, isolated_env(base), clear=True):
            for exe in ("git", "node", "opencode"):
                if shutil.which(exe):
                    try:
                        version = subprocess.run([exe, "--version"], cwd=base, capture_output=True, timeout=15)
                        value = re.search(rb"\b[v]?(\d+\.\d+\.\d+)\b", version.stdout)
                        if version.returncode == 0 and value:
                            info.append(exe + " " + value[1].decode())
                    except (OSError, subprocess.TimeoutExpired):
                        pass  # 版本信息仅供诊断，不影响随后的实际调用检查。
            suite("安装器、用户变量冲突、失败回滚", InstallTests,
                  "windows_update_inherits_saved_workspace windows_workspace_conflict_or_missing "
                  "knowledge_binding_and_update failed_verify_preserves_version role_permissions")
            suite("中文定名、路径重写、断电与重名恢复", StateMachineTests,
                  "mixed_windows_path_rewrite rename_crash_before_and_after_move missing_title_and_conflict")
            suite("Git 只读核实、断网重入、同仓并发互斥与分支不符", StateMachineTests,
                  "real_local_git_verify_read_only verify_network_reentry_and_delivery "
                  "verify_pending_branch_mismatch_clears_lock_without_claiming "
                  "cross_task_repo_lock_and_dev_verification_git_lock "
                  "concurrent_cross_task_repo_dispatch_mutex", "git")
            suite("范围前置、批量问答、接口三态与会话重建", StateMachineTests,
                  "batch_questions_out_of_order_partial_and_no_truncation "
                  "design_scope_gate_invalidate_requirement_and_delivery_waiting_user "
                  "delivery_waiting_user_persists_question_across_inspect "
                  "api_contract_impact_three_state_gate_and_re_review_preservation "
                  "api_contract_impact_unknown_and_html_meta_guard "
                  "rereview_changed_after_not_applicable_no_deadlock "
                  "reset_session_handoff_and_ordinary_reuse", "git")
            suite("结构化工具：中文、建分支与五角色权限", ToolTests,
                  "unicode_roundtrip knowledge_tool_roles_paging_and_startup "
                  "git_prepare_branch_end_to_end_and_guards", "node", "git")
            suite("Node 三层进程树超时与取消", ToolTests,
                  "process_tree_deadline process_tree_cancellation", "node")
            run("知识库联接、硬链接与非法路径", lambda: links(base))
            suite("离线统计、轮次归因、旧 Bash 与隐私", InsightsTest,
                  "state_cli_metrics_and_privacy structured_exit_codes_exact_private_and_counted_once "
                  "round_tokens_search_scope_git_and_api_privacy")
            run("CLI 临时解释器、知识库换绑解绑、跨工程检索", lambda: host(base), ["opencode"])
            # debug agent 也可能在宿主创建会话；本轮模型检查使用独立数据库。
            with patch.dict(os.environ, XDG_DATA_HOME=str(base / "session/DATA")):
                run("CLI 本机模型、退出码与报告", lambda: host_errors(base), ["opencode"])

    incomplete = any(status != "通过" for status, _, _ in rows)
    headline = "自动检查未完成" if incomplete else "自动检查通过"
    if os.name != "nt":
        headline = "非 Windows 开发自测：" + headline
    lines = ["# DevFlow 验收 · " + headline, "", " · ".join(info), ""]
    lines.extend(f"- {status}：{label} {detail}".rstrip() for status, label, detail in rows)
    lines.extend(["", "## 待人工核验（未发布）", "",
                  "- 真实安装更新及 --check，确认个人模型配置保留，检查实际 Windows 用户变量。",
                  "- 真实 OpenCode 宿主嵌套 Job 下取消/超时，无残留写入或拒绝访问。",
                  "- 仅临时仓库与本地远端：正常推送出现 ask，强推及删除分支被拒；只读查询不弹凭据框。"])
    out = Path.home() / "DevFlow-Verification" if os.name == "nt" else Path(tempfile.gettempdir())
    out.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8-sig", dir=out, delete=False,
                                     prefix=datetime.now().strftime("DevFlow-%Y%m%d-%H%M%S-"), suffix=".md") as f:
        f.write("\n".join(lines) + "\n")
    print(f"{headline}；仍需人工核验。报告：{f.name}")
    return int(incomplete)


if __name__ == "__main__":
    sys.exit(main())
