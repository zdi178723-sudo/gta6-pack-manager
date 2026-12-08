"""归档校验与文件操作。"""

import ctypes
import hashlib
import os
import shutil
import stat
import tempfile
from pathlib import Path, PureWindowsPath


class ManagerError(Exception):
    pass


def file_digest(path):
    """校验默认数据流及 Windows NTFS 附加数据流。"""
    path = checked_path(path)
    streams = [""]
    if os.name == "nt":
        from ctypes import wintypes

        class StreamData(ctypes.Structure):
            _fields_ = [("size", ctypes.c_longlong), ("name", wintypes.WCHAR * 296)]

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.FindFirstStreamW.argtypes = (wintypes.LPCWSTR, ctypes.c_int, ctypes.POINTER(StreamData), wintypes.DWORD)
        kernel.FindFirstStreamW.restype = wintypes.HANDLE
        kernel.FindNextStreamW.argtypes = (wintypes.HANDLE, ctypes.POINTER(StreamData))
        kernel.FindNextStreamW.restype = wintypes.BOOL
        kernel.FindClose.argtypes = (wintypes.HANDLE,)
        data = StreamData()
        handle = kernel.FindFirstStreamW(windows_path(path), 0, ctypes.byref(data), 0)
        if handle == ctypes.c_void_p(-1).value:
            error = ctypes.get_last_error()
            if error not in {38, 87, 1}:
                raise ctypes.WinError(error)
        else:
            try:
                while True:
                    if data.name != "::$DATA":
                        streams.append(data.name)
                    if not kernel.FindNextStreamW(handle, ctypes.byref(data)):
                        if ctypes.get_last_error() != 38:
                            raise ctypes.WinError(ctypes.get_last_error())
                        break
            finally:
                kernel.FindClose(handle)
    digest = hashlib.sha256()
    for stream_name in sorted(streams):
        digest.update(stream_name.encode("utf-8") + b"\0")
        content = hashlib.sha256()
        with open(str(path) + stream_name, "rb") as stream:
            while block := stream.read(1024 * 1024):
                content.update(block)
        digest.update(content.digest())
    return digest.hexdigest()


def info(path):
    try:
        return path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def linked(path_stat):
    return stat.S_ISLNK(path_stat.st_mode) or bool(
        getattr(path_stat, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def relative_name(value):
    pieces = value.replace("\\", "/").split("/")
    for piece in pieces:
        if (
            not piece or piece in {".", ".."} or piece.endswith((" ", "."))
            or PureWindowsPath(piece).is_reserved()
            or any(char in '<>:"|?*' or ord(char) < 32 for char in piece)
        ):
            raise ManagerError(f"发现不安全的文件路径（{value}）。")
    return Path(*pieces)


def checked_path(root, relative=None):
    """逐级拒绝重解析点，避免 ZIP、部署清单或目录联接越界。"""
    root = Path(os.path.abspath(root))
    if root.drive.startswith(("\\\\.\\", "\\\\?\\")):
        raise ManagerError(f"路径使用了设备命名空间（{root}）。")
    target = root if relative is None else root / relative_name(relative)
    for piece in target.parts[1:]:
        relative_name(piece)
    for node in (*reversed(target.parents), target):
        node_stat = info(node)
        if node_stat is not None and linked(node_stat):
            raise ManagerError(f"路径包含符号链接或目录联接（{node}）。")
    return target


def inside(path, root):
    return Path(os.path.abspath(path)).is_relative_to(Path(os.path.abspath(root)))


def transfer(source, target, progress=None):
    with source.open("rb") as incoming, target.open("xb") as outgoing:
        stream_copy(incoming, outgoing, progress)
        outgoing.flush()
        os.fsync(outgoing.fileno())
    shutil.copystat(source, target)


def stream_copy(incoming, outgoing, progress):
    while block := incoming.read(4 * 1024 * 1024):
        outgoing.write(block)
        if progress:
            progress(len(block))


def windows_path(path):
    name = str(path)
    if name.startswith("\\\\?\\"):
        return name
    if name.startswith("\\\\"):
        return "\\\\?\\UNC\\" + name[2:]
    return "\\\\?\\" + name


def copy_original(source, target):
    """用 Windows 文件复制保留 NTFS 的附加数据流。"""
    if os.name != "nt":
        transfer(source, target)
        return
    copy = ctypes.WinDLL("kernel32", use_last_error=True).CopyFileW
    copy.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_int)
    copy.restype = ctypes.c_int
    if not copy(windows_path(source), windows_path(target), 1):
        raise ctypes.WinError(ctypes.get_last_error())


def replace_file(source, target, temporary):
    remove_file(temporary)
    try:
        copy_original(source, temporary)
        if os.name == "nt":
            move = ctypes.WinDLL("kernel32", use_last_error=True).MoveFileExW
            move.argtypes = (ctypes.c_wchar_p, ctypes.c_wchar_p, ctypes.c_ulong)
            move.restype = ctypes.c_int
            target_stat = info(target)
            # REPLACE_EXISTING | WRITE_THROUGH
            if target_stat is not None and not target_stat.st_mode & stat.S_IWRITE:
                previous = target_stat.st_mode
                target.chmod(previous | stat.S_IWRITE)
                if not move(windows_path(temporary), windows_path(target), 9):
                    error = ctypes.get_last_error()
                    target.chmod(previous)
                    raise ctypes.WinError(error)
            elif not move(windows_path(temporary), windows_path(target), 9):
                raise ctypes.WinError(ctypes.get_last_error())
        else:
            os.replace(temporary, target)
    finally:
        remove_file(temporary)


def remove_file(path):
    path = checked_path(path)
    path_stat = info(path)
    if path_stat is None:
        return
    if linked(path_stat) or not stat.S_ISREG(path_stat.st_mode):
        raise ManagerError(f"预期为普通文件，已跳过（{path}）。")
    try:
        path.unlink()
    except PermissionError:
        path.chmod(path_stat.st_mode | stat.S_IWRITE)
        try:
            path.unlink()
        except OSError:
            path.chmod(path_stat.st_mode)
            raise


def remove_tree(root, boundary):
    if root == boundary or not inside(root, boundary):
        raise ManagerError("拒绝清除管理范围以外的目录。")
    checked_path(root)
    if not root.exists():
        return

    def retry(function, name, error):
        path = Path(name)
        path_stat = info(path)
        if not isinstance(error, PermissionError) or path_stat is None or linked(path_stat):
            raise error
        path.chmod(path_stat.st_mode | stat.S_IWRITE)
        function(name)

    shutil.rmtree(root, onexc=retry)


def make_stage(root):
    return Path(tempfile.mkdtemp(prefix="stage-", dir=checked_path(root)))
