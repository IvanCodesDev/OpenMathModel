"""Fixed container-side file handling for a CUDA modeling task."""

import base64
import json
import os
import stat
import sys
from pathlib import Path


def prepare(inputs: Path, work: Path, names: list[str], outputs: list[str]) -> None:
    work.mkdir(mode=0o700)
    for name in names:
        path = work / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.symlink_to(inputs / name)
    for name in outputs:
        (work / name).parent.mkdir(parents=True, exist_ok=True)


def output_bytes(work: Path, name: str, limit: int) -> bytes:
    # Keep directory descriptors while descending: the script may leave other
    # processes running. Never follow a link or block on a pipe during export.
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    folder = os.open(work, flags)
    try:
        *parents, leaf = name.split("/")
        for component in parents:
            child = os.open(component, flags, dir_fd=folder)
            os.close(folder)
            folder = child
        fd = os.open(leaf, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
                raise ValueError("invalid declared output")
            data = stream.read(limit + 1)
            if len(data) != info.st_size:
                raise ValueError("declared output changed or exceeded its limit")
            return data
    finally:
        os.close(folder)


if __name__ == "__main__":
    workspace = Path("/tmp/omm-experiment")
    if sys.argv[1] == "prepare":
        prepare(
            Path("/run/omm-inputs"), workspace, json.loads(sys.argv[2]), json.loads(sys.argv[3])
        )
    elif sys.argv[1] == "export":
        sys.stdout.buffer.write(
            base64.b64encode(output_bytes(workspace, sys.argv[2], int(sys.argv[3])))
        )
