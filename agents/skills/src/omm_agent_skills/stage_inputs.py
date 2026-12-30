"""Resolve the same upstream choices for execution, manuscript writing and audit."""

import json
import re
from collections.abc import Mapping
from typing import Any

from omm_agent_core import TaskState
from omm_agent_core.modeling_lanes import LANE_TABLE_SUFFIXES
from omm_agent_core.models import ToolResult

ADOPT_OPTION_PREFIX = "adopt:"


def planned_figure_name(item: Mapping[str, Any]) -> str:
    """Use the renderer's filename for layout decisions too. Keep invalid suffixes visible."""
    return str(item.get("file") or "").strip().replace("\\", "/").rsplit("/", 1)[-1]


def selected_plan(
    planning: Mapping[str, Any], review_decisions: Mapping[str, str] | None = None
) -> Mapping[str, Any] | None:
    plans = [plan for plan in planning.get("plans") or [] if isinstance(plan, Mapping)]
    decision = str((review_decisions or {}).get(TaskState.MODEL_PLANNING.value) or "")
    if decision.startswith(ADOPT_OPTION_PREFIX):
        wanted = decision[len(ADOPT_OPTION_PREFIX):]
        for plan in plans:
            if plan.get("id") == wanted:
                return plan
    recommended = planning.get("recommended_plan_id")
    fallback = plans[0] if plans else None
    return next((plan for plan in plans if plan.get("id") == recommended), fallback)


def cleaning_adopted(
    preparation: Mapping[str, Any],
    review_decisions: Mapping[str, str] | None = None,
    experiment: Mapping[str, Any] | None = None,
) -> bool:
    cleaning = preparation.get("cleaning")
    if not (
        isinstance(cleaning, Mapping)
        and cleaning.get("status") == "passed"
        and cleaning.get("executed") is not False
        and (review_decisions or {}).get(TaskState.DATA_PREPARATION.value) != "use_raw"
    ):
        return False
    # Legacy runs have no input manifest. When available, require the versions
    # actually staged for this experiment, even if the earlier review passed.
    replay = (experiment or {}).get("replay_inputs")
    if isinstance(replay, Mapping) and "cleaned" in replay:
        return bool(replay["cleaned"]) and replay["cleaned"] == cleaning.get("cleaned_files")
    return True


def measured_cleaned_table(result: ToolResult | None) -> dict[str, Any] | None:
    """Require one current table, with its artifact ID, path and content digest."""
    if result is None or not result.ok:
        return None
    output = result.output or {}
    shapes = output.get("cleaned_tables")
    if (not isinstance(shapes, list) or len(shapes) != 1 or output.get("skipped_files")
            or output.get("artifact_capture_complete") is False):
        return None
    tables = [
        ref for ref in result.artifacts
        if (path := result.artifact_paths.get(ref.artifact_id, "")).startswith("cleaned/")
        and path.lower().endswith(LANE_TABLE_SUFFIXES)
    ]
    shape = shapes[0]
    if len(tables) != 1 or not isinstance(shape, dict):
        return None
    ref = tables[0]
    if (shape.get("artifact_id") != ref.artifact_id or not ref.sha256
            or shape.get("sha256") != ref.sha256
            or shape.get("path") != result.artifact_paths[ref.artifact_id]
            or type(shape.get("rows")) is not int or shape["rows"] < 0
            or not isinstance(shape.get("header"), str) or not 0 < len(shape["header"]) <= 1200):
        return None
    return {key: shape[key] for key in ("artifact_id", "path", "sha256", "rows", "header")}


def adopted_table(
    preparation: Mapping[str, Any], decisions: Mapping[str, str],
    experiment: Mapping[str, Any] | None = None,
) -> Mapping[str, Any] | None:
    """Do not transfer a header across table versions or a switch back to raw data."""
    if not cleaning_adopted(preparation, decisions, experiment):
        return None
    cleaning = preparation["cleaning"]
    shape = cleaning.get("table_receipt")
    if (not isinstance(shape, Mapping) or type(shape.get("rows")) is not int
            or shape["rows"] < 0 or shape["rows"] != cleaning.get("rows_after")):
        return None
    pin = {key: shape.get(key) for key in ("path", "artifact_id", "sha256")}
    adopted = cleaning.get("adopted_artifacts")
    if (not all(isinstance(value, str) and value for value in pin.values())
            or not isinstance(shape.get("header"), str) or not 0 < len(shape["header"]) <= 1200
            or cleaning.get("cleaned_files") != [pin]
            or (adopted is not None and pin["artifact_id"] not in adopted)):
        return None
    return shape


def measured_cleaning_counts(
    cleaning: Mapping[str, Any], table: Mapping[str, Any],
) -> tuple[int, int] | None:
    """Only attribute a reduction to a receipt bound to the adopted first records."""
    before, after = cleaning.get("rows_before"), table.get("rows")
    if type(before) is not int or type(after) is not int or not 0 < after <= before:
        return None
    if before != after:
        proof = cleaning.get("verified_first_records")
        if (not isinstance(proof, Mapping) or not table.get("sha256")
                or proof.get("sha256") != table["sha256"]
                or type(proof.get("duplicates")) is not int
                or proof["duplicates"] != before - after):
            return None
    return before, after


def verified_selection(
    preparation: Mapping[str, Any], decisions: Mapping[str, str], restored: object, key: str,
) -> tuple[Mapping[str, Any], int, int] | None:
    if not key or not restored:
        return None
    table = adopted_table(preparation, decisions, {"replay_inputs": {"cleaned": restored}})
    if not table:
        return None
    cleaning = preparation["cleaning"]
    proof = cleaning.get("verified_first_records")
    counts = measured_cleaning_counts(cleaning, table)
    if (not counts or not isinstance(proof, Mapping) or proof.get("column") != key
            or proof.get("sha256") != table["sha256"]
            or type(proof.get("duplicates")) is not int
            or proof["duplicates"] != counts[0] - counts[1]):
        return None
    return table, *counts


def _matches_field_counts(profile: object, key: str, before: int, after: int) -> bool:
    """Require both complete distributions with a feasible subset of original codes."""
    if not isinstance(profile, dict) or len(profile) != 2 or key in profile:
        return False
    for field, pair in profile.items():
        if not isinstance(field, str) or not re.fullmatch(r"\w{1,80}", field):
            return False
        if not isinstance(pair, dict) or set(pair) != {"raw", "first"}:
            return False
        for kind, size in (("raw", before), ("first", after)):
            freq = pair[kind]
            if not isinstance(freq, dict) or not 1 <= len(freq) <= 8:
                return False
            if not all(
                isinstance(code, str) and re.fullmatch(r"\w{0,16}", code)
                and type(count) is int and count > 0 for code, count in freq.items()
            ) or sum(freq.values()) != size:
                return False
        if any(n > pair["raw"].get(k, 0) for k, n in pair["first"].items()):
            return False
    return True


def adopted_input_observations(
    goal: str, raw: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    replay: Mapping[str, Any],
) -> str:
    """Keep a raw scan tied to this experiment's upload and adopted cleaning receipt."""
    from .csv_selection import first_record_key
    from .rate_checks import input_field_observations

    uploads = replay.get("attachments")
    if (not isinstance(uploads, list) or len(uploads) != 1 or replay.get("dependencies")
            or uploads != preparation.get("staged_attachments")
            or not isinstance(uploads[0], Mapping)
            or not uploads[0].get("artifact_id")):
        return ""
    selection = verified_selection(
        preparation, decisions, replay.get("cleaned"), first_record_key(goal),
    )
    if not selection:
        return ""
    _, before, after = selection
    return input_field_observations(goal, raw, str(uploads[0].get("sha256") or ""), before, after)


def adopted_group_counts(
    goal: str, preparation: Mapping[str, Any], decisions: Mapping[str, str],
    experiment: Mapping[str, Any],
) -> dict[str, tuple[int, int]]:
    'Do not transfer cleaning evidence to a replacement file, another lane or a raw run.'
    from .csv_selection import first_record_key
    from .rate_checks import first_record_groups

    restored = experiment.get("replay_inputs")
    run = experiment.get("sandbox_report")
    if (not isinstance(restored, Mapping) or experiment.get("lane_outputs")
            or not isinstance(run, Mapping) or run.get("status") != "passed"):
        return {}
    key = first_record_key(goal)
    selection = verified_selection(preparation, decisions, restored.get("cleaned"), key)
    if not selection:
        return {}
    _, before, after = selection
    profile = preparation["cleaning"]["verified_first_records"].get("field_counts")
    if not _matches_field_counts(profile, key, before, after):
        return {}
    return first_record_groups(goal, profile)


def descriptive_file_facts(
    preparation: Mapping[str, Any], decisions: Mapping[str, str],
    experiment: Mapping[str, Any], evidence: Mapping[str, Any], key: str,
) -> dict[str, Any]:
    """File observations are separate from validation-script assertion coverage."""
    if not key or experiment.get("lane_outputs") or evidence.get("status") != "verified":
        return {}
    run = experiment.get("sandbox_report")
    restored = experiment.get("replay_inputs")
    if not isinstance(run, Mapping) or run.get("status") != "passed":
        return {}
    facts: dict[str, Any] = {}
    # Legacy preparations without a pinned replay input cannot establish which
    # version was supplied to the experiment. A pin alone does not prove use.
    selection = verified_selection(
        preparation, decisions,
        restored.get("cleaned") if isinstance(restored, Mapping) else None, key,
    )
    if selection:
        table, before, after = selection
        facts["first_records"] = {
            "artifact_id": table["artifact_id"], "sha256": table["sha256"],
            "key": key, "raw_rows": before, "retained": after, "later_duplicates": before - after,
        }
        profile = preparation["cleaning"]["verified_first_records"].get("field_counts")
        if _matches_field_counts(profile, key, before, after):
            facts["field_counts"] = profile

    paths, adopted = experiment.get("adopted_output_paths"), run.get("adopted_artifacts")
    manifest = evidence.get("manifest")
    if (not isinstance(paths, Mapping) or not isinstance(adopted, list)
            or not isinstance(manifest, list)):
        return facts
    ids = [k for k, path in paths.items() if path == "results.csv" and k in adopted]
    if len(ids) != 1 or not isinstance(ids[0], str) or not ids[0]:
        return facts
    matches = [r for r in manifest if isinstance(r, Mapping) and r.get("artifact_id") == ids[0]]
    if len(matches) != 1:
        return facts
    entry = matches[0]
    shape = entry.get("table")
    digest = entry.get("sha256")
    if (entry.get("stage") != "EXPERIMENTING" or entry.get("execution_status") != "passed"
            or entry.get("name") != "results.csv" or entry.get("lane_id")
            or entry.get("included") is not True or entry.get("hash_verified") is not True
            or entry.get("truncated") is not False or not isinstance(shape, Mapping)
            or not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest)):
        return facts
    columns, rows = shape.get("columns"), shape.get("rows")
    if (type(rows) is int and rows > 0 and isinstance(columns, list) and 1 <= len(columns) <= 16
            and all(isinstance(c, str) and re.fullmatch(r"\w{1,48}", c) for c in columns)
            and len(set(columns)) == len(columns)):
        facts["results.csv"] = {
            "artifact_id": ids[0], "sha256": digest, "columns": columns, "data_rows": rows,
        }
    return facts


def first_record_review_note(
    preparation: Mapping[str, Any], decisions: Mapping[str, str],
    restored: list[dict[str, str]] | None, key: str,
) -> str:
    """Keep raw duplicates distinct from the rows actually staged for this experiment."""
    selection = verified_selection(preparation, decisions, restored, key)
    if not selection:
        return ""
    table, before, after = selection
    path = json.dumps(table["path"], ensure_ascii=False)
    return (
        f"\n本次输入实测：上传原表共 {before} 行。已逐列核验 {path} 中的 {after} 行，"
        f"每个 {key} 仅有一行且与原文件中的首次记录一致，已排除 {before - after} 行后续记录。"
        "先检查实验实际读取的文件。直接使用这份清洗表即可，不要求重复去重。"
        "原表存在重复不说明清洗表仍有重复。若判定该表有误，须列出该表内可核实的记录和行号。"
        "此核验不证明实验用对了输入，也不证明分组、分母、指标或其他假设正确。"
    )
