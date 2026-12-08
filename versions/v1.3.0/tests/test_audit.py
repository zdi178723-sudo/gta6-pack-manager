"""审计回归。所有磁盘写入均位于测试临时目录。"""

import os
import queue
import multiprocessing
import time
import shutil
import sys
import tkinter as tk
import stat
import unittest
import importlib.util
from pathlib import Path
from unittest.mock import Mock, patch

import test_saves
import test_manager
import test_presets
from fsops import ManagerError
from manager import PackManager
from runtime import save_json, load_json
from saves import SaveSource, scan_title_directory, copy_excluded_items
from presets import read_settings
from save_ui import SaveSyncDialog, wait_modal
from log_diag_ui import LogDiagnosisDialog, diagnose_worker
from ui import App

TITLE = test_saves.TITLE


def blocked_reader():
    time.sleep(60)


class SaveAuditTest(unittest.TestCase):
    setUp = test_saves.SaveWorkflowTest.setUp
    data = test_saves.SaveWorkflowTest.data
    change = data

    def plan(self):
        self.data("central", b"incoming")
        target = self.data("darner", b"original")
        store = self.manager.save_store()
        sources = store.sources(self.manager.config)
        return store, store.preview(sources["central"], sources["darner"], TITLE), target

    def journal(self, store, target, *, new=True):
        old = target.parent / ".save-old-abc"
        stage = target.parent / ".save-stage-abc"
        target.rename(old)
        stage.mkdir()
        (stage / "container.index").write_bytes(b"incoming")
        record = {"schema_version": 1, "tx": "abc", "phase": "swapping",
                  "target_dir": str(target), "stage_dir": str(stage), "old_dir": str(old)}
        if new:
            record.update(source_id="darner", title=TITLE, new_digest=scan_title_directory(stage, TITLE).digest,
                          old_digest=scan_title_directory(old, TITLE).digest,
                          stage_identity=list(store._identity(stage)))
        save_json(store.journal_path, record)
        return old, stage

    def test_p0_01_late_target_write_is_preserved(self):
        store, plan, target = self.plan()
        original_backup = store.backup

        def backup(*args, **kwargs):
            result = original_backup(*args, **kwargs)
            (target / "container.index").write_bytes(b"late progress")
            return result

        with patch.object(store, "backup", side_effect=backup), self.assertRaises(ManagerError):
            store.sync(plan)
        self.assertEqual((target / "container.index").read_bytes(), b"late progress")
        store.recover()
        self.assertFalse(store.journal_path.exists())

    def test_p0_01_committed_old_tree_retained_for_open_writers(self):
        store, plan, target = self.plan()
        store.sync(plan)
        old = list(target.parent.glob(".save-old-*"))
        self.assertEqual(len(old), 1)
        self.assertEqual((old[0] / "container.index").read_bytes(), b"original")

    def test_p0_02_enumeration_errors_fail_closed(self):
        store, plan, target = self.plan()

        def failed_walk(*args, **kwargs):
            kwargs["onerror"](PermissionError("locked child"))
            yield

        with patch("saves.os.walk", side_effect=failed_walk):
            with self.assertRaises(PermissionError):
                scan_title_directory(target, TITLE)
            with self.assertRaises(PermissionError):
                copy_excluded_items(target, target.parent / "stage")

    def test_p0_03_recreated_target_keeps_both_trees_and_journal(self):
        store, plan, target = self.plan()
        old, stage = self.journal(store, target)
        target.mkdir()
        with self.assertRaises(ManagerError):
            store.recover()
        self.assertTrue(old.exists() and stage.exists() and store.journal_path.exists())

    def test_p0_03_committed_target_recovery_retains_original(self):
        store, plan, target = self.plan()
        old, stage = self.journal(store, target)
        stage.rename(target)
        store.recover()
        self.assertEqual((target / "container.index").read_bytes(), b"incoming")
        self.assertEqual((old / "container.index").read_bytes(), b"original")
        self.assertFalse(store.journal_path.exists())

    def test_p0_04_journal_cannot_delete_unregistered_tree(self):
        store, plan, target = self.plan()
        other = self.runtime.root / "unregistered" / TITLE
        other.mkdir(parents=True)
        (other / "container.index").write_bytes(b"sentinel")
        old, stage = self.journal(store, other)
        with self.assertRaises(ManagerError):
            store.recover()
        self.assertTrue(old.exists() and stage.exists())

    def test_p0_05_recovery_lock_blocks_new_transaction(self):
        store, plan, target = self.plan()
        old, stage = self.journal(store, target)
        before = store.journal_path.read_bytes()
        with patch.object(Path, "rename", side_effect=PermissionError("WinError 32")):
            with self.assertRaises(ManagerError):
                store.sync(plan)
        self.assertEqual(store.journal_path.read_bytes(), before)
        self.assertTrue(old.exists())
        store.recover()
        self.assertEqual((target / "container.index").read_bytes(), b"original")

    def test_p0_06_clock_rollback_retains_new_backup(self):
        store, plan, target = self.plan()
        with patch("saves.time.time", return_value=2000000000):
            for _ in range(20):
                store.backup(plan.target, TITLE)
        (target / "container.index").write_bytes(b"unique newest")
        with patch("saves.time.time", return_value=1000000000):
            snap = store.backup(plan.target, TITLE)
        self.assertTrue(snap.path.is_dir())
        self.assertEqual(store.snapshots()[0].id, snap.id)

    def test_p0_07_corrupt_snapshot_is_rejected_before_target_changes(self):
        store, plan, target = self.plan()
        snap = store.backup(plan.source, TITLE)
        (snap.path / "files/container.index").write_bytes(b"damaged")
        with self.assertRaises(ManagerError):
            store.restore(snap.id, plan.target)
        self.assertEqual((target / "container.index").read_bytes(), b"original")

    def test_p0_10_bound_title_cannot_target_other_title(self):
        store, plan, target = self.plan()
        custom = SaveSource("custom:test", "bound", target.parent, title_id="12345678", custom=True)
        with self.assertRaises(ManagerError):
            store.preview(plan.source, custom, TITLE)
        self.assertEqual((target / "container.index").read_bytes(), b"original")

    def test_p1_01_loaded_external_custom_root_never_scanned(self):
        outside = self.runtime.project / "outside"
        outside.mkdir()
        self.manager.config["custom_save_roots"] = [{"id": "custom:x", "path": str(outside)}]
        dashboard = self.manager.save_dashboard(self.entry)
        self.assertTrue(next(s for s in dashboard["sources"] if s["id"] == "custom:x")["error"])

    def test_p1_02_manual_log_selection_is_explicit_supported_import(self):
        path = self.runtime.project / "selected.log"
        path.write_bytes(b"INFO darner_gpu::host: 60 fps, 16 ms/frame\n")
        events = queue.Queue()
        with patch("log_diag_ui.analyze_log", return_value=Mock(bytes_read=1, size=1)) as analyze, patch(
                "log_diag_ui.render_report", return_value="report"):
            diagnose_worker(self.runtime, path, events, Mock(is_set=lambda: False))
        self.assertIsNone(analyze.call_args.kwargs["sandbox_root"])

    def test_p1_04_bad_active_shape_reports_manager_error(self):
        save_json(self.manager.state_path, {"active": {"mode": "independent_copy", "added_files": None}})
        with self.assertRaisesRegex(ManagerError, "added_files"):
            PackManager(self.runtime, running=set)

    def test_p1_04_invalid_schema_and_required_reader_rejected(self):
        for record in ({"schema_version": "1"}, {"minimum_reader_version": 2}):
            save_json(self.manager.config_path, record)
            with self.assertRaises(ManagerError):
                PackManager(self.runtime, running=set)

    def test_p1_05_dashboard_runs_as_background_job(self):
        dialog = SaveSyncDialog.__new__(SaveSyncDialog)
        dialog.app = Mock(busy=False)
        dialog.manager = Mock()
        dialog.entry = self.entry
        dialog.window = Mock()
        dialog.refresh()
        dialog.manager.save_dashboard.assert_not_called()
        args = dialog.app.work.call_args.args
        args[1]()
        dialog.manager.save_dashboard.assert_called_once_with(self.entry)

    def test_p1_05_real_tk_panel_completes_background_dashboard(self):
        scripts = self.runtime.root / "tk"
        shutil.copytree(Path(sys.base_prefix) / "tcl", scripts)
        with patch.dict(os.environ, {"TCL_LIBRARY": str(scripts / "tcl8.6"),
                                    "TK_LIBRARY": str(scripts / "tk8.6")}):
            root = tk.Tk()
        root.withdraw()
        errors = []
        root.report_callback_exception = lambda *args: errors.append(args)
        try:
            app = App(root, self.manager)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                root.update()
                if self.manager.state_path.exists() and not app.busy:
                    break
                time.sleep(0.01)
            with patch("save_ui.wait_modal"):
                dialog = SaveSyncDialog(root, app, self.entry)
            while dialog.dashboard is None and time.monotonic() < deadline:
                root.update()
                time.sleep(0.01)
            self.assertIsNotNone(dialog.dashboard)
            self.assertFalse(app.busy)
            dialog.close()
            self.assertEqual(errors, [])
        finally:
            root.destroy()

    def test_p1_06_nested_modal_restores_previous_grab_on_exception(self):
        parent, window, previous = Mock(), Mock(), Mock()
        parent.grab_current.return_value = previous
        parent.wait_window.side_effect = RuntimeError("closed")
        with self.assertRaises(RuntimeError):
            wait_modal(parent, window)
        previous.grab_set.assert_called_once()

    def test_p1_07_close_terminates_blocked_worker(self):
        dialog = LogDiagnosisDialog.__new__(LogDiagnosisDialog)
        worker = dialog.worker = Mock()
        dialog.cancel_event = None
        dialog.poll_id = None
        dialog.events = Mock()
        dialog.window = Mock()
        dialog.close()
        worker.terminate.assert_called_once()
        worker.join.assert_called_once_with(timeout=0.2)
        dialog.window.destroy.assert_called_once()

    def test_p1_07_real_process_is_reaped(self):
        dialog = LogDiagnosisDialog.__new__(LogDiagnosisDialog)
        worker = multiprocessing.get_context("spawn").Process(target=blocked_reader)
        worker.start()
        self.addCleanup(lambda: worker.kill() if worker.is_alive() else None)
        dialog.worker = worker
        dialog.stop_worker()
        self.assertFalse(worker.is_alive())

    def test_p1_07_spawned_log_reader_reports_result(self):
        path = self.runtime.root / "sample.log"
        path.write_bytes(b"INFO darner_gpu::host: 60 fps, 16 ms/frame\n")
        context = multiprocessing.get_context("spawn")
        events = context.Queue()
        self.addCleanup(events.close)
        worker = context.Process(target=diagnose_worker, args=(self.runtime, path, events, context.Event()))
        worker.start()
        self.addCleanup(lambda: worker.kill() if worker.is_alive() else None)
        terminal = None
        while terminal is None:
            kind, value = events.get(timeout=10)
            if kind in {"done", "error"}:
                terminal = kind
        worker.join(timeout=2)
        self.assertEqual(terminal, "done")
        self.assertEqual(worker.exitcode, 0)

    def test_p2_01_conflict_dialog_asks_for_explicit_branch(self):
        dialog = SaveSyncDialog.__new__(SaveSyncDialog)
        dialog.window = Mock()
        dialog.app = Mock()
        dialog.manager = Mock()
        dialog.task = Mock()
        view = {"conflict": True}
        with patch("save_ui.LaunchSaveDialog", return_value=Mock(decisions=[(view, "take")])) as ask:
            dialog.confirm_sync(view)
        ask.assert_called_once()
        dialog.task.call_args.args[0]()
        dialog.manager.save_apply.assert_called_once_with(view, "take")

    def test_p2_02_pending_session_archives_even_after_child_consumed(self):
        app = App.__new__(App)
        app.manager = Mock(child=None, save_session={"pending": True})
        app.events = queue.Queue()
        app.busy = False
        app.work = Mock()
        app.root = Mock()
        app.poll()
        app.work.assert_called_once_with("正在检查退出后存档归档", app.manager.finish_save_session)

    def test_p2_04_unpublished_snapshot_is_hidden(self):
        store, plan, target = self.plan()
        snap = store.backup(plan.source, TITLE)
        snap.path.rename(snap.path.parent / (".staging-" + snap.id))
        self.assertEqual(store.snapshots(), [])

    def test_p1_08_readonly_json_updates_and_restores_attribute(self):
        path = self.manager.config_path
        save_json(path, {"value": 1})
        path.chmod(stat.S_IREAD)
        self.addCleanup(lambda: path.chmod(stat.S_IWRITE) if path.exists() else None)
        save_json(path, {"value": 2})
        self.assertEqual(load_json(path, {})["value"], 2)
        self.assertFalse(path.stat().st_mode & stat.S_IWRITE)


class OverlayAuditTest(unittest.TestCase):
    setUp = test_manager.WorkspaceTest.setUp
    write = staticmethod(test_manager.WorkspaceTest.write)
    new_manager = test_manager.WorkspaceTest.new_manager
    switch = test_manager.WorkspaceTest.switch

    def deploy(self):
        source = self.base / "patch"
        self.write(source / "added.dll", b"new")
        self.write(source / "original.dll", b"patch")
        self.write(self.game / "original.dll", b"original")
        self.switch(source)

    def test_p0_08_third_party_file_preserved_before_any_clear(self):
        self.deploy()
        self.write(self.game / "added.dll", b"official update")
        with self.assertRaisesRegex(ManagerError, "修改"):
            self.manager.restore()
        self.assertEqual((self.game / "added.dll").read_bytes(), b"official update")
        self.assertEqual((self.game / "original.dll").read_bytes(), b"patch")

    def test_p0_09_corrupt_original_backup_blocks_all_clear(self):
        self.deploy()
        backup = self.runtime.backups / self.manager.active["backup_files"]["original.dll"]
        backup.write_bytes(b"truncated")
        with self.assertRaisesRegex(ManagerError, "摘要"):
            self.manager.restore()
        self.assertTrue((self.game / "added.dll").exists())
        self.assertEqual((self.game / "original.dll").read_bytes(), b"patch")

    @unittest.skipUnless(os.name == "nt", "NTFS streams")
    def test_p0_09_corrupt_backup_alternate_stream_blocks_clear(self):
        source = self.base / "patch"
        self.write(source / "original.dll", b"patch")
        original = self.write(self.game / "original.dll", b"original")
        Path(str(original) + ":audit").write_bytes(b"original stream")
        self.switch(source)
        backup = self.runtime.backups / self.manager.active["backup_files"]["original.dll"]
        Path(str(backup) + ":audit").write_bytes(b"damaged stream")
        with self.assertRaisesRegex(ManagerError, "摘要"):
            self.manager.restore()


class PresetAuditTest(unittest.TestCase):
    setUp = test_presets.PresetTest.setUp
    saved = test_presets.PresetTest.saved

    def test_p1_03_hardlinked_settings_rejected(self):
        alias = self.runtime.root / "alias.txt"
        os.link(self.store.settings, alias)
        with self.assertRaisesRegex(ManagerError, "硬链接"):
            self.store.save("unsafe")

    def test_p1_03_open_identity_changed_rejected(self):
        with patch("presets.os.path.samestat", return_value=False), self.assertRaises(ManagerError):
            read_settings(self.store.settings)

    def test_p0_06_preset_clock_rollback_keeps_previous(self):
        plan = self.saved()
        with patch("presets.time.time_ns", return_value=2000000000000000000):
            self.store.apply(plan)
        self.store.settings.write_bytes(test_presets.CHANGED)
        with patch("presets.time.time_ns", return_value=1000000000000000000):
            backup = self.store.apply(self.store.preview("流畅档"))
        self.assertEqual(self.store.backup_files()[0], backup)

    def test_p2_03_case_only_rename(self):
        self.store.save("画质 HDR")
        self.store.rename("画质 HDR", "画质 hdr")
        self.assertIn("画质 hdr", self.store.names())


class BuildAuditTest(unittest.TestCase):
    def test_tk_preflight_failure_blocks_publication(self):
        path = Path(__file__).resolve().parents[1] / "build_tools/build.py"
        spec = importlib.util.spec_from_file_location("audit_build", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        with patch.object(module.shutil, "copytree"), patch.object(
                module.subprocess, "run", side_effect=RuntimeError("Tk unavailable")):
            with self.assertRaisesRegex(RuntimeError, "Tk unavailable"):
                module.prepare_tk(Path("unused"), {})
