"""隔离回归：不写真实 OpenCode 配置或 Windows 用户变量。"""
import importlib.util
import json
import os
from argparse import Namespace
from pathlib import Path, PureWindowsPath
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("installer", KIT / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
import devflow_workspace as helper
update_spec = importlib.util.spec_from_file_location("updater", KIT / "update.py")
updater = importlib.util.module_from_spec(update_spec)
update_spec.loader.exec_module(updater)


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.cfg = self.base / "全局 配置"
        self.work = self.base / "需求 工作区"
        self.work.mkdir()
        self.library = self.base / "接口 文档"
        env = patch.dict(os.environ, {"DEVFLOW_WORKSPACE": str(self.work),
                                     "DEVFLOW_API_DOCS": str(self.library)})
        env.start()
        self.addCleanup(env.stop)

    def test_payload(self):
        files = installer.payload(self.cfg)
        self.assertEqual(sum(p.name == "SKILL.md" for p in files), 7)
        self.assertEqual(sum(p.parts[0] == "agents" for p in files), 6)
        agent = files[Path("agents/devflow-orchestrator.md")].decode()
        self.assertNotIn("__DEVFLOW_COMMAND__", agent)
        self.assertIn(installer.helper_command(self.cfg) + " root", agent)
        # 安装器展开路径与命令后，保留会话绑定和工具参数示例。
        self.assertIn('agent_sessions["devflow-design"].task_id', agent)
        self.assertIn("<task id=", agent)
        self.assertIn("subagent_type", agent)

    def test_windows_patterns(self):
        folder = PureWindowsPath(r"D:\业务 代码\项目")
        self.assertCountEqual(installer.path_patterns(folder), ["D:/业务 代码/项目/*", "D:\\业务 代码\\项目\\*"])
        with self.assertRaises(ValueError):
            installer.path_patterns(PureWindowsPath(r"D:\projects*"))

    def test_projects(self):
        a, b = self.base / "业务 仓库", self.base / "前端"
        a.mkdir()
        b.mkdir()
        raw = os.pathsep.join(map(str, [a, b, a]))
        self.assertEqual(installer.project_roots(raw, self.work, self.cfg), [a, b])
        self.assertEqual(installer.project_roots("", self.work, self.cfg), [])
        for invalid in [self.base, self.work, self.base / "不存在", Path.home(), Path(a.anchor)]:
            with self.assertRaises(ValueError):
                installer.project_roots(str(invalid), self.work, self.cfg)

    def test_ask_once_and_reuse(self):
        repo = self.base / "工程"
        repo.mkdir()
        os.environ.pop(installer.PROJECTS, None)
        with patch.object(installer, "windows_value", return_value=None), \
                patch.object(installer.sys.stdin, "isatty", return_value=True), \
                patch("builtins.input", return_value=str(repo)) as prompt:
            select = lambda: installer.select_projects(self.cfg, self.work, None, False)
            self.assertEqual(installer.select_projects(self.cfg, self.work, None, True), [])
            self.assertEqual(select(), [repo])
            installer.sync_files(self.cfg, {Path("agents/test.md"): b"test"},
                                 lambda: None, projects=[repo])
            self.assertEqual(select(), [repo])
            self.assertEqual(installer.select_projects(self.cfg, self.work, "", False), [])
            prompt.assert_called_once()

    def test_role_permissions(self):
        repo = self.base / "工程"
        locations = {name: self.base / "共享目录" / name for name in installer.SKILLS}
        files = installer.payload(self.cfg, self.work, [repo], locations)
        for name in installer.AGENTS:
            text = files[Path("agents") / (name + ".md")].decode()
            self.assertNotIn("__DEVFLOW_COMMAND__", text)
            header = text.split("\n---\n")[0]
            rules = header[header.index("  external_directory:"):]
            self.assertIn('  external_directory:\n    "*": ask', rules)
            self.assertIn(self.work.as_posix() + '/*": allow', rules)
            self.assertEqual(repo.as_posix() + '/*": allow' in rules, name in installer.CODE_ROLES)
            self.assertEqual(self.library.as_posix() + '/*": allow' in rules, name == "devflow-delivery")
            for key, path in locations.items():
                self.assertEqual(path.as_posix() + '/*": allow' in rules, key + ": allow" in header)
            self.assertNotIn("*fetch.py", header)
            self.assertNotIn("*render_review_report.py", header)
            if name == installer.PRIMARY:
                for action in ["snapshot", "finalize"]:
                    self.assertIn(installer.helper_command(self.cfg) + " " + action + " *': allow", header)
            if name == "devflow-delivery":
                self.assertIn('"git commit -m *": ask', header)
            if name == "devflow-development":
                self.assertIn(self.work.as_posix() + '/*": deny', header)

    def test_api_library_boundaries(self):
        repo = self.base / "代码"
        repo.mkdir()
        (repo / ".git").mkdir()
        for path in ("", "相对目录", str(Path.home()), str(self.base), str(self.work / "接口"),
                     str(self.cfg / "接口"), str(repo / "接口"), str(self.library / "*")):
            with self.subTest(path=path), patch.dict(os.environ, {installer.API_ENV: path}):
                with self.assertRaises(ValueError):
                    installer.payload(self.cfg)
        with self.assertRaisesRegex(ValueError, "重叠"):
            installer.payload(self.cfg, self.work, [self.library / "工程"])

    def test_windows_api_directory(self):
        os.environ.pop(installer.API_ENV)
        with patch.object(sys, "platform", "win32"), \
                patch.object(installer, "windows_value", return_value=str(self.library)) as registry:
            self.assertEqual(installer.directory_setting(installer.API_ENV), str(self.library))
            registry.assert_called_once_with("DEVFLOW_API_DOCS")
            os.environ[installer.API_ENV] = str(self.base / "旧库")
            with self.assertRaisesRegex(ValueError, "不同"):
                installer.directory_setting(installer.API_ENV)

    def test_bound_tools(self):
        task = self.work / ".pending-77914"
        task.mkdir()
        (task / "task.yaml").touch()
        files = installer.payload(self.cfg)
        installer.sync_files(self.cfg, files, lambda: None)
        with patch.object(helper, "__file__", str(self.cfg / "scripts/devflow_workspace.py")), \
                patch.object(helper.subprocess, "run") as run:
            args = Namespace(action="fetch", workspace=str(task), story_id="123")
            with self.assertRaisesRegex(ValueError, "编号"):
                helper.run_tool(args)
            run.assert_not_called()
            args.story_id = "77914"
            helper.run_tool(args)
            self.assertEqual(run.call_args.args[0][-4:], ["--story-id", "77914", "--attachment-dir",
                                                         str(task / "01-requirement")])
            args.action = "report"
            helper.run_tool(args)
            self.assertEqual(run.call_args.args[0][-4:], ["--input", "-", "--output-dir",
                                                         str(task / "03-review")])
            helper.tool_path("report").write_bytes(b"tampered")
            with self.assertRaisesRegex(ValueError, "脚本已变化"):
                helper.run_tool(args)
            self.assertEqual(run.call_count, 2)

    def test_idempotent_and_conflict(self):
        files = installer.payload(self.cfg)
        for rel, data in files.items():
            dest = self.cfg / rel
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(data)
        self.assertEqual(installer.validate_files(self.cfg, files), [])
        target = self.cfg / "agents/devflow-design.md"
        target.write_bytes(b"local changes")
        with self.assertRaises(ValueError):
            installer.validate_files(self.cfg, files)
        self.assertEqual(target.read_bytes(), b"local changes")

    def test_invalid_root(self):
        for path in ("", "relative"):
            os.environ["DEVFLOW_WORKSPACE"] = path
            with self.assertRaises(ValueError):
                helper.configured_root()
        (self.work / ".git").mkdir()
        with self.assertRaises(ValueError):
            helper.validate_root(self.work / "tasks", creating=True)

    def test_windows_update_inherits_saved_workspace(self):
        os.environ.pop(installer.ENV)
        head = "a" * 40
        git_results = [str(KIT), "main", next(iter(updater.ORIGINS)), "", "", head, head, head, ""]
        with patch.object(sys, "platform", "win32"), \
                patch.object(sys, "path", sys.path.copy()), \
                patch.dict(sys.modules, {"install": installer}), \
                patch.object(updater, "git", side_effect=git_results) as git, \
                patch.object(installer, "windows_value", return_value=str(self.work)), \
                patch.object(installer, "persist_windows") as persist:
            updater.refresh()
            git.assert_called_with("merge", "--ff-only", head)
            persist.assert_not_called()
        # 使用真正的隔离 Python 子进程核实工作区脚本能读到该变量。
        result = subprocess.check_output(
            [sys.executable, "-I", "-B", str(KIT / "opencode/scripts/devflow_workspace.py"), "root"],
            encoding="utf-8")
        self.assertEqual(Path(json.loads(result)["workspace_root"]), self.work)

    def test_windows_workspace_conflict_or_missing(self):
        with patch.object(sys, "platform", "win32"), \
                patch.object(installer, "windows_value", return_value=str(self.base)):
            with self.assertRaisesRegex(ValueError, "不同"):
                installer.prepare_workspace()
            self.assertEqual(os.environ[installer.ENV], str(self.work))
        with patch.object(sys, "platform", "win32"), \
                patch.object(installer, "windows_value", return_value=None):
            self.assertEqual(installer.prepare_workspace(), self.work)
            os.environ[installer.ENV] = "  "
            with self.assertRaisesRegex(ValueError, "未配置 DEVFLOW_WORKSPACE"):
                installer.prepare_workspace()

    def test_windows_invalid_saved_workspace_not_created(self):
        os.environ.pop(installer.ENV)
        missing = self.base / "未挂载"
        with patch.object(sys, "platform", "win32"), \
                patch.object(installer, "windows_value", return_value=str(missing)):
            with self.assertRaises(FileNotFoundError):
                installer.prepare_workspace()
        self.assertNotIn(installer.ENV, os.environ)
        self.assertFalse(missing.exists())

    def test_non_windows_workspace_ignores_registry(self):
        with patch.object(sys, "platform", "darwin"), \
                patch.object(installer, "windows_value") as registry:
            self.assertEqual(installer.prepare_workspace(), self.work)
            registry.assert_not_called()

    def test_managed_update(self):
        rel = Path("agents/devflow-test.md")
        installer.sync_files(self.cfg, {rel: b"v1"}, lambda: None)
        installer.sync_files(self.cfg, {rel: b"v2"}, lambda: None, update=True)
        self.assertEqual((self.cfg / rel).read_bytes(), b"v2")
        (self.cfg / rel).write_bytes(b"user")
        with self.assertRaises(ValueError):
            installer.sync_files(self.cfg, {rel: b"v3"}, lambda: None, update=True)
        self.assertEqual((self.cfg / rel).read_bytes(), b"user")

    def test_failed_verify_preserves_version(self):
        rel = Path("agents/devflow-test.md")
        new = Path("scripts/new.py")
        installer.sync_files(self.cfg, {rel: b"v1"}, lambda: None)
        record = self.cfg / "devflow-managed.json"
        old = record.read_bytes()
        def fail():
            raise RuntimeError("模拟角色加载失败")
        with self.assertRaises(RuntimeError):
            installer.sync_files(self.cfg, {rel: b"v2", new: b"new"}, fail, update=True)
        self.assertFalse((self.cfg / new).exists())
        self.assertEqual((self.cfg / rel).read_bytes(), b"v1")
        self.assertEqual(record.read_bytes(), old)

    def test_unmanaged_update_rejected(self):
        with self.assertRaises(ValueError):
            installer.sync_files(self.cfg, {Path("agents/x.md"): b"no"}, lambda: None, update=True)

    def test_wrong_root(self):
        task = self.base / ".pending-99"
        task.mkdir()
        (task / "task.yaml").touch()
        with self.assertRaisesRegex(ValueError, "DEVFLOW_WORKSPACE"):
            helper.finalize(task, "99", "错误目录")

    def test_rename_and_snapshot(self):
        task = self.work / ".pending-99"
        req = task / "01-requirement"
        req.mkdir(parents=True)
        (task / "task.yaml").touch()
        (req / "需求说明文档.md").write_bytes(b"ok")
        (self.work / "99-冲突").mkdir()
        with self.assertRaises(ValueError):
            helper.finalize(task, "99", "冲突")
        task = Path(helper.finalize(task, "99", "测试 任务")["workspace"])
        design = task / "02-design"
        design.mkdir()
        (design / "设计文档.md").write_bytes(b"design")
        sql = design / "99-192.0.2.1-demo.sql"
        sql.write_bytes(b"--a")
        before = helper.snapshot(task, [sql.name])
        sql.write_bytes(b"--b")
        self.assertNotEqual(before, helper.snapshot(task, [sql.name]))
        with self.assertRaises(ValueError):
            helper.snapshot(task, ["../test.sql"])


if __name__ == "__main__":
    unittest.main()
