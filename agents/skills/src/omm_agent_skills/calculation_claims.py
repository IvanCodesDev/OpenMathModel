"""Narrow limits on claims supported by the registered replay-only calculations."""
from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation
from typing import Any

from .calculation_receipts import TimeCounts

_CLAUSE = re.compile(r"[。；，,！\n]|但是?|然而|却|因此|所以|从而|并且|同时")
IDENTICAL_RANKS = re.compile(
    r"(?:(?:确认|验证|证实|表明|说明)(?:了)?)?"
    r"(?:主方案[与和](?:敏感性分析|敏感性方案|交换权重后)(?:的)?(?:结果|排名|名次|排序)"
    r"|(?:两(?:次|套|种)(?:方案|权重|权重方案)?(?:下)?(?:的)?|交换权重前后(?:的)?)"
    r"(?:全部|所有)?(?:对象的?)?(?:排名|名次|排序)(?:结果)?)"
    r"(?:完全|均|都)?(?:相同|一致|没有变化|不变)"
)
_RANK_COMPLETION = re.compile(
    r"主方案[与和](?:敏感性分析|敏感性方案)(?:均|都)已完成"
)


def same_rank_claim(clause: str, preceding: str = "") -> bool:
    """Resolve ‘结果一致’ only when immediately attached to the two completed plans."""
    return bool(IDENTICAL_RANKS.fullmatch(clause) or (
        _RANK_COMPLETION.fullmatch(preceding)
        and re.fullmatch(r"(?:结果|排名|名次|排序)(?:完全)?(?:相同|一致)", clause)
    ))

_RAW_MATCH = re.compile(
    r"与(?:原始(?:数据|记录)|原表)(?:逐日|逐行|逐项)?(?:核对)?(?:完全)?(?:一致|匹配)"
)


def time_count_problem(text: str, counts: Mapping[str, TimeCounts]) -> str:
    """Flag a direct misquotation of an input count. Do not rewrite qualified prose."""
    if not counts:
        return ""
    for sentence in re.split(r"[。；;！\n]", text):
        if re.search(r"如果|若|假设|可能有|是否|能否|未必|并非|[“”「」？?\x22]", sentence):
            continue
        for key, observed in counts.items():
            values = {
                "非正数": observed.zero, "负数": 0, "零值": observed.zero,
                "正数": observed.rows - observed.zero, "非整数": observed.fractional,
            }
            for match in re.finditer(
                rf"(?<![A-Za-z0-9_])(?:\x60{re.escape(key)}\x60|{re.escape(key)})"
                r"\s*(?:字段|列)?(?:中|内)?(?:存在|有)\s*"
                r"(?:(?P<n>\d{1,6})\s*(?:条|行|个)\s*(?:记录(?:为|是)?)?|大量|部分)?"
                r"(?P<kind>非正数|负数|零值|正数|非整数)(?:记录|值)?"
                r"(?=$|[，,（(、\s])", sentence,
            ):
                expected = values[match["kind"]]
                if (int(match["n"]) != expected if match["n"] else expected == 0):
                    return observed.describe(key) + "请区分正负、零值和整数精度。"
    return ""


def source_comparison_problem(text: str) -> str:
    """Only a derived output table is in scope, never a copy or an input key check."""
    for sentence in re.split(r"[。；;！\n]", text):
        compact = "".join(sentence.split())
        if (not _RAW_MATCH.search(compact)
                or not re.search(r"交付表|结果表|输出表|results\.csv|表1所示结果", compact)
                or re.search(
                    r"若|假设|如果|能否|是否|尚未|并非|不能|未必|声称|清洗|[“”「」？?\x22]",
                    compact,
                )):
            continue
        if re.search(
            r"(?:交付表|结果表|输出表|results\.csv)(?:\x60)?(?:中|的)?(?:结果|全部字段|所有列|各项数值)"
            r"|(?:所有|全部|各)(?:列值?|字段|数值|记录)(?:与指标)?(?:均|都)?与(?:原始|原表)"
            r"|(?:两种预测值|排名及得分|排名及指标|各列数值|指标值|汇总指标).{0,28}与(?:原始|原表)",
            compact,
        ):
            return (
                "原表是复算输入。结果表含计算生成的列，应与独立复算结果核对。"
                "若只核对了原表中的标识或实测值，请写明对应列。"
            )
    return ""


def rank_equivalence_problem(text: str) -> str:
    """Use only after the verified comparison establishes a change of rank."""
    for statement in re.split(r"[。；;！\n]", text):
        if re.search(r"若|假设|假如|如果|是否|能否|否则|可能|并非|不能|[“”「」？?\x22]", statement):
            continue
        parts = ["".join(part.split()) for part in _CLAUSE.split(statement)]
        if any(same_rank_claim(part, parts[i - 1] if i else "")
               for i, part in enumerate(parts)):
            return (
                "两套排名存在名次变化。请区分两套结果分别与独立复算一致、"
                "前列成员重合、全部名次相同。只写本次逐项核实的事实。"
            )
    return ""


_QUALIFIED = re.compile(
    r"不能|并非|无法|不足|不(?:代表|等于|意味|应|得|说明|证明|确认|保证|是|涉及|可)|"
    r"未|没有证据|尚无|难以|是否|能否|假设|假如|如果|若|可能|有待|前提|需要|仍需|"
    r"并不|误称|[“”「」？?]"
)


def rank_text_fields(record: Mapping[str, Any]) -> tuple[str, str, str] | None:
    """A single verified nonnumeric identifier disproves a whole-table numeric claim."""
    if record.get("method") != "weighted_ranks" or not isinstance(record.get("spec"), Mapping):
        return None
    fields = record["spec"].get("fields")
    first = record.get("selected_ids")
    if (not isinstance(fields, list) or len(fields) != 3
            or not all(isinstance(f, str) and re.fullmatch(r"[\w.-]{1,64}", f) for f in fields)
            or not isinstance(first, list) or len(first) != 1 or not isinstance(first[0], str)
            or not first[0].strip() or len(first[0]) > 128):
        return None
    try:
        Decimal(first[0])
    except InvalidOperation:
        return fields[0], fields[1], fields[2]
    return None


_ALL_NUMERIC = re.compile(
    r"(?:全部|所有|各)(?:字段|列|数据列)(?:的值|取值|数据)?(?:均|都|全部)?"
    r"(?:非空(?:且|并)(?:均|都)?)?(?:(?:可|可以|能|能够)(?:被)?(?:解析|转换|读取)(?:成|为)"
    r"|(?:均为|为|是))(?:有效的?)?(?:数值|数字)(?:型|类型)?"
)


def all_numeric_claim(text: str) -> bool:
    for part in re.split(r"[。；;！\n]", text):
        # "No blanks found" qualifies a separate observation, not a later
        # claim about the types of all fields.
        scoped = re.sub(
            r"(?:原表中)?未发现(?:空白|缺失|重复)(?:或重复)?(?:记录|值)?[，,]", "", part,
        )
        if (_QUALIFIED.search(scoped) or re.search(
            r"除|若|不含|不包括|仅指|只涉及|限于|[“”「」\x22]", part,
        )):
            continue
        for item in re.split(r"[，,]", part):
            if _ALL_NUMERIC.fullmatch("".join(item.split())):
                return True
    return False


def numeric_role_issue(text: str, fields: tuple[str, str, str] | None) -> str:
    if fields and all_numeric_claim(text):
        key, x, y = fields
        return (
            f"{key} 中含非数值标识。可按数值读取的是两项评分字段 {x} 和 {y}，"
            "请将编号唯一性与指标格式分开说明。"
        )
    return ""


_INDEPENDENCE_HINT = "分组检查只核对整组留出和组号交集，不能证明统计独立。"
_OUTLIER_HINT = "请给出离群判据和筛查结果。空白检查或复算一致均不能排除异常值。"
_LEAK_FREE = re.compile(
    r"(?:(?:这|上述|该|本次)?(?:数据|样本)?(?:划分|分组|留出|做法|方法|检查|方案|策略)?"
    r"(?:确保|保证|证明|证实|表明)(?:了)?)?"
    r"(?:在?(?:模型构建过程|建模过程|整个流程|全部流程|数据划分|训练和测试|训练集与测试集)(?:中|之间)?)?"
    r"(?:(?:无|不存在|没有|排除了?|完全避免了?)(?:任何|所有|全部)?(?:数据|信息|标签|模型)?"
    r"|未发现数据污染[或和及]模型)泄[漏露]"
    r"(?:的?风险|问题)?"
)
_FAIRNESS = re.compile(
    r"(?:确保|保证|证明|保障|实现)(?:了)?"
    r"(?:(?:模拟|仿真|分配|服务|调度|排队|等待|计算|决策)(?:过程|结果|规则|方案)?的?)?"
    r"(?:(?:可复现性|可重复性|确定性)[与和及、])?公平(?:性|公正)?"
)

_INDEPENDENCE_CLAIM = re.compile(
    r"(?:保证|确保|证明|确认|验证|证实)(?:了|过|的)?(?:数据完整性[与和及、])?"
    r"(?:(?:训练集[和与及、]测试集|两组|(?:数据)?划分|分组|样本|两者)(?:之间)?的?)?"
    r"(?:(?:统计上?的?|相互|互相)独立性?|独立性)"
    r"|(?:训练集[和与及、]测试集|两组样本|训练样本[和与]测试样本)"
    r"(?:之间)?(?:在统计上|统计上|相互|互相|完全)独立"
)


def _certifies_all_assumptions(reason: str) -> bool:
    claim = (
        r"(?:各项|全部|所有)(?:模型)?假设(?:均|都)?(?:已经|已)?"
        r"(?:(?:通过|得到)(?:了)?(?:实测|实际|数据|逐项)?(?:验证|检验|核实)|核实)"
        r"[，,：:](?:其中)?包括[^。；，,！？\n不无未否待]{0,80}?(?:划分|样本|分组|统计)独立性"
    )
    for part in re.split(r"[。；！\n]", reason):
        text = "".join(part.split())
        if (match := re.search(claim, text)) and not re.search(
            r"是否|疑问|不能|不应|无法|尚未|并非|误称|假如|如果|[“「\x22]", text[:match.start()],
        ) and not re.search(r"[?？]", text[match.end():]):
            return True
    return False


def quality_claim_problem(text: str) -> str:
    """Exact reproduction and group separation cannot certify the entire dataset."""
    if _certifies_all_assumptions(text):
        return _INDEPENDENCE_HINT
    clauses = _CLAUSE.split(text)
    for index, clause in enumerate(clauses):
        phrase = "".join(clause.split())
        # A checklist may put the unsupported assertion between two real checks.
        # Do not split other usages of the enumeration comma (e.g. column names).
        if (not _QUALIFIED.search(phrase)
                and not re.search(r"需|待|建议|应|须|拟|计划|希望|目的|旨在|尚难", phrase)
                and re.search(
                    r"(?:^|核实了?|验证了?|确认了?)"
                    r"(?:无(?:缺失值?|空白|交集|重复)[、和及])*(?:无异常值|无离群值)"
                    r"(?:[、和及]无(?:缺失值?|空白|交集|重复|异常值|离群值))*$", phrase,
                ) and any(sep in phrase for sep in "、及和")):
            return _OUTLIER_HINT
        if re.fullmatch(
            r"(?:尽管|虽然)?(?:本轮|本次|当前)?(?:(?:独立)?"
            r"(?:复算|核对|检验|检查|样本|训练集|测试集|数据集)(?:中|后)?)?"
            r"(?:(?:均|并)?未(?:曾)?(?:发现|见|检出)|未出现|没有发现|(?:确认|证实)?(?:无|不存在))"
            r"(?:(?:计算不一致|(?:计算|逻辑|数值)错误|标签泄[漏露]|数据泄[漏露]|缺失(?:值|记录|数据))[或和及、])?"
            r"(?:任何|明显)?"
            r"(?:数据异常|异常数据|异常记录|离群值|异常值|异常(?=[或和及、]缺失))"
            r"(?:[或和及、](?:缺失(?:值|记录|数据)|离群值|异常值|格式错误|非数值(?:型)?编码))?"
            r"|(?:证明|确认|证实|表明|说明)(?:了)?(?:模型(?:运行稳定|稳定性良好)[且和及、])?"
            r"(?:原始)?数据(?:集)?(?:中)?(?:没有|无|不存在)(?:任何)?异常(?:值|记录)?",
            phrase,
        ):
            # Leave claims tied to a specific screen for the evidence reader.
            # A generic reproduction check names no such criterion.
            if index and re.fullmatch(
                r"(?:按|根据|依照|采用|使用)[^未不无]{0,30}(?:判据|阈值|界限|四分位距|标准差)"
                r"(?:进行)?(?:异常值|离群值)?(?:筛查|检测|核查|检查|核对)(?:后|时)?",
                clauses[index - 1].strip(),
            ):
                continue
            return _OUTLIER_HINT
        if _QUALIFIED.search(phrase):
            continue
        if re.fullmatch(
            r"(?:模拟|仿真|模型|等待时间)(?:的)?(?:计算|结果|计算结果)?"
            r"(?:准确|真实|完全)(?:地)?(?:反映|刻画|再现)(?:了)?(?:实际|真实)(?:的)?"
            r"(?:旅客|顾客)?排队(?:行为|过程|情况)", phrase,
        ):
            return "递推和均值不能证明模拟符合现场行为。请提供观测对照，或限定为给定规则下的模拟。"
        if re.fullmatch(
            r"(?:表明|说明|证明|证实|确认)(?:了)?(?:全部|整个)?"
            r"(?:(?:实验|计算)过程[与和](?:结果表生成逻辑|结果)|结果表生成逻辑|"
            r"实验逻辑|全部计算逻辑|实验过程|计算过程)"
            r"(?:均|完全)?(?:准确无误|无误|正确|没有错误)", phrase,
        ):
            return "逐项复算只检验本次数据和输出。请说明实际核对的值，不能保证整个实现无误。"
        if re.fullmatch(r"(?:确保|保证|证明)了数据质量与分组逻辑的正确性", phrase):
            return "请列出实际核对的字段和分组条件，不能把局部核对扩大为整体数据质量保证。"
        if _INDEPENDENCE_CLAIM.search(phrase):
            return _INDEPENDENCE_HINT
        if _LEAK_FREE.fullmatch(phrase):
            return "请写明分组交集或实际核对的数据流，不能由分组留出排除所有信息泄漏。"
        if _FAIRNESS.search(phrase) and not re.search(
            r"旨在|目标|为了|以期|力求|建议|计划|尝试|尽量|^为(?:确保|保证|保障|实现)", phrase,
        ):
            return "请说明实际执行的分配规则。没有公平性指标与检验，不能声称已保证公平。"
        if re.search(
            r"数据(?:集)?(?:的)?(?:整体)?质量(?:完全|十分|非常)?(?:可靠|良好|有保障)$", phrase,
        ):
            return "请列出已核对的字段、划分或数值，避免笼统保证数据质量。"
    return ""
