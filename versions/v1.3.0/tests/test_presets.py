"""画质预设的隔离路径、完整快照、失败恢复与写入保护。"""

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fsops import ManagerError
from presets import DarnerRunningError, PresetStore, atomic_write, settings_values
from runtime import Runtime, VERSION, load_json, save_json


ORIGINAL = b"\xef\xbb\xbf# F1 settings\r\nDARNER_MENU_FPS=60\r\nDARNER_MENU_DLSS=quality\r\n"
CHANGED = b"# screenshot\nDARNER_MENU_FPS=30\nDARNER_EXTRA_FUTURE=1\n"


class PresetTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name)
        version = project / "versions" / VERSION
        self.runtime = Runtime(project, version, version / "_sandbox_runtime", True)
        self.runtime.setup()
        self.running = set()
        self.store = PresetStore(self.runtime, lambda: self.running)
        self.store.settings.parent.mkdir(parents=True)
        self.store.settings.write_bytes(ORIGINAL)

    def saved(self):
        self.store.save("流畅档")
        self.store.settings.write_bytes(CHANGED)
        return self.store.preview("流畅档")

    def test_sandbox_never_uses_host_appdata(self):
        host = self.runtime.project / "host"
        (host / "darner").mkdir(parents=True)
        sentinel = host / "darner" / "darner-settings.txt"
        sentinel.write_bytes(b"host sentinel")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(host)}), patch(
                "runtime.host_appdata", side_effect=AssertionError("host accessed")):
            self.store.apply(self.saved())
            self.store.restore_previous()
        self.assertEqual(sentinel.read_bytes(), b"host sentinel")
        self.assertEqual(self.store.settings, self.runtime.root / "LocalAppData/darner/darner-settings.txt")
        self.assertTrue(self.store.directory.is_relative_to(self.runtime.data))

    def test_missing_initial_settings_has_actionable_prompt(self):
        self.store.settings.unlink()
        with self.assertRaisesRegex(ManagerError, "F1"):
            self.store.save("首次")
        self.assertFalse(self.store.directory.exists())

    def test_save_preview_apply_and_restore_preserve_bytes(self):
        plan = self.saved()
        self.assertEqual(self.store.path("流畅档").read_bytes(), ORIGINAL)
        self.assertEqual(dict((key, (before, after)) for key, before, after in plan.changes), {
            "DARNER_MENU_FPS": ("30", "60"), "DARNER_MENU_DLSS": (None, "quality"),
            "DARNER_EXTRA_FUTURE": ("1", None),
        })
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)
        backup = self.store.apply(plan)
        self.assertEqual(backup.read_bytes(), CHANGED)
        self.assertEqual(self.store.settings.read_bytes(), ORIGINAL)
        self.store.restore_previous()
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)
        self.assertEqual(self.store.backup_files()[0].read_bytes(), ORIGINAL)

    def test_restore_without_backup(self):
        with self.assertRaisesRegex(ManagerError, "尚无"):
            self.store.restore_previous()

    def test_backup_retention_and_latest_restore(self):
        self.store.save("流畅档")
        for value in range(13):
            self.store.settings.write_bytes(f"DARNER_MENU_FPS={value}\n".encode())
            self.store.apply(self.store.preview("流畅档"))
        self.assertEqual(len(self.store.backup_files()), 10)
        self.store.restore_previous()
        self.assertEqual(settings_values(self.store.settings.read_bytes())["DARNER_MENU_FPS"], "12")
        self.assertEqual(len(self.store.backup_files()), 10)

    def test_running_process_blocks_apply_and_restore(self):
        plan = self.saved()
        self.running.add("DARNER.EXE")
        with self.assertRaises(DarnerRunningError):
            self.store.apply(plan)
        self.assertFalse(self.store.backups.exists())
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)
        self.running.clear()
        self.store.apply(plan)
        self.running.add("darner.exe")
        with self.assertRaises(DarnerRunningError):
            self.store.restore_previous()
        self.assertEqual(self.store.settings.read_bytes(), ORIGINAL)

    def test_game_starting_during_backup_blocks_replace(self):
        plan = self.saved()
        with patch.object(self.store, "process_probe", side_effect=[set(), {"darner.exe"}]):
            with self.assertRaises(DarnerRunningError):
                self.store.apply(plan)
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)

    def test_process_check_failure_blocks_replace(self):
        plan = self.saved()
        with patch.object(self.store, "process_probe", side_effect=ManagerError("进程检查失败")):
            with self.assertRaises(ManagerError):
                self.store.apply(plan)
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)

    def test_stale_current_or_preset_blocks_apply(self):
        plan = self.saved()
        self.store.settings.write_bytes(b"DARNER_MENU_FPS=120\n")
        with self.assertRaisesRegex(ManagerError, "预览后"):
            self.store.apply(plan)
        self.store.settings.write_bytes(CHANGED)
        self.store.path("流畅档").write_bytes(CHANGED)
        with self.assertRaisesRegex(ManagerError, "预览后"):
            self.store.apply(plan)
        self.assertFalse(self.store.backups.exists())

    def test_atomic_replace_failure_keeps_current_and_backup(self):
        plan = self.saved()
        from presets import replace_file

        def fail_settings(source, target, temporary):
            if target == self.store.settings:
                raise OSError("simulated replace failure")
            return replace_file(source, target, temporary)

        with patch("presets.replace_file", side_effect=fail_settings):
            with self.assertRaises(OSError):
                self.store.apply(plan)
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)
        self.assertEqual(self.store.backup_files()[0].read_bytes(), CHANGED)
        self.assertFalse(list(self.runtime.root.rglob("*.tmp")))
        self.store.apply(plan)
        self.assertEqual(self.store.settings.read_bytes(), ORIGINAL)

    def test_atomic_write_uses_fsops_replace_and_flush(self):
        target = self.runtime.data / "atomic.txt"
        target.write_bytes(b"previous")
        from presets import replace_file

        def inspect(source, destination, temporary):
            self.assertEqual(destination.read_bytes(), b"previous")
            self.assertEqual(source.read_bytes(), b"complete")
            self.assertEqual(source.parent, destination.parent)
            replace_file(source, destination, temporary)

        with patch("presets.replace_file", side_effect=inspect), patch("presets.os.fsync", wraps=os.fsync) as sync:
            atomic_write(target, b"complete")
        self.assertTrue(sync.called)
        self.assertEqual(target.read_bytes(), b"complete")
        self.assertFalse(list(target.parent.glob("*.tmp")))

    def test_failed_backup_never_overwrites_settings(self):
        plan = self.saved()
        with patch("presets.replace_file", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                self.store.apply(plan)
        self.assertEqual(self.store.settings.read_bytes(), CHANGED)
        self.assertFalse(self.store.backup_files())

    def test_illegal_names_cannot_escape_storage(self):
        for name in ("", " ", "../escape", "a/b", "a\\b", "C:escape", "CON", "NUL.txt",
                     "bad.", "bad ", " leading", "a\x00b", "a*b", ".", "..", "x" * 65, None):
            with self.subTest(name=name), self.assertRaises(ManagerError):
                self.store.save(name)
        self.assertFalse(self.store.directory.exists())

    def test_rename_delete_and_collision(self):
        self.store.save("流畅档")
        self.store.rename("流畅档", "画质档")
        self.assertEqual(self.store.names(), ["画质档"])
        self.store.save("截图档")
        with self.assertRaises(ManagerError):
            self.store.rename("截图档", "画质档")
        with self.assertRaises(ManagerError):
            self.store.save("画质档")
        self.store.delete("截图档")
        self.assertEqual(self.store.path("画质档").read_bytes(), ORIGINAL)

    def test_corrupt_presets_cannot_be_applied(self):
        self.store.save("损坏")
        for content in (b"", b"\xff", b"# only comment", b"bad text", b"X=1\nX=2", b"X=1\x00"):
            with self.subTest(content=content):
                self.store.path("损坏").write_bytes(content)
                with self.assertRaises(ManagerError):
                    self.store.preview("损坏")
                self.assertEqual(self.store.settings.read_bytes(), ORIGINAL)

    def test_oversized_or_directory_preset_rejected(self):
        self.store.save("坏预设")
        self.store.path("坏预设").write_bytes(b"X=" + b"1" * (1024 * 1024))
        with self.assertRaises(ManagerError):
            self.store.preview("坏预设")
        self.store.path("坏预设").unlink()
        self.store.path("坏预设").mkdir()
        with self.assertRaises(ManagerError):
            self.store.preview("坏预设")

    def test_shared_storage_and_config_schema_are_preserved(self):
        live = Runtime(self.runtime.project, self.runtime.version_dir, self.runtime.project / "shared_runtime", False)
        live.setup()
        config = {"schema_version": 99, "future": {"keep": True}}
        save_json(live.data / "config.json", config)
        before = (live.data / "config.json").read_bytes()
        with patch.object(Runtime, "external_roots", return_value=self.runtime.external_roots()):
            first = PresetStore(live, lambda: set())
            first.save("共享")
            older = Runtime(live.project, live.project / "versions/v1.2.0", live.root, False)
            self.assertEqual(PresetStore(older).names(), ["共享"])
        self.assertEqual((live.data / "config.json").read_bytes(), before)
        self.assertEqual(load_json(live.data / "config.json", {}), config)

    @unittest.skipUnless(os.name == "nt", "Windows junction protection")
    def test_junction_blocks_sandbox_host_escape(self):
        host = self.runtime.project / "host"
        host.mkdir()
        (host / "darner-settings.txt").write_bytes(ORIGINAL)
        directory = self.store.settings.parent
        self.store.settings.unlink()
        directory.rmdir()
        result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(directory), str(host)],
                                capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        try:
            with self.assertRaises(ManagerError):
                self.store.save("越界")
            self.assertEqual((host / "darner-settings.txt").read_bytes(), ORIGINAL)
        finally:
            directory.rmdir()


if __name__ == "__main__":
    unittest.main()
