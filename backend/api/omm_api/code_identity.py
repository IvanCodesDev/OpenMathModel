"""API 和工作流 Worker 分别在启动时记录代码快照。

/api/system 返回 API 快照。各步骤的 STEP_STARTED 事件登记实际执行进程的快照。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from omm_agent_harness.code_identity import (
    STALE_CHECK_INTERVAL_S,
    ProcessCode,
    SourceRoot,
    logger,
)
from omm_agent_skills.prompt_registry import DEFAULT_PROMPTS_DIR

#: API 进程执行的源码包（import 名）；提示词模板目录另加。
SOURCE_PACKAGES: tuple[str, ...] = (
    "omm_api",
    "omm_contracts",
    "omm_agent_core",
    "omm_agent_harness",
    "omm_agent_skills",
    "omm_agent_tools",
)


def new_process_code(
    roots: Sequence[SourceRoot] | None = None,
    *,
    process_label: str = "API 进程",
    restart_hint: str = "把 API 整个停掉再起（npm run dev 先 Ctrl+C，再重新启动开发服务）。",
    **options: Any,
) -> ProcessCode:
    """按 API 口径造一个进程代码身份；``roots`` / ``with_git`` / ``clock`` 供测试替换。"""
    return ProcessCode(
        roots,
        packages=SOURCE_PACKAGES,
        prompts_dir=DEFAULT_PROMPTS_DIR,
        process_label=process_label,
        restart_hint=restart_hint,
        **options,
    )


_PROCESS = new_process_code()


def snapshot_workflow_worker() -> None:
    """Identify the standalone process that will stamp workflow events."""
    global _PROCESS
    _PROCESS = new_process_code(
        process_label="工作流 Worker 进程",
        restart_hint="请重启对应的工作流 Worker。使用 npm run dev 时可重启整个开发服务。",
    )
    _PROCESS.snapshot()


def process_code() -> ProcessCode:
    """本进程的代码身份（模块级单例；测试可替换 ``_PROCESS``）。"""
    return _PROCESS


def executor_stamp(*, run_id: str | None = None, stage: str | None = None) -> dict[str, Any]:
    return process_code().stamp(run_id=run_id, stage=stage)


__all__ = (
    "SOURCE_PACKAGES",
    "STALE_CHECK_INTERVAL_S",
    "ProcessCode",
    "SourceRoot",
    "executor_stamp",
    "logger",
    "new_process_code",
    "process_code",
    "snapshot_workflow_worker",
)
