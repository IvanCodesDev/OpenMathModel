# 本文件由 scripts/generate_python.py 从 schemas/v1 生成，禁止手改。
# 重新生成：packages/contracts/.venv/Scripts/python scripts/generate_python.py

from __future__ import annotations

from enum import Enum

from pydantic import BaseModel, ConfigDict, Field, RootModel, conint, constr


class Status(Enum):
    single_candidate = "single_candidate"
    incomplete = "incomplete"
    no_consensus = "no_consensus"
    decided = "decided"


class Outcome(Enum):
    left = "left"
    right = "right"
    tie = "tie"
    unavailable = "unavailable"


class TournamentBallot(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    left_id: constr(min_length=1)
    right_id: constr(min_length=1)
    outcome: Outcome
    attempts: conint(ge=0, le=2)
    reason: constr(min_length=1, max_length=500) | None = None
    left_quote: constr(min_length=1, max_length=160) | None = None
    right_quote: constr(min_length=1, max_length=160) | None = None


class GuideSource(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    path: constr(min_length=1)
    sha256: constr(pattern=r"^[a-f0-9]{64}$")


class MethodClaimTarget(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    field: constr(min_length=1)
    sha256: constr(pattern=r"^[a-f0-9]{64}$")


class MethodSourceObservation(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    source_id: constr(min_length=1)
    title: constr(min_length=1)
    url: constr(
        pattern=r"^https://github[.]com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/blob/[0-9a-f]{40}/[A-Za-z0-9_./-]+#L[1-9][0-9]*(-L[1-9][0-9]*)?$"
    )
    document_sha256: constr(pattern=r"^[a-f0-9]{64}$")
    loc: constr(pattern=r"^L[1-9][0-9]*(-L[1-9][0-9]*)?$")
    sha256: constr(pattern=r"^[a-f0-9]{64}$")
    scope: constr(min_length=1)
    value: constr(min_length=1)
    finding: constr(min_length=1)


class MethodReviewStatus(Enum):
    single_source = "single_source"
    agreement = "agreement"
    scope_dependent = "scope_dependent"
    conflict = "conflict"


class MethodExternalReview(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: constr(min_length=1)
    question: constr(min_length=1)
    targets: list[MethodClaimTarget] = Field(..., min_length=1)
    status: MethodReviewStatus
    observations: list[MethodSourceObservation] = Field(..., min_length=1)


class MethodEvidenceEntry(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: constr(pattern=r"^(method|pitfall):[a-z0-9-]+$")
    title: constr(min_length=1)
    source_id: constr(min_length=1)
    source_loc: constr(pattern=r"^L[1-9][0-9]*$")
    source_url: constr(pattern=r"^repo:.+#L[1-9][0-9]*$")
    source_sha256: constr(pattern=r"^[a-f0-9]{64}$")
    cited_by: list[str] = Field(
        ...,
        description="引用这张卡的方案 id、rationale（推荐理由）或 user（用户选用）。",
        min_length=1,
    )
    sources: dict[str, GuideSource] | None = None
    external_reviews: list[MethodExternalReview] | None = Field(
        None,
        description="该版卡片关联的外部核对记录。保留各实现的适用条件、固定版本行号及文档和摘录指纹。",
    )


class RunId(RootModel[constr(pattern=r"^run_[0-9a-f]{32}$")]):
    root: constr(pattern=r"^run_[0-9a-f]{32}$")


class Timestamp(
    RootModel[constr(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$")]
):
    root: constr(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d{1,6})?Z$") = Field(
        ..., description="UTC ISO-8601，统一以 Z 结尾。"
    )


class Impact(Enum):
    """
    假设不成立时对结论的影响程度。
    """

    low = "low"
    medium = "medium"
    high = "high"


class Status1(Enum):
    """
    confirmed = 题面或数据直接支持；to_verify = 需在实验中用数据检验；critical = 影响大且需做敏感性 / 稳健性分析。
    """

    confirmed = "confirmed"
    to_verify = "to_verify"
    critical = "critical"


class Assumption(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: constr(min_length=1) = Field(
        ...,
        description="表内稳定编号：全局假设 G1、G2…，方案特定假设 <方案 id>1、<方案 id>2…（如 A1、B1）。",
    )
    text: constr(min_length=1) = Field(..., description="假设陈述（一句话）。")
    scope: constr(min_length=1) = Field(
        ..., description='适用范围："global" 或 plans 中某个方案的 id。'
    )
    basis: str = Field(
        ...,
        description="依据：题面 / 数据画像 / 领域常识 / 简化需要；空串表示节点未给出。",
    )
    impact: Impact = Field(..., description="假设不成立时对结论的影响程度。")
    status: Status1 = Field(
        ...,
        description="confirmed = 题面或数据直接支持；to_verify = 需在实验中用数据检验；critical = 影响大且需做敏感性 / 稳健性分析。",
    )


class Kind(Enum):
    """
    集合 / 参数（含常数与输入数据）/ 决策变量或状态量 / 目标函数 / 其它。
    """

    set = "set"
    parameter = "parameter"
    variable = "variable"
    objective = "objective"
    other = "other"


class Symbol(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    symbol: constr(min_length=1) = Field(
        ...,
        description="符号本身，LaTeX 记法、不带 $ 定界（如 x_{ijt}、\\mathcal{I}）；前端按行内公式排版。",
    )
    kind: Kind = Field(
        ...,
        description="集合 / 参数（含常数与输入数据）/ 决策变量或状态量 / 目标函数 / 其它。",
    )
    definition: constr(min_length=1) = Field(..., description="含义（一句话）。")
    unit: str | None = Field(..., description="单位；无量纲或不适用为 null。")
    range: str | None = Field(
        ..., description="取值范围或定义域（如「非负整数」「0…K_i」）；不适用为 null。"
    )
    plan_id: str | None = Field(
        ..., description="所属方案 id；题面共有的集合 / 参数为 null。"
    )


class PlanDecision(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    approval_id: constr(min_length=1) = Field(
        ...,
        description="对应的审批请求 id（GET /task-runs/{run_id}/approvals 可回看全部选项与证据）。",
    )
    option_id: constr(min_length=1) = Field(
        ...,
        description='用户所选审批项："approve"（采用推荐案）或 "adopt:<方案 id>"（改用某备选案）。',
    )
    chosen_plan_id: constr(min_length=1) = Field(
        ...,
        description="据此进入实验的方案 id（与下游节点选案规则一致：adopt 目标 → 推荐案 → 首案），前端不必再复现规则。",
    )
    actor: constr(min_length=1) = Field(
        ...,
        description="决策者标识：服务端审批解决记录里的原值（与 approvals 的 resolution.actor 同一份，通常是账户标识），投影不改写。",
    )
    comment: str | None = Field(
        ..., description="用户随审批填写的备注原文；未填为 null。AI 不得改写。"
    )
    resolved_at: Timestamp


class PlanRole(Enum):
    primary = "primary"
    baseline = "baseline"
    fallback = "fallback"
    candidate = "candidate"


class PlanOption(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    id: str = Field(..., description="方案标识（如 A / B）。")
    name: str = Field(..., description="方法名。")
    role: PlanRole | None = Field(
        None,
        description="方案归约时的角色。后续评议改推荐或用户改选不改变该角色。旧记录可缺省。",
    )
    fallback_condition: constr(min_length=1) | None = Field(
        None, description="条件回退方案的触发条件，其余方案或旧记录可缺省。"
    )
    approach: str = Field(..., description="核心思路与数学工具。")
    steps: list[str] = Field(
        ..., description="可执行的实验步骤（能直接转成 Python 实验）。"
    )
    risks: list[str] = Field(..., description="该方案的主要风险与失效条件。")
    language: constr(min_length=1) | None = Field(
        None,
        description="实现语言（小写标识：python / r / matlab / julia …），随 G1 一并确认并决定实验阶段的执行器路由（设计 §7.4）；节点只在当前执行器可用的语言里选。可选字段：2026-09-06 之前的运行没有该键或为 null，消费者按 python 理解。",
    )


class PlanTournament(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
    )
    status: Status
    original_plan_id: constr(min_length=1)
    recommended_plan_id: constr(min_length=1)
    ballots: list[TournamentBallot] = Field(..., max_length=6)


class PlanProposal(BaseModel):
    """
    建模方案页正文投影：MODEL_PLANNING 阶段真实 LLM 节点的最新成功输出（审批门的确认对象）。节点侧已保证 recommended_plan_id 指向 plans 中的方案；llm_attempts 等过程杂项不进入本投影。
    """

    model_config = ConfigDict(
        extra="forbid",
    )
    run_id: RunId
    plans: list[PlanOption] = Field(
        ...,
        description="候选方案列表（归约后 1~3 套：A 主候选 / B 可用基线 / C 条件回退；无监督者的单次调用路径为 A/B 两套）。",
        min_length=1,
    )
    recommended_plan_id: str = Field(
        ..., description="推荐方案的 id；审批「采用当前方案」即采纳该方案。"
    )
    rationale: str | None = Field(
        ...,
        description="推荐理由（与数据规模、约束和评审标准的匹配度）；节点未给出时为 null。",
    )
    assumptions: list[Assumption] | None = Field(
        None,
        description="模型假设表（H3）：全局假设（scope=global）与各方案特定假设（scope=方案 id），由方案阶段归约后的一次规范化调用整理，供方案页「模型假设」分页与后续论文引用。节点未产出（2026-09-05 之前的运行、模拟节点、规范化调用失败）时为 null。可选字段：旧消费者可忽略。",
    )
    symbols: list[Symbol] | None = Field(
        None,
        description="符号表（H3）：题面共有的集合 / 参数（plan_id=null）与各方案自己的决策变量 / 目标（plan_id=方案 id），共享符号在前。未产出时为 null。可选字段：旧消费者可忽略。",
    )
    decision: PlanDecision | None = Field(
        None,
        description="G1 决策台账（H3）：用户对**这一版**方案的正向确认（采用推荐案 / 改用某备选案），按提出审批的那一趟节点对上；等待审批、无人值守、旧运行、退回重做中均为 null。拒绝不落台账：它导致方案阶段重做，新版本对应新的审批。可选字段：旧消费者可忽略。",
    )
    method_evidence: list[MethodEvidenceEntry] | None = Field(
        None,
        description="本版方案实际引用或用户选用的项目方法卡与陷阱卡，保留建模当时的来源定位和哈希。旧运行可缺省。",
    )
    tournament: PlanTournament | None = Field(
        None, description="主动启用双向逐对评议时，保存原推荐、最终推荐与逐票原文依据。"
    )
    updated_at: Timestamp
