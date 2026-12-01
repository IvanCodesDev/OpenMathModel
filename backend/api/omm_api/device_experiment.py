"""Wire contracts and dispatch for reproducible, versioned device operations."""

import hashlib
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

from .device_regression import RegressionReport, RegressionRequest, RegressionSpec
from .device_reproduction import (
    MAX_INPUT_BYTES,
    MAX_VIEWS,
    OUTPUT_NAMES,
    VIEW_NAME_PATTERN,
    calculate,
    verify_metrics,
    view_columns,
)


class CompletenessRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["csv-completeness-v1"]
    input_id: str = Field(min_length=1, max_length=64)
    columns: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        min_length=1, max_length=16
    )

    @field_validator("columns")
    @classmethod
    def unique_columns(cls, columns):
        if len(set(columns)) != len(columns):
            raise ValueError("请指定不重复的列名")
        return columns


class CompletenessSpec(CompletenessRequest):
    input_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    input_size: int = Field(gt=0, le=MAX_INPUT_BYTES)


class CompletenessReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    spec: CompletenessSpec
    rows: int = Field(ge=0)
    missing_counts: list[Annotated[int, Field(ge=0)]] = Field(min_length=1, max_length=16)

    @model_validator(mode="after")
    def check_counts(self):
        if len(self.missing_counts) != len(self.spec.columns) or any(
            n > self.rows for n in self.missing_counts
        ):
            raise ValueError("缺失计数须与所选列和行数一致")
        return self


ViewName = Annotated[str, Field(pattern=VIEW_NAME_PATTERN)]
OutputName = Literal["report.json"] | ViewName


class TableView(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: ViewName
    columns: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(
        min_length=1, max_length=16
    )


class ViewsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    method: Literal["csv-views-v1"]
    input_id: str = Field(min_length=1, max_length=64)
    views: list[TableView] = Field(min_length=1, max_length=MAX_VIEWS)

    @field_validator("views")
    @classmethod
    def check_views(cls, views):
        view_columns([v.model_dump() for v in views])
        return views


class ViewsSpec(ViewsRequest):
    input_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    input_size: int = Field(gt=0, le=MAX_INPUT_BYTES)


class ViewsReport(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    spec: ViewsSpec
    rows: int = Field(ge=0)


ExperimentRequest = RegressionRequest | CompletenessRequest | ViewsRequest
ExperimentSpec = RegressionSpec | CompletenessSpec | ViewsSpec
ExperimentReport = RegressionReport | CompletenessReport | ViewsReport
SPEC = TypeAdapter(ExperimentSpec)
REPORT = TypeAdapter(ExperimentReport)


class TaskInput(BaseModel):
    artifact_id: str
    sha256: str = Field(pattern="^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, le=MAX_INPUT_BYTES)


def output_names(spec: dict, *, multi: bool, rows: bool) -> list[str]:
    if not multi:
        return ["report.json"]
    if spec.get("method") == "csv-views-v1":
        return [*OUTPUT_NAMES, *(view["name"] for view in spec["views"])]
    return [*OUTPUT_NAMES, "rows.csv"] if rows else list(OUTPUT_NAMES)


class DeviceTaskManifest(BaseModel):
    version: Literal[1, 2, 3, 4]
    method: Literal["csv-completeness-v1", "linear-regression-v1", "csv-views-v1"]
    inputs: list[TaskInput]
    outputs: list[OutputName]

    @classmethod
    def from_spec(
        cls, spec: ExperimentSpec, *, chunked_rows: bool = False, chunked_outputs: bool = False
    ):
        source = TaskInput(
            artifact_id=spec.input_id, sha256=spec.input_sha256, size_bytes=spec.input_size
        )
        rows = (chunked_outputs or chunked_rows) and isinstance(spec, CompletenessSpec)
        outputs = output_names(spec.model_dump(), multi=True, rows=rows)
        version = 3 if chunked_outputs else (2 if rows else 1)
        if isinstance(spec, ViewsSpec):
            if not chunked_outputs:
                raise ValueError("自定义结果表需要逐文件回传")
            version = 4
        return cls(
            version=version,
            method=spec.method,
            inputs=[source],
            outputs=outputs,
        )


def run_experiment(spec: ExperimentSpec, content: bytes) -> ExperimentReport:
    return REPORT.validate_python(calculate(spec.model_dump(), content))


def verify_experiment_report(specimen: bytes, source: bytes, digest: str) -> ExperimentReport:
    if hashlib.sha256(specimen).hexdigest() != digest:
        raise ValueError("报告 SHA-256 与登记值不符")
    reported = REPORT.validate_json(specimen)
    actual = run_experiment(reported.spec, source)
    verify_metrics(actual.model_dump(), reported.model_dump())
    return actual
