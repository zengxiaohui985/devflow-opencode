"""仅写临时目录；通过安装后真实工作区命令检查接口交付。"""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

KIT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("installer", KIT / "install.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
sys.path.insert(0, str(KIT / "devflow-skills/skills/devflow-tongban-api-docs/scripts"))
import merge_api_docs as api


def entry(uri="/api/user/query", proxy="shspacelife", method="POST", change="新增"):
    body = f"""#### 基础信息

| 项目 | 内容 |
| :--- | :--- |
| 接口路径（URI） | `{uri}` |
| 请求方式（Method） | {method} |
| Content-Type | 无 |

#### 请求参数

| 参数名 | 类型 | 参数含义 | 是否必填 | 备注 |
| :--- | :--- | :--- | :--- | :--- |
| region | String | 区划 | 否 | Query |

#### 响应参数

| 参数名 | 类型 | 参数含义 | 备注 |
| :--- | :--- | :--- | :--- |
| id | String | 编号 | 无 |

#### 报文示例

`{method} {uri}?region=01`

```json
{{"id":"A01"}}
```

#### 备注说明

无"""
    return dict(proxy=proxy, method=method, path=uri, change=change, name="查询用户",
                body=body, sha256=None, summary="区划字段")


class ApiDelivery(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.library = self.base / "文档 资料/本地 接口库"
        self.work = self.base / "工作区"
        self.task = self.workspace("100-测试")
        cfg = self.base / "运行 配置"
        env = patch.dict(os.environ, {"DEVFLOW_API_DOCS": str(self.library)})
        env.start()
        self.addCleanup(env.stop)
        files = installer.payload(cfg, self.work)
        installer.sync_files(cfg, files, lambda: None)
        self.cmd = cfg / "scripts/devflow_workspace.py"
        self.delivery = (cfg / "agents/devflow-delivery.md").read_text(encoding="utf-8")

    def workspace(self, name):
        folder = self.work / name
        folder.mkdir(parents=True)
        (folder / "task.yaml").write_text("requirement_id: " + name.split("-")[0], encoding="utf-8")
        return folder

    def call(self, *items, op="merge", output=None, fail=False):
        result = subprocess.run([sys.executable, "-I", "-B", str(self.cmd), "api-docs",
                                 op, str(self.task)], encoding="utf-8", capture_output=True,
                                env={**os.environ, "DEVFLOW_WORKSPACE": str(self.work)},
                                input=json.dumps(dict(interfaces=items, output_sha256=output),
                                                 ensure_ascii=False))
        if fail:
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(result.stdout)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_switch_requires_update_and_preserves_original(self):
        self.call(entry())
        original = next(self.library.rglob("*.md"))
        before = original.read_bytes()
        other = self.base / "另一处"
        os.environ.pop("DEVFLOW_API_DOCS")
        self.assertIn("未设置 DEVFLOW_API_DOCS", self.call(entry(), fail=True))
        os.environ["DEVFLOW_API_DOCS"] = str(other)
        self.assertIn("不一致", self.call(entry(), fail=True))
        self.assertFalse(other.exists())
        cfg = self.cmd.parents[1]
        installer.sync_files(cfg, installer.payload(cfg, self.work), lambda: None, update=True)
        self.task = self.workspace("101-另一次需求")
        self.call(entry())
        self.assertTrue((other / original.relative_to(self.library)).is_file())
        self.assertEqual(original.read_bytes(), before)
        role = (cfg / "agents/devflow-delivery.md").read_text(encoding="utf-8")
        self.assertIn(other.as_posix(), role)
        self.assertNotIn(self.library.as_posix(), role)

    def test_create_backfill_group_and_select(self):
        a, b = entry(), entry(proxy="areaspace", change="修改")
        c = entry("/api/user/{id}", method="GET")
        preview = self.call(a, b, c, op="inspect")
        self.assertFalse(self.library.exists())
        self.assertTrue(all(not i["sha256"] for i in preview["interfaces"]))
        result = self.call(a, b, c)
        files = result["interfaces"]
        self.assertEqual([f["action"] for f in files], ["创建", "补建", "创建"])
        self.assertEqual(Path(files[0]["file"]), self.library / "shspacelife/api/user/POST-query.md")
        self.assertTrue(Path(files[2]["file"]).name == "GET-{id}.md")
        doc = Path(result["output"]).read_text(encoding="utf-8")
        self.assertIn("## 1. areaspace", doc)
        self.assertIn("### 2.2 接口名称", doc)
        self.assertEqual(doc.count("#### 基础信息"), 3)
        self.assertEqual(doc.count("## 变更历史"), 1)
        self.assertNotIn(str(self.base), doc)
        self.assertIn("devflow_api_merge: allow", self.delivery)
        self.assertIn("edit: deny", self.delivery)

    def test_delta_snapshot_and_retry(self):
        first = self.call(entry(), entry(proxy="other"))
        saved = Path(first["output"])
        original = saved.read_bytes()
        self.task = self.workspace("101-新增需求")
        edit = dict(proxy="shspacelife", method="POST", path="/api/user/query",
                    sha256=first["interfaces"][0]["sha256"], change="修改",
                    edits=[{"old": "区划 | 否", "new": "区划 | 是"}], summary="区划改为必填")
        result = self.call(edit)
        self.assertEqual(result["interfaces"][0]["action"], "更新")
        text = Path(result["output"]).read_text(encoding="utf-8")
        self.assertNotIn("other", text)
        self.assertIn("区划 | 是", text)
        self.assertIn("A01", text)
        self.assertEqual(saved.read_bytes(), original)
        self.assertIn("单篇已变化", self.call(edit, fail=True))
        edit.update(sha256=result["interfaces"][0]["sha256"], edits=[])
        self.assertIn("合并件已变化", self.call(edit, fail=True))
        retry = self.call(edit, output=result["output_sha256"])
        self.assertEqual(retry["interfaces"][0]["action"], "沿用")
        self.assertEqual(result["output_sha256"], retry["output_sha256"])

    def test_managed_output_after_not_applicable_and_external_edit(self):
        first = self.call(entry())
        state = self.task / "task.json"
        def history(output):
            state.write_text(json.dumps(dict(delivery_state=dict(
                api_merge=None, last_api_output_sha256=output))), encoding="utf-8")
        history(first["output_sha256"])
        second = api.run("merge", self.library, self.task, dict(
            interfaces=[entry("/second")], output_sha256=first["output_sha256"]))
        history(second["output_sha256"])
        target = Path(second["output"])
        target.write_bytes(b"external edit")
        with self.assertRaisesRegex(ValueError, "历史摘要"):
            api.run("merge", self.library, self.task, dict(interfaces=[entry("/third")],
                    output_sha256=api.digest(target.read_bytes())))
        self.assertEqual(target.read_bytes(), b"external edit")

    def test_reject_invalid_batch_before_writing(self):
        a = entry()
        for bad in [a, entry("/../x"), entry("/api/?x"), entry(proxy=".."),
                    dict(entry("/b"), body="空文档"),
                    dict(entry("/c"), body=entry("/c")["body"].replace('{"id":"A01"}', '{bad}')),
                    dict(entry("/d"), body=entry()["body"])]:
            with self.subTest(path=bad["path"]), self.assertRaises(ValueError):
                api.run("merge", self.library, self.task, dict(interfaces=[a, bad], output_sha256=None))
        self.assertFalse(self.library.exists())
        self.assertFalse((self.task / "04-delivery").exists())
        self.assertIn("没有入口", self.call(fail=True))

    def test_delete_and_ambiguous_edit(self):
        a = entry()
        first = self.call(a)
        a.update(sha256=first["interfaces"][0]["sha256"], change="修改")
        self.task = self.workspace("102-删除")
        a.pop("body")
        self.assertIn("不唯一", self.call(dict(a, edits=[dict(old="无", new="是")]), fail=True))
        result = self.call(dict(a, change="删除", summary="停用查询", body="已删除，停止调用"))
        doc = Path(result["output"]).read_text(encoding="utf-8")
        self.assertNotIn("A01", doc)
        self.assertIn("已删除", doc)
        self.assertIn("POST /api/user/query", doc)

    def test_link_and_wrong_task(self):
        outside = self.base / "外部"
        outside.mkdir()
        self.library.mkdir(parents=True)
        try:
            (self.library / "shspacelife").symlink_to(outside, target_is_directory=True)
        except OSError as e:
            self.skipTest(str(e))
        self.assertIn("链接", self.call(entry(), fail=True))
        self.assertFalse(list(outside.iterdir()))
        self.task = outside
        self.assertIn("直接子目录", self.call(entry(), fail=True))

    def test_rollback(self):
        initial = self.call(entry())
        old = Path(initial["interfaces"][0]["file"])
        data = old.read_bytes()
        self.task = self.workspace("103-写失败")
        update = dict(entry(), sha256=api.digest(data), change="删除", body="已删除")
        write = api.write

        def fail_output(path, before, after):
            if path.name == "接口文档.md":
                raise OSError("模拟写入失败")
            write(path, before, after)
        with patch.object(api, "write", side_effect=fail_output), self.assertRaises(OSError):
            api.run("merge", self.library, self.task,
                    dict(interfaces=[update, entry("/new")], output_sha256=None))
        self.assertEqual(old.read_bytes(), data)
        self.assertFalse((self.library / "shspacelife/POST-new.md").exists())


if __name__ == "__main__":
    unittest.main()
