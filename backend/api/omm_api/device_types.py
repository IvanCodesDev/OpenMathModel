"""Device profile shared by the standalone worker and the API."""

import hashlib
import json
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

MethodName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
LanguageName = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_+-]{0,31}$")]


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

    @field_validator("methods")
    @classmethod
    def unique_methods(cls, methods: list[str]) -> list[str]:
        return sorted(set(methods))

    def digest(self) -> str:
        raw = json.dumps(self.model_dump(), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(raw).hexdigest()
