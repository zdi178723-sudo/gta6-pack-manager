"""部署、恢复和状态记录。此模块无需打开 GUI。"""

import os
import re
import stat
import time
import uuid
from pathlib import Path

from cache import clean_external
from fsops import (
    ManagerError, checked_path, copy_original, info, inside, make_stage, relative_name,
    remove_file, remove_tree, replace_file, file_digest,
)
from packs import (
    COPY, MODES, MOUNT, OVERLAY, PROTECTED_OVERLAY, choose_deployment, inspect_pack, prepare, reject_game_directory,
)
from processes import (
    ARGUMENT_MODES, KNOWN_IMAGES, WindowsProcesses, clean_processes, entries_for, memory_status,
    process_images, start_entry,
)
from runtime import CONFIG_DEFAULT, GAME_EXE, STATE_DEFAULT, find_game, host_appdata, load_json, save_json
from save_manager import SaveCoordinator


class PackManager(SaveCoordinator):
    def __init__(self, runtime, report=print, running=None, *, process_backend=None, memory_probe=None):
        self.runtime = runtime
        self.report = report
        self.running = running if running is not None else (
            process_images if not runtime.sandbox else set
        )
        self.process_backend = process_backend
        if process_backend is None and running is None and not runtime.sandbox and os.name == "nt":
            self.process_backend = WindowsProcesses()
        self.memory_probe = memory_probe if memory_probe is not None else memory_status
        self.config_path = runtime.data / "config.json"
        self.state_path = runtime.data / "state.json"
        self.config = load_json(self.config_path, CONFIG_DEFAULT)
        self.state = load_json(self.state_path, STATE_DEFAULT)
        if self.active is not None and not isinstance(self.active, dict):
            raise ManagerError("当前部署记录格式有误，请保留数据并检查 state.json。")
        if self.active:
            for key, kind in (("added_files", list), ("created_dirs", list),
                              ("backup_files", dict), ("launch_entries", list)):
                value = self.active.get(key, kind())
                if not isinstance(value, kind) or not all(isinstance(name, str) for name in value):
                    raise ManagerError(f"当前部署记录字段 {key} 格式有误，请检查 state.json。")
            if (not isinstance(self.active.get("mode"), str) or self.active["mode"] not in MODES
                    or not isinstance(self.active.get("phase", "ready"), str)
                    or self.active.get("phase", "ready") not in {"ready", "deploying", "clearing"}):
                raise ManagerError("当前部署记录模式或阶段不受支持。")
        saved_entry = self.config.get("last_launch_entry")
        self.last_entry = Path(saved_entry) if isinstance(saved_entry, str) and Path(saved_entry).is_absolute() else None
        self.child = None
        self.save_session = None

    @property
    def active(self):
        return self.state["active"]

    @property
    def game(self):
        value = self.config.get("game_dir")
        if isinstance(value, str) and value and Path(value).is_absolute():
            try:
                return self.game_path(value, require_exe=False)
            except ManagerError:
                return None
        return None

    @property
    def root(self):
        if not self.active:
            return self.game
        mode = self.active.get("mode")
        if mode == COPY:
            return self.runtime.active
        if mode == OVERLAY:
            return self.game_path(self.active.get("game_dir"), require_exe=False)
        if mode == MOUNT and isinstance(self.active.get("source"), str):
            if self.runtime.sandbox:
                raise ManagerError("沙箱只允许从隔离的激活目录运行独立包。")
            return checked_path(self.active["source"])
        return None

    def options(self):
        if self.active and self.active.get("phase", "ready") != "ready":
            return []
        active = self.active or {}
        launch_entries = active.get("launch_entries")
        launch_entries = launch_entries if isinstance(launch_entries, list) else []
        names = (*launch_entries, *active.get("added_files", []), *active.get("backup_files", {}))
        extras = (name for name in names if isinstance(name, str) and Path(name).suffix.casefold() == ".exe")
        return entries_for(self.root, active.get("mode", OVERLAY), extras)

    def initialize(self):
        self.save_store().recover(self.config)
        if not self.config_path.exists() or not self.config.get("game_dir"):
            detected = None if self.runtime.sandbox else find_game(self.runtime.project)
            if detected and not self.config.get("game_dir"):
                self.set_game(detected)
                self.report(f"已找到游戏本体目录（{detected}）。")
            elif not self.config_path.exists():
                save_json(self.config_path, self.config)
        if not self.state_path.exists():
            save_json(self.state_path, self.state)
        remove_tree(self.runtime.staging, self.runtime.root)
        if self.active and self.active.get("phase", "ready") != "ready":
            self.report("上次操作尚未完成。请使用“一键清除当前转译包”继续恢复。")

    def game_path(self, folder, require_exe=True):
        if not isinstance(folder, (str, Path)) or not Path(folder).is_absolute():
            raise ManagerError("请设置游戏本体目录。")
        if self.runtime.sandbox and (
            not inside(folder, self.runtime.root / "game")
        ):
            raise ManagerError("沙箱只允许选择本版本 _sandbox_runtime\\game 内的测试游戏目录。")
        game = checked_path(folder)
        if not self.runtime.sandbox and (
            inside(game, self.runtime.root) or inside(self.runtime.root, game)
            or inside(game, self.runtime.project / "versions")
        ):
            raise ManagerError("请选择项目目录以外的游戏本体目录。")
        if not game.is_dir() and (require_exe or info(game) is not None):
            raise ManagerError(f"游戏目录不可用（{game}）。")
        if require_exe and not checked_path(game, GAME_EXE).is_file():
            raise ManagerError(f"所选目录没有找到游戏主程序 {GAME_EXE}。")
        return game

    def set_game(self, folder):
        if self.active and self.active.get("mode") == OVERLAY:
            raise ManagerError("请先清除覆盖型转译包并还原原文件，再更改游戏目录。")
        game = self.game_path(folder)
        updated = self.config | {"game_dir": str(game)}
        save_json(self.config_path, updated)
        self.config = updated

    def remember(self, pack, argument_mode):
        history = self.config.get("history")
        history = history if isinstance(history, list) else []
        items = [item for item in history if not (
            isinstance(item, dict) and str(item.get("source", "")).casefold() == str(pack.source).casefold()
        )]
        existing = next((item for item in history if isinstance(item, dict)
                         and str(item.get("source", "")).casefold() == str(pack.source).casefold()), {})
        current = existing | {
            "source": str(pack.source), "name": pack.name, "mode": pack.mode,
            "copy_folder": pack.mode == COPY and not pack.archive and not pack.single_exe,
            "deployment_preference": pack.deployment_preference, "argument_mode": argument_mode,
        }
        updated = self.config | {"history": [current, *items][:20]}
        save_json(self.config_path, updated)
        self.config = updated

    def write_active(self, active):
        updated = self.state | {"active": active}
        save_json(self.state_path, updated)
        self.state = updated

    def monitored_images(self, extra_images=()):
        names = KNOWN_IMAGES | set(extra_images)
        if self.active and self.active.get("mode") == OVERLAY:
            for group in (self.active.get("added_files", []), self.active.get("backup_files", {})):
                names.update(Path(name).name.casefold() for name in group if Path(name).suffix.casefold() == ".exe")
        return names

    def residual_processes(self):
        if self.process_backend is None:
            return []
        child = self.child
        pids = {child.pid} if child is not None and child.poll() is None else set()
        return self.process_backend.find(self.monitored_images(), pids, self.last_entry)

    def clean_residual(self, confirmed):
        if self.process_backend is not None:
            identities = {(process.pid, process.created_at) for process in confirmed}
            targets = [process for process in self.residual_processes()
                       if (process.pid, process.created_at) in identities]
            clean_processes(self.process_backend, targets, self.report)
        return self.residual_processes()

    def ensure_stopped(self, extra_images=()):
        if self.child is not None and self.child.poll() is None:
            raise ManagerError("启动入口仍在运行。请关闭转译程序及其终端，或使用“清理残留进程”。")
        names = self.monitored_images(extra_images)
        if self.process_backend is not None:
            found = self.process_backend.find(names, set(), self.last_entry)
            if found:
                details = "\n".join(process.label() for process in found)
                raise ManagerError(f"检测到程序仍在运行。请先关闭或使用“清理残留进程”。\n{details}")
            return
        if self.last_entry and self.last_entry.suffix.casefold() == ".exe":
            names.add(self.last_entry.name.casefold())
        found = sorted(self.running() & names)
        if found:
            raise ManagerError(f"检测到程序仍在运行（{'、'.join(found)}）。请先关闭或使用“清理残留进程”。")

    def source_path(self, source):
        source = Path(os.path.abspath(source))
        for managed in (self.runtime.active, self.runtime.backups, self.runtime.data, self.runtime.staging,
                        self.runtime.root / "saves", self.runtime.root / "save_backups"):
            if inside(source, managed) or inside(managed, source):
                raise ManagerError("请选择管理器工作目录以外的转译包源。")
        game = self.game
        if game and (inside(source, game) or inside(game, source)):
            raise ManagerError("游戏本体和转译包源需要分别放在两个目录。")
        if self.runtime.sandbox:
            for blocked in (Path.home() / "AppData", *host_appdata(), self.runtime.project / "shared_runtime",
                            self.runtime.root / "game"):
                if inside(source, blocked) or inside(blocked, source):
                    raise ManagerError("沙箱不能从宿主机 AppData、共享运行目录或游戏目录读取转译包。")
            if not inside(source, self.runtime.root):
                # 仅查询游戏主程序标记，避免遍历可能是宿主机游戏的目录。
                for directory in source.parents:
                    reject_game_directory(directory)
        return checked_path(source)

    def preview(self, source, copy_folder, preference="auto", *, defer_overlay=False):
        source = self.source_path(source)
        external = self.runtime.sandbox and not inside(source, self.runtime.root)
        pack = inspect_pack(source, copy_folder or self.runtime.sandbox, preference,
                            validate=not defer_overlay, block_game_tree=external)
        return (pack, 0) if defer_overlay else self.review(pack, preference)

    def review(self, pack, preference):
        pack = choose_deployment(pack, preference)
        count = 0
        if pack.mode == OVERLAY:
            game = self.game_path(self.game)
            covered, _, _ = self.overlay_layout(pack, game, project_clear=True)
            count = len(covered)
        return pack, count

    def overlay_layout(self, pack, game, project_clear=False):
        ignored = set()
        old_dirs = set()
        if project_clear and self.active and self.active.get("mode") == OVERLAY:
            if self.active.get("game_dir") == str(game):
                ignored = {name.casefold() for name in self.active.get("added_files", [])}
                old_dirs = {name.casefold() for name in self.active.get("created_dirs", [])}
        dirs = set()
        files = []
        originals = []
        for entry in pack.entries:
            relative = relative_name(entry.name)
            dirs.update(parent.as_posix() for parent in relative.parents if parent != Path("."))
            if entry.directory:
                dirs.add(entry.name)
            else:
                files.append(entry.name)
        created_dirs = []
        for name in sorted(dirs, key=lambda value: (value.count("/"), value.casefold())):
            destination = checked_path(game, name)
            metadata = info(destination) if name.casefold() not in ignored else None
            if metadata is None:
                created_dirs.append(name)
            elif not stat.S_ISDIR(metadata.st_mode):
                raise ManagerError(f"游戏目录内已有同名文件，无法创建文件夹（{name}）。")
        for name in files:
            destination = checked_path(game, name)
            metadata = info(destination) if name.casefold() not in ignored else None
            if metadata is None:
                continue
            if stat.S_ISDIR(metadata.st_mode) and name.casefold() in old_dirs:
                continue
            if not stat.S_ISREG(metadata.st_mode):
                raise ManagerError(f"游戏目录内已有同名文件夹或特殊文件（{name}）。")
            originals.append(name)
        original_names = set(originals)
        return originals, [name for name in files if name not in original_names], created_dirs

    def switch(self, pack, argument_mode="auto"):
        if not isinstance(argument_mode, str) or argument_mode not in ARGUMENT_MODES:
            raise ManagerError("无法识别所选启动传参模式。")
        self.ensure_stopped()
        new_pack, _ = self.preview(pack.source, pack.copy_folder, pack.deployment_preference)

        def fingerprint(entries):
            return sorted((entry.name, entry.directory, entry.size, entry.modified_ns,
                           entry.member.CRC if entry.member else None) for entry in entries)

        if (new_pack.mode != pack.mode or new_pack.automatic_mode != pack.automatic_mode
                or new_pack.source_build != pack.source_build
                or fingerprint(new_pack.entries) != fingerprint(pack.entries)):
            raise ManagerError("转译包内容在确认后发生变化，请重新选择并核对识别结果。")
        stage = None
        try:
            if pack.mode != MOUNT:
                checked_path(self.runtime.staging).mkdir(exist_ok=True)
                stage = make_stage(self.runtime.staging)
                prepare(new_pack, stage, self.report)
            self.ensure_stopped()
            if self.active:
                self.report("正在解除旧包并还原游戏原文件。")
                self.restore()
            active = {
                "name": pack.name, "source": str(pack.source), "mode": pack.mode,
                "deployed_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
                "phase": "deploying", "added_files": [], "created_dirs": [], "backup_files": {},
                "deployment_preference": pack.deployment_preference, "argument_mode": argument_mode,
                "launch_entries": list(pack.launch_entries),
            }
            if pack.mode == OVERLAY:
                self.deploy_overlay(pack, stage, active)
            elif pack.mode == COPY:
                active["added_files"] = [entry.name for entry in pack.entries if not entry.directory]
                self.write_active(active)
                remove_tree(self.runtime.active, self.runtime.root)
                checked_path(stage).rename(checked_path(self.runtime.active))
            self.write_active(active | {"phase": "ready"})
            try:
                self.remember(pack, argument_mode)
            except OSError as error:
                self.report(f"转译包已生效，最近记录保存失败（系统错误 {getattr(error, 'winerror', None) or error.errno}）。")
            self.report(f"已切换到 {pack.name}（{MODES[pack.mode]}）。")
        except Exception:
            if self.active and self.active.get("phase") == "deploying":
                try:
                    self.report("部署未完成，正在撤销本次写入。")
                    self.restore()
                except (OSError, ManagerError):
                    self.report("自动恢复尚未完成。备份和清单已保留，请关闭相关程序后一键清除。")
            raise
        finally:
            if stage:
                try:
                    remove_tree(stage, self.runtime.staging)
                    if not any(checked_path(self.runtime.staging).iterdir()):
                        self.runtime.staging.rmdir()
                except OSError:
                    self.report("临时目录仍有文件占用，将在下次启动尝试整理。")

    def deploy_overlay(self, pack, stage, active):
        game = self.game_path(self.game)
        covered, added, directories = self.overlay_layout(pack, game)
        tag = uuid.uuid4().hex
        safe_name = re.sub(r"[^\w.-]", "_", pack.name)[:40].strip(". ") or "转译包"
        backup_dir = f"{time.strftime('%Y%m%d_%H%M%S')}_{safe_name}_{tag[:8]}"
        backup_files = {name: f"{backup_dir}/{name}" for name in covered}
        files = sorted([*covered, *added], key=str.casefold)
        total = len(backup_files)
        original_digests = {}
        for index, (name, saved) in enumerate(backup_files.items(), 1):
            if index == 1 or index == total or index % 25 == 0:
                self.report(f"正在备份游戏原文件（{index}/{total}）")
            backup = checked_path(self.runtime.backups, saved)
            backup.parent.mkdir(parents=True, exist_ok=True)
            original = checked_path(game, name)
            original_digests[name] = file_digest(original)
            copy_original(original, backup)
            if file_digest(backup) != original_digests[name] or file_digest(original) != original_digests[name]:
                raise ManagerError(f"原文件备份校验失败（{name}）。")
        self.ensure_stopped(Path(name).name.casefold() for name in files if Path(name).suffix.casefold() == ".exe")
        active.update(game_dir=str(game), transaction=tag, backup_dir=backup_dir,
                      added_files=added, created_dirs=directories, backup_files=backup_files,
                      original_digests=original_digests,
                      deployed_digests={name: file_digest(checked_path(stage, name)) for name in files})
        for index, name in enumerate(files):
            if info(self.temporary(game, tag, index, name)) is not None:
                raise ManagerError("发现同名事务临时文件，请重新尝试部署。")
        self.write_active(active)
        for name in directories:
            checked_path(game, name).mkdir()
        for index, name in enumerate(files):
            if index % 25 == 0 or index + 1 == len(files):
                self.report(f"正在写入游戏目录（{index + 1}/{len(files)}）")
            destination = checked_path(game, name)
            replace_file(checked_path(stage, name), destination, self.temporary(game, tag, index, name))

    @staticmethod
    def temporary(game, tag, index, name):
        parent = relative_name(name).parent / f".gta6-manager-{tag}-{index}.tmp"
        return checked_path(game, parent.as_posix())

    def restore(self):
        if not self.active:
            return
        self.ensure_stopped()
        active = self.active
        mode = active.get("mode")
        if mode not in MODES or active.get("phase", "ready") not in {"ready", "deploying", "clearing"}:
            raise ManagerError("当前部署记录使用了此版本无法清理的模式或状态，请打开创建该记录的版本。")
        if mode == OVERLAY:
            self.restore_overlay(active)
        else:
            self.write_active(active | {"phase": "clearing"})
            if mode == COPY:
                self.report("正在清除独立激活目录。")
                remove_tree(self.runtime.active, self.runtime.root)
                checked_path(self.runtime.active).mkdir()
            else:
                self.report("已解除挂载，源文件夹已保留。")
        self.write_active(None)
        self.report("已清除当前转译包。")

    def restore_overlay(self, active):
        game = self.game_path(active.get("game_dir"), require_exe=False)
        if not game.is_dir():
            raise ManagerError("找不到部署时的游戏目录。请恢复该目录后重试。")
        tag = active.get("transaction")
        backup_dir = active.get("backup_dir")
        added = active.get("added_files")
        directories = active.get("created_dirs")
        backups = active.get("backup_files")
        if not (isinstance(tag, str) and re.fullmatch("[a-f0-9]{32}", tag)
                and isinstance(backup_dir, str) and relative_name(backup_dir).name == backup_dir
                and isinstance(added, list) and isinstance(directories, list) and isinstance(backups, dict)
                and all(isinstance(name, str) for name in (*added, *directories, *backups))):
            raise ManagerError("覆盖清单不完整，请保留 state.json 和备份目录。")
        files = sorted([*backups, *added], key=str.casefold)
        if (len({name.casefold() for name in files}) != len(files)
                or any(Path(name).suffix.casefold() in PROTECTED_OVERLAY for name in files)):
            raise ManagerError("覆盖清单内存在冲突或受保护的游戏文件，请检查 state.json。")
        for name, saved in backups.items():
            if saved != f"{backup_dir}/{name}" or not checked_path(self.runtime.backups, saved).is_file():
                raise ManagerError(f"缺少有效的原文件备份（{name}）。已暂停清除。")
        originals = active.get("original_digests", {})
        deployed = active.get("deployed_digests", {})
        if not isinstance(originals, dict) or not isinstance(deployed, dict):
            raise ManagerError("部署校验清单格式有误。")
        if deployed and (set(deployed) != set(files) or set(originals) != set(backups)):
            raise ManagerError("部署校验清单不完整。")
        for name, digest in originals.items():
            if name not in backups or file_digest(checked_path(self.runtime.backups, backups[name])) != digest:
                raise ManagerError(f"原文件备份摘要不符（{name}），已暂停清除。")
        for name in directories:
            checked_path(game, name)
        operations = [(name, checked_path(game, name), self.temporary(game, tag, index, name))
                      for index, name in enumerate(files)]
        for name, target, temporary in operations:
            for candidate in (target, temporary):
                metadata = info(candidate)
                if metadata is not None and not stat.S_ISREG(metadata.st_mode):
                    raise ManagerError(f"游戏目录中的路径类型发生变化（{name}），已暂停清除。")
        self.write_active(active | {"phase": "clearing"})
        # 先检查全部现件，避免前半段回滚后才发现第三方更新。
        for name, target, _ in operations:
            if deployed and target.is_file():
                current = file_digest(target)
                if current not in {deployed[name], originals.get(name)}:
                    raise ManagerError(f"部署后文件已被修改（{name}），已保留现件，请先移出冲突文件再重试。")
        for index, (name, target, temporary) in enumerate(operations, 1):
            if index == 1 or index == len(files) or index % 25 == 0:
                self.report(f"正在恢复游戏目录（{index}/{len(files)}）")
            if name in backups:
                replace_file(checked_path(self.runtime.backups, backups[name]), target, temporary)
            else:
                remove_file(temporary)
                remove_file(target)
        for name in sorted(directories, key=lambda value: (value.count("/"), value.casefold()), reverse=True):
            folder = checked_path(game, name)
            if folder.is_dir() and not any(folder.iterdir()):
                folder.rmdir()

    def clear(self, caches=True, launcher=False):
        self.ensure_stopped()
        self.restore()
        clean_external(self.runtime, caches, launcher, self.report)

    def preflight(self):
        self.ensure_stopped()
        return self.memory_probe()

    def launch(self, path, *, preparation=False):
        self.ensure_stopped()
        active = self.active or {}
        if active.get("phase", "ready") != "ready":
            raise ManagerError("请先清除当前转译包并完成恢复。")
        preference = active.get("argument_mode")
        if preparation or not isinstance(preference, str) or preference not in ARGUMENT_MODES:
            preference = "auto"
        path = Path(path)
        self.child = start_entry(path, self.root or path.parent, self.game, self.runtime, self.report, preference)
        if path.suffix.casefold() == ".exe" and path != self.last_entry:
            self.last_entry = checked_path(path)
            updated = self.config | {"last_launch_entry": str(self.last_entry)}
            try:
                save_json(self.config_path, updated)
            except (ManagerError, OSError):
                self.report("启动终端已打开，本次启动入口未能写入配置。")
            else:
                self.config = updated
        self.report("已打开启动终端。")
