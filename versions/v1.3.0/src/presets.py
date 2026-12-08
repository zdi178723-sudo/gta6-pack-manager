"""Darner F1 设置快照、键值预览与原子切换。"""

import os
import re
import stat
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from fsops import ManagerError, checked_path, info, relative_name, remove_file, replace_file
from processes import process_images

MAX_BACKUPS = 10
MAX_SETTINGS_BYTES = 1024 * 1024
KEY_VALUE = re.compile(r"([A-Za-z_][A-Za-z0-9_]*)\s*=(.*)")
BACKUP_NAME = re.compile(r"\d{20}-[0-9a-f]{32}\.txt")


class DarnerRunningError(ManagerError):
    pass


def preset_name(name):
    if not isinstance(name, str) or not name.strip() or len(name) > 64 or name != name.strip():
        raise ManagerError("预设名须为 1–64 个字符，首尾不能有空白。")
    relative_name(name)
    if "/" in name or "\\" in name or any(ord(char) < 32 for char in name):
        raise ManagerError("预设名不能包含路径或控制字符。")
    return name


def settings_values(content):
    try:
        text = content.decode("utf-8-sig")
    except UnicodeError as error:
        raise ManagerError("配置或预设损坏，需要 UTF-8 文本。") from error
    if any(ord(char) < 32 and char not in "\r\n\t" for char in text):
        raise ManagerError("配置或预设含非法控制字符。")
    values = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith(("#", ";", "//")):
            continue
        match = KEY_VALUE.fullmatch(line)
        if not match or match[1] in values:
            raise ManagerError(f"配置或预设第 {number} 行格式错误或键名重复。")
        values[match[1]] = match[2].strip()
    if not values:
        raise ManagerError("配置或预设没有可用的 KEY=VALUE 设置。")
    return values


def read_settings(path):
    path = checked_path(path)
    status = info(path)
    if status is None:
        raise ManagerError("未找到设置文件。请先运行 Darner，在游戏 F1 菜单保存设置并退出游戏，再刷新。")
    if not stat.S_ISREG(status.st_mode) or status.st_size > MAX_SETTINGS_BYTES:
        raise ManagerError("配置或预设须为不超过 1 MiB 的普通文件。")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        current = checked_path(path).stat()
        if (opened.st_nlink != 1 or current.st_nlink != 1
                or not os.path.samestat(status, opened) or not os.path.samestat(current, opened)):
            raise ManagerError("配置或预设路径身份已变化或存在硬链接。")
        content = stream.read(MAX_SETTINGS_BYTES + 1)
    if len(content) > MAX_SETTINGS_BYTES:
        raise ManagerError("配置或预设超过 1 MiB。")
    settings_values(content)
    return content


def atomic_write(path, content):
    """同目录暂存并刷盘，复用 fsops 的原子替换及只读文件处理。"""
    path = checked_path(path)
    checked_path(path.parent).mkdir(parents=True, exist_ok=True)
    descriptor, name = tempfile.mkstemp(prefix=".preset-", suffix=".tmp", dir=path.parent)
    source = Path(name)
    temporary = path.parent / f".replace-{uuid.uuid4().hex}.tmp"
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        replace_file(checked_path(source), checked_path(path), checked_path(temporary))
    finally:
        remove_file(source)


@dataclass(frozen=True)
class PresetPlan:
    name: str
    current: bytes
    content: bytes
    changes: tuple[tuple[str, str | None, str | None], ...]
    restore: bool = False


class PresetStore:
    def __init__(self, runtime, process_probe=None):
        self.runtime = runtime
        self.process_probe = process_probe if process_probe is not None else process_images

    @property
    def directory(self):
        return checked_path(self.runtime.data, "darner_presets")

    @property
    def backups(self):
        return checked_path(self.directory, "auto_backups")

    @property
    def settings(self):
        local, _ = self.runtime.external_roots()
        if self.runtime.sandbox and checked_path(local) != checked_path(self.runtime.root, "LocalAppData"):
            raise ManagerError("沙箱设置路径越界。")
        return checked_path(local, "darner/darner-settings.txt")

    def path(self, name):
        return checked_path(self.directory, preset_name(name) + ".txt")

    def names(self):
        if not self.directory.exists():
            return []
        names = []
        for path in self.directory.glob("*.txt"):
            checked_path(path)
            names.append(preset_name(path.stem))
        return sorted(names, key=str.casefold)

    def _unused(self, name):
        self.path(name)
        if name.casefold() in {item.casefold() for item in self.names()}:
            raise ManagerError("同名预设已存在，请使用其他名称。")

    def save(self, name):
        self._unused(name)
        content = read_settings(self.settings)
        atomic_write(self.path(name), content)

    def rename(self, name, new_name):
        source = self.path(name)
        if name == new_name:
            read_settings(source)
            return
        if name.casefold() != new_name.casefold():
            self._unused(new_name)
        else:
            self.path(new_name)
        read_settings(source)
        os.rename(checked_path(source), self.path(new_name))

    def delete(self, name):
        remove_file(self.path(name))

    def backup_files(self):
        if not self.backups.exists():
            return []
        return sorted(
            (checked_path(path) for path in self.backups.iterdir() if BACKUP_NAME.fullmatch(path.name)),
            key=lambda path: path.name, reverse=True,
        )

    def preview(self, name=None, *, restore=False):
        if restore:
            backups = self.backup_files()
            if not backups:
                raise ManagerError("尚无自动备份可恢复。")
            source = backups[0]
            name = source.name
        else:
            source = self.path(name)
        current = read_settings(self.settings)
        content = read_settings(source)
        before, after = settings_values(current), settings_values(content)
        changes = tuple(
            (key, before.get(key), after.get(key)) for key in sorted(before.keys() | after.keys())
            if before.get(key) != after.get(key)
        )
        return PresetPlan(name, current, content, changes, restore)

    def _ensure_stopped(self):
        if "darner.exe" in {name.casefold() for name in self.process_probe()}:
            raise DarnerRunningError("Darner 正在运行。请关闭游戏及 darner.exe 后再切换，避免退出时覆写设置。")

    def apply(self, plan):
        self._ensure_stopped()
        if plan.restore:
            if not BACKUP_NAME.fullmatch(plan.name):
                raise ManagerError("自动备份编号非法。")
            source = checked_path(self.backups, plan.name)
        else:
            source = self.path(plan.name)
        if read_settings(source) != plan.content or read_settings(self.settings) != plan.current:
            raise ManagerError("配置或预设在预览后发生变化，请重新预览。")
        settings_values(plan.content)
        previous = self.backup_files()
        sequence = max(time.time_ns(), int(previous[0].name.split("-")[0]) + 1 if previous else 0)
        backup = checked_path(self.backups, f"{sequence:020d}-{uuid.uuid4().hex}.txt")
        atomic_write(backup, plan.current)
        # 备份写入期间游戏可能启动，替换前再次核验进程和当前配置。
        self._ensure_stopped()
        if read_settings(self.settings) != plan.current:
            raise ManagerError("当前配置已变化，请重新预览。")
        atomic_write(self.settings, plan.content)
        for expired in self.backup_files()[MAX_BACKUPS:]:
            remove_file(expired)
        return backup

    def restore_previous(self):
        return self.apply(self.preview(restore=True))
