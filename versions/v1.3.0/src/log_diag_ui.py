"""Darner 日志体检弹窗。Tk 控件只由主线程访问。"""

import queue
import multiprocessing
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from fsops import ManagerError
from log_diag import LOG_DIRECTORY, AnalysisCancelled, analyze_log, latest_log, render_report
from save_ui import BG, INK, center_window


def diagnose_worker(runtime, path, events, cancel):
    def post_progress(done, size):
        events.put(("progress", (done, size)))

    try:
        target = latest_log(runtime, cancel=cancel) if path is None else path
        if target is None:
            events.put(("missing", None))
            return
        events.put(("opened", target.name))
        result = analyze_log(
            target, cancel=cancel, progress=post_progress,
            sandbox_root=runtime.root if runtime.sandbox and path is None else None,
        )
        events.put(("done", (render_report(result), result.bytes_read == result.size)))
    except AnalysisCancelled:
        events.put(("cancelled", None))
    except ManagerError as error:
        events.put(("error", str(error)))
    except OSError:
        events.put(("error", "日志读取失败。请检查文件是否存在、是否可读，或重新选择。"))
    except Exception as error:
        events.put(("error", f"日志体检未完成（{type(error).__name__}）。"))



class LogDiagnosisDialog:
    def __init__(self, parent, runtime):
        self.parent = parent
        self.runtime = runtime
        self.events = multiprocessing.get_context("spawn").Queue()
        self.cancel_event = None
        self.worker = None
        self.poll_id = None
        self.summary = ""
        self.window = tk.Toplevel(parent, bg=BG)
        self.window.title("Darner 日志体检")
        self.window.transient(parent)
        self.window.geometry("760x560")
        self.window.minsize(540, 360)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(3, weight=1)
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        self.window.bind("<Escape>", lambda _: self.close())

        buttons = ttk.Frame(self.window)
        buttons.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))
        self.auto_button = ttk.Button(buttons, text="体检最新日志", command=self.start, style="Primary.TButton")
        self.auto_button.pack(side="left")
        self.select_button = ttk.Button(buttons, text="选择日志文件…", command=self.choose)
        self.select_button.pack(side="left", padx=8)
        self.cancel_button = ttk.Button(buttons, text="取消体检", command=self.cancel)
        self.cancel_button.pack(side="left")

        self.status = tk.StringVar()
        status = ttk.Label(self.window, textvariable=self.status, justify="left")
        status.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 6))
        status.bind("<Configure>", lambda event: status.configure(wraplength=event.width))
        self.progress = ttk.Progressbar(self.window, maximum=100)
        self.progress.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 10))

        content = ttk.Frame(self.window)
        content.grid(row=3, column=0, sticky="nsew", padx=16)
        content.rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)
        self.report = tk.Text(content, wrap="word", foreground=INK, relief="flat", padx=10, pady=8,
                              state="disabled")
        self.report.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(content, command=self.report.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.report.configure(yscrollcommand=scroll.set)

        actions = ttk.Frame(self.window)
        actions.grid(row=4, column=0, sticky="ew", padx=16, pady=14)
        self.copy_button = ttk.Button(actions, text="复制中文体检摘要", command=self.copy)
        self.copy_button.pack(side="left")
        ttk.Button(actions, text="关闭", command=self.close).pack(side="right")
        center_window(self.window, parent)
        self.start()

    def choose(self):
        initial = self.runtime.root if self.runtime.sandbox else self.runtime.external_roots()[0] / LOG_DIRECTORY
        path = filedialog.askopenfilename(
            parent=self.window, title="选择要体检的日志文件", initialdir=str(initial),
            filetypes=[("日志文件", "*.log *.txt"), ("所有文件", "*.*")],
        )
        if path:
            self.start(Path(path))

    def start(self, path=None):
        if self.cancel_event is not None:
            return
        runtime, events = self.runtime, self.events
        cancel = self.cancel_event = multiprocessing.get_context("spawn").Event()
        self.show_report("")
        self.auto_button.state(["disabled"])
        self.select_button.state(["disabled"])
        self.cancel_button.state(["!disabled"])
        self.progress.configure(mode="indeterminate", value=0)
        self.progress.start(15)
        self.status.set("正在查找最新 Darner 日志…" if path is None else "正在打开所选日志…")

        self.worker = multiprocessing.get_context("spawn").Process(
            target=diagnose_worker, args=(runtime, path, events, cancel), daemon=True)
        self.worker.start()
        self.poll_id = self.window.after(75, self.poll)

    def poll(self):
        self.poll_id = None
        while True:
            try:
                kind, value = self.events.get_nowait()
            except queue.Empty:
                if self.worker is not None and not self.worker.is_alive():
                    self.finish("error", "日志读取进程已退出，请重新体检。")
                    return
                self.poll_id = self.window.after(75, self.poll)
                return
            if kind == "opened":
                if not self.cancel_event.is_set():
                    self.status.set(f"正在体检 {value}…")
            elif kind == "progress":
                done, size = value
                self.progress.stop()
                self.progress.configure(mode="determinate", value=100 * done / size if size else 0)
            else:
                self.finish(kind, value)
                return

    def finish(self, kind, value):
        self.stop_worker()
        cancelled = self.cancel_event.is_set() or kind == "cancelled"
        self.cancel_event = None
        self.progress.stop()
        self.progress.configure(mode="determinate")
        self.auto_button.state(["!disabled"])
        self.select_button.state(["!disabled"])
        self.cancel_button.state(["disabled"])
        if cancelled:
            self.progress.configure(value=0)
            self.status.set("已取消，本次体检未完成。")
        elif kind == "done":
            summary, complete = value
            if complete:
                self.progress.configure(value=100)
            self.show_report(summary)
            self.status.set("体检完成。" if complete else "文件读取提前结束，已生成可用部分的报告。")
        elif kind == "missing":
            self.status.set("未找到 Darner 日志，请手动选择文件。")
        else:
            self.status.set(value)

    def show_report(self, text):
        self.summary = text
        self.copy_button.state(["!disabled" if text else "disabled"])
        self.report.configure(state="normal")
        self.report.delete("1.0", "end")
        self.report.insert("1.0", text)
        self.report.configure(state="disabled")

    def copy(self):
        if self.summary:
            try:
                self.parent.clipboard_clear()
                self.parent.clipboard_append(self.summary)
            except tk.TclError:
                self.status.set("无法访问剪贴板，请稍后重试。")
            else:
                self.status.set("已复制中文体检摘要。")

    def stop_worker(self):
        if self.worker is not None:
            if self.worker.is_alive():
                self.worker.terminate()
            self.worker.join(timeout=0.2)
            self.worker = None

    def cancel(self):
        if self.cancel_event is not None:
            self.cancel_event.set()
            self.stop_worker()
            if self.poll_id is not None:
                self.window.after_cancel(self.poll_id)
                self.poll_id = None
            self.finish("cancelled", None)
            # 被终止的生产者可能留下不完整队列帧，重新创建通信队列。
            self.events.close()
            self.events = multiprocessing.get_context("spawn").Queue()

    def close(self):
        self.cancel()
        self.stop_worker()
        if self.poll_id is not None:
            self.window.after_cancel(self.poll_id)
        self.events.close()
        self.window.destroy()
