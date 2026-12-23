"""用虚构数据检查 HTML 报告，所有生成物只留在临时目录。"""

import json
import re
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1] / "skills/devflow-tongban-code-review-report"
sys.path.insert(0, str(SKILL / "scripts"))
import render_review_report as report


class ReportFixture(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.out = Path(temp.name).resolve()
        schema = (SKILL / "references" / self.schema).read_text(encoding="utf-8")
        self.data = json.loads(schema.split("```json\n")[1].split("\n```")[0])

    def cli(self, *args):
        return subprocess.run(
            [sys.executable, "-B", str(SKILL / "scripts/render_review_report.py"),
             "--output-dir", str(self.out), "--input", *(args or ["-"])],
            input=json.dumps(self.data, ensure_ascii=False), capture_output=True, encoding="utf-8",
        )


class ReportTests(ReportFixture):
    schema = "report-data-schema.md"

    def setUp(self):
        super().setUp()
        self.issue = self.data["issues"][0]

    def test_documented_cli_and_duplicate(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        target = Path(result.stdout.strip())
        self.assertEqual(target.parent, self.out)
        self.assertEqual(target.name, "example-service_story_72474_待审核增加判重功能_#72474_20260821-153000.html")
        original = target.read_bytes()
        self.issue["title"] = "第二次尝试"
        duplicate = self.cli()
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertFalse(duplicate.stdout)
        self.assertIn("禁止覆盖", duplicate.stderr)
        self.assertEqual(target.read_bytes(), original)
        self.assertEqual(list(self.out.iterdir()), [target])

    def test_managed_metadata_is_unique_and_escaped(self):
        self.data["_devflow"] = {"execution_id": "exec-1</script><script>"}
        html = report.generate(self.data, self.out).read_text(encoding="utf-8")
        self.assertEqual(html.count('id="devflow-report-meta"'), 1)
        raw = html.split('id="devflow-report-meta">')[1].split("</script>")[0]
        self.assertNotIn("<", raw)
        self.assertEqual(json.loads(raw)["execution_id"], self.data["_devflow"]["execution_id"])

    def test_file_input_without_issues(self):
        self.data.update(issues=[], review_conclusion="评审通过")
        input_path = self.out / "input.json"
        input_path.write_text(json.dumps(self.data), encoding="utf-8")
        result = self.cli(str(input_path))
        self.assertEqual(result.returncode, 0, result.stderr)
        content = Path(result.stdout.strip()).read_text(encoding="utf-8")
        self.assertIn("未发现需要报告的问题", content)
        self.assertIn('class="conclusion pass">评审通过', content)

    def test_severity_combinations(self):
        for mask in range(16):
            issues = [dict(self.issue, severity=s) for i, s in enumerate(report.SEVERITIES) if mask & (1 << i)]
            verdict = ("评审不通过" if mask & 3 else "暂停，等待开发者确认" if mask & 8
                       else "评审通过，但存在建议修改项" if mask & 4 else "评审通过")
            data = dict(self.data, issues=issues[::-1], review_conclusion=verdict)
            path = report.generate(data, self.out / str(mask))
            content = path.read_text(encoding="utf-8")
            self.assertEqual(re.findall(r'<span class="badge \w+">([^<]+)</span>', content),
                             [i["severity"] for i in issues])
            self.assertIn(verdict, content)
            self.assertEqual(content.count("<h2>"), 4)

    def test_literal_evidence_and_multiple_locations(self):
        self.data["development_branch"] = "story/测试"
        self.issue.update(evidence='{{REVIEW_CONCLUSION}} {{VALUE}} <T> && "比较"',
                          related_locations=[{"file": "src/Job.java", "line": 81},
                                             {"file": "src/Job.java", "line": "81"}])
        path = report.generate(self.data, self.out)
        content = path.read_text(encoding="utf-8")
        self.assertIn("story_测试", path.name)
        self.assertIn("story/测试", content)
        self.assertIn("{{REVIEW_CONCLUSION}} {{VALUE}} &lt;T&gt; &amp;&amp; &quot;比较&quot;", content)
        self.assertEqual(content.count("src/Job.java:81"), 1)
        self.assertEqual(content.count("<article "), 1)

    def test_invalid_input(self):
        for key, value in (("review_conclusion", "评审通过"), ("review_time", "2026-02-30 12:00:00"),
                           ("issues", None), ("repository_name", True)):
            with self.assertRaisesRegex(ValueError, key):
                report.generate(dict(self.data, **{key: value}), self.out)
        for key, value in (("line", "40-2"), ("line", 0), ("severity", "OK"),
                           ("basis", "  "), ("related_locations", [{}])):
            with self.assertRaisesRegex(ValueError, key):
                report.generate(dict(self.data, issues=[dict(self.issue, **{key: value})]), self.out)
        self.assertFalse(list(self.out.iterdir()))

    def test_incorrect_counts_never_published(self):
        with patch.object(report, "render_summary", return_value=""):
            with self.assertRaisesRegex(ValueError, "汇总"):
                report.generate(self.data, self.out)
        self.assertFalse(list(self.out.iterdir()))

    def test_missing_template_key(self):
        with self.assertRaisesRegex(ValueError, "ISSUE_DETAILS"):
            report.render(self.data, report.validate(self.data), "<html></html>")


class SqlReportTests(ReportFixture):
    schema = "sql-report-data-schema.md"

    def setUp(self):
        super().setUp()
        self.files = self.data["sql_files"]
        self.stmt = self.files[0]["statements"][0]

    def test_combined_report_and_duplicate(self):
        result = self.cli()
        self.assertEqual(result.returncode, 0, result.stderr)
        path = Path(result.stdout.strip())
        self.assertEqual(path.name, "SQL评审报告_#72474_20261216-140000.html")
        content = path.read_text(encoding="utf-8")
        self.assertEqual(content.count("<details open>"), 3)
        self.assertIn("1 个已确认问题，1 项待确认", content)
        self.assertIn("example_archive.sql:1-2", content)
        self.assertIn("本条适用检查项已通过", content)
        self.assertNotIn("开发分支", content)
        self.assertNotIn("仓库名称", content)
        self.assertIn("禁止覆盖", self.cli().stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), content)
        self.assertEqual(list(self.out.iterdir()), [path])

    def test_shared_pending_and_escaping(self):
        self.data["issues"].pop(0)
        self.data["review_conclusion"] = "暂停，等待开发者确认"
        self.stmt.update(issue_ids=["B"], line=1, sql="SELECT '<T>;{{FILES}}';")
        content = report.generate(self.data, self.out).read_text(encoding="utf-8")
        self.assertIn("&lt;T&gt;;{{FILES}}", content)
        self.assertIn("0 个已确认问题，1 项待确认", content)
        self.assertIn("example_db.sql:1", content)
        self.assertIn("example_archive.sql:1-2", content)
        self.assertEqual(content.count("<li>"), 1)
        self.assertIn("conclusion pause", content)

    def test_pass_and_advice(self):
        self.files.pop()
        self.data["issues"].pop()
        self.data["issues"][0]["severity"] = "Minor"
        self.data["review_conclusion"] = "评审通过，但存在建议修改项"
        advice = report.generate(self.data, self.out).read_text(encoding="utf-8")
        self.assertIn("conclusion advice", advice)
        self.assertNotIn("<h2>待确认项", advice)
        self.files[0]["statements"].pop(0)
        self.data.update(issues=[], review_conclusion="评审通过", review_time="2026-12-16 15:00:00")
        passed = report.generate(self.data, self.out).read_text(encoding="utf-8")
        self.assertIn("conclusion pass", passed)
        self.assertNotIn("<table>", passed)
        self.assertEqual(len(list(self.out.iterdir())), 2)

    def test_reject_incomplete_input(self):
        for change in (dict(sql_files=[]), dict(sql_files=self.files * 2),
                       dict(sql_files=[dict(self.files[0], statements=[])]),
                       dict(review_conclusion="评审通过"), dict(repository_name="unused"),
                       dict(issues=self.data["issues"] * 2), dict(report_type="code")):
            with self.assertRaises(ValueError):
                report.generate(dict(self.data, **change), self.out)
        for change in (dict(issue_ids=["C"]), dict(issue_ids=None), dict(issue_ids=["A", "A"]),
                       dict(issue_ids=[]), dict(sql=" "), dict(line="1-8")):
            with self.assertRaises(ValueError):
                with patch.dict(self.stmt, change):
                    report.generate(self.data, self.out)
        self.assertFalse(list(self.out.iterdir()))

    def test_reject_lost_statements(self):
        with patch.object(report, "sql_statement", return_value=""):
            with self.assertRaisesRegex(ValueError, "语句不完整"):
                report.generate(self.data, self.out)
        self.assertFalse(list(self.out.iterdir()))


if __name__ == "__main__":
    unittest.main()
