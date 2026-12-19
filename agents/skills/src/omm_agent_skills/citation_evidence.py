"""Conservative checks on explicit attributions, shared by chat and paper review.

A match only means the bounded excerpt contains the measured statement. Context,
population and study design still require the independent semantic reader.
"""

import re
import unicodedata
from decimal import Decimal

# Keep decimal points and the punctuation in an attributed quote together.
_BOUNDARY = re.compile(r"""(?:[。！？；;]|\.(?=\s|$))[”」"']*|\n""")
_DIRECT = re.compile(
    r"(?:原文|原句|文中|写道|指出|明确称|提到|原话|states?|reads?|wrote|says?|quote[ds]?)"
    r'\s*(?:为|是|如下)?\s*[:：]?\s*[“「"]([^”」"\n]{4,400})[”」"]',
    re.I,
)
_MEASURE = re.compile(
    r"(?<![a-z0-9_])(?P<metric>accuracy|precision|recall|f1(?:[- ]score)?|rmse|mse|mae|auc|"
    r"准确率|精确率|召回率|均方根误差|均方误差|平均绝对误差|样本量|样本数|"
    r"样本规模|sample size|错误率|误差率|成功率|正确率)"
    r"\s*(?:的)?\s*(?:显著|平均)?\s*"
    r"(?P<relation>提升至|提高至|下降至|降低至|提升|提高|增长|增加|上升|下降|降低|减少|"
    r"increased by|improved by|decreased by|increased to|decreased to|"
    r"达到|为|是|达|约为|约|was|is|of|reached|[:=])?"
    r"\s*(?:了|约)?\s*(?P<value>[+-]?(?:(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+)"
    r"(?:e[+-]?\d{1,3})?)(?!\d|\.\d|e[+-]?\d)"
    r"\s*(?P<unit>个百分点|percentage points?|%|万|亿)?",
    re.I,
)
_ALIASES = {
    "准确率": "accuracy",
    "正确率": "accuracy",
    "精确率": "precision",
    "召回率": "recall",
    "平均绝对误差": "mae",
    "均方根误差": "rmse",
    "均方误差": "mse",
    "样本量": "n",
    "样本数": "n",
    "样本规模": "n",
    "sample size": "n",
    "f1-score": "f1",
    "f1 score": "f1",
    "错误率": "误差率",
}
_RATES = {"accuracy", "recall", "precision", "f1", "auc", "误差率", "成功率"}
_QUANTITY = re.compile(
    r"(?<![\d.])(?P<value>[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?)\s*"
    r"(?P<unit>个百分点|%|个样本|条记录|个指标|场比赛|小时|分钟|秒钟|秒|千米|公里|厘米|毫米|"
    r"万元|亿元|元|千克|公斤|吨)(?![²³/])"
)
_CONVERSIONS = {
    "小时": ("秒", 3600),
    "分钟": ("秒", 60),
    "秒钟": ("秒", 1),
    "千米": ("毫米", 1000000),
    "公里": ("毫米", 1000000),
    "厘米": ("毫米", 10),
    "万元": ("元", 10000),
    "亿元": ("元", 100000000),
    "吨": ("千克", 1000),
    "公斤": ("千克", 1),
}
_UP = {"提升", "提高", "增长", "增加", "上升", "increased by", "improved by"}
_DOWN = {"下降", "降低", "减少", "decreased by"}
_NEGATED = re.compile(
    r"(?:不能|无法|并非|不是|不代表|未|没有|不支持|假设|若|如果|是否|并未|not\b|no\b)[^，,。;；]{0,16}$",
    re.I,
)
_ATTRIBUTED = re.compile(
    r"(?:该文|论文|文献|研究|原文|摘要|作者|结果|报告|文章).{0,12}"
    r"(?:表明|发现|得出|证明|指出|报告|显示|证实|采用|使用|提出)"
    r"|\b(?:paper|study|authors?)\s+(?:found|showed|reported|concluded|demonstrated)\b",
    re.I,
)
_NONASSERTION = re.compile(
    r"无法(?:核实|确认|证明|判断)|不能(?:据此|证明|确认)|未(?:报告|提供|给出|披露)|"
    r"没有(?:提供|证据)|仅供举例|假设|如果|是否|例如|cannot verify|not reported",
    re.I,
)
_APPLICABILITY = re.compile(
    r"(?P<negative>不能|不可|无法|不宜|不|并非|并不|并不能|并不适合|不可以)?"
    r"(?:仅|只|可以|可|能)?(?:适用于|用于|适合)"
    r"(?P<target>[\u4e00-\u9fffA-Za-z0-9 -]{2,40})(?=[,;。.!?、\n]|$)"
)
REASONS = {
    "citation_scope": "仅有检索或目录信息，无法核实这项结论",
    "citation_quote": "已读节选中未找到这段原话",
    "citation_value": "所引节选未支持该指标的数值、单位或变化方向",
    "citation_polarity": "所引节选对同一对象的适用性表述相反，请核对条件",
}


def sentences(text, markers=None):
    """Split separate attributions without splitting a citation list or decimal."""
    start = 0
    for match in _BOUNDARY.finditer(text):
        yield from _clauses(text[start : match.end()], markers)
        start = match.end()
    if start < len(text):
        yield from _clauses(text[start:], markers)


def _clauses(text, markers):
    start = 0
    previous = None
    if markers:
        for mark in markers.finditer(text):
            if previous is not None:
                sep = re.search(r"，|,(?!\d)", text[previous : mark.start()])
                if sep:
                    end = previous + sep.end()
                    yield text[start:end]
                    start = end
            previous = mark.end()
    yield text[start:]


def _normal(text):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text).casefold())


def _facts(text):
    for match in _MEASURE.finditer(text):
        if _NEGATED.search(text[max(0, match.start() - 24) : match.start()]):
            continue
        raw, relation, value, unit = match.groups()
        if len(value) > 48:
            continue
        name = _ALIASES.get(raw, raw)
        change = "up" if relation in _UP else "down" if relation in _DOWN else "level"
        if relation in ("提高至", "提升至", "increased to"):
            change = "up_to"
        elif relation in ("下降至", "降低至", "decreased to"):
            change = "down_to"
        number = Decimal(value.replace(",", ""))
        if unit in {"万", "亿"}:
            number *= 10000 if unit == "万" else 100000000
            unit = None
        elif unit and unit != "%":
            unit = "points"
        elif unit == "%" and name in _RATES and change not in ("up", "down"):
            number /= 100
            unit = None
        yield name, change, number, unit


def _applicability(text):
    for match in _APPLICABILITY.finditer(text):
        if re.search(
            r"是否|不代表|并非|不能说明|未证明|尚不确定",
            text[max(0, match.start() - 8) : match.start()],
        ):
            continue
        yield match["target"].strip(), bool(match["negative"])


def _quantities(text):
    for match in _QUANTITY.finditer(text):
        value, unit = match.groups()
        if len(value) <= 32:
            unit, factor = _CONVERSIONS.get(unit, (unit, 1))
            yield unit, Decimal(value.replace(",", "")) * factor


def check_claim(prose, excerpts):
    """Return a caution code for a cited statement. Empty entries denote metadata only."""
    if not excerpts or not prose.strip() or prose.rstrip().endswith(("?", "？")):
        return None
    text = _normal(prose)
    if _NONASSERTION.search(text) or re.search(
        r"本文(?:的)?(?:实验|实测)|我们(?:的)?(?:实验|实测)|本次实验", text
    ):
        return None
    quotes = _DIRECT.findall(text)
    facts = set(_facts(text))
    scopes = set(_applicability(text))
    # Named rates already have stricter metric-aware percent normalization.
    quantities = set(_quantities(_MEASURE.sub("", text)))
    if not quotes and not facts and not quantities and not scopes and not _ATTRIBUTED.search(text):
        return None
    sources = [_normal(s) for s in excerpts if s and s.strip()]
    if not sources:
        return "citation_scope"
    if quantities and not quantities.issubset(q for s in sources for q in _quantities(s)):
        return "citation_value"
    if scopes:
        observed_scopes = {scope for source in sources for scope in _applicability(source)}
        for target, negative in scopes:
            if (target, not negative) in observed_scopes and (
                target,
                negative,
            ) not in observed_scopes:
                return "citation_polarity"
    if quotes:
        compact = [re.sub(r"\s+", "", s) for s in sources]
        if any(not any(re.sub(r"\s+", "", q) in s for s in compact) for q in quotes):
            return "citation_quote"
    if facts:
        observed = {fact for source in sources for fact in _facts(source)}
        observed |= {
            (name, "level", value, unit)
            for name, change, value, unit in observed
            if change in ("up_to", "down_to")
        }
        if not facts.issubset(observed):
            return "citation_value"
    return None
