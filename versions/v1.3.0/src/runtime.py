"""版本目录、兼容存储与进程间互斥。"""

import copy
import json
import os
import stat
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from fsops import ManagerError, checked_path, info, linked

VERSION = "v1.3.0"
GAME_EXE = "game_scarlett_master.exe"
CONFIG_DEFAULT = {
    "schema_version": 1, "game_dir": None, "history": [],
    "save_prompt_on_launch": True, "custom_save_roots": [], "save_source_mappings": {},
}
STATE_DEFAULT = {"schema_version": 1, "active": None}


@dataclass(frozen=True)
class Runtime:
    project: Path
    version_dir: Path
    root: Path
    sandbox: bool

    @property
    def data(self):
        return self.root / "data"

    @property
    def active(self):
        return self.root / "active_pack"

    @property
    def backups(self):
        return self.root / "backups"

    @property
    def staging(self):
        return self.root / "_work"

    def setup(self):
        for path in (self.data, self.active, self.backups):
            checked_path(path).mkdir(parents=True, exist_ok=True)

    def external_roots(self):
        if self.sandbox:
            return self.root / "LocalAppData", self.root / "RoamingAppData"
        return host_appdata()


def host_appdata():
    profile = Path.home() / "AppData"
    return (
        Path(os.environ.get("LOCALAPPDATA") or profile / "Local"),
        Path(os.environ.get("APPDATA") or profile / "Roaming"),
    )


def resolve_runtime(sandbox=False, *, frozen=None, executable=None, source=None):
    frozen = getattr(sys, "frozen", False) if frozen is None else frozen
    if frozen:
        home = checked_path(executable or sys.executable).parent
        project = home
        if home.name.casefold() == "releases":
            proposed = home.parent
        elif home.name.casefold() == "dist" and home.parent.parent.name == "versions":
            proposed = home.parents[2]
        else:
            proposed = home
        if checked_path(proposed, "current_version.txt").is_file() and checked_path(proposed, "versions").is_dir():
            project = proposed
            version_dir = project / "versions" / VERSION
        else:
            version_dir = home
    else:
        version_dir = checked_path(source or __file__).parents[1]
        project = version_dir.parents[1]
    root = version_dir / "_sandbox_runtime" if sandbox else project / "shared_runtime"
    return Runtime(project, version_dir, root, sandbox)


def load_json(path, defaults):
    checked_path(path)
    try:
        with path.open(encoding="utf-8-sig") as stream:
            saved = json.load(stream)
    except FileNotFoundError:
        return copy.deepcopy(defaults)
    except (UnicodeError, ValueError) as error:
        raise ManagerError(f"配置文件无法读取，请保留并检查（{path}）。") from error
    if not isinstance(saved, dict):
        raise ManagerError(f"配置文件格式有误（{path}）。")
    if type(saved.get("schema_version", 1)) is not int or saved.get("schema_version", 1) < 1:
        raise ManagerError(f"schema_version 格式无效（{path}）。")
    if type(saved.get("minimum_reader_version", 1)) is not int or saved.get("minimum_reader_version", 1) > 1:
        raise ManagerError(f"请使用创建该文件的兼容版本（{path}）。")
    result = copy.deepcopy(defaults)
    result.update(saved)
    return result


def save_json(path, data):
    checked_path(path)
    previous = info(path)
    descriptor, name = tempfile.mkstemp(prefix=f".{path.stem}-", suffix=".tmp", dir=path.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            json.dump(data, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        readonly = previous is not None and not previous.st_mode & stat.S_IWRITE
        if readonly:
            path.chmod(previous.st_mode | stat.S_IWRITE)
        try:
            os.replace(temporary, path)
        finally:
            if readonly and path.exists():
                path.chmod(previous.st_mode)
    finally:
        temporary.unlink(missing_ok=True)


class RuntimeLock:
    def __init__(self, runtime):
        self.path = runtime.data / "manager.lock"
        self.stream = None

    def acquire(self):
        stream = checked_path(self.path).open("a+b")
        try:
            stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            stream.close()
            raise ManagerError("已有管理器正在使用同一套运行数据，请先关闭另一个窗口。") from error
        self.stream = stream

    def close(self):
        if self.stream is not None:
            self.stream.close()
            self.stream = None


def find_game(project, max_depth=3):
    """优先检查项目同级，有限度地检查上一级目录中的相邻项目。"""
    def search(root, depth, skip=None):
        try:
            root_info = info(checked_path(root))
            if not root_info or linked(root_info):
                return None
            pending = [(root, 0)]
            for directory, level in pending:
                if len(pending) > 2500:
                    break
                try:
                    directory = checked_path(directory)
                    exe = checked_path(directory, GAME_EXE)
                    if exe.is_file():
                        return directory
                    if level == depth:
                        continue
                    for child in sorted(directory.iterdir(), key=lambda item: item.name.casefold()):
                        if child == skip or child.name.startswith((".", "$")):
                            continue
                        child_info = info(child)
                        if child_info and not linked(child_info) and child.is_dir():
                            pending.append((child, level + 1))
                except (ManagerError, OSError):
                    continue
        except (ManagerError, OSError):
            return None
        return None

    parent = project.parent
    return search(parent, max_depth, project) or (
        search(parent.parent, min(max_depth, 2), parent) if parent.parent != parent else None
    )
