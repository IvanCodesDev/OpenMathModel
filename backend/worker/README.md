# Worker

异步执行面：数据处理、实验、Agent 步骤、图表和文档导出。执行必须幂等，并记录环境、输入、输出、日志、指标和产物校验和。

当前自托管部署使用 PostgreSQL 工作流队列。在 API 实例设置 `OMM_RUNNER_ENABLED=false`，在同版本环境运行 `python -m omm_api.workflow_worker`。数据库推进锁保护在途步骤，结果与审批事件由 API 直接读取。本目录的 `FileJobQueue` 和 `JsonlEventStore` 提供离线执行与回放。详见[自托管部署](../../docs/deployment/self-hosting.md)。
