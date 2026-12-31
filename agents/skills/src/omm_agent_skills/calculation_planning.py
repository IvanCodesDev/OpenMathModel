"""Keep explicitly prescribed calculations consistent from proposal to execution."""
from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from . import calculation_checks as calc
from .calculation_protocol import (
    SITE_CONSTRAINT,
    Calculation,
    Calculator,
    _rule,
    _single_output,
    daily_partition_statement,
    daily_subject,
    group_partition,
    identifier_subject,
    split_fields_complete,
    training_covers_test,
)
from .calculation_receipts import reviewed_rerun, time_measurements
from .csv_selection import bound_csv_rows
from .stage_inputs import adopted_table

_ALTERNATIVE = re.compile(
    r"备选|替代|另选|可选|多种|多套|另提|其他(?:算法|模型|方法|方案)|"
    r"(?:两|三|四|[2-9])(?:个|套|种)(?:不同)?(?:算法|模型|方法|方案)|"
    r"自行(?:设计|选择)|开放式|(?:比较|对比|探索)(?:不同|其他)|alternative",
    re.I,
)

_INFERRED_BASES = frozenset((
    "问题分析", "题面", "题面规定", "题面要求", "题面假设", "题面指定", "题目描述",
))
_SCREENING = re.compile(
    r"异常|离群|极端|剔除|阈值|缺失|空值|插补|截尾|缩尾|清洗|稳健|影响点|"
    r"完整性|空白|漏采|漏记|脱漏|缺报|漏报|完整记录|记录完整|特殊编码|"
    r"outlier|anomal|missing|imput|winsori|filter", re.I,
)
_CELL_CHECK = "原表中每一行的所有字段均非空白。"
_STABILITY_STUDY = re.compile(
    r"稳定|敏感|鲁棒|扰动|波动|偏离|判据|检测|stability|robust|sensitivity", re.I,
)
_PROFILE_BASES = _INFERRED_BASES | {"数据画像", "数据画像摘要"}
_GROUP_REQUIREMENT = re.compile(
    r"独立|相关性|唯一|重复|去重|连续|相邻|交错|原始行序|unique|independen|contiguous", re.I,
)
_TIME_PRECISION = re.compile(
    r"整数|整秒|整分|整点|取整|舍入|四舍五入|截断|量化|离散化|精度|保证|已确认|已知|"
    r"integer|round(?:ing)?|truncat|floor|ceil", re.I,
)


def timing_precision_note(goal: str, experiment: Mapping[str, Any]) -> str:
    """Keep a discarded profiling guess from becoming a new rounding rule."""
    record = experiment.get("calculation_record")
    if (not goal or _TIME_PRECISION.search(goal)
            or experiment.get("implementation_method") != "registered_calculation"
            or not isinstance(record, Mapping) or not (clocks := time_measurements(record))
            or not any(c.fractional for c in clocks.values())):
        return ""
    return (
        "\n原表计时精度核对。"
        + "".join(c.describe(k) for k, c in clocks.items())
        + "时间单位与取值精度分别核对。保留小数位数的要求针对报告值，"
        "不能据此提前舍入原始时刻或耗时。初步推断、方案风险和初评意见均非用户原话。"
        "如认定题面限制输入精度，请引用具体要求，并核对当前方案采用的条件。"
    )


def _inferred_roster(goal: str, label: str, text: str) -> bool:
    """Keeping all supplied rows says nothing about absent identifiers."""
    if (not label or _SCREENING.search(goal)
            or re.search(r"完整|齐全|全量|名册|名单|漏|缺|覆盖|采集|roster|coverage", goal, re.I)):
        return False
    return bool(re.fullmatch(
        rf"(?:所有|全部){re.escape(label)}(?:数据|记录)完整[，,]无缺失记录。?",
        "".join(text.split()),
    ))


def _group_inference(text: str, spec: Mapping[str, Any], filename: str) -> str:
    """Identify only standalone inferences about a grouped majority rule."""
    group, feature, target = map(re.escape, spec["fields"])
    claim = "".join(text.split()).rstrip("。")
    match = re.fullmatch(
        rf"(?P<subset>训练集|测试集|原表|数据集)(?:中|内|的)?(?:每条记录|每行)的"
        rf"{group}(?:字符串|取值|编号)?(?:均|都)?唯一(?:且可排序)?", claim,
    )
    if match:
        return match["subset"]
    if re.fullmatch(
        rf"(?:{re.escape(filename)}|原表|数据集)(?:中|内|的)?{group}(?:列|字段)"
        r"(?:取值)?唯一(?:且可按字符串升序排序)?", claim,
    ):
        return "原表"
    if Calculation.input_observation(calc.majority, spec, filename, text) == "group_blocks":
        return "adjacency"
    label = rf"(?:{target}|胜方)" if spec.get("match_roles") else target
    if re.fullmatch(
        rf"训练集(?:中|内)(?:每个|各){feature}的{label}计数无异常(?:值)?或缺失(?:值)?", claim,
    ):
        return "tally_quality"
    if re.fullmatch(
        rf"训练集(?:中|内)(?:每个|各){feature}(?:取值)?的{label}统计(?:是|相互)?独立(?:的)?",
        claim,
    ):
        return "independence"
    return ""


@dataclass(frozen=True)
class _TimeCorrection:
    original: str
    check: str
    evidence: str


def _time_corrections(
    candidates: Mapping[str, str], spec: Mapping[str, Any], header: tuple[str, ...],
    contents: list[tuple[str, ...]],
) -> tuple[_TimeCorrection, ...]:
    """Remove only contradicted integer precision from an inferred time premise."""
    corrections = []
    for claim, kind in candidates.items():
        column = spec["fields"][1 if kind.startswith("arrival_") else 2]
        position = header.index(column)
        try:
            values = [calc.number(row[position]) for row in contents]
        except ValueError:
            return ()
        fractional = sum(value.denominator != 1 for value in values)
        if (not fractional or min(values) < 0
                or ("_positive_" in kind and min(values) == 0)):
            continue
        sign = "正" if "_positive_" in kind else "非负"
        check = f"{column} 字段为{sign}数。"
        evidence = f"{column} 的 {len(values)} 条记录中有 {fractional} 条含非零小数部分。"
        corrections.append(_TimeCorrection(claim, check, evidence))
    return tuple(corrections)


@dataclass(frozen=True)
class InputQualityScope:
    """A verified profile and a separate, still unverified concern for G1."""

    original: str
    rows: int
    columns: int
    group_claims: tuple[str, ...] = ()
    group_check: str = ""
    group_note: str = ""
    times: tuple[_TimeCorrection, ...] = ()
    group_field: str = ""

    def for_proposal(self, analysis: Mapping[str, Any]) -> dict[str, Any]:
        corrections = {item.original: item.check for item in self.times}
        premises = [
            _CELL_CHECK if self.original and text == self.original else (
                corrections.get(text, text) if isinstance(text, str) else text
            )
            for text in analysis["key_assumptions"] if text not in self.group_claims
        ]
        if self.group_check and not any(
            isinstance(text, str) and group_partition(
                "".join(text.split()).rstrip("。"), self.group_field,
            ) for text in premises
        ):
            premises.append(self.group_check)
        return {**analysis, "key_assumptions": premises}

    def with_check(
        self, assumptions: list[dict[str, Any]], limit: int,
    ) -> list[dict[str, Any]]:
        """Keep all model commitments. Never evict one to add the cell check."""
        rows = list(assumptions)
        checks = [
            *((item.check, "按原表计时值独立核对符号和取值范围") for item in self.times),
            (self.group_check, "按原表组号独立复核整组划分"),
            (_CELL_CHECK if self.original else "", "原表已逐格扫描，仍需独立复核"),
        ]
        for check, basis in checks:
            if not check:
                continue
            present = False
            for i, row in enumerate(rows):
                existing = "".join(row["text"].split()).rstrip("。")
                if (existing != "".join(check.split()).rstrip("。")
                        and not (check == self.group_check and group_partition(
                            existing, self.group_field,
                        ))):
                    continue
                present = True
                # A changing model-supplied label ("画像确认", "按题面划分"…)
                # cannot discharge a scan explicitly added by this projection.
                # Keep user attestations and the original formal commitments.
                if (row.get("status") == "confirmed"
                        and not re.search(r"用户|业务|人工|客户|委托方", str(row.get("basis")))):
                    rows[i] = {**row, "status": "to_verify", "basis": basis}
            if not present and len(rows) < limit:
                rows.append(dict(
                    text=check, basis=basis, impact="medium", scope="global", status="to_verify",
                ))
        return rows

    @property
    def note(self) -> str:
        quality = (
            f"按登记摘要读取原表 {self.rows} 行、{self.columns} 列，逐格扫描发现空白 0 个。"
            "复核范围限于现有单元格。特殊编码、漏采或离群影响列为风险，原始采集未核实。"
        ) if self.original else ""
        if "无缺失记录" in self.original:
            quality += "保留全部记录仅约束处理过程，未核实名单覆盖范围。"
        if self.times:
            quality += "".join(item.evidence for item in self.times)
            quality += (
                "按原值递推，符号表允许小数，仅在报告结果时舍入。"
                "符号正负和整数精度分别核对。逐人复算只检验给定分配规则，"
                "实际客流适用性和未给判据的异常影响保留为局限。"
            )
        return quality + self.group_note

    @property
    def risk(self) -> str:
        quality = (
            f"初步分析中的「{self.original}」没有充分依据。"
            "逐格非空不能排除特殊编码、漏采或极端观测。"
        ) if self.original else ""
        if self.times:
            # The source analysis retains the initial guesses. Quoting them
            # as plan risks made reviewers misread them as user constraints.
            quality += "".join(item.evidence for item in self.times)
            quality += "提前舍入可能改变到达顺序、选台和等待时间，应保留原始精度。"
        if not self.group_claims:
            return quality
        quoted = "」「".join(self.group_claims)
        return quality + f"初步推断「{quoted}」未作为题设。{self.group_note}"


@dataclass(frozen=True)
class VoteComparison:
    """The split unit and the voting feature have distinct roles."""

    group: str
    feature: str
    target: str
    holdout: int
    baseline: str
    conditional: str
    filename: str

    @property
    def requirements(self) -> tuple[str, ...]:
        return (
            f"训练集中 {self.feature} 和 {self.target} 无缺失。",
            f"测试集中 {self.feature} 取值均在训练集中出现。",
            f"{self.feature} 和 {self.target} 均取 1 或 2。",
        )

    def repeated_comparison(self, plans: Sequence[Mapping[str, Any]]) -> bool:
        """Both cards ask for *both* requested metrics using the same rules.

        Distinct baseline-only, fallback and other language cards are real
        choices. Never join those, or discard new parameters or references.
        """
        if (len(plans) != 2 or {p.get("role") for p in plans} != {"primary", "baseline"}
                or len({p.get("id") for p in plans}) != len(plans)):
            return False
        allowed = {self.group, self.feature, self.target, self.baseline, self.conditional,
                   "n_test", "results", "csv", self.filename[:-4]}
        for plan in plans:
            if (plan.get("fallback_condition") or not plan.get("source_views")
                    or plan.get("language") != "python"):
                return False
            text = "。".join([plan["name"], plan["approach"], *plan["steps"]])
            tokens = set(re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", text))
            if (not tokens <= allowed
                    or not {self.group, self.feature, self.target,
                            self.baseline, self.conditional} <= tokens
                    or not re.search("多数|计票", text)
                    or not re.search("混淆矩阵", text)
                    or not all(key in text for key in ("训练", "测试"))
                    or _ALTERNATIVE.search(text)
                    or re.search(
                        r"[\[\]【】]|回退|回归|树|平滑|加权|随机|拟合|阈值|交叉验证|插补", text,
                    )):
                return False
        return True

    def align(self, reduced: Mapping[str, Any]) -> dict[str, Any]:
        """Use the user's two specified rules. Keep the original risks and provenance."""
        plans = reduced["plans"]
        plan = plans[0]
        if len(plans) > 1:
            if not self.repeated_comparison(plans):
                return dict(reduced)
            plan = dict(next(p for p in plans if p["id"] == reduced["recommended_plan_id"]))
            for key in ("source_views", "risks"):
                plan[key] = list(dict.fromkeys(item for p in plans for item in p[key]))
            plan["role"] = "primary"
            reduced = {
                **reduced, "progress_note": "两种计票规则共用同一测试集，已合并重复提案。",
                "dropped": [*(reduced.get("dropped") or []),
                            "两张卡都计算全局和分组准确率，合并为同一次对照，保留各视角风险。"],
            }
        voting = (
            f"基线在全部训练记录中统计 {self.target} 的多数类别。"
            f"第二种规则分别在各 {self.feature} 取值下统计 {self.target} 的多数类别。"
            f"两种规则同票时均预测 {self.target}=1，不改变 {self.feature}。"
        )
        steps = [
            f"保留 {self.filename} 全部记录。按 {self.group} 不同取值的字符串升序，"
            f"末尾 {self.holdout} 组整体作测试集，其余组作训练集。",
            "核对字段编码、训练记录完整性和测试取值在训练集中的覆盖情况。",
            voting,
            f"逐条预测同一测试集，分别计算总体准确率 {self.baseline} 和 {self.conditional}，"
            "统计测试记录数 n_test。",
            f"在 results.csv 写出按 {self.feature} 分别计票的分类器的混淆矩阵，"
            "以真实类别为行、预测类别为列。复核两种准确率和测试记录数。",
        ]
        card = {**plan, "name": f"全局多数与按 {self.feature} 分别计票的对照",
                "approach": voting, "steps": steps}
        return {
            **reduced, "plans": [card],
            "rationale": f"按题面同时计算两种规则，{self.group} 仅用于划分数据。"
                         f"两种规则共用测试集，便于逐条对照。",
        }

    def separate_quality_risk(
        self, rows: Sequence[Mapping[str, Any]], plan: Mapping[str, Any], goal: str,
        analysis: Mapping[str, Any],
    ) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
        """Before approval, separate a generated checklist from the measurable premise."""
        observations = analysis.get("key_assumptions")
        if (not isinstance(observations, list) or plan.get("language") != "python"
                or not isinstance(plan.get("risks"), list)
                or re.search(
                    r"异常|离群|极端|剔除|缺失|清洗|判据|阈值|outlier|anomal", goal, re.I,
                )):
            return None
        candidates = [
            r for r in rows if r.get("scope") == "global" and r.get("status") == "to_verify"
            and r.get("basis") == "数据画像" and r.get("impact") in ("medium", "low")
            and r.get("text") in observations and re.fullmatch(
                r"数据质量未知[，,]需在清洗阶段验证缺失、编码与离群情况。?", str(r.get("text")),
            )
        ]
        condition = f"{self.group} 非空，{self.feature} 和 {self.target} 均取 1 或 2。"
        if (len(candidates) != 1 or len(condition) > 40
                or any(r.get("text") == condition for r in rows)):
            return None
        original = candidates[0]
        warning = (f"初步检查项「{original['text']}」未指定离群判据。"
                   "分组标识和编码符合要求也不能排除离群或采集偏差。")
        card = {**plan, "risks": [*plan["risks"], warning]}
        revised = [
            {**row, "text": condition, "basis": "按原表核对分组标识和两列编码，离群风险另列"}
            if row is original else dict(row) for row in rows
        ]
        return card, revised

    def assumptions(
        self, rows: Sequence[Mapping[str, Any]], plan: Mapping[str, Any], goal: str, limit: int,
    ) -> list[Mapping[str, Any]]:
        """Retain all distinct premises. A copied warning already lives on the plan.

        Only replace a literal, attributed copy of a conditional risk with its
        observable prerequisites. No inference about coverage has been made.
        """
        def compact(s: str) -> str:
            return re.sub(r"\s+", "", s).removesuffix("。")

        risks = {compact(r) for r in plan["risks"] if isinstance(r, str)}
        retained = []
        for row in rows:
            statement = compact(row["text"])
            if (row["status"] == "to_verify" and row["scope"] == plan["id"]
                    and row["basis"] in ("方案风险", "风险提示", "方案风险提示")
                    and statement in risks and statement not in compact(goal)
                    and re.fullmatch(
                        rf"(?:训练集中某{self.feature}无(?:胜方|标签)记录|"
                        rf"测试集中{self.feature}未在训练集出现)(?:则|时)无法预测",
                        statement,
                    )):
                continue
            retained.append(row)
        known = {compact(r["text"]) for r in retained if r["status"] == "to_verify"}
        if any(split_fields_complete(
            text, self.feature, self.target, match_roles=True, subset="训练集",
        ) for text in known):
            known.add(compact(self.requirements[0]))
        if any(training_covers_test(text, self.feature) for text in known):
            known.add(compact(self.requirements[1]))
        if f"{self.group}非空，{self.feature}和{self.target}均取1或2" in known:
            known.add(compact(self.requirements[2]))
        missing = [
            dict(text=text, basis="题面指定的计票规则所需输入，待按原表实测。", scope=plan["id"],
                 impact="high", status="to_verify")
            for text in self.requirements if compact(text) not in known
        ]
        # Never evict an existing user or model premise to make room.
        return [*retained, *missing] if len(retained) + len(missing) <= limit else list(rows)


def _reviewed_input(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
) -> tuple[str, Calculator, dict[str, Any]] | None:
    """Resolve input roles only for a reviewed, byte-identical original."""
    if not _single_output(goal):
        return None
    table = adopted_table(preparation, decisions)
    pins = preparation.get("staged_attachments")
    if (not table or not isinstance(table.get("header"), str)
            or not reviewed_rerun(preparation["cleaning"])
            or not isinstance(pins, list) or len(pins) != 1 or not isinstance(pins[0], Mapping)
            or not pins[0].get("artifact_id") or pins[0].get("sha256") != table["sha256"]):
        return None
    name = pins[0].get("name")
    if (not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]{0,100}\.csv", name, re.I)
            or name not in goal):
        return None
    rule = _rule(goal, table["header"].split(","))
    return (name, *rule) if rule else None


def input_quality_scope(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    analysis: Mapping[str, Any], reader: Callable[[str], str],
) -> InputQualityScope | None:
    """Separate an invented quality assurance *before* proposing a method.

    This is limited to the first proposal for prescribed calculations on a
    single unchanged input. Keep the source analysis and every formalized
    premise intact. User-defined quality criteria always take precedence.
    """
    initial = analysis.get("key_assumptions")
    if (not isinstance(initial, list) or _SCREENING.search(goal) or _ALTERNATIVE.search(goal)
            or re.search(
                r"无效|质量|有效|采集|缺漏|底数|完整|(?<![a-z0-9_])NA[N]?(?![a-z0-9_])|sentinel",
                goal, re.I,
            )):
        return None
    source = _reviewed_input(goal, preparation, decisions)
    table = adopted_table(preparation, decisions)
    if not source or not table:
        return None
    filename, method, spec = source
    if method == calc.rolling and _STABILITY_STUDY.search(goal):
        return None
    subjects = [r"(?:原始)?数据(?:中)?", r"(?:所有|全部)字段(?:均|都)?"]
    if method == calc.pair_gain and spec.get("daily_traffic"):
        subjects.append(r"(?:所有|全部)路段数据")
    label = identifier_subject(goal, spec["fields"][0])
    if label:
        subjects.append(rf"(?:所有|全部){re.escape(label)}(?:数据|记录)")
    # A recommendation to use the table is not evidence of data quality.
    # Limit this suffix to the prescribed daily calculation. A qualification
    # or an actual screening instruction must survive planning unchanged.
    suffix = r"(?:[，,]可直接用于建模)?" if method == calc.rolling else ""
    assurance = re.compile(
        "(?:" + "|".join(subjects) + ")"
        r"(?:完整(?:且有效)?[，,])?无(?:缺失值?[和及或、](?:离群值|异常值)|缺失字段)"
        r"(?:[，,](?:所有|全部)字段均有效)?" + suffix + r"。?"
    )
    candidates = [
        item for item in initial
        if isinstance(item, str) and (
            assurance.fullmatch("".join(item.split()))
            or (method == calc.weighted_ranks and _inferred_roster(goal, label, item))
        )
    ]
    if len(candidates) > 1 or _CELL_CHECK in initial:
        return None
    groups: dict[str, str] = {}
    if (method == calc.majority and spec.get("binary_feature")
            and not _GROUP_REQUIREMENT.search(goal)
            and re.search(r"(?:^|[。；])\s*(?:只用|仅用|仅使用)这些规则[。；]", goal)):
        for item in initial:
            if (isinstance(item, str) and len(item) <= 100
                    and (role := _group_inference(item, spec, filename))):
                groups[item] = role
    times = {}
    if method == calc.fifo and not _TIME_PRECISION.search(goal):
        for item in initial:
            if isinstance(item, str) and item and item not in goal:
                kind = Calculation.input_observation(method, spec, filename, item)
                if kind.endswith("_integer"):
                    times[item] = kind
    if not candidates and not groups and not times:
        return None
    try:
        parsed = bound_csv_rows(
            reader("data/" + filename), table["sha256"], table["rows"], limit=400_000,
        )
    except OSError:
        return None
    if not parsed or parsed[0] != tuple(table["header"].split(",")):
        return None
    header, contents = parsed
    if any(not cell.strip() for row in contents for cell in row):
        return None
    quality = candidates[0] if candidates else ""
    corrections = _time_corrections(times, spec, header, contents)
    profile = InputQualityScope(
        quality, len(contents), len(header), times=corrections,
    ) if quality or corrections else None
    if not groups:
        return profile
    # A grouped holdout allows many rows per identifier. Only contradict
    # row-level uniqueness when that exact subset actually has duplicates.
    group = spec["fields"][0]
    column = header.index(group)
    identifiers = [row[column] for row in contents]
    keys = sorted(set(identifiers))
    size = spec["groups"]
    if not 0 < size < len(keys):
        return profile
    held = set(keys[-size:])
    test_rows = sum(value in held for value in identifiers)
    train_rows = len(contents) - test_rows
    repeated = {
        "训练集": train_rows > len(keys) - size, "测试集": test_rows > size,
        "原表": len(contents) > len(keys), "数据集": len(contents) > len(keys),
    }
    affected = tuple(
        text for text, role in groups.items()
        if role in ("independence", "adjacency", "tally_quality") or repeated[role]
    )
    if not affected:
        return profile
    check = f"训练集与测试集的 {group} 取值不重叠。"
    note = (
        f"原表按 {group} 字符串升序整组划分。训练集 {len(keys) - size} 组、{train_rows} 行，"
        f"测试集 {size} 组、{test_rows} 行。组号可在组内重复。"
        "分组计票仅要求分别计数，不能据此推断统计独立。"
    )
    if "adjacency" in groups.values():
        note += "按组号取回该组所有行，无需假设同一组的记录在原表相邻。"
    if "tally_quality" in groups.values():
        note += "按训练记录核对两列的空值、编码和分类计数。未指定异常判据，不能排除漏采或异常。"
    return InputQualityScope(
        quality, len(contents), len(header), affected, check, note, group_field=group,
    )


def ranking_identifier_note(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    reader: Callable[[str], str],
) -> str:
    """Surface a textual identifier before planning, without exposing cell values."""
    source = _reviewed_input(goal, preparation, decisions)
    if not source or source[1] != calc.weighted_ranks:
        return ""
    name, _, spec = source
    table = adopted_table(preparation, decisions)
    if not table or spec.get("integer_id"):
        return ""
    try:
        parsed = bound_csv_rows(
            reader("data/" + name), table["sha256"], table["rows"], limit=400_000,
        )
    except OSError:
        return ""
    if not parsed or parsed[0] != tuple(table["header"].split(",")):
        return ""
    field = spec["fields"][0]
    index = parsed[0].index(field)
    identifiers = [row[index] for row in parsed[1]]
    letters = sum(bool(re.search("[a-zA-Z]", label)) for label in identifiers)
    if not letters:
        return ""
    return (
        f"按登记摘要复核原表 {len(identifiers)} 行，{field} 列有 {letters} 个值含英文字母。"
        "编号不是整数列。保留原文及前导零，按题面规定的顺序处理同分。"
        "若初步分析将该字段写为整数，请按原件更正假设和符号表，不得从编号推断数量。"
        "仍需独立核对标识是否唯一、非空。"
    )


def split_capacity_premise(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    plans: Sequence[Mapping[str, Any]], analysis: Mapping[str, Any],
    assumptions: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str] | None:
    """Separate a proposed field check from an unobserved site constraint before G1."""
    if not plans or _ALTERNATIVE.search(goal) or SITE_CONSTRAINT.search(goal):
        return None
    source = _reviewed_input(goal, preparation, decisions)
    if not source or source[1] != calc.pair_gain or not source[2].get("daily_traffic"):
        return None
    initial = analysis.get("key_assumptions")
    if not isinstance(initial, list) or any(SITE_CONSTRAINT.search(str(s)) for s in initial):
        return None
    capacity = source[2]["fields"][2]
    compound = re.compile(
        rf"{re.escape(capacity)}(?:列|字段)?(?:均|都)?(?:为|是)正整数且实际可增(?:加)?。?"
    )
    rows = [dict(a) for a in assumptions]
    cards = [dict(p) for p in plans]
    changed = []
    for card in cards:
        scope = card.get("id")
        if (not scope or card.get("language") != "python" or not isinstance(card.get("risks"), list)
                or not card.get("approach") or not card.get("steps")
                or SITE_CONSTRAINT.search(str(card["approach"]) + str(card["steps"]))):
            continue
        local = [a for a in rows if a.get("scope") in ("global", scope)]
        matches = [a for a in local if compound.fullmatch("".join(str(a.get("text")).split()))]
        if len(matches) != 1 or any(
            Calculation.input_observation(source[1], source[2], source[0], str(a.get("text")))
            == "positive_capacity" for a in local
        ):
            continue
        claim = matches[0]
        if (claim.get("scope") != scope or not isinstance(claim.get("id"), str) or not claim["id"]
                or claim.get("impact") not in ("low", "medium")
                or claim.get("status") != "to_verify"
                or claim.get("basis") not in _INFERRED_BASES):
            continue
        risk = (
            f"假设 {claim['id']} 原文「{claim['text']}」，原依据「{claim['basis']}」。"
            "题设模拟每段增加一条车道。原表只能核查现有车道数，现场能否扩建仍未核实。"
        )
        card["risks"] = [*card["risks"], risk]
        claim.update(text=f"{capacity} 均为正整数", basis="按原表逐行核对，未验证现场扩建条件")
        changed.append(claim["id"])
    if not changed:
        return None
    note = "、".join(changed) + " 逐行核对车道数。原假设及尚未核实的扩建条件见各方案风险。"
    return cards, rows, note


def split_quality_premise(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    plans: Sequence[Mapping[str, Any]], analysis: Mapping[str, Any],
    assumptions: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str] | None:
    """Separate an inferred, unspecific assurance before the first approval.

    A row-preserving calculation can inspect every supplied cell. It cannot
    establish that every observation was recorded or rule out outliers. Keep
    both uncertainties with the original wording on all candidate cards.
    """
    initial = analysis.get("key_assumptions")
    if (not plans or not isinstance(initial, list) or _SCREENING.search(goal)
            or _ALTERNATIVE.search(goal) or not _reviewed_input(goal, preparation, decisions)):
        return None
    for card in plans:
        # The scan below checks the complete set of expected fields. Broader
        # completeness requirements, including missing events, stay open.
        computation = str(card.get("approach")) + str(card.get("steps"))
        if (card.get("language") != "python" or not isinstance(card.get("risks"), list)
                or not card.get("approach") or not card.get("steps")
                or _SCREENING.search(computation.replace("字段完整性", "字段"))):
            return None
    condition = _CELL_CHECK
    candidates = [
        row for row in assumptions
        if row.get("impact") in ("low", "medium") and row.get("status") == "to_verify"
        and (
            (row.get("scope") == "global" and row.get("basis") in _INFERRED_BASES)
            # A card-specific premise may be a modeling requirement. Only
            # split it if the sole proposer explicitly marked it unspecified.
            or (len(plans) == 1 and plans[0].get("id") and row.get("scope") == plans[0]["id"]
                and row.get("basis") == "题面未明确说明")
        )
        and re.fullmatch(
            r"(?:原始)?数据(?:中)?无缺失值?[或和及、](?:异常值|离群值)",
            "".join(str(row.get("text")).split()).rstrip("。"),
        )
    ]
    if len(candidates) != 1 or any(row["text"] == condition for row in assumptions):
        return None
    claim = candidates[0]
    statement = claim["text"].rstrip("。")
    if not any(
        isinstance(text, str) and text.rstrip("。") in (
            statement, statement + "（若存在需在后续处理中说明）",
            statement + "（未明确说明时默认不添加异常处理前提）",
        ) for text in initial
    ):
        return None
    warning = (
        f"初步假设「{claim['text']}」缺少离群和缺失编码判据。"
        "逐格核对空白也不能排除特殊编码、漏采和极端观测对结果的影响。"
    )
    cards = [{**card, "risks": [*card["risks"], warning]} for card in plans]
    rows = [
        {**row, "text": condition, "basis": "按原表逐格核验，其他风险另列"}
        if row is claim else dict(row) for row in assumptions
    ]
    note = (
        f"假设 {claim['id']} 原依据为「{claim['basis']}」。"
        "题面未给数据质量保证，空白逐格核对，原文与未核实的风险保留在各方案中。"
    )
    return cards, rows, note


def inferred_input_claims(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    analysis: Mapping[str, Any], assumptions: Sequence[dict[str, Any]],
    *, textual_identifier: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """An initial analysis is not a measurement or a user confirmation.

    Reopen only the copied premise. Keep its ID, wording, impact and scope so
    the selected plan's reviewer can still address it and report any gap.
    """
    rows = list(assumptions)
    warnings: list[str] = []
    source = _reviewed_input(goal, preparation, decisions)
    initial = analysis.get("key_assumptions")
    if not source or not isinstance(initial, list) or _ALTERNATIVE.search(goal):
        return rows, warnings
    filename, method, spec = source
    field = re.escape(spec["fields"][0])
    label = identifier_subject(goal, spec["fields"][0])
    subject = daily_subject(goal, spec["fields"][1]) if method == calc.rolling else ""
    # Do not turn a precondition for min-max scaling into a guarantee from
    # the user. Both phrasings must map to the same two-column observation.
    def range_premise(text: str) -> bool:
        return (method == calc.weighted_ranks
                and Calculation.input_observation(method, spec, filename, text) == "varying")

    # A formalizer may drop a trailing reporting reminder. Preserve the
    # full analysis for review and recognize only this non-factual suffix.
    known = set()
    inferred_range = False
    inferred_times: set[str] = set()
    for raw in initial:
        if isinstance(raw, str):
            normalized = "".join(raw.split()).rstrip("。")
            known.add(normalized)
            known.add(normalized.removesuffix("（若存在需在后续处理中说明）"))
            if method == calc.rolling:
                known.add(normalized.removeprefix(filename + "中"))
            elif range_premise(raw):
                inferred_range = True
            elif method == calc.fifo and not _TIME_PRECISION.search(goal):
                kind = Calculation.input_observation(method, spec, filename, raw)
                if kind.endswith(("_integer", "_number")) or kind == "nonnegative":
                    inferred_times.add(kind)
    for index, item in enumerate(rows):
        text = item.get("text")
        if (item.get("status") not in ("confirmed", "to_verify", "critical")
                or not isinstance(text, str) or not text.strip()
                or text in goal or item.get("basis") not in (
                    _PROFILE_BASES if item.get("status") == "confirmed" else _INFERRED_BASES
                )):
            continue
        claim = "".join(text.split()).rstrip("。")
        copied_range = inferred_range and range_premise(text)
        observed = Calculation.input_observation(
            method, spec, filename, text, id_subject=label, response_subject=subject,
        )
        # The formalizer can omit the unit, or switch between 字段 and 列.
        # Only the same column, sign and precision represent the same premise.
        copied_time = observed in inferred_times
        if (claim not in known and not copied_range and not copied_time) or claim in "".join(
            goal.split()
        ):
            continue
        if copied_time:
            reason = "计时单位不能证明数值范围或整数精度，待按原始记录核对"
        elif copied_range:
            if re.search(r"极差(?!标准化)|非零|常量|恒定|保证|已确认|已知", goal):
                continue
            reason = "标准化的计算前提，两列极差须按原表分别核对"
        elif (method == calc.majority and not _GROUP_REQUIREMENT.search(goal)
                and (role := _group_inference(text, spec, filename))):
            reason = {
                "independence": "按组计票不能证明统计独立",
                "adjacency": "整组留出不要求同组记录相邻，需核对原始行序",
                "tally_quality": "计数非空不能排除异常或漏采",
            }.get(role, "整组留出不保证每行组号唯一")
        elif method == calc.weighted_ranks and _inferred_roster(goal, label, claim):
            reason = "初步推断，现有记录不能证明名单无遗漏"
        elif (textual_identifier and method == calc.weighted_ranks and not spec.get("integer_id")
                and re.fullmatch(
                    rf"(?:(?:{re.escape(filename)}(?:文件)?|原表|数据)中)?{field}(?:字段|列|编号)?"
                    r"(?:唯一且)?(?:为|是)(?:非负)?整数(?:编号)?(?:且唯一)?", claim,
                )):
            reason = "原表编号含字母，整数前提与原件不符"
        elif (not re.search(r"异常|离群|极端|剔除|阈值|outlier|anomal", goal, re.I)
              and re.fullmatch(
                  r"(?:(?:原始|原表|所有路段|全部路段)?数据(?:中|完整且有效[，,])?"
                  r"|(?:所有|全部)旅客均能被服务[，,]|(?:所有|全部)字段(?:均|都)?)"
                  r"(?:无|没有|不存在)(?:缺失值?[或和及、])?(?:异常值|离群值|异常数据)"
                  r"(?:[或和及、]缺失值?)?"
                  r"(?:（如负数、非数字）|[，,](?:所有|全部)字段均有效)?", claim,
              )):
            reason = "初步推断，题面未保证数据无异常"
        elif item["status"] == "confirmed" and observed in {
            "unique", "integer_ids", "numeric_columns", "nonnegative_counts", "varying",
            "numeric_fields", "numeric_measures", "positive_capacity", "positive_fields",
            "capacity_floor", "daily_values", "training",
            "seen", "seen_in_test", "populated", "testing", "partition", "numeric_varying",
            "daily", "daily_counts", "history", "prediction_history", "training_window",
            "test_lags", "test_values", "available_history",
        }:
            reason = "初步推断，尚无原表实测依据"
        else:
            continue
        # Correct a false attribution even when the premise was already
        # scheduled for verification. Never relax a critical requirement.
        status = "to_verify" if item["status"] == "confirmed" else item["status"]
        rows[index] = {**item, "status": status, "basis": reason}
        warnings.append(
            f"假设 {item['id']} 原依据为「{item['basis']}」。{reason}，保留原文待检验。"
        )
    return rows, warnings


def calculation_views(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
) -> dict[str, str]:
    """For a closed algorithm, vary the design review without changing the problem.

    Advisory only. No candidate, assumption or approval is created here. A
    second method explicitly requested by the user must not be crowded out.
    """
    if _ALTERNATIVE.search(goal):
        return {}
    source = _reviewed_input(goal, preparation, decisions)
    if not source:
        return {}
    _, method, spec = source
    if method == calc.fifo:
        key, arrival, service = spec["fields"]
        mechanism = (
            f"按到达时间 {arrival}、编号 {key} 顺次处理。用离散事件递推每台可用时刻。"
            f"开始时刻取到达与最早可用时刻的较大值，加 {service} 得到新可用时刻。"
        )
        data = "两种配置重放同一批到达与耗时记录。说明逐人配对和平均等待的分母，不拟合分布。"
        operations = "按可用时刻、台号维护小根堆，每种配置重新初始化。验证同刻选台，不另优化台数。"
    elif method == calc.pair_gain:
        key, flow, capacity, miles = spec["fields"]
        mechanism = f"在 {flow} 给定时推导 {capacity} 增加一单位前后的负荷差，按题意穷举组合。"
        data = f"按 {key} 枚举不同的无序对，核对输入、收益、{miles} 合计及并列时的顺序。"
        operations = (
            f"穷举满足总里程不超过 {spec['budget']} 英里的不同组合，先最大化总收益，"
            "再最小化总里程，最后按编号字典序破同分。不改成加权目标。"
        )
    elif method == calc.rolling:
        mechanism = f"用昨日观测与前 {spec['window']} 日均值作逐日一步预测，解释两者对变化的响应。"
        data = f"核对日期连续性、首个预测日的历史窗口和最后 {spec['size']} 天的两组绝对误差。"
        operations = "按时间顺序先预测再读当日实测值更新窗口，明确两个方法使用相同的测试期。"
    elif method == calc.weighted_ranks:
        mechanism = "说明极差标准化、两项给定权重和交换权重后综合得分的含义，不引入额外指标。"
        data = "先核对原始两列的极差和编号，再计算两套得分，区分成员重合与名次相同。"
        operations = f"按两组得分分别排序，同分按编号升序，求两次前 {spec['top']} 名的集合交集。"
    elif method == calc.majority and "这些规则" in goal:
        group, feature, label = spec["fields"]
        mechanism = f"在训练集比较 {label} 全局多数与按 {feature} 分别计票的规则，写清平票处理。"
        data = f"按 {group} 整组留出并核对 {feature} 覆盖。两条规则在同一测试集逐条评分。"
        operations = "按题面确定训练集和测试集，分别累计两种命中数，按真实类别为行核对分组矩阵。"
    else:
        return {}
    lead = "题面已指定完整算法。提案覆盖全部指定计算，只从本视角补足实现与复核细节。"
    return {"mechanism": lead + mechanism, "data_driven": lead + data,
            "operations_research": lead + operations}


def fixed_vote_comparison(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    plans: Sequence[Mapping[str, Any]],
) -> VoteComparison | None:
    """Only for one explicitly prescribed comparison before G1."""
    if (not plans or len(plans) > 2 or plans[0].get("language") != "python"
            or _ALTERNATIVE.search(goal)
            or not re.search(r"(?:^|[。；])\s*(?:只用|仅用|仅使用)这些规则[。；]", goal)):
        return None
    source = _reviewed_input(goal, preparation, decisions)
    if not source or source[1] != calc.majority or not source[2].get("binary_feature"):
        return None
    name, _, spec = source
    group, feature, target = spec["fields"]
    baseline, conditional, _ = spec["metrics"]
    comparison = VoteComparison(group, feature, target, spec["groups"], baseline, conditional, name)
    return comparison if len(plans) == 1 or comparison.repeated_comparison(plans) else None


def ranking_input_risk(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    plans: Sequence[Mapping[str, Any]], assumptions: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Keep an unmeasured profile caveat on the card, before approval only.

    A prescribed min-max ranking uses every row, including extreme values.
    A profile without an outlier criterion cannot certify it free of outliers.
    Only separate a low/medium restatement already recorded as a risk.
    """
    if (len(plans) != 1 or _ALTERNATIVE.search(goal) or re.search(
        r"异常|离群|极端|剔除|阈值|稳健|缩尾|截尾|影响点|outlier|anomal", goal, re.I,
    )):
        return None
    card = plans[0]
    risks = card.get("risks")
    computation = str(card.get("approach")) + str(card.get("steps"))
    if (card.get("language") != "python" or not isinstance(risks, list)
            or "极差标准化" not in computation or "交换" not in computation
            or re.search(r"异常|离群|极端|剔除|缩尾|插补|截尾|去噪|修正|阈值", computation)
            or not any(re.search(
                r"(?:异常|离群)值可能影响标准化|"
                r"未指定(?:异常|离群)值判断标准[，,]极端值可能影响结果", str(r),
            ) for r in risks)):
        return None
    source = _reviewed_input(goal, preparation, decisions)
    if not source or source[1] != calc.weighted_ranks:
        return None
    filename, _, spec = source
    _, x, y = spec["fields"]
    condition = f"{x} 和 {y} 均为有效数值。"
    subject = rf"(?:{re.escape(filename)}|{re.escape(x)}[和与、]{re.escape(y)}(?:两列|列))"
    claims = [
        a for a in assumptions
        if a.get("scope") == card["id"] and a.get("status") == "to_verify"
        and a.get("basis") in ("数据画像", "题面未指定离群值判断标准", "题面未指定异常值判断标准")
        and a.get("impact") in ("medium", "low")
        and re.fullmatch(
            rf"{subject}中(?:未见|无)明显(?:异常|离群)值影响标准化结果。?",
            "".join(str(a.get("text")).split()),
        )
    ]
    if len(claims) != 1 or len(condition) > 40 or any(
        row.get("text") == condition for row in assumptions
    ):
        return None
    warning = f"初步假设「{claims[0]['text']}」缺少离群判据，不能排除极端观测影响标准化。"
    revised = [
        {**row, "text": condition, "basis": "核对两项原始指标，离群风险仍未排除"}
        if row is claims[0] else dict(row) for row in assumptions
    ]
    return [{**card, "risks": [*risks, warning]}], revised


def daily_prediction_checks(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    plans: Sequence[Mapping[str, Any]], assumptions: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Make generated algorithm descriptions testable before the plan is approved.

    A matching column is evidence about the delivered values. It cannot prove
    how the program obtained them. Keep that separate code-review obligation.
    """
    if (len(plans) != 1 or plans[0].get("language") != "python" or not plans[0].get("id")
            or _SCREENING.search(goal) or _ALTERNATIVE.search(goal)):
        return assumptions, []
    candidates = [a for a in assumptions if a.get("scope") == plans[0]["id"]
                  and a.get("basis") == "方案卡" and a.get("status") == "to_verify"
                  and isinstance(a.get("text"), str)]
    if not candidates:
        return assumptions, []
    source = _reviewed_input(goal, preparation, decisions)
    if not source or source[1] != calc.rolling:
        return assumptions, []
    window = source[2]["window"]
    scope = "".join((str(plans[0].get("approach")) + str(plans[0].get("steps"))).split())
    if (not re.search(rf"{window}[日天]均值", scope) or "昨日" not in scope
            or re.search(r"加权|剔除|插值|平滑|去噪|修正|修补|替代|滑动中位", scope)):
        return assumptions, []
    checks = {
        f"{window}日均值预测方法使用测试日前{window}天的实际值计算平均值":
            f"测试期逐日均值预测与此前{window}天实测均值按交付精度一致。",
        "昨日值预测方法使用当日之前最近的实际值":
            "测试期逐日昨日值预测与前一天实测值按交付精度一致。",
    }
    rows, notes = list(assumptions), []
    for original, check in checks.items():
        matches = [
            a for a in candidates if "".join(a["text"].split()).removesuffix("。") == original
        ]
        if len(matches) != 1 or any(r.get("text") == check for r in rows):
            continue
        row = matches[0]
        rows[rows.index(row)] = {**row, "text": check, "basis": "方案卡，按原表逐日复算"}
        notes.append(f"「{row['text']}」按交付精度逐日核对预测值。取数范围仍须独立审查代码。")
    return rows, notes


def daily_input_risk(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    plans: Sequence[Mapping[str, Any]], analysis: Mapping[str, Any],
    assumptions: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]] | None:
    """Separate a generated outlier assurance from a daily input check before approval.

    A complete series is needed to evaluate both lags. Freedom from outliers
    is neither required nor implied by it. Keep the original concern on every
    card and the original analysis in the trace. Never reinterpret a user
    requirement, a critical premise, or a study of outliers.
    """
    if not plans or _SCREENING.search(goal) or _STABILITY_STUDY.search(goal):
        return None
    originals = analysis.get("key_assumptions")
    if not isinstance(originals, list):
        return None
    blanket = r"(?:原始)?数据无缺失值(?:或|和)异常值(?:[，,]可直接用于建模)?[。]?"
    claims = [
        a for a in assumptions
        if a.get("scope") == "global" and a.get("status") == "to_verify"
        and a.get("basis") in ("题面要求", "题面", "数据画像", "简化需要")
        and isinstance(a.get("text"), str) and a["text"] in originals
        and re.fullmatch(blanket, a["text"])
    ]
    if len(claims) > 1:
        return None
    for card in plans:
        scope = str(card.get("approach")) + str(card.get("steps"))
        if (card.get("language") != "python" or not isinstance(card.get("risks"), list)
                or "昨日" not in scope or "均值" not in scope
                or re.search(r"异常|离群|极端|去噪|剔除|修正|插补|插值|平滑处理", scope)):
            return None
    source = _reviewed_input(goal, preparation, decisions)
    if not source or source[1] != calc.rolling:
        return None
    _, response = source[2]["fields"]
    condition = f"原表日期逐日连续且无重复，{response} 逐日为有效数值。"
    if not claims:
        # The proposer can narrow the analysis note to one response on the
        # held-out days. Preserve that scope, and require an explicit plan
        # risk as well as the original note before separating the two claims.
        if (len(plans) != 1 or not plans[0].get("id")
                or _ALTERNATIVE.search(goal)
                or re.search(
                    r"离群|极端|去除|筛查|阈值|缩尾|截尾|补全|稳定|敏感|鲁棒|扰动|稳健|outlier|imput",
                    str(plans[0].get("steps")) + str(plans[0].get("approach")), re.I,
                )
                or not any(isinstance(t, str) and re.fullmatch(blanket, t) for t in originals)
                or not any(re.search(r"(?:极端|离群|异常)值可能(?:显著)?影响", str(r))
                           for r in plans[0]["risks"])):
            return None
        generated = [
            a for a in assumptions if a.get("scope") == plans[0]["id"]
            and a.get("status") == "to_verify" and isinstance(a.get("text"), str)
        ]
        scoped = [
            a for a in generated if a.get("basis") == "问题分析"
            and re.fullmatch(
                rf"{re.escape(response)}(?:列|字段)?在测试(?:集|期)(?:内|中)?无缺失值(?:或|和)异常值。?",
                "".join(a["text"].split()),
            )
        ]
        if scoped:
            condition = f"测试期内日期逐日连续且无重复，{response} 逐日为有效数值。"
        # Sometimes the formalizer reverses the sign of a card's risk and
        # presents it as an assumption. Require an exact match on both the
        # effect and window. Never claim that a numeric scan tested stability.
        window = source[2]["window"]
        effect = rf"影响{window}[日天]均值(?:的)?稳定性"
        reversed_risk = [
            a for a in generated if a.get("basis") == "风险提示"
            and a.get("impact") in ("low", "medium")
            and re.fullmatch(
                rf"数据中未出现(?:显著)?(?:异常|离群|极端)值{effect}。?",
                "".join(a["text"].split()),
            )
            and any(re.fullmatch(
                rf"(?:极端|离群|异常)值可能(?:显著)?{effect}。?", "".join(str(r).split()),
            ) for r in plans[0]["risks"])
        ]
        # A copied assurance may be attached to a split. Preserve both counts
        # only if they agree with the reviewed table AND the proposed steps.
        table = adopted_table(preparation, decisions)
        n_rows = table.get("rows") if table else None
        combined = []
        if type(n_rows) is int and (split := daily_partition_statement(source[2], n_rows)):
            size = source[2]["size"]
            train = n_rows - size
            steps = "".join(str(plans[0].get("steps")).split())
            if re.search(rf"训练集[（(]前{train}天[）)]与测试集[（(]最后{size}天[）)]", steps):
                combined = [
                    a for a in assumptions if a.get("scope") == "global"
                    and a.get("basis") == "问题分析" and a.get("status") == "to_verify"
                    and a.get("impact") in ("low", "medium")
                    and re.fullmatch(
                        rf"训练集为前{train}天[，,]测试集为最后{size}天[，,]{blanket}",
                        "".join(str(a.get("text")).split()),
                    )
                ]
                if combined:
                    condition = split
        claims = scoped + reversed_risk + combined
    if (len(claims) != 1 or len(condition) > 40
            or any(row.get("text") == condition for row in assumptions)):
        return None
    warning = (f"初步假设「{claims[0]['text']}」缺少离群判据，"
               "不能排除极端观测对误差的影响。")
    cards = [{**card, "risks": [*card["risks"], warning]} for card in plans]
    rows = [
        {**a, "text": condition, "basis": "逐日预测的输入要求，离群风险另列"}
        if a is claims[0] else dict(a)
        for a in assumptions
    ]
    return cards, rows
