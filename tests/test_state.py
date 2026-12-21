"""DevFlow 确定性状态机隔离测试（覆盖完整流程、锁、幂等、掉电补日志与异常退出码）。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

KIT = Path(__file__).resolve().parents[1]
SCRIPT = KIT / "opencode/scripts/devflow_workspace.py"


class StateMachineTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.work = self.base / "需求 工作区"
        self.work.mkdir()

    def run_state(self, subcmd, workspace=None, payload=None, expect_code=0):
        cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT), "state", subcmd]
        if workspace is not None:
            cmd.append(str(workspace))
        raw_in = json.dumps(payload, ensure_ascii=False) if payload is not None else None
        env = {**os.environ, "DEVFLOW_WORKSPACE": str(self.work)}
        proc = subprocess.run(cmd, input=raw_in, capture_output=True, encoding="utf-8", env=env)
        self.assertEqual(
            proc.returncode, expect_code,
            f"subcmd={subcmd} rc={proc.returncode} stdout={proc.stdout} stderr={proc.stderr}",
        )
        stream = proc.stdout if expect_code == 0 else proc.stderr
        return json.loads(stream)

    def test_full_mixed_walkthrough_20_calls(self):
        # 1. init + initial_dispatch requirement (仅编号，先建 .pending-72474)
        r1 = self.run_state("init", payload={
            "source_type": "zentao",
            "source_reference": "https://zentao.local/story-72474",
            "requirement_id": "72474",
            "initial_dispatch": {"agent": "devflow-requirement", "action": "extract"},
        })
        ws = Path(r1["workspace"])
        self.assertEqual(ws.name, ".pending-72474")
        self.assertEqual(r1["revision"], 1)
        self.assertEqual(r1["current_stage"], "REQUIREMENT_RUNNING")

        # 2. record requirement -> 自动 finalize 改名并同步内部路径
        req_doc = ws / "01-requirement/需求说明文档.md"
        req_doc.parent.mkdir(parents=True)
        req_doc.write_text("# 需求说明\n判重功能", encoding="utf-8")
        r2 = self.run_state("record", ws, {
            "expected_revision": 1,
            "execution_id": r1["execution_id"],
            "agent": "devflow-requirement",
            "outer_task_id": "ses_req_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "requirement_title": "待审核 判重:功能",
                "summary": "提取完成",
                "document": str(req_doc),
                "attachments": [],
                "open_questions": ["阈值默认多少？"],
                "read_limits": ["附件第 2 页无法读取"],
                "reason": None,
            },
        })
        self.assertTrue(r2["finalized"])
        ws = Path(r2["workspace"])
        self.assertEqual(ws.name, "72474-待审核 判重-功能")
        self.assertTrue((ws / "task.json").is_file())
        self.assertEqual(r2["revision"], 2)

        # 3. dispatch design (round 1)
        r3 = self.run_state("dispatch", ws, {
            "expected_revision": 2,
            "agent": "devflow-design",
            "action": "design",
            "scope": ["72474"],
        })
        self.assertIsNone(r3["trusted_task_id"])

        # 4. record design waiting_user (Q1)
        r4 = self.run_state("record", ws, {
            "expected_revision": 3,
            "execution_id": r3["execution_id"],
            "agent": "devflow-design",
            "outer_task_id": "ses_design_1",
            "result": {
                "status": "waiting_user",
                "requirement_id": "72474",
                "summary": "待确认阈值范围",
                "question": "阈值默认多少？",
            },
        })
        self.assertEqual(r4["status"], "waiting_user")

        # 5. dispatch design (合并用户答复 + 续用 ses_design_1)
        r5 = self.run_state("dispatch", ws, {
            "expected_revision": 4,
            "agent": "devflow-design",
            "action": "design",
            "user_event": {"type": "answer", "question": "阈值默认多少？", "answer": "默认 85%"},
        })
        self.assertEqual(r5["trusted_task_id"], "ses_design_1")
        ctx = self.run_state("inspect", ws)["requirement_context"]
        self.assertEqual(ctx["open_questions"], ["阈值默认多少？"])
        self.assertEqual(ctx["read_limits"], ["附件第 2 页无法读取"])
        self.assertEqual(ctx["answers"][0]["answer"], "默认 85%")

        # 6. record design completed (mixed: 2 repos + 1 SQL -> 自动算快照)
        design_dir = ws / "02-design"
        design_dir.mkdir(parents=True)
        design_doc = design_dir / "设计文档.md"
        design_doc.write_text("# 设计文档 v1", encoding="utf-8")
        sql_file = design_dir / "72474-192.0.2.10-example_db.sql"
        sql_file.write_text("CREATE TABLE t(id BIGINT);", encoding="utf-8")
        r6 = self.run_state("record", ws, {
            "expected_revision": 5,
            "execution_id": r5["execution_id"],
            "agent": "devflow-design",
            "outer_task_id": "ses_design_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "完成双仓与 SQL 设计",
                "change_type": "mixed",
                "repositories": [
                    {"name": "proxy-a", "path": "/tmp/proxy-a", "base_branch": "origin/master", "development_branch": "story_72474_dup"},
                    {"name": "service-b", "path": "/tmp/service-b", "base_branch": "origin/master", "development_branch": "story_72474_dup"},
                ],
                "document": str(design_doc),
                "sql_files": [str(sql_file)],
                "question": None,
                "reason": None,
            },
        })
        self.assertEqual(r6["current_stage"], "DESIGN_CONFIRMING")
        self.assertEqual(r6["design_version"], 1)

        # 未确认设计禁止直接派开发
        err = self.run_state("dispatch", ws, {
            "expected_revision": 6,
            "agent": "devflow-development",
        }, expect_code=2)
        self.assertEqual(err["error_code"], "PRECONDITION_FAILED")

        # 若设计 SQL 被静默篡改，确认设计必须被 SNAPSHOT_MISMATCH 拦截
        sql_file.write_text("CREATE TABLE t(id INT);", encoding="utf-8")
        err = self.run_state("dispatch", ws, {
            "expected_revision": 6,
            "agent": "devflow-development",
            "user_event": {"type": "confirm_design", "instruction": "确认当前设计与 SQL"},
        }, expect_code=2)
        self.assertEqual(err["error_code"], "SNAPSHOT_MISMATCH")
        sql_file.write_text("CREATE TABLE t(id BIGINT);", encoding="utf-8")

        # 7. confirm_design + dispatch development
        r7 = self.run_state("dispatch", ws, {
            "expected_revision": 6,
            "idempotency_key": "disp-dev-1",
            "agent": "devflow-development",
            "action": "implement",
            "scope": ["proxy-a", "service-b"],
            "user_event": {"type": "confirm_design", "instruction": "我已核查并确认当前设计文档及 SQL"},
        })
        self.assertTrue(r7["design_confirmed"])
        # 幂等重放不升版本
        r7_replay = self.run_state("dispatch", ws, {
            "expected_revision": 6,
            "idempotency_key": "disp-dev-1",
            "agent": "devflow-development",
            "action": "implement",
            "scope": ["proxy-a", "service-b"],
            "user_event": {"type": "confirm_design", "instruction": "我已核查并确认当前设计文档及 SQL"},
        })
        self.assertFalse(r7_replay["changed"])
        self.assertTrue(r7_replay["replayed"])
        self.assertEqual(r7_replay["revision"], 7)

        # 8. record development ready
        r8 = self.run_state("record", ws, {
            "expected_revision": 7,
            "execution_id": r7["execution_id"],
            "agent": "devflow-development",
            "outer_task_id": "ses_dev_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "双仓完成",
                "ready_for_review": True,
                "repositories": [
                    {"name": "proxy-a", "status": "completed", "changed": True, "changed_this_round": True, "blockers": []},
                    {"name": "service-b", "status": "completed", "changed": True, "changed_this_round": True, "blockers": []},
                ],
            },
        })
        self.assertEqual(r8["revision"], 8)

        # 9. dispatch initial code review
        r9 = self.run_state("dispatch", ws, {
            "expected_revision": 8,
            "agent": "devflow-code-review",
            "action": "initial_review",
            "scope": ["proxy-a", "service-b", "sql"],
        })

        # 10. record review -> service-b 1 Major (初评不计返工轮次)
        rev_dir = ws / "03-review"
        rev_dir.mkdir(parents=True)
        rep_a = rev_dir / "proxy-a-r1.html"
        rep_b = rev_dir / "service-b-r1.html"
        rep_sql = rev_dir / "sql-r1.html"
        for p in (rep_a, rep_b, rep_sql):
            p.write_text("<html>ok</html>", encoding="utf-8")
        for reports in (
            [{"type": "sql", "report_path": str(rep_sql)}],
            [{"type": "sql", "report_path": str(rep_sql)},
             {"type": "code", "repository_name": "proxy-a", "report_path": str(rep_a)},
             {"type": "code", "repository_name": "service-b", "report_path": str(rep_a)}],
        ):
            self.run_state("record", ws, {
                "expected_revision": 9, "execution_id": r9["execution_id"],
                "agent": "devflow-code-review",
                "result": {"requirement_id": "72474", "status": "completed",
                           "review_passed": True, "reports": reports},
            }, expect_code=2)
        self.assertEqual(self.run_state("inspect", ws)["revision"], 9)
        r10 = self.run_state("record", ws, {
            "expected_revision": 9,
            "execution_id": r9["execution_id"],
            "agent": "devflow-code-review",
            "outer_task_id": "ses_rev_1",
            "result": {
                "status": "changes_requested",
                "requirement_id": "72474",
                "summary": "service-b 空指针风险",
                "review_passed": False,
                "reports": [
                    {"type": "code", "repository_name": "proxy-a", "report_path": str(rep_a)},
                    {"type": "code", "repository_name": "service-b", "report_path": str(rep_b)},
                    {"type": "sql", "repository_name": None, "report_path": str(rep_sql)},
                ],
                "findings": [
                    {"root_cause_id": "rc-npe", "scope": "service-b", "severity": "Major", "state": "new", "owner": "devflow-development"}
                ],
            },
        })
        self.assertEqual(r10["rework_limit_reached"], [])

        # 11 & 12. rework dev service-b
        r11 = self.run_state("dispatch", ws, {
            "expected_revision": 10,
            "agent": "devflow-development",
            "action": "rework",
            "scope": ["service-b"],
        })
        self.assertEqual(r11["trusted_task_id"], "ses_dev_1")
        r12 = self.run_state("record", ws, {
            "expected_revision": 11,
            "execution_id": r11["execution_id"],
            "agent": "devflow-development",
            "outer_task_id": "ses_dev_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "已修复空指针",
                "ready_for_review": True,
                "repositories": [
                    {"name": "proxy-a", "status": "completed", "changed": True, "changed_this_round": False, "blockers": []},
                    {"name": "service-b", "status": "completed", "changed": True, "changed_this_round": True, "blockers": []},
                ],
            },
        })
        self.assertEqual(r12["revision"], 12)

        # 13 & 14. re-review pass
        r13 = self.run_state("dispatch", ws, {
            "expected_revision": 12,
            "agent": "devflow-code-review",
            "action": "re_review",
            "scope": ["service-b"],
        })
        self.assertEqual(r13["trusted_task_id"], "ses_rev_1")
        rep_b2 = rev_dir / "service-b-r2.html"
        rep_b2.write_text("<html>pass</html>", encoding="utf-8")
        self.run_state("record", ws, {
            "expected_revision": 13, "execution_id": r13["execution_id"],
            "agent": "devflow-code-review",
            "result": {"requirement_id": "72474", "status": "completed",
                       "review_passed": True, "reports": [
                           {"type": "code", "repository_name": "proxy-a", "report_path": str(rep_a), "reused": True},
                           {"type": "code", "repository_name": "service-b", "report_path": str(rep_b), "reused": True},
                           {"type": "sql", "report_path": str(rep_sql), "reused": True},
                       ]},
        }, expect_code=2)
        r14 = self.run_state("record", ws, {
            "expected_revision": 13,
            "execution_id": r13["execution_id"],
            "agent": "devflow-code-review",
            "outer_task_id": "ses_rev_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "全部通过",
                "review_passed": True,
                "reports": [
                    {"type": "code", "repository_name": "proxy-a", "report_path": str(rep_a), "reused": True},
                    {"type": "code", "repository_name": "service-b", "report_path": str(rep_b2), "reused": False},
                    {"type": "sql", "repository_name": None, "report_path": str(rep_sql), "reused": True},
                ],
                "findings": [
                    {"root_cause_id": "rc-npe", "scope": "service-b", "severity": "Major", "state": "resolved"}
                ],
            },
        })
        self.assertEqual(r14["revision"], 14)
        self.assertCountEqual(self.run_state("inspect", ws)["current_review_reports"],
                              list(map(str, (rep_a, rep_b2, rep_sql))))

        # 15 & 16. delivery [api_docs, collect] -> WAITING_COMMIT
        r15 = self.run_state("dispatch", ws, {
            "expected_revision": 14,
            "agent": "devflow-delivery",
            "actions": ["api_docs", "collect"],
        })
        api_doc = ws / "04-delivery/接口文档.md"
        api_doc.parent.mkdir(parents=True)
        api_bytes = "# 接口文档\nPOST /api/dup".encode("utf-8")
        api_doc.write_bytes(api_bytes)
        r16 = self.run_state("record", ws, {
            "expected_revision": 15,
            "execution_id": r15["execution_id"],
            "agent": "devflow-delivery",
            "outer_task_id": "ses_del_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "actions": ["api_docs", "collect"],
                "summary": "文档与汇总完成",
                "api_docs_status": "completed",
                "api_merge": {"count": 1, "output_sha256": sha256(api_bytes).hexdigest(), "interfaces": []},
                "collect_status": "completed",
                "artifacts": {"api_document": str(api_doc)},
                "repositories": [],
                "blockers": [],
            },
        })
        self.assertEqual(r16["current_stage"], "WAITING_COMMIT")

        # 无授权拦截 Git
        err = self.run_state("dispatch", ws, {
            "expected_revision": 16,
            "agent": "devflow-delivery",
            "actions": ["commit", "push"],
            "scope": ["proxy-a", "service-b"],
        }, expect_code=2)
        self.assertEqual(err["error_code"], "PRECONDITION_FAILED")

        # 17 & 18. delivery [commit, push] -> A 推成、B 提成推败
        r17 = self.run_state("dispatch", ws, {
            "expected_revision": 16,
            "agent": "devflow-delivery",
            "actions": ["commit", "push"],
            "scope": ["proxy-a", "service-b"],
            "authorization": {"instruction": "提交代码", "actions": ["commit", "push"]},
        })
        # 在途 Git 期间 inspect 必须标出 side_effect_unknown=True
        mid_inspect = self.run_state("inspect", ws)
        self.assertTrue(mid_inspect["in_flight_unclosed"])
        self.assertTrue(mid_inspect["side_effect_unknown"])

        r18 = self.run_state("record", ws, {
            "expected_revision": 17,
            "execution_id": r17["execution_id"],
            "agent": "devflow-delivery",
            "outer_task_id": "ses_del_1",
            "result": {
                "status": "partial",
                "requirement_id": "72474",
                "actions": ["commit", "push"],
                "summary": "proxy-a 已推送，service-b 推送失败",
                "repositories": [
                    {"name": "proxy-a", "commit_hash": "aaa111", "commit_status": "completed", "push_status": "completed", "pushed_head": "aaa111"},
                    {"name": "service-b", "commit_hash": "bbb222", "commit_status": "completed", "push_status": "failed", "retry_from": "push"},
                ],
                "blockers": [{"object": "service-b", "retry_from": "push"}],
            },
        })
        self.assertEqual(r18["current_stage"], "WAITING_COMMIT")

        # 19 & 20. 只重试 B 推送 -> COMPLETED，且保留既有 api_merge
        r19 = self.run_state("dispatch", ws, {
            "expected_revision": 18,
            "agent": "devflow-delivery",
            "actions": ["push"],
            "scope": ["service-b"],
            "authorization": {"instruction": "只重试 service-b 推送", "actions": ["push"]},
        })
        r20 = self.run_state("record", ws, {
            "expected_revision": 19,
            "execution_id": r19["execution_id"],
            "agent": "devflow-delivery",
            "outer_task_id": "ses_del_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "actions": ["push"],
                "summary": "service-b 推送成功",
                "repositories": [
                    {"name": "service-b", "commit_hash": "bbb222", "push_status": "completed", "pushed_head": "bbb222"},
                ],
                "blockers": [],
            },
        })
        self.assertEqual(r20["current_stage"], "COMPLETED")
        self.assertEqual(r20["status"], "completed")
        self.assertEqual(r20["revision"], 20)
        final_state = self.run_state("inspect", ws)
        self.assertIsNotNone(final_state["delivery_state"]["api_merge"])
        self.assertEqual(final_state["repo_state"]["proxy-a"]["pushed_head"], "aaa111")
        self.assertEqual(final_state["repo_state"]["service-b"]["pushed_head"], "bbb222")

    def test_sql_only_and_rework_limit(self):
        r1 = self.run_state("init", payload={
            "source_type": "natural_language",
            "source_reference": "仅建表",
            "requirement_title": "纯SQL任务",
        })
        ws = Path(r1["workspace"])
        self.assertTrue(r1["requirement_id"].startswith("local-"))
        self.assertIsNone(r1["zentao_id"])

        d1 = self.run_state("dispatch", ws, {"expected_revision": 1, "agent": "devflow-design"})
        ddir = ws / "02-design"
        ddir.mkdir()
        doc = ddir / "设计文档.md"
        doc.write_text("# SQL 设计", encoding="utf-8")
        sql = ddir / f"{r1['requirement_id']}-192.0.2.10-demo.sql"
        sql.write_text("ALTER TABLE a ADD COLUMN b INT;", encoding="utf-8")
        self.run_state("record", ws, {
            "expected_revision": 2,
            "execution_id": d1["execution_id"],
            "agent": "devflow-design",
            "result": {
                "status": "completed",
                "requirement_id": r1["requirement_id"],
                "summary": "纯 SQL",
                "change_type": "sql_only",
                "repositories": [],
                "document": str(doc),
                "sql_files": [str(sql)],
            },
        })
        # sql_only 禁止派发开发
        self.run_state("dispatch", ws, {
            "expected_revision": 3,
            "agent": "devflow-development",
            "user_event": {"type": "confirm_design", "instruction": "确认设计"},
        }, expect_code=2)

        # 允许直接派发评审
        rev1 = self.run_state("dispatch", ws, {
            "expected_revision": 3,
            "agent": "devflow-code-review",
            "action": "re_review",
            "user_event": {"type": "confirm_design", "instruction": "确认 SQL 设计"},
        })
        rdir = ws / "03-review"
        rdir.mkdir()
        rep = rdir / "sql.html"
        rep.write_text("<html>sql</html>", encoding="utf-8")
        # 同一轮重复位置仅计一次；连续两次复评未解才触发上限
        rec1 = self.run_state("record", ws, {
            "expected_revision": 4,
            "execution_id": rev1["execution_id"],
            "agent": "devflow-code-review",
            "result": {
                "status": "changes_requested",
                "requirement_id": r1["requirement_id"],
                "summary": "第 1 轮复评仍未解决",
                "review_passed": False,
                "reports": [{"type": "sql", "report_path": str(rep)}],
                "findings": [{"root_cause_id": "rc-idx", "scope": "sql", "severity": "Major", "state": "unresolved"}] * 2,
            },
        })
        self.assertEqual(rec1["rework_limit_reached"], [])
        self.assertEqual(self.run_state("inspect", ws)["rework_counts"], {"sql::rc-idx": 1})
        rev2 = self.run_state("dispatch", ws, {
            "expected_revision": 5,
            "agent": "devflow-code-review",
            "action": "re_review",
        })
        rec2 = self.run_state("record", ws, {
            "expected_revision": 6,
            "execution_id": rev2["execution_id"],
            "agent": "devflow-code-review",
            "result": {
                "status": "changes_requested",
                "requirement_id": r1["requirement_id"],
                "summary": "第 2 轮复评仍未解决",
                "review_passed": False,
                "reports": [{"type": "sql", "report_path": str(rep)}],
                "findings": [{"root_cause_id": "rc-idx", "scope": "sql", "severity": "Major", "state": "unresolved"}],
            },
        })
        self.assertEqual(rec2["status"], "waiting_user")
        self.assertEqual(rec2["rework_limit_reached"], ["sql::rc-idx"])

    def test_log_auto_repair_conflict_lock_and_legacy(self):
        # 旧版 task.yaml 目录返回 exit=6
        legacy = self.work / "888-旧任务"
        legacy.mkdir()
        (legacy / "task.yaml").write_text("requirement_id: '888'\n", encoding="utf-8")
        err = self.run_state("inspect", legacy, expect_code=6)
        self.assertEqual(err["error_code"], "LEGACY_TASK_FORMAT")

        # 模拟写 task.json 后掉电（flow-log.md 落后 1 条）
        r1 = self.run_state("init", payload={
            "source_type": "markdown",
            "source_reference": "spec.md",
            "requirement_id": "901",
            "requirement_title": "故障演练",
        })
        ws = Path(r1["workspace"])
        self.run_state("user-event", ws, {"expected_revision": 1, "type": "pause", "reason": "暂停1"})
        log_path = ws / "logs/flow-log.md"
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 2)
        # 删除最后 1 行模拟 rev=2 写日志前掉电
        log_path.write_text(lines[0] + "\n", encoding="utf-8")
        insp = self.run_state("inspect", ws)
        self.assertEqual(insp["log_sync"], "lagging_by_1")

        # 下次 user-event 自动补记缺失的 1 行并返回 log_repaired=True
        r3 = self.run_state("user-event", ws, {"expected_revision": 2, "type": "pause", "reason": "暂停2"})
        self.assertTrue(r3["log_repaired"])
        self.assertIn("[recovered]", log_path.read_text(encoding="utf-8"))

        # 乐观锁冲突返回 exit=3
        err3 = self.run_state("user-event", ws, {"expected_revision": 1, "type": "stop"}, expect_code=3)
        self.assertEqual(err3["error_code"], "REVISION_CONFLICT")

        # 日志超前（M > N）触发 exit=5 硬停
        with log_path.open("a", encoding="utf-8") as f:
            f.write("- 2026-12-18T17:00:00+08:00 | [rev=99] | fake\n")
        err5 = self.run_state("inspect", ws, expect_code=5)
        self.assertEqual(err5["error_code"], "STATE_LOG_CONFLICT")

    def test_lock_conflict(self):
        r1 = self.run_state("init", payload={
            "source_type": "markdown",
            "source_reference": "lock.md",
            "requirement_id": "902",
            "requirement_title": "并发锁测试",
        })
        ws = Path(r1["workspace"])
        sys.path.insert(0, str(KIT / "opencode/scripts"))
        import devflow_state as st
        import devflow_workspace as helper
        with st.acquire_lock(self.work, "902", helper.plain):
            err = self.run_state("user-event", ws, {"expected_revision": 1, "type": "pause"}, expect_code=4)
            self.assertEqual(err["error_code"], "LOCK_CONFLICT")


if __name__ == "__main__":
    unittest.main()
