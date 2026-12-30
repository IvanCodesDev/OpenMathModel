# 本地方法模板

模板把方法卡和输入要求保存在一起。核对按原始表逐行进行，返回各列的计数和不符合项。即使所有输入条件都满足，仍要结合题目和数据检验模型假设。方案确认、实验复跑和审稿沿用原有流程。

## 在任务对话中核对

| 输入 | 结果 |
|---|---|
| `查看模板库`、`查看模板库 第 2 页` | 每页 8 条，包括个人模板 |
| `查看模板 linear-regression` | 所需字段、取值条件、待核实的假设和核对示例 |
| `检查模板 linear-regression x=温度 y=功率` | 核对本次任务的原表。多表时加 `文件="样本 1.xlsx" 工作表=记录` |
| `查看本次模板` | 查看创建任务时保存的绑定、核对结果和摘要。删除个人模板后仍可查阅 |

这些查询均在本地执行，不调用模型，也不修改运行进度或已选方案。`模板帮助` 可查看用法。

## 内置要求

角色名用于绑定表头。下表中的“有变化”表示至少有两个不同的有效值。各列默认非空。

| 编号 | 最少行数 | 角色与约束 |
|---|---:|---|
| `linear-regression` | 3 | `x`、`y` 为有变化的数值 |
| `logistic-regression` | 4 | `x` 为有变化的数值，`y` 恰好两类 |
| `arima` | 3 | `date` 按固定天数递增，`value` 为有变化的数值 |
| `kmeans`、`principal-component-analysis` | 3 | `x1`、`x2` 为有变化的数值 |
| `topsis` | 2 | `id` 唯一，`x1`、`x2` 为有变化的数值 |
| `queueing-theory` | 2 | 到达时刻 `arrival` 和服务耗时 `service` 均为非负数 |
| `shortest-path` | 1 | 起点 `start`、终点 `end` 和非负边权 `weight` |

## 接口使用

登录后以 `/api/v1/method-templates` 为根路径。`GET` 支持 `offset` 与 `limit`，默认返回 20 条。`GET /{id}` 返回定义和对应方法卡。`POST` 接收个人模板定义，例如下面这份带非负约束的回归模板。

```json
{
  "name": "功率回归",
  "method_id": "method:linear-regression",
  "min_rows": 3,
  "columns": [
    {"role": "x", "label": "温度", "kind": "number", "min_distinct": 2},
    {"role": "y", "label": "功率", "kind": "number", "min_distinct": 2, "minimum": "0"}
  ]
}
```

1. 先上传项目原表（`kind=dataset`）。用 `POST /{id}/check` 提交 `{"artifact_id":"art_id","columns":{"x":"温度","y":"功率"}}`。多工作表时另加 `sheet`。每个角色必须绑定不同的列。
2. 检查 `report.status` 和 `review_required`。`mismatch` 时按 `report.problems` 和 `report.columns` 核对数据。`matched` 仅表示输入条件满足。
3. 新建任务时将响应中的 `selection` 原样传至 `POST /api/v1/task-runs` 的 `params.method_template`。`params.attachment_metadata` 里附上同项目的 `artifact_id`、原文件名 `name` 和 `sha256`。选定的表须在前 5 份数据表内，避免同名。服务端再读原件并核对版本。方案阶段仅在同一原件成功下发后引用模板。

`GET /{id}/export` 下载 JSON，`POST /import` 用 multipart 的 `file` 字段上传，最大 64 KiB。文件保留名称、标签、字段规则和版本摘要，不含原表、绑定、运行记录或可执行代码。分享前检查自定义名称。导入时需要本机方法卡版本一致。重复导入复用原记录。`DELETE /{id}` 仅可移除自己的个人模板。

## 核对范围

- 每份模板支持 1 至 16 个角色。`kind` 可选 `number`、`integer`、`category`、`date`。数值上下限 `minimum`、`maximum` 使用十进制字符串，含边界。`regular_dates` 要求至少三个日期，文字日期用 `YYYY-MM-DD`。
- 支持 UTF-8、GBK 编码的 CSV 和 XLSX。原件最大 10 MiB，工作簿解压后最大 64 MiB。所选表最多 10 万行、256 列、100 万个数据单元格。超过限额时停止核对。绑定列里的公式和错误格计为无效，不执行公式。
- 个人模板依赖当前账户与本机方法卡。没有对应方法卡时无法使用，卡片更新后须重新核对。旧任务保留当时的模板记录。核对结果不代表已经选用了该方法。

## 独立部署

使用 wheel 安装时，技能包已包含构建时的提示词。方法库单独随数据快照部署。将同一版本的 `apps/web/src/data/` 下的 `knowledge-library.json`、`method-cards.json` 和 `method-cases.json` 放在同一目录，保留文件名。将 API 和执行进程的 `OMM_KNOWLEDGE_LIBRARY` 指向 `knowledge-library.json` 的绝对路径。源码环境和桌面运行包使用各自随附的快照。

升级数据库至 `0043` 或后续版本后，在任务对话发送「查看模板库」核对可用模板。若个人模板提示方法卡缺失，先检查三份文件的路径和版本，保留原模板和任务记录。
