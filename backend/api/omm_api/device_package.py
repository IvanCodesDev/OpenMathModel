"""Build a portable, deterministic archive from the exact bytes that passed verification."""

import io
import json
import zipfile
from importlib.resources import files

from .device_experiment_store import VerifiedExperiment
from .orm import DeviceExperimentRow, TaskRunRow

README = """OpenMathModel 设备实验复现包

需要 Python 3.12 或更高版本。将整个压缩包解压到同一目录，在该目录运行：

    python -I -S verify.py

也可使用任务接口提供的 output_sha256 独立核对报告版本：

    python -I -S verify.py --report-sha256 报告摘要

input.csv 是该实验收到的原始输入，report.json 是设备上传的原始报告。
manifest.json 登记实验参数、输入及报告的内容摘要和领取记录。
execution_receipt 由服务端记录领取时间，环境信息由设备上报。旧设备的该项为空。
回归作业的留出行数为 0 时使用训练集评估，否则使用输入末尾的留出样本评估。
完整性作业按所选列的顺序计数，仅空字符串与纯空白字符计入缺失。
自定义结果表按清单中的列顺序从 input.csv 生成。复算时会核对每张表的内容、字节数和 SHA-256。
程序仅使用 Python 标准库在本地复算。
"""


def build_package(
    run: TaskRunRow,
    job: DeviceExperimentRow,
    evidence: VerifiedExperiment,
) -> bytes:
    attempt = evidence.attempt
    record = attempt or job
    receipt = record.execution_receipt
    manifest = {
        "format": "openmathmodel/device-experiment/v1",
        "project_id": run.project_id,
        "run_id": run.id,
        "job_id": job.id,
        "attempt_id": attempt.id if attempt else None,
        "device_id": job.device_id,
        "spec": job.spec,
        "input": {
            "artifact_id": job.spec["input_id"],
            "sha256": job.spec["input_sha256"],
            "size_bytes": len(evidence.source),
        },
        "report": {
            "artifact_id": record.artifact_id,
            "sha256": record.output_sha256,
            "size_bytes": len(evidence.specimen),
        },
        "execution_receipt": receipt,
    }
    if evidence.metrics is not None:
        manifest["format"] = "openmathmodel/device-experiment/v2"
        manifest["metrics"] = attempt.output_files[1]
    if evidence.rows is not None:
        manifest["format"] = "openmathmodel/device-experiment/v3"
        manifest["rows"] = attempt.output_files[2]
    if evidence.views:
        manifest["format"] = "openmathmodel/device-experiment/v4"
        manifest["views"] = attempt.output_files[2:]
    members = {
        "README.txt": README.encode(),
        "manifest.json": (
            json.dumps(manifest, ensure_ascii=False, sort_keys=True, indent=2) + "\n"
        ).encode(),
        "input.csv": evidence.source,
        "report.json": evidence.specimen,
        "verify.py": files("omm_api")
        .joinpath("device_reproduction.py")
        .read_text(encoding="utf8")
        .encode(),
    }
    if evidence.metrics is not None:
        members["metrics.csv"] = evidence.metrics
    if evidence.rows is not None:
        members["rows.csv"] = evidence.rows
    members.update(evidence.views)
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in members.items():
            info = zipfile.ZipInfo(name)  # fixed timestamp
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, content, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    return output.getvalue()
