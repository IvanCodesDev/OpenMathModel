"""终稿事实核对的证据组装与引用校验；语义判断由模型作出，不冒充确定性证明。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from .frozen_numbers import (
    NUMBER_PATTERN,
    current_check_rows,
    current_check_totals,
    unsourced_numbers,
)
from .paper_audit import cited_reference_ids, is_reference_heading
from .review import review_material

SEMANTIC_REVIEW_PROMPT = "paper_semantics.default"
REVIEW_LOG_ERROR = (
    "findings 全部是核对一致的逐句日志。请重新对照原稿和证据独立核查，不要逐条补写建议。"
    "已核对的章节只在 reviewed_scopes 列出。只为能逐字引用证据的实质冲突写 findings，"
    "每条冲突必须有具体修改建议。若核查后没有实质冲突，请返回 \"findings\": []。"
    "原有修改编号和查表回执仍须按要求逐项复核。"
)


def review_log_only(value: Mapping[str, Any]) -> bool:
    """A log is invalid, never a pass. Retry without echoing examples of the bad format."""
    rows = value.get("findings")
    return bool(rows) and all(
        not row.get("replacement")
        and row["suggestion"].strip().rstrip("。") in {"", "无需修改", "无需更改"}
        and re.search(r"(?:无(?:实质性?)?冲突|未构成实质冲突|无需修改)[。.]?$", row["explanation"].strip())
        for row in rows
    )


FINDING_SEMANTIC = "semantic_inconsistency"
FINDING_INCOMPLETE = "semantic_review_incomplete"
_CLAIM_MARK = "；论文原句：「"
_ADVICE_MARK = "」；建议："
_FEEDBACK_TOKEN = re.compile(r"https?://[^\s)\]>）。，；、」]+|" + NUMBER_PATTERN.pattern)
_PROTECTED_MARKDOWN = re.compile(
    r"^ {0,3}(?P<fence>`{3,}|~{3,})[^\n]*\n.*?(?:^ {0,3}(?P=fence)[ \t]*$|\Z)"
    r"|\$\$.*?(?:\$\$|\Z)|\\\(.*?\\\)|\\\[.*?\\\]"
    r"|`[^`\n]+`|\$[^$\n]+\$|!?\[[^\]\n]*\]\([^\n)]*\)"
    r"|https?://[^\s)\]>）。，；、」]+", re.M | re.S,
)
_EDIT_MARKUP = re.compile(r"[\r\n|`#$]|!?\[[^\]]*\]\s*\(|\[\d+\]|</?[A-Za-z!]|https?://|\\[A-Za-z]+")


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
        ("data_preparation", "数据准备",
         materials.get("data_preparation_evidence", materials.get("data_preparation"))),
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
    accepted = materials.get("accepted_artifacts", "无")
    if accepted != "无":
        sources.extend(json.loads(accepted)["sources"])
    return sources


def _compact(text: str) -> str:
    return re.sub(r"\s+", "", text)


@dataclass
class SemanticReview:
    findings: list[dict[str, Any]]
    metrics: dict[str, Any]
    claims: list[dict[str, str]]


def correction_key(item):
    return (item["scope_id"], _compact(item["claim_quote"]), item["source_id"],
            _compact(item["source_quote"]))


def merge_review_claims(claims: Sequence[dict[str, str]]) -> list[dict[str, str]]:
    """Keep each cited record once. Conflicting fixes must not win by arrival order."""
    unique: dict[tuple[str, str, str, str], dict[str, str]] = {}
    proposals: dict[tuple[str, str], set[str]] = {}
    for row in claims:
        anchor = (row["scope_id"], row["claim_quote"])
        # Whitespace inside an observation can distinguish two different cells.
        key = (*anchor, row["source_id"], row["source_quote"].strip())
        replacement = (row.get("replacement") or "").strip()
        if replacement:
            proposals.setdefault(anchor, set()).add(replacement)
        if key not in unique or (replacement and not unique[key].get("replacement")):
            unique[key] = dict(row)
    for row in unique.values():
        if len(proposals.get((row["scope_id"], row["claim_quote"]), ())) > 1:
            row.pop("replacement", None)
            row["suggestion"] = "同一原句有不同的修改建议，需按所引记录核对后再改。"
    return list(unique.values())


def _edit_locations(previous, edits):
    """Map every replacement into the exact normalized candidate, never by fuzzy matching."""
    originals = {s["id"]: _compact(s["text"])
                 for s in paper_scopes(previous["sections"], previous["abstract"])}
    texts, locations = dict(originals), {}
    for scope in {e["scope_id"] for e in edits}:
        original = originals.get(scope, "")
        spans = {}
        for edit in edits:
            if edit["scope_id"] != scope:
                continue
            quote, replacement = _compact(edit["claim_quote"]), _compact(edit["replacement"])
            if not quote or not replacement or len(_quote_locations(original, quote)) != 1:
                return None
            start = original.index(quote)
            key = (start, start + len(quote))
            if key in spans and spans[key][1] != replacement:
                return None
            spans[key] = (quote, replacement)
        cursor, length, parts = 0, 0, []
        for (start, end), (quote, replacement) in sorted(spans.items()):
            if start < cursor:
                return None
            prefix = original[cursor:start]
            parts.extend((prefix, replacement))
            length += len(prefix)
            left, _, new_right = _replacement_window(quote, replacement)
            locations[(scope, quote)] = (length + left, length + new_right)
            length += len(replacement)
            cursor = end
        parts.append(original[cursor:])
        texts[scope] = "".join(parts)
    return texts, locations


def _quote_locations(text, quote):
    quote = _compact(quote)
    if not quote:
        return []
    # Include overlapping occurrences: duplicated prose cannot hide an affected location.
    return [(m.start(), m.start() + len(quote))
            for m in re.finditer(f"(?={re.escape(quote)})", text)]


def _overlaps(left, right):
    return left[0] < right[1] and right[0] < left[1]


def _local_chapter_coverage(records, text, location):
    """Unresolved claims may coexist only when they are anchored outside this replacement."""
    supported = False
    for record in records:
        claims = record.get("claims") or []
        if record.get("status") == "unresolved" and not claims:
            return False
        for claim in claims:
            spans = _quote_locations(text, claim.get("claim_quote", ""))
            if not spans:
                return False
            if any(_overlaps(span, location) for span in spans):
                if claim.get("status") != "supported" or not claim.get("source_ids"):
                    return False
                if (record.get("review_pass", "chapter") == "chapter" and len(spans) == 1
                        and spans[0][0] <= location[0] and spans[0][1] >= location[1]):
                    supported = True
    return supported


def edit_verification_problems(review, edits, previous):
    """Explain why a candidate cannot be adopted, without changing either review."""
    problems = []

    def reject(code, detail, **location):
        problems.append({"code": code, "detail": detail, **location})

    mapped = _edit_locations(previous, edits)
    if mapped is None:
        return [{"code": "invalid_edit_anchor", "detail": "无法唯一定位候选稿的全部替换位置"}]
    texts, locations = mapped
    if review.metrics.get("semantic_review_status") not in {"checked", "findings", "incomplete"}:
        reject("review_incomplete", "候选稿缺少有效的独立复核状态")
    if issue := review.metrics.get("semantic_review_issue"):
        reject("review_incomplete", issue)
    if review.metrics.get("semantic_review_status") == "incomplete":
        # An unrelated unresolved chapter must not veto a verified local fix.
        # Service faults or missing coverage at an edited location still veto it.
        evidence = review.metrics.get("source_evidence") or {}
        chapters = evidence.get("chapter_reviews") or []
        affected = {edit["scope_id"] for edit in edits}
        for problem in evidence.get("problems", []):
            if problem.get("code") != "table_claim_unverified":
                reject("source_unverified", problem.get("detail") or problem.get("code"))
                continue
            scope, quote = problem.get("scope_id"), problem.get("claim_quote", "")
            if not scope or not quote:
                reject("source_unverified", "未核实的表格原句缺少位置，不能判定与修改无关")
            elif scope in affected:
                spans = _quote_locations(texts[scope], quote)
                for key, location in locations.items():
                    if key[0] == scope and (
                        not spans or any(_overlaps(s, location) for s in spans)
                    ):
                        reject("edited_claim_unverified", "实际修改与未核实的表格原句重叠",
                               scope_id=scope, claim_quote=quote, affected_edits=[list(key)])
        for scope in sorted(affected):
            records = [r for r in chapters if r.get("scope_id") == scope]
            if not any(r.get("review_pass", "chapter") == "chapter" for r in records):
                reject("missing_chapter_review", "缺少修改所在章节的独立核对记录", scope_id=scope)
            for record in records:
                if record.get("status") not in {"reviewed", "no_table_claims", "unresolved"}:
                    reject("chapter_unverified", record.get("reason") or "修改所在章节仍有未核实项",
                           scope_id=scope, review_pass=record.get("review_pass", "chapter"),
                           status=record.get("status"))
            if any(r.get("status") == "unresolved" for r in records):
                for key, location in locations.items():
                    if key[0] == scope and not _local_chapter_coverage(
                        records, texts[scope], location
                    ):
                        reject("chapter_unverified", "同章仍有未完成项，且该替换未获独立查表覆盖",
                               scope_id=scope, affected_edits=[list(key)])
    confirmed = {
        correction_key({"scope_id": row["edited_scope_id"], "claim_quote": row["old_claim"],
                        "source_id": row["source_id"], "source_quote": row["source_quote"]})
        for row in review.metrics.get("semantic_correction_checks", ())
        if row["status"] == "consistent" and "edited_scope_id" in row
    }
    for edit in edits:
        if correction_key(edit) not in confirmed:
            reject("correction_unconfirmed", "实际替换尚未获得同位置、同来源的独立确认",
                   scope_id=edit["scope_id"], claim_quote=edit["claim_quote"],
                   source_id=edit["source_id"],
                   affected_edits=[[edit["scope_id"], _compact(edit["claim_quote"])]])
    # A further conflict may be newly discovered in existing prose. A conflict introduced
    # by the replacement itself invalidates the candidate.
    scopes = paper_scopes(previous["sections"], previous["abstract"])
    original = {scope["id"]: _compact(scope["text"]) for scope in scopes}
    for row in review.claims:
        spans = _quote_locations(texts.get(row["scope_id"], ""), row["claim_quote"])
        affected_edits = [
            list(key) for key, location in locations.items()
            if key[0] == row["scope_id"] and any(_overlaps(s, location) for s in spans)
        ]
        if (affected_edits or not spans
                or _compact(row["claim_quote"]) not in original.get(row["scope_id"], "")):
            reject("new_conflict", "实际修改处仍有冲突，或候选稿出现无法定位的新冲突",
                   scope_id=row["scope_id"], claim_quote=row["claim_quote"],
                   affected_edits=affected_edits)
    return problems


def surviving_edits(problems, edits, accepted=()):
    """Choose a strictly smaller candidate for fresh review; never adopt from a mixed verdict."""
    blocked = set()
    all_edits = [*accepted, *edits]
    for problem in problems:
        if keys := problem.get("affected_edits"):
            blocked.update(tuple(key) for key in keys)
        elif problem.get("code") == "new_conflict" or not problem.get("scope_id"):
            return []  # Global failures or unlocated conflicts cannot be isolated safely.
        else:
            blocked.update((e["scope_id"], _compact(e["claim_quote"])) for e in all_edits
                           if e["scope_id"] == problem["scope_id"])
    if any((e["scope_id"], _compact(e["claim_quote"])) in blocked for e in accepted):
        return []
    remaining = [e for e in edits if (e["scope_id"], _compact(e["claim_quote"])) not in blocked]
    return remaining if len(remaining) < len(edits) else []


def verified_edits(review, edits, previous):
    """Every applied correction needs a grounded verdict at its actual location."""
    return not edit_verification_problems(review, edits, previous)


def _replacement_window(quote, replacement):
    """Return the changed interior while retaining exact surrounding citation/math text."""
    left = 0
    while left < min(len(quote), len(replacement)) and quote[left] == replacement[left]:
        left += 1
    old_right, new_right = len(quote), len(replacement)
    while (old_right > left and new_right > left
           and quote[old_right - 1] == replacement[new_right - 1]):
        old_right -= 1
        new_right -= 1
    return left, old_right, new_right


def propose_semantic_edits(draft, claims, allowed, abstract_allowed):
    """Apply uniquely anchored, non-overlapping prose edits to a copy of this exact draft."""
    scopes = paper_scopes(draft["sections"], draft.get("abstract", ""))
    sections = [dict(section) for section in draft["sections"]]
    candidate = {**draft, "sections": sections}
    applied = []
    for index, scope in enumerate(scopes):
        is_abstract = scope["id"] == "abstract"
        if not is_abstract and is_reference_heading(sections[index].get("heading", "")):
            continue
        original = scope["text"]
        protected = [match.span() for match in _PROTECTED_MARKDOWN.finditer(original)]
        spans = {}
        for row in claims:
            if row["scope_id"] != scope["id"]:
                continue
            quote, replacement = row["claim_quote"], (row.get("replacement") or "").strip()
            if (not replacement or _compact(quote) == _compact(replacement)
                    or original.count(quote) != 1
                    or len(_quote_locations(_compact(original), quote)) != 1):
                continue
            start = original.index(quote)
            end = start + len(quote)
            left, old_right, new_right = _replacement_window(quote, replacement)
            # Unchanged formula/citation context is allowed; the changed interior remains prose.
            if (any(_overlaps(m.span(), (left, old_right)) for m in _EDIT_MARKUP.finditer(quote))
                    or any(_overlaps(m.span(), (left, new_right))
                           for m in _EDIT_MARKUP.finditer(replacement))):
                continue
            changed_start, changed_end = start + left, start + old_right
            line_start = original.rfind("\n", 0, changed_start) + 1
            line = original[line_start:].split("\n", 1)[0]
            if "|" in line or line.lstrip().startswith(("#", "![")):
                continue
            if any(_overlaps(span, (changed_start, changed_end)) for span in protected):
                continue
            projected = original[:start] + replacement + original[end:]
            if ([m[0] for m in _PROTECTED_MARKDOWN.finditer(projected)]
                    != [m[0] for m in _PROTECTED_MARKDOWN.finditer(original)]):
                continue
            if unsourced_numbers(replacement, abstract_allowed if is_abstract else allowed):
                continue
            spans.setdefault((start, end), []).append(row)
        text = original
        for (start, end), rows in sorted(spans.items(), reverse=True):
            if any(left < end and start < right and (left, right) != (start, end)
                   for left, right in spans):
                continue
            replacements = {row["replacement"].strip() for row in rows}
            if len(replacements) == 1:
                text = text[:start] + replacements.pop() + text[end:]
                applied.extend(rows)
        if is_abstract:
            candidate["abstract"] = text
        else:
            sections[index]["content"] = text
    return candidate, applied


def correction_checks(
    feedback: Mapping[str, Any] | None,
    sources: Sequence[Mapping[str, str]],
    allowed: set[str],
    *,
    include_latest: bool,
    current_findings: Sequence[Mapping[str, Any]] = (),
    edits: Sequence[Mapping[str, str]] = (),
    scopes: Sequence[Mapping[str, str]] = (),
) -> list[dict[str, str]]:
    """从已发表的审稿意见恢复核对项。只有同一出处仍有原文依据，才能跨轮引用。"""
    feedback = feedback if feedback and feedback.get("target_state") == "PAPER_WRITING" else {}
    earlier = feedback.get("earlier_paper_findings")
    findings = list(earlier) if isinstance(earlier, list) else []
    if include_latest:
        previous = (feedback.get("superseded") or {}).get("PAPER_WRITING")
        if isinstance(previous, Mapping) and isinstance(previous.get("audit_findings"), list):
            findings.extend(previous["audit_findings"])
    findings.extend(current_findings)
    if not findings:
        return []
    evidence = {row["id"]: _compact(row["text"]) for row in sources}
    checks = []
    seen = set()
    scope_ids = {scope["scope"]: scope["id"] for scope in scopes}
    by_anchor = {correction_key(row): row for row in edits}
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
        old_scope = str(finding.get("scope") or "")
        key = (scope_ids.get(old_scope, old_scope), _compact(claim), source_id, _compact(quote))
        if (
            not separator
            or not quote_marker
            or len(key[1]) < 4
            or len(key[3]) < 4
            or key[3] not in evidence.get(source_id, "")
            or key in seen
        ):
            continue
        seen.add(key)
        checks.append(
            {
                "id": f"C{len(checks) + 1}",
                "old_scope": old_scope,
                **({"old_scope_id": scope_ids[old_scope]} if old_scope in scope_ids else {}),
                "old_claim": claim,
                "source_id": source_id,
                "source_quote": quote,
                "guidance": f"{explanation.rstrip('。')}。修改要求：{advice}",
                **({"edited_scope_id": key[0], "replacement": by_anchor[key]["replacement"]}
                   if key in by_anchor else {}),
            }
        )
    return checks


def _same_correction_source(check, finding, sources):
    previous, current = check["source_id"], finding["source_id"]
    if previous == current:
        return True
    if "#row=" not in current:
        return False
    if previous.startswith("artifact:") and previous == current.partition("#row=")[0]:
        return True  # A legacy whole-table citation narrowed to its immutable artifact.
    row = sources.get(current, {})
    same_row = previous.partition("&cols=")[0] == current.partition("&cols=")[0]
    check_row = previous.startswith("VALIDATING.robustness.checks[") and row.get("stage") == "VALIDATING"
    if not (same_row or check_row):
        return False
    # A structured check and a projected CSV row may be the very same evidence.
    # Require both the check ID and the actual field containing both cited passages.
    try:
        record = json.loads(sources[previous]["text"])
        cells = json.loads(row["text"])
    except (KeyError, ValueError):
        return False
    if not isinstance(record, dict) or not isinstance(cells, dict):
        return False
    if check_row and (not record.get("id") or record["id"] != cells.get("id")):
        return False
    for key in (("detail", "threshold", "value") if check_row else record.keys() & cells.keys()):
        if not isinstance(record.get(key), str) or cells.get(key) != record[key]:
            continue
        # The model may quote a cell value or its JSON column/value pair.
        prefix = _compact(json.dumps(key, ensure_ascii=False)) + ":"
        quotes = [_compact(r["source_quote"]).removeprefix(prefix).strip('"') for r in (check, finding)]
        if all(len(quote) >= 4 and quote in _compact(record[key]) for quote in quotes):
            return True
    return False


def attach_disputed_records(checks, chapters):
    """Expose chapter objections to the whole-paper reviewer; unanswered objections stay open."""
    by_key = {(c.get("old_scope_id"), _compact(c["old_claim"]), c["source_id"], _compact(c["source_quote"])): c
              for c in checks}
    count = 0
    for part, record in chapters:
        for finding in part.findings:
            key = correction_key(finding)
            if key in by_key:
                continue
            count += 1
            check = {"id": f"D{count}", "chapter_only": True, "old_scope_id": record["scope_id"],
                     "old_scope": record["scope"], "old_claim": finding["claim_quote"],
                     "source_id": finding["source_id"], "source_quote": finding["source_quote"],
                     "guidance": finding["explanation"]}
            by_key[key] = check
            checks.append(check)
        for claim in record["claims"]:
            if claim["status"] != "conflict":
                continue
            for check in checks:
                ids = claim.get("source_ids", ())
                if ("replacement" in check or record["scope_id"] != check.get("old_scope_id")
                        or _compact(claim["claim_quote"]) != _compact(check["old_claim"])
                        or check["source_id"] not in ids):
                    continue
                disputed = check.setdefault("disputed_records", {})
                for ident in ids:
                    disputed[ident] = part.sources[ident]["text"]


def _correction_problems(
    review: Mapping[str, Any],
    papers: Mapping[str, str],
    checks: Sequence[Mapping[str, str]],
    sources: Mapping[str, Mapping[str, str]],
) -> list[str]:
    expected = {item["id"]: item for item in checks}
    outcomes = review.get("correction_checks", [])
    ids = [row["id"] for row in outcomes]
    required = {key for key, item in expected.items() if not item.get("chapter_only")}
    if len(ids) != len(set(ids)) or set(ids) - expected.keys() or required - set(ids):
        return ["correction_checks 须覆盖每个必核编号且不能重复或使用未知编号：" + "、".join(sorted(required))]
    errors = []
    for row in outcomes:
        check = expected[row["id"]]
        old = _compact(check["old_claim"])
        # Concrete replacement checks confirm this location. Other occurrences remain
        # separate findings/checks; they must not veto an otherwise valid local repair.
        checked_papers = ({check["edited_scope_id"]: papers.get(check["edited_scope_id"], "")}
                          if "replacement" in check else papers)
        literal_present = any(old in body for body in checked_papers.values())
        scope, quote = row["scope_id"], _compact(row["claim_quote"])
        if row["status"] == "absent":
            if scope or quote or literal_present or "replacement" in check:
                errors.append(
                    f"{row['id']}：仅在全文未提及该结论时标 absent，并留空 scope_id、claim_quote"
                )
            continue
        if row["status"] == "consistent" and "replacement" in check:
            replacement = _compact(check["replacement"])
            if scope != check["edited_scope_id"] or replacement not in quote:
                errors.append(f"{row['id']}：必须引用实际改动所在章节的修订原句进行判定")
        if scope not in papers or len(quote) < 4 or quote not in papers[scope]:
            errors.append(f"{row['id']}：必须引用当前稿中对应 scope_id 的连续原文")
            continue
        if row["status"] == "original_supported":
            evidence_id = row.get("evidence_id", "")
            citation = row.get("evidence_quote", "").strip()
            if ("replacement" in check or scope != check.get("old_scope_id") or quote != old
                    or len(_quote_locations(papers[scope], old)) != 1
                    or not row.get("reason", "").strip() or len(_compact(citation)) < 4
                    or "#row=" not in evidence_id
                    or evidence_id.partition("&cols=")[0] == check["source_id"].partition("&cols=")[0]
                    or citation not in sources.get(evidence_id, {}).get("text", "")):
                errors.append(f"{row['id']}：保留原句须定位原章节唯一的未改原句，另引已核验的对照记录并解释口径")
            disputed = set(check.get("disputed_records", {}))
            addressed = set(row.get("addressed_source_ids", ()))
            disputed_rows = {ident.partition("&cols=")[0] for ident in disputed}
            if (((addressed or disputed - {check["source_id"]}) and addressed != disputed)
                    or evidence_id.partition("&cols=")[0] in disputed_rows):
                errors.append(f"{row['id']}：须核对 disputed_records 中各项并在 addressed_source_ids 列出，另引正确口径")
            start = papers[scope].index(quote)
            location = start, start + len(quote)
            if any(f["scope_id"] == scope and any(_overlaps(span, location)
                   for span in _quote_locations(papers[scope], f["claim_quote"])) for f in review["findings"]):
                errors.append(f"{row['id']}：原句仍与当前审稿的冲突位置重叠")
            continue
        conflicts = [
            f for f in review["findings"]
            if f["scope_id"] == scope and _compact(f["claim_quote"]) == quote
        ]
        recurrence = any(
            _same_correction_source(check, f, sources)
            # A newly registered source can diagnose the same unchanged passage.
            # This only retains a conflict; it never confirms a replacement.
            or (check.get("old_scope_id") == scope and old in quote)
            for f in conflicts
        )
        if row["status"] == "recurs" and not recurrence:
            errors.append(
                f"{row['id']}：复发须在 findings 中登记同一当前原句和章节；"
                f"使用原依据 {check['source_id']}，或在原章节引用包含完整旧原句的新证据冲突"
            )
        elif row["status"] == "consistent" and conflicts:
            conflicts_at = "、".join(dict.fromkeys(f["source_id"] for f in conflicts))
            errors.append(f"{row['id']}：同一当前原句已登记依据 {conflicts_at} 的冲突，不能标 consistent")
        elif row["status"] == "consistent" and literal_present and (
            old not in quote
            or quote == old
            or any(old in body.replace(quote, " ") for body in checked_papers.values())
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
    *,
    retained_corrections: dict | None = None,
    method_claims: Sequence[Mapping[str, str]] = (),
) -> list[str]:
    """在 JSON Schema 通过后调用：意见必须引用真实原句与材料，且声明覆盖全部章节。"""
    papers = {scope["id"]: scope["text"] for scope in scopes}
    evidence = {source["id"]: source["text"] for source in sources}
    procedures = {
        (entry["scope_id"], _compact(entry["claim_quote"]).rstrip("。；"))
        for entry in method_claims
        if entry["source"] == "EXPERIMENTING.calculation_rule" and entry["source"] in evidence
    }
    reference_numbers = {
        source["id"]: source["citation_number"] for source in sources if source.get("citation_number")
    }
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
        source = evidence.get(source_id, "")
        if source_id in reference_numbers:
            marks = cited_reference_ids([], finding["claim_quote"])
            if not marks.intersection({reference_numbers[source_id], source_id.removeprefix("reference:")}):
                errors.append(f"findings[{index}].claim_quote 必须包含所引文献对应的编号或 key")
        # Spaces and line breaks inside a table cell can distinguish different
        # identifiers or measurements. Record citations must quote the actual cell text.
        matches = (finding["source_quote"].strip() in source if any(marker in source_id for marker in ("#row=", "#count=", "#sum="))
                   else quote in _compact(source))
        if source_id not in evidence or len(quote) < 4 or not matches:
            errors.append(
                f"findings[{index}].source_quote 必须逐字摘录 source_id 对应材料（至少四个非空白字符）"
            )
        elif ((scope_id, claim.rstrip("。；")) in procedures
              and any(marker in source_id for marker in ("#row=", "#count=", "#sum="))):
            errors.append(
                f"findings[{index}] 引用的是计算方法。结果表的数值或计数不能证明算法不同。"
                "请对照 EXPERIMENTING.calculation_rule 和所指脚本重新核实，"
                "有冲突则引用对应规则或代码，另有结果分歧请引用对应的结果原句。"
            )
        if not finding["explanation"].strip() or not finding["suggestion"].strip():
            errors.append(f"findings[{index}] 必须说明事实冲突及修改建议")
    if not corrections and review.get("correction_checks"):
        errors.insert(0, '本轮没有待复核的修改编号。请返回 "correction_checks": []，章节 id 只用于 reviewed_scopes 和具体问题的 scope_id。')
        return errors
    if corrections:
        normalized = {key: _compact(text) for key, text in papers.items()}
        by_source = {source["id"]: source for source in sources}
        if errors or retained_corrections is None:
            errors.extend(_correction_problems(review, normalized, corrections, by_source))
        else:
            rows = review.get("correction_checks", [])
            ids = [r["id"] for r in rows]
            expected = {c["id"] for c in corrections}
            if len(set(ids)) != len(ids) or set(ids) - expected:
                return ["correction_checks 的 id 必须来自当前清单且每项至多一次"]
            merged = {**retained_corrections, **{r["id"]: r for r in rows}}
            retained_corrections.clear()
            for check in corrections:
                ident = check["id"]
                if ident not in merged:
                    if not check.get("chapter_only"):
                        errors.append(f"{ident}：缺少判定")
                    continue
                row = merged[ident]
                # Revalidate saved rows against the latest findings as well.
                problems = _correction_problems({**review, "correction_checks": [row]},
                                                normalized, [check], by_source)
                if problems:
                    errors.extend(problems)
                else:
                    retained_corrections[ident] = row
            if errors:
                errors.append("请保留全文 findings 和 table_checks，仅补正上述纠正项；已核实的编号可省略。")
            else:
                review["correction_checks"] = list(retained_corrections.values())
    return errors


def semantic_findings(
    review: Mapping[str, Any], scopes: Sequence[Mapping[str, str]]
) -> list[dict[str, Any]]:
    """引用校验后的模型意见转成既有审计契约，保留两侧原句供人复核。"""
    names = {scope["id"]: scope["scope"] for scope in scopes}
    findings = []
    seen = set()
    for item in review["findings"]:
        key = (item["scope_id"], _compact(item["claim_quote"]), item["source_id"],
               item["source_quote"].strip())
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
