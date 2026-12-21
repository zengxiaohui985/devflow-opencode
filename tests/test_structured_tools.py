"""安装到临时目录，驱动真实工具和 Python，完全不访问禅道或模型。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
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

    def call(self, name, role="orchestrator", error=None, **args):
        js = """
          const tools = await import(process.argv[1])
          const chunks = []
          for await (const bytes of process.stdin) chunks.push(bytes)
          const input = JSON.parse(Buffer.concat(chunks).toString('utf8'))
          const ctx = {agent: process.argv[3], abort: new AbortController().signal}
          try { console.log(await tools[process.argv[2]].execute(input, ctx)) }
          catch (e) { console.error(e.message); process.exitCode = 1 }
        """
        p = subprocess.run(["node", "--input-type=module", "-e", js, self.module.as_uri(),
                            name, "devflow-" + role], cwd=self.base, timeout=20,
                           input=json.dumps(args, ensure_ascii=False).encode(), capture_output=True)
        if error:
            self.assertNotEqual(p.returncode, 0)
            self.assertIn(error, p.stderr.decode())
            return
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        return json.loads(p.stdout)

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
        dispatch = dict(expected_revision=2, agent="devflow-design")
        self.assertEqual(self.call("state_dispatch", workspace=ws, payload=dispatch)["revision"], 3)
        self.call("state_dispatch", workspace=ws, payload=dispatch, error="REVISION_CONFLICT")

    def test_fixed_entry(self):
        self.call("state_init", role="requirement", payload={}, error="仅允许")
        self.call("state_init", payload="{}", error="JSON 对象")
        self.call("root", command="test", error="参数")
        self.call("fetch", role="requirement", workspace=str(self.root), story_id="--help", error="编号")
        self.call("state_inspect", workspace="relative", error="绝对路径")
        self.call("state_dispatch", workspace=str(self.root), payload={"force_recover": True}, error="在途")
        self.assertEqual(list(self.root.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
