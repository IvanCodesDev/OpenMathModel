"""论文篇幅要求与实测结果。页数以正式排版 PDF 为准，字符预算只用于章节规划。"""
from __future__ import annotations

import re
import math
from collections.abc import Mapping


def page_policy(inputs: Mapping, notes=()) -> dict:
    default = {"minimum": 30, "target": 40, "upper": 50, "scope": "body", "source": "默认篇幅"}
    params = inputs.get("params") or {}
    attachments = params.get("attachment_metadata") or []
    sources = [str(item.get("excerpt") or "") for item in attachments if isinstance(item, Mapping)]
    sources += [str(inputs.get("problem_statement") or ""), str(inputs.get("goal") or ""), *notes]
    found = default
    for source in sources:
        for sentence in re.split(r"[。；;\n]", source):
            if not re.search(r"论文|正文|页数|篇幅|附录|paper|pages|(?:最多|至少|不超过|不少于).*页", sentence, re.I):
                continue
            if re.match(r"\s*附录", sentence) and not re.search(r"论文|正文|总页数|含附录|包括附录", sentence):
                continue
            whole_pdf = re.search(
                r"含附录|包括附录|附录在内|总页数"
                r"|\btotal\s+(?:of\s+)?(?:\d+\s+)?pages?\b|\d+\s+total\s+pages?\b|\bpages?\s+in\s+total\b"
                r"|\binclud\w*\s+[\w\s,&-]{0,30}?\bappend", sentence, re.I)
            # 正文口径 = 附录之前的全部页（measure_pdf 的 body_pages），所以「附录不计入总页数」也按正文核验。
            appendix_out = re.search(
                r"[不未](?:包含|包括|含|计入?)[^，,。；;]{0,8}?附录|除(?:去|了)?[^，,。；;]{0,8}?附录"
                r"|附录[^，,。；;]{0,12}?(?:除外|不计|不算|不占|不限)"
                r"|\b(?:excluding|exclusive\s+of|not\s+includ\w*|except(?:\s+for)?|other\s+than)\s+[\w\s,&-]{0,30}?\bappend"
                r"|\bappend\w*[^.;:]{0,40}?(?:\bnot|n't)\s+(?:be\s+)?count", sentence, re.I)
            scope = "total" if whole_pdf and not appendix_out else "body"
            span = re.search(r"(\d+)\s*页?\s*(?:[-~～—–至到]|以上.{0,8}到)\s*(\d+)\s*页", sentence)
            span = span or re.search(r"(\d+)\s*(?:[-–]|to|and)\s*(\d+)\s*pages", sentence, re.I)
            maximum = re.search(r"(?:不超过|不得超过|最多|上限为?)\s*(\d+)\s*页", sentence)
            maximum = maximum or re.search(r"(?:no more than|at most|maximum of|page limit(?: is| of)?)\s*(\d+)(?:\s*pages)?", sentence, re.I)
            maximum = maximum or re.search(r"(\d+)\s*[- ]page\s*limit", sentence, re.I)
            minimum = re.search(r"(?:不少于|至少|下限为?)\s*(\d+)\s*页", sentence)
            minimum = minimum or re.search(r"(?:at least|minimum of)\s*(\d+)\s*pages", sentence, re.I)
            exact = re.search(r"(?:论文|正文|页数|篇幅)(?:要求|控制在|为|写|约|共|需要|\s)*\s*(\d+)\s*页", sentence)
            if span:
                lo, hi = map(int, span.groups())
            elif maximum:
                hi = int(maximum[1])
                lo = int(minimum[1]) if minimum else 1
            elif minimum:
                lo = int(minimum[1])
                hi = max(lo, 50)
            elif exact:
                lo = hi = int(exact[1])
            else:
                continue
            if not 1 <= lo <= hi:
                continue
            target = (lo + hi) // 2 if span or (minimum and maximum) else hi if maximum else min(hi, max(lo, 40))
            found = {"minimum": lo, "target": target, "upper": hi, "scope": scope, "source": sentence.strip()}
    return found


def policy_text(policy: Mapping) -> str:
    scope = "整份 PDF（含附录）" if policy["scope"] == "total" else "摘要至参考文献的正文（附录单列）"
    return (f"{scope}，下限 {policy['minimum']} 页，目标约 {policy['target']} 页，参考上沿 {policy['upper']} 页。"
            f"依据：{policy['source']}。按每页约 1200 个 Markdown 源字符分配初始预算，"
            "该预算只作估算，最终按正式 PDF 页数核对。证据不足时记录缺少的实验、文献或数据。")


def evaluate_pages(report: Mapping, policy: Mapping) -> dict:
    result = {**report, "policy": dict(policy)}
    if report.get("status") != "measured":
        return result
    count = report["total_pages" if policy["scope"] == "total" else "body_pages"]
    gap = max(0, policy["minimum"] - count, count - policy["upper"])
    status = "within_range"
    if count < policy["minimum"]:
        status = "below_minimum"
    elif count > policy["upper"]:
        status = "above_reference"
    return {**result, "status": status, "counted_pages": count, "gap": gap}


def measure_pages(paginate, draft, figures, artifacts, policy):
    try:
        report, pdf = paginate(draft, figures, artifacts)
    except Exception as exc:
        report, pdf = {"status": "unavailable", "detail": f"PDF 页数核验失败：{str(exc)[:200]}"}, b""
    return evaluate_pages(report, policy), pdf


def page_finding(report: Mapping) -> list[dict]:
    status = report.get("status")
    if status == "within_range":
        return []
    policy = report["policy"]
    if status in ("below_minimum", "above_reference"):
        detail = (f"PDF 共 {report['total_pages']} 页，正文 {report['body_pages']} 页，附录 {report['appendix_pages']} 页；"
                  f"按{ '整份 PDF' if policy['scope'] == 'total' else '正文' }核验为 {report['counted_pages']} 页，"
                  f"要求 {policy['minimum']}–{policy['upper']} 页，偏差 {report['gap']} 页。")
        if report.get("unresolved"):
            detail += " 待处理：" + "；".join(report["unresolved"])
        kind = "page_length"
    else:
        detail = str(report.get("detail") or "PDF 页数核验未完成")
        kind = "page_review_incomplete"
    return [{"scope": "论文篇幅", "kind": kind, "numbers": [], "detail": detail}]


def plan_page_budgets(chapters: list[dict], policy: Mapping) -> list[dict]:
    """按总页数分配初稿字符预算，参考文献由引用库决定。"""
    result = [dict(chapter) for chapter in chapters]
    prose = [chapter for chapter in result if not re.search(r"参考文献|references|附录|appendix", chapter["heading"], re.I)]
    weights = []
    for chapter in prose:
        pages = chapter.get("target_pages")
        weight = pages * 1200 if isinstance(pages, (int, float)) and not isinstance(pages, bool) and math.isfinite(pages) and pages > 0 else chapter.get("target_chars")
        weights.append(float(weight) if isinstance(weight, (int, float)) and not isinstance(weight, bool) and math.isfinite(weight) and weight > 0 else 1)
    total = sum(weights)
    for chapter, weight in zip(prose, weights):
        pages = policy["target"] * weight / total
        chapter["target_pages"] = round(pages, 2)
        chapter["target_chars"] = max(1, round(pages * 1200))
    return result
