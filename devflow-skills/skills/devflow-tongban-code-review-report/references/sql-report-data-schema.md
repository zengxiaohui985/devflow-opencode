# SQL 评审报告数据格式

仅接收已完成的静态评审结果。调用方须先核对本轮设计清单和文件内容，不能把未读、空白、只有注释或尚未审完的 SQL 当成通过。示例为虚构数据：

```json
{
  "report_type": "sql",
  "requirement_id": "72474",
  "review_time": "2026-12-16 14:00:00",
  "sql_files": [
    {
      "file": "72474-192.0.2.10-example_db.sql",
      "dialect": "MySQL 8",
      "statements": [
        {
          "line": "1-4",
          "title": "查询尚未标记的待审核记录",
          "sql": "SELECT question_id\nFROM review_queue\nWHERE audit_status = 'PENDING'\n  AND duplicate_tag = NULL;",
          "issue_ids": [
            "A"
          ]
        },
        {
          "line": "6-9",
          "title": "统计已标记的待审核记录",
          "sql": "SELECT COUNT(*)\nFROM review_queue\nWHERE audit_status = 'PENDING'\n  AND duplicate_tag = 'Y';",
          "issue_ids": []
        }
      ]
    },
    {
      "file": "72474-192.0.2.11-example_archive.sql",
      "dialect": "MySQL 8",
      "statements": [
        {
          "line": "1-2",
          "title": "为历史记录增加唯一索引",
          "sql": "CREATE UNIQUE INDEX uk_archive_question_id\nON review_archive (question_id);",
          "issue_ids": [
            "B"
          ]
        }
      ]
    }
  ],
  "issues": [
    {
      "id": "A",
      "severity": "Major",
      "basis": "5.1 · NULL 比较",
      "title": "判空条件错误",
      "description": "示例设计以 NULL 表示未标记，等号比较无法选中这些记录。",
      "impact": "跑批漏掉应判重的待审核问题。",
      "suggestion": "第 4 行改用 duplicate_tag IS NULL。"
    },
    {
      "id": "B",
      "severity": "Needs manual confirmation",
      "basis": "通办 · 索引与约束",
      "title": "历史记录的唯一性尚未核实",
      "description": "缺少已有记录的唯一性核查结果。",
      "impact": "无法确认能否建立唯一索引，不能认定已有重复记录。",
      "suggestion": "请提供 review_archive.question_id 的已有唯一性核查结果。"
    }
  ],
  "review_conclusion": "评审不通过"
}
```

- `report_type` 固定为 `sql`。需求标识与评审时间使用实际值。不得提供仓库、分支、账号、连接串或凭证。发现不能展示的敏感原文时先停止传入并报告，不能删改原文冒充已核对。
- `sql_files` 是本轮全部有效文件的评审数据，不是路径数组。按设计清单逐个读取并组装，`file` 只传唯一的文件名，`dialect` 用已知的目标数据库类型与版本；未知写“未明确”，影响判断时列出待确认项。脚本不打开 SQL 文件，不分析或执行语句。
- 每个文件的 `statements` 按原始顺序列出所有可执行语句，逐条给出摘要、原文和所在行。行号从 1 起，单行如 3，多行如 `3-5`，与原文行数一致。同一行可有多条语句。不能按分号简单切开字符串、注释或过程体。边界无法核实时，不出通过报告。
- `issue_ids` 必填。只有本条必要检查均通过时才给空数组。相同根因在 `issues` 中仅登记一次，用同一非空文本 id 关联所有受影响语句。问题表按语句展示，文件内和全局分别去重。标题、检查依据、事实、影响和建议不得为空。具体行号可在说明中补充。
- `severity` 与结论采用[统一结论规则](report-data-schema.md#结论校验)。Blocker 或 Major 不通过；无上述问题但有 Needs manual confirmation 时暂停；仅 Minor 通过并附建议；无问题且检查完成才通过。不要把审计平台警告机械换成某一级别。
- 待确认项单列，不计入已确认问题数。说明缺少的依据、影响和需确认的内容，不将猜测写成已发生的错误。脚本只校验输入及统计一致性，无法代替调用方确认文件和语句覆盖完整。
