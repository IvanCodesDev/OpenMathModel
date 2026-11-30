"""Publish a workbook and its CSV worksheets together in the run's data directory."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
import zipfile
from contextlib import closing
from functools import lru_cache
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory

from omm_agent_tools import TaskWorkspace


@lru_cache(maxsize=4)
def _worksheet_headers(content: bytes) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """Locate headers and quote preceding caption cells from the registered workbook bytes."""
    from openpyxl import load_workbook

    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        if sum(entry.file_size for entry in archive.infolist()) > 64 * 1024 * 1024:
            raise ValueError("工作簿解压后超过 64 MB")
    offsets = []
    notes: list[str] = []
    remaining = 4096
    with closing(load_workbook(io.BytesIO(content), read_only=True, data_only=True, keep_links=False)) as book:
        for sheet in book.worksheets:
            sheet.reset_dimensions()
            captions = []
            start = 0
            for index, row in enumerate(islice(sheet.rows, 64)):
                filled = [cell for cell in row if cell.value is not None]
                if len(filled) >= 2:
                    if all(isinstance(cell.value, str) for cell in filled):
                        start = index
                    break
                if filled:
                    cell = filled[0]
                    if not isinstance(cell.value, str):
                        break
                    if remaining >= 0:
                        captions.append(f"{sheet.title}!{cell.coordinate} {cell.value.strip()}")
            offsets.append(start)
            if start:
                for line in captions:
                    if len(line) > remaining:
                        notes.append(line[:remaining] + "…（说明节选，详见原表）")
                        remaining = -1
                        break
                    notes.append(line)
                    remaining -= len(line)
    return tuple(offsets), tuple(notes)


def workbook_source_notes(content: bytes, name: str, artifact_id: str) -> list[str]:
    _, captions = _worksheet_headers(content)
    if not captions:
        return []
    return [f"{name} [{artifact_id}] " + "\n".join(captions)]


def _cached_views(workspace: TaskWorkspace, prefix: str, original: str, digest: str) -> list[str]:
    try:
        views = json.loads(workspace.read_text(f"{prefix}/.worksheet-views.json"))
        raw = workspace.read_bytes(f"{prefix}/{original}")
        if not isinstance(views, dict) or hashlib.sha256(raw).hexdigest() != digest:
            return []
        paths = []
        for name, expected in views.items():
            if not re.fullmatch(r'[0-9]+-[^/\\:]+\.csv', name):
                return []
            path = f"{prefix}/{name}"
            if hashlib.sha256(workspace.read_bytes(path)).hexdigest() != expected:
                return []
            paths.append(path)
        return paths
    except (FileNotFoundError, ValueError):
        return []  # Restore incomplete or older views from the registered upload.


def stage_workbook(
    workspace: TaskWorkspace, artifact_id: str, name: str, content: bytes, digest: str
) -> list[str]:
    directory = workspace.resolve(f"data/{artifact_id}")
    original = "原表-" + re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name)
    prefix = directory.relative_to(workspace.root).as_posix()
    manifest = ".worksheet-views.json"
    if directory.exists():
        if not workspace.exists(f"{prefix}/{original}"):
            raise ValueError("原表目录已被其他数据占用")
        cached = _cached_views(workspace, prefix, original, digest)
        if cached:
            return cached
    from openpyxl import load_workbook

    offsets, _ = _worksheet_headers(content)
    available = workspace.quota_bytes - workspace.used_bytes() - len(content)
    if directory.exists():
        available += workspace.resolve(f"{prefix}/{original}").stat().st_size
    with TemporaryDirectory(dir=workspace.root) as temp:
        prepared = Path(temp) / "tables"
        prepared.mkdir()
        (prepared / original).write_bytes(content)
        options = {"read_only": True, "keep_links": False}
        with (
            closing(load_workbook(io.BytesIO(content), data_only=True, **options)) as values,
            closing(load_workbook(io.BytesIO(content), data_only=False, **options)) as formulas,
        ):
            views = {}
            cell_count = 0
            for index, sheet in enumerate(values.worksheets, start=1):
                source = formulas[sheet.title]
                sheet.reset_dimensions()
                source.reset_dimensions()
                label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", sheet.title)
                target = prepared / f"{index:02d}-{label}.csv"
                has_values = False
                with target.open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.writer(handle)
                    rows = zip(sheet.rows, source.rows, strict=True)
                    for row, expressions in islice(rows, offsets[index - 1], None):
                        cell_count += max(1, len(row))
                        if cell_count > 4_000_000:
                            raise ValueError("工作表超过可处理的 400 万个单元格")
                        for value, expression in zip(row, expressions, strict=True):
                            if value.value is None and expression.data_type == "f":
                                raise ValueError(
                                    f"{sheet.title} 的 {expression.coordinate} 公式缺少缓存值。"
                                    "请重新计算并保存"
                                )
                        record = [cell.value for cell in row]
                        while record and record[-1] is None:
                            record.pop()
                        if record:
                            writer.writerow(record)
                            has_values = True
                if not has_values:
                    target.unlink()
                    continue
                views[target.name] = hashlib.sha256(target.read_bytes()).hexdigest()
                if workspace.exists(f"{prefix}/{target.name}"):
                    available += workspace.resolve(f"{prefix}/{target.name}").stat().st_size
                available -= target.stat().st_size
                if available < 0:
                    raise ValueError("工作表超过任务工作区容量")
            if not views:
                raise ValueError("工作簿中没有可读取的数据")
        (prepared / manifest).write_text(json.dumps(views, ensure_ascii=False), encoding="utf-8")
        if workspace.exists(f"{prefix}/{manifest}"):
            available += workspace.resolve(f"{prefix}/{manifest}").stat().st_size
        if available < (prepared / manifest).stat().st_size:
            raise ValueError("工作表超过任务工作区容量")
        directory.parent.mkdir(parents=True, exist_ok=True)
        try:
            prepared.rename(directory)
        except OSError:
            if not directory.is_dir() or not workspace.exists(f"{prefix}/{original}"):
                raise
            # Individual replacements are atomic. Install the manifest only after all views.
            for filename in (original, *views, manifest):
                (prepared / filename).replace(workspace.resolve(f"{prefix}/{filename}"))
        return [f"{prefix}/{key}" for key in views]
