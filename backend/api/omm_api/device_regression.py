"""Versioned device experiment, shared wire types and numerical kernel."""

import csv
import hashlib
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from .device_reproduction import MAX_INPUT_BYTES, MAX_REPORT_BYTES, calculate, verify_metrics


class RegressionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["linear-regression-v1"] = "linear-regression-v1"
    input_id: str = Field(min_length=1, max_length=64)
    x: str = Field(min_length=1, max_length=200)
    y: str = Field(min_length=1, max_length=200)
    holdout_rows: int = Field(ge=0, le=100_000)

    @model_validator(mode="after")
    def distinct_columns(self):
        if self.x == self.y:
            raise ValueError("自变量与因变量必须使用不同的列")
        return self


class RegressionSpec(RegressionRequest):
    input_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    input_size: int = Field(gt=0, le=MAX_INPUT_BYTES)


class RegressionReport(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True)
    spec: RegressionSpec
    train_rows: int = Field(ge=2)
    evaluated_rows: int = Field(ge=1)
    slope: float
    intercept: float
    rmse: float = Field(ge=0)
    mean_baseline_rmse: float = Field(ge=0)

    @model_validator(mode="after")
    def evaluation_size(self):
        if self.evaluated_rows != (self.spec.holdout_rows or self.train_rows):
            raise ValueError("评估行数与划分规则不符")
        return self


def fit_csv(spec: RegressionSpec, content: bytes) -> RegressionReport:
    return RegressionReport.model_validate(calculate(spec.model_dump(), content))


def verify_report(
    specimen: bytes, source: bytes, expected_sha256: str | None = None
) -> RegressionReport:
    """Reproduce the pinned calculation from the downloaded files."""
    if expected_sha256 is not None and hashlib.sha256(specimen).hexdigest() != expected_sha256:
        raise ValueError("报告 SHA-256 与登记值不符")
    report = RegressionReport.model_validate_json(specimen)
    actual = fit_csv(report.spec, source)
    verify_metrics(actual.model_dump(), report.model_dump())
    return actual


def main() -> None:
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="使用原始 CSV 离线复核设备回归报告")
    parser.add_argument("--input", required=True, type=Path)
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--sha256", help="任务 API 登记的 output_sha256")
    args = parser.parse_args()
    try:
        with args.input.open("rb") as stream:
            content = stream.read(MAX_INPUT_BYTES + 1)
        with args.report.open("rb") as stream:
            specimen = stream.read(MAX_REPORT_BYTES + 1)
        if len(specimen) > MAX_REPORT_BYTES:
            raise ValueError("报告超过大小限制")
        result = verify_report(specimen, content, args.sha256)
    except (OSError, ValueError, ArithmeticError, csv.Error) as exc:
        parser.exit(1, f"核验失败：{exc}\n")
    print(
        f"数值核验通过，训练 {result.train_rows} 行，评估 {result.evaluated_rows} 行，RMSE={result.rmse:.12g}"
    )


if __name__ == "__main__":
    main()
