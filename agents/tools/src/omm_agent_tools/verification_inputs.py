"""Observe Python file opens in an independent statistical check.

This detects accidental reuse/overwrite in ordinary Python scripts, including
computed paths and identical-byte writes. It is not an OS sandbox or proof that
the script actually used the opened data to compute its answer.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import sys


def main() -> None:
    control = Path(sys.argv[1])
    config = json.loads(control.read_text(encoding="utf-8"))
    sys.argv = sys.argv[2:]
    protected = {
        os.path.normcase(os.path.realpath(path)): path
        for group in ("originals", "results", "protected") for path in config.get(group, [])
    }
    opened = set()
    blocked = set()
    write_flags = os.O_WRONLY | os.O_RDWR | os.O_TRUNC | os.O_APPEND | os.O_CREAT

    def observe(event, args):
        if event == "open":
            paths = args[:1]
            writing = bool(args[2] & write_flags)
        elif event in {"os.remove", "os.rename", "os.truncate"}:
            paths = args[:2] if event == "os.rename" else args[:1]
            writing = True
        else:
            return
        for path in paths:
            if not isinstance(path, (str, bytes)):
                continue
            source = protected.get(os.path.normcase(os.path.realpath(os.fsdecode(path))))
            if source is None:
                continue
            if writing:
                blocked.add(source)
                raise PermissionError(f"独立复核只能读取 {source}，请在内存中重算并对照，不得改写输入或结果。")
            opened.add(source)

    sys.addaudithook(observe)
    try:
        runpy.run_path(sys.argv[0], run_name="__main__")
    finally:
        if blocked:
            raise PermissionError("独立复核尝试改写只读文件：" + "、".join(sorted(blocked)))
        control.with_name("opened.json").write_text(json.dumps(sorted(opened)), encoding="utf-8")


if __name__ == "__main__":
    main()
