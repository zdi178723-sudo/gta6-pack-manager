"""存档同步、启动前询问与历史快照恢复弹窗。"""

import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from fsops import ManagerError

BG = "#eef2f7"
PAPER = "#ffffff"
INK = "#182635"
MUTED = "#52647a"
LINE = "#d9e3ed"
REASON_LABELS = {"manual": "手动备份", "sync": "同步前自动备份", "conflict": "冲突双边备份", "restore": "恢复前自动备份"}


def format_time(mtime_ns):
    if not mtime_ns:
        return "无存档"
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime_ns / 1_000_000_000))


def center_window(window, parent):
    window.update_idletasks()
    x = parent.winfo_rootx() + max(0, (parent.winfo_width() - window.winfo_reqwidth()) // 2)
    y = parent.winfo_rooty() + max(0, (parent.winfo_height() - window.winfo_reqheight()) // 2)
    window.geometry(f"+{x}+{y}")


def wait_modal(parent, window):
    previous = parent.grab_current()
    try:
        window.grab_set()
        parent.wait_window(window)
    finally:
        if previous is not None and previous.winfo_exists():
            previous.grab_set()


class SavePreviewDialog:
    """展示同步或恢复差异预览，确认后执行。"""

    def __init__(self, parent, view, *, restore=False):
        self.confirmed = False
        window = tk.Toplevel(parent, bg=PAPER)
        title_text = "确认从历史快照恢复存档" if restore else "确认同步存档"
        window.title(title_text)
        window.transient(parent)
        window.resizable(False, False)
        content = ttk.Frame(window, style="Paper.TFrame", padding=20)
        content.pack(fill="both", expand=True)

        ttk.Label(content, text=title_text, style="Section.TLabel").pack(anchor="w")
        summary = (
            f"游戏 Title ID：{view['title']}\n"
            f"来源：{view['source_name']}（{format_time(view['source_mtime_ns'])}，共 {view['count']} 个文件）\n"
            f"目标：{view['target_name']}（当前：{format_time(view['target_mtime_ns'])}）\n"
            f"变更统计：新增 {len(view['added'])} 个，更新 {len(view['changed'])} 个，清理旧残留 {len(view['removed'])} 个"
        )
        ttk.Label(content, text=summary, style="Paper.TLabel", wraplength=520, justify="left").pack(
            anchor="w", pady=(10, 8))
        ttk.Label(
            content,
            text="覆盖前会自动将目标原有存档完整备份到 save_backups，并保留目标目录原有日志与临时文件夹。",
            style="Muted.TLabel", wraplength=520, justify="left",
        ).pack(anchor="w", pady=(0, 8))

        lines = []
        for prefix, items in (("+ 新增 ", view["added"]), ("~ 更新 ", view["changed"]), ("- 清理 ", view["removed"])):
            for name in items[:15]:
                lines.append(prefix + name)
            if len(items) > 15:
                lines.append(f"  … 其余 {len(items) - 15} 项省略")
        if not lines:
            lines.append("（文件集合一致，仅刷新同步基线）")
        box = tk.Text(content, height=min(10, max(4, len(lines))), width=66, wrap="none",
                      background="#f7f9fc", foreground=INK, relief="flat", padx=8, pady=6)
        box.insert("1.0", "\n".join(lines))
        box.configure(state="disabled")
        box.pack(fill="x", pady=(0, 10))

        bar = ttk.Frame(content, style="Paper.TFrame")
        bar.pack(fill="x")

        def accept():
            self.confirmed = True
            window.destroy()

        yes = ttk.Button(bar, text="备份并执行" if not restore else "备份并恢复", command=accept, style="Primary.TButton")
        yes.pack(side="right")
        ttk.Button(bar, text="取消", command=window.destroy).pack(side="right", padx=(0, 8))
        window.bind("<Escape>", lambda _: window.destroy())
        center_window(window, parent)
        yes.focus_set()
        wait_modal(parent, window)


class LaunchSaveDialog:
    """启动前检测到更新或冲突时的逐项决策弹窗。"""

    def __init__(self, parent, manager, plans, error_handler):
        self.decisions = None
        collected = []
        for index, view in enumerate(plans, 1):
            decision = self._ask_one(parent, manager, view, index, len(plans), error_handler)
            if decision is None:
                return
            collected.append(decision)
        self.decisions = collected

    @staticmethod
    def _ask_one(parent, manager, view, index, total, error_handler):
        chosen = {"result": None}
        window = tk.Toplevel(parent, bg=PAPER)
        conflict = bool(view.get("conflict"))
        header = "检测到存档冲突" if conflict else "检测到更新的存档"
        suffix = f"（{index}/{total}）" if total > 1 else ""
        window.title(header + suffix)
        window.transient(parent)
        window.resizable(False, False)
        content = ttk.Frame(window, style="Paper.TFrame", padding=20)
        content.pack(fill="both", expand=True)

        ttk.Label(content, text=header + suffix, style="Section.TLabel").pack(anchor="w")
        alternatives = view.get("alternatives") or []
        alt_box = None
        if conflict:
            msg = (
                f"游戏 Title ID：{view['title']}\n"
                f"当前包（{view['target_name']}）与其他来源均存在未合并的新修改，不会静默覆盖。\n"
                f"当前包时间：{format_time(view['target_mtime_ns'])}\n"
                f"建议来源：{view['source_name']}（{format_time(view['source_mtime_ns'])}，共 {view['count']} 个文件）"
            )
            ttk.Label(content, text=msg, style="Paper.TLabel", wraplength=520, justify="left").pack(
                anchor="w", pady=(10, 8))
            ttk.Label(
                content, text="无论选择哪一方覆盖，操作前都会自动为双方分别保留完整快照备份。",
                style="Warning.TLabel", wraplength=520, justify="left",
            ).pack(anchor="w", pady=(0, 8))
            if len(alternatives) > 1:
                ttk.Label(content, text="若采用其他来源覆盖当前包，请选择来源：", style="Paper.TLabel").pack(
                    anchor="w", pady=(4, 2))
                labels = [f"{item['name']}（{format_time(item['mtime_ns'])}）" for item in alternatives]
                alt_box = ttk.Combobox(content, state="readonly", values=labels, width=54)
                alt_box.current(0)
                alt_box.pack(fill="x", pady=(0, 8))
        else:
            msg = (
                f"游戏 Title ID：{view['title']}\n"
                f"当前包（{view['target_name']}）存档时间：{format_time(view['target_mtime_ns'])}\n"
                f"检测到更新来源：{view['source_name']}（{format_time(view['source_mtime_ns'])}，共 {view['count']} 个文件）\n"
                f"差异：新增 {len(view['added'])} 个、更新 {len(view['changed'])} 个、清理旧残留 {len(view['removed'])} 个。"
            )
            ttk.Label(content, text=msg, style="Paper.TLabel", wraplength=520, justify="left").pack(
                anchor="w", pady=(10, 8))
            ttk.Label(
                content, text="同步前会自动备份当前包原有存档到 save_backups。",
                style="Muted.TLabel", wraplength=520, justify="left",
            ).pack(anchor="w", pady=(0, 8))

        bar = ttk.Frame(content, style="Paper.TFrame")
        bar.pack(fill="x", pady=(8, 0))

        def pick(choice):
            selected_view = view
            if choice == "take" and alt_box is not None:
                alt_id = alternatives[alt_box.current()]["id"]
                if alt_id != view["source_id"]:
                    # 差异计划由下一次后台提交前重新生成，Tk 回调不扫描磁盘。
                    selected_view = view | {"_selected_source": alt_id}
            chosen["result"] = (selected_view, choice)
            window.destroy()

        if conflict:
            primary = ttk.Button(bar, text="采用所选来源覆盖当前包", command=lambda: pick("take"), style="Primary.TButton")
            primary.pack(side="right")
            ttk.Button(bar, text="保留当前包并覆盖中央库", command=lambda: pick("keep")).pack(side="right", padx=(0, 6))
            ttk.Button(bar, text="暂不处理，直接启动", command=lambda: pick("skip")).pack(side="right", padx=(0, 6))
            ttk.Button(bar, text="取消", command=window.destroy).pack(side="right", padx=(0, 6))
        else:
            primary = ttk.Button(bar, text="备份并同步后启动", command=lambda: pick("take"), style="Primary.TButton")
            primary.pack(side="right")
            ttk.Button(bar, text="不同步，直接启动", command=lambda: pick("skip")).pack(side="right", padx=(0, 8))
            ttk.Button(bar, text="取消", command=window.destroy).pack(side="right", padx=(0, 8))

        window.bind("<Escape>", lambda _: window.destroy())
        center_window(window, parent)
        primary.focus_set()
        wait_modal(parent, window)
        return chosen["result"]


class ManualSyncPickerDialog:
    """手动选择源与目标的轻量对话框。"""

    def __init__(self, parent, sources, titles, initial_title=None, default_target=None):
        self.result = None
        window = tk.Toplevel(parent, bg=PAPER)
        window.title("手动选择同步方向")
        window.transient(parent)
        window.resizable(False, False)
        content = ttk.Frame(window, style="Paper.TFrame", padding=20)
        content.pack(fill="both", expand=True)

        ttk.Label(content, text="手动选择 源 → 目标 同步", style="Section.TLabel").pack(anchor="w", pady=(0, 8))
        ids = [item["id"] for item in sources]
        names = [f"{item['name']}（{item['path']}）" for item in sources]

        ttk.Label(content, text="Title ID", style="Paper.TLabel").pack(anchor="w")
        title_box = ttk.Combobox(content, state="readonly", values=titles, width=54)
        title_box.current(titles.index(initial_title) if initial_title in titles else 0)
        title_box.pack(fill="x", pady=(2, 8))

        ttk.Label(content, text="源存档（读取）", style="Paper.TLabel").pack(anchor="w")
        src_box = ttk.Combobox(content, state="readonly", values=names, width=54)
        src_box.current(0)
        src_box.pack(fill="x", pady=(2, 8))

        ttk.Label(content, text="目标存档（被覆盖，操作前自动备份）", style="Paper.TLabel").pack(anchor="w")
        dst_box = ttk.Combobox(content, state="readonly", values=names, width=54)
        dst_index = ids.index(default_target) if default_target in ids else (1 if len(ids) > 1 else 0)
        dst_box.current(dst_index)
        dst_box.pack(fill="x", pady=(2, 12))

        bar = ttk.Frame(content, style="Paper.TFrame")
        bar.pack(fill="x")

        def accept():
            self.result = (ids[src_box.current()], ids[dst_box.current()], titles[title_box.current()])
            window.destroy()

        yes = ttk.Button(bar, text="预览差异", command=accept, style="Primary.TButton")
        yes.pack(side="right")
        ttk.Button(bar, text="取消", command=window.destroy).pack(side="right", padx=(0, 8))
        window.bind("<Escape>", lambda _: window.destroy())
        center_window(window, parent)
        yes.focus_set()
        wait_modal(parent, window)


class RestoreTargetDialog:
    """选择快照恢复目标。"""

    def __init__(self, parent, sources, default_target=None):
        self.target_id = None
        window = tk.Toplevel(parent, bg=PAPER)
        window.title("选择快照恢复目标")
        window.transient(parent)
        window.resizable(False, False)
        content = ttk.Frame(window, style="Paper.TFrame", padding=20)
        content.pack(fill="both", expand=True)

        ttk.Label(content, text="将历史快照恢复到哪个存档来源？", style="Section.TLabel").pack(anchor="w", pady=(0, 8))
        ids = [item["id"] for item in sources]
        names = [f"{item['name']}（{item['path']}）" for item in sources]
        box = ttk.Combobox(content, state="readonly", values=names, width=54)
        box.current(ids.index(default_target) if default_target in ids else 0)
        box.pack(fill="x", pady=(0, 12))

        bar = ttk.Frame(content, style="Paper.TFrame")
        bar.pack(fill="x")

        def accept():
            self.target_id = ids[box.current()]
            window.destroy()

        yes = ttk.Button(bar, text="预览恢复差异", command=accept, style="Primary.TButton")
        yes.pack(side="right")
        ttk.Button(bar, text="取消", command=window.destroy).pack(side="right", padx=(0, 8))
        window.bind("<Escape>", lambda _: window.destroy())
        center_window(window, parent)
        yes.focus_set()
        wait_modal(parent, window)


class SaveSyncDialog:
    """独立的跨转译包存档同步与时光机备份管理窗口。"""

    def __init__(self, parent, app, entry):
        self.parent = parent
        self.app = app
        self.manager = app.manager
        self.entry = entry
        self.dashboard = None
        self.titles = []
        self.window = tk.Toplevel(parent, bg=BG)
        self.window.title("跨转译包存档同步与备份")
        self.window.transient(parent)
        self.window.geometry("880x620")
        self.window.minsize(780, 540)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(1, weight=3)
        self.window.rowconfigure(2, weight=2)

        self._build_layout()
        self.refresh()
        self.window.bind("<Escape>", lambda _: self.close())
        self.window.protocol("WM_DELETE_WINDOW", self.close)
        center_window(self.window, parent)
        wait_modal(parent, self.window)

    def close(self):
        if not self.app.busy:
            self.window.destroy()

    def task(self, function, finished=None):
        if self.app.busy:
            return

        def complete(value):
            if self.window.winfo_exists() and finished:
                finished(value)

        self.app.work("正在处理存档", function, complete)

    def _card(self, row, pady=(10, 0)):
        outer = tk.Frame(self.window, bg=LINE, padx=1, pady=1)
        outer.grid(row=row, column=0, padx=16, pady=pady, sticky="nsew")
        inner = ttk.Frame(outer, style="Paper.TFrame", padding=(12, 10))
        inner.pack(fill="both", expand=True)
        return inner

    def _build_layout(self):
        top = self._card(0, pady=(14, 0))
        top.columnconfigure(1, weight=1)
        self.prompt_var = tk.BooleanVar(value=True)
        ttk.Checkbutton(
            top, text="启动前检测到更新或冲突存档时弹窗询问",
            variable=self.prompt_var, command=self._toggle_prompt, style="Paper.TCheckbutton",
        ).grid(row=0, column=0, columnspan=2, sticky="w")

        ttk.Label(top, text="当前启动入口对应存档来源", style="Muted.TLabel").grid(row=1, column=0, sticky="w", pady=(8, 0))
        self.bind_box = ttk.Combobox(top, state="readonly", width=34)
        self.bind_box.grid(row=1, column=1, sticky="w", padx=(8, 12), pady=(8, 0))
        self.bind_box.bind("<<ComboboxSelected>>", self._change_binding)

        ttk.Label(top, text="当前查看 Title ID", style="Muted.TLabel").grid(row=1, column=2, sticky="e", pady=(8, 0))
        self.title_box = ttk.Combobox(top, state="readonly", width=16)
        self.title_box.grid(row=1, column=3, sticky="e", padx=(6, 0), pady=(8, 0))
        self.title_box.bind("<<ComboboxSelected>>", lambda _e: self._render_sources())

        src_card = self._card(1)
        src_card.columnconfigure(0, weight=1)
        src_card.rowconfigure(1, weight=1)
        ttk.Label(src_card, text="已探测的存档来源（不含日志与临时目录）", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 6))
        columns = ("name", "tag", "count", "mtime", "path")
        self.source_tree = ttk.Treeview(src_card, columns=columns, show="headings", height=7, selectmode="browse")
        for col, text, width in (
            ("name", "来源", 130), ("tag", "标记", 120), ("count", "文件数", 65),
            ("mtime", "最新修改时间", 155), ("path", "目录路径", 320),
        ):
            self.source_tree.heading(col, text=text)
            self.source_tree.column(col, width=width, anchor="w")
        self.source_tree.grid(row=1, column=0, sticky="nsew")
        src_scroll = ttk.Scrollbar(src_card, command=self.source_tree.yview)
        src_scroll.grid(row=1, column=1, sticky="ns")
        self.source_tree.configure(yscrollcommand=src_scroll.set)

        actions = ttk.Frame(src_card, style="Paper.TFrame")
        actions.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(actions, text="同步最新到当前包", command=self._sync_latest, style="Primary.TButton").pack(
            side="left", padx=(0, 6))
        ttk.Button(actions, text="手动 源 → 目标 同步", command=self._sync_manual).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="立即备份选中来源", command=self._backup_selected).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="添加自定义目录", command=self._add_custom).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="移除自定义", command=self._remove_custom).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="刷新", command=self.refresh).pack(side="right")

        snap_card = self._card(2, pady=(10, 14))
        snap_card.columnconfigure(0, weight=1)
        snap_card.rowconfigure(1, weight=1)
        ttk.Label(snap_card, text="历史快照（save_backups，自动保留最近 20 份）", style="Section.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 6))
        snap_cols = ("time", "source", "title", "reason", "id")
        self.snap_tree = ttk.Treeview(snap_card, columns=snap_cols, show="headings", height=5, selectmode="browse")
        for col, text, width in (
            ("time", "备份时间", 155), ("source", "原来源", 120), ("title", "Title ID", 95),
            ("reason", "类型", 115), ("id", "快照编号", 290),
        ):
            self.snap_tree.heading(col, text=text)
            self.snap_tree.column(col, width=width, anchor="w")
        self.snap_tree.grid(row=1, column=0, sticky="nsew")
        snap_scroll = ttk.Scrollbar(snap_card, command=self.snap_tree.yview)
        snap_scroll.grid(row=1, column=1, sticky="ns")
        self.snap_tree.configure(yscrollcommand=snap_scroll.set)

        snap_bar = ttk.Frame(snap_card, style="Paper.TFrame")
        snap_bar.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Button(snap_bar, text="从选中快照恢复…", command=self._restore_selected).pack(side="left", padx=(0, 6))
        ttk.Button(snap_bar, text="打开快照目录",
                   command=lambda: self.app.open_folder(self.manager.runtime.root / "save_backups")).pack(side="left")
        ttk.Button(snap_bar, text="关闭", command=self.close).pack(side="right")

    def _current_title(self):
        idx = self.title_box.current()
        return self.titles[idx] if 0 <= idx < len(self.titles) else None

    def refresh(self):
        self.task(lambda: self.manager.save_dashboard(self.entry), self.render_dashboard)

    def render_dashboard(self, dashboard):
        self.dashboard = dashboard
        self.prompt_var.set(bool(self.dashboard["prompt"]))
        external_sources = [s for s in self.dashboard["sources"] if s["id"] != "central"]
        self.bind_ids = [None, *[s["id"] for s in external_sources]]
        bind_labels = ["自动识别", *[s["name"] for s in external_sources]]
        self.bind_box.configure(values=bind_labels)
        current_target = self.dashboard["target_id"]
        mappings = self.manager.config.get("save_source_mappings")
        explicit = mappings.get(self.manager.save_mapping_key(self.entry)) if isinstance(mappings, dict) else None
        self.bind_box.current(self.bind_ids.index(explicit) if explicit in self.bind_ids else 0)

        previous_title = self._current_title()
        all_titles = sorted({t for s in self.dashboard["sources"] for t in s["titles"]})
        self.titles = all_titles
        self.title_box.configure(values=all_titles or ["（暂无存档）"])
        if previous_title in all_titles:
            self.title_box.current(all_titles.index(previous_title))
        else:
            self.title_box.current(0)

        self._render_sources(current_target)
        for item in self.snap_tree.get_children():
            self.snap_tree.delete(item)
        for snap in self.dashboard["snapshots"]:
            reason = REASON_LABELS.get(snap["reason"], snap["reason"])
            self.snap_tree.insert("", "end", iid=snap["id"], values=(
                format_time(snap["mtime_ns"]), snap["source_name"], snap["title"], reason, snap["id"],
            ))

    def _render_sources(self, current_target=None):
        if not self.dashboard:
            return
        if current_target is None:
            current_target = self.dashboard["target_id"]
        title = self._current_title()
        for item in self.source_tree.get_children():
            self.source_tree.delete(item)
        max_mtime = 0
        if title:
            for src in self.dashboard["sources"]:
                meta = src["titles"].get(title)
                if meta and meta["mtime_ns"] > max_mtime:
                    max_mtime = meta["mtime_ns"]
        for src in self.dashboard["sources"]:
            tags = []
            if src["id"] == current_target:
                tags.append("当前包")
            if src["error"]:
                tags.append("不可用")
                count_text, time_text = "-", src["error"]
            elif title and title in src["titles"]:
                meta = src["titles"][title]
                if max_mtime and meta["mtime_ns"] == max_mtime:
                    tags.insert(0, "★ 最新")
                count_text, time_text = str(meta["count"]), format_time(meta["mtime_ns"])
            else:
                count_text, time_text = "0", "无存档"
            self.source_tree.insert("", "end", iid=src["id"], values=(
                src["name"], " / ".join(tags) or "-", count_text, time_text, src["path"],
            ))

    def _toggle_prompt(self):
        if self.app.busy:
            return
        try:
            self.manager.save_set_prompt(self.prompt_var.get())
        except (ManagerError, OSError) as error:
            self.app.show_error(error)
            self.refresh()

    def _change_binding(self, _event=None):
        if self.app.busy:
            return
        idx = self.bind_box.current()
        if idx < 0:
            return
        try:
            self.manager.save_bind(self.entry, self.bind_ids[idx])
        except (ManagerError, OSError) as error:
            self.app.show_error(error)
        self.refresh()

    def _sync_latest(self):
        if self.app.busy:
            return
        title = self._current_title()
        target_id = self.dashboard["target_id"] if self.dashboard else None
        if not title:
            self.app.show_error(ManagerError("尚未探测到任何可同步的游戏存档。"))
            return
        if not target_id:
            self.app.show_error(ManagerError("尚未识别当前启动入口对应的存档来源，请先在上方下拉框手动绑定。"))
            return
        self.task(lambda: self.manager.save_plan(None, target_id, title), self.confirm_sync)

    def confirm_sync(self, view):
        if view.get("conflict"):
            dialog = LaunchSaveDialog(self.window, self.manager, [view], self.app.show_error)
            if dialog.decisions:
                selected, choice = dialog.decisions[0]
                if choice != "skip":
                    self.task(lambda: self.manager.save_apply(selected, choice), lambda _: self.refresh())
        elif SavePreviewDialog(self.window, view, restore="_snapshot" in view).confirmed:
            self.task(lambda: self.manager.save_apply(view, "take"), lambda _: self.refresh())

    def _sync_manual(self):
        if self.app.busy:
            return
        if not self.titles:
            self.app.show_error(ManagerError("尚未探测到任何可同步的游戏存档。"))
            return
        picked = ManualSyncPickerDialog(
            self.window, self.dashboard["sources"], self.titles,
            initial_title=self._current_title(), default_target=self.dashboard["target_id"],
        ).result
        if not picked:
            return
        src_id, dst_id, title = picked
        self.task(lambda: self.manager.save_plan(src_id, dst_id, title), self.confirm_sync)

    def _backup_selected(self):
        if self.app.busy:
            return
        selected = self.source_tree.selection()
        title = self._current_title()
        if not selected or not title:
            self.app.show_error(ManagerError("请先在上方列表选中一个有存档的来源。"))
            return
        self.task(lambda: self.manager.save_backup(selected[0], title), lambda _: self.refresh())

    def _add_custom(self):
        if self.app.busy:
            return
        runtime = self.manager.runtime
        initial = runtime.external_roots()[0] if runtime.sandbox else Path.home()
        folder = filedialog.askdirectory(parent=self.window, title="选择自定义存档 data 目录", initialdir=str(initial))
        if not folder:
            return
        self.task(lambda: self.manager.save_add_root(Path(folder)), lambda _: self.refresh())

    def _remove_custom(self):
        if self.app.busy:
            return
        selected = self.source_tree.selection()
        if not selected or not selected[0].startswith("custom:"):
            self.app.show_error(ManagerError("请先选中一个自定义存档来源后再移除。"))
            return
        self.task(lambda: self.manager.save_remove_root(selected[0]), lambda _: self.refresh())

    def _restore_selected(self):
        if self.app.busy:
            return
        selected = self.snap_tree.selection()
        if not selected:
            self.app.show_error(ManagerError("请先在下方列表选中一份历史快照。"))
            return
        snap_id = selected[0]
        target_id = RestoreTargetDialog(
            self.window, self.dashboard["sources"], default_target=self.dashboard["target_id"],
        ).target_id
        if not target_id:
            return
        self.task(lambda: self.manager.save_restore_plan(snap_id, target_id), self.confirm_sync)
