"""DevFlow 本地工作区；业务仓库的启动路径不参与任务定位。"""
import argparse
import subprocess
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
import sys
import time

API_ENV = "DEVFLOW_API_DOCS"


def check(condition, message):
    if not condition:
        raise ValueError(message)


def plain(path):
    # Python 3.10/3.11 尚未提供 Path.is_junction。
    try:
        attrs = getattr(path.lstat(), "st_file_attributes", 0)
    except FileNotFoundError:
        return path
    check(not path.is_symlink() and not attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT,
          f"不允许链接或目录联接：{path}")
    return path


def validate_root(path, *, creating=False):
    root = Path(path)
    check(root.is_absolute(), "DEVFLOW_WORKSPACE 必须是绝对路径")
    root = root.resolve(strict=not creating)
    check(root != root.parent and root != Path.home().resolve(), "请指定独立工作区，不使用盘符根目录或用户主目录")
    check(not any((p / ".git").exists() for p in (root, *root.parents)),
          "工作区不能位于 Git 仓库内")
    check(root.is_dir() or (creating and not root.exists()), "工作区不是目录")
    return root


def configured_root():
    path = os.environ.get("DEVFLOW_WORKSPACE")
    check(path and path.strip(), "未设置 DEVFLOW_WORKSPACE，请先指定需求工作区并重启 OpenCode")
    return validate_root(path)


def api_library():
    path = os.environ.get(API_ENV, "").strip()
    check(path, f"未设置 {API_ENV}，请用 install.py --update --api-docs 指定接口库并重启 OpenCode")
    folder = Path(path)
    check(folder.is_absolute() and ".." not in folder.parts and not any(c in path for c in "*?\r\n\0"),
          f"{API_ENV} 必须是无通配符的绝对目录")
    folder = plain(folder).resolve()
    check(not Path.home().resolve().is_relative_to(folder) and folder != folder.parent,
          "接口库不能使用盘符根目录、用户主目录或其上级")
    check(not folder.exists() or folder.is_dir(), f"接口文档库路径被文件占用：{folder}")
    check(not any((p / ".git").exists() for p in (folder, *folder.parents)),
          "接口文档库不能位于 Git 仓库内")
    return folder


def workspace(path):
    root = plain(Path(path))
    check(root.is_absolute() and root.is_dir(), "必须指定已有工作区绝对路径")
    root = root.resolve(strict=True)
    check(root.parent == configured_root(), "任务不在当前 DEVFLOW_WORKSPACE 的直接子目录中")
    check(plain(root / "task.json").is_file() or plain(root / "task.yaml").is_file(), "缺少任务状态")
    return root


def finalize(path, task_id, title):
    root = workspace(path)
    check(not (root / "task.json").exists(), "受管任务请使用状态事件 set_requirement_title")
    check(re.fullmatch(r"[0-9]+|local-[0-9]{8}-[0-9]{6}", task_id), "任务标识无效")
    check(root.name == f".pending-{task_id}", "只能给对应的临时工作区定名")
    check({p.name for p in root.iterdir()} <= {"task.json", "task.yaml", "logs", "01-requirement", ".DS_Store"},
          "含其他阶段或未知内容，停止定名")
    for item in root.rglob("*"):
        plain(item)
    doc = root / "01-requirement" / "需求说明文档.md"
    check(doc.is_file() and doc.stat().st_size, "缺少需求说明文档")
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "-", title).strip().rstrip(" .")
    check(label and label.strip("- ."), "没有可用标题")
    target = root.with_name(f"{task_id}-{label}")
    check(not plain(target).exists(), "目标已存在，禁止覆盖")
    root.rename(target)
    return {"workspace": str(target), "previous": str(root)}


def snapshot(path, names):
    directory = plain(workspace(path) / "02-design")
    result = {}
    for name in ["设计文档.md", *sorted(names)]:
        check(Path(name).name == name and (name == "设计文档.md" or name.endswith(".sql")),
              "只接收设计文档和当前 SQL 文件名")
        file = plain(directory / name)
        check(file.is_file() and file.stat().st_size and name not in result, "文件无效或重复")
        result[name] = sha256(file.read_bytes()).hexdigest()
    return {"files": result}


def read_knowledge(request):
    check(isinstance(request, dict) and set(request) == {"rel_path", "offset", "limit"}, "KB_INVALID_ARGUMENT")
    rel, offset, limit = request["rel_path"], request["offset"], request["limit"]
    check(type(offset) is int and offset >= 1 and type(limit) is int and 1 <= limit <= 200,
          "KB_INVALID_RANGE：offset 从 1 开始，limit 为 1–200")
    check(isinstance(rel, str) and rel.endswith(".md") and not re.search(r'[\\:*?"<>|\x00-\x1f]', rel),
          "KB_INVALID_PATH")
    parts = rel.split("/")
    for part in parts:
        check(part and not part.startswith(".") and part == part.rstrip(". ")
              and part.casefold() not in ("templates", "standards")
              and not re.fullmatch(r"(?:con|prn|aux|nul|com[1-9]|lpt[1-9])", part.split(".")[0], re.I),
              "KB_INVALID_PATH")
    try:
        registry = plain(Path(__file__).with_name("devflow-tools.json"))
        binding = json.loads(registry.read_bytes())["knowledge"]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("KB_INVALID_BINDING：请检查安装") from None
    check(binding, "KB_UNCONFIGURED：未配置知识库")
    check(isinstance(binding, str) and Path(binding).is_absolute(), "KB_INVALID_BINDING")
    root = Path(binding)
    try:
        try:
            path = plain(root)
            for part in parts:
                path = plain(path / part)
        except ValueError:
            raise ValueError("KB_INVALID_PATH：拒绝链接或联接") from None
        resolved = path.resolve(strict=True)
        check(root.resolve(strict=True) == root and resolved.is_relative_to(root)
              and resolved == path and path.is_file() and path.stat().st_nlink == 1, "KB_INVALID_PATH")
        # 按整行分页，单行过大时显式失败，不能丢掉半行却继续推进 offset。
        budget = 16 * 1024
        lines = []
        with path.open("rb") as stream:
            number = 0
            while raw := stream.readline(budget + 1):
                number += 1
                if number < offset:
                    check(raw.endswith(b"\n") or len(raw) <= budget, "KB_LINE_TOO_LONG")
                    continue
                if len(lines) == limit or len(raw) > budget:
                    check(lines, "KB_LINE_TOO_LONG")
                    return dict(rel_path=rel, offset=offset, content="".join(lines), next_offset=number)
                lines.append(raw.decode("utf-8-sig" if number == 1 else "utf-8"))
                budget -= len(raw)
        return dict(rel_path=rel, offset=offset, content="".join(lines), next_offset=None)
    except FileNotFoundError:
        raise ValueError("KB_NOT_FOUND：知识页不存在") from None
    except UnicodeDecodeError:
        raise ValueError("KB_INVALID_ENCODING：需要 UTF-8") from None
    except (OSError, RuntimeError):
        raise ValueError("KB_UNREADABLE：知识页不可读") from None


def tool_path(action):
    registry = plain(Path(__file__).with_name("devflow-tools.json"))
    spec = json.loads(registry.read_text(encoding="utf-8"))[action]
    file = plain(Path(spec["path"]))
    check(file.is_absolute() and file.resolve(strict=True) == file and file.name in spec["hashes"],
          "工具脚本路径不匹配，请检查安装")
    for name, digest in spec["hashes"].items():
        source = plain(file.with_name(name))
        check(sha256(source.read_bytes()).hexdigest() == digest, "工具脚本已变化，请核对后更新")
    return file


def bind_windows_job():
    """在创建子脚本前加入作业。唯一非继承句柄由当前包装进程持有，退出时系统关闭。"""
    import ctypes as c
    from ctypes import wintypes as w

    class BasicLimits(c.Structure):
        _fields_ = [
            ("process_time", c.c_longlong), ("job_time", c.c_longlong), ("flags", w.DWORD),
            ("min_ws", c.c_size_t), ("max_ws", c.c_size_t), ("active", w.DWORD),
            ("affinity", c.c_size_t), ("priority", w.DWORD), ("scheduling", w.DWORD),
        ]

    class ExtendedLimits(c.Structure):
        _fields_ = [("basic", BasicLimits), ("io", c.c_ulonglong * 6), ("memory", c.c_size_t * 4)]

    kernel = c.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [c.c_void_p, w.LPCWSTR]
    kernel.CreateJobObjectW.restype = w.HANDLE
    kernel.SetInformationJobObject.argtypes = [w.HANDLE, c.c_int, c.c_void_p, w.DWORD]
    kernel.GetCurrentProcess.restype = w.HANDLE
    kernel.AssignProcessToJobObject.argtypes = [w.HANDLE, w.HANDLE]
    kernel.CloseHandle.argtypes = [w.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise c.WinError(c.get_last_error())
    limits = ExtendedLimits()
    limits.basic.flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    if not (kernel.SetInformationJobObject(job, 9, c.byref(limits), c.sizeof(limits))
            and kernel.AssignProcessToJobObject(job, kernel.GetCurrentProcess())):
        error = c.get_last_error()
        kernel.CloseHandle(job)
        raise c.WinError(error)


def check_sql_source(source, item):
    # 顺序比对整段原文，不按分号拆 SQL（字符串、过程体内也可能有分号）。
    text = "\n".join(source)
    starts = [0]
    for line in source:
        starts.append(starts[-1] + len(line) + 1)
    # 语句之间只允许空白和普通注释，不能跳过可执行的 MySQL 版本注释。
    gap = re.compile(r"(?:\s|(?:--|#)[^\n]*(?=\n|\Z)|/\*(?!!)(?:[^*]|\*(?!/))*\*/)*")
    offset = 0
    for statement in item.get("statements", []):
        first = int(str(statement["line"]).split("-")[0])
        error = f'{item["file"]}:{first} SQL 原文与设计文件不符'
        check(1 <= first <= len(source), error)
        sql = "\n".join(statement["sql"].splitlines()).strip()
        start = text.find(sql, max(offset, starts[first-1]), starts[first] + len(sql))
        check(sql and starts[first-1] <= start < starts[first] and gap.fullmatch(text, offset, start), error)
        if offset and offset >= starts[first-1]:
            check(text[offset-1] == ";", error)
        offset = start + len(sql)
    check(gap.fullmatch(text, offset), f'{item["file"]} SQL 原文存在未覆盖的内容')


def run_tool(args):
    root = workspace(args.workspace)
    if (root / "task.json").is_file() and getattr(args, "operation", None) != "inspect":
        script_dir = str(Path(__file__).resolve().parent)
        if script_dir not in sys.path:
            sys.path.insert(0, script_dir)
        import devflow_state as st
        try:
            probe = st.load_state(root / "task.json")
            with st.acquire_lock(root.parent, probe["requirement_id"], plain):
                state = st.load_state(root / "task.json")
                flight = state.get("in_flight") or {}
                role = {"fetch": "devflow-requirement", "report": "devflow-code-review",
                        "api-docs": "devflow-delivery"}[args.action]
                check(state["requirement_id"] == probe["requirement_id"] and Path(state["workspace"]) == root
                      and flight.get("agent") == role and args.execution_id
                      and flight.get("execution_id") == args.execution_id
                      and args.execution_id not in state["aborted_executions"]
                      and not state["pending_verification"] and not state["pending_rename"],
                      "执行已撤销或与本轮派发不符")
                if args.action == "api-docs":
                    check("api_docs" in flight.get("actions", []), "本轮未派发接口文档")
                if args.action == "report":
                    data = st.read_stdin_json()
                    context = st.report_context(state, data.get("report_type", "code"), data.get("repository_name"), plain)
                    check(str(data.get("requirement_id")) == state["requirement_id"]
                          and data.get("development_branch") == context["development_branch"], "报告需求或分支不符")
                    if context["report_type"] == "sql":
                        check(sorted(f["file"] for f in data.get("sql_files", [])) ==
                              [f["name"] for f in context["sql_files"]], "SQL 清单与设计不符")
                        for item in data["sql_files"]:
                            source = plain(root / "02-design" / item["file"]).read_text(encoding="utf-8-sig").splitlines()
                            check_sql_source(source, item)
                    data["_devflow"] = context
                    return run_bound_script(args, root, report=data)
                return run_bound_script(args, root)
        except st.StateError as exc:
            raise ValueError(str(exc)) from exc
    return run_bound_script(args, root)


def run_bound_script(args, root, report=None):
    cmd = [sys.executable, "-E", "-s", "-X", "utf8", "-B", str(tool_path(args.action))]
    if args.action == "fetch":
        check(re.fullmatch(r"[1-9][0-9]*", args.story_id) and
              (root.name in {args.story_id, ".pending-" + args.story_id} or
               root.name.startswith(args.story_id + "-")), "禅道编号与工作区不符")
        output = plain(root / "01-requirement")
        cmd.extend(["--story-id", args.story_id, "--attachment-dir", str(output)])
    elif args.action == "api-docs":
        registry = plain(Path(__file__).with_name("devflow-tools.json"))
        library = api_library()
        check(library == Path(json.loads(registry.read_text(encoding="utf-8"))["api-docs"]["library"]),
              f"{API_ENV} 与安装时绑定的路径不一致，请核对后运行 install.py --update 并重启 OpenCode")
        check(not library.is_relative_to(root.parent) and not root.parent.is_relative_to(library),
              "接口文档库与工作区必须分开")
        cmd.extend([args.operation, str(library)])
    else:
        output = plain(root / "03-review")
        cmd.extend(["--input", "-", "--output-dir", str(output)])
    # 仅允许固定输出目录；不经 shell，不接受外部传入的脚本、输出路径或其他选项。
    budget = 180 if args.action == "fetch" else 60
    deadline = os.environ.get("DEVFLOW_TOOL_DEADLINE_MS")
    if deadline:
        budget = min(budget, int(deadline) / 1000 - time.time())
    try:
        if budget > 0:
            if report is not None:
                import devflow_state as st
                result = subprocess.run(cmd, cwd=root, timeout=budget, input=json.dumps(report).encode(),
                                        stdout=subprocess.PIPE)
                if result.returncode == 0:
                    path = Path(result.stdout.decode("utf-8").strip())
                    st.append_receipt(root, path, report["_devflow"], plain)
                    print(path)
                return result.returncode
            return subprocess.run(cmd, cwd=root, timeout=budget).returncode
    except subprocess.TimeoutExpired:
        pass  # subprocess.run 已终止并回收直接子进程。
    print("TIMEOUT：工具总期限已到，先核实现场，不自动重试", file=sys.stderr)
    return 124


def run_state(args):
    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    import devflow_state as st

    try:
        if args.state_action == "init":
            result = st.cmd_init(configured_root, plain)
        elif args.state_action == "inspect":
            result = st.cmd_inspect(args.workspace, configured_root, plain)
        elif args.state_action == "dispatch":
            result = st.cmd_dispatch(args.workspace, configured_root, plain)
        elif args.state_action == "record":
            result = st.cmd_record(args.workspace, configured_root, plain)
        elif args.state_action == "user-event":
            result = st.cmd_user_event(args.workspace, configured_root, plain,
                                       before_query=bind_windows_job if os.name == "nt" else None)
        elif args.state_action == "repair-log":
            result = st.cmd_repair_log(args.workspace, configured_root, plain)
        else:
            raise st.StateError(f"未知状态子命令：{args.state_action}")
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except st.StateError as error:
        err = {"ok": False, "error_code": error.error_code, "message": str(error)}
        if error.details:
            err["details"] = error.details
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return error.code
    except (OSError, ValueError, KeyError) as error:
        err = {"ok": False, "error_code": "VALIDATION_ERROR", "message": str(error)}
        print(json.dumps(err, ensure_ascii=False), file=sys.stderr)
        return 2


def main():
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("root")
    commands.add_parser("kb-read")
    commands.add_parser("now")
    move = commands.add_parser("finalize")
    move.add_argument("workspace")
    move.add_argument("task_id")
    move.add_argument("title")
    version = commands.add_parser("snapshot")
    version.add_argument("workspace")
    version.add_argument("sql", nargs="*")
    fetch = commands.add_parser("fetch", allow_abbrev=False)
    fetch.add_argument("workspace")
    fetch.add_argument("--story-id", required=True)
    report = commands.add_parser("report")
    report.add_argument("workspace")
    api = commands.add_parser("api-docs")
    api.add_argument("operation", choices=["inspect", "merge"])
    api.add_argument("workspace")
    for command in (fetch, report, api):
        command.add_argument("--execution-id")
    state_cmd = commands.add_parser("state")
    state_sub = state_cmd.add_subparsers(dest="state_action", required=True)
    state_sub.add_parser("init")
    for sub in ("inspect", "dispatch", "record", "user-event", "repair-log"):
        state_sub.add_parser(sub).add_argument("workspace")
    args = parser.parse_args()
    try:
        if args.action == "kb-read":
            print(json.dumps(read_knowledge(json.load(sys.stdin)), ensure_ascii=False))
            return
        if args.action == "state":
            sys.exit(run_state(args))
        if args.action in ("fetch", "report", "api-docs"):
            if os.name == "nt":
                bind_windows_job()
            sys.exit(run_tool(args))
        if args.action == "root":
            result = {"workspace_root": str(configured_root())}
        elif args.action == "finalize":
            result = finalize(args.workspace, args.task_id, args.title)
        elif args.action == "snapshot":
            result = snapshot(args.workspace, args.sql)
        else:
            result = {}
        result["time"] = datetime.now().astimezone().isoformat(timespec="seconds")
        print(json.dumps(result, ensure_ascii=False))
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))


if __name__ == "__main__":
    main()
