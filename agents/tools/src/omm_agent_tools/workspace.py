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
import os
import shutil
import uuid
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import BinaryIO

from omm_agent_core import ArtifactRef


class WorkspaceViolation(Exception):
    """A path escaped the workspace or exceeded its quota."""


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

    def used_bytes(self) -> int:
        total = 0
        for path in self.root.rglob("*"):
            if path.is_file():
                total += path.stat().st_size
        return total

    def write_bytes(self, relative: str, content: bytes) -> Path:
        if self.used_bytes() + len(content) > self.quota_bytes:
            raise WorkspaceViolation(
                f"workspace quota exceeded ({self.quota_bytes} bytes)"
            )
        target = self.resolve(relative)
        target.parent.mkdir(parents=True, exist_ok=True)
        temp = target.parent / f".{target.name}.{uuid.uuid4().hex[:8]}.tmp"
        temp.write_bytes(content)
        os.replace(temp, target)  # atomic on the same volume
        return target

    def write_text(self, relative: str, content: str, encoding: str = "utf-8") -> Path:
        return self.write_bytes(relative, content.encode(encoding))

    def read_bytes(self, relative: str) -> bytes:
        return self.resolve(relative).read_bytes()

    def read_text(self, relative: str, encoding: str = "utf-8") -> str:
        return self.resolve(relative).read_text(encoding=encoding)

    def exists(self, relative: str) -> bool:
        try:
            return self.resolve(relative).exists()
        except WorkspaceViolation:
            return False

    def list_files(self) -> list[str]:
        return sorted(
            str(path.relative_to(self.root)).replace("\\", "/")
            for path in self.root.rglob("*")
            if path.is_file()
        )

    def discard(self, paths: Iterable[str]) -> list[str]:
        """删掉工作区里的这些文件，返回真删掉的那些（收尾运行通过后清理失败运行留下的文件）。

        只删工作区根内的普通文件：越界或绝对路径、目录、不存在的文件一律跳过，不抛。
        """
        removed: list[str] = []
        for relative in paths:
            try:
                target = self.resolve(relative)
            except WorkspaceViolation:
                continue
            if not target.is_file():
                continue
            try:
                target.unlink()
            except OSError:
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

    def for_lane(self, key: str, experiment: str | None, dependencies: dict[str, list[ArtifactRef]],
                 read_artifact: Callable[[ArtifactRef], BinaryIO | None], *, paper: bool = False) -> TaskWorkspace:
        """Materialize an isolated attempt from the accepted experiment and dependency files."""
        def digest(token: str) -> str:
            return hashlib.sha256(token.encode()).hexdigest()[:24]

        base = self._lane_base()
        target = TaskWorkspace(base, self.run_id, self.quota_bytes, directory_name=digest(key))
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

        copy(self.root if experiment is None else base / digest(experiment), shared=experiment is None)
        folder = "validation-inputs" if experiment else "lane-inputs"
        for index, refs in enumerate(dependencies.values(), 1):
            for ref in refs:
                name = Path(ref.uri.replace("\\", "/")).name
                path = f"data/{folder}/{index}/{name}"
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
        stored = self._workspace.write_bytes(
            f"artifacts/{artifact_id}/{safe_name}", content
        )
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
