"""离线回归：只使用虚构需求、内存响应和临时文件。"""

import json
import os
import sys
import unittest
from email.message import Message
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/devflow-tongban-zentao-fetch/scripts"))
from fetch import Client, FetchError, fetch, main, normalize, story_number


def reply(data, mime="application/json"):
    stream = BytesIO(data if isinstance(data, bytes) else json.dumps(data).encode())
    stream.headers = Message()
    stream.headers["Content-Type"] = mime
    return stream


class FetchTests(unittest.TestCase):
    def setUp(self):
        config = patch.dict(os.environ, {"ZENTAO_URL": "https://example.org/z/api.php/v1",
                                         "ZENTAO_TOKEN": "placeholder"}, clear=True)
        config.start()
        self.addCleanup(config.stop)
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.client = Client(8)
        self.client.open = Mock()
        self.story = {"id": 23, "title": "测试", "spec": "原规则：每天执行"}

    def test_selectors(self):
        for path in ("story-view-23.html", "story-23.html", "story/23", "stories/23",
                     "?storyId=23", "?storyID=23", "?m=story&id=23"):
            self.assertEqual(story_number(None, "https://example.org/" + path), 23)
        for path in ("story-0.html", "bug-view-23.html?id=23", "story-23.html?storyID=24", "?id=23"):
            with self.assertRaises(FetchError):
                story_number(None, "https://example.org/" + path)

    def test_change_only_in_comments(self):
        self.story["actions"] = [
            {"action": "assigned", "comment": "<img src='/file-read-1.png'>", "date": "2026-05-02"},
            {"action": "edited", "comment": "<p>改成每周一</p>", "date": "2026-05-01",
             "actor": {"realname": "甲"}, "history": [{"old": "每月"}]},
            {"action": "commented", "comment": "<p>&nbsp;<br></p>"}]
        self.client.open.side_effect = [reply({"data": self.story}), reply(b"PNG", "image/png")]
        data = fetch(self.client, 23, self.directory)
        self.assertEqual(data["description"], "原规则：每天执行")
        self.assertEqual(data["comments"], [
            {"content": "改成每周一", "author": "甲", "time": "2026-05-01"},
            {"content": "![图片](<image-1.png>)", "time": "2026-05-02"}])
        self.assertNotIn("每月", str(data))
        self.assertEqual(Path(data["images"][0]["path"]).read_bytes(), b"PNG")

    def test_fields_and_links(self):
        self.story.update(spec='<p>阈值 &lt; 0.95</p><ol start="2"><li>保存</li></ol>'
                          '<table><tr><td colspan="2">字段</td></tr></table>'
                          '<a href="https://other.example/doc">文档</a>',
                          verify='<pre>{"required":false}</pre>', actions=[{"comment": ""}])
        result = normalize(self.story, str)
        for fragment in ("阈值 < 0.95", "2. 保存", '<td colspan="2">字段</td>', "https://other.example/doc"):
            self.assertIn(fragment, result["description"])
        self.assertIn('{"required":false}', result["acceptance"])
        self.assertNotIn("comments", result)

    def test_missing_time_keeps_order_and_repetitions(self):
        self.story["actions"] = [
            {"comment": "<p><strong>&nbsp;</strong></p>"},
            {"comment": "第二版", "date": "2026-05-03"},
            {"comment": "内容待讨论"},
            {"comment": "第二版", "date": "2026-05-02"}]
        comments = normalize(self.story, str)["comments"]
        self.assertEqual([c["content"] for c in comments], ["第二版", "内容待讨论", "第二版"])
        self.assertNotIn("time", comments[1])

    def test_files_and_partial_results(self):
        (self.directory / "规则.pdf").write_bytes(b"old")
        self.story.update(files={"9": {"id": 9, "title": "规则", "extension": "pdf", "webPath": "/9"}},
                          attachments=[{"id": "9", "url": "/9"}, {"id": 10}, {"id": 11, "url": "/login"}],
                          file={"id": 12, "url": "/12", "name": "../doc.txt"},
                          actions=[{"comment": '<img src="/9"><img src="https://other.example/file">'}])
        self.client.open.side_effect = [reply(self.story), reply(b"%PDF", "application/pdf"),
                                        reply(b"<html>login", "text/html"), reply(b"doc", "text/plain")]
        result = fetch(self.client, 23, self.directory)
        self.assertTrue(result["partial"])
        self.assertEqual(self.client.open.call_count, 4)
        self.assertEqual((self.directory / "规则.pdf").read_bytes(), b"old")
        self.assertEqual((self.directory / "9-规则.pdf").read_bytes(), b"%PDF")
        self.assertIn("9-规则.pdf", result["comments"][0]["content"])
        self.assertEqual(result["images"][1]["error"], "EXTERNAL_URL")
        self.assertEqual(len(result["attachments"]), 4)
        self.assertEqual(len(list(self.directory.iterdir())), 3)

    def test_incomplete_download(self):
        response = reply(b"half", "application/pdf")
        response.headers["Content-Length"] = "100"
        self.client.open.return_value = response
        with self.assertRaisesRegex(FetchError, "INCOMPLETE_FILE"):
            self.client.download("/file", self.directory, "a.pdf", "1")
        self.assertFalse(list(self.directory.iterdir()))

    def test_auth_and_timeout(self):
        self.client.token = ""
        self.client.open.side_effect = [reply({"token": "example"}), reply(self.story)]
        with patch.dict(os.environ, ZENTAO_ACCOUNT="sample", ZENTAO_PASSWORD="sample"):
            self.assertEqual(self.client.story(23), self.story)
        login, read = self.client.open.call_args_list
        self.assertEqual(login.args[0].get_method(), "POST")
        self.assertEqual(read.args[0].get_method(), "GET")
        self.assertEqual(read.args[0].full_url, "https://example.org/z/api.php/v1/stories/23")
        self.assertEqual(login.kwargs["timeout"], read.kwargs["timeout"])
        self.assertNotIn("Token", login.args[0].headers)

    def test_invalid_response(self):
        for data in ({"id": 24}, {"id": 23, "title": "无内容"}, {"status": "fail"}, []):
            self.client.open.return_value = reply(data)
            with self.assertRaises(FetchError):
                fetch(self.client, 23, self.directory)

    def test_cli(self):
        with patch.object(Client, "_json", return_value=self.story), \
                patch.object(sys, "argv", ["fetch", "--story-id", "23", "--attachment-dir", str(self.directory)]), \
                patch.object(sys, "stdout", new_callable=StringIO) as output:
            self.assertEqual(main(), 0)
            self.assertEqual(json.loads(output.getvalue())["description"], self.story["spec"])


if __name__ == "__main__":
    unittest.main()
