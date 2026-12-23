"""DevFlow 用户级安装。知识库独立维护，安装器只记录路径。"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

KIT = Path(__file__).resolve().parent
sys.path.insert(0, str(KIT / "opencode/scripts"))
from devflow_workspace import API_ENV, api_library, check, configured_root, plain, validate_root

PRIMARY = "devflow-orchestrator"
AGENTS = {PRIMARY, "devflow-requirement", "devflow-design", "devflow-development",
          "devflow-code-review", "devflow-delivery"}
SKILLS = {"devflow-tongban-" + suffix for suffix in (
    "api-docs", "code-review-report", "database-standards", "java-standards",
    "knowledge", "requirement-parsing", "security-standards", "zentao-fetch")}
ENV = "DEVFLOW_WORKSPACE"
PROJECTS = "DEVFLOW_PROJECTS"
CODE_ROLES = {"devflow-design", "devflow-development", "devflow-code-review", "devflow-delivery"}
TOOLS = {
    "fetch": ("devflow-tongban-zentao-fetch", "fetch.py"),
    "report": ("devflow-tongban-code-review-report", "render_review_report.py"),
    "api-docs": ("devflow-tongban-api-docs", "merge_api_docs.py"),
}


def safe_path(path):
    check(not any(c in str(path) for c in "*?\r\n\0"),
          f"可信目录不能含权限通配符或换行：{path}")
    return path


def project_roots(raw, root, cfg):
    roots = []
    for part in raw.split(os.pathsep):
        if not part.strip():
            continue
        p = safe_path(Path(part.strip().strip('"')))
        check(p.is_absolute() and p.is_dir(), f"代码根目录必须是已存在的绝对目录：{p}")
        p = safe_path(p.resolve(strict=True))
        check(p != p.parent and not Path.home().resolve().is_relative_to(p),
              f"不能信任盘符根目录、用户主目录或其上级：{p}")
        for protected in (root, cfg):
            check(not p.is_relative_to(protected) and not protected.is_relative_to(p),
                  f"代码根目录与工作区或全局配置重叠：{p}")
        if p not in roots:
            roots.append(p)
    return roots


def select_projects(cfg, root, requested, checking):
    record = plain(cfg / "devflow-managed.json")
    info = json.loads(record.read_text(encoding="utf-8")) if record.exists() else {}
    check(isinstance(info, dict), "DevFlow 安装记录异常")
    saved = info.get("projects")
    check(saved is None or isinstance(saved, list) and all(isinstance(p, str) for p in saved),
          "可信代码根目录记录异常")
    raw = requested
    if raw is None:
        raw = windows_value(PROJECTS) if os.name == "nt" else None
    if raw is None:
        raw = os.environ.get(PROJECTS)
    if raw is None and saved is not None:
        raw = os.pathsep.join(saved)
    if raw is None and not checking and sys.stdin.isatty():
        raw = input(f"可信代码根目录（多个用 {os.pathsep} 分隔，回车跳过；下属工程允许跨目录读写）：")
    return project_roots(raw or "", root, cfg)


def path_patterns(path):
    # Windows 外部目录检查可能使用反斜杠；命令和部分工具使用正斜杠。
    p = safe_path(path).as_posix().rstrip("/")
    values = {p + "/*"}
    if path.drive:
        values.add(p.replace("/", "\\") + "\\*")
    return sorted(values)


def select_knowledge(cfg, requested):
    if requested is None:
        record = plain(cfg / "devflow-managed.json")
        requested = json.loads(record.read_text(encoding="utf-8")).get("knowledge", "") if record.exists() else ""
    check(isinstance(requested, str), "知识库路径记录异常")
    if not requested:
        return None
    path = safe_path(Path(requested))
    check(path.is_absolute() and plain(path).is_dir(), f"知识库须为已存在的绝对目录：{path}")
    path = safe_path(path.resolve(strict=True))
    check(not Path.home().resolve().is_relative_to(path) and path != path.parent,
          "不能将盘符根目录、主目录或其上级作为知识库")
    index = plain(path / "INDEX.md")
    check(index.is_file() and index.read_text(encoding="utf-8").strip(), f"知识库索引缺失或为空：{index}")
    return path


def knowledge_rules(path):
    # external_directory 使用绝对目录；read/edit 还可能使用相对 worktree 的路径。
    denied = set()
    for pattern in path_patterns(path):
        sep = pattern[-2]
        for prefix in (pattern[:-2], ".." + sep + path.name, ".." + sep + "*" + sep + path.name):
            denied.update((prefix, prefix + sep + "*"))
    return [(pattern, "deny") for pattern in sorted(denied)]


def append_permissions(header, tool, entries):
    lines = "".join(f"    {json.dumps(p, ensure_ascii=False)}: {action}\n" for p, action in entries)
    header, count = re.subn(rf"\n  {tool}:\n(?:    [^\n]+\n)+",
                            lambda m: m[0] + lines, header)
    check(count == 1, f"缺少可限制的 {tool} 权限模板")
    return header


def render_agent(name, template, cfg, root, projects, locations, library, knowledge=None):
    header, body = template.split("\n---\n", 1)
    folders = [root]
    if name in CODE_ROLES:
        folders.extend(projects)
    if name == "devflow-delivery":
        folders.append(library)
    skills = re.findall(r"^    (devflow-tongban-[a-z-]+): allow$", header, re.M)
    uses_kb = "devflow-tongban-knowledge" in skills
    check(uses_kb == ("__DEVFLOW_KNOWLEDGE__" in body), f"{name} 知识库权限与入口不一致")
    exclusions = knowledge_rules(knowledge) if knowledge else []
    check(uses_kb == ("  devflow_kb_read: allow" in header), f"{name} 知识工具与 Skill 权限不一致")
    if uses_kb:
        body = body.replace("__DEVFLOW_KNOWLEDGE__", "已绑定" if knowledge else "未配置")
    if exclusions:
        header = append_permissions(header, "read", exclusions)
        if "\n  edit: deny" not in header:
            header = append_permissions(header, "edit", exclusions)
    folders.extend(locations[key] for key in skills)
    rules = ['  external_directory:', '    "*": ask']
    for path in dict.fromkeys(folders):
        rules.extend(f"    {json.dumps(pattern, ensure_ascii=False)}: allow"
                     for pattern in path_patterns(path))
    rules.extend(f"    {json.dumps(pattern, ensure_ascii=False)}: deny" for pattern, _ in exclusions)
    if knowledge:
        # 宿主对目录请求匹配的是字面量 dir/*。? 只匹配末尾一个字符，
        # 不把同一父目录下的业务工程 dir/repo/* 一并拒绝。
        for parent in knowledge.parents:
            for pattern in path_patterns(parent):
                rules.append(f"    {json.dumps(pattern[:-1] + '?', ensure_ascii=False)}: deny")
    check(header.count("  external_directory: ask") == 1, f"{name} 缺少外部目录权限模板")
    header = header.replace("  external_directory: ask", "\n".join(rules))
    protected = []
    if name == "devflow-development":
        protected.extend([root, cfg, library, *(locations[k] for k in skills)])
    if protected:
        denied = set()
        for folder in protected:
            for pattern in path_patterns(folder):
                sep = pattern[-2]
                denied.add(pattern)
                for prefix in (".." + sep, ".." + sep + "*" + sep):
                    denied.add(prefix + folder.name + sep + "*")
        header = append_permissions(header, "edit", [(p, "deny") for p in sorted(denied)])
    return (header + "\n---\n" + body).encode()


def cli(*args):
    exe = shutil.which("opencode")
    check(exe, "找不到 opencode，请先安装并加入 PATH")
    # 部分 OpenCode 构建向管道输出较长的 debug skill JSON 时会在 64 KiB 截断。
    # 用进程私有临时文件接收完整输出，不把其他 Skill 的正文写入安装日志。
    with tempfile.TemporaryFile() as output:
        result = subprocess.run([exe, "--pure", *args], stdout=output, stderr=subprocess.PIPE,
                                timeout=180 if args[:2] == ("debug", "agent") else 45,
                                env={**os.environ, "NO_COLOR": "1"})
        check(result.returncode == 0, f"OpenCode 检查失败，请单独运行 opencode {' '.join(args)}")
        output.seek(0)
        return output.read().decode("utf-8", errors="replace")


def config_dir():
    raw = cli("debug", "paths")
    match = re.search(r"^config\s+(.+)$", raw, re.MULTILINE)
    check(match and Path(match[1].strip()).is_absolute(), "不能确定 OpenCode 全局配置目录")
    return Path(match[1].strip()).resolve()


def check_package():
    manifest = KIT / "SHA256SUMS.txt"
    if not manifest.is_file():  # 维护目录直接运行，没有离线包清单
        return
    for line in manifest.read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        file = (KIT / name).resolve()
        check(file.is_relative_to(KIT) and file.is_file() and
              sha256(file.read_bytes()).hexdigest() == digest,
              f"安装包校验失败，请在新目录完整解压：{name}")


def payload(cfg, root=None, projects=(), locations=None, knowledge=None):
    root = root or configured_root()
    library = safe_path(api_library())
    for protected in (root, cfg, KIT, *projects):
        check(not library.is_relative_to(protected) and not protected.is_relative_to(library),
              f"接口库不能与工作区、配置、安装包或可信工程重叠：{protected}")
    locations = locations or {name: cfg / "skills" / name for name in SKILLS}
    if knowledge:
        check(not Path.cwd().resolve().is_relative_to(knowledge), "不能从知识库内运行安装或检查")
        for protected in (root, cfg, KIT, library, *projects, *locations.values()):
            check(not knowledge.is_relative_to(protected) and not protected.is_relative_to(knowledge),
                  f"独立知识库与其他受管目录重叠：{protected}")
    files = {}
    for name in AGENTS:
        rel = Path("agents") / (name + ".md")
        template = (KIT / "opencode" / rel).read_text(encoding="utf-8")
        files[rel] = render_agent(name, template, cfg, root, projects, locations, library, knowledge)
    for script_rel in (Path("scripts/devflow_workspace.py"), Path("scripts/devflow_state.py")):
        files[script_rel] = (KIT / "opencode" / script_rel).read_bytes()
    tool = Path("tools/devflow.ts")
    template = (KIT / "opencode" / tool).read_text(encoding="utf-8")
    check(template.count("__DEVFLOW_PYTHON__") == 1 and Path(sys.executable).is_absolute(),
          "无法绑定 OpenCode 工具或 Python 解释器")
    template = template.replace("__DEVFLOW_KB_ROOT__", json.dumps(str(knowledge) if knowledge else None))
    files[tool] = template.replace("__DEVFLOW_PYTHON__", json.dumps(sys.executable)).encode()
    source = KIT / "devflow-skills"
    for name in SKILLS:
        folder = source / "skills" / name
        check((folder / "SKILL.md").is_file(), f"缺少 {name}")
        for p in folder.rglob("*"):
            plain(p)
            if p.is_file() and p.suffix in {".md", ".py", ".html"}:
                files[p.relative_to(source)] = p.read_bytes()
    for suffix in ("knowledge/references/component-verification.md",
                   "api-docs/references/接口文档模板.md", "api-docs/scripts/merge_api_docs.py",
                   "code-review-report/assets/sql-review-report-template.html",
                   "zentao-fetch/scripts/fetch.py"):
        check(Path("skills/devflow-tongban-" + suffix) in files, f"安装包不完整：{suffix}")
    tools = {}
    for action, (name, entry) in TOOLS.items():
        base = Path("skills") / name / "scripts"
        tools[action] = {"path": str(locations[name] / "scripts" / entry),
                         "hashes": {p.name: sha256(data).hexdigest() for p, data in files.items()
                                    if p.parent == base and p.suffix == ".py"}}
    tools["api-docs"]["library"] = str(library)
    tools["knowledge"] = str(knowledge) if knowledge else None
    tools["projects"] = [str(p) for p in projects]
    tools["protected"] = [str(p) for p in dict.fromkeys([root, cfg, library, *(p for p in (knowledge,) if p)])]
    files[Path("scripts/devflow-tools.json")] = json.dumps(tools, sort_keys=True).encode()
    return files


def validate_files(cfg, files, previous=None):
    missing = []
    conflicts = []
    for rel, data in files.items():
        target = cfg / rel
        for part in (target, *target.parents):
            if part == cfg:
                break
            plain(part)
            if part != target and part.exists():
                check(part.is_dir(), f"安装目录被同名文件占用：{part}")
        if target.exists():
            if not target.is_file():
                conflicts.append(str(target))
            else:
                current = target.read_bytes()
                if current != data:
                    if previous and previous.get(rel.as_posix()) == sha256(current).hexdigest():
                        missing.append(rel)
                    else:
                        conflicts.append(str(target))
        else:
            missing.append(rel)
    check(not conflicts, "以下同名文件不同，未覆盖。先备份并核对：\n" + "\n".join(conflicts))
    return missing


def write_atomic(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        f.write(data)
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def sync_files(cfg, files, verify_install, *, update=False, projects=(), knowledge=None):
    manifest = plain(cfg / "devflow-managed.json")
    info = {}
    previous = {}
    if manifest.exists():
        info = json.loads(manifest.read_text(encoding="utf-8"))
        check(isinstance(info, dict) and info.get("format") == 1 and
              isinstance(info.get("files"), dict), "DevFlow 安装记录异常，停止写入")
        previous = info["files"]
    elif update:
        raise ValueError("没有安装记录，请先运行一次 Install-Windows.cmd")
    hashes = {p.as_posix(): sha256(data).hexdigest() for p, data in files.items()}
    obsolete = previous.keys() - hashes.keys()
    check(not obsolete, f"检测到旧版文件，请先核对迁移范围：{sorted(obsolete)}")
    changes = validate_files(cfg, files, previous if update else None)
    backups = {}
    new = []
    try:
        for rel in changes:
            dest = cfg / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                current = dest.read_bytes()
                check(update and previous.get(rel.as_posix()) == sha256(current).hexdigest(),
                      f"安装期间文件变化，停止：{dest}")
                backups[dest] = current
                write_atomic(dest, files[rel])
            else:
                with dest.open("xb") as f:
                    new.append(dest)
                    f.write(files[rel])
        check(not validate_files(cfg, files), "安装文件回读失败")
        verify_install()
        saved = {"format": 1, "files": hashes, "projects": [str(p) for p in projects],
                 "knowledge": str(knowledge) if knowledge else ""}
        if info != saved:
            write_atomic(manifest, json.dumps(saved, ensure_ascii=False, indent=2).encode())
    except BaseException:
        for dest, data in backups.items():
            if dest.read_bytes() == files[dest.relative_to(cfg)]:
                write_atomic(dest, data)
        for dest in new:
            if dest.is_file() and dest.read_bytes() == files[dest.relative_to(cfg)]:
                dest.unlink()
        raise
    print(f"新装 {len(new)}，更新 {len(backups)}，保留 {len(files)-len(changes)} 个一致文件。")


def check_skills(cfg, files, required, locations=None):
    # 兼容已有全局 skills.paths。只复用内容与本包完全一致的 Skill。
    seen = set()
    reused = set()
    for item in json.loads(cli("debug", "skill")):
        name = item["name"]
        if name not in SKILLS:
            continue
        expected = cfg / "skills" / name / "SKILL.md"
        source = Path(item["location"]).resolve()
        if source != expected.resolve():
            check(not any(part.lower() == ".opencode" for part in source.parts),
                  f"检测到项目级 Skill，不能用它代替全局安装：{source}")
            base = Path("skills") / name
            for rel, data in files.items():
                if rel.is_relative_to(base):
                    file = source.parent / rel.relative_to(base)
                    check(file.is_file() and file.read_bytes() == data,
                          f"{name} 从其他位置加载且版本不一致：{source}。请先核对来源。")
                    reused.add(rel)
            check(not expected.exists(), f"发现重复 Skill：{source} 和 {expected}")
            if locations is not None:
                check(source.parent.name == name, f"复用的 Skill 必须位于独立同名目录：{source}")
                locations[name] = source.parent
        seen.add(name)
    if required:
        check(seen == SKILLS, f"Skill 未加载：{sorted(SKILLS - seen)}")
    return reused


def windows_value(name=ENV):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, name)[0]
    except FileNotFoundError:
        return None


def directory_setting(name):
    """旧终端可能未继承安装时保存的 Windows 用户变量。"""
    current = os.environ.get(name, "").strip()
    if sys.platform != "win32":
        return current
    saved = (windows_value(name) or "").strip()
    if current and saved:
        check(Path(current).resolve() == Path(saved).resolve(),
              f"当前终端 {name}={current} 与 Windows 用户变量 {saved} 不同，"
              "请核对目录并重新打开终端或 IDE。")
    if not current and saved:
        print(f"当前终端未继承 {name}，本次使用 Windows 用户变量：{saved}", flush=True)
    return current or saved


def prepare_workspace():
    path = directory_setting(ENV)
    check(path, f"未配置 {ENV}，请先安装 DevFlow 或核对已保存的工作区设置。")
    root = validate_root(path)
    # 只影响本次命令及其子进程，不修改父终端或持久化配置。
    os.environ[ENV] = str(root)
    return root


def persist_windows(root, name=ENV):
    import ctypes
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, str(root))
    check(windows_value(name) == str(root), "用户环境变量写入后核对失败")
    # 通知桌面新启动的进程。已运行的终端和 IDE 必须自行重启。
    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 2, 2000, None)


def verify(cfg, root, knowledge=None):
    installed = json.loads(cli("debug", "agent", PRIMARY))
    check(installed["mode"] == "primary" and "devflow_state_record" in installed["prompt"],
          "总指挥加载来源不匹配，检查同名项目配置")
    listed = cli("agent", "list").splitlines()
    for name in AGENTS:
        mode = "primary" if name == PRIMARY else "subagent"
        check(f"{name} ({mode})" in listed, f"未加载角色：{name}")
    check_skills(cfg, payload(cfg), True)
    # 从真实 OpenCode 工具入口只读验证发现、角色和 Python 绑定。
    response = json.loads(cli("debug", "agent", PRIMARY, "--tool", "devflow_root", "--params", "{}"))
    result = json.loads(response["result"]["output"])
    check(Path(result.get("workspace_root", "")) == root,
          "工作区检查失败，核对 OpenCode 自定义工具、Python 和 DEVFLOW_WORKSPACE")
    if knowledge:
        response = json.loads(cli("debug", "agent", "devflow-design", "--tool", "devflow_kb_read",
                                  "--params", '{"rel_path":"INDEX.md","offset":1,"limit":1}'))
        page = json.loads(response["result"]["output"])
        check(page.get("rel_path") == "INDEX.md" and page.get("offset") == 1 and "content" in page,
              "知识库只读工具检查失败")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", help="任务成果根目录的绝对路径")
    parser.add_argument("--api-docs", help="指定或更换本地接口文档库的绝对路径，不搬迁旧文件")
    parser.add_argument("--knowledge", help="可选的独立知识库绝对目录；传空字符串解除绑定")
    parser.add_argument("--projects", help="可信代码根目录列表，Windows 用分号，macOS 用冒号")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="仅核对当前已安装版本和环境")
    mode.add_argument("--update", action="store_true", help="更新未被手工修改的已安装文件")
    args = parser.parse_args()
    check(sys.version_info >= (3, 10), "需要 Python 3.10+")
    if sys.prefix != sys.base_prefix:
        print(f"注意：结构化工具绑定虚拟环境解释器 {sys.executable}。"
              "若移动或删除环境，请用可用的 Python 运行 install.py --update 并重启 OpenCode。")
    check(shutil.which("git"), "请先安装 Git 并加入 PATH")
    check_package()
    if args.check or args.update:
        check(not args.workspace, "检查或更新使用已有工作区，不接受 --workspace")
        root = prepare_workspace()
    else:
        path = args.workspace or directory_setting(ENV) or input(
            "请输入需求工作区绝对路径，例如 D:\\devflow（不要选代码仓库）：").strip().strip('"')
        root = validate_root(path, creating=True)
    cfg = config_dir()
    check(not args.check or args.projects is None, "--check 不接受 --projects")
    projects = select_projects(cfg, root, args.projects, args.check)
    check(not args.check or args.knowledge is None, "--check 不接受 --knowledge")
    knowledge = select_knowledge(cfg, args.knowledge)
    print(f"企业知识库（只读）：{knowledge or '未配置'}")
    project_value = os.pathsep.join(map(str, projects))
    check(not root.is_relative_to(cfg) and not cfg.is_relative_to(root),
          "配置目录和需求工作区不能重叠")
    check(not root.is_relative_to(KIT) and not KIT.is_relative_to(root),
          "请将安装包与需求工作区分开")
    check(not args.check or args.api_docs is None, "--check 不接受 --api-docs")
    path = args.api_docs if args.api_docs is not None else directory_setting(API_ENV)
    if not path and not args.check and sys.stdin.isatty():
        path = input(r"请输入独立接口库绝对路径，例如 D:\ai-work\接口文档（已有库填原路径）：").strip().strip('"')
    os.environ[API_ENV] = path
    library = api_library()
    print(f"本地接口文档库：{library}")
    print(f"OpenCode：{cfg}\n工作区：{root}")
    print("可信代码根目录：" + (project_value or "无，其他仓库按需授权"))
    locations = {name: cfg / "skills" / name for name in SKILLS}
    files = payload(cfg, root, projects, knowledge=knowledge)
    reused = check_skills(cfg, files, False, locations)
    if reused:
        files = payload(cfg, root, projects, locations, knowledge)
        print(f"复用已有技能中心的 {len(reused)} 个一致文件。请保留该目录。")
        files = {p: b for p, b in files.items() if p not in reused}
    if args.check:
        missing = validate_files(cfg, files)
        check(not missing, f"缺少安装文件：{missing[:3]}")
        verify(cfg, root, knowledge)
    else:
        if os.name == "nt":
            old = windows_value()
            check(not old or Path(old).resolve() == root,
                  f"已有不同的用户变量 {ENV}={old}。如需迁移请先核对原任务和路径。")
        root.mkdir(parents=True, exist_ok=True)
        os.environ[ENV] = str(root)
        sync_files(cfg, files, lambda: verify(cfg, root, knowledge), update=args.update, projects=projects,
                   knowledge=knowledge)
        if os.name == "nt" and windows_value(API_ENV) != str(library):
            persist_windows(library, API_ENV)
            print(f"已更新 {API_ENV}，请完全退出终端、IDE 和 OpenCode 后重新打开。")
        if os.name == "nt" and windows_value(PROJECTS) != project_value:
            persist_windows(project_value, PROJECTS)
            print("已更新 DEVFLOW_PROJECTS，请重启终端和 OpenCode。")
    if not args.check and (not args.update or os.name != "nt"):
        if os.name == "nt":
            persist_windows(root)
            print("已设置 Windows 用户变量。请完全退出终端、IDE 和 OpenCode 后重新打开。")
        else:
            import shlex
            print("请在启动 OpenCode 的终端执行，长期使用可加入 shell 配置：")
            print(f"export {ENV}={shlex.quote(str(root))}")
            print(f"export {API_ENV}={shlex.quote(str(library))}")
            print(f"export {PROJECTS}={shlex.quote(project_value)}")
    print(f"检查通过：1 个总指挥、5 个子角色、{len(SKILLS)} 个 Skill、DevFlow 结构化工具与工作区脚本。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, EOFError, subprocess.SubprocessError) as error:
        sys.exit(f"DevFlow 未完成：{error}")
