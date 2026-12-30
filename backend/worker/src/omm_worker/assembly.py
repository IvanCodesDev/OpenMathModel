"""真实节点装配：worker 侧的六阶段建模执行链。

与 API 侧 ``backend/api/omm_api/engine_glue.py`` 的节点装配同构（六个
agents/skills 节点 + 默认提示词注册表 + 规划阶段审批门），但有两个刻意差异：

- worker 不 import ``omm_api``，也没有 sim 模拟链可回落——执行面装配不完整
  （提示词缺失）是部署缺陷，必须在构造期失败，而不是在任务跑到一半时才暴露；
- API 侧针对前端附件契约的变量适配（``attachment_metadata`` 摘要）不在这里
  复制：Phase 2 接线时由控制面把算好的 ``attachments_summary`` 放进 run
  inputs，worker 只消费标准化后的输入。

沙箱工具、产物存储与事件汇的每-run 绑定在 ``runtime.WorkerRuntime._open_run``
（与 engine_glue 的 ``_build_tool_invoker`` 同构：allowlist 放沙盒五件套 +
table_profile + 知识库两个只读工具、caller_max_tier="execute"、recorder 绑定
引擎 record_external）。知识库端口同时喂给方案节点（预检索材料）与运行时
（ToolBus 上的 knowledge_search / knowledge_read），两处必须是同一份库。
"""

from __future__ import annotations

import os
from typing import Any

from omm_agent_core import (
    GRAPH_MODE_ENV, KnowledgePort, LlmPort, NodeContext, StepNode, TaskState, resolve_graph_mode,
)
from omm_agent_skills import (
    DataPreparationNode,
    ExperimentExecutionNode,
    ModelPlanningNode,
    PaperWritingNode,
    ProblemAnalysisNode,
    PromptRegistry,
    ValidationNode,
    load_default_registry,
)
from omm_agent_tools.runners import local_languages, restrict_planning_languages
from omm_agent_tools import LANGUAGE_SPECS, load_knowledge_library, probe_language

from .runtime import WorkerConfig, WorkerRuntime

#: 六阶段模板必须齐套才允许装配（engine_glue._REQUIRED_PROMPTS 的执行面子集：
#: 论文分章三件套 API 侧另有强制，worker 装配只查节点直接引用的模板）。
#: H3 前置刀后实验与清洗都走沙盒会话模板（experiment_code.sandbox /
#: data_cleaning.sandbox），experiment_code.default 退役；验证阶段的稳健性
#: 复跑用 validating.sandbox。方案阶段（H3）三视角并行提议 + 归约 + 规范化用
#: model_planning.proposer / model_planning.reduce / model_planning.formalize，
#: default 是无监督者时的回落。三个沙盒消费方验收后的独立审稿（§8.4）各用自己的
#: 角色卡：experiment_review.default / data_cleaning_review.default /
#: validating_review.default。
REQUIRED_PROMPT_IDS = frozenset(
    {
        "problem_analysis.default",
        "data_preparation.default",
        "data_cleaning.sandbox",
        "data_cleaning.sandbox.descriptive",
        "data_cleaning_review.default",
        "model_planning.default",
        "model_planning.proposer",
        "model_planning.reduce",
        "model_planning.formalize",
        "model_planning.tournament",
        "experiment_code.sandbox",
        "experiment_code.sandbox.descriptive",
        "experiment_review.default",
        "validating.default",
        "validating.sandbox",
        "validating.sandbox.descriptive",
        "validating_review.default",
        "paper_chapter_review.default",
        "paper_semantics.default",
        "paper_writing.default",
    }
)


class GoalProblemAnalysisNode(ProblemAnalysisNode):
    """把 run 输入的 goal 映射成提示词需要的 problem_statement。

    控制面发布的任务输入形状是 ``{"goal": ..., "params": ...}``（见
    engine_glue.create_run_events 播种的 RUN_CREATED），而分析提示词的变量名
    是 problem_statement。两项同时提供时保留各自的要求，与 API 入口一致。
    """

    def build_variables(self, ctx: NodeContext) -> dict[str, Any]:
        statement = ctx.inputs.get("problem_statement") or ctx.inputs.get("goal") or ""
        summary = str(ctx.inputs.get("attachments_summary") or "").strip()
        return {
            "problem_statement": ProblemAnalysisNode.statement_for_prompt(
                str(statement), goal=ctx.inputs.get("goal"),
            ),
            "attachments_summary": summary or "无",
        }


def available_implementation_languages() -> tuple[str, ...]:
    """方案阶段可选的实现语言 = 本执行器真的能跑的语言（ADR-0021 §5，与 API 侧同构）。

    Python 永远在首位（缺省语言）；其它语言经 ``probe_language``（与 code_run 同环境、
    进程内缓存一次）解析到可执行文件并探得版本才进列表。
    """
    available = [
        language
        for language in local_languages()
        if language != "python" and probe_language(LANGUAGE_SPECS[language]).available
    ]
    return restrict_planning_languages(("python", *available))


def build_real_nodes(
    *,
    unattended: bool = False,
    prompts: PromptRegistry | None = None,
    knowledge: KnowledgePort | None = None,
    implementation_languages: tuple[str, ...] | None = None,
    graph_mode: str | None = None,
) -> dict[TaskState, StepNode]:
    """六阶段真实节点注册表。

    方案确认 G1 可由 unattended 关闭。论文核验与交付在两种运行模式下均由 Harness 收尾。

    ``knowledge`` 缺省时装配进程内缓存的卡片知识库（``omm_agent_tools.
    load_knowledge_library``：环境变量 / 仓内快照；找不到就是空库，方案阶段的
    先例材料落「无」，不是装配缺陷）。``implementation_languages`` 缺省按本机探测
    解锁（``available_implementation_languages``）；评测 / 测试可显式钉死。
    """
    registry = prompts or load_default_registry()
    missing = REQUIRED_PROMPT_IDS - set(registry.ids())
    if missing:
        raise ValueError(
            "提示词模板不齐套，真实节点装配失败（worker 无模拟链可回落）："
            + ", ".join(sorted(missing))
        )
    library = knowledge if knowledge is not None else load_knowledge_library()
    languages = (
        implementation_languages
        if implementation_languages is not None
        else available_implementation_languages()
    )
    raw_mode = graph_mode if graph_mode is not None else os.environ.get(GRAPH_MODE_ENV)
    automatic = resolve_graph_mode(raw_mode)[0] == "modeling-v2"
    return {
        TaskState.PROBLEM_ANALYSIS: GoalProblemAnalysisNode(registry),
        TaskState.DATA_PREPARATION: DataPreparationNode(registry, automatic_resolution=automatic),
        TaskState.MODEL_PLANNING: ModelPlanningNode(
            registry,
            require_confirmation=not unattended,
            knowledge=library,
            implementation_languages=languages,
        ),
        # 实验审稿人（§8.4）与方案提议人共用同一知识库的两个只读工具
        TaskState.EXPERIMENTING: ExperimentExecutionNode(registry, knowledge=library),
        TaskState.VALIDATING: ValidationNode(registry, automatic_resolution=automatic),
        TaskState.PAPER_WRITING: PaperWritingNode(registry, require_confirmation=False),
    }


def create_real_runtime(
    config: WorkerConfig,
    llm: LlmPort,
    *,
    unattended: bool = False,
    worker_id: str | None = None,
    clock: Any = None,
    ids: Any = None,
    prompts: PromptRegistry | None = None,
    knowledge: KnowledgePort | None = None,
    graph_mode: str | None = None,
) -> WorkerRuntime:
    """装配跑真实六阶段链的 WorkerRuntime。

    这是 Phase 2「API→Worker 移交」的执行面入口：控制面进程只需提供 LLM 端口
    与文件系统布局（WorkerConfig），随后通过队列投递 advance 任务、通过
    ``apply_action`` 转发审批/重试等控制动作。

    ``knowledge`` 缺省为进程缓存的卡片知识库；显式注入时节点与运行时拿到的是
    同一个对象（提议人预检索与工具检索同库）。``graph_mode`` 缺省读 ``OMM_GRAPH``
    （§4.9：off / shadow / linear-v1 / modeling-v2，缺省 modeling-v2）。
    """
    library = knowledge if knowledge is not None else load_knowledge_library()
    return WorkerRuntime(
        config,
        nodes=build_real_nodes(
            unattended=unattended, prompts=prompts, knowledge=library, graph_mode=graph_mode,
        ),
        llm=llm,
        worker_id=worker_id,
        clock=clock,
        ids=ids,
        knowledge=library,
        graph_mode=graph_mode,
    )
