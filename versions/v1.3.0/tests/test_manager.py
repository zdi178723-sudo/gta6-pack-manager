import os
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import Mock, call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from cache import clean_external
from fsops import ManagerError, info, remove_tree, relative_name, replace_file
from manager import PackManager
from packs import COPY, MOUNT, OVERLAY, SOURCE_ERROR, inspect_pack
from processes import (
    GIB, KNOWN_IMAGES, MemoryStatus, ProcessInfo, argument_mode_for, entries_for,
    memory_status, preparation_for, process_images, start_entry,
)
from runtime import (
    CONFIG_DEFAULT, GAME_EXE, STATE_DEFAULT, VERSION, Runtime, RuntimeLock, find_game,
    load_json, resolve_runtime, save_json,
)


class WorkspaceTest(unittest.TestCase):
    def setUp(self):
        tests = Path(__file__).resolve().parent
        temporary = tempfile.TemporaryDirectory(prefix="_test-", dir=tests)
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name)
        self.project = self.base / "启动 工作区"
        self.version = self.project / "versions" / VERSION
        self.version.mkdir(parents=True)
        self.runtime = Runtime(self.project, self.version, self.project / "shared_runtime", False)
        self.runtime.setup()
        self.game = self.base / "游戏 本体"
        self.write(self.game / GAME_EXE, b"original game executable")
        self.logs = []
        self.running = set()
        self.manager = self.new_manager()
        self.manager.set_game(self.game)

    @staticmethod
    def write(path, value=b"fixture"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(value)
        return path

    def new_manager(self):
        return PackManager(self.runtime, self.logs.append, lambda: self.running)

    def archive(self, files, name="样例 包.zip"):
        path = self.base / name
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for entry, content in files.items():
                archive.writestr(entry, content)
        return path

    def switch(self, path, copy=False):
        pack, count = self.manager.preview(path, copy)
        self.manager.switch(pack)
        return count

    def test_github_zip_unwrap_and_keep_source(self):
        archive = self.archive({"mandy-main/": b"", "mandy-main/Launcher.bat": b"@echo off",
                                "mandy-main/scripts/play-d3d12.ps1": b"param()"})
        original = archive.read_bytes()
        self.switch(archive)
        self.assertEqual(self.manager.active["mode"], COPY)
        self.assertEqual(self.manager.active["source"], str(archive))
        self.assertTrue((self.runtime.active / "Launcher.bat").is_file())
        self.assertFalse((self.runtime.active / "mandy-main").exists())
        self.manager.clear(False)
        self.assertEqual(list(self.runtime.active.iterdir()), [])
        self.assertEqual(archive.read_bytes(), original)

    def test_independent_folder_mount_keeps_source_and_cache(self):
        source = self.base / "Leonida 目录"
        self.write(source / "Launcher.bat")
        self.write(source / "d3d12" / "target" / "cache.bin", b"compiled")
        self.assertEqual(inspect_pack(source).mode, MOUNT)
        self.switch(source)
        self.assertEqual(self.manager.root, source)
        self.assertEqual(list(self.runtime.active.iterdir()), [])
        self.manager.clear(False)
        self.assertEqual((source / "d3d12/target/cache.bin").read_bytes(), b"compiled")
        self.assertIsNone(self.manager.active)

    def test_explicit_independent_folder_copy(self):
        source = self.base / "独立目录"
        self.write(source / "scripts/play-d3d12.ps1")
        self.switch(source, copy=True)
        self.assertEqual(self.manager.active["mode"], COPY)
        self.assertEqual(self.manager.root, self.runtime.active)
        self.assertTrue((self.runtime.active / "scripts/play-d3d12.ps1").is_file())
        self.manager.clear(False)
        self.assertTrue((source / "scripts/play-d3d12.ps1").is_file())

    def test_independent_structure_without_known_entry(self):
        source = self.base / "独立目录"
        self.write(source / "d3d12/shader")
        self.write(source / "runtime/config")
        self.assertEqual(inspect_pack(source).mode, MOUNT)

    def test_overlay_exact_restoration_and_protect_originals(self):
        source = self.base / "覆盖目录"
        original = self.write(self.game / "runtime.dll", b"\x00\x05 original \xff")
        original.chmod(stat.S_IREAD)
        original_mtime = original.stat().st_mtime_ns
        self.write(self.game / "common.rpf", b"rpf")
        self.write(self.game / "用户备份.zip", b"user zip")
        (self.game / "empty-original").mkdir()
        self.write(source / "runtime.dll", b"replacement")
        self.write(source / GAME_EXE, b"replacement executable")
        self.write(source / "plugins" / "new.exe", b"new exe")
        (source / "new-empty" / "nested-empty").mkdir(parents=True)
        self.assertEqual(self.switch(source), 2)
        state = self.new_manager().active
        self.assertEqual(state["mode"], OVERLAY)
        self.assertEqual(state["added_files"], ["plugins/new.exe"])
        self.assertEqual(set(state["created_dirs"]), {"plugins", "new-empty", "new-empty/nested-empty"})
        self.assertEqual((self.runtime.backups / state["backup_files"]["runtime.dll"]).read_bytes(),
                         b"\x00\x05 original \xff")
        self.assertEqual(original.read_bytes(), b"replacement")
        self.assertTrue((self.game / "new-empty" / "nested-empty").is_dir())
        self.assertEqual(self.manager.options(), [self.game / GAME_EXE, self.game / "plugins/new.exe"])
        self.write(self.game / "plugins" / "保留用户记录.txt", b"outside manifest")
        self.new_manager().clear(False)
        self.assertEqual(original.read_bytes(), b"\x00\x05 original \xff")
        self.assertEqual(original.stat().st_mtime_ns, original_mtime)
        self.assertFalse(original.stat().st_mode & stat.S_IWRITE)
        self.assertEqual((self.game / GAME_EXE).read_bytes(), b"original game executable")
        self.assertEqual((self.game / "common.rpf").read_bytes(), b"rpf")
        self.assertEqual((self.game / "用户备份.zip").read_bytes(), b"user zip")
        self.assertTrue((self.game / "empty-original").is_dir())
        self.assertFalse((self.game / "new-empty").exists())
        self.assertFalse((self.game / "plugins/new.exe").exists())
        self.assertTrue((self.game / "plugins/保留用户记录.txt").is_file())
        self.assertIsNone(self.new_manager().active)

    def test_switch_backups_always_use_original_game(self):
        old = self.base / "old"
        new = self.base / "new"
        self.write(old / "same.dll", b"old pack")
        self.write(old / "old-only.dll")
        self.write(new / "same.dll", b"new pack")
        self.write(new / "old-only.dll", b"now new")
        original = self.write(self.game / "same.dll", b"original")
        self.switch(old)
        self.assertEqual(self.switch(new), 1)
        self.assertEqual(original.read_bytes(), b"new pack")
        self.assertEqual([entry["name"] for entry in self.manager.config["history"]], ["new", "old"])
        self.manager.clear(False)
        self.assertEqual(original.read_bytes(), b"original")
        self.assertFalse((self.game / "old-only.dll").exists())

    @unittest.skipUnless(os.name == "nt", "Windows NTFS 数据流")
    def test_overlay_restores_original_ntfs_data_stream(self):
        original = self.write(self.game / "runtime.dll", b"original")
        stream = Path(f"{original}:fixture-stream")
        try:
            stream.write_bytes(b"original stream")
        except OSError as error:
            if getattr(error, "winerror", None) in {1, 50, 123} or error.errno == 22:
                self.skipTest("当前卷不支持 NTFS 数据流")
            raise
        source = self.base / "覆盖包"
        self.write(source / "runtime.dll", b"replacement")
        self.switch(source)
        self.manager.clear(False)
        self.assertEqual(stream.read_bytes(), b"original stream")

    def test_overlay_zip_preserves_payload_subdirectory(self):
        archive = self.archive({"plugins/plug.dll": b"plugin"})
        self.assertEqual(inspect_pack(archive).mode, OVERLAY)
        self.switch(archive)
        self.assertEqual((self.game / "plugins/plug.dll").read_bytes(), b"plugin")
        self.manager.clear(False)
        self.assertFalse((self.game / "plugins").exists())
        self.assertTrue(archive.exists())

    def test_github_overlay_release_tag_unwraps_one_level(self):
        archive = self.archive({"patch-v1.2.3/plugins/plug.dll": b"plugin"})
        self.switch(archive)
        self.assertEqual((self.game / "plugins/plug.dll").read_bytes(), b"plugin")
        self.assertFalse((self.game / "patch-v1.2.3").exists())

    def test_bad_package_does_not_displace_active_pack(self):
        old = self.base / "old"
        self.write(old / "Launcher.bat")
        self.switch(old)
        archive = self.archive({"../outside.dll": b"bad"})
        with self.assertRaises(ManagerError):
            self.switch(archive)
        self.assertEqual(self.manager.root, old)

    def test_deploy_failure_rolls_back_partial_overlay(self):
        source = self.base / "覆盖目录"
        self.write(source / "a-new.dll", b"new")
        self.write(source / "b-original.dll", b"replacement")
        original = self.write(self.game / "b-original.dll", b"original")
        actual_replace = replace_file

        def interrupted(incoming, target, temporary):
            if target.name == "b-original.dll" and "_work" in incoming.parts:
                raise PermissionError("模拟写入失败")
            return actual_replace(incoming, target, temporary)

        with patch("manager.replace_file", side_effect=interrupted):
            with self.assertRaises(PermissionError):
                self.switch(source)
        self.assertIsNone(self.new_manager().active)
        self.assertFalse((self.game / "a-new.dll").exists())
        self.assertEqual(original.read_bytes(), b"original")
        self.assertFalse(self.runtime.staging.exists())

    def test_interrupted_clear_can_retry_after_reopening(self):
        source = self.base / "覆盖目录"
        self.write(source / "a-new.dll")
        self.write(source / "b-original.dll", b"changed")
        original = self.write(self.game / "b-original.dll", b"original")
        self.switch(source)
        with patch("manager.replace_file", side_effect=PermissionError("模拟文件占用")):
            with self.assertRaises(PermissionError):
                self.manager.clear(False)
        restarted = self.new_manager()
        self.assertEqual(restarted.active["phase"], "clearing")
        self.assertEqual(restarted.options(), [])
        restarted.clear(False)
        self.assertEqual(original.read_bytes(), b"original")
        self.assertIsNone(restarted.active)

    def test_missing_backup_stops_clear_before_removing_added_file(self):
        source = self.base / "覆盖目录"
        self.write(source / "added.dll")
        self.write(source / GAME_EXE, b"changed")
        self.switch(source)
        (self.runtime.backups / self.manager.active["backup_files"][GAME_EXE]).unlink()
        with self.assertRaisesRegex(ManagerError, "缺少有效"):
            self.manager.clear(False)
        self.assertTrue((self.game / "added.dll").exists())
        self.assertEqual((self.game / GAME_EXE).read_bytes(), b"changed")

    def test_traversal_or_case_collisions_inside_zip_rejected(self):
        for files in (
            {"../escape.dll": b"x"}, {"C:/escape.dll": b"x"}, {"aux.dll": b"x"},
            {"a.dll:stream": b"x"}, {"a. /file.dll": b"x"},
            {"A/x.dll": b"x", "a/y.dll": b"y"}, {"test.dll": b"x", "test.dll/file.dll": b"y"},
        ):
            with self.subTest(entries=list(files)), self.assertRaises(ManagerError):
                inspect_pack(self.archive(files))
        self.assertEqual(relative_name("目录/a.dll").as_posix(), "目录/a.dll")

    def test_zip_symlink_rejected(self):
        archive = self.base / "link.zip"
        entry = zipfile.ZipInfo("module.dll")
        entry.create_system = 3
        entry.external_attr = (stat.S_IFLNK | 0o777) << 16
        with zipfile.ZipFile(archive, "w") as writing:
            writing.writestr(entry, "../../outside")
        with self.assertRaisesRegex(ManagerError, "链接"):
            inspect_pack(archive)

    def test_protected_rpf_and_zip_never_overlaid(self):
        for filename in ("common.rpf", "old.zip"):
            with self.subTest(filename=filename), self.assertRaisesRegex(ManagerError, "游戏资源"):
                inspect_pack(self.archive({"patch.dll": b"x", filename: b"x"}))

    def test_running_process_blocks_clear_and_switch(self):
        source = self.base / "launcher"
        self.write(source / "Start.bat")
        self.switch(source)
        self.running.add("leonida.exe")
        with self.assertRaisesRegex(ManagerError, "仍在运行"):
            self.manager.clear(False)
        with self.assertRaisesRegex(ManagerError, "仍在运行"):
            self.switch(source)
        self.assertEqual(self.manager.root, source)

    def test_readonly_directory_deletion(self):
        directory = self.base / "copy"
        path = self.write(directory / ".git" / "objects" / "只读文件")
        path.chmod(stat.S_IREAD)
        remove_tree(directory, self.base)
        self.assertFalse(directory.exists())
        with self.assertRaises(ManagerError):
            remove_tree(self.game, self.runtime.root)
        self.assertTrue(self.game.exists())

    def test_cache_clear_preserves_saves_and_optional_config(self):
        runtime = Runtime(self.project, self.version, self.version / "_sandbox_runtime", True)
        local, roaming = runtime.external_roots()
        d3d = local / "Leonida/d3d12"
        cache = self.write(d3d / "cache-2/shader.bin")
        second = self.write(local / "Leonida/cache-nvidia-2/sub/object.dxil")
        save1 = self.write(d3d / "data/cache.bin")
        save2 = self.write(d3d / "cache-2/Saved Games/build.cache")
        save3 = self.write(d3d / "cache-2/SGTA50001.bin")
        save4 = self.write(d3d / "cache-2/snapshot.sav")
        save5 = self.write(d3d / "cache-2/用户存档/1.bin")
        config = self.write(roaming / "Leonida/launcher.json")
        self.assertEqual(clean_external(runtime, True, False, self.logs.append), 2)
        for path in (cache, second):
            self.assertFalse(path.exists())
        for path in (save1, save2, save3, save4, save5, config):
            self.assertTrue(path.is_file())
        clean_external(runtime, False, True, self.logs.append)
        self.assertFalse(config.exists())
        self.assertTrue(save1.exists())

    def test_launch_entry_priority_and_preparation(self):
        pack = self.base / "pack"
        launcher = self.write(pack / "Launcher.bat")
        play = self.write(pack / "scripts/play-d3d12.ps1")
        runtime_exe = self.write(pack / "leonida.exe")
        self.write(pack / "Build.bat")
        dlss = self.write(pack / "d3d12/Get-NVIDIA-DLSS.cmd")
        d3d = self.write(pack / "d3d12/Get-D3D12.cmd")
        self.assertEqual(entries_for(pack, MOUNT)[:3], [launcher, play, runtime_exe])
        self.assertEqual(list(preparation_for(pack).values()), [dlss, d3d])
        self.assertIsInstance(process_images(), set)

    @unittest.skipUnless(os.name == "nt", "Windows 启动")
    def test_windows_launch_passes_exact_game_and_child_environment(self):
        sandbox = Runtime(self.project, self.version, self.version / "_sandbox_runtime", True)
        sandbox.setup()
        game = sandbox.root / "game" / "游戏 & 目录"
        self.write(game / GAME_EXE)
        script = self.write(sandbox.active / "scripts/play-d3d12.ps1")
        with patch("processes.subprocess.Popen") as launch:
            start_entry(script, sandbox.active, game, sandbox, self.logs.append)
        call = launch.call_args
        self.assertEqual(call.kwargs["cwd"], sandbox.active)
        self.assertEqual(call.kwargs["env"]["GTA6_MANAGER_GAME"], str(game))
        self.assertEqual(call.kwargs["env"]["LOCALAPPDATA"], str(sandbox.external_roots()[0]))
        self.assertTrue(call.kwargs["creationflags"] & 16)
        with self.assertRaisesRegex(ManagerError, "沙箱"):
            start_entry(self.write(self.base / "outside.bat"), self.base, game, sandbox, self.logs.append)

    def test_game_detection_and_game_switch_guard(self):
        self.assertEqual(find_game(self.project), self.game)
        pack = self.base / "patch"
        self.write(pack / "patch.dll")
        self.switch(pack)
        with self.assertRaisesRegex(ManagerError, "先清除"):
            self.manager.set_game(self.game)

    def test_source_sandbox_and_frozen_resolution(self):
        source = self.version / "src/main.py"
        self.write(self.project / "current_version.txt", b"v1.0.0\n")
        source_runtime = resolve_runtime(source=source, frozen=False)
        sandbox_runtime = resolve_runtime(True, source=source, frozen=False)
        self.assertEqual(source_runtime.root, self.runtime.root)
        self.assertEqual(sandbox_runtime.root, self.version / "_sandbox_runtime")
        for location in (self.project / "releases/测试.exe", self.version / "dist/测试.exe"):
            self.assertEqual(resolve_runtime(frozen=True, executable=location).root, self.runtime.root)
            self.assertEqual(resolve_runtime(True, frozen=True, executable=location).root, sandbox_runtime.root)
        portable = self.base / "便携 包" / "测试.exe"
        self.assertEqual(resolve_runtime(frozen=True, executable=portable).root, portable.parent / "shared_runtime")
        self.assertEqual(resolve_runtime(True, frozen=True, executable=portable).root,
                         portable.parent / "_sandbox_runtime")

    def test_sandbox_forces_copy_and_rejects_real_game(self):
        runtime = Runtime(self.project, self.version, self.version / "_sandbox_runtime", True)
        runtime.setup()
        manager = PackManager(runtime, self.logs.append, lambda: set())
        manager.initialize()
        self.assertIsNone(manager.game)
        with self.assertRaisesRegex(ManagerError, "沙箱"):
            manager.set_game(self.game)
        test_game = runtime.root / "game"
        self.write(test_game / GAME_EXE)
        manager.set_game(test_game)
        pack = self.base / "pack"
        self.write(pack / "Launcher.bat")
        planned, _ = manager.preview(pack, False)
        self.assertEqual(planned.mode, COPY)
        manager.switch(planned)
        self.assertTrue((runtime.active / "Launcher.bat").is_file())
        self.assertEqual(list(self.runtime.active.iterdir()), [])

    def test_schema_read_write_preserves_unknown_values_and_defaults(self):
        config = self.runtime.data / "config.json"
        state = self.runtime.data / "state.json"
        save_json(config, {"schema_version": 3, "future": {"enabled": True}})
        save_json(state, {"schema_version": 3, "added_by_future_version": [1, 2]})
        manager = self.new_manager()
        self.assertEqual(manager.config["history"], [])
        self.assertIsNone(manager.active)
        manager.set_game(self.game)
        pack = self.base / "pack"
        self.write(pack / "Launcher.bat")
        manager.switch(manager.preview(pack, False)[0])
        manager.clear(False)
        self.assertEqual(load_json(config, CONFIG_DEFAULT)["future"], {"enabled": True})
        self.assertEqual(load_json(config, CONFIG_DEFAULT)["schema_version"], 3)
        self.assertEqual(load_json(state, STATE_DEFAULT)["added_by_future_version"], [1, 2])
        self.assertEqual(load_json(state, STATE_DEFAULT)["schema_version"], 3)

    def test_damaged_state_remains_available_for_manual_recovery(self):
        state = self.runtime.data / "state.json"
        state.write_bytes(b"invalid JSON")
        with self.assertRaisesRegex(ManagerError, "无法读取"):
            self.new_manager()
        self.assertEqual(state.read_bytes(), b"invalid JSON")

    @unittest.skipUnless(os.name == "nt", "Windows 锁")
    def test_runtime_lock_prevents_concurrent_writer(self):
        first = RuntimeLock(self.runtime)
        second = RuntimeLock(self.runtime)
        first.acquire()
        try:
            with self.assertRaisesRegex(ManagerError, "已有管理器"):
                second.acquire()
        finally:
            first.close()
        second.acquire()
        second.close()

    def test_single_exe_copies_only_that_file_and_can_be_cleared_by_frozen_release(self):
        source = self.write(self.base / "Downloads" / "new-branch.exe", b"launcher")
        self.write(source.parent / "unrelated.rpf", b"neighbor")
        self.write(source.parent / "Cargo.toml", b"unrelated marker")
        with patch("packs.folder_entries", side_effect=AssertionError("禁止扫描 EXE 的父目录")):
            pack, covered = self.manager.preview(source, False)
            self.assertEqual((pack.mode, covered, pack.launch_entries), (COPY, 0, (source.name,)))
            with self.assertRaisesRegex(ManagerError, "只能复制"):
                self.manager.preview(source, False, "overlay")
            self.manager.switch(pack, "play")
        self.assertEqual(list(self.runtime.active.iterdir()), [self.runtime.active / source.name])
        self.assertEqual(self.manager.options(), [self.runtime.active / source.name])
        self.assertEqual(self.manager.active["argument_mode"], "play")
        self.assertEqual(self.manager.config["history"][0]["source"], str(source))

        frozen = Path(__file__).resolve().parents[2] / "v1.0.0" / "src"
        script = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from manager import PackManager
from runtime import Runtime, VERSION
assert VERSION == 'v1.0.0'
project, version, root = map(Path, sys.argv[2:])
manager = PackManager(Runtime(project, version, root, False), running=set)
assert manager.active['mode'] == 'independent_copy'
assert manager.config['history'][0]['mode'] == 'independent_copy'
manager.clear(False)
"""
        subprocess.run([sys.executable, "-B", "-c", script, str(frozen), str(self.project),
                        str(self.version), str(self.runtime.root)], check=True)
        self.assertIsNone(self.new_manager().active)
        self.assertEqual(list(self.runtime.active.iterdir()), [])
        self.assertEqual(source.read_bytes(), b"launcher")
        self.assertEqual((source.parent / "unrelated.rpf").read_bytes(), b"neighbor")
        self.assertEqual((self.game / GAME_EXE).read_bytes(), b"original game executable")

    def test_standalone_game_main_exe_requires_an_overlay_package(self):
        source = self.write(self.base / "Downloads" / GAME_EXE)
        with self.assertRaisesRegex(ManagerError, "补丁文件夹或 ZIP"):
            inspect_pack(source)

    def test_folder_and_zip_with_an_unknown_launcher_are_independent(self):
        folder = self.base / "standalone"
        self.write(folder / "Future.EXE")
        self.write(folder / "README.txt")
        archive = self.archive({"new-branch-main/bin/Future.EXE": b"launcher"})
        self.assertEqual(inspect_pack(folder).mode, MOUNT)
        self.switch(folder)
        self.assertEqual(self.manager.options(), [folder / "Future.EXE"])
        self.assertEqual(inspect_pack(archive).mode, COPY)
        self.switch(archive)
        self.assertEqual(self.manager.options(), [self.runtime.active / "bin" / "Future.EXE"])
        self.write(folder / "patch.dll")
        self.assertEqual(inspect_pack(folder).mode, OVERLAY)

    def test_new_named_entries_sort_and_detect_as_independent(self):
        for entry in ("darner.exe", "leila.exe", "victory.exe", "foxhound.exe",
                      "Play-MyRig.cmd", "scripts/play-nvidia.ps1"):
            with self.subTest(entry=entry):
                folder = self.base / Path(entry).stem
                path = self.write(folder / entry)
                self.assertEqual(inspect_pack(folder).mode, MOUNT)
                self.assertEqual(entries_for(folder, MOUNT), [path])

    def test_deployment_preference_keeps_existing_modes_and_protected_extensions(self):
        archive = self.archive({"Launcher.bat": b"fixture", "sub/common.rpf": b"resource"})
        with self.assertRaisesRegex(ManagerError, "游戏资源"):
            self.manager.preview(archive, False, "overlay")
        pack, _ = self.manager.preview(archive, False, defer_overlay=True)
        self.assertEqual(self.manager.review(pack, "independent")[0].mode, COPY)
        source = self.base / "dual"
        self.write(source / "Launcher.bat")
        target = self.write(self.game / "Launcher.bat", b"original")
        pack, covered = self.manager.preview(source, False, "overlay")
        self.assertEqual((pack.mode, covered), (OVERLAY, 1))
        self.manager.switch(pack, "none")
        self.assertEqual(self.manager.active["deployment_preference"], "overlay")
        self.assertEqual(self.manager.config["history"][0]["argument_mode"], "none")
        self.manager.clear(False)
        self.assertEqual(target.read_bytes(), b"original")
        self.write(source / "patch.dll")
        self.assertEqual(self.manager.preview(source, False, "independent")[0].mode, MOUNT)
        patch_only = self.base / "only-a-patch"
        self.write(patch_only / "files.dll")
        self.assertEqual(self.manager.preview(patch_only, True, "independent")[0].mode, COPY)

    def test_executable_and_script_argument_modes(self):
        root = self.base / "active"
        for name, expected in (
            ("darner.exe", "play"), ("VICTORY.EXE", "play"), ("foxhound.exe", "play"), ("leila.exe", "none"),
            ("Launcher.bat", "none"), ("Play-MyRig.cmd", "none"),
            ("scripts/play-d3d12.ps1", "game"), ("scripts/play-nvidia.ps1", "exe"),
        ):
            with self.subTest(name=name):
                path = self.write(root / name)
                self.assertEqual(argument_mode_for(path, self.game), expected)
                with patch("processes.subprocess.Popen") as launch:
                    start_entry(path, root, self.game, self.runtime, self.logs.append)
                env = launch.call_args.kwargs["env"]
                self.assertEqual(env["GTA6_MANAGER_ARGUMENT_MODE"], expected)
                if expected == "none":
                    self.assertNotIn("GTA6_MANAGER_NATIVE_ARGS", env)
                else:
                    target = self.game if expected == "game" else self.game / GAME_EXE
                    flag = {"play": "play", "game": "-Game", "exe": "-Exe"}[expected]
                    self.assertEqual(env["GTA6_MANAGER_NATIVE_ARGS"], f'{flag} "{target}"')
        self.assertEqual(argument_mode_for(self.game / "a" / "darner.exe", self.game), "none")
        self.assertEqual(argument_mode_for(self.game / "darner.exe", self.game, "play"), "play")

    def test_manual_arguments_from_saved_active_override_auto(self):
        source = self.write(self.base / "new" / "darner.exe")
        for preference in ("none", "game", "exe", "play"):
            with self.subTest(preference=preference):
                self.manager.switch(self.manager.preview(source, False)[0], preference)
                reopened = self.new_manager()
                entry = reopened.options()[0]
                with patch("processes.subprocess.Popen") as launch:
                    reopened.launch(entry)
                env = launch.call_args.kwargs["env"]
                self.assertEqual(env["GTA6_MANAGER_ARGUMENT_MODE"], preference)
                if preference == "none":
                    self.assertNotIn("GTA6_MANAGER_GAME_EXE", env)
                self.assertEqual(reopened.config["last_launch_entry"], str(entry))
                self.assertEqual(self.new_manager().last_entry, entry)

    def test_source_features_without_runtime_are_rejected_before_overlay_fallback(self):
        for marker in ("Cargo.toml", "CMakeLists.txt", "package.json", "crates/a.rs", "src/main.c"):
            with self.subTest(marker=marker):
                archive = self.archive({f"checkout-main/{marker}": b"source",
                                        "checkout-main/fixture.dll": b"not a runtime entry"})
                with self.assertRaises(ManagerError) as raised:
                    inspect_pack(archive)
                self.assertEqual(str(raised.exception), SOURCE_ERROR)
        codeberg = self.archive({"repository/Cargo.toml": b"source", "repository/src/main.rs": b"source"},
                                name="branch-checkout.zip")
        with self.assertRaisesRegex(ManagerError, "GitHub / Codeberg"):
            inspect_pack(codeberg)

    def test_cargo_mandy_and_source_build_scripts_are_accepted(self):
        mandy = self.archive({"mandy-main/Cargo.toml": b"source", "mandy-main/Launcher.bat": b"runtime"})
        self.assertEqual(inspect_pack(mandy).mode, COPY)
        self.assertFalse(inspect_pack(mandy).source_build)
        for entry in ("Build.bat", "scripts/play-nvidia.ps1"):
            with self.subTest(entry=entry):
                pack = inspect_pack(self.archive({"project-main/Cargo.toml": b"source",
                                                  "project-main/" + entry: b"script"}))
                self.assertEqual(pack.mode, COPY)
                self.assertTrue(pack.source_build)
        self.assertEqual(inspect_pack(self.archive({"custom/Cargo.toml": b"source",
                                                    "custom/Branch.exe": b"EXE"})).mode, COPY)

    def test_branch_caches_keep_protected_files_and_skip_junction(self):
        sandbox = Runtime(self.project, self.version, self.version / "_sandbox_runtime", True)
        local, roaming = sandbox.external_roots()
        files = [self.write(local / "darner/cache/shader.pso"), self.write(roaming / "Leila/cache/obj.dxil")]
        keep = [
            self.write(local / "darner/cache/data/cache.bin"),
            self.write(local / "darner/cache/data.bin"),
            self.write(local / "darner/cache/SGTA50004.bin"),
            self.write(roaming / "Leila/cache/object.sav"),
            self.write(roaming / "Leila/cache/用户存档/slot.bin"),
            self.write(roaming / "Leila/cache/readme.txt"),
            self.write(self.base / "outside" / "cache.bin"),
        ]
        junction = local / "darner/cache/linked"
        junction_file = self.write(junction / "cache.bin")
        reparse = Mock(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)

        def metadata(path):
            return reparse if path == junction else info(path)

        with patch("cache.info", side_effect=metadata):
            self.assertEqual(clean_external(sandbox, True, False, self.logs.append), 2)
        self.assertTrue(junction_file.is_file())
        self.assertTrue(all(not path.exists() for path in files))
        self.assertTrue(all(path.is_file() for path in keep))

    def test_memory_thresholds_and_manager_injection(self):
        limit_physical, limit_commit = 8 * GIB, 24 * GIB
        for physical, commit, expected in (
            (limit_physical, limit_commit, False), (limit_physical - 1, limit_commit, True),
            (limit_physical, limit_commit - 1, True), (limit_physical + 1, limit_commit + 1, False),
        ):
            with self.subTest(physical=physical, commit=commit):
                self.assertEqual(MemoryStatus(physical, commit).warning, expected)
        probe = Mock(return_value=MemoryStatus(0, 0))
        manager = PackManager(self.runtime, running=set, memory_probe=probe)
        self.assertTrue(manager.preflight().warning)
        probe.assert_called_once_with()
        self.assertIsInstance(memory_status(), MemoryStatus)

    def test_two_stage_process_cleanup_in_sandbox_uses_confirmed_identities(self):
        self.assertTrue({"darner.exe", "leila.exe", "victory.exe", "foxhound.exe"} <= KNOWN_IMAGES)
        sandbox = Runtime(self.project, self.version, self.version / "_sandbox_runtime", True)
        graceful = ProcessInfo("darner.exe", 123, 10, 128 * 1024 ** 2)
        hung = ProcessInfo("victory.exe", 124, 11, 100)
        hidden = ProcessInfo("foxhound.exe", 125, 12, 200)
        replaced = ProcessInfo("leila.exe", 126, 13, 300)
        newer = ProcessInfo("leila.exe", replaced.pid, 14, 300)
        backend = Mock()
        backend.find.side_effect = [
            [graceful, hung, hidden, replaced], [graceful, hung, hidden, newer], [newer],
        ]
        backend.close_windows.side_effect = [True, True, False]
        backend.wait.side_effect = [True, False]
        manager = PackManager(sandbox, self.logs.append, process_backend=backend)
        confirmed = manager.residual_processes()
        with patch("processes.time.monotonic", side_effect=[10, 10.25, 11]):
            self.assertEqual(manager.clean_residual(confirmed), [newer])
        self.assertEqual(backend.wait.call_args_list, [call(graceful, 2750), call(hung, 2000)])
        self.assertEqual(backend.force_tree.call_args_list, [call(hung, self.logs.append), call(hidden, self.logs.append)])
        self.assertIn("128.0 MiB", graceful.label())
        self.assertIn("PID 123", graceful.label())
        self.assertTrue(any("正常关闭" in message for message in self.logs))
        with patch("manager.WindowsProcesses") as native, patch("manager.process_images") as images:
            unmocked = PackManager(sandbox)
            unmocked.ensure_stopped()
            self.assertEqual(unmocked.clean_residual(confirmed), [])
            native.assert_not_called()
            images.assert_not_called()

    def test_sandbox_rejects_host_game_and_appdata_as_inputs(self):
        sandbox = Runtime(self.project, self.version, self.version / "_sandbox_runtime", True)
        sandbox.setup()
        manager = PackManager(sandbox, self.logs.append)
        launcher = self.write(self.game / "Mods" / "victory.exe")
        external = self.base / "external"
        self.write(external / "nested" / GAME_EXE)
        self.write(external / "Launcher.bat")
        fake_appdata = self.base / "fake-appdata"
        app_launcher = self.write(fake_appdata / "leila.exe")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(fake_appdata)}):
            for source in (launcher, self.game, external, app_launcher):
                with self.subTest(source=source), self.assertRaisesRegex(ManagerError, "沙箱"):
                    manager.preview(source, False)
        entry = self.write(sandbox.active / "darner.exe")
        with self.assertRaisesRegex(ManagerError, "沙箱"):
            start_entry(entry, sandbox.active, self.game, sandbox, self.logs.append)
        with self.assertRaisesRegex(ManagerError, "沙箱"):
            start_entry(entry, self.game, None, sandbox, self.logs.append, "none")

    def test_v1_config_and_state_default_to_auto_and_keep_unknown_history(self):
        folder = self.base / "legacy"
        script = self.write(folder / "scripts/play-d3d12.ps1")
        history = {"source": str(folder), "name": folder.name, "mode": MOUNT, "copy_folder": False,
                   "unknown": {"a": [42]}}
        save_json(self.runtime.data / "config.json", {"schema_version": 1, "game_dir": str(self.game),
                                                       "history": [history], "future": [1]})
        save_json(self.runtime.data / "state.json", {"schema_version": 1, "future": [2], "active": {
            "name": folder.name, "source": str(folder), "mode": MOUNT, "phase": "ready",
            "added_files": [], "created_dirs": [], "backup_files": {},
        }})
        manager = self.new_manager()
        self.assertEqual(manager.options(), [script])
        with patch("processes.subprocess.Popen") as launch:
            manager.launch(script)
        self.assertEqual(launch.call_args.kwargs["env"]["GTA6_MANAGER_ARGUMENT_MODE"], "game")
        manager.child = None
        manager.switch(manager.preview(folder, False)[0])
        self.assertEqual(manager.config["history"][0]["unknown"], {"a": [42]})
        self.assertEqual(manager.config["future"], [1])
        self.assertEqual(manager.state["future"], [2])


if __name__ == "__main__":
    unittest.main()
