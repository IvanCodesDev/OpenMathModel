"""Per-run isolated workspace and filesystem-backed artifact store.

Security invariants (see repo security rules on paths):

- Every resolved path MUST stay inside the workspace root; ``..``, absolute
  paths and drive changes are rejected AFTER normalization, not by string
  matching.
- Writes go through an atomic temp-file + replace so a crash never leaves a
  half-written file that later reads would trust.
- A byte quota bounds total workspace size so a runaway tool cannot fill the
  disk.

The workspace root defaults to ``<repo>/runs/workspaces/<run_id>`` which is
covered by .gitignore (``runs/``): run products never enter git.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import BinaryIO

from omm_agent_core import ArtifactRef


class WorkspaceViolation(Exception):
    """A path escaped the workspace or exceeded its quota."""


def dependency_files(
    dependencies: dict[str, list[ArtifactRef]], folder: str,
) -> Iterator[tuple[str, ArtifactRef]]:
    """Yield the paths a branch receives, in declared dependency order."""
    for index, refs in enumerate(dependencies.values(), 1):
        for ref in refs:
            name = Path(ref.uri.replace("\\", "/")).name
            yield f"data/{folder}/{index}/{name}", ref


class TaskWorkspace:
    def __init__(
        self,
        root: str | os.PathLike[str],
        run_id: str,
        quota_bytes: int = 256 * 1024 * 1024,
        *, directory_name: str | None = None,
    ) -> None:
        self.run_id = run_id
        self.root = (Path(root) / (directory_name or run_id)).resolve()
        self._is_run_root = directory_name is None
        self.quota_bytes = quota_bytes
        self._source_inputs: dict[Path, bytes] = {}
        self.root.mkdir(parents=True, exist_ok=True)

    # -- path safety --------------------------------------------------------

    def resolve(self, relative: str | os.PathLike[str]) -> Path:
        """Resolve a workspace-relative path, refusing escapes."""
        candidate = Path(relative)
        if candidate.is_absolute():
            raise WorkspaceViolation(f"absolute paths are not allowed: {relative!r}")
        resolved = (self.root / candidate).resolve()
        if resolved != self.root and self.root not in resolved.parents:
            raise WorkspaceViolation(f"path escapes workspace: {relative!r}")
        return resolved

    # -- io ------------------------------------------------------------------

    def file_states(self) -> dict[Path, tuple[int, int]]:
        """Snapshot regular files. Record links and special files with size -1, without traversing them."""
        states: dict[Path, tuple[int, int]] = {}
        pending = [self.root]
        while pending:
            folder = pending.pop()
            try:
                with os.scandir(folder) as entries:
                    for entry in entries:
                        path = Path(entry.path)
                        try:
                            meta = entry.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        except PermissionError:
                            states[path] = (-1, 0)
                            continue
                        if stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
                            states[path] = (-1, meta.st_mtime_ns)
                        elif stat.S_ISDIR(meta.st_mode):
                            pending.append(path)
                        else:
                            size = meta.st_size if stat.S_ISREG(meta.st_mode) else -1
                            states[path] = (size, meta.st_mtime_ns)
            except FileNotFoundError:
                continue
            except PermissionError:
                states[folder] = (-1, 0)
        return states

    def used_bytes(self) -> int:
        return sum(size for size, _ in self.file_states().values() if size >= 0)

    def read_snapshot_file(self, path: Path, state: tuple[int, int]) -> bytes:
        """Read at most the size already approved for artifact capture."""
        if state[0] < 0 or self.resolve(path.relative_to(self.root)) != path:
            raise WorkspaceViolation("产物路径指向链接或特殊文件")
        meta = path.lstat()
        if not stat.S_ISREG(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & 0x400:
            raise WorkspaceViolation("产物不是普通文件")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            if not os.path.samestat(meta, opened) or (opened.st_size, opened.st_mtime_ns) != state:
                raise WorkspaceViolation("产物在采集前发生了变化")
            data = stream.read(state[0] + 1)
            if len(data) != state[0] or os.fstat(stream.fileno()).st_mtime_ns != state[1]:
                raise WorkspaceViolation("产物在采集期间发生了变化")
        return data

    def write_bytes(self, relative: str, content: bytes) -> Path:
        target = self.resolve(relative)
        replaced_bytes = target.stat().st_size if target.is_file() else 0
        if self.used_bytes() - replaced_bytes + len(content) > self.quota_bytes:
            raise WorkspaceViolation(
                f"workspace quota exceeded ({self.quota_bytes} bytes)"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        # A temporary sibling must also fit when the destination name is a full digest.
        temp = target.parent / f".{uuid.uuid4().hex}.tmp"
        handle = temp.open("xb")
        try:
            with handle:
                handle.write(content)
            os.replace(temp, target)  # atomic on the same volume
        finally:
            temp.unlink(missing_ok=True)
        return target

    def write_text(self, relative: str, content: str, encoding: str = "utf-8") -> Path:
        return self.write_bytes(relative, content.encode(encoding))

    def read_bytes(self, relative: str) -> bytes:
        return self.resolve(relative).read_bytes()

    def read_text(self, relative: str, encoding: str = "utf-8") -> str:
        return self.resolve(relative).read_text(encoding=encoding)

    def protect_input(self, relative: str, content: bytes) -> None:
        """Keep verified input bytes outside the model's working directory."""
        self._source_inputs[self.resolve(relative).relative_to(self.root)] = content

    def is_source_input(self, relative: str) -> bool:
        return bool(self._source_inputs) and (
            self.resolve(relative).relative_to(self.root) in self._source_inputs
        )

    def worksheet_paths(self, relative: str) -> list[str]:
        """Read the worksheet index registered alongside this original input."""
        book = self.resolve(relative).relative_to(self.root)
        if book not in self._source_inputs or not book.name.startswith("原表-"):
            return []
        manifest = self._source_inputs.get(book.with_name(".worksheet-views.json"))
        if not manifest:
            return []
        try:
            names = json.loads(manifest)
        except ValueError:
            return []
        if not isinstance(names, dict):
            return []
        return [(book.parent / name).as_posix() for name in names
                if Path(name).name == name and name.lower().endswith(".csv")
                and book.parent / name in self._source_inputs]

    def restore_source_inputs(self) -> list[str]:
        changed = []
        for relative, source in self._source_inputs.items():
            path = self.resolve(relative)
            if path != self.root / relative:
                raise WorkspaceViolation(f"输入路径已改变：{relative}")
            if path.is_file() and path.stat().st_size == len(source):
                with path.open("rb") as handle:
                    if handle.read(len(source) + 1) == source:
                        continue
            self.write_bytes(relative.as_posix(), source)
            changed.append(relative.as_posix())
        return changed

    def exists(self, relative: str) -> bool:
        try:
            return self.resolve(relative).exists()
        except WorkspaceViolation:
            return False

    def list_files(self) -> list[str]:
        return sorted(
            path.relative_to(self.root).as_posix()
            for path, (size, _) in self.file_states().items() if size >= 0
        )

    def discard(self, paths: Iterable[str]) -> list[str]:
        """删掉工作区里的这些文件，返回真删掉的那些（收尾运行通过后清理失败运行留下的文件）。

        只删工作区根内的普通文件：越界或绝对路径、目录、不存在的文件一律跳过，不抛。
        """
        removed: list[str] = []
        for relative in paths:
            try:
                candidate = Path(relative)
                if candidate.is_absolute() or ".." in candidate.parts or not candidate.name:
                    continue
                if self.is_source_input(relative):
                    continue
                # Unlink a file link itself. Resolving the leaf could remove its input target.
                target = self.resolve(candidate.parent) / candidate.name
                if not target.is_symlink() and not target.is_file():
                    continue
                target.unlink()
            except (WorkspaceViolation, OSError):
                continue
            removed.append(relative)
        return removed

    def delete(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)
        if self._is_run_root:
            shutil.rmtree(self._lane_base(), ignore_errors=True)

    def _lane_base(self) -> Path:
        run_key = hashlib.sha256(self.run_id.encode()).hexdigest()[:24]
        return self.root.parent / ".lanes" / run_key

    @staticmethod
    def _lane_name(key: str) -> str:
        return hashlib.sha256(key.encode()).hexdigest()[:24]

    def existing_lane(self, key: str) -> TaskWorkspace:
        """Open a checkpoint without creating a missing lane or restoring any inputs."""
        base = self._lane_base()
        name = self._lane_name(key)
        path = base / name
        if not path.is_dir() or path.resolve() != path.absolute():
            raise WorkspaceViolation("待恢复的分支工作区不存在或已被替换")
        return TaskWorkspace(base, self.run_id, self.quota_bytes, directory_name=name)

    def for_lane(self, key: str, experiment: str | None, dependencies: dict[str, list[ArtifactRef]],
                 read_artifact: Callable[[ArtifactRef], BinaryIO | None], *, paper: bool = False,
                 resume: bool = False) -> TaskWorkspace:
        """Materialize an isolated attempt from the accepted experiment and dependency files."""
        if resume:
            # The key comes from the original LANE_STARTED event. Never create an
            # empty replacement for the files that a replayed ws_write already produced.
            target = self.existing_lane(key)
            target._source_inputs.update(self._source_inputs)
            target.restore_source_inputs()
            return target
        base = self._lane_base()
        target = TaskWorkspace(
            base, self.run_id, self.quota_bytes, directory_name=self._lane_name(key)
        )
        if any(target.root.iterdir()):
            raise WorkspaceViolation("分支工作区标识已使用")
        size = 0

        def copy(source: Path, shared: bool) -> None:
            nonlocal size
            if not source.is_dir():
                raise WorkspaceViolation("上游分支工作区缺失")
            for folder, dirs, files in os.walk(source):
                relative = Path(folder).relative_to(source)
                dirs[:] = [d for d in dirs if not d.startswith(".") and d not in ("artifacts", "steps")]
                if shared and not relative.parts:
                    dirs[:] = [d for d in dirs if d in ("data", "cleaned", "refs")]
                    continue
                for name in files:
                    file = Path(folder) / name
                    if name.startswith(".") or not file.is_file():
                        continue
                    if not file.resolve().is_relative_to(source):
                        raise WorkspaceViolation("分支输入超出来源工作区")
                    size += file.stat().st_size
                    if size > target.quota_bytes:
                        raise WorkspaceViolation("分支输入超过工作区容量")
                    dest = target.resolve(relative / name)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, dest)

        source = self.root if experiment is None else self.existing_lane(experiment).root
        copy(source, shared=experiment is None)
        folder = "validation-inputs" if experiment else "lane-inputs"
        for path, ref in dependency_files(dependencies, folder):
            if target.exists(path):
                raise WorkspaceViolation(f"分支结果文件重名：{path}")
            stream = read_artifact(ref)
            if stream is None and paper:
                continue  # The paper evidence reader diagnoses and repairs missing sources.
            if stream is None:
                raise WorkspaceViolation(f"缺少已采用的分支产物 {ref.artifact_id}")
            with stream:
                if ref.size > target.quota_bytes - size:
                    raise WorkspaceViolation("分支输入超过工作区容量")
                data = stream.read(ref.size + 1)
            if len(data) != ref.size or hashlib.sha256(data).hexdigest() != ref.sha256:
                if paper:
                    continue
                raise WorkspaceViolation(f"分支输入未通过哈希核验：{ref.artifact_id}")
            size += len(data)
            target.write_bytes(path, data)
        target._source_inputs.update(self._source_inputs)
        target.restore_source_inputs()
        return target


class WorkspaceArtifactStore:
    """ArtifactStore port backed by the run workspace.

    Content is addressed under ``artifacts/<artifact_id>/<name>`` inside the
    workspace; the URI is the plain filesystem path for now. When
    packages/contracts formalizes artifact URIs (object storage), this class
    is the single place to adapt.
    """

    def __init__(self, workspace: TaskWorkspace) -> None:
        self._workspace = workspace
        self._write_lock = threading.Lock()

    def put(
        self,
        run_id: str,
        kind: str,
        name: str,
        content: bytes,
        media_type: str,
        producer_step: str,
    ) -> ArtifactRef:
        artifact_id = f"art_{uuid.uuid4().hex[:12]}"
        safe_name = Path(name).name  # strip any directory part from tool input
        # Parallel lanes publish to the same run store. The quota check and
        # atomic write must observe the same remaining space.
        with self._write_lock:
            stored = self._workspace.write_bytes(f"artifacts/{artifact_id}/{safe_name}", content)
        return ArtifactRef(
            artifact_id=artifact_id,
            kind=kind,
            uri=str(stored),
            sha256=hashlib.sha256(content).hexdigest(),
            size=len(content),
            media_type=media_type,
            producer_step=producer_step,
        )

    def import_file(
        self, source: Path, kind: str, media_type: str, producer_step: str
    ) -> ArtifactRef:
        return self.put(
            run_id=self._workspace.run_id,
            kind=kind,
            name=source.name,
            content=source.read_bytes(),
            media_type=media_type,
            producer_step=producer_step,
        )
