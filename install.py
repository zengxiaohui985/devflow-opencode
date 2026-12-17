"""DevFlow 用户级安装。仅写入六个角色、七个 Skill 和工作区脚本。"""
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
from devflow_workspace import check, configured_root, plain, validate_root

PRIMARY = "devflow-orchestrator"
AGENTS = {PRIMARY, "devflow-requirement", "devflow-design", "devflow-development",
          "devflow-code-review", "devflow-delivery"}
SKILLS = {"devflow-tongban-" + suffix for suffix in (
    "api-docs", "code-review-report", "database-standards", "java-standards",
    "requirement-parsing", "security-standards", "zentao-fetch")}
ENV = "DEVFLOW_WORKSPACE"


def cli(*args):
    exe = shutil.which("opencode")
    check(exe, "找不到 opencode，请先安装并加入 PATH")
    result = subprocess.run([exe, "--pure", *args], capture_output=True,
                            encoding="utf-8", errors="replace", timeout=45,
                            env={**os.environ, "NO_COLOR": "1"})
    check(result.returncode == 0, f"OpenCode 检查失败，请单独运行 opencode {' '.join(args)}")
    return result.stdout


def config_dir():
    raw = cli("debug", "paths")
    match = re.search(r"^config\s+(.+)$", raw, re.MULTILINE)
    check(match and Path(match[1].strip()).is_absolute(), "不能确定 OpenCode 全局配置目录")
    return Path(match[1].strip()).resolve()


def helper_command(cfg):
    # 使用 OpenCode 终端可直接调用的启动器，避免 PowerShell 对带引号可执行文件的特殊语法。
    launcher = "python3"
    if os.name == "nt":
        launcher = "py -3" if shutil.which("py") else "python"
    script = (cfg / "scripts/devflow_workspace.py").as_posix()
    check(not any(c in script for c in "'\"$`%!*?\r\n"), "配置路径包含不支持的 shell 或权限模式字符")
    return f'{launcher} -I -B "{script}"'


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


def payload(cfg):
    files = {}
    for name in AGENTS:
        rel = Path("agents") / (name + ".md")
        data = (KIT / "opencode" / rel).read_bytes()
        if name == PRIMARY:
            check(b"__DEVFLOW_COMMAND__" in data, "缺少总指挥安装模板")
            data = data.replace(b"__DEVFLOW_COMMAND__", helper_command(cfg).encode())
        files[rel] = data
    rel = Path("scripts/devflow_workspace.py")
    files[rel] = (KIT / "opencode" / rel).read_bytes()
    source = KIT / "devflow-skills"
    for name in SKILLS:
        folder = source / "skills" / name
        check((folder / "SKILL.md").is_file(), f"缺少 {name}")
        for p in folder.rglob("*"):
            plain(p)
            if p.is_file() and p.suffix in {".md", ".py", ".html"}:
                files[p.relative_to(source)] = p.read_bytes()
    for suffix in ("api-docs/references/接口文档模板.md",
                   "code-review-report/assets/sql-review-report-template.html",
                   "zentao-fetch/scripts/fetch.py"):
        check(Path("skills/devflow-tongban-" + suffix) in files, f"安装包不完整：{suffix}")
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


def sync_files(cfg, files, verify_install, *, update=False):
    manifest = plain(cfg / "devflow-managed.json")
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
        if hashes != previous:
            write_atomic(manifest, json.dumps({"format": 1, "files": hashes},
                                              ensure_ascii=False, indent=2).encode())
    except BaseException:
        for dest, data in backups.items():
            if dest.read_bytes() == files[dest.relative_to(cfg)]:
                write_atomic(dest, data)
        for dest in new:
            if dest.is_file() and dest.read_bytes() == files[dest.relative_to(cfg)]:
                dest.unlink()
        raise
    print(f"新装 {len(new)}，更新 {len(backups)}，保留 {len(files)-len(changes)} 个一致文件。")


def check_skills(cfg, files, required):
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
        seen.add(name)
    if required:
        check(seen == SKILLS, f"Skill 未加载：{sorted(SKILLS - seen)}")
    return reused


def windows_value():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            return winreg.QueryValueEx(key, ENV)[0]
    except FileNotFoundError:
        return None


def persist_windows(root):
    import ctypes
    import winreg
    with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, "Environment", 0, winreg.KEY_SET_VALUE) as key:
        winreg.SetValueEx(key, ENV, 0, winreg.REG_SZ, str(root))
    check(windows_value() == str(root), "用户环境变量写入后核对失败")
    # 通知桌面新启动的进程。已运行的终端和 IDE 必须自行重启。
    ctypes.windll.user32.SendMessageTimeoutW(
        0xFFFF, 0x001A, 0, ctypes.c_wchar_p("Environment"), 2, 2000, None)


def verify(cfg, root):
    installed = json.loads(cli("debug", "agent", PRIMARY))
    check(installed["mode"] == "primary" and helper_command(cfg) in installed["prompt"],
          "总指挥加载来源不匹配，检查同名项目配置")
    listed = cli("agent", "list").splitlines()
    for name in AGENTS:
        mode = "primary" if name == PRIMARY else "subagent"
        check(f"{name} ({mode})" in listed, f"未加载角色：{name}")
    check_skills(cfg, payload(cfg), True)
    # 运行的确实是刚安装的脚本，而不是仓库里的同名脚本。
    args = helper_command(cfg).split(' "', 1)[0].split()
    result = subprocess.run([*args, str(cfg / "scripts/devflow_workspace.py"), "root"],
                            capture_output=True, encoding="utf-8", timeout=15)
    check(result.returncode == 0 and Path(json.loads(result.stdout)["workspace_root"]) == root,
          "工作区检查失败，核对 Python 版本和 DEVFLOW_WORKSPACE")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", help="任务成果根目录的绝对路径")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="仅核对当前已安装版本和环境")
    mode.add_argument("--update", action="store_true", help="更新未被手工修改的已安装文件")
    args = parser.parse_args()
    check(sys.version_info >= (3, 10), "需要 Python 3.10+")
    check(shutil.which("git"), "请先安装 Git 并加入 PATH")
    check_package()
    if args.check or args.update:
        check(not args.workspace, "检查或更新使用已有工作区，不接受 --workspace")
        root = configured_root()
    else:
        path = args.workspace or os.environ.get(ENV) or input(
            "请输入需求工作区绝对路径，例如 D:\\devflow（不要选代码仓库）：").strip().strip('"')
        root = validate_root(path, creating=True)
    cfg = config_dir()
    check(not root.is_relative_to(cfg) and not cfg.is_relative_to(root),
          "配置目录和需求工作区不能重叠")
    check(not root.is_relative_to(KIT) and not KIT.is_relative_to(root),
          "请将安装包与需求工作区分开")
    print(f"OpenCode：{cfg}\n工作区：{root}")
    files = payload(cfg)
    reused = check_skills(cfg, files, False)
    if reused:
        print(f"复用已有技能中心的 {len(reused)} 个一致文件。请保留该目录。")
        files = {p: b for p, b in files.items() if p not in reused}
    if args.check:
        missing = validate_files(cfg, files)
        check(not missing, f"缺少安装文件：{missing[:3]}")
        verify(cfg, root)
    else:
        if os.name == "nt":
            old = windows_value()
            check(not old or Path(old).resolve() == root,
                  f"已有不同的用户变量 {ENV}={old}。如需迁移请先核对原任务和路径。")
        root.mkdir(parents=True, exist_ok=True)
        os.environ[ENV] = str(root)
        sync_files(cfg, files, lambda: verify(cfg, root), update=args.update)
    if not args.check and not args.update:
        if os.name == "nt":
            persist_windows(root)
            print("已设置 Windows 用户变量。请完全退出终端、IDE 和 OpenCode 后重新打开。")
        else:
            import shlex
            print("请在启动 OpenCode 的终端执行，长期使用可加入 shell 配置：")
            print(f"export {ENV}={shlex.quote(str(root))}")
    print("检查通过：1 个总指挥、5 个子角色、7 个 Skill、工作区脚本。")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, EOFError, subprocess.SubprocessError) as error:
        sys.exit(f"DevFlow 未完成：{error}")
