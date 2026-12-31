"""Bind an explicit computation to one verified upload and its tabular deliverable."""
from __future__ import annotations

import csv
import inspect
import json
import re
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from dataclasses import field as dataclass_field
from decimal import Decimal
from fractions import Fraction
from typing import Any

from omm_agent_core.validation import qualify_assurance

from . import calculation_checks as calc
from .calculation_programs import render_experiment
from .csv_selection import _matches_digest, bound_csv_rows, group_order
from .validation_scope import past_only_forecast, shared_computation

_SCALAR = r"[a-zA-Z][a-zA-Z0-9_]{0,40}"
_NUM = r"([1-9]\d{0,2}|[一二三四五六七八九十两])"
_INVALID = (ValueError, TypeError, OverflowError, ZeroDivisionError, KeyError, csv.Error)
Calculator = Callable[[list[dict[str, str]], dict[str, Any]], calc.Reference]


def matching_input_note(inputs: Mapping[str, Any]) -> str:
    """Compare registered input identities only. The scripts still verify actual bytes."""
    originals = inputs.get("attachments")
    cleaned = inputs.get("cleaned")
    if not isinstance(originals, list) or len(originals) != 1 or not isinstance(cleaned, list):
        return ""
    if not isinstance(originals[0], Mapping):
        return ""
    digest = originals[0].get("sha256")
    if not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest):
        return ""
    matches = [row.get("path") for row in cleaned
               if isinstance(row, Mapping) and row.get("sha256") == digest]
    if (len(matches) != 1 or not isinstance(matches[0], str)
            or not re.fullmatch(r"cleaned/[\w-][\w.-]{0,100}\.csv", matches[0], re.I)):
        return ""
    return (
        f"\n上传原表与 {matches[0]} 的登记 SHA-256 相同（{digest}）。"
        "请核对脚本实际读取路径及摘要校验。版本一致时只抽查一份，不能作为两组独立证据。"
    )


def _affirms_unmeasured_assumption(scope: str, key: str) -> bool:
    """Flag a direct assertion about this premise, never a different observed one."""
    subject = rf"(?:其|该假设|此假设|假设\s*{re.escape(key)}\s*)"
    claim = re.compile(
        rf"(?:可(?:以)?确认|可证实|足以证明|已经证明|已确认){subject}成立"
        rf"|{subject}(?:已(?:经)?通过验证|已(?:经)?得到验证|确实成立"
        rf"|在(?:(?:实际|本次|当前)(?:计算|实验|样本|数据|任务)|本任务)中(?:仍|也|确实)?成立)"
    )
    for clause in re.split(r"[。；，,;\n]", scope):
        if claim.search(clause) and not re.search(
            r"不能|不宜|不可|不应|并非|不足|没有|尚未|未能|无法|若|如果|是否|避免|[「」“”\x22\x60]",
            clause,
        ):
            return True
    return False


def review_problems(
    answer: Mapping[str, Any], metrics: Mapping[str, Any], *, verification: bool,
) -> list[str]:
    """Give the independent reviewer one chance to reconcile conflicting judgements."""
    problems = []
    blocking = {item.get("id") for item in answer["findings"]
                if item.get("severity") in ("major", "blocker")}
    accepted = answer["verdict"] == "accept"
    if bool(blocking) == accepted:
        problems.append(
            "verdict 和意见等级矛盾。存在必须修复的问题请 reject 并保留具体依据；"
            "accept 要求没有 blocker 或 major。不能为了通过降低真实问题等级。"
        )
    if not verification or not accepted:
        return problems
    failed = {row["id"] for row in metrics.get("checks", []) if row["passed"] is False}
    gaps = {"assumption:" + item["id"] for item in metrics.get("unverified_assumptions", [])}
    declared: set[str] = set()
    invalid = False
    disputed = []
    for item in answer.get("reportable_checks", []):
        key = item["id"]
        if (key in declared or key not in failed | gaps or key in blocking
                or (key in gaps and item["kind"] != "evidence_gap") or not item["scope"].strip()):
            invalid = True
        if key in gaps and _affirms_unmeasured_assumption(
            item["scope"], key.removeprefix("assumption:"),
        ):
            disputed.append(key)
        declared.add(key)
    if disputed:
        problems.append(
            "、".join(disputed) + " 已登记为缺少观测，但 scope 同时断言其成立。"
            "写明实际核验的部分和仍不能确认的部分。若缺口影响核心交付，应拒绝并说明补验要求。"
        )
    summary = answer.get("summary")
    if gaps and isinstance(summary, str) and qualify_assurance(summary) != summary:
        problems.append(
            "仍有假设未独立检验，summary 不得断言全部假设均已验证。"
            "区分实测通过的检查与没有观测的假设。"
        )
    if invalid or gaps - declared:
        problems.append(
            "reportable_checks 不得列已通过的检查或重复项。可报告的未过检查编号为 "
            + json.dumps(sorted(failed), ensure_ascii=False)
            + "。未验证的假设使用完整编号 " + json.dumps(sorted(gaps), ensure_ascii=False)
            + "。若接受，逐项用 kind=evidence_gap 和 scope 说明不可声称的结论；"
            "若仍需补验核心要求，请 reject 并给出具体重大意见。"
        )
    return problems


def _unsupported(goal: str) -> bool:
    # These clauses change the population, objective, or output convention.
    # Unknown variants must keep the general-purpose execution/review path.
    return bool(re.search(
        r"例如|示例|不采用|无需|随机|排除|去重|删去|剔除|转换|换算|缺失|截尾|仅供参考"
        r"|并非|不是|除外|例外|只计|仅计|除非|优先级|另(?:算|做|计)|不(?:选|交换|使用|按|考虑)"
        r"|不要求|不需要|而非|改为|取对数|平方|倍数|[一二三四五六七八九十两\d]倍|百分(?:比|数)"
        r"|列名|指定表头|列顺序|字段顺序|表头为|舍去|向上取整|向下取整|四舍五入后再",
        goal,
    ))


def _integer(text: str) -> int:
    if text.isdecimal():
        return int(text)
    return "一二三四五六七八九十".index(text.replace("两", "二")) + 1


def _ordered_metrics(
    goal: str, names: list[str], roles: tuple[str, str], aliases: tuple[str, str],
) -> list[str] | None:
    """Use explicit metric labels before positional order. Reject conflicting assignments."""
    order = set()
    for index, name in enumerate(names):
        for position in range(2):
            described = re.search(
                rf"(?:{roles[position]})\s*(?:的|时的?|方案的?)?\s*"
                r"(?:平均等待时间|平均绝对误差|(?:总体)?准确率|误差|MAE)?"
                rf"\s*(?:记为|为|[（(:：])?\s*{name}(?![a-zA-Z0-9_])",
                goal,
            )
            if described or re.fullmatch(aliases[position], name, re.I):
                order.add(index != position)
    if len(order) > 1:
        return None
    return names[::-1] if True in order else names


def _wait_metrics(goal: str, names: list[str], counts: list[int]) -> list[str] | None:
    """Map each waiting-time label to the requested station count, not report order."""
    labels = {
        "one": 1, "single": 1, "two": 2, "double": 2, "dual": 2, "three": 3, "triple": 3,
        "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    }
    for name in names:
        suffix = name[5:].lower()
        if suffix.isdecimal() and suffix.startswith("0"):
            return None
        count = int(suffix) if suffix.isdecimal() else labels.get(suffix)
        if count is not None and count not in counts:
            return None

    def role(n: int) -> str:
        numerals = [str(n)]
        if 1 <= n <= 10:
            numerals.append("一二三四五六七八九十"[n - 1])
        if n == 2:
            numerals.append("两")
        return rf"(?<![一二三四五六七八九十两\d])(?:{'|'.join(numerals)})\s*个服务台"

    def alias(n: int) -> str:
        words = [str(n), *(key for key, value in labels.items() if value == n)]
        return rf"wait_(?:{'|'.join(words)})"

    one, other = counts
    return _ordered_metrics(goal, names, (role(one), role(other)), (alias(one), alias(other)))


def _rank_weights(goal: str) -> list[str] | None:
    """Bind only an unambiguous unit interval followed by one convex combination."""
    compact = "".join(goal.split())
    if (compact.count("标准化") != 1 or compact.count("加权") != 1
            or re.search(r"分组|分年度|组内|越低|负权|权重(?:为|是|取|设)|重新赋权", compact)):
        return None
    interval = r"(?:0(?:\.0+)?[至到~～-]1(?:\.0+)?|[\[［]0(?:\.0+)?[,，]1(?:\.0+)?[\]］])"
    match = re.search(
        rf"极差标准化(?:(?:至|到|为){interval})?(?:后)?[，,。；;]?(?:再)?"
        r"按(0\.[0-9]{1,8})和(0\.[0-9]{1,8})加权(?:得分|求和)?(?=[，,。；;]|$)",
        compact,
    )
    if not match:
        return None
    weights = list(match.groups())
    if sum(map(Decimal, weights)) != 1 or any(Decimal(w) <= 0 for w in weights):
        return None
    return weights


def _pair_definition(goal: str) -> tuple[str, str, str] | None:
    """Require a whole gain expression, one mileage cap and the specified tie breaks."""
    if (any(goal.count(token) != 1 for token in ("最大化", "最小化", "不超过", "恰选"))
            or re.search(r"花费|成本|费用|预算|额外约束|仅一|单独|分别不超过|不得|至少|至多|"
                         r"不低于|不少于|不大于|不小于|必须|限制为|[<>≤≥]|按字符串", goal)):
        return None
    compact = "".join(goal.split())
    budget = re.search(r"总里程不超过([0-9]{1,8}(?:\.[0-9]{1,6})?)英里(?=[，,。；;]|$)", compact)
    objective = re.search(
        r"最大化(?:两段|两项)?(?:(?:收益|(?:单车道负荷)?下降量)(?:之和|总和)|总收益)(?=[，,。；;]|$)",
        compact,
    )
    ties = re.search(
        r"(?:收益|总收益|目标值)?相同(?:时|则)?[，,]?最小化(?:两段)?总里程[，,。；;]"
        r"(?:再|仍相同(?:时|则)?[，,]?)(?:选|取|选择)编号字典序最小",
        compact,
    )
    # Match the assignment as a clause. A matching sub-expression in e.g.
    # a per-mile ratio or a scaled objective is a different optimization.
    formula = re.search(
        rf"(?:^|[。；，,;])\s*(?:每段|每项)(?:收益|下降量)?\s*(?:是|为|=)\s*"
        rf"({_SCALAR})\s*/\s*({_SCALAR})\s*-\s*\1\s*/\s*\(\s*\2\s*\+\s*1\s*\)"
        r"\s*(?=[。；，,;]|$)", goal,
    )
    if not (budget and objective and ties and formula and objective.start() < ties.start()):
        return None
    return formula[1], formula[2], budget[1]


def _rule(goal: str, header: list[str]) -> tuple[Calculator, dict[str, Any]] | None:
    """Fail closed for unsupported combinations, vague instructions or extra objectives."""
    if "保留全部记录" not in goal or _unsupported(goal):
        return None
    if not all(re.fullmatch(_SCALAR, c) for c in header):
        return None
    fields = set(header)
    names = re.findall(r"(?<![a-zA-Z0-9_])" + _SCALAR + r"(?![a-zA-Z0-9_])", goal)
    if not fields.issubset(names):
        return None

    def pair(prefix: str) -> list[str]:
        return list(dict.fromkeys(n for n in names if n.startswith(prefix) and n not in fields))

    def requires(*words: str) -> bool:
        return all(word in goal for word in words)

    if (len(header) == 3 and requires("先到先服务", "单队列", "初始空闲", "最早可用",
                                     "平均等待时间", "相同服务台", "小编号")
            and len(wait := pair("wait_")) == 2
            and not re.search(
                r"离队|放弃|中断|暂停|超时|抢占|有限容量|休息|预热|多队列|限流|降序|倒序|"
                r"大编号|编号(?:更|较|最)?大|后到先|队长最短", goal)
            and re.search(r"最早可用(?:的)?(?:服务)?台[，,]\s*同刻选小编号(?:服务)?台", goal)):
        orders = re.findall(rf"按\s*({_SCALAR})\s*升序[，,]\s*同刻按\s*({_SCALAR})\s*升序", goal)
        servers = re.findall(r"模拟\s*" + _NUM + r"\s*个和\s*" + _NUM + r"\s*个相同服务台", goal)
        if len(orders) != 1 or len(servers) != 1 or not set(orders[0]) < fields:
            return None
        arrival, key = orders[0]
        rest = fields - {arrival, key}
        if len(rest) != 1:
            return None
        service = rest.pop()
        counts = list(map(_integer, servers[0]))
        units = set(re.findall(r"毫秒|分钟|小时|秒|分(?=钟|数)", goal))
        if (len(set(counts)) == 2 and max(counts) <= 64 and len(units) <= 1
                and not fields.intersection(f"server_{n}" for n in counts)
                and not re.search(r"(?:再|然后|其次)按\s*" + arrival, goal)
                and re.search(service + r"\s*(?:为|是)[^。；，]{0,24}(?:耗时|服务时间)", goal)
                and re.search(arrival + r"\s*(?:为|是)[^。；，]{0,16}到达", goal)):
            wait_names = _wait_metrics(goal, wait, counts)
            if not wait_names:
                return None
            same_unit = next((u for u in units if all(
                re.search(rf"{field}\s*(?:为|是)[^。；，,]{{0,28}}{u}", goal)
                for field in (arrival, service)
            )), None)
            return calc.fifo, dict(
                fields=[key, arrival, service], servers=counts, metrics=wait_names,
                **({"time_unit": same_unit} if same_unit and same_unit != "分" else {}),
            )
    if (len(header) == 2 and past_only_forecast(goal)
            and requires("一步", "昨日值", "平均绝对误差", "逐日", "实际值")
            and len(mae := pair("mae_")) == 2
            and not re.search(r"加权|多步|外推|比值|递归|分季|节假日|工作日|节日|中位数", goal)):
        day = re.search(rf"({_SCALAR})\s*(?:为|是)日期", goal)
        size = re.search("最后\\s*" + _NUM + r"\s*天为测试集", goal)
        window = re.search(r"昨日值(?:基线)?\s*[和与、]\s*过去\s*" + _NUM + r"\s*天均值", goal)
        if (day and day[1] in fields and size and window
                and "actual" not in fields and not fields & {"predicted_last", "predicted_mean"}):
            errors = _ordered_metrics(
                goal, mae, (r"昨日值(?:基线|法)?", r"均值(?:基线|法)?"),
                (r"mae_(?:last|yesterday|lag1)", r"mae_(?:mean|average)"),
            )
            if not errors:
                return None
            return calc.rolling, dict(fields=[day[1], *fields.difference({day[1]})],
                                      size=_integer(size[1]), window=_integer(window[1]),
                                      metrics=errors)
    if (len(header) == 3 and (split := group_order(goal))
            and requires("混淆矩阵", "多数", "基线", "n_test", "分别", "相同票数")
            and re.search(r"基线(?:为|是|采用)训练集(?:全局)?多数", goal)
            and not re.search(
                r"宏平均|加权|预测(?:值|类别)?为行|真实(?:值|类别)?为列|0\s*或\s*1", goal)
            and re.search(r"相同票数[^。；，]{0,6}取\s*1(?!\d)", goal)
            and len(acc := pair("acc_")) == 2):
        feature = re.search(rf"按\s*({_SCALAR})\s*在训练集", goal)
        if feature and {feature[1], split[0]} < fields and feature[1] != split[0]:
            target = (fields - {feature[1], split[0]}).pop()
            if re.search(target + r"[^。；]{0,30}(?:胜方|标签|类别)", goal):
                definition = re.search(
                    rf"(?<![a-zA-Z0-9_]){feature[1]}\s*(?:和|与|、)\s*{target}\s*分别为"
                    r"发球方(?:和|与|、)(?:该分)?胜方", goal,
                )
                scores = _ordered_metrics(
                    goal, acc,
                    (r"全局(?:多数)?(?:基线)?|基线", rf"按\s*{feature[1]}|分组(?:模型)?"),
                    (r"acc_(?:base|baseline|global)", rf"acc_{feature[1]}"),
                )
                if not scores:
                    return None
                point_outcome = (
                    definition and "该分" in definition[0]
                    and re.search(rf"(?<![a-zA-Z0-9_]){split[0]}\s*(?:是|为)比赛编号", goal)
                )
                return calc.majority, dict(
                    fields=[split[0], feature[1], target], groups=split[1],
                    metrics=[*scores, "n_test"],
                    match_roles=bool(definition),
                    **({"point_outcome": True} if point_outcome else {}),
                    binary_feature=bool(definition and re.match(
                        r"[，,]\s*均取\s*1\s*或\s*2(?=[。，,；\s]|$)", goal[definition.end():],
                    )),
                )
    if (len(header) == 3 and requires("极差标准化", "交换", "权重", "同分", "编号升序",
                                     "重合", "排名", "top_score", "overlap")
            and not re.search(r"越小|负向|逆向|成本型|降序|相反|倒序|反向|负数|数值升序", goal)
            and not fields & {"top_score", "overlap", "rank_main", "score_main",
                              "rank_sensitivity", "score_sensitivity"}):
        weights = _rank_weights(goal)
        top = re.findall(r"前\s*" + _NUM + r"\s*名重合", goal)
        columns = sorted(header, key=names.index)
        if (weights and len(top) == 1
                and not any(names.count(c) > 1 for c in columns[1:])
                and re.search(columns[0] + r"\s*(?:为|是)[^，。]{0,10}编号", goal)):
            numeric = bool(re.search(columns[0] + r"\s*(?:为|是)[^，。]{0,6}整数编号", goal))
            return calc.weighted_ranks, dict(fields=columns, weights=weights,
                                             integer_id=numeric, top=_integer(top[0]),
                                             metrics=["top_score", "overlap"])
    if (len(header) == 4 and requires("恰选两个", "最大化", "最小化", "编号字典序最小",
                                     "穷举", "best_gain", "total_miles")):
        gain_rule = _pair_definition(goal)
        cost = re.search(rf"({_SCALAR})\s*(?:是|为)里程", goal)
        if gain_rule and cost and not fields & {"total_miles", "best_gain"}:
            flow, capacity, budget = gain_rule
            rest = fields - {flow, capacity, cost[1]}
            if len(rest) == 1:
                road = bool(re.search(rf"{flow}\s*(?:是|为)日车流量", goal)
                            and re.search(rf"{capacity}\s*(?:是|为)[^。；，,]{{0,8}}车道数", goal))
                return calc.pair_gain, dict(
                    fields=[*rest, flow, capacity, cost[1]], budget=budget,
                    metrics=["best_gain", "total_miles"],
                    **({"daily_traffic": True} if road else {}),
                )
    return None


def equivalent_table_rows(
    method: str, fields: Sequence[str], original: tuple[str, str], cleaned: tuple[str, str],
    reader: Callable[[str], str],
) -> int | None:
    """Compare both complete, pinned tables with the exact input semantics of the solver.

    Every registered solver orders the input by its own rules. Preserve row
    multiplicity and compare identifiers, categories and dates literally.
    """
    widths = {"fifo": 3, "majority": 3, "weighted_ranks": 3, "rolling": 2, "pair_gain": 4}
    if widths.get(method) != len(fields) or len(set(fields)) != len(fields):
        return None
    for (path, digest), folder in ((original, "data"), (cleaned, "cleaned")):
        if (not isinstance(path, str) or not isinstance(digest, str)
                or not re.fullmatch(folder + r"/[\w-][\w.-]{0,100}\.csv", path, re.I)
                or not re.fullmatch("[0-9a-f]{64}", digest)):
            return None
    measured = set(fields[1:]) if method != "majority" else set()
    if method == "pair_gain":
        # Lane counts have a stricter input grammar than flow or distance.
        measured.discard(fields[2])

    def records(filename: str, sha: str) -> list[tuple[str, ...]]:
        text = reader(filename)
        if not isinstance(text, str) or not _matches_digest(text, sha):
            raise ValueError("版本不一致")
        rows = calc.read_records(text)
        if set(fields) != set(rows[0]):
            raise ValueError("字段已改变")
        return sorted(tuple(str(calc.number(row[c])) if c in measured else row[c]
                            for c in fields) for row in rows)

    try:
        rows = records(*cleaned)
        return len(rows) if rows == records(*original) else None
    except (*_INVALID, OSError):
        return None


def declared_vote_roles(goal: str) -> tuple[str, str] | None:
    """Read the label of an explicit tie rule before any data are profiled.

    Advisory only. Binding the computation still requires the uploaded header
    and digest. Conflicting labels or competing tie rules stay unmodified.
    """
    if ("发球方" not in goal or not _single_output(goal)
            or not re.search(r"(?:^|[。；])\s*(?:只用|仅用|仅使用)这些规则[。；]", goal)
            or len(re.findall(r"相同票数|票数相同|同票|平票|票数相等", goal)) != 1):
        return None
    group = group_order(goal)
    names = re.findall(
        rf"(?<![a-zA-Z0-9_])({_SCALAR})\s*(?:和|与|、)\s*({_SCALAR})\s*分别为发球方", goal,
    )
    if not group or len(names) != 1:
        return None
    feature, target = names[0]
    if re.search(rf"(?:{feature}|{target})\s*(?:=|＝|取值?为?|等于)\s*[12]", goal):
        return None
    rule = _rule(goal, [group[0], feature, target])
    if not rule or rule[0] != calc.majority or not rule[1].get("binary_feature"):
        return None
    return feature, target


def align_vote_tie(roles: tuple[str, str], assumptions: list[str]) -> list[str]:
    """Repair a generated role swap only in a stand-alone recital of the rule."""
    feature, target = roles
    swapped = re.compile(
        r"(?:训练集(?:中|内)?)?(?:若|当)?(?:(?:某|同一)发球方(?:下|的)?)?"
        r"(?:胜出次数相同|票数相同|同票|平票|相同票数)(?:时)?[，,]?(?:则)?(?:默认|均)?"
        rf"(?:取|选择|预测为){re.escape(feature)}[=＝]1(?:作为(?:多数|预测)?胜方)?[。.]?",
    )
    return [
        f"同票时预测 {target}=1，{feature} 是分组特征。"
        if isinstance(row, str) and swapped.fullmatch("".join(row.split())) else row
        for row in assumptions
    ]


def split_fields_complete(
    text: str, feature: str, target: str, *, match_roles: bool, subset: str,
) -> bool:
    """Only nonblank cells in the given rows. No assertion about unrecorded events."""
    fields = rf"{re.escape(feature)}(?:与|和|、){re.escape(target)}"
    # Training has an existing role-based obligation. For the held-out
    # sample require the column pair itself. A statement about complete
    # match records can also mean every point in each game was collected.
    if match_roles and subset == "训练集":
        fields = rf"(?:{fields}|发球方(?:与|和|、)(?:该分)?胜方)"
    return bool(re.fullmatch(
        rf"{re.escape(subset)}(?:中|内|的)?(?:每场比赛的|各组的|每行的)?" + fields
        + r"(?:字段|记录|数据)?(?:均)?(?:完整(?:[，,且]无缺失值?)?|无缺失值?|无空值|非空)",
        text,
    ))


def _covers(text: str, feature: str, superset: str, subset: str) -> bool:
    """Bind the direction of set inclusion without inferring equal distributions."""
    field = re.escape(feature)
    return bool(re.fullmatch(
        rf"(?:{subset}(?:中|内|的)?{field}(?:的)?(?:所有|全部)?取值(?:均|都)?"
        rf"(?:在{superset}(?:中|内)?出现(?:过)?|见于{superset})"
        rf"|{superset}(?:中|内|的)?{field}(?:的)?取值(?:完全)?(?:覆盖|涵盖)"
        rf"{subset}(?:中|内|的)?(?:{field}(?:的)?)?(?:全部|所有)取值)",
        text,
    ))


def training_covers_test(text: str, feature: str) -> bool:
    return _covers(text, feature, "训练集", "测试集")


def group_partition(text: str, group: str) -> bool:
    """Only disjoint group identifiers, never row uniqueness or independence."""
    subject = rf"{re.escape(group)}(?:分组|组别|编号|取值)?"
    return any(re.fullmatch(
        rf"(?:{left}[和与]{right}(?:中|的)?{subject}"
        rf"|{left}(?:中|的)?{subject}[和与]{right})(?:互不重叠|不重叠|无交集|没有重叠)"
        rf"|{left}(?:中|的)?{subject}不与{right}重叠", text,
    ) for left, right in (("训练集", "测试集"), ("测试集", "训练集")))


def _holdout_gap(spec: Mapping[str, Any], text: str) -> bool:
    """A correct whole-group holdout cannot establish completeness of collection."""
    group = re.escape(spec["fields"][0])
    unit = "组场" if spec.get("match_roles") else "组"
    claim = re.fullmatch(
        rf"测试集(?:中|的)?最后{_NUM}[{unit}]{group}(?:的)?数据完整"
        r"[，,]?且(?:与|和)训练集(?:不重叠|无交集|没有重叠)。?",
        "".join(text.split()),
    )
    return bool(claim and _integer(claim[1]) == spec["groups"])


def identifier_subject(goal: str, column: str) -> str:
    """Use an object label only if the user tied it to this exact identifier."""
    labels = re.findall(
        rf"(?<![A-Za-z0-9_]){re.escape(column)}\s*(?:为|是)([\u4e00-\u9fff]{{1,10}})编号"
        r"(?=[，。；,\s]|$)", goal,
    )
    return labels[0] if len(labels) == 1 else ""


def time_domain_observation(spec: Mapping[str, Any], text: str) -> str:
    """Resolve a single declared time field. The unit is not a precision constraint."""
    unit = spec.get("time_unit")
    suffix = rf"(?:[，,]单位(?:为|是|[：:]){re.escape(unit)})?" if unit else ""
    for role, column in zip(("arrival", "service"), spec["fields"][1:], strict=True):
        match = re.fullmatch(
            rf"{re.escape(column)}(?:字段|列|的值)?(?:均|都)?(?:为|是)"
            rf"(非负|正)(整数|实数|数){suffix}", text,
        )
        if match:
            sign = "nonnegative" if match[1] == "非负" else "positive"
            domain = "integer" if match[2] == "整数" else "number"
            return f"{role}_{sign}_{domain}"
    return ""


def daily_subject(goal: str, column: str) -> str:
    """A count's meaning must come from the declared response, not from its values."""
    labels = re.findall(
        rf"(?<![A-Za-z0-9_]){re.escape(column)}\s*(?:为|是|表示)(?:当日|每日|当天)"
        r"([\u4e00-\u9fff]{1,10}数(?:量)?)(?=[，。；,\s]|$)", goal,
    )
    return labels[0] if len(labels) == 1 else ""


def daily_partition_statement(spec: Mapping[str, Any], rows: int) -> str:
    """Derive both counts from the bound table, never from the model's text."""
    size = spec["size"]
    if type(rows) is not int or rows < size + spec["window"]:
        return ""
    return (f"前{rows - size}天为历史，最后{size}天为测试，"
            f"{spec['fields'][1]}逐日为有效数值。")


def _review_rows(
    path: str, columns: Sequence[str], rows: Sequence[Sequence[str] | Mapping[str, str]],
    extra: Sequence[int] = (),
) -> str:
    """Small read-only excerpt. Row numbers count CSV records after the header."""
    positions = sorted({0, len(rows) - 1, *extra})
    if not rows or any(i < 0 or i >= len(rows) for i in positions):
        return ""
    selected = []
    for i in positions:
        row = rows[i]
        selected.append([row[c] for c in columns] if isinstance(row, Mapping) else list(row))
    # Do not move free-form cells or markup into a task card.
    safe_value = re.compile(r"[A-Za-z0-9_.:+-]{1,64}")
    if (not all(re.fullmatch(_SCALAR, c) for c in columns)
            or not all(safe_value.fullmatch(v) for cells in selected for v in cells)):
        return ""
    sample = json.dumps({
        "path": path, "columns": columns, "total_records": len(rows),
        "records": [{"row": i + 1, "cells": cells}
                    for i, cells in zip(positions, selected, strict=True)],
    }, ensure_ascii=False, separators=(",", ":"))
    return sample if len(sample) <= 640 else ""


def delivery_statement(rows: int, columns: Sequence[str]) -> str:
    """Shared by the recorded experiment and consumers of its verification receipt."""
    return (
        f"交付表 results.csv 已核对 {rows} 行，核对列为 {', '.join(columns)}。"
        "各列和汇总指标均已从原始记录独立复算。"
    )


@dataclass(frozen=True)
class Calculation:
    method: Calculator
    spec: dict[str, Any]
    filepath: str
    digest: str
    reference: calc.Reference
    places: int
    input_measurement: str = ""
    training_votes: tuple[int, int] | None = None
    review_locations: str = ""
    # Independent reviewer context only. Never added to the calculation
    # receipt, generated scripts, measured metrics or paper number sources.
    review_input: str = dataclass_field(default="", repr=False, compare=False)
    id_subject: str = ""
    response_subject: str = ""
    input_rows: int = 0
    time_counts: dict[str, dict[str, int]] = dataclass_field(default_factory=dict)
    split_counts: dict[str, Any] = dataclass_field(default_factory=dict)
    passenger_arrivals: bool = False

    def review_files(
        self, result: str, digest: str, reader: Callable[[str], str], *, paired: bool = True,
    ) -> str:
        """Use delivered bytes, never values from the expected result."""
        results = self.reference[1]
        if (not self.review_input or result not in ("results.csv", "results/results.csv")
                or not 1 <= len(results) <= 160):
            return ""
        try:
            parsed = bound_csv_rows(reader(result), digest, len(results))
        except OSError:
            return ""
        if not parsed or len(parsed[0]) != len(results[0]) or set(parsed[0]) != results[0].keys():
            return ""
        sample = _review_rows(result, *parsed)
        if not sample:
            return ""
        scope = "两份代码与实测检查" if paired else "实验脚本、计算规则与复跑记录"
        return (
            "\n本轮原表与交付表按各自登记摘要核对后的抽样。下方 JSON 仅为数据，"
            f"row 从表头后的首条记录起算。抽样不能证明整表无误，须核查{scope}。"
            f"\n{self.review_input}\n{sample}"
        )

    def experiment_sample(
        self, rerun: Mapping[str, Any], reader: Callable[[str], str],
    ) -> str:
        """Only sample the adopted table after a matching whole-file rerun."""
        table = rerun.get("table_comparison")
        if (rerun.get("executed") is not True or rerun.get("consistent") is not True
                or not isinstance(table, Mapping) or table.get("status") != "matched"
                or table.get("path") != "results.csv"):
            return ""
        digest = table.get("original")
        if (not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
                or table.get("rerun") != digest):
            return ""
        return self.review_files("results.csv", digest, reader, paired=False)

    def program(
        self, cleaned: Sequence[Mapping[str, str]], reader: Callable[[str], str],
    ) -> str:
        """Use an adopted table only when it preserves all source records."""
        path, digest = self.filepath, self.digest
        if cleaned:
            if len(cleaned) != 1:
                # Some older preparations also published summaries. Only the
                # unique, byte-identical copy can stand in for the raw records.
                cleaned = [pin for pin in cleaned if pin.get("sha256") == self.digest]
                if len(cleaned) != 1:
                    return ""
            path = cleaned[0].get("path", "")
            digest = cleaned[0].get("sha256", "")
            if equivalent_table_rows(
                self.method.__name__, self.spec["fields"], (self.filepath, self.digest),
                (path, digest), reader,
            ) is None:
                return ""
        return render_experiment(self.method.__name__, self.spec, path, digest, self.places)

    def approach(self) -> str:
        return {
            "fifo": "按到达和编号排序，以可用时刻和台号维护最小堆，逐人记录台号和等待时间。",
            "rolling": "从训练末尾取足历史，每日先预测再滑动窗口，从同一逐日表计算两种误差。",
            "majority": "整组留出，训练集分别做全局和组内多数表决，测试集逐条计分。",
            "weighted_ranks": "按全体极差标准化，分别对两套权重排序，核对前列编号集合的交集。",
            "pair_gain": "穷举不同候选对，先按预算筛选，再按收益、里程和编号顺序择优。",
        }[self.method.__name__]

    def review_note(self) -> str:
        """Describe only what the accepted assertion measured, never a review verdict."""
        descriptions: dict[Calculator, str] = {
            calc.fifo: "逐人比对所选服务台编号和等待时间。按可用时刻选台，时刻相同取最小台号。"
                       "按台号升序遍历且仅严格更小时更新、取最小值首次出现位置均可实现同刻规则。",
            calc.rolling: "逐日按预测日前的实际记录取窗口，复算两列预测和误差。",
            calc.majority: "按不同组标识整体留出，从训练集计票，复算准确率和真实类别为行的矩阵。",
            calc.weighted_ranks: "按全体极差重算两组得分、逐项排名及前列重合人数。",
            calc.pair_gain: "枚举全部不同组合，逐对核对预算、收益、总里程和并列编号顺序。",
        }
        method = descriptions[self.method]
        return (
            f"\n本轮沙盒验收记录：从已核验的上传原表独立复算。{method}"
            f"交付表 {len(self.reference[1])} 行的规定字段与汇总指标"
            f" {', '.join(self.spec['metrics'])} 均相符。标识和计数精确比对，"
            f"小数按 {self.places} 位精度核对。"
            "仍须审查实现、口径和数据泄漏。局部变量与方案符号拼写不同，先追踪其数学含义。"
            "若发现错误，请给出具体违反的题面条件、代码分支或反例。"
            + self.review_locations
        )

    def evidence_note(self) -> str:
        """Only describe fields actually compared to the delivered table."""
        metrics, rows, _ = self.reference
        extra = ""
        if self.method == calc.weighted_ranks:
            top = next(row for row in rows if row["rank_main"] == 1)
            identifier = top[self.spec["fields"][0]]
            extra = "主方案第一名标识为 " + json.dumps(identifier, ensure_ascii=False)
        elif self.method == calc.pair_gain:
            key = self.spec["fields"][0]
            extra = f"入选编号为 {rows[0][key + '1']} 和 {rows[0][key + '2']}"
        elif self.method == calc.majority:
            baseline, grouped, size = self.spec["metrics"]
            total = sum(r["pred_1"] + r["pred_2"] for r in rows)
            correct = sum(r["pred_" + r["actual"]] for r in rows)
            actual = [r["pred_1"] + r["pred_2"] for r in rows]
            prediction = ""
            if self.training_votes:
                majority = 1 if self.training_votes[0] >= self.training_votes[1] else 2
                prediction = (
                    f"测试集真实类别 1、2 分别有 {actual[0]}、{actual[1]} 条。"
                    f"全局基线对全部 {total} 条均预测为类别 {majority}，"
                    "另一类别的预测次数为 0。真实类别频数不能当作预测频数。"
                )
            extra = (
                "混淆矩阵按真实类别为行，预测类别为列，单元格是频数。"
                f"四格之和 {size}={total} 才是测试样本数，行数仅表示类别数。"
                f"按特征学习的多数规则准确率 {grouped} 为对角线之和除以总数 {correct}/{total}。"
                f"全训练集多数基线另从原表复算，{baseline} 为 {metrics[baseline] * total}/{total}，"
                "不能从这一矩阵直接读取。两种准确率都按测试记录逐条计数，每条只计一次，"
                "不可按组等权或再对类别重复求和。基线对所有记录使用同一个训练集多数类别，"
                f"只有 {grouped} 按 {self.spec['fields'][1]} 取相应的训练集多数类别。"
                + prediction + "矩阵记录为 " + json.dumps(rows, ensure_ascii=False)
            )
        return delivery_statement(len(rows), list(rows[0])) + extra + self.input_measurement

    def instruction(self) -> str:
        names = ", ".join(self.spec["metrics"])
        columns = ",".join(self.reference[1][0])
        extra = ""
        if self.method == calc.fifo:
            extra = (
                "server_N 为 N 台场景下逐人的实际服务台编号，从 1 开始。"
                "所有情景共用同一个循环。可用 min(range(n), key=lambda j: (free[j], j))"
                " 选择下标，台号为下标加一。请从同一次模拟记录台号和等待。"
            )
        if self.method == calc.majority:
            extra = "混淆矩阵使用分组分类器，真实类别为行，预测类别为列。全局基线单独计数。"
        if self.method == calc.rolling:
            extra = "每个测试日按原始日期回看历史，先预测再加入当天观测；两种误差按这张表计算。"
        if self.method == calc.weighted_ranks:
            extra = (
                "两套得分各自按得分降序、同分编号升序连续编号，先按标识合并排名。"
                f"分别取 rank_main 和 rank_sensitivity 不超过 {self.spec['top']} 的编号集合求交。"
                "不要对同一个列表连续取两遍前几行。最高得分取主方案得分的最大值。"
            )
        return (
            f"\n系统独立复算使用 {self.filepath}。实验按已采用的数据准备结论选用输入。"
            f"汇总指标名 {names}。在根目录写 results.csv，"
            f"使用以下表头并保留至少 {self.places} 位小数的计算精度：{columns}。"
            + extra + "请从输入实际计算，禁止写死结果。"
        )

    def check(self, evidence: Any) -> tuple[bool, str]:
        paths = set(evidence.files) & {"results.csv", "results/results.csv"}
        if len(paths) != 1:
            return False, "请生成唯一结果表 results.csv"
        last = evidence.last_run
        if last and (last.artifact_paths or "workspace_unchanged" in last.output):
            produced = {last.artifact_paths.get(ref.artifact_id) for ref in last.artifacts}
            if not paths.intersection(produced):
                return False, "本次执行需要重新生成结果表，不能使用上次的旧结果。"
        try:
            records = calc.read_records(
                evidence.read_text(next(iter(paths))), limit=calc.RESULT_CHAR_LIMIT,
            )
            checks = calc.compare_results(self.reference, records, evidence.metrics, self.places)
        except (*_INVALID, OSError):
            return False, "结果表无法完整解析，请核对 CSV 表头与行宽。"
        failures = [c["detail"] for c in checks if not c["passed"]]
        return not failures, ("；".join(failures) + self.instruction() if failures
                              else "输出表及指标与原表复算一致")

    def _observation(self, text: str) -> str:
        if self.method == calc.fifo and self.passenger_arrivals:
            claim = "".join(text.split()).removesuffix("。")
            if re.fullmatch(r"同刻到达(?:的)?旅客(?:的)?分配规则无歧义", claim):
                return "queue_order"
            for kind, size in zip(
                ("dispatch_first", "dispatch_second"), self.spec["servers"], strict=True,
            ):
                labels = [str(size), f"{size}个"]
                if size in (1, 2):
                    labels.append("单" if size == 1 else "双")
                if any(claim == label + "服务台模拟中旅客分配规则明确且可执行" for label in labels):
                    return kind
        if self.method == calc.rolling and text and text == daily_partition_statement(
            self.spec, self.input_rows,
        ):
            return "daily_partition"
        return self.input_observation(
            self.method, self.spec, self.filepath, text, id_subject=self.id_subject,
            response_subject=self.response_subject,
        )

    @staticmethod
    def input_observation(
        method: Calculator, spec: Mapping[str, Any], filepath: str, text: str,
        *, id_subject: str = "", response_subject: str = "",
    ) -> str:
        """Bind only narrowly stated, observable properties of this input."""
        fields = spec["fields"]
        # Accept Markdown spelling of an actual column only. Leave other
        # quoted expressions intact, including predicates and filenames.
        for name in fields:
            text = text.replace(f"`{name}`", name)
        text = re.sub(r"\s+", "", text).removesuffix("。")
        if text == "原表中每一行的所有字段均非空白":
            return "populated"
        filename = re.escape(filepath.removeprefix("data/"))
        observed = rf"(?:(?:原表|数据集|样本|{filename})(?:中|内|的)?|数据(?:中|内|的))?"
        if method in (calc.fifo, calc.weighted_ranks, calc.pair_gain):
            identifier = (
                rf"{observed}{fields[0]}(?:列|字段|编号)?"
                rf"(?:在(?:原表|数据集?|样本|{filename})中)?"
                r"(?:均|的值)?(?:唯一|非空且唯一|唯一且非空|无重复|不重复|不含重复值)"
            )
            if re.fullmatch(identifier, text):
                return "unique"
            if id_subject and re.fullmatch(
                rf"{observed}{fields[0]}(?:列|字段)?(?:是|为){re.escape(id_subject)}唯一标识符?"
                r"[，,](?:非空且唯一|唯一且非空)", text,
            ):
                return "unique"
            if method == calc.weighted_ranks and re.fullmatch(
                identifier + r"[，,]?以(?:(?:保证|确保)得分计算无误|避免得分失真)", text,
            ):
                # A purpose clause about scores requires a second check against
                # both per-identifier scores and the reported maximum. It says
                # nothing about whether the weighting is appropriate.
                return "unique_scores"
        if method in (calc.fifo, calc.pair_gain) and re.fullmatch(
            rf"{observed}(?:所有|全部)?{fields[0]}(?:列|字段|编号|值|的值)?(?:均|都)?"
            r"(?:(?:为|是)(?:非负)?整数且唯一|唯一且(?:为|是)?非负(?:整数)?|非负且唯一)", text,
        ):
            # Both algorithms use an integer ordering on the original
            # identifiers. A textual ranking key has no such restriction.
            return "integer_ids"
        if method == calc.fifo:
            # A source qualifier can follow the two fields. Strip it only
            # when it names this original table, never a different file,
            # subset or aggregate. Keep the entire predicate for matching.
            source = rf"(?:原表|{filename})" if filename else "原表"
            column = rf"(?:{re.escape(fields[1])}|{re.escape(fields[2])})(?:列|字段)?"
            scoped = re.fullmatch(
                rf"({column}(?:[和与、]{column})?)在{source}(?:中|内)"
                r"((?:均|都|是|为|非负|不小于|大于等于).*)", text,
            )
            if scoped:
                text = scoped[1] + scoped[2]
            if kind := time_domain_observation(spec, text):
                return kind
            # The bound algorithm explicitly allows ties. "May repeat"
            # does not claim that the original contains a particular tie.
            if re.fullmatch(
                rf"(?:{re.escape(fields[1])}|旅客到达时间)可能有重复[，,]但"
                rf"{re.escape(fields[0])}(?:列|字段)?唯一", text,
            ):
                return "unique"
            # The row scan tests both durations against zero. It cannot
            # establish strict positivity, independence or integer precision.
            for left, right in ((fields[1], fields[2]), (fields[2], fields[1])):
                if re.fullmatch(
                    rf"{observed}{left}(?:列|字段)?(?:和|与|、){right}"
                    r"(?:列|字段|两列|数据|的值)?(?:均|都)?"
                    r"(?:(?:为|是)?非负(?:数|值)?|大于等于0|不小于0)", text,
                ):
                    return "nonnegative"
        if method == calc.pair_gain:
            # Keep the quantifier local to the supplied candidates. "All
            # roads in the city" and "all combinations" require other data.
            subject = (
                r"(?:(?:(?:所有|各|每个?|全部)(?:候选)?(?:路段|对象)|每段(?:路段)?)(?:的)?)?"
                if spec.get("daily_traffic") else r"(?:所有对象的?)?"
            )
            if re.fullmatch(
                rf"{observed}{fields[0]}(?:列|字段)?(?:是|为)唯一标识符?"
                r"(?:[，,]可用于排序(?:和|与)组合选择)?", text,
            ):
                # Pair enumeration uses the integer key for both ordering
                # and identity. It has no consecutive-number requirement.
                return "integer_ids"
            if spec.get("daily_traffic") and re.fullmatch(
                rf"{observed}{fields[0]}(?:列|字段)?唯一标识(?:每个|各个|各)路段", text,
            ):
                return "integer_ids"
            numeric = r"(?:均|都)?(?:可|能够?)(?:正确)?解析为数值(?:类型)?"
            if re.fullmatch(
                rf"{observed}(?:所有|全部)字段(?:{numeric}(?:且无缺失值?)?"
                r"|(?:均|都)?为数值且无缺失值?)", text,
            ):
                return "numeric_fields"
            # Bind the *set* of named inputs. A numeric measure does not
            # establish the type or uniqueness of the identifier, or vice versa.
            columns = re.fullmatch(
                rf"{observed}{subject}(?P<names>{_SCALAR}(?:[、，,和与]{_SCALAR}){{2}})"
                rf"(?:字段|列|三列|三个字段)?{numeric}", text,
            )
            if columns and set(re.split(r"[、，,和与]", columns["names"])) == set(fields[1:]):
                return "numeric_measures"
            positive = re.fullmatch(
                rf"{observed}{subject}(?P<names>{_SCALAR}(?:[、，,和与]{_SCALAR}){{2}})"
                r"(?:字段|列|三列|三个字段)?(?:均|都)(?:为|是)正数", text,
            )
            if positive and set(re.split(r"[、，,和与]", positive["names"])) == set(fields[1:]):
                return "positive_fields"
            if spec.get("daily_traffic") and re.fullmatch(
                rf"{observed}{subject}里程、(?:日)?车流量(?:、|和|与)车道数(?:均|都)(?:为|是)正数",
                text,
            ):
                return "positive_fields"
            if re.fullmatch(
                rf"{observed}{subject}{fields[2]}(?:列|字段)?(?:均|都)?(?:为|是)正整数", text,
            ):
                return "positive_capacity"
            if re.fullmatch(
                rf"{observed}(?:所有|全部){fields[2]}(?:列|字段)(?:均|都)?(?:为|是)正整数", text,
            ):
                return "positive_capacity"
            budget = re.escape(spec["budget"])
            if spec.get("daily_traffic"):
                if re.fullmatch(
                    rf"{observed}{subject}(?:车道数)?{fields[2]}(?:列|字段)?(?:均|都)?"
                    r"(?:至少为|不小于|≥|>=)1", text,
                ):
                    return "capacity_floor"
                if re.fullmatch(
                    rf"{observed}(?:所有|全部)满足{fields[2]}(?:≥|>=)1且"
                    rf"{fields[3]}(?:≤|<=){budget}(?:英里)?的路段(?:构成|作为)候选集", text,
                ):
                    return "candidate_pool"
            if re.fullmatch(
                rf"{observed}存在(?:至少)?一(?:对|组)不同编号的?(?:路段|对象)"
                rf"[，,]?(?:其)?总里程(?:不超过|≤|<=){budget}英里", text,
            ):
                return "feasible"
            if spec.get("daily_traffic") and re.fullmatch(
                rf"{observed}存在满足总里程(?:不超过|≤|<=){budget}英里的路段对", text,
            ):
                return "feasible"
        if method == calc.weighted_ranks:
            # These scans inspect both input columns independently. Their
            # order in a premise does not change which score gets each weight.
            left, right = map(re.escape, fields[1:])
            pair = (
                rf"{observed}(?:{left}[与和、]{right}|{right}[与和、]{left})(?:两列|列|字段)?"
                r"(?:在(?:全体数据|原表|全样本)中)?"
            )
            # This suffix qualifies the denominator of min-max scaling only.
            # It cannot establish the validity of the scores or their ranking.
            purpose = (
                r"[，,]?以(?:(?:保证|确保)(?:(?:全体|全样本)?极差)?标准化"
                r"(?:可执行|可行|有效)|支持极差标准化)"
            )
            if re.fullmatch(
                pair + r"(?:均|都)为有效数值[，,]可(?:进行|执行)极差标准化(?:处理)?", text,
            ):
                return "numeric_varying"
            if re.fullmatch(
                pair + r"(?:(?:均|都)(?:为有效数值(?:[，,]可解析为数字)?|为数值且无缺失)"
                r"|(?:均|都)?可解析为数值(?:类型)?)", text,
            ):
                return "numeric_columns"
            if re.fullmatch(
                pair + r"(?:均|都)?(?:(?:为|是)非负整数|非负且为整数)"
                r"(?:且(?:无空白(?:单元格)?|非空))?", text,
            ):
                return "nonnegative_counts"
            if re.fullmatch(
                pair + r"(?:的)?极差(?:均|都)?(?:非零|不为零|大于0)" + rf"(?:{purpose})?",
                text,
            ):
                return "varying"
            zero = re.fullmatch(
                pair + r"(?:均非全零列?|都不是全零列|均不全为[零0]|中无全零值)"
                + rf"(?P<purpose>{purpose})?", text,
            )
            if zero:
                return "scalable" if zero["purpose"] else "zero_columns"
        if method == calc.rolling:
            window = spec["window"]
            if text == f"测试期逐日均值预测与此前{window}天实测均值按交付精度一致":
                return "mean_predictions"
            if text == "测试期逐日昨日值预测与前一天实测值按交付精度一致":
                return "lag_predictions"
            purpose = (
                rf"(?:[，,]?以(?:(?:保证|支持|确保){window}日均值(?:可?计算|计算有效)"
                rf"|计算{window}日均值))?"
            )
            history = rf"(?:无缺失数据|数据完整|(?:每日|每天|逐日)均有{fields[1]}(?:字段)?记录)"
            count = re.fullmatch(
                rf"{observed}{fields[1]}(?:列|字段)?(?:的值)?(?:均)?(?:为|是)非负整数"
                r"(?:[，,]表示(?:当日|每日|当天)([\u4e00-\u9fff]{1,12}))?", text,
            )
            if count and (not count[1] or count[1] == response_subject):
                return "daily_counts"
            if re.fullmatch(
                rf"{observed}(?:日期|{fields[0]}(?:列)?)逐日连续且无重复[，,且]"
                rf"{fields[1]}(?:列)?(?:逐日|每天)?(?:均)?(?:为有效数值|为数值且无缺失)", text,
            ):
                return "daily_values"
            if re.fullmatch(
                rf"测试(?:集|期)(?:内|中)?日期(?:逐日)?连续且无重复[，,且]"
                rf"{fields[1]}(?:列|字段)?(?:逐日|每天)?(?:均)?为有效数值", text,
            ):
                return "test_values"
            if re.fullmatch(
                r"测试期(?:内)?(?:数据|日期)连续且无缺失(?:值)?"
                r"(?:[，,]?(?:以)?(?:确保|保证)昨日值可获取)?", text,
            ):
                return "test_lags"
            if re.fullmatch(
                rf"(?:测试期(?:起始日)?|首个测试日)(?:之)?前"
                rf"至少有{window}天有效记录", text,
            ):
                return "available_history"
            if re.fullmatch(
                rf"训练集(?:中)?(?:包含|含有|有)至少{window}天完整记录"
                rf"(?:[，,]?以计算{window}日均值)?", text,
            ) or re.fullmatch(
                rf"(?:测试期(?:起始日)?|首个测试日)(?:之)?前"
                rf"{window}天(?:内)?{history}{purpose}", text,
            ):
                return "training_window"
            if re.fullmatch(
                rf"{observed}(?:日期|{fields[0]}(?:列|字段)?)"
                r"(?:(?:序列)?(?:逐日|按天)?连续(?:且无重复)?"
                r"|(?:为|是)连续日期[，,]无缺失[或和及、]重复)", text,
            ):
                return "daily"
            if re.fullmatch(
                rf"(?:各|每个)?测试日(?:之)?前{window}天(?:内)?{history}{purpose}",
                text,
            ):
                return "prediction_history"
            if re.fullmatch(
                rf"首个测试日(?:之)?前{spec['window']}天(?:每天|逐日)均有记录", text,
            ):
                return "history"
        if method == calc.majority:
            group, feature, target = spec["fields"]
            fields = rf"{feature}(?:与|和|、){target}"
            if spec.get("match_roles"):
                fields = rf"(?:{fields}|发球方(?:与|和|、)(?:该分)?胜方)"
            if spec.get("binary_feature"):
                codes = r"(?:取值|为|取|只能取)(?:为)?1或2(?:的整数)?"
                values = rf"{fields}(?:列|字段)?(?:均|都)?"
                if re.fullmatch(rf"{re.escape(group)}非空[，,且]{values}{codes}", text):
                    return "binary_input"
                if re.fullmatch(rf"(?:原表中|数据集中)?{values}{codes}", text):
                    return "binary"
                split = re.fullmatch(
                    rf"(训练集|测试集)(?:中|内|的)?(?:每条记录的|每行的)?"
                    rf"{values}(?:{codes}|为有效值)", text,
                )
                if split:
                    return "binary_test" if split[1] == "测试集" else "binary_train"
            if group_partition(text, group):
                return "partition"
            if spec.get("match_roles") and re.fullmatch(
                rf"每场比赛的{re.escape(group)}(?:编号)?在(?:数据集|原表)中连续出现", text,
            ):
                return "group_blocks"
            for label, kind in (("训练集", "training"), ("测试集", "testing")):
                if split_fields_complete(
                    text, feature, target, match_roles=bool(spec.get("match_roles")), subset=label,
                ):
                    return kind
            if training_covers_test(text, feature):
                return "seen"
            if _covers(text, feature, "测试集", "训练集"):
                return "seen_in_test"
        return ""

    def observation_types(
        self, focus: Sequence[str], statements: Mapping[str, str],
    ) -> dict[str, str]:
        """Bind the same measured conditions for live verification and offline replay."""
        return {k: kind for k in focus if (kind := self._observation(statements.get(k, "")))}

    def source(
        self, result: str, digest: str, metrics: Mapping[str, Any], focus: Sequence[str],
        statements: Mapping[str, str] | None = None,
    ) -> str:
        """Ship only trusted library code. All variable data are JSON literals."""
        if result not in ("results.csv", "results/results.csv") or not re.fullmatch(
            r"[a-f0-9]{64}", digest,
        ):
            return ""
        measured = {k: metrics.get(k) for k in self.spec["metrics"]}
        if not all(type(x) in (float, int) for x in measured.values()):
            return ""
        observed = self.observation_types(focus, statements or {})
        pending = [k for k in focus if k not in observed]
        partial = [
            key for key in pending if self.method == calc.majority
            and _holdout_gap(self.spec, (statements or {}).get(key, ""))
        ]
        support = sorted({"partition", "testing"} - set(observed.values())) if partial else []
        config = dict(raw=self.filepath, input_sha=self.digest, output=result, output_sha=digest,
                      metrics=measured, spec=self.spec, places=self.places,
                      unmeasured_ids=pending, observed=observed, support=support, partial=partial)
        try:
            functions = "\n\n".join(inspect.getsource(f) for f in (
                calc.read_records, calc.number, self.method, calc.compare_results,
            ))
            if self.method == calc.rolling:
                functions += "\n\n" + inspect.getsource(calc.calendar_day)
            if observed or support:
                # A reviewer should see the exact checks that will run. Resolve
                # function names from the local registry, never from model text.
                kinds = sorted(set(observed.values()) | set(support))
                scans = {k: calc.OBSERVATIONS[k] for k in kinds}
                dependencies: dict[Callable[..., Any], tuple[Callable[..., Any], ...]] = {
                    calc.observe_daily_partition: (
                        calc.observe_daily_values, calc.comparison_differences,
                    ),
                    calc.observe_predictions: (calc.comparison_differences,),
                    calc.observe_unique: (calc.comparison_differences,),
                    calc.observe_queue_order: (calc.comparison_differences,),
                }
                helpers = [h for fn in scans.values() for h in dependencies.get(fn, ())]
                for scan_fn in dict.fromkeys([*helpers, *scans.values()]):
                    functions += "\n\n" + inspect.getsource(scan_fn)
                registry = ", ".join(f"{k!r}: {fn.__name__}" for k, fn in scans.items())
                functions += "\n\nOBSERVATIONS = {" + registry + "}"
                functions += "\n\n" + inspect.getsource(calc.check_observations)
            literal = repr(json.dumps(config, ensure_ascii=False, allow_nan=False))
        except (TypeError, OSError, ValueError):
            return ""
        extras = {
            "majority": "from collections import Counter",
            "rolling": "from datetime import date\nfrom itertools import pairwise",
            "pair_gain": "from itertools import combinations",
        }.get(self.method.__name__, "")
        scan = ""
        if observed or support:
            scan = (
                'checks.extend(check_observations('
                'inputs, config["spec"], config["observed"], checks, supporting=config["support"]))'
            )
        return _IMPORTS.replace("# method imports", extras) + functions + (
            f"\ncalculate = {self.method.__name__}\n"
            f"config = json.loads({literal})\n"
            f"RESULT_CHAR_LIMIT = {calc.RESULT_CHAR_LIMIT}\n"
            + _RUN.replace("# observation checks", scan)
        )


def _single_output(goal: str) -> bool:
    return bool(len(goal) <= 3000 and "results.csv" in goal and shared_computation(goal)
                and not re.search(
                    r"还需|额外|另外|还要|另行|同时(?:给出|要求|分析)|置信区间|显著性|"
                    r"绘制|画图|可视化|消融|拟合|交叉验证|自定义|按照附件|按附件|不使用", goal,
                ))


SITE_CONSTRAINT = re.compile(
    r"可增|扩建|可扩|拓宽|可施工|现实|现场|实地|施工|工程|可行性|实施|"
    r"造价|成本|审批|路权|预留|用地|地形|实际(?:能|可|允许|条件|增加)|feasibility|construct",
    re.I,
)


def planning_scope(goal: str, datasets: Any) -> str:
    """Advisory only. Profiled headers are not proof of contents or a binding for execution."""
    if (not _single_output(goal) or not isinstance(datasets, list) or len(datasets) != 1
            or not isinstance(datasets[0], Mapping)):
        return ""
    dataset = datasets[0]
    fields = dataset.get("fields")
    if (not isinstance(fields, list) or not 2 <= len(fields) <= 4
            or not isinstance(dataset.get("name"), str) or not dataset["name"]
            or dataset["name"] not in goal):
        return ""
    header = []
    for field in fields:
        match = re.match(rf"^\s*({_SCALAR})(?=\s|[：:（(]|$)", str(field))
        if not match or match[1] in header:
            return ""
        header.append(match[1])
    rule = _rule(goal, header)
    if not rule:
        return ""
    method, spec = rule
    columns = spec["fields"]
    if method == calc.majority:
        group, feature, target = columns
        scope = (
            f"先按 {group} 整组划分。全局基线只计训练集 {target} 的总票数，与 {feature} 无关。"
            f"第二种方法按 {feature} 分别计票。两种方法都对同一测试集逐条计分。"
            f"同票时预测 {target}=1，不改变输入 {feature} 的取值。"
            f"需要核对的两个输入条件是‘训练集中 {feature} 和 {target} 无缺失’、"
            f"‘测试集中 {feature} 取值均在训练集中出现’。"
            f"如需核对整组划分，单独检查‘训练集与测试集的 {group} 取值无交集’。"
            f"测试集的 {feature} 和 {target} 是否有值与原始采集是否完整分开记录。"
            "若覆盖条件不满足，必须说明处理依据。"
            "计分无需假定类别均衡或训练与测试同分布。若只评价给定测试集，"
            "类别不均衡与分布变化对外推的影响留在局限中。"
        )
        if spec.get("point_outcome"):
            scope += f"{group} 只用于整场划分，{target} 是每一分的胜方。按分计票、预测和计分。"
    elif method == calc.weighted_ranks:
        key, x, y = columns
        scope = (
            f"对本批记录计算两套排名，交换权重、比较前 {spec['top']} 名重合数是必做检验。"
            f"实际输入条件包括‘{key} 非空且唯一’及‘{x} 和 {y} 极差均非零’。"
            f"核对‘{x} 和 {y} 均为有效数值’时只查可解析性。非零常量列同样无法做极差标准化。"
            "若任务未指定离群判据，极端观测对标准化的影响列在风险中，不假定已经排除。"
            "得分仅衡量题面定义的指标，不推断其他因素的影响。"
        )
    elif method == calc.rolling:
        scope = (
            f"明确 {columns[0]} 划分的时间边界。核对‘原表日期逐日连续且无重复，"
            f"{columns[1]} 逐日为有效数值’及"
            f"‘首个测试日前 {spec['window']} 天每天均有记录’。"
            "用测试日之前的实测值作一步预测，按题面比较误差。误差只能说明测试期表现。"
            "计算方法写在步骤里。待核对的数值命题可写为"
            f"‘测试期逐日均值预测与此前{spec['window']}天实测均值按交付精度一致’。"
            "若仅比较指定方法在给定数据上的误差，计算均值无需假设数据没有异常值。"
            "未定义离群判据时，将极端观测对均值的影响写入 risks，不宣称均值稳定。"
        )
    elif method == calc.pair_gain:
        scope = (
            f"核对‘{columns[0]} 编号为整数且唯一’、‘{columns[2]} 均为正整数’和"
            f"‘存在一对不同编号的对象，总里程不超过 {spec['budget']} 英里’。"
            "‘所有字段均为数值且无缺失’只说明可解析，不能由此排除特殊编码。"
            "单项里程超过上限时不可能入选。对保留的候选穷举所有不同组合，"
            "逐对核对总里程和并列规则。"
            "本批数据的最优值不说明实际实施后的动态响应。"
        )
        if spec.get("daily_traffic") and not SITE_CONSTRAINT.search(goal):
            scope += (
                f"将‘{columns[2]} 均为正整数’作为单独的可检验条件。"
                "按题设增加车道是计算情景。现场能否扩建须另列风险，不能由正整数推断。"
            )
    else:
        scope = (
            f"核对‘{columns[0]} 非空且唯一’。到达时刻与服务耗时应满足"
            f"‘{columns[1]} 和 {columns[2]} 均非负’。"
            "同刻可以有多条到达记录，排序规则不要求原表时间严格递增。"
            "各情形共用原始记录，按指定顺序和选台规则独立模拟。"
            "已给出同刻时的排序与选台规则，规则明确不代表存在同刻样本。"
            "初始空闲和选台顺序是题设，执行是否正确将按每位旅客的选台和等待时间复算。"
            "按给定序列逐人复算，不要求时间为整数。未规定异常阈值或现场对照时，"
            "将异常值影响和对现实队列的拟合能力写入局限，不能宣称已测。"
        )
    return (
        "\n题面已指定完整计算规则。请区分以下三类信息：\n"
        "题面明确指定的规则和参数是已知条件。数据画像不能代替对原件的检查。\n"
        + scope + "未实测的输入条件列为 to_verify，使用题面字段名，一条只写一个条件。"
        "缺失、越界、离群分别说明。‘未见明显异常’只是初步描述，不能据此假定所有数据无异常。"
        "异常判断要给出有依据的判定规则。没有依据时明确说明仍不能排除的风险。"
        "若仅有一个方案且与全局条件相同，无需重复列出方案特有假设。"
        "不能把 risks 中的可能情况反写成确定前提。超出本批计算范围的推断只可作为局限。"
        "保留用户和所选方案实际依赖的其他前提，不能把它们降格为风险。"
    )


@dataclass(frozen=True)
class CalculationInput:
    """A single versioned input and explicit rules, before computing any outcomes."""

    method: Calculator
    spec: dict[str, Any]
    path: str
    digest: str
    rows: list[dict[str, str]]
    places: int
    review_locations: str = ""


def _group_review_locations(
    path: str, text: str, rows: list[dict[str, str]], spec: Mapping[str, Any],
) -> str:
    """Point a reviewer to actual character positions, never to assumed row offsets.

    ws_read normalizes newlines. Only offer a boundary when a physical line
    maps to exactly one record and the whole holdout is contiguous in this
    upload. Never interpolate a cell into a reviewer instruction.
    """
    if len(text) <= 20_000:
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.removesuffix("\n").split("\n")
    if len(lines) != len(rows) + 1 or not all(lines):
        return ""
    group = spec["fields"][0]
    held = set(sorted({r[group] for r in rows})[-spec["groups"]:])
    boundary = next((i for i, row in enumerate(rows) if row[group] in held), None)
    if not boundary or any(r[group] not in held for r in rows[boundary:]):
        return ""
    # The header is line zero. The final training record is line boundary.
    start = sum(len(line) + 1 for line in lines[:boundary])
    width = len(lines[boundary]) + 1 + len(lines[boundary + 1])
    end = len(normalized.removesuffix("\n")) - len(lines[-1])
    return (
        f"\n仅供抽查原表 {path} 的 ws_read 定位："
        f"最后一条训练记录和首条测试记录在 offset={start}, limit={width}，"
        f"末条测试记录在 offset={end}, limit={len(lines[-1])}。"
        f"这些是本次原表的字符位置。仍按 {group} 整组划分，不能用行号截尾。"
    )


def calculation_input(
    goal: str, files: Sequence[str], uploads: Any, reader: Callable[[str], str],
) -> CalculationInput | None:
    if (not _single_output(goal) or not isinstance(uploads, list)
            or len(uploads) != 1 or not isinstance(uploads[0], Mapping)):
        return None
    name = str(uploads[0].get("name") or "")
    path = "data/" + name
    digest = str(uploads[0].get("sha256") or "")
    if (path not in files or not uploads[0].get("artifact_id") or name not in goal
            or not re.fullmatch(r"[\w-][\w.-]{0,100}\.csv", name, re.I)
            or not re.fullmatch("[0-9a-f]{64}", digest)):
        return None
    try:
        text = reader(path)
        if not text or len(text) > 400_000 or not _matches_digest(text, digest):
            return None
        rows = calc.read_records(text)
        match = _rule(goal, list(rows[0]))
        if not match:
            return None
        method, spec = match
        precision = re.findall(r"保留\s*" + _NUM + r"\s*位小数", goal)
        if len(precision) > 1 or (not precision and "位小数" in goal):
            return None
        places = _integer(precision[0]) if precision else 4
        if places > 12:
            return None
        locations = (
            _group_review_locations(path, text, rows, spec) if method == calc.majority else ""
        )
        return CalculationInput(method, spec, path, digest, rows, places, locations)
    except (*_INVALID, OSError):
        return None


def _extended_precision(source: CalculationInput) -> bool:
    """Select precision before generating the Decimal solver, after raw validation.

    Normal literals have at most 15 integer digits. With up to 22 fractional
    places two signed differences and an eight-place weight fit in 100 digits.
    Pair selection also cross-multiplies up to three factors of n*(n+1).
    """
    if source.method == calc.majority:
        return False
    fields = source.spec["fields"][1:]
    for row in source.rows:
        if source.method == calc.pair_gain and len(row[fields[1]]) > 8:
            return True
        if any(len(row[field]) > 24 or "e" in row[field].lower() for field in fields):
            return True
    return False


def _bounded_output(rows: list[dict[str, Any]], places: int) -> bool:
    """Do not register a mandatory comparison that cannot read the complete table."""
    # Include delimiters, CRLF, CSV quote doubling and a possible rounding carry.
    size = len(",".join(rows[0])) + 2
    for row in rows:
        size += len(row) + 1
        for value in row.values():
            if isinstance(value, Fraction):
                digits = len(str(abs(value.numerator) // value.denominator))
                size += digits + places + 3
            elif isinstance(value, str):
                size += len(value) + value.count('"') + 2
            else:
                size += len(str(value))
        if size > calc.RESULT_CHAR_LIMIT:
            return False
    return True


def _resumed_evidence(
    bound: Calculation, rows: list[dict[str, str]], scans: list[str], recorded: object,
) -> Calculation:
    """Reconstruct known historical formats from the raw input on resume only.

    Never copy or trim any part of the supplied evidence. Even the older
    wording must match the complete independently regenerated note.
    """
    if not isinstance(recorded, str) or not recorded or recorded == bound.evidence_note():
        return bound
    previous = list(scans)
    variants = []
    if bound.method == calc.rolling:
        previous[1] = previous[1].removesuffix(
            "仅判断原表首末日期间的连续性，不推断观测期外有无漏采。"
        )
        variants.append(previous)
    elif bound.method == calc.pair_gain:
        # Earlier reports checked string identity. Their successor added
        # feasible-pair counts before switching to integer-key diagnostics.
        name_row, = calc.check_observations(rows, bound.spec, {"id": "unique"})
        previous[1] = _scan_note(name_row)
        variants.append(previous)
        short, marker, _ = previous[-1].partition("按原表里程排序并独立计数，")
        if marker:
            variants.append([*previous[:-1], short])
    for lines in variants:
        candidate = replace(bound, input_measurement="\n" + "\n".join(lines))
        if candidate.evidence_note() == recorded:
            return candidate
    return bound


def _scan_note(item: Mapping[str, Any]) -> str:
    return f"原表扫描实测{item['name']}为 {item['value']}。{item['detail']}"


def bind_calculation(
    goal: str, files: Sequence[str], uploads: Any, reader: Callable[[str], str],
    *, recorded_evidence: object = None,
) -> Calculation | None:
    source = calculation_input(goal, files, uploads, reader)
    if not source:
        return None
    method, spec, rows = source.method, source.spec, source.rows
    try:
        reference = method(rows, spec)
        if not _bounded_output(reference[1], source.places):
            return None
        if _extended_precision(source):
            spec = {**spec, "extended_precision": True}
        # The initial validation judgement runs before the independent sandbox.
        # Give it the observed counts, without predicting the later verdict.
        measurement = [calc.measured_scope(rows, spec, reference)]
        scans: dict[Calculator, tuple[str, ...]] = {
            calc.majority: ("training", "seen", "binary") if spec.get("binary_feature")
                           else ("training", "seen"),
            calc.rolling: ("daily", "history", "daily_values"),
            calc.fifo: ("unique", "nonnegative"),
            calc.pair_gain: ("integer_ids", "positive_capacity", "feasible"),
            calc.weighted_ranks: ("unique", "varying"),
        }
        requested = {kind: kind for kind in scans[method]}
        for item in calc.check_observations(rows, spec, requested):
            measurement.append(_scan_note(item))
        votes = None
        boundary: list[int] = []
        time_counts = {}
        split_counts: dict[str, Any] = {}
        if method == calc.fifo:
            # fifo has already rejected negative times. Count exact zeros
            # separately from fractional values, even below reporting precision.
            for column in spec["fields"][1:]:
                values = [calc.number(row[column]) for row in rows]
                time_counts[column] = {
                    "zero": sum(v == 0 for v in values),
                    "fractional": sum(v.denominator != 1 for v in values),
                }
        if method == calc.majority:
            # Do not infer the constant prediction from a rounded accuracy.
            # In particular, the two test classes may have the same size.
            group, feature, target = spec["fields"]
            groups = sorted({row[group] for row in rows})
            held = set(groups[-spec["groups"]:])
            labels = [row[target] for row in rows if row[group] not in held]
            votes = (labels.count("1"), labels.count("2"))
            if spec.get("binary_feature"):
                # Order by feature first, actual label second. Test labels are
                # kept separate from the two training decisions at all times.
                frequencies = Counter(
                    (row[group] in held, row[feature], row[target]) for row in rows
                )
                split_counts["training_groups"] = len(groups) - len(held)
                for scope, testing in (("training", False), ("testing", True)):
                    split_counts[scope] = [
                        frequencies[testing, x, y] for x in ("1", "2") for y in ("1", "2")
                    ]
            if source.review_locations:
                boundary = [len(labels) - 1, len(labels)]
        bound = Calculation(
            method, spec, source.path, source.digest, reference, source.places,
            "\n" + "\n".join(measurement), votes,
            source.review_locations,
            _review_rows(source.path, list(rows[0]), rows, boundary),
            id_subject=identifier_subject(goal, spec["fields"][0]),
            response_subject=(
                daily_subject(goal, spec["fields"][1]) if method == calc.rolling else ""
            ),
            input_rows=len(rows), time_counts=time_counts, split_counts=split_counts,
            passenger_arrivals=bool(method == calc.fifo and re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(spec['fields'][1])}\s*"
                r"(?:为|是)[^。；，,]{0,12}旅客(?:的)?到达", goal,
            )),
        )
        return _resumed_evidence(bound, rows, measurement, recorded_evidence)
    except (*_INVALID, OSError):
        return None


_IMPORTS = '''"""Read-only independent verification of the delivered table and reported metrics."""
import csv, hashlib, io, json, math, re
# method imports
from fractions import Fraction
from pathlib import Path
from typing import Any

Reference = tuple[dict[str, Any], list[dict[str, Any]], str]

'''

_RUN = '''
def load_table(path, sha, limit=400_000):
    content = Path(path).read_bytes()
    if hashlib.sha256(content).hexdigest() != sha:
        raise ValueError("复算文件校验值不符")
    return read_records(content.decode("utf-8-sig"), limit=limit)

inputs = load_table(config["raw"], config["input_sha"])
outputs = load_table(config["output"], config["output_sha"], limit=RESULT_CHAR_LIMIT)
reference = calculate(inputs, config["spec"])
checks = compare_results(reference, outputs, config["metrics"], config["places"])
# observation checks
gaps = []
for key in config["unmeasured_ids"]:
    reason = "本脚本核对计算与交付表，未单独检验该假设的适用性。"
    if key in config["partial"]:
        reason = ("已分别核查原表分组和测试集的字段空白。"
                  "缺少外部采集台账，不能据此确认原始记录无漏采。")
    gaps.append(dict(id=key, reason=reason))
report = dict(checks=checks, unverified_assumptions=gaps)
print("OMM_METRICS_JSON:", json.dumps(report, ensure_ascii=False, allow_nan=False))
'''
