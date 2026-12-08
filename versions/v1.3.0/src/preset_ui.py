"""F1 画质预设方案管理弹窗。"""

import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from fsops import ManagerError
from presets import DarnerRunningError, PresetStore, read_settings, settings_values
from save_ui import BG, INK, center_window


class PresetDialog:
    def __init__(self, parent, app):
        self.app = app
        self.store = PresetStore(app.manager.runtime)
        self.plan = None
        self.window = tk.Toplevel(parent, bg=BG)
        self.window.title("F1 画质预设方案管理")
        self.window.transient(parent)
        self.window.geometry("780x560")
        self.window.minsize(660, 480)
        self.window.columnconfigure(0, weight=1)
        self.window.rowconfigure(3, weight=1)
        self.status = tk.StringVar()
        ttk.Label(self.window, textvariable=self.status, wraplength=720, justify="left").grid(
            row=0, column=0, sticky="ew", padx=16, pady=(16, 10))
        bar = ttk.Frame(self.window)
        bar.grid(row=1, column=0, sticky="ew", padx=16)
        self.names = ttk.Combobox(bar, state="readonly", width=25)
        self.names.pack(side="left", fill="x", expand=True)
        self.names.bind("<<ComboboxSelected>>", lambda _: self.preview())
        for text, command in (("保存当前为预设", self.save), ("重命名", self.rename),
                              ("删除", self.delete), ("刷新", self.refresh)):
            ttk.Button(bar, text=text, command=command).pack(side="left", padx=(6, 0))
        ttk.Label(self.window, text="键值差异（当前 → 目标设置）").grid(
            row=2, column=0, sticky="w", padx=16, pady=(12, 6))
        content = ttk.Frame(self.window)
        content.grid(row=3, column=0, sticky="nsew", padx=16)
        content.columnconfigure(0, weight=1)
        content.rowconfigure(0, weight=1)
        self.diff = tk.Text(content, wrap="word", foreground=INK, relief="flat", padx=8, pady=8)
        self.diff.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(content, command=self.diff.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.diff.configure(yscrollcommand=scroll.set, state="disabled")
        actions = ttk.Frame(self.window)
        actions.grid(row=4, column=0, sticky="ew", padx=16, pady=14)
        self.apply_button = ttk.Button(actions, text="备份并应用预设", command=self.apply,
                                       style="Primary.TButton")
        self.apply_button.pack(side="left")
        ttk.Button(actions, text="恢复上一份自动备份", command=self.restore).pack(side="left", padx=8)
        ttk.Button(actions, text="关闭", command=self.window.destroy).pack(side="right")
        self.refresh()
        self.window.bind("<Escape>", lambda _: self.window.destroy())
        center_window(self.window, parent)
        self.window.grab_set()
        parent.wait_window(self.window)

    def error(self, error):
        if isinstance(error, DarnerRunningError):
            messagebox.showwarning("请先关闭游戏", str(error), parent=self.window)
        else:
            # 沿用主窗口的错误文本，保持文件占用等错误提示一致。
            from ui import error_text

            messagebox.showerror("画质预设操作未完成", error_text(error), parent=self.window)

    def render(self, text):
        self.diff.configure(state="normal")
        self.diff.delete("1.0", "end")
        self.diff.insert("1.0", text)
        self.diff.configure(state="disabled")

    def refresh(self):
        self.plan = None
        self.apply_button.state(["disabled"])
        try:
            selected = self.names.get()
            names = self.store.names()
            self.names.configure(values=names)
            self.names.set(selected if selected in names else (names[0] if names else ""))
            count = len(settings_values(read_settings(self.store.settings)))
            self.status.set(f"配置文件　{self.store.settings}\n共 {count} 个键。应用前自动备份，保留最近 10 份。")
            if self.names.get():
                self.preview()
            else:
                self.render("请先将当前 F1 设置保存为命名预设，例如流畅档、画质档或截图档。")
        except (ManagerError, OSError) as error:
            self.status.set(str(error))
            self.render(str(error))

    def preview(self):
        self.plan = None
        self.apply_button.state(["disabled"])
        try:
            self.plan = self.store.preview(self.names.get())
            self.render_plan(self.plan)
            self.apply_button.state(["!disabled"])
        except (ManagerError, OSError) as error:
            self.render(str(error))

    def render_plan(self, plan):
        lines = [f"{key}\n  {before if before is not None else '（缺失）'} → "
                 f"{after if after is not None else '（移除）'}" for key, before, after in plan.changes]
        self.render("\n\n".join(lines) or "键值一致。应用仍会完整替换文件，包括注释、顺序与格式。")

    def save(self):
        name = simpledialog.askstring("保存画质预设", "预设名称", parent=self.window)
        if name is None:
            return
        try:
            self.store.save(name)
            self.names.set(name)
            self.refresh()
            self.app.log(f"已保存画质预设 “{name}”。")
        except (ManagerError, OSError) as error:
            self.error(error)

    def rename(self):
        selected = self.names.get()
        if not selected:
            return
        name = simpledialog.askstring("重命名画质预设", "新名称", initialvalue=selected, parent=self.window)
        if name is None:
            return
        try:
            self.store.rename(selected, name)
            self.names.set(name)
            self.refresh()
        except (ManagerError, OSError) as error:
            self.error(error)

    def delete(self):
        selected = self.names.get()
        if not selected or not messagebox.askyesno("删除预设", f"删除预设 “{selected}”？", parent=self.window):
            return
        try:
            self.store.delete(selected)
            self.refresh()
        except (ManagerError, OSError) as error:
            self.error(error)

    def apply(self):
        if self.plan is not None:
            self.execute(self.plan)

    def restore(self):
        try:
            plan = self.store.preview(restore=True)
            self.plan = None
            self.apply_button.state(["disabled"])
            self.render_plan(plan)
            self.execute(plan)
        except (ManagerError, OSError) as error:
            self.error(error)

    def execute(self, plan):
        action = "恢复上一份自动备份" if plan.restore else f"应用预设 “{plan.name}”"
        if not messagebox.askyesno("确认画质设置切换", f"{action}？\n当前设置会先自动备份。", parent=self.window):
            self.refresh()
            return
        try:
            self.store.apply(plan)
            self.app.log(f"已{action}，原配置已自动备份。")
            self.refresh()
        except (ManagerError, OSError) as error:
            self.error(error)
            self.refresh()
