# 禅道 API 规范

[客户端](../scripts/client.py)只向配置的 `ZENTAO_URL` 直连发起请求，基址可以包含部署子目录或末尾的 `/api.php/v1`。输入地址只用于提取编号。支持 `story-view-123.html`、`story-123.html`、`/story/123`、`/stories/123`、`storyID` 或 `storyId` 查询参数；单独的 `id` 必须有需求上下文。编号冲突时停止。

| 用途 | 方法与路径 | 约束 |
|---|---|---|
| 获取运行时令牌 | POST /api.php/v1/tokens | 仅在未配置 Token 时发送 account、password，响应 token 只在内存中使用 |
| 获取当前需求 | GET /api.php/v1/stories/{id} | 使用 Token 请求头，校验响应根对象或 data 对象的 id |
| 获取文件 | GET 返回的文件地址 | 仅同源、禁止跳转、不猜地址；只读取实际出现的附件和内嵌图片，不跟随普通链接 |

## 返回值

[内容整理](../scripts/normalizer.py)只做格式转换，不摘要。成功时输出一行 JSON，除 `ok`、`id`、`title` 外，无值字段省略。

| 输出字段 | 来源与含义 |
|---|---|
| description、acceptance、source_note | spec、verify、sourceNote；保留段落、列表、表格、链接和图片位置 |
| version、last_edited_at | version、lastEditedDate，仅用于识别当前版本 |
| comments[] | 每条非空 actions[].comment 单独输出 content；有 actor、date 时保留 author、time。时间齐全时按时间升序，同一时间保持原顺序，缺时间则按接口顺序 |
| attachments[] | files、attachments、file 中的附件。保留可用的 id、文件名 name，优先使用 url，其次 webPath、pathname |
| images[] | 正文、验收标准、来源说明、评论中的图片。成功后原位置引用同目录文件名，失败时保留原引用和 source |
| partial | 有文件失败时为 true。每个文件分别返回 status=downloaded 和绝对路径 path，或 status=failed 和错误码 error |

例如正文写“每天执行”，某次编辑的评论写“改为周一执行”，两条信息必须分别保留。只保留评论本身，不带出 actions[].history、操作描述或其他管理字段。评论是否构成明确变更由需求解析环节判断。

文件按顺序下载，同一地址只请求一次。重名时增加编号前缀，不覆盖已有文件。缺少地址、跨站、登录页、空文件、传输不完整均返回单项失败，不生成占位文件。

## 错误处理

非零退出时标准错误为 `{"ok":false,"error":"错误码"}`，不返回原始响应或请求头。

- INVALID_ARGUMENTS、NOT_STORY_URL、INVALID_STORY_ID：检查编号、地址、目录与超时参数。
- INVALID_BASE_URL、AUTH_CONFIGURATION_MISSING、LOGIN_FAILED：检查运行环境，不回显值。
- HTTP_状态码、IO_ERROR：检查站点连通性、访问权限或目标目录，禁止自动重试。
- INVALID_API_RESPONSE、STORY_MISMATCH、MISSING_STORY_TITLE、EMPTY_STORY 或字段格式错误：停止，核对当前部署的接口结构。
