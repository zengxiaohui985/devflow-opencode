"""从 DevFlow 官方仓库快进，再用拉取后的安装器同步运行文件。"""
from pathlib import Path
import subprocess
import sys

KIT = Path(__file__).resolve().parent
ORIGINS = {"https://github.com/zengxiaohui985/devflow-opencode.git",
           "git@github.com:zengxiaohui985/devflow-opencode.git"}


def git(*args):
    return subprocess.run(["git", *args], cwd=KIT, check=True, stdout=subprocess.PIPE,
                          encoding="utf-8", errors="replace").stdout.strip()


def refresh():
    if Path(git("rev-parse", "--show-toplevel")).resolve() != KIT:
        raise ValueError("请在独立克隆的 devflow-opencode 仓库内更新")
    if git("branch", "--show-current") != "main" or git("remote", "get-url", "origin") not in ORIGINS:
        raise ValueError("只更新指定的 devflow-opencode 仓库 main 分支")
    if git("status", "--porcelain", "--untracked-files=all"):
        raise ValueError("安装源有本地改动，请先核对。不会清理、暂存或覆盖改动")
    # -I 不自动加载当前目录。核对安装源后再导入，并在拉取前校验工作区。
    sys.path.insert(0, str(KIT))
    from install import prepare_workspace
    prepare_workspace()
    git("fetch", "--no-tags", "--no-recurse-submodules", "origin", "refs/heads/main")
    target = git("rev-parse", "FETCH_HEAD")
    if git("merge-base", "HEAD", target) != git("rev-parse", "HEAD"):
        raise ValueError("本地有独立提交，无法安全快进")
    git("merge", "--ff-only", target)
    print("安装源版本：" + target[:12], flush=True)


if __name__ == "__main__":
    try:
        refresh()
        sys.exit(subprocess.call([sys.executable, "-I", "-B", str(KIT / "install.py"),
                                  "--update"], cwd=KIT))
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        sys.exit(f"更新未完成：{error}")
