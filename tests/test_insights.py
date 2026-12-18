"""本地合成样本，不连接真实 OpenCode。"""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import insights


class InsightsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name) / "中文 路径 #1"
        self.directory.mkdir()
        self.path = self.directory / "opencode.db"
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript("""
                CREATE TABLE session(id TEXT PRIMARY KEY,parent_id TEXT,agent TEXT,title TEXT,
                                     time_created INTEGER,time_updated INTEGER);
                CREATE TABLE message(id TEXT,session_id TEXT,data TEXT);
                CREATE TABLE part(message_id TEXT,session_id TEXT,data TEXT);
            """)
            for i, (sid, parent, agent) in enumerate([
                ("root", None, "devflow-orchestrator"), ("a", "root", "design"),
                ("b", "root", "design"), ("c", "a", "review"), ("other", None, "other")
            ]):
                db.execute("INSERT INTO session VALUES (?,?,?,?,?,?)",
                           (sid, parent, agent, "私有标题77353", 1000+i, 5000+i))

            def message(sid, start, end, tokens=None):
                data = dict(role="assistant", modelID="test<script>", time=dict(created=start, completed=end),
                            tokens=tokens)
                db.execute("INSERT INTO message VALUES (?,?,?)", (sid, sid, json.dumps(data)))

            def tool(sid, name, start, end, child=None, **params):
                state = dict(time=dict(start=start, end=end), metadata=dict(sessionId=child),
                             status="completed", input=params, output="工具正文不可见")
                db.execute("INSERT INTO part VALUES (?,?,?)", (sid, sid, json.dumps(dict(tool=name, state=state, type="tool"))))

            message("root", 1000, 5000, dict(input=30, output=5, reasoning=3, cache=dict(read=60, write=10)))
            message("a", 1200, 3200)
            message("b", 1500, 3500)
            message("c", 1500, 1600)
            message("other", 1000, 9000)
            tool("root", "task", 1200, 3200, "a")
            tool("root", "task", 1500, 3500, "b")
            tool("root", "question", 3600, 3800)
            tool("root", "task", 4000, 4300, "a", task_id="a")
            tool("a", "task", 1500, 1600, "c")
            for sid in ["a", "a", "b"]:
                tool(sid, "read", 1800, 1900, filePath="/不可展示的路径")
            db.commit()

    def test_intervals_and_reuse(self):
        with closing(insights.connect(self.path)) as db:
            insights.check_schema(db)
            self.assertEqual(len(insights.sessions(db, 10, True, "77353")), 1)
            data = insights.analyze(db, "root")
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("CREATE TABLE blocked(n)")
        self.assertEqual(data["children"], 3)
        self.assertEqual(data["active"], 4000)
        self.assertEqual(data["questions"], 200)
        self.assertEqual(data["agents"]["devflow-orchestrator"]["own"], 1200)
        self.assertEqual(data["agents"]["design"]["own"], 2300)
        self.assertEqual(data["agents"]["design"]["repeat"], 1)
        self.assertEqual(data["calls"][-1][3], "复用")
        self.assertNotIn("other", data["agents"])
        self.assertEqual(data["agents"]["design"]["samples"], 0)
        self.assertIn("60.0%", insights.render(data))

    def run_cli(self, *args):
        return subprocess.run([sys.executable, "-I", "-B", str(ROOT / "insights.py"),
                               "--db", str(self.path), *args], capture_output=True)

    def test_html_private_and_no_overwrite(self):
        out = self.directory / "报告.html"
        args = ("--session", "root", "--output", str(out))
        run = self.run_cli(*args)
        self.assertEqual(run.returncode, 0, run.stderr)
        text = out.read_text(encoding="utf-8")
        for hidden in ("私有标题", "工具正文", "不可展示的路径", "<script>"):
            self.assertNotIn(hidden, text)
        self.assertIn("test&lt;script&gt;", text)
        self.assertNotEqual(self.run_cli(*args).returncode, 0)
        self.assertEqual(text, out.read_text(encoding="utf-8"))
        self.assertNotIn("私有标题".encode(), self.run_cli("--list").stdout)

    def test_incomplete_history(self):
        with closing(sqlite3.connect(self.path)) as db:
            missing = dict(role="assistant", time=dict(created=5001))
            db.execute("INSERT INTO message VALUES ('incomplete','root',?)", (json.dumps(missing),))
            db.commit()
        with closing(insights.connect(self.path)) as db:
            data = insights.analyze(db, "root")
            self.assertTrue(data["warnings"])
            self.assertEqual(data["active"], 4000)

    def test_unavailable(self):
        self.assertNotEqual(self.run_cli("--session", "missing").returncode, 0)
        self.path = self.directory / "不存在.db"
        self.assertNotEqual(self.run_cli("--list").returncode, 0)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
