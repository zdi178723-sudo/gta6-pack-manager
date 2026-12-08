"""存档启动决策与退出归档的隔离端到端测试。"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fsops import ManagerError
from manager import PackManager
from packs import COPY
from runtime import Runtime, RuntimeLock, VERSION, save_json
from saves import MAX_SNAPSHOTS


TITLE = "545408A7"


class SaveWorkflowTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        project = Path(temporary.name)
        self.runtime = Runtime(project, project / "versions" / VERSION, project / "_sandbox_runtime", True)
        self.runtime.setup()
        self.logs = []
        self.running = set()
        self.manager = PackManager(self.runtime, self.logs.append, lambda: self.running)
        self.manager.save_process_probe = lambda: set()
        self.entry = self.runtime.active / "darner.exe"
        self.entry.write_bytes(b"fixture")
        self.manager.write_active({
            "name": "Darner", "source": str(project / "darner.zip"), "mode": COPY,
            "phase": "ready", "added_files": ["darner.exe"], "backup_files": {}, "created_dirs": [],
        })

    def data(self, source, payload, title=TITLE):
        source = self.manager.save_store().sources(self.manager.config)[source]
        directory = source.path / title
        directory.mkdir(parents=True, exist_ok=True)
        (directory / "container.index").write_bytes(payload)
        return directory

    def change(self, source, payload):
        return self.data(source, payload)

    def launch(self, decisions=()):
        with patch("manager.start_entry", return_value=Mock()):
            self.manager.launch_with_saves(self.entry, list(decisions))
        self.manager.child = None

    def test_default_prompt_and_empty_target_receive_update(self):
        self.data("central", b"save")
        plans = self.manager.save_launch_plans(self.entry)
        self.assertEqual(len(plans), 1)
        self.assertFalse(plans[0]["conflict"])
        self.assertEqual(plans[0]["source_id"], "central")
        self.assertEqual(plans[0]["count"], 1)
        self.launch([(plans[0], "take")])
        self.assertEqual((self.manager.save_store().sources(self.manager.config)["darner"].path /
                          TITLE / "container.index").read_bytes(), b"save")
        self.assertEqual(self.manager.save_launch_plans(self.entry), [])

    def test_common_baseline_distinguishes_unilateral_and_bilateral_changes(self):
        self.data("central", b"v1")
        self.manager.save_apply(self.manager.save_plan("central", "darner", TITLE))
        self.change("central", b"v2")
        self.assertFalse(self.manager.save_launch_plans(self.entry)[0]["conflict"])
        self.change("darner", b"my progress")
        plan = self.manager.save_launch_plans(self.entry)[0]
        self.assertTrue(plan["conflict"])
        self.manager.save_apply(plan, "keep")
        self.assertEqual((self.manager.save_store().sources(self.manager.config)["central"].path /
                          TITLE / "container.index").read_bytes(), b"my progress")
        self.assertGreaterEqual(len(self.manager.save_store().snapshots()), 2)

    def test_first_nonempty_different_is_conflict_and_equal_timestamps_do_not_hide_it(self):
        left = self.data("central", b"left") / "container.index"
        right = self.data("darner", b"right") / "container.index"
        os.utime(right, ns=(left.stat().st_atime_ns, left.stat().st_mtime_ns))
        self.assertTrue(self.manager.save_launch_plans(self.entry)[0]["conflict"])

    def test_preview_and_skip_leave_baseline_and_progress_unchanged(self):
        self.data("central", b"left")
        self.data("darner", b"right")
        plan = self.manager.save_launch_plans(self.entry)[0]
        baseline = self.runtime.root / "saves" / "sync_state.json"
        original = baseline.read_bytes() if baseline.exists() else None
        self.launch([(plan, "skip")])
        self.change("darner", b"new progress")
        self.manager.finish_save_session()
        self.assertEqual((self.manager.save_store().sources(self.manager.config)["central"].path /
                          TITLE / "container.index").read_bytes(), b"left")
        self.assertEqual(baseline.read_bytes() if baseline.exists() else None, original)

    def test_new_progress_archives_only_after_all_processes_exit(self):
        self.data("darner", b"v1")
        self.launch()
        self.change("darner", b"v2")
        self.manager.save_process_probe = lambda: {"darner.exe"}
        self.manager.finish_save_session()
        self.assertFalse((self.runtime.root / "saves" / TITLE).exists())
        self.manager.save_process_probe = set
        self.launch()
        self.change("darner", b"v3")
        self.manager.finish_save_session()
        self.assertEqual((self.runtime.root / "saves" / TITLE / "container.index").read_bytes(), b"v3")

    def test_changed_central_during_game_is_preserved(self):
        self.data("darner", b"v1")
        self.launch()
        self.change("darner", b"v2")
        self.change("central", b"external")
        self.manager.finish_save_session()
        self.assertEqual((self.runtime.root / "saves" / TITLE / "container.index").read_bytes(), b"external")

    def test_prompt_setting_mapping_and_custom_roots_preserve_unknown_config(self):
        self.manager.config["future"] = {"x": True}
        self.manager.save_set_prompt(False)
        self.data("central", b"save")
        self.assertEqual(self.manager.save_launch_plans(self.entry), [])
        local, _ = self.runtime.external_roots()
        custom = local / "Custom" / "data"
        custom.mkdir(parents=True)
        custom_id = self.manager.save_add_root(custom)
        self.manager.save_bind(self.entry, custom_id)
        self.assertEqual(self.manager.save_dashboard(self.entry)["target_id"], custom_id)
        self.manager.save_remove_root(custom_id)
        self.manager.save_bind(self.entry, None)
        self.assertEqual(self.manager.config["future"], {"x": True})
        self.assertEqual(self.manager.save_dashboard(self.entry)["target_id"], "darner")

    def test_legacy_config_loads_new_optional_defaults(self):
        save_json(self.runtime.data / "config.json", {"schema_version": 1, "history": [], "future": [4]})
        manager = PackManager(self.runtime, running=set)
        self.assertTrue(manager.config["save_prompt_on_launch"])
        self.assertEqual(manager.config["custom_save_roots"], [])
        self.assertEqual(manager.config["future"], [4])

    def test_sync_and_restore_block_when_known_processes_are_running(self):
        self.data("central", b"source")
        plan = self.manager.save_plan("central", "darner", TITLE)
        self.running.add("victory.exe")
        with self.assertRaisesRegex(ManagerError, "仍在运行"):
            self.manager.save_apply(plan)
        with self.assertRaisesRegex(ManagerError, "仍在运行"):
            self.manager.save_backup("central", TITLE)

    def test_preview_rejects_source_changes_before_confirmation(self):
        self.data("central", b"first")
        plan = self.manager.save_plan("central", "darner", TITLE)
        self.change("central", b"newer")
        with self.assertRaises(ManagerError):
            self.manager.save_apply(plan)
        self.assertFalse((self.manager.save_store().sources(self.manager.config)["darner"].path / TITLE).exists())

    def test_multiple_new_branches_require_explicit_choice(self):
        self.data("central", b"initial")
        self.manager.save_apply(self.manager.save_plan("central", "darner", TITLE))
        self.manager.save_apply(self.manager.save_plan("central", "leila", TITLE))
        self.change("central", b"central progress")
        self.change("leila", b"leila progress")
        plan = self.manager.save_launch_plans(self.entry)[0]
        self.assertTrue(plan["conflict"])
        self.assertEqual({item["id"] for item in plan["alternatives"]}, {"central", "leila"})

    def test_mapping_uses_original_pack_and_entry_identity(self):
        local, _ = self.runtime.external_roots()
        custom = local / "Custom" / "data"
        custom.mkdir(parents=True)
        custom_id = self.manager.save_add_root(custom)
        self.manager.save_bind(self.entry, custom_id)
        active = self.manager.active | {"name": "Other", "source": str(self.runtime.project / "other.zip")}
        self.manager.write_active(active)
        self.assertEqual(self.manager.save_target(self.entry, self.manager.save_store().sources(self.manager.config)),
                         "darner")

    def test_mirror_removes_stale_blobs_excludes_logs_and_preserves_target_logs(self):
        src_dir = self.data("central", b"new-index")
        (src_dir / "slot1.bin").write_bytes(b"slot1")
        (src_dir / "crashes.log").write_bytes(b"source-crash-log")
        (src_dir / "temp").mkdir(exist_ok=True)
        (src_dir / "temp" / "dump.crash.log").write_bytes(b"source-temp")

        dst_dir = self.data("darner", b"old-index")
        (dst_dir / "stale_blob.bin").write_bytes(b"stale")
        (dst_dir / "crashes.log").write_bytes(b"target-crash-log")
        (dst_dir / "temp").mkdir(exist_ok=True)
        (dst_dir / "temp" / "keep.log").write_bytes(b"target-temp")

        plan = self.manager.save_plan("central", "darner", TITLE)
        self.assertIn("stale_blob.bin", plan["removed"])
        self.assertNotIn("crashes.log", plan["added"])
        self.assertNotIn("crashes.log", plan["removed"])
        self.manager.save_apply(plan, "take")

        self.assertEqual((dst_dir / "container.index").read_bytes(), b"new-index")
        self.assertEqual((dst_dir / "slot1.bin").read_bytes(), b"slot1")
        self.assertFalse((dst_dir / "stale_blob.bin").exists())
        self.assertEqual((dst_dir / "crashes.log").read_bytes(), b"target-crash-log")
        self.assertEqual((dst_dir / "temp" / "keep.log").read_bytes(), b"target-temp")
        self.assertFalse((dst_dir / "temp" / "dump.crash.log").exists())

    def test_leila_config_custom_install_dir_and_leonida_fallback(self):
        local, roaming = self.runtime.external_roots()
        leila_custom = self.runtime.root / "LeilaCustom"
        (leila_custom / "data" / TITLE).mkdir(parents=True)
        (leila_custom / "data" / TITLE / "container.index").write_bytes(b"from-leila")
        (roaming / "Leila").mkdir(parents=True, exist_ok=True)
        save_json(roaming / "Leila" / "config.json", {"install_dir": str(leila_custom)})

        leonida_fallback = local / "Leonida" / "d3d12" / TITLE
        leonida_fallback.mkdir(parents=True)
        (leonida_fallback / "container.index").write_bytes(b"from-leonida")

        sources = self.manager.save_store().sources(self.manager.config)
        self.assertEqual(sources["leila"].path, leila_custom / "data")
        self.assertEqual(sources["leonida"].path, local / "Leonida" / "d3d12")
        self.assertEqual(self.manager.save_store().scan(sources["leila"])[TITLE].count, 1)
        self.assertEqual(self.manager.save_store().scan(sources["leonida"])[TITLE].count, 1)

    def test_snapshot_limit_restore_and_pre_restore_backup(self):
        self.data("darner", b"v0")
        for i in range(MAX_SNAPSHOTS + 3):
            self.change("darner", f"ver-{i}".encode())
            self.manager.save_backup("darner", TITLE)
        snaps = self.manager.save_store().snapshots()
        self.assertEqual(len(snaps), MAX_SNAPSHOTS)

        oldest = snaps[-1]
        self.change("darner", b"latest-state")
        dst_dir = self.manager.save_store().sources(self.manager.config)["darner"].path / TITLE
        (dst_dir / "crashes.log").write_bytes(b"keep-me")
        restore_view = self.manager.save_restore_plan(oldest.id, "darner")
        self.manager.save_apply(restore_view, "take")
        self.assertEqual((dst_dir / "container.index").read_bytes(), b"ver-3")
        self.assertEqual((dst_dir / "crashes.log").read_bytes(), b"keep-me")
        self.assertEqual(self.manager.save_store().snapshots()[0].reason, "restore")

    def test_journal_recovery_restores_interrupted_swap(self):
        store = self.manager.save_store()
        target_dir = store.sources(self.manager.config)["darner"].path / TITLE
        parent = target_dir.parent
        parent.mkdir(parents=True, exist_ok=True)
        old_dir = parent / ".save-old-abc"
        stage_dir = parent / ".save-stage-abc"
        old_dir.mkdir()
        (old_dir / "container.index").write_bytes(b"safe-original")
        stage_dir.mkdir()
        (stage_dir / "container.index").write_bytes(b"partial")
        store.saves_dir.mkdir(parents=True, exist_ok=True)
        save_json(store.journal_path, {
            "schema_version": 1, "tx": "abc", "phase": "swapping",
            "target_dir": str(target_dir), "stage_dir": str(stage_dir), "old_dir": str(old_dir),
        })
        store.recover()
        self.assertEqual((target_dir / "container.index").read_bytes(), b"safe-original")
        self.assertFalse(old_dir.exists())
        self.assertFalse(stage_dir.exists())
        self.assertFalse(store.journal_path.exists())

    def test_sandbox_rejects_external_custom_save_root(self):
        outside = self.runtime.project / "outside_saves"
        outside.mkdir()
        with self.assertRaisesRegex(ManagerError, "沙箱"):
            self.manager.save_add_root(outside)


@unittest.skipUnless(os.name == "nt", "Windows batch switcher tests")
class StableVersionSwitchScriptTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.project = Path(temporary.name) / "project"
        real_version_dir = Path(__file__).resolve().parents[1]
        real_project_root = real_version_dir.parents[1]
        (self.project / "versions" / "v1.1.0").mkdir(parents=True)
        (self.project / "versions" / "v1.2.0").mkdir(parents=True)
        (self.project / "shared_runtime" / "data").mkdir(parents=True)
        (self.project / "启动当前稳定版.bat").write_text("@echo off\n", encoding="utf-8")
        (self.project / "versions" / "v1.1.0" / "启动本版本.bat").write_text("@echo off\n", encoding="utf-8")
        (self.project / "versions" / "v1.2.0" / "启动本版本.bat").write_text("@echo off\n", encoding="utf-8")
        (self.project / "current_version.txt").write_bytes(b"v1.1.0\n")
        shutil.copy2(real_version_dir / "设为当前稳定版.bat", self.project / "versions" / "v1.2.0" / "设为当前稳定版.bat")
        shutil.copy2(real_project_root / "切换稳定版.bat", self.project / "切换稳定版.bat")

    def run_bat(self, bat, *args):
        return subprocess.run(
            ["cmd.exe", "/d", "/c", str(bat), *args],
            cwd=bat.parent, capture_output=True, text=True, encoding="utf-8", errors="replace",
        )

    def test_set_stable_writes_utf8_without_bom_and_root_switches_back(self):
        res = self.run_bat(self.project / "versions" / "v1.2.0" / "设为当前稳定版.bat", "--yes")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        raw = (self.project / "current_version.txt").read_bytes()
        self.assertFalse(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw.decode("utf-8").strip(), "v1.2.0")

        back = self.run_bat(self.project / "切换稳定版.bat", "v1.1.0", "--yes")
        self.assertEqual(back.returncode, 0, back.stdout + back.stderr)
        raw_back = (self.project / "current_version.txt").read_bytes()
        self.assertFalse(raw_back.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw_back.decode("utf-8").strip(), "v1.1.0")

    def test_set_stable_blocks_when_runtime_lock_held(self):
        runtime = Runtime(self.project, self.project / "versions" / "v1.2.0", self.project / "shared_runtime", False)
        lock = RuntimeLock(runtime)
        lock.acquire()
        try:
            res = self.run_bat(self.project / "versions" / "v1.2.0" / "设为当前稳定版.bat", "--yes")
            self.assertNotEqual(res.returncode, 0)
            self.assertEqual((self.project / "current_version.txt").read_text(encoding="utf-8").strip(), "v1.1.0")
        finally:
            lock.close()

    def test_set_stable_blocks_when_state_is_deploying_or_clearing(self):
        save_json(self.project / "shared_runtime" / "data" / "state.json", {
            "schema_version": 1, "active": {"name": "Test", "mode": COPY, "phase": "deploying"},
        })
        res = self.run_bat(self.project / "versions" / "v1.2.0" / "设为当前稳定版.bat", "--yes")
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual((self.project / "current_version.txt").read_text(encoding="utf-8").strip(), "v1.1.0")


if __name__ == "__main__":
    unittest.main()
