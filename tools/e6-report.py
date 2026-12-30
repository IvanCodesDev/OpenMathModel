"""E6 看板批次导出：从控制面数据库取一批运行，按事件日志算运行级报告并落到 runs/ 分区。

设计 §14.2「报告落 runs/ 分区」。用法（仓库根，使用项目 venv 的 Python；数据库沿用
backend/api 的配置，即 OMM_DATABASE_URL 或其缺省）：
    python tools/e6-report.py --run run_xxx --run run_yyy
    python tools/e6-report.py --since 2026-09-20
    python tools/e6-report.py --since 2026-09-20 --baseline runs/e6/20260920-100000/batch.json

输出目录缺省 runs/e6/<UTC 时间戳>/：逐运行 <run_id>.json + <run_id>.md、batch.json + batch.md，
给了 --baseline（上一批次的 batch.json）时另写 drift.json。只读数据库、不改任何运行；费用按模型目录
缓存文件里精确收录的美元单价计算，与 GET /api/v1/task-runs/{run_id}/metrics 同一口径。
一条领域事件都没有的运行（早于事件日志的老运行）不进批次，在 stderr 点名。
"""

from __future__ import annotations

import argparse
import json
import math
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

UTC = timezone.utc  # noqa: UP017 (Python 3.10)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _since(value: str) -> datetime:
    try:
        if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            raise ValueError
        return datetime.strptime(value, "%Y-%m-%d").replace(tzinfo=UTC)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请使用有效的 UTC 日期 YYYY-MM-DD") from exc


def _unique_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(items) != len(result):
        raise ValueError("JSON 对象存在重复字段")
    return result


def _finite(value: Any) -> None:
    if isinstance(value, dict):
        for child in value.values():
            _finite(child)
    elif isinstance(value, list):
        for child in value:
            _finite(child)
    elif isinstance(value, (float, int)) and not math.isfinite(value):
        raise ValueError("指标须为有限数值")


def _load_baseline(path: Path) -> dict[str, Any]:
    """Accept older batch reports without review or timing fields."""
    try:
        batch = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys)
        _finite(batch)
    except (OSError, ValueError, OverflowError, RecursionError) as exc:
        raise ValueError(f"无法读取基线 {path.name}，请提供有效的 batch.json（{exc}）") from exc
    if not isinstance(batch, dict) or type(batch.get("runs")) is not int or batch["runs"] < 0:
        raise ValueError("基线需要批次报告 batch.json，runs 须为非负整数")
    outcomes = batch.get("outcomes")
    if (not isinstance(outcomes, dict)
            or any(type(n) is not int or n < 0 for n in outcomes.values())
            or sum(outcomes.values()) != batch["runs"]):
        raise ValueError("基线 outcomes 须为各状态的非负整数计数，合计应等于 runs")
    for key in ("totals", "rates", "means"):
        if key != "totals" and key not in batch:
            continue
        metrics = batch.get(key)
        if not isinstance(metrics, dict) or any(
            n is not None and (type(n) not in (int, float) or n < 0) for n in metrics.values()
        ):
            raise ValueError(f"基线 {key} 须为非负指标或 null 组成的对象")
    return batch


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Export E6 run reports into a runs/ partition.")
    parser.add_argument("--run", action="append", default=[], help="运行 id，可重复")
    parser.add_argument("--since", type=_since, help="从该日零时起（含，UTC，YYYY-MM-DD）")
    parser.add_argument("--all", action="store_true", help="库里全部运行")
    parser.add_argument("--out", type=Path, help="新批次目录，缺省 runs/e6/<UTC 时间戳>")
    parser.add_argument("--baseline", type=Path, help="上一批次的 batch.json，给了就写 drift.json")
    args = parser.parse_args(argv)
    if not (args.run or args.since or args.all):
        parser.error("至少给一个 --run、--since 或 --all")
    if any(not run.strip() for run in args.run):
        parser.error("--run 不能为空")
    try:
        args.baseline = _load_baseline(args.baseline) if args.baseline else None
    except ValueError as exc:
        parser.error(f"--baseline {exc}")
    return args


def main(argv: list[str]) -> int:
    args = _parse_args(argv)
    from omm_api import model_catalog
    from omm_api.config import get_settings
    from omm_api.db import readonly_report_session
    from omm_api.orm import TaskRunRow
    from omm_api.run_metrics import export_run_reports, runs_without_events

    settings = get_settings()
    # 只读缓存文件拿单价，不起后台同步线程、不出网
    model_catalog.set_current(model_catalog.ModelCatalog(settings))
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S-%f")
    out_dir = args.out or REPO_ROOT / "runs" / "e6" / stamp

    try:
        with readonly_report_session(settings.database_url) as session:
            query = select(TaskRunRow).order_by(TaskRunRow.created_at.asc(), TaskRunRow.id.asc())
            if args.run:
                query = query.where(TaskRunRow.id.in_(sorted(set(args.run))))
            if args.since:
                query = query.where(TaskRunRow.created_at >= args.since)
            runs = list(session.execute(query).scalars())
            missing = sorted(set(args.run) - {run.id for run in runs})
            if missing:
                print(f"E6_REPORT_MISSING_RUNS {json.dumps(missing)}", file=sys.stderr)
            empty = runs_without_events(session, [run.id for run in runs])
            if empty:
                print(f"E6_REPORT_SKIPPED_NO_EVENTS {json.dumps(sorted(empty))}", file=sys.stderr)
                runs = [run for run in runs if run.id not in empty]
            if not runs:
                print("E6_REPORT_EMPTY 没有符合条件的运行", file=sys.stderr)
                return 2
            batch = export_run_reports(session, runs, out_dir, baseline=args.baseline)
    except SQLAlchemyError:
        print("E6_REPORT_ERROR 无法读取运行记录，请检查数据库连接和迁移版本", file=sys.stderr)
        return 2
    except (OSError, ValueError, OverflowError) as exc:
        print(f"E6_REPORT_ERROR {exc}", file=sys.stderr)
        return 2
    timing = batch["llm_latency"]["overall"]
    summary = {
        "out": out_dir.as_posix(),
        "runs": batch["runs"],
        "outcomes": batch["outcomes"],
        "total_tokens": batch["totals"]["total_tokens"],
        "cost_usd": batch["totals"]["cost_usd"],
        "review_quality": batch["review_quality"]["counts"],
        "review_clear_rate": batch["rates"]["review_clear_rate"],
        "completed_review_clear_rate": batch["rates"]["completed_review_clear_rate"],
        "llm_latency": {k: timing[k] for k in ("calls", "timed_calls", "p50_ms", "p95_ms")},
    }
    print(f"E6_REPORT_OK {json.dumps(summary, ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
