"""识别启动结构，建立文件清单并准备部署。"""

import re
import stat
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

from fsops import ManagerError, checked_path, copy_original, info, linked, relative_name, stream_copy, transfer
from runtime import GAME_EXE

MOUNT = "independent_mount"
COPY = "independent_copy"
OVERLAY = "game_overlay"
MODES = {
    MOUNT: "独立运行型 · 直接挂载",
    COPY: "独立运行型 · 解压或复制",
    OVERLAY: "游戏目录覆盖型",
}
ENTRY_ORDER = (
    "Launcher.bat", "scripts/play-d3d12.ps1", "leonida.exe", "Start.bat", "Play.bat",
    "Launcher.cmd", "Start.cmd", "Play.cmd", "launcher.exe", "Play-MyRig.cmd",
    "scripts/play-nvidia.ps1", "darner.exe", "leila.exe", "victory.exe", "foxhound.exe", "Build.bat",
    "scripts/play.ps1", "d3d12/target/release/leonida.exe", "d3d12/target/diag/leonida.exe",
    "d3d12/target/debug/leonida.exe",
)
PREPARATION = {"下载 NVIDIA DLSS": "d3d12/Get-NVIDIA-DLSS.cmd", "下载 D3D12 组件": "d3d12/Get-D3D12.cmd"}
PROTECTED_OVERLAY = {".rpf", ".zip", ".7z", ".rar", ".xvd"}
DEPLOYMENT_PREFERENCES = {
    "auto": "自动识别结果", "independent": "强制独立运行", "overlay": "强制游戏目录覆盖",
}
BUILD_ENTRIES = {"build.bat", "scripts/play-nvidia.ps1"}
SOURCE_MANIFESTS = {"cargo.toml", "cmakelists.txt", "package.json"}
SOURCE_DIRECTORIES = {"crates", "src"}
NEW_LAUNCHER_EXES = {"darner.exe", "leila.exe", "victory.exe", "foxhound.exe"}
PATCH_SUFFIXES = {".dll", ".asi", ".patch", ".diff"}
SOURCE_ERROR = (
    "检测到你选择的是 GitHub / Codeberg 源码包（不是编译好的程序）。"
    "请回到项目页面，点击 Releases（发行版）下载编译好的 `.exe` 或打包好的 `.zip`。"
)
BUILD_WARNING = (
    "该包为源码编译型仓库，首次运行需要安装 Rust / Visual Studio C++ 环境；"
    "不想自行编译请前往项目 Releases 下载成品 EXE。"
)


@dataclass(frozen=True)
class Entry:
    name: str
    directory: bool
    size: int = 0
    member: zipfile.ZipInfo | None = None
    modified_ns: int | None = None


@dataclass(frozen=True)
class Pack:
    source: Path
    mode: str
    archive: bool
    entries: tuple[Entry, ...]
    automatic_mode: str
    copy_folder: bool
    source_build: bool = False
    deployment_preference: str = "auto"
    single_exe: bool = False

    @property
    def name(self):
        return self.source.stem if self.archive else self.source.name

    @property
    def launch_entries(self):
        return tuple(sorted((entry.name for entry in self.entries if not entry.directory
                             and Path(entry.name).suffix.casefold() == ".exe"), key=str.casefold))


def named_entry(files):
    return bool(files.intersection(map(str.casefold, ENTRY_ORDER)))


def validate_overlay(entries):
    if any(not entry.directory and Path(entry.name).suffix.casefold() in PROTECTED_OVERLAY for entry in entries):
        raise ManagerError("覆盖包包含游戏资源或压缩包，请只选择转译补丁文件所在的目录。")


def choose_deployment(pack, preference, *, validate=True):
    if not isinstance(preference, str) or preference not in DEPLOYMENT_PREFERENCES:
        raise ManagerError("无法识别所选部署方式。")
    if preference == "overlay" and pack.single_exe:
        raise ManagerError("单文件启动器只能复制到独立激活目录。")
    if preference == "independent":
        mode = COPY if pack.copy_folder or pack.archive or pack.single_exe else MOUNT
    elif preference == "overlay":
        mode = OVERLAY
    else:
        mode = pack.automatic_mode
    if mode == OVERLAY and validate:
        validate_overlay(pack.entries)
    return replace(pack, mode=mode, deployment_preference=preference)


def validate_entries(entries):
    # Windows 的普通路径大小写不敏感，包括隐式创建的中间目录。
    names = {}
    explicit = set()
    for entry in entries:
        path = relative_name(entry.name)
        for parent in reversed(path.parents):
            if parent == Path("."):
                continue
            register_name(names, parent.as_posix(), True)
        key = entry.name.casefold()
        if key in explicit:
            raise ManagerError(f"转译包中存在重复路径（{entry.name}）。")
        explicit.add(key)
        register_name(names, entry.name, entry.directory)


def register_name(names, name, directory):
    key = name.casefold()
    previous = names.setdefault(key, (name, directory))
    if previous != (name, directory):
        raise ManagerError(f"转译包内存在文件名冲突（{name}）。")


def zip_entries(source):
    with zipfile.ZipFile(checked_path(source)) as archive:
        entries = []
        for member in archive.infolist():
            raw_name = member.orig_filename.replace("\\", "/")
            directory = raw_name.endswith("/")
            name = raw_name[:-1] if directory else raw_name
            relative_name(name)
            kind = stat.S_IFMT(member.external_attr >> 16)
            if kind not in {0, stat.S_IFREG, stat.S_IFDIR} or member.external_attr & 0x400:
                raise ManagerError(f"压缩包包含链接或特殊文件（{name}）。")
            if member.flag_bits & 1:
                raise ManagerError("压缩包已加密，请先自行解压，再选择解压后的文件夹。")
            entries.append(Entry(name, directory, member.file_size, member))
    validate_entries(entries)
    roots = {entry.name.split("/", 1)[0] for entry in entries}
    if len(roots) == 1:
        wrapper = roots.pop()
        nested = {entry.name.split("/", 1)[1].casefold() for entry in entries
                  if not entry.directory and "/" in entry.name}
        if nested and (
            wrapper.casefold() == source.stem.casefold()
            or wrapper.casefold().endswith(("-main", "-master"))
            or re.search(r"-(?:v?\d+(?:\.\d+){1,3}|[a-f0-9]{7,40})$", wrapper, flags=re.IGNORECASE)
            or named_entry(nested)
            or (wrapper.casefold() not in {"plugins", "d3d12", "scripts", "src", "crates"}
                and (nested & SOURCE_MANIFESTS
                     or {name.split("/", 1)[0] for name in nested if "/" in name} & SOURCE_DIRECTORIES))
        ):
            entries = [
                Entry(entry.name.split("/", 1)[1], entry.directory, entry.size, entry.member)
                for entry in entries if "/" in entry.name
            ]
    return tuple(entries)


def reject_game_directory(directory):
    if info(checked_path(directory, GAME_EXE)) is not None:
        raise ManagerError("沙箱不能从宿主机游戏目录读取转译包。请使用隔离的测试副本。")


def folder_entries(source, block_game_tree=False):
    result = []
    pending = [checked_path(source)]
    while pending:
        folder = checked_path(pending.pop())
        if block_game_tree:
            reject_game_directory(folder)
        for path in sorted(folder.iterdir(), key=lambda item: item.name.casefold()):
            metadata = path.lstat()
            relative = path.relative_to(source).as_posix()
            if linked(metadata) or not (stat.S_ISDIR(metadata.st_mode) or stat.S_ISREG(metadata.st_mode)):
                raise ManagerError(f"转译包中包含链接或特殊文件（{relative}）。")
            is_dir = stat.S_ISDIR(metadata.st_mode)
            result.append(Entry(relative, is_dir, 0 if is_dir else metadata.st_size,
                                modified_ns=None if is_dir else metadata.st_mtime_ns))
            if is_dir:
                pending.append(path)
    validate_entries(result)
    return tuple(result)


def inspect_pack(source, copy_folder=False, preference="auto", *, validate=True, block_game_tree=False):
    source = checked_path(source)
    metadata = info(source)
    if metadata and stat.S_ISDIR(metadata.st_mode):
        entries = folder_entries(source, block_game_tree)
        archive = False
    elif metadata and stat.S_ISREG(metadata.st_mode) and source.suffix.casefold() == ".exe":
        if source.name.casefold() == GAME_EXE:
            raise ManagerError(f"请选择独立启动器。{GAME_EXE} 如用于覆盖，请放在补丁文件夹或 ZIP 内。")
        relative_name(source.name)
        pack = Pack(source, COPY, False, (Entry(source.name, False, metadata.st_size,
                                              modified_ns=metadata.st_mtime_ns),), COPY, copy_folder,
                    single_exe=True)
        return choose_deployment(pack, preference, validate=validate)
    elif metadata and stat.S_ISREG(metadata.st_mode) and source.suffix.casefold() == ".zip":
        try:
            entries = zip_entries(source)
        except (zipfile.BadZipFile, NotImplementedError) as error:
            raise ManagerError("无法读取 ZIP，请检查下载是否完整及压缩格式是否受支持。") from error
        archive = True
    else:
        raise ManagerError("请选择存在的 EXE 启动器、ZIP 文件或转译包文件夹。")

    files = {entry.name.casefold() for entry in entries if not entry.directory}
    dirs = {entry.name.split("/", 1)[0].casefold() for entry in entries if entry.directory or "/" in entry.name}
    executables = {name for name in files if Path(name).suffix == ".exe"}
    patches = any(Path(name).suffix in PATCH_SUFFIXES for name in files)
    game_exe = any(Path(name).name == GAME_EXE for name in executables)
    has_entry = named_entry(files)
    source_features = bool(files & SOURCE_MANIFESTS or dirs & SOURCE_DIRECTORIES)
    if source_features and not (has_entry or executables):
        raise ManagerError(SOURCE_ERROR)
    if not files:
        raise ManagerError("所选转译包没有可部署的文件。")
    source_build = source_features and bool(files & BUILD_ENTRIES)
    if named_entry(files - NEW_LAUNCHER_EXES) or ("d3d12" in dirs and dirs & {"launcher", "runtime", "scripts"}) or (
        executables and not (game_exe or patches)
    ):
        mode = COPY if archive or copy_folder else MOUNT
    elif patches or executables:
        mode = OVERLAY
        if any(Path(name).suffix.casefold() in PROTECTED_OVERLAY for name in files):
            raise ManagerError("覆盖包包含游戏资源或压缩包，请只选择转译补丁文件所在的目录。")
    else:
        raise ManagerError("未发现独立启动结构，也未发现可覆盖的 DLL 或 EXE。")
    pack = Pack(source, mode, archive, entries, mode, copy_folder, source_build)
    return choose_deployment(pack, preference, validate=validate)


def prepare(pack, target, report):
    if pack.mode == MOUNT:
        return
    action = "正在解压" if pack.archive else "正在复制"
    total = sum(entry.size for entry in pack.entries)
    done = 0
    previous = -1

    def progress(size):
        nonlocal done, previous
        done += size
        percent = min(100, done * 100 // max(1, total))
        if percent >= previous + 2:
            report(f"{action}转译包（{percent}%）")
            previous = percent

    def materialize(archive=None):
        for entry in pack.entries:
            destination = checked_path(target, entry.name)
            if entry.directory:
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            if archive:
                with archive.open(entry.member) as incoming, destination.open("xb") as outgoing:
                    stream_copy(incoming, outgoing, progress)
            elif pack.single_exe:
                copy_original(checked_path(pack.source), destination)
                progress(entry.size)
            else:
                transfer(checked_path(pack.source, entry.name), destination, progress)

    if pack.archive:
        try:
            with zipfile.ZipFile(checked_path(pack.source)) as archive:
                materialize(archive)
        except (zipfile.BadZipFile, RuntimeError, NotImplementedError) as error:
            raise ManagerError("ZIP 解压失败，请检查下载文件是否完整。") from error
    else:
        materialize()
    report(f"转译包准备完成，共 {sum(not entry.directory for entry in pack.entries)} 个文件。")
