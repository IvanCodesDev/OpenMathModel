# Agent Skills

按建模阶段组织能力：problem_analysis、data_analysis、model_selection、experiment_design、validation、visualization、paper_writing。

### 方案锦标赛

创建任务时传入 `params.planning_mode = "tournament"`。方案节点对每对候选交换顺序各评一次，裁判为两侧各选一处原文，可直接摘录，也可指定方案字段和数组位置。系统从相应方案取出原文并归档。两个候选需要两票，三个候选需要六票，每票最多两次模型调用。只有同一候选在两种顺序下均胜过每个对手时才采用裁决推荐。平局、次序分歧和无效票保留原推荐，用户仍可在原有的方案确认步骤选择备选。

在 `GET /api/v1/task-runs/{run_id}/stage-outputs` 的 `plan_proposal.tournament` 可回放评议顺序、摘录、理由和推荐结果。用户最终采用的方案见 `plan_proposal.decision.chosen_plan_id`。
