"""E6 看板的控制面接线（设计 §14.2、§16 C10）：一条运行的事件日志 → harness 聚合器的运行级报告。

- 领域事件取 ``run_domain_events``（执行事实来源），过程事件取 ``agent_events`` 里的 run.log
  （模型调用、子代理审计、预算硬限等，与预算账本同一数据源）；报告按需现算、不入库——事件日志是
  唯一事实来源，派生报告存下来会过期（回退重做后数字就变了）。
- 费用只用模型目录里精确命中的美元单价（``ModelCatalog.pricing_usd``）；目录没收录的型号由聚合器
  列进 ``llm.unpriced_models``，一个都没收录就不给单价、费用记 None。
  ``usage.model_pricing`` 的兜底价是设置中心估算用的，E6 口径不拿别的型号的价格冒充。
- 批次导出 ``export_run_reports``：逐运行 json + markdown 与批次汇总落到 runs/ 分区（§14.2「报告落
  runs/ 分区」），可选对照上一批次写漂移；由 ``tools/e6-report.py`` 按需调用，不在执行路径里自动写。
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Optional

from omm_agent_harness.metrics import (
    aggregate_batch,
    aggregate_run,
    compare_reports,
    render_batch_markdown,
    render_markdown,
)
from omm_contracts import AgentEventType
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import model_catalog
from .orm import (
    AgentEventRow,
    DeviceExperimentAttemptRow,
    DeviceExperimentRow,
    DomainEventRow,
    TaskRunRow,
)


def _domain_events(session: Session, run_id: str) -> list[dict[str, Any]]:
    rows = session.execute(
        select(DomainEventRow)
        .where(DomainEventRow.run_id == run_id)
        .order_by(DomainEventRow.seq.asc())
    ).scalars()
    return [
        {
            "event_type": row.event_type,
            "payload": row.payload or {},
            "seq": row.seq,
            "created_at": row.created_at,
            "run_id": run_id,
        }
        for row in rows
    ]


def _process_events(session: Session, run_id: str) -> list[Mapping[str, Any]]:
    rows = session.execute(
        select(AgentEventRow.payload)
        .where(
            AgentEventRow.run_id == run_id,
            AgentEventRow.type == AgentEventType.run_log.value,
        )
        .order_by(AgentEventRow.sequence.asc())
    ).scalars()
    return [payload for payload in rows if isinstance(payload, Mapping)]


def catalog_prices(
    process_events: Iterable[Mapping[str, Any]],
) -> Optional[dict[str, dict[str, float]]]:
    """本运行用到的型号里，模型目录精确收录的美元单价（USD / 1M tokens）。

    目录不在或一个都没收录 → None。
    """
    catalog = model_catalog.current()
    if catalog is None:
        return None
    models = {
        model for payload in process_events if payload.get("kind") == "llm_call"
        and isinstance(model := payload.get("model"), str) and model
    }
    prices: dict[str, dict[str, float]] = {}
    for model in sorted(models):
        priced = catalog.pricing_usd(model)
        if priced is not None:
            prices[model] = {"input": priced[0], "output": priced[1]}
    return prices or None


def _device_experiment_metrics(session: Session, run_id: str) -> dict[str, Any]:
    """Count recorded device deliveries, with timings independent of model and sandbox use."""
    job, attempt = DeviceExperimentRow, DeviceExperimentAttemptRow
    jobs = {
        row.id: row
        for row in session.execute(
            select(job.id, job.created_at, job.status).where(job.run_id == run_id)
        )
    }
    counts: Counter[str] = Counter()
    checks: Counter[str] = Counter()
    computations: Counter[str] = Counter()
    first_claim: dict[str, int] = {}
    measured = profiled = elapsed = 0
    journaled = reported_files = reported_bytes = reused_bytes = 0
    if jobs:
        rows = session.execute(
            select(
                attempt.job_id,
                attempt.status,
                attempt.claimed_at,
                attempt.ended_at,
                attempt.execution_events,
                attempt.execution_receipt["profile_sha256"].as_string().label("fingerprint"),
                attempt.last_verification["status"].as_string().label("verification"),
            )
            .join(job, job.id == attempt.job_id)
            .where(job.run_id == run_id)
            .order_by(attempt.id)
        )
        for row in rows:
            counts[row.status] += 1
            first_claim.setdefault(row.job_id, row.claimed_at)
            profiled += int(bool(row.fingerprint))
            if row.execution_events is not None:
                journaled += 1
                for entry in row.execution_events:
                    event = entry["event"]
                    if event["kind"] == "output_transferred":
                        reported_files += 1
                        reported_bytes += event["size_bytes"]
                        reused_bytes += event["reused_bytes"]
                    elif event["kind"] == "computation_finished":
                        computations[event.get("source", "computed")] += 1
            if row.verification:
                checks[row.verification] += 1
            if row.ended_at is not None and row.ended_at >= row.claimed_at:
                measured += 1
                elapsed += row.ended_at - row.claimed_at
    waits = [
        stamp - jobs[key].created_at
        for key, stamp in first_claim.items()
        if stamp >= jobs[key].created_at
    ]
    return {
        "jobs": len(jobs),
        "jobs_by_status": dict(sorted(Counter(j.status for j in jobs.values()).items())),
        "attempts": sum(counts.values()),
        "attempts_by_status": dict(sorted(counts.items())),
        "attempts_with_profile": profiled,
        "attempts_with_event_protocol": journaled,
        "reported_computations_by_source": dict(computations) if journaled else None,
        "reported_completed_transfers": reported_files,
        "reported_output_bytes": reported_bytes if journaled else None,
        "reported_reused_bytes": reused_bytes if journaled else None,
        "last_verifications": dict(sorted(checks.items())),
        "timed_attempts": measured,
        "lease_wall_s": elapsed if measured else None,
        "jobs_with_first_claim": len(waits),
        "first_recorded_claim_wait_s": sum(waits) if waits else None,
    }


def run_metrics_report(session: Session, run: TaskRunRow) -> dict[str, Any]:
    """一条运行的 E6 报告：harness ``aggregate_run`` 的分节字典（结构见该函数）。

    运行 id / 项目 id 以运行行补齐：早于领域事件日志的老运行一条事件都没有，聚合器读不到。
    """
    process = _process_events(session, run.id)
    report = aggregate_run(
        _domain_events(session, run.id), process, prices=catalog_prices(process)
    )
    report["tools"]["device_experiments"] = _device_experiment_metrics(session, run.id)
    section = report["run"]
    section["run_id"] = run.id
    section["project_id"] = section.get("project_id") or run.project_id
    return report


def runs_without_events(session: Session, run_ids: Iterable[str]) -> set[str]:
    """一条领域事件都没有的运行：报告除了 id 全是空的，结果只能记在途，批次导出不收。"""
    ids = set(run_ids)
    if not ids:
        return set()
    having = session.execute(
        select(DomainEventRow.run_id).where(DomainEventRow.run_id.in_(ids)).distinct()
    ).scalars()
    return ids - set(having)


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    path.write_text(
        json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n",
        encoding="utf-8",
    )


def export_run_reports(
    session: Session,
    runs: Sequence[TaskRunRow],
    out_dir: Path,
    *,
    baseline: Optional[Mapping[str, Any]] = None,
) -> dict[str, Any]:
    """一批运行的 E6 报告落盘：逐运行 ``<run_id>.json`` / ``<run_id>.md``，批次汇总
    ``batch.json`` / ``batch.md``（``aggregate_batch``：计数求和、比率按求和后的分子分母重算）；
    给了上一批次的 ``batch.json`` 内容时再写 ``drift.json``
    （``compare_reports`` 数值叶子逐路径对照，即 §14.2 的 tokens / 时长 / 费用批次漂移）。
    返回批次汇总。"""
    names = {"batch", "drift"}
    for run in runs:
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", run.id)
                or run.id.casefold() in names):
            raise ValueError("运行编号重复或不能作为报告文件名")
        names.add(run.id.casefold())
    # Never mix a new report with an old drift.json or overwrite its baseline.
    if out_dir.exists() and (not out_dir.is_dir() or any(
        item.stem.casefold() in names and item.suffix.lower() in {".json", ".md"}
        for item in out_dir.iterdir()
    )):
        raise FileExistsError("报告目录已含同名文件，请用 --out 指定新的批次目录")
    out_dir.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=out_dir.parent, prefix=".e6-") as scratch:
        stage = Path(scratch) / "reports"
        stage.mkdir()
        reports: list[dict[str, Any]] = []
        for run in runs:
            report = run_metrics_report(session, run)
            reports.append(report)
            _write_json(stage / f"{run.id}.json", report)
            (stage / f"{run.id}.md").write_text(render_markdown(report), encoding="utf-8")
        batch = aggregate_batch(reports)
        (stage / "batch.md").write_text(render_batch_markdown(batch), encoding="utf-8")
        if baseline is not None:
            _write_json(stage / "drift.json", compare_reports(baseline, batch))
        _write_json(stage / "batch.json", batch)
        if not out_dir.exists():
            stage.rename(out_dir)
        else:
            # Support pre-created folders. Publish the index last, never
            # following an existing file or overwriting another export.
            for path in sorted(stage.iterdir(), key=lambda p: p.name == "batch.json"):
                with path.open("rb") as source, (out_dir / path.name).open("xb") as target:
                    shutil.copyfileobj(source, target)
    return batch
