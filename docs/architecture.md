# Engineer Wiki 架构设计

> 本文保留 Contract v1 的设计边界。单实例运行时已实现生产、审核、发布和回滚；设计目标与运行时限制分别标注。实机验证范围见[验收清单](../apps/web/docs/acceptance.md)。

## 1. 架构结论

Engineer Wiki 采用**单实例控制面 + 独立 Worker + 本地不可变制品库**。Web 是统一操作入口，但不是所有能力的执行进程；CLI / Skill 仍可独立使用。

1. **正式知识由快照决定，不由用户工作目录决定。** Reader、Search、Graph、Query 只读取当前正式指针指向的不可变 Wiki Snapshot。
2. **所有生产写入先进入候选。** Ingest / Update Worker 只写本次 Attempt 的隔离工作区；不能直接修改正式 Snapshot 或正式指针。
3. **快照是跨模块唯一版本锚点。** Candidate、Lint、来源核验、AI Review、Approval、Release、索引和引用都绑定相同的 snapshot_id。
4. **控制状态放 SQLite，内容放文件系统。** SQLite 负责事务、状态、授权、审计和指针；Wiki、Manifest、报告和工作区是文件制品。
5. **Query / DeepQuery Run 与 Ingest / Update Job 分开。** 前者是只读交互执行；后者是可能交付候选的生产任务。可共用 Worker Adapter 和事件规范，但不共用状态机。
6. **权限在服务端执行。** 配置中的 Raw Source 清单是实例允许访问的上限；每个 Principal 的 Raw 权限还需单独校验。匿名浏览器标识不等于可信用户身份。
7. **不引入中心数据库、消息队列或通用 BPM。** 首期用单机 SQLite、文件制品、租约轮询和原子文件操作完成闭环。

## 2. 逻辑组件与职责

~~~mermaid
flowchart TB
    UI[Web UI / CLI / IDE Skill]
    API[Web API / Control Plane]
    AUTH[Authentication Adapter]
    ACL[Authorization Policy]
    DB[(Instance SQLite)]
    STORE[(Immutable Artifact Store)]
    FREEZE[Snapshot Freeze Service]
    WORKER[Production Worker]
    ACP[Agent Runtime / ACP]
    SKILLS[Wiki Skills]
    RAW[Authorized Raw Sources]
    INDEX[Snapshot Index Builder]
    INDEX_STORE[(Versioned Index Store)]
    READ[Reader / Search / Graph / Query]

    UI --> API
    API --> AUTH
    AUTH --> ACL
    API <--> DB
    API <--> STORE
    API --> WORKER
    WORKER --> API
    API --> FREEZE
    FREEZE --> STORE
    WORKER --> ACP
    ACP --> SKILLS
    WORKER --> RAW
    API --> INDEX
    STORE --> INDEX
    INDEX --> INDEX_STORE
    INDEX --> DB
    READ --> DB
    READ --> STORE
    READ --> ACL
~~~

| 组件 | 唯一职责 | 不负责 |
|---|---|---|
| Web API / Control Plane | 身份解析、权限校验、Job 创建、状态查询、候选交付、审核、发布和回滚 | 直接执行长时间 Agent 任务 |
| SQLite | 正式指针、Snapshot 元数据、Job / Attempt、Candidate、报告索引、Approval、Release、授权和审计 | 存储 Wiki 正文或 Raw 源码 |
| Artifact Store | 不可变 Wiki Snapshot、Manifest、审核报告等持久文件制品 | 决定哪个版本正式生效 |
| Production Worker | 领取 Job、建立独立工作区、调用 Skill / ACP、生成候选和报告 | 修改正式指针、批准或发布 |
| Agent Runtime / Skill | 执行知识生产逻辑，输出候选文件和结构化结果 | 绕过 Worker 直接写正式目录 |
| Reader / Search / Graph / Query | 在请求开始时固定 Snapshot，读取同一版本 | 读取可变的 CLI 工作区 |
| Raw Source Adapter | 解析授权清单、固定 Git Commit / Filesystem Revision、按需读取文件 | 自动发现并授权未登记目录 |

### 2.1 两类执行单元

- **Run**：现有 Query / DeepQuery 的交互式执行。保留现有 runs、run_events、chat_sessions、chat_turns 语义。DeepQuery 单独校验 Raw 权限并固定 Raw Revision。
- **Job**：新增 Ingest / Update / 显式 Import 的持久任务。一个 Job 可以有多个 Attempt，但最多交付一个 Candidate。Job 不进入 Query Chat 的轮次恢复逻辑。

## 3. 实例目录与写入边界

源码仓库、用户输入目录和平台管理目录分离。以下是逻辑目录；实际根目录仍由实例配置决定。

~~~text
instance/
├── config.yaml
├── workspace/                         # 用户控制的输入区，不是正式发布区
│   ├── wiki-imports/
│   └── raw/                            # 也可登记 workspace 外的绝对路径
└── runtime/                            # 持久化实例数据，不是可随意清空的临时目录
    ├── state/
    │   └── runs.sqlite3                # 会话、权限、任务、审核与发布共用的实例数据库
    ├── artifacts/
    │   ├── .staging/                  # 与 snapshots 同卷，供原子 rename
    │   └── knowledge-bases/
    │       └── <kb-id>/
    │           ├── snapshots/
    │           │   └── <snapshot-hash>/
    │           │       ├── wiki/       # 不可变、平台管理的正式/候选快照内容
    │           │       └── manifest.json
    │           └── reports/
    │               └── <report-id>.json
    ├── jobs/
    │   └── <job-id>/
    │       └── attempts/
    │           └── <attempt-no>/
    │               ├── workspace/      # Worker 唯一可写的 Wiki 工作区
    │               ├── raw-catalog/    # 固定 Raw Revision 的目录清单
    │               └── logs/
    ├── indexes/
    │   └── <kb-id>/<snapshot-hash>/    # 可重建、按 Snapshot 隔离
    └── logs/
~~~

### 3.1 三种目录不能混用

| 目录 | 所有者 | 写权限 | Reader 是否读取 |
|---|---|---|---|
| 用户 Import / CLI 工作目录 | 用户 / 独立 Skill | 用户或调用方 | 否；只有显式导入后才成为候选输入 |
| Job Attempt Workspace | 对应 Worker Attempt | 仅该 Attempt | 否 |
| Artifact Store Snapshot | 平台 Control Plane | 冻结服务写入；Worker 不可写 | 只有正式指针指向的 Snapshot 可被普通读者读取 |

Worker 运行时只获得本次 Attempt 的工作区写权限，以及经过授权的 Raw Source 只读访问。Worker 不接收 Artifact Store 的写路径，也不持有更新正式指针的 API 权限。操作系统权限 / 沙箱是纵深防御；如果 Agent Runtime 无法限制写入范围，则不得将该 Runtime 用于生产写入任务。

**正式发布目录不是 CLI 当前工作目录，也不是用户原始 Wiki 路径。** 正式内容是 Artifact Store 中的不可变 Snapshot；当前正式版本由 SQLite 的 knowledge_base_heads 指针决定。外部工具可读取某个 Snapshot 的 wiki/ 普通 Markdown 目录，但不能原地修改它。

### 3.2 配置与旧版兼容

- workspace_root：用户工作区和相对 Raw Source 路径的解析根目录。
- runtime_root：SQLite、Artifact Store、Attempt Workspace、索引和日志的持久化根目录。清理缓存不得删除 artifacts/。
- 现有 knowledge_bases[].path 在迁移期只作为旧配置的 Import 来源路径；首次导入后，Reader 不再把它当成正式 Wiki 的实时读取路径。
- Wiki 内 sources.yaml 记录知识来源 / Revision / Evidence；Web 配置 raw_sources 是实例允许访问的 Raw Source 清单；用户级授权是第三层。三者不能互相替代。
- 当前 RunStore schema：`v15`。迁移在单一事务中完成，详见[迁移链](data-contracts.md#runstore-迁移)。多表聚合读取使用短只读事务；任务领取、状态变更和续租使用 `BEGIN IMMEDIATE`，取得写锁后再计算租期。启动不自动启用 WAL，离线切换与备份要求见 [Web 运维说明](../apps/web/README.md)。

## 4. Snapshot 与首次接入

### 4.1 唯一 Snapshot ID

新契约采用 wiki-inventory-v1：复用当前 wiki-lint 的完整文件清单和摘要算法。对每个普通文件计算 SHA-256，路径按 UTF-8 URL 编码；按编码路径排序，将 encoded_path + TAB + file_sha256 + LF 拼接后计算 SHA-256。正式 ID 为 sha256: 加 64 位小写十六进制。Snapshot Service 在该算法之外增加挂载点拒绝和导入前后稳定性检查。

- 递归纳入所有普通文件，不只纳入 Markdown。
- 排除真实 .git 元数据；空目录不进入摘要。
- 符号链接、junction / reparse point、特殊文件、不安全路径或读取期间变化均拒绝；Snapshot Service 另外拒绝跨挂载点目录。
- Manifest 可以记录 size、文件数、目录信息，但这些字段不改变 v1 摘要算法。
- Snapshot ID 是内容身份，不包含 KB ID、绝对路径、操作者、时间或 Raw Revision。存储路径仍按 KB 隔离，首期不跨 KB 物理去重。

**旧 Web Snapshot ID 不是同一算法。** 旧 Reader 的 64 位 ID 基于 KB ID、配置路径、Markdown 文件摘要、warnings 和 hidden count；它不等于 Wiki Lint 的全文件清单摘要。迁移时必须使用 snapshot_scheme=legacy-web-v1 保留历史引用，不能简单补上 sha256: 或声称二者相等。新数据统一使用 wiki-inventory-v1。

### 4.2 首次导入

~~~mermaid
flowchart TD
    A[管理员显式选择现有 Wiki 目录] --> B[服务端校验路径和读取权限]
    B --> C[复制到平台 staging]
    C --> D[计算完整 Manifest / Snapshot ID]
    D --> E[构建 Dependency / Visibility Manifest]
    E --> F[在 staging 副本上运行结构校验]
    F --> G{快照稳定且 Lint PASS?}
    G -- 否 --> H[记录失败；不改源目录和正式指针]
    G -- 是 --> I[冻结并写入 Artifact Store]
    I --> J[SQLite BEGIN IMMEDIATE：登记 Snapshot + Dependency / Visibility + initial_import Release + Head]
    J --> K[Reader 按 Head 的 Snapshot 与 Visibility 读取]
~~~

首次导入要求管理员具有 kb.admin / kb.import 权限，完整目录快照稳定，确定性结构校验为 PASS，并生成完整的 Dependency / Visibility Manifest。ISSUES 或 BLOCKED 不建立正式指针；警告可记录但不能伪装成内容语义核验。

- 平台只读取源目录，不覆盖、不移动、不清理原目录。
- 校验和冻结针对 staging 副本执行；复制前后或校验期间发生变化则失败。
- 优先从现有 Evidence / 来源登记识别 Raw 依赖；无 Evidence 的文件必须由管理员显式声明为非 Raw 或映射 Raw 来源。无法确认的文件标记 unknown，不得推断为公开内容。
- unknown 路径存在时可以登记为 quarantined Snapshot，但正常 Reader / Search / Graph / Query / DeepQuery 接口均拒绝内容读取。当前 Phase 2A 尚未提供隔离预览或重新分类 UI；分类完成前保持隔离，不得 declassify 到 kb_readers。
- Snapshot 冻结和 Manifest 持久化成功后，在同一 SQLite 事务中登记 Snapshot、Dependency / Visibility Manifest、初始 Release 事件和正式指针。Phase 2A 暂不预构建 Snapshot Index；索引与统一版本读取由 #8 实现。
- 相同内容重新导入，只有 Snapshot ID、Dependency Manifest ID 和 Visibility Manifest ID 全部相同才返回 no-op；来源归属或可见性变化不能静默复用旧权限记录，必须走受控候选 / Release 并推进 Release Sequence。
- 当前已有正式版本时，外部目录的显式导入生成 Candidate，不能直接覆盖正式指针。
- 导入失败不改变旧正式指针；若尚无正式版本，仍保持未初始化状态。

当前代码实现（Phase 2A / #25）使用 `POST /api/v1/admin/knowledge-bases/{knowledge_base_id}/initial-import` 显式导入配置中的 Wiki 路径，不接受客户端任意源路径。服务端在同一 Artifact Store 文件系统内 staging，复用内置 `wiki-inventory-v1` Validator，验证源目录稳定后冻结 Snapshot。Evidence footnote 中的 `source` / `revision` 自动形成 Raw 依赖与 Revision Set，并将 adapter / location / ref 的配置摘要固定进 Dependency Manifest；没有 Evidence 的文件必须由管理员显式分类。若最终 Visibility 为 `source_intersection`，Import 操作者必须持有每个依赖 Source 的 `raw.read`；若最终目标为 `all_kb_readers`，或在配置 Raw Sources 的 KB 中将无 Evidence 文件显式声明为 `declared_non_raw`，必须显式持有 `kb.declassify`，系统管理员也不隐式绕过。后续请求若 Raw Source ID 被移除或同 ID 的配置定位发生变化，Reader 会 fail closed。任何未分类文件或未配置的 Evidence Source 都会使 Head 进入 `quarantined`，普通 Reader / Search / Graph / Query / DeepQuery 均拒绝读取。确定性 Lint PASS 仍不代表 Evidence 内容已核验，Manifest 保留 `evidence_content_status=NOT_CHECKED`。

### 4.3 后续外部编辑

用户在原始目录中编辑，不会自动改变 Web 读者看到的内容。用户必须显式执行 Import；平台将目录冻结为 Candidate，与当前正式 Snapshot 计算 Diff，并进入同一审核报告链路（Lint、来源核验、AI Review）。Import 不启动 Ingest / Update 生产 ACP，但可以由独立 Review Worker 生成 AI Review 报告。Import Candidate 同样需要生成完整 Dependency / Visibility Manifest：同路径文件无论是否修改都继承 Base 依赖；移动、复制、拆分、合并文件必须通过 lineage 映射继承所有来源依赖；新 Evidence 只能增加依赖。设计目标中，只有整文件删除且没有保留输出继续引用该血缘时才可移除对应依赖；缩减修改后文件的依赖必须通过 kb.dependency.reduce 审批。当前 Dependency Reduction Approval 工作流尚未落地，运行时对所有 Base Raw 依赖缩减（包括整文件删除）均 fail closed；Re-import 只允许继承或增加依赖。发布前 Reader 始终读取旧 Head 和旧 Visibility Manifest。

## 5. Ingest / Update 生产链路

~~~mermaid
flowchart TD
    A[Web / CLI 创建 Job] --> B[校验 Principal / KB / Raw 授权]
    B --> C[固定 Base Snapshot + Release Sequence + Job Input Revision Set]
    C --> D[SQLite 持久化 Job / 输入摘要]
    D --> E[Worker 领取 Job 并取得 Attempt / Lease generation]
    E --> F[创建独立 Attempt Workspace]
    F --> G[执行 Skill / ACP]
    G --> H[冻结前检查点和完整性检查]
    H --> I[继承 Base 依赖并解析 Candidate 全量 Evidence]
    I --> J[Lint / Source Verification / AI Review]
    J --> K{是否能形成稳定 Snapshot?}
    K -- 否 --> L[Job failed / interrupted；不交付 Candidate]
    K -- 是 --> M[Control Plane 冻结 Snapshot + Dependency / Visibility Manifest]
    M --> N[Freeze Intent 仲裁与 SQLite 交付事务]
    N --> O[进入审核；正式 Head 不变]
~~~

- 创建 Job 时从同一个 Head 事务固定 `base_snapshot_id`、`base_release_sequence`、配置版本、请求摘要、允许使用的 Raw Source IDs 和 `job_input_revision_set_id`。
- Worker 每次执行都创建新的 Attempt ID / attempt_generation / 工作区；lease_generation 作为独立 fencing token。
- Worker 可写 Attempt Workspace，不能写 Artifact Store、正式 Head 或审批记录。
- Candidate 的 `candidate_evidence_revision_set_id` 从整个 Candidate 的有效 Evidence 计算，包括沿内容 lineage 从 Base 继承的历史 Evidence 和本次新增 Evidence；允许同一 Source 同时引用多个历史 Revision，不能只扫描最终文件当前可见的 Evidence 标记，也不能用 Job Input Revision Set 代替。
- Candidate 的 Raw 依赖按内容血缘继承：同路径修改仍继承 Base 全部依赖；移动、复制、拆分、合并通过 lineage 映射继承来源依赖；新增 Evidence 只增加依赖。设计目标允许在确认整文件删除且无保留输出引用该血缘时移除路径依赖；修改后文件缩减依赖必须通过 kb.dependency.reduce 审批。当前该审批工作流尚未落地，运行时对所有 Base Raw 依赖缩减均 fail closed，无法确认血缘则进入 quarantined。
- Lint、Source Verification 和 AI Review 报告绑定 Base / Candidate、两个 Revision Set、Dependency / Visibility Manifest 和策略版本。
- Snapshot 可稳定冻结但报告发现问题时，Candidate 仍可交付供审核 / 要求修改；阻断状态必须保留。无法建立稳定、安全的完整清单时不得冻结 Candidate。
- Job delivered 与 Candidate 插入在同一 SQLite 事务中完成；唯一约束是最后防线，交付权由 active Attempt 与 Freeze Intent 状态机仲裁。

### 5.1 Job 状态转换

| 当前状态 | 事件 / 条件 | 下一状态 | 约束 |
|---|---|---|---|
| queued | Worker 原子领取并获得租约 | claimed | 只能有一个有效 lease |
| claimed | Worker 启动 Agent | running | Attempt 工作区已建立 |
| running | Skill 执行完成，进入质量检查 | validating | Base / Release Sequence / Job Input Revision 不变 |
| validating | Snapshot 可稳定冻结 | freezing | Freeze Intent 已创建并绑定 active Attempt |
| freezing | Snapshot / Candidate / Job 交付事务完成 | delivered | Intent COMMITTED，同一 Job 最多一个 Candidate |
| queued | 用户取消 | cancelled | 尚未领取时立即取消 |
| claimed / running / validating / freezing | 用户请求取消 | cancel_requested | 取消与最终交付事务串行裁决 |
| 任一非终态活动状态 | 不可恢复错误 | failed | 保存失败码和事件 |
| 任一持有租约状态 | 租约过期 / Worker 消失 | interrupted | 不自动复用旧工作区 |
| interrupted | 当前 Attempt 有完整 FROZEN Intent、无取消且尚未 Retry | delivered | Reconciler 完成同一交付事务 |
| interrupted | 确认旧 Agent 停止并显式 Retry | queued | 原子废弃旧 Intent，再创建新 Attempt |
| cancel_requested | Worker / Agent 已停止，非提交 Intent 已 ABORTED | cancelled | Attempt 同步 cancelled；不创建 Candidate |

Candidate 的状态与 Job 状态独立：Job delivered 后 Candidate 进入 pending_review；Job 不因 Candidate 被驳回、要求修改或发布而重新执行。Freeze Intent 细节、Reconciler / Retry / Cancel 的仲裁顺序以 [数据契约](data-contracts.md#54-冻结交付协议) 为准。

## 6. 审核、批准和发布

### 6.1 三层检查不能混为一谈

1. **Lint**：确定性结构校验。只证明文件清单、Markdown 链接、Source Registry 和 Evidence 语法等结构条件；evidence_content_status=NOT_CHECKED 不代表 Evidence 已被来源核验。
2. **Source Verification**：对 Candidate 中每条 Evidence 的 `(source_id, revision)` 精确读取并核验 Locator、文件摘要和解析器版本。Candidate 可能同时保留同一 Source 的 R0、R1；本次 Job 的输入版本不能代替完整 Evidence Revision 集合。必须区分 RAW_ACCESS_DENIED（当前 Grant 不足，不可 Waiver）、REVISION_UNAVAILABLE（Grant 有效但历史内容不可恢复，可按 non-critical 规则 Waiver）和 RETRYABLE_ERROR（必须重试）；内容矛盾记为 contradicted 并硬阻断。
3. **AI Review**：对 Candidate 与 Base 的差异进行独立语义复核，记录发现、建议和检查覆盖范围。

每份报告都是不可变制品。缺失、失败、覆盖不足、绑定错误或与当前 Candidate 不匹配都必须显式呈现，不能用一个总的 PASS 掩盖。

### 6.2 批准门禁

- Lint BLOCKED 或 ISSUES：阻断批准和发布。
- 必需报告缺失、未完成、绑定的 Base / Candidate / Job Input Revision Set / Candidate Evidence Revision Set / Dependency Manifest / Visibility Manifest 不一致：阻断。
- 任一 Evidence 与结论矛盾：阻断。
- 未分类的 Evidence 默认按关键 Evidence 处理；关键 Evidence 无法核验：阻断。
- 只有 REVISION_UNAVAILABLE 的 non-critical Evidence 可由审核人逐项 Waiver；审核人必须持有该 Source 的当前 raw.read Grant，并记录失败诊断、理由和身份。Waiver 不把 Evidence 改成 verified、不移除 Raw 依赖，且仅允许在 source_intersection 范围内发布。
- RAW_ACCESS_DENIED、RETRYABLE_ERROR、Evidence 矛盾、关键 / 未分类 Evidence 未核验均不可 Waiver；Lint 阻断、报告缺失或绑定失效也不可放行。申请 kb_readers declassification 或依赖缩减时，相关 Evidence 必须全部可核验。
- AI Review 的非阻断建议仍可由审核人接受，或逐项记录理由后豁免。
- 候选发生变化必须生成新的 Snapshot / Candidate，重新运行报告并重新审核；旧报告和意见保留在旧 Candidate 上。

### 6.3 原子发布

发布 API 在 SQLite BEGIN IMMEDIATE 事务中重新核对：

1. 当前正式指针的 `current_snapshot_id` 与 Candidate 的 `base_snapshot_id` 相同；
2. 当前 Head 的 `release_sequence` 与 Candidate / Approval 绑定的 `base_release_sequence` 相同；中间即使发生发布后又回滚到同一个 Snapshot ID，旧 Candidate 仍然失效；
3. Candidate Snapshot 已冻结，且 Candidate / Approval / Reports / Dependency Manifest / Visibility Manifest 的 ID 完全一致；
4. 所有硬门禁仍通过，审核人和发布人权限、目标读者范围及 Raw 依赖授权仍有效；
5. 该 Snapshot 所需的索引已准备完成。

全部成立才插入 Release 事件（sequence = 当前 sequence + 1），并在同一事务切换 Snapshot / Visibility Manifest / Release Sequence。任一条件失败，事务回滚，旧版本继续服务。

两个 Candidate A / B 都基于 S0、sequence=10 时，A 先发布为 S1、sequence=11；即使随后回滚到 S0，sequence 也变成 12。B 仍因 base_release_sequence=10 过期而失败，不得自动把 B rebase 到 S0 / 12。B 必须重新基于当前 Head 生成、核验和审核。

### 6.4 回滚

回滚不是覆盖文件，而是一个新的 Release 事件，将正式指针切回历史 Snapshot。必须记录操作者、原因、目标 Snapshot、目标历史 Release 的 Visibility Manifest、原当前 Snapshot、原 sequence 和时间。回滚恢复目标历史 Release 对应的同一份 Visibility Manifest，并按当前 Raw Grant 重新检查访问；不能沿用当前 Head 的权限，也不能因回滚而扩大读者范围。回滚成功后 Release Sequence 继续递增，不恢复历史 sequence；此前基于旧 sequence 的 Candidate / Approval 不能复活。



## 7. 读取一致性与引用

- Reader、Search、Graph、Query 在请求开始时原子读取并固定 current_snapshot_id、current_visibility_manifest_id 和 release_sequence，整次请求都使用该组值。
- Search Index 按 (knowledge_base_id, snapshot_id) 构建。索引准备失败时不切换正式指针，旧 Snapshot 和旧索引继续服务。
- Chat Session 固定创建时的 snapshot_id + visibility_manifest_id；长对话不能悄悄切换到新 Snapshot 或同一 Snapshot 的新可见性版本。用户需要刷新到新版本时创建新 Session。
- DeepQuery Run 创建时原子固定 knowledge_base_id + wiki_snapshot_id + visibility_manifest_id + run_input_revision_set_id；该 Run 下所有引用必须继承这组版本，不得在生成引用时读取当前 Head 重新填充。
- Query Citation 绑定 snapshot_id + visibility_manifest_id + page_path；DeepQuery Citation 同时绑定 wiki_snapshot_id + visibility_manifest_id + run_input_revision_set_id + source_id + revision + path + locator。Candidate Evidence Citation 绑定整个 candidate_evidence_revision_set_id。
- 历史引用解析时，服务端先校验引用中的 Visibility Manifest 属于指定 KB / Snapshot，再按当前 Principal 的 KB Role 和 Raw Grant 重新授权；历史 Manifest / Approval 不会恢复已撤销的 Grant。若当前无权访问则拒绝，不能静默替换成当前 Head 的 Snapshot 或 Visibility Manifest。
- 旧 Snapshot 在仍被当前指针、Candidate、Release、Run、Chat、Evidence 或审计记录引用时不得回收。GC 只能清理无引用的 staging / Attempt 临时目录和过期缓存。

## 8. 授权模型

身份认证和授权策略分离：

- Authentication Adapter 将可信登录态映射为不可由客户端伪造的 principal_id。v1 采用 Engineer Wiki 内置 Local Account Provider（用户名 / 密码），具体生命周期、Session、密码存储与安全验收见 [Local Account Authentication](architecture/local-authentication.md)。
- KB Role 控制知识库读取、导入、生产、审核、发布和管理操作。
- Raw Source Grant 单独控制每个 Principal 能否读取某个 KB 下的某个 Raw Source。
- 有效 Raw 权限 = 实例配置明确登记的 Raw Source 上限 ∩ Principal 的 Raw Grant。
- DeepQuery 创建、Worker 物化 Raw 文件、Candidate / Diff / 报告读取、Approval 和 Publish API 都在服务端重复校验权限。
- 当前匿名浏览器 token / owner_id 只用于历史 Run / Chat 所有权隔离，不是可信审批身份，不得提升为 Principal。
- 未配置可信身份时只能启用明确绑定本机的单用户模式；多人网络部署在接入可信身份前，不开放生产写入、审核和发布。

### 8.1 Raw 派生内容

首期按整个 Snapshot 做保守分类，不做页面级 ACL：

- Snapshot 对应不可变 Dependency Manifest（逐路径记录 Raw / 非 Raw / unknown）和 Visibility Manifest（目标读者范围、分类完整性、策略版本）；Head、Candidate、Release 都引用确定的 Manifest ID。declassification Approval 独立引用 Visibility Manifest，Release Event 同时绑定 Approval 与 Manifest，避免双向引用形成循环依赖。
- 默认可见范围是具有 KB 读取权限且拥有整个 Snapshot 依赖的全部 Raw Source 读取权限的用户（source_intersection）。
- 增量更新按内容血缘继承依赖：同路径文件即使修改也保留 Base 依赖；移动、复制、拆分、合并必须有 lineage 映射并继承来源依赖；最终 Evidence 只能增加依赖。设计目标中，整文件删除且无保留输出引用该血缘时才可移除依赖；修改后内容要缩减依赖，必须由具备当前 Raw Grant 和 kb.dependency.reduce 的审核人读取精确历史 Revision 与最终文件后批准。当前 Dependency Reduction Approval 工作流尚未落地，运行时对所有 Base Raw 依赖缩减（包括整文件删除）均 fail closed；历史 Revision 不可用时不得缩减。
- 首次 Import 必须显式分类无 Evidence 文件；来源不明的文件标记 unknown，整个 Snapshot 进入 quarantined，正常 Reader / Search / Graph / Query 接口均拒绝内容读取；仅原 Import 操作者可在仍具备 kb.import 和源目录读取权限时通过专用分类预览访问。
- 若要将 Raw 派生内容发布给更广的 KB 读者，审核人必须同时具备全部相关 Raw Source 的当前读取权限和 kb.declassify 权限，并明确批准目标读者范围、逐项说明理由；相关 Evidence 必须全部可核验，不能用 non-critical Waiver 扩大可见范围。
- 若要从保留文件中移除 Raw 来源依赖，必须走独立 Dependency Reduction Review：审核人同时具备该 Source 的当前 raw.read Grant 和 kb.dependency.reduce 权限，并能读取精确历史 Revision 与最终 Candidate 文件；无法读取历史内容时只能保留依赖。
- Reader、Search、Graph、Query、Citation、Diff、报告和导出均使用同一 Visibility Manifest 做服务端检查。用户失去 Raw Grant 后，读取时重新检查，不能仅在 Job 创建时检查一次。
- 回滚恢复目标历史 Release 的 Visibility Manifest，并重新执行当前 Grant 检查；不能恢复旧权限或扩大范围。
- 页面级拆分、字段级脱敏和复杂数据标签留作后续，不作为 v1 的隐式能力。



## 9. Phase 0 验收场景

| 场景 | 输入 | 预期 |
|---|---|---|
| 并发发布与回滚 | A、B 基于 S0 / sequence=10；A 发布后再回滚到 S0 | Head sequence 变为 12；B 的旧 Candidate / Approval 因 sequence 不匹配而失败 |
| Worker 中断与 Retry | Attempt 1 已创建 Freeze Intent，Worker 崩溃 | Retry 与 Reconciler 事务竞争；只有先提交的一方取得交付权，旧 Intent 不复活 |
| 冻结后崩溃 | Snapshot 已原子落盘，但 DB 事务尚未提交 | Reconciler 仅能提交仍绑定 active Attempt / generation 且未取消的 FROZEN Intent |
| Raw 依赖继承 | Base 有 Raw-A 页面，本次 Job 只读取 Raw-B 并更新另一页，同时仅修改 Raw-A 页标题 | Candidate 仍依赖 Raw-A + Raw-B，并保留 Raw-A 历史 Evidence；只有 Raw-B 权限的用户不能读取整个 Snapshot |
| 多 Revision Evidence | Candidate 同时引用同一 Source 的 R0 和 R1，Job 只读取 R1 | Source Verification 分别核验 R0 / R1；R0 不可读时标记 unverified 并按关键性阻断 |
| 首次 Import unknown | 老 Wiki 有无 Evidence 的文件且无法确认来源 | Snapshot 进入 quarantined；正常 Reader API 拒绝内容读取，不能默认公开或 declassify |
| 外部目录编辑 | 当前正式 S0，用户修改 Import 目录 | Reader 仍显示 S0；显式 Import 后产生 Candidate，批准发布前仍不切换 |
| 重复导入 | 相同字节重复导入 | 仅当 Snapshot、Dependency 和 Visibility Manifest ID 全部相同才 no-op；来源归属变化必须产生新受控 Release |
| 报告绑定失效 | 报告来自旧 Candidate 或不同 Raw Revision Set | Approval / Publish 返回阻断，不允许复用旧报告 |
| 索引失败 | 新 Snapshot 已冻结但索引构建失败 | 当前正式指针不变，旧版完整可读 |
| 修改 / 移动 / 复制 Raw 派生页 | Raw-A 页面只改标题、移动或复制，最终 Evidence 未覆盖旧段落 | 所有保留输出继承 Raw-A；无血缘映射则 unknown / quarantined；不能按路径或 Evidence 缺失清除依赖 |
| 历史引用可见性 | 同一 Snapshot 绑定过两个 Visibility Manifest，历史 Citation 指向旧 Manifest | 按 Citation 中的 Manifest 定位并检查当前 Grant；不能替换为当前 Manifest |
| 历史 Revision 不可用 | Reviewer 有当前 Raw Grant，但 non-critical 的精确 Revision 已不存在 | 标记 REVISION_UNAVAILABLE，可逐项 Waiver；RAW_ACCESS_DENIED 不可 Waiver，依赖和 source_intersection 范围保持不变 |

## 10. 实施顺序

具体依赖和 PR 拆分见 [数据契约与实施计划](data-contracts.md#12-按依赖排序的-pr-计划)。总原则：先迁移并保持旧能力，再引入可信身份和 Job，最后打通审核、原子发布与统一读取；不在一次 PR 中重写所有模块。


### 10.1 Raw Revision 影响分析（Issue #10）

正式 Snapshot 的 Dependency Manifest 已固定每个页面的 Evidence Source / Revision / Locator。维护者可通过 Raw Revision 影响分析，将当前本地 Raw Source 与正式版本引用的历史 Revision 比较，并定位到具体 Wiki 页面及引用段落。Git 使用历史 Commit Tree 的文件 Blob SHA；Filesystem 只有在 Evidence 记录 `file_sha256` 时才能精确比较，历史内容不可恢复或覆盖不足时必须显示 unknown。

影响分析是只读操作，不自动 fetch 远程 Git、不修改正式 Wiki 或 Raw Source。维护者可选择受影响 / 未知页面创建普通 Update Production Job；提交时同时携带分析所绑定的 Snapshot ID、Release Sequence 和各 Raw Source 当前 Revision，服务端重新构建 Raw Catalog 并校验来源版本，变化时返回 `RAW_REVISION_CHANGED`；Job 事务内再检查 Head 未变化，否则返回 `HEAD_CHANGED`，要求重新分析。任务继续使用现有 Snapshot、Evidence 核验、Candidate、Review 和 Release 流程。详细状态、权限与限制见 [Raw Revision Impact Analysis](source-impact.md)。

