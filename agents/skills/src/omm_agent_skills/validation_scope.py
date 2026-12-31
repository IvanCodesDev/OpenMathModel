"""Select review questions from explicit task requirements, never verdicts or cutoffs."""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Any


@dataclass(frozen=True)
class ReviewQuestion:
    key: str
    signals: tuple[str, ...]
    question: str


_QUESTIONS = (
    ReviewQuestion(
        "temporal", ("预测", "时序|时间序列|逐日|每日|滚动|一步|未来|滞后"),
        "逐个预测时点核对特征、拟合和调参所用数据的截止时间。"
        "区分一步滚动与多步外推，基线和模型使用相同预测时点和误差口径。",
    ),
    ReviewQuestion(
        "classification", ("分类|分类器|混淆矩阵", "训练|测试|交叉验证|验证集"),
        "核对划分单位与类别编码，检查标签泄漏。若要求整组留出，先在不重复的组标识上"
        "选组，再取组内全部记录，不能直接截取末尾若干行。验证训练组与测试组无交集，"
        "分别报告组数与实际测试行数。按题面规定的测试样本复算指标，核对混淆矩阵方向与总数。",
    ),
    ReviewQuestion(
        "feasibility", ("优化|求解|最优", "约束|可行|预算|目标函数|多目标|双目标"),
        "将候选解代回各约束和目标函数，分别核对可行性、目标方向及优先次序。"
        "除非有证明或完整搜索记录，不把可行解称为全局最优。",
    ),
    ReviewQuestion(
        "ranking", ("综合评价|综合得分|加权得分|多指标评价", "权重|加权|排名|排序"),
        "核对评价对象、指标方向、归一化分母、权重和并列规则。"
        "题面要求权重扰动时，保持评价对象不变，按指定场景重新排名。",
    ),
    ReviewQuestion(
        "dynamics", ("模拟|仿真|机理|动力学", "排队|服务台|演化|状态转移|微分方程|守恒"),
        "从初值复核状态更新、单位、边界与时间顺序。"
        "对照模型约束检查轨迹，区分实测输入和情景假设。",
    ),
)
_NEGATED = re.compile(r"无需|不必|不做|不要求|不进行|不涉及|禁止|不得|不采用|不要|示例|例如")


def review_questions(goal: str) -> tuple[ReviewQuestion, ...]:
    """Allow several requested dimensions. Never select a method from an attachment."""
    clauses = [s for s in re.split(r"[。；，,！？;\n]", goal) if not _NEGATED.search(s)]
    return tuple(
        item for item in _QUESTIONS
        if all(any(re.search(signal, s) for s in clauses) for signal in item.signals)
    )


def review_guidance(goal: str) -> str:
    questions = review_questions(goal)
    if not questions:
        return ""
    rolling = ""
    if past_only_forecast(goal) and "一步" in goal and re.search(r"均值|移动平均|滚动", goal):
        rolling = (
            "\n- 一步滚动预测从训练末尾取足历史，每次先预测再加入本期实际值。"
            "逐项核对首期和窗口跨过训练边界时的取值。误差和导出表共用同一组预测。"
        )
    return (
        "\n按题面及所选方案核对下列事项。仅检查适用部分，不增加硬性阈值。"
        "区分已测失败、证据不足和不适用，保留原指标名与实测结果。\n"
        + "\n".join("- " + item.question for item in questions)
        + rolling
    )


def preparation_guidance(goal: str) -> str:
    questions = review_questions(goal)
    if not questions:
        return ""
    note = (
        "\n本阶段核对输入、字段、样本范围与实际变换。区分实测问题和备用处理方案。"
        "未发现空值时无需执行插补，不得为了实现备用策略而改动有效观测。"
        "若题面要求在准备阶段交付划分或处理结果，仍须逐项核对。"
    )
    if any(item.key in ("temporal", "classification") for item in questions):
        note += (
            "已实施的划分、填补与变换须检查数据泄漏。若仅保留原始观测，"
            "训练与测试划分、特征使用时点及预测误差在实验阶段核对，"
            "不以清洗阶段尚未运行预测作为阻断依据。"
        )
    if (shared_computation(goal) and "保留全部记录" in goal and "results.csv" in goal
            and not re.search(r"清洗阶段|准备阶段|清洗后输出|清洗结果|预处理阶段", goal)):
        note += (
            "本轮只交付保留完整字段和记录的清洗表。results.csv 是实验交付物，"
            "留到实验阶段计算，勿在 cleaned/ 下提前生成同名汇总或混淆矩阵。"
        )
    return note


_DURATION = re.compile(
    r"(?<![A-Za-z0-9_])([A-Za-z][A-Za-z0-9_]{0,63})\s*(?:为|是|表示|单位为)"
    r"[^，。；、,;\n]{0,18}?(毫秒|秒|分钟|小时)(?:数)?(?=[，。；、,;\s]|$)"
)


def planning_requirements(goal: str) -> str:
    """Keep explicit constraints lost when analysis is compressed into a single step."""
    if len(goal) > 3000:
        return ""
    if additional_study(goal):
        return (
            "\n用户原始要求：" + goal
            + "\n请逐项区分题面要求的分析和只需说明的局限。明确要求的补充检验应写入方案和验收条件，"
            "缺少材料时标明缺口，不能由现有表格的复算一致代替。"
        )
    if not (shared_computation(goal) or _DURATION.search(goal)):
        return ""
    scope = ""
    if "保留全部记录" in goal and shared_computation(goal):
        scope = (
            "\n若题面指定了完整算法，先区分计算定义与经验假设。题面给定的排序、"
            "划分、权重和公式属于本题规则，按原意列出。保留确实影响结论的待验假设，"
            "逐项说明如何验证及缺少什么数据。不要为凑数量而假设推广到其他样本、"
            "预测优于基线、模型与现实完全一致。遇到用户要求的现实推断，保留其验证要求。"
            "数据前提请写清字段名和检查条件，如“编号字段唯一”“日期逐日连续”。"
            "方案的潜在失效条件列入 risks。未研究的其他方法或其他样本只作为适用范围说明，"
            "不要将是否能外推与本批记录的计算是否正确合并为一个假设。"
        )
    return (
        "\n用户原始要求：" + goal
        + "\n保留题面指定的字段、指标名、单位和边界条件。逐行结果与汇总指标分别命名，"
        "汇总指标沿用题面给定的名称。若换算单位，写明原单位、目标单位和换算公式。"
        + scope
    )


def input_unit_problems(goal: str, symbols: Any) -> list[str]:
    """Check only explicitly named input parameters, never infer a derived quantity's unit."""
    if not isinstance(symbols, list) or re.search(r"换算|转换|折算|例如|假设单位", goal):
        return []
    declared: dict[str, set[str]] = {}
    for field, unit in _DURATION.findall(goal):
        declared.setdefault(field, set()).add(unit)
    aliases = {"ms": "毫秒", "s": "秒", "min": "分钟", "h": "小时"}
    problems = []
    for row in symbols:
        if not isinstance(row, dict) or row.get("kind") != "parameter":
            continue
        symbol = str(row.get("symbol", "")).strip()
        field = symbol if symbol in declared else re.sub(r"_(?:[ijt]|\{[ijt]\})$", "", symbol)
        units = declared.get(field, set())
        raw = str(row.get("unit", "")).strip()
        actual = aliases.get(raw, raw)
        if (len(units) == 1 and actual in aliases.values() and actual not in units
                and not re.search(r"转换|换算|折算", str(row.get("definition")))):
            problems.append(
                f"题面给出的输入 {field} 单位为{next(iter(units))}，符号表却写成{actual}。"
                "保留原始单位并核对相关量。若有转换，应在定义中给出换算关系。"
            )
    return problems


def _output_files(goal: str) -> tuple[str, str] | None:
    """Return the pair only for a named sole input and a distinct requested export."""
    source = re.search(r"仅使用\s*([\w.-]+\.csv)(?=[，。；,\s]|$)", goal, re.I)
    result = re.search(r"(?:结果表|写入|写出|导出|输出|写)\s*([\w.-]+\.csv)", goal, re.I)
    if (not source or not result or source[1].casefold() == result[1].casefold()
            or re.search(r"已有|现有|提供的|已包含|已生成|已给出|原结果表|已上传", goal)
            or not shared_computation(goal)):
        return None
    return source[1], result[1]


def output_requirements(goal: str, assumptions: list[str]) -> list[str]:
    """Do not carry an invented precomputed deliverable into data preparation."""
    files = _output_files(goal)
    if not files:
        return assumptions
    source, target = files
    precomputed = re.compile(
        rf"^\s*{re.escape(target)}\s*(?:中|文件中)?(?:已包含|已有|已给出|已存有)"
        r"[^。，,；;\n]{1,45}[，,]\s*仅需(?:复核|验证|检查)(?:与验证|与复核)?[。.]?\s*$",
    )
    supplied = re.compile(
        rf"{re.escape(target)}中的?([^。，,；;\n]{{1,40}})(?:为|是)题面(?:所给|给出)的?标准计算结果。?"
    )
    instruction = "".join(goal.split())

    def already_provided(item: str) -> bool:
        if precomputed.fullmatch(item):
            return True
        # Only correct the deliverable explicitly requested by this task.
        claim = supplied.fullmatch("".join(item.split()))
        return bool(claim and claim[1] in instruction and claim[0].rstrip("。") not in instruction)

    return [
        f"{target} 为待生成的结果表，须由 {source} 计算并复核。"
        if isinstance(item, str) and already_provided(item) else item
        for item in assumptions
    ]


def _reversed_weights(goal: str, claim: str, weights: tuple[Decimal, Decimal]) -> bool:
    """Compare explicit field assignments, never infer the scheme from the two numbers."""
    if weights[0] == weights[1] or goal.count("极差标准化") != 1:
        return False
    key = r"[a-zA-Z][a-zA-Z0-9_]{0,39}"
    fields = re.findall(
        rf"(?<![a-zA-Z0-9_])({key})\s*(?:和|与|、)\s*({key})\s*(?:分别)?(?:为|是)"
        r"[^。，；,;]{1,48}[，。；,;]\s*(?:两项|两列)?(?:分别)?(?:按全体)?极差标准化", goal,
    )
    if len(fields) != 1 or fields[0][0] == fields[0][1]:
        return False
    text = "".join(claim.split()).rstrip("。")
    parts = re.fullmatch(
        r"(主方案|原方案|交换(?:两项)?权重后|敏感性方案)(?:中)?[，,：:]?(.+)", text,
    )
    if not parts:
        return False
    x, y = fields[0]
    first, second = weights if parts[1] in ("主方案", "原方案") else weights[::-1]
    decimal = r"(0\.\d{1,12})"
    field = rf"({x}|{y})"
    assignment = rf"{field}(?:项|的)?权重(?:为|是|=)?{decimal}"
    if match := re.fullmatch(rf"{assignment}[，,、]{assignment}", parts[2]):
        observed = {match[1]: Decimal(match[2]), match[3]: Decimal(match[4])}
    elif match := re.fullmatch(
        rf"{field}(?:和|与|、){field}(?:两项|的)?权重分别(?:为|是)?"
        rf"{decimal}(?:和|与|、|，|,){decimal}", parts[2],
    ):
        observed = {match[1]: Decimal(match[3]), match[2]: Decimal(match[4])}
    else:
        return False
    return observed == {x: second, y: first}


def formalization_problems(goal: str, value: dict[str, Any]) -> list[str]:
    """Give the formalizer a chance to repair transcription errors before approval."""
    problems = input_unit_problems(goal, value.get("symbols"))
    weights = re.search(r"按\s*(0\.\d{1,8})\s*和\s*(0\.\d{1,8})\s*加权", goal)
    if not weights or "交换" not in goal or "权重" not in goal or not _output_files(goal):
        return problems
    expected = (Decimal(weights[1]), Decimal(weights[2]))
    if sum(expected) != 1 or len(re.findall(r"0\.\d+", goal)) != 2:
        return problems
    for item in value.get("assumptions") or ():
        if not isinstance(item, dict) or item.get("status") != "confirmed":
            continue
        claim = str(item.get("text") or "")
        if "权重" not in claim or re.search(r"误差|扰动|例如|范围|假设|可变|波动|增减", claim):
            continue
        actual = re.findall(r"(?<![\d.])0\.\d{1,12}(?!\d)", claim)
        if len(actual) == 2 and (
            sorted(map(Decimal, actual)) != sorted(expected)
            or _reversed_weights(goal, claim, expected)
        ):
            problems.append(
                f"假设「{claim[:85]}」与题面权重 {weights[1]}、{weights[2]} 不符。"
                "交换权重只交换对应指标，核对两套数值及顺序。"
            )
    return problems


def _exports(goal: str) -> list[str]:
    return [
        before or after for before, after in re.findall(
            r"(?:结果表|写入|写出|导出|输出|写)\s*([\w./-]+\.csv)"
            r"|(?<![\w./-])([\w./-]+\.csv)\s*列出", goal, re.I,
        )
    ]


_ADDITIONAL_STUDY = re.compile(
    r"交叉验证|置信区间|显著性检验|统计推断|消融实验|压力测试|外部验证|样本外检验|"
    r"(?:验证|检验|评估|比较|测量|分析|测试|报告|量化|证明|考察|评价|研究|检查|开展|进行|完成)"
    r"[^。；;！？\n]{0,30}(?:泛化(?:能力|性能|性)?|外推(?:能力|性能)?|稳定性|稳健性|鲁棒性|"
    r"跨(?:样本|数据集)|离群(?:值|点)?|异常(?:值|点)|极端(?:值|观测)|显著性|分布差异|因果效应)|"
    r"(?:其他|另一|不同|外部|独立|新增)数据集[^。；;！？\n]{0,24}(?:验证|测试|评估|复核|检验)|"
    r"(?:离群值?|异常[值点]|极端(?:值|观测))(?:的)?(?:筛查|排查|检测|识别|检验|影响分析)|"
    r"(?:稳健性|稳定性|泛化能力|鲁棒性)(?:的)?(?:验证|检验|测试|分析|评估)|"
    r"\b(?:cross[- ]validation|external validation|out[- ]of[- ]sample (?:test|evaluation)|"
    r"outlier (?:screening|detection)|robustness (?:test|check)|confidence intervals?)\b",
    re.I,
)


_RESAMPLING = re.compile(
    r"(?:留一(?:法|验证|检验|交叉)|逐折|每折|第?[二三四五六七八九十两\dKk]+\s*折"
    r"(?:划分|训练|验证|检验|测试|评估|对照)|自助法|重(?:复)?抽样|重复(?:评估|划分|试验|模拟)|"
    r"置换检验|随机化检验|置信限|置信水平)|"
    r"(?<![a-z0-9_])(?:bootstrap(?:ping)?|jackknife|resampling|loocv|"
    r"leave[ -]one[ -]out|(?:k|\d+)[ -]?fold|permutation test)(?![a-z0-9_])",
    re.I,
)
_OTHER_RESULT = re.compile(
    r"(?:精确率|召回率|查全率|查准率|受试者工作特征|混淆矩阵的?归一化|"
    r"方差|标准差|标准误|不确定度|公平性|偏差分析|对照实验|可行性评估|"
    r"分布与总体比较|总体(?:中的?|分布|代表性|推断))|"
    r"(?<![a-z0-9_])(?:auc|roc|rmse|mape|mse|mcc|f1[ -]?(?:score|分数|得分|值)|"
    r"fairness|recall|precision|standard deviation)(?![a-z0-9_])|"
    r"(?:计算|报告|分析|给出|求取|求|评估|核对|检查|判断|验证|核实|比较|检验|要求|预测|找出)"
    r"[^。；;！？\n]{0,32}(?:漏采|漏记|漏报|未知组|分组偏差|预测偏差|可扩建|现场|"
    r"每(?:个|一)?组的?(?:预测|性能|得分|准确率)|其他指标|(?<![a-z0-9_])f1(?![a-z0-9_]))|"
    r"(?:另(?:外|需|加|算)|额外|附加|再做|多给)[^。；;！？\n]{0,16}"
    r"(?:结果|对照|实验|试验|分析|验证|检验|指标|表格|预测|计算)",
    re.I,
)


def additional_study(requirements: str) -> bool:
    """An extra analysis may be required even if the task names just one CSV.

    Ambiguous requests keep the general planner and writer. Merely describing
    limitations, or swapping two prescribed weights, needs no extra study.
    """
    return any(rule.search(requirements) for rule in (
        _ADDITIONAL_STUDY, _RESAMPLING, _OTHER_RESULT,
    ))


def shared_computation(goal: str) -> bool:
    """Only advise on one explicitly shared output, not an arbitrary multipart problem."""
    if additional_study(goal) or re.search(
        r"第\s*[一二三四五六七八九十0-9]+\s*问|(?:问题|任务|子题)\s*[一二三四五六七八九十0-9]"
        r"|分别作答|独立(?:建模|求解|作答)|多问|[（(][1-9一二三四五六七八九十][）)]"
        r"|(?:^|[\s。；;])[1-9]\d*(?:[.、](?!\d)|[)）])|(?:question|task|part)\s*\d", goal, re.I,
    ):
        return False
    return bool(
        len(review_questions(goal)) == 1
        and len(re.findall(r"(?<![\w./-])[\w./-]+\.csv\b", goal, re.I)) == 2
        and len(_exports(goal)) == 1
    )


def past_only_forecast(goal: str) -> bool:
    return any(q.key == "temporal" for q in review_questions(goal)) and bool(re.search(
        r"只能用.{0,24}之前|不得(?:使)?用(?:当天|当日|当前)|仅使用.{0,24}历史", goal,
    ))


def _forecast_score(
    question: str, steps: list[dict[str, Any]], prediction: dict[str, Any], score: str,
) -> bool:
    """Resolve an implicit scoring population only from its actual split dependency."""
    match = re.fullmatch(
        r"(?:分别)?(?:计算(?:并比较)?|汇总|报告|给出)两种(?:方法|模型)"
        r"(?P<scope>(?:在)?测试集(?:上)?)?的?"
        r"(?:平均绝对误差(?:MAE|（MAE）|\(MAE\))?|MAE)"
        r"(?:[，,](?P<precision>保留[一二三四五六七八九十1-9]位小数))?。?",
        "".join(score.split()), re.I,
    )
    if not match:
        return False
    if match["precision"] and re.findall(r"保留[^。；，,]{1,4}位小数", question) != [
        match["precision"],
    ]:
        return False
    if match["scope"]:
        return True
    # "Compare both MAEs" alone could also refer to in-sample errors.
    # Require the declared holdout, not just a split somewhere in the DAG.
    deps = prediction["depends_on"]
    if (len(deps) != 1 or "测试集平均绝对误差" not in question
            or re.search(r"训练集|验证集|样本内|全样本", question)):
        return False
    sizes = re.findall(r"最后([1-9]\d{0,4})天为测试集", question)
    if len(sizes) != 1:
        return False
    split = next(row for row in steps if row["id"] == deps[0])
    return re.fullmatch(
        r"划分(?:训练集[与和、])?测试集[，,]"
        rf"(?:测试集为最后{sizes[0]}天|(?:以)?最后{sizes[0]}天为测试集)。?",
        "".join(split["text"].split()),
    ) is not None


def _forecast_readout(goal: str, steps: list[dict[str, Any]]) -> bool:
    """Both predictions can come from one step. Its two consumers score and export them."""
    if len(steps) < 3 or not past_only_forecast(goal) or not (files := _output_files(goal)):
        return False
    score, export = steps[-2:]
    deps = export["depends_on"]
    if len(deps) != 1 or score["depends_on"] != deps:
        return False
    parent = next(row for row in steps if row["id"] == deps[0])
    question = "".join(goal.split())
    window = re.search(r"昨日值(?:基线)?[与和、]过去([1-9]\d{0,3})天均值", question)
    if (not window or any(additional_study(row["text"]) for row in steps)
            or not all(word in question for word in (
            "一步", "逐日", "平均绝对误差", "实际值", "测试集",
    )) or re.search(r"加权|多步|分组|分季|节假日|工作日|中位数", question)):
        return False
    # A shared source or split alone does not prove the two leaves use the
    # same prediction window, test population and definition of the error.
    return bool(
        re.fullmatch(
            r"(?:对测试集)?(?:分别|逐日)?(?:计算|生成)昨日值(?:基线)?(?:预测值?)?[与和、]"
            rf"过去{window[1]}[天日]均值(?:基线)?预测值?。?", "".join(parent["text"].split()),
        )
        and _forecast_score(question, steps, parent, score["text"])
        and re.fullmatch(
            rf"(?:生成|写出|输出|导出)(?:结果表{re.escape(files[1])}|{re.escape(files[1])}结果表)"
            r"[，,]?(?:包含|列出|给出)"
            r"(?:测试期)?(?:逐日|每日)?预测值?[与和及]实际值。?", "".join(export["text"].split()),
        )
    )


def _shared_summary(goal: str, steps: list[dict[str, Any]], key: str) -> bool:
    """A summary may reduce the same inputs as the export through intermediate steps."""
    inputs = set(steps[-1]["depends_on"])
    if len(inputs) < 2:
        return _forecast_readout(goal, steps)
    for step in reversed(steps[:-1]):
        if step["id"] != key:
            continue
        text = "".join(step["text"].split())
        if (additional_study(text) or re.search(
            r"另|独立|分别作答|\.csv|绘制|作图|回归|拟合|预测未来|(?:写入|导出).*表", text, re.I,
        )):
            return False
        if text.startswith(("分别", "各自")):
            # Two scenarios can feed both a per-record export and a mean.
            # Require the actual statistic in the task, not just a shared DAG.
            readout = re.fullmatch(
                r"(?:分别|各自)(?:计算|统计|汇总)(?:并(?:输出|报告|给出))?"
                r"(?:(?:两种|两组|各)(?:情形|情景|情况|配置|方法|方案|模型)(?:下)?的?)?"
                r"([\u4e00-\u9fffA-Za-z0-9_]{2,32})。?", text,
            )
            if not readout or readout[1] not in "".join(goal.split()):
                return False
        elif not re.match(r"计算|汇总|评估|统计|比较|根据.*排名|排序", text):
            return False
        deps = step["depends_on"]
        if len(deps) != 1:
            return set(deps) == inputs
        key = deps[0]
        if key in inputs:
            # A ranking table may name its two score columns as well as the
            # derived ranks. Only the explicitly requested overlap can be
            # read from those ranks without another numerical experiment.
            overlap = re.fullmatch(
                r"(?:统计|计算|汇总)(?:两次|两种)(?:分析|排名|方案)?(?:中|的)?"
                r"(前[一二三四五六七八九十\d]{1,3}名重合(?:人数|个数|数量))。?", text,
            )
            parent = next(item for item in steps if item["id"] == key)
            return bool(
                overlap and overlap[1] in "".join(goal.split())
                and re.search(r"排序|排名", parent["text"]) and not additional_study(parent["text"])
                and set(parent["depends_on"]) == inputs - {key}
            )
    return False


def _requested_metrics(goal: str) -> set[str]:
    names: set[str] = set()
    for clause in re.findall(r"(?:报告|汇报|给出|统计|计算|汇总)[^。；;\n]{1,160}", goal):
        names.update(re.findall(r"[a-zA-Z][a-zA-Z0-9_]{1,40}", clause))
    return names


def _readout_label(text: str) -> str:
    """Normalize ranking language without discarding the rank, population or metric."""
    label = "".join(text.split())
    label = re.sub(r"两次(?:评分|分析|排名|方案)(?:中|的)?(?=前)", "两次", label)
    label = re.sub(r"第一名及其?得分", "最高分", label)
    label = re.sub(r"名的(?=重合)", "名", label)
    return label.replace("重合人数", "重合数")


def _named_export_summary(goal: str, text: str, deps: list[str], export: dict[str, Any]) -> bool:
    """A requested named metric may aggregate just one column of a joint export."""
    if (not deps or not set(deps) <= set(export["depends_on"])
            or re.search(r"另|独立|分别作答|\.csv\b|绘制|作图|回归|拟合|预测未来", text, re.I)):
        return False
    readout = re.fullmatch(
        r"(报告|汇报|给出|统计|计算|汇总|确定|提取|找出)([^，,。；;]{1,100})。?",
        "".join(text.split()),
    )
    if not readout:
        return False
    # A matching identifier alone cannot justify a different ranking
    # (such as the overlap of a different number of leaders).
    leader = readout[1] in ("确定", "提取", "找出") or re.search(r"第.名|重合|最高分", text)
    if leader and _readout_label(readout[2]) not in _readout_label(goal):
        return False
    # Anchor to identifiers the user actually asked to report, not to any
    # branch that happens to depend on the same input.
    named = set(re.findall(r"[a-zA-Z][a-zA-Z0-9_]{1,40}", text))
    return bool(named and named <= _requested_metrics(goal))


def _ranking_readouts(goal: str, steps: list[dict[str, Any]], leaves: set[str]) -> bool:
    """Link unnamed readouts to the two explicitly requested score columns.

    The planner sometimes omits the filename *and* metric identifiers. In
    their absence require the actual output description and the two metric
    labels, plus a direct dependency on the appropriate score calculation.
    Merely having a common input is insufficient.
    """
    if len(leaves) != 2 or not (files := _output_files(goal)):
        return False
    question = "".join(goal.split())
    target = re.search(
        rf"结果表{re.escape(files[1])}(?:给出|列出|包含)"
        r"(?P<fields>(?:所有|全部|各)?[\u4e00-\u9fff]{0,12}两套得分[与和及]排名)"
        r"(?=[。；;]|$)", question,
    )
    swap = re.compile(r"交换(?:两项|两组|两个指标的?)?权重")
    if not target or not swap.search(question):
        return False
    export = steps[-1]
    output = "".join(export["text"].split())
    if not re.fullmatch(
        rf"(?:输出|导出|写出){re.escape(target['fields'])}(?:结果表?)?"
        rf"(?:(?:至|到){re.escape(files[1])})?。?", output,
    ):
        return False
    inputs = set(export["depends_on"])
    if len(inputs) != 2:
        return False
    parents = [row for row in steps if row["id"] in inputs]
    first, second = parents
    if (not re.search("得分|评分", first["text"]) or swap.search(first["text"])
            or not swap.search(second["text"]) or second["depends_on"] != [first["id"]]
            or any(additional_study(p["text"]) or re.search(
                r"另|独立|其他|拟合|绘制|新模型|外部|\.csv", p["text"], re.I,
            ) for p in parents)):
        return False
    requested = re.search(
        r"(?:报告|给出|汇报)(主方案第一名及得分)([A-Za-z][A-Za-z0-9_]{1,40})"
        r"[，,、]?(?:以及|和|与|及)?两次(前[一二三四五六七八九十\d]{1,3}名的?重合(?:人数|个数|数量))"
        r"([A-Za-z][A-Za-z0-9_]{1,40})(?=[。；;]|$)", question,
    )
    if not requested or requested[2] == requested[4]:
        return False
    kinds = set()
    for row in steps:
        if row["id"] not in leaves:
            continue
        text = "".join(row["text"].split())
        if re.fullmatch(rf"(?:确定|提取|报告|给出){re.escape(requested[1])}。?", text):
            if row["depends_on"] != [first["id"]]:
                return False
            kinds.add("leader")
            continue
        overlap = re.fullmatch(
            r"(?:统计|计算|汇总)两次(?:分析|排名|方案)?(?:中|的)?"
            rf"{re.escape(requested[3])}。?", text,
        )
        if not overlap or set(row["depends_on"]) != inputs:
            return False
        kinds.add("overlap")
    return kinds == {"leader", "overlap"}


def _before_export_readouts(goal: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Find a common output followed only by requested, named readouts.

    A ranking may feed both the best score and the overlap of two top lists.
    Prove that every trailing leaf reads *that output alone*. Keep all its
    predecessors for the independent-sink check, and every text for delivery.
    """
    if len(steps) < 3 or len(steps[-1]["depends_on"]) != 1 or not (files := _output_files(goal)):
        return steps
    parent = steps[-1]["depends_on"][0]
    index = next(i for i, row in enumerate(steps) if row["id"] == parent)
    export = steps[index]["text"].strip()
    if not index or re.search(r"独立|另|新增|分别作答|拟合|回归|绘制", export):
        return steps
    if re.search(r"\.csv", export, re.I):
        file_ref = rf"(?<![a-zA-Z0-9_./-]){re.escape(files[1])}(?![a-zA-Z0-9_./-])"
        if (not re.search(file_ref, export) or export.lower().count(".csv") != 1
                or not re.search(r"生成|输出|写入|写出|导出", export)):
            return steps
    elif not re.fullmatch(
        r"(?:按|根据)(?:两套|两组)?得分(?:对[^，。；]{1,16})?(?:排名|排序)并输出结果表?[。]?",
        export,
    ) or not re.search(r"两套(?:得分与|得分和)?排名", goal):
        return steps
    used: set[str] = set()
    requested = _requested_metrics(goal)
    original = _readout_label(goal)
    for step in steps[index + 1:]:
        text = "".join(step["text"].split()).rstrip("。")
        names = re.findall(r"[a-zA-Z][a-zA-Z0-9_]*", text)
        readout = re.fullmatch(r"(?:提取|报告|汇报|给出|统计|计算|汇总)([^，,。；;]{1,100})", text)
        if (step["depends_on"] != [parent] or len(names) != 1 or names[0] not in requested
                or names[0] in used or not readout or _readout_label(readout[1]) not in original
                or re.search(r"另|独立|额外|回归|拟合|样本外|绘制|预测未来|误差分析|并", text)):
            return steps
        used.add(names[0])
    return steps[:index + 1]


def _paper_step(goal: str, text: str) -> bool:
    """A restated page constraint on the requested manuscript is not a new experiment."""
    pages = re.compile(r"(?<![\d.])([1-9]\d{0,2})(?:页?[-~～—–至到]([1-9]\d{0,2}))?页")
    compact = "".join(text.split())
    if re.search(r"\d\s+\d", text) or "页数" in compact:
        return False
    # A single tail node can describe both the requested numerical review
    # and the paper. Peel off only these explicit tasks for classification.
    # shared_pipeline retains the full text and checks the export dependency.
    if prefix := re.match(
        r"(?P<check>(?:复核|核对)(?:主要|关键|核心)数值)"
        r"(?:(?:[，,、]|并)(?P<limits>(?:说明|讨论)(?:模型)?局限)性?)?"
        r"(?:[，,、](?:并)?|并)(?=撰写|编写|完成|生成)", compact,
    ):
        instructions = "".join(goal.split())
        if not all(part in instructions for part in prefix.groups() if part):
            return False
        compact = compact[prefix.end():]
    if spans := pages.findall(compact):
        requested = [
            span for sentence in re.split(r"[。；;\n]", goal) if re.search("论文|正文", sentence)
            for span in pages.findall("".join(sentence.split()))
        ]
        if (len(spans) != 1 or requested != spans
                or (spans[0][1] and int(spans[0][0]) > int(spans[0][1]))):
            return False
        compact = pages.sub("页数", compact)
    return re.fullmatch(
        r"(?:撰写|编写|完成|生成)(?:页数的?)?(?:中文)?(?:建模|数学建模)?短?论文"
        r"(?:(?:[，,]?(?:正文)?页数|（(?:正文)?页数）|\((?:正文)?页数\)))?"
        r"(?:[，,]|并)?(?:(?:说明|讨论|分析)(?:模型)?局限性?)?[。.]?",
        compact,
    ) is not None


def _calculation_steps(goal: str, steps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Resolve the export before looking for independent branches.

    A reviewer or writer can consume many unrelated results. Its dependencies
    are not evidence that those results form a single experiment.
    """
    paper = _paper_step(goal, steps[-1]["text"])
    if not paper and re.search(r"论文|另(?:写|做|附|交)|独立(?:求解|作答|建模)", steps[-1]["text"]):
        return []
    if paper:
        if "论文" not in goal or steps[-2]["id"] not in steps[-1]["depends_on"]:
            return []
        steps = steps[:-1]
    if len(steps) > 1 and re.match(r"复核|核对|检验|验证|检查", steps[-1]["text"].strip()):
        review = steps[-1]["text"].strip()
        references = re.findall(r"(?<![a-zA-Z0-9_./-])([a-zA-Z0-9_.-]+\.csv)", review, re.I)
        if (steps[-2]["id"] not in steps[-1]["depends_on"]
                or additional_study(review)
                or re.search(r"第三|另一|独立(?:求解|建模)|重新拟合|新模型|另做", review)
                or (references and references != _exports(goal))):
            return []
        steps = steps[:-1]
    if paper:
        # The user requested an identifiable export. Do not mistake a report
        # on some other output for the final step of that calculation.
        outputs = _exports(goal)
        if len(outputs) != 1 or not re.search(
            rf"(?<![a-zA-Z0-9_./-]){re.escape(outputs[0])}(?![a-zA-Z0-9_./-])",
            steps[-1]["text"],
        ):
            return []
    return steps


def shared_pipeline(goal: str, steps: Any) -> list[dict[str, Any]] | None:
    """Group steps for a single requested table, preserving every step in order."""
    if not isinstance(steps, list) or not 2 <= len(steps) <= 12 or not shared_computation(goal):
        return None
    seen: set[str] = set()
    texts = []
    for step in steps:
        if not isinstance(step, dict) or set(step) != {"id", "text", "depends_on"}:
            return None
        key, text, deps = step["id"], step["text"], step["depends_on"]
        if (not isinstance(key, str) or not key.strip() or key in seen
                or not isinstance(text, str) or not text.strip() or not isinstance(deps, list)
                or not all(isinstance(d, str) and d in seen for d in deps)
                or len(set(deps)) != len(deps)):
            return None
        seen.add(key)
        texts.append(text.strip())
    steps = _calculation_steps(goal, steps)
    if not steps:
        return None
    steps = _before_export_readouts(goal, steps)
    consumed = {key for step in steps for key in step["depends_on"]}
    # An isolated definition or data split is setup, not a separate numerical result.
    sinks = {step["id"] for step in steps} - consumed
    setup = re.fullmatch(
        r"(?:(?:解析|划分|读取|加载|准备|整理|清洗)[^。；]{1,48}(?:数据|数据集|训练集|测试集|验证集)"
        r"|(?:解析|梳理|明确)(?:[^，。；、]{1,36}问题的)?"
        r"(?:约束(?:条件)?(?:和|与|及)目标函数|(?:目标函数|数学模型)(?:和|与|及)约束(?:条件)?)"
        r"|(?:解析[^，。；]{1,48}并)?(?:明确|定义|确定)(?:优化)?(?:目标函数|约束条件))[。]?",
        texts[0],
    )
    separate = r"另一|其他问题|独立|分别|单独|前一问|新模型|求解|证明|推导"
    if (setup and len(sinks) > 1 and steps[0]["id"] in sinks and not additional_study(texts[0])
            and not re.search(separate, texts[0])):
        sinks.remove(steps[0]["id"])
    # Scoring and exporting the same predictions can be sibling consumers.
    if len(sinks) == 2 and _shared_summary(goal, steps, steps[-2]["id"]):
        sinks.discard(steps[-2]["id"])
    output = steps[-1]["text"].strip()
    if len(sinks) == 3 and _ranking_readouts(goal, steps, sinks - {steps[-1]["id"]}):
        sinks = {steps[-1]["id"]}
    if (len(sinks) > 1 and (files := _output_files(goal))
            and re.findall(r"(?<![a-zA-Z0-9_./-])([a-zA-Z0-9_.-]+\.csv)", output, re.I)
            == [files[1]]):
        for item in steps[:-1]:
            if item["id"] in sinks and _named_export_summary(
                goal, item["text"], item["depends_on"], steps[-1],
            ):
                sinks.remove(item["id"])
    if (sinks != {steps[-1]["id"]} or (not consumed and len(steps) > 1)
            or sum(map(len, texts)) > 900
            or not re.search(r"导出|写入|写出|生成.*表|输出|汇总|比较", output)):
        return None
    return [dict(id=steps[0]["id"], text="；".join(texts), depends_on=[])]
