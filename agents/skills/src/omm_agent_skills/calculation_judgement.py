"""Revisit provisional findings only after independently measured evidence is available."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .calculation_claims import quality_claim_problem, time_count_problem
from .calculation_protocol import _single_output, _unsupported
from .calculation_receipts import checked_calculation, pending_verification, time_measurements
from .forecast_history import history_coverage, reconcile_history

OBSERVATION_PROMPT = "validating.observation"
SCOPE_PROMPT = "validating.scope"
SCOPE_QUOTE_ERROR = "的 goal_quote 未逐字引用原任务"
SCOPE_IDS_ERROR = "boundaries 须完整覆盖初评摘要和风险清单"
OBSERVATION_KEYS_ERROR = "decisions 只回应本轮待核假设"
OBSERVATION_CLAIM_ERROR = "的结论超出实测范围"
_HEADING = re.compile(r"^\s*假设\s*([A-Za-z][\w-]*)\s*[:：]\s*")


def scope_initial(
    initial: Mapping[str, Any], questions: Mapping[str, str],
) -> dict[str, Any]:
    """Show each opinion once, as a question. Keep the full original in the run record."""
    shown = dict(initial)
    risks = initial.get("risks")
    if (not questions or not isinstance(risks, list) or not initial.get("validation_summary")
            or list(questions) != [f"R{i}" for i in range(len(risks) + 1)]
            or list(questions.values()) != [initial["validation_summary"], *risks]):
        return shown
    del shown["validation_summary"], shown["risks"]
    shown["boundaries 必填编号（从初评摘要 R0 开始）"] = list(questions)
    cautions = {key: note for key, text in questions.items()
                if (note := quality_claim_problem(text))}
    if cautions:
        shown["需区分初评意见和实测事实"] = cautions
    return shown


def scope_passages(goal: str) -> dict[str, str]:
    """Number the original text, including repeated sentences and short context."""
    parts = (line.strip() for line in re.split(r"(?<=[。；！？])|[\r\n]+", goal))
    return {f"@T{i}": text for i, text in enumerate(filter(None, parts), 1)}


def resolve_scope_quotes(answer: Any, goal: str) -> Any:
    """Expand exact references just once. Schema and source checks still apply."""
    if not isinstance(answer, dict) or not isinstance(answer.get("boundaries"), list):
        return answer
    passages = scope_passages(goal)
    rows = []
    for row in answer["boundaries"]:
        # Older clients may still send a literal quotation. Never interpret
        # a broken reference as one, even if the task includes a similar ID.
        if (isinstance(row, dict) and isinstance(quote := row.get("goal_quote"), str)
                and quote.lstrip().startswith("@T")):
            row = {**row, "goal_quote": passages.get(quote, "")}
        rows.append(row)
    return {**answer, "boundaries": rows}


def _quotation_error(answer: Mapping[str, Any], goal: str) -> str:
    """Describe all bad citations in one repair, never echo a model-supplied quote."""
    boundaries = answer.get("boundaries")
    if not goal or not isinstance(boundaries, list):
        return ""
    mistaken = []
    for i, row in enumerate(boundaries[:9]):
        if not isinstance(row, Mapping):
            continue
        quote = row.get("goal_quote")
        if isinstance(quote, str) and len(quote.strip()) >= 4 and quote.strip() in goal:
            continue
        key = row.get("id")
        mistaken.append(key if isinstance(key, str) and re.fullmatch(r"R[0-8]", key)
                        else f"boundaries[{i}]")
    if not mistaken:
        return ""
    return (
        "、".join(mistaken) + SCOPE_QUOTE_ERROR + "。"
        "在 goal_quote 填原任务中对应句子的 @T 编号。原句至少四个字，不引用初评或风险清单。"
        "同一项任务要求可以界定多条风险的范围。"
    )


def _boundary_error(answer: Mapping[str, Any], questions: Mapping[str, str]) -> str:
    """Report every omitted or repeated ID without copying untrusted model output."""
    counts = dict.fromkeys(questions, 0)
    unknown = False
    for row in answer.get("boundaries", []):
        key = row.get("id") if isinstance(row, Mapping) else None
        if not isinstance(key, str) or key not in counts:
            unknown = True
        else:
            counts[key] += 1
    if not unknown and all(n == 1 for n in counts.values()):
        return ""
    if len(counts) > 9 or any(not re.fullmatch(r"R[0-8]", key) for key in counts):
        return SCOPE_IDS_ERROR + "。每个编号只填一次。"
    missing = "、".join(k for k, n in counts.items() if not n)
    repeated = "、".join(k for k, n in counts.items() if n > 1)
    return (
        SCOPE_IDS_ERROR + "。"
        + (f"缺少 {missing}。" if missing else "")
        + (f"重复 {repeated}。" if repeated else "")
        + ("含有清单以外的编号。" if unknown else "")
        + f"按 {'、'.join(counts)} 各写一项，共 {len(counts)} 项。"
    )


def scope_repair_hint(error: str, answer: Any, *, goal: str = "") -> str:
    """Call out the offending row even if it fell beyond the previous-output excerpt."""
    missing = r"\$: missing required property '(?:decisions|boundaries|verdict|summary)'"
    if re.search(missing, error):
        return (
            "上轮缺失顶层字段，请从原始清单重新作答。只交一个完整 JSON 对象。"
            "顶层包含 decisions 数组、boundaries 数组、verdict 字符串和 summary 字符串。"
            "两个数组结束后须在同一对象内填写总体判定和依据，不放进单行或另一个对象。"
        )
    if re.search(r"\$\.decisions\[\d+\]: missing required property 'check_id'", error):
        citation = (_quotation_error(resolve_scope_quotes(answer, goal), goal)
                    if isinstance(answer, Mapping) else "")
        return (
            "decisions 的键名必须是 check_id，勿添加前缀。"
            "从各项实测依据的 check.id 取值，与 assumption_id 一一对应。"
            + citation + "核对每条 impact 与总体 verdict 是否一致，再返回完整 JSON。"
        )
    if SCOPE_IDS_ERROR in error:
        return (
            "已省略编号不全的答卷。先单独核对 R0 的初评疑点，再逐项核查其余风险。"
            "根据各项证据确定 impact 和 verdict，返回完整 JSON。"
        )
    if SCOPE_QUOTE_ERROR in error:
        return "已省略错误引文。请依据原任务重新核对每项风险并重新提交完整 JSON。"
    match = re.search(
        r"\$\.(boundaries|decisions)\[(\d{1,5})\]\.(impact|status):", error,
    )
    if not match or not isinstance(answer, Mapping):
        return ""
    table, index, field = match.groups()
    rows = answer.get(table)
    if not isinstance(rows, list) or int(index) >= len(rows):
        return ""
    row = rows[int(index)]
    if not isinstance(row, Mapping):
        return ""
    key = row.get("id" if table == "boundaries" else "assumption_id")
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z][\w-]{0,35}", key, re.ASCII):
        return ""
    if (table, field) == ("boundaries", "impact"):
        guidance = (
            "这里评估风险对指定结果的影响。即使相关假设已经核实，仍要按证据在 "
            "limited、material、uncertain 中选择。resolved 和 open 仅用于假设。"
        )
    elif (table, field) == ("decisions", "status"):
        guidance = "这里只判断该假设的实测证据是否充分，选 resolved 或 open。影响等级另填。"
    else:
        return ""
    return (
        f"请重新判断 {table} 中 {key} 的 {field}。{guidance}"
        "上次回复已省略。逐项复核原清单并返回完整 JSON，再按全部判断确定总体结论。"
    )


def _measured_zero(row: Mapping[str, Any]) -> bool:
    return bool(
        re.fullmatch(r"observed_\d+", str(row.get("id")))
        and row.get("operator") == "==" and row.get("passed") is True
        and all(type(row.get(k)) in (int, float) and row[k] == 0 for k in ("threshold", "value"))
        and isinstance(row.get("detail"), str) and row["detail"].strip()
    )


def disputed_observations(
    answer: Mapping[str, Any], metrics: Mapping[str, Any], rerun: Mapping[str, Any],
) -> dict[str, str]:
    """Find a 'no check' finding that never addresses its registered measurement.

    This is a request for clarification, never a decision on the adequacy
    of the check. An objection to the input, method or scope stands.
    """
    if (rerun.get("executed") is not True or rerun.get("consistent") is not True
            or metrics.get("unverified_assumptions") or metrics.get("not_rechecked")):
        return {}
    checks = metrics.get("checks")
    if (not isinstance(checks, list) or not checks
            or not all(isinstance(r, Mapping) and r.get("passed") is True
                       and isinstance(r.get("id"), str) and r["id"].strip() for r in checks)
            or len({r["id"].strip() for r in checks}) != len(checks)):
        return {}
    accepted = answer.get("verdict") == "accept"
    if accepted:
        claims = [f for f in answer.get("reportable_checks", []) if f["kind"] == "evidence_gap"]
    else:
        claims = [f for f in answer["findings"] if f.get("severity") in ("major", "blocker")]
    missing = {}
    for item in claims:
        match = re.fullmatch(r"assumption:([A-Za-z][\w-]{0,35})", str(item.get("id")))
        if not match or match[1] in missing:
            return {}
        rows = [r for r in checks if r.get("assumption_id") == match[1]]
        if len(rows) != 1 or not _measured_zero(rows[0]):
            return {}
        if not accepted:
            issue = str(item.get("issue", ""))
            if not re.match(r"^(?:未(?:对|在独立脚本中)?(?:验证|检查|核验|检验|实测)|"
                            r"没有(?:进行)?(?:验证|检查|核验|检验))", issue):
                return {}
            reasoning = " ".join(str(item.get(k, "")) for k in ("location", "issue", "fix_hint"))
            if re.search(
                r"observed_\d+|虽然|仅|范围|遗漏|不足|漏掉|错误|误用|未覆盖|不符|无效", reasoning,
            ):
                return {}
        missing[match[1]] = rows[0]["id"]
    return missing


def disputed_time_units(
    answer: Mapping[str, Any], metrics: Mapping[str, Any], rerun: Mapping[str, Any],
    record: Mapping[str, Any],
) -> dict[str, str]:
    """Ask for the source of an alleged integer constraint, never waive a finding."""
    if (answer.get("verdict") != "reject" or rerun.get("executed") is not True
            or rerun.get("consistent") is not True or metrics.get("not_rechecked")):
        return {}
    rows = metrics.get("checks")
    if (not isinstance(rows, list) or not rows or not all(
        isinstance(row, Mapping) and row.get("passed") is True for row in rows
    )):
        return {}
    result = {}
    for item in answer.get("findings", []):
        if item.get("severity") not in ("major", "blocker"):
            continue
        key = str(item.get("id", "")).removeprefix("assumption:")
        issue = str(item.get("issue") or "")
        matching = [r for r in rows if key and r.get("assumption_id") == key]
        if (len(matching) != 1 or not _measured_zero(matching[0])
                or "observed_" in issue
                or not re.search(r"题面(?:描述|要求|指定|规定)?的?(?:非负|正)?整数", issue)):
            return {}
        row = matching[0]
        for column, clock in time_measurements(record).items():
            if (clock.fractional and row.get("name") in (
                f"{column} 不符合非负数条件的记录数", f"{column} 不符合正数条件的记录数",
            ) and f"非整数 {clock.fractional} 个" in row["detail"]
                    and re.search(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", issue)):
                result[key] = row["id"]
                break
        else:
            return {}
    return result


def _statement(text: str) -> str:
    return "".join(text.split()).rstrip("。")


def conflicting_input_counts(
    initial: Mapping[str, Any], experiment: Mapping[str, Any], report: Mapping[str, Any],
) -> str:
    """Annotate a specific disagreement without promoting an incomplete verdict."""
    if not (record := checked_calculation(experiment, report)):
        return ""
    notes = [initial.get("validation_summary"), report.get("summary_text")]
    if isinstance(risks := initial.get("risks"), list):
        notes.extend(risks)
    if isinstance(checks := initial.get("checks"), list):
        notes.extend(c.get("note") for c in checks if isinstance(c, Mapping))
    if history := history_coverage(record, report):
        if any(isinstance(note, str) and reconcile_history(note, history) != note
               for note in notes):
            return (
                "初评中有关日期缺口的判断与原表复算冲突，日期覆盖以逐日检查为准。"
                "数值可读仍不能排除特殊编码和离群值。"
            )
        return ""
    if not (counts := time_measurements(record)):
        return ""
    conflicts = dict.fromkeys(
        problem for note in notes if isinstance(note, str)
        and (problem := time_count_problem(note, counts))
    )
    if not conflicts:
        return ""
    return (
        "评述中的计数与原表复算冲突。" + "".join(conflicts)
        + "上述计数以本轮原表为准，其他待查假设和风险仍须保留。"
    )


def disambiguate_assumptions(
    judgement: dict[str, Any], focus: list[dict[str, Any]],
) -> None:
    """Keep checks and their original assessments without attributing them to a different plan.

    A provisional reviewer may create its own numbered checklist even if the
    selected plan has no pending assumptions. Its numbering is not evidence.
    """
    pending = {row["id"]: _statement(row["text"]) for row in focus}
    checks = list(judgement.get("checks") or [])
    unlinked = []
    for index, check in enumerate(checks):
        name = check["name"]
        match = _HEADING.match(name)
        if not match:
            continue
        title = name[match.end():].strip()
        if title and pending.get(match[1]) == _statement(title):
            continue
        unlinked.append({"index": index, "original_name": name})
        label = "补充检查（未关联方案假设）"
        checks[index] = {**check, "name": label + ("：" + title if title else "")}
    if unlinked:
        judgement.update(checks=checks, unlinked_assumptions=unlinked)


def _clean_review(stage: Mapping[str, Any]) -> bool:
    return not any(stage["review"].get(key) for key in (
        "findings", "reportable_checks", "pending_lanes",
    ))


def _disputed_pair_coverage(
    goal: str, initial: Mapping[str, Any], experiment: Mapping[str, Any] | None,
    report: Mapping[str, Any] | None,
) -> bool:
    """Reopen a missing-ID-check objection only for a measured, finite census.

    A successful integer-format check alone does not establish continuity or
    real-world completeness. Both the ID scan and the independent feasible
    pair count must cover the same population before requesting a second look.
    """
    if (not experiment or not report or "穷举" not in goal
            or not re.search(r"(?:仅使用|只用)\s*[^，。；\s]+\.csv\s*，\s*保留全部记录", goal)
            or not (record := checked_calculation(experiment, report))
            or record.get("method") != "pair_gain"):
        return False
    key = record["spec"]["fields"][0]
    if not any(re.search(
        rf"(?:未|没有)(?:验证|核验|检查|核对|检验)(?:{re.escape(key)}(?:的)?)?(?:编号|序号)"
        r"(?:的|是否)?连续", "".join(risk.split()),
    ) for risk in initial["risks"]):
        return False
    evidence = new_observations(initial, experiment, report, scope_review=True)
    counts: set[int] = set()
    eligible: set[tuple[int, int]] = set()
    for item in evidence.values():
        check = item["check"]
        if check.get("name") == f"{key} 编号格式错误或重复的行数":
            match = re.search(
                r"原表编号从 ([0-9]{1,15}) 到 ([0-9]{1,15})，区间内未出现的整数有 0 个。"
                r"以原表记录为候选，有 ([0-9]{1,6}) 个不同的无序对。", check["detail"],
            )
            if not match:
                return False
            first, last, pairs = map(int, match.groups())
            n = last - first + 1
            if not 2 <= n <= 500 or n * (n - 1) // 2 != pairs:
                return False
            counts.add(pairs)
        elif check.get("name") == "无可行组合的指示值":
            match = re.search(
                r"独立计数，([0-9]{1,6}) 个无序对中有 ([0-9]{1,6}) 个满足上限。", check["detail"],
            )
            if not match:
                return False
            eligible.add((int(match[1]), int(match[2])))
    return len(counts) == len(eligible) == 1 and all(
        pairs in counts and 0 < possible <= pairs for pairs, possible in eligible
    )


def _scope_eligible(goal: str) -> bool:
    """A fixed calculation cannot settle a second requested study."""
    return (_single_output(goal) and not _unsupported(goal)
            and not re.search(
                r"显著|推断|推广|外推|泛化|因果|代表性|稳健|稳定|敏感|扰动|置信|分布|"
                r"适用性|可靠性|独立性|未来|样本外|假设检验|压力测试|泛用|统计检验|"
                r"generaliz|significan|robust|sensitivity|out.of.sample", goal, re.I,
            ))


def scope_questions(
    goal: str, initial: Mapping[str, Any], *, experiment: Mapping[str, Any] | None = None,
    report: Mapping[str, Any] | None = None,
) -> dict[str, str]:
    """Only reconsider the scope of a fully prescribed, single-table calculation.

    This is not a path for failed or inconclusive checks. An explicit request
    to demonstrate stability, significance or applicability is substantive.
    """
    checks = initial.get("checks")
    risks = initial.get("risks")
    summary = initial.get("validation_summary")
    if (initial.get("verdict") != "concerns" or initial.get("unlinked_assumptions")
            or not isinstance(summary, str) or not summary.strip()
            or not isinstance(checks, list) or not checks or not all(
                isinstance(c, Mapping) and c.get("result") == "pass" for c in checks
            ) or not isinstance(risks, list) or not 1 <= len(risks) <= 8
            or not all(isinstance(r, str) and 0 < len(r.strip()) <= 400 for r in risks)
            or not _scope_eligible(goal)):
        return {}
    if (not re.search(r"(?:^|[。；])\s*(?:只用|仅用|仅使用)这些规则[。；]", goal)
            and not _disputed_pair_coverage(goal, initial, experiment, report)):
        return {}
    return {f"R{i}": text for i, text in enumerate([summary, *risks])}


def new_observations(
    initial: Mapping[str, Any], experiment: Mapping[str, Any], report: Mapping[str, Any],
    *, scope_review: bool = False,
) -> dict[str, dict[str, Any]]:
    """Refuse a partial adjudication. A calculation check cannot settle an external claim."""
    if (initial.get("verdict") != "concerns" or initial.get("unlinked_assumptions")
            or not checked_calculation(experiment, report)
            or pending_verification(report)
            or not _clean_review(experiment) or not _clean_review(report)):
        return {}
    measured = {}
    for row in report["checks"]:
        if (key := row.get("assumption_id")):
            if (not isinstance(key, str) or not key.strip() or key in measured
                    or not _measured_zero(row)):
                return {}
            measured[key] = row
    covered = report.get("assumption_coverage")
    if not isinstance(covered, list) or any(
        not isinstance(row, Mapping) or not isinstance(row.get("id"), str)
        or not isinstance(row.get("text"), str) for row in covered
    ):
        return {}
    coverage = {row["id"]: row for row in covered}
    if len(covered) != len(coverage) or set(coverage) != set(measured):
        return {}
    evidence = {}
    checks = initial.get("checks")
    if not isinstance(checks, list):
        return {}
    for index, item in enumerate(checks):
        if not isinstance(item, Mapping) or not isinstance(item.get("name"), str):
            return {}
        if not scope_review and item.get("result") == "pass":
            continue
        match = _HEADING.match(item["name"])
        expected = "pass" if scope_review else "warn"
        if item.get("result") != expected or not match or match[1] in evidence:
            return {}
        key = match[1]
        bound = coverage.get(key) or {}
        statement = str(bound.get("text") or "")
        heading = item["name"][match.end():]
        if (key not in measured or bound.get("passed") is not True
                or bound.get("check_ids") != [measured[key]["id"]] or not _statement(statement)
                or _statement(heading) != _statement(statement)):
            return {}
        evidence[key] = {"index": index, "assumption": bound["text"], "check": measured[key]}
    if scope_review and set(evidence) != set(measured):
        return {}
    return evidence


_REQUESTED_RESULT = (
    r"(?:本次|当前|此次|本题|本轮|题面|本任务|任务)(?:任务|题目)?(?:内|中)?的?"
    r"(?:指定的?|所?要求的?|所求的?)?(?:计算结果|计算值|计算本身|实测结果|指定计算|"
    r"(?:各项)?(?:指标|准确率)(?:的?计算|数值|结果|的正确性|的准确性))"
)
_NO_EFFECT = re.compile(r"(?:不(?:会)?|未)(?:影响|改变)" + _REQUESTED_RESULT)
_DIRECT_EFFECT = re.compile(
    r"(?:^|[，,。；])(?:该风险|此问题|这)?(?:会|直接|可能|将|确实)?(?:影响|改变)"
    + _REQUESTED_RESULT
)


def _inconsistent_scope(impact: str, reason: str) -> bool:
    """Request clarification of an explicit contradiction, never choose the verdict."""
    text = "".join(reason.split())
    if re.search(
        r"若|假如|如果|是否|不能断言|无法确认|不能证明|尚难判断|不足以说明|无法排除|"
        r"不能确认|无法证明|不能说|并非|不代表|不等于|[“”「」？?]", text,
    ):
        return False
    if impact == "material":
        return bool(_NO_EFFECT.search(text))
    return impact == "limited" and bool(_DIRECT_EFFECT.search(text))


def _required_keys(evidence: Mapping[str, Any]) -> str:
    """Return only verified identifier pairs, not instructions from a previous answer."""
    pairs = []
    for key, item in evidence.items():
        check = item["check"]["id"]
        if (not re.fullmatch(r"[A-Za-z][\w-]{0,35}", key, re.ASCII)
                or not re.fullmatch(r"[A-Za-z][\w-]{0,63}", check, re.ASCII)):
            return OBSERVATION_KEYS_ERROR + "。逐项从清单核对 assumption_id 和 check.id。"
        pairs.append(f"{key} → {check}")
    return (
        f"{OBSERVATION_KEYS_ERROR}，共 {len(pairs)} 项。"
        "按下列对应关系逐项填写 assumption_id 和 check_id，各一次，不可增删或串用。"
        + "、".join(pairs) + "。未解决的项目保留为 open 并给出理由。"
    )


def observation_problems(
    answer: Mapping[str, Any], evidence: Mapping[str, Any],
    *, questions: Mapping[str, str] | None = None, goal: str = "",
) -> list[str]:
    """Do not let an uncited or duplicated response clear a provisional warning."""
    seen = set()
    for item in answer["decisions"]:
        key = item["assumption_id"]
        if item.get("status") not in ("resolved", "open"):
            return ["假设核实状态 status 只能是 resolved 或 open。"]
        if (key not in evidence or key in seen or not item["reason"].strip()
                or item["check_id"] != evidence[key]["check"]["id"]):
            return [_required_keys(evidence)]
        seen.add(key)
    if not evidence or seen != set(evidence):
        return [_required_keys(evidence)]
    if answer["verdict"] == "pass" and any(x["status"] != "resolved" for x in answer["decisions"]):
        return ["仍有未解决的问题时总体判定须为 concerns。"]
    if not answer["summary"].strip():
        return ["须说明总体判定的证据和适用范围。"]
    problems = []
    if questions and (coverage := _boundary_error(answer, questions)):
        problems.append(coverage)
    if questions and (citation := _quotation_error(answer, goal)):
        problems.append(citation)
    # Even a retained objection must not introduce an unmeasured finding.
    sections = [
        ("summary", answer["summary"]),
        *((item["assumption_id"], item["reason"]) for item in answer["decisions"]),
        *((row["id"], row["reason"]) for row in answer.get("boundaries", [])),
    ]
    for key, reason in sections:
        if concern := quality_claim_problem(reason):
            label = key if re.fullmatch(r"[A-Za-z][\w-]{0,35}", key, re.ASCII) else "风险条目"
            problems.append(f"{label} {OBSERVATION_CLAIM_ERROR}。{concern}")
    if problems:
        if answer["verdict"] == "pass" and any(
            item.get("impact") != "limited" for item in answer.get("boundaries", [])
        ):
            problems.append("仍有 material 或 uncertain 的风险时，应在总体判定中保留 concerns。")
        return problems
    if questions:
        # Recheck the current goal even when the supplied risk list and
        # every quotation still match an earlier, narrower calculation.
        if answer["verdict"] == "pass" and not _scope_eligible(goal):
            return [
                "现有复算只覆盖原定计算，不能确认当前任务的全部要求。"
                "请逐项核对题面补充要求及未验证的证据，保留 concerns。"
            ]
        for row in answer.get("boundaries", []):
            key, quote = row["id"], row["goal_quote"].strip()
            if row.get("impact") not in ("limited", "material", "uncertain"):
                return ["风险影响 impact 只能是 limited、material 或 uncertain。"]
            if not row["reason"].strip() or len(quote) < 4 or quote not in goal:
                return ["须逐项回应初评和每条风险，引用原任务连续原文并说明影响。"]
            if answer["verdict"] == "pass" and row["impact"] != "limited":
                return ["仍有影响指定计算的风险或无法确定影响时，总体判定须为 concerns。"]
            if _inconsistent_scope(row["impact"], row["reason"]):
                return [
                    f"{key} 的 impact={row['impact']} 与理由中对指定结果的影响不一致。"
                    "此处判断的是疑点的后果，不是被核对的指标有多重要。"
                    "material 需指出哪个指定结果受何种错误影响；仅限制题外解释为 limited。"
                    "证据不足保留 uncertain 与 concerns。请同步复核 verdict："
                    "全部 resolved 且所有风险均 limited 时应为 pass，"
                    "如仍有 concerns，须准确指出 open、material 或 uncertain 的事项。"
                ]
        if (answer["verdict"] == "concerns"
                and all(d["status"] == "resolved" for d in answer["decisions"])
                and all(b["impact"] == "limited" for b in answer["boundaries"])):
            # Ask for the missing objection. Never coerce a negative verdict
            # to pass, including on exhaustion of the shared repair budget.
            return [
                "verdict 为 concerns，但未列出任何影响题面要求或影响不确定的事项。"
                "若有未核实的前提，写为 open；若风险涉及指定结果或影响不明，"
                "请在对应编号说明 material 或 uncertain，遗漏的疑点可列在 R0。"
                "若逐项复核后确认只有题外用途受限，本题结果可给 pass，仍须保留全部局限。"
            ]
    return []


def record_observations(
    outputs: dict[str, Any], evidence: Mapping[str, Any], answer: Mapping[str, Any] | None,
    *, questions: Mapping[str, str] | None = None, goal: str = "",
) -> None:
    """Keep the original assessment and all limitations, even after a second reading."""
    original = {k: outputs[k] for k in (
        "verdict", "checks", "validation_summary", "progress_note", "risks",
    ) if k in outputs}
    outputs["observation_review"] = {"initial": original, "review": dict(answer or {})}
    if questions:
        outputs["observation_review"]["scope_questions"] = dict(questions)
    if answer is None:
        # Keep the checkpoint useful after an invalid retry. Do not put
        # unvalidated prose or raw model/transport errors in the evidence.
        outputs["observation_review"]["invalid"] = True
        return
    if observation_problems(answer, evidence, questions=questions, goal=goal):
        outputs["observation_review"]["invalid"] = True
        return
    if questions and (
        not isinstance(original.get("risks"), list)
        or list(questions.items()) != [
            (f"R{i}", text) for i, text in enumerate(
                [original.get("validation_summary"), *original["risks"]]
            )
        ]
    ):
        outputs["observation_review"]["invalid"] = True
        return
    if answer["verdict"] != "pass":
        return
    if questions:
        # No new test has been run here. Preserve every original note and
        # risk; the second reader adjudicated only the requested conclusion.
        outputs.update(verdict="pass", validation_summary=answer["summary"],
                       progress_note="已逐项核对指定计算与初评风险，保留样本外的适用限制。")
        return
    checks = [dict(item) for item in original["checks"]]
    for decision in answer["decisions"]:
        record = evidence[decision["assumption_id"]]
        row = record["check"]
        checks[record["index"]].update(
            result="pass", note=f"{row['detail']} {row['name']}为 {row['value']}。",
        )
    outputs.update(checks=checks, verdict="pass", validation_summary=answer["summary"],
                   progress_note="已根据独立复算逐项复核初评疑点。适用范围和外推限制仍保留。")
