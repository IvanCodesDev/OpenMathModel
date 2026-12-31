"""Identify file roles in a read-only review of a registered calculation.

A matching digest proves byte identity, not which path either script opened.
Only use the shorter, data-flow oriented brief for an exact registered program
with complete rerun receipts. No receipt substitutes for the reviewer's verdict.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from omm_agent_core.validation import script_comparison_status

from .calculation_programs import render_experiment


def _repeated(code: str, rerun: Any) -> bool:
    if (not isinstance(rerun, Mapping) or rerun.get("executed") is not True
            or rerun.get("consistent") is not True):
        return False
    receipt = rerun.get("script_comparison")
    digest = hashlib.sha256(code.encode()).hexdigest()
    return (
        isinstance(receipt, Mapping) and receipt.get("status") == "matched"
        and script_comparison_status(receipt) == "matched"
        and receipt.get("published") == receipt["source"] == digest
        and receipt.get("text_sha256", digest) == digest
    )


@dataclass(frozen=True)
class ReviewInputs:
    original: str
    prepared: str
    paired: bool

    def reading_error(self, summary: str) -> str:
        """Ask for reconciliation only on an explicit, contradictory read claim."""
        original = _read_path(self.original)
        prepared = _read_path(self.prepared)
        for sentence in re.split(r"[。！？；;\n]", summary):
            if not sentence or _QUALIFIED.search(sentence):
                continue
            text = re.sub(r"[\s\x60*]+", "", sentence)
            if self.paired and re.search(
                rf"{_BOTH}{_READ}(?:{original}|{prepared})", text,
            ) and not (self.original in text and self.prepared in text):
                return self._correction()
            if re.search(rf"{_EXPERIMENT}{_READ}{original}", text):
                return self._correction()
            if self.paired and re.search(rf"{_VERIFIER}{_READ}{prepared}", text):
                return self._correction()
            if not self.paired and re.search(rf"(?:^|[，,])(?:使用|以){original}作为输入", text):
                return self._correction()
        return ""

    def _correction(self) -> str:
        return (
            f"summary 所述读取路径与脚本不一致。请对照实验代码 config.path（{self.prepared}）"
            + (f"与复核代码 config.raw（{self.original}）" if self.paired else "")
            + "和实际读取语句。文件字节相同不能说明路径相同。保留其他核查意见，按原格式重新判断。"
        )


_QUALIFIED = re.compile(
    r"不(?:是|应|能|从|使用|直接|读取)|没有|并未|并非|未从|未读|如果|假设从|分别|是否|[“”「」]"
)
_EXPERIMENT = r"实验(?:脚本|代码|程序)(?:experiment\.py)?[，,：:]?"
_VERIFIER = r"(?:复核|检验|验证)(?:脚本|代码|程序)[，,：:]?"
_BOTH = (
    r"(?:实验(?:脚本|代码|程序)?(?:与|、|和)(?:复核|检验|验证)(?:脚本|代码|程序)"
    r"|两(?:份|个)(?:脚本|程序)|二者)(?:均|都|同时)(?:直接|独立)?"
)
_READ = r"(?:直接|实际|独立)?(?:读取|读入|从)了?(?:原始|清洗后|清洗)?(?:数据)?(?:文件|表)?"


def _read_path(path: str) -> str:
    return re.escape(path) + r"(?![a-zA-Z0-9_./-])"


def _single_pin(rows: Any) -> Mapping[str, Any] | None:
    if (isinstance(rows, list) and len(rows) == 1 and isinstance(rows[0], Mapping)
            and isinstance(rows[0].get("artifact_id"), str) and rows[0]["artifact_id"]):
        return rows[0]
    return None


def registered_review_inputs(
    record: object, replay: object, materials: Mapping[str, Any],
    rerun: Mapping[str, Any], *, experiment: Mapping[str, Any] | None = None,
) -> ReviewInputs | None:
    """The caller additionally binds the verification source to this run's regenerated script."""
    if not isinstance(record, Mapping) or not isinstance(replay, Mapping):
        return None
    raw, prepared = _single_pin(replay.get("attachments")), _single_pin(replay.get("cleaned"))
    if not raw or not prepared or raw["artifact_id"] == prepared["artifact_id"]:
        return None
    name, path, digest = raw.get("name"), prepared.get("path"), record.get("input_sha256")
    code, method, spec = materials.get("experiment_code"), record.get("method"), record.get("spec")
    places = record.get("places")
    if (not isinstance(name, str) or not re.fullmatch(r"[\w-][\w.-]{0,100}\.csv", name, re.I)
            or not isinstance(path, str)
            or not re.fullmatch(r"cleaned/[\w-][\w.-]{0,100}\.csv", path, re.I)
            or not isinstance(digest, str) or not re.fullmatch("[a-f0-9]{64}", digest)
            or raw.get("sha256") != digest or prepared.get("sha256") != digest
            or not isinstance(method, str) or not isinstance(spec, Mapping)
            or type(places) is not int or not 0 <= places <= 12
            or not isinstance(code, str) or not code
            or code != render_experiment(method, spec, path, digest, places)):
        return None

    if experiment is not None:
        checks = materials.get("checks_code")
        review = experiment.get("review")
        if (experiment.get("implementation_method") != "registered_calculation"
                or experiment.get("script_text_sha256") != hashlib.sha256(code.encode()).hexdigest()
                or not isinstance(checks, str) or not checks or not _repeated(checks, rerun)
                or not isinstance(review, Mapping) or review.get("executed") is not True
                or review.get("verdict") != "accept" or review.get("stalemate")
                or not isinstance(review.get("rerun"), Mapping)):
            return None
        rerun = review["rerun"]
    table = rerun.get("table_comparison")
    if (not _repeated(code, rerun) or not isinstance(table, Mapping)
            or table.get("status") != "matched" or table.get("path") != "results.csv"
            or not isinstance(table.get("original"), str)
            or not re.fullmatch("[0-9a-f]{64}", table["original"])
            or table.get("rerun") != table["original"]):
        return None
    if experiment is not None:
        outputs = experiment.get("calculation_output_sha256")
        if (not isinstance(outputs, Mapping) or list(outputs.values()) != [table["original"]]
                or experiment.get("adopted_output_paths") != {next(iter(outputs)): table["path"]}):
            return None
    return ReviewInputs("data/" + name, path, experiment is not None)
