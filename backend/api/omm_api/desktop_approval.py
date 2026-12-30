"""One native, default-deny approval. Runs outside the WebView and the model."""

from __future__ import annotations

import ctypes
import subprocess
import sys


def confirm(message: str) -> bool:
    title = "OpenMathModel · 本机操作确认"
    if sys.platform == "win32":
        # YESNO | ICONWARNING | DEFBUTTON2 | SETFOREGROUND | TOPMOST.
        choice = ctypes.windll.user32.MessageBoxW(None, message, title, 0x50134)
        return choice == 6
    if sys.platform == "darwin":
        script = """
on run argv
    display dialog (item 1 of argv) with title "OpenMathModel" ¬
        buttons {"取消", "允许一次"} default button "取消" cancel button "取消" with icon caution
end run
"""
        return subprocess.run(["/usr/bin/osascript", "-e", script, message]).returncode == 0
    return False


if __name__ == "__main__":
    if confirm(sys.argv[1]):
        print("APPROVED")
