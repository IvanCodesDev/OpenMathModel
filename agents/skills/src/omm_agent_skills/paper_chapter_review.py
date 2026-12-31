"""Blind review of a single chapter against immutable result-table records."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from copy import deepcopy
from itertools import islice
from typing import Any

from .paper_assumptions import AssumptionGap, gap_lines
from .paper_audit import cleaning_sentences, cleaning_table_headers, figure_links, row_reduction
from .paper_calculations import replay_statement
from .paper_results import (
    REPLAY_LIMIT, REPLAY_LIMITATION, REPLAY_OUTPUTS, REPLAY_QUALIFICATIONS,
    check_summary_counts, measured_input_extrema, measured_raw_ranges, named_replay_summary,
    replay_ledger_statement,
)
from .paper_table_review import PaperTableReview, ReadBatch


CHAPTER_REVIEW_PROMPT = "paper_chapter_review.default"
PREMISE_REVIEW_ERROR = "尚无查表回执。本章包含编号假设。"
METRIC_REVIEW_ERROR = "本句已交整稿对照实测指标和复算记录核对。"


def _reading_rules(
    catalog: Mapping[str, Mapping[str, Any]], windows: Sequence[Mapping[str, Any]], *,
    deciding: bool, procedure: bool = False,
) -> str:
    """Expose only instructions applicable to the available sources and current action."""
    rules = []
    if any(entry.get("format") == "json_pointer" for entry in catalog.values()):
        rules.append(
            'JSON 指针表按实际路径筛选，如 filters={"json_pointer":"/metrics/rmse"}。'
            "路径按 / 分层，数组从 0 起，键中 ~ 和 / 转义为 ~0 和 ~1。"
            "结合文件阶段、指针含义和 value_type 核对 value。检验同时查对应 /value 和 /detail。"
            "CSV 无汇总列时先查指标表。指针样例、selector_hints 和搜索匹配数只用于定位。"
        )
    if procedure and not deciding:
        rules.append("先区分定义与结果。举例说明公式或指定测试范围不等于报告了实测值。")
        return "".join(rules)
    if not deciding:
        rules.append(
            "先找能改变结论的实测断言。短表可跨组读取，必要时同时查多张表。"
            "若需核对列合计，请限定该列及筛选条件。"
        )
        return "".join(rules)
    rules.append(
        "判定用本章待核的 C 编号。supported 和 conflict 必须引用该句已查的真实依据，"
        "最直接的证据列在首项。query 按回执抄写短编号或完整 query_id，不得跨句、跨章借用。"
        "原值保留空格与精度。核实全称结论须覆盖所有相关方法、条件和范围，"
        "反驳时一条确凿反例即可。不能从节选、空匹配或列名猜测。"
        "修正统计口径须保留有依据的值和限定，另一个数值需独立来源。若给 replacement，"
        "须能直接替换原句并保留公式、引用及表格结构。可分批提交，仍缺依据时判 unresolved。"
    )
    if any("matched" in w for w in windows):
        rules.append(
            "仅核对该筛选的记录数时，可引用完整扫描计数，如 "
            '{"query":"Q1","statistic":"matched","value":"18"}。'
            "照录整数，不能填入 row。计数不代表去重数、均值或通过数，零匹配不能断言未做实验。"
        )
    if any("integer_sum" in w or "decimal_sum" in w for w in windows):
        rules.append(
            "单列合计按回执填 statistic 为 integer_sum 或 decimal_sum，value 照录合计。"
            "核实等权均值须同时引用该选择的 matched，检查分母、单位和逐行舍入，不可用于非等权均值。"
        )
    if any(w.get("next_row") is not None for w in windows):
        rules.append(
            "next_row 表示尚有记录。沿用筛选并以 start_row=next_row 续查，或按组精查。"
            "仅引用完整扫描的匹配计数无需逐页查。自动续读不代表认可，请依据新增窗口重新判断。"
        )
    return "".join(rules)


def metric_review_retry(variables: Mapping[str, Any]) -> dict[str, str]:
    """Re-scope a failed *query* without changing the chapter or its final review.

    The normal prompt showed the reviewer the complete text. For an exact
    routed metric, ask about the remaining prose separately on the retry.
    Validation still binds to the original, unchanged chapter. The metric
    remains subject to independent whole-paper review.
    """
    fallback = {
        "__previous_output": "上轮把另有来源的汇总句当作了明细。请重读全文，只查其他表格断言。",
    }
    try:
        chapter = json.loads(variables["chapter"])
        observations = json.loads(variables["observations"])
    except (KeyError, ValueError, TypeError, RecursionError):
        return fallback
    if (not isinstance(chapter, dict) or not isinstance(observations, dict)
            or "numbered_text" in chapter):
        return fallback
    text = chapter.get("text")
    quotes = observations.get("full_text_metrics")
    if (not isinstance(text, str) or len(text) > 1200 or observations.get("windows")
            or not isinstance(quotes, list) or len(quotes) != 1
            or not isinstance(quotes[0], str) or not quotes[0].endswith("。")
            or text.count(quotes[0]) != 1):
        return fallback
    before, _, after = text.partition(quotes[0])
    if before.strip() and not before.rstrip().endswith(("。", "！", "？")):
        return fallback
    del observations["full_text_metrics"]
    chapter["text"] = before + "\n〔汇总句另交整稿核对〕\n" + after
    hint = (
        "仅上轮误查的汇总句已移交整稿，核对结果尚未确定。请重新通读剩余原文。"
        "若有明细表能核对的实测断言，用 table_queries 查询原句。若无，用 no_table_claims "
        "说明各段内容及无需查询的原因。不要查询省略标记或重复上一次的查询。"
    )
    return {
        "chapter": json.dumps(chapter, ensure_ascii=False),
        "observations": json.dumps(observations, ensure_ascii=False),
        "__previous_output": hint,
    }

_COORDINATION = re.compile(r"与|和|及|、|/|\b(?:and|both)\b", re.I)
_UNIVERSAL = re.compile(r"所有|全部|全体|(?<!平)均(?:为|在|用|按)|统一采用|\b(?:all|each|every|both)\b", re.I)
_MEASURE = re.compile(r"精度|准确率|指标|间隔|区间|差值|均值|平均|方差|偏差|误差|得分|占比|"
                      r"\b(?:percent\w*|averag\w*|scores?|means?|accuracy|rates?|intervals?|errors?)\b", re.I)
_COMPARISON = re.compile(r"相对|相比|对比|比较|优于|高于|低于|领先|落后|胜过|"
                         r"\b(?:against|versus|outperform\w*|higher|lower|compared)\b", re.I)
_CONDITION = re.compile(r"(?:中|时|内)[，,]|下|\b(?:across|under|during|for|on|within)\b", re.I)


# Match only the structured status produced by AssumptionEvidence.summary.
# Additional measurements in the same sentence still require a table query.
_ASSUMPTION_STATUS = re.compile(
    r"按本轮检验记录(?:，(?:部分假设|假设[A-Za-z]+\d+(?:、[A-Za-z]+\d+){0,7})"
    r"(?:的关联检查均通过|存在未通过的检查|缺少完整的逐项检验依据)){1,3}[。；;]?"
)
# A confusion matrix cannot establish which assumptions were tested.
# Route only a statement about the scope of the checks, never an assertion
# that the distributions match or that a dataset is actually free of errors.
_VALIDATION_LIMITS = re.compile(
    r"(?:尽管(?:本轮)?检验通过了所有关联假设，但)?"
    r"未对训练集与测试集的?分布是否一致作出判断"
    r"(?:，也未确认原始数据是否存在(?:未被发现的)?异常值(?:或采样偏差)?)?[。；;]?"
)


# Coverage claims must be reviewed against the individual named checks, not
# inferred from the number of cells in a result table. Keep numeric values,
# comparisons and any extra conclusion in the table review.
_COUNT_RATE_LIST = r"样本数、(?:通过数[与及和]通过率|合格数[与及和]合格率)"
_RECOUNT_LIST = re.compile(
    r"(?:具体而言，|检验结果显示，|经独立复核，)?"
    rf"(?:总体|各组|每组)?的?{_COUNT_RATE_LIST}"
    rf"(?:，(?:以及|及|与)(?:各组|每组)的?(?:{_COUNT_RATE_LIST}|对应指标))?"
    r"(?:均|都)?(?:通过(?:检验|复核)|与(?:独立)?(?:复核|检验|复算)(?:脚本)?(?:计算)?结果(?:完全)?一致)"
    r"(?:，未发现(?:差异|偏差|不一致项))?[。；]?"
)
_COVERAGE_REPORT = re.compile(
    rf"(?:本轮|本次)?(?:检验|复核)(?:过程)?(?:覆盖|包括)(?:总体)?{_COUNT_RATE_LIST}"
    r"(?:，以及[\u4e00-\u9fffA-Za-z]{1,8}组(?:[、与及和][\u4e00-\u9fffA-Za-z]{1,8}组){0,5}"
    r"的对应指标)?，共计?[1-9]\d{0,5}项，全部通过[。；]?"
)

# These are names of checks, not measured results. Keep the list closed and
# require a full review against the actual receipts, including missing checks.
_REPLAY_SCOPE = r"(?:结果表行数|标识一致性|各列数值一致性|核心指标一致性)"
_REPLAY_REPORT = re.compile(
    rf"(?:(?:本次|本轮)?(?:检验|检查|复核)(?:过程)?(?:覆盖|包括)了?{_REPLAY_SCOPE}"
    rf"(?:[、与及和]{_REPLAY_SCOPE}){{1,3}}[，,](?:全部|均)(?:通过|达标)"
    r"|(?:所有|全部|各)列[与及和]汇总指标(?:均|都)?与(?:原始记录|独立复算结果)(?:完全)?一致"
    r"(?:[，,]未发现结果表行数、标识、列值或指标不一致问题)?"
    r"|(?:具体而言，)?结果表行数、列内容、指标值及索引完整性均未发现偏差"
    r"|本轮独立复算的[1-9]\d{0,5}项一致性检查均通过)[。；;]?"
)

# Field coverage and agreement with an independent replay are facts about
# the checks. The same words next to scores or comparisons stay in scope.
_RANK_REPLAY_FIELDS = re.compile(
    r"(?:本轮|本次)?独立(?:复算|复核)对结果表的?(?:全部|所有)字段进行了核对[，,]"
    r"包括(?:对象|样本|记录|选手|球员|候选人)?标识、主方案[与及和]敏感性分析的"
    r"(?:排名|名次)[与及和]得分[，,]确认(?:全部|所有)数值与(?:原始记录|复算结果)一致[。；]?"
)
_RANK_REPLAY_METRICS = re.compile(
    r"(?:同时[，,]|此外[，,])?对主方案最高(?:得)?分[与及和]前"
    r"(?P<top>[一二两三四五六七八九十]|[1-9]\d?)名重合(?:人数|数|个数)"
    r"(?:等)?汇总指标(?:也)?进行了(?:验证|复核|核对)[，,]未发现(?:差异|偏差)[。；]?"
)


_PLAN_REFERENCE = re.compile(
    r"(?:统计|计算|实验)过程依据模型假设[A-Z]\d{1,3}(?:至[A-Z]\d{1,3})?"
    r"及方案[A-Z]的步骤执行[。；]?"
)


# A limitation names a question left open, not the direction or size of an
# observed effect. Route the entire sentence, never an embedded qualification.
_UNASSESSED_EFFECT = (
    r"未(?:覆盖|评估|检验|分析|考察)(?:去重(?:策略|方式)|抽样(?:策略|方式)|"
    r"(?:不同分组下)?样本量差异)对(?:样本代表性|统计稳定性|估计精度|结果稳定性)的影响"
)
_SCOPE_LIMIT = re.compile(
    rf"(?:(?:当前|本次|本项|本)(?:分析|研究|统计)(?:尚)?{_UNASSESSED_EFFECT}"
    rf"(?:[，,](?:亦|也|且)?{_UNASSESSED_EFFECT})?"
    r"|(?:此外，)?(?:本研究|本分析|本次分析)?未"
    r"(?:对(?:不同(?:区域|组别|分组|班次)的|组间)(?:样本分布|比例|均值)?差异)?"
    r"(?:进行|开展|实施)(?:统计)?(?:显著性检验|假设检验|因果推断)"
    r"(?:，仅(?:呈现|报告|进行)描述性?统计(?:结果)?)?)[。；]?"
)

_MAE_DEFINITION = re.compile(
    r"平均绝对误差(?:（MAE）|\(MAE\))?(?:反映|表示|衡量)(?:了)?"
    r"(?:预测值[与和]实际值|实际值[与和]预测值)(?:之间)?的"
    r"(?:平均偏离程度|平均绝对差(?:异)?|绝对差的平均值|平均绝对距离)"
    r"(?:[，,](?:其)?单位(?:为|是)(?P<unit>[\u4e00-\u9fff]{1,12}))?[。；]?"
)
_QUEUE_METHOD = re.compile(
    r"(?:采用|利用|使用)离散事件(?:仿真|模拟)(?:方法)?[，,]"
    r"模拟(?:单队列)?先到先服务(?:队列)?(?:规则)?[，,]"
    r"服务台按最早可用时间分配(?:旅客|顾客)[，,]"
    r"计算(?:全部|所有)(?:旅客|顾客)的平均等待时间。"
)
_QUEUE_MEAN = re.compile(
    r"(?:两种(?:配置|情形)下?的?)?(?:平均等待时间|均值|平均值)的?(?:计算)?"
    r"(?:(?:以|按)(?:全部|所有)(?:到达记录|旅客|顾客)(?:数|人数)?(?:为分母|计算)"
    r"|分母(?:是|为)(?:全部|所有)(?:到达记录|旅客|顾客)(?:数|人数)?)"
    r"(?:[，,](?:也?包括(?:了)?零等待(?:者|的旅客|记录)|零等待(?:者|的旅客|记录)也计入(?:分母|人数)?))?。"
    r"|(?:两种(?:情形|配置)均(?:基于|使用)相同的(?:旅客)?到达[和与]服务(?:记录|时间序列)[，,]且)?"
    r"(?:所有|全部)记录均计入平均值计算[，,]包括等待时间为零的(?:旅客|记录)。"
)
# These symbols are defined by the pinned pair-selection method section. A
# procedure can name its constraint, but cannot also introduce a measured ID,
# an achieved gain or a total from the selected pair. Keep those on the CSV.
_PAIR_OBJECTIVE = r"G_{ij}=g_i+g_j=\frac{q_i}{k_i(k_i+1)}+\frac{q_j}{k_j(k_j+1)}"
_PAIR_METHOD = re.compile(
    r"(?:(?:该结果由)?(?:实验)?脚本(?:`experiment\.py`|experiment\.py)"
    r"(?:计算得出[，,])?(?:其)?(?:核心逻辑|计算步骤|计算过程)(?:为|如下)[：:])?"
    r"(?:对(?:所有|每个|各)?(?:候选)?路段\$i\$[，,]计算(?:其)?单车道负荷下降量"
    r"\$g_i=(?:\\frac\{q_i\}\{k_i\(k_i\+1\)\}|\\frac\{q_i\}\{k_i\}-\\frac\{q_i\}\{k_i\+1\})\$"
    r"[，,](?:随后|再|然后)?)?"
    r"(?:枚举|穷举)(?:所有|全部)?满足\$l_i\+l_j(?:\\leq?|≤)(?P<budget>[0-9]+(?:\.[0-9]+)?)\$"
    r"的(?:路段)?无序对\$\\\{i[,，]j\\\}\$[，,]"
    r"(?:比较|计算|最大化)(?:总)?收益\$G_\{ij\}=g_i\+g_j\$"
    r"(?:[，,](?:并)?按(?:题设|规则|题设规则)择优)?。"
)
# A one-row delivery can show the selected identifiers, never how ties were
# broken or how the other pairs were enumerated. Only route complete rules.
_PAIR_PRIORITY = re.compile(
    r"(?:本?算法|本?模型)?在(?:所有|全部)可行(?:组合|路段对)中[，,]"
    r"(?:优先|先|首先)比较(?:总收益|收益之和)[，,](?:其次|再)比较总里程[，,]"
    r"最后(?:以|按)(?:路段)?编号字典序排序(?:[，,]确保结果唯一性)?。"
)
_PAIR_ENUMERATION = re.compile(
    r"(?:(?:本?模型|本文|本章)在总里程不超过(?P<limit>[0-9]+(?:\.[0-9]+)?)英里的约束下"
    r"[，,](?:通过|采用)穷举法枚举(?:所有|全部)可行路段对"
    r"|(?:(?:本文|本章)基于题设条件[，,])?(?:通过)?穷举(?:所有|全部)满足总里程不超过"
    r"(?P<budget>[0-9]+(?:\.[0-9]+)?)英里的路段对[，,]计算各组合的单车道负荷下降量之和)"
    r"[，,]并(?:依据|按)收益、里程和编号(?:依次比较[，,]选出最优组合|顺序择优)。"
)
_NORMALIZATION_METHOD = re.compile(
    r"(?:本?模型|本文|本研究)?(?:采用|使用)(?:全体|全样本)?极差标准化(?:方法)?"
    r"(?:对[\u4e00-\u9fff]{0,12}数据进行归一化处理)?"
    r"(?:[，,]确保各指标在统一尺度下比较)?[。；]?"
)
_NAMED_NORMALIZATION = re.compile(
    r"(?:(?:本|该)?模型|本文|本研究)?(?:采用|使用)(?:全体|全样本)极差标准化(?:方法)?对\s*"
    r"(?P<left>\x60?)(?P<x>[A-Za-z_]\w*)(?P=left)\s*[和与、]\s*"
    r"(?P<right>\x60?)(?P<y>[A-Za-z_]\w*)(?P=right)\s*(?:两项)?指标进行处理"
    r"[，,]标准化后两列均映射至单位区间。", re.ASCII,
)
_WEIGHT_CALCULATION = re.compile(
    r"(?:该|此|综合|该综合)得分(?:是|为)?(?:通过)?对[\u4e00-\u9fff、]{2,36}"
    r"(?:分别)?进行(?:全体|全样本)?极差标准化后[，,]?按"
    r"(?:0(?:\.\d+)?|1(?:\.0+)?)(?:和|与|、)(?:0(?:\.\d+)?|1(?:\.0+)?)"
    r"(?:的)?权重(?:加权)?计算(?:得出|得到)(?:的)?[。；]?"
)
# A proxy that cannot describe the whole construct is a statement about
# feature selection. The qualifier “全部” need not describe all observations.
_SCORE_SCOPE = re.compile(
    r"(?:(?:本|该)模型(?:的局限性在于)?)?仅(?:基于|使用|采用)"
    r"(?P<inputs>[\u4e00-\u9fff、]{2,32})[，,]"
    r"未(?:考虑|纳入|包含)(?P<omitted>[\u4e00-\u9fff、]{2,36})[，,]"
    r"(?:因此|故)?(?:该|综合|该综合)?得分(?:不能|无法)(?:完全|全面)?(?:代表|反映|衡量)"
    r"[\u4e00-\u9fff]{2,24}[。；]?"
)
_SCORE_SCOPE_REVERSED = re.compile(
    r"(?:此外[，,])?未(?:考虑|纳入|包含)(?P<omitted>[\u4e00-\u9fff、]{2,36})[，,]"
    r"(?:该|综合|该综合)?得分仅(?:反映|衡量|代表)(?P<inputs>[\u4e00-\u9fff、]{2,32})[，,]"
    r"(?:不能|无法)(?:完全|全面)?(?:代表|反映|衡量)[\u4e00-\u9fff]{2,24}[。；]?"
)
_FUTURE_PROPOSAL = re.compile(
    r"(?:建议)?(?:后续|未来)研究可(?:引入|考虑|采用)[\u4e00-\u9fff、]{2,40}(?:等方法)?"
    r"以(?:提升|提高|增强)模型的(?:解释力|适应性|预测能力|解释力与预测能力)[。；]?"
)


def _validation_statement(text: str) -> bool:
    compact = "".join(text.split())
    return bool(
        check_summary_counts(compact) or named_replay_summary(text) or replay_ledger_statement(text)
        or _ASSUMPTION_STATUS.fullmatch(compact)
        or _VALIDATION_LIMITS.fullmatch(compact)
        or _REPLAY_AGREEMENT.fullmatch(compact) or _RECOUNT_LIST.fullmatch(compact)
        or _REPLAY_REPORT.fullmatch(compact)
        or compact.rstrip("。；;") in (REPLAY_LIMIT, REPLAY_OUTPUTS)
        or _PLAN_REFERENCE.fullmatch(compact)
        or re.fullmatch(
            r"(?:由于)?未对样本独立性进行验证，(?:分析)?结果仅反映样本内差异，不涉及总体推断[。；]?",
            compact,
        )
        or (not _COMPARISON.search(compact) and _COVERAGE_REPORT.fullmatch(compact))
    )


def _chapter_prose(text: str) -> Iterator[tuple[int, int, str]]:
    """Locate prose without altering the original line numbers or character offsets."""
    fence = ""
    offset = 0
    for index, line in enumerate(text.splitlines(keepends=True)):
        start = offset
        offset += len(line)
        if fence:
            # A shorter marker, the other kind of fence, or a language tag
            # inside an example does not turn its contents back into prose.
            marker = line.strip()
            if (marker.startswith(fence) and not marker.strip(fence[0])
                    and not line.startswith(("    ", "\t"))):
                fence = ""
            continue
        if marker_match := re.match(r" {0,3}(\x60{3,}|~{3,})", line):
            fence = marker_match[1]
        # Authors also indent ordinary paragraphs. Keep them addressable,
        # including a tab before the very first sentence in a chapter.
        elif not line.lstrip().startswith(("#", "|", ">")):
            yield index, start, line


def group_claims(
    text: str, *, include_check_counts: bool = False, routed: Sequence[str] = (),
) -> list[str]:
    """Locate scope qualifiers in prose and captions independently of model-selected numeric claims."""
    claims = []
    captions = {index: alt for alt, _, index in figure_links(text)}
    for index, _, line in _chapter_prose(text):
        line = line.strip()
        if index in captions:
            line = captions[index] if captions[index] in line else ""
        elif line.startswith(("![", "<img")):
            continue
        for clause in re.split(r"(?<=[。！？；;])\s*|(?<=\.)\s+(?=[A-Z])", line):
            if include_check_counts and (clause in routed or _validation_statement(clause)):
                claims.append(clause)
                continue
            compare = _COMPARISON.search(clause)
            if _UNIVERSAL.search(clause) and (compare or _MEASURE.search(clause)):
                claims.append(clause)
            elif compare:
                before, after = clause[:compare.start()], clause[compare.end():]
                if ("±" in clause and _COORDINATION.search(clause)
                        or _CONDITION.search(before) and _COORDINATION.search(before) and _COORDINATION.search(after)):
                    claims.append(clause)
    return list(dict.fromkeys(claims))


# A statement about agreement between a calculation and its independent
# replay is not a comparison between experimental groups. Keep the grammar
# narrow: measurements, named groups and additional outcomes stay in scope.
_REPLAY_AGREEMENT = re.compile(
    r"(?:检验结果显示，|数据一致性检验显示，|经独立复核，)?(?:所有|全部|各项|上述)(?:统计|关键|实验|核心)?指标(?:均|都)?(?:"
    r"通过复核，未发现异常或不一致项|可复现，仅限于样本内一致性|"
    r"在(?:独立)?(?:复核|复算|检验)中通过(?:，未发现偏差)?，仅限于样本内一致性|"
    r"通过独立(?:复核|复算)(?:验证)?一致|"
    r"通过独立复核(?:验证，确认与实验脚本输出一致|，仅限于样本内一致性)|"
    r"与(?:原始数据|(?:独立)?复算结果)一致，仅限于样本内一致性|"
    r"与原始计算结果一致(?:，未发现偏差)?|"
    r"通过(?:了)?一致性(?:检验|检查|复核|验证)(?:[，,]表明统计结果在样本内具有一致性)?|"
    r"(?:在|经)?(?:实验(?:结果)?(?:与|和))?"
    r"(?:独立)?(?:复核|复算|检验)(?:中|后|结果)?(?:均|都)?(?:完全)?一致)"
    r"(?:[，,](?:未发现不一致项|未发现计算偏差|但?结论不具有外推性|仅限于样本内一致性))*[。；;]?"
)

# A summary table cannot establish the assumptions used to construct it.
# Leave actual measurements and test outcomes in scope, even on a labelled line.
_PREMISE = re.compile(r"^(?:[-*]\s*)?(?:\*\*)?[A-Za-z]+\d+(?:\*\*)?\s*[：:]")
_OBSERVATION = re.compile(r"实测|观察到|结果显示|检验|验证|复核|通过|失败|显著|样本量为|[0-9](?:\.\d+|[%％])")
_CLEANING_ROWS = re.compile(
    r"(?:此外，|检验(?:结论|结果)显示，|根据(?:实验阶段的)?清洗记录，)?"
    r"清洗前(?:后(?:数据)?(?:行数|样本数)(?:均为(?P<both>\d+)|"
    r"分别为(?P<before>\d+)(?:与|和|、)(?P<after>\d+))|"
    r"数据行数为(?P<input_rows>\d+)，清洗后为(?P<output_rows>\d+)|"
    r"(?:(?:原始)?数据)?共(?P<raw>\d+)(?:行|条记录)，清洗后保留(?P<kept>\d+)(?:行|条(?:记录)?))"
    r"(?:，(?:删减|删行|删去)比例为(?P<rate>[0-9]{1,3}(?:\.[0-9]{1,10})?)(?P<pct>[%％])?)?"
    r"(?:，仅凭行数无法判断数据完整性|(?P<dedup>，表明数据清洗有效去除重复记录))?[。；]?"
)


def cleaning_row_facts(counts: tuple[int, int]) -> dict[str, int | str]:
    """Expose both operands and the net change, never a claim of data integrity."""
    before, after = counts
    if not 0 < after <= before:
        return {}
    removed = before - after
    return {
        "rows_before": before, "rows_after": after, "net_rows_removed": removed,
        "net_reduction": f"{removed}/{before}",
        "net_reduction_fraction_approx": f"{removed / before:.8f}",
        "net_reduction_percent_approx": f"{removed / before:.6%}",
    }


def measured_row_statement(sentence: str, counts: tuple[int, int] | None) -> bool:
    """Route only exact row counts and correctly rounded reductions to the cleaning receipt."""
    if not counts or not 0 < counts[1] <= counts[0]:
        return False
    compact = "".join(sentence.split())
    compact = re.sub(
        r"^清洗前样本数为(\d+)个，清洗后保留(\d+)个样本（删行比例为?([0-9.]+[%％])）([。；]?)$",
        r"清洗前数据共\1行，清洗后保留\2行，删行比例为\3\4", compact,
    )
    before, after = counts
    compact = re.sub(
        r"^清洗(?:过程)?删除了([0-9.]+[%％])的数据行([。；]?)$",
        rf"清洗前数据共{before}行，清洗后保留{after}行，删行比例为\1\2", compact,
    )
    # Require the stated net reduction as well as the retained count. The
    # denominator always comes from the original input, never the output.
    removed = row_reduction(compact)
    if removed:
        if removed[1] != str(before - after):
            return False
        compact = f"清洗前数据共{before}行，清洗后保留{removed[2]}行{removed[3] or ''}"
    # Only unwrap a complete literal, never an expression or a partial delimiter.
    compact = re.sub(
        r"(比例为)\$([0-9]{1,3}(?:\.[0-9]{1,10})?[%％]?)\$(?=[。；]?$)", r"\1\2", compact,
    )
    match = _CLEANING_ROWS.fullmatch(compact)
    if not match:
        return False
    raw = match["both"] or match["before"] or match["raw"] or match["input_rows"]
    kept = match["both"] or match["after"] or match["kept"] or match["output_rows"]
    if raw != str(before) or kept != str(after):
        return False
    if match["dedup"] and before == after:
        return False
    if not (rate := match["rate"]):
        return True
    value = int(rate.replace(".", ""))
    if not value or before == after:
        return value == 0 and before == after
    scale: int = 10 ** len(rate.partition(".")[2]) * (100 if match["pct"] else 1)
    return 2 * abs(value * before - (before - after) * scale) <= before


_CAUTION = re.compile(
    r"样本量(?:较小|有限)(?:且未验证字段完整性)?|未验证字段完整性|存在数据误判风险|"
    r"仅限于本样本|不能据此推断因果关系"
)


def selection_statement(
    text: str, key: str, counts: tuple[int, int] | None,
) -> str:
    """Normalize complete, verified reduction sentences before pagination and audit."""
    if not counts or not key or "比例" not in text:
        return text
    before, after = counts
    if not 0 < after < before:
        return text
    removed = before - after
    # Both operands must come from the verified first-record receipt. An
    # explicitly named key must match it, including spelling and boundaries.
    # Keep comparisons, actual concerns and mixed claims untouched.
    operands = (
        rf"(?:在?(?:数据)?清洗过程中，)?原始数据共{before}(?:条记录|行)，"
        rf"经?(?:按{re.escape(key)})?去重后保留{after}(?:条(?:记录)?|行)|"
        rf"清洗后数据行数为{after}，较原始数据减少{removed}行|"
        rf"清洗前后数据行数分别为{before}与{after}"
    )
    pattern = re.compile(
        rf"(?:此外，)?(?:{operands})，(?:删减|删行)比例为(?P<rate>[0-9.]{{1,14}}[%％]?)"
        rf"(?:，符合预期|，说明数据清洗过程有效剔除了{removed}条重复记录，未引入其他数据偏差)?。"
    )

    def narrow(match: re.Match[str]) -> str:
        claim = pattern.fullmatch("".join(match[0].split()))
        if not claim or ("按" in match[0] and key not in match[0]):
            return match[0]
        canonical = f"清洗前后数据行数分别为 {before} 与 {after}，删行比例为 {claim['rate']}。"
        if not measured_row_statement(canonical, counts):
            return match[0]
        return match[0][:len(match[0]) - len(match[0].lstrip())] + canonical

    fence = ""
    lines = []
    for line in text.splitlines(keepends=True):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            marker = stripped[:3]
            fence = "" if marker == fence else fence or marker
        elif (not fence and not line.startswith(("    ", "\t"))
              and not any(c in line for c in ('"', "“", "”", "「", "」", "|", "`", ">", "$"))):
            line = re.sub(r"(?:^|(?<=。))[^。！？；\n]{1,180}。", narrow, line)
        lines.append(line)
    return "".join(lines)


def _first_record_summary(sentence: str, key: str, counts: tuple[int, int]) -> bool:
    """Reconcile optional first-record and deletion clauses with a bound receipt."""
    before, after = counts
    clauses = [part.strip() for part in re.split("[，,]", sentence.strip().rstrip("。；"))]
    if clauses and clauses[0] in {"数据清洗过程中", "在清洗过程中", "清洗过程中"}:
        clauses.pop(0)
    if len(clauses) < 3:
        return False
    policy = re.fullmatch(
        rf"(?:依据|按|按照)\s*{re.escape(key)}\s*去重(?:并|后)保留"
        r"(?:首次(?:出现的?)?|首条)(?:记录|样本)", clauses[0],
    )
    if policy:
        clauses.pop(0)
    if len(clauses) < 2:
        return False
    # Keep both operands mandatory, even if an isolated percentage would
    # independently round to the right value.
    if not clauses[0].startswith("清洗前") or not clauses[1].startswith("清洗后"):
        return False
    if len(clauses) > 2 and re.fullmatch(
        rf"(?:删除|删去|去除)\s*{before - after}\s*(?:行|条)重复记录", clauses[2],
    ):
        clauses.pop(2)
    elif not policy:
        return False
    if len(clauses) > 3 or (len(clauses) == 3 and "比例" not in clauses[2]):
        return False
    return measured_row_statement("，".join(clauses), counts)


def _replay_with_cleaning(quote: str, counts: tuple[int, int] | None) -> bool:
    """Route a compound receipt to the full review only if every clause is accounted for."""
    if not counts or len(quote) > 512 or "清洗" not in quote:
        return False
    text = "".join(quote.split()).rstrip("。；;")
    clauses = re.split("[，,]", text)
    if clauses[0] in {"检验结论表明", "检验结果显示", "经独立复核"}:
        clauses = clauses[1:]
    # No extra numbers, group comparisons, extrapolations or unrecognised qualifications.
    if not 2 <= len(clauses) <= 7 or not _REPLAY_AGREEMENT.fullmatch(clauses[0]):
        return False
    for end in range(len(clauses), 1, -1):
        if measured_row_statement("，".join(clauses[1:end]), counts):
            return True
        if not _CAUTION.fullmatch(clauses[end - 1]):
            break
    return False


def _gap_claims(text: str, gaps: Mapping[str, AssumptionGap]) -> dict[str, str]:
    """Keep an entire limitation in the full review, including the reason after the premise."""
    lines = text.splitlines()
    claims = {}
    for index, gap in gap_lines(text, gaps).items():
        line = lines[index].strip()
        if text.count(line) == 1:
            claims[line] = gap.scope
    if (any("缺少对极端值的检测" in scope for scope in claims.values())
            and not re.search(r"(?m)^\s*(?:\x60{3}|~~~)", text)):
        for match in re.finditer(
            r"(?:^|(?<=[。！？\n]))(?:此外，)?由于未对原始数据进行(?:离群|异常)值检测，"
            r"无法确认是否存在极端值对预测结果造成系统性偏差。", text,
        ):
            if text.count(match[0]) == 1:
                claims[match[0]] = "validation_summary"
    return claims


def _replay_qualification(part: ChapterTableReview, sentence: str) -> bool:
    method = getattr(part, "verified_method", None)
    return bool(method and sentence.removesuffix("。") in REPLAY_QUALIFICATIONS.get(method, ()))


def validation_only_claims(part: ChapterTableReview) -> list[str]:
    if not part.check_totals:
        return []
    # Re-scan the current manuscript. A previously routed sentence may have
    # acquired a measured comparison, or moved into a quotation or example.
    statements = getattr(part, "validation_statements", ())
    quotes = [
        quote for quote in group_claims(
            part.scope["text"], include_check_counts=True, routed=statements,
        )
        if _validation_statement(quote)
        or (quote in statements and (
            quote == getattr(part, "verified_replay", "") or _replay_qualification(part, quote)
            or part._rank_replay(quote)
        ))
        or _replay_with_cleaning(quote, getattr(part, "cleaning_counts", None))
    ]
    if getattr(part, "gap_claims", None):
        current = _gap_claims(part.scope["text"], part.gaps)
        quotes.extend(q for q in part.gap_claims if q in current and q not in quotes)
    return quotes


def uncovered_group_claims(part: ChapterTableReview) -> list[str]:
    # The reviewer has seen the entire, exact definition chapter. A generic
    # word like "all" in a sorting rule does not justify a second CSV review.
    if getattr(part, "procedure", None) and part.reason:
        return []
    def normalize(quote: str) -> str:
        return "".join(quote.split()).rstrip("。！？；;.")
    reviewed = [normalize(v["claim_quote"]) for v in part.verdicts.values() if v["status"] != "unresolved"]
    routed = [*validation_only_claims(part), *getattr(part, "method_statements", {}),
              *getattr(part, "metric_statements", ())]
    return [quote for quote in group_claims(part.scope["text"])
            if quote not in routed and not any(normalize(quote) in q for q in reviewed)]


def _row_anchors(text: str, columns: list[str]) -> dict[str, str]:
    """Map unambiguous 'group column literal' addresses to verbatim Markdown rows."""
    if not 2 <= len(columns) <= 16 or len(set(columns)) != len(columns):
        return {}
    if not all(re.fullmatch(r"\w{1,48}", label) for label in columns):
        return {}
    anchors: dict[str, str] = {}
    header = separator = False
    fence = ""
    for line in text.splitlines():
        if fence:
            if re.fullmatch(rf" {{0,3}}{fence}{fence[0]}*\s*", line):
                fence = ""
            continue
        if marker := re.match(r" {0,3}(\x60{3,}|~{3,})", line):
            fence = marker[1]
        if not line.startswith("|") or not line.rstrip().endswith("|"):
            header = separator = False
            continue
        cells = [v.strip() for v in line.rstrip()[1:-1].split("|")]
        if header:
            separator = len(cells) == len(columns) and all(
                re.fullmatch(r":?-{3,}:?", v) for v in cells
            )
            header = False
        elif not separator:
            header = cells == columns
        elif (len(cells) == len(columns) and re.fullmatch(r"\w{1,48}", cells[0])
              and all(re.fullmatch(r"-?\d+(?:\.\d+)?%?", v) for v in cells[1:])):
            for col, val in zip(columns[1:], cells[1:], strict=True):
                key = f"{cells[0]} {col} {val}"
                anchors[key] = line.rstrip() if key not in anchors else ""
    return anchors


def chapter_catalog(
    tables: Mapping[str, Mapping[str, Any]], sources: Sequence[Mapping[str, str]], *,
    experiment: Mapping[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """A few literal selector values help find records. Samples are never citable evidence."""
    previews = {s["id"]: s["text"] for s in sources if s["id"].startswith("artifact:")}
    catalog = {}
    receipts = (experiment or {}).get("calculation_output_sha256") or {}
    for i, (ident, entry) in enumerate(tables.items(), 1):
        header = entry["table"]["columns"]
        # Preview selectors must never change the evidence manifest or its
        # fingerprint for another chapter or a resumed review.
        samples = deepcopy(dict(entry["table"].get("sample_values", {})))
        preview = previews.get(f"artifact:{ident}", "")
        rows = csv.reader(io.StringIO(preview, newline=""),
                          delimiter="\t" if entry["name"].lower().endswith(".tsv") else ",")
        if next(rows, None) == header:
            for row in islice(rows, 96):
                for col, value in zip(header, row):
                    if not value or len(value) > 80 or not any(c.isalpha() for c in value):
                        continue
                    try:
                        float(value)
                    except ValueError:
                        values = samples.setdefault(col, [])
                        if value not in values and len(values) < 8:
                            values.append(value)
        catalog[f"T{i}"] = {"artifact_id": ident, "name": entry["name"], "stage": entry["stage"],
                             **entry["table"], "sample_values": samples}
        # Only the hash-verified output has the registered matrix orientation.
        # These directions are not a substitute for fetching the actual cells.
        if (entry["stage"] == "EXPERIMENTING" and entry.get("hash_verified") is True
                and isinstance(receipts, dict) and len(receipts) == 1 and receipts.get(ident)
                and receipts[ident] == entry.get("sha256") and entry["table"]["rows"] == 2
                and header == ["actual", "pred_1", "pred_2"]):
            catalog[f"T{i}"]["table_scope"] = (
                "测试集混淆矩阵。按实际类别分行，pred_1、pred_2 是预测类别的频数。"
                "须查两行的原始单元格，核对四格合计、对角线命中和按特征预测的准确率。"
                "训练集划分、方法定义、全局多数基线和字段完整性应由整稿审查对照"
                "实验脚本、实测指标和检验记录。不要用这张表判断这些事项。"
                "同句涉及矩阵数值时仍须查表，证据不足处如实标明。"
            )
    return catalog


def _cleaning_references(text: str, headings: dict[int, str]) -> set[str]:
    """Route a bare pointer only to the unique, adjacent cleaning table in this chapter."""
    numbers = Counter(re.findall(r"(?m)^表[ \t]*(\d+)[ \t]+", text))
    refs = set()
    for title in headings.values():
        number = re.search(r"\d+", title)
        if not number or numbers[number[0]] != 1:
            continue
        # The header parser already excludes code, samples and unrelated schemas.
        # Require a complete sentence without a count, trend or comparison.
        match = re.search(
            r"(?:^|[。！？])[ \t]*(清洗(?:前后|后|前)样本分布如表[ \t]*"
            + number[0] + r"[ \t]*所示。)[ \t]*\r?\n(?:[ \t]*\r?\n)?"
            + re.escape(title) + r"[ \t]*\r?$", text, re.M,
        )
        if match and text.count(match[1]) == 1:
            refs.add(match[1])
    return refs


class _UnreadRowError(ValueError):
    """An absolute row may be reachable via a verified continuation."""


_CLAIM_REFERENCE = r"(?:原句|原文|(?:该|本|这|上述|此)(?:一)?(?:句|断言|结论|说法|陈述))"
_DISPUTED_SUPPORT = re.compile(
    rf"(?:无法|不能|未能|不足以)(?:直接|完全|独立)?(?:核实|验证|证实|支持|确认){_CLAIM_REFERENCE}"
    rf"|(?:与|和){_CLAIM_REFERENCE}(?:中?的[0-9.%]+)?(?:不符|不一致|相矛盾|冲突)"
    rf"|{_CLAIM_REFERENCE}(?:的说法)?(?:与|和)(?:查到的|实际)?(?:记录|数据|表格|证据)"
    r"(?:不符|不一致|相矛盾|冲突)"
    r"|\b(?:the|this) (?:claim|statement|assertion) (?:cannot be (?:verified|confirmed)"
    r"|is (?:unverified|unsupported|contradicted))\b"
    r"|\b(?:the|this) (?:evidence|table|record) does not support (?:the|this) claim\b",
    re.I,
)


def _disputes_support(reason: str) -> bool:
    """Reject a self-contradictory approval, never infer a verdict from the prose."""
    # A citation or a limitation on a different conclusion is not a rejection
    # of this claim. Require an explicit reference to the claim being assessed.
    plain = re.sub(r'“[^“”]*”|「[^「」]*」|"[^"]*"', " ", reason)
    for clause in re.split(r"[。！？；;，,\n]", plain):
        if re.search(
            r"未发现|并无|并非|不存在|没有发现|假如|如果|若|是否|并不是|不能说|"
            r"\b(?:if|whether|no evidence that|not true that)\b", clause, re.I,
        ):
            continue
        if _DISPUTED_SUPPORT.search(clause):
            return True
    return False


_COLUMN_TOKEN = r"(?:\x60[A-Za-z][A-Za-z0-9_]{0,63}\x60|[A-Za-z][A-Za-z0-9_]{0,63})"
_ATTRIBUTED_COLUMNS = re.compile(
    r"(?<![A-Za-z0-9_])(?P<alias>T[1-9][0-9]{0,4})(?![A-Za-z0-9_])\s*"
    r"(?:表格?)?(?:中|里)?(?:实际|直接)?(?:列出|包含|提供|记录|给出|显示)?了?的?\s*"
    rf"(?P<names>{_COLUMN_TOKEN}(?:\s*[、和与及]\s*{_COLUMN_TOKEN}){{0,15}})"
    r"\s*(?:字段|列(?!表))"
)


def _missing_column(reason: str, catalog: Mapping[str, Mapping[str, Any]]) -> str:
    """Check explicit header attributions against the same table shown to the reviewer."""
    plain = re.sub(r'“[^“”]*”|「[^「」]*」|"[^"]*"', " ", reason)
    for clause in re.split(r"[。！？；;\n]", plain):
        if re.search(r"无|不|未|没|假如|如果|若|是否|假设|例如|可能|缺少|误称", clause):
            continue
        for match in _ATTRIBUTED_COLUMNS.finditer(clause):
            alias = match["alias"]
            columns = catalog.get(alias, {}).get("columns")
            if not isinstance(columns, list) or not columns:
                continue
            for token in re.split(r"[、和与及]", match["names"]):
                name = token.strip().strip("\x60")
                if name not in columns:
                    return (
                        f"理由称 {alias} 有 {name} 列，实际表头没有该列。"
                        "请区分已读列、据此计算的量和另行报告的指标。"
                        "仅在实际引用足以支持原句时才能判为 supported。"
                    )
    return ""


def _share_display_rows(
    window: dict[str, Any], repeated: dict[str, dict[str, Any]],
    row_sets: dict[str, list[dict[str, Any]]],
) -> None:
    """Share identical large selections before adding per-claim citation IDs."""
    identity = json.dumps(window, ensure_ascii=False, separators=(",", ":"))
    if len(identity) < 512:
        return
    first = repeated.setdefault(identity, window)
    if first is window:
        return
    if "rows" in first:
        ref = f"R{len(row_sets) + 1}"
        row_sets[ref] = first.pop("rows")
        first["rows_ref"] = ref
    del window["rows"]
    window["rows_ref"] = first["rows_ref"]


class ChapterTableReview(PaperTableReview):
    def __init__(
        self, evidence: Mapping[str, Any] | None, lookup: Callable[..., dict[str, Any]] | None,
        scope: Mapping[str, Any], catalog: Mapping[str, dict[str, Any]], *,
        group_quotes: Sequence[str] = (), check_totals: str | None = None,
        lookup_pages: Callable[..., list[dict[str, Any]]] | None = None,
        lookup_batch: Callable[..., Sequence[list[dict[str, Any]] | ValueError]] | None = None,
        descriptive: bool = False, cleaning_counts: tuple[int, int] | None = None,
        file_observations: Mapping[str, Any] | None = None,
        cleaning_groups: Mapping[str, tuple[int, int]] | None = None,
        calculation: Mapping[str, Any] | None = None, procedure: Mapping[str, Any] | None = None,
        verified_method: str | None = None, raw_ranges: Mapping[str, str] | None = None,
        aggregate_pair: re.Pattern[str] | None = None, manuscript_table: bool = False,
        raw_extrema: Mapping[str, Any] | None = None, daily_count: str = "",
        gaps: Mapping[str, AssumptionGap] | None = None,
    ) -> None:
        super().__init__(evidence, lookup, [scope], lookup_pages=lookup_pages, lookup_batch=lookup_batch,
                         query_prefix=scope["id"] + (".groups.Q" if group_quotes else ".Q"))
        self.scope = scope
        self.catalog = catalog
        # A second, group-specific pass gets the same navigation into the
        # original bytes, never an earlier verdict or a summary of the answer.
        self.calculation = calculation if not group_quotes else None
        self._page_artifact = (
            calculation.get("artifact_id") if calculation and verified_method else None
        )
        self._rank_cutoff = None
        # A QF address is local to one displayed, complete table and claim.
        # Its entries are the original Q numbers in absolute record order.
        self._table_views: dict[str, tuple[str, ...]] = {}
        self._series_table = bool(
            self._page_artifact and verified_method in ("fifo", "rolling", "majority", "pair_gain")
            and not group_quotes
        )
        self.procedure = procedure if calculation and not group_quotes else None
        self.verified_method = verified_method if calculation and not group_quotes else None
        self.verified_replay = (
            replay_statement(self.verified_method) if self.verified_method else ""
        )
        if calculation and verified_method == "weighted_ranks":
            self.bind_ranked_leader(calculation)
            self._rank_cutoff = calculation.get("rank_cutoff")
        self.raw_ranges = raw_ranges or {}
        self.raw_extrema = raw_extrema or {}
        self.daily_count = daily_count
        self.method_statements: dict[str, str] = {}
        self.aggregate_pair = aggregate_pair if self.verified_method else None
        self.manuscript_table = bool(manuscript_table and self.aggregate_pair)
        self.metric_statements: list[str] = []
        self.check_totals = check_totals if not any(
            row.get("stage") == "VALIDATING" for row in catalog.values()
        ) and not group_quotes else None
        self.group_quotes = {f"C{i}": quote for i, quote in enumerate(group_quotes, 1)}
        self.claims = {quote: ref for ref, quote in self.group_quotes.items()}
        self.verdicts: dict[str, dict[str, Any]] = {}
        self.decisions: list[dict[str, Any]] = []
        self.findings: list[dict[str, Any]] = []
        self.reason = ""
        self.pending_errors: dict[str, str] = {}
        self._omitted_windows: set[tuple[Any, ...]] = set()
        self._auto_pages: dict[str, int] = {}
        self._supported: dict[str, dict[str, Any]] = {}
        self.reused_claims = 0
        self.resumed_replies = 0
        # These are addresses into this chapter, not preselected claims. A
        # sentence must still be selected, queried and judged by the reviewer.
        self.sentences: dict[str, str] = {}
        self.descriptive = descriptive
        self.cleaning_counts = cleaning_counts
        self.file_observations = file_observations
        verified, _ = cleaning_sentences(scope["text"], cleaning_groups)
        self.measured_groups = {s for s, claim in verified.items() if s == claim}
        self.cleaning_statements: list[str] = []
        self.validation_statements: list[str] = []
        self.gaps = gaps if self.check_totals and gaps else {}
        self.gap_claims: dict[str, str] = {}
        self.scope_limits: list[str] = []
        self._row_anchors: dict[str, dict[str, str]] = {}
        self._addressed_rows: set[tuple[str, str]] = set()
        # Captions identify Markdown tables. Keep them in the chapter and in
        # the cross-reference audit, without treating the table number as data.
        self.captions = set(re.findall(
            r"(?m)^(表[ \t]*[0-9]{1,3}[ \t]+[\u4e00-\u9fff]{1,18}"
            r"(?:情况|统计表|分布表|率(?:统计|核算)结果))"
            r"[ \t]*\r?\n(?:[ \t]*\r?\n)?\|[^\n]+\|[ \t]*\r?\n\|[ :|-]+\|", scope["text"],
        ))
        if self.calculation:
            self.captions.update(re.findall(
                r"(?m)^(表[ \t]*[0-9]{1,3}[ \t]+计算结果)[ \t]*\r?\n"
                r"(?:[ \t]*\r?\n)?\|[^\n]+\|[ \t]*\r?\n\|[ :|-]+\|", scope["text"],
            ))
        self.table_references: set[str] = set()
        if "清洗前样本数" in scope["text"]:
            headings = cleaning_table_headers(scope["text"].splitlines())
            self.captions.update(headings.values())
            if descriptive and not group_quotes:
                self.table_references = _cleaning_references(scope["text"], headings)
        self._prompt_chapter = scope
        if not self.group_quotes and not self.procedure and len(scope["text"]) <= 6000:
            self._prompt_chapter = self._numbered_chapter(scope)

    def _cleaning_statement(self, sentence: str) -> bool:
        if sentence in self.measured_groups:
            return True
        if measured_row_statement(sentence, self.cleaning_counts):
            return True
        proof = (self.file_observations or {}).get("first_records")
        if not isinstance(proof, dict) or not self.cleaning_counts:
            return False
        before, after = self.cleaning_counts
        key = proof.get("key")
        if (not isinstance(key, str) or not key or before <= after
                or proof.get("raw_rows") != before or proof.get("retained") != after
                or proof.get("later_duplicates") != before - after):
            return False
        # A review-only draft may still use its original deduplication wording.
        # Only route it if the key, both counts and the stated rate reconcile.
        if "去重" in sentence and re.search(r"比例为\s*[0-9.]{1,14}[%％]?。\s*$", sentence):
            canonical = selection_statement(sentence, key, self.cleaning_counts)
            if canonical != sentence and measured_row_statement(canonical, self.cleaning_counts):
                return True
        if _first_record_summary(sentence, key, self.cleaning_counts):
            return True
        return bool(re.fullmatch(
            rf"(?:其中，)?{re.escape(key)}\s*存在\s*{before - after}\s*条重复记录，"
            r"后续记录已按题面要求忽略。?", sentence.strip(),
        ))

    def _rank_replay(self, sentence: str) -> bool:
        """Only route complete reports covered by this ranking's current checks."""
        if (self.verified_method != "weighted_ranks" or not self._ranked_leader
                or not self.check_totals or not self.calculation or not self.reusable_sources
                or len(sentence) > 160):
            return False
        checks = self.calculation.get("independent_checks")
        if not isinstance(checks, list):
            return False
        passed = {c["id"] for c in checks if isinstance(c, Mapping)
                  and isinstance(c.get("id"), str) and c.get("passed") is True}
        compact = "".join(sentence.split())
        if _RANK_REPLAY_FIELDS.fullmatch(compact):
            return {
                "recalc_rows", "recalc_keys", "recalc_column_rank_main",
                "recalc_column_score_main", "recalc_column_rank_sensitivity",
                "recalc_column_score_sensitivity",
            } <= passed
        metric = _RANK_REPLAY_METRICS.fullmatch(compact)
        if (not metric or type(self._rank_cutoff) is not int
                or not {"recalc_metric_top_score", "recalc_metric_overlap"} <= passed):
            return False
        top = metric["top"].replace("两", "二")
        cutoff = int(top) if top.isdecimal() else "一二三四五六七八九十".index(top) + 1
        return cutoff == self._rank_cutoff

    def _method_source(self, sentence: str) -> str:
        """Route only complete non-result statements with an actual full-text source."""
        if not self.verified_method or len(sentence) > 512:
            return ""
        if self.verified_method == "fifo":
            text = "".join(sentence.split())
            if _QUEUE_METHOD.fullmatch(text) or _QUEUE_MEAN.fullmatch(text):
                return "EXPERIMENTING.calculation_rule"
        if (self.verified_method == "pair_gain" and self.calculation
                and not re.search(r"[\d.]\s+[\d.]", sentence)):
            compact = "".join(sentence.split())
            # A display can span three lines. Its inner line contains the
            # two '+1' terms, but neither is a measured cell or an ID.
            if self.calculation.get("pair_budget") and compact in (
                _PAIR_OBJECTIVE, "$$" + _PAIR_OBJECTIVE + "$$", "$" + _PAIR_OBJECTIVE + "$",
            ):
                return "EXPERIMENTING.calculation_rule"
            pair = _PAIR_METHOD.fullmatch(compact)
            if pair and pair["budget"] == self.calculation.get("pair_budget"):
                return "EXPERIMENTING.calculation_rule"
            budget = self.calculation.get("pair_budget")
            if budget and _PAIR_PRIORITY.fullmatch(compact):
                return "EXPERIMENTING.calculation_rule"
            rule = _PAIR_ENUMERATION.fullmatch(compact)
            if rule and (rule["limit"] or rule["budget"]) == budget:
                return "EXPERIMENTING.calculation_rule"
        if self.verified_method == "rolling":
            definition = _MAE_DEFINITION.fullmatch("".join(sentence.split()))
            if definition and (not definition["unit"] or definition["unit"] == self.daily_count):
                return "EXPERIMENTING.calculation_rule"
            # The symbols are defined by the calculation chapter. A daily
            # output row need not (and generally cannot) contain both MAEs.
            window = (self.calculation or {}).get("forecast_window")
            split = (self.calculation or {}).get("forecast_split")
            if (isinstance(split, list) and len(split) == 2
                    and all(type(n) is int and n > 0 for n in split)
                    and split[0] > split[1] and re.fullmatch(
                        rf"在包含\s*{split[0]}\s*条记录的原始数据中[，,]选取最后\s*{split[1]}\s*天作为测试集"
                        r"[，,]其余数据用于训练[，,]确保预测过程中不使用未来信息。?", sentence,
                    )):
                return "DATA_PREPARATION.calculation_input"
            days = (self.calculation or {}).get("checked_history_days")
            if (self.check_totals and type(days) is int and days > 0
                    and type(window) is int and window > 0 and re.fullmatch(
                        rf"测试期前\s*{window}\s*天的历史记录完整[，,]未发现日期间隔异常或缺失数据"
                        rf"[，,]确保了\s*{window}\s*日均值计算的有效性。?", sentence,
                    )):
                return "VALIDATING.robustness.checks"
            if type(window) is int and window > 0 and re.fullmatch(
                rf"(?:本|该)模型基于固定窗口滑动预测，仅适用于测试期前\s*{window}\s*天内无缺失数据的场景。",
                sentence,
            ):
                return "EXPERIMENTING.calculation_rule"
            if type(window) is int and window > 0 and re.fullmatch(
                r"(?:其中\s*)?\$E\(b\)\$\s*表示以昨日实测值为预测的平均绝对误差[，,]\s*"
                rf"\$E\(m\)\$\s*表示以过去\s*{window}\s*[日天]算术平均值为预测的平均绝对误差。?",
                sentence,
            ):
                return "EXPERIMENTING.calculation_rule"
        if self.verified_method == "weighted_ranks":
            if measured_input_extrema(sentence, self.raw_extrema, self.raw_ranges):
                return "DATA_PREPARATION.calculation_input"
            if measured_raw_ranges(sentence, self.raw_ranges):
                return "VALIDATING.robustness.checks"
            if _NORMALIZATION_METHOD.fullmatch(sentence):
                return "EXPERIMENTING.calculation_rule"
            # Combined scores in [0, 1] cannot attest to the transformation
            # of either individual input. Check the exact pair against code.
            named = _NAMED_NORMALIZATION.fullmatch(sentence)
            if named:
                fields = (self.calculation or {}).get("rank_inputs") or ()
                if (isinstance(fields, (list, tuple)) and len(fields) == 2
                        and named["x"] != named["y"]
                        and named["x"] in fields and named["y"] in fields):
                    return "EXPERIMENTING.calculation_rule"
            weights = (self.calculation or {}).get("rank_weights") or ()
            if (isinstance(weights, (list, tuple)) and len(weights) == 2
                    and not re.search(r"[\d.]\s+[\d.]", sentence)):
                a, b = weights
                if "".join(sentence.split()) == (
                    f"主方案权重为$a={a}$、$b={b}$，敏感性分析则交换为$a={b}$、$b={a}$。"
                ):
                    return "EXPERIMENTING.calculation_rule"
            scope = _SCORE_SCOPE.fullmatch(sentence) or _SCORE_SCOPE_REVERSED.fullmatch(sentence)
            if scope:
                features = scope["inputs"] + scope["omitted"]
                if not (
                    _UNIVERSAL.search(features) or _MEASURE.search(features)
                    or _COMPARISON.search(sentence)
                    or re.search(r"结果|实测|达到|低于|高于|排名|增加|下降|重合|翻倍", sentence)
                ):
                    return "EXPERIMENTING.calculation_rule"
            # Coefficients describe a procedure. A player's score cannot
            # confirm or refute the weights; the actual script must do that.
            if (_WEIGHT_CALCULATION.fullmatch("".join(sentence.split())) and not re.search(
                r"[\d.]\s+[\d.]|实测|达到|高于|低于|等于|超过|排名|第[一二三]", sentence,
            )):
                return "EXPERIMENTING.calculation_rule"
        limitation = REPLAY_LIMITATION.fullmatch(sentence) if self.check_totals else None
        if limitation or _FUTURE_PROPOSAL.fullmatch(sentence):
            # A limitation can contain a measured comparison. The agreement
            # prefix is already bound, only the rest is a method statement.
            text = limitation["subject"] if limitation else sentence
            if (_COMPARISON.search(text) or _UNIVERSAL.search(text)
                    or re.search("实测|结果|证实|超过|达到|翻倍", text)):
                return ""
            return "EXPERIMENTING.calculation_rule"
        return ""

    def _numbered_chapter(self, scope: Mapping[str, Any]) -> Mapping[str, Any]:
        """Address sentences in place. Keep even unnumbered Markdown and whitespace verbatim."""
        text = scope["text"]
        self.gap_claims = _gap_claims(text, self.gaps)
        self.validation_statements.extend(self.gap_claims)
        gap_sentences = {
            sentence.strip() for line in self.gap_claims
            for sentence in re.split(r"(?<=[。！？])", line)
            if sentence.strip() and text.count(sentence.strip()) == 1
        }
        parts = []
        end = 0
        for _, offset, line in _chapter_prose(text):
            position = 0
            for sentence in re.split(r"(?<=[。！？])|(?<=\.)\s+(?=[A-Z])", line.strip()):
                sentence = sentence.strip()
                if not sentence:
                    continue
                index = line.index(sentence, position)
                position = index + len(sentence)
                if len("".join(sentence.split())) < 4 or sentence.startswith(("#", "|", "```")):
                    continue
                if self.check_totals and (
                    _validation_statement(sentence)
                    or sentence in gap_sentences
                    or sentence == self.verified_replay
                    or _replay_qualification(self, sentence)
                    or self._rank_replay(sentence)
                    or _replay_with_cleaning(sentence, self.cleaning_counts)
                ):
                    # The experiment table cannot answer how many checks ran.
                    # Keep the text in place and require a full-text verdict.
                    self.validation_statements.append(sentence)
                    continue
                if method_source := self._method_source(sentence):
                    self.method_statements[sentence] = method_source
                    continue
                if (self.aggregate_pair and len(sentence) <= 256
                        and (self.manuscript_table or not re.search(r"表\s*1(?!\d)", sentence))
                        and not re.search(r"[\d.]\s+[\d.]", sentence)
                        and self.aggregate_pair.fullmatch("".join(sentence.split()))):
                    self.metric_statements.append(sentence)
                    continue
                if sentence in self.captions or sentence in self.table_references:
                    continue
                if self.descriptive and _SCOPE_LIMIT.fullmatch("".join(sentence.split())):
                    self.scope_limits.append(sentence)
                    continue
                if self._cleaning_statement(sentence):
                    self.cleaning_statements.append(sentence)
                    continue
                # The complete text remains visible and directly quotable. In
                # descriptive reports, numbering every procedural sentence
                # invites a table query for each script, rule and definition.
                if (self.descriptive or self.verified_method) and not (
                    re.search(r"\d|[共有计为达获][一二三四五六七八九十百千万]+"
                              r"(?:场|行|条|例|人|次|个|组)", sentence)
                    or _COMPARISON.search(sentence)
                    or (self.verified_method and _MEASURE.search(sentence))
                    or re.search(r"最[多少高低]|相同|持平|更[高低]|[多少]于|差异|过半", sentence)
                ):
                    continue
                ref = f"S{len(self.sentences) + 1}"
                self.sentences[ref] = sentence
                if end < offset + index:
                    parts.append(text[end:offset + index])
                parts.append([ref, sentence])
                end = offset + position
        if not self.sentences or (
            not self.descriptive and sum(map(len, self.sentences.values())) < 256
        ):
            return scope
        if end < len(text):
            parts.append(text[end:])
        chapter = dict(scope)
        del chapter["text"]
        chapter["numbered_text"] = parts
        return chapter

    def _claim_windows(self) -> Iterator[tuple[str, str, str]]:
        """Bind a unique quotation to its paragraph, context and one complete fresh read."""
        if (not self.reusable_sources or self._read_problems or self.group_quotes
                or self.scope["id"] == "abstract"):
            return
        text = self.scope["text"]
        paragraphs = re.split(r"(\r?\n(?:[ \t]*\r?\n)+)", text)
        # Hash the prefix incrementally instead of serializing the entire
        # preceding chapter for every sentence in a long results section.
        prefix = hashlib.sha256()
        contexts = {}
        for i, paragraph in enumerate(paragraphs):
            prefix.update(paragraph.encode("utf-8"))
            if i >= 3 and i % 2:
                contexts[i - 3] = prefix.hexdigest()
        counts = Counter(r["claim_quote"] for r in self.receipts)
        for index, row in enumerate(self.receipts, 1):
            quote = row["claim_quote"]
            if (counts[quote] != 1 or row.get("error") or row.get("next_row") is not None
                    or row.get("start_row", 1) != 1 or not row["source_ids"]
                    or row["matched"] != len(row["source_ids"])
                    or text.find(quote) != text.rfind(quote)):
                continue
            # Keep the entire preceding argument and the following paragraph.
            # An edit to a definition, a unit or an adjacent qualifier invalidates the hit.
            position = next((i for i in contexts if quote in paragraphs[i]), None)
            if position is None:
                continue
            window = {k: v for k, v in row.items() if k != "query_id"}
            cells = [self.sources[ident]["text"] for ident in row["source_ids"]]
            payload = [contexts[position], window, cells]
            key = hashlib.sha256(json.dumps(
                payload, ensure_ascii=False, sort_keys=True, allow_nan=False
            ).encode("utf-8")).hexdigest()
            yield key, self.claims[quote], f"Q{index}"

    def remember_supported(self, cache: dict[str, dict[str, Any]]) -> None:
        if not self._supported:
            return
        for key, claim, _ in self._claim_windows():
            verdict = self._supported.get(claim)
            # Free-text references to local numbering cannot be safely rebound.
            if verdict and not re.search(r"(?<![a-zA-Z0-9])[CSQ]\d+", verdict["reason"]):
                cache[key] = verdict

    def reuse_supported(self, cache: dict[str, dict[str, Any]]) -> bool:
        """The fresh blind scan still selects claims and reads the actual records."""
        batch = []
        for key, claim, query in self._claim_windows():
            previous = cache.get(key)
            if not previous or claim in self.verdicts:
                continue
            batch.append({**previous, "claim": claim, "evidence": [
                {**cell, "query": query} for cell in previous["evidence"]
            ]})
        if batch:
            # Rebind chapter-local C/Q numbers, then validate every cited cell again.
            answer = {"verdicts": batch}
            if not self.validate(answer):
                before = len(self.verdicts)
                self.accept(answer)
                self.reused_claims += len(self.verdicts) - before
        return bool(self.claims) and len(self.verdicts) == len(self.claims)

    def _next_page(self, quote: str) -> dict[str, Any] | None:
        fields = ("artifact_id", "scope_id", "claim_quote", "filters", "columns", "quote", "record")
        for receipt in reversed(self.receipts):
            cursor = receipt.get("next_row")
            if (receipt["claim_quote"] != quote or not receipt.get("source_ids")
                    or type(cursor) is not int or cursor <= receipt.get("start_row", 1)
                    or cursor > self.tables[receipt["artifact_id"]]["table"]["rows"]
                    or receipt.get("record") is not None):
                continue
            query = {key: receipt[key] for key in fields if key in receipt}
            query.update(start_row=cursor, limit=16)
            if self._key(query) not in self._windows:
                return query
        return None

    def _continue_claims(self, claims: Mapping[str, str]) -> set[str]:
        """Read available continuations before treating a preview limit as missing evidence.

        Never adjudicate a claim here. The reviewer sees the new rows and must
        decide again. Bound automatic work per claim and do not retry bad cursors.
        """
        deferred = set()
        batch: ReadBatch = {}
        for claim, quote in claims.items():
            for remaining in range(16 - self._auto_pages.get(claim, 0), 0, -1):
                continuation = self._next_page(quote)
                if continuation is None:
                    break
                # Consume only the next eligible window, even on a multi-page read.
                self.fetch([continuation], batch=batch, page_count=remaining)
                self._auto_pages[claim] = self._auto_pages.get(claim, 0) + 1
                deferred.add(claim)
        return deferred

    def _rank_index(
        self, windows: Sequence[dict[str, Any]], row_sets: Mapping[str, list[dict[str, Any]]],
    ) -> list[dict[str, Any]]:
        """Give exact cell addresses for the union of two top-k sets.

        The two rankings are columns, never pages. Index only complete,
        visible, unfiltered reads of the bound result. A shared display
        cannot transfer a query ID from one claim to another.
        """
        if not self._ranked_leader or not self.reusable_sources:
            return []
        artifact, key, leader = self._ranked_leader
        top = self._rank_cutoff
        table = self.tables[artifact]["table"]
        size = table.get("rows")
        if (type(size) is not int or not 1 <= size <= 64
                or type(top) is not int or not 1 <= top <= min(size, 10)):
            return []
        by_claim: dict[str, list[tuple[str, dict[str, Any]]]] = {}
        for page in windows:
            if (page["artifact_id"] != artifact or page.get("error") or page.get("matched") != size
                    or any(page.get(k) for k in ("filters", "columns", "record", "quote"))):
                continue
            rows = page.get("rows", row_sets.get(page.get("rows_ref", ""), []))
            by_claim.setdefault(page["claim"], []).extend((page["query"], r) for r in rows)
        index: dict[int, dict[str, Any]] = {}
        ranks = {str(i) for i in range(1, size + 1)}
        for claim, records in by_claim.items():
            if (len(records) != size
                    or sorted(r["row"] for _, r in records) != list(range(1, size + 1))):
                continue
            data = [r["cells"] for _, r in records]
            if (not all(isinstance(c, dict) and set(c) == set(table["columns"])
                        and all(isinstance(v, str) and 0 < len(v) <= 80 for v in c.values())
                        for c in data)
                    or len({c[key] for c in data}) != size
                    or any({c[col] for c in data} != ranks
                           for col in ("rank_main", "rank_sensitivity"))
                    or any(c["rank_main"] == "1" and c[key] != leader for c in data)):
                continue
            for query, row in records:
                cells = row["cells"]
                if min(int(cells["rank_main"]), int(cells["rank_sensitivity"])) <= top:
                    entry = index.setdefault(row["row"], {**row, "queries": {}})
                    if entry["cells"] != cells:
                        return []
                    entry["queries"][claim] = query
        return [index[i] for i in sorted(index)]

    def _fold_table_pages(
        self, windows: list[dict[str, Any]], row_sets: dict[str, list[dict[str, Any]]],
        index: list[dict[str, Any]],
    ) -> None:
        """Present complete prefetched slices once, keeping every original receipt.

        Only fold identical complete reads. An explicit filter, a missing
        row, or a different source keeps the original per-page addresses.
        """
        self._table_views.clear()
        if (not self._page_artifact or not self.reusable_sources or self._read_problems
                or self._omitted_windows or not self.prefetched_windows
                or not (self._series_table or (index and self._ranked_leader))):
            return
        artifact = self._page_artifact
        table = self.tables[artifact]["table"]
        size = table["rows"]
        if type(size) is not int or not 16 < size <= (64 if self._series_table else 32):
            return
        count = (size + 15) // 16
        columns = set(table.get("columns") or ())
        if not columns or len(columns) != len(table["columns"]):
            return
        claims = {w["claim"] for w in windows}
        if (not claims or len(windows) != count * len(claims) or len(windows) > 32
                or self.prefetched_windows < (count - 1) * len(claims)
                or any(w["artifact_id"] != artifact or w.get("error") or w.get("matched") != size
                       or w.get("filters") or w.get("columns") or "record" in w or "quote" in w
                       or "selector_hints" in w for w in windows)
                or any(r["queries"].keys() != claims for r in index)):
            return
        views: dict[str, tuple[str, ...]] = {}
        aliases: dict[str, str] = {}
        combined: list[dict[str, Any]] = []
        records: list[dict[str, Any]] = []
        for first in reversed(windows):
            if first.get("start_row", 1) != 1:
                continue
            claim = first["claim"]
            pages = [w for w in reversed(windows) if w["claim"] == claim]
            if len(pages) != count or claim in aliases:
                return
            rows: list[dict[str, Any]] = []
            addresses: list[str] = []
            for i, page in enumerate(pages):
                start, end = i * 16 + 1, min(size, (i + 1) * 16)
                part = page.get("rows", row_sets.get(page.get("rows_ref", ""), []))
                if (page.get("start_row", 1) != start
                        or page.get("next_row") != (end + 1 if end < size else None)
                        or [r["row"] for r in part] != list(range(start, end + 1))
                        or any(
                            not isinstance(r["cells"], dict) or set(r["cells"]) != columns
                            or not all(isinstance(v, str) for v in r["cells"].values())
                            for r in part
                        )):
                    return
                rows.extend(part)
                addresses.extend([page["query"]] * len(part))
            if records and records != rows:
                return
            records = rows
            alias = "QF" + first["query"][1:]
            views[alias] = tuple(addresses)
            aliases[claim] = alias
            combined.append(dict(query=alias, claim=claim, artifact_id=artifact, matched=size,
                                 next_row=None, rows_ref="R1"))
        if aliases.keys() != claims:
            return
        self._table_views = views
        for row in index:
            row["queries"] = aliases.copy()
        windows[:] = reversed(combined)
        row_sets.clear()
        row_sets["R1"] = records

    def variables(self) -> dict[str, str]:
        visible = {s["id"] for s in self.visible_sources()}
        windows: list[dict[str, Any]] = []
        older: dict[str, dict[str, Any]] = {}
        # Share only the display of an identical selection. Receipts, queries
        # and the citation checks below remain specific to each claim.
        row_sets: dict[str, list[dict[str, Any]]] = {}
        repeated: dict[str, dict[str, Any]] = {}
        pages: dict[str, dict[str, list[int]]] = {}
        self._omitted_windows.clear()
        shown = set()
        size = 0
        for i in range(len(self.receipts), 0, -1):
            receipt = self.receipts[i - 1]
            claim = self.claims[receipt["claim_quote"]]
            if claim in self.verdicts:
                continue
            key = self._key(receipt)
            if size >= 64_000:
                if key not in shown:
                    self._omitted_windows.add(key)
                anchor = older.setdefault(claim, {"windows": 0, "latest_query": f"Q{i}",
                                                 "artifact_id": receipt["artifact_id"],
                                                 **{k: receipt[k] for k in ("filters", "columns", "start_row", "record",
                                                                            "quote", "next_row") if k in receipt}})
                anchor["windows"] += 1
                continue
            # Chapter citations use Q numbers. Keep encoded count/sum references
            # in the receipt, and show the actual selection to the reviewer.
            window: dict[str, Any] = {k: receipt[k] for k in (
                "matched", "integer_sum", "decimal_sum", "next_row", "error", "filters", "columns",
                "selector_hints", "start_row", "record", "quote",
            ) if k in receipt}
            window.update(artifact_id=receipt["artifact_id"], rows=[
                {"row": int(source.split("#row=")[1].split("&")[0]), "cells": json.loads(self.sources[source]["text"])}
                for source in receipt["source_ids"] if source in visible
            ])
            if (window["rows"] and not window.get("error")
                    and len(window["rows"]) == len(receipt["source_ids"])):
                # Continuations of a claim each have their own Q number.
                # Only index fully visible pages with contiguous record IDs.
                rows = window["rows"]
                start = rows[0]["row"]
                if not window.get("filters") and all(
                    row["row"] == start + offset for offset, row in enumerate(rows)
                ):
                    pages.setdefault(claim, {})[f"Q{i}"] = [start, rows[-1]["row"]]
                _share_display_rows(window, repeated, row_sets)
            window.update(query=f"Q{i}", query_id=receipt["query_id"], claim=claim)
            windows.append(window)
            shown.add(key)
            size += len(json.dumps(window, ensure_ascii=False, separators=(",", ":")))
        rank_index = self._rank_index(windows, row_sets)
        self._fold_table_pages(windows, row_sets, rank_index)
        if self._table_views:
            pages.clear()
        claims = {ref: quote for quote, ref in self.claims.items() if ref not in self.verdicts}
        observations: dict[str, Any] = {"claims": claims, "windows": list(reversed(windows))}
        if index := {c: dict(reversed(ranges.items())) for c, ranges in pages.items()
                     if 1 < len(ranges) <= 32}:
            observations["page_index"] = index
        chapter = self._prompt_chapter
        if self.sentences and not self.receipts and "numbered_text" not in chapter:
            observations["sentences"] = self.sentences
        if older:
            observations["earlier_windows"] = older
        if self.group_quotes:
            observations["review_task"] = ("请按 claims 中每一处原句核查各组的实测范围和统计口径。"
                                           "条件、方法或组别并列时分别核对组合的实际覆盖范围。")
        if self.pending_errors:
            observations["corrections_needed"] = self.pending_errors
        # Keep the active reply shape next to the evidence. A competing example
        # for the other phase led small models to reissue an entire read batch.
        queried = {receipt["claim_quote"] for receipt in self.receipts}
        unread = [ref for ref, quote in claims.items() if quote not in queried]
        deciding = bool(self.receipts) and not (self.group_quotes and unread)
        observations["reading_rules"] = _reading_rules(
            self.catalog, windows, deciding=deciding, procedure=bool(self.procedure),
        )
        if self.group_quotes and unread:
            # A first successful read covers only its own claim. Keep the
            # remaining claims in query mode, even when the artifact is shared.
            observations["unread_claims"] = unread
            observations["next_action"] = (
                "先为 unread_claims 的每个编号分别提交 table_queries。"
                "即使同一张表也要逐句查询，不能沿用其他编号的 Q 回执。"
                "从 catalog 选择实际表号，勿预填 query。若内容没有可查表的数据须如实说明。"
            )
            observations["response_format"] = {"table_queries": [
                {"claim_quote": ref, "artifact_id": "T编号"} for ref in unread[:8]
            ]}
        elif not self.receipts:
            observations["next_action"] = (
                "尚无查表回执。只选实验或检验表能核对的实测断言，跳过题面规则、假设、定义与操作步骤。"
                "确无此类断言只返回含具体理由的 no_table_claims。否则按下列格式查询，"
                "claim_quote 填本章实际编号或连续原文。此轮不能提交 verdicts，也不要预填 query。"
                "核对整表时省略 filters。多组筛选按组分别查询，每列只传一个字符串。"
            )
            if self.descriptive and not self.group_quotes:
                observations["next_action"] += (
                    "通读所有段落，编号仅方便定位。按结果表实际字段选择数值和分组比较，"
                    "未编号的结果可直接摘录。不要逐个照抄编号。"
                    "仅凭分组汇总不能证实去重、脚本执行、复算来源或输入完整性。"
                )
            if self.check_totals:
                observations["full_text_review_only"] = {
                    "source": "VALIDATING.robustness.current_totals", "text": self.check_totals,
                    "claims": validation_only_claims(self),
                }
                observations["next_action"] += (
                    "本目录只有实验表。检验是否通过、通过项数和可靠性由整稿审稿对照本轮检验明细核验。"
                    "不要为这些断言查询实验表，也不能引用上述提示当作表格单元。"
                    "若同一句有实验数值，仍须截取连续的数值断言逐项查表。"
                )
                if self.gap_claims:
                    observations["next_action"] += (
                        "未检验的假设及缺证原因交整稿对照 model_assumptions 和 validation_summary。"
                        "缺证说明不表示假设成立，不要用结果行证明假设。"
                    )
            observations["response_format"] = {"table_queries": [
                {"claim_quote": "C1" if self.group_quotes else "S1" if self.sentences else "连续原文",
                 "artifact_id": "T1"}
            ]}
        else:
            observations["next_action"] = (
                "已查表。现在返回 verdicts。逐项填写 claim、status、reason 和 evidence，reason 必填，"
                "写明原句与哪些记录相符、矛盾或缺证。每项只引用 claim 相同的 Q 编号，"
                "row 和 column 取该窗口的行号和列名，value 逐字复制字符串。conflict 还须写 suggestion。"
                "只有原文与所引证据存在具体矛盾才判 conflict。数值和组别均一致时，摘要未重述计算公式本身不构成矛盾。"
                "统计口径确实无法核实则判 unresolved 并指出缺少什么。"
                "禁止重复查询已展示的窗口。仅当需要新表、新范围或下一页时才补查。"
                "重复查询会合并，引用返回的编号，不按请求顺序推算。"
            )
            observations["response_format"] = {"verdicts": [
                {"claim": "C编号", "status": "supported|conflict|unresolved", "reason": "具体核对依据",
                 "suggestion": "仅在 conflict 时填写对原句的具体修改建议",
                 "evidence": [{"query": "Q编号", "row": "实际行号", "column": "列名", "value": "原值"}]}
            ]}
        if row_sets:
            observations["row_sets"] = row_sets
            observations["next_action"] += (
                "若窗口有 rows_ref，在 row_sets 中按对应 R 编号读取全部行。"
                "相同行只展示一次。每句证据的 query 仍须填写该句自己的 Q 编号，"
                "不能填写 R 或其他句的 Q。"
            )
        if "page_index" in observations:
            observations["next_action"] += (
                "page_index 按句列出部分连续窗口的 [首行,末行]。"
                "引用续页记录时，query 要选包含该行的那一页。同一行的多列可共用一个 Q，"
                "读完后按证据需要引用，无须从每页各选一行。"
            )
        if self.table_references:
            observations["internal_table_references"] = sorted(self.table_references)
            observations["next_action"] += (
                "internal_table_references 仅指向本章清洗表，表号由整稿核对。"
                "结果文件的表头可以不同，表内数值仍须按相应来源逐项核对。"
            )
        if self.scope_limits:
            observations["scope_limits"] = self.scope_limits
            observations["next_action"] += (
                "scope_limits 说明尚未评估的影响或未执行的检验，由整稿核对研究范围。"
                "仅对实测结果查表，若另有数值、方向或组间比较仍须核对。"
            )
        if self._addressed_rows:
            observations["next_action"] += (
                "表格单元定位已合并为正文整行，请逐列核对并引用同组原始记录。"
                "若仅部分数值相符，不能判定整行成立。"
            )
        if self.cleaning_counts and (self.cleaning_statements or re.search(
            r"清洗前|清洗后|去重|删行|删减|删除了", self.scope["text"]
        )):
            observations["cleaning_review"] = {
                "source": "DATA_PREPARATION.cleaning.row_counts",
                **cleaning_row_facts(self.cleaning_counts), "claims": self.cleaning_statements,
            }
            observations["next_action"] += (
                "清洗行数和净删行比例由整稿对照 cleaning_review 核实，不能由结果表推断。"
                "同句的分组数值仍须查表。清洗回执不能证明字段完整或实验结论正确。"
            )
            if self.file_observations:
                observations["file_observations"] = self.file_observations
                observations["next_action"] += (
                    "file_observations 中 first_records 来自原表与已采用清洗表逐键逐列核对，"
                    "field_counts 的 raw 和 first 分别是原表和保留首条后的频数。"
                    "清洗前的记录不在 results.csv 内，请交整稿查清洗证据，"
                    "不要以结果表缺少原始行数为由判定缺证。"
                )
        if self._table_views and "verdicts" in observations["response_format"]:
            observations["full_table_queries"] = {
                w["claim"]: w["query"] for w in observations["windows"]
            }
            observations["next_action"] += (
                "full_table_queries 列出每句对应的完整表编号。query 照抄本句含 F 的编号，"
                "row 是原表行号。同一行的不同列须分别核对。无需为各页分别举例。"
            )
            observations["response_format"]["verdicts"][0]["evidence"][0]["query"] = "QF编号"
        if rank_index:
            observations["rank_index"] = rank_index
            observations["rank_cutoff"] = self._rank_cutoff
            observations["next_action"] += (
                "rank_index 仅索引两套排名任一入围的原表行。两套名次在同一行的"
                " rank_main 和 rank_sensitivity 列。续页是其他对象，不代表第二套排名。"
                "核对前列交集须按 rank_cutoff 分别判断两列。引用时逐行选 queries 中"
                "本句的 Q 和该行 row，照录 cells。已读全表无需重复筛选或逐页举例。"
            )
        if self.calculation and (not self.procedure or self.receipts):
            observations["calculation"] = self.calculation
            if self.verified_method == "weighted_ranks":
                observations["next_action"] += (
                    "核实某一对象的得分时用标识列精确筛选，引用同一行中的标识和得分。"
                    "名次不是查询返回的行号。"
                )
            observations["next_action"] += (
                "calculation 给出原表独立复算范围、与交付表配套的实测指标及检验明细。"
                "实测汇总见 EXPERIMENTING.metrics，验证与假设核对见 independent_checks。"
                "两类来源由整稿复核，不要把它们编成查询单元格，也不能因为汇总值未逐字列在"
                "明细表中而断言矛盾。对同句涉及的表格数据，仍须实际查表并逐项核对。"
                "从频数、预测明细计算的量须核对单位、方向、分母及聚合规则。"
                "疑点未解决时说明具体缺口。"
                "不要在回复中复写 calculation、independent_checks 或 validation_summary。"
            )
            if self.method_statements:
                observations["full_text_methods"] = self.method_statements
                observations["next_action"] += (
                    "full_text_methods 中的完整原句由整稿对照实际脚本和原表扫描记录检查。"
                    "不要用结果表证明计算规则、原表范围或未来研究方案。"
                )
            if self.metric_statements:
                observations["full_text_metrics"] = self.metric_statements
                observations["next_action"] += (
                    "full_text_metrics 由整稿对照 EXPERIMENTING.metrics 和实测复算记录核实。"
                    "不要为这些整句查询明细行。其他数值、分组与比较仍须按原句核对。"
                )
                if not self.receipts:
                    # Keep both choices visible. Showing only the query schema
                    # for text with a separate source invited empty lookups.
                    observations["response_format"] = [
                        {"no_table_claims": "本章内容和无需查表的具体理由"},
                        observations["response_format"],
                    ]
                    observations["next_action"] += (
                        "通读全文后只选一种格式。若除上述汇总外再无可查表的结论，"
                        "用 no_table_claims 说明具体内容与原因。不能返回空数组。"
                    )
            if self.manuscript_table:
                observations["manuscript_table"] = {
                    "caption": "表 1 计算结果", "source": "EXPERIMENTING.metrics",
                    "fields": list(self.calculation["EXPERIMENTING.metrics"]),
                }
                observations["next_action"] += (
                    "本章的“表 1”是正文汇总表，字段与数值来自 calculation 中的"
                    " EXPERIMENTING.metrics。"
                    "目录中的 T 编号指向单独的交付文件，列名见目录。请勿把表 1 当成 T1，"
                    "也不要到明细列中查找汇总字段。仅涉及这份汇总的原句交给整稿核实。"
                    "具体行、矩阵频数、分组及推导仍要查原表。保留与来源不符或无法核实的疑点。"
                )
        if self.procedure and not self.receipts:
            # Keep the complete chapter and both choices. No verdict is
            # supplied by the harness. Any requested table reads still run.
            observations["full_text_source"] = self.procedure
            observations["next_action"] = (
                "请独立判断本章有无可用结果表实测值核对的结论。"
                "整稿核对会对照 full_text_source 指向的原始材料核实输入和算法。"
                "不要用输出行推断输入总量、字段定义、计算步骤或并列时的处理规则。"
                "若只有定义、输入范围或方法，请用 no_table_claims 说明本章具体内容与理由。"
                "如有结果断言，仍须逐字摘录原文并用 table_queries 查询。"
            )
            observations["response_format"] = [
                {"no_table_claims": "本章内容和无需查表的具体理由"},
                {"table_queries": [{"claim_quote": "连续原文", "artifact_id": "T编号"}]},
            ]
        return {key: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
                for key, value in (("chapter", chapter), ("catalog", self.catalog),
                                   ("observations", observations))}

    def _window_visible(self, key: tuple[Any, ...], visible_ids: set[str]) -> bool:
        return key not in self._omitted_windows and super()._window_visible(key, visible_ids)

    def _premise(self, quote: str) -> bool:
        return bool("假设" in self.scope.get("scope", "") and _PREMISE.match(quote.strip())
                and re.search(r"假设|设定|规则|标准|定义|标识|剔除|确保|需按|可基于|应当|需满足", quote)
                and not _OBSERVATION.search(quote) and not _COMPARISON.search(quote))

    def _queries(self, queries: list[dict[str, Any]]) -> list[str]:
        if not queries:
            if self.receipts:
                return ["空查询不能完成复核。请按实际窗口提交非空 verdicts，"
                        "尚缺证据时具体说明 unresolved 的原因或继续查询。"]
            return ["请提交非空的 table_queries。按实际原句和字段查表。仅当本章确实没有"
                    "结果表可核实的断言时，改用 no_table_claims 并具体解释本章内容与原因。"]
        registered = {ref: text for text, ref in self.claims.items()}
        # Only whole sentences assigned to another review may leave a mixed
        # batch. A partial quotation can still contain a result that needs a read.
        routed = set() if self.group_quotes else {
            *self.captions, *self.table_references, *self.scope_limits, *self.cleaning_statements,
            *self.validation_statements, *self.method_statements, *self.metric_statements,
        }
        read = []
        addressed = set()
        for q in queries:
            if "query" in q or any(
                isinstance(value, list) for value in (q.get("filters") or {}).values()
            ):
                return [
                    "查表请求只需 claim_quote 和 artifact_id，勿预填 query。"
                    "Q 编号由系统查表后分配。filters 每列只接受一个原表字符串。"
                    "如需核对多个组，可省略 filters 读取原表窗口，或按组分别提交。"
                ]
            table = q["artifact_id"]
            if table in self.catalog:
                q["artifact_id"] = self.catalog[table]["artifact_id"]
            q["scope_id"] = self.scope["id"]
            quote = q["claim_quote"].strip()
            quote = registered.get(quote, self.sentences.get(quote, quote))
            if (self.descriptive and not self.group_quotes and quote not in self.scope["text"]
                    and len(quote.split()) == 3 and not q.get("columns")):
                ident = q["artifact_id"]
                entry = self.tables.get(ident)
                if entry and entry.get("stage") == "EXPERIMENTING":
                    if ident not in self._row_anchors:
                        self._row_anchors[ident] = _row_anchors(
                            self.scope["text"], entry["table"]["columns"]
                        )
                    row = self._row_anchors[ident].get(" ".join(quote.split()))
                    if row and self.scope["text"].count(row) == 1:
                        quote = row
                        addressed.add((ident, row))
            if self.group_quotes:
                if quote not in self.claims:
                    return ["专项核查的 claim_quote 请填写待核 C 编号或其完整原句。"]
            if quote not in self.scope["text"] and quote:
                # Reconcile only a unique whitespace difference, then store the actual manuscript text.
                chars = [i for i, char in enumerate(self.scope["text"]) if not char.isspace()]
                compact = "".join(self.scope["text"][i] for i in chars)
                target = "".join(quote.split())
                start = compact.find(target)
                if target and start >= 0 and compact.find(target, start + 1) < 0:
                    quote = self.scope["text"][chars[start]:chars[start + len(target) - 1] + 1]
            if quote not in self.scope["text"] or len("".join(quote.split())) < 4:
                return ["claim_quote 须逐字复制本章同一处连续原句。已登记原句可直接使用 observations.claims 中的本章 C 编号。"]
            # Only a unique complete sentence may use its existing route when
            # the reviewer drops the final stop. Never match a shared prefix.
            if quote + "。" in routed and self.scope["text"].count(quote) == 1:
                quote += "。"
            q["claim_quote"] = quote
            if len(queries) > 1 and (
                quote in routed or (
                    self._cleaning_statement(quote)
                    and any(s.endswith(quote) for s in self.cleaning_statements)
                )
            ):
                continue
            if quote in self.captions or quote in self.table_references:
                return ["表号由图表审计核对。请查表内实测值，不要把表题或文内指引当成计算结果。"]
            if (self.procedure and self.procedure.get("id") == "DATA_PREPARATION.calculation_input"
                    and ("原表" in quote or "清洗表" in quote)):
                # This exact input paragraph was reconstructed from the adopted
                # table and its registered source. Matching output rows do not
                # establish the source row count or the transformations used.
                return ["结果表与输入表行数相同也不能证明原表记录数或清洗过程。"
                        "整稿会依据 DATA_PREPARATION.calculation_input 和实际脚本核对。"
                        "请只为本章报告的实验结果查询，确无此类原句时用 no_table_claims 说明理由。"]
            if quote in self.metric_statements:
                return [METRIC_REVIEW_ERROR + "请查询其他明细断言。若无，JSON 仅含 no_table_claims"
                        " 字符串说明本章内容和原因，不能提交空的 table_queries。"]
            if quote in self.method_statements:
                return ["本句已交整稿对照执行脚本和原表检查。请只查询本章实际报告的结果表数值。"
                        "没有可查表的断言时，用 no_table_claims 给出本章的具体理由。"]
            if self.descriptive and _SCOPE_LIMIT.fullmatch("".join(quote.split())):
                return ["未评估的影响由整稿核对研究范围，请仅查询实测断言。"
                        "没有可查表的断言时用 no_table_claims 说明原因。"]
            if self._cleaning_statement(quote) or (
                self.check_totals and _replay_with_cleaning(quote, self.cleaning_counts)
            ):
                return ["本句由整稿审稿对照清洗回执及检验明细核对，请仅查询结果表中的实际统计值。"]
            if self.check_totals and (
                _validation_statement(quote) or quote in self.validation_statements
            ):
                return ["整稿审稿会对照明细核对检验项数、复算一致性和假设状态。"
                        "请仅查询实验表中的实测值。"
                        "若无其他表格断言，请用 no_table_claims 说明理由。"]
            if self._premise(quote):
                return ["编号假设是计算前提。不能用计算后的结果表证明前提，请只查询实际报告的观测结果。"
                        "确无此类结果时，用 no_table_claims 说明本章具体定义了什么。"]
            if self.claims.get(quote) in self.verdicts:
                return ["该原句已经有核对结论。"]
            read.append(q)
        if not read:
            return ["本批原句均有其他核对来源，不能以表格单元作证。请查实测结果，"
                    "若无此类断言请用 no_table_claims 说明。"]
        if len(read) != len(queries):
            # Validate even the routed selectors before discarding them. Never
            # issue a receipt for them or treat them as a supported result.
            problems = self.query_problems({"table_queries": list(queries)})
            if problems:
                return problems
        problems = self.query_problems({"table_queries": read})
        if not problems:
            queries[:] = read
            self._addressed_rows.update(addressed)
        return problems

    def fetch(
        self, queries: Sequence[Mapping[str, Any]], *, batch: ReadBatch | None = None,
        page_count: int = 1,
    ) -> None:
        self._table_views.clear()
        for q in queries:
            quote = q["claim_quote"]
            if quote not in self.claims:
                self.claims[quote] = f"C{len(self.claims) + 1}"
        super().fetch(queries, batch=batch, page_count=page_count)

    def _citations(
        self, verdict: Mapping[str, Any], receipts: Mapping[str, dict[str, Any]],
    ) -> list[tuple[dict[str, Any], str, str]]:
        refs = []
        for cell in verdict.get("evidence", []):
            statistic = cell.get("statistic")
            is_sum = statistic in ("integer_sum", "decimal_sum")
            is_count = cell.get("statistic") == "matched" or cell.get("row") == "matched"
            required = ({"query", "statistic", "value"} if "statistic" in cell
                        else {"query", "row", "column", "value"})
            if set(cell) != required or not isinstance(cell.get("value"), str):
                raise ValueError("单元格用 query/row/column/value，统计用 query/statistic/value，"
                                 "statistic 可选 matched、integer_sum 或 decimal_sum。")
            if is_count:
                if "statistic" not in cell and cell.get("column") != "matched":
                    raise ValueError("matched 是筛选记录数，不是可用于其他列的行号。")
            elif not is_sum and ("statistic" in cell or type(cell.get("row")) is not int or cell["row"] < 1):
                raise ValueError("row 必须为实际返回的正整数记录号；计数请使用 statistic=matched。")
            query = cell["query"]
            if query in self._table_views:
                # Resolve only an explicit view address, never a mistaken Q.
                # The usual claim, cell value and coverage checks still run.
                view = self._table_views[query]
                row = 1 if is_count else cell.get("row")
                if is_sum or type(row) is not int or not 1 <= row <= len(view):
                    raise ValueError(f"{query} 只能引用实际记录号 1 至 {len(view)} 或匹配行数。")
                query = view[row - 1]
            receipt = receipts.get(query)
            if receipt is None:
                # Accept the exact ID emitted in coverage/duplicate feedback.
                # Never strip a chapter/group prefix: that could borrow another review's Q number.
                receipt = next((r for r in receipts.values() if r["query_id"] == cell["query"]), None)
            if receipt is None or self.claims[receipt["claim_quote"]] != verdict["claim"]:
                own_queries = [key for key, row in receipts.items()
                               if self.claims[row["claim_quote"]] == verdict["claim"]]
                if not own_queries:
                    raise ValueError(
                        f"{verdict['claim']} 尚无本句的查询回执。请先提交 table_queries，"
                        f"claim_quote 填 {verdict['claim']}，不能引用 {cell['query']}。"
                    )
                own_views = [key for key, view in self._table_views.items()
                             if view and view[0] in own_queries]
                if own_views:
                    raise ValueError(
                        f"{verdict['claim']} 引用的 {cell['query']} 不属于本句。"
                        f"请在本句的 {own_views[0]} 完整表内重新核对行号、列名和原值。"
                    )
                raise ValueError(
                    f"{verdict['claim']} 引用的 {cell['query']} 不属于本句。"
                    f"本句已读查询（最多列出最近16项）：{', '.join(own_queries[-16:]) or '无'}。"
                    "请从对应窗口复制证据，不能借用其他原句的查询编号。"
                )
            if is_sum:
                source = receipt.get("sum_source_id")
                if (receipt.get("error") or source not in self.sources
                        or cell["value"] != receipt.get(statistic)):
                    raise ValueError("合计须逐字复制本句成功单列查询的统计量名称和值。")
                refs.append((receipt, source, json.dumps({statistic: cell["value"]})[1:-1]))
                continue
            if is_count:
                source = receipt.get("count_source_id")
                if (receipt.get("error") or source not in self.sources
                        or type(receipt.get("matched")) is not int
                        or cell["value"] != str(receipt["matched"])):
                    raise ValueError("计数须逐字复制本句成功查询的 matched，且来源哈希与筛选条件须已核验。")
                refs.append((receipt, source, json.dumps({"matched": cell["value"]})[1:-1]))
                continue
            table = self.tables[receipt["artifact_id"]]["table"]
            if cell["column"] not in table["columns"]:
                columns = json.dumps(table["columns"][:20], ensure_ascii=False)
                raise ValueError(
                    f"{cell['query']} 未返回该字段，原表没有该列。"
                    f"实际表头（前 20 列）{columns[:400]}。"
                    "不要把汇总指标名或检验编号当成表头。只引用本句查到的单元，"
                    "若原表不能核实，说明缺口并标记 unresolved。"
                )
            prefix = f"artifact:{receipt['artifact_id']}#row={cell['row']}&cols="
            source = next((s for s in receipt["source_ids"] if s.startswith(prefix)), None)
            if source is None:
                rows = list(dict.fromkeys(
                    s.split("#row=")[1].split("&")[0] for s in receipt["source_ids"]
                ))
                message = (
                    f"{cell['query']} 的 row={cell['row']} 未返回。"
                    f"本窗口实际绝对记录号：{', '.join(rows) or '无匹配记录'}。"
                )
                # The reader returns the entire header when no projection
                # is specified. Do not treat that as a zero-column read.
                for number, other in receipts.items():
                    if (other["claim_quote"] == receipt["claim_quote"]
                            and other["artifact_id"] == receipt["artifact_id"]
                            and cell["column"] in (other.get("columns") or table["columns"])
                            and any(s.startswith(prefix) for s in other["source_ids"])):
                        raise ValueError(
                            message + f"请在本句的 {number} 核对该行、筛选条件和列值。"
                        )
                cursor = receipt.get("next_row")
                if (type(cursor) is int and cursor <= cell["row"] <= table["rows"]
                        and cell["column"] in (receipt.get("columns") or table["columns"])):
                    raise _UnreadRowError(message + "该行仍需续查，不能用预览代替。")
                raise ValueError(message + "请使用对应记录号，不能按窗口内的位置编号。")
            column, value = cell["column"], cell["value"]
            cells = json.loads(self.sources[source]["text"])
            if cells.get(column) != value:
                # Report the failing coordinate, never redirect a citation or
                # substitute a different value behind the reviewer's back.
                address = f"{cell['query']} 的 row={cell['row']}"
                if column not in cells:
                    raise ValueError(
                        f"{address} 未选择该列。请检查本句窗口实际返回的列，必要时补查。"
                    )
                actual = json.dumps({column: cells[column]}, ensure_ascii=False)
                detail = ""
                if len(actual) <= 120 and any(s["id"] == source for s in self.visible_sources()):
                    detail = f"该行实际返回 {actual}。"
                raise ValueError(
                    f"{address} 引用不符。{detail}"
                    "column 与 value 须逐字复制该行返回的字段和原始字符串。"
                    "请重新判断原句。不要把其他行的值移到该行，或为凑齐页数重复引用。"
                )
            literal = json.dumps({column: value}, ensure_ascii=False)[1:-1]
            refs.append((receipt, source, literal))
        return refs

    def _row_matches(
        self, ident: str, quote: str, refs: list[tuple[dict[str, Any], str, str]],
    ) -> bool:
        columns = self.tables[ident]["table"]["columns"]
        values = [v.strip() for v in quote[1:-1].split("|")]
        for receipt, source, _ in refs:
            if receipt["artifact_id"] == ident and "#row=" in source:
                cells = json.loads(self.sources[source]["text"])
                if [cells.get(col) for col in columns] == values:
                    return True
        return False

    def _verdicts(
        self, verdicts: Sequence[Mapping[str, Any]],
    ) -> tuple[
        dict[str, dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]],
        dict[str, str], dict[str, str],
    ]:
        pending = {ref: quote for quote, ref in self.claims.items() if ref not in self.verdicts}
        receipts = {f"Q{i}": r for i, r in enumerate(self.receipts, 1)}
        completed = self._complete_windows()
        decisions, findings, results, errors, pagination = [], [], {}, {}, {}
        for v in verdicts:
            claim, status, reason = v["claim"], v["status"], v["reason"].strip()
            if claim not in pending or claim in results or claim in errors:
                raise ValueError(
                    f"{claim} 已结项、无效或在本批重复；每项判定须使用未结项的 C 编号。"
                    f"当前待核编号：{', '.join(pending)}。不要重新提交已结项判定。"
                )
            quote = pending[claim]
            if not reason:
                errors[claim] = "须说明核对理由。"
                continue
            if status == "supported" and _disputes_support(reason):
                errors[claim] = (
                    "理由指出原句无法核实或与记录矛盾，与 supported 不一致。"
                    "请重新对照本句和已读证据。缺证时用 unresolved，确有矛盾时用 conflict "
                    "并提供引用与修改建议。若原句成立，须说明证据如何支持它。"
                )
                continue
            if status == "supported" and (problem := _missing_column(reason, self.catalog)):
                errors[claim] = problem
                continue
            try:
                refs = self._citations(v, receipts)
            except ValueError as exc:
                errors[claim] = str(exc)
                if (isinstance(exc, _UnreadRowError) and self._auto_pages.get(claim, 0) < 16
                        and self._next_page(quote) is not None):
                    pagination[claim] = quote
                continue
            if status != "unresolved" and not refs:
                errors[claim] = "须引用为本句实际返回的表格单元、匹配计数或列合计。"
                continue
            used = {r["artifact_id"] for r, _, _ in refs}
            requested = {r["artifact_id"] for r in self.receipts if r["claim_quote"] == quote}
            if status == "supported":
                if problem := self._leader_score_problem(quote, [source for _, source, _ in refs]):
                    errors[claim] = problem
                    continue
                # A cell address selects the entire row. One matching scalar
                # cannot authenticate a different group or a stale neighbour.
                if any((ident, quote) in self._addressed_rows
                       and not self._row_matches(ident, quote, refs) for ident in requested):
                    errors[claim] = "请引用组别及各列均与原句一致的完整记录，否则标冲突或缺证。"
                    continue
                if used != requested:
                    errors[claim] = (
                        "以下已查表尚未提供本句的引用依据：" + ", ".join(sorted(requested - used))
                        + "。请补充实际依据；缺证据时标 unresolved。"
                    )
                    continue
                incomplete = [r for r, source, _ in refs if
                    ((r["artifact_id"], self.scope["id"], "".join(quote.split())), source) not in completed
                ]
                if incomplete:
                    queries = list(dict.fromkeys(r["query_id"] for r in incomplete))
                    errors[claim] = (
                        "以下引用的选择范围尚未读完：" + ", ".join(queries)
                        + "。请查全所需范围、缩小筛选或标 unresolved。"
                    )
                    if self._auto_pages.get(claim, 0) < 16 and self._next_page(quote) is not None:
                        pagination[claim] = quote
                    continue
            if status == "conflict":
                suggestion = v.get("suggestion", "").strip()
                if not suggestion or suggestion == "仅在 conflict 时填写对原句的具体修改建议":
                    errors[claim] = (
                        "事实冲突需要修改建议。请核对原句与对应组的原始单元格，"
                        "指出具体矛盾，在 suggestion 中填写可替换的句子。"
                        "未发现矛盾时按实际证据判断，有疑点但无法核实则标 unresolved。"
                    )
                    continue
                _, ident, literal = refs[0]
                # Only this first citation will travel with the finding.
                if problem := self._leader_score_problem(reason + "\n" + suggestion, [ident]):
                    errors[claim] = problem
                    continue
                findings.append({"scope_id": self.scope["id"], "claim_quote": quote, "source_id": ident,
                                 "source_quote": literal, "explanation": reason, "suggestion": v["suggestion"],
                                 "replacement": v.get("replacement", "")})
            for ident in sorted(requested):
                ids = list(dict.fromkeys(s for r, s, _ in refs if r["artifact_id"] == ident))
                # A counterexample resolves the claim even if a second table did not supply a row.
                if status == "conflict" and not ids:
                    continue
                decisions.append({"artifact_id": ident, "scope_id": self.scope["id"], "claim_quote": quote,
                                  "status": "unresolved" if status == "unresolved" else "checked",
                                  "source_ids": ids, "reason": reason})
            results[claim] = {"claim_quote": quote, "status": status, "reason": reason,
                              "source_ids": list(dict.fromkeys(s for _, s, _ in refs)),
                              "evidence": [
                                  {"source_id": source, "value": cell["value"],
                                   "column": (r["columns"][0] if "#sum=" in source
                                              else cell.get("column", "matched")),
                                   **({"statistic": cell["statistic"]} if "#sum=" in source else
                                      {"statistic": "matched"} if "#count=" in source else {})}
                                  for (r, source, _), cell in zip(
                                      refs, v.get("evidence", []), strict=True
                                  )
                              ]}
        if not results and not pagination:
            raise ValueError("；".join(f"{k} {v}" for k, v in errors.items()) or "请核对待查原句并返回至少一项判定。")
        return results, decisions, findings, errors, pagination

    def _remove_calculation_echo(self, answer: dict[str, Any]) -> bool:
        """Remove only a verbatim copy of already-visible context, never a new verdict.

        A reviewer sometimes splits the validation fields out of the supplied
        calculation object. Compare types too (notably bool versus 0/1). The
        original model reply is retained in the event log and every verdict
        must still pass the ordinary cell, coverage and pagination checks.
        """
        calculation = self.calculation
        if not calculation or not self.receipts or "verdicts" not in answer:
            return False
        echo = answer.get("calculation")
        allowed = {"independent_checks", "validation_summary", "verdict"}
        if (not isinstance(echo, dict) or set(answer) - allowed - {"verdicts", "calculation"}
                or not {"artifact_id", "calculation_scope", "EXPERIMENTING.metrics"} <= echo.keys()
                or not (calculation.keys() - echo.keys()) <= allowed):
            return False

        def identical(key: str, value: Any) -> bool:
            return key in calculation and json.dumps(
                value, sort_keys=True, allow_nan=False
            ) == json.dumps(calculation[key], sort_keys=True, allow_nan=False)

        try:
            if not all(identical(k, v) for k, v in echo.items()) or not all(
                identical(k, answer[k]) for k in allowed & answer.keys()
            ):
                return False
        except (TypeError, ValueError, RecursionError):
            return False
        for key in (allowed | {"calculation"}) & answer.keys():
            del answer[key]
        return True

    def validate(self, answer: dict[str, Any]) -> list[str]:
        if ("verdicts" in answer and "calculation" in answer
                and not self._remove_calculation_echo(answer)):
            return ["请仅提交 verdicts 列表。不要在答复中复写 calculation、检验记录或总体判定。"
                    "请对照原始回执核查每条原句，仍缺证据时说明具体缺口。"]
        if set(answer) == {"table_queries"}:
            return self._queries(answer["table_queries"])
        if set(answer) == {"no_table_claims"} and not self.receipts:
            reason = re.sub(r"[\s，,。！？?!]", "", answer["no_table_claims"])
            if reason and reason not in {"本章内容和无需查表的具体理由", "本章谈了什么为何没有数据结论"}:
                return []
        if set(answer) == {"verdicts"} and self.receipts:
            try:
                self._verdicts(answer["verdicts"])
            except ValueError as exc:
                return [str(exc)]
            return []
        if not self.receipts:
            # A small model may echo the example verbatim. Point it to the
            # query format, never supply a ready-made rationale to skip a check.
            if any(self._premise(s) for s in self.sentences.values()):
                return [PREMISE_REVIEW_ERROR + "结果表不能证明计算前提、清洗规则或符号定义。"
                        "没有实测数据结论时，仅用 no_table_claims 指出本章定义的具体假设及无需查表的原因。"
                        "另有实测结果时，仅为那些原句提交 table_queries。"]
            return ["尚无查表回执，不能提交 verdicts 或引用 Q 编号。按 response_format 提交 table_queries，"
                    "为实测数值选择实际原句编号和表号。仅在没有可查表的断言时使用 no_table_claims，"
                    "用自己的话指出本章具体内容和原因，不能照抄格式说明。"]
        return ["已有窗口，请提交非空 verdicts 或不同的查表请求。"]

    def _read_claims(self, queries: Sequence[Mapping[str, Any]]) -> None:
        """Show a small verified table before a reviewer judges its first page.

        Only unqualified initial reads of the same registered calculation
        qualify. Keep explicit selections and limits intact, number all
        requested windows first, then attach verified continuations.
        """
        limit = 16 if self._ranked_leader else 8 if self._series_table else 4
        if (not self._page_artifact or not self.lookup_pages or not self.reusable_sources
                or self.receipts or self._read_problems or not 1 <= len(queries) <= limit):
            return self.fetch(queries)
        ident = self._page_artifact
        rows = self.tables.get(ident, {}).get("table", {}).get("rows")
        if (type(rows) is not int or not 8 < rows <= (64 if self._series_table else 32)
                or any(q["artifact_id"] != ident or q.get("columns") or q.get("filters")
                       or "record" in q or "quote" in q or "limit" in q
                       or q.get("start_row", 1) != 1 for q in queries)):
            return self.fetch(queries)
        batch: ReadBatch = {}
        reads = [dict(q, limit=16) for q in queries]
        count = max(2, (rows + 15) // 16)
        self.fetch(reads, batch=batch, page_count=count)
        # Identical pages share a physical read, never a claim ID or verdict.
        for query, first in zip(reads, self.receipts[:], strict=True):
            before = self.prefetched_windows
            self._append_cached_pages(
                query, first, batch, count - 1,
                share_display_rows=bool(self._ranked_leader or self._series_table),
            )
            if self.prefetched_windows > before:
                claim = self.claims[query["claim_quote"]]
                added = self.prefetched_windows - before
                self._auto_pages[claim] = self._auto_pages.get(claim, 0) + added

    def accept(self, answer: dict[str, Any]) -> bool:
        if "table_queries" in answer:
            self._read_claims(answer["table_queries"])
            return False
        if "no_table_claims" in answer:
            self.reason = answer["no_table_claims"]
            return True
        results, checks, findings, errors, pagination = self._verdicts(answer["verdicts"])
        pagination.update({claim: result["claim_quote"] for claim, result in results.items()
                           if result["status"] == "unresolved"})
        deferred = self._continue_claims(pagination)
        deferred_quotes = {pagination[claim] for claim in deferred}
        for claim in deferred:
            results.pop(claim, None)
            errors[claim] = (
                "已自动续读本句所查表的后续记录，请根据新增窗口重新核对。"
                "自动读取不代表结论成立；真实缺证据仍须标 unresolved。"
            )
        checks = [check for check in checks if check["claim_quote"] not in deferred_quotes]
        self.verdicts.update(results)
        if results:
            self._revisited.clear()
        for verdict in answer["verdicts"]:
            if results.get(verdict["claim"], {}).get("status") == "supported":
                self._supported[verdict["claim"]] = verdict
        self.pending_errors.update(errors)
        for claim in results:
            self.pending_errors.pop(claim, None)
        self.decisions.extend(checks)
        self.findings.extend(findings)
        return len(self.verdicts) == len(self.claims)

    def table_decisions(self, issue: str | None) -> list[dict[str, Any]]:
        pending = {(r["artifact_id"], r["claim_quote"]) for r in self.receipts
                   if self.claims[r["claim_quote"]] not in self.verdicts}
        return [*self.decisions, *(
            {"artifact_id": ident, "scope_id": self.scope["id"], "claim_quote": quote, "status": "unresolved",
             "reason": self.pending_errors.get(self.claims[quote], issue), "source_ids": []}
            for ident, quote in sorted(pending)
        )]

    def record(self, issue: str | None) -> dict[str, Any]:
        unresolved = any(v["status"] == "unresolved" for v in self.verdicts.values())
        return {"scope_id": self.scope["id"], "scope": self.scope["scope"],
                **({"reused_claims": self.reused_claims} if self.reused_claims else {}),
                "review_pass": "group_comparisons" if self.group_quotes else "chapter",
                "status": "incomplete" if issue else "unresolved" if unresolved else "no_table_claims" if self.reason else "reviewed",
                "reason": issue or self.reason, "claims": [
                    self.verdicts.get(ref, {"claim_quote": quote, "status": "not_applicable" if self.reason else "unresolved",
                                            "reason": self.pending_errors.get(ref, issue or self.reason), "source_ids": []})
                    for quote, ref in self.claims.items()
                ]}
