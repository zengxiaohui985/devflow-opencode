---
name: devflow-tongban-code-review-report
description: 将已完成的代码或独立 SQL 评审结果生成本地 HTML。代码逐仓库出报告，SQL 跨文件逐句汇总，核对统计、结论和保存结果。适用于初评和复评，不负责分析代码或执行 SQL。
---

# 代码与 SQL 评审报告

按评审对象选择一种输入，一次调用只生成一份 HTML：

- 代码：每个有实际变化的仓库分别按[代码数据格式](references/report-data-schema.md)传入，沿用[代码模板](assets/review-report-template.html)。
- 独立 SQL：按 [SQL 数据格式](references/sql-report-data-schema.md)一次传入本轮全部有效 SQL 文件的逐句评审结果，使用 [SQL 模板](assets/sql-review-report-template.html)。不依附仓库，纯 SQL 时只生成这一份。不得连接数据库、执行 SQL 或生成工单。

1. MUST 先读对应的数据格式。使用调用方已完成的评审结果与指定目录。评审未完成或没有可评审变更时，不得用空问题数组生成通过报告。
2. MUST 使用[渲染器](scripts/render_review_report.py)自动统计、核对结论、转义文本并生成报告。MUST NOT 手写 HTML、自行增删问题、变更级别或调整结论。
3. MUST 仅在工具成功后返回其给出的绝对路径。返回的是报告生成结果，不代表评审通过。多个仓库分别调用，保留各自的成功结果与失败原因。

仅调用 `devflow_report`，传本轮派发的顶层 `execution_id`、任务根目录绝对路径 `workspace` 和上述格式的原始对象 `payload`。工具固定写入本任务的 `03-review/`。由工具绑定当前输入和执行标识、写入 HTML 元数据并追加 `.receipts/` 凭据，不修改任务版本。每个对象本轮生成一份；只回传工具返回的真实路径，禁止手工补写凭据、改 HTML 或将旧件冒充新件。禁止使用 Shell、临时 JSON 文件或手工转码。

代码报告名为 `{仓库名称}_{开发分支}_#{需求标识}_{YYYYMMDD-HHMMSS}.html`，SQL 报告名为 `SQL评审报告_#{需求标识}_{YYYYMMDD-HHMMSS}.html`。路径中的非法字符会替换为下划线，报告正文保留原始文字。

输入、模板、目录、写入或回读校验失败时，MUST 返回工具报告的具体原因，不得伪造路径。重名时停止，不改时间、不加后缀、不覆盖历史报告。MUST NOT 获取 Git 差异、修改仓库、发布报告或决定后续流程。
