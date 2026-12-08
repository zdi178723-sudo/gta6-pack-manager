"""GUI 入口。"""

import argparse
import ctypes
import os
import multiprocessing
import sys
import tkinter as tk
from tkinter import messagebox

from manager import PackManager
from runtime import RuntimeLock, VERSION, resolve_runtime
from ui import App, error_text


def enable_dpi():
    if os.name != "nt":
        return
    user = ctypes.windll.user32
    try:
        if not user.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            user.SetProcessDPIAware()
    except AttributeError:
        user.SetProcessDPIAware()


def main():
    parser = argparse.ArgumentParser(description="GTA6 转译包管理器", add_help=False)
    parser.add_argument("--sandbox", action="store_true")
    args = parser.parse_args()
    enable_dpi()
    root = tk.Tk()
    root.withdraw()
    lock = None
    try:
        if sys.version_info < (3, 12):
            raise RuntimeError("Python 版本过低。")
        runtime = resolve_runtime(args.sandbox)
        runtime.setup()
        lock = RuntimeLock(runtime)
        lock.acquire()
        App(root, PackManager(runtime))
        root.deiconify()
        root.mainloop()
    except Exception as error:
        messagebox.showerror(f"GTA6 转译包管理器 {VERSION}", error_text(error), parent=root)
        return 1
    finally:
        if lock:
            lock.close()
        if root.tk.call("info", "commands", "."):
            root.destroy()
    return 0


if __name__ == "__main__":
    multiprocessing.freeze_support()
    raise SystemExit(main())
