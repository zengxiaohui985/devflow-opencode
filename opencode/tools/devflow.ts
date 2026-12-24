// OpenCode 1.x: tools/devflow.ts 的每个导出对应 devflow_<名称>。
// 使用原生 JSON Schema，工具本身不引入额外 npm 依赖。
import { execFile, spawn } from "node:child_process"
import { realpath } from "node:fs/promises"
import { setTimeout as delay } from "node:timers/promises"
import { isAbsolute, relative, sep } from "node:path"
import { fileURLToPath } from "node:url"

const python = __DEVFLOW_PYTHON__
const knowledge = __DEVFLOW_KB_ROOT__
const scripts = fileURLToPath(new URL("../scripts/", import.meta.url))
const script = fileURLToPath(new URL("../scripts/devflow_workspace.py", import.meta.url))
const workspace = { type: "string", description: "本任务根目录的绝对路径，含 task.json" }
const execution_id = { type: "string", description: "本轮派发返回的 execution_id" }
const payload = { type: "object", additionalProperties: true, description: "按协议传原始 JSON 对象，保留中文，不传字符串或命令" }
const story_id = { type: "string", pattern: "^[1-9][0-9]*$", description: "真实禅道编号" }
const orchestrator = "devflow-orchestrator"
const windows = process.platform === "win32"
const limits = { root: 15_000, inspect: 15_000, state: 30_000, report: 60_000, "api-docs": 60_000, fetch: 180_000, "kb-read": 15_000, "git-branch": 60_000, "review-git": 60_000 }

function contains(parent, child) {
  const path = relative(parent, child)
  return !isAbsolute(path) && path !== ".." && !path.startsWith(".." + sep)
}

function signalGroup(pid, signal) {
  try {
    process.kill(-pid, signal)
    return true
  } catch (error) {
    if (error.code === "ESRCH") return false
    throw error
  }
}

async function stopTree(child) {
  if (!child.pid) return
  if (windows) {
    // 包装进程已经退出时不能再按旧 PID 调用 taskkill。
    if (child.exitCode !== null || child.signalCode !== null) return
    await new Promise((resolve, reject) => {
      execFile("taskkill.exe", ["/PID", String(child.pid), "/T", "/F"],
        { windowsHide: true, timeout: 3000 }, error => error ? reject(error) : resolve())
    })
    return
  }
  // 不能因包装进程先退出就取消清理，孙进程仍可能忽略 SIGTERM。
  if (!signalGroup(child.pid, "SIGTERM")) return
  for (let i = 0; i < 20; i++) {
    await delay(50)
    if (!signalGroup(child.pid, 0)) return
  }
  signalGroup(child.pid, "SIGKILL")
  for (let i = 0; i < 20; i++) {
    await delay(50)
    if (!signalGroup(child.pid, 0)) return
  }
  throw new Error("无法核实进程组已退出")
}

function run(argv, input, signal) {
  const bytes = input === undefined ? undefined : Buffer.from(JSON.stringify(input), "utf8")
  const limit = limits[argv[0] === "state" && argv[1] === "inspect" ? "inspect" : argv[0]]
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new Error("CANCELLED：调用已取消，未启动"))
    // 主动处理取消，不传 spawn.signal，防止它抢先终止 Windows 进程树的根。
    const child = spawn(python, ["-I", "-B", "-X", "utf8", script, ...argv], {
      cwd: scripts, shell: false, windowsHide: true, stdio: "pipe", detached: !windows,
      env: { ...process.env, DEVFLOW_TOOL_DEADLINE_MS: String(Date.now() + limit) },
    })
    const out = [], err = []
    let ioError, stopping
    const cancel = () => stop("CANCELLED")
    const timer = setTimeout(() => stop("TIMEOUT"), limit)
    function cleanup() {
      clearTimeout(timer)
      signal?.removeEventListener("abort", cancel)
    }
    function stop(reason) {
      if (stopping) return
      cleanup()
      stopping = stopTree(child).then(() => reason === "TIMEOUT" ? "TIMEOUT_TERMINATED" : reason, () => {
        // 树清理失败也必须有界返回，不能把未核实的写入认作失败后可重试。
        if (child.exitCode === null && child.signalCode === null) child.kill("SIGKILL")
        child.stdin.destroy()
        child.stdout.destroy()
        child.stderr.destroy()
        child.unref()
        return reason + "_WRITER_UNKNOWN"
      })
      stopping.then(status => reject(new Error(status + "：执行中断，先核实现场，不自动重试")), reject)
    }
    signal?.addEventListener("abort", cancel, { once: true })
    child.on("error", error => {
      cleanup()
      reject(error.code === "ENOENT"
        ? new Error("绑定的 Python 解释器不可用，请用可用的 Python 运行 install.py --update 并重启 OpenCode")
        : error)
    })
    child.stdout.on("error", error => { ioError = error })
    child.stderr.on("error", error => { ioError = error })
    child.stdout.on("data", chunk => out.push(chunk))
    child.stderr.on("data", chunk => err.push(chunk))
    child.stdin.on("error", error => { ioError = error })
    // 孙进程可能仍持有管道，包装进程超时退出时不能等 close。
    child.on("exit", code => { if (code === 124) stop("TIMEOUT") })
    child.on("close", (code, killed) => {
      cleanup()
      if (stopping) return
      if (killed || code === null || signal?.aborted) return reject(new Error("执行中断，先核实现场，不自动重试"))
      if (code !== 0) {
        const message = Buffer.concat(err).toString("utf8").trim()
        return reject(new Error("DevFlow exit=" + code + ": " + (message || "未返回错误详情")))
      }
      if (ioError) return reject(ioError)
      try {
        const output = new TextDecoder("utf-8", { fatal: true }).decode(Buffer.concat(out)).trim()
        if (!output) throw new Error("空结果，先核实现场")
        resolve(output)
      } catch (error) { reject(error) }
    })
    child.stdin.end(bytes)
  })
}

function define(role, description, args, command) {
  return {
    description, args,
    async execute(input, context) {
      const roles = Array.isArray(role) ? role : [role]
      if (!roles.includes(context.agent)) throw new Error("此工具仅允许 " + roles.join("、") + " 调用")
      if (knowledge && context.directory) {
        const directory = await realpath(context.directory)
        if (contains(knowledge, directory) || contains(directory, knowledge) ||
            (context.worktree && context.worktree !== "/" && contains(context.worktree, knowledge))) {
          throw new Error("请从与知识库分离的业务工程启动 DevFlow")
        }
      }
      if (input === undefined && Object.keys(args).length === 0) input = {}
      if (!input || typeof input !== "object" || Array.isArray(input) ||
          Object.keys(input).some(k => !Object.hasOwn(args, k))) throw new Error("工具参数不符合协议")
      const argv = [...command]
      if ("workspace" in args) {
        if (typeof input.workspace !== "string" || !isAbsolute(input.workspace)) throw new Error("请传任务绝对路径")
        argv.push(input.workspace)
      }
      if ("execution_id" in args) {
        if (typeof input.execution_id !== "string" || !input.execution_id) throw new Error("缺少执行标识")
        argv.push("--execution-id", input.execution_id)
      }
      if ("story_id" in args) {
        if (typeof input.story_id !== "string" || !/^[1-9][0-9]*$/.test(input.story_id)) throw new Error("编号无效")
        argv.push("--story-id", input.story_id)
      }
      if ("repository_name" in args) {
        if (typeof input.repository_name !== "string" || !input.repository_name.trim()) throw new Error("缺少仓库名称")
        argv.push("--repo", input.repository_name)
      }
      if (command[0] === "git-branch" && context.directory) {
        argv.push("--caller-dir", await realpath(context.directory))
      }
      if ("payload" in args && (!input.payload || typeof input.payload !== "object" || Array.isArray(input.payload))) {
        throw new Error("payload 必须是 JSON 对象")
      }
      if (command[1] === "dispatch" && ("force_recover" in input.payload || "allow_existing_head" in input.payload)) {
        throw new Error("不允许跳过在途检查或已有提交校验，请先核实现场")
      }
      return run(argv, command[0] === "kb-read" ? input : input.payload, context.abort)
    },
  }
}

export const root = define(orchestrator, "只读查询工作区根目录", {}, ["root"])
export const kb_read = define(["devflow-requirement", "devflow-design", "devflow-development", "devflow-code-review", "devflow-delivery"],
  "只读企业知识 Markdown，从 INDEX.md 开始，使用返回的 next_offset 续读", {
    rel_path: { type: "string", description: "相对知识库根目录的 Markdown 路径，用 / 分隔" },
    offset: { type: "integer", minimum: 1, description: "首行行号，从 1 开始" },
    limit: { type: "integer", minimum: 1, maximum: 200, description: "最多返回行数，建议 80" },
  }, ["kb-read"])
export const state_init = define(orchestrator, "新建任务，可合并 initial_dispatch", { payload }, ["state", "init"])
export const state_inspect = define(orchestrator, "只读核对状态、版本和在途动作", { workspace }, ["state", "inspect"])
export const state_dispatch = define(orchestrator, "登记派发。Git 须明确 scope、authorization，推送须指定 push_mode；返回执行标识、会话、未决问题及推送目标", { workspace, payload }, ["state", "dispatch"])
export const state_record = define(orchestrator, "登记真实角色结果；result 原样传入，禁止试写", { workspace, payload }, ["state", "record"])
export const state_user_event = define(orchestrator, "独立用户事件、撤销中断派发、只读核实、补标题及恢复定名", { workspace, payload }, ["state", "user-event"])
export const state_repair_log = define(orchestrator, "仅补记落后一条的流程日志", { workspace }, ["state", "repair-log"])
export const fetch = define("devflow-requirement", "按任务编号读取禅道并保存附件", { workspace, story_id, execution_id }, ["fetch"])
export const report = define("devflow-code-review", "按报告协议生成单份代码或 SQL 评审 HTML", { workspace, payload, execution_id }, ["report"])
export const api_inspect = define("devflow-delivery", "按接口协议只读定位单篇与合并件", { workspace, payload }, ["api-docs", "inspect"])
export const api_merge = define("devflow-delivery", "按接口协议维护本次变化的单篇并合并", { workspace, payload, execution_id }, ["api-docs", "merge"])
export const git_prepare_branch = define("devflow-development", "按已确认设计安全核对或新建开发分支（仅支持全新干净新建，不执行 commit/push/reset）", {
  workspace,
  execution_id,
  repository_name: { type: "string", description: "已确认设计 repositories 中的仓库名称" },
}, ["git-branch"])
export const review_git_snapshot = define("devflow-code-review", "一次性只读获取评审仓库的分支、共同祖先、状态、未跟踪文件与净差异快照", {
  workspace,
  execution_id,
  repository_name: { type: "string", description: "已确认设计 repositories 中的仓库名称" },
}, ["review-git"])
