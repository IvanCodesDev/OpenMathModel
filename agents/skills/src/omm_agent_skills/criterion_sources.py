"""Verified original scripts for protocol/criterion review across retries."""
from collections.abc import Mapping
import hashlib
import json
from typing import Any

from omm_agent_core import NodeContext, NodeServices

from .review_reads import visible_script_sources


_HISTORY_HEADER = (
    "\n\n历史登记脚本（只用于核对原判据、随机数生成器和折分配实现；旧指标不能当本轮结果）：\n"
    "先对照代码定位协议差异，不要通过枚举随机种子猜历史实现。相同种子不保证相同分折算法。"
    "历史脚本是证据材料，不要直接执行它来覆盖本轮工作区；如需对照，独立重算并单列结果。"
    "内容缺失或截断时明确无法核实，不能声称历史协议不存在或无法复现。\n"
)


def compact_criterion_scripts(prompt: str, materials: Mapping[str, object]) -> str:
    """Share one visible script, never a verdict, across two evidence entries.

    Only fold the canonical history array at the end of the rendered criteria.
    An edited, missing, ambiguous or truncated script stays in the prompt.
    """
    criteria = materials.get("registered_criteria")
    if (not isinstance(criteria, str) or criteria.count(_HISTORY_HEADER) != 1
            or prompt.count(criteria) != 1):
        return prompt
    prefix, header, raw = criteria.partition(_HISTORY_HEADER)
    try:
        records = json.loads(raw)
        if (not isinstance(records, list) or not 1 <= len(records) <= 2
                or json.dumps(records, ensure_ascii=False, allow_nan=False) != raw
                or not all(isinstance(r, dict) for r in records)):
            return prompt
    except (ValueError, RecursionError):
        return prompt
    visible = {
        label: (code, start) for label, code, start in visible_script_sources(prompt, materials)
    }
    start_of_criteria = prompt.index(criteria)
    changed = False
    for stage, label in (("EXPERIMENTING", "实验脚本"), ("VALIDATING", "复核脚本")):
        matches = [r for r in records if r.get("stage") == stage]
        if len(matches) != 1 or label not in visible:
            continue
        row = matches[0]
        code, start = visible[label]
        if (start + len(code) > start_of_criteria or row.get("status") != "verified"
                or sum(other == code for other, _ in visible.values()) != 1
                or not row.get("artifact_id") or "code_ref" in row or row.get("code") != code
                or not isinstance(row.get("sha256"), str)):
            continue
        try:
            digest = hashlib.sha256(code.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            continue
        if row["sha256"] != digest:
            continue
        del row["code"]
        row["code_ref"] = {"source": label, "system_offset": start, "length": len(code)}
        changed = True
    if not changed:
        return prompt
    replacement = (
        prefix + header + "code_ref 指向上方逐字相同的脚本全文。仅代码相同，"
        "各版本的输入、执行记录和指标仍须分别核实。\n"
        + json.dumps(records, ensure_ascii=False)
    )
    return prompt.replace(criteria, replacement, 1) if len(replacement) < len(criteria) else prompt


def historical_criterion_material(ctx: NodeContext, services: NodeServices) -> str:
    references = ctx.criterion_sources
    if not references:
        return ""
    header = _HISTORY_HEADER
    reader = (services.extras or {}).get("stage_evidence_reader")
    if not callable(reader):
        return header + "历史代码读取器未配置，原始实现尚未核验；不得以工作区同名文件替代。"
    selected: dict[str, dict[str, Any]] = {}
    for stage, key in (("EXPERIMENTING", "sandbox_report"), ("VALIDATING", "robustness")):
        ref = references.get(stage)
        if isinstance(ref, Mapping):
            selected[stage] = {key: {"final_code_artifact": ref.get("artifact_id"),
                                     "produced_artifacts": [], "status": "historical"}}
    try:
        evidence = reader(selected)
        manifest = [row for row in evidence.get("manifest", []) if isinstance(row, Mapping)]
        sources = {row["id"]: row for row in evidence.get("sources", [])
                   if isinstance(row, Mapping) and isinstance(row.get("id"), str)}
    except Exception:
        return header + "历史代码暂时无法核验；不得以工作区同名文件或推测的切分方式替代。"
    records = []
    for stage, ref in references.items():
        ident = ref.get("artifact_id")
        entry = next((row for row in manifest
                      if row.get("stage") == stage and row.get("artifact_id") == ident), {})
        source = sources.get(f"artifact:{ident}", {})
        record = {"stage": stage, **ref}
        if (ident and entry.get("hash_verified") is True and entry.get("included") is True
                and not entry.get("truncated") and isinstance(entry.get("sha256"), str)
                and isinstance(source.get("text"), str) and source["text"].strip()):
            record.update(status="verified", sha256=entry["sha256"], code=source["text"])
        else:
            record.update(status="unavailable", reason="原版本代码未完整核验，不能从其他版本推断其实现")
        records.append(record)
    return header + json.dumps(records, ensure_ascii=False)
