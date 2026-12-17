"""隔离回归：不写真实 OpenCode 配置或 Windows 用户变量。"""
import importlib.util
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("installer", KIT / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
import devflow_workspace as helper


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.cfg = self.base / "全局 配置"
        self.work = self.base / "需求 工作区"
        self.work.mkdir()
        env = patch.dict(os.environ, {"DEVFLOW_WORKSPACE": str(self.work)})
        env.start()
        self.addCleanup(env.stop)

    def test_payload(self):
        files = installer.payload(self.cfg)
        self.assertEqual(sum(p.name == "SKILL.md" for p in files), 7)
        self.assertEqual(sum(p.parts[0] == "agents" for p in files), 6)
        agent = files[Path("agents/devflow-orchestrator.md")].decode()
        self.assertNotIn("__DEVFLOW_COMMAND__", agent)
        self.assertIn(installer.helper_command(self.cfg) + " root", agent)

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
