"""在版本目录内临时构建，将单文件成品发布到 dist 和 releases。"""

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
VERSION_DIR = TOOLS.parent
PROJECT = VERSION_DIR.parents[1]


def prepare_tk(work, environment):
    """将捆绑 Python 的 Tcl 脚本置于普通路径，避免 WindowsApps 初始化失败。"""
    scripts = Path(sys.base_prefix) / "tcl"
    if scripts.is_dir():
        copied = work / "tcl"
        shutil.copytree(scripts, copied)
        environment["TCL_LIBRARY"] = str(copied / "tcl8.6")
        environment["TK_LIBRARY"] = str(copied / "tk8.6")
    subprocess.run([sys.executable, "-B", "-c",
                    "import tkinter; root = tkinter.Tk(); root.withdraw(); root.destroy()"],
                   env=environment, check=True)


def build(assume_yes=False):
    release = VERSION_DIR.name
    constants = (VERSION_DIR / "src" / "runtime.py").read_text(encoding="utf-8")
    if not re.fullmatch(r"v\d+\.\d+\.\d+", release) or f'VERSION = "{release}"' not in constants:
        raise RuntimeError("版本目录名与 src/runtime.py 中的 VERSION 必须一致。")
    filename = f"GTA6转译包管理器_{release}.exe"
    command = [sys.executable, "-B", "-X", "utf8"]
    missing = importlib.util.find_spec("PyInstaller") is None
    if missing:
        print("未检测到 PyInstaller。打包需要从 PyPI 下载，依赖仅保留在本次构建目录。", flush=True)
        if not assume_yes and input("是否自动下载安装？输入 Y 后回车继续 [y/N] ").strip().casefold() != "y":
            print("已取消打包。", flush=True)
            return 1
    with tempfile.TemporaryDirectory(prefix="_build-", dir=TOOLS) as work:
        temp = Path(work)
        environment = os.environ.copy()
        environment.update({
            "PYTHONPYCACHEPREFIX": str(temp / "pycache"), "PYINSTALLER_CONFIG_DIR": str(temp / "pyinstaller"),
            "TEMP": work, "TMP": work,
        })
        prepare_tk(temp, environment)
        if missing:
            dependency = temp / "dependencies"
            subprocess.run(
                [*command, "-m", "pip", "--disable-pip-version-check", "--no-cache-dir",
                 "install", "--only-binary=:all:", "--target", str(dependency), "PyInstaller>=6.12,<7"],
                cwd=TOOLS, env=environment, check=True,
            )
            inherited = environment.get("PYTHONPATH", "")
            environment["PYTHONPATH"] = os.pathsep.join(item for item in (str(dependency), inherited) if item)
        subprocess.run(
            [*command, "-m", "PyInstaller", "--onefile", "--windowed", "--noupx", "--noconfirm",
             "--name", Path(filename).stem, "--distpath", str(temp / "dist"),
             "--workpath", str(temp / "work"), "--specpath", work, str(VERSION_DIR / "src" / "main.py")],
            cwd=VERSION_DIR, env=environment, check=True,
        )
        product = temp / "dist" / filename
        for destination in (VERSION_DIR / "dist", PROJECT / "releases"):
            destination.mkdir(parents=True, exist_ok=True)
            staged = destination / (filename + ".tmp")
            try:
                shutil.copy2(product, staged)
                os.replace(staged, destination / filename)
            finally:
                staged.unlink(missing_ok=True)
            print(f"已生成 {destination / filename}", flush=True)
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(build("--yes" in sys.argv[1:]))
    except (OSError, RuntimeError, subprocess.CalledProcessError, EOFError) as error:
        print(f"打包未完成。请检查 Python、网络连接、磁盘空间及同名 EXE 是否正在运行。\n{error}", file=sys.stderr)
        raise SystemExit(1)
