"""Short, local answers from the same E6 report as the authenticated metrics API."""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from omm_agent_harness.review_quality import QUALITY_LABELS, REASON_LABELS

_COMMANDS = {
    "查看本次评测": "summary", "查看运行报告": "summary",
    "查看本次复核": "review", "查看复核结果": "review",
    "查看本次用量": "usage", "查看模型用量": "usage", "查看本次费用": "usage",
    "查看本次耗时": "timing", "查看模型耗时": "timing",
}
_PROMPTS = {
    "problem_analysis": "问题分析", "data_preparation": "数据准备",
    "data_cleaning": "数据清洗", "data_cleaning_review": "清洗审稿",
    "model_planning.proposer": "方案提议", "model_planning.reduce": "方案比较",
    "model_planning.formalize": "方案整理", "model_planning": "方案制定",
    "experimenting": "实验实现", "experiment_review": "实验审稿",
    "validating": "检验", "validating.scope": "检验范围复核", "validating_review": "检验审稿",
    "paper_outline": "论文大纲", "paper_section": "论文章节",
    "paper_finalize": "论文定稿", "paper_chapter_review": "论文章节审稿",
    "paper_semantics": "终稿语义审计",
}
_OUTCOMES = {
    "completed": "已完成", "failed": "执行失败", "cancelled": "已取消", "in_progress": "尚未完成",
}


def metric_command(text: str) -> str | None:
    # Partial matches can contain a genuine follow-up question or a control action.
    return _COMMANDS.get(text.strip().removesuffix("。"))


def _seconds(milliseconds: int) -> str:
    if 0 < milliseconds < 1_000:
        return f"{milliseconds} 毫秒"
    minutes, rest = divmod(milliseconds, 60_000)
    hours, minutes = divmod(minutes, 60)
    seconds, fraction = divmod(rest, 1_000)
    parts = []
    if hours:
        parts.append(f"{hours} 小时")
    if minutes:
        parts.append(f"{minutes} 分")
    if rest or not parts:
        parts.append(f"{seconds}.{fraction:03d}".rstrip("0").rstrip(".") + " 秒")
    return " ".join(parts)


def _review(report: Mapping[str, Any]) -> list[str]:
    run = report["run"]
    if not run["events"]:
        return ["缺少阶段事件，暂时无法核对这次运行。"]
    quality = run["review_quality"]
    lines = [f"任务{_OUTCOMES[run['outcome']]}。"]
    if quality["status"] == "not_completed":
        lines.append("完成后才能汇总实验复核、检验和终稿审计。")
    else:
        lines.append(QUALITY_LABELS[quality["status"]] + "。")
    if quality["reasons"]:
        reasons = [REASON_LABELS[key] for key in quality["reasons"]]
        lines.append("需要核对的项目包括" + "、".join(reasons) + "。")
    checks, audit = report["robustness"], report["audit"]
    total, failed = checks["checks_total"], checks["checks_failed"]
    if (checks["executed"] is True and type(total) is int and type(failed) is int
            and 0 <= failed <= total and total > 0):
        lines.append(f"最近一次检验共 {total} 项，未通过 {failed} 项。")
    if audit["available"] and type(audit["findings_total"]) is int:
        findings = audit["findings_total"]
        lines.append(
            f"最近一份终稿审计发现 {findings} 处问题。" if findings else "终稿审计未发现问题。"
        )
    return ["".join(lines)]


def _usage(llm: Mapping[str, Any]) -> list[str]:
    calls, metered = llm["calls"], llm["token_calls"]
    if not calls:
        failed = llm["failed_calls"]
        detail = f"已记录 {failed} 次传输失败。" if failed else ""
        return [detail + "暂无成功返回的模型调用，无法计算本次用量。"]
    lines = [f"模型成功返回 {calls} 次，传输失败 {llm['failed_calls']} 次。"]
    if metered:
        lines.append(
            f"其中 {metered} 次有完整用量。已记录 {llm['total_tokens']:,} tokens"
            f"（输入 {llm['prompt_tokens']:,}，输出 {llm['completion_tokens']:,}）。"
        )
        if llm["estimated_token_calls"]:
            lines.append(f"其中 {llm['estimated_token_calls']} 次使用估算用量。")
    else:
        lines.append("缺少 token 记录。")
    if llm["cost_usd"] is None:
        lines.append("缺少匹配的价格或用量，费用未知。")
    else:
        amount = f"{llm['cost_usd']:.8g}"
        lines.append(f"按目录单价估算，{llm['priced_calls']}/{calls} 次可计价，共 {amount} 美元。")
    return ["".join(lines)]


def _timing(llm: Mapping[str, Any], *, details: bool) -> list[str]:
    latency = llm["latency"]
    total = latency["overall"]
    timed = total["timed_calls"]
    if not timed:
        return ["暂无成功返回的模型耗时记录。"]
    lines = [
        f"已记录 {timed}/{total['calls']} 次成功调用的耗时，"
        f"中位数 {_seconds(total['p50_ms'])}，P95 为 {_seconds(total['p95_ms'])}。"
    ]
    if not details:
        return lines
    # Fold variants into named stages. Never echo arbitrary prompt IDs or endpoint names.
    groups: dict[str, tuple[int, int]] = {}
    for key, row in latency["by_prompt"].items():
        if row["timed_calls"]:
            name = _PROMPTS.get(key) or _PROMPTS.get(key.partition(".")[0], "其他调用")
            duration, count = groups.get(name, (0, 0))
            groups[name] = duration + row["elapsed_ms"], count + row["timed_calls"]
    lines.append("累计耗时较长的环节如下。并行调用的耗时会重叠。")
    entries = []
    for name, (duration, count) in sorted(groups.items(), key=lambda item: -item[1][0])[:3]:
        entries.append(f"- {name}共 {count} 次，累计 {_seconds(duration)}")
    lines.append("\n".join(entries))
    if total["timed_repairs"]:
        lines.append(
            f"有 {total['timed_repairs']} 次格式修复调用记录了耗时，"
            f"累计 {_seconds(total['repair_ms'])}。"
        )
    return lines


def metric_reply(report: Mapping[str, Any], mode: str) -> str:
    """Return only aggregates from one already authorized run. No raw event text."""
    lines: list[str] = []
    if mode in ("summary", "review"):
        lines.extend(_review(report))
    if mode in ("summary", "usage"):
        lines.extend(_usage(report["llm"]))
    if mode in ("summary", "timing"):
        duration = report["run"]["duration_s"]
        if duration is not None:
            lines.append(f"本次运行历时 {_seconds(round(duration * 1_000))}。")
        lines.extend(_timing(report["llm"], details=mode == "timing"))
    if mode == "summary":
        lines.append("可输入「查看本次复核」「查看本次用量」或「查看模型耗时」分项查询。")
    return "\n\n".join(lines)
