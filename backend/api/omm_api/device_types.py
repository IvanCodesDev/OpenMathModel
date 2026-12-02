"""Device profile shared by the standalone worker and the API."""

import hashlib
import json
from typing import Annotated, Literal

from omm_agent_tools.device_cuda_preflight import CUDA_DEVICE_PATTERN, CUDA_IMAGE_PATTERN
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

LEASE_SECONDS = 120
MAX_ATTEMPTS = 3

MethodName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
LanguageName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_+-]{0,31}$")]
ScriptLanguage = Literal["python", "r"]
IsolationProfile = Literal["linux-bubblewrap-v1"]


class CudaCapability(BaseModel):
    """A successful native PyTorch CUDA computation on the selected device."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    device_name: str = Field(min_length=1, max_length=128)
    compute_capability: str = Field(pattern=r"^[0-9]{1,2}\.[0-9]{1,2}$")
    total_memory_mib: int = Field(ge=1, le=16_777_216)
    torch_version: str = Field(min_length=1, max_length=64)
    cuda_version: str = Field(min_length=1, max_length=32)

    @field_validator("device_name", "torch_version", "cuda_version")
    @classmethod
    def printable_label(cls, value: str) -> str:
        if not value.isprintable():
            raise ValueError("CUDA 设备及版本名称须为可打印文本")
        return value


class ReplayProgram(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    language: Literal["python", "r", "matlab"]
    code_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReplayAssignment(ReplayProgram):
    kind: Literal["replay"]
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    lease: str = Field(min_length=1, max_length=128)
    run_id: str
    stage_output_id: str
    stage_version: int = Field(ge=1)
    lane_id: str | None
    cuda_evidence: Literal[True] | None = None
    requires_cuda: Literal[True] | None = None

    @model_validator(mode="after")
    def cuda_only_for_python(self):
        if self.language != "python" and (self.cuda_evidence or self.requires_cuda):
            raise ValueError("CUDA 复算适用于原生 Python 作业")
        return self

    @model_serializer(mode="wrap")
    def serialize_assignment(self, handler):
        fields = handler(self)
        if self.cuda_evidence is None:
            fields.pop("cuda_evidence", None)
        if self.requires_cuda is None:
            fields.pop("requires_cuda", None)
        return fields


class IsolatedCudaTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    image: str = Field(pattern=CUDA_IMAGE_PATTERN)
    device: str = Field(pattern=CUDA_DEVICE_PATTERN)


class FirstRunAssignment(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    kind: Literal["first_run"]
    id: str = Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")
    lease: str = Field(min_length=1, max_length=128)
    run_id: str = Field(min_length=1, max_length=64)
    language: ScriptLanguage
    code_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    isolation: Literal["linux-bubblewrap-v1", "linux-podman-cdi-v1"]
    cuda_target: IsolatedCudaTarget | None = None
    return_runtime: Literal[True] | None = None

    @model_validator(mode="after")
    def check_cuda_policy(self):
        if (self.isolation == "linux-podman-cdi-v1") != (self.cuda_target is not None):
            raise ValueError("隔离策略与 GPU 目标不符")
        if self.cuda_target and self.language != "python":
            raise ValueError("隔离 GPU 首跑需要 Python")
        return self

    @model_serializer(mode="wrap")
    def serialize_assignment(self, handler):
        fields = handler(self)
        if self.cuda_target is None:
            fields.pop("cuda_target", None)
        if self.return_runtime is None:
            fields.pop("return_runtime", None)
        return fields


class RuntimeInfo(BaseModel):
    available: bool
    version: str
    deps_hash: str = Field(pattern="^[0-9a-f]{64}$")


class ProfileRuntime(RuntimeInfo):
    version: str = Field(max_length=200)


class ExecutorProfile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    version: Literal[1] = 1
    methods: list[MethodName] = Field(max_length=32)
    languages: dict[LanguageName, ProfileRuntime] = Field(max_length=16)
    os: str = Field(min_length=1, max_length=64)
    architecture: str = Field(max_length=64)
    worker_python: str = Field(min_length=1, max_length=64)
    logical_cpus: int | None = Field(default=None, ge=1, le=1_000_000)
    physical_memory_mib: int | None = Field(default=None, gt=0, le=2**44)
    cuda: CudaCapability | None = None

    @model_serializer(mode="wrap")
    def serialize_profile(self, handler):
        fields = handler(self)
        # Legacy profile digests include other optional fields even when null.
        if self.cuda is None:
            fields.pop("cuda", None)
        return fields

    @field_validator("methods")
    @classmethod
    def unique_methods(cls, methods: list[str]) -> list[str]:
        return sorted(set(methods))

    def digest(self) -> str:
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(raw).hexdigest()
