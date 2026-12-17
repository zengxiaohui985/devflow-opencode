# 报告数据格式

每次传入一个 UTF-8 JSON 对象。以下六个字段必填。需求标识可用禅道编号或已明确的其他任务标识。评审时间由调用方提供，格式为 `YYYY-MM-DD HH:MM:SS`。不要传入手工统计、HTML 或预先转义的文本。

```json
{
  "requirement_id": "72474",
  "repository_name": "example-service",
  "development_branch": "story_72474_待审核增加判重功能",
  "review_time": "2026-08-21 15:30:00",
  "issues": [
    {
      "severity": "Major",
      "file": "src/service/DuplicateCheck.java",
      "line": "42-47",
      "title": "判重任务重复处理已标记记录",
      "description": "跑批选取所有待审核记录，没有排除已经标记重复的数据。",
      "evidence": "查询仅包含 status = '待审核'，循环直接把查询结果交给判重接口。",
      "basis": "需求说明文档要求只处理待审核且未标记重复的数据。",
      "impact": "已标记记录会在后续批次重复调用判重接口。",
      "suggestion": "在跑批选取范围中排除已标记重复的数据。"
    }
  ],
  "review_conclusion": "评审不通过"
}
```

## 问题字段

每个问题必填示例中的九个字段，均为非空纯文本。需求编号和单个行号也可传正整数。

- `severity`：沿用评审结果的级别。明细顺序为 Blocker、Major、Minor、Needs manual confirmation，同级保留输入顺序。
- `file`、`line`：仓库内可定位的文件和正整数行号或升序区间，如 `42-47`。同一问题已经合并且有其他位置时，MAY 附加 `"related_locations": [{"file":"src/Job.java","line":81}]`。每个位置只展示一次，不增加问题数量。
- `title`、`description`、`evidence`：标题、具体表现、可观察的代码事实。待确认项也要提供位置、已知事实和缺少的信息。
- `basis`、`impact`、`suggestion`：明确对应的业务规则、设计或规范，说明实际影响和具体修改方向。待确认项写明需要确认的内容。不得以“建议优化”等空泛文字代替，不在报告里另做设计。

## 结论校验

按优先级从上到下取第一项。明细的展示顺序不代表结论的优先级。

| 问题组合 | review_conclusion |
|---|---|
| 包含 Blocker 或 Major | 评审不通过 |
| 无以上问题，含 Needs manual confirmation | 暂停，等待开发者确认 |
| 只有 Minor | 评审通过，但存在建议修改项 |
| 已完成必要检查且没有问题，issues 为 [] | 评审通过 |

脚本只能校验结构、数量及结论是否一致，不能判断评审是否完整或问题是否成立。结论不一致时停止并返回预期值，不能改写输入。
