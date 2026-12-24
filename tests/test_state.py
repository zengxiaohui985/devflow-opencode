"""DevFlow 确定性状态机隔离测试（覆盖完整流程、锁、幂等、掉电补日志与异常退出码）。"""
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "opencode/scripts"))
import devflow_state as st
import devflow_workspace as work
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import install

KIT = Path(__file__).resolve().parents[1]
SCRIPT = KIT / "opencode/scripts/devflow_workspace.py"


def ready_repo(name, changed_this_round=True):
    return {
        "name": name, "path": str(Path(tempfile.gettempdir()) / name),
        "development_branch": "story_72474_dup", "current_branch": "story_72474_dup",
        "status": "completed", "changed": True, "changed_this_round": changed_this_round,
        "blockers": [],
        "validation": {
            "static_check": {"status": "passed", "evidence": "逐项核对差异"},
            "compilation": {"status": "not_run", "reason": "未授权编译"},
            "unit_test": {"status": "not_applicable", "reason": "未建立单测"},
        },
        "self_review": {k: {"status": "passed", "evidence": "已核对 " + k} for k in
                        ("requirement_coverage", "design_consistency", "code_quality", "security")},
    }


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

    def git(self, name, *args):
        return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=t@example.invalid",
                                        "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled",
                                        *args], cwd=self.base / name, encoding="utf-8").strip()

    def create_repo(self, name):
        path = self.base / name
        path.mkdir()
        self.git(name, "init", "-q", "-b", "master")
        self.git(name, "commit", "-q", "--allow-empty", "-m", "初始")
        self.git(name, "update-ref", "refs/remotes/origin/master", "HEAD")
        self.git(name, "switch", "-q", "-c", "story_72474_dup")
        (path / "业务.txt").write_text("变更", encoding="utf-8")
        self.git(name, "add", "业务.txt")
        self.git(name, "commit", "-qm", "测试变更")
        return self.git(name, "rev-parse", "HEAD")

    def render(self, ws, name=None, *, failed=False, stamp=1, stale_sql=None,
               api_contract_impact=None, api_contract_reason=""):
        cfg = self.base / "cfg"
        if not cfg.exists():
            with patch.dict(os.environ, DEVFLOW_API_DOCS=str(self.base / "API")):
                install.sync_files(cfg, install.payload(cfg, self.work), lambda: None)
        state = st.load_state(ws / "task.json")
        execution = state["in_flight"]["execution_id"]
        issue = dict(id="1", severity="Major", title="空值", description="说明", file="业务.txt",
                     line=1, evidence="位置", basis="依据", impact="影响", suggestion="处理")
        data = dict(requirement_id=state["requirement_id"], review_time=f"2026-08-21 13:00:{stamp:02d}",
                    issues=[issue] if failed else [], review_conclusion="评审不通过" if failed else "评审通过")
        if name:
            data.update(repository_name=name, development_branch="story_72474_dup")
            if api_contract_impact is not None:
                data.update(api_contract_impact=api_contract_impact, api_contract_reason=api_contract_reason)
        else:
            data.update(report_type="sql", sql_files=[dict(file=p.name, dialect="MySQL", statements=[
                dict(line=1, title="建表", sql=stale_sql or p.read_text(encoding="utf-8"), issue_ids=["1"] if failed else [])])
                for p in map(Path, state["artifacts"]["sql_files"])])
        result = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(cfg / "scripts/devflow_workspace.py"),
            "report", str(ws), "--execution-id", execution], input=json.dumps(data), capture_output=True,
            encoding="utf-8", env={**os.environ, "DEVFLOW_WORKSPACE": str(self.work)})
        if stale_sql is not None:
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("SQL 原文", result.stderr)
            return
        self.assertEqual(result.returncode, 0, result.stderr)
        return Path(result.stdout.strip())

    def test_full_mixed_walkthrough_20_calls(self):
        self.mixed_walkthrough(False)

    def test_second_round_only_service_b(self):
        self.mixed_walkthrough(True)

    def test_aborted_review_then_redevelopment_requires_fresh_docs(self):
        ws = self.mixed_walkthrough(False, stop_after_partial=True)
        old = self.run_state("inspect", ws)
        def dispatch(agent, **extra):
            return self.run_state("dispatch", ws, dict(agent=agent, scope=["service-b"],
                expected_revision=st.load_state(ws / "task.json")["revision"], **extra))

        review = dispatch("devflow-code-review")
        aborted = self.run_state("user-event", ws, dict(type="abort_in_flight", session_closed=True,
            execution_id=review["execution_id"], expected_revision=review["revision"], reason="复评断网"))
        self.run_state("user-event", ws, dict(type="verify_pending", execution_id=review["execution_id"],
            expected_revision=aborted["revision"]))
        dev = dispatch("devflow-development")
        reopened = self.run_state("inspect", ws)
        (self.base / "service-b/业务.txt").write_bytes(b"changed API")
        self.git("service-b", "commit", "-qam", "修改接口")
        head = self.git("service-b", "rev-parse", "HEAD")
        self.run_state("record", ws, dict(expected_revision=dev["revision"], agent="devflow-development",
            execution_id=dev["execution_id"], result=dict(status="completed", requirement_id="72474",
            ready_for_review=True, repositories=[dict(ready_repo(n, n == "service-b"), path=str(self.base / n))
            for n in ("proxy-a", "service-b")])))
        rev = dispatch("devflow-code-review")
        reports = [dict(type="code" if name else "sql", repository_name=name,
                        report_path=str(self.render(ws, name, stamp=3))) for name in ("proxy-a", "service-b", None)]
        self.run_state("record", ws, dict(expected_revision=rev["revision"], agent="devflow-code-review",
            execution_id=rev["execution_id"], result=dict(status="completed", requirement_id="72474",
            review_passed=True, reports=reports)))
        push = dispatch("devflow-delivery", actions=["push"], push_mode="existing_local_head",
                        authorization=dict(instruction="只推 B", actions=["push"], scope=["service-b"]))
        result = self.run_state("record", ws, dict(expected_revision=push["revision"],
            execution_id=push["execution_id"], agent="devflow-delivery", result=dict(requirement_id="72474",
            actions=["push"], status="completed", repositories=[dict(name="service-b", commit_hash=head,
            push_status="completed", pushed_head=head)])))
        self.assertNotEqual(result["current_stage"], "COMPLETED")
        self.assertIn("api_docs", result["next_action"])
        self.assertEqual(reopened["delivery_epoch"], old["delivery_epoch"] + 1)
        for key in ("api_docs_status", "collect_status"):
            self.assertEqual(reopened["delivery_state"][key], "not_requested")
        self.assertIsNone(reopened["delivery_state"]["api_merge"])
        self.assertIsNone(reopened["artifacts"]["api_document"])
        self.assertEqual(reopened["delivery_state"]["last_api_output_sha256"],
                         old["delivery_state"]["api_merge"]["output_sha256"])
        self.assertEqual(reopened["repo_state"]["proxy-a"]["pushed_head"], old["repo_state"]["proxy-a"]["pushed_head"])
        self.assertNotIn("commit_hash", reopened["repo_state"]["service-b"])
        self.assertEqual(reopened["delivery_state"]["open_blockers"], {})
        final = self.delivery(ws, ["api_docs", "collect"], dict(api_docs_status="not_applicable", collect_status="completed"))
        self.assertEqual(final["current_stage"], "COMPLETED")

    def mixed_walkthrough(self, cross_round, *, stop_after_partial=False):
        a, b = [self.create_repo(name) for name in ("proxy-a", "service-b")]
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
        self.assertEqual(r2["revision"], 3)

        # 3. dispatch design (round 1, 合并 confirm_design_scope 与需求待确认问题答复)
        req_qs = self.run_state("inspect", ws)["pending_questions"]
        r3 = self.run_state("dispatch", ws, {
            "expected_revision": 3,
            "agent": "devflow-design",
            "action": "design",
            "scope": ["72474"],
            "user_event": {
                "type": "confirm_design_scope",
                "scope_type": "mixed",
                "included_features": [{"feature_id": "F-01", "title": "判重功能"}],
                "change_repos": [{"name": "proxy-a", "path": str(self.base / "proxy-a")},
                                 {"name": "service-b", "path": str(self.base / "service-b")}],
                "answers": [{"id": q["id"], "answer": "已明确"} for q in req_qs],
            },
        })
        self.assertIsNone(r3["trusted_task_id"])

        # 4. record design waiting_user (Q1)
        r4 = self.run_state("record", ws, {
            "expected_revision": 4,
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
            "expected_revision": 5,
            "agent": "devflow-design",
            "action": "design",
            "user_event": {"type": "answer", "question": "阈值默认多少？", "answer": "默认 85%"},
        })
        self.assertEqual(r5["trusted_task_id"], "ses_design_1")
        ctx = self.run_state("inspect", ws)["requirement_context"]
        self.assertEqual(ctx["open_questions"], ["阈值默认多少？"])
        self.assertEqual(ctx["read_limits"], ["附件第 2 页无法读取"])
        self.assertEqual(ctx["answers"][-1]["answer"], "默认 85%")

        # 6. record design completed (mixed: 2 repos + 1 SQL -> 自动算快照)
        design_dir = ws / "02-design"
        design_dir.mkdir(parents=True)
        design_doc = design_dir / "设计文档.md"
        design_doc.write_text("# 设计文档 v1", encoding="utf-8")
        sql_file = design_dir / "72474-192.0.2.10-example_db.sql"
        sql_file.write_text("CREATE TABLE t(id BIGINT);", encoding="utf-8")
        r6 = self.run_state("record", ws, {
            "expected_revision": 6,
            "execution_id": r5["execution_id"],
            "agent": "devflow-design",
            "outer_task_id": "ses_design_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "完成双仓与 SQL 设计",
                "change_type": "mixed",
                "repositories": [
                    {"name": name, "path": str(self.base / name),
                     "base_branch": "origin/master", "development_branch": "story_72474_dup"}
                    for name in ("proxy-a", "service-b")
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
            "expected_revision": 7,
            "agent": "devflow-development",
        }, expect_code=2)
        self.assertEqual(err["error_code"], "PRECONDITION_FAILED")

        # 若设计 SQL 被静默篡改，确认设计必须被 SNAPSHOT_MISMATCH 拦截
        sql_file.write_text("CREATE TABLE t(id INT);", encoding="utf-8")
        err = self.run_state("dispatch", ws, {
            "expected_revision": 7,
            "agent": "devflow-development",
            "user_event": {"type": "confirm_design", "instruction": "确认当前设计与 SQL"},
        }, expect_code=2)
        self.assertEqual(err["error_code"], "SNAPSHOT_MISMATCH")
        sql_file.write_text("CREATE TABLE t(id BIGINT);", encoding="utf-8")

        # 7. confirm_design + dispatch development
        r7 = self.run_state("dispatch", ws, {
            "expected_revision": 7,
            "idempotency_key": "disp-dev-1",
            "agent": "devflow-development",
            "action": "implement",
            "scope": ["proxy-a", "service-b"],
            "user_event": {"type": "confirm_design", "instruction": "我已核查并确认当前设计文档及 SQL"},
        })
        self.assertTrue(r7["design_confirmed"])
        # 幂等重放不升版本
        r7_replay = self.run_state("dispatch", ws, {
            "expected_revision": 7,
            "idempotency_key": "disp-dev-1",
            "agent": "devflow-development",
            "action": "implement",
            "scope": ["proxy-a", "service-b"],
            "user_event": {"type": "confirm_design", "instruction": "我已核查并确认当前设计文档及 SQL"},
        })
        self.assertFalse(r7_replay["changed"])
        self.assertTrue(r7_replay["replayed"])
        self.assertEqual(r7_replay["revision"], 8)

        # 8. record development ready
        r8 = self.run_state("record", ws, {
            "expected_revision": 8,
            "execution_id": r7["execution_id"],
            "agent": "devflow-development",
            "outer_task_id": "ses_dev_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "双仓完成",
                "ready_for_review": True,
                "repositories": [
                    dict(ready_repo(n), path=str(self.base / n)) for n in ("proxy-a", "service-b")
                ],
            },
        })
        self.assertEqual(r8["revision"], 9)

        # 9. dispatch initial code review
        r9 = self.run_state("dispatch", ws, {
            "expected_revision": 9,
            "agent": "devflow-code-review",
            "action": "initial_review",
            "scope": ["proxy-a", "service-b", "sql"],
        })

        # 10. record review -> service-b 1 Major (初评不计返工轮次)
        before = (ws / "task.json").read_bytes()
        rep_a = self.render(ws, "proxy-a")
        rep_b = self.render(ws, "service-b", failed=True)
        rep_sql = self.render(ws)
        self.assertEqual((ws / "task.json").read_bytes(), before)
        receipt = ws / "03-review/.receipts" / (r9["execution_id"] + ".jsonl")
        self.assertEqual(len(receipt.read_text().splitlines()), 3)
        for reports in (
            [{"type": "sql", "report_path": str(rep_sql)}],
            [{"type": "sql", "report_path": str(rep_sql)},
             {"type": "code", "repository_name": "proxy-a", "report_path": str(rep_a)},
             {"type": "code", "repository_name": "service-b", "report_path": str(rep_a)}],
        ):
            self.run_state("record", ws, {
                "expected_revision": 10, "execution_id": r9["execution_id"],
                "agent": "devflow-code-review",
                "result": {"requirement_id": "72474", "status": "completed",
                           "review_passed": True, "reports": reports},
            }, expect_code=2)
        self.assertEqual(self.run_state("inspect", ws)["revision"], 10)
        r10 = self.run_state("record", ws, {
            "expected_revision": 10,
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
            "expected_revision": 11,
            "agent": "devflow-development",
            "action": "rework",
            "scope": ["service-b"],
        })
        self.assertEqual(r11["trusted_task_id"], "ses_dev_1")
        r12 = self.run_state("record", ws, {
            "expected_revision": 12,
            "execution_id": r11["execution_id"],
            "agent": "devflow-development",
            "outer_task_id": "ses_dev_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "summary": "已修复空指针",
                "ready_for_review": True,
                "repositories": [
                    dict(ready_repo(n, n == "service-b"), path=str(self.base / n)) for n in ("proxy-a", "service-b")
                ],
            },
        })
        self.assertEqual(r12["revision"], 13)

        # 13 & 14. re-review pass
        r13 = self.run_state("dispatch", ws, {
            "expected_revision": 13,
            "agent": "devflow-code-review",
            "action": "re_review",
            "scope": ["service-b"],
        })
        self.assertEqual(r13["trusted_task_id"], "ses_rev_1")
        rep_b2 = self.render(ws, "service-b", stamp=2)
        # 当前 HTML 全通过也不能靠漏报或改名关闭旧问题。
        for items in ([], [dict(scope="service-b", root_cause_id="renamed", state="resolved",
                                severity="Major", evidence="位置")]):
            self.run_state("record", ws, dict(expected_revision=14, execution_id=r13["execution_id"],
                agent="devflow-code-review", result=dict(requirement_id="72474", status="completed",
                review_passed=True, reports=[
                    dict(type="code", repository_name="proxy-a", report_path=str(rep_a), reused=True),
                    dict(type="code", repository_name="service-b", report_path=str(rep_b2)),
                    dict(type="sql", report_path=str(rep_sql), reused=True)], findings=items)), 2)
        self.run_state("record", ws, {
            "expected_revision": 14, "execution_id": r13["execution_id"],
            "agent": "devflow-code-review",
            "result": {"requirement_id": "72474", "status": "completed",
                       "review_passed": True, "reports": [
                           {"type": "code", "repository_name": "proxy-a", "report_path": str(rep_a), "reused": True},
                           {"type": "code", "repository_name": "service-b", "report_path": str(rep_b), "reused": True},
                           {"type": "sql", "report_path": str(rep_sql), "reused": True},
                       ]},
        }, expect_code=2)
        r14 = self.run_state("record", ws, {
            "expected_revision": 14,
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
                    {"root_cause_id": "rc-npe", "scope": "service-b", "severity": "Major", "state": "resolved", "evidence": "空值已校验"}
                ],
            },
        })
        self.assertEqual(r14["revision"], 15)
        self.assertEqual(r14["status"], "waiting_user")
        self.assertCountEqual(self.run_state("inspect", ws)["current_review_reports"],
                              list(map(str, (rep_a, rep_b2, rep_sql))))

        # 15 & 16. delivery [api_docs, collect] -> WAITING_COMMIT
        r15 = self.run_state("dispatch", ws, {
            "expected_revision": 15,
            "agent": "devflow-delivery",
            "actions": ["api_docs", "collect"],
        })
        api_doc = ws / "04-delivery/接口文档.md"
        api_doc.parent.mkdir(parents=True)
        api_bytes = "# 接口文档\nPOST /api/dup".encode("utf-8")
        api_doc.write_bytes(api_bytes)
        r16 = self.run_state("record", ws, {
            "expected_revision": 16,
            "execution_id": r15["execution_id"],
            "agent": "devflow-delivery",
            "outer_task_id": "ses_del_1",
            "result": {
                "status": "partial" if cross_round else "completed",
                "requirement_id": "72474",
                "actions": ["api_docs", "collect"],
                "summary": "接口失败" if cross_round else "文档与汇总完成",
                "api_docs_status": "failed" if cross_round else "completed",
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
            "expected_revision": 17,
            "agent": "devflow-delivery",
            "actions": ["commit", "push"],
            "scope": ["proxy-a", "service-b"],
        }, expect_code=2)
        self.assertEqual(err["error_code"], "PRECONDITION_FAILED")

        # 17 & 18. delivery [commit, push] -> A 推成、B 提成推败
        r17 = self.run_state("dispatch", ws, {
            "expected_revision": 17,
            "agent": "devflow-delivery",
            "actions": ["commit", "push"],
            "scope": ["proxy-a", "service-b"],
            "push_mode": "after_commit",
            "authorization": {"instruction": "提交代码", "actions": ["commit", "push"], "scope": ["proxy-a", "service-b"]},
        })
        # 在途 Git 期间 inspect 必须标出 side_effect_unknown=True
        mid_inspect = self.run_state("inspect", ws)
        self.assertTrue(mid_inspect["in_flight_unclosed"])
        self.assertTrue(mid_inspect["side_effect_unknown"])

        r18 = self.run_state("record", ws, {
            "expected_revision": 18,
            "execution_id": r17["execution_id"],
            "agent": "devflow-delivery",
            "outer_task_id": "ses_del_1",
            "result": {
                "status": "partial",
                "requirement_id": "72474",
                "actions": ["commit", "push"],
                "summary": "proxy-a 已推送，service-b 推送失败",
                "repositories": [
                    {"name": "proxy-a", "commit_hash": a, "commit_status": "completed", "push_status": "completed", "pushed_head": a},
                    {"name": "service-b", "commit_hash": b, "commit_status": "completed", "push_status": "failed", "retry_from": "push"},
                ],
                "blockers": [{"object": "service-b", "retry_from": "push"}],
            },
        })
        self.assertEqual(r18["current_stage"], "WAITING_COMMIT")
        if stop_after_partial:
            return ws

        # 19 & 20. 只重试 B 推送 -> COMPLETED，且保留既有 api_merge
        r19 = self.run_state("dispatch", ws, {
            "expected_revision": 19,
            "agent": "devflow-delivery",
            "actions": ["push"],
            "scope": ["service-b"],
            "push_mode": "retry_recorded",
            "authorization": {"instruction": "只重试 service-b 推送", "actions": ["push"], "scope": ["service-b"]},
        })
        r20 = self.run_state("record", ws, {
            "expected_revision": 20,
            "execution_id": r19["execution_id"],
            "agent": "devflow-delivery",
            "outer_task_id": "ses_del_1",
            "result": {
                "status": "completed",
                "requirement_id": "72474",
                "actions": ["push"],
                "summary": "service-b 推送成功",
                "repositories": [
                    {"name": "service-b", "commit_hash": b, "push_status": "completed", "pushed_head": b},
                ],
                "blockers": [],
            },
        })
        if cross_round:
            self.assertNotEqual(r20["current_stage"], "COMPLETED")
            old = st.load_state(ws / "task.json")
            def dispatch(agent):
                return self.run_state("dispatch", ws, dict(agent=agent, scope=["service-b"],
                    expected_revision=st.load_state(ws / "task.json")["revision"]))
            dev = dispatch("devflow-development")
            (self.base / "service-b/second.txt").write_bytes(b"second")
            self.run_state("record", ws, dict(expected_revision=dev["revision"], agent="devflow-development",
                execution_id=dev["execution_id"], result=dict(status="completed", requirement_id="72474",
                ready_for_review=True, repositories=[dict(ready_repo(n, n == "service-b"), path=str(self.base / n))
                for n in ("proxy-a", "service-b")])))
            rev = dispatch("devflow-code-review")
            fresh = self.render(ws, "service-b", stamp=3)
            self.run_state("record", ws, dict(expected_revision=rev["revision"], agent="devflow-code-review",
                execution_id=rev["execution_id"], result=dict(status="completed", requirement_id="72474",
                review_passed=True, reports=[
                    dict(type="code", repository_name="proxy-a", report_path=str(rep_a), reused=True),
                    dict(type="code", repository_name="service-b", report_path=str(fresh)),
                    dict(type="sql", report_path=str(rep_sql), reused=True)])))
            result = self.delivery(ws, ["api_docs", "collect"], dict(api_docs_status="not_applicable",
                                                                     collect_status="completed"))
            self.assertEqual(result["current_stage"], "WAITING_COMMIT")
            new = st.load_state(ws / "task.json")
            self.assertGreater(new["delivery_epoch"], old["delivery_epoch"])
            self.assertEqual(new["repo_state"]["proxy-a"]["pushed_head"], a)
            for k in ("pushed_head", "commit_hash", "push_status"):
                self.assertNotIn(k, new["repo_state"]["service-b"])
            return
        self.assertEqual(r20["current_stage"], "COMPLETED")
        self.assertEqual(r20["status"], "completed")
        self.assertEqual(r20["revision"], 21)
        final_state = self.run_state("inspect", ws)
        self.assertIsNotNone(final_state["delivery_state"]["api_merge"])
        self.assertEqual(final_state["repo_state"]["proxy-a"]["pushed_head"], a)
        self.assertEqual(final_state["repo_state"]["service-b"]["pushed_head"], b)

    def flight(self, role="development"):
        agent = "devflow-" + role
        ws = Path(self.run_state("init", payload={
            "source_type": "zentao", "requirement_id": "72474", "requirement_title": "协议测试",
        })["workspace"])
        path = ws / "task.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        repo = ready_repo("proxy-a")
        target = {k: repo[k] for k in ("name", "path", "development_branch")}
        state.update(change_type="code", design_snapshot={"repositories": [target]},
                     design_scope={"aligned": True, "scope_type": "code",
                                   "included_features": [{"feature_id": "F-01", "title": "协议测试", "summary": "协议测试"}],
                                   "excluded_features": [], "change_repos": [{"name": "proxy-a", "path": target["path"]}],
                                   "reference_repos": [], "excluded_notes": []},
                     repo_state={"proxy-a": target}, active_agent=agent,
                     in_flight={"execution_id": "exec-0001-" + agent, "agent": agent})
        path.write_text(json.dumps(state), encoding="utf-8")
        return ws, dict(expected_revision=1, **state["in_flight"],
                        result=dict(status="completed", requirement_id="72474"))

    def test_ready_requires_complete_evidence(self):
        ws, record = self.flight()
        path = ws / "task.json"
        original = path.read_bytes()
        for field, value in (
            ("status", "pending"), ("current_branch", "master"), ("development_branch", "wrong"),
            ("path", "/wrong"), ("changed", "false"), ("changed_this_round", "false"),
            ("changed", False), ("self_review", {}), ("validation", None),
            ("validation.static_check", {"status": "not_run"}),
            ("validation.static_check", {"status": "passed", "evidence": " "}),
            ("validation.compilation", {"status": "not_run", "reason": False}),
            ("validation.compilation", {"status": "failed"}),
            ("self_review.security", {"status": "not_applicable"}),
            ("self_review.design_consistency", {"status": "passed"}),
            ("self_review.code_quality", {"status": "failed"}), ("blockers", ["待修复"]),
            ("ready_for_review", "false"), ("repositories", []),
            ("repositories", [ready_repo("proxy-a"), ready_repo("proxy-a")]),
            ("repositories", [ready_repo("proxy-a"), ready_repo("unrelated")]),
        ):
            with self.subTest(field=field, value=value):
                repo = ready_repo("proxy-a")
                result = record["result"]
                result.update(ready_for_review=True, repositories=[repo])
                if field in ("ready_for_review", "repositories"):
                    result[field] = value
                elif "." in field:
                    group, key = field.split(".")
                    repo[group][key] = value
                else:
                    repo[field] = value
                self.run_state("record", ws, record, expect_code=2)
                self.assertEqual(path.read_bytes(), original)
        repo = ready_repo("proxy-a")
        repo["self_review"]["security"] = {"status": "not_applicable", "reason": "仅改文案"}
        record["result"].update(ready_for_review=True, repositories=[repo])
        for diff in ({"resolved": False, "description": "缺字段"}, {"resolved": True},
                     {"resolved": True, "description": " "}):
            record["result"]["design_differences"] = [diff]
            self.run_state("record", ws, record, expect_code=2)
        record["result"]["design_differences"] = [{"resolved": True, "description": "已补字段"}]
        self.assertEqual(self.run_state("record", ws, record)["revision"], 2)

    def test_v2_inspect_is_read_only_and_review_rechecks_old_ready(self):
        ws, record = self.flight()
        record["result"].update(ready_for_review=True, repositories=[ready_repo("proxy-a")])
        self.run_state("record", ws, record)
        path = ws / "task.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        doc = ws / "02-design/设计文档.md"
        doc.parent.mkdir(exist_ok=True)
        doc.write_text("设计", encoding="utf-8")
        state["confirmations"]["design"] = dict(confirmed=True, valid=True,
            snapshot_files={doc.name: sha256(doc.read_bytes()).hexdigest()})
        del state["repo_state"]["proxy-a"]["self_review"]
        del state["last_idempotency"]
        path.write_text(json.dumps(state), encoding="utf-8")
        original = path.read_bytes()
        self.assertEqual(state["schema_version"], 2)
        self.assertEqual(self.run_state("inspect", ws)["revision"], 2)
        error = self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-code-review"), 2)
        self.assertIn("自检", str(error))
        self.assertEqual(path.read_bytes(), original)

    def test_replay_requires_same_operation_revision_and_payload(self):
        ws, _ = self.flight()
        event = dict(expected_revision=1, type="pause", idempotency_key="p", agent="devflow-design")
        self.run_state("user-event", ws, event)
        self.assertTrue(self.run_state("user-event", ws, event)["replayed"])
        self.run_state("dispatch", ws, event, 3)
        self.run_state("user-event", ws, dict(event, reason="变更"), 2)
        path = ws / "task.json"
        state = json.loads(path.read_text(encoding="utf-8"))
        for key in ("committed_revision", "operation"):
            del state["last_idempotency"][key]
            path.write_text(json.dumps(state), encoding="utf-8")
            self.run_state("user-event", ws, event, 3)

    def test_invalid_status_rejected_for_every_role(self):
        for role in ("requirement", "design", "development", "code-review", "delivery"):
            with self.subTest(role=role):
                self.work = self.base / role
                self.work.mkdir()
                ws, record = self.flight(role)
                record["result"]["status"] = "completedd"
                self.run_state("record", ws, record, expect_code=2)
                self.assertEqual(self.run_state("inspect", ws)["in_flight"]["execution_id"],
                                 record["execution_id"])

    def review_task(self, sql=False):
        ws, record = self.flight("code-review")
        state = st.load_state(ws / "task.json")
        doc = ws / "02-design/设计文档.md"
        doc.parent.mkdir()
        doc.write_text("设计", encoding="utf-8")
        state["artifacts"]["design_document"] = str(doc)
        if sql:
            file = doc.with_name("88-db.sql")
            file.write_text("select 1;", encoding="utf-8")
            state["artifacts"]["sql_files"] = [str(file)]
            state.update(change_type="sql_only", repo_state={})
            state["design_snapshot"]["repositories"] = []
        else:
            self.create_repo("proxy-a")
            repo = dict(ready_repo("proxy-a"), path=str(self.base / "proxy-a"), base_branch="origin/master")
            state["repo_state"]["proxy-a"].update(repo, dev_status="completed", dev_blockers=[])
            state["design_snapshot"]["repositories"][0].update(path=repo["path"])
        files = st.compute_design_snapshot(ws, state["artifacts"]["sql_files"], work.plain)
        state["design_snapshot"].update(files=files, sql_files=state["artifacts"]["sql_files"])
        state["confirmations"]["design"] = dict(confirmed=True, valid=True, snapshot_files=files)
        state["design_version"] = 1
        st.reset_delivery(state, set(state["repo_state"]))
        st.atomic_write_json(ws / "task.json", state)
        return ws, record

    def test_sql_source_statement_boundaries(self):
        source = [" ALTER TABLE users ADD COLUMN nickname VARCHAR(64);",
                  "SELECT 'a;b'; SELECT 2; -- 两条", "SELECT id", "FROM users"]
        def verify(*statements):
            work.check_sql_source(source, dict(file="demo.sql",
                                  statements=[dict(line=n, sql=sql) for n, sql in statements]))
        verify((1, source[0]), (2, "SELECT 'a;b';"), (2, "SELECT 2;"), ("3-4", "SELECT id\nFROM users"))
        for sql in ("ALTER", "nickname", "TABLE users ADD COLUMN nickname VARCHAR(64);"):
            with self.subTest(sql=sql), self.assertRaisesRegex(ValueError, "SQL 原文"):
                verify((1, sql))
        with self.assertRaisesRegex(ValueError, "SQL 原文"):
            verify((1, source[0]), (2, "SELECT 'a;b';"), (2, "SELECT 'a;b';"))
        with self.assertRaisesRegex(ValueError, "SQL 原文"):
            verify((1, source[0]), (2, "SELECT 'a;b';"), (2, "SELECT 2;"), (3, "SELECT id"))

    def test_receipt_and_sql_proof_required(self):
        ws, record = self.review_task(sql=True)
        self.render(ws, stale_sql="select 2;")
        self.render(ws, stale_sql="select")
        html = self.render(ws)
        receipt = html.parent / ".receipts" / (record["execution_id"] + ".jsonl")
        original = receipt.read_bytes()
        before = (ws / "task.json").read_bytes()
        record["result"].update(review_passed=True, reports=[dict(type="sql", report_path=str(html))])
        conflict = dict(json.loads(original), sha256="f"*64)
        for broken in (b"", original[:-1], original + json.dumps(conflict).encode() + b"\n"):
            receipt.write_bytes(broken)
            self.run_state("record", ws, record, 2)
        receipt.write_bytes(original)
        body = html.read_bytes()
        html.write_bytes(body + b"changed")
        self.run_state("record", ws, record, 2)
        html.write_bytes(body)
        self.assertEqual((ws / "task.json").read_bytes(), before)
        receipt.write_bytes(original + b'{"partial"')
        self.run_state("record", ws, record)

    def test_untracked_change_invalidates_report(self):
        ws, record = self.review_task()
        html = self.render(ws, "proxy-a")
        (self.base / "proxy-a/extra").write_bytes(b"changed")
        record["result"].update(review_passed=True, reports=[dict(type="code", repository_name="proxy-a",
                                                                 report_path=str(html))])
        self.run_state("record", ws, record, 2)

    def test_failed_review_partial_reports(self):
        ws, record = self.review_task()
        report = self.render(ws, "proxy-a")
        reports = [{"type": "code", "repository_name": "proxy-a", "report_path": str(report)},
                   {"type": "code", "repository_name": "B", "report_path": None}]
        record["result"].update(status="failed", reports=reports, review_passed=False)
        for path in (str(ws / "outside.html"), str(report.parent / ".." / "x.html")):
            reports[1]["report_path"] = path
            self.run_state("record", ws, record, 2)
        reports[1]["report_path"] = None
        self.run_state("record", ws, record)
        status = self.run_state("inspect", ws)
        self.assertIsNone(status["in_flight"])
        self.assertEqual(status["current_review_reports"], [str(report)])
        self.assertEqual(status["review_blockers"][0]["repository_name"], "B")
        self.assertFalse(st.load_state(ws / "task.json")["results"]["review"]["review_passed"])
        self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-delivery", actions=["collect"]), 2)
        state = st.load_state(ws / "task.json")
        state["results"]["development"] = dict(status="completed", ready_for_review=True)
        st.atomic_write_json(ws / "task.json", state)
        again = self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-code-review"))
        record.update(expected_revision=again["revision"], execution_id=again["execution_id"])
        record["result"].update(status="completed", review_passed=True, reports=[dict(reports[0], reused=True)])
        self.run_state("record", ws, record)

    def pending(self, title=None):
        init = self.run_state("init", payload=dict(source_type="zentao", requirement_id="88",
                              initial_dispatch={"agent": "devflow-requirement"}))
        ws = Path(init["workspace"])
        doc = ws / "01-requirement/需求说明文档.md"
        doc.parent.mkdir()
        doc.write_text("内容", encoding="utf-8")
        return ws, dict(expected_revision=1, agent="devflow-requirement", execution_id=init["execution_id"],
            result=dict(status="completed", requirement_id="88", document=str(doc), requirement_title=title,
                        attachments=[], open_questions=[str(doc)], read_limits=[]))

    def test_missing_title_and_conflict(self):
        ws, payload = self.pending()
        self.run_state("record", ws, payload)
        self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-design"), 2)
        conflict = self.work / "88-占用"
        conflict.mkdir()
        event = dict(expected_revision=2, type="set_requirement_title", title="占用")
        self.run_state("user-event", ws, event, 5)
        current = self.run_state("inspect", ws)
        self.assertEqual(current["revision"], 2)
        self.assertFalse(current["pending_path_repair"])
        event.update(title="中文 标题", expected_revision=current["revision"])
        result = self.run_state("user-event", ws, event)
        self.assertTrue(conflict.is_dir())
        self.assertEqual(Path(result["workspace"]).name, "88-中文 标题")
        status = self.run_state("inspect", ws)
        self.assertFalse(status["pending_path_repair"])
        self.assertTrue(Path(status["artifacts"]["requirement_document"]).is_file())
        self.assertEqual(status["requirement_context"]["open_questions"], payload["result"]["open_questions"])
        self.assertNotIn(st.TITLE_QUESTION, status["pending_questions"])

    def test_automatic_title_conflict_keeps_extraction(self):
        ws, record = self.pending("已占用")
        taken = self.work / "88-已占用"
        taken.mkdir()
        self.run_state("record", ws, record, 5)
        status = self.run_state("inspect", ws)
        self.assertIsNone(status["in_flight"])
        self.assertTrue(status["pending_path_repair"])
        self.assertEqual(status["repair_action"], "set_requirement_title")
        self.assertEqual(status["requirement_context"]["open_questions"], record["result"]["open_questions"])
        done = self.run_state("user-event", ws, dict(expected_revision=status["revision"],
                              type="set_requirement_title", title="另一个标题"))
        self.assertTrue(done["finalized"])
        self.assertTrue(taken.is_dir())

    def test_rename_crash_before_and_after_move(self):
        for moved in (False, True):
            self.work = self.base / str(moved)
            self.work.mkdir()
            ws, payload = self.pending("改名")
            target = self.work / "88-改名"
            save = st.atomic_write_json
            def crash(path, data):
                if path.parent == target:
                    raise OSError("模拟断电")
                save(path, data)
            with patch.object(st, "read_stdin_json", return_value=payload), \
                    patch.object(st, "atomic_write_json", side_effect=crash), \
                    patch.object(st, "move_task_dir", side_effect=Path.rename if moved else OSError("模拟断电")):
                with self.assertRaises(OSError):
                    st.cmd_record(ws, lambda: self.work, work.plain)
            status = self.run_state("inspect", ws)
            self.assertEqual(status["actual_workspace"], str(target if moved else ws))
            self.assertTrue(status["pending_path_repair"])
            self.assertIsNone(status["in_flight"])
            resume = dict(expected_revision=status["revision"], type="resume_rename")
            self.run_state("dispatch", status["actual_workspace"], dict(resume, agent="devflow-design"), 5)
            done = self.run_state("user-event", ws, resume)
            self.assertEqual(done["workspace"], str(target))
            self.assertTrue(done["finalized"])
            self.assertEqual(self.run_state("inspect", ws)["log_sync"], "ok")

    def test_mixed_windows_path_rewrite(self):
        old, new = "D:/devflow/.pending-88", "D:/devflow/88-中文"
        self.assertEqual(st.rewrite_paths(r"d:\devflow/.pending-88\a.md", old, new),
                         r"D:\devflow\88-中文\a.md")
        for path in (old + "0/a", "/Else/a", old + "/../a"):
            self.assertEqual(st.rewrite_paths(path, old, new), path)

    def test_old_finalize_cannot_rename_managed_task(self):
        ws, _ = self.pending()
        with patch.dict(os.environ, DEVFLOW_WORKSPACE=str(self.work)), self.assertRaisesRegex(ValueError, "受管任务"):
            work.finalize(ws, "88", "禁止")
        self.assertTrue(ws.exists())

    def interrupted(self, actions, target):
        ws, payload = self.flight("delivery")
        state = json.loads((ws / "task.json").read_text(encoding="utf-8"))
        (self.base / "repo").mkdir()
        repo = state["repo_state"]["proxy-a"]
        repo.update(path=str(self.base / "repo"), remote="origin", commit_hash=target)
        state["design_snapshot"]["repositories"][0]["path"] = repo["path"]
        state["in_flight"].update(actions=actions, scope=["proxy-a"], authorization={"instruction": "仅本轮"})
        (ws / "task.json").write_text(json.dumps(state), encoding="utf-8")
        event = dict(type="abort_in_flight", expected_revision=1, execution_id=payload["execution_id"],
                     session_closed=True, reason="会话已关闭")
        self.run_state("user-event", ws, dict(event, execution_id="wrong"), 2)
        self.run_state("dispatch", ws, dict(expected_revision=1, force_recover=True, agent="devflow-design"), 2)
        self.run_state("user-event", ws, event)
        status = self.run_state("inspect", ws)
        self.assertIsNone(status["in_flight"])
        self.assertNotIn("authorization", status["pending_verification"])
        self.assertTrue(status["side_effect_unknown"])
        return ws, dict(expected_revision=2, type="verify_pending", execution_id=payload["execution_id"])

    def verify(self, ws, event, head, remote=None):
        def query(cmd, **kw):
            self.assertEqual(kw["env"]["GIT_TERMINAL_PROMPT"], "0")
            self.assertLessEqual(kw["timeout"], 30)
            if "status" in cmd:
                output = ""
            elif "rev-parse" in cmd:
                output = str(self.base / "repo") if "--show-toplevel" in cmd else (
                    "story_72474_dup" if "--abbrev-ref" in cmd else head)
            elif "ls-remote" in cmd:
                self.assertIsNotNone(remote, "仅提交不得查询远程")
                if remote == "offline":
                    raise subprocess.TimeoutExpired(cmd, 1)
                output = remote + "\trefs/heads/story_72474_dup"
            elif "get-url" in cmd:
                output = "local-fixture"
            else:
                self.fail(f"非只读命令：{cmd}")
            return subprocess.CompletedProcess(cmd, 0, stdout=output + "\n")
        with patch.object(st, "read_stdin_json", return_value=event), patch.object(subprocess, "run", side_effect=query):
            return st.cmd_user_event(ws, lambda: self.work, work.plain)

    def test_verify_pending_branch_mismatch_clears_lock_without_claiming(self):
        repo = self.base / "repo"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=t@example.invalid",
                                            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled",
                                            *args], cwd=repo, encoding="utf-8").strip()
        git("init", "-q", "-b", "master")
        git("commit", "-q", "--allow-empty", "-m", "测试夹具")
        for role, current in (("development", "master"), ("delivery", "master"), ("delivery", "HEAD")):
            with self.subTest(role=role, current=current):
                if current == "HEAD":
                    git("switch", "--detach", "-q")
                self.work = self.base / (role + current)
                self.work.mkdir()
                ws, record = self.flight(role)
                path = ws / "task.json"
                state = st.load_state(path)
                state["repo_state"]["proxy-a"]["path"] = str(repo)
                state["design_snapshot"]["repositories"][0]["path"] = str(repo)
                doc = ws / "02-design/设计文档.md"
                doc.parent.mkdir()
                doc.write_text("已核查", encoding="utf-8")
                state["confirmations"]["design"] = dict(confirmed=True, valid=True,
                    snapshot_files={doc.name: sha256(doc.read_bytes()).hexdigest()})
                if role == "delivery":
                    state["in_flight"].update(actions=["push"], scope=["proxy-a"])
                    state["repo_state"]["proxy-a"].update(commit_hash=git("rev-parse", "HEAD"), remote="origin")
                st.atomic_write_json(path, state)
                self.run_state("user-event", ws, dict(type="abort_in_flight", expected_revision=1,
                               execution_id=record["execution_id"], session_closed=True, reason="中断"))
                self.run_state("user-event", ws, dict(type="verify_pending", expected_revision=2,
                               execution_id=record["execution_id"]))
                status = self.run_state("inspect", ws)
                self.assertIsNone(status["pending_verification"])
                self.assertEqual(status["status"], "waiting_user")
                observed = status["last_verification"]["repositories"]["proxy-a"]
                self.assertEqual(observed["current_branch"], current)
                self.assertIn("unverified", observed)
                self.assertEqual(status["repo_state"], state["repo_state"])
                dispatch = self.run_state("dispatch", ws, dict(expected_revision=status["revision"],
                                          agent="devflow-development"))
                self.assertNotEqual(dispatch["execution_id"], record["execution_id"])
                self.assertEqual(git("rev-parse", "--abbrev-ref", "HEAD"), current)

    def test_stop_allowed_during_pending_verification(self):
        ws, event = self.interrupted(["push"], "a"*40)
        offline = self.verify(ws, event, "a"*40, "offline")
        self.assertTrue(offline["pending_verification"])
        stopped = self.run_state("user-event", ws, dict(expected_revision=offline["revision"], type="stop"))
        self.assertEqual(stopped["status"], "stopped")
        self.assertEqual(stopped["pending_verification"], offline["pending_verification"])
        self.run_state("dispatch", ws, dict(expected_revision=stopped["revision"], agent="devflow-design"), 2)
        self.run_state("user-event", ws, dict(expected_revision=stopped["revision"], type="pause"), 2)
        self.assertEqual(self.run_state("inspect", ws)["status"], "stopped")

    def test_empty_repo_missing_directory_and_wrong_root_are_not_retryable(self):
        root = self.base / "未初始化"
        repo = dict(path=str(root), development_branch="story_88")
        deadline = st.time.monotonic() + 10
        self.assertIn("unverified", st.query_repo(repo, False, deadline))
        root.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "story_88"], cwd=root, check=True)
        child = root / "子目录"
        child.mkdir()
        self.assertIn("unverified", st.query_repo(dict(repo, path=str(child)), False, deadline))
        self.assertIn("unverified", st.query_repo(repo, False, deadline))

    def test_git_change_during_query_is_not_retryable(self):
        repo = dict(path=str(self.base), development_branch="story_88", remote="origin")
        h = "1"*40
        for latest, branch in ((h, "master"), ("2"*40, "story_88")):
            values = [str(self.base), h, "story_88", "", "origin", "origin",
                      h + "\trefs/heads/story_88", latest, branch]
            with patch.object(subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 0, stdout=value) for value in values]):
                result = st.query_repo(repo, True, st.time.monotonic() + 10)
            self.assertIn("unverified", result)
            self.assertEqual(result["current_branch"], branch)
            self.assertEqual(result["current_head"], latest)

    def test_verify_network_reentry_and_delivery(self):
        h = "a" * 40
        ws, event = self.interrupted(["push"], h)
        result = self.verify(ws, event, h, "offline")
        status = self.run_state("inspect", ws)
        self.assertIsNone(status["in_flight"])
        self.assertTrue(status["pending_verification"])
        event["expected_revision"] = result["revision"]
        self.verify(ws, event, h, h)
        status = self.run_state("inspect", ws)
        self.assertIsNone(status["pending_verification"])
        self.assertEqual(status["repo_state"]["proxy-a"]["pushed_head"], h)

    def test_recheck_only_unverified_repository(self):
        ws, event = self.interrupted(["push"], "a"*40)
        path = ws / "task.json"
        state = st.load_state(path)
        state["repo_state"]["B"] = dict(state["repo_state"]["proxy-a"], name="B")
        state["design_snapshot"]["repositories"].append(state["repo_state"]["B"])
        state["pending_verification"]["scope"].append("B")
        st.atomic_write_json(path, state)
        evidence = dict(local_head="a"*40, remote_head="a"*40, dirty=False)
        with patch.object(st, "query_repo", side_effect=[dict(evidence), OSError(), dict(evidence)]) as query, \
                patch.object(st, "read_stdin_json", return_value=event):
            first = st.cmd_user_event(ws, lambda: self.work, work.plain)
            self.assertEqual(first["pending_verification"]["scope"], ["B"])
            event["expected_revision"] = first["revision"]
            second = st.cmd_user_event(ws, lambda: self.work, work.plain)
            self.assertIsNone(second["pending_verification"])
            self.assertEqual(set(second["verification"]["repositories"]), {"proxy-a", "B"})
            self.assertEqual(query.call_count, 3)
            self.assertEqual(query.call_args.args[0]["name"], "B")

    def test_aborting_while_tool_holds_lock_is_rejected(self):
        ws, record = self.flight()
        with st.acquire_lock(self.work, "72474", work.plain):
            self.run_state("user-event", ws, dict(type="abort_in_flight", expected_revision=1,
                           execution_id=record["execution_id"], session_closed=True, reason="关停"), 4)
        self.assertEqual(self.run_state("inspect", ws)["in_flight"]["execution_id"], record["execution_id"])

    def test_failed_review_without_report_closes_execution(self):
        ws, record = self.flight("code-review")
        record["result"].update(status="blocked", reports=[], blockers="缺少输入")
        self.run_state("record", ws, record, 2)
        record["result"].update(status="blocked", reports=[], blockers=["缺少输入"])
        self.run_state("record", ws, record)
        current = self.run_state("inspect", ws)
        self.assertEqual(current["review_blockers"], ["缺少输入"])
        self.assertIsNone(current["in_flight"])

    def test_legacy_missing_scope_or_remote_does_not_loop_or_claim_success(self):
        for mode in ("scope", "remote"):
            self.work = self.base / mode
            self.work.mkdir()
            ws, event = self.interrupted(["push"], "a"*40)
            path = ws / "task.json"
            state = st.load_state(path)
            if mode == "scope":
                state["pending_verification"]["scope"] = []
            else:
                state["repo_state"]["proxy-a"].pop("remote")
            st.atomic_write_json(path, state)
            self.verify(ws, event, "a"*40)
            current = self.run_state("inspect", ws)
            self.assertIsNone(current["pending_verification"])
            self.assertEqual(current["status"], "waiting_user")
            self.assertNotEqual(current["repo_state"]["proxy-a"].get("push_status"), "completed")
            (self.base / "repo").rmdir()

    def test_interrupt_development_invalidates_old_ready(self):
        ws, record = self.flight()
        path = ws / "task.json"
        state = st.load_state(path)
        for k in ("development", "review", "delivery"):
            state["results"][k] = {"status": "completed", "ready_for_review": True, "review_passed": True}
        st.atomic_write_json(path, state)
        self.run_state("user-event", ws, dict(type="abort_in_flight", execution_id=record["execution_id"],
                       expected_revision=1, session_closed=True, reason="已停止"))
        for result in st.load_state(path)["results"].values():
            self.assertTrue(result["invalidated"])

    def test_verify_outside_lock_drops_concurrent_result(self):
        ws, event = self.interrupted(["push"], "a"*40)
        def concurrent(*args):
            with st.acquire_lock(self.work, "72474", work.plain):
                path = ws / "task.json"
                state = st.load_state(path)
                state["pending_verification"]["scope"] = ["other"]
                st.atomic_write_json(path, state)
            return {"repositories": {}}
        with patch.object(st, "read_stdin_json", return_value=event), \
                patch.object(st, "inspect_interrupted", side_effect=concurrent), \
                self.assertRaises(st.StateError) as caught:
            st.cmd_user_event(ws, lambda: self.work, work.plain)
        self.assertEqual(caught.exception.code, 3)
        self.assertEqual(self.run_state("inspect", ws)["pending_verification"]["scope"], ["other"])

    def test_real_local_git_verify_read_only(self):
        repo = self.base / "中文仓库"
        repo.mkdir()
        def git(*args):
            return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=t@example.invalid",
                                            "-c", "commit.gpgSign=false", "-c", "core.hooksPath=disabled",
                                            *args], cwd=repo, encoding="utf-8").strip()
        branch = "story_88_测试"
        git("init", "-q", "-b", branch)
        git("commit", "-q", "--allow-empty", "-m", "测试夹具")
        git("remote", "add", "origin", str(repo))
        head = git("rev-parse", "HEAD")
        index = repo / ".git/index"
        before = index.read_bytes()
        result = st.query_repo(dict(path=str(repo), development_branch=branch, remote="origin"),
                               True, st.time.monotonic() + 10)
        self.assertEqual(result, dict(local_head=head, remote_head=head, dirty=False))
        self.assertEqual(index.read_bytes(), before)
        self.assertEqual(git("rev-parse", "HEAD"), head)

    def test_legacy_renamed_task_rebinds_existing_document(self):
        ws, payload = self.pending()
        self.run_state("record", ws, payload)
        target = ws.rename(self.work / "88-旧任务")
        current = self.run_state("inspect", ws)
        self.assertTrue(current["pending_path_repair"])
        self.run_state("dispatch", target, dict(expected_revision=2, agent="devflow-design"), 5)
        self.run_state("user-event", target, dict(expected_revision=2, type="resume_rename"))
        self.assertEqual(self.run_state("inspect", ws)["workspace"], str(target))

    def test_verify_does_not_claim_drift_or_unknown_commit(self):
        for i, (actions, original, remote) in enumerate((
            (["push"], "a"*40, "a"*40), (["commit", "push"], None, "b"*40), (["commit"], None, None)
        )):
            self.work = self.base / str(i)
            self.work.mkdir()
            ws, event = self.interrupted(actions, original)
            self.verify(ws, event, "b"*40, remote)
            status = self.run_state("inspect", ws)
            self.assertNotEqual(status["current_stage"], "COMPLETED")
            self.assertNotEqual(status["repo_state"]["proxy-a"].get("push_status"), "completed")
            self.assertNotEqual(status["repo_state"]["proxy-a"].get("commit_hash"), "b"*40)
            (self.base / "repo").rmdir()

    def test_skipped_development_never_ready(self):
        ws, record = self.flight()
        record["result"].update(status="skipped", ready_for_review=True)
        self.run_state("record", ws, record, expect_code=2)
        record["result"]["ready_for_review"] = False
        self.assertEqual(self.run_state("record", ws, record)["status"], "blocked")

    def test_stale_record_after_unkeyed_dispatch(self):
        ws, record = self.flight("design")
        record["result"].update(status="waiting_user", question="确认仓库？")
        self.run_state("record", ws, record)
        self.assertTrue(self.run_state("record", ws, record)["replayed"])
        self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-design",
                                            user_event=dict(type="answer", answer="确认仓库 A")))
        self.run_state("record", ws, record, expect_code=3)
        state = json.loads((ws / "task.json").read_text(encoding="utf-8"))
        self.assertEqual(state["revision"], 3)
        self.assertIsNone(state["last_idempotency"])

    def reviewed(self, sql=False):
        ws, record = self.review_task(sql)
        name = None if sql else "proxy-a"
        report = self.render(ws, name)
        record["result"].update(review_passed=True, reports=[dict(type="sql" if sql else "code",
                                repository_name=name, report_path=str(report))])
        self.run_state("record", ws, record)
        return ws

    def delivery(self, ws, actions, result, mode=None, expect=0):
        state = st.load_state(ws / "task.json")
        request = dict(agent="devflow-delivery", actions=actions, expected_revision=state["revision"])
        if mode:
            request["push_mode"] = mode
        if set(actions) & {"commit", "push"}:
            request.update(scope=["proxy-a"], authorization=dict(instruction="测试授权", actions=actions,
                                                                      scope=["proxy-a"]))
        dispatch = self.run_state("dispatch", ws, request)
        payload_res = dict(requirement_id="72474", status="completed", summary="已核实交付", actions=actions)
        if result.get("api_docs_status") == "not_applicable" and "api_docs_reason" not in result:
            payload_res["api_docs_reason"] = "经核实无前端接口契约变化"
        payload_res.update(result)
        return self.run_state("record", ws, dict(expected_revision=dispatch["revision"],
            execution_id=dispatch["execution_id"], agent="devflow-delivery", result=payload_res), expect)

    def test_api_yes_no_yes(self):
        ws = self.reviewed()
        target = ws / "04-delivery/接口文档.md"
        target.parent.mkdir()
        def merge(content):
            target.write_bytes(content)
            self.delivery(ws, ["api_docs"], dict(api_docs_status="completed",
                api_merge=dict(output_sha256=sha256(content).hexdigest()), artifacts=dict(api_document=str(target))))
        merge(b"first")
        self.delivery(ws, ["api_docs"], dict(api_docs_status="not_applicable"))
        state = st.load_state(ws / "task.json")
        self.assertIsNone(state["artifacts"]["api_document"])
        self.assertIsNone(state["delivery_state"]["api_merge"])
        self.assertEqual(state["delivery_state"]["last_api_output_sha256"], sha256(b"first").hexdigest())
        self.assertEqual(target.read_bytes(), b"first")
        merge(b"second")
        self.assertEqual(st.load_state(ws / "task.json")["delivery_state"]["last_api_output_sha256"],
                         sha256(b"second").hexdigest())

    def test_no_changes_commit_then_existing_push(self):
        ws = self.reviewed()
        self.delivery(ws, ["api_docs", "collect"], dict(api_docs_status="not_applicable", collect_status="completed"))
        result = self.delivery(ws, ["commit"], dict(repositories=[dict(name="proxy-a", commit_status="no_changes")]))
        self.assertEqual(result["current_stage"], "WAITING_COMMIT")
        head = self.git("proxy-a", "rev-parse", "HEAD")
        result = self.delivery(ws, ["push"], dict(repositories=[dict(name="proxy-a", push_status="completed",
            commit_hash=head, pushed_head=head)]), "existing_local_head")
        self.assertEqual(result["current_stage"], "COMPLETED")

    def test_documents_failure_survives_git_success(self):
        ws = self.reviewed()
        self.delivery(ws, ["api_docs", "collect"], dict(status="partial", api_docs_status="failed",
                      collect_status="completed", blockers=[dict(action="api_docs", reason="未写完")]))
        head = self.git("proxy-a", "rev-parse", "HEAD")
        git_result = self.delivery(ws, ["push"], dict(repositories=[dict(name="proxy-a",
            push_status="completed", commit_hash=head, pushed_head=head)]), "existing_local_head")
        self.assertNotEqual(git_result["current_stage"], "COMPLETED")
        self.assertIn("api_docs", git_result["next_action"])
        final = self.delivery(ws, ["api_docs", "collect"], dict(api_docs_status="not_applicable", collect_status="completed"))
        self.assertEqual(final["current_stage"], "COMPLETED")

    def test_after_commit_no_changes_keeps_failed_push_target(self):
        ws = self.reviewed()
        head = self.git("proxy-a", "rev-parse", "HEAD")
        self.delivery(ws, ["commit", "push"], dict(status="partial", repositories=[dict(
            name="proxy-a", commit_status="no_changes", commit_hash=head, push_status="failed",
            retry_from="push")]), "after_commit")
        result = self.delivery(ws, ["push"], dict(repositories=[dict(name="proxy-a",
            commit_hash=head, pushed_head=head, push_status="no_changes")]), "retry_recorded")
        self.assertNotEqual(result["current_stage"], "COMPLETED")
        self.assertFalse(st.load_state(ws / "task.json")["delivery_state"]["open_blockers"])

    def test_verified_retry_closes_push_blocker_and_completes(self):
        ws = self.reviewed()
        self.delivery(ws, ["api_docs", "collect"], dict(api_docs_status="not_applicable", collect_status="completed"))
        head = self.git("proxy-a", "rev-parse", "HEAD")
        failed = self.delivery(ws, ["commit", "push"], dict(status="partial", repositories=[dict(
            name="proxy-a", remote="origin", commit_status="completed", commit_hash=head,
            push_status="failed", retry_from="push")]), "after_commit")
        retry = self.run_state("dispatch", ws, dict(expected_revision=failed["revision"], agent="devflow-delivery",
            actions=["push"], scope=["proxy-a"], push_mode="retry_recorded",
            authorization=dict(instruction="只重试推送", actions=["push"], scope=["proxy-a"])))
        abort = self.run_state("user-event", ws, dict(type="abort_in_flight", session_closed=True,
            execution_id=retry["execution_id"], expected_revision=retry["revision"], reason="断网"))
        event = dict(type="verify_pending", expected_revision=abort["revision"], execution_id=retry["execution_id"])
        with patch.object(st, "read_stdin_json", return_value=event), patch.object(st, "query_repo",
                return_value=dict(local_head=head, remote_head=head, dirty=False)):
            st.cmd_user_event(ws, lambda: self.work, work.plain)
        final = self.run_state("inspect", ws)
        self.assertEqual(final["current_stage"], "COMPLETED")
        self.assertEqual(final["delivery_state"]["open_blockers"], {})

    def test_scope_mode_and_push_receipt(self):
        ws = self.reviewed()
        request = dict(expected_revision=2, agent="devflow-delivery", actions=["push"], scope=["proxy-a"],
            push_mode="existing_local_head", authorization=dict(actions=["push"], scope=["proxy-a"], instruction="只推"))
        for bad in (dict(scope=[]), dict(scope=["unknown"]), dict(scope=["proxy-a"]*2), dict(push_mode=None),
                    dict(push_mode="retry_recorded"), dict(allow_existing_head=True), dict(force_recover=False),
                    dict(authorization=dict(actions=["push"], scope=["other"], instruction="只推"))):
            self.run_state("dispatch", ws, dict(request, **bad), 2)
        dispatch = self.run_state("dispatch", ws, request)
        head = self.git("proxy-a", "rev-parse", "HEAD")
        self.assertEqual(dispatch["push_targets"], {"proxy-a": head})
        for bad in (dict(pushed_head="abc"), dict(pushed_head="a"*40), dict(commit_status="completed"),
                    dict(name="unknown"), dict(commit_hash="b"*40)):
            row = dict(name="proxy-a", commit_hash=head, pushed_head=head, push_status="completed")
            row.update(bad)
            result = dict(requirement_id="72474", status="completed", actions=["push"], repositories=[row])
            self.run_state("record", ws, dict(expected_revision=3, execution_id=dispatch["execution_id"],
                           agent="devflow-delivery", result=result), 2)

    def test_pinned_refspec_survives_local_head_drift(self):
        ws = self.reviewed()
        remote = self.base / "local.git"
        self.git("proxy-a", "init", "-q", "--bare", str(remote))
        self.git("proxy-a", "remote", "add", "origin", str(remote))
        dispatch = self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-delivery",
            actions=["push"], scope=["proxy-a"], push_mode="existing_local_head",
            authorization=dict(actions=["push"], scope=["proxy-a"], instruction="只推已有提交")))
        target = dispatch["push_targets"]["proxy-a"]
        self.git("proxy-a", "commit", "--allow-empty", "-qm", "额外提交")
        self.assertNotEqual(self.git("proxy-a", "rev-parse", "HEAD"), target)
        ref = "refs/heads/story_72474_dup"
        self.git("proxy-a", "push", "--no-follow-tags", "origin", target + ":" + ref)
        self.assertEqual(self.git("proxy-a", "ls-remote", "--heads", "origin", ref).split()[0], target)
        self.run_state("record", ws, dict(expected_revision=3, execution_id=dispatch["execution_id"],
            agent="devflow-delivery", result=dict(status="completed", requirement_id="72474", actions=["push"],
            repositories=[dict(name="proxy-a", commit_hash=target, pushed_head=target, push_status="completed")])), 2)
        self.assertEqual(self.run_state("inspect", ws)["revision"], 3)

    def test_completed_allows_only_exact_replay_and_inspection(self):
        ws = self.reviewed(sql=True)
        path = ws / "task.json"
        dispatch = self.run_state("dispatch", ws, dict(expected_revision=2, agent="devflow-delivery", actions=["collect"]))
        record = dict(expected_revision=3, execution_id=dispatch["execution_id"], agent="devflow-delivery",
                      result=dict(requirement_id="72474", status="completed", actions=["collect"], collect_status="completed"))
        self.assertEqual(self.run_state("record", ws, record)["current_stage"], "COMPLETED")
        original = path.read_bytes()
        self.assertTrue(self.run_state("record", ws, record)["replayed"])
        self.run_state("dispatch", ws, dict(expected_revision=4, agent="devflow-design"), 2)
        for event in ("pause", "stop", "answer", "invalidate_design"):
            self.run_state("user-event", ws, dict(expected_revision=4, type=event, answer="好", reason="测试"), 2)
        self.assertEqual(self.run_state("inspect", ws)["revision"], 4)
        self.assertEqual(path.read_bytes(), original)
        log = ws / "logs/flow-log.md"
        before = log.read_bytes()
        log.write_bytes(b"".join(before.splitlines(keepends=True)[:-1]))
        self.run_state("repair-log", ws)
        self.assertEqual(log.read_bytes().splitlines()[-1], before.splitlines()[-1] + b" [recovered]")
        self.assertEqual(path.read_bytes(), original)

    def test_sql_only_and_rework_limit(self):
        r1 = self.run_state("init", payload={
            "source_type": "natural_language",
            "source_reference": "仅建表",
            "requirement_title": "纯SQL任务",
        })
        ws = Path(r1["workspace"])
        self.assertTrue(r1["requirement_id"].startswith("local-"))
        self.assertIsNone(r1["zentao_id"])

        d1 = self.run_state("dispatch", ws, {
            "expected_revision": 1,
            "agent": "devflow-design",
            "user_event": {
                "type": "confirm_design_scope",
                "scope_type": "sql_only",
                "included_features": ["仅建表"],
            },
        })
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
        old_reports = []
        def fail_review(dispatch, stamp):
            report = self.render(ws, failed=True, stamp=stamp)
            finding = dict(root_cause_id="rc-idx", scope="sql", severity="Major",
                           state="unresolved", owner="devflow-design")
            receipt = dict(expected_revision=dispatch["revision"], execution_id=dispatch["execution_id"],
                agent="devflow-code-review", result=dict(status="design_revision_required",
                requirement_id=r1["requirement_id"], review_passed=False,
                reports=[dict(type="sql", report_path=str(report))], findings=[finding] * 2))
            if old_reports:
                for reused in (True, False):
                    bad = dict(receipt["result"], reports=[dict(type="sql", report_path=old_reports[0], reused=reused)])
                    self.run_state("record", ws, dict(receipt, result=bad), 2)
            old_reports.append(str(report))
            outcome = self.run_state("record", ws, receipt)
            self.assertTrue(self.run_state("record", ws, receipt)["replayed"])
            return outcome

        first = fail_review(rev1, 1)
        self.assertEqual(self.run_state("inspect", ws)["rework_counts"], {"sql::rc-idx": 0})
        repeat = self.run_state("dispatch", ws, dict(expected_revision=first["revision"],
            agent="devflow-code-review", action="re_review"))
        last = fail_review(repeat, 2)
        self.assertEqual(self.run_state("inspect", ws)["rework_counts"], {"sql::rc-idx": 0})
        for i in (1, 2):
            fix = self.run_state("dispatch", ws, dict(expected_revision=last["revision"], agent="devflow-design"))
            sql.write_text(f"ALTER TABLE a ADD COLUMN b{i} INT;", encoding="utf-8")
            design = self.run_state("record", ws, dict(expected_revision=fix["revision"],
                execution_id=fix["execution_id"], agent="devflow-design",
                result=dict(status="completed", requirement_id=r1["requirement_id"], change_type="sql_only",
                            repositories=[], document=str(doc), sql_files=[str(sql)])))
            review = self.run_state("dispatch", ws, dict(expected_revision=design["revision"],
                agent="devflow-code-review", user_event=dict(type="confirm_design", instruction="确认修订")))
            last = fail_review(review, 2+i)
            self.assertEqual(self.run_state("inspect", ws)["rework_counts"], {"sql::rc-idx": i})
        self.assertEqual(last["rework_limit_reached"], ["sql::rc-idx"])
        for action in ("run", "rework"):
            self.run_state("dispatch", ws, dict(expected_revision=last["revision"],
                           agent="devflow-design", action=action), 2)
        decision = dict(type="authorize_rework", finding_key="sql::rc-idx", instruction="继续")
        request = dict(expected_revision=last["revision"], agent="devflow-design", user_event=decision)
        self.run_state("dispatch", ws, request, 2)
        decision["instruction"] = "授权 sql::rc-idx 再修复一次"
        authorized = self.run_state("dispatch", ws, request)
        self.assertEqual(authorized["open_findings"]["sql::rc-idx"]["failed_rework_count"], 2)
        self.run_state("record", ws, dict(expected_revision=authorized["revision"],
            execution_id=authorized["execution_id"], agent="devflow-design",
            result=dict(status="failed", requirement_id=r1["requirement_id"])))
        self.run_state("dispatch", ws, dict(expected_revision=authorized["revision"]+1,
                       agent="devflow-design"), 2)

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


    def test_batch_questions_out_of_order_partial_and_no_truncation(self):
        ws, record = self.flight("design")
        # 超 800 字符问题拒绝静默截断
        record["result"].update(status="waiting_user", question="超" * 801)
        self.run_state("record", ws, record, expect_code=2)
        # 批量 3 题
        record["result"].pop("question", None)
        record["result"]["questions"] = [
            {"id": "Q1", "question": "问题一", "impact": "范围"},
            {"id": "Q2", "question": "问题二", "impact": "分支"},
            {"id": "Q3", "question": "问题三", "impact": "容错"},
        ]
        r = self.run_state("record", ws, record)
        rev = r["revision"]
        ins = self.run_state("inspect", ws)
        ids = [q["id"] for q in ins["pending_questions"]]
        self.assertEqual(len(ids), 3)
        # 禁止仅传 answered_ids
        self.run_state("user-event", ws, dict(expected_revision=rev, type="answer", answered_ids=[ids[0]]), expect_code=2)
        # 多题时不指定 ID 拒绝盲删第 1 项
        self.run_state("user-event", ws, dict(expected_revision=rev, type="answer", answer="盲答"), expect_code=2)
        # 超 2000 字符答复拒绝静默截断
        self.run_state("user-event", ws, dict(expected_revision=rev, type="answer",
                                              answers=[{"id": ids[1], "answer": "答" * 2001}]), expect_code=2)
        # 乱序先答 Q2，Q1 与 Q3 必须保留
        r2 = self.run_state("user-event", ws, dict(expected_revision=rev, type="answer",
                                                   answers=[{"id": ids[1], "answer": "只改 A 仓"}]))
        rem = [q["id"] for q in self.run_state("inspect", ws)["pending_questions"]]
        self.assertEqual(rem, [ids[0], ids[2]])
        # 未答完禁止续派
        self.run_state("dispatch", ws, dict(expected_revision=r2["revision"], agent="devflow-design"), expect_code=2)
        # 补齐 Q1 和 Q3 后允许合并续派
        self.run_state("dispatch", ws, dict(
            expected_revision=r2["revision"], agent="devflow-design",
            user_event=dict(type="answer", answers=[
                {"id": ids[0], "answer": "不改公告"},
                {"id": ids[2], "answer": "始终容错"},
            ]),
        ))
        self.assertEqual(self.run_state("inspect", ws)["pending_questions"], [])

    def test_design_scope_gate_invalidate_requirement_and_delivery_waiting_user(self):
        self.create_repo("repo-a")
        self.create_repo("repo-b")
        self.create_repo("ref-gw")
        repo_a, repo_b, ref_gw = self.base / "repo-a", self.base / "repo-b", self.base / "ref-gw"
        r1 = self.run_state("init", payload={
            "source_type": "natural_language",
            "source_reference": "测试范围前置",
            "requirement_title": "范围门禁测试",
            "initial_dispatch": {"agent": "devflow-requirement"},
        })
        ws = Path(r1["workspace"])
        rdir = ws / "01-requirement"
        rdir.mkdir()
        rdoc = rdir / "需求说明文档.md"
        rdoc.write_text("# 需求", encoding="utf-8")
        r2 = self.run_state("record", ws, {
            "expected_revision": 1, "execution_id": r1["execution_id"], "agent": "devflow-requirement",
            "result": {
                "status": "completed", "requirement_id": r1["requirement_id"], "requirement_title": "范围门禁测试",
                "summary": "提取 2 个候选功能点", "document": str(rdoc),
                "candidate_features": [{"feature_id": "F-01", "title": "过滤生育金"}, {"feature_id": "F-02", "title": "公告"}],
                "attachments": [], "open_questions": ["是否改公告"], "read_limits": [], "reason": None,
            },
        })
        # 中断恢复 inspect 必须回传 candidate_features 和 design_scope
        ins = self.run_state("inspect", ws)
        self.assertEqual(len(ins["requirement_context"]["candidate_features"]), 2)
        self.assertFalse(ins["design_scope"]["aligned"])
        # 未对齐禁止派设计
        self.run_state("dispatch", ws, dict(expected_revision=r2["revision"], agent="devflow-design"), expect_code=2)
        # change_repos 与 reference_repos 重叠被拒
        self.run_state("user-event", ws, dict(
            expected_revision=r2["revision"], type="confirm_design_scope", scope_type="code",
            included_features=["F-01"], change_repos=[{"name": "repo-a", "path": str(repo_a)}],
            reference_repos=[{"name": "repo-a-alias", "path": str(repo_a)}],
        ), expect_code=2)
        # 全部排除不派设计
        r_ex = self.run_state("user-event", ws, dict(
            expected_revision=r2["revision"], type="confirm_design_scope", scope_type="excluded_all",
            included_features=[], excluded_features=["F-01", "F-02"],
        ))
        self.assertEqual(r_ex["status"], "stopped")
        self.run_state("dispatch", ws, dict(expected_revision=r_ex["revision"], agent="devflow-design"), expect_code=2)
        # 正常确认范围（先答复 open_questions 自动转入的待答问题）并派设计
        req_qids = [q["id"] for q in self.run_state("inspect", ws)["pending_questions"]]
        self.assertEqual(len(req_qids), 1)
        d1 = self.run_state("dispatch", ws, dict(
            expected_revision=r_ex["revision"], agent="devflow-design",
            user_event=dict(
                type="confirm_design_scope", scope_type="code",
                included_features=["F-02"],
                excluded_features=["F-01"],
                change_repos=[{"name": "repo-a", "path": str(repo_a)}, {"name": "repo-b", "path": str(repo_b)}],
                reference_repos=[{"name": "ref-gw", "path": str(ref_gw)}],
                excluded_notes=["不涉及其他工程"],
                answers=[{"id": req_qids[0], "answer": "不改公告，Authorization: Bearer DEMO"}],
            ),
        ))
        # 验证功能点保留原始稳定 ID（F-02 不错位成 F-01）且脱敏完整（日志不含答复正文）
        ins_after = self.run_state("inspect", ws)
        self.assertEqual(ins_after["design_scope"]["included_features"][0]["feature_id"], "F-02")
        self.assertEqual(ins_after["design_scope"]["excluded_features"][0]["feature_id"], "F-01")
        self.assertNotIn("DEMO", (ws / "task.json").read_text(encoding="utf-8"))
        self.assertNotIn("DEMO", (ws / "logs/flow-log.md").read_text(encoding="utf-8"))
        ddir = ws / "02-design"
        ddir.mkdir()
        ddoc = ddir / "设计文档.md"
        ddoc.write_text("# 设计", encoding="utf-8")
        # 交叉错配 repo-a -> repo_b 路径必须被拒（P1-02）
        self.run_state("record", ws, dict(
            expected_revision=d1["revision"], execution_id=d1["execution_id"], agent="devflow-design",
            result=dict(status="completed", requirement_id=r1["requirement_id"], summary="s", change_type="code",
                        document=str(ddoc), sql_files=[],
                        repositories=[{"name": "repo-a", "path": str(repo_b), "development_branch": "story_1"}]),
        ), expect_code=2)
        # 合法只含 repo-a 通过，且 ref-gw 不进入 repo_state
        r_des = self.run_state("record", ws, dict(
            expected_revision=d1["revision"], execution_id=d1["execution_id"], agent="devflow-design",
            result=dict(status="completed", requirement_id=r1["requirement_id"], summary="s", change_type="code",
                        document=str(ddoc), sql_files=[],
                        repositories=[{"name": "repo-a", "path": str(repo_a), "development_branch": "story_1"}]),
        ))
        self.assertEqual(list(self.run_state("inspect", ws)["repo_state"].keys()), ["repo-a"])
        # invalidate_requirement 后：既不能派设计，也不能重新 confirm_design 复活旧设计（P1-01）
        r_inv = self.run_state("user-event", ws, dict(
            expected_revision=r_des["revision"], type="invalidate_requirement", reason="需求变更重提",
        ))
        self.run_state("dispatch", ws, dict(expected_revision=r_inv["revision"], agent="devflow-design"), expect_code=2)
        self.run_state("dispatch", ws, dict(
            expected_revision=r_inv["revision"], agent="devflow-development",
            user_event=dict(type="confirm_design", instruction="试图复活旧设计"),
        ), expect_code=2)

    def test_delivery_waiting_user_persists_question_across_inspect(self):
        ws = self.reviewed(sql=False)
        ins0 = self.run_state("inspect", ws)
        d = self.run_state("dispatch", ws, dict(expected_revision=ins0["revision"], agent="devflow-delivery",
                                                actions=["api_docs", "collect"]))
        r = self.run_state("record", ws, dict(
            expected_revision=d["revision"], execution_id=d["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["api_docs", "collect"], status="waiting_user",
                        summary="缺代理归属", api_docs_status="blocked", collect_status="completed",
                        question="请确认对外代理工程名与路径前缀？", repositories=[], blockers=[
                            {"action": "api_docs", "object": "global", "reason": "缺代理名"}
                        ]),
        ))
        self.assertEqual(r["status"], "waiting_user")
        self.assertIn("api_docs", r["next_action"])
        ins = self.run_state("inspect", ws)
        self.assertEqual(len(ins["pending_questions"]), 1)
        self.assertEqual(ins["pending_questions"][0]["agent"], "devflow-delivery")
        self.assertIn("代理工程名", ins["pending_questions"][0]["question"])

    def test_cross_task_repo_lock_and_dev_verification_git_lock(self):
        self.create_repo("shared-repo")
        repo = self.base / "shared-repo"
        # 任务 1 进入开发在途占用 shared-repo
        t1 = self.run_state("init", payload=dict(source_type="zentao", requirement_id="80001", requirement_title="任务1"))
        ws1 = Path(t1["workspace"])
        (ws1 / "02-design").mkdir()
        d1doc = ws1 / "02-design/设计文档.md"
        d1doc.write_text("# D1", encoding="utf-8")
        d1 = self.run_state("dispatch", ws1, dict(
            expected_revision=1, agent="devflow-design",
            user_event=dict(type="confirm_design_scope", scope_type="code",
                            included_features=["F-01"], change_repos=[dict(name="shared-repo", path=str(repo))]),
        ))
        r1 = self.run_state("record", ws1, dict(
            expected_revision=d1["revision"], execution_id=d1["execution_id"], agent="devflow-design",
            result=dict(status="completed", requirement_id="80001", summary="s", change_type="code",
                        document=str(d1doc), sql_files=[],
                        repositories=[dict(name="shared-repo", path=str(repo), development_branch="story_72474_dup")]),
        ))
        dev1 = self.run_state("dispatch", ws1, dict(
            expected_revision=r1["revision"], agent="devflow-development",
            user_event=dict(type="confirm_design", instruction="确认"),
        ))
        # 任务 2 也试图开发同一个 shared-repo，必须被 LOCK_CONFLICT (exit=4) 拒绝
        t2 = self.run_state("init", payload=dict(source_type="zentao", requirement_id="80002", requirement_title="任务2"))
        ws2 = Path(t2["workspace"])
        (ws2 / "02-design").mkdir()
        d2doc = ws2 / "02-design/设计文档.md"
        d2doc.write_text("# D2", encoding="utf-8")
        d2 = self.run_state("dispatch", ws2, dict(
            expected_revision=1, agent="devflow-design",
            user_event=dict(type="confirm_design_scope", scope_type="code",
                            included_features=["F-01"], change_repos=[dict(name="shared-repo", path=str(repo))]),
        ))
        r2 = self.run_state("record", ws2, dict(
            expected_revision=d2["revision"], execution_id=d2["execution_id"], agent="devflow-design",
            result=dict(status="completed", requirement_id="80002", summary="s", change_type="code",
                        document=str(d2doc), sql_files=[],
                        repositories=[dict(name="shared-repo", path=str(repo), development_branch="story_80002_x")]),
        ))
        self.run_state("dispatch", ws2, dict(
            expected_revision=r2["revision"], agent="devflow-development",
            user_event=dict(type="confirm_design", instruction="确认"),
        ), expect_code=4)
        # 任务 1 中断且仓库存在 .git/index.lock 时，finish_verification 必须返回 waiting_user 而非 active
        ab = self.run_state("user-event", ws1, dict(
            expected_revision=dev1["revision"], type="abort_in_flight",
            execution_id=dev1["execution_id"], session_closed=True, reason="中断",
        ))
        lock_file = repo / ".git/index.lock"
        lock_file.write_text("lock", encoding="utf-8")
        try:
            ver = self.run_state("user-event", ws1, dict(
                expected_revision=ab["revision"], type="verify_pending", execution_id=dev1["execution_id"],
            ))
            self.assertEqual(ver["status"], "waiting_user")
        finally:
            lock_file.unlink(missing_ok=True)

    def test_api_contract_impact_three_state_gate_and_re_review_preservation(self):
        # 1. changed 场景（由真实 HTML 凭据写入）：伪报 not_applicable 拒绝；blocked+waiting_user/partial 允许落盘但不完结
        ws, record = self.review_task(False)
        report = self.render(ws, "proxy-a", api_contract_impact="changed", api_contract_reason="新增对外错误码")
        # 回执自带 invalidated=True 被拒（P1-05）
        bad = json.loads(json.dumps(record))
        bad["result"].update(review_passed=True, reports=[dict(
            type="code", repository_name="proxy-a", report_path=str(report),
            api_contract_impact="changed", invalidated=True,
        )])
        self.run_state("record", ws, bad, expect_code=2)
        record["result"].update(review_passed=True, reports=[dict(
            type="code", repository_name="proxy-a", report_path=str(report),
            api_contract_impact="changed", api_contract_reason="新增对外错误码",
        )])
        r_rev = self.run_state("record", ws, record)
        self.assertEqual(r_rev["status"], "waiting_user")
        self.assertEqual(self.run_state("inspect", ws)["review_api_contract_impact"], "changed")
        # 伪报 not_applicable 被拒
        ins = self.run_state("inspect", ws)
        d_del = self.run_state("dispatch", ws, dict(expected_revision=ins["revision"], agent="devflow-delivery",
                                                    actions=["api_docs", "collect"]))
        self.run_state("record", ws, dict(
            expected_revision=d_del["revision"], execution_id=d_del["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["api_docs", "collect"], status="completed",
                        summary="skip", api_docs_status="not_applicable", collect_status="completed", repositories=[]),
        ), expect_code=2)
        # changed 下返回 partial + api_docs_status=blocked + question 仍持久化问题并停在 waiting_user（P1-08）
        w = self.run_state("record", ws, dict(
            expected_revision=d_del["revision"], execution_id=d_del["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["api_docs", "collect"], status="partial",
                        summary="缺代理前缀", api_docs_status="blocked", collect_status="completed",
                        question="请提供代理前缀？", repositories=[],
                        blockers=[dict(action="api_docs", object="global", reason="缺代理")]),
        ))
        self.assertEqual(w["status"], "waiting_user")
        self.assertEqual(len(self.run_state("inspect", ws)["pending_questions"]), 1)

    def test_api_contract_impact_unknown_and_html_meta_guard(self):
        # HTML 无 api_contract_impact 元数据时，回执伪称 unchanged 必须被拒（P1-05）
        ws, record = self.review_task(False)
        report = self.render(ws, "proxy-a")
        bad = json.loads(json.dumps(record))
        bad["result"].update(review_passed=True, reports=[dict(
            type="code", repository_name="proxy-a", report_path=str(report), api_contract_impact="unchanged",
        )])
        self.run_state("record", ws, bad, expect_code=2)
        # 正常作为 unknown 记录
        record["result"].update(review_passed=True, reports=[dict(
            type="code", repository_name="proxy-a", report_path=str(report),
        )])
        self.run_state("record", ws, record)
        ins2 = self.run_state("inspect", ws)
        self.assertEqual(ins2["review_api_contract_impact"], "unknown")
        self.assertEqual(ins2["review_unknown_api_repos"], ["proxy-a"])
        d2 = self.run_state("dispatch", ws, dict(expected_revision=ins2["revision"], agent="devflow-delivery",
                                                 actions=["api_docs", "collect"]))
        # P1-06：summary 非空但缺少专用 api_docs_reason 必须被拒
        self.run_state("record", ws, dict(
            expected_revision=d2["revision"], execution_id=d2["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["api_docs", "collect"], status="completed",
                        summary="已核实交付", api_docs_status="not_applicable", collect_status="completed", repositories=[]),
        ), expect_code=2)
        # 提供专用 api_docs_reason 后允许通过
        ok = self.run_state("record", ws, dict(
            expected_revision=d2["revision"], execution_id=d2["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["api_docs", "collect"], status="completed",
                        summary="已核实交付", api_docs_reason="经核实仅改后端过滤逻辑",
                        api_docs_status="not_applicable", collect_status="completed", repositories=[]),
        ))
        self.assertEqual(ok["current_stage"], "WAITING_COMMIT")

    def test_rereview_changed_after_not_applicable_no_deadlock(self):
        # P0-02 回归：not_applicable -> 重评变为 changed -> 推送记录绝不抛异常死锁 -> 仅提示补 api_docs
        ws = self.reviewed(sql=False)
        # 补齐开发就绪结果以便合法触发重评
        st_path = ws / "task.json"
        st_data = json.loads(st_path.read_text(encoding="utf-8"))
        st_data["results"]["development"] = {"status": "completed", "ready_for_review": True, "invalidated": False}
        rr = ready_repo("proxy-a")
        st_data["repo_state"]["proxy-a"].update(
            dev_status="completed", current_branch="story_72474_dup", changed=True, changed_this_round=True,
            validation=rr["validation"], self_review=rr["self_review"], dev_blockers=[],
        )
        st_path.write_text(json.dumps(st_data, ensure_ascii=False), encoding="utf-8")
        self.delivery(ws, ["api_docs", "collect"], dict(api_docs_status="not_applicable", collect_status="completed"))
        # 不重新开发，直接重评并得出 changed
        ins = self.run_state("inspect", ws)
        rev = self.run_state("dispatch", ws, dict(expected_revision=ins["revision"], agent="devflow-code-review",
                                                  action="re_review", scope=["proxy-a"]))
        report = self.render(ws, "proxy-a", stamp=9, api_contract_impact="changed", api_contract_reason="新增字段")
        self.run_state("record", ws, dict(
            expected_revision=rev["revision"], execution_id=rev["execution_id"], agent="devflow-code-review",
            result=dict(status="completed", requirement_id="72474", review_passed=True, reports=[dict(
                type="code", repository_name="proxy-a", report_path=str(report), api_contract_impact="changed",
            )]),
        ))
        # 确认不兼容的旧 not_applicable 已自动失效为 not_requested，推送可正常落盘不死锁
        ins2 = self.run_state("inspect", ws)
        self.assertEqual(ins2["delivery_state"]["api_docs_status"], "not_requested")
        head = self.git("proxy-a", "rev-parse", "HEAD")
        d_push = self.run_state("dispatch", ws, dict(
            expected_revision=ins2["revision"], agent="devflow-delivery", actions=["push"], scope=["proxy-a"],
            push_mode="existing_local_head",
            authorization=dict(instruction="推送", actions=["push"], scope=["proxy-a"]),
        ))
        r_push = self.run_state("record", ws, dict(
            expected_revision=d_push["revision"], execution_id=d_push["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["push"], status="completed",
                        repositories=[dict(name="proxy-a", commit_hash=head, push_status="completed", pushed_head=head)]),
        ))
        self.assertEqual(r_push["current_stage"], "DELIVERY_RUNNING")
        self.assertIn("api_docs", r_push["next_action"])

    def test_concurrent_cross_task_repo_dispatch_mutex(self):
        # P0-01 回归：真实双进程同时派发同一仓库，只能有 1 个成功、另 1 个 LOCK_CONFLICT (exit=4)
        self.create_repo("race-repo")
        repo = self.base / "race-repo"
        ws_list = []
        revs = []
        for rid in ("81001", "81002"):
            t = self.run_state("init", payload=dict(source_type="zentao", requirement_id=rid, requirement_title="并发" + rid))
            ws = Path(t["workspace"])
            (ws / "02-design").mkdir()
            ddoc = ws / "02-design/设计文档.md"
            ddoc.write_text("# D", encoding="utf-8")
            d = self.run_state("dispatch", ws, dict(
                expected_revision=1, agent="devflow-design",
                user_event=dict(type="confirm_design_scope", scope_type="code",
                                included_features=["F-01"], change_repos=[dict(name="race-repo", path=str(repo))]),
            ))
            r = self.run_state("record", ws, dict(
                expected_revision=d["revision"], execution_id=d["execution_id"], agent="devflow-design",
                result=dict(status="completed", requirement_id=rid, summary="s", change_type="code",
                            document=str(ddoc), sql_files=[],
                            repositories=[dict(name="race-repo", path=str(repo), development_branch=f"story_{rid}_r")]),
            ))
            ws_list.append(ws)
            revs.append(r["revision"])
        procs = []
        for ws, rev in zip(ws_list, revs):
            cmd = [sys.executable, "-I", "-B", "-X", "utf8", str(SCRIPT), "state", "dispatch", str(ws)]
            body = json.dumps(dict(expected_revision=rev, agent="devflow-development",
                                   user_event=dict(type="confirm_design", instruction="确认")))
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, env={**os.environ, "DEVFLOW_WORKSPACE": str(self.work)})
            procs.append((p, body))
        for p, body in procs:
            p.stdin.write(body)
            p.stdin.close()
        codes = []
        for p, _ in procs:
            p.communicate(timeout=15)
            codes.append(p.returncode)
        codes.sort()
        self.assertEqual(codes, [0, 4])

    def test_reset_session_handoff_and_ordinary_reuse(self):
        ws, record = self.flight("design")
        record["outer_task_id"] = "ses_old_design"
        # P2-05：question 配合 questions=[] 允许正常落盘
        record["result"].update(status="waiting_user", question="确认方案？", questions=[])
        r1 = self.run_state("record", ws, record)
        # P2-03：reset_session="false"（字符串）必须被拒
        self.run_state("dispatch", ws, dict(
            expected_revision=r1["revision"], agent="devflow-design", reset_session="false",
            user_event=dict(type="answer", answer="用方案 A"),
        ), expect_code=2)
        # 普通答疑默认复用原会话
        d_reuse = self.run_state("dispatch", ws, dict(
            expected_revision=r1["revision"], agent="devflow-design",
            user_event=dict(type="answer", answer="用方案 A"),
        ))
        self.assertEqual(d_reuse["trusted_task_id"], "ses_old_design")
        self.assertIsNone(d_reuse["design_handoff"])
        # 记录完一次 waiting_user 后，其他角色也允许 reset_session=True（清空会话但不生成 design_handoff）
        r2 = self.run_state("record", ws, dict(
            expected_revision=d_reuse["revision"], execution_id=d_reuse["execution_id"], agent="devflow-design",
            outer_task_id="ses_old_design",
            result=dict(status="waiting_user", requirement_id="72474", summary="s", question="再确认？"),
        ))
        # design 角色 reset_session=True 清空会话并返回完整 design_handoff（含 rework_reason）
        d_reset = self.run_state("dispatch", ws, dict(
            expected_revision=r2["revision"], agent="devflow-design", reset_session=True,
            reason="开发者推翻旧探索方向",
            user_event=dict(type="answer", answer="推翻旧方向，重做"),
        ))
        self.assertIsNone(d_reset["trusted_task_id"])
        handoff = d_reset["design_handoff"]
        self.assertIsNotNone(handoff)
        self.assertIn("design_scope", handoff)
        self.assertIn("推翻旧探索方向", handoff["rework_reason"])
        self.assertEqual(len(handoff["answers"]), 2)
        self.assertIsNone(self.run_state("inspect", ws)["pending_verification"])


    def test_code_review_reset_session(self):
        # code-review 角色也支持 reset_session=True（复评不复用膨胀会话），且不生成 design_handoff
        ws_rev, rev_rec = self.review_task(False)
        rep1 = self.render(ws_rev, "proxy-a", failed=True)
        rev_rec["outer_task_id"] = "ses_old_rev"
        rev_rec["result"].update(
            status="changes_requested", review_passed=False,
            reports=[dict(type="code", repository_name="proxy-a", report_path=str(rep1))],
            findings=[dict(scope="proxy-a", root_cause_id="rc-1", severity="Major",
                           state="new", owner="devflow-development", title="fix")],
        )
        r_rev1 = self.run_state("record", ws_rev, rev_rec)
        d_dev = self.run_state("dispatch", ws_rev, dict(
            expected_revision=r_rev1["revision"], agent="devflow-development", action="fix", scope=["proxy-a"],
        ))
        repo_path = st.load_state(ws_rev / "task.json")["repo_state"]["proxy-a"]["path"]
        r_dev = self.run_state("record", ws_rev, dict(
            expected_revision=d_dev["revision"], execution_id=d_dev["execution_id"], agent="devflow-development",
            result=dict(status="completed", requirement_id="72474", summary="fixed",
                        ready_for_review=True, design_differences=[],
                        repositories=[dict(ready_repo("proxy-a"), path=repo_path)]),
        ))
        d_rev2 = self.run_state("dispatch", ws_rev, dict(
            expected_revision=r_dev["revision"], agent="devflow-code-review",
            action="re_review", scope=["proxy-a"], reset_session=True,
        ))
        self.assertIsNone(d_rev2["trusted_task_id"])
        self.assertIsNone(d_rev2["design_handoff"])

    def test_skip_re_review_requires_passed_review_and_explicit_instruction(self):
        # 1. 初评未通过前禁止跳过复评
        ws = self.reviewed(False)
        ins = self.run_state("inspect", ws)
        repo_path = st.load_state(ws / "task.json")["repo_state"]["proxy-a"]["path"]
        # 含糊指令（如“好的”）及否定句（如“不要跳过评审”）均被拒
        for bad_ins in ("好的，改一下日志", "不要跳过评审，先改一下"):
            self.run_state("dispatch", ws, dict(
                expected_revision=ins["revision"], agent="devflow-development", scope=["proxy-a"],
                user_event=dict(type="skip_re_review", instruction=bad_ins),
            ), expect_code=2)
        # 2. 已有已通过评审 + 开发者明确口语“无需评审，直接改”，允许跳过复评并直接进入交付
        d_dev = self.run_state("dispatch", ws, dict(
            expected_revision=ins["revision"], agent="devflow-development", scope=["proxy-a"],
            user_event=dict(type="skip_re_review", instruction="这个可以直接改动，无需 评审！"),
        ))
        r_dev = self.run_state("record", ws, dict(
            expected_revision=d_dev["revision"], execution_id=d_dev["execution_id"], agent="devflow-development",
            result=dict(status="completed", requirement_id="72474", summary="微调日志",
                        ready_for_review=True, design_differences=[],
                        repositories=[dict(ready_repo("proxy-a"), path=repo_path, changed_this_round=True)]),
        ))
        self.assertEqual(r_dev["status"], "waiting_user")
        state = st.load_state(ws / "task.json")
        self.assertTrue(state["results"]["review"]["review_passed"])
        self.assertTrue(state["results"]["review"]["re_review_skipped"]["authorized"])
        # 可直接派发交付而无需重跑 code-review
        d_del = self.run_state("dispatch", ws, dict(
            expected_revision=r_dev["revision"], agent="devflow-delivery", actions=["api_docs", "collect"],
        ))
        self.assertEqual(d_del["current_stage"], "DELIVERY_RUNNING")
        self.run_state("record", ws, dict(
            expected_revision=d_del["revision"], execution_id=d_del["execution_id"], agent="devflow-delivery",
            result=dict(requirement_id="72474", actions=["api_docs", "collect"], status="completed",
                        summary="done", api_docs_status="not_applicable", api_docs_reason="仅微调日志",
                        collect_status="completed", repositories=[]),
        ))
        # 3. 若带 skip_re_review 的开发失败/阻塞，则必须作废旧评审并阻止直接交付
        ins2 = self.run_state("inspect", ws)
        d_dev2 = self.run_state("dispatch", ws, dict(
            expected_revision=ins2["revision"], agent="devflow-development", scope=["proxy-a"],
            user_event=dict(type="skip_re_review", instruction="再改一行，跳过复评"),
        ))
        r_fail = self.run_state("record", ws, dict(
            expected_revision=d_dev2["revision"], execution_id=d_dev2["execution_id"], agent="devflow-development",
            result=dict(status="failed", requirement_id="72474", summary="失败",
                        ready_for_review=False, design_differences=[], repositories=[]),
        ))
        self.assertFalse(st.load_state(ws / "task.json")["results"]["review"]["review_passed"])
        # 开发未就绪时，即使在 dispatch(devflow-delivery) 传 skip_re_review 也必须拦截
        self.run_state("dispatch", ws, dict(
            expected_revision=r_fail["revision"], agent="devflow-delivery", actions=["api_docs", "collect"],
            user_event=dict(type="skip_re_review", instruction="不用代码评审，直接进交付"),
        ), expect_code=2)
        # 4. 重派普通开发完成后，支持在 dispatch(devflow-delivery) 事后传 skip_re_review 恢复放行（复现中断重派场景）
        d_dev3 = self.run_state("dispatch", ws, dict(
            expected_revision=r_fail["revision"], agent="devflow-development", scope=["proxy-a"],
        ))
        r_dev3 = self.run_state("record", ws, dict(
            expected_revision=d_dev3["revision"], execution_id=d_dev3["execution_id"], agent="devflow-development",
            result=dict(status="completed", requirement_id="72474", summary="重试微调成功",
                        ready_for_review=True, design_differences=[],
                        repositories=[dict(ready_repo("proxy-a"), path=repo_path, changed_this_round=True)]),
        ))
        d_del2 = self.run_state("dispatch", ws, dict(
            expected_revision=r_dev3["revision"], agent="devflow-delivery", actions=["api_docs", "collect"],
            user_event=dict(type="skip_re_review", instruction="不用代码评审，直接进入交付阶段"),
        ))
        self.assertEqual(d_del2["current_stage"], "DELIVERY_RUNNING")
        self.assertTrue(st.load_state(ws / "task.json")["results"]["review"]["review_passed"])

    def test_tweak_fast_path_inherits_previous_self_review(self):
        ws = self.reviewed(False)
        ins = self.run_state("inspect", ws)
        repo_path = st.load_state(ws / "task.json")["repo_state"]["proxy-a"]["path"]
        d_tweak = self.run_state("dispatch", ws, dict(
            expected_revision=ins["revision"], agent="devflow-development", action="tweak", scope=["proxy-a"],
        ))
        self.assertTrue(d_tweak["fast_path"])
        # 仅传 static_check、省略 self_review 与 compilation/unit_test，状态机自动沿用上轮已通过证据
        r_tweak = self.run_state("record", ws, dict(
            expected_revision=d_tweak["revision"], execution_id=d_tweak["execution_id"], agent="devflow-development",
            result=dict(
                status="completed", requirement_id="72474", summary="仅微调日志",
                ready_for_review=True, design_differences=[],
                repositories=[dict(
                    name="proxy-a", path=repo_path, development_branch="story_72474_dup",
                    current_branch="story_72474_dup", status="completed", changed=True, changed_this_round=True,
                    validation=dict(static_check=dict(status="passed", evidence="局部日志核对通过")),
                    blockers=[],
                )],
            ),
        ))
        self.assertEqual(r_tweak["status"], "active")
        repo_state = st.load_state(ws / "task.json")["repo_state"]["proxy-a"]
        self.assertEqual(repo_state["self_review"]["code_quality"]["inherited_from"], "previous_dev")
        self.assertEqual(repo_state["validation"]["compilation"]["inherited_from"], "previous_dev")

if __name__ == "__main__":
    unittest.main()
