"""数字冻结清单与数值审计（H5 切片 1；§9 硬规则「正文数字只来自产物注入」的落地）。

清单从上游各阶段的**结构化产出**里确定性抽取「值 + 出处」，不经模型转述：

- EXPERIMENTING ``metrics``：沙盒标记行注入的实验指标；
- VALIDATING ``robustness.checks[]``：稳健性复跑逐项的实测值与阈值（G3 的判定依据）；
- DATA_PREPARATION ``cleaning``：清洗影响面统计（清洗前后行数、删行比例）；
- MODEL_PLANNING 选中方案：``approach`` / ``steps`` 文本里出现的数值，带上下文片段作标签
  （方案没有结构化参数字段，这是确定性抽取能做到的上限）。

用法：清单渲染成表进论文各章的材料（模型只准引用清单与材料里的数字）、原样进
DocumentDraft（论文页与审计链消费）；审计把正文里的数值 token 与「冻结值 ∪ 材料里出现的
数值」对账，对不上的即为无出处数字。题面常数不进清单（用户拍板）、靠材料文本放行。
正文按 4 位有效数字写数（``0.0021355180250620664`` 写成 ``0.002136``），所以按 token 自己的
小数位四舍五入后等于某个允许值的也算对上；不足 3 位有效数字的只认相等。
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from decimal import ROUND_HALF_EVEN, ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from omm_agent_core import TaskState

from .paper_protocol_numbers import protocol_numbers
from .stage_inputs import cleaning_adopted, selected_plan

#: 正文 / 材料里的数值 token（无符号；负号与百分号不参与对账）。
NUMBER_PATTERN = re.compile(r"(?:\d+(?:\.\d+)?|\.\d+)(?:[eE][-+−]?\d+)?")
#: 链接地址：参考文献条目里的提交哈希、编码过的路径不是数值——不去掉的话，几十个数字碎片
#: （86、93、98…）会进允许集，替编造的百分比放行。
_URL = re.compile(r"https?://[^\s)\]>]+")

#: 方案文本抽数的上限：方案里的数字多半是步骤序号与量级描述，再多只是噪声。
PLAN_NUMBER_LIMIT = 12
#: 方案数值的上下文片段长度（单侧），让人看得出这个数在说什么。
_PLAN_CONTEXT_CHARS = 16
#: 审计取样上限：报得再多也是同一个问题，卡片与警告只需要样例。
AUDIT_SAMPLE_LIMIT = 8
#: 四舍五入对账至少要的有效数字：``0.5``、``12`` 这种短数舍入后能对上太多值，只认相等。
ROUNDED_MIN_SIGNIFICANT = 3

FINDING_UNSOURCED_NUMBER = "unsourced_number"


def _decimal_token(token: str) -> Decimal:
    return Decimal(token.replace("−", "-"))


def normalize_number_token(token: str) -> str | None:
    """数值 token 的对账口径：``0.50`` ≡ ``0.5``、``1200.0`` ≡ ``1200``；不是数就 None。"""
    try:
        value = _decimal_token(str(token).strip())
    except InvalidOperation:
        return None
    if not value.is_finite():
        return None
    if value.is_zero():
        return "0"
    value = value.copy_abs()
    if abs(value.adjusted()) > 1000:
        # Untrusted exponents must not allocate an exponentially longer decimal string.
        digits = "".join(map(str, value.as_tuple().digits)).rstrip("0")
        mantissa = digits[0] + ("." + digits[1:] if len(digits) > 1 else "")
        return f"{mantissa}e{value.adjusted()}"
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _entry(
    entry_id: str,
    label: str,
    value: int | float,
    stage: TaskState,
    path: str,
) -> dict[str, Any]:
    return {
        "id": entry_id,
        "label": label,
        "value": value,
        "source_stage": stage.value,
        "source_path": path,
    }


def _metric_entries(experiment: Mapping[str, Any]) -> list[dict[str, Any]]:
    metrics = experiment.get("metrics")
    if not isinstance(metrics, Mapping):
        return []
    entries = []
    for name, value in metrics.items():
        if not _is_number(value):
            continue
        key = str(name).strip()
        if not key:
            continue
        entries.append(
            _entry(
                f"metrics.{key}",
                f"实验指标 {key}",
                value,
                TaskState.EXPERIMENTING,
                f"metrics.{key}",
            )
        )
    return entries


def _robustness_entries(validation: Mapping[str, Any]) -> list[dict[str, Any]]:
    robustness = validation.get("robustness")
    if not isinstance(robustness, Mapping) or not robustness.get("executed"):
        return []
    kind = "一致性检查" if raw_recalculation(validation) else "稳健性检查"
    entries = []
    for index, check in enumerate(robustness.get("checks") or []):
        if not isinstance(check, Mapping):
            continue
        check_id = str(check.get("id") or f"check{index}").strip() or f"check{index}"
        name = str(check.get("name") or check_id)
        path = f"robustness.checks[{index}]"
        if _is_number(check.get("value")):
            entries.append(
                _entry(
                    f"robustness.{check_id}.value",
                    f"{kind}「{name}」实测值",
                    check["value"],
                    TaskState.VALIDATING,
                    f"{path}.value",
                )
            )
        threshold = check.get("threshold")
        if _is_number(threshold):
            entries.append(
                _entry(
                    f"robustness.{check_id}.threshold",
                    f"{kind}「{name}」阈值",
                    threshold,
                    TaskState.VALIDATING,
                    f"{path}.threshold",
                )
            )
        elif isinstance(threshold, str):
            # 文字阈值（如「≤ 0.05」）：把其中的数值逐个冻结，正文引用阈值时才对得上账
            for order, token in enumerate(NUMBER_PATTERN.findall(threshold)):
                entries.append(
                    _entry(
                        f"robustness.{check_id}.threshold.{order}",
                        f"{kind}「{name}」阈值（{threshold.strip()}）",
                        _token_value(token),
                        TaskState.VALIDATING,
                        f"{path}.threshold",
                    )
                )
    return entries


_CLEANING_FIELDS = (
    ("rows_before", "清洗前数据行数"),
    ("rows_after", "清洗后数据行数"),
    ("rows_deleted_ratio", "清洗删行比例"),
)


def _cleaning_entries(preparation: Mapping[str, Any]) -> list[dict[str, Any]]:
    cleaning = preparation.get("cleaning")
    if not isinstance(cleaning, Mapping) or not cleaning.get("executed"):
        return []
    entries = []
    for key, label in _CLEANING_FIELDS:
        value = cleaning.get(key)
        if _is_number(value):
            entries.append(
                _entry(
                    f"cleaning.{key}",
                    label,
                    value,
                    TaskState.DATA_PREPARATION,
                    f"cleaning.{key}",
                )
            )
    return entries


def _token_value(token: str) -> int | float:
    token = token.replace("−", "-")
    return float(token) if any(marker in token for marker in (".", "e", "E")) else int(token)


def _plan_entries(plan: Mapping[str, Any] | None) -> list[dict[str, Any]]:
    """选中方案文本里的数值（步骤序号这类一位数不计，与审计口径一致）。"""
    if plan is None:
        return []
    plan_id = str(plan.get("id") or "").strip() or "0"
    name = str(plan.get("name") or plan_id)
    fragments: list[tuple[str, str]] = [("approach", str(plan.get("approach") or ""))]
    for index, step in enumerate(plan.get("steps") or []):
        fragments.append((f"steps[{index}]", str(step)))
    entries: list[dict[str, Any]] = []
    for path, text in fragments:
        for match in NUMBER_PATTERN.finditer(text):
            token = match.group(0)
            if len(token) < 2:
                continue
            start = max(0, match.start() - _PLAN_CONTEXT_CHARS)
            end = min(len(text), match.end() + _PLAN_CONTEXT_CHARS)
            context = text[start:end].replace("\n", " ").strip()
            entries.append(
                _entry(
                    f"plan.{plan_id}.{path}.{len(entries)}",
                    f"方案「{name}」{path}：…{context}…",
                    _token_value(token),
                    TaskState.MODEL_PLANNING,
                    f"plans[{plan_id}].{path}",
                )
            )
            if len(entries) >= PLAN_NUMBER_LIMIT:
                return entries
    return entries


def build_frozen_numbers(
    prior_outputs: Mapping[str, Mapping[str, Any]],
    *,
    evidence: Mapping[str, Any] | None = None,
    review_decisions: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """四类来源 → 冻结清单（顺序固定：指标、稳健性、清洗统计、方案参数）。"""
    entries: list[dict[str, Any]] = []
    experiment = prior_outputs.get(TaskState.EXPERIMENTING.value) or {}
    entries += _metric_entries(experiment)
    entries += [_entry(key, label, value, TaskState.EXPERIMENTING, path)
                for key, label, value, path in protocol_numbers(experiment, evidence)]
    entries += _robustness_entries(prior_outputs.get(TaskState.VALIDATING.value) or {})
    preparation = prior_outputs.get(TaskState.DATA_PREPARATION.value) or {}
    if cleaning_adopted(preparation, review_decisions, experiment):
        entries += _cleaning_entries(preparation)
    planning = prior_outputs.get(TaskState.MODEL_PLANNING.value) or {}
    entries += _plan_entries(selected_plan(planning, review_decisions))
    return entries


def raw_recalculation(validation: Mapping[str, Any] | None) -> bool:
    """Identify what the script checked. This makes no claim that it passed."""
    report = (validation or {}).get("robustness")
    return (isinstance(report, Mapping) and report.get("executed") is True
            and report.get("verification_method") == "raw_table_recalculation")


def current_check_rows(validation: Mapping[str, Any] | None) -> list[tuple[int, Mapping[str, Any]]]:
    """本轮已执行且通过结构验收的检查记录，保留原数组下标及每项自己的通过状态。"""
    robustness = (validation or {}).get("robustness")
    if (
        not isinstance(robustness, Mapping)
        or robustness.get("executed") is not True
        or robustness.get("status") != "passed"
    ):
        return []
    checks = robustness.get("checks")
    if not isinstance(checks, list):
        return []
    return [
        (i, check)
        for i, check in enumerate(checks)
        if isinstance(check, Mapping)
        and check.get("name")
        and isinstance(check.get("passed"), bool)
    ]


def current_check_totals(rows: Sequence[tuple[int, Mapping[str, Any]]]) -> str:
    failed = [str(check["name"]) for _, check in rows if not check["passed"]]
    passed = len(rows) - len(failed)
    total = f"本轮检验共 {len(rows)} 项，通过 {passed} 项，未通过 {len(failed)} 项。"
    return total + ("未通过项：" + "；".join(failed) + "。" if failed else "")


def render_frozen_numbers(
    entries: Sequence[Mapping[str, Any]], *, validation: Mapping[str, Any] | None = None,
    independent_recount: bool = False,
) -> str:
    """清单 → 提示词材料。若提供同轮检验产出，把检验值与其口径、结论绑定。"""
    rows = current_check_rows(validation)
    independent_recount = independent_recount or raw_recalculation(validation)
    if not entries:
        no_values = "（无：上游阶段没有产出可冻结的数字，正文只能引用材料中已有的数值）"
        return f"{no_values}\n{current_check_totals(rows)}" if rows else no_values
    by_path = {f"robustness.checks[{i}].value": check for i, check in rows}
    lines = [
        "正文中的数值只准引用本表与材料中已有的数字。优先按题面指定精度，未指定时保留 4 位有效数字四舍五入"
        "（如 0.0021355180250620664 写 0.002136），不换算单位、不改写成别的数；"
        "「含义」里的英文键名只用于对账，正文用中文说法：",
    ]
    if rows:
        lines.append(current_check_totals(rows))
        lines.append(
            "统计检验项数仅采用本次检验明细。"
            "复述检验值时保留同行明细中的统计口径，包括聚合顺序、是否取绝对值和分项的正负号。"
            "若判据取各项均值的最大绝对值，写明这是变化幅度，不据此宣称正向提升。"
            "只在明细给出方向时报告方向。"
        )
    lines.extend(["", "| 编号 | 数值 | 含义 | 出处 |", "| --- | --- | --- | --- |"])
    for entry in entries:
        label = str(entry["label"])
        if independent_recount and entry["source_stage"] == TaskState.VALIDATING.value:
            # Only the human-readable prefix changes. Keep recorded labels, IDs,
            # source paths, verdicts and the original check details intact.
            label = re.sub("^稳健性检查「", "一致性检查「", label)
        if entry["source_stage"] == TaskState.VALIDATING.value and (
            check := by_path.get(entry["source_path"])
        ):
            label += "（通过）" if check["passed"] else "（未通过）"
            detail = check.get("detail")
            if isinstance(detail, str) and detail.strip():
                label += f"。检验明细：{detail.strip()}"
        label = " ".join(label.splitlines()).replace("|", "\\|")
        lines.append(
            f"| {entry['id']} | {_format_value(entry['value'])} | {label} "
            f"| {entry['source_stage']}.{entry['source_path']} |"
        )
    return "\n".join(lines)


def render_plan_references(text: str, frozen: Sequence[Mapping[str, Any]]) -> str:
    """Translate generated plan locators, leaving real citations and unknown IDs intact."""
    if "plan." not in text:
        return text
    ids = {entry.get("id") for entry in frozen
           if entry.get("source_stage") == TaskState.MODEL_PLANNING.value}
    locator = r"plan\.[A-Za-z0-9_-]+\.steps\[\d+\]\.\d+"
    note = re.compile(r"（\s*(?:见\s*)?(" + locator + r"(?:\s*[与、和]\s*" + locator + r")*)\s*）")

    def replace(match: re.Match[str]) -> str:
        if all(ref in ids for ref in re.findall(locator, match[1])):
            return "（见建模方案）"
        return match[0]

    return note.sub(replace, text)


def _format_value(value: Any) -> str:
    if isinstance(value, float):
        text = repr(value)
        return text
    return str(value)


def _without_urls(text: str) -> str:
    return _URL.sub(" ", text or "")


_SCIENTIFIC_NOTATION = re.compile(
    r"(?<![A-Za-z0-9_.])(\d+(?:\.\d+)?|\.\d+)\s*(?:\\(?:times|cdot)(?![A-Za-z])|×|·)\s*10\s*\^\s*"
    r"(?:\{\s*([+\-−]?\d+)\s*\}|([+\-−]?\d+)(?![A-Za-z0-9_]|\.\d))"
)


def _normalize_scientific_notation(text: str) -> str:
    """将明确的十进制科学计数法作为一个数审计，不将尾数和指数拆开。"""
    return _SCIENTIFIC_NOTATION.sub(
        lambda match: f"{match[1]}e{(match[2] or match[3]).replace('−', '-')}", text
    )


def _numeric_content(text: str) -> str:
    """只移除明确的文档结构编号；同值出现在正文仍须审计。"""
    text = _normalize_scientific_notation(_without_urls(text))
    # A grouped count before a unit is one observation. Keep comma-separated
    # coordinates, arrays, and CSV cells as separate values.
    text = re.sub(
        r"(?<![A-Za-z0-9_.,])([1-9][0-9]{0,2}(?:,[0-9]{3})+)(?=[ \t]*(?:次|件|个|行|项|组|人|元))",
        lambda match: match[1].replace(",", ""), text,
    )
    headings = set(re.findall(r"(?m)^ {0,3}#{1,6}[ \t]+(\d{1,3}(?:\.\d+)+)(?=[ \t])", text))
    # 隐式章节范围只认本段实际存在的标题编号及引用语境，不吞掉数值区间。
    def section_range(match: re.Match[str]) -> str:
        return match[1] if match[2] in headings and match[3] in headings else match[0]

    text = re.sub(r"((?:参见|参照|结合|将|见)[ \t]+)(\d+(?:\.\d+)+)[ \t]*[—–至][ \t]*(\d+(?:\.\d+)+)(?=[ \t]*的(?:检验|分析|讨论|结果|结论))", section_range, text)
    # 正文常省略「节」写成「在7.5与7.6分别说明」。只去掉已定义的小节引用，
    # 不把这些编号整体加入允许值，否则同值的真实指标会绕过审计。
    section_number = r"\d{1,3}(?:\.\d+)+"
    section_list = rf"{section_number}(?:[ \t]*[与和及、][ \t]*{section_number})*"
    section_context = (
        r"(?=[ \t]*(?:中的|中|(?:的)?(?:实验阶段|检验阶段|数据阶段|检验|分析|讨论|"
        r"结果|结论|测试|说明|汇总|保留|还会|明确|撤回|按此|同时|分别)))"
    )

    def section_reference(match: re.Match[str]) -> str:
        labels = re.findall(section_number, match[2])
        return match[1] + " " if labels and all(label in headings for label in labels) else match[0]

    text = re.sub(rf"((?:参见|参照|见|在|后面|影响)[ \t]*)({section_list}){section_context}", section_reference, text)
    text = re.sub(rf"(^|[。；;：:\n])({section_list})(?=的(?:检验|分析|讨论|结果|结论|测试))", section_reference, text)
    # Markdown 标题的前置章节号；保留标题里的 RMSE 等真实数值。
    text = re.sub(r"(?m)^( {0,3}#{1,6}[ \t]+)\d{1,3}(?:\.\d+)*(?:[.、])?(?=[ \t])", r"\1", text)
    text = re.sub(r"(?m)^(\s*)\d+[.)、][ \t]+", r"\1", text)
    return re.sub(r"(?:第\s*)?\d+(?:\.\d+)*\s*[章节]", " ", text)


def number_tokens(*texts: str) -> set[str]:
    """文本里出现的全部数值（归一化；链接地址里的不算）。"""
    tokens: set[str] = set()
    for text in texts:
        for token in NUMBER_PATTERN.findall(_numeric_content(text)):
            canonical = normalize_number_token(token)
            if canonical is not None:
                tokens.add(canonical)
    return tokens


# "全表 30 个对象" and "三表 58/69/8 行" give sizes, not label numbers.
# Mask only 表 in this view. Keep the measured counts and any subsequent
# reference intact, and never infer a size from an unqualified "表 30".
_TABLE_SIZE = re.compile(
    r"(?<=[全原整该本])表(?=[ \t]*\d+[ \t]*(?:行(?!列式)|列(?!出|举)|条(?:记录|数据|样本)"
    r"|个(?:对象|样本|观测|字段|记录)|名(?:成员|球员|选手|对象)))"
    r"|(?<=[二三四五六七八九十两])表(?=[ \t]*\d+(?:[ \t]*[/／、][ \t]*\d+)+[ \t]*行)"
)


def table_label_text(text: str) -> str:
    """Return a length-preserving view for label matching, never for publication."""
    return _TABLE_SIZE.sub(" ", text)


# 章摘要的证据锚点须能区分正负、比例/百分数和明确写在数值后的量纲。
# 章节、图表、参数下标与文献编号属于结构标识，不是实测计数。
_STRUCTURAL_LABEL = re.compile(
    r"(?:图|表|Figure|Fig\.|Table|式|Eq\.)\s*\d+(?:[-–.]\d+)*"
    r"|(?<![A-Za-z0-9])[A-Za-z]+[_^]?\{?\d+\}?(?![A-Za-z0-9]|\.\d)"
    r"|(?<!\d)\[\s*\d+(?:\s*[,，\-–]\s*\d+)*\s*\](?!\()|\\cite\{[^}]*\}",
    re.IGNORECASE,
)
_MEASURE_UNIT = re.compile(
    r"\s*(?:\$\s*)?(?:\\?[%％]|\\sigma|σ|℃|℉|°\s*[CF]"
    r"|(?:kWh|MWh|Wh|kW|MW|W|kJ|MJ|J|kPa|MPa|Pa|kg|mg|g|km|cm|mm|m|ms|s|h|Hz|kHz|mL|L)(?![A-Za-z]))"
)


_TABLE_READING = re.compile(
    rf"(?:{NUMBER_PATTERN.pattern})(?:{_MEASURE_UNIT.pattern}|\s*(?:行|项|组|人|个|次|倍|元))?"
)


def is_data_cell(cell: str) -> bool:
    """数字、带单位的实测值、区间或估计±误差；段落、假设编号与单个引文均非数据单元格。"""
    cell = _normalize_scientific_notation(cell)
    if not NUMBER_PATTERN.search(cell) or re.fullmatch(r"\s*\[\d+\]\s*", cell):
        return False
    residue = _TABLE_READING.sub("", cell)
    residue = re.sub(
        r"置信区间|可信区间|均值|标准差|标准误|\b(?:CI|SD|SE)\b|\\(?:pm|leq?|geq?|times)\b",
        "",
        residue,
        flags=re.I,
    )
    return not re.search(r"\w", residue)


def section_measurements(text: str) -> set[str]:
    text = _STRUCTURAL_LABEL.sub(" ", table_label_text(_numeric_content(text)))
    values = set()
    for match in NUMBER_PATTERN.finditer(text):
        number = normalize_number_token(match[0])
        if number is None:
            continue
        if re.search(r"(?<![\d.])[-−]\s*\$?\s*$", text[max(0, match.start() - 8) : match.start()]):
            number = "-" + number
        unit_match = _MEASURE_UNIT.match(text, match.end())
        unit = re.sub(r"[\s$\\]", "", unit_match[0]) if unit_match else ""
        unit = {"％": "%", "sigma": "σ", "℃": "°C", "℉": "°F"}.get(unit, unit)
        values.add(number + unit)
    return values


def matching_measurement(value: str, other: str, *, allow_implicit_unit: bool = False) -> bool:
    value, other = value.replace("−", "-"), other.replace("−", "-")
    if value == other:
        return True
    left, right = NUMBER_PATTERN.match(value.lstrip("-")), NUMBER_PATTERN.match(other.lstrip("-"))
    if left is None or right is None or value.startswith("-") != other.startswith("-"):
        return False
    unit, other_unit = value.lstrip("-")[left.end() :], other.lstrip("-")[right.end() :]
    if unit != other_unit and not (allow_implicit_unit and (not unit or not other_unit)):
        return False
    return (
        left[0] == right[0]
        or rounds_to_allowed(left[0], (right[0],))
        or rounds_to_allowed(right[0], (left[0],))
    )


def recorded_paper_measurements(prior: Mapping[str, Any]) -> set[str]:
    """关键值只由实验指标的数值叶子和本轮检验明细支持；审稿意见不产生强制保留项。"""
    records: set[str] = set()

    def read_metric(value: Any) -> None:
        if isinstance(value, Mapping):
            for child in value.values():
                read_metric(child)
        elif isinstance(value, (tuple, list)):
            for child in value:
                read_metric(child)
        elif _is_number(value) or (
            isinstance(value, str) and NUMBER_PATTERN.fullmatch(value.lstrip("+-−"))
        ):
            records.update(section_measurements(str(value)))

    read_metric((prior.get("EXPERIMENTING") or {}).get("metrics"))
    rows = current_check_rows(prior.get("VALIDATING"))
    for _, row in rows:
        for key in ("value", "threshold", "detail"):
            if row.get(key) is not None:
                records.update(section_measurements(str(row[key])))
    if rows:
        failed = sum(not row["passed"] for _, row in rows)
        records.update(str(count) for count in (len(rows), failed, len(rows) - failed))
    return records


def allowed_number_tokens(entries: Iterable[Mapping[str, Any]], *material_texts: str) -> set[str]:
    """审计允许集 = 冻结值 ∪ 材料文本里出现的数值。"""
    allowed = number_tokens(*material_texts)
    for entry in entries:
        canonical = normalize_number_token(_format_value(entry.get("value")))
        if canonical is not None:
            allowed.add(canonical)
    return allowed


def significant_digits(token: str) -> int:
    """数值 token 的有效数字位数（前导零不算、小数末尾的零算）：``0.002136`` → 4，``1024.0`` → 5。"""
    mantissa = re.split(r"[eE]", token, maxsplit=1)[0]
    return len(mantissa.replace(".", "").lstrip("+-0"))


def rounds_to_allowed(token: str, allowed: Iterable[str]) -> bool:
    """token 是否为某个允许值按 token 自己的小数位四舍五入的结果（至少 3 位有效数字才判）。"""
    if significant_digits(token) < ROUNDED_MIN_SIGNIFICANT:
        return False
    try:
        target = _decimal_token(token)
    except InvalidOperation:
        return False
    exponent = target.as_tuple().exponent
    if not isinstance(exponent, int):
        return False
    quantum = Decimal((0, (1,), exponent))
    for candidate in allowed:
        try:
            value = _decimal_token(candidate)
            if any(value.quantize(quantum, rounding=mode) == target for mode in (ROUND_HALF_UP, ROUND_HALF_EVEN)):
                return True
        except InvalidOperation:
            continue
    return False


def unsourced_numbers(text: str, allowed: set[str]) -> list[str]:
    """正文里对不上允许集的数值（原样 token）。

    一位数不计（章节号 / 序号 / 列表编号会大量误报），链接地址里的不计，同一数值只报一次，
    最多取样 AUDIT_SAMPLE_LIMIT 个；按 4 位有效数字舍入的引用见 rounds_to_allowed。
    """
    missing: list[str] = []
    seen: set[str] = set()
    for token in NUMBER_PATTERN.findall(_numeric_content(text)):
        if len(token) < 2:
            continue
        canonical = normalize_number_token(token)
        if canonical is None or canonical in seen or canonical in allowed:
            continue
        seen.add(canonical)
        if rounds_to_allowed(token, allowed):
            continue
        missing.append(token)
        if len(missing) >= AUDIT_SAMPLE_LIMIT:
            break
    return missing


def only_corrects_missing_numbers(
    original: str, candidate: str, missing: Sequence[str], allowed: set[str]
) -> bool:
    """候选摘要只可将已报错的数字改成有来源的数值，保留其余文字、符号和指标。"""
    if (
        original == candidate
        or NUMBER_PATTERN.split(original) != NUMBER_PATTERN.split(candidate)
        or _URL.findall(original) != _URL.findall(candidate)
    ):
        return False
    return all(
        before in missing
        and (normalize_number_token(after) in allowed or rounds_to_allowed(after, allowed))
        for before, after in zip(
            NUMBER_PATTERN.findall(original), NUMBER_PATTERN.findall(candidate), strict=True
        )
        if before != after
    )


def audit_document(
    sections: Sequence[Mapping[str, Any]],
    abstract: str,
    allowed: set[str],
    abstract_allowed: set[str] | None = None,
) -> list[dict[str, Any]]:
    """整篇终稿的数字审计 → 审计发现列表（进 G4 卡片与 DocumentDraft）。

    每章一条、摘要一条；没有发现就是空列表（= 0 违规，G4 推荐确认交付）。
    """
    findings: list[dict[str, Any]] = []
    for index, section in enumerate(sections, start=1):
        heading = str(section.get("heading") or f"第 {index} 章")
        numbers = unsourced_numbers(str(section.get("content") or ""), allowed)
        if numbers:
            findings.append(_finding(f"第{index}章《{heading}》", numbers))
    scope_allowed = abstract_allowed if abstract_allowed is not None else allowed
    numbers = unsourced_numbers(abstract, scope_allowed)
    if numbers:
        findings.append(_finding("摘要", numbers))
    return findings


def _finding(scope: str, numbers: list[str]) -> dict[str, Any]:
    return {
        "scope": scope,
        "kind": FINDING_UNSOURCED_NUMBER,
        "numbers": list(numbers),
        "detail": (
            f"{scope}有 {len(numbers)} 个数值不在冻结清单与材料中"
            f"（{'、'.join(numbers[:3])}{'…' if len(numbers) > 3 else ''}）"
        ),
    }
