"""逐行读取 Darner 日志，将已识别的记录汇总为中文体检报告。"""

import os
import re
import stat
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from fsops import ManagerError, checked_path, info, inside, linked


MISSING = "本次日志未检出"
MAX_LINE_BYTES = 64 * 1024
MAX_EXCERPTS = 3
LOG_DIRECTORY = Path("darner") / "logs"
LOG_NAME = re.compile(r"darner-play-.*\.log", re.IGNORECASE)
NAME_TIME = re.compile(r"darner-play-(\d{8})-(\d{6})-\d+\.log", re.IGNORECASE | re.ASCII)
ISO_TIME = r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|[+-]\d{2}:\d{2})"
RECORD = re.compile(
    rf"^(?:(?P<time>{ISO_TIME})\s+)?(?P<level>TRACE|DEBUG|INFO|WARN|ERROR|FATAL)\s+"
    r"(?P<module>darner(?:_[a-z0-9_]+)?(?:::[a-z0-9_]+)*):\s*(?P<message>.*)$", re.ASCII,
)
START_FPS = re.compile(r"(?:^|\s)--fps(?:=|\s+)['\"]?(\d{1,9}(?:\.\d{1,9})?)(?=$|[\s'\"])", re.ASCII)
HOST_FPS = re.compile(r"(\d{1,9}(?:\.\d{1,9})?)\s+fps,\s+(\d{1,9}(?:\.\d{1,9})?)\s+ms/frame\b", re.ASCII)
PRESENT_PACE = re.compile(
    r"presents shown at an even pace \([^)]*\) in the last (\d{1,9}) s: "
    r"(\d{1,12}) of (\d{1,12}) held back\b", re.ASCII,
)
FRAMEGEN = re.compile(r"\bframegen=(true|false)\b", re.ASCII)
DLSS_FG_SUPPORT = re.compile(r"\bDLSS Frame Generation is (not supported|supported)\b")
CONFIG_BUDGET = re.compile(r"\bvram_budget_mb=(\d{1,9})\b|\(DARNER_VRAM_BUDGET_MB\)\s+mb=(\d{1,9})\b", re.ASCII)
CARD_BUDGET = re.compile(r"\bcard's own:\s*budget\s+(\d{1,9})\s+MB\b", re.ASCII)
CARD_USE = re.compile(r",\s*in use\s+(\d{1,9})\s+MB\b", re.ASCII)
HISTORY_EVICTIONS = re.compile(r"\((\d{1,12}) evicted from history\)", re.ASCII)
ERROR_FIELD = re.compile(r"(?:^|\s)error=\S")
CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
ISSUE_LABELS = {"FATAL": "致命错误", "ERROR": "错误", "WARN": "警告", "error=": "附带错误字段"}


class AnalysisCancelled(Exception):
    """用户已取消本次体检。"""


def check_cancel(cancel):
    if cancel is not None and cancel.is_set():
        raise AnalysisCancelled


def latest_log(runtime, *, cancel=None):
    """按修改时间查找 Darner 日志。沙箱根目录也可直接放置测试日志。"""
    local, _ = runtime.external_roots()
    directory = local / LOG_DIRECTORY
    directories = (directory, runtime.root) if runtime.sandbox else (directory,)
    best_path = best_key = None
    for directory in directories:
        check_cancel(cancel)
        if runtime.sandbox and not inside(directory, runtime.root):
            continue
        try:
            entries = os.scandir(checked_path(directory))
        except (ManagerError, FileNotFoundError, NotADirectoryError):
            continue
        with entries:
            for entry in entries:
                check_cancel(cancel)
                if not LOG_NAME.fullmatch(entry.name):
                    continue
                path = Path(entry.path)
                status = info(path)
                if (status is None or linked(status) or not stat.S_ISREG(status.st_mode)
                        or (runtime.sandbox and status.st_nlink != 1)):
                    continue
                key = (status.st_mtime_ns, str(path).casefold())
                if best_key is None or key > best_key:
                    best_path, best_key = path, key
    check_cancel(cancel)
    return best_path


@dataclass
class Samples:
    count: int = 0
    minimum: float | int | None = None
    maximum: float | int | None = None

    def add(self, value):
        self.minimum = value if self.minimum is None else min(value, self.minimum)
        self.maximum = value if self.maximum is None else max(value, self.maximum)
        self.count += 1


@dataclass
class Diagnosis:
    path: Path
    size: int
    modified: datetime
    lines: int = 0
    bytes_read: int = 0
    replacement_lines: int = 0
    skipped_long_lines: int = 0
    records: int = 0
    first_time: datetime | None = None
    last_time: datetime | None = None
    timed_records: int = 0
    startup_fps: float | None = None
    host_fps: Samples = field(default_factory=Samples)
    host_frame_ms: Samples = field(default_factory=Samples)
    framegen_flag: str | None = None
    dlss_fg_support: str | None = None
    present_pace: tuple[int, int, int] | None = None
    config_budget: int | None = None
    card_budget: Samples = field(default_factory=Samples)
    card_use: Samples = field(default_factory=Samples)
    over_budget: int = 0
    history_evictions: Samples = field(default_factory=Samples)
    compile_policy: bool = False
    compile_memory_samples: int = 0
    issues: Counter = field(default_factory=Counter)
    excerpts: dict = field(default_factory=dict)
    memory_warning: bool = False

    def add_record(self, line):
        if line.startswith("# console="):
            if match := START_FPS.search(line):
                self.startup_fps = float(match[1])
            return
        record = RECORD.match(line)
        if record is None:
            return
        self.records += 1
        if timestamp := record["time"]:
            try:
                timestamp = datetime.fromisoformat(timestamp)
            except ValueError:
                pass
            else:
                if self.first_time is None:
                    self.first_time = timestamp
                self.last_time = timestamp
                self.timed_records += 1

        message = record["message"]
        module = record["module"]
        if module.startswith("darner_gpu::"):
            self.add_gpu_record(module, message)
        level = record["level"]
        if level not in ISSUE_LABELS and ERROR_FIELD.search(message):
            level = "error="
        if level in ISSUE_LABELS:
            self.issues[level] += 1
            if "内存资源不足" in message:
                self.memory_warning = True
            excerpts = self.excerpts.setdefault(level, [])
            if len(excerpts) < MAX_EXCERPTS:
                excerpt = CONTROL_CHARS.sub(" ", message[:240]).strip()
                if len(message) > 240:
                    excerpt += "…"
                if all((module, excerpt) != entry[1:] for entry in excerpts):
                    excerpts.append((self.lines, module, excerpt))

    def add_gpu_record(self, module, message):
        if module == "darner_gpu::host" and (match := HOST_FPS.match(message)):
            self.host_fps.add(float(match[1]))
            self.host_frame_ms.add(float(match[2]))
        if module == "darner_gpu::host::pace" and (match := PRESENT_PACE.match(message)):
            seconds, held, total = map(int, match.groups())
            if seconds > 0 and held <= total:
                self.present_pace = (seconds, held, total)
        if module == "darner_gpu::streamline":
            if match := FRAMEGEN.search(message):
                self.framegen_flag = match[1]
            if match := DLSS_FG_SUPPORT.search(message):
                self.dlss_fg_support = match[1]
        if "budget" in message or "DARNER_VRAM_BUDGET_MB" in message:
            if match := CONFIG_BUDGET.search(message):
                self.config_budget = int(match[1] or match[2])
            if match := CARD_BUDGET.search(message):
                budget = int(match[1])
                self.card_budget.add(budget)
                if usage := CARD_USE.match(message, match.end()):
                    used = int(usage[1])
                    self.card_use.add(used)
                    self.over_budget += used > budget
        if "evicted from history" in message and (match := HISTORY_EVICTIONS.search(message)):
            self.history_evictions.add(int(match[1]))
        if module == "darner_gpu::compilemem":
            if message.startswith("compile memory: a driver compile starts only while"):
                self.compile_policy = True
            if message.startswith("compile memory: process "):
                self.compile_memory_samples += 1


def analyze_log(path, *, cancel=None, progress=None, sandbox_root=None):
    """以打开时的文件大小为读取上限，避免活跃日志持续增长影响完成。"""
    check_cancel(cancel)
    if sandbox_root is not None and not inside(path, sandbox_root):
        raise ManagerError("沙箱自动体检只能读取隔离目录内的日志。")
    path = checked_path(path) if sandbox_root is not None else checked_path(Path(path).resolve(strict=True))
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ManagerError("请选择普通日志文件。")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        if sandbox_root is not None:
            current = checked_path(path).stat()
            if (current.st_nlink != 1 or opened.st_nlink != 1
                    or not os.path.samestat(before, opened) or not os.path.samestat(current, opened)):
                raise ManagerError("沙箱日志路径已变化或存在硬链接，请重新选择。")
        result = Diagnosis(path, opened.st_size, datetime.fromtimestamp(opened.st_mtime, timezone.utc))
        if progress is not None:
            progress(0, result.size)
        next_update = time.monotonic() + 0.1
        discarding = False
        while result.bytes_read < result.size:
            check_cancel(cancel)
            part = stream.readline(min(MAX_LINE_BYTES + 1, result.size - result.bytes_read))
            if not part:
                break
            result.bytes_read += len(part)
            if discarding:
                discarding = not part.endswith(b"\n")
            else:
                result.lines += 1
                if len(part) > MAX_LINE_BYTES:
                    result.skipped_long_lines += 1
                    discarding = not part.endswith(b"\n")
                else:
                    line = part.decode("utf-8", errors="replace").rstrip("\r\n")
                    if result.lines == 1:
                        line = line.removeprefix("\ufeff")
                    result.replacement_lines += "\ufffd" in line
                    result.add_record(line)
            if progress is not None and time.monotonic() >= next_update:
                progress(result.bytes_read, result.size)
                next_update = time.monotonic() + 0.1
        check_cancel(cancel)
        if progress is not None:
            progress(result.bytes_read, result.size)
    return result


def sample_range(samples, unit=""):
    if not samples.count:
        return MISSING
    low = f"{samples.minimum:,}"
    high = f"{samples.maximum:,}"
    values = low if low == high else f"{low}–{high}"
    return f"{values}{unit}（{samples.count:,} 条采样）"


def format_time(value, *, utc=False):
    if value is None:
        return MISSING
    if utc:
        return value.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    return value.strftime("%Y-%m-%d %H:%M:%S")


def render_report(result):
    file_time = None
    if match := NAME_TIME.fullmatch(result.path.name):
        try:
            file_time = datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S")
        except ValueError:
            pass
    duration = MISSING
    if result.timed_records >= 2 and result.last_time >= result.first_time:
        seconds = (result.last_time - result.first_time).total_seconds()
        duration = f"{seconds:,.3f} 秒"

    startup = MISSING if result.startup_fps is None else f"{result.startup_fps:g} FPS（--fps 启动参数）"
    fg = {"true": "true（日志标记为真）", "false": "false（日志标记为假）"}.get(result.framegen_flag, MISSING)
    support = {"supported": "支持", "not supported": "不支持"}.get(result.dlss_fg_support, MISSING)
    pace = MISSING
    if result.present_pace is not None:
        seconds, held, total = result.present_pace
        pace = f"最近记录的 {seconds} 秒窗口有 {total:,} 次呈现，其中 {held:,} 次被延后"
    config = MISSING if result.config_budget is None else f"{result.config_budget:,} MB"
    over_budget = MISSING
    if result.card_use.count:
        if result.over_budget:
            over_budget = f"{result.over_budget:,} / {result.card_use.count:,} 条采样超过同条记录的显卡预算"
        else:
            over_budget = f"{result.card_use.count:,} 条有占用与预算的采样均未超预算"
    policy = "检出驱动编译启动条件提示" if result.compile_policy else MISSING
    compile_samples = f"{result.compile_memory_samples:,} 条" if result.compile_memory_samples else MISSING

    lines = [
        "Darner 日志中文体检", "", "【日志基本信息】", f"文件：{result.path.name}",
        f"文件名时间：{format_time(file_time)}", f"文件修改时间：{format_time(result.modified, utc=True)}",
        f"首条日志时间：{format_time(result.first_time, utc=True)}", f"末条日志时间：{format_time(result.last_time, utc=True)}",
        f"文件大小：{result.size:,} 字节（{result.size / 1024 ** 2:.2f} MiB）",
        f"日志覆盖时长：{duration}", f"已扫描：{result.lines:,} 行",
    ]
    if result.size == 0:
        lines.append("文件为空。")
    elif not result.records:
        lines.append("未识别到 Darner 记录头，文件可能残缺或采用了其他格式。")
    if result.bytes_read < result.size:
        lines.append(f"读取提前结束，只统计已读取的 {result.bytes_read:,} 字节。")
    if result.replacement_lines:
        lines.append(f"含 UTF-8 替换字符：{result.replacement_lines:,} 行。")
    if result.skipped_long_lines:
        lines.append(f"跳过超过 {MAX_LINE_BYTES // 1024} KiB 的单行：{result.skipped_long_lines:,} 行。")

    lines.extend([
        "", "【帧率与插帧】", f"启动帧率设置：{startup}",
        f"主机 FPS 采样：{sample_range(result.host_fps, ' FPS')}",
        f"主机帧时采样：{sample_range(result.host_frame_ms, ' ms/帧')}",
        f"原生帧率：{MISSING}", f"DLSS 插帧支持：{support}", f"插帧标记：{fg}",
        f"插帧后输出帧率：{MISSING}", f"插帧倍率：{MISSING}", f"呈现节奏：{pace}",
        "", "【CPU/GPU 瓶颈线索】", f"同窗口 CPU/GPU 帧耗时：{MISSING}", f"瓶颈线索：{MISSING}",
        "", "【显存】", f"Darner 配置预算（最近记录）：{config}",
        f"显卡报告预算：{sample_range(result.card_budget, ' MB')}",
        f"显存占用：{sample_range(result.card_use, ' MB')}", f"超预算采样：{over_budget}",
        f"显存溢出事件数：{MISSING}", f"历史记录淘汰计数：{sample_range(result.history_evictions)}",
        "", "【着色器现场编译】", f"编译条件提示：{policy}", f"编译内存状态采样：{compile_samples}",
        f"现场编译次数：{MISSING}", f"现场编译耗时：{MISSING}",
        "", "【关键警告与错误】",
    ])
    for level, title in ISSUE_LABELS.items():
        count = result.issues[level]
        lines.append(f"{title}：{f'{count:,} 条' if count else MISSING}")
        lines.extend(f"  第 {number:,} 行 {module} · {message}" for number, module, message in result.excerpts.get(level, ()))
    if result.memory_warning:
        lines.append("检出“内存资源不足”告警，日志摘要无法确定是哪一类内存资源。")

    lines.extend(["", "【F1 设置参考】"])
    if result.over_budget:
        lines.append("• 可降低一级渲染分辨率，在同一场景复测显存占用与预算。")
    if result.host_fps.count:
        lines.append("• 可在同一场景分别关闭和开启 F1 插帧做对照，每次只改这一项。当前日志无法量化插帧收益。")
    if not (result.over_budget or result.host_fps.count):
        lines.append(f"{MISSING}可支撑 F1 调整的指标。")
    if result.memory_warning or result.history_evictions.count:
        lines.append("• 建议查看原始内存告警和淘汰记录，核对发生时间与现场表现。")
    return "\n".join(lines)
