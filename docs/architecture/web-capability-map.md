# Web 能力集成边界

> **当前实现状态说明**：知识空间（含 Web 引导初始化 `KnowledgeBaseInitWizard`、Reader、搜索、图谱）、AI 工作台（Query / DeepQuery）、知识生产（Ingest / Update / Raw Revision 影响分析）、审核中心（Review / Approval / Publish / Rollback）以及系统管理台（`AdminConsole`）均已在 `apps/web` 上线。第 4.1 节中的 `runtime_root` 与 Web/Worker `--config` 仍为演进目标，当前运行数据落在 `<workspace_root>/runtime/`，详见 [部署与运维手册](../deployment.md)。

## 1. 结论

Engineer Wiki Web 应成为整个产品的统一操作入口，覆盖所有面向用户的知识工作流，而不只是当前的 Reader、Search、Graph、Query 和 DeepQuery。

这里的“集成全部命令”指集成全部用户级能力，不是把每个内部脚本、校验器或开发辅助命令都变成 UI 按钮。

**产品入口统一，底层执行保持解耦。**

- Web：用户交互、知识库管理、任务创建、运行状态、候选查看、审核和发布入口。
- Wiki Skills：定义 Init / Ingest / Query / DeepQuery / Update 的知识工作语义和安全边界。
- Agent Worker：在独立工作区调用 Agent Runtime 执行 Skill。
- Validator / Document Parser：底层工具，由工作流按需调用，不直接暴露为普通用户工作流。
- CLI / IDE：保留独立调用能力，Web 不是 Skill 的唯一入口。

## 2. 用户级能力映射

| 用户任务 | 对应 Skill / 能力 | Web 入口 | 交互类型 | 主要结果 |
|---|---|---|---|---|
| 接入工程来源、准备知识库 | wiki-init | 知识库 → 新建 / 初始化 | 引导式配置 + 轻量任务 | Source、Revision、Wiki 工作区、能力检查结果 |
| 首次构建知识 | wiki-ingest | 知识生产 → 首次构建 | 异步 Agent Job | Candidate Wiki、Diff、来源覆盖和限制 |
| 日常知识问答 | wiki-query | AI 工作台 → 知识问答 | 交互式 Run | 基于已发布 Wiki 的回答和页面引用 |
| 深入调查代码 / 设计 | wiki-deepquery | AI 工作台 → 深度调查 | 交互式 Run | Raw 证据、Revision、Locator 和调查报告 |
| 根据来源变化维护知识 | wiki-update | 知识生产 → 更新知识 | 异步 Agent Job | 受影响页面、Candidate Wiki、Diff |
| 检查候选结构和快照 | 内部 Candidate Validator | Ingest / Update 自动执行；审核页展示报告 | 自动质量门禁 | PASS / ISSUES / BLOCKED、快照摘要 |
| 语义复核与人工决策 | AI Review + Approval 机制 | 审核中心 | AI 复核 + 人工操作 | 审核意见、批准 / 驳回 / 要求修改记录 |

### 2.1 不单独暴露的底层命令

- wiki-lint 已经收敛为 Ingest / Update 的内部候选校验环节。Web 展示校验报告和阻断原因即可，不需要单独的“Lint”一级入口。
- engineer-wiki-document 的 Python API / CLI 是文档解析基础设施。Web Worker 通过共享 Parser API 使用它；普通用户不需要单独操作 Parser。
- Validator、快照计算、Evidence Locator 校验、ACP 探测等属于工作流内部步骤。高级诊断可以展示结果，但不应要求用户理解内部脚本路径。
- 本地 CLI 和 IDE Skill 调用继续保留，不能为了 Web 集成而删除或改成只能通过 Web 使用。

## 3. 建议的信息架构

一级导航建议：

1. **知识空间**
   - 知识库列表、创建、初始化状态
   - Markdown Reader、全文搜索、知识图谱
   - Source / Revision / Evidence 查看
2. **AI 工作台**
   - 知识问答（wiki-query）
   - 深度调查（wiki-deepquery）
   - 会话和历史 Run
3. **知识生产**
   - 首次构建（wiki-ingest）
   - 更新知识（wiki-update）
   - 任务队列、执行阶段、日志摘要、产物
4. **审核中心**
   - 待审核候选、Diff、确定性检查、AI Review
   - 批准、驳回、要求修改
   - 审核历史和发布记录
5. **系统设置**
   - 实例级配置、Workspace / Knowledge Base 路径（见 [实例配置与数据隔离](instance-configuration.md)）
   - Raw Sources 和授权范围
   - Agent Runtime / ACP 配置与预检
   - Parser 能力和版本状态
   - 用户身份及权限（正式启用审批前必须具备可信身份）

## 4. 执行架构

Web 不应在 FastAPI 请求线程中直接执行长时间的 Agent CLI 命令，也不应让前端直接调用本机 shell。

建议调用链：

```text
Web UI
  │
  ▼
Web API
  │  创建任务 / 校验权限 / 记录请求
  ▼
Task Store
  │
  ▼
Agent Worker（独立进程、独立工作区）
  │
  ├── Agent Runtime Adapter（当前优先复用 TRAE ACP）
  ├── Skill Resolver（使用平台统一版本的 Skills）
  ├── Document Parser（按需调用共享 Python API / CLI）
  └── Candidate Validator（Ingest / Update 自动调用）
  │
  ▼
Candidate Artifacts
  │
  ▼
Review Center
  │
  ▼
Approved Snapshot → Publish
```

Query / DeepQuery 仍然是只读交互式 Run；Ingest / Update 是产生候选产物的异步 Job。它们可以共用 Agent Runtime Adapter、任务存储和事件模型，但不必强行共用一个 Worker 进程或一种任务状态机。

### 4.1 部署实例与数据隔离

第一阶段采用**单实例部署模型**：一个 Web 进程使用一份实例配置，可以管理该实例配置中登记的多个 Knowledge Base。相同版本可以部署在不同机器，每个实例读取自己的 Wiki / Raw Sources，并写入自己的 SQLite 和运行数据。

- 实际 `config.yaml` 放在部署实例目录，不提交到 Monorepo；仓库只保留配置模板。
- Web 启动入口必须支持显式 `--config <path>`；未指定时从进程工作目录读取 `config.yaml`。不得再通过 `__file__` 的源码目录层级猜测配置位置。
- `workspace_root` 和 `runtime_root` 相对配置文件所在目录解析；Knowledge Base 的 `path` 与显式授权的 Raw Source `location` 相对 `workspace_root` 解析。
- 每个 Knowledge Base 的 Raw Source 必须显式登记。Wiki 内的 `sources.yaml` 记录 Source / Revision / Evidence 来源信息；Web 配置中的 `raw_sources` 是 Web / DeepQuery 的访问授权清单，两者职责不同，迁移时必须校验关联，不能自动扫描目录补授权。
- SQLite、搜索索引、会话视图、任务临时数据和日志统一落在实例自己的 `runtime_root`；SQLite 默认位置为 `runtime_root/state/runs.sqlite3`。
- 为兼容旧版，未配置 `runtime_root` 时暂时回退到旧位置 `workspace_root/runtime`；迁移已有 SQLite schema v6 时必须保留原数据，不能静默创建空库替代。
- 不同实例不得共用同一个 SQLite 文件，也不依赖共享网络盘同步 SQLite。两台机器部署同一版本时，各自拥有独立配置、数据和状态。

本阶段不建设一个 URL 管理多台机器 / 多个远程站点的中心平台。未来确实需要跨站点统一入口时，再增加站点注册、身份授权和 Worker 路由契约。此配置与路径约定是迁移目标，旧版 Web 当前的源码相对路径解析尚未实现该约定。

## 5. 必须保持的能力边界

### Query

- 只读取用户选择的已发布 Wiki Markdown 快照。
- 不读取 Raw Source。
- 不写入 Wiki，不自动切换到 DeepQuery。

### DeepQuery

- 先读取 Wiki，再按问题定向访问显式授权的 Raw Sources。
- 固定 Raw Revision。
- Evidence 绑定 Source、Revision、Locator；DOCX 额外绑定原始文件 SHA-256 和 Parser 版本。
- 只读，不修改 Raw 或正式 Wiki。

### Init

- 检查来源范围、Revision、目录权限和所需能力。
- 不做完整源码分析，不隐式安装 Skill 或 Python 依赖。
- 明确展示缺失能力及其影响。

### Ingest / Update

- 只在独立 Candidate Workspace 中写入。
- 保留人工编辑。
- 完整生成 Candidate Diff 和快照。
- 自动运行确定性校验；来源核验和独立 AI Review 不能被 Lint PASS 代替。
- 不允许 Agent 自行批准或发布。

### Approval / Publish

- 审核对象绑定 base_snapshot 和 candidate_snapshot。
- 候选内容变化后，旧校验、AI Review 和人工批准失效。
- 发布前重新验证批准快照；发布结果必须与批准的 candidate_snapshot 一致。
- 匿名浏览器 Cookie 不能作为正式审批身份。启用多人审批前必须有可信用户身份、服务端授权和审计记录。

## 6. 分阶段集成

| 阶段 | Web 能力 | 依赖 |
|---|---|---|
| 当前基线 | Reader / Search / Graph / Query / DeepQuery | 现有 Web API、ACP Workers |
| 第一阶段 | 知识库创建与 Init 引导 | Skill Resolver、配置和来源检查契约 |
| 第二阶段 | Ingest / Update Job、进度、候选产物 | 独立 Agent Worker、Candidate Workspace |
| 第三阶段 | Candidate Review、人工审批、原子发布 | 快照绑定、可信身份、权限和审计 |
| 后续 | 更多知识分析任务和外部审核接入 | 稳定的 Review / Job API 契约 |

第一阶段迁移应优先做到现有 Web 和五个用户级 Skill 的功能等价，不应在搬迁时同时引入完整通用审批平台。

## 7. 验收原则

- 五个用户级 Skill（Init、Ingest、Query、DeepQuery、Update）都能从 Web 发起或进入对应交互流程。
- 每个 Web 入口调用与独立 Skill 相同的能力契约，不复制一套不同的知识分析逻辑。
- Worker 使用明确版本的 Skills，并能报告实际加载 / 执行状态；不能仅凭 Skill 文件存在就声称 Agent 已加载。
- 运行记录能区分 Query / DeepQuery Run 与 Ingest / Update Job。
- Query / DeepQuery 只读边界、Raw 授权边界和 Candidate / Published 隔离有自动化测试。
- Validator 和 Parser 作为内部能力可被诊断，但不是必须由用户手动执行的主流程。
- CLI / IDE 仍能独立调用五个 Skill，不依赖 Web 服务在线。
