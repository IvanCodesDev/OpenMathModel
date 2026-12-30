"""Read accepted stage evidence by immutable artifact IDs, never by latest filename."""
from __future__ import annotations

import csv
import hashlib
import io
import re
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import PurePosixPath
from typing import IO, Any

from omm_contracts.v1.sandbox_run_report import EnvFingerprint
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from .blobstore import ArtifactBlobStore, local_content_digest
from .evidence_recovery import validation_snapshot
from .json_table import json_records, pointer_hints_many
from .orm import ArtifactRow
from .stage_tables import query_table_batch, table_preview


class EvidenceReadError(ValueError):
    def __init__(self, code: str, detail: str):
        super().__init__(detail)
        self.code = code


def _evidence_buffer(*, table: bool, limit: int) -> IO[bytes]:
    if not table:
        return io.BytesIO()  # Hard limit enforced before each write.
    # Python 3.10's spool lacks the IO methods required by TextIOWrapper.
    # Tables may exceed the memory cap, so fall back to a real temporary file.
    if not hasattr(tempfile.SpooledTemporaryFile, "readable"):
        return tempfile.TemporaryFile(mode="w+b")
    return tempfile.SpooledTemporaryFile(max_size=limit, mode="w+b")


def adopted_device_fingerprint(body: Mapping, language: str) -> EnvFingerprint | None:
    """Read only the environment bound to the adopted job in this stage version and lane."""
    target = body.get("device_execution")
    report = body.get("sandbox_report")
    if (
        language not in ("python", "r")
        or not isinstance(target, Mapping)
        or not isinstance(report, Mapping)
        or report.get("status") != "passed"
    ):
        return None
    try:
        fingerprint = EnvFingerprint.model_validate(report.get("env_fingerprint"))
    except ValidationError:
        return None
    device = fingerprint.execution_device
    if (
        device is None
        or not fingerprint.version
        or fingerprint.runtime != language
        or device.job_id != target.get("job_id")
        or device.device_id != target.get("device_id")
        or (device.isolation.value == "linux-podman-cdi-v1") != (device.cuda is not None)
        or (
            device.cuda is not None
            and device.package_versions.get("torch") != device.cuda.torch_version
        )
    ):
        return None
    return fingerprint


def _selected(prior, problems):
    for stage, key in (("EXPERIMENTING", "sandbox_report"), ("VALIDATING", "robustness")):
        output = prior.get(stage)
        branches = output.get("lane_outputs") if isinstance(output, Mapping) else None
        if isinstance(branches, dict):
            for lane_id, part in branches.items():
                yield from _selected_stage(stage, key, part, problems, lane_id)
        else:
            yield from _selected_stage(stage, key, output, problems)


def _selected_stage(
    stage: str, key: str, output: object, problems: list[tuple[str, str, str, str]],
    lane_id: str | None = None,
) -> Iterator[tuple[str, str, bool, str, str | None]]:
    report = output.get(key) if isinstance(output, Mapping) else None
    if not isinstance(report, Mapping):
        if isinstance(output, Mapping):
            problems.append((stage, "missing_manifest", "没有已采用的产物清单", ""))
        else:
            problems.append((stage, "missing_stage_result", "缺少阶段结果，无法核验原始证据版本", ""))
        return
    if (stage == "VALIDATING" and report.get("executed") is False
            and isinstance(report.get("reason"), str) and report["reason"].strip()
            and report.keys() <= {"executed", "reason"}):
        scope = f"子问题 {lane_id}：" if lane_id else ""
        problems.append((stage, "validation_not_executed", f"{scope}未取得检验结果：{report['reason']}", ""))
        return
    code_id = report.get("final_code_artifact")
    ids = report.get("adopted_artifacts", report.get("produced_artifacts"))
    if not isinstance(code_id, str) or not code_id:
        problems.append((stage, "missing_code", "未登记最终代码产物", ""))
    if not isinstance(ids, list) or any(not isinstance(ident, str) for ident in ids):
        problems.append((stage, "invalid_manifest", "产物清单无效", ""))
        ids = []
    elif "adopted_artifacts" in report:
        produced = report.get("produced_artifacts")
        if not isinstance(produced, list) or any(ident not in produced for ident in ids):
            problems.append((stage, "invalid_manifest", "采用清单包含未登记的产物", ""))
            ids = []
    for ident in dict.fromkeys(x for x in [code_id, *ids] if isinstance(x, str) and x):
        yield stage, ident, ident == code_id, str(report.get("status") or "unknown"), lane_id


class StageEvidenceReader:
    # Context size guards, not execution or model-call budgets.
    MAX_FILE_BYTES = 2 * 1024 * 1024
    MAX_TEXT_CHARS = 80_000
    MAX_TOTAL_CHARS = 240_000
    TEXT_SUFFIXES = frozenset({".py", ".r", ".m", ".csv", ".tsv", ".json", ".txt"})

    def __init__(self, blobs: ArtifactBlobStore, bind, run_id: str, project_id: str):
        self.blobs, self.bind = blobs, bind
        self.run_id, self.project_id = run_id, project_id

    def _row(self, session: Session, ident: str) -> ArtifactRow | None:
        return session.scalar(select(ArtifactRow).where(
            ArtifactRow.id == ident, ArtifactRow.run_id == self.run_id,
            ArtifactRow.project_id == self.project_id, ArtifactRow.status == "READY",
        ))

    def _selection(self, session, prior, failures):
        yield from _selected(prior, failures)
        experiment = prior.get("EXPERIMENTING")
        baseline = experiment.get("device_baseline") if isinstance(experiment, Mapping) else None
        if isinstance(baseline, Mapping):
            ident = baseline.get("artifact_id")
            row = self._row(session, ident)
            if row and row.sha256 and row.sha256 == baseline.get("sha256"):
                yield "EXPERIMENTING", row.id, False, "verified_device_baseline", None
            else:
                failures.append(("EXPERIMENTING", "invalid_device_report", "设备报告与已复核版本不一致", ident))
            for ref in baseline.get("output_files") or ():
                if ref["artifact_id"] == ident:
                    continue
                attachment = self._row(session, ref["artifact_id"])
                if attachment and attachment.sha256 == ref["sha256"]:
                    yield "EXPERIMENTING", attachment.id, False, "verified_device_baseline", None
                else:
                    failures.append(("EXPERIMENTING", "invalid_device_output", "设备产物与已复核版本不一致", ref["artifact_id"]))
        spec = validation_snapshot(self.run_id, self.project_id, prior.get("VALIDATING"))
        if spec is None:
            return
        row = self._row(session, spec.artifact_id)
        if row is None:
            return
        if row.sha256 != spec.sha256:
            failures.append(("VALIDATING", "invalid_hash", "恢复快照与阶段记录不一致", row.id))
            return
        yield "VALIDATING", row.id, False, "persisted_result_snapshot", None

    @contextmanager
    def _verified_text(self, row, *, table):
        if not row.sha256 or not re.fullmatch(r"[0-9a-f]{64}", row.sha256):
            raise EvidenceReadError("invalid_hash", "缺少有效哈希")
        if local_content_digest(row.uri, row.sha256) is None:
            raise EvidenceReadError("invalid_uri", "内容地址与登记哈希不一致")
        # Always decode the exact bytes that passed the digest check, without
        # reopening a potentially non-seekable or mutable remote blob.
        with _evidence_buffer(table=table, limit=self.MAX_FILE_BYTES) as snapshot:
            handle = self.blobs.open(row.sha256)
            if handle is None:
                raise EvidenceReadError("content_missing", "内容缺失")
            digest = hashlib.sha256()
            with handle:
                while chunk := handle.read(128 * 1024):
                    if not table and snapshot.tell() + len(chunk) > self.MAX_FILE_BYTES:
                        raise EvidenceReadError("file_too_large", "超出文本核验大小，未读取其内容")
                    digest.update(chunk)
                    snapshot.write(chunk)
            if digest.hexdigest() != row.sha256:
                raise EvidenceReadError("content_corrupt", "内容哈希不匹配")
            snapshot.seek(0)
            with io.TextIOWrapper(snapshot, encoding="utf-8-sig", newline="") as text:
                yield text

    def __call__(self, prior: Mapping) -> dict:
        sources, manifest, failures = {}, [], []
        pending = []
        with Session(self.bind) as session:
            for stage, ident, is_code, status, lane_id in self._selection(session, prior, failures):
                row = self._row(session, ident)
                if row is None:
                    failures.append((stage, "artifact_unavailable", "不可用或不属于本次运行", ident))
                    continue
                entry = {"stage": stage, "artifact_id": ident, "name": row.name, "sha256": row.sha256,
                         "included": False, "execution_status": status, "hash_verified": False}
                if status == "verified_device_baseline":
                    basis = prior["EXPERIMENTING"]["device_baseline"]
                    entry["device_id"] = basis["device_id"]
                    entry["job_id"] = basis["job_id"]
                    if basis.get("execution_receipt"):
                        entry["execution_receipt"] = basis["execution_receipt"]
                if lane_id is not None:
                    entry["lane_id"] = lane_id
                manifest.append(entry)
                suffix = PurePosixPath(row.name.replace("\\", "/")).suffix.lower()
                if not is_code and suffix not in self.TEXT_SUFFIXES:
                    entry["reason"] = "非文本产物，保留来源但不作为文本证据"
                    continue
                delimiter = {".tsv": "\t", ".csv": ","}.get(suffix)
                pending.append((row, entry, delimiter))

            # Keep scripts and short summaries visible across both stages before allocating
            # the shared preview to large tables. Output order still follows the adopted IDs.
            pending.sort(key=lambda item: (item[2] is not None, item[0].size_bytes or 0))
            remaining = self.MAX_TOTAL_CHARS
            for row, entry, delimiter in pending:
                ident, stage = entry["artifact_id"], entry["stage"]
                limit = min(remaining, self.MAX_TEXT_CHARS)
                try:
                    with self._verified_text(row, table=delimiter is not None) as stream:
                        entry["hash_verified"] = True
                        if delimiter is not None:
                            excerpt, truncated, table = table_preview(stream, delimiter, limit)
                            if table is not None:
                                entry["table"] = table
                            elif truncated and not excerpt.strip():
                                stream.seek(0)
                                if not any(chunk.strip() for chunk in iter(lambda: stream.read(64 * 1024), "")):
                                    raise EvidenceReadError("empty_text", "文本为空")
                        else:
                            content = stream.read()
                            if not content.strip():
                                raise EvidenceReadError("empty_text", "文本为空")
                            if PurePosixPath(row.name).suffix.lower() == ".json":
                                try:
                                    records, entry["table"] = json_records(content)
                                    records.close()
                                except (ValueError, RecursionError) as exc:
                                    raise EvidenceReadError("unreadable_text", "JSON 无法无歧义解析") from exc
                            excerpt, truncated = content[:limit], len(content) > limit
                        if not truncated and not excerpt.strip():
                            raise EvidenceReadError("empty_text", "文本为空")
                except EvidenceReadError as exc:
                    failures.append((stage, exc.code, str(exc), ident))
                    continue
                except UnicodeDecodeError:
                    failures.append((stage, "unreadable_text", "不是可读取的 UTF-8 文本", ident))
                    continue
                except OSError:
                    failures.append((stage, "storage_unavailable", "暂时无法读取，请先恢复存储访问", ident))
                    continue

                remaining -= len(excerpt)
                entry.update(included=bool(excerpt), truncated=truncated)
                if truncated:
                    failures.append((stage, "text_truncated", "仅展示部分内容，全文核验未完成", ident))
                if excerpt:
                    label = f"{stage}/{entry['lane_id']}" if "lane_id" in entry else stage
                    role = (f"{label} 阶段记录引用的产物 {row.name}；SHA256={row.sha256}；"
                            f"执行状态={entry['execution_status']}（来源核验不代表实验或检验通过）")
                    if truncated:
                        role += "；仅节选，未展示部分不能判为缺失"
                    sources[stage, ident] = {"id": f"artifact:{ident}", "role": role, "text": excerpt}
        problems = [{"stage": stage, "code": code, "detail": f"{stage} "
                     + (f"产物 {ident} " if ident else "") + detail, "artifact_id": ident}
                    for stage, code, detail, ident in failures]
        ordered = [sources[key] for entry in manifest if (key := (entry["stage"], entry["artifact_id"])) in sources]
        return {"sources": ordered, "manifest": manifest, "issues": [row["detail"] for row in problems],
                "problems": problems, "status": "incomplete" if problems else "verified"}

    def lookup_table(self, prior, entry, *, filters, columns, start_row=1, limit=8, record=None, quote=""):
        return self.lookup_table_pages(
            prior, entry, filters=filters, columns=columns, start_row=start_row, limit=limit,
            record=record, quote=quote, page_count=1,
        )[0]

    def lookup_table_pages(
        self, prior: Mapping[str, Any], entry: Mapping[str, Any], *,
        filters: Mapping[str, str], columns: list[str], page_count: int,
        start_row: int = 1, limit: int = 8, record: int | None = None, quote: str = "",
    ) -> list[dict[str, Any]]:
        query = dict(filters=filters, columns=columns, start_row=start_row, limit=limit,
                     record=record, quote=quote)
        result = self.lookup_table_batch(prior, entry, [query], page_count=page_count)[0]
        if isinstance(result, ValueError):
            raise result
        return result

    def lookup_table_batch(
        self, prior: Mapping[str, Any], entry: Mapping[str, Any], queries: list[dict[str, Any]],
        *, page_count: int = 1,
    ) -> list[list[dict[str, Any]] | ValueError]:
        """Bind the whole batch to one freshly verified, currently adopted artifact."""
        ident = entry["artifact_id"]
        try:
            with Session(self.bind) as session:
                if not any(stage == entry["stage"] and selected == ident
                           for stage, selected, _, _, _ in self._selection(session, prior, [])):
                    raise EvidenceReadError(
                        "artifact_unavailable", "结果表不属于当前采用清单或该版本已登记恢复快照"
                    )
                row = self._row(session, ident)
                if row is None or row.sha256 != entry["sha256"]:
                    raise EvidenceReadError("artifact_unavailable", "结果表版本已变化或不可用")
                suffix = PurePosixPath(row.name.replace("\\", "/")).suffix.lower()
                if suffix not in (".csv", ".tsv", ".json"):
                    raise ValueError("只可按记录查询 CSV、TSV 或 JSON 产物")
                with self._verified_text(row, table=suffix != ".json") as stream:
                    if suffix == ".json":
                        try:
                            records, _ = json_records(stream.read())
                        except (ValueError, RecursionError) as exc:
                            raise EvidenceReadError("unreadable_text", "JSON 无法无歧义解析") from exc
                        with records:
                            results = query_table_batch(
                                records, ",", queries, json_values=True, page_count=page_count,
                            )
                            missing = [
                                (q["filters"]["json_pointer"], pages[0])
                                for q, pages in zip(queries, results, strict=True)
                                if not isinstance(pages, ValueError) and not pages[0]["matched"]
                                and set(q["filters"]) == {"json_pointer"}
                                and q.get("record") is None and not q.get("quote")
                            ]
                            hints = pointer_hints_many(records, [key for key, _ in missing])
                            for key, page in missing:
                                if hints.get(key):
                                    page["selector_hints"] = {"json_pointer": hints[key]}
                            return results
                    return query_table_batch(
                        stream, "," if suffix == ".csv" else "\t", queries, page_count=page_count,
                    )
        except UnicodeDecodeError as exc:
            raise EvidenceReadError("unreadable_text", "结果表不是可读取的 UTF-8 文本") from exc
        except (OSError, SQLAlchemyError) as exc:
            raise EvidenceReadError("storage_unavailable", "暂时无法读取结果表") from exc
        except csv.Error as exc:
            raise ValueError("结果表无法完整解析") from exc
