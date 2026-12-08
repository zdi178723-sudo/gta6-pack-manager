"""简体中文 Tk 桌面界面。"""

import queue
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from fsops import ManagerError, checked_path, inside
from log_diag_ui import LogDiagnosisDialog
from packs import BUILD_WARNING, DEPLOYMENT_PREFERENCES, MODES, MOUNT, OVERLAY
from processes import ARGUMENT_MODES, GIB, preparation_for
from runtime import VERSION
from save_ui import LaunchSaveDialog, SaveSyncDialog, wait_modal
from preset_ui import PresetDialog

BG = "#eef2f7"
PAPER = "#ffffff"
INK = "#182635"
MUTED = "#52647a"
BLUE = "#135dc6"
LINE = "#d9e3ed"
RED = "#a52733"
FONT = "Microsoft YaHei UI"


def error_text(error):
    if isinstance(error, ManagerError):
        return str(error)
    if isinstance(error, OSError):
        number = getattr(error, "winerror", None) or error.errno
        details = f"（系统错误 {number}）" if number is not None else ""
        path = f"\n涉及路径 {error.filename}" if error.filename else ""
        if number in {5, 13, 32, 33}:
            return "文件可能被占用或没有写入权限，请关闭相关程序并检查目录权限。" + details + path
        if number in {28, 112}:
            return "磁盘可用空间不足，请释放空间后重试。" + details + path
        return "文件或程序操作失败，请检查路径、磁盘及运行环境。" + details + path
    return f"操作未完成。请检查转译包和运行数据（{type(error).__name__}）。"


def styles(root):
    root.configure(bg=BG)
    root.option_add("*Font", (FONT, 10))
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TFrame", background=BG)
    style.configure("Paper.TFrame", background=PAPER)
    style.configure("TLabel", background=BG, foreground=INK)
    style.configure("Subtitle.TLabel", background=BG, foreground=MUTED, font=(FONT, 10))
    style.configure("Title.TLabel", background=BG, foreground=INK, font=(FONT, 22, "bold"))
    style.configure("Paper.TLabel", background=PAPER, foreground=INK)
    style.configure("Muted.TLabel", background=PAPER, foreground=MUTED)
    style.configure("Section.TLabel", background=PAPER, foreground=INK, font=(FONT, 11, "bold"))
    style.configure("Status.TLabel", background=PAPER, foreground=BLUE, font=(FONT, 10, "bold"))
    style.configure("Warning.TLabel", background=PAPER, foreground=RED, font=(FONT, 10, "bold"))
    style.configure("Paper.TCheckbutton", background=PAPER, foreground=INK, padding=3)
    style.configure("TButton", background=PAPER, foreground=INK, bordercolor=LINE, padding=(10, 6))
    style.map("TButton", background=[("active", "#eaf2fc")], foreground=[("disabled", "#77879a")])
    style.configure("Action.TButton", font=(FONT, 10, "bold"), padding=(12, 10))
    style.configure("Action.TMenubutton", font=(FONT, 10, "bold"), background=PAPER, padding=(12, 10))
    style.configure("Danger.TButton", font=(FONT, 10, "bold"), foreground=RED, padding=(12, 10))
    style.configure("Primary.TButton", font=(FONT, 10, "bold"), foreground="white",
                    background=BLUE, bordercolor=BLUE, padding=(12, 10))
    style.map("Primary.TButton", background=[("disabled", "#e0e8f3"), ("active", "#104c9e")],
              foreground=[("disabled", "#65768c"), ("!disabled", "white")])
    style.configure("TCombobox", fieldbackground=PAPER, background=PAPER, foreground=INK, arrowsize=15)
    style.configure("Horizontal.TProgressbar", troughcolor="#e4ebf4", background=BLUE, bordercolor=PAPER)


class Dialog:
    def __init__(self, parent, title, message, choices=(), buttons=("取消", "确定"), warning=""):
        self.result = None
        window = tk.Toplevel(parent, bg=PAPER)
        window.title(title)
        window.transient(parent)
        window.resizable(False, False)
        content = ttk.Frame(window, style="Paper.TFrame", padding=22)
        content.pack(fill="both", expand=True)
        ttk.Label(content, text=title, style="Section.TLabel").pack(anchor="w")
        ttk.Label(content, text=message, style="Paper.TLabel", wraplength=480, justify="left").pack(
            anchor="w", pady=(11, 9))
        if warning:
            ttk.Label(content, text=warning, style="Warning.TLabel", wraplength=480).pack(anchor="w", pady=(0, 7))
        values = []
        for label, default in choices:
            option = tk.BooleanVar(window, default)
            values.append(option)
            ttk.Checkbutton(content, text=label, variable=option, style="Paper.TCheckbutton").pack(anchor="w")
        bar = ttk.Frame(content, style="Paper.TFrame")
        bar.pack(fill="x", pady=(13, 0))

        def accept():
            self.result = tuple(option.get() for option in values)
            window.destroy()

        yes = ttk.Button(bar, text=buttons[-1], command=accept, style="Primary.TButton")
        yes.pack(side="right")
        if len(buttons) == 2:
            ttk.Button(bar, text=buttons[0], command=window.destroy).pack(side="right", padx=(0, 8))
        window.bind("<Escape>", lambda _: window.destroy())
        window.protocol("WM_DELETE_WINDOW", window.destroy)
        window.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - window.winfo_reqwidth()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - window.winfo_reqheight()) // 2)
        window.geometry(f"+{x}+{y}")
        yes.focus_set()
        wait_modal(parent, window)


class SwitchDialog:
    def __init__(self, parent, pack, review, *, replacing, preference="auto", argument_mode="auto"):
        self.result = None
        window = tk.Toplevel(parent, bg=PAPER)
        window.title("确认切换转译包")
        window.transient(parent)
        window.resizable(False, False)
        content = ttk.Frame(window, style="Paper.TFrame", padding=22)
        content.pack(fill="both", expand=True)
        ttk.Label(content, text=pack.name, style="Section.TLabel", wraplength=480).pack(anchor="w")
        ttk.Label(content, text=f"自动识别为 {MODES[pack.automatic_mode]}。", style="Muted.TLabel").pack(
            anchor="w", pady=(5, 8))
        if pack.source_build:
            ttk.Label(content, text=BUILD_WARNING, style="Warning.TLabel", wraplength=480,
                      justify="left").pack(anchor="w", pady=(0, 8))
        if replacing:
            ttk.Label(content, text="切换时会先清除旧包并还原原文件。", style="Muted.TLabel").pack(anchor="w")
        deployment_options = {key: label for key, label in DEPLOYMENT_PREFERENCES.items()
                              if key != "overlay" or not pack.single_exe}

        def selector(label, choices, initial):
            ttk.Label(content, text=label, style="Paper.TLabel").pack(anchor="w", pady=(9, 2))
            keys = list(choices)
            box = ttk.Combobox(content, state="readonly", values=list(choices.values()), width=52)
            box.current(keys.index(initial) if initial in keys else 0)
            box.pack(fill="x")
            return box, keys

        deployment, modes = selector("部署方式", deployment_options, preference)
        arguments, argument_modes = selector("启动传参模式", ARGUMENT_MODES, argument_mode)
        detail = ttk.Label(content, style="Paper.TLabel", wraplength=480, justify="left")
        detail.pack(fill="x", pady=(10, 0))
        bar = ttk.Frame(content, style="Paper.TFrame")
        bar.pack(fill="x", pady=(13, 0))
        plan = None

        def apply_mode(_event=None):
            nonlocal plan
            try:
                plan, covered = review(pack, modes[deployment.current()])
                message = {
                    OVERLAY: f"将写入游戏本体目录，并备份 {covered} 个同名原文件。",
                    MOUNT: "直接使用源文件夹中的程序与现有编译文件。",
                }.get(plan.mode, "将复制或解压到独立激活目录。")
                detail.configure(text=message, style="Paper.TLabel")
                accept.state(["!disabled"])
            except (ManagerError, OSError) as error:
                plan = None
                detail.configure(text=error_text(error), style="Warning.TLabel")
                accept.state(["disabled"])

        def confirm():
            if plan is not None:
                self.result = plan, argument_modes[arguments.current()]
                window.destroy()

        accept = ttk.Button(bar, text="确认切换", command=confirm, style="Primary.TButton")
        accept.pack(side="right")
        ttk.Button(bar, text="取消", command=window.destroy).pack(side="right", padx=(0, 8))
        deployment.bind("<<ComboboxSelected>>", apply_mode)
        window.bind("<Escape>", lambda _: window.destroy())
        apply_mode()
        window.update_idletasks()
        x = parent.winfo_rootx() + max(0, (parent.winfo_width() - window.winfo_reqwidth()) // 2)
        y = parent.winfo_rooty() + max(0, (parent.winfo_height() - window.winfo_reqheight()) // 2)
        window.geometry(f"+{x}+{y}")
        deployment.focus_set()
        wait_modal(parent, window)


class App:
    def __init__(self, root, manager):
        self.root = root
        self.manager = manager
        self.events = queue.Queue()
        self.manager.report = lambda text: self.events.put(("log", text))
        self.busy = False
        self.history_items = []
        self.entry_paths = []
        self.manual_entry = None
        self.log_diagnosis = None
        styles(root)
        suffix = " [沙箱测试]" if manager.runtime.sandbox else ""
        root.title(f"GTA6 转译包管理器 {VERSION}{suffix}")
        root.protocol("WM_DELETE_WINDOW", self.close)
        scale = max(1.0, float(root.tk.call("tk", "scaling")) * 0.75)
        width = min(round(930 * scale), round(root.winfo_screenwidth() * 0.94))
        height = min(round(690 * scale), round(root.winfo_screenheight() * 0.88))
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, round(810 * scale)), min(height, round(640 * scale)))
        root.columnconfigure(0, weight=1)
        root.rowconfigure(4, weight=1)
        self.layout(suffix)
        self.refresh()
        root.after(70, self.poll)
        root.after(0, lambda: self.work("正在读取运行数据", self.initialize))

    def initialize(self):
        self.manager.initialize()
        for process in self.manager.residual_processes():
            self.manager.report(f"检测到仍在运行的进程。{process.label()}")

    def panel(self, row, pady=(0, 10)):
        outer = tk.Frame(self.root, bg=LINE, padx=1, pady=1)
        outer.grid(row=row, column=0, padx=22, pady=pady, sticky="nsew")
        inner = ttk.Frame(outer, style="Paper.TFrame", padding=(14, 10))
        inner.pack(fill="both", expand=True)
        return inner

    def layout(self, suffix):
        title = ttk.Frame(self.root, padding=(22, 14, 22, 10))
        title.grid(row=0, column=0, sticky="ew")
        title.columnconfigure(0, weight=1)
        ttk.Label(title, text="GTA6 转译包管理器", style="Title.TLabel").grid(row=0, column=0, sticky="w")
        ttk.Label(title, text=VERSION + suffix, style="Subtitle.TLabel").grid(row=0, column=1, sticky="e")

        status = self.panel(1)
        status.columnconfigure(1, weight=1)
        ttk.Label(status, text="当前转译包", style="Muted.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.name_var = tk.StringVar()
        self.mode_var = tk.StringVar()
        self.status_var = tk.StringVar()
        self.game_var = tk.StringVar()
        ttk.Label(status, textvariable=self.name_var, style="Section.TLabel").grid(row=0, column=1, sticky="w")
        ttk.Label(status, textvariable=self.status_var, style="Status.TLabel").grid(row=0, column=2, sticky="e")
        ttk.Label(status, textvariable=self.mode_var, style="Muted.TLabel").grid(row=1, column=1, sticky="w")
        ttk.Label(status, text="游戏本体目录", style="Muted.TLabel").grid(row=2, column=0, sticky="w", pady=(5, 0))
        self.game_label = ttk.Label(status, textvariable=self.game_var, style="Paper.TLabel", wraplength=600)
        self.game_label.grid(row=2, column=1, sticky="w", pady=(5, 0))
        status.bind("<Configure>", lambda event: self.game_label.configure(wraplength=max(250, event.width - 230)))
        self.game_button = ttk.Button(status, text="更改", command=self.change_game)
        self.game_button.grid(row=2, column=2, sticky="e", pady=(5, 0))

        actions = self.panel(2)
        for column in range(3):
            actions.columnconfigure(column, weight=1, uniform="action")
        self.choose = ttk.Menubutton(actions, text="选择并切换转译包", style="Action.TMenubutton")
        menu = tk.Menu(self.choose, tearoff=False)
        menu.add_command(label="选择 ZIP 压缩包", command=lambda: self.choose_pack("zip"))
        menu.add_command(label="选择转译包文件夹", command=lambda: self.choose_pack("folder"))
        menu.add_command(label="选择单文件启动器 (.exe)", command=lambda: self.choose_pack("exe"))
        self.choose.configure(menu=menu, padding=(12, 10))
        self.choose.grid(row=0, column=0, padx=(0, 10), sticky="ew")
        self.clear_button = ttk.Button(actions, text="一键清除当前转译包", command=self.confirm_clear, style="Danger.TButton")
        self.clear_button.grid(row=0, column=1, padx=(0, 10), sticky="ew")
        self.start_button = ttk.Button(actions, text="直接启动", command=self.launch, style="Primary.TButton")
        self.start_button.grid(row=0, column=2, sticky="ew")
        self.history = ttk.Combobox(actions, state="readonly", width=21)
        self.history.grid(row=1, column=0, padx=(0, 10), pady=(8, 0), sticky="ew")
        self.history.bind("<<ComboboxSelected>>", self.select_history)
        self.copy_folder = tk.BooleanVar(value=self.manager.runtime.sandbox)
        self.copy_toggle = ttk.Checkbutton(actions, text="复制文件夹到激活目录", variable=self.copy_folder,
                                           style="Paper.TCheckbutton")
        self.copy_toggle.grid(row=1, column=1, padx=(0, 10), pady=(8, 0), sticky="w")
        self.entry = ttk.Combobox(actions, state="readonly", width=24)
        self.entry.grid(row=1, column=2, pady=(8, 0), sticky="ew")
        self.entry.bind("<<ComboboxSelected>>", self.select_entry)

        tools = self.panel(3)
        tools.columnconfigure(0, weight=1)
        self.toolbar = ttk.Frame(tools, style="Paper.TFrame")
        self.toolbar.grid(row=0, column=0, sticky="ew")
        self.tool_buttons = []
        self.progress_text = tk.StringVar(value="就绪")
        self.progress = ttk.Progressbar(tools, orient="horizontal", mode="indeterminate")
        self.progress.grid(row=1, column=0, sticky="ew", pady=(9, 0))
        self.progress.grid_remove()

        log = self.panel(4, pady=(0, 9))
        log.rowconfigure(1, weight=1)
        log.columnconfigure(0, weight=1)
        ttk.Label(log, text="运行日志", style="Section.TLabel").grid(row=0, column=0, sticky="w", pady=(0, 6))
        log_actions = ttk.Frame(log, style="Paper.TFrame")
        log_actions.grid(row=0, column=0, columnspan=2, sticky="e", pady=(0, 6))
        ttk.Button(log_actions, text="日志体检", command=self.open_log_diagnosis).pack(side="left", padx=(0, 7))
        ttk.Button(log_actions, text="清空日志", command=self.clear_log).pack(side="left")
        self.log_widget = tk.Text(log, wrap="word", state="disabled", height=6, font=(FONT, 10),
                                  background="#f7f9fc", foreground=INK, relief="flat", padx=9, pady=7)
        self.log_widget.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log, command=self.log_widget.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.log_widget.configure(yscrollcommand=scroll.set)
        ttk.Label(self.root, textvariable=self.progress_text, style="Subtitle.TLabel", padding=(22, 0, 22, 9)).grid(
            row=5, column=0, sticky="ew")

    def show_error(self, error):
        text = error_text(error)
        self.log("操作未完成。 " + text.replace("\n", " "))
        Dialog(self.root, "操作未完成", text, buttons=("确定",))

    def log(self, text):
        self.log_widget.configure(state="normal")
        self.log_widget.insert("end", f"[{time.strftime('%Y-%m-%d %H:%M:%S')}]  {text}\n")
        self.log_widget.see("end")
        self.log_widget.configure(state="disabled")
        if self.busy:
            self.progress_text.set(text)

    def clear_log(self):
        self.log_widget.configure(state="normal")
        self.log_widget.delete("1.0", "end")
        self.log_widget.configure(state="disabled")

    def refresh(self):
        active = self.manager.active
        game = self.manager.game
        self.name_var.set(str(active.get("name", "记录待检查")) if active else "未安装")
        self.mode_var.set(MODES.get(active.get("mode"), "启用版本待确认") if active else "尚未选择转译包")
        try:
            pack_root = self.manager.root
            candidates = self.manager.options()
        except (ManagerError, OSError, ValueError):
            pack_root, candidates = None, []
        pending = active and active.get("phase", "ready") != "ready"
        status = "等待恢复" if pending else "就绪" if active and pack_root and pack_root.is_dir() else (
            "目录不可用" if active else "未安装")
        self.status_var.set(status)
        self.game_var.set(str(game) if game else "尚未设置游戏本体目录")
        history = self.manager.config.get("history")
        self.history_items = [
            item for item in history if isinstance(item, dict) and isinstance(item.get("source"), str)
        ] if isinstance(history, list) else []
        self.history.configure(values=["最近使用", *(
            f"{item.get('name', '转译包')} · {item['source']}" for item in self.history_items)])
        self.history.current(0)
        previous = self.entry.current()
        selected = self.entry_paths[previous] if 0 <= previous < len(self.entry_paths) else None
        if self.manual_entry:
            try:
                if self.manual_entry in candidates or pending or not checked_path(self.manual_entry).is_file():
                    self.manual_entry = None
            except (ManagerError, OSError):
                self.manual_entry = None
        self.entry_paths = [*candidates]
        if self.manual_entry:
            self.entry_paths.append(self.manual_entry)
        entry_labels = [
            path.relative_to(pack_root).as_posix() if pack_root and path.is_relative_to(pack_root) else str(path)
            for path in self.entry_paths
        ]
        self.entry.configure(values=[*(entry_labels or ["未找到自动启动入口"]), "手动指定启动入口…"])
        selection = self.manual_entry or selected
        self.entry.current(self.entry_paths.index(selection) if selection in self.entry_paths else 0)
        for button in self.tool_buttons:
            button.destroy()
        self.tool_buttons = []
        paths = [
            ("打开转译包目录", pack_root if active else None),
            ("打开备份目录", self.manager.runtime.backups),
            ("打开缓存目录", self.manager.runtime.external_roots()[0] / "Leonida" / "d3d12"),
        ]
        for label, path in paths:
            self.tool(label, lambda selected=path: self.open_folder(selected), enabled=path is not None)
        self.tool("存档同步", self.open_saves, starter=True)
        self.tool("画质预设", self.open_presets)
        self.tool("清理残留进程", self.scan_residual, enabled=self.manager.process_backend is not None)
        if active and not pending and active.get("mode") != OVERLAY and pack_root:
            for label, path in preparation_for(pack_root).items():
                self.tool(label, lambda selected=path: self.launch(path=selected, preparation=True), starter=True)
        self.controls()

    def tool(self, label, command, enabled=True, starter=False):
        button = ttk.Button(self.toolbar, text=label, command=command)
        button.pack(side="left", padx=(0, 7))
        self.tool_buttons.append(button)
        button.available = enabled
        button.starter = starter

    def controls(self):
        active = self.manager.active
        pending = active and active.get("phase", "ready") != "ready"
        child = self.manager.child
        running = child is not None and child.poll() is None
        for widget, enabled in (
            (self.choose, not running), (self.clear_button, bool(active) and not running),
            (self.start_button, bool(self.entry_paths) and not pending and not running),
            (self.copy_toggle, not self.manager.runtime.sandbox),
            (self.game_button, not running and (not active or active.get("mode") != OVERLAY)),
            (self.history, bool(self.history_items) and not running),
            (self.entry, not pending and not running),
        ):
            widget.state(["!disabled" if enabled and not self.busy else "disabled"])
        for button in self.tool_buttons:
            enabled = button.available and not (running and button.starter)
            button.state(["!disabled" if enabled and not self.busy else "disabled"])

    def work(self, title, function, finished=None):
        if self.busy:
            return
        self.busy = True
        self.log(title)
        self.controls()
        self.progress.grid()
        self.progress.start(13)

        def worker():
            try:
                value = function()
            except Exception as error:
                self.events.put(("error", error))
            else:
                self.events.put(("done", (value, finished)))

        threading.Thread(target=worker, daemon=True).start()

    def poll(self):
        try:
            for _ in range(100):
                kind, data = self.events.get_nowait()
                if kind == "log":
                    self.log(data)
                    continue
                self.busy = False
                self.progress.stop()
                self.progress.grid_remove()
                self.progress_text.set("就绪")
                self.refresh()
                if kind == "error":
                    self.show_error(data)
                else:
                    value, finished = data
                    if finished:
                        finished(value)
        except queue.Empty:
            pass
        child = self.manager.child
        if child is not None and child.poll() is not None:
            code = child.returncode
            self.manager.child = None
            self.log("启动入口已退出。" if code == 0 else f"入口退出码为 {code}，请查看终端中的报错信息。")
            if self.manager.save_session is not None and not self.busy:
                self.work("正在检查退出后存档归档", self.manager.finish_save_session)
            else:
                self.controls()
        if self.manager.child is None and self.manager.save_session is not None and not self.busy:
            self.work("正在检查退出后存档归档", self.manager.finish_save_session)
        self.root.after(90, self.poll)

    def change_game(self):
        initial = self.manager.game
        runtime = self.manager.runtime
        if runtime.sandbox and not initial:
            initial = runtime.root / "game"
            try:
                checked_path(initial).mkdir(exist_ok=True)
            except (ManagerError, OSError) as error:
                self.show_error(error)
                return
        selected = filedialog.askdirectory(parent=self.root, title="选择游戏本体目录",
                                           initialdir=str(initial or runtime.project.parent))
        if selected:
            self.work("正在校验游戏本体目录", lambda: self.manager.set_game(Path(selected)),
                      lambda _: self.log(f"游戏本体目录已更新（{selected}）。"))

    def choose_pack(self, kind):
        runtime = self.manager.runtime
        initial = runtime.root if runtime.sandbox else runtime.project.parent
        options = {"parent": self.root, "initialdir": str(initial)}
        if kind == "folder":
            selected = filedialog.askdirectory(title="选择转译包文件夹", **options)
        else:
            title, pattern = ("选择 ZIP 压缩包", "*.zip") if kind == "zip" else ("选择单文件启动器 (.exe)", "*.exe")
            selected = filedialog.askopenfilename(title=title, filetypes=[(title, pattern)], **options)
        if selected:
            self.preview(Path(selected), self.copy_folder.get())

    def select_history(self, _event):
        index = self.history.current() - 1
        if index >= 0:
            item = self.history_items[index]
            self.preview(Path(item["source"]), bool(item.get("copy_folder")), item)

    def preview(self, path, copy_folder, history=None):
        self.work("正在识别转译包", lambda: self.manager.preview(path, copy_folder, defer_overlay=True)[0],
                  lambda pack: self.confirm_switch(pack, history or {}))

    def confirm_switch(self, pack, history):
        result = SwitchDialog(
            self.root, pack, self.manager.review, replacing=bool(self.manager.active),
            preference=history.get("deployment_preference", "auto"),
            argument_mode=history.get("argument_mode", "auto"),
        ).result
        if result is not None:
            self.manual_entry = None
            self.work("正在切换转译包", lambda: self.manager.switch(*result))

    def confirm_clear(self):
        active = self.manager.active
        if not active:
            return
        message = f"清除当前转译包 “{active.get('name', '未知')}”？"
        if active.get("mode") == OVERLAY:
            message += "\n将删除清单内的新增文件，并从备份还原覆盖前的原文件。"
        if active.get("mode") == MOUNT:
            message += "\n将解除挂载，保留源文件夹和其中的编译文件。"
        result = Dialog(
            self.root, "确认清除当前转译包", message,
            choices=(("同时清理已识别的转译着色器和运行时缓存", True),
                     ("清理外部 Leonida 启动器配置", False)),
            buttons=("取消", "确认清除"), warning="不会删除游戏存档。",
        ).result
        if result is not None:
            self.manual_entry = None
            self.work("正在清除当前转译包", lambda: self.manager.clear(*result))

    def select_entry(self, _event):
        if self.entry.current() != len(self.entry["values"]) - 1:
            self.controls()
            return
        initial = self.manager.root or self.manager.runtime.project
        selected = filedialog.askopenfilename(
            parent=self.root, title="手动指定启动入口", initialdir=str(initial),
            filetypes=[("支持的启动入口", "*.bat *.cmd *.ps1 *.exe")],
        )
        if selected:
            path = Path(selected)
            if self.manager.runtime.sandbox and not inside(path, self.manager.runtime.root):
                self.show_error(ManagerError("沙箱只允许启动沙箱目录中的入口。"))
            else:
                self.manual_entry = path
        self.refresh()

    def launch(self, path=None, *, preparation=False):
        index = self.entry.current()
        if path is None and 0 <= index < len(self.entry_paths):
            path = self.entry_paths[index]
        if path is None:
            self.show_error(ManagerError("请先选择启动入口。"))
            return

        def launch_entry():
            self.work("正在启动所选入口", lambda: self.manager.launch(path, preparation=preparation))

        def after_save_plans(plans):
            decisions = []
            if plans:
                dialog = LaunchSaveDialog(self.root, self.manager, plans, self.show_error)
                if dialog.decisions is None:
                    self.log("已取消本次启动。")
                    return
                decisions = dialog.decisions
            title = "正在同步存档并启动" if any(c != "skip" for _, c in decisions) else "正在启动所选入口"
            self.work(title, lambda: self.manager.launch_with_saves(path, decisions))

        def confirm_memory(status):
            if status and status.warning:
                result = Dialog(
                    self.root, "启动前内存预警",
                    f"当前可用物理内存 {status.physical / GIB:.2f} GiB（建议至少 8 GiB）。\n"
                    f"当前剩余可提交内存 {status.commit / GIB:.2f} GiB（建议至少 24 GiB）。\n"
                    "请关闭占用内存较高的软件，或检查 Windows 虚拟内存设置。",
                    buttons=("取消", "仍要启动"),
                ).result
                if result is None:
                    return
            self.work("正在检查存档更新", lambda: self.manager.save_launch_plans(path), after_save_plans)

        if preparation:
            launch_entry()
        else:
            self.work("正在检查启动条件和可用内存", self.manager.preflight, confirm_memory)

    def open_presets(self):
        PresetDialog(self.root, self)

    def open_log_diagnosis(self):
        dialog = self.log_diagnosis
        if dialog is None or not dialog.window.winfo_exists():
            self.log_diagnosis = LogDiagnosisDialog(self.root, self.manager.runtime)
        else:
            dialog.window.deiconify()
            dialog.window.lift()
            dialog.window.focus_set()

    def open_saves(self):
        index = self.entry.current()
        selected = self.entry_paths[index] if 0 <= index < len(self.entry_paths) else None
        SaveSyncDialog(self.root, self, selected)

    def scan_residual(self):
        self.work("正在查找仍在运行的进程", self.manager.residual_processes, self.confirm_residual)

    def confirm_residual(self, processes):
        if not processes:
            Dialog(self.root, "清理残留进程", "没有发现仍在运行的相关进程。", buttons=("确定",))
            return
        for process in processes:
            self.log(process.label())
        shown = "\n".join(process.label() for process in processes[:10])
        if len(processes) > 10:
            shown += f"\n另外 {len(processes) - 10} 个进程见运行日志。"
        result = Dialog(
            self.root, "清理残留进程",
            shown + "\n\n将请求有窗口的进程正常关闭，最多等待 3 秒，再强制结束仍在运行的残留进程树。",
            warning="请确认这些进程没有正在进行的游戏或写入操作。",
            buttons=("取消", "确认清理"),
        ).result
        if result is not None:
            self.work("正在清理残留进程", lambda: self.manager.clean_residual(processes), self.residual_result)

    def residual_result(self, remaining):
        if remaining:
            for process in remaining:
                self.log(f"仍检测到 {process.label()}。")
        else:
            self.log("未检测到相关残留进程。")

    def open_folder(self, path):
        if not path:
            return
        import os

        try:
            target = checked_path(path)
            if target.is_relative_to(self.manager.runtime.root):
                target.mkdir(parents=True, exist_ok=True)
            if not target.exists() and path.name == "d3d12" and path.parent.is_dir():
                target = checked_path(path.parent)
            if not target.exists():
                raise ManagerError(f"目录尚未创建（{target}）。")
            os.startfile(target)
        except (OSError, ManagerError) as error:
            self.show_error(error)

    def close(self):
        if self.busy:
            self.log("请等待当前文件操作完成后再退出。")
        elif self.manager.child is not None and self.manager.child.poll() is None:
            self.log("请先关闭启动入口及其终端，再退出管理器。")
        elif self.manager.save_session is not None:
            self.work("正在检查退出后存档归档", self.manager.finish_save_session)
        else:
            if self.log_diagnosis is not None and self.log_diagnosis.window.winfo_exists():
                self.log_diagnosis.close()
            self.root.destroy()
