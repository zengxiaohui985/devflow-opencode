"""安装到临时目录，驱动真实工具和 Python，完全不访问禅道或模型。"""
import json
from hashlib import sha256
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(KIT))
import install


@unittest.skipUnless(shutil.which("node"), "仅开发测试需要 Node.js")
class ToolTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.cfg = self.base / "工具 配置"
        self.root = self.base / "需求 空间"
        self.root.mkdir()
        env = patch.dict(os.environ, DEVFLOW_WORKSPACE=str(self.root),
                         DEVFLOW_API_DOCS=str(self.base / "接口库"))
        env.start()
        self.addCleanup(env.stop)
        install.sync_files(self.cfg, install.payload(self.cfg), lambda: None)
        # 仅移除 TS 扩展名以便不支持 TS 的 Node 也可验证同一份工具源码。
        self.module = (self.cfg / "tools/devflow.ts").rename(self.cfg / "tools/devflow.mjs")

    def call(self, name, role="orchestrator", error=None, undefined=False, cancel_ms=None, directory=None, **args):
        js = """
          const tools = await import(process.argv[1])
          const chunks = []
          for await (const bytes of process.stdin) chunks.push(bytes)
          const input = JSON.parse(Buffer.concat(chunks).toString('utf8'))
          const controller = new AbortController()
          const ctx = {agent: process.argv[3], abort: controller.signal, directory: process.argv[6]}
          if (process.argv[4]) setTimeout(() => controller.abort(), Number(process.argv[4]))
          try { console.log(await tools[process.argv[2]].execute(process.argv[5] ? undefined : input, ctx)) }
          catch (e) { console.error(e.message); process.exitCode = 1 }
        """
        p = subprocess.run(["node", "--input-type=module", "-e", js, self.module.as_uri(),
                            name, "devflow-" + role, str(cancel_ms or ""), "yes" if undefined else "", str(directory or self.root)],
                           cwd=self.base, timeout=20,
                           input=json.dumps(args, ensure_ascii=False).encode(), capture_output=True)
        if error:
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(error, p.stderr.decode())
            return
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return json.loads(p.stdout)

    def test_root_without_input(self):
        self.assertEqual(self.call("root", undefined=True)["workspace_root"], str(self.root))

    def test_knowledge_tool_roles_paging_and_startup(self):
        args = dict(rel_path="INDEX.md", offset=1, limit=1)
        self.call("kb_read", "design", error="KB_UNCONFIGURED", **args)
        kb = self.base / "知识 库"
        kb.mkdir()
        (kb / "INDEX.md").write_bytes("第一段\n第二段".encode())
        self.module.rename(self.cfg / "tools/devflow.ts")
        install.sync_files(self.cfg, install.payload(self.cfg, knowledge=kb), lambda: None,
                           update=True, knowledge=kb)
        (self.cfg / "tools/devflow.ts").rename(self.module)
        for role in ("requirement", "design", "development", "code-review", "delivery"):
            page = self.call("kb_read", role, **args)
            self.assertEqual((page["content"], page["next_offset"]), ("第一段\n", 2))
            self.assertNotIn(str(kb), str(page))
        self.assertEqual(self.call("kb_read", "design", **dict(args, offset=2))["content"], "第二段")
        self.call("kb_read", error="仅允许", **args)
        self.call("kb_read", "design", error="参数", root=str(self.root), **args)
        self.call("kb_read", "design", error="KB_INVALID_PATH", **dict(args, rel_path="../INDEX.md"))
        for bad in (kb, kb.parent):
            self.call("root", directory=bad, error="分离")
            self.call("kb_read", "development", directory=bad, error="分离", **args)

    def test_missing_bound_python(self):
        source = self.module.read_text(encoding="utf-8")
        self.module.write_text(source.replace(json.dumps(sys.executable),
                                              json.dumps(str(self.base / "missing-python"))), encoding="utf-8")
        self.call("root", error="install.py --update")

    def check_tree(self, cancel, early_timeout=False):
        task = self.root / "72474-进程测试"
        task.mkdir()
        design = task / "02-design"
        design.mkdir()
        (design / "设计文档.md").write_bytes(b"design")
        (design / "test.sql").write_bytes(b"sql")
        files = {"设计文档.md": sha256(b"design").hexdigest(), "test.sql": sha256(b"sql").hexdigest()}
        (task / "task.json").write_text(json.dumps(dict(
            schema_version=2, revision=1, requirement_id="72474", workspace=str(task),
            design_version=1, change_type="sql_only", design_snapshot=dict(files=files, sql_files=["test.sql"]),
            confirmations=dict(design=dict(valid=True, confirmed=True, snapshot_files=files)),
            in_flight=dict(agent="devflow-code-review", execution_id="exec-test"))), encoding="utf-8")
        # 只替换临时安装目录的报告脚本及其受管摘要，不修改真实安装。
        registry = self.cfg / "scripts/devflow-tools.json"
        spec = json.loads(registry.read_text(encoding="utf-8"))
        script = Path(spec["report"]["path"])
        script.write_text("""
import os, signal, time
from pathlib import Path
if os.name == "posix":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
Path("pids").write_text(f"{os.getppid()} {os.getpid()}")
end = time.monotonic() + 6
with open("heartbeat", "ab", buffering=0) as f:
    while time.monotonic() < end:
        f.write(b"x")
        time.sleep(.03)
""", encoding="utf-8")
        if early_timeout:
            # 孙进程持有输出管道，包装进程退出后 close 仍会被阻塞。
            script.with_name("writer.py").write_bytes(script.read_bytes())
            script.write_text("""
import subprocess, sys, time
from pathlib import Path
subprocess.Popen([sys.executable, str(Path(__file__).with_name("writer.py"))])
time.sleep(10)
""", encoding="utf-8")
            wrapper = self.cfg / "scripts/devflow_workspace.py"
            wrapper.write_text(wrapper.read_text(encoding="utf-8").replace(
                'budget = 180 if args.action == "fetch" else 60', "budget = 0.5"), encoding="utf-8")
        spec["report"]["hashes"][script.name] = sha256(script.read_bytes()).hexdigest()
        registry.write_text(json.dumps(spec), encoding="utf-8")
        if not cancel:
            src = self.module.read_text(encoding="utf-8")
            limit = "report: 5_000" if early_timeout else "report: 1_000"
            self.module.write_text(src.replace("report: 60_000", limit), encoding="utf-8")
        start = time.monotonic()
        self.call("report", role="code-review", workspace=str(task), execution_id="exec-test",
                  payload=dict(report_type="sql", requirement_id="72474", sql_files=[
                      {"file": "test.sql", "statements": [{"line": 1, "sql": "sql"}]}]),
                  cancel_ms=1000 if cancel else None, error="CANCELLED：" if cancel else "TIMEOUT_TERMINATED：")
        self.assertLess(time.monotonic() - start, 4 if early_timeout else 6, "应在脚本自行退出前清理写入者")
        beat = task / "heartbeat"
        size = beat.stat().st_size
        self.assertGreater(size, 0)
        time.sleep(.3)
        self.assertEqual(beat.stat().st_size, size)
        for pid in (task / "pids").read_text().split():
            if os.name == "nt":
                # Windows os.kill(pid, 0) 不是只读探测，不能用于核实进程退出。
                import ctypes as c
                from ctypes import wintypes as w
                kernel = c.WinDLL("kernel32", use_last_error=True)
                kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
                kernel.OpenProcess.restype = w.HANDLE
                kernel.WaitForSingleObject.argtypes = [w.HANDLE, w.DWORD]
                kernel.CloseHandle.argtypes = [w.HANDLE]
                handle = kernel.OpenProcess(0x00100000, False, int(pid))  # SYNCHRONIZE
                if not handle:
                    self.assertEqual(c.get_last_error(), 87, "无法确认测试进程是否已退出")
                    continue
                try:
                    self.assertEqual(kernel.WaitForSingleObject(handle, 500), 0, "测试进程仍在运行")
                finally:
                    kernel.CloseHandle(handle)
            else:
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pid), 0)

    def test_process_tree_deadline(self):
        self.check_tree(False)

    def test_process_tree_cancellation(self):
        self.check_tree(True)

    @unittest.skipUnless(os.name == "posix", "POSIX 进程组")
    def test_python_timeout_before_node_with_inherited_pipes(self):
        self.check_tree(False, early_timeout=True)

    def test_unicode_roundtrip(self):
        self.assertEqual(self.call("root")["workspace_root"], str(self.root))
        init = dict(source_type="zentao", source_reference="禅道 123", requirement_id="123")
        self.call("state_init", payload=dict(init, initial_dispatch="bad"), error="initial_dispatch")
        self.assertFalse((self.root / ".pending-123").exists())
        first = self.call("state_init", payload=dict(init, initial_dispatch=dict(agent="devflow-requirement")))
        task = Path(first["workspace"])
        doc = task / "01-requirement/需求说明文档.md"
        doc.parent.mkdir()
        doc.write_text("# 专栏", encoding="utf-8")
        questions = [f"第{i}条：'单引号' & $env:TEST \"双引号\"\r\n" + "中文🚀" * 900 for i in range(12)]
        result = dict(status="completed", requirement_id="123", document=str(doc),
                      requirement_title="需求 专栏🚀", attachments=[], read_limits=["附件未读取"])
        record = dict(expected_revision=1, execution_id=first["execution_id"],
                      agent="devflow-requirement", result=result)
        self.call("state_record", workspace=str(task), payload=record, error="open_questions")
        self.assertEqual(self.call("state_inspect", workspace=str(task))["revision"], 1)
        result["open_questions"] = questions
        saved = self.call("state_record", workspace=str(task), payload=record)
        ws = saved["workspace"]
        self.assertEqual(Path(ws).name, "123-需求 专栏🚀")
        ctx = self.call("state_inspect", workspace=ws)["requirement_context"]
        self.assertEqual(ctx["open_questions"], questions)
        self.assertEqual(ctx["read_limits"], result["read_limits"])
        self.assertEqual(saved["revision"], 3)
        ins_ws = self.call("state_inspect", workspace=ws)
        req_qs = ins_ws["pending_questions"]
        dispatch = dict(expected_revision=saved["revision"], agent="devflow-design",
                        user_event=dict(type="confirm_design_scope", scope_type="sql_only",
                                        included_features=["需求 专栏"],
                                        answers=[dict(id=q["id"], answer="已确认") for q in req_qs]))
        self.assertEqual(self.call("state_dispatch", workspace=ws, payload=dispatch)["revision"], 4)
        self.call("state_dispatch", workspace=ws, payload=dispatch, error="REVISION_CONFLICT")

    def test_fixed_entry(self):
        self.call("state_init", role="requirement", payload={}, error="仅允许")
        self.call("state_init", payload="{}", error="JSON 对象")
        self.call("root", command="test", error="参数")
        self.call("fetch", role="requirement", workspace=str(self.root), story_id="--help", execution_id="exec-test", error="编号")
        self.call("state_inspect", workspace="relative", error="绝对路径")
        self.call("state_dispatch", workspace=str(self.root), payload={"force_recover": True}, error="在途")
        self.assertEqual(list(self.root.iterdir()), [])

    def test_abort_recover_without_shell_or_fabricated_record(self):
        first = self.call("state_init", payload=dict(source_type="zentao", requirement_id="123",
                          initial_dispatch=dict(agent="devflow-requirement")))
        ws, execution = first["workspace"], first["execution_id"]
        abort = dict(type="abort_in_flight", expected_revision=1, execution_id=execution)
        self.call("state_user_event", workspace=ws, payload=abort, error="关闭")
        abort.update(session_closed=True, reason="原会话已关闭")
        self.call("state_user_event", workspace=ws, payload=abort)
        self.call("state_dispatch", workspace=ws, payload=dict(expected_revision=2,
                  agent="devflow-requirement"), error="核实")
        self.call("state_user_event", workspace=ws, payload=dict(type="verify_pending",
                  execution_id=execution, expected_revision=2))
        second = self.call("state_dispatch", workspace=ws, payload=dict(expected_revision=3,
                           agent="devflow-requirement"))
        self.assertNotEqual(execution, second["execution_id"])
        self.call("state_record", workspace=ws, payload=dict(expected_revision=4, execution_id=execution,
                  agent="devflow-requirement", result=dict(status="failed", requirement_id="123")), error="撤销")
        self.call("fetch", "requirement", workspace=ws, story_id="123", execution_id=execution, error="执行")

    def test_git_prepare_branch_end_to_end_and_guards(self):
        bare = self.base / "remote.git"
        repo = self.base / "biz-repo"
        bare.mkdir()
        repo.mkdir()
        for cmd, cwd in [
            (["git", "init", "--bare", "-q"], bare),
            (["git", "init", "-q", "-b", "release/v2"], repo),
            (["git", "config", "user.name", "Tester"], repo),
            (["git", "config", "user.email", "t@example.com"], repo),
            (["git", "commit", "-q", "--allow-empty", "-m", "init"], repo),
            (["git", "remote", "add", "upstream", str(bare)], repo),
            (["git", "push", "-q", "upstream", "release/v2"], repo),
        ]:
            subprocess.run(cmd, cwd=cwd, check=True)
        base_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip()
        # 把 repo 加入临时安装的 devflow-tools.json projects
        reg_path = self.cfg / "scripts/devflow-tools.json"
        reg = json.loads(reg_path.read_text(encoding="utf-8"))
        reg["projects"] = [str(repo)]
        reg_path.write_text(json.dumps(reg), encoding="utf-8")

        init = self.call("state_init", payload=dict(source_type="zentao", requirement_id="78155", requirement_title="分支测试"))
        ws = init["workspace"]
        ddir = Path(ws) / "02-design"
        ddir.mkdir()
        ddoc = ddir / "设计文档.md"
        ddoc.write_text("# 设计", encoding="utf-8")
        branch = "story_78155_出生一件事定制化"
        d_des = self.call("state_dispatch", workspace=ws, payload=dict(
            expected_revision=1, agent="devflow-design",
            user_event=dict(type="confirm_design_scope", scope_type="code",
                            included_features=["F-01"], change_repos=[dict(name="biz-repo", path=str(repo))]),
        ))
        r_des = self.call("state_record", workspace=ws, payload=dict(
            expected_revision=d_des["revision"], execution_id=d_des["execution_id"], agent="devflow-design",
            result=dict(status="completed", requirement_id="78155", summary="ok", change_type="code",
                        document=str(ddoc), sql_files=[],
                        repositories=[dict(name="biz-repo", path=str(repo),
                                           base_branch="upstream/release/v2", development_branch=branch)]),
        ))
        # 空 scope 派发开发，状态机应自动展开非空 in_flight.scope
        d_dev = self.call("state_dispatch", workspace=ws, payload=dict(
            expected_revision=r_des["revision"], agent="devflow-development",
            user_event=dict(type="confirm_design", instruction="批准设计"),
        ))
        self.assertEqual(self.call("state_inspect", workspace=ws)["in_flight"]["scope"], ["biz-repo"])
        # 非开发角色拒绝
        self.call("git_prepare_branch", role="design", workspace=ws,
                  execution_id=d_dev["execution_id"], repository_name="biz-repo", error="仅允许")
        # 伪造 execution_id 拒绝
        self.call("git_prepare_branch", role="development", workspace=ws,
                  execution_id="exec-9999-devflow-development", repository_name="biz-repo", error="不符")
        # 正常从非 origin 多级基准新建中文分支
        created = self.call("git_prepare_branch", role="development", workspace=ws,
                            execution_id=d_dev["execution_id"], repository_name="biz-repo")
        self.assertEqual(created["branch_status"], "created")
        self.assertEqual(created["development_branch"], branch)
        self.assertEqual(created["base_sha"], base_sha)
        # 幂等再次调用命中 already_on_branch
        again = self.call("git_prepare_branch", role="development", workspace=ws,
                          execution_id=d_dev["execution_id"], repository_name="biz-repo")
        self.assertEqual(again["branch_status"], "already_on_branch")
        self.assertTrue(again["worktree_clean"])
        self.assertTrue(again["base_ancestor_verified"])
        # 模拟 .git/index.lock 存在返回 repo_locked_or_in_progress
        lock_file = repo / ".git/index.lock"
        lock_file.write_text("locked", encoding="utf-8")
        try:
            locked = self.call("git_prepare_branch", role="development", workspace=ws,
                               execution_id=d_dev["execution_id"], repository_name="biz-repo")
            self.assertEqual(locked["branch_status"], "repo_locked_or_in_progress")
            self.assertTrue(lock_file.exists())
        finally:
            lock_file.unlink(missing_ok=True)
        # P1-03：任务 stop 后调用建分支工具必须被拒绝
        self.call("state_user_event", workspace=ws, payload=dict(
            expected_revision=d_dev["revision"], type="stop", reason="人工停止",
        ))
        self.call("git_prepare_branch", role="development", workspace=ws,
                  execution_id=d_dev["execution_id"], repository_name="biz-repo", error="停止")
        # P1-04：宿主从独立嵌套子仓库启动、projects 为空时，不得借目录包含关系操作父仓库
        nested = repo / "nested"
        nested.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "master"], cwd=nested, check=True)
        reg["projects"] = []
        reg_path.write_text(json.dumps(reg), encoding="utf-8")
        res_nested = subprocess.run(
            [sys.executable, "-I", "-B", "-X", "utf8", str(self.cfg / "scripts/devflow_workspace.py"),
             "git-branch", ws, "--execution-id", d_dev["execution_id"], "--repo", "biz-repo",
             "--caller-dir", str(nested)],
            capture_output=True, text=True, env={**os.environ, "DEVFLOW_WORKSPACE": str(self.root)},
        )
        self.assertNotEqual(res_nested.returncode, 0)

    def test_review_git_snapshot_end_to_end(self):
        remote = self.base / "rev-remote.git"
        repo = self.base / "rev-repo"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        repo.mkdir()
        for cmd in (
            ["git", "init", "-q", "-b", "master"],
            ["git", "config", "user.name", "Tester"],
            ["git", "config", "user.email", "tester@example.com"],
            ["git", "remote", "add", "origin", str(remote)],
        ):
            subprocess.run(cmd, cwd=repo, check=True)
        (repo / "App.java").write_text("class App { int x = 1; }\n", encoding="utf-8")
        subprocess.run(["git", "add", "App.java"], cwd=repo, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
        subprocess.run(["git", "push", "-q", "-u", "origin", "master"], cwd=repo, check=True)
        branch = "story_78156_快照测试"
        subprocess.run(["git", "switch", "-q", "--no-track", "-c", branch, "origin/master"], cwd=repo, check=True)
        (repo / "App.java").write_text("class App { int x = 2; }\n", encoding="utf-8")
        (repo / "NewFile.java").write_text("class NewFile {}\n", encoding="utf-8")
        (repo / ".flattened-pom.xml").write_text("<project/>\n", encoding="utf-8")

        init = self.call("state_init", payload=dict(
            source_type="zentao", requirement_id="78156", requirement_title="快照测试",
            initial_dispatch=dict(agent="devflow-requirement"),
        ))
        ws = init["workspace"]
        req_doc = Path(ws) / "01-requirement/需求说明文档.md"
        req_doc.parent.mkdir(parents=True, exist_ok=True)
        req_doc.write_text("# 需求", encoding="utf-8")
        r_req = self.call("state_record", workspace=ws, payload=dict(
            expected_revision=init["revision"], execution_id=init["execution_id"], agent="devflow-requirement",
            result=dict(status="completed", requirement_id="78156", requirement_title="快照测试",
                        document=str(req_doc), attachments=[], open_questions=[], read_limits=[], summary="ok",
                        candidate_features=[dict(feature_id="F-01", title="主流程")]),
        ))
        ws = r_req["workspace"]
        d_des = self.call("state_dispatch", workspace=ws, payload=dict(
            expected_revision=r_req["revision"], agent="devflow-design",
            user_event=dict(type="confirm_design_scope", scope_type="code",
                            included_features=["F-01"], change_repos=[dict(name="rev-repo", path=str(repo))]),
        ))
        des_doc = Path(ws) / "02-design/设计文档.md"
        des_doc.parent.mkdir(parents=True, exist_ok=True)
        des_doc.write_text("# 设计", encoding="utf-8")
        r_des = self.call("state_record", workspace=ws, payload=dict(
            expected_revision=d_des["revision"], execution_id=d_des["execution_id"], agent="devflow-design",
            result=dict(status="completed", requirement_id="78156", change_type="code",
                        document=str(des_doc), sql_files=[], summary="ok",
                        repositories=[dict(name="rev-repo", path=str(repo),
                                           base_branch="origin/master", development_branch=branch)]),
        ))
        d_dev = self.call("state_dispatch", workspace=ws, payload=dict(
            expected_revision=r_des["revision"], agent="devflow-development", scope=["rev-repo"],
            user_event=dict(type="confirm_design", instruction="确认设计"),
        ))
        r_dev = self.call("state_record", workspace=ws, payload=dict(
            expected_revision=d_dev["revision"], execution_id=d_dev["execution_id"], agent="devflow-development",
            result=dict(status="completed", requirement_id="78156", summary="done",
                        ready_for_review=True, design_differences=[],
                        repositories=[dict(
                            name="rev-repo", path=str(repo), development_branch=branch,
                            current_branch=branch, status="completed", changed=True, changed_this_round=True,
                            validation=dict(static_check=dict(status="passed", evidence="ok"),
                                            compilation=dict(status="not_run", reason="静态"),
                                            unit_test=dict(status="not_run", reason="静态")),
                            self_review=dict(
                                requirement_coverage=dict(status="passed", evidence="ok"),
                                design_consistency=dict(status="passed", evidence="ok"),
                                code_quality=dict(status="passed", evidence="ok"),
                                security=dict(status="not_applicable", reason="无"),
                            ),
                            blockers=[],
                        )]),
        ))
        d_rev = self.call("state_dispatch", workspace=ws, payload=dict(
            expected_revision=r_dev["revision"], agent="devflow-code-review", scope=["rev-repo"],
        ))
        # 非 code-review 角色被拒绝
        self.call("review_git_snapshot", role="development", workspace=ws,
                  execution_id=d_rev["execution_id"], repository_name="rev-repo", error="仅允许")
        # code-review 角色一次拿齐分支、祖先、状态、未跟踪文件与净差异
        snap = self.call("review_git_snapshot", role="code-review", workspace=ws,
                         execution_id=d_rev["execution_id"], repository_name="rev-repo")
        self.assertTrue(snap["ok"])
        self.assertTrue(snap["branch_matched"])
        self.assertFalse(snap["has_conflict_state"])
        self.assertIn("App.java", snap["changed_files"])
        self.assertIn("NewFile.java", snap["untracked_files"])
        self.assertNotIn(".flattened-pom.xml", snap["untracked_files"])
        self.assertTrue(any(".flattened-pom.xml" in ln for ln in snap["generated_noise"]))
        self.assertIn("int x = 2", snap["diff"])
        self.assertFalse(snap["diff_truncated"])


if __name__ == "__main__":
    unittest.main()
