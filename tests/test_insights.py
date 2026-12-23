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

    def test_yaml_timing_and_diagnostics(self):
        with closing(sqlite3.connect(self.path)) as db:
            for mid, start in [("only", 6000), ("mixed", 7000)]:
                data = dict(role="assistant", time=dict(created=start, completed=start+1000))
                db.execute("INSERT INTO message VALUES (?, 'root', ?)", (mid, json.dumps(data)))

            def add(mid, name, start, end, path=None, error=None, code=None):
                state = dict(status="error" if error else "completed", time=dict(start=start, end=end),
                             input=dict(filePath=path, command="私有命令"), metadata=dict(exit=code),
                             error=error, output="私有输出")
                payload = dict(type="tool", tool=name, state=state)
                db.execute("INSERT INTO part VALUES (?, 'root', ?)", (mid, json.dumps(payload)))

            path = r"D:\私有目录\TASK.yaml"
            add("only", "edit", 6100, 6300, path)
            add("only", "edit", 6150, 6400, path, error="Permission denied: 私有错误")
            add("mixed", "write", 7200, 7300, "/tmp/task.yaml")
            add("mixed", "read", 7300, 7400, path)
            add("mixed", "edit", 7400, 7500, "logs/flow-log.md")
            add("mixed", "edit", 7550, 7600, "UserService.java")
            add("mixed", "bash", 7600, 7700, code=1)
            add("mixed", "bash", 7700, 7999, error="command not found: 私有错误")
            db.commit()
        with closing(insights.connect(self.path)) as db:
            data = insights.analyze(db, "root")
        role = "devflow-orchestrator"
        stat = data["agents"][role]
        self.assertEqual(stat["yaml_tool_ms"], 400)
        self.assertEqual(stat["yaml_ok"], 2)
        self.assertEqual(stat["yaml_messages"], 2)
        self.assertEqual(stat["yaml_message_ms"], 2000)
        self.assertEqual(stat["yaml_only"], 1)
        self.assertEqual(stat["yaml_only_ms"], 1000)
        self.assertEqual(data["files"][role, "task.yaml"]["read"], 1)
        self.assertEqual(data["files"][role, "flow-log.md"]["edit"], 1)
        self.assertEqual(data["files"][role, "代码 / 脚本"]["edit"], 1)
        self.assertEqual(data["per_role"][role, "bash"]["errors"], 1)
        self.assertEqual(data["per_role"][role, "bash"]["nonzero"], 1)
        self.assertEqual(data["slow"][0][:4], (299, 7700, role, "bash"))
        report = insights.render(data)
        self.assertIn("命令不可用", report)
        self.assertIn("权限受限提示", report)
        self.assertNotIn("私有", report)
        self.assertNotIn("UserService", report)

    def test_state_cli_metrics_and_privacy(self):
        with closing(sqlite3.connect(self.path)) as db:
            for mid, start in [("s1", 8000), ("s2", 9000)]:
                data = dict(role="assistant", time=dict(created=start, completed=start + 1000))
                db.execute("INSERT INTO message VALUES (?, 'root', ?)", (mid, json.dumps(data)))

            def add_bash(mid, start, end, cmd, code=0):
                state = dict(status="completed", time=dict(start=start, end=end),
                             input=dict(command=cmd), metadata=dict(exit=code), output="机密输出")
                payload = dict(type="tool", tool="bash", state=state)
                db.execute("INSERT INTO part VALUES (?, 'root', ?)", (mid, json.dumps(payload)))

            add_bash("s1", 8100, 8250, 'python3 -I -B -X utf8 "/cfg/scripts/devflow_workspace.py" state inspect "/secret/72474"', 0)
            add_bash("s2", 9100, 9300, 'python3 -I -B -X utf8 "/cfg/scripts/devflow_workspace.py" state dispatch "/secret/72474" <<\'EOF\'\n{"secret":"abc"}\nEOF', 0)
            add_bash("s2", 9300, 9400, 'python3 -I -B -X utf8 "/cfg/scripts/devflow_workspace.py" state record "/secret/72474"', 3)
            for op, status in [("inspect", "completed"), ("user_event", "completed"), ("record", "error")]:
                data = dict(type="tool", tool="devflow_state_" + op,
                            state=dict(status=status, time=dict(start=9410, end=9440),
                                       input=dict(payload={"question": "机密问题"})))
                db.execute("INSERT INTO part VALUES ('s2', 'root', ?)", (json.dumps(data),))
            db.commit()
        with closing(insights.connect(self.path)) as db:
            data = insights.analyze(db, "root")
        stat = data["agents"]["devflow-orchestrator"]
        self.assertEqual(stat["state_calls"], 6)
        self.assertEqual(stat["state_inspect"], 2)
        self.assertEqual(stat["state_writes"], 4)
        self.assertEqual(stat["state_ok"], 2)
        self.assertEqual(stat["state_messages"], 2)
        self.assertEqual(stat["state_only"], 2)
        report = insights.render(data)
        self.assertIn("状态脚本调用", report)
        self.assertIn("状态退出码 3（版本冲突）", report)
        self.assertNotIn("/secret/72474", report)
        self.assertNotIn("机密输出", report)
        self.assertNotIn("机密问题", report)

    def test_structured_exit_codes_exact_private_and_counted_once(self):
        with closing(sqlite3.connect(self.path)) as db:
            def add(name, error, status="error"):
                data = dict(type="tool", tool=name, state=dict(status=status, error=error,
                    input=dict(payload={"token": "密钥正文"}), metadata=dict(exit=5), output="机密输出"))
                db.execute("INSERT INTO part VALUES ('root','root',?)", (json.dumps(data),))
            for n, op in enumerate(("init", "inspect", "record", "dispatch", "repair_log", "user_event"), 1):
                prefix = "Error: " if n % 2 else ""
                add("devflow_state_" + op, f"{prefix}DevFlow exit={n}: timeout /隐私路径/ token=不展示")
            for name in ("devflow_state_unknown", "devflow_report", "devflow_kb_read", "read", "devflow_root"):
                add(name, "DevFlow exit=2: timeout")
            add("devflow_state_record", "正文 DevFlow exit=4: timeout")
            add("devflow_state_record", "DevFlow exit=20: timeout")
            add("devflow_state_record", "DevFlow exit=3: timeout", "completed")
            db.commit()
        with closing(insights.connect(self.path)) as db:
            data = insights.analyze(db, "root")
        issues = data["issues"]
        self.assertEqual(sum(issues.values()), 13)
        self.assertEqual(sum(n for k, n in issues.items() if k[-1] == "超时提示"), 7)
        for code in range(1, 7):
            self.assertEqual(sum(n for k, n in issues.items() if k[-1] == insights.STATE_EXIT_LABELS[code]), 1)
        stats = data["agents"]["devflow-orchestrator"]
        self.assertEqual((stats["state_calls"], stats["state_ok"], stats["root_calls"]), (9, 1, 1))
        report = insights.render(data)
        for secret in ("不展示", "隐私路径", "密钥正文", "机密输出", "DevFlow exit="):
            self.assertNotIn(secret, report)

    def test_unavailable(self):
        self.assertNotEqual(self.run_cli("--session", "missing").returncode, 0)
        self.path = self.directory / "不存在.db"
        self.assertNotEqual(self.run_cli("--list").returncode, 0)
        self.assertFalse(self.path.exists())

    def test_round_tokens_search_scope_git_and_api_privacy(self):
        db_path = self.directory / "extended.db"
        with closing(sqlite3.connect(db_path)) as db:
            db.executescript("""
                CREATE TABLE session(id TEXT PRIMARY KEY,parent_id TEXT,agent TEXT,title TEXT,
                                     directory TEXT,time_created INTEGER,time_updated INTEGER);
                CREATE TABLE message(id TEXT,session_id TEXT,data TEXT);
                CREATE TABLE part(message_id TEXT,session_id TEXT,data TEXT);
            """)
            db.execute("INSERT INTO session VALUES ('root',NULL,'devflow-orchestrator','隐私标题','D:\\\\IdeaProjects\\\\repo-a',1000,9000)")
            db.execute("INSERT INTO session VALUES ('des','root','devflow-design','子标题','D:\\\\IdeaProjects\\\\repo-a',1100,8000)")
            db.execute("INSERT INTO session VALUES ('dev','root','devflow-development','子标题','D:\\\\IdeaProjects\\\\repo-a',5000,8500)")

            def msg(mid, sid, agent, s, e, inp=0, cache=0, out=0):
                data = dict(role="assistant", agent=agent, modelID="m",
                            time=dict(created=s, completed=e),
                            tokens=dict(input=inp, output=out, reasoning=0, cache=dict(read=cache, write=0)))
                db.execute("INSERT INTO message VALUES (?,?,?)", (mid, sid, json.dumps(data)))

            def part(mid, sid, tool, s, e, inp, child=None, status="completed", code=None):
                st = dict(status=status, time=dict(start=s, end=e), input=inp,
                          metadata=dict(sessionId=child, exit=code), output="机密正文")
                db.execute("INSERT INTO part VALUES (?,?,?)", (mid, sid, json.dumps(dict(type="tool", tool=tool, state=st))))

            msg("m_root", "root", "devflow-orchestrator", 1000, 9000, 100, 200, 50)
            # 同一设计子会话两轮非重叠派发 + 一条区间外未归因消息
            part("m_root", "root", "task", 1100, 2000, dict(subagent_type="devflow-design"), child="des")
            part("m_root", "root", "task", 3000, 4000, dict(subagent_type="devflow-design"), child="des")
            part("m_root", "root", "task", 5000, 6000, dict(subagent_type="devflow-development"), child="dev")
            part("m_root", "root", "devflow_state_record", 7000, 7100,
                 dict(payload=dict(agent="devflow-delivery", result=dict(api_docs_status="not_applicable"))))
            # P2-02：失败的 record 不得计为 not_applicable
            part("m_root", "root", "devflow_state_record", 7200, 7300,
                 dict(payload=dict(agent="devflow-delivery", result=dict(api_docs_status="not_applicable"))),
                 status="error")
            msg("d1", "des", "devflow-design", 1200, 1900, 500, 1000, 80)
            msg("d2", "des", "devflow-design", 3100, 3900, 700, 4000, 90)
            # P2-01：跨轮消息（结束于 3500 超出第一轮 2000）必须归入未归因，不计入第一轮
            msg("d_span", "des", "devflow-design", 1500, 3500, 9876, 111, 22)
            msg("d_out", "des", "devflow-design", 4500, 4600, 999, 888, 77)
            part("d1", "des", "grep", 1300, 1400, dict(path=r"D:\IdeaProjects\repo-a\src", pattern="SECRET_KEY"))
            part("d1", "des", "grep", 1450, 1550, dict(path=r"D:\IdeaProjects\other-secret-repo", pattern="SECRET_KEY"))
            part("d2", "des", "glob", 3200, 3300, dict(path=r"D:\devflow\78155\02-design", pattern="*.md"))
            part("d2", "des", "glob", 3350, 3400, dict(pattern="*.java"))
            msg("v1", "dev", "devflow-development", 5100, 5900, 300, 600, 40)
            part("v1", "dev", "devflow_git_prepare_branch", 5200, 5400, dict(repository_name="secret_repo"))
            part("v1", "dev", "bash", 5500, 5600, dict(command="git status --porcelain"), code=0)
            part("v1", "dev", "bash", 5650, 5750, dict(command="git push origin story_secret_branch"), code=1)
            db.commit()

        with closing(insights.connect(db_path)) as db:
            data = insights.analyze(db, "root")
        des_calls = [c for c in data["calls"] if c[2] == "devflow-design"]
        self.assertEqual(len(des_calls), 2)
        self.assertEqual((des_calls[0][6], des_calls[0][7], des_calls[0][8]), (2, 500, 1000))
        self.assertEqual((des_calls[1][6], des_calls[1][7], des_calls[1][8]), (2, 700, 4000))
        self.assertEqual(data["unattributed"]["messages"], 2)
        self.assertEqual(data["search_scopes"]["devflow-design", "grep", "当前启动仓"]["calls"], 1)
        self.assertEqual(data["search_scopes"]["devflow-design", "grep", "其他工程目录"]["calls"], 1)
        self.assertEqual(data["search_scopes"]["devflow-design", "glob", "任务工作区"]["calls"], 1)
        self.assertEqual(data["search_scopes"]["devflow-design", "glob", "默认目录（未指定）"]["calls"], 1)
        self.assertEqual(data["git_ops"]["devflow-development", "安全建分支工具"]["calls"], 1)
        self.assertEqual(data["git_ops"]["devflow-development", "只读查询"]["calls"], 1)
        self.assertEqual(data["git_ops"]["devflow-development", "推送"]["nonzero"], 1)
        self.assertEqual(data["api_outcomes"]["not_applicable"], 1)
        html = insights.render(data)
        self.assertIn("搜索范围分布", html)
        self.assertIn("Git 操作分类", html)
        self.assertIn("安全建分支工具", html)
        for leak in ("SECRET_KEY", "other-secret-repo", "secret_repo", "story_secret_branch", "机密正文", "隐私标题"):
            self.assertNotIn(leak, html)


if __name__ == "__main__":
    unittest.main()
