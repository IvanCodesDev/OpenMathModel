"""Route missing accepted evidence back to its producer using structured reader findings."""
from collections.abc import Mapping


_REBUILD_PROBLEMS = {
    "missing_stage_result", "missing_manifest", "missing_code", "invalid_manifest",
    "artifact_unavailable", "invalid_hash", "invalid_uri", "content_missing",
    "content_corrupt", "unreadable_text", "empty_text",
}
_PRODUCERS = ("EXPERIMENTING", "VALIDATING")
_REQUEST_KINDS = {"experiment", "validation", "data", "reference", "unspecified"}


def delivery_repair_target(findings_total: int | None, repair: Mapping | None) -> str | None:
    """Offer a single repair at the stage that can address the known problem."""
    if repair and repair.get("requires_producer_rebuild") is not False:
        source = source_repair_plan({"status": "incomplete", "problems": repair.get("problems")})
        if source:
            return source["target_state"]
    if findings_total != 0 or repair:
        return "PAPER_WRITING"
    return None


def _request_rows(rows, heading: str | None = None) -> list[dict]:
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, Mapping):
            continue
        kind, detail = row.get("kind"), row.get("detail")
        if not isinstance(kind, str) or kind not in _REQUEST_KINDS or not isinstance(detail, str) or not detail.strip():
            continue
        request = {"scope": heading or str(row.get("scope") or "正文"), "kind": kind, "detail": detail.strip()}
        if request not in result:
            result.append(request)
    return result


def section_requests(section: Mapping, heading: str) -> list[dict]:
    """Normalize current writing requests; legacy prose stays unclassified, never guessed into a stage."""
    result = _request_rows(section.get("evidence_requests"), heading)
    legacy = section.get("evidence_gap")
    if isinstance(legacy, str) and legacy.strip() and not result:
        result.append({"scope": heading, "kind": "unspecified", "detail": legacy.strip()})
    return result


def retain_requests(original: Mapping, revised: Mapping, heading: str) -> list[dict]:
    # A prose-only rewrite cannot supply an experiment, dataset or reference; keep the request
    # until a new paper run reads fresh upstream evidence, rather than clearing it by omission.
    rows = section_requests(original, heading)
    for row in section_requests(revised, heading):
        if row not in rows:
            rows.append(row)
    return rows


def paper_requests(sections) -> list[dict]:
    rows = []
    for section in sections:
        if not isinstance(section, Mapping):
            continue
        for row in section_requests(section, str(section.get("heading") or "正文")):
            if row not in rows:
                rows.append(row)
    return rows


def paper_evidence_note(previous: Mapping) -> str:
    """Give the writer the old questions, leaving their answers to the current accepted evidence."""
    requests = _request_rows(previous.get("evidence_requests")) or paper_requests(previous.get("sections") or [])
    items = [f"- {row['scope']} [{row['kind']}] {row['detail']}" for row in requests]
    if not items:
        # Older page reviews only stored free-text gaps. The writer can reassess
        # them against the current plan; a free-text line never dispatches a producer.
        review = previous.get("page_review")
        legacy = review.get("unresolved") if isinstance(review, Mapping) else None
        if isinstance(legacy, list):
            items = [f"- {line.strip()}" for line in legacy if isinstance(line, str) and line.strip()]
    if not items:
        return ""
    return "\n".join(["上一轮待复核的证据问题，请逐项对照本轮已采用的代码、结果表、检验和题目要求。",
                      *items, "有新证据的在对应章节引用本轮产物。仍需处理的必要事项按 evidence_requests 分项登记，"
                      "缺少输入的结论须标明适用边界。上轮问题中的数字不能作为本轮结果。"])


def request_findings(requests: list[dict]) -> list[dict]:
    labels = {"experiment": "实验", "validation": "检验", "data": "外部数据",
              "reference": "文献", "unspecified": "待分类"}
    findings = []
    for row in requests:
        detail = row["detail"].rstrip()
        if not detail.endswith(("。", "？", "！", ".", "?", "!")):
            detail += "。"
        findings.append({
            "scope": row["scope"], "kind": "evidence_gap", "numbers": [],
            "detail": (f"写作阶段报告的待补证据（{labels[row['kind']]}）："
                       f"{detail}需补充或核实后定稿。"),
        })
    return findings


def paper_repair_plan(source_evidence: Mapping | None, requests: list[dict]) -> dict | None:
    source = source_repair_plan(source_evidence)
    problems = list((source or {}).get("problems", []))
    # The writing contract reserves experiment/validation for work on available inputs.
    # External or unclassified requests are still reported separately at G4.
    for row in requests:
        stage = {"experiment": "EXPERIMENTING", "validation": "VALIDATING"}.get(row["kind"])
        if stage:
            problem = {"stage": stage, "code": "evidence_request", "artifact_id": "",
                       "detail": f"{row['scope']}：{row['detail']}"}
            if problem not in problems:
                problems.append(problem)
    if not problems:
        return None
    # An author's proposed comparison is not a verified defect in an accepted
    # experiment. Keep the request visible and actionable, but do not let it
    # move the default recovery point upstream of a known source defect.
    target = source["target_state"] if source else next(
        stage for stage in _PRODUCERS if any(row["stage"] == stage for row in problems)
    )
    return {"target_state": target, "problems": problems,
            "requires_producer_rebuild": source is not None}


def source_repair_plan(evidence: Mapping | None) -> dict | None:
    """Only registered source defects justify rerunning a producer; prose and read limits do not."""
    if not isinstance(evidence, Mapping) or evidence.get("status") != "incomplete":
        return None
    rows = evidence.get("problems")
    if not isinstance(rows, list):
        return None
    problems = []
    for row in rows:
        if (not isinstance(row, Mapping) or row.get("stage") not in _PRODUCERS
                or not isinstance(row.get("code"), str)
                or row.get("code") not in _REBUILD_PROBLEMS
                or not isinstance(row.get("detail"), str) or not row["detail"].strip()):
            continue
        problem = {key: row[key] for key in ("stage", "code", "detail")}
        problem["artifact_id"] = str(row.get("artifact_id") or "")
        if problem not in problems:
            problems.append(problem)
    if not problems:
        return None
    target = next(stage for stage in _PRODUCERS if any(row["stage"] == stage for row in problems))
    return {"target_state": target, "problems": problems}


def source_repair_note(feedback: Mapping | None, stage: str) -> str | None:
    """Forward G4 source defects to each responsible producer after an upstream redo."""
    if not feedback or stage not in _PRODUCERS:
        return None
    paper = (feedback.get("superseded") or {}).get("PAPER_WRITING") or feedback.get("pending_paper_evidence")
    if not isinstance(paper, Mapping):
        return None
    requests = _request_rows(paper.get("evidence_requests")) or paper_requests(paper.get("sections") or [])
    plan = paper_repair_plan(paper.get("source_evidence"), requests)
    problems = [row for row in (plan or {}).get("problems", []) if row["stage"] == stage]
    if not problems:
        return None
    return "\n".join([
        "## 论文终审退回的原始证据问题与待补任务",
        *[f"- {row['detail']}" for row in problems],
        "请重新实际执行本阶段，发布完整可复现脚本与 UTF-8 结果表，并让最终阶段报告引用本次采集的产物。"
        "旧稿和旧指标仅供定位问题，不能替代本次实测；保留原指标、检查阈值与判定口径，不得为通过而改结果。",
        "写作阶段提出的待补任务须先对照题目和现有证据复核，只补确有必要且能用现有数据完成的实验或检验。"
        "不得为凑页数增加无关实验，不得编造外部数据、文献或成功结论；无法执行时如实说明缺项与限制。",
    ])
