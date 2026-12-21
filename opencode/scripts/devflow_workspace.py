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


def run_tool(args):
    root = workspace(args.workspace)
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
    return subprocess.run(cmd, cwd=root).returncode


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
            result = st.cmd_user_event(args.workspace, configured_root, plain)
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
    commands.add_parser("report").add_argument("workspace")
    api = commands.add_parser("api-docs")
    api.add_argument("operation", choices=["inspect", "merge"])
    api.add_argument("workspace")
    state_cmd = commands.add_parser("state")
    state_sub = state_cmd.add_subparsers(dest="state_action", required=True)
    state_sub.add_parser("init")
    for sub in ("inspect", "dispatch", "record", "user-event", "repair-log"):
        state_sub.add_parser(sub).add_argument("workspace")
    args = parser.parse_args()
    try:
        if args.action == "state":
            sys.exit(run_state(args))
        if args.action in ("fetch", "report", "api-docs"):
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
