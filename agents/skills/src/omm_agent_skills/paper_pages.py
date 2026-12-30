"""论文篇幅要求与实测结果。页数以正式排版 PDF 为准，字符预算只用于章节规划。"""
from __future__ import annotations

import re
import math
from collections.abc import Mapping
from typing import Any

from .validation_scope import additional_study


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


def _prose_pages(policy: Mapping) -> float:
    # A short paper still needs a title, abstract, keywords and section headings.
    # Reserve space once for the whole document, not once per chapter.
    target = policy["target"]
    return target - min(0.75, target / 2) if policy["upper"] <= 3 else target


def compact_statistic_chapters(
    chapters: list[dict], requirements: str, *, feedback: Mapping | None = None,
) -> list[dict]:
    """Route one short descriptive calculation to one results table.

    Keep custom structures, evidence requests and nonstandard chapters intact.
    The writer still receives the actual plan, notation and frozen evidence.
    """
    # Automatic upstream retries can leave feedback before the first draft.
    # A paper revision or outstanding evidence request must keep its outline.
    upstream = {"VALIDATING", "EXPERIMENTING"}
    if feedback and not (
        feedback.get("auto") is True and feedback.get("target_state") in upstream
        and feedback.get("from_state") in upstream
        and "PAPER_WRITING" not in (feedback.get("superseded") or {})
        and not feedback.get("pending_paper_evidence")
    ):
        return chapters
    if re.search(r"章|节标题|附录|目录|提纲|大纲|格式|模板|结构|分别作答|第.{1,3}问", requirements):
        return chapters
    if any(c.get("evidence_gaps") or not re.search(
        r"问题重述|问题分析|数据|假设|符号|方法|统计|模型|求解|结果|检验|复核|局限|结论", c["heading"]
    ) for c in chapters):
        return chapters
    return [
        {"heading": "1 问题与数据口径", "target_pages": 0.25,
         "source_keys": ["problem_analysis", "data_preparation"],
         "brief": "说明统计对象、输入字段、样本纳入和排除顺序、分组与所求指标。"
                  "全章仅两段纯文本，不设小标题、表题或表格。分别阐明问题和规则。数字清单只供核查。所有样本数、计算结果、检验结论和表格留给第三章，正文及摘要均不提前披露。"},
        {"heading": "2 统计方法与复核", "target_pages": 0.35,
         "source_keys": ["problem_analysis", "chosen_plan", "model_assumptions", "model_symbols", "validation_summary"],
         "brief": "用简短段落写明必要的统计假设、计算公式、分组方法与独立复核步骤。"
                  "只在首次出现时行内定义用到的符号。区分题面给定条件与需要验证的假设。"
                  "本章只讲方法，不提前报告检验是否通过，不报告结果，不插入或引用表格，不照抄符号清单。"},
        {"heading": "3 结果、检验与局限", "target_pages": 0.40, "compact_results": True,
         "source_keys": ["problem_analysis", "experiment_summary", "validation_summary"],
         "brief": "在本章唯一的表 1 中一次列清题面要求的各组统计量，保留指定的小数位和末尾零。"
                  "正文引用表 1，解释差异，不重复抄数。报告实际复核范围、失败项与适用边界。"
                  "区分逐项复算与统计推断。只写实际复核过的指标，不笼统宣称全部通过或已证明可靠。"},
    ]


def compact_statistic_outline(
    outline: dict[str, Any], requirements: str, plan: str, *,
    feedback: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """A discretionary bar chart of the sole results table need not expand a short report."""
    figures = outline.get("figures_wanted")
    if figures:
        if (not isinstance(figures, list) or len(figures) != 1
                or not isinstance(figures[0], Mapping)
                or figures[0].get("source") not in ("results.csv", "./results.csv")):
            return outline
        visual = str(figures[0].get("title") or "") + str(figures[0].get("spec") or "")
        if not re.search(r"柱状图|条形图|\bbar (?:plot|chart)\b", visual, re.I):
            return outline
        if re.search(
            r"图|可视化|绘制|画出|配色|visuali[sz]|chart|plot|figure|diagram|\.png|\.svg",
            requirements + "\n" + plan, re.I,
        ):
            return outline
    planned = compact_statistic_chapters(outline["chapters"], requirements, feedback=feedback)
    if planned is outline["chapters"]:
        return outline
    result = {**outline, "chapters": planned}
    if figures:
        result.pop("figures_wanted")
    return result


def default_calculation_layout(requirements: str) -> bool:
    """Do not substitute the standard short structure for a user-defined one."""
    return not additional_study(requirements) and not re.search(
        r"章|目录|附录|大纲|模板|格式|篇幅分配|结构要求|参考文献|引文|分节|小节|"
        r"图|绘制|可视化|多表|表格|不要表|不用表|字数|chart|plot|figure|diagram|"
        r"[一二三四五六七八九十百千万\d]\s*(?:个?字|词|words?|characters?)",
        requirements, re.I,
    )


def compact_calculation_outline(outline: dict[str, Any], requirements: str) -> dict[str, Any]:
    """Reserve a single summary table for a short, fully specified calculation."""
    if not default_calculation_layout(requirements):
        return outline
    if any(row.get("evidence_gaps") or re.search(
        r"文献|附录|致谢|声明", row.get("heading", "")
    ) for row in outline["chapters"]):
        return outline
    if outline.get("evidence_gaps"):
        return outline
    # A single editor-proposed plot of the delivered table can move with the
    # results chapter. Preserve custom layouts and never silently drop a plot.
    figures = outline.get("figures_wanted")
    if figures:
        if (not isinstance(figures, list) or len(figures) != 1
                or not isinstance(figures[0], Mapping)
                or figures[0].get("source") not in ("results.csv", "./results.csv")
                or not figures[0].get("file") or not figures[0].get("title")):
            return outline
        heading = str(figures[0].get("chapter") or "")
        headings = [row.get("heading") for row in outline["chapters"]]
        if headings.count(heading) != 1 or "结果" not in heading:
            return outline
    result = {**outline, "chapters": [
        {"heading": "1 问题与数据", "target_pages": 0.22,
         "source_keys": ["problem_analysis", "data_preparation"],
         "brief": "用两段说明所求量、单位、输入字段和样本范围。只写实际执行的数据处理。"},
        {"heading": "2 计算方法与假设", "target_pages": 0.36, "registered_method": True,
         "source_keys": ["problem_analysis", "chosen_plan", "model_assumptions", "model_symbols"],
         "brief": "说明题面约束和实际算法，给出必要的公式，首次使用时行内定义符号。"
                  "不讨论未采用的备选方案或结果。"},
        {"heading": "3 结果、复核与局限", "target_pages": 0.42,
         "compact_calculation": True, "compact_results": True,
         "source_keys": ["problem_analysis", "experiment_summary", "validation_summary"],
         "brief": "只在表 1 给出所求汇总指标、单位和指定精度，正文引用并解释差异。"
                  "逐行明细见交付表，不虚构示例。说明实际复核范围、失败项和未证实假设，"
                  "将结论限定在本次数据与题面假设下。"},
    ]}
    if figures:
        chapter = result["chapters"][-1]
        result["figures_wanted"] = [{**figures[0], "chapter": chapter["heading"]}]
        chapter["brief"] += "若图件清单已有结果图，仅在本章引用并简述，不逐点复述。"
    return result


def single_results_chapter(chapters, requirements):
    """Return a one-based destination only for an unambiguous one-table brief."""
    compact = [i for i, row in enumerate(chapters, 1) if row.get("compact_results")]
    if compact:
        return compact[0] if len(compact) == 1 else None
    if not re.search(r"仅在结果章(?:节)?(?:使用|用|列出|保留)(?:一|1)(?:个|张)表", requirements):
        return None
    matches = [i for i, row in enumerate(chapters, 1) if "结果" in row.get("heading", "")]
    return matches[0] if len(matches) == 1 else None


def policy_text(policy: Mapping) -> str:
    scope = "整份 PDF（含附录）" if policy["scope"] == "total" else "摘要至参考文献的正文（附录单列）"
    reserve = (f"短篇已预留题名与摘要版面，各章正文合计约 {round(_prose_pages(policy) * 1200)} 个源字符。"
               if policy["upper"] <= 3 else "")
    return (f"{scope}，下限 {policy['minimum']} 页，目标约 {policy['target']} 页，参考上沿 {policy['upper']} 页。"
            f"依据：{policy['source']}。按每页约 1200 个 Markdown 源字符分配初始预算，"
            f"{reserve}该预算只作估算，最终按正式 PDF 页数核对。证据不足时记录缺少的实验、文献或数据。")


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


def new_layout_issue(original: Mapping[str, Any], candidate: Mapping[str, Any]) -> str:
    """A closer page count must not hide a newly clipped table or broken formula."""
    previous = (original.get("layout") or {}).get("issues", [])
    current = (candidate.get("layout") or {}).get("issues", [])
    return next((str(note) for note in current if note not in previous), "")


def page_finding(report: Mapping) -> list[dict]:
    status = report.get("status")
    layout = [
        {"scope": "论文排版", "kind": "page_review_incomplete", "numbers": [], "detail": note}
        for note in (report.get("layout") or {}).get("issues", [])
    ]
    if status == "within_range":
        return layout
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
    return [{"scope": "论文篇幅", "kind": kind, "numbers": [], "detail": detail}, *layout]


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
        pages = _prose_pages(policy) * weight / total
        chapter["target_pages"] = round(pages, 2)
        chapter["target_chars"] = max(1, round(pages * 1200))
    return result
