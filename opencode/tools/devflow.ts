// OpenCode 1.x: tools/devflow.ts 的每个导出对应 devflow_<名称>。
// 使用原生 JSON Schema，工具本身不引入额外 npm 依赖。
import { spawn } from "node:child_process"
import { isAbsolute } from "node:path"
import { fileURLToPath } from "node:url"

const python = __DEVFLOW_PYTHON__
const scripts = fileURLToPath(new URL("../scripts/", import.meta.url))
const script = fileURLToPath(new URL("../scripts/devflow_workspace.py", import.meta.url))
const workspace = { type: "string", description: "本任务根目录的绝对路径，含 task.json" }
const payload = { type: "object", additionalProperties: true, description: "按协议传原始 JSON 对象，保留中文，不传字符串或命令" }
const story_id = { type: "string", pattern: "^[1-9][0-9]*$", description: "真实禅道编号" }
const orchestrator = "devflow-orchestrator"

function run(argv, input, signal) {
  const bytes = input === undefined ? undefined : Buffer.from(JSON.stringify(input), "utf8")
  return new Promise((resolve, reject) => {
    if (signal?.aborted) return reject(new Error("调用已取消"))
    const child = spawn(python, ["-I", "-B", "-X", "utf8", script, ...argv], {
      cwd: scripts, shell: false, windowsHide: true, stdio: "pipe", signal,
    })
    const out = [], err = []
    let writeError
    child.on("error", reject)
    child.stdout.on("error", reject)
    child.stderr.on("error", reject)
    child.stdout.on("data", chunk => out.push(chunk))
    child.stderr.on("data", chunk => err.push(chunk))
    child.stdin.on("error", error => { writeError = error })
    child.on("close", (code, killed) => {
      if (killed || code === null || signal?.aborted) return reject(new Error("执行中断，先核实现场，不自动重试"))
      if (code !== 0) {
        const message = Buffer.concat(err).toString("utf8").trim()
        return reject(new Error("DevFlow exit=" + code + ": " + (message || "未返回错误详情")))
      }
      if (writeError) return reject(writeError)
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
      if (context.agent !== role) throw new Error("此工具仅允许 " + role + " 调用")
      if (!input || typeof input !== "object" || Array.isArray(input) ||
          Object.keys(input).some(k => !Object.hasOwn(args, k))) throw new Error("工具参数不符合协议")
      const argv = [...command]
      if ("workspace" in args) {
        if (typeof input.workspace !== "string" || !isAbsolute(input.workspace)) throw new Error("请传任务绝对路径")
        argv.push(input.workspace)
      }
      if ("story_id" in args) {
        if (typeof input.story_id !== "string" || !/^[1-9][0-9]*$/.test(input.story_id)) throw new Error("编号无效")
        argv.push("--story-id", input.story_id)
      }
      if ("payload" in args && (!input.payload || typeof input.payload !== "object" || Array.isArray(input.payload))) {
        throw new Error("payload 必须是 JSON 对象")
      }
      if (command[1] === "dispatch" && (input.payload.force_recover || input.payload.allow_existing_head)) {
        throw new Error("不允许跳过在途检查或已有提交校验，请先核实现场")
      }
      return run(argv, input.payload, context.abort)
    },
  }
}

export const root = define(orchestrator, "只读查询工作区根目录", {}, ["root"])
export const state_init = define(orchestrator, "新建任务，可合并 initial_dispatch", { payload }, ["state", "init"])
export const state_inspect = define(orchestrator, "只读核对状态、版本和在途动作", { workspace }, ["state", "inspect"])
export const state_dispatch = define(orchestrator, "登记本轮派发，返回执行标识与会话绑定", { workspace, payload }, ["state", "dispatch"])
export const state_record = define(orchestrator, "登记真实角色结果；result 原样传入，禁止试写", { workspace, payload }, ["state", "record"])
export const state_user_event = define(orchestrator, "记录开发者明确发出的独立事件", { workspace, payload }, ["state", "user-event"])
export const state_repair_log = define(orchestrator, "仅补记落后一条的流程日志", { workspace }, ["state", "repair-log"])
export const fetch = define("devflow-requirement", "按任务编号读取禅道并保存附件", { workspace, story_id }, ["fetch"])
export const report = define("devflow-code-review", "按报告协议生成单份代码或 SQL 评审 HTML", { workspace, payload }, ["report"])
export const api_inspect = define("devflow-delivery", "按接口协议只读定位单篇与合并件", { workspace, payload }, ["api-docs", "inspect"])
export const api_merge = define("devflow-delivery", "按接口协议维护本次变化的单篇并合并", { workspace, payload }, ["api-docs", "merge"])
