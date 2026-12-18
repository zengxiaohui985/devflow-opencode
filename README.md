# DevFlow · OpenCode 研发工作流

从业务仓库启动 OpenCode，选择 `devflow-orchestrator`。总指挥协调需求提取、设计、开发、评审和交付。核查设计和授权 Git 提交是两个独立的人工节点。

![系统架构](docs/图示/01-系统架构.svg)

## Windows 首次安装

准备好 Git、Python 3.10+ 和已配置模型的 OpenCode。如 Git 提示登录，请使用有访问权限的账号。以下命令在安装源的上级目录运行，例如 D:\Tools；不要选业务仓库或需求工作区。

```powershell
git clone https://github.com/zengxiaohui985/devflow-opencode.git
cd devflow-opencode
.\Install-Windows.cmd
```

首次按提示输入工作区，例如 `D:\devflow`。六个角色、七个 Skill、辅助脚本和安装器在本仓库一起维护，不需要下载另一个仓库。首次安装或旧版升级时还需指定独立的接口库，例如 `D:\ai-work\接口文档`，已有库请填原路径。安装器写入用户级 DEVFLOW_WORKSPACE 和 DEVFLOW_API_DOCS，保留既有模型、插件和其他配置。

首次安装或从旧版升级时，按提示输入可信代码根目录，例如 `D:\IdeaProjects`；多处用分号分隔，回车跳过。只填写愿意让开发角色跨目录读写的工程范围。后续更新沿用，不需要每个仓库单独设置。详见[修改可信目录](docs/02-使用手册.md#可信目录与授权)。

完全退出并重新打开终端和 IDE，在业务仓库运行：

```powershell
opencode --agent devflow-orchestrator
```

首次建议先说：“请告诉我当前代码仓库和需求工作区的路径，先不要修改文件。” 两个位置应不同。使用禅道还需配置访问环境；自然语言和 Markdown 可直接试用。

## 更新

保留上述克隆目录。关闭进行中的 OpenCode 会话，在克隆目录双击 **Update-Windows.cmd**，或执行：

```powershell
.\Update-Windows.cmd
```

只从本仓库 main 快进，再同步到 OpenCode。仅 git pull 不会更新运行副本。安装源有改动、运行文件被手工修改或外部同名技能不匹配时停止，不强行覆盖。用户工作区和业务仓库不参与更新。完成后重启 OpenCode。

## 本地会话分析（可选）

在克隆目录执行单文件脚本 [insights.py](insights.py)，只需 Python 3.10+ 和支持 JSON 的 SQLite。无需启动 OpenCode 或配置模型。macOS 用 `python3` 替换 `py -3`。

```powershell
py -3 -I -B .\insights.py
```

根据最近更新时间选择主会话序号，回车生成报告，再用浏览器打开输出的 HTML。默认写入用户目录下的 `DevFlow-Insights`，不会覆盖已有文件。列表不显示标题，可用 `--search` 匹配标题中的需求编号；标题没有编号时去掉筛选。非交互终端请用 `--session` 指定主会话 ID。

```powershell
py -3 -I -B .\insights.py --devflow --search 77914
py -3 -I -B .\insights.py --list --limit 50
py -3 -I -B .\insights.py --session <主会话ID> --output 'D:\报告\本次分析.html'
```

默认读取 `OPENCODE_DB` 或用户数据目录下的 `opencode/opencode.db`。找不到记录时，在运行该需求的电脑上用 `opencode db path` 核实位置，给脚本加 `--db "数据库完整路径"`。按 OpenCode 1.18.31 的本地表结构验证，其他版本可能不同。

报告是单个主会话及其后代的只读快照，不跨主会话合并需求。只展示角色、模型、工具、时间及用量等统计，不展示对话、工具正文和文件路径。消息覆盖时长、角色自身时长和工具占用有重叠，不能相加；缓存数据取决于服务上报，不等于模型服务端命中率。

## 资料

- [系统技术设计](docs/04-系统技术设计.md) · [离线手册](docs/DevFlow使用与维护手册.html)
- [Windows 与 macOS 使用手册](docs/02-使用手册.md) · [架构与流程图](docs/01-总体架构.md)
- [维护与验收](docs/03-维护与验收.md) · [变更记录](CHANGELOG.md)
- [六个 Agent](opencode/agents/) · [七个 Skill](devflow-skills/README.md)

试运行版。Mac 隔离工具验证不代表 Windows 实机或模型端到端测试通过。不要提交凭据、真实需求、评审产物或业务仓库。
