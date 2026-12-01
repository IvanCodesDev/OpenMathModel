"""Reproduce pinned CSV experiments using only the Python standard library.

This module is also distributed as verify.py inside a device reproduction package.
"""

import argparse
import csv
import hashlib
import io
import json
import math
import re
import statistics
from decimal import Decimal
from pathlib import Path

MAX_INPUT_BYTES = 4 * 1024 * 1024
MAX_REPORT_BYTES = 65536
CHUNK_BYTES = 64 * 1024
MAX_ROWS_BYTES = 32 * 1024 * 1024
MAX_VIEW_BYTES = 8 * 1024 * 1024
MAX_VIEWS = 4
VIEW_NAME_PATTERN = r"^[A-Za-z0-9一-鿿][A-Za-z0-9一-鿿_-]{0,55}\.csv$"


def output_size_limit(name: str) -> int:
    return {"report.json": MAX_REPORT_BYTES, "metrics.csv": 4096, "rows.csv": MAX_ROWS_BYTES}.get(
        name, MAX_VIEW_BYTES
    )


class _CsvOutput:
    """csv.writer calls write once per record; stop before growing past the byte budget."""

    def __init__(self):
        self.stream = io.BytesIO()

    def write(self, record: str):
        data = record.encode("utf8")
        if self.stream.tell() + len(data) > MAX_VIEW_BYTES:
            raise ValueError("结果表超出 8 MiB 上限")
        return self.stream.write(data)


def view_columns(views: list) -> list[str]:
    """Also validate specs read from a portable archive before opening named members."""
    if not isinstance(views, list) or not 1 <= len(views) <= MAX_VIEWS:
        raise ValueError("请声明 1 至 4 张结果表")
    used = {"input.csv", "rows.csv", "metrics.csv"}
    all_columns = {}
    for view in views:
        name, columns = view["name"], view["columns"]
        if (
            not isinstance(name, str)
            or not re.fullmatch(VIEW_NAME_PATTERN, name)
            or name.casefold() in used
            or re.fullmatch(r"(?i:con|aux|prn|nul|com[1-9]|lpt[1-9])", name[:-4])
        ):
            raise ValueError("结果表文件名重复、被占用或不适用于本地文件系统")
        used.add(name.casefold())
        if (
            not isinstance(columns, list)
            or not 1 <= len(columns) <= 16
            or not all(isinstance(c, str) and 0 < len(c) <= 80 for c in columns)
            or len(set(columns)) != len(columns)
        ):
            raise ValueError("每张结果表需要 1 至 16 个不重复的列名")
        all_columns.update(dict.fromkeys(columns))
    return list(all_columns)


def view_outputs(spec: dict, source: bytes) -> dict[str, bytes]:
    columns = view_columns(spec["views"])
    streams, writers = {}, []
    for view in spec["views"]:
        output = _CsvOutput()
        streams[view["name"]] = output.stream
        writer = csv.writer(output)
        writer.writerow(view["columns"])
        writers.append((writer, [columns.index(c) for c in view["columns"]]))
    for _, cells in selected_rows(spec, source, columns):
        for writer, indices in writers:
            writer.writerow([cells[i] for i in indices])
    return {name: stream.getvalue() for name, stream in streams.items()}


def row_details(spec: dict, content: bytes) -> bytes:
    """One-based data record index, excluding empty records and the header."""
    if spec["method"] != "csv-completeness-v1":
        raise ValueError("此方法未声明逐行明细")
    output = io.BytesIO(b"")
    output.write(b"row_index,missing_count\n")
    for index, (_, cells) in enumerate(selected_rows(spec, content, spec["columns"]), 1):
        missing = sum(not cell.strip() for cell in cells)
        output.write(f"{index},{missing}\n".encode("ascii"))
        if output.tell() > MAX_ROWS_BYTES:
            raise ValueError("逐行明细超出大小限制")
    return output.getvalue()


def selected_rows(spec: dict, content: bytes, columns: list[str]):
    if (
        len(content) != spec["input_size"]
        or hashlib.sha256(content).hexdigest() != spec["input_sha256"]
    ):
        raise ValueError("输入文件大小或 SHA-256 与入队记录不符")
    reader = csv.reader(io.StringIO(content.decode("utf-8-sig"), newline=""), strict=True)
    header = next(reader, [])
    if any(header.count(name) != 1 for name in columns):
        raise ValueError("CSV 缺少指定列或存在重名列")
    indexes = [header.index(name) for name in columns]
    for row in reader:
        if not row:
            continue
        if len(row) != len(header):
            raise ValueError(f"CSV 第 {reader.line_num} 行列数不一致")
        yield reader.line_num, [row[i] for i in indexes]


def calculate(spec: dict, content: bytes) -> dict:
    if spec.get("method") == "csv-views-v1":
        columns = view_columns(spec["views"])
        return dict(spec=spec, rows=sum(1 for _ in selected_rows(spec, content, columns)))
    if spec.get("method") == "csv-completeness-v1":
        columns = spec["columns"]
        if (
            not isinstance(columns, list)
            or not 1 <= len(columns) <= 16
            or not all(isinstance(c, str) and 0 < len(c) <= 200 for c in columns)
            or len(set(columns)) != len(columns)
        ):
            raise ValueError("需要 1 至 16 个不重复的列名")
        missing = [0] * len(columns)
        rows = 0
        for _, values in selected_rows(spec, content, columns):
            rows += 1
            for i, value in enumerate(values):
                if not value.strip():
                    missing[i] += 1
        return dict(spec=spec, rows=rows, missing_counts=missing)
    if spec.get("method") != "linear-regression-v1":
        raise ValueError("未知设备作业方法")
    x_name, y_name = spec["x"], spec["y"]
    holdout = spec["holdout_rows"]
    if not isinstance(x_name, str) or not isinstance(y_name, str) or x_name == y_name:
        raise ValueError("需要两个不同的列名")
    if type(holdout) is not int or not 0 <= holdout <= 100_000:
        raise ValueError("留出行数无效")
    xs, ys = [], []
    for line, (x_value, y_value) in selected_rows(spec, content, [x_name, y_name]):
        try:
            x, y = float(x_value), float(y_value)
            if not math.isfinite(x) or not math.isfinite(y):
                raise ValueError
        except ValueError as exc:
            raise ValueError(f"CSV 第 {line} 行需要有限数值") from exc
        xs.append(x)
        ys.append(y)
    n = len(xs) - holdout
    if n < 2:
        raise ValueError("训练集至少需要两行")
    slope, intercept = statistics.linear_regression(xs[:n], ys[:n])
    baseline = statistics.fmean(ys[:n])
    start = n if holdout else 0
    return dict(
        spec=spec,
        train_rows=n,
        evaluated_rows=len(xs) - start,
        slope=slope,
        intercept=intercept,
        rmse=math.sqrt(
            statistics.fmean(
                (slope * xs[i] + intercept - ys[i]) ** 2 for i in range(start, len(xs))
            )
        ),
        mean_baseline_rmse=math.sqrt(
            statistics.fmean((baseline - ys[i]) ** 2 for i in range(start, len(ys)))
        ),
    )


def verify_metrics(actual: dict, report: dict) -> None:
    if actual["spec"]["method"] == "csv-views-v1":
        if type(report["rows"]) is not int or report["rows"] != actual["rows"]:
            raise ValueError("结果表行数与复算结果不符")
        return
    if actual["spec"]["method"] == "csv-completeness-v1":
        counts = report["missing_counts"]
        if (
            type(report["rows"]) is not int
            or report["rows"] != actual["rows"]
            or not isinstance(counts, list)
            or any(type(v) is not int for v in counts)
            or counts != actual["missing_counts"]
        ):
            raise ValueError("行数或缺失计数与复算结果不符")
        return
    if any(
        type(report[key]) is not int or actual[key] != report[key]
        for key in ("train_rows", "evaluated_rows")
    ):
        raise ValueError("训练行数或评估行数与复算结果不符")
    for field in ("slope", "intercept", "rmse", "mean_baseline_rmse"):
        if (
            type(report[field]) not in (int, float)
            or not math.isfinite(report[field])
            or not math.isclose(report[field], actual[field], rel_tol=1e-12, abs_tol=1e-12)
        ):
            raise ValueError(f"{field} 与复算结果不符")


OUTPUT_NAMES = ("report.json", "metrics.csv")


def metrics_csv(report: dict) -> str:
    """Portable numeric table. Column indexes refer to the ordered names in the spec."""
    stream = io.StringIO(newline="")
    writer = csv.writer(stream, lineterminator="\n")
    if report["spec"].get("method") == "csv-views-v1":
        writer.writerow(("view_index", "rows", "columns"))
        for i, view in enumerate(report["spec"]["views"], 1):
            writer.writerow((i, report["rows"], len(view["columns"])))
    elif report["spec"].get("method") == "csv-completeness-v1":
        writer.writerow(("column_index", "rows", "missing_count"))
        for i, count in enumerate(report["missing_counts"], 1):
            writer.writerow((i, report["rows"], count))
    else:
        writer.writerow(("metric", "value"))
        for name in (
            "train_rows",
            "evaluated_rows",
            "slope",
            "intercept",
            "rmse",
            "mean_baseline_rmse",
        ):
            value = (
                report[name] if name in ("train_rows", "evaluated_rows") else float(report[name])
            )
            writer.writerow((name, value))
    return stream.getvalue()


def read_bounded(path: Path, limit: int) -> bytes:
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"{path.name} 超过文件大小限制")
    return data


def check_bundle(
    manifest_bytes: bytes,
    source: bytes,
    specimen: bytes,
    expected_report: str | None,
    table: bytes | None = None,
    rows: bytes | None = None,
    views: dict[str, bytes] | None = None,
) -> dict:
    manifest = json.loads(manifest_bytes)
    if manifest["format"] not in (
        "openmathmodel/device-experiment/v1",
        "openmathmodel/device-experiment/v2",
        "openmathmodel/device-experiment/v3",
        "openmathmodel/device-experiment/v4",
    ):
        raise ValueError("无法识别复现包版本")
    for blob, key in ((source, "input"), (specimen, "report")):
        record = manifest[key]
        if (
            len(blob) != record["size_bytes"]
            or hashlib.sha256(blob).hexdigest() != record["sha256"]
        ):
            raise ValueError(f"{key} 大小或 SHA-256 与清单不符")
    if expected_report is not None and manifest["report"]["sha256"] != expected_report:
        raise ValueError("报告与外部指定的 SHA-256 不符")
    report = json.loads(specimen)
    spec = manifest["spec"]
    is_views = spec.get("method") == "csv-views-v1"
    if is_views != (manifest["format"] == "openmathmodel/device-experiment/v4"):
        raise ValueError("复现包版本与任务声明不符")
    # Old HTTP clients could omit the default method or send integer fields as
    # JSON strings. Match their accepted values while preserving the report bytes.
    reported = dict(report["spec"])
    reported.setdefault("method", "linear-regression-v1")
    for field in ("holdout_rows", "input_size"):
        if isinstance(reported.get(field), str):
            reported[field] = Decimal(reported[field])
    if reported != spec or spec["input_id"] != manifest["input"]["artifact_id"]:
        raise ValueError("报告参数与清单不符")
    receipt = manifest["execution_receipt"]
    if receipt is not None:
        profile = json.dumps(receipt["profile"], sort_keys=True, separators=(",", ":")).encode()
        if (
            receipt["device_id"] != manifest["device_id"]
            or hashlib.sha256(profile).hexdigest() != receipt["profile_sha256"]
        ):
            raise ValueError("执行设备或环境指纹与清单不符")
    actual = calculate(spec, source)
    verify_metrics(actual, report)
    if manifest["format"] != "openmathmodel/device-experiment/v1":
        record = manifest["metrics"]
        if (
            record["name"] != "metrics.csv"
            or table is None
            or table != metrics_csv(report).encode()
            or len(table) != record["size_bytes"]
            or hashlib.sha256(table).hexdigest() != record["sha256"]
        ):
            raise ValueError("指标表与报告或登记摘要不符")
    if manifest["format"] == "openmathmodel/device-experiment/v3":
        record = manifest["rows"]
        if (
            record["name"] != "rows.csv"
            or rows is None
            or len(rows) != record["size_bytes"]
            or hashlib.sha256(rows).hexdigest() != record["sha256"]
            or rows != row_details(spec, source)
        ):
            raise ValueError("逐行明细与原始 CSV 或登记摘要不符")
    if is_views:
        expected = view_outputs(spec, source)
        records = manifest["views"]
        if views != expected or [r["name"] for r in records] != list(expected):
            raise ValueError("结果表与原始 CSV 或任务清单不符")
        for record in records:
            data = expected[record["name"]]
            if (
                len(data) != record["size_bytes"]
                or hashlib.sha256(data).hexdigest() != record["sha256"]
            ):
                raise ValueError("结果表与登记摘要不符")
    return actual


def main() -> None:
    parser = argparse.ArgumentParser(description="离线复算 OpenMathModel 设备实验")
    parser.add_argument("--directory", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--report-sha256", help="从任务 API 独立取得的报告摘要")
    args = parser.parse_args()
    try:
        manifest = read_bounded(args.directory / "manifest.json", MAX_REPORT_BYTES)
        metadata = json.loads(manifest)
        version = metadata["format"]
        views = None
        if version.endswith("/v4"):
            declarations = metadata["spec"]["views"]
            view_columns(declarations)
            views = {
                v["name"]: read_bounded(args.directory / v["name"], MAX_VIEW_BYTES)
                for v in declarations
            }
        actual = check_bundle(
            manifest,
            read_bounded(args.directory / "input.csv", MAX_INPUT_BYTES),
            read_bounded(args.directory / "report.json", MAX_REPORT_BYTES),
            args.report_sha256,
            read_bounded(args.directory / "metrics.csv", MAX_REPORT_BYTES)
            if version.endswith(("/v2", "/v3", "/v4"))
            else None,
            read_bounded(args.directory / "rows.csv", MAX_ROWS_BYTES)
            if version.endswith("/v3")
            else None,
            views,
        )
    except (OSError, ArithmeticError, ValueError, csv.Error, KeyError, TypeError) as exc:
        parser.exit(1, f"复算失败：{exc}\n")
    if actual["spec"]["method"] == "csv-views-v1":
        print(f"复算通过：{len(views)} 张结果表，每张 {actual['rows']} 行")
        return
    if actual["spec"]["method"] == "csv-completeness-v1":
        missing = sum(actual["missing_counts"])
        print(f"复算通过：{actual['rows']} 行，所选列共有 {missing} 个空白单元格")
        return
    print(
        f"复算通过：训练 {actual['train_rows']} 行，评估 {actual['evaluated_rows']} 行，"
        f"RMSE={actual['rmse']:.12g}"
    )


if __name__ == "__main__":
    main()
