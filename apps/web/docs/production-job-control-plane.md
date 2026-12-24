# Production Job Control Plane（PR #18）

本 PR 建立 Issue #5 的持久化控制面基础，不接管现有 Query / DeepQuery Run。

## 本 PR 实现

- SQLite schema v7：production_jobs、job_attempts、job_events、freeze_intents、candidates、validation_reports。
- Job 创建时从同一 SQLite 事务读取正式 Head，固定 Base Snapshot 和 Release Sequence；没有正式 Head 时 fail closed。
- Job 输入幂等、Attempt 独立编号和工作区相对路径。
- Worker Lease、Heartbeat、attempt_generation、lease_generation fencing。
- Lease 过期标记 interrupted；Retry 必须有独立的进程停止确认，且固定沿用原 Job 输入和基线。
- 取消与交付使用同一 SQLite 写事务仲裁；已冻结 Intent 优先交给 Reconciler，不允许 Retry 抢占。
- Freeze Intent 的 PREPARING / FROZEN / COMMITTED / ABORTED / SUPERSEDED 状态。
- Candidate 唯一约束，以及四类不可变报告的版本绑定；Source Verification BLOCKED 不会丢弃 Candidate，而是保留为待审核候选并阻断后续批准。

## 后续已补齐的能力（历史 PR #18 边界说明）

PR #18 阶段曾暂未暴露以下能力，现均已在 `main` 分支完整落地：

- Web 创建 Job 的公开 API / UI（`ProductionWorkspace` 与 `POST /api/v1/knowledge-bases/{kb}/production-jobs`）。
- Raw Revision Set 与 Skill Fingerprint 的服务端计算。
- Production Worker 的 ACP 进程监督、隔离工作区创建、Artifact Store 冻结与 Re-import Reconciler。
- Snapshot / Dependency / Visibility Manifest 的不可变冻结与发布/回滚闭环。
- Lint、Source Verification、AI Review、Agent Runtime 四类不可变报告生成器。

## 并发与恢复规则

- Job、Attempt、Freeze Intent、Candidate 的状态转换都在 BEGIN IMMEDIATE 事务内执行。
- Worker 每次写操作必须同时匹配 active_attempt_id、attempt_generation、lease_generation、worker_id 和有效 Lease。
- 仅 FROZEN Intent 可以由 Reconciler 完成交付；PREPARING Intent 不允许猜测恢复。
- Retry 与 Reconciler 最终交付事务竞争同一 SQLite 写锁。先交付则 Retry 被拒绝；先 Retry 则旧 Intent 被标记 SUPERSEDED。
- Candidate 每个 Job 唯一；报告按 Candidate 唯一类型保存，并禁止 UPDATE / DELETE。

## 验收

新增测试覆盖 schema v6 → v7、正式 Head 缺失时 fail closed、Job 幂等和基线固定、Lease 过期、fencing、Retry、取消确认、Freeze Intent 恢复、Candidate 唯一交付、报告绑定和 Raw Revision 阻断时保留候选。
## Process Supervision and Safe Retry（PR #47）

- SQLite schema v14 新增 attempt_processes 与 production_retry_requests；进程身份绑定 Attempt，Retry 请求按 Job、Owner、Idempotency Key 去重。
- Worker PID、进程组 ID 和 OS 创建时间与 Job Claim 在同一事务登记，避免 Claim 成功后、进程登记前发生崩溃窗口。
- ACP 启动采用注册门闩：先持久化 Agent 进程身份，再允许执行 TRAE 命令；登记失败或 Worker 提前退出时，Agent 不会执行。
- POSIX Worker 使用独立 Session；ACP Agent 使用独立 Process Group，并保留在 Worker Session 中。Supervisor 先核验 PID 创建时间，再终止进程组和可见后代，最后确认没有可执行进程。
- Windows ACP Agent 使用 KILL_ON_JOB_CLOSE Job Object；Supervisor 使用 PID、创建时间和进程树核验停止结果。
- Reconciler 只接管 Lease 已过期并进入 interrupted 的 FROZEN Intent，不得抢占仍持有有效 Lease 的 Worker；同一 Attempt 同时只允许一个活动 Reconciler。
- Retry 仅在 Supervisor 独立确认旧 Worker、Reconciler 和 Agent 均已停止后创建新 Attempt。FROZEN Intent 必须先由 Reconciler 仲裁，不允许 Retry 绕过交付。
- 中断取消使用同一进程停止确认；成功 Retry 记录审计事件和 Job 事件，浏览器只接收聚合状态，不暴露 PID 或进程创建时间。
- PID 身份不匹配、进程访问被拒绝、进程树无法完整核验、缺少 Worker 登记或停止超时均 fail closed；不提供盲目重试降级。
- ACP 停止未获确认时，Worker 不得确认取消，也不得清理 Attempt 工作区；Worker 退出后由独立 Supervisor 继续核验和停止。
- Launcher 对被 Supervisor 终止的 Production Worker 进行有界退避重启；连续快速失败达到阈值后停止自动重启。
