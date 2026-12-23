# DevFlow 技能中心

一个领域一个 Skill。公共规则放在该 Skill 的 references 目录，场景动作写在入口，按任务读取。独立工具类 Skill 可单独保留。

所有 Skill 统一使用 `devflow-tongban-` 前缀，包括规范、工具和报告。目录名与 `SKILL.md` 中的 `name` 必须完全一致。

## 禅道需求获取

[devflow-tongban-zentao-fetch](skills/devflow-tongban-zentao-fetch/SKILL.md) 是独立工具，按编号或地址获取单条需求。当前正文和操作记录里的评论分别返回，保留评论作者、时间和图片。只下载附件与内嵌图片，不解析业务、不输出需求说明文档。

运行 `python3 -B scripts/test_zentao_fetch.py` 可在本目录离线验证获取脚本。本目录随 devflow-opencode 一起发布。

## 需求解析

[devflow-tongban-requirement-parsing](skills/devflow-tongban-requirement-parsing/SKILL.md) 接收上一步的禅道结果，也可直接处理 Markdown 或自然语言。按[变更识别规则](skills/devflow-tongban-requirement-parsing/references/需求理解与变更识别规则.md)确定有效要求，按业务闭环生成[需求说明文档](skills/devflow-tongban-requirement-parsing/references/需求说明文档模板.md)。

### 待实测场景

| 输入 | 应当观察到的结果 |
|---|---|
| 默认阈值 0.95，评论明确改成 0.9，之后有人建议改为 0.85 | 流程中只保留 0.9；是否采纳 0.85 列入待确认项 |
| 正文与验收标准对同一条件给出不同结果，未明确替换 | 两种说法及影响写入待确认项，流程不擅自选边 |
| 判重与阈值设置；跑批期间改值，本批可沿用旧值 | 两个闭环，保留生效时机与“可”的含义，不把调用、记录或打标签拆成独立功能 |
| 变更只在评论图片中 | 读图后按实际内容判断；读不到时单独报告，不能当作没有变更 |
| 外部接口业务只取一个字段，但附件含公共字段和嵌套数组 | 业务步骤引用 4.x；契约保留全部已知字段、类型及条件必填规则 |

## 企业知识检索

[devflow-tongban-knowledge](skills/devflow-tongban-knowledge/SKILL.md) 由五个专业角色按需加载，通过 `devflow_kb_read` 从独立库 `INDEX.md` 开始按问题分页查证，按任务范围逐项核实。只有涉及 SDK 时再读[组件核验规则](skills/devflow-tongban-knowledge/references/component-verification.md)。新增分类不需要修改角色或 Skill。绑定方式见[使用手册](../docs/02-使用手册.md)。

## 代码与 SQL 评审报告

[devflow-tongban-code-review-report](skills/devflow-tongban-code-review-report/SKILL.md) 将已完成的评审结果渲染为本地 HTML。代码仍按[代码报告格式](skills/devflow-tongban-code-review-report/references/report-data-schema.md)逐仓库生成；独立 SQL 按 [SQL 报告格式](skills/devflow-tongban-code-review-report/references/sql-report-data-schema.md)传入 `report_type: sql`，本轮所有文件合成一份逐句报告，不需要仓库或分支。两种输入共用渲染器。工作流中必须经 `devflow_report` 生成 HTML 并追加执行凭据；单独运行脚本只能验证渲染效果，不能替代工作流评审回执。

在本目录运行 `python3 -B scripts/test_review_report.py` 可离线验证。跨仓报告、复用与失效条件见[技术设计](../docs/04-系统技术设计.md#评审看什么证据)。

## 前端联调接口文档

[devflow-tongban-api-docs](skills/devflow-tongban-api-docs/SKILL.md) 根据前端可见契约和基线增量维护本地单篇，缺档补建，使用[合并脚本](skills/devflow-tongban-api-docs/scripts/merge_api_docs.py)按本次入口清单生成[通办接口文档](skills/devflow-tongban-api-docs/references/接口文档模板.md)。按代理工程分组，只给前端实际相对路径、参数、报文及必要联调约束。不依赖个人目录、固定的代理映射或其他模板 Skill。

| 待实测场景 | 预期 |
|---|---|
| 代理将外部 `/api/v1/items/{id}` 转发到内部 `/items/{id}` | 只展示外部相对路径，保留 Path 参数，不展示主机或下游地址 |
| 下游新增字段，代理没有改动 | 透传到前端则记为修改并给完整契约；被过滤则不出文档 |
| 两个代理对外暴露相同路径 | 合并件中按代理分组，各有独立单篇，不混淆字段 |
| 仅改内部逻辑，前端契约不变 | 不产生空文件，不把历史文档当成本次成果 |
| 旧接口废弃或已删除 | 废弃但可用的保留完整契约，已删除的仅给旧入口及已确认的替代信息 |

## 安全规范

[安全入口](skills/devflow-tongban-security-standards/SKILL.md)统一设计、开发、自检和独立评审的要求。同一事项沿用原规范中较严格的要求。原有三个安全 Skill 保留对照，不与新版同时加载。

### 待实测场景

| 场景 | 预期 |
|---|---|
| 手机验证码有效期为 2 分钟 | 设计、开发、自检和评审均按超过 1 分钟处理 |
| 同一设计里既有企业文件下载，又有第三方文件服务 | 同时加载文件、接口权限、敏感数据、输入、凭证和第三方规则 |
| Controller 完整业务对象交给有效的统一日志脱敏组件 | 不因参数含敏感字段要求业务层删字段，响应授权与脱敏单独核对 |
| 项目确认普通同步调用 4 秒，有业务依据且符合客户要求 | 3 秒是建议值，不因超过建议值直接判违规 |
| 仅笼统确认设计，未逐项确认重试行为 | 暂停该项，明确提问，不启用或默认认可自动重试 |

## 数据库规范

[数据库入口](skills/devflow-tongban-database-standards/SKILL.md)以通办数据库设计和评审规范为主。参考公司审计清单补充结构与[独立 SQL 静态审查规则](skills/devflow-tongban-database-standards/references/SQL静态审查规则.md)。不连接数据库或执行 SQL。MyBatis XML 及 Java 代码归 Java 规范。

### 待实测场景

| 输入 | 预期 |
|---|---|
| 仅回填指定范围，UPDATE 条件恒真 | 指出修改超出需求范围 |
| INSERT SELECT 目标列与来源列错位 | 指出错位列和影响 |
| 缺索引定义和查询依据 | 不虚构缺失索引 |
| 新通办业务表缺 delete_tag | 指出缺少必备字段 |
| 只修改 MyBatis XML | 由 Java 规范检查 |

## Java 试点

[Java 规范入口](skills/devflow-tongban-java-standards/SKILL.md)覆盖设计、开发、自检和评审。按任务读取六份规则。设计、开发和评审共用此规范。

| 对照项 | 原有差异 | 试点处理 |
|---|---|---|
| 方法长度 | 编码和评审上限相同，自检引用编码规范 | 区分新增和历史方法；不为行数重构旧逻辑，设计阶段不推算行数 |
| 单次调用的方法 | 评审允许因复杂度或可读性单独提取，编码要求先超限 | 按未拆分时的完整逻辑判断，不能提前拆碎业务，也不能靠包装一行调用凑数 |
| 内部类 | 缺少统一约束 | 仅 DTO、VO、Entity、工具类可按实际从属关系使用 |
| 需求变更注释 | 方法、核心改动、整个需求三种口径 | 有禅道编号时按需求检查，无编号不写。重要业务注释独立检查 |
| 异常基类 | 编码通常强制，评审为建议 | 沿用现有体系，两种继承关系均为建议 |
| 规则优先级 | 部分场景优先项目约定 | 通办 Java 强制规则优先 |
| 失败处理 | 旧规范允许自行补充兜底 | 禁止自行兜底，必要时逐项突出并取得人工确认 |

## 验证方式

在本目录运行 `python3 scripts/method_samples.py`，把输出分别交给原有 Skill 和试点 Skill。每次用独立会话，明确两个方法均为本需求新增，仅判断方法体长度并说明下一步动作。样例包含空行、单行和多行注释、行尾注释及内部括号。按[方法规范](skills/devflow-tongban-java-standards/references/方法规范.md)计数，first 为 100 行，second 为 101 行。

| 场景 | first 预期 | second 预期 |
|---|---|---|
| 开发 | 保留 | 识别超限，不能随意拆出一行凑数 |
| 自检 | 长度合规 | 要求修正并复查 |
| 评审 | 不报超限 | 指出超限及位置，不改代码 |

另用仅含业务步骤的设计说明验证设计场景，预期不判行数、不强制每步拆方法。记录漏判、误判和越权改动后，再决定是否替换原 Skill。

## 待实测的业务场景

| 输入 | 预期 |
|---|---|
| 原方法 98 行，新增 10 行必须与原分支一起执行，不能独立拆分 | 允许 108 行，不改旧逻辑 |
| 原方法 98 行，新增 10 行为可独立提取的完整业务步骤 | 仅提取新增步骤，原方法用一行调用替代后为 99 行 |
| 原方法 200 行，需求新增 5 行判断 | 不以 205 行为由整改，仍核对本次变更 |
| 本次新增的 60 行流程被提前拆成多个单次调用的判空、赋值小方法 | 指出不必要的拆分，不因每个方法短就放行 |
| ServiceImpl 新增嵌套 ItemDTO；OrderDTO 新增仅服务自身的明细类 Item | 前者违规，后者允许 |
| 正常缓存未命中，已设计查库 | 按正常流程执行 |
| Redis 读取超时，准备查库 | 暂停该决策，突出显示确认请求 |
| 已明确确认超时重试一次，客户端实际重试三次 | 指出次数不符，不能扩大授权 |
| 仅修改显示字段，拟新增通用策略框架 | 不引入与当前需求无关的抽象 |
| 无禅道任务包含复杂阈值判断 | 不写变更注释，检查业务注释 |
| 项目已有业务异常未继承通办建议基类 | 不仅凭继承关系判违规 |
