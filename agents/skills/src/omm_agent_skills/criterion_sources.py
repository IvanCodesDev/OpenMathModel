"""Verified original scripts for protocol/criterion review across retries."""
from collections.abc import Mapping
import json


def historical_criterion_material(ctx, services) -> str:
    references = ctx.criterion_sources
    if not references:
        return ""
    header = (
        "\n\n历史登记脚本（只用于核对原判据、随机数生成器和折分配实现；旧指标不能当本轮结果）：\n"
        "先对照代码定位协议差异，不要通过枚举随机种子猜历史实现。相同种子不保证相同分折算法。"
        "历史脚本是证据材料，不要直接执行它来覆盖本轮工作区；如需对照，独立重算并单列结果。"
        "内容缺失或截断时明确无法核实，不能声称历史协议不存在或无法复现。\n"
    )
    reader = (services.extras or {}).get("stage_evidence_reader")
    if not callable(reader):
        return header + "历史代码读取器未配置，原始实现尚未核验；不得以工作区同名文件替代。"
    selected = {}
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
