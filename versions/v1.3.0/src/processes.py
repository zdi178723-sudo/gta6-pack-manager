"""Windows 进程检查和带可见终端的启动。"""

import base64
import ctypes
import os
import shutil
import subprocess
import sys
import time
from contextlib import contextmanager
from ctypes import wintypes
from dataclasses import dataclass
from pathlib import Path

from fsops import ManagerError, checked_path, inside
from packs import ENTRY_ORDER, OVERLAY, PREPARATION
from runtime import GAME_EXE

PLAY_IMAGES = {"darner.exe", "victory.exe", "foxhound.exe"}
KNOWN_IMAGES = {GAME_EXE, "leonida.exe", "leonida_sm.exe", "leonida_launcher.exe", "leila.exe"} | PLAY_IMAGES
LAUNCH_SUFFIXES = {".bat", ".cmd", ".ps1", ".exe"}
ARGUMENT_MODES = {
    "auto": "自动", "none": "无参数", "play": "play <游戏EXE>",
    "game": "-Game <游戏目录>", "exe": "-Exe <游戏EXE>",
}
GIB = 1024 ** 3


@dataclass(frozen=True)
class MemoryStatus:
    physical: int
    commit: int

    @property
    def warning(self):
        return self.commit < 24 * GIB or self.physical < 8 * GIB


def memory_status():
    if os.name != "nt":
        return None

    class Status(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD), ("dwMemoryLoad", wintypes.DWORD)] + [
            (name, ctypes.c_uint64) for name in (
                "ullTotalPhys", "ullAvailPhys", "ullTotalPageFile", "ullAvailPageFile",
                "ullTotalVirtual", "ullAvailVirtual", "ullAvailExtendedVirtual",
            )
        ]

    query = ctypes.WinDLL("kernel32", use_last_error=True).GlobalMemoryStatusEx
    query.argtypes = (ctypes.POINTER(Status),)
    query.restype = wintypes.BOOL
    status = Status()
    status.dwLength = ctypes.sizeof(status)
    if not query(ctypes.byref(status)):
        raise ctypes.WinError(ctypes.get_last_error())
    return MemoryStatus(status.ullAvailPhys, status.ullAvailPageFile)


def process_images():
    return {name.casefold() for _, _, name in process_rows()}


def process_rows():
    if os.name != "nt":
        return []
    class ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD), ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD), ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD), ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD), ("szExeFile", wintypes.WCHAR * 260),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateToolhelp32Snapshot.argtypes = (wintypes.DWORD, wintypes.DWORD)
    kernel.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    for function in (kernel.Process32FirstW, kernel.Process32NextW):
        function.argtypes = (wintypes.HANDLE, ctypes.POINTER(ProcessEntry))
        function.restype = wintypes.BOOL

    snapshot = kernel.CreateToolhelp32Snapshot(2, 0)
    if snapshot == ctypes.c_void_p(-1).value:
        raise ManagerError("无法检查 Windows 进程，请关闭转译程序后重试。")
    try:
        entry = ProcessEntry()
        entry.dwSize = ctypes.sizeof(entry)
        if not kernel.Process32FirstW(snapshot, ctypes.byref(entry)):
            raise ManagerError("无法读取 Windows 进程列表。")
        rows = []
        while True:
            rows.append((entry.th32ProcessID, entry.th32ParentProcessID, entry.szExeFile))
            if not kernel.Process32NextW(snapshot, ctypes.byref(entry)):
                break
        if ctypes.get_last_error() != 18:
            raise ManagerError("Windows 进程列表读取不完整，请重试。")
        return rows
    finally:
        kernel.CloseHandle(snapshot)


@dataclass(frozen=True)
class ProcessInfo:
    name: str
    pid: int
    created_at: int | None
    memory: int | None

    def label(self):
        memory = "内存占用未知" if self.memory is None else f"{self.memory / 1024 ** 2:.1f} MiB"
        return f"{self.name}  ·  PID {self.pid}  ·  {memory}"


class WindowsProcesses:
    QUERY = 0x1000
    SYNCHRONIZE = 0x100000
    TERMINATE = 1

    def __init__(self):
        self.kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        self.user = ctypes.WinDLL("user32", use_last_error=True)
        self.psapi = ctypes.WinDLL("psapi", use_last_error=True)
        handle, dword, boolean = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL
        timestamp = ctypes.POINTER(wintypes.FILETIME)
        self.kernel.OpenProcess.argtypes = (dword, boolean, dword)
        self.kernel.OpenProcess.restype = handle
        self.kernel.CloseHandle.argtypes = (handle,)
        self.kernel.GetProcessTimes.argtypes = (handle, timestamp, timestamp, timestamp, timestamp)
        self.kernel.GetProcessTimes.restype = boolean
        self.kernel.QueryFullProcessImageNameW.argtypes = (
            handle, dword, wintypes.LPWSTR, ctypes.POINTER(dword),
        )
        self.kernel.QueryFullProcessImageNameW.restype = boolean
        self.kernel.WaitForSingleObject.argtypes = (handle, dword)
        self.kernel.WaitForSingleObject.restype = dword
        self.kernel.TerminateProcess.argtypes = (handle, wintypes.UINT)
        self.kernel.TerminateProcess.restype = boolean
        self.window_callback = ctypes.WINFUNCTYPE(boolean, wintypes.HWND, wintypes.LPARAM)
        self.user.EnumWindows.argtypes = (self.window_callback, wintypes.LPARAM)
        self.user.IsWindowVisible.argtypes = (wintypes.HWND,)
        self.user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(dword))
        self.user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    @contextmanager
    def handle(self, pid, rights=0):
        handle = None if pid in {0, 4, os.getpid()} else self.kernel.OpenProcess(
            self.QUERY | rights, False, pid
        )
        try:
            yield handle
        finally:
            if handle:
                self.kernel.CloseHandle(handle)

    def created(self, handle):
        if handle:
            times = [wintypes.FILETIME() for _ in range(4)]
            if self.kernel.GetProcessTimes(handle, *(ctypes.byref(value) for value in times)):
                return (times[0].dwHighDateTime << 32) | times[0].dwLowDateTime
        return None

    def working_set(self, handle):
        class Counters(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                (name, ctypes.c_size_t) for name in (
                    "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                    "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage", "QuotaNonPagedPoolUsage",
                    "PagefileUsage", "PeakPagefileUsage",
                )
            ]

        query = self.psapi.GetProcessMemoryInfo
        query.argtypes = (wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD)
        query.restype = wintypes.BOOL
        counters = Counters()
        counters.cb = ctypes.sizeof(counters)
        if handle and query(handle, ctypes.byref(counters), counters.cb):
            return counters.WorkingSetSize
        return None

    def image_path(self, handle):
        buffer = ctypes.create_unicode_buffer(32768)
        size = wintypes.DWORD(len(buffer))
        if handle and self.kernel.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(size)):
            return Path(buffer.value)
        return None

    def find(self, names, pids, last_entry=None):
        rows = []
        tracked_image = last_entry.name.casefold() if last_entry and last_entry.suffix.casefold() == ".exe" else None
        for pid, _, name in process_rows():
            image = name.casefold()
            if pid == os.getpid() or (image not in names and image != tracked_image and pid not in pids):
                continue
            with self.handle(pid, self.SYNCHRONIZE) as handle:
                if handle and self.exited(handle):
                    continue
                path = self.image_path(handle)
                if path and path.name.casefold() != image:
                    continue
                if image not in names and pid not in pids and path != last_entry:
                    continue
                created = self.created(handle) if path else None
                rows.append(ProcessInfo(name, pid, created, self.working_set(handle)))
        return sorted(rows, key=lambda process: (process.name.casefold(), process.pid))

    def exited(self, handle, milliseconds=0):
        return self.kernel.WaitForSingleObject(handle, milliseconds) == 0

    def close_windows(self, process):
        with self.handle(process.pid, self.SYNCHRONIZE) as handle:
            if process.created_at is None or self.created(handle) != process.created_at or self.exited(handle):
                return False
            visible = False

            @self.window_callback
            def send_close(window, _):
                nonlocal visible
                pid = wintypes.DWORD()
                self.user.GetWindowThreadProcessId(window, ctypes.byref(pid))
                if pid.value == process.pid and self.user.IsWindowVisible(window) and not self.exited(handle):
                    visible = True
                    self.user.PostMessageW(window, 0x0010, 0, 0)  # WM_CLOSE
                return True

            self.user.EnumWindows(send_close, 0)
            return visible

    def wait(self, process, milliseconds):
        with self.handle(process.pid, self.SYNCHRONIZE) as handle:
            return (process.created_at is not None and self.created(handle) == process.created_at
                    and self.exited(handle, milliseconds))

    def force_tree(self, process, report):
        if process.created_at is None:
            report(f"无法核验进程身份，未清理 {process.label()}。")
            return
        with self.handle(process.pid, self.SYNCHRONIZE) as identity:
            if identity is None:
                if any(pid == process.pid for pid, _, _ in process_rows()):
                    report(f"没有权限清理 {process.label()}。")
                return
            if self.created(identity) != process.created_at or self.exited(identity):
                return
            self._terminate_branch(process.pid, process.name, identity, process.created_at, report)

    def _terminate_branch(self, pid, name, identity, created_at, report):
        if not self.exited(identity):
            with self.handle(pid, self.TERMINATE) as handle:
                if self.created(handle) != created_at or not self.kernel.TerminateProcess(handle, 1):
                    if not self.exited(identity):
                        report(f"无法结束 {name}（PID {pid}），请手动关闭。")
                    return
            report(f"已请求强制结束 {name}（PID {pid}）。")
        # 保持父进程句柄有效，按父子 PID 和创建时间核验后再处理子进程。
        for child, parent, image in process_rows():
            if parent != pid or child == pid:
                continue
            with self.handle(child, self.SYNCHRONIZE) as handle:
                child_created = self.created(handle)
                if child_created is None:
                    report(f"无法核验子进程 {image}（PID {child}）。")
                elif child_created >= created_at:
                    self._terminate_branch(child, image, handle, child_created, report)


def clean_processes(backend, processes, report):
    closing = []
    for process in processes:
        if backend.close_windows(process):
            report(f"已请求正常关闭 {process.name}（PID {process.pid}）。")
            closing.append(process)
    deadline = time.monotonic() + 3
    exited = {process.pid for process in closing
              if backend.wait(process, max(0, int((deadline - time.monotonic()) * 1000)))}
    for process in processes:
        if process.pid not in exited:
            backend.force_tree(process, report)


def entries_for(root, mode, extras=()):
    if not root or not checked_path(root).is_dir():
        return []
    names = (GAME_EXE, *extras) if mode == OVERLAY else (*ENTRY_ORDER, *extras)
    entries = []
    for name in names:
        try:
            candidate = checked_path(root, name)
        except ManagerError:
            continue
        if candidate.suffix.casefold() in LAUNCH_SUFFIXES and candidate.is_file() and candidate not in entries:
            entries.append(candidate)
    return entries


def preparation_for(root):
    candidates = entries_for(root, OVERLAY, PREPARATION.values())
    return {label: root / name for label, name in PREPARATION.items() if root / name in candidates}


def argument_mode_for(entry, game, preference="auto"):
    if not isinstance(preference, str) or preference not in ARGUMENT_MODES:
        raise ManagerError("无法识别所选启动传参模式。")
    if preference != "auto":
        return preference
    name = entry.name.casefold()
    if name in PLAY_IMAGES and (game is None or not inside(entry, game)):
        return "play"
    if entry.parent.name.casefold() == "scripts":
        scripts = {"play-d3d12.ps1": "game", "play-nvidia.ps1": "exe"}
        return scripts.get(name, "none")
    return "none"


# 将路径通过环境变量交给子进程，路径里的 %, &, 引号等字符不进入 PowerShell 程序文本。
LAUNCHER = r"""
$ErrorActionPreference = 'Stop'
try {
    $path = $env:GTA6_MANAGER_ENTRY
    $mode = $env:GTA6_MANAGER_ARGUMENT_MODE
    $global:LASTEXITCODE = 0
    switch ([IO.Path]::GetExtension($path).ToLowerInvariant()) {
        '.ps1' {
            switch ($mode) {
                'game' { & $path -Game $env:GTA6_MANAGER_GAME }
                'exe'  { & $path -Exe $env:GTA6_MANAGER_GAME_EXE }
                'play' { & $path play $env:GTA6_MANAGER_GAME_EXE }
                default { & $path }
            }
            $code = $LASTEXITCODE
        }
        { $_ -in '.cmd', '.bat' } {
            $arguments = switch ($mode) {
                'game' { '/d /v:off /s /c ""%GTA6_MANAGER_ENTRY%" -Game "%GTA6_MANAGER_GAME%""' }
                'exe'  { '/d /v:off /s /c ""%GTA6_MANAGER_ENTRY%" -Exe "%GTA6_MANAGER_GAME_EXE%""' }
                'play' { '/d /v:off /s /c ""%GTA6_MANAGER_ENTRY%" play "%GTA6_MANAGER_GAME_EXE%""' }
                default { '/d /v:off /s /c ""%GTA6_MANAGER_ENTRY%""' }
            }
            $p = Start-Process -FilePath $env:ComSpec -ArgumentList $arguments -NoNewWindow -PassThru -Wait
            $code = $p.ExitCode
        }
        default {
            $parameters = @{ FilePath = $path; NoNewWindow = $true; PassThru = $true; Wait = $true }
            if ($mode -ne 'none') { $parameters.ArgumentList = $env:GTA6_MANAGER_NATIVE_ARGS }
            $p = Start-Process @parameters
            $code = $p.ExitCode
        }
    }
    if ($code -ne 0) {
        Write-Host ('启动入口退出，返回码 ' + $code) -ForegroundColor Red
        [void](Read-Host '按回车关闭窗口')
    }
    exit $code
} catch {
    Write-Host ('启动失败。请检查前置环境、文件和 PowerShell 脚本执行策略。' ) -ForegroundColor Red
    Write-Host $_.Exception.Message
    [void](Read-Host '按回车关闭窗口')
    exit 1
}
"""


def start_entry(entry, root, game, runtime, report, preference="auto"):
    if runtime.sandbox:
        if not inside(entry, runtime.root) or not inside(root, runtime.root):
            raise ManagerError("沙箱只允许启动沙箱目录中的入口。")
        if game is not None and not inside(game, runtime.root / "game"):
            raise ManagerError("沙箱只能使用沙箱 game 目录下的测试游戏。")
    entry = checked_path(entry)
    root = checked_path(root)
    if not entry.is_file() or entry.suffix.casefold() not in LAUNCH_SUFFIXES:
        raise ManagerError("启动入口不存在，或格式不是 BAT、CMD、PS1、EXE。")
    system = Path(os.environ.get("SystemRoot", r"C:\Windows"))
    builtin = system / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    powershell = str(builtin) if checked_path(builtin).is_file() else shutil.which("powershell.exe")
    if not powershell:
        raise ManagerError("找不到 Windows PowerShell，请检查系统是否已安装并启用此组件。")
    environment = os.environ.copy()
    environment["GTA6_MANAGER_ENTRY"] = str(entry)
    for key in ("GTA6_MANAGER_GAME", "GTA6_MANAGER_GAME_EXE", "GTA6_MANAGER_NATIVE_ARGS"):
        environment.pop(key, None)
    argument_mode = argument_mode_for(entry, game, preference)
    environment["GTA6_MANAGER_ARGUMENT_MODE"] = argument_mode
    native_args = ""
    if argument_mode != "none":
        if game is None or not checked_path(game, GAME_EXE).is_file():
            raise ManagerError("此启动方式需要游戏路径。请先设置含游戏主程序的游戏本体目录。")
        game = checked_path(game)
        game_exe = checked_path(game, GAME_EXE)
        environment["GTA6_MANAGER_GAME"] = str(game)
        environment["GTA6_MANAGER_GAME_EXE"] = str(game_exe)
        flag = {"game": "-Game", "exe": "-Exe", "play": "play"}[argument_mode]
        path = str(game if argument_mode == "game" else game_exe)
        # Start-Process 接收整条原生命令行。引号内尾随反斜杠必须加倍。
        trailing = len(path) - len(path.rstrip("\\"))
        native_args = f'{flag} "{path}' + "\\" * trailing + '"'
        environment["GTA6_MANAGER_NATIVE_ARGS"] = native_args
    workdir = root if entry.is_relative_to(root) else entry.parent
    if entry.suffix.casefold() in {".bat", ".cmd"}:
        workdir = entry.parent

    if runtime.sandbox:
        local, roaming = runtime.external_roots()
        profile = runtime.root / "Profile"
        temp = runtime.root / "Temp"
        for path in (local, roaming, profile, temp):
            checked_path(path).mkdir(exist_ok=True)
        for key, path in {
            "LOCALAPPDATA": local, "APPDATA": roaming, "USERPROFILE": profile,
            "HOME": profile, "TEMP": temp, "TMP": temp,
        }.items():
            environment[key] = str(path)
    report(f'启动入口 “{entry}”' + (f" {native_args}" if native_args else ""))
    report(f"工作目录为 {workdir}。请在新终端查看转译进度。")
    encoded = base64.b64encode(LAUNCHER.encode("utf-16-le")).decode("ascii")
    command = [str(checked_path(powershell)), "-NoLogo", "-NoProfile", "-ExecutionPolicy", "RemoteSigned",
               "-EncodedCommand", encoded]
    bundled = getattr(sys, "_MEIPASS", None)
    if bundled:
        for key in ("TCL_LIBRARY", "TK_LIBRARY"):
            if environment.get(key) and inside(environment[key], bundled):
                environment.pop(key)
        ctypes.windll.kernel32.SetDllDirectoryW(None)
    try:
        return subprocess.Popen(command, cwd=workdir, env=environment, creationflags=subprocess.CREATE_NEW_CONSOLE)
    finally:
        if bundled:
            ctypes.windll.kernel32.SetDllDirectoryW(str(bundled))
