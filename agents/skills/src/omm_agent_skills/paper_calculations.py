"""Use measured, version-bound calculation facts in writing and review.

A result CSV may contain per-observation predictions but no aggregate error,
or a confusion matrix for one predictor but no baseline. Keep the identities
and units of the table, aggregate metrics and validation checks distinct.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from decimal import Decimal
from typing import Any, NamedTuple

from .calculation_checks import RESULT_CHAR_LIMIT, compare_results, fifo, number
from .calculation_claims import (
    numeric_role_issue,
    quality_claim_problem,
    rank_equivalence_problem,
    rank_text_fields,
    source_comparison_problem,
    time_count_problem,
)
from .calculation_programs import render_experiment
from .calculation_protocol import daily_subject, equivalent_table_rows
from .calculation_receipts import (
    TimeCounts,
    checked_calculation,
    classification_counts,
    daily_span,
    pending_verification,
    rank_agreement,
    reviewed_rerun,
    time_measurements,
)
from .csv_selection import bound_csv_rows
from .forecast_history import history_coverage
from .frozen_numbers import table_label_text, unsourced_numbers
from .stage_inputs import adopted_table, measured_cleaning_counts, planned_figure_name


def verified_calculation(
    experiment: Mapping[str, Any], validation: Mapping[str, Any],
    manifest: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Also require the exact table in the chapter's source manifest."""
    report = validation.get("robustness")
    if not isinstance(report, Mapping) or not isinstance(manifest, (list, tuple)):
        return None
    record = checked_calculation(experiment, report)
    return record if record and _manifest_has_table(record, manifest) else None


def _manifest_has_table(
    record: Mapping[str, Any], manifest: Sequence[Mapping[str, Any]],
) -> bool:
    candidates = [entry for entry in manifest if isinstance(entry, Mapping)
                  and entry.get("artifact_id") == record["artifact_id"]]
    if len(candidates) != 1:
        return False
    entry = candidates[0]
    table = entry.get("table")
    return (
        entry.get("stage") == "EXPERIMENTING" and entry.get("included") is True
        and entry.get("hash_verified") is True and entry.get("sha256") == record["sha256"]
        and entry.get("execution_status") == "passed" and isinstance(table, Mapping)
        and table.get("columns") == record["columns"] and type(table.get("rows")) is int
        and table["rows"] == record.get("rows")
    )


def figure_source_schema(
    experiment: Mapping[str, Any], manifest: Sequence[Mapping[str, Any]],
) -> dict[str, Any] | None:
    """Allow a verified file header to rule out a plot, never to certify a result.

    Even after a manual or disputed validation, the adopted table still has
    a known schema. Do not send metrics or row values to the writing path.
    """
    output = experiment.get("calculation_output_sha256")
    record = experiment.get("calculation_record")
    paths = experiment.get("adopted_output_paths")
    if (experiment.get("implementation_method") != "registered_calculation"
            or not reviewed_rerun(experiment) or not isinstance(paths, Mapping)
            or not isinstance(output, Mapping) or len(output) != 1
            or not isinstance(record, Mapping) or not isinstance(manifest, (tuple, list))):
        return None
    ident, digest = next(iter(output.items()))
    spec, columns = record.get("spec"), record.get("columns")
    table = {**record, "artifact_id": ident, "sha256": digest}
    if (not isinstance(ident, str) or not ident or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or paths.get(ident) not in ("results.csv", "results/results.csv")
            or not isinstance(spec, Mapping) or not isinstance(columns, list)
            or not columns or not all(isinstance(c, str) and c for c in columns)
            or not _manifest_has_table(table, manifest)):
        return None
    fields = spec.get("fields")
    if (not isinstance(fields, list) or not all(isinstance(f, str) and f for f in fields)
            or (record.get("method") in ("majority", "fifo") and len(fields) != 3)
            or (record.get("method") == "pair_gain" and "budget" not in spec)):
        return None
    return {"method": record.get("method"), "columns": columns,
            "spec": {k: spec[k] for k in ("fields", "budget") if k in spec}}


def chapter_calculation(
    record: Mapping[str, Any], experiment: Mapping[str, Any], validation: Mapping[str, Any],
) -> dict[str, Any]:
    """No synthetic row IDs. The full reviewer retains the source of each aggregate."""
    report = validation["robustness"]
    agreement = rank_agreement(record)
    clocks = time_measurements(record)
    history = history_coverage(record, report)
    return {
        "artifact_id": record["artifact_id"],
        "EXPERIMENTING.metrics": record["metrics"],
        **({"selected_ids": record["selected_ids"]} if record.get("selected_ids") else {}),
        **({"rank_cutoff": record["spec"]["top"],
            "rank_inputs": (record["spec"].get("fields") or [])[1:],
            "rank_weights": record["spec"].get("weights") or []}
           if record.get("method") == "weighted_ranks" else {}),
        **({"pair_budget": record["spec"]["budget"]}
           if record.get("method") == "pair_gain" else {}),
        **({"forecast_window": record["spec"]["window"]}
           if record.get("method") == "rolling" else {}),
        **({"checked_history_days": history.days} if history else {}),
        **({"rank_comparison": agreement.describe()} if agreement else {}),
        **({"input_times": [count.describe(key) for key, count in clocks.items()]}
           if clocks else {}),
        "calculation_scope": experiment["calculation_evidence"],
        "independent_checks": [
            {"id": c["id"], "passed": c["passed"], "detail": c.get("detail")}
            for c in report["checks"]
        ],
        "validation_summary": report.get("summary_text"),
        "verdict": validation.get("verdict"),
    }


def forecast_mae_pair(window: int, last: str, mean: str, *, aliases: bool = False) -> str:
    """Two explicitly labelled MAEs in the order defined by the rolling script."""
    if aliases:
        # These symbols exist only in the verified, unedited method section.
        return (
            rf"(?:其中[，,])?基于昨日实测值的预测方法（记为\$b_t\$）的MAE为{last}"
            rf"[，,]而?基于过去{window}[日天]均值的预测方法（记为\$m_t\$）的MAE为{mean}"
        )
    return (
        rf"昨日值预测方法的MAE为{last}[，,]而?过去{window}[日天]均值预测方法的MAE为{mean}"
    )


_MEAN_ADVANTAGE = r"[，,]表明使用历史均值进行预测在该测试期内具有更低的平均"


def clarify_mae(claim: str, window: int, pair: tuple[Decimal, Decimal]) -> str | None:
    """Disambiguate a comparison only if both exact MAEs support its direction."""
    if re.search(r"[\d.]\s+[\d.]", claim) or pair[1] >= pair[0]:
        return None
    value = r"([0-9]{1,20}(?:\.[0-9]{1,18})?)"
    match = re.fullmatch(
        r"(?:(?:实验)?结果(?:表明|显示)[，,])?" + forecast_mae_pair(window, value, value)
        + _MEAN_ADVANTAGE + "误差", "".join(claim.split()),
    )
    if match and tuple(map(Decimal, match.groups())) == pair and claim.endswith("平均误差"):
        return claim.removesuffix("平均误差") + "平均绝对误差"
    return None


def aggregate_pair(
    record: Mapping[str, Any], sources: Sequence[Mapping[str, str]],
) -> re.Pattern[str] | None:
    """Route exact paired aggregates to the full reviewer, never to a sampled CSV row.

    Called only with a verified calculation and its matching script. The source
    must also be present, intact and unique in the actual review context. Mixed
    claims, extra numbers, conversions and even rounded values stay on the
    ordinary path. This identifies a source, not a favourable verdict.
    """
    metrics = record["metrics"]
    bodies = [s.get("text") for s in sources if s.get("id") == "EXPERIMENTING.metrics"]
    if bodies != [json.dumps(metrics, ensure_ascii=False)]:
        return None
    spec = record["spec"]
    keys = spec["metrics"]
    if len(keys) < 2 or record["method"] not in ("fifo", "rolling", "majority"):
        return None

    def number(key: str) -> str:
        raw = format(Decimal(str(metrics[key])), "f")
        if "." in raw:
            raw = raw.rstrip("0").rstrip(".")
        literal = re.escape(raw) + (r"0*" if "." in raw else r"(?:\.0+)?")
        return rf"(?:{literal}|\${literal}\$)"

    first, second = keys[:2]
    x, y = number(first), number(second)
    join = r"(?:[，,、；;](?:而)?|和|与)"
    lead = r"(?:(?:实验)?结果(?:表明|显示)[，,]|经检验[，,])?"
    a, b = re.escape(first), re.escape(second)
    names = rf"(?:{a}|`{a}`)(?:为|=){x}{join}(?:{b}|`{b}`)(?:为|=){y}"
    alternatives = [names]
    if record["method"] == "fifo":
        left, right = spec["servers"]
        unit = re.escape(spec.get("time_unit", ""))

        def servers(n: int) -> str:
            label = {1: "单", 2: "双"}.get(n)
            return rf"(?:{n}个|{label})服务台" if label else rf"{n}个服务台"

        setting = r"(?:的|时|(?:情形|配置|情况)下(?:的|[，,])?)?"
        pair = (
            rf"{servers(left)}{setting}平均等待时间为{x}{unit}{join}"
            rf"{servers(right)}(?:{setting}平均等待时间|时)?为{y}{unit}"
        )
        # ChapterTableReview separately requires the intact, unique table
        # in this section before routing any explicit reference to 表 1.
        alternatives.append(
            r"(?:(?:根据|如)?表1所示[，,]|表1展示了两种配置下的平均等待时间[：:])?" + pair
        )
        sample = r"在(?:当前|给定|本次)(?:数据集|样本|序列|模拟)(?:下|上|中)[，,]"
        alternatives.append(sample + pair)
        waits = _displayed_waits(record)
        if waits and waits[left] > waits[right]:
            alternatives.append(
                r"在使用相同(?:旅客|顾客)序列的情况下[，,]"
                rf"设置{servers(left)}时的?平均等待时间为{x}{unit}{join}"
                rf"设置{servers(right)}时的?平均等待时间下降至{y}{unit}"
            )
        if waits and waits[max(waits)] < waits[min(waits)]:
            if abs(left - right) == 1:
                alternatives.append("本次模拟中，增加一个服务台后平均等待时间较短")
            decrease = r"增加服务台数量(?:可|可以)?(?:有效)?缩短(?:了)?旅客的?平均等待时间"
            alternatives += [
                r"(?:该结果表明[，,])?" + sample + decrease,
                sample + pair + r"[，,]说明在该(?:特定)?序列下[，,]" + decrease,
            ]
        alternatives.append(
            r"(?:表1展示了两种情形下的结果[：:])?"
            rf"{servers(left)}平均等待时间为`{a}={x}`{unit}{join}"
            rf"{servers(right)}平均等待时间为`{b}={y}`{unit}"
        )
    elif record["method"] == "rolling":
        window = spec["window"]
        pair = forecast_mae_pair(window, x, y)
        if contrast := forecast_test_contrast(record):
            alternatives.append(re.escape("".join(contrast.split())))
            alternatives.append(pair + _MEAN_ADVANTAGE + "绝对误差")
            alternatives.extend([
                rf"两种方法的误差分别为\x60{a}={x}\x60{join}\x60{b}={y}\x60[，,]"
                rf"表明使用过去{window}[日天]均值进行预测的误差略低于昨日值基线方法",
                rf"基于昨日值的预测方法平均绝对误差为{x}{join}基于{window}[日天]均值的预测方法"
                rf"平均绝对误差为{y}[，,]表明使用历史均值进行预测在该测试期内具有更小的误差",
            ])
        alternatives.extend([
            pair, forecast_mae_pair(window, x, y, aliases=True),
            rf"表1所示为基于昨日值与过去{window}[日天]均值的一步预测方法"
            r"在测试期的平均绝对误差（MAE）结果",
            rf"使用昨日值作为预测依据的模型平均绝对误差为{x}{join}"
            rf"使用过去{window}[日天]均值的模型平均绝对误差为{y}",
            rf"两种方法在测试期内的平均绝对误差分别为{names}",
        ])
    elif spec.get("match_roles") and spec.get("point_outcome"):
        alternatives.append(
            rf"全局基线(?:模型)?的?预测准确率为{x}{join}"
            rf"按发球方分类的模型(?:的)?准确率为{y}"
        )
    if comparison := _forecast_comparison(record) or _wait_comparison(record):
        # The same precision and metric order as the typeset summary. The
        # independent reviewer still has to check the direction.
        alternatives.append(re.escape("".join(comparison.removesuffix("。").split())))
    if observation := abstract_observation(record):
        # Includes the observed test size or configured window/station counts.
        # Match the whole sentence only, including its precision and units.
        alternatives.append(re.escape("".join(observation.removesuffix("。").split())))
    return re.compile(lead + "(?:" + "|".join(alternatives) + ")。?")


def _input_extrema(
    record: Mapping[str, Any], upload: str, reader: Callable[[str], str] | None,
) -> dict[str, Any]:
    """Locate the actual endpoints of each scaled field in the complete upload.

    The width in a validation receipt cannot identify either endpoint. Keep
    the original spellings and one-based data records for independent review.
    """
    if record["method"] != "weighted_ranks" or reader is None:
        return {}
    fields = record["spec"]["fields"]
    try:
        table = bound_csv_rows(
            reader("data/" + upload), record["input_sha256"], record["rows"], limit=400_000,
        )
        if not table or len(fields) != 3:
            return {}
        header, rows = table
        if len(header) != len(fields) or set(header) != set(fields):
            return {}
        ids = [row[header.index(fields[0])] for row in rows]
        if not all(ids) or len(set(ids)) != len(ids):
            return {}
        result = {}
        for field in fields[1:]:
            column = header.index(field)
            values = [number(row[column]) for row in rows]
            low, high = values.index(min(values)), values.index(max(values))
            if low == high:
                return {}
            result[field] = {
                "min": rows[low][column], "min_row": low + 1,
                "max": rows[high][column], "max_row": high + 1,
            }
    except (ValueError, OSError):
        return {}
    return {"raw_extrema": result, "input_sha256": record["input_sha256"]}


def _waiting_population(
    record: Mapping[str, Any], experiment: Mapping[str, Any], reader: Callable[[str], str] | None,
) -> dict[str, Any]:
    """Reconcile the mean's denominator and zero waits against both complete files.

    A rounded zero in a CSV cell need not be an immediate service start.
    Count exact zeros from the original times only after rechecking every row,
    the tie-breaking station IDs and both reported means.
    """
    if not reader or not _service_pair(record):
        return {}
    try:
        uploads = experiment["replay_inputs"]["attachments"]
        output = experiment["adopted_output_paths"][record["artifact_id"]]
        if (len(uploads) != 1 or uploads[0]["sha256"] != record["input_sha256"]
                or output not in ("results.csv", "results/results.csv")):
            return {}
        uploaded = bound_csv_rows(
            reader("data/" + uploads[0]["name"]), record["input_sha256"], record["rows"],
            limit=400_000,
        )
        delivered = bound_csv_rows(
            reader(output), record["sha256"], record["rows"], limit=RESULT_CHAR_LIMIT,
        )
        spec = record["spec"]
        if (not uploaded or not delivered or list(delivered[0]) != record["columns"]
                or sorted(uploaded[0]) != sorted(spec["fields"])):
            return {}
        reference = fifo([dict(zip(uploaded[0], row, strict=True)) for row in uploaded[1]], spec)
        actual = [dict(zip(delivered[0], row, strict=True)) for row in delivered[1]]
        checks = compare_results(reference, actual, record["metrics"], record["places"])
        if not checks or not all(row["passed"] is True for row in checks):
            return {}
        return {
            "waiting_population": {
                "input_sha256": record["input_sha256"], "result_sha256": record["sha256"],
                "denominator": len(reference[1]),
                "exact_zero_waits": {
                    name: sum(row[name] == 0 for row in reference[1]) for name in spec["metrics"]
                },
            },
        }
    except (KeyError, IndexError, ValueError, TypeError, OSError, ArithmeticError):
        return {}


class _AdoptedProgram(NamedTuple):
    source_id: str
    path: str
    legacy_pairs: bool


def _adopted_program(
    record: Mapping[str, Any], experiment: Mapping[str, Any], evidence: Mapping[str, Any],
) -> _AdoptedProgram | None:
    """Identify the adopted implementation by its complete source and manifest digest."""
    report = experiment.get("sandbox_report")
    replay = experiment.get("replay_inputs")
    if (not isinstance(report, Mapping) or report.get("status") != "passed"
            or not isinstance(replay, Mapping) or not report.get("final_code_artifact")
            or experiment.get("script_path") != "experiment.py"):
        return None
    script = report["final_code_artifact"]
    manifest = evidence.get("manifest")
    sources = evidence.get("sources")
    if (not isinstance(script, str) or not script.strip()
            or not isinstance(manifest, (list, tuple)) or not isinstance(sources, (list, tuple))
            or not all(isinstance(row, Mapping) for row in (*manifest, *sources))):
        return None
    entries = [row for row in manifest if row.get("artifact_id") == script]
    if len(entries) != 1:
        return None
    entry = entries[0]
    if (entry.get("stage") != "EXPERIMENTING" or entry.get("name") != "experiment.py"
            or entry.get("included") is not True or entry.get("hash_verified") is not True
            or entry.get("truncated") is not False or entry.get("execution_status") != "passed"):
        return None
    cleaned = replay.get("cleaned")
    pins = cleaned or replay.get("attachments")
    if (not isinstance(pins, list) or len(pins) != 1 or not isinstance(pins[0], Mapping)
            or not pins[0].get("artifact_id")):
        return None
    pin = pins[0]
    path = pin.get("path") if cleaned else "data/" + str(pin.get("name") or "")
    digest = pin.get("sha256")
    if not isinstance(path, str) or not isinstance(digest, str):
        return None
    code = render_experiment(record["method"], record["spec"], path, digest, record["places"])
    source_id = f"artifact:{script}"
    bodies = [s.get("text") for s in sources if s.get("id") == source_id]
    legacy_pairs = False
    if code and bodies != [code] and record["method"] in ("rolling", "pair_gain"):
        legacy_pairs = record["method"] == "pair_gain"
        code = render_experiment(
            record["method"], record["spec"], path, digest, record["places"],
            legacy_dates=not legacy_pairs, legacy_pairs=legacy_pairs,
        )
    if (not code or bodies != [code]
            or hashlib.sha256(code.encode("utf8")).hexdigest() != entry.get("sha256")):
        return None
    return _AdoptedProgram(source_id, path, legacy_pairs)


def writing_method(
    record: Mapping[str, Any], experiment: Mapping[str, Any], evidence: Mapping[str, Any],
) -> tuple[str, str] | None:
    """Do not describe an optimization that the saved experiment did not run."""
    if record["method"] != "pair_gain":
        return method_section(record)
    program = _adopted_program(record, experiment, evidence)
    return method_section(record, legacy_pairs=program.legacy_pairs) if program else None


def procedure_sources(
    record: Mapping[str, Any], experiment: Mapping[str, Any], evidence: Mapping[str, Any],
    scopes: Sequence[Mapping[str, str]], preparation: Mapping[str, Any],
    decisions: Mapping[str, str], reader: Callable[[str], str] | None, *, goal: str = "",
) -> dict[str, dict[str, str]]:
    """Match complete, unedited definitions to the actual program and input."""
    program = _adopted_program(record, experiment, evidence)
    if not program:
        return {}
    source_id, path, legacy_pairs = program
    result = {}
    texts: dict[str, str] = {}
    for scope in scopes:
        if (not isinstance(scope, Mapping) or not isinstance(scope.get("id"), str)
                or not isinstance(scope.get("text"), str) or scope["id"] in texts):
            return {}
        texts[scope["id"]] = scope["text"]
    method = method_section(record, legacy_pairs=legacy_pairs)
    if method and texts.get("section_2") == method[0]:
        rule = {
            "script_source": source_id, "rule": record["method"],
            "spec": record["spec"], "places": record["places"],
        }
        if record["method"] == "rolling":
            response = record["spec"]["fields"][1]
            if span := daily_span(record):
                rule["input_rows"] = span.input_rows
                rule["test_interval"] = span.interval()
            if subject := daily_subject(goal, response):
                rule["daily_response"] = {"field": response, "declared_count": subject}
        if record["method"] == "fifo":
            rule.update(_waiting_population(record, experiment, reader))
        if record["method"] == "pair_gain":
            rule["screen_before_pairing"] = not legacy_pairs
        result["section_2"] = {
            "id": "EXPERIMENTING.calculation_rule",
            "role": "第2章算法与符号应对照本轮执行脚本。计算步骤不能仅由结果表倒推。",
            "text": json.dumps(rule, ensure_ascii=False, separators=(",", ":")),
        }
    if "section_1" in texts:
        intro = input_section(record, preparation, experiment, decisions, reader=reader)
        if intro and texts["section_1"] == intro[0]:
            table = preparation["cleaning"]["table_receipt"]
            upload = experiment["replay_inputs"]["attachments"][0]["name"]
            result["section_1"] = {
                "id": "DATA_PREPARATION.calculation_input",
                "role": "第1章输入范围由已采用的文件、表头和逐条核对记录提供。"
                        "核对限于所给记录，不表明采集无遗漏。",
                "text": json.dumps({
                    "upload": upload, "used": path,
                    "rows": table["rows"], "columns": table["header"].split(","),
                    "same_bytes": record["input_sha256"] == table["sha256"],
                    "same_records": True, "script_source": source_id,
                    **_input_extrema(record, upload, reader),
                }, ensure_ascii=False, separators=(",", ":")),
            }
    return result


def short_report_preview(
    record: Mapping[str, Any], intro: tuple[str, str] | None,
    experiment: Mapping[str, Any], validation: Mapping[str, Any],
    evidence: Mapping[str, Any], allowed: set[str],
) -> str:
    """Only shorten planning when the complete input, procedure and table are available.

    The editor still decides whether the structure covers the user's request.
    Page fitting and independent reviews keep their full inputs.
    """
    report = validation.get("robustness")
    if (not intro or validation.get("verdict") != "pass" or validation.get("unlinked_assumptions")
            or not isinstance(report, Mapping) or pending_verification(report)
            or evidence.get("status") != "verified" or evidence.get("issues")
            or any(not isinstance(review := stage.get("review"), Mapping)
                   or review.get("findings") or review.get("reportable_checks")
                   for stage in (experiment, report))):
        return ""
    method = writing_method(record, experiment, evidence)
    table = summary_table(record)
    if not method or not table or any(
        unsourced_numbers(text, allowed) for text in (intro[0], method[0], table)
    ):
        return ""
    scopes = [{"id": "section_2", "text": method[0]}]
    if "section_2" not in procedure_sources(record, experiment, evidence, scopes, {}, {}, None):
        return ""
    return (
        f"1 问题与数据\n{intro[0]}\n\n2 计算方法与假设\n{method[0]}\n\n"
        f"3 结果、复核与局限\n{table}"
    )


_REPORT_SCOPE = {
    "weighted_ranks": (
        "同一批对象按两套权重计算得分及排名，比较主方案首名与前列成员重合数",
        "更换样本、补充背景变量或剔除极端观测后的名次",
    ),
    "majority": (
        "按题面划分的测试记录上两条计票规则的准确率及指定规则的混淆矩阵",
        "换一批测试组的表现、差异的显著性和特征的因果作用",
    ),
    "rolling": (
        "给定历史和测试期内逐步更新的一步预测及两种方法的平均绝对误差",
        "未来其他时段的表现、固定起点的多步预测效果",
    ),
    "fifo": (
        "给定到达和服务记录下各配置的等待时间及其均值",
        "更换客流分布后的长期稳态表现",
    ),
    "pair_gain": (
        "给定对象、收益和约束下的可行组合、目标值及择优结果",
        "更换投入条件或收益参数后的最优解",
    ),
}


_REPLAY_TARGETS = {
    "weighted_ranks": (
        "逐行核对各对象在两套权重下的得分与名次，并分别核对主方案最高分和前列成员重合数"
    ),
    "majority": "核对各类预测的混淆矩阵计数，并分别核对两种计票规则的准确率和测试记录数",
    "rolling": "逐日核对测试期的实际值与两组预测值，并分别核对两种方法的平均绝对误差",
    "fifo": "核对各服务台配置下每条记录的等待时间，并分别核对各配置的平均等待时间",
    "pair_gain": "重新枚举不同路段的组合，核对所选编号、总里程及单车道负荷下降量之和",
}


def replay_statement(method: str) -> str:
    """For the manifest-bound short report only, never a substitute for checking the data."""
    target = _REPLAY_TARGETS.get(method)
    if not target:
        return ""
    return f"独立复核从上传原表出发，{target}，交付表与汇总指标均与各自的复算结果相符。"


def short_report_scope(record: Mapping[str, Any]) -> str:
    """Map the verified table and aggregates to the question they can answer.

    Used only as context for the editor and writer, never as evidence or a
    replacement for their decisions, the original question or a request.
    """
    scope = _REPORT_SCOPE.get(record["method"])
    if not scope:
        return ""
    return (
        "\n本轮计算覆盖范围（逐项对照题面，若有遗漏以原任务为准）\n"
        f"计算对象：{scope[0]}。\n"
        "交付表字段：" + "、".join(record["columns"]) + "。\n"
        "原表用于复算。计算生成的列须与独立复算结果比较，不能说与原始数据相同。\n"
        "另行核对的汇总指标：" + "、".join(record["metrics"]) + "。\n"
        "待核对的复核说明：" + replay_statement(record["method"]) + "\n"
        f"这份结果本身无法判断：{scope[1]}。若原任务未要求且正文未断言这些结果，"
        "请在局限中交代，不作为本轮计算的待补证据。若有明确要求或相关断言，仍须逐项核实。"
    )


def short_outline_problems(answer: Mapping[str, Any]) -> list[str]:
    if answer["decision"] == "expand":
        if not any(note.strip() for note in answer["evidence_gaps"]):
            return ["请说明需要补充的证据或结构要求。"]
        return []
    title, keywords = answer["title"].strip(), [k.strip() for k in answer["keywords"]]
    if (not 4 <= len(title) <= 100 or not 2 <= len(keywords) <= 6
            or len(set(keywords)) != len(keywords) or not all(1 <= len(k) <= 32 for k in keywords)
            or any(re.search(r"[\r\n#`<>|]", s) for s in [title, *keywords])):
        return ["请用纯文本给出完整的短篇题名和 2 至 6 个不重复的关键词。"]
    return []


COUNT_TOKEN = r"[0-9]{1,6}|[一二两三四五六七八九十]"
_DAYS = rf"({COUNT_TOKEN})(?:天|日)"
_PERIOD = re.compile(
    r"(?:以|选取|将|取)?(?:原表|序列)?(?:的)?最后" + _DAYS + r"(?:作为|为|作)测试(?:集|期)"
    r"|测试(?:集|期)(?:为|是|选取)(?:序列)?(?:的)?最后" + _DAYS
)
_WINDOW_MEAN = r"(?:实际值|实测值)?的?(?:移动|滚动|算术)?(?:平均值|均值)"
_WINDOW = re.compile(r"(?:过去|此前|前)" + _DAYS + _WINDOW_MEAN)


def parse_count_token(token: str) -> int:
    """Read Arabic digits or a Chinese numeral already matched by COUNT_TOKEN."""
    if token.isascii():
        return int(token)
    return "一二三四五六七八九十".index(token.replace("两", "二")) + 1


def forecast_span_issue(text: str, spans: tuple[int, int] | None) -> str:
    """A number on the allowlist may name the wrong role, e.g. a swapped horizon."""
    if not spans:
        return ""
    size, window = spans
    for fragment in _CLAUSE.split(text):
        clause = "".join(fragment.split())
        if re.search(
            r"不|未|假设|若|如果|是否|可能|建议|改为|计划|例如|尝试|[？?“”「」\x22]", clause,
        ):
            continue
        for pattern, expected, role in (
            (_PERIOD, size, "序列末尾的测试天数"), (_WINDOW, window, "均值窗口天数"),
        ):
            for match in pattern.finditer(clause):
                token = next(t for t in match.groups() if t)
                if parse_count_token(token) != expected:
                    return (f"按逐日复算记录，{role}为 {expected}。"
                            "请区分测试期与每次预测的历史窗口。")
        if re.search(r"(?:针对|对|预测)测试期前" + _DAYS + r"(?:的)?(?:逐日|一步)?预测", clause):
            return (
                f"“测试期前”无法区分测试期内外。请写明测试期是序列最后 {size} 天，"
                f"逐日均值使用预测日之前的 {window} 天。"
            )
    return ""


def short_result_problems(
    answer: Mapping[str, Any], allowed: set[str], *, weight_swap: bool = False,
    forecast_mae_only: bool = False, ranks_changed: bool = False, replay: str = "",
    spans: tuple[int, int] | None = None, text_fields: tuple[str, str, str] | None = None,
    time_counts: Mapping[str, TimeCounts] | None = None,
) -> list[str]:
    """The fixed table and observed tally are never regenerated by the writer."""
    if any(not row["detail"].strip() for row in answer["evidence_requests"]):
        return ["缺少依据时请具体写明缺项，没有缺项时返回空数组。"]
    paragraphs = [answer[k].strip() for k in ("interpretation", "verification", "limits")]
    if not paragraphs[1] and replay:
        paragraphs[1] = replay
    if len(set(paragraphs)) != len(paragraphs):
        return ["请分别说明结果含义、实际复核的范围以及局限，不要重复。"]
    issues = []
    for field, part in zip(
        ("interpretation", "verification", "limits", "digest"),
        [*paragraphs, answer["digest"].strip()], strict=True,
    ):
        if field == "verification" and replay and re.search(
            r"预排复核句|待核对的复核说明|复核句(?:已|与|为)|^verification\b", part,
        ):
            issue = (
                '复核说明与记录一致时填写空字符串 ""，不要评论写作过程。'
                "若有冲突，写明实际检查和问题，并在 evidence_requests 中保留缺项。"
            )
        elif mismatch := forecast_span_issue(part, spans):
            issue = mismatch
        elif roles := numeric_role_issue(part, text_fields):
            issue = roles
        elif replay and (origin := source_comparison_problem(part)):
            issue = origin
        elif time_counts and (timing := time_count_problem(part, time_counts)):
            issue = timing
        elif concern := quality_claim_problem(part):
            issue = concern
        elif ranks_changed and (conflict := rank_equivalence_problem(part)):
            issue = conflict
        elif unsupported_feature_strength(part):
            issue = "请分开说明实测结果和局限。两种计票规则的差异不能量化特征依赖强度。"
        elif problem := _inference_problem(
            part, weight_swap=weight_swap, forecast_mae_only=forecast_mae_only,
        ):
            issue = problem
        elif (len(part) < 8 or not part.endswith("。")
                or re.search(r"[\r\n|#$`<>{}\\]|^[*+-] |^\d+(?:、|\. )|表\s*(?!\s*1(?!\d))\d",
                             table_label_text(part))
                or re.search(
                    r"(?:检验|检查|核对|复算|通过|失败|共)[^，。]{0,8}"
                    r"[一二三四五六七八九十百零\d]+[ \t]*项", part,
                )):
            issue = "各段只写完整的纯文本陈述句。表 1 和检验计数已有定稿，不要重列。"
        elif unsourced_numbers(part, allowed):
            issue = "存在核对记录以外的数字，请只解释给定指标，不另算差值、百分比或案例。"
        else:
            continue
        issues.append(f"请修改 $.{field}。" + issue)
    return issues


def prose_repair_excerpt(previous: str, error: str) -> str:
    """Avoid priming a verbatim copy of rejected prose on the one repair call.

    Keep valid fields and evidence requests, including requests from a rejected
    draft. The complete new reply still has to pass every check. Syntax and
    schema failures need the original excerpt for diagnosis.
    """
    if not error.startswith("请修改 $."):
        return previous[:2000]
    try:
        draft = json.loads(previous)
    except (ValueError, RecursionError):
        return previous[:2000]
    if not isinstance(draft, dict):
        return previous[:2000]
    fields = re.findall(
        r"(?:^|; )请修改 \$\.(interpretation|verification|limits|digest|purpose|method)。", error,
    )
    if not fields or not all(isinstance(draft.get(key), str) for key in fields):
        return previous[:2000]
    kept = {key: value for key, value in draft.items() if key not in fields}
    return (
        "请根据原始材料重新撰写 " + "、".join(fields) + "，完整返回所有字段。"
        "上轮这些字段的原文已省略，其余内容供参考。\n"
        + json.dumps(kept, ensure_ascii=False)
    )[:2000]


_CLAUSE = re.compile(r"[。；，,！\n]|但是?|然而|却|因此|所以|从而|并且|同时")
_UNTESTED_SUBJECT = (
    r"(?:(?:模型|方法)(?:的)?(?:样本外)?(?:泛化能力|稳健性|稳定性)|"
    r"(?:(?:准确率|结果|两者|组间)?差异的?)?(?:统计)?显著性|因果(?:关系|效应))"
)
_NO_TEST = re.compile(
    rf"(?:且|也|亦)?(?:本研究|本次|本轮|本文)?(?:尚未|并未|未|没有)对{_UNTESTED_SUBJECT}"
    rf"(?:[或与及和、]{_UNTESTED_SUBJECT}){{0,3}}(?:做|作|进行|开展|实施)(?:了|过)?"
    r"(?:进一步|单独|独立|正式)?(?:验证|检验|评估|分析)"
)


def unsupported_feature_strength(text: str) -> bool:
    """A comparison of two fixed rules is not a measurement of feature importance."""
    for clause in _CLAUSE.split(text):
        phrase = "".join(clause.split())
        if re.search(r"不|未|无|否|没有|尚待|可能|假如|如果|或许", phrase):
            continue
        if re.fullmatch(
            r"(?:(?:这|结果|差异|这一差异)?(?:表明|反映|显示|说明|证明|意味着)(?:了)?)?"
            r"(?:该|分组|预测|分类)?模型对[\u4e00-\u9fffa-zA-Z0-9_`]{1,36}"
            r"(?:有|具有|存在|表现出)(?:很强|较强|高度|强烈|强)的?依赖(?:性|关系)?",
            phrase,
        ):
            return True
    return False


def unsupported_model_stability(text: str) -> bool:
    """Distinguish a general assurance from a measured comparison or a limitation."""
    for clause in _CLAUSE.split(text):
        phrase = "".join(clause.split())
        if re.search(
            r"不能|不得|不应|无法|不足以|尚无|未|没有|并非|不(?:能|足|代表|意味|等于|说明)|"
            r"难以|是否|尚待|假设|假如|若|如果|可能|或许|能否|误称|错误|有待|还需|需验证", phrase,
        ):
            continue
        if re.search(
            r"(?:体现|证明|说明|表明)了?该?(?:评价方法|模型|评价体系)的?(?:稳定|稳健)性$"
            rf"|前(?:{COUNT_TOKEN})名的?(?:选取|排名|成员)不受权重(?:变化|调整)影响$"
            r"|模型实现稳定(?:、结果可靠)?$"
            r"|(?:模型|方法)(?:在(?:(?:当前|本次|本批)(?:样本|数据)中|(?:本次)?测试期内))?"
            r"表现(?:稳定|稳健|鲁棒)$"
            r"|(?:预测|方法|模型|基线|误差|结果|排名|评价体系)(?:的)?(?:表现|性能|能力)?"
            r"(?:对权重(?:变化|变动|调整)|在(?:不同|其他|各种)权重(?:设置|组合|配置)?下)?"
            r"(?:(?:具有|具备|表现出|体现出|显示出)(?:了)?(?:(?:更|较|很)?[高强好]|一定)"
            r"的?(?:预测)?(?:稳定|稳健|鲁棒)性"
            r"|(?:稳健|稳定|鲁棒)性(?:良好|较[高强好]|更[高强好]|优[秀异])"
            r"|(?:较为|更为|更加|相对|更|较)(?:稳定|稳健|鲁棒))(?:可靠)?$", phrase,
        ):
            return True
    return False


_MEASURED_EFFECT = re.compile(
    r"(?:显著(?:地)?(?:有效|改[进善]|优于|高于|低于|提升|提高|增强|下降|降低|减少|缩短|差异|影响|变动)"
    r"|(?:达到|具有|具备|存在)(?:了)?(?:统计学?|统计上的?)?显著性"
    r"|(?:结果|提升|改善|差异|影响|效果)(?:并不|不|非常|十分|均|较)?显著$"
    r"|(?:差异|影响|效果)(?:有|具有)统计学意义|(?:有|具有|存在|证明了?)因果(?:关系|效应))"
)


_IMPORTANCE = re.compile(
    r"(?:具有|具备|有|体现出)(?:相同|相等|同等|不同)的?重要性"
    r"|(?:具有|体现出|发挥)(?:了)?(?:相似|同等|相当)的?贡献"
    r"|重要性(?:基本|大致)?(?:相同|相等|相当|一致|不同|更高|更低|不相上下)"
    r"|(?:相对)?重要性对(?:全部|整体)?(?:排名|名次|排序)(?:的)?影响(?:有限|很小|较小|较大)"
    r"|(?:两[者项]|二者|指标|维度|因素)(?:均|都)?(?:同样|同等|一样|更为?)重要"
)


def _inference_problem(
    text: str, *, direct: bool = False, weight_swap: bool = False, forecast_mae_only: bool = False,
) -> str:
    """A reason to request a clearer draft, never to discard a review finding."""
    for clause in _CLAUSE.split(text):
        compact = "".join(clause.split())
        if _NO_TEST.fullmatch(compact) or re.fullmatch(
            r"(?:若|如果|假如)(?:某列|某一列|数据中|样本中|原表中)?"
            r"(?:存在|含有|出现)显著的?(?:离群值|异常值)", compact,
        ):
            continue
        excerpt = json.dumps(clause.strip()[:72], ensure_ascii=False)
        if (forecast_mae_only and re.search(
            r"平均偏差(?!的?绝对值|的?幅度)|平均(?:每天|每日)?的?(?:预测)?误差"
            r"(?=为|是|比|低于|小于|高于|大于|等于|相同|更[低高小大]|较[小大低高]|分别)|"
            r"不具备(?:向|在)?(?:推广|泛化)|每(?:一)?天(?:都|均)(?:更|优于)|"
            r"(?:存在|具有|表明|说明)(?:系统性|持续)?(?:高估|低估)",
            clause,
        ) and not re.search(
            r"不能|不应|未测|未做|无法|难以|并非|不代表|不意味|不等于|不是|有待|"
            r"未能|尚无|没有证据|是否|可能|若|如果|误称|[“”「」\x22]", clause,
        )):
            return (
                f"原文片段 {excerpt}。请使用“平均绝对误差”或“误差的平均大小”。"
                "它不反映偏差方向，不能判断逐日胜负或其他时段能否适用。"
            )
        if (weight_swap and _IMPORTANCE.search("".join(clause.split()))
                and not re.search(
                    r"不能|不得|不应|不代表|不意味|不等于|并非|不说明|难以|无法|未能|未证明|"
                    r"不足以|尚无|没有证据|假设|如果|若|可能|是否|假定|设定|预设|题设|题面|"
                    r"能否|有待|需验证|错误|误称|[“”「」\x22]", clause,
                )):
            return (
                f"原文片段 {excerpt}。权重是给定的计算参数。"
                "交换权重只比较成员和名次，未测量两项指标在实际问题中的相对重要性或贡献。"
            )
        if unsupported_model_stability(clause):
            return (
                f"原文片段 {excerpt}。请只比较本次实测值，"
                "不要由一次对照、重合情况或均值断言模型稳定或普遍稳健。"
                + ("也不能由名次推断两项指标的重要性。" if weight_swap else "")
            )
        if direct and (
            not _MEASURED_EFFECT.search("".join(clause.split()))
            or re.search(
                r"是否|能否|若|假如|如果|可能|有待|尚待|需要|建议|拟进行|有无|误称|"
                r"(?:缺乏|没有|尚无)(?:充分)?证据", clause,
            )
        ):
            continue
        if not re.search(
            r"显著|统计学意义|因果(?:关系|效应|性|推断)|"
            r"(?:证明|验证|表明|说明|显示|具备|具有).{0,10}(?:稳健|泛化)", clause,
        ):
            continue
        # "没有显著差异" is itself a statistical claim. A qualification
        # must concern the lack of a test or the limits of the inference.
        if not re.search(
            r"不能|不应|无从|不足以|无法|难以|不(?:代表|意味|等于|涉及|构成)|"
            r"(?:未|没有)(?:能|曾)?(?:做|作|进行|开展|实施|检验|验证|证明|评估|推断|确认|涉及)|"
            r"未经.{0,8}(?:检验|验证|评估)|尚无.{0,12}(?:证据|依据|检验)", clause,
        ):
            return (
                f"原文片段 {excerpt}。只解释给定样本中的实测差异。"
                "复算不能证明统计显著性、因果或泛化能力。未做检验时也不能声称差异不显著。"
            )
    return ""


def calculation_prose_problem(
    text: str, *, weight_swap: bool = False, forecast_mae_only: bool = False,
) -> str:
    """Apply the same evidence limits after a fallback to the general editor.

    General text may discuss proposed tests. Require an explicit claim,
    not a bare mention of a test or a recommendation for future work.
    """
    if problem := quality_claim_problem(text):
        return problem
    if unsupported_feature_strength(text):
        return "两种计票规则的准确率差异不能证明模型对特征的依赖强度。"
    return _inference_problem(
        text, direct=True, weight_swap=weight_swap, forecast_mae_only=forecast_mae_only,
    )


def abstract_scope(record: Mapping[str, Any]) -> str:
    """Keep the abstract about this comparison, without borrowing another task's split."""
    return {
        "weighted_ranks": "按给定权重比较同一批对象，再交换权重。"
                          "方法用“按给定权重加权并交换权重作对照”概括，具体系数已列在正文。"
                          "说明适用范围时用“本批对象”和“给定指标”。",
        "majority": "用“留出组”和“测试记录”说明范围，点明预测单位。"
                    "两条计票规则共用训练和测试划分。",
        "rolling": "按实际划分，用“测试期”和“历史窗口”概括逐日预测范围。",
        "pair_gain": "限于给定候选集和预算，说明实际的可行性核查及择优办法。",
        "fifo": "按给定到达和服务记录说明比较范围，不推断长期分布。",
    }.get(record["method"], "")


def _service_pair(record: Mapping[str, Any]) -> tuple[int, int] | None:
    if record.get("method") != "fifo" or not isinstance(record.get("spec"), Mapping):
        return None
    counts = record["spec"].get("servers")
    if (not isinstance(counts, list) or len(counts) != 2 or counts[0] == counts[1]
            or any(type(n) is not int or not 1 <= n <= 64 for n in counts)):
        return None
    return counts[0], counts[1]


def short_abstract_candidate(answer: dict[str, Any], goal: str) -> dict[str, Any]:
    """Remove a repeated source label only where the task identifies the same contest.

    Never exempt a year from the number check. A date, observation period,
    different contest or user quotation must remain visible to validation.
    """
    label = re.match(
        r"\s*(?P<year>(?:19|20)[0-9]{2})[ \t]*(?:[_-]|年)[ \t]*(?P<letter>[A-Z])"
        r"[ \t]*(?:题|赛题)", goal,
    )
    purpose = answer["purpose"]
    if not label or re.search(r'["“”「」‘’\x60]|假设|如果|并非|是否|未使用|不使用', purpose):
        return answer
    prefix = re.compile(
        rf"(?P<lead>^(?:本研究|本文)?(?:基于|采用|使用)|[，,。](?:基于|采用|使用))"
        rf"[ \t]*{label['year']}[ \t]*(?:[_-]|年)[ \t]*{label['letter']}[ \t]*题?[ \t]*"
        r"(?=赛题(?:提供的|数据))"
    )
    revised, count = prefix.subn(r"\g<lead>", purpose)
    if count != 1:
        return answer
    return {**answer, "purpose": revised}


def short_abstract_problems(
    answer: Mapping[str, Any], *, record: Mapping[str, Any] | None = None,
) -> list[str]:
    """Reserve measured outcomes for the checked sentence, even for known numbers."""
    parts = [answer[key].strip() for key in ("purpose", "method", "limits")]
    keywords = [s.strip() for s in answer["keywords"]]
    if (not 2 <= len(keywords) <= 6 or len(set(keywords)) != len(keywords)
            or not all(1 <= len(k) <= 32 for k in keywords)):
        return ["请给出 2 至 6 个不重复的关键词。"]
    check = list(parts)
    if record and (pair := _service_pair(record)):
        # Permit one complete, verified pair of settings in the method. Do
        # not whitelist those digits in results, units or other quantities.
        first, second = pair
        join = r"\s*(?:个\s*(?:服务台\s*)?)?(?:与|和|、)\s*"
        check[1] = re.sub(
            r"(?:比较|模拟|对比|设置|采用|设定|配置|考察|分析|针对|在)\s*"
            rf"(?:{first}{join}{second}|{second}{join}{first})\s*个\s*(?:相同(?:的)?\s*)?服务台",
            "", check[1], count=1,
        )
    if (record and record.get("method") == "weighted_ranks"
            and any(re.search(
                r"(?<![不未非])(?:针对|适用于|限于|在|基于|依赖于|采用|使用|选取)"
                r"(?:给定的?|当前|本次)?"
                r"(?:测试期|历史窗口|测试集|训练集)", part,
            ) for part in parts)):
        return ["本轮按同一批对象加权排序。请对照实际输入说明范围，不要另设训练或预测时段。"]
    if record and record.get("method") == "rolling" and isinstance(record.get("spec"), Mapping):
        # Ignore only the two verified *roles* in the numerical scan. Keep
        # the author's full sentences for inference checks and publication.
        size, window = record["spec"].get("size"), record["spec"].get("window")
        if (type(size) is int and size > 0 and type(window) is int and window > 0
                and type(record.get("rows")) is int and record["rows"] == size):
            for key, fragment in zip(("purpose", "method", "limits"), parts, strict=True):
                if mismatch := forecast_span_issue(fragment, (size, window)):
                    return [f"请修改 $.{key}。" + mismatch]
            span = rf"最后[ \t]*{size}[ \t]*天"
            check[0] = re.sub(
                rf"针对{span}的(?:逐日)?一步预测(?:问题|任务)"
                rf"|(?:^|(?<=[，,。]))[ \t]*(?:(?:以|将|选取|使用){span}(?:作为|为)测试期"
                rf"|测试期(?:为|是)(?:序列)?(?:的)?{span})(?=[，,。])",
                "", check[0], count=1,
            )
            check[1] = re.sub(
                rf"过去[ \t]*{window}[ \t]*(?:天|日)" + _WINDOW_MEAN,
                "", check[1], count=1,
            )
    if len(set(parts)) != 3:
        return ["摘要仅补写目的、方法与局限，三部分内容不要重复。"]
    # “与交付表一致” is a consistency statement, not a reference to 表一.
    invalid = re.compile(
        r"[\r\n#`|\\<>{}$\[\]\d%％]|[图表]\s*(?:一(?!致|一对应)|[二三四五六七八九十])",
    )
    if any(invalid.search(word) for word in keywords):
        return ["请从关键词中去除数字、图表引用和格式标记。"]
    issues = [
        f"请修改 $.{key}。请用 8 至 200 字的完整陈述句，中文句号收尾。"
        "去除数字、赛题编号、年份和图表引用。结果句会给出实测值。"
        for key, part, scanned in zip(("purpose", "method", "limits"), parts, check, strict=True)
        if not 8 <= len(part) <= 200 or not part.endswith("。") or invalid.search(scanned)
    ]
    if issues:
        return issues
    if unsupported_feature_strength("".join(parts)):
        return ["两项计票准确率只反映本次留出样本的表现，无法据此确定特征依赖强度。"]
    weight_swap = bool(record and record.get("method") == "weighted_ranks")
    forecast = bool(record and record.get("method") == "rolling")
    comparison = rank_agreement(record) if record and weight_swap else None
    for key, part in zip(("purpose", "method", "limits"), parts, strict=True):
        if record and (roles := numeric_role_issue(part, rank_text_fields(record))):
            return [f"请修改 $.{key}。" + roles]
        if concern := quality_claim_problem(part):
            return [f"请修改 $.{key}。" + concern]
        if comparison and comparison.changed and (conflict := rank_equivalence_problem(part)):
            return [f"请修改 $.{key}。" + conflict]
        if problem := _inference_problem(part, weight_swap=weight_swap, forecast_mae_only=forecast):
            return [f"请修改 $.{key}。" + problem]
    return []


def short_result_section(
    answer: Mapping[str, Any], counts: tuple[int, int, int], *, replay: str = "",
) -> dict[str, Any]:
    total, passed, failed = counts
    return {
        "content": "\n\n".join([
            answer["interpretation"].strip(),
            f"本轮检验共 {total} 项，通过 {passed} 项，未通过 {failed} 项。"
            + (answer["verification"].strip() or replay),
            answer["limits"].strip(),
        ]),
        "digest": answer["digest"].strip(),
        "evidence_requests": answer["evidence_requests"],
    }


def _insufficient_source(record: Mapping[str, Any], source: str, text: str) -> str:
    """Only flag a dimension known to be absent from the specified source."""
    metrics = source == "metrics"
    result = source in ("results.csv", "results/results.csv")
    if not metrics and not result:
        return ""
    method, spec = record["method"], record["spec"]
    if method == "pair_gain" and re.search(
        r"(?:不同|各个?|多个|改变|调整).{0,10}(?:里程上限|总里程限制|预算)|"
        r"(?:里程|预算).{0,12}(?:变化曲线|敏感性|折线|横轴)|"
        r"(?:横轴|[xX]轴).{0,10}(?:里程上限|预算)|帕累托前沿|pareto\s+front", text, re.I,
    ):
        return (f"{source} 只记录了上限 {spec['budget']} 英里时的最优组合指标，"
                "缺少多组约束下的求解记录，不能据此绘制响应曲线。")
    if method == "rolling" and metrics and re.search(
        r"逐日|每日|日期|实际值|预测值|残差分布|误差分布|时间序列|时序", text,
    ):
        return "metrics 只含两种方法的平均绝对误差，不能读取逐日观测或预测序列。"
    if method == "fifo" and metrics and re.search(
        r"逐人|等待时间分布|等待时长分布|直方图|箱[型线]图|到达时刻"
        r"|队列长度|利用率|服务台分配", text,
    ):
        return "metrics 只含两种配置的平均等待时间，不能还原逐人等待时间或队长。"
    if method == "fifo" and result and len(spec.get("fields", [])) == 3:
        key, arrival, service = spec["fields"]
        columns = record.get("columns") or []
        time_axis = re.search(
            r"(?:横轴|纵轴|[xy]轴)\s*(?:为|表示|是|取|[:：])?\s*时间(?=$|[，,。；;（(\s])",
            text, re.I,
        )
        clocks = re.search(
            r"到达(?:时刻|时间|间隔)|服务(?:时长|时间|耗时)|服务台(?:总)?(?:工作|忙碌)时间"
            r"|利用率|队列长度|排队人数|忙闲状态|开始(?:服务|办理)时刻|离开时刻",
            text,
        )
        if (key in columns and arrival not in columns and service not in columns
                and (clocks or (time_axis and re.search(r"分配|服务台编号", text)))):
            return (f"{source} 只给出 {key}、等待时间和服务台编号。"
                    f"表中没有到达时刻 {arrival} 或服务耗时 {service}，"
                    "不能把编号当作时刻或把等待时间当作服务时间。")
    if method == "weighted_ranks" and metrics and re.search(
        r"(?:所有|各个?|每个|全部|逐个)[^。；]{0,20}(?:得分|排名)|排名变化|得分分布|权重变化曲线",
        text,
    ):
        return "metrics 只含最高得分和前列重合数，不能还原各对象的得分及排名。"
    if method != "majority" or record.get("columns") != ["actual", "pred_1", "pred_2"]:
        return ""
    if metrics and re.search(r"混淆矩阵|误分类频数|按真实类别|训练集分布", text):
        return "metrics 只含测试集准确率与记录数，不能还原混淆矩阵或训练分布。"
    group, feature, _ = record["spec"]["fields"]
    axes = [re.escape(key) for key in (group, feature)]
    if record["spec"].get("match_roles"):
        axes.extend(["发球方", "比赛编号"])
    field = r"(?<![A-Za-z0-9_])(?:" + "|".join(axes) + r")(?![A-Za-z0-9_])"
    if result and (
        re.search(r"训练(?:集|样本|数据|记录|阶段|期)|\btrain(?:ing)?\b", text, re.I)
        or re.search(rf"(?:按|不同|[横纵]轴(?:为|是|取)?|[xyXY]轴(?:为|是)?)\s*{field}"
                     rf"|{field}\s*(?:编号|分组|各组|胜率|频数|分布)", text)
    ):
        return (f"{source} 只含测试集混淆矩阵。"
                f"actual 是真实类别，不能据此统计训练记录或按 {group}、{feature} 分组。")
    return ""


def supported_figure_sources(
    outline: dict[str, Any], record: Mapping[str, Any] | None,
    *, existing_names: Collection[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """Keep other sources and the original plan. Never guess a replacement plot."""
    wanted = outline.get("figures_wanted")
    if not isinstance(wanted, list) or not record:
        return outline, []
    kept, issues = [], []
    for item in wanted:
        if not isinstance(item, Mapping):
            kept.append(item)
            continue
        # A name collision cannot produce a new plot. Preserve the existing
        # image and its own caption, never assign the proposed meaning to it.
        name = planned_figure_name(item)
        if name and name in existing_names:
            issues.append(f"{name} 与已有图件同名，未补画。原图的来源和说明保持不变。")
            continue
        source = str(item.get("source") or "").strip().replace("\\", "/").lstrip("./")
        text = f"{item.get('title') or ''}。{item.get('spec') or ''}"
        if reason := _insufficient_source(record, source, text):
            issues.append(f"{item.get('file') or '未命名补图'} 的来源 {reason}")
        else:
            kept.append(item)
    if not issues:
        return outline, []
    result = {**outline, "figures_wanted": kept}
    if not kept:
        result.pop("figures_wanted")
    return result, issues


_MATRIX_LEAD = "分组计票的混淆矩阵如下。"
_RANK_LEAD = "交换权重前后，前 "
_FORECAST_LEAD = "按表 1 所示精度，"
_WAIT_LEAD = "按表 1 的显示精度，在本次模拟中，"


def _displayed_waits(record: Mapping[str, Any]) -> dict[int, Decimal]:
    """The prose and the review must agree on ties at the published precision."""
    pair = _service_pair(record)
    places = record.get("places")
    if (not pair or not record.get("artifact_id") or type(places) is not int
            or not 0 <= places <= 12 or len(record["spec"]["metrics"]) != 2):
        return {}
    return {
        count: Decimal(f"{record['metrics'][key]:.{places}f}")
        for count, key in zip(pair, record["spec"]["metrics"], strict=True)
    }


def _wait_comparison(record: Mapping[str, Any]) -> str:
    """Compare displayed queue means for this arrival sequence only."""
    waits = _displayed_waits(record)
    if not waits:
        return ""
    if len(set(waits.values())) == 1:
        return _WAIT_LEAD + "两种配置的平均等待时间相同。"
    lower = min(waits, key=waits.__getitem__)
    return _WAIT_LEAD + f"设置 {lower} 个服务台时平均等待时间较短。"


def _displayed_errors(record: Mapping[str, Any]) -> tuple[Decimal, Decimal] | None:
    """Compare exactly what the reader can see, never hidden decimal places."""
    places = record.get("places")
    if (record["method"] != "rolling" or not record.get("artifact_id")
            or type(places) is not int or not 0 <= places <= 12
            or len(record["spec"]["metrics"]) != 2):
        return None
    first, second = record["spec"]["metrics"]
    return (Decimal(f"{record['metrics'][first]:.{places}f}"),
            Decimal(f"{record['metrics'][second]:.{places}f}"))


def forecast_test_contrast(record: Mapping[str, Any]) -> str:
    """Only describe a strict advantage visible at the adopted precision."""
    errors = _displayed_errors(record)
    if not errors or errors[1] >= errors[0]:
        return ""
    return f"在本次测试期内，过去 {record['spec']['window']} 天均值预测的平均绝对误差低于昨日值预测"


def _forecast_comparison(record: Mapping[str, Any]) -> str:
    if not (errors := _displayed_errors(record)):
        return ""
    yesterday, history = errors
    if yesterday == history:
        return _FORECAST_LEAD + "两种方法在本测试期的平均绝对误差相同。"
    lower = "昨日值预测" if yesterday < history else "历史窗口均值预测"
    return _FORECAST_LEAD + f"{lower}在本测试期的平均绝对误差较小。"


def summary_table(record: Mapping[str, Any]) -> str:
    """Typeset the verified aggregates and selected identifiers exactly once.

    The output table itself can have a different grain or thousands of rows.
    Do not turn one of its values into a new statistic or guess its unit.
    """
    spec = record["spec"]
    names = spec["metrics"]
    method = record["method"]
    places = record.get("places")
    if (type(places) is not int or not 0 <= places <= 12
            or any(not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,40}", k) for k in names)):
        return ""
    selected = record.get("selected_ids") or []
    counts: set[int] = set()
    ids: list[str] = []
    if method == "majority":
        labels = ["全局多数基线准确率", "按特征预测的准确率", "测试记录数"]
        counts.add(2)
    elif method == "rolling":
        labels = ["昨日值的平均绝对误差", f"过去 {spec['window']} 天均值的平均绝对误差"]
    elif method == "fifo":
        unit = f"（{spec['time_unit']}）" if spec.get("time_unit") else ""
        labels = [f"{n} 个服务台的平均等待时间{unit}" for n in spec["servers"]]
    elif method == "weighted_ranks":
        if (len(selected) != 1 or not isinstance(selected[0], str)
                or not re.fullmatch(r"[\w][\w.-]{0,30}", selected[0])):
            return ""
        labels = ["主方案最高分", f"两次前 {spec['top']} 名重合的对象数"]
        counts.add(1)
        ids.append(f"| 主方案第一名 | `{spec['fields'][0]}` | `{selected[0]}` |")
    elif method == "pair_gain":
        if len(selected) != 2 or not all(type(i) is int for i in selected):
            return ""
        gain = "单车道负荷下降量之和（辆/车道/日）" if spec.get("daily_traffic") else "总收益"
        labels = [gain, "总里程（英里）"]
        ids.extend(f"| 入选编号 | `{spec['fields'][0]}{i}` | {key} |"
                   for i, key in enumerate(selected, 1))
    else:
        return ""
    if len(names) != len(labels):
        return ""
    body = ["表 1 计算结果", "| 含义 | 字段 | 结果 |", "| --- | --- | ---: |"]
    for index, (name, label) in enumerate(zip(names, labels, strict=True)):
        value = record["metrics"][name]
        if index in counts and type(value) is not int:
            return ""
        rendered = str(value) if index in counts else f"{value:.{places}f}"
        body.append(f"| {label} | `{name}` | {rendered} |")
    summary = "\n".join([*body, *ids])
    if comparison := _forecast_comparison(record) or _wait_comparison(record):
        summary += "\n\n" + comparison
    if record.get("artifact_id") and (agreement := rank_agreement(record)):
        summary += "\n\n" + agreement.describe()
    if record.get("artifact_id") and (votes := classification_counts(record)):
        # The CSV is a two-by-two matrix for the conditional rule only.
        # A single short report still has one numbered table of metrics.
        a, b, c, d = votes.matrix
        baseline, grouped = votes.correct
        summary += (
            f"\n\n{_MATRIX_LEAD}行表示真实类别，列表示预测类别，均按 1、2 排列。\n\n"
            rf"$$\begin{{pmatrix}}{a} & {b} \\ {c} & {d}\end{{pmatrix}}$$"
            f"\n\n全局基线对全部测试记录均预测为类别 {votes.baseline}，命中 {baseline} 条。"
            f"分组计票命中 {grouped} 条，对应矩阵的对角线之和。"
        )
    return summary


def abstract_observation(record: Mapping[str, Any]) -> str:
    """Verbatim precision, units and order from the same verified record as table 1."""
    if not summary_table(record):
        return ""
    spec, places = record["spec"], record["places"]
    first, second, *rest = [record["metrics"][k] for k in spec["metrics"]]
    left, right = f"{first:.{places}f}", f"{second:.{places}f}"
    method = record["method"]
    if method == "majority":
        feature = "发球方" if spec.get("point_outcome") else "特征"
        return (
            f"在 {rest[0]} 条测试记录中，全局多数基线的准确率为 {left}，"
            f"按{feature}分别计票的准确率为 {right}。"
        )
    if method == "fifo":
        a, b = spec["servers"]
        unit = " " + spec["time_unit"] if spec.get("time_unit") else ""
        return (
            f"设置 {a} 个服务台时，平均等待时间为 {left}{unit}，"
            f"设置 {b} 个服务台时为 {right}{unit}。"
        )
    if method == "rolling":
        return (
            f"在同一测试期，昨日值预测的平均绝对误差为 {left}，"
            f"过去 {spec['window']} 天均值预测的平均绝对误差为 {right}。"
        )
    if method == "weighted_ranks":
        return (
            f"主方案中 {record['selected_ids'][0]} 排名第一，得分为 {left}。"
            f"交换权重前后的前 {spec['top']} 名中有 {second} 个对象重合。"
        )
    a, b = record["selected_ids"]
    gain = (f"单车道负荷下降量之和为 {left} 辆/车道/日" if spec.get("daily_traffic")
            else f"总收益为 {left}")
    return f"入选编号为 {a} 和 {b}，总里程为 {right} 英里，{gain}。"


def interpretation_note(record: Mapping[str, Any]) -> str:
    """Keep the writer and abstract editor on the same measured comparison."""
    method, spec = record["method"], record["spec"]
    if method == "weighted_ranks":
        focus = (
            "检验极差非零时使用的是标准化前的原始取值。标准化后两列都映射到单位区间。"
            "说明最高分对应的主方案首名。交换权重是本题的敏感性对照，"
            f"前 {spec['top']} 名重合数只说明两组成员的交集大小，不能推断名次顺序或所有得分不变。"
            "明确写出本次交换后成员集合是否相同。不能据一次交换判断模型对权重变化普遍稳健。"
            "给定的权重是输入条件，不能由这次排序推断两项指标同等重要或哪项更重要。"
            "标准化要求每列的最大值大于最小值，列中有非零数还不够。"
            "说明未纳入指标的因素，不将综合得分解释为对象的全部能力。"
            "数值可解析与没有离群值是不同问题。未提供离群判据时，说明极端观测可能影响标准化，"
            "保留该局限，不能声称未发现离群值。"
        )
        if comparison := rank_agreement(record):
            focus += (
                "以下逐行核对结果已列在表后，无须重复。" + comparison.describe()
                + "解释成员重合能回答的选取问题，说明这份名单能否代表全表排序。"
                "复算一致指各方案分别与独立复算相符，不能表述为两种方案结果一致。"
                "未检验显著性，避免写成变化显著或不显著。"
            )
        if fields := rank_text_fields(record):
            focus += (
                f"{fields[0]} 中含非数值编号。数值格式检查只涉及 {fields[1]} 和 {fields[2]}。"
            )
    elif method == "pair_gain":
        focus = (
            "列出入选编号。里程是约束和同收益时的排序依据，主目标是两项收益之和，"
            "不按单位里程收益排序。实际用穷举比较，不能写成调用规划求解器。"
        )
        if spec.get("daily_traffic"):
            focus += (
                "解释给定流量下的单车道负荷变化。局限可讨论交通重新分配，"
                "不要把负荷下降当成车流总量改变。静态收益最大值不能当作实际扩容收益的上界。"
                "说明模型按题设模拟新增车道，车道数的数值检查无法证明现场具备扩建条件。"
            )
    elif method == "majority":
        focus = (
            "比较同一留出集的两项准确率，交付矩阵只对应按特征计票的方法。"
            "分组规则使用一个特征，不能说没有使用特征。按组计票无需假定不同组统计独立。"
            "只说明这些留出组中的结果，特征取值覆盖不能证明两个集合分布一致。"
            "分别说明哪一集合覆盖另一集合的取值、分组是否相交。不能笼统保证数据质量或排除全部泄漏。"
            "准确率差异不能证明模型对特征的依赖强度。用单独的句子说明未做的检验，"
            "不要把样本内数值、对差异的解释和显著性判断合写在一句。"
        )
        if record.get("artifact_id") and classification_counts(record):
            focus += (
                "表 1 只列准确率和测试记录数。表后单列了混淆矩阵、类别顺序和两种规则的命中数。"
                "直接解释结果，不要重复矩阵、逐格复述频数或把矩阵称为表 1。"
                "矩阵行和是测试集真实类别频数，列和是分组规则的预测频数，都不能当作全局基线的预测频数。"
            )
        if spec.get("point_outcome"):
            group, feature, target = spec["fields"]
            focus += (
                f"正文和摘要均写明预测对象为每一分的胜方 {target}。"
                f"{group} 仅用于整场留出，{feature} 是发球方。"
                "全局基线在训练集中合并计票，另一规则按发球方分别计票。"
                "两项准确率的分母均为测试集逐分记录的总行数，未预测整场胜负。"
            )
    elif method == "rolling":
        focus = (
            "表 1 仅列两项平均绝对误差。逐日实际值与两种预测值另见交付的结果文件。"
            "复算分别核对交付表中的实测列、预测列和另存的指标，不能写成实测值与预测值相同。"
            "按相同测试期的平均绝对误差比较两种一步预测。使用前一天实测值更新历史，"
            "这与固定起点的多步预测不同，不能据此判断其他时段的表现。"
            "取绝对值消除了方向，指标全称是平均绝对误差。不要简称为平均误差或平均偏差，"
            "也不能据此判断高估、低估、"
            "波动大小或每天的优劣。未评估其他时段，不等于已证明模型不能在其他时段使用。"
        )
        if _forecast_comparison(record):
            focus += (
                "表后已有比较结论。解读时直接解释绝对误差的含义和用历史实测值更新的条件，"
                "不要再抄指标名、表中数值、比较结论或表号。"
            )
    elif method == "fifo":
        focus = (
            "表 1 仅列两项平均等待时间。逐人等待时间另见交付的结果文件。"
            "两种配置使用相同的到达与服务记录，比较包含零等待者的平均值。"
            "按给定序列模拟无需假设到达或耗时独立同分布，不能把未检验的分布写成模型前提。"
            "本次没有做显著性检验，不能用等待时间代替吞吐量。"
            "本次序列的平均等待时间不能当作长期稳态期望或服务能力上限。"
        )
        if _wait_comparison(record):
            focus += (
                "表后首句已经比较等待时间。请解释平均值的分母是全部到达记录，"
                "包括零等待者。这与只统计排过队者的平均值有何区别？"
                "只解释计算口径，不评价公平性、代表性或服务效率，不重复数值和比较方向。"
            )
    else:
        return ""
    return (
        "\n按实际执行的算法、已核对的表和本轮检验明细解释结果。" + focus
        + "方法章已有公式。此处按表 1 解释指标和单位，不重复推导或逐列抄录核对清单。"
        "独立复算只核对计算一致性。不要据复跑成功声称模型稳定、无偏或适用于其他数据，"
        "不推断显著性或因果。保留所有记录不能证明没有漏采或异常值。"
        "只有提供检测方法和相应实测结果时，才报告异常值筛查结论。"
        "前期疑点要对照实际观测，实测范围内已排除的异常不再假设为事实，"
        "不要猜测未出现的异常会造成多大误差。保留未覆盖条件和独立审稿指出的局限。"
    )


def calculation_summary_scope(
    record: Mapping[str, Any], scopes: Sequence[Mapping[str, str]],
) -> str | None:
    """Locate one intact generated metrics table, never just a mention of its number."""
    if record["method"] not in ("rolling", "fifo", "majority"):
        return None
    # The matrix that can follow the Markdown table is separate. Its
    # frequencies always require the original rows, regardless of wrapping.
    summary = summary_table(record).partition("\n\n")[0]
    if not summary:
        return None
    found = None
    for scope in scopes:
        text = scope["text"]
        if summary in text:
            if found or not re.fullmatch(r"section_[1-9]\d*", scope["id"]):
                return None
            head, _, text = text.partition(summary)
            if (head and not head.endswith("\n\n")) or (text and not text.startswith("\n\n")):
                return None
            text = head + text
            found = scope["id"]
        if ("```" in text or "~~~" in text or "|" in _MATH.sub("", text)
                or re.search(r"(?m)^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*\|", text)
                or re.search(r"(?m)^[ \t]*>[ \t]*", text)
                or re.search(r"<table\b|\\begin\{(?:table\*?|tabular\*?|longtable)\}", text, re.I)
                or re.search(r"(?m)^[ \t]*(?:#{1,6}[ \t]*)?表[ \t]*[一\d][^。\n]{0,60}$", text)
                or re.search(r"表\s*(?!\s*1(?!\d))\d", table_label_text(text))):
            return None
    return found


def after_summary_note(table: str) -> str:
    note = (
        "\n材料中的表 1 由排版程序插在本章开头。上文要求列出的表格已排好。"
        "本次只写表后的正文和摘要，在正文引用表 1，不输出表题、表格或占位符。"
    )
    if _MATRIX_LEAD in table:
        note += (
            "表后已排好分组计票的混淆矩阵和两种规则的命中数。不要再列矩阵或编表 2。"
            "全局基线的命中数来自单独计票，不能从分组矩阵的对角线读取。"
        )
    if table.partition("\n\n")[2].startswith(_RANK_LEAD):
        note += "表后已按两列名次核对入围成员及全表名次变化，不再按清单列出人名或重复这段话。"
    if table.partition("\n\n")[2].startswith(_FORECAST_LEAD):
        note += "紧接表格的首句已引用表 1 并按显示精度比较了两项平均绝对误差。"
    if table.partition("\n\n")[2].startswith(_WAIT_LEAD):
        note += "首句已引用表 1 并比较两种配置的平均等待时间。不再复述均值或推断统计意义。"
    return note


_VOTE_MATRIX = re.compile(
    r"\$\$\s*\\begin\{pmatrix\}\s*([0-9]+)\s*&\s*([0-9]+)\s*"
    r"\\\\\s*([0-9]+)\s*&\s*([0-9]+)\s*\\end\{pmatrix\}\s*\$\$"
)
_MATRIX_TITLE = (
    r"(?m)^表[ \t]*2(?:[ \t]+|[ \t]*\r?\n)(?:分组计票的?)?混淆矩阵"
    r"[ \t]*\r?\n(?:[ \t]*\r?\n)?"
)
_MATRIX_CAPTION = re.compile(_MATRIX_TITLE + _VOTE_MATRIX.pattern + r"[ \t]*(?=\r?$)")
_MATRIX_INLINE = re.compile(
    r"(?m)^分组计票的混淆矩阵如下[，。]行表示真实类别，列表示预测类别，"
    r"均按[ \t]*1、2[ \t]*排列。[ \t]*\r?\n(?:[ \t]*\r?\n)?"
    + _VOTE_MATRIX.pattern + r"[ \t]*(?=\r?$)"
)
# A Markdown echo needs its own orientation and class labels. A two-by-two
# table of scores or one with swapped axes is not the registered matrix.
_MATRIX_GRID = re.compile(
    _MATRIX_TITLE
    + r"\|[ \t]*真实类别[ \t]*\\[ \t]*预测类别[ \t]*\|[ \t]*1[ \t]*\|[ \t]*2[ \t]*\|[ \t]*\r?\n"
    r"\|(?:[ \t]*:?-{3,}:?[ \t]*\|){3}[ \t]*\r?\n"
    r"\|[ \t]*1[ \t]*\|[ \t]*([0-9]{1,9})[ \t]*\|[ \t]*([0-9]{1,9})[ \t]*\|[ \t]*\r?\n"
    r"\|[ \t]*2[ \t]*\|[ \t]*([0-9]{1,9})[ \t]*\|[ \t]*([0-9]{1,9})[ \t]*\|[ \t]*(?=\r?$)"
)
_MATRIX_REFERENCE = re.compile(
    r"(?m)(?:^|(?<=。))(?:分组计票的?)?混淆矩阵如表[ \t]*2[ \t]*所示，行(对应|表示)真实类别，"
    r"列\1预测类别(?:，单元格为频数)?"
    r"(?P<diagonal>，其中对角线元素分别为[ \t]*(?P<first>[0-9]{1,9})"
    r"[ \t]*和[ \t]*(?P<last>[0-9]{1,9})"
    r"[ \t]*，合计命中数为[ \t]*(?P<hits>[0-9]{1,9})[ \t]*)?"
    r"(?P<total>，对角线之和为[ \t]*(?P<sum>[0-9]{1,9})[ \t]*，"
    r"对应[ \t]*`(?P<score>[A-Za-z][A-Za-z0-9_]{0,40})`[ \t]*的计算)?。"
)


def _merge_matrix_echo(content: str, table: str) -> str | None:
    """Only coalesce a complete duplicate of the registered two-class result."""
    if _MATRIX_LEAD not in table:
        return content
    matrices = re.findall(r"\\begin\{[pbBvV]?matrix\}", content)
    grid = _MATRIX_GRID.search(content)
    if not matrices and not grid:
        return content
    original = _VOTE_MATRIX.findall(table)
    echo = grid or _MATRIX_CAPTION.search(content)
    references = list(_MATRIX_REFERENCE.finditer(content))
    if not echo and not references:
        # A captionless repeat needs its own orientation and both labels.
        # A bare matrix could refer to a different classifier.
        echo = _MATRIX_INLINE.search(content)
    inline = bool(echo and echo.re is _MATRIX_INLINE)
    if (len(matrices) + bool(grid) != 1 or not echo or original != [echo.groups()]
            or (not inline and len(references) != 1)
            or any(token in content for token in ("“", "”", "「", "」", "<", ">", "```", "~~~"))
            or content.count("$$") != (0 if grid else 2)
            or any(line.count("`") % 2 for line in content.splitlines())):
        return None
    if grid and grid.end() < len(content.rstrip()) and not re.match(
        r"\r?\n[ \t]*\r?\n", content[grid.end():],
    ):
        # Markdown can continue with a borderless row. Only consume a
        # complete block, terminated by a blank line or the chapter end.
        return None
    body = (content[:echo.start()] + content[echo.end():].lstrip("\r\n")).strip()
    if inline:
        return body
    reference = references[0]
    if reference["total"]:
        # Only the grouped score is defined on this confusion matrix. The
        # global majority score is a separate calculation even in case of a tie.
        first, _, _, last = echo.groups()
        score_row = f"| 按特征预测的准确率 | `{reference['score']}` |"
        metrics = table.partition("\n\n")[0].splitlines()
        if (reference["diagonal"] or reference["sum"] != str(int(first) + int(last))
                or sum(line.startswith(score_row) for line in metrics) != 1):
            return None
    if reference["diagonal"]:
        # Check both cells in row order, not just the reported hit count.
        first, _, _, last = echo.groups()
        if ((reference["first"], reference["last"]) != (first, last)
                or int(reference["hits"]) != int(first) + int(last)):
            return None
    # Do not strip whitespace inside an integer or transpose rows to make
    # the two agree. Any additional references still block the whole edit.
    kept = reference["diagonal"] or reference["total"] or ""
    return _MATRIX_REFERENCE.sub(f"分组计票的混淆矩阵以真实类别为行、预测类别为列{kept}。", body)


_WAIT_ROW = re.compile(
    r"\| ([1-9]\d?) 个服务台的平均等待时间（(秒|分钟|小时)） \| "
    r"`([A-Za-z_][A-Za-z0-9_]*)` \| (\d+(?:\.\d+)?) \|"
)
_WAIT_EQUALITY = (
    r"\\text\{([1-9]\d?)[ \t]*个服务台的平均等待时间\}[ \t]*=[ \t]*"
    r"(\d+(?:\.\d+)?)[ \t]*(?:\\,)?[ \t]*\\text\{(秒|分钟|小时)\}"
)
_WAIT_DISPLAY = re.compile(
    rf"\n\n\$\$\n{_WAIT_EQUALITY}[ \t]*[,，][ \t]*\\quad[ \t]+{_WAIT_EQUALITY}"
    r"\n\$\$(?=\n\n|\Z)"
)


def _merge_wait_echo(content: str, table: str) -> str:
    """Remove a redundant pair of display values, never an equation or a derivation."""
    if (content.count("$$") != 2 or not re.search(r"表\s*1(?!\d)", content)
            or re.search(r"上式|下式|等式|公式|如下|[<>“”「」]|式\s*[（(]?\d", content)):
        return content
    echo = _WAIT_DISPLAY.search(content)
    lines = table.partition("\n\n")[0].splitlines()
    if (not echo or len(lines) != 5 or lines[:3] != [
        "表 1 计算结果", "| 含义 | 字段 | 结果 |", "| --- | --- | ---: |",
    ]):
        return content
    a, b = (_WAIT_ROW.fullmatch(line) for line in lines[-2:])
    if (not a or not b or a[1] == b[1] or a[2] != b[2] or a[3] == b[3]
            or (a[1], a[4], a[2], b[1], b[4], b[2]) != echo.groups()):
        return content
    lead = content[:echo.start()]
    if not lead.endswith("。") or not re.search(r"表\s*1(?!\d)", lead.split("\n")[-1]):
        return content
    return lead + content[echo.end():]


def _remove_summary_echo(content: str, table: str) -> str:
    """Coalesce an isolated Markdown copy, allowing cell padding but no value edits."""
    expected = table.partition("\n\n")[0].splitlines()
    if (expected[:3] != ["表 1 计算结果", "| 含义 | 字段 | 结果 |", "| --- | --- | ---: |"]
            or len(expected) < 4 or content.count(expected[0]) != 1
            or re.search(r'[“”「」"<>]|~~~|\x60{3}', content)):
        return content
    lines = content.splitlines(keepends=True)
    start = next((i for i, line in enumerate(lines) if line.rstrip() == expected[0]), -1)
    if start < 0 or (start and lines[start - 1].strip()):
        return content
    offset = start + 1
    if offset < len(lines) and not lines[offset].strip():
        offset += 1
    end = offset + len(expected) - 1
    if end > len(lines) or (end < len(lines) and lines[end].strip()):
        return content
    for index, (actual, canonical) in enumerate(
        zip(lines[offset:end], expected[1:], strict=True)
    ):
        if not actual.startswith("|") or not actual.rstrip().endswith("|"):
            return content
        cells = [c.strip(" \t") for c in actual.rstrip()[1:-1].split("|")]
        if len(cells) != 3:
            return content
        if index == 1:
            if not all(re.fullmatch(r":?-{3,}:?", cell) for cell in cells):
                return content
        elif cells != [c.strip(" \t") for c in canonical[1:-1].split("|")]:
            return content
    return ("".join(lines[:start]) + "".join(lines[end:]).lstrip("\r\n")).strip()


def place_summary(content: str, table: str) -> str:
    """Insert before the interpretation. Never overwrite a conflicting table."""
    original = content
    if not table or table in content:
        return original
    merged = _merge_matrix_echo(content, table)
    if merged is None:
        return original
    content = _remove_summary_echo(merged, table)
    comparison = table.partition("\n\n")[2]
    # A copied matrix can include its trailing prose as a separate
    # paragraph. The matrix and its caption were reconciled above.
    echo = comparison.rpartition("\n\n")[2] if comparison.startswith(_MATRIX_LEAD) else comparison
    if (comparison.startswith((_RANK_LEAD, _FORECAST_LEAD, _WAIT_LEAD, _MATRIX_LEAD))
            and echo and content.count(echo) == 1
            and not re.search(r'[“”「」"<>]|~~~|\x60{3}', content)):
        # Suppress only a verbatim, standalone repetition. A disagreement
        # or a quotation has to survive for independent review.
        paragraphs = content.split("\n\n")
        if echo in paragraphs and len(paragraphs) > 1:
            content = "\n\n".join(p for p in paragraphs if p != echo)
    # Cardinalities and absolute errors use vertical bars inside TeX. A
    # Markdown separator or another table still wins, even with broken math.
    if (not table or not content.strip() or "```" in content or "~~~" in content
            or re.search(r"<table\b|\\begin\{(?:table\*?|tabular\*?|longtable)\}", content, re.I)
            or re.search(r"(?m)^[ \t]*\|?[ \t]*:?-{2,}:?[ \t]*\|", content)
            or "|" in _MATH.sub("", content)
            or re.search(r"(?m)^\s*(?:#{1,6}\s*)?表\s*\d+[ \t]*[^。\n]{0,40}$", content)
            or re.search(r"表\s*(?!\s*1(?!\d))\d", table_label_text(content))):
        return original
    content = _merge_wait_echo(content, table)
    referenced = (
        comparison.startswith((_FORECAST_LEAD, _WAIT_LEAD))
        or re.search(r"表\s*1(?!\d)", table_label_text(content))
    )
    reference = "" if referenced else "各项计算结果见表 1。\n\n"
    return reference + table + "\n\n" + content.strip()


_MATH = re.compile(
    r"\$\$[^$]+?\$\$|(?<!\\)\$[^$\n]+\$|\\\(.{1,2048}?\\\)|\\\[.{1,2048}?\\\]", re.S,
)
_DEFINITION = re.compile(
    r"(?<![<>!=])=(?!=)\s*(?=[a-zA-Z\\({]|[+-]?\d+(?:\.\d+)?\s*[+*/-])"
    r"|\\(?:sum|prod)(?![A-Za-z])"
    r"|\\[dt]?frac\s*\{[^{}]*[A-Za-z]|\\[dt]?frac\s*\{[^{}]*\}\s*\{[^{}]*[A-Za-z]"
)
_PROSE_HINT = "（此处仅用文字说明所求量，不列等式）"
INTRODUCTION_NOTATION = (
    "本章只用题面的中文名称和原表列名。数学记号在下一章统一定义，"
    "不要在问题描述或摘要中给出变量代号、推导和结果。"
)


def method_formulas(text: str) -> list[str]:
    """Inline objectives and display equations must survive page fitting alike."""
    return [
        m[0] for m in _MATH.finditer(text)
        if m[0].startswith(("$$", r"\[")) or _DEFINITION.search(m[0])
    ]


def introduction_problem(section: Mapping[str, Any]) -> str:
    """Keep a second, potentially different derivation out of the short introduction."""
    for field in ("content", "digest"):
        text = str(section.get(field) or "")
        if _PROSE_HINT in text:
            return "请把改稿提示替换为对所求量的文字说明。"
        # Field names, category codes and units may legitimately use math.
        # A derivation can also be introduced in prose with no equals sign.
        for match in _MATH.finditer(text):
            if _DEFINITION.search(match[0]):
                return (
                    "下一章会按实际执行的算法统一排入公式。请把本章正文与摘要里的公式和等式改成文字，"
                    "仅介绍问题、输入字段、样本范围和实际处理。保留题设约束、数据来源与局限。"
                )
    return ""


def introduction_for_revision(content: str) -> str:
    """Withhold duplicate derivations from the editor's copy, never the saved draft."""
    return _MATH.sub(
        lambda m: _PROSE_HINT if _DEFINITION.search(m[0]) else m[0],
        content,
    )


def input_section(
    record: Mapping[str, Any], preparation: Mapping[str, Any], experiment: Mapping[str, Any],
    decisions: Mapping[str, str], *, reader: Callable[[str], str] | None = None,
) -> tuple[str, str] | None:
    """Describe the input of a verified, unchanged, single-table calculation.

    Never infer the sample size from a result table. A transformed dataset
    needs its own explanation and goes through the regular chapter writer.
    """
    table = adopted_table(preparation, decisions, experiment)
    if not table:
        return None
    cleaning = preparation["cleaning"]
    n = table["rows"]
    inputs = experiment.get("replay_inputs")
    if (not isinstance(inputs, Mapping) or not inputs.get("cleaned")
            or measured_cleaning_counts(cleaning, table) != (n, n)
            or cleaning.get("executed") is not True or not reviewed_rerun(cleaning)
            or cleaning["review"].get("findings") or cleaning.get("imputed_columns")
            or cleaning.get("imputed_target_columns")):
        return None
    files = inputs.get("attachments")
    if (not isinstance(files, list) or len(files) != 1 or not isinstance(files[0], Mapping)
            or files != preparation.get("staged_attachments")
            or files[0].get("sha256") != record["input_sha256"] or not files[0].get("artifact_id")):
        return None
    name = files[0].get("name")
    spec = record["spec"]
    fields = spec["fields"]
    if (not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]{0,100}\.csv", name, re.I)
            or sorted(table["header"].split(",")) != sorted(fields)
            or not all(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,40}", f) for f in fields)):
        return None
    method = record["method"]
    if method == "pair_gain":
        key, flow, capacity, cost = fields
        if not spec.get("daily_traffic"):
            return None
        question = (
            "在日车流量保持不变的条件下，选择两个不同路段各增加一条车道。"
            f"两段总里程不得超过 {spec['budget']} 英里，"
            "比较各可行组合时，以两段单车道日负荷下降量之和为首要依据。"
            "收益相同才比较里程，最后按编号打破平局。"
        )
        columns = (
            f"每行对应一个路段，`{key}` 为编号，`{flow}` 为日车流量，"
            f"`{capacity}` 为现有车道数，`{cost}` 为里程。"
        )
    elif method == "majority":
        group, feature, target = fields
        question = (
            "比较两种分类规则在整组留出的测试记录上的准确率。"
            "一种对所有记录使用训练集中的多数类别，另一种按特征取值分别确定多数类别。"
            "预测规则只由训练记录确定，测试标签用于核对预测结果。"
        )
        if spec.get("point_outcome"):
            columns = (
                f"每行对应一分，`{group}` 区分比赛，`{feature}` 表示发球方，"
                f"`{target}` 表示该分胜方。同场比赛的记录划入同一集合。"
            )
        else:
            columns = f"用 `{group}` 划分组别，`{feature}` 是分类特征，`{target}` 是真实类别。"
    elif method == "rolling":
        day, value = fields
        question = (
            f"在序列末尾的 {spec['size']} 天内逐日做一步预测。"
            f"比较昨日值与过去 {spec['window']} 天均值两种基线的平均绝对误差。"
            "每天预测时只能利用截至前一日的实测历史。"
        )
        columns = (
            f"以 `{day}` 标记日期，`{value}` 记录当日实际值。"
            "同一测试日的两个预测值对照同一个实际值，测试期之前的记录提供初始历史。"
        )
    elif method == "weighted_ranks":
        key, x, y = fields
        question = (
            "按两项指标计算综合得分，确定主方案的首名与得分。"
            f"再交换两项指标的权重，比较两次排名中前 {spec['top']} 名的成员重合情况。"
            "两套方案使用相同的评价对象和标准化范围。"
        )
        columns = (
            f"`{key}` 标识评价对象。主方案中 `{x}` 和 `{y}` 的权重"
            f"分别为 {spec['weights'][0]} 和 {spec['weights'][1]}。"
        )
    elif method == "fifo":
        key, arrival, service = fields
        first, second = spec["servers"]
        question = (
            f"在同一到达序列和服务时长下，比较 {first} 个和 {second} 个相同服务台的"
            "平均等待时间。两种情景均从空闲状态开始，共用单队列先到先服务规则。"
            "从到达到开始服务之间的时长计为等待时间，服务过程本身不计入。"
        )
        columns = (
            f"用 `{key}` 区分记录，`{arrival}` 为到达时刻，`{service}` 为给定的服务时长。"
            "两种配置使用同一批记录，能够立即开始服务的记录也计入平均值。"
        )
    else:
        return None
    if table["sha256"] == record["input_sha256"]:
        preparation_note = "经核对，计算所用数据表与原表内容一致，保留全部记录。"
    else:
        if not reader or equivalent_table_rows(
            method, fields, ("data/" + name, record["input_sha256"]),
            (table["path"], table["sha256"]), reader,
        ) != n:
            return None
        preparation_note = (
            "清洗表与原表的文件内容有别。按各字段的取值逐条核对，两表记录一一对应，"
            "全部记录均用于计算。"
        )
    source = f"原表 `{name}` 共 {n} 条记录。"
    return (
        f"{question}\n\n{source}{columns}{preparation_note}",
        f"{source}{question}",
    )


def method_section(
    record: Mapping[str, Any], *, legacy_pairs: bool = False,
) -> tuple[str, str] | None:
    """Typeset the executed rule for the default short outline, with no claims of validity."""
    spec = record["spec"]
    fields, names = spec["fields"], spec["metrics"]
    method = record["method"]
    if not all(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,40}", s) for s in (*fields, *names)):
        return None
    if method == "majority":
        group, feature, target = fields
        base, conditional, count = names
        split = spec["groups"]
        text = (
            f"将 `{group}` 的不同取值按字符串升序排列，末尾 {split} 组整体留作测试，"
            "其余组用于训练。同组记录不跨集合。"
            f"令 $x_i$ 表示 `{feature}`，$y_i$ 表示 `{target}`，"
            f"测试集 $T$ 的记录数为 $n$（`{count}`）。\n\n"
            "基线统计整个训练集中各类别的总票数，取票数最多的类别 $c$，"
            "对所有测试记录预测同一个值。分组方法在训练集中按特征分别计票，"
            "用 $c(x)$ 表示特征值为 $x$ 时的多数类别。两种规则在票数相同时都选类别 1，"
            "计票不使用测试标签。\n\n"
            f"令 $I$ 为指示函数，全局基线准确率（`{base}`）为\n\n"
            r"$$A_0=\frac{1}{n}\sum_{i\in T}I(y_i=c).$$"
            f"\n\n按特征预测的准确率（`{conditional}`）为\n\n"
            r"$$A_x=\frac{1}{n}\sum_{i\in T}I(y_i=c(x_i)).$$"
            "\n\n两式均对每条测试记录计一次。交付的混淆矩阵只记录分组方法，"
            "行对应真实类别，列对应预测类别。对角线之和除以全部频数之和得到 $A_x$。"
        )
        digest = "两种多数规则分别在训练集确定，均按留出记录逐条计算准确率。"
        if spec.get("point_outcome"):
            digest = "按比赛整体留出，逐分预测胜方。全局基线合并计票，另一规则按发球方分别计票。"
        return text, digest
    if method == "rolling":
        day, target = fields
        yesterday, average = names
        horizon, window = spec["size"], spec["window"]
        text = (
            f"按 `{day}` 升序排列记录，记第 $t$ 天的 `{target}` 为 $y_t$。"
            f"末尾 {horizon} 天组成测试期 $T$。每次只做一步预测，在当天实际值可用之前，"
            f"分别取昨日实测值和过去 $k={window}$ 天的算术平均值。\n\n"
            r"$$b_t=y_{t-1},\qquad m_t=\frac{1}{k}\sum_{j=1}^{k}y_{t-j}.$$"
            "\n\n首个测试日的历史窗口完全来自测试期之前。此后每一天先作预测，"
            "再把当天实测值加入后续窗口。两种方法都不以预测值替代实测历史。"
            "\n\n对任一预测序列 $p$，在相同日期集合上求平均绝对误差\n\n"
            r"$$E(p)=\frac{1}{|T|}\sum_{t\in T}|y_t-p_t|.$$"
            f"\n\n分别用 $E(b)$ 和 $E(m)$ 计算 `{yesterday}` 和 `{average}`。"
            "误差按日等权，汇总前保留计算精度。"
        )
        return text, "同一测试期逐日先预测后更新，比较两种基线的平均绝对误差。"
    if method == "weighted_ranks":
        key, x, y = fields
        first, second = spec["weights"]
        k = spec["top"]
        ordering = "整数值" if spec.get("integer_id") else "字符串"
        text = (
            f"以 `{key}` 区分评价对象，对 `{x}` 和 `{y}` 分别按本批全部对象的"
            "最小值和最大值作同向极差标准化。两列极差均须大于零。"
            "记任一原始指标为 $u$，标准化值为\n\n"
            r"$$z_i=\frac{u_i-\min_j u_j}{\max_j u_j-\min_j u_j}.$$"
            f"\n\n令 $x_i$、$y_i$ 依次表示两列标准化值，主方案权重为 $a={first}$ 和 $b={second}$。"
            "交换权重时固定标准化结果。两次得分分别为\n\n"
            r"$$S_i=a x_i+b y_i,\qquad S'_i=b x_i+a y_i.$$"
            f"\n\n两次均按未舍入得分从高到低排序，同分按 `{key}` 的{ordering}升序。"
            f"取主方案首名得分作为 `{names[0]}`。比较两次排名各自的前 {k} 名，"
            f"以两组编号集合的交集大小作为 `{names[1]}`，不要求在两次排名中位次相同。"
        )
        return text, "全样本极差标准化后交换权重，比较两套排序与前列成员的重合程度。"
    if method == "pair_gain":
        key, flow, capacity, cost = fields
        road = spec.get("daily_traffic")
        item = "路段" if road else "对象"
        quantity = "日车流量" if road else "分子"
        divisor = "现有车道数" if road else "分母"
        change = "增加一条车道后的单车道负荷下降量" if road else "分母增加一单位后的比值下降量"
        enumeration = (
            f"按 `{key}` 升序枚举不同{item}的无序对" if legacy_pairs else
            f"里程非负，单项超出预算时无法与其他{item}组成可行对。"
            f"按 `{key}` 升序枚举候选{item}的无序对"
        )
        text = (
            f"对每个候选{item} $i$，以 `{flow}` 表示{quantity} $q_i$，"
            f"`{capacity}` 表示{divisor} $k_i$，`{cost}` 表示长度 $l_i$。"
            f"按题设在{quantity}不变的条件下计算{change}\n\n"
            r"$$g_i=\frac{q_i}{k_i}-\frac{q_i}{k_i+1}=\frac{q_i}{k_i(k_i+1)}.$$"
            f"\n\n{enumeration}，每一对只考察一次。"
            f"先排除总里程超过 {spec['budget']} 英里的组合，"
            "在剩余组合中最大化两项收益之和 $G_{ij}=g_i+g_j$。"
            "收益相同取总里程较短者，"
            "仍相同时取编号对字典序较小者。比较使用未舍入值。"
            f"\n\n目标值和所选组合的里程分别记为 `{names[0]}` 和 `{names[1]}`。"
            + ("该目标度量给定流量下的静态负荷变化，未模拟交通重新分配。" if road else "")
        )
        return text, f"在里程约束下枚举{item}对，依次比较收益、里程和编号。"
    if method == "fifo":
        key, arrival, service = fields
        first, second = spec["servers"]
        text = (
            f"用 `{arrival}` 和 `{service}` 分别表示到达时刻 $a_i$ 与服务耗时 $d_i$。"
            f"按到达时刻升序处理，同刻按 `{key}` 升序。"
            "所有服务台初始空闲，所有到达者共用一条先到先服务队列。"
            "\n\n用 $f_j$ 记录服务台 $j$ 的下一可用时刻，初值为零。"
            "每次选 $f_j$ 最小的服务台，若相同则选编号最小者。记开始服务时刻为 $s_i$，"
            "等待时间为 $w_i$，有\n\n"
            r"$$s_i=\max(a_i,f_j),\qquad w_i=s_i-a_i.$$"
            "\n\n将所选台的下一可用时刻更新为 $s_i+d_i$，其余台保持不变。"
            f"分别从初始状态运行 {first} 台和 {second} 台两种情形，"
            f"对全部到达者的等待时间取算术平均，得到 `{names[0]}` 和 `{names[1]}`。"
            "无需等待的记录也计入分母。"
        )
        return text, "在相同到达与服务记录上独立模拟两种服务台数量，计算平均等待时间。"
    return None
