"""Exact per-call latency for E6 runs and batches, independent of event interleaving."""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any


def _count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _map(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


@dataclass
class _Timing:
    samples: list[int] = field(default_factory=list)
    counts: Counter[str] = field(default_factory=Counter)

    def record(self, event: Mapping[str, Any]) -> None:
        duration = _count(event.get("elapsed_ms"))
        counts = self.counts
        if event["kind"] == "llm_call_failed":
            counts["failed"] += 1
            if duration is not None:
                counts["timed_failures"] += 1
                counts["failed_ms"] += duration
            return
        counts["calls"] += 1
        if duration is not None:
            self.samples.append(duration)
        attempt = _count(event.get("transport_attempt"))
        if attempt:
            counts["attempt_known"] += 1
            counts["retry_returns"] += int(attempt > 1)
        # Starts alone cannot identify concurrent returns from the same prompt.
        repair = event.get("repair")
        if type(repair) is bool:
            counts["repair_known"] += 1
        if repair is True:
            counts["repair_returns"] += 1
            if duration is not None:
                counts["timed_repairs"] += 1
                counts["repair_ms"] += duration
            incoming = _count(event.get("prompt_tokens"))
            outgoing = _count(event.get("completion_tokens"))
            if incoming is not None and outgoing is not None:
                counts["metered_repairs"] += 1
                counts["repair_tokens"] += incoming + outgoing
                counts["estimated_repairs"] += int(event.get("tokens_estimated") is True)

    def merge(self, usage: Mapping[str, Any], timing: Mapping[str, Any]) -> None:
        """Old reports contribute denominators only. Never average percentiles."""
        calls = _count(usage.get("calls")) or 0
        failed = _count(usage.get("failed")) or 0
        self.counts.update(calls=calls, failed=failed)
        if not timing or timing.get("calls") != calls or timing.get("failed") != failed:
            return
        samples = timing.get("samples_ms")
        if (isinstance(samples, list) and len(samples) <= calls
                and len(samples) == _count(timing.get("timed_calls"))
                and all(_count(n) is not None for n in samples)
                and (not samples or sum(samples) == _count(timing.get("elapsed_ms")))):
            self.samples.extend(samples)
        else:
            return

        def take(key: str, limit: int, amount: str = "") -> int:
            n = _count(timing.get(key))
            if not n or n > limit:
                return 0
            if amount:
                total = _count(timing.get(amount))
                if total is None or (amount == "repair_ms" and total > sum(samples)):
                    return 0
                self.counts[amount] += total
            self.counts[key] += n
            return n

        take("timed_failures", failed, "failed_ms")
        take("retry_returns", take("attempt_known", calls))
        repairs = take("repair_returns", take("repair_known", calls))
        take("timed_repairs", min(repairs, len(samples)), "repair_ms")
        metered = take("metered_repairs", repairs, "repair_tokens")
        take("estimated_repairs", metered)

    def summary(self, *, keep_samples: bool = False) -> dict[str, Any]:
        ordered = sorted(self.samples)
        n = len(ordered)
        counts = self.counts

        def percentile(percent: int) -> int | None:
            return ordered[(percent * n - 1) // 100] if n else None

        return {
            "calls": counts["calls"], "timed_calls": n,
            "elapsed_ms": sum(ordered) if n else None,
            "p50_ms": percentile(50), "p95_ms": percentile(95), "max_ms": percentile(100),
            "failed": counts["failed"], "timed_failures": counts["timed_failures"],
            "failed_ms": counts["failed_ms"] if counts["timed_failures"] else None,
            "attempt_known": counts["attempt_known"],
            "retry_returns": counts["retry_returns"] if counts["attempt_known"] else None,
            "repair_known": counts["repair_known"],
            "repair_returns": counts["repair_returns"] if counts["repair_known"] else None,
            "timed_repairs": counts["timed_repairs"],
            "repair_ms": counts["repair_ms"] if counts["timed_repairs"] else None,
            "metered_repairs": counts["metered_repairs"],
            "estimated_repairs": counts["estimated_repairs"],
            "repair_tokens": counts["repair_tokens"] if counts["metered_repairs"] else None,
            **({"samples_ms": ordered} if keep_samples else {}),
        }


def _report(groups: Mapping[str, _Timing], *, keep_samples: bool) -> dict[str, Any]:
    total = _Timing()
    rows = {}
    for name, group in sorted(groups.items()):
        total.counts.update(group.counts)
        total.samples.extend(group.samples)
        rows[name] = group.summary(keep_samples=keep_samples)
    return {"overall": total.summary(), "by_prompt": rows}


def run_timing(events: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    groups: defaultdict[str, _Timing] = defaultdict(_Timing)
    for event in events:
        if event.get("kind") in ("llm_call", "llm_call_failed"):
            groups[str(event.get("prompt_id") or "unknown")].record(event)
    return _report(groups, keep_samples=True)


def batch_timing(reports: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    groups: defaultdict[str, _Timing] = defaultdict(_Timing)
    for report in reports:
        llm = _map(report.get("llm"))
        latency = _map(_map(llm.get("latency")).get("by_prompt"))
        calls = _count(llm.get("calls")) or 0
        failed = _count(llm.get("failed_calls")) or 0
        for name, row in _map(llm.get("by_prompt")).items():
            if not isinstance(name, str) or not isinstance(row, Mapping):
                continue
            returned = _count(row.get("calls")) or 0
            errors = _count(row.get("failed")) or 0
            if returned or errors:
                groups[name].merge(row, _map(latency.get(name)))
                calls -= returned
                failed -= errors
        if calls > 0 or failed > 0:
            groups["unknown"].merge({"calls": max(0, calls), "failed": max(0, failed)}, {})
    return _report(groups, keep_samples=False)
