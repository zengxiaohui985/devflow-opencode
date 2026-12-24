"""隔离回归：不写真实 OpenCode 配置或 Windows 用户变量。"""
import importlib.util
import json
import os
from fnmatch import fnmatchcase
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

    def test_venv_warns_before_binding(self):
        with patch.object(sys, "prefix", "temporary-venv"), patch.object(sys, "argv", ["install.py"]), \
                patch.object(installer, "check_package", side_effect=ValueError("stop")), \
                patch("builtins.print") as output, self.assertRaisesRegex(ValueError, "stop"):
            installer.main()
        self.assertIn("虚拟环境", str(output.call_args_list))
        self.assertIn("install.py --update", str(output.call_args_list))

    def test_payload(self):
        files = installer.payload(self.cfg)
        self.assertEqual(sum(p.name == "SKILL.md" for p in files), 8)
        self.assertIn(Path("skills/devflow-tongban-knowledge/SKILL.md"), files)
        self.assertIn("未配置", files[Path("agents/devflow-design.md")].decode())
        self.assertEqual(sum(p.parts[0] == "agents" for p in files), 6)
        agent = files[Path("agents/devflow-orchestrator.md")].decode()
        self.assertNotIn("__DEVFLOW_COMMAND__", agent)
        tool = files[Path("tools/devflow.ts")].decode()
        self.assertIn(json.dumps(sys.executable), tool)
        self.assertNotIn("__DEVFLOW_PYTHON__", tool)
        self.assertIn(Path("scripts/devflow_state.py"), files)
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
                self.assertIn("\n  edit: deny\n", header)
                self.assertIn("  bash: deny", header)
                self.assertIn('"*/03-review/*.html": deny', header)
            if name == "devflow-development":
                self.assertIn('"git diff --no-ext-diff --no-textconv *": allow', header)
                self.assertIn('"git diff *--output*": deny', header)
            allowed = {
                installer.PRIMARY: {"root", "state_init", "state_inspect", "state_dispatch",
                                    "state_record", "state_user_event", "state_repair_log"},
                "devflow-requirement": {"fetch"}, "devflow-development": {"git_prepare_branch"},
                "devflow-code-review": {"report", "review_git_snapshot"}, "devflow-delivery": {"api_inspect", "api_merge"},
            }
            if name != installer.PRIMARY:
                allowed.setdefault(name, set()).add("kb_read")
            self.assertEqual({line.strip().split(":")[0][8:] for line in header.splitlines()
                              if line.startswith("  devflow_") and line.endswith(": allow")},
                             allowed.get(name, set()))
            if name == "devflow-delivery":
                self.assertIn('"git commit -m *": ask', header)
                for prefix in ("story_", "bugfix_"):
                    self.assertIn(f'"git push --no-follow-tags * *:refs/heads/{prefix}*": ask', header)
                self.assertIn('"git push * HEAD:refs/heads/*": deny', header)
                for source in ("+*", ""):
                    rule = f'"git push * {source}:refs/heads/*": deny'
                    self.assertIn(rule, header)
                    self.assertGreater(header.index(rule), header.rindex('"git push --no-follow-tags'))
                for option in ("--force", "--all", "--mirror", "--delete"):
                    self.assertIn(f'"git push *{option}*": deny', header)
            if name == "devflow-development":
                self.assertIn(self.work.as_posix() + '/*": deny', header)

    def test_large_skill_inventory(self):
        listing = [{"name": "example", "content": "知识" * 30000}]

        def emit(*args, stdout, **kwargs):
            stdout.write(json.dumps(listing, ensure_ascii=False).encode())
            return Namespace(returncode=0)

        with patch.object(installer.shutil, "which", return_value="opencode"), \
                patch.object(installer.subprocess, "run", side_effect=emit):
            self.assertEqual(json.loads(installer.cli("debug", "skill")), listing)

    def test_knowledge_binding_and_update(self):
        kb = self.base / "企业 知识库"
        (kb / "components").mkdir(parents=True)
        for folder in (kb, kb / "components"):
            (folder / "INDEX.md").write_text("# 测试", encoding="utf-8")
        self.assertIsNone(installer.select_knowledge(self.cfg, None))
        bound = installer.select_knowledge(self.cfg, str(kb))
        files = installer.payload(self.cfg, knowledge=bound)
        self.assertFalse(any(p.name == "INDEX.md" for p in files))
        for name in installer.AGENTS:
            role = files[Path("agents") / (name + ".md")].decode()
            header, body = role.split("\n---\n", 1)
            enabled = name != installer.PRIMARY
            self.assertNotIn("__DEVFLOW_KNOWLEDGE__", role)
            self.assertEqual("devflow-tongban-knowledge: allow" in header, enabled)
            self.assertEqual("devflow-tongban-knowledge" in body, enabled)
            self.assertNotIn(kb.as_posix(), body)
            self.assertEqual("devflow_kb_read: allow" in header, enabled)
            self.assertEqual("devflow_kb_read" in body, enabled)
            self.assertNotIn(kb.as_posix() + '/*": allow', header)
            self.assertNotIn(kb.as_posix() + '/*.md": allow', header)
            for permission in ("external_directory", "read", "edit"):
                if f"\n  {permission}: deny" not in header:
                    section = header.split(f"\n  {permission}:\n")[1].replace("\n    ", "\n").split("\n  ", 1)[0]
                    self.assertIn(kb.as_posix() + '/*": deny', section)
                    if permission == "external_directory":
                        self.assertIn(kb.parent.as_posix() + '/?": deny', section)
                        self.assertFalse(fnmatchcase(self.work.as_posix() + "/*", kb.parent.as_posix() + "/?"))
        self.assertEqual(json.loads(files[Path("scripts/devflow-tools.json")])["knowledge"], str(kb))
        original = installer.payload(self.cfg)
        installer.sync_files(self.cfg, original, lambda: None)
        installer.sync_files(self.cfg, files, lambda: None, update=True, knowledge=bound)
        saved = installer.select_knowledge(self.cfg, None)
        self.assertEqual(saved, kb)
        self.assertEqual(installer.payload(self.cfg, knowledge=saved), files)
        self.assertIsNone(installer.select_knowledge(self.cfg, ""))
        installer.sync_files(self.cfg, original, lambda: None, update=True)
        self.assertIsNone(installer.select_knowledge(self.cfg, None))

    def test_knowledge_boundaries(self):
        kb = self.base / "知识库"
        kb.mkdir()
        (kb / "INDEX.md").write_text(" ", encoding="utf-8")
        for invalid in ("relative", str(self.base / "*"), str(kb), str(Path.home())):
            with self.assertRaises(ValueError):
                installer.select_knowledge(self.cfg, invalid)
        (kb / "INDEX.md").write_text("[政策](policy/index.md)", encoding="utf-8")
        self.assertEqual(installer.select_knowledge(self.cfg, str(kb)), kb)
        for conflict in (self.work, self.cfg, self.library, kb):
            with self.assertRaisesRegex(ValueError, "重叠"):
                installer.payload(self.cfg, projects=[kb], knowledge=conflict)

    def test_knowledge_read_scope(self):
        kb = PureWindowsPath(r"D:\企业 知识库")
        rules = installer.knowledge_rules(kb)
        for rel in ["INDEX.md", "policy/new/topic.md", "templates/test.md",
                    "standards/rules.md", ".git/secret.md", ".local/test.md",
                    "policy/.draft/test.md", "config.json"]:
            for sep in ("/", "\\"):
                path = (kb / rel).as_posix().replace("/", sep)
                matches = [action for pattern, action in rules if fnmatchcase(path, pattern)]
                self.assertEqual(matches[-1], "deny")

    def test_kb_paths_encoding_and_limits(self):
        kb = self.base / "知识"
        area = kb / "业务"
        area.mkdir(parents=True)
        page = area / "说明.md"
        page.write_bytes(("中" * 4000 + "\n" + "文" * 2000).encode())
        (kb / "INDEX.md").write_bytes(b"index")
        installer.sync_files(self.cfg, installer.payload(self.cfg, knowledge=kb), lambda: None, knowledge=kb)
        with patch.object(helper, "__file__", str(self.cfg / "scripts/devflow_workspace.py")):
            def read(path, offset=1, limit=200):
                return helper.read_knowledge(dict(rel_path=path, offset=offset, limit=limit))
            for path in ("", ".", "../INDEX.md", "业务/../INDEX.md", "/INDEX.md", "D:/INDEX.md",
                         r"\\server\share\INDEX.md", "业务//说明.md", "业务/./说明.md", "业务\\说明.md",
                         ".git/a.md", "业务/.hidden.md", "业务/.local/a.md", "业务/templates/a.md",
                         "STANDARDS/a.md", "NUL.md", "INDEX.md:file.md", "a.json", "config.yaml"):
                with self.subTest(path=path), self.assertRaisesRegex(ValueError, "KB_INVALID_PATH"):
                    read(path)
            for off, lim in [(0, 1), (True, 1), (1, 0), (1, 201), (2, 1.5)]:
                with self.assertRaisesRegex(ValueError, "KB_INVALID_RANGE"):
                    read("INDEX.md", off, lim)
            first = read("业务/说明.md")
            self.assertEqual(first["next_offset"], 2)
            self.assertEqual(first["content"] + read("业务/说明.md", 2)["content"], page.read_text(encoding="utf-8"))
            with self.assertRaisesRegex(ValueError, "KB_NOT_FOUND"):
                read("不存在.md")
            page.write_bytes(b"\xff")
            with self.assertRaisesRegex(ValueError, "KB_INVALID_ENCODING"):
                read("业务/说明.md")
            page.write_bytes(b"x"*16385)
            with self.assertRaisesRegex(ValueError, "KB_LINE_TOO_LONG"):
                read("业务/说明.md")
            try:
                (kb / "alias").symlink_to(area, target_is_directory=True)
                (kb / "link.md").symlink_to(kb / "INDEX.md")
                (kb / "outside").symlink_to(self.base, target_is_directory=True)
            except OSError as exc:
                self.skipTest(str(exc))
            for path in ("alias/说明.md", "link.md", "outside/INDEX.md"):
                with self.assertRaisesRegex(ValueError, "KB_INVALID_PATH"):
                    read(path)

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
            self.assertTrue(0 < run.call_args.kwargs["timeout"] <= 180)
            self.assertEqual(run.call_args.args[0][-4:], ["--story-id", "77914", "--attachment-dir",
                                                         str(task / "01-requirement")])
            args.action = "report"
            helper.run_tool(args)
            self.assertTrue(0 < run.call_args.kwargs["timeout"] <= 60)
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
