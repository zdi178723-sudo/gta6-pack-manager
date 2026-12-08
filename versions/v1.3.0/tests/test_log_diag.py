"""Darner 日志的真实格式片段、流式读取及定位边界。"""

import itertools
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from fsops import ManagerError
from log_diag import MAX_LINE_BYTES, MISSING, AnalysisCancelled, analyze_log, latest_log, render_report
from runtime import VERSION, Runtime


HOST_SAMPLE = b"2026-12-02T17:03:16.407192Z  INFO darner_gpu::host: 481.8 fps, 2.1 ms/frame\n"
WARNING = "2026-12-02T17:03:17.000001Z  WARN darner_hle::modules::xmem: error=内存资源不足，无法处理此命令。"


class LogDiagnosisTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.version = self.root / "versions" / VERSION
        self.runtime = Runtime(self.root, self.version, self.version / "_sandbox_runtime", True)

    def log(self, data=b"", name="darner-play-20261202-170315-21480.log", directory=None):
        file = (directory or self.root) / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(data)
        return file

    def test_verified_fields_and_independent_unknown_metrics(self):
        lines = [
            "\ufeff# console=series-x build=release --fps 1000",
            "2026-12-02T17:03:16.407192Z  INFO darner_gpu::streamline: DLSS Frame Generation is supported",
            "INFO darner_gpu::streamline: dlss=true framegen=true mfg_loaded=true",
            HOST_SAMPLE.decode().rstrip(),
            "INFO darner_gpu::host: 444.6 fps, 2.2 ms/frame (0.2 polls/frame)",
            "INFO darner_gpu::host::pace: presents shown at an even pace (DARNER_PRESENT_PACE=0: as they come) "
            "in the last 5 s: 0 of 2653 held back, 0.0 ms each in the mean",
            "INFO darner_gpu::host: card's own: budget 11175 MB, in use 103 MB",
            "INFO darner_gpu::host: card's own: budget 11175 MB, in use 11200 MB",
            "INFO darner_gpu::host: set budget (DARNER_VRAM_BUDGET_MB) mb=10240",
            "INFO darner_gpu::host: buffer limits vram_budget_mb=10240",
            "INFO darner_gpu::host: texture views (0 evicted from history), 8 items",
            "INFO darner_gpu::host: texture views (53988 evicted from history), 8 items",
            "INFO darner_gpu::host: CPU-mapped VRAM 0 (0 MB), other 0 (0 MB)",
            "INFO darner_gpu::compilemem: compile memory: a driver compile starts only while the PC has memory",
            "INFO darner_gpu::compilemem: compile memory: process 24514 MB private, 19081 MB in memory",
            "INFO darner_gpu::host: crash tracing on",
            "INFO darner_gpu::pipeline: converter error=shader conversion failed",
            WARNING,
            "2026-12-02T17:03:18.407192Z  ERROR darner_gpu::pipeline::refused: error=failed",
        ]
        result = analyze_log(self.log("\n".join(lines).encode()))
        self.assertEqual(result.lines, len(lines))
        self.assertEqual(result.host_fps.count, 2)
        self.assertEqual((result.host_fps.minimum, result.host_fps.maximum), (444.6, 481.8))
        self.assertEqual(result.present_pace, (5, 0, 2653))
        self.assertEqual(result.config_budget, 10240)
        self.assertEqual((result.card_use.minimum, result.card_use.maximum), (103, 11200))
        self.assertEqual((result.card_use.count, result.over_budget), (2, 1))
        self.assertEqual(result.history_evictions.maximum, 53988)
        self.assertEqual(result.issues, {"WARN": 1, "ERROR": 1, "error=": 1})
        self.assertEqual(result.compile_memory_samples, 1)
        report = render_report(result)
        for phrase in ("文件名时间：2026-12-02 17:03:15", "日志覆盖时长：2.000 秒", "启动帧率设置：1000 FPS",
                       "DLSS 插帧支持：支持", "插帧标记：true", "超预算采样：1 / 2", "降低一级渲染分辨率",
                       "关闭和开启 F1 插帧做对照", "内存资源不足", "状态采样：1 条"):
            self.assertIn(phrase, report)
        for label in ("原生帧率", "插帧后输出帧率", "瓶颈线索", "显存溢出事件数", "现场编译次数", "现场编译耗时"):
            self.assertIn(f"{label}：{MISSING}", report)

    def test_empty_and_partial_logs_degrade_field_by_field(self):
        empty = analyze_log(self.log(name="empty.txt"))
        self.assertEqual((empty.size, empty.lines, empty.bytes_read), (0, 0, 0))
        self.assertIn("文件为空", render_report(empty))
        part = analyze_log(self.log(b"2026-12-02T17:03:16Z INFO darner_gpu::host: card's own: budget 11175 MB, in use"))
        report = render_report(part)
        self.assertIn("显卡报告预算：11,175 MB", report)
        self.assertIn(f"显存占用：{MISSING}", report)
        self.assertIn(f"日志覆盖时长：{MISSING}", report)
        self.assertIn(f"主机 FPS 采样：{MISSING}", report)

    def test_unknown_formats_and_invalid_filename_time(self):
        result = analyze_log(self.log(
            b"[future] darner host native=999 fps; GPU bound; VRAM overflow; compiled 99 shaders in 2 ms\n"
            b"other app: WARN error=none 2026-12-02T17:03:16Z\n"
            b"WARN some_other_app: ignored\n"
            b"INFO darner_gpu::host: future fields output_fps=90 CPU_ms=4 GPU_ms=8\n",
            "darner-play-20260230-250101-123.log",
        ))
        self.assertEqual(result.records, 1)
        self.assertFalse(result.issues)
        report = render_report(result)
        for label in ("文件名时间", "首条日志时间", "主机 FPS 采样", "插帧后输出帧率", "警告"):
            self.assertIn(f"{label}：{MISSING}", report)
        self.assertIn(f"{MISSING}可支撑 F1 调整的指标", report)

    def test_non_utf8_and_recovery_on_following_lines(self):
        result = analyze_log(self.log(b"\xff\xfe\nWARN darner_gpu::host: bad byte \xff\r\n" + HOST_SAMPLE))
        self.assertEqual(result.replacement_lines, 2)
        self.assertEqual(result.host_fps.count, 1)
        self.assertIn("bad byte \ufffd", render_report(result))

    def test_large_log_uses_only_bounded_reads_and_excerpts(self):
        path = self.log()
        block = b"".join(HOST_SAMPLE + b"WARN darner_gpu::host: " + tag + b"x" * 1000 + b"\n"
                         for tag in (b"a", b"a", b"b", b"c", b"d", b"a", b"b", b"c")) * 16
        repetitions = 310
        with path.open("wb") as stream:
            for _ in range(repetitions):
                stream.write(block)
        self.assertGreater(path.stat().st_size, 37 * 1024 ** 2)
        original_open = Path.open
        case = self

        class BoundedReader:
            def __init__(self, file):
                self.file = file

            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.file.close()

            def fileno(self):
                return self.file.fileno()

            def readline(self, limit):
                case.assertGreater(limit, 0)
                case.assertLessEqual(limit, MAX_LINE_BYTES + 1)
                return self.file.readline(limit)

        def bounded_open(file, mode):
            self.assertEqual(mode, "rb")
            return BoundedReader(original_open(file, mode))

        updates = []
        with patch.object(Path, "open", bounded_open):
            result = analyze_log(path, progress=lambda done, size: updates.append((done, size)))
        count = repetitions * 128
        self.assertEqual(result.lines, count * 2)
        self.assertEqual(result.host_fps.count, count)
        self.assertEqual(result.issues["WARN"], count)
        self.assertEqual([text[0] for _, _, text in result.excerpts["WARN"]], ["a", "b", "c"])
        self.assertEqual(updates[0], (0, result.size))
        self.assertEqual(updates[-1], (result.size, result.size))
        self.assertEqual(updates, sorted(updates))

    def test_an_oversized_line_is_skipped_without_resuming_inside_it(self):
        fragment = b"INFO darner_gpu::host: 999.9 fps, 1.0 ms/frame "
        fragment = fragment.ljust(MAX_LINE_BYTES + 1, b"x")
        result = analyze_log(self.log(fragment + HOST_SAMPLE + HOST_SAMPLE))
        self.assertEqual((result.lines, result.skipped_long_lines, result.host_fps.count), (2, 1, 1))
        self.assertEqual(result.host_fps.maximum, 481.8)

    def test_cancel_during_scanning(self):
        path = self.log(HOST_SAMPLE * 20)
        cancelled = threading.Event()
        updates = []

        def progress(done, size):
            updates.append((done, size))
            if done:
                cancelled.set()

        with patch("log_diag.time.monotonic", side_effect=itertools.count()):
            with self.assertRaises(AnalysisCancelled):
                analyze_log(path, cancel=cancelled, progress=progress)
        self.assertGreater(updates[-1][0], 0)
        self.assertLess(updates[-1][0], updates[-1][1])

    def test_live_append_is_deferred_to_next_read(self):
        path = self.log(HOST_SAMPLE)

        def append_if_start(done, _size):
            if not done:
                with path.open("ab") as stream:
                    stream.write(HOST_SAMPLE)

        self.assertEqual(analyze_log(path, progress=append_if_start).host_fps.count, 1)
        self.assertEqual(analyze_log(path).host_fps.count, 2)

    def test_discovery_uses_mtime_and_sandbox_roots_only(self):
        local, _ = self.runtime.external_roots()
        logs = local / "darner" / "logs"
        host = self.root / "host"
        outside = self.log(HOST_SAMPLE, directory=host / "darner" / "logs")
        with patch.dict(os.environ, {"LOCALAPPDATA": str(host)}):
            self.assertIsNone(latest_log(self.runtime))
            ordinary = Runtime(self.root, self.version, self.root / "shared_runtime", False)
            self.assertEqual(latest_log(ordinary), outside)
            named_newer = self.log(b"", "darner-play-20261203-000000-1.log", logs)
            edited_later = self.log(HOST_SAMPLE, "darner-play-20261201-000000-1.log", self.runtime.root)
            self.log(b"", "not-darner.log", logs)
            os.utime(named_newer, (1_800_000_000, 1_800_000_000))
            os.utime(edited_later, (1_800_000_001, 1_800_000_001))
            self.assertEqual(latest_log(self.runtime), edited_later)
            self.assertEqual(analyze_log(edited_later, sandbox_root=self.runtime.root).records, 1)
            with self.assertRaises(ManagerError):
                analyze_log(outside, sandbox_root=self.runtime.root)
            self.assertEqual(analyze_log(outside).records, 1)

    def test_sandbox_auto_rejects_hard_link_to_outside_file(self):
        outside = self.log(HOST_SAMPLE)
        self.runtime.root.mkdir(parents=True)
        alias = self.runtime.root / outside.name
        os.link(outside, alias)
        self.assertIsNone(latest_log(self.runtime))
        with self.assertRaisesRegex(ManagerError, "硬链接"):
            analyze_log(alias, sandbox_root=self.runtime.root)

    @unittest.skipUnless(os.name == "nt", "Windows junction")
    def test_sandbox_auto_skips_a_junction_to_host_logs(self):
        local, _ = self.runtime.external_roots()
        host_log = self.log(HOST_SAMPLE, directory=self.root / "host_logs")
        directory = local / "darner" / "logs"
        directory.parent.mkdir(parents=True)
        subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(directory), str(host_log.parent)],
                       check=True, capture_output=True)
        self.addCleanup(directory.rmdir)
        self.assertIsNone(latest_log(self.runtime))
        with self.assertRaises(ManagerError):
            analyze_log(directory / host_log.name, sandbox_root=self.runtime.root)


if __name__ == "__main__":
    unittest.main()
