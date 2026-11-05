"""终稿事实核对的证据组装与引用校验；语义判断由模型作出，不冒充确定性证明。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from .frozen_numbers import (
    NUMBER_PATTERN,
    current_check_rows,
    current_check_totals,
    unsourced_numbers,
)
from .review import review_material

SEMANTIC_REVIEW_PROMPT = "paper_semantics.default"
FINDING_SEMANTIC = "semantic_inconsistency"
FINDING_INCOMPLETE = "semantic_review_incomplete"
_CLAIM_MARK = "；论文原句：「"
_ADVICE_MARK = "」；建议："
_FEEDBACK_TOKEN = re.compile(r"https?://[^\s)\]>）。，；、」]+|" + NUMBER_PATTERN.pattern)


def paper_scopes(sections: Sequence[Mapping[str, Any]], abstract: str) -> list[dict[str, str]]:
    return [
        {
            "id": f"section_{index}",
            "scope": f"第{index}章《{section.get('heading') or f'第 {index} 章'}》",
            "text": str(section.get("content") or ""),
        }
        for index, section in enumerate(sections, start=1)
    ] + [{"id": "abstract", "scope": "摘要", "text": abstract}]


def semantic_sources(
    materials: Mapping[str, Any], prior: Mapping[str, Any]
) -> list[dict[str, str]]:
    """只装入当前阶段材料，不带上一轮论文、审计反馈或历史草稿作为事实来源。"""
    experiment = prior.get("EXPERIMENTING") or {}
    # 保留旧意见引用的 experiment_summary id，但把拼入展示材料的审稿意见独立列出。
    summary = materials.get("experiment_evidence", experiment.get("experiment_summary"))
    if summary is None and not experiment.get("review"):
        summary = materials.get("experiment_summary")
    entries = (
        ("problem_analysis", "题目分析", materials.get("problem_analysis")),
        ("data_preparation", "数据准备", materials.get("data_preparation")),
        ("chosen_plan", "方案", materials.get("chosen_plan")),
        ("model_assumptions", "模型假设", materials.get("model_assumptions")),
        ("experiment_summary", "实验过程摘要", summary),
        ("validation_summary", "检验结论与审稿限制", materials.get("validation_summary")),
    )
    sources = [
        {"id": key, "role": role, "text": str(value)}
        for key, role, value in entries
        if value and value != "无"
    ]
    metrics = experiment.get("metrics")
    if isinstance(metrics, Mapping) and metrics:
        sources.append(
            {
                "id": "EXPERIMENTING.metrics",
                "role": "本轮实验实测指标",
                "text": json.dumps(dict(metrics), ensure_ascii=False),
            }
        )
    review = review_material(experiment.get("review"), "实验代码")
    if review:
        sources.append(
            {"id": "EXPERIMENTING.review", "role": "审稿意见，仅用于说明限制", "text": review}
        )
    checks = current_check_rows(prior.get("VALIDATING"))
    for index, check in checks:
        row = {
            key: check[key]
            for key in ("id", "name", "passed", "value", "threshold", "detail", "assumption_id")
            if key in check
        }
        sources.append(
            {
                "id": f"VALIDATING.robustness.checks[{index}]",
                "role": "本轮检验明细",
                "text": json.dumps(row, ensure_ascii=False),
            }
        )
    if checks:
        sources.append(
            {
                "id": "VALIDATING.robustness.current_totals",
                "role": "本轮检验计数",
                "text": current_check_totals(checks),
            }
        )
    return sources


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


def correction_checks(
    feedback: Mapping[str, Any] | None,
    sources: Sequence[Mapping[str, str]],
    allowed: set[str],
    *,
    include_latest: bool,
) -> list[dict[str, str]]:
    """从已发表的审稿意见恢复核对项。只有同一出处仍有原文依据，才能跨轮引用。"""
    if not feedback or feedback.get("target_state") != "PAPER_WRITING":
        return []
    earlier = feedback.get("earlier_paper_findings")
    findings = list(earlier) if isinstance(earlier, list) else []
    if include_latest:
        previous = (feedback.get("superseded") or {}).get("PAPER_WRITING")
        if isinstance(previous, Mapping) and isinstance(previous.get("audit_findings"), list):
            findings.extend(previous["audit_findings"])
    if not findings:
        return []
    evidence = {row["id"]: _compact(row["text"]) for row in sources}
    checks = []
    seen = set()
    for finding in findings:
        if not isinstance(finding, Mapping) or finding.get("kind") != FINDING_SEMANTIC:
            continue
        detail = str(finding.get("detail") or "")
        if detail.count(_CLAIM_MARK) != 1 or detail.count(_ADVICE_MARK) != 1:
            continue  # 旧的自由文本只能作为本轮反馈，不当作已核实的历史意见
        prose = semantic_rewrite_detail(detail, allowed)
        explanation, anchors = prose.split(_CLAIM_MARK)
        anchors, advice = anchors.split(_ADVICE_MARK)
        claim, separator, citation = anchors.partition("」；依据 ")
        source_id, quote_marker, quote = citation.partition("：「")
        key = (_compact(claim), source_id, _compact(quote))
        if (
            not separator
            or not quote_marker
            or len(key[0]) < 4
            or len(key[2]) < 4
            or key[2] not in evidence.get(source_id, "")
            or key in seen
        ):
            continue
        seen.add(key)
        checks.append(
            {
                "id": f"C{len(checks) + 1}",
                "old_scope": str(finding.get("scope") or ""),
                "old_claim": claim,
                "source_id": source_id,
                "source_quote": quote,
                "guidance": f"{explanation.rstrip('。')}。修改要求：{advice}",
            }
        )
    return checks


def _correction_problems(
    review: Mapping[str, Any],
    papers: Mapping[str, str],
    checks: Sequence[Mapping[str, str]],
) -> list[str]:
    expected = {item["id"]: item for item in checks}
    outcomes = review.get("correction_checks", [])
    ids = [row["id"] for row in outcomes]
    if len(ids) != len(expected) or set(ids) != set(expected):
        return ["correction_checks 必须对每个纠正项 id 给出一次复核结果：" + "、".join(expected)]
    errors = []
    for row in outcomes:
        check = expected[row["id"]]
        old = _compact(check["old_claim"])
        literal_present = any(old in body for body in papers.values())
        scope, quote = row["scope_id"], _compact(row["claim_quote"])
        if row["status"] == "absent":
            if scope or quote or literal_present:
                errors.append(
                    f"{row['id']}：仅在全文未提及该结论时标 absent，并留空 scope_id、claim_quote"
                )
            continue
        if scope not in papers or len(quote) < 4 or quote not in papers[scope]:
            errors.append(f"{row['id']}：必须引用当前稿中对应 scope_id 的连续原文")
            continue
        conflict = any(
            f["scope_id"] == scope
            and _compact(f["claim_quote"]) == quote
            and f["source_id"] == check["source_id"]
            for f in review["findings"]
        )
        if row["status"] == "recurs" and not conflict:
            errors.append(f"{row['id']}：复发须在 findings 中用同一当前原句、章节和依据 id 登记")
        elif row["status"] == "consistent" and (
            conflict
            or (
                literal_present
                and (
                    old not in quote
                    or quote == old
                    or any(old in body.replace(quote, " ") for body in papers.values())
                )
            )
        ):
            errors.append(
                f"{row['id']}：若旧错误原句仍在，须引用澄清它的完整上下文，否则应登记复发"
            )
    return errors


def grounding_problems(
    review: Mapping[str, Any],
    scopes: Sequence[Mapping[str, str]],
    sources: Sequence[Mapping[str, str]],
    corrections: Sequence[Mapping[str, str]] = (),
) -> list[str]:
    """在 JSON Schema 通过后调用：意见必须引用真实原句与材料，且声明覆盖全部章节。"""
    papers = {scope["id"]: scope["text"] for scope in scopes}
    evidence = {source["id"]: source["text"] for source in sources}
    errors = []
    reviewed = review["reviewed_scopes"]
    if len(reviewed) != len(papers) or set(reviewed) != set(papers):
        errors.append("reviewed_scopes 必须逐个包含全部章节 id 与 abstract，不可遗漏或重复")
    for index, finding in enumerate(review["findings"]):
        scope_id, source_id = finding["scope_id"], finding["source_id"]
        claim, quote = _compact(finding["claim_quote"]), _compact(finding["source_quote"])
        if (
            scope_id not in papers
            or len(claim) < 4
            or claim not in _compact(papers.get(scope_id, ""))
        ):
            errors.append(
                f"findings[{index}].claim_quote 必须逐字摘录 scope_id 对应论文原句（至少四个非空白字符）"
            )
        if (
            source_id not in evidence
            or len(quote) < 4
            or quote not in _compact(evidence.get(source_id, ""))
        ):
            errors.append(
                f"findings[{index}].source_quote 必须逐字摘录 source_id 对应材料（至少四个非空白字符）"
            )
        if not finding["explanation"].strip() or not finding["suggestion"].strip():
            errors.append(f"findings[{index}] 必须说明事实冲突及修改建议")
    if corrections or review.get("correction_checks"):
        errors.extend(
            _correction_problems(
                review, {key: _compact(text) for key, text in papers.items()}, corrections
            )
        )
    return errors


def semantic_findings(
    review: Mapping[str, Any], scopes: Sequence[Mapping[str, str]]
) -> list[dict[str, Any]]:
    """引用校验后的模型意见转成既有审计契约，保留两侧原句供人复核。"""
    names = {scope["id"]: scope["scope"] for scope in scopes}
    findings = []
    seen = set()
    for item in review["findings"]:
        key = (item["scope_id"], _compact(item["claim_quote"]), item["source_id"])
        if key in seen:
            continue
        seen.add(key)
        findings.append(
            {
                "scope": names[item["scope_id"]],
                "kind": FINDING_SEMANTIC,
                "numbers": [],
                "detail": (
                    f"事实核对提示：{item['explanation']}{_CLAIM_MARK}{item['claim_quote']}」；"
                    f"依据 {item['source_id']}：「{item['source_quote']}{_ADVICE_MARK}{item['suggestion']}"
                ),
            }
        )
    return findings


def semantic_rewrite_detail(detail: str, allowed: set[str]) -> str:
    """只处理发给写手的副本。原句与依据是定位信息，审稿人另算的数字不能成为修改指令。"""

    def mask(prose: str) -> str:
        return _FEEDBACK_TOKEN.sub(
            lambda m: "〔未登记数值〕" if unsourced_numbers(m[0], allowed) else m[0], prose
        )

    explanation, claim_marker, rest = detail.partition(_CLAIM_MARK)
    anchors, advice_marker, advice = rest.rpartition(_ADVICE_MARK)
    if (
        claim_marker
        and advice_marker
        and detail.count(_CLAIM_MARK) == detail.count(_ADVICE_MARK) == 1
    ):
        projected = f"{mask(explanation)}{claim_marker}{anchors}{advice_marker}{mask(advice)}"
    else:
        # 早期或自定义意见可能只有自由文本。
        projected = mask(detail)
    if projected != detail:
        projected += " 写作时保留上述纠正的原值、参照量和单位，省略带占位符的换算，不补算倍数。"
    return projected


def incomplete_finding() -> dict[str, Any]:
    return {
        "scope": "全文",
        "kind": FINDING_INCOMPLETE,
        "numbers": [],
        "detail": "终稿事实核对未完成或返回的引用无法核实，不能据此认定论文结论与检验结果一致；请重新核对后定稿。",
    }
