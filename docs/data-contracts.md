# Engineer Wiki 数据契约

> Contract v1 · 跨 Web、Worker、Skill、CLI 和文件制品的逻辑契约（核心 RunStore v15、Snapshot/Manifest、Production Job、Review/Publish、Local Auth 与 Authorization 均已落地）。

## 1. 通用约定

- 所有记录 ID 使用不可猜测的 UUID / 随机 ID；业务快照 ID 使用内容摘要。
- 时间统一使用 UTC RFC 3339，例如 2026-12-13T10:30:00.000Z。
- API 请求包含 contract_version: "1"；未知字段拒绝，不静默忽略。
- 写操作必须提供 idempotency_key。相同 Key + 相同请求摘要返回原结果；相同 Key + 不同请求摘要返回 IDEMPOTENCY_CONFLICT。
- 所有状态变更在 SQLite 事务中完成，并追加事件 / 审计记录；日志文本不是状态来源。
- 所有报告、候选和审批均引用不可变 Snapshot ID；禁止只绑定工作目录路径或可变 Git Branch 名称。

## 2. Snapshot Manifest

### 2.1 Snapshot ID

snapshot_id = "sha256:" + SHA256(canonical_inventory_bytes)，算法名称为 wiki-inventory-v1。

对每个普通文件生成一条记录：

~~~text
url_encode_utf8(relative_path, safe="/-._~") + TAB
+ sha256(file_bytes) + LF
~~~

按编码后的路径字节升序排列后拼接并计算 SHA-256。与现有 wiki-lint 的清单和摘要算法一致：排除真实 .git 元数据，不把空目录、绝对路径、文件 size、mtime、owner 或权限位纳入摘要；拒绝符号链接、junction / reparse point、特殊文件和不安全路径。Snapshot Service 另外拒绝挂载点，并在复制 / 校验前后检查目录稳定性。完整文件内容纳入，不限于 Markdown。

### 2.2 Manifest 示例

~~~json
{
  "manifest_version": 1,
  "snapshot_scheme": "wiki-inventory-v1",
  "snapshot_id": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "file_count": 2,
  "total_bytes": 1204,
  "files": [
    {
      "path": "architecture/startup.md",
      "size": 1024,
      "sha256": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    },
    {
      "path": "index.md",
      "size": 180,
      "sha256": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    }
  ]
}
~~~

Manifest 的 files 按规范路径排序。示例摘要为占位值。Manifest 自身不放入被计算的 wiki/ 目录，不参与自身摘要。操作者、创建时间、父 Snapshot、Import 路径等 provenance 存 SQLite 元数据，不写进内容摘要。初次 Import 也必须在切换正式指针前完成必需索引构建；索引失败则保留未初始化状态或旧 Head。

### 2.3 历史 Web ID 兼容

现有 Web Reader 的旧 ID 是 64 位 hex，但算法包含 KB ID、配置路径、Markdown 子集、warnings 和 hidden count；与 wiki-inventory-v1 不同。

迁移规则：

- 新数据使用 snapshot_scheme=wiki-inventory-v1 和带 sha256: 前缀的 Snapshot ID。
- 旧 Run / Chat 保留 snapshot_scheme=legacy-web-v1 和原始 64 位值，不进行字符串补前缀或错误映射。
- 历史记录可查阅；是否能在迁移后的旧路径继续对话由兼容层判断，不能匹配时提示新建 Session。
- 新 Query / DeepQuery API 使用完整 canonical Snapshot ID。迁移期旧 API Adapter 可接收 legacy ID，但不得把它与新 Snapshot ID 混用。

## 3. Raw Revision 与 Evidence 契约

### 3.1 Raw Revision

每个 Job / DeepQuery Run 在执行前固定可访问来源及 Revision：

| Adapter | Revision 表示 |
|---|---|
| Git | 完整 Commit SHA（40 或 64 位小写 hex），不能保存 branch / tag 名作为最终 Revision |
| Filesystem | 对来源完整文件清单计算的 sha256: 加 64 位小写十六进制 |

Raw Source 的配置 ID、Wiki `sources.yaml` 中的来源记录和 Principal 的授权 Grant 是三个不同对象。来源必须先在实例配置 allow-list 中登记，再按 Principal 授权；不能通过 Wiki 中写入 Source ID 自动扩大权限。

### 3.2 Job Input Revision Set

`job_input_revision_set_id` 只描述本次 Job 实际获准读取的输入版本。一个 Job 对同一个 Raw Source 固定一个 Revision；多来源按 `source_id` 升序排列，以规范 JSON 计算 ID。每条记录至少包含：

~~~json
{
  "source_id": "project-source",
  "adapter": "git",
  "revision": "0123456789abcdef0123456789abcdef01234567",
  "catalog_manifest_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc"
}
~~~

同一 Job 的所有 Attempt 沿用完全相同的 Job Input Revision Set；若源 Revision 已无法读取，任务阻断并要求创建新 Job，不得静默切换到最新内容。规范化方式固定为 UTF-8 JSON、对象键排序、无多余空白（等价于 `sort_keys=true`、`separators=(',', ':')`），数组按 `source_id` 升序；对该字节序列计算 SHA-256 并使用 `sha256:` 前缀。

### 3.3 Candidate Evidence Revision Set

`candidate_evidence_revision_set_id` 描述整个 Candidate 中所有 Evidence 实际引用的来源版本，不等同于 Job Input Revision Set。

- 从 Candidate 全部文件的有效 Evidence 中构建集合：包括最终文件显式声明的 Evidence，以及通过内容 lineage 从 Base 继承的历史 Evidence；不能只扫描 Candidate 文件当前可见的 Evidence 标记。按唯一三元组 `(source_id, adapter, revision)` 去重；同一个 Source 可以同时出现 R0、R1 等多个 Revision。
- Dependency Manifest 必须持久化完整的 `candidate_evidence_revision_set` 数组；每条记录绑定 `catalog_manifest_sha256`。Revision Set ID 是该数组规范 JSON 的 SHA-256。
- 若同一三元组出现不同 Catalog 摘要，视为证据元数据冲突，Source Verification 必须 BLOCKED。若精确历史 Catalog 无法重建，摘要可为 null，但该记录必须保留在 Revision Set 中，并同时记录 `catalog_failure_code`（RAW_ACCESS_DENIED / REVISION_UNAVAILABLE / RETRYABLE_ERROR / CONTRADICTED）；null 不得被解释为已核验。
- 规范化方式同上，但数组按 `(source_id, adapter, revision)` 字典序排列。
- 增量 Update 必须保留所有仍有内容血缘的历史 Evidence；即使文件被修改、移动、复制、拆分或合并，Base Evidence 仍进入有效 Evidence 集合，除非相应内容已删除且不再被任何保留文件引用，或通过 Dependency Reduction Review 获批缩减。因此该集合可能包含本次 Job 没有读取的历史 Revision。
- Source Verification 必须按每条 Evidence 的 `(source_id, revision)` 获取精确版本并核验，不能只检查 Job Input Revision Set。Git Adapter 通过完整 Commit SHA 从本地对象库读取；Filesystem Adapter 仅在当前完整文件清单仍与请求 Revision 一致时可重放，不保存历史字节归档。
- 每次读取历史 Revision 都重新校验当前 Principal 的 `raw.read` Grant，并区分授权状态与内容可用性：当前 Grant 缺失、Source 不在 allow-list 或绑定不匹配，记为 RAW_ACCESS_DENIED，不得伪装成普通历史缺失，也不可 waiver；当前 Grant 有效但精确 Git Commit / Filesystem Revision 已不存在或无法恢复，记为 REVISION_UNAVAILABLE，对应 Evidence 为 unverified，再按关键性执行门禁；临时 Adapter 故障记为 RETRYABLE_ERROR，重试前不可 waiver；Locator / 文件摘要与实际内容矛盾记为 contradicted 并硬阻断。任何情况都不得用最新 Revision 替代。
- 当前 Worker 将未分类 Evidence 按 critical 处理；任意未核验项均阻断批准。Reviewer 必须同时持有 Base 与 Candidate 所涉及 Raw Source 的当前 `raw.read` Grant。Base Raw 依赖缩小目前 fail-closed：在逐项 Dependency Reduction Approval 工作流实现前，不允许通过删除页面或移除引用将历史 Raw 依赖降级为 kb_readers。只有后续 Review Decision 明确分类为 non-critical 且满足逐项 Waiver 规则时，才允许 PARTIAL 门禁。
- Git Revision 可在本地对象库仍保留时按精确 Commit 重放；Filesystem Revision 若无法长期保留或重建，应明确报告 REVISION_UNAVAILABLE，不得声称已验证。

### 3.4 Evidence

~~~json
{
  "source_id": "project-source",
  "adapter": "git",
  "revision": "0123456789abcdef0123456789abcdef01234567",
  "catalog_manifest_sha256": "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
  "path": "src/startup.cpp",
  "locator": "line:40-58",
  "kind": "code",
  "file_sha256": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
  "parser_version": null
}
~~~

DOCX Evidence 还必须记录原始文件 `file_sha256`、Parser 契约版本和 block Locator（例如 `table:1/row:1/cell:2`）。Evidence 不得只绑定文件名或可变路径。来源核验结果逐条引用上述完整定位信息。

## 4. Principal 与授权契约

### 4.1 Principal

认证适配器输出服务端可信的身份对象：

~~~json
{
  "principal_id": "principal_...",
  "issuer": "configured-provider",
  "subject": "stable-provider-subject",
  "display_name": "Reviewer"
}
~~~

客户端不能自行提交或覆盖 principal_id、Role、Raw Grant。当前 Web 的匿名 browser owner 只用于隔离旧 Run / Chat，不具备审批身份属性。

### 4.2 KB Role

v1 采用按 Knowledge Base 授权的轻量 Role；一个 Principal 可有多个 KB Role。

| Role | 权限 |
|---|---|
| reader | 读取当前正式 Snapshot、Search、Graph 和允许范围内的引用 |
| producer | reader + 创建 Ingest / Update Job、读取自己有权访问的 Candidate |
| reviewer | 读取有权访问的 Candidate / 报告，提交 Review Decision |
| publisher | 发布已批准 Candidate、执行回滚 |
| admin | 配置 KB、显式 Import、管理 KB / Raw Grant、管理发布策略 |

角色可组合；是否允许同一人同时生产、审核和发布由实例策略决定。首期不强制四眼审批，但所有动作必须记录可信 Principal。kb.dependency.reduce 与 kb.declassify 是独立的特殊权限：前者只允许审核已移除 Raw 派生内容的依赖缩减，后者只允许批准扩大 Raw 派生内容的读者范围；二者必须显式授予，不能由 reviewer / admin Role 自动推导。

### 4.3 Raw Grant

raw_source_grants 的逻辑主键为：

~~~text
(principal_id, knowledge_base_id, raw_source_id)
~~~

Grant 只表达 raw.read。有效权限要求：

1. Source 存在于当前实例的 Raw allow-list；
2. Source 绑定当前 Knowledge Base；
3. Principal 对该 Source 有有效 raw.read Grant；
4. 当前请求的 Candidate / Run / 报告也允许该 Principal 访问。

DeepQuery 在创建 Run 前校验，Worker 每次物化文件时再校验；不能只在前端隐藏选项。

### 4.4 Snapshot 依赖与可见性契约

每个 Candidate 必须生成两份不可变的安全元数据制品，并在 Candidate / Release / Head 中引用其 ID：

1. **Dependency Manifest**：描述整个 Snapshot 的内容来源依赖。
2. **Visibility Manifest**：描述该 Snapshot 的目标读者范围、分类完整性和策略版本。是否已获 declassification 批准由独立 Approval / Release 记录证明，不嵌入 Manifest。

Dependency Manifest 至少包含：

~~~json
{
  "schema_version": 1,
  "knowledge_base_id": "project-a",
  "snapshot_id": "sha256:...",
  "files": [
    {
      "path": "wiki/startup.md",
      "classification": "raw_derived",
      "evidence": [
        {
          "source_id": "project-source",
          "revision": "0123456789abcdef0123456789abcdef01234567"
        }
      ],
      "lineage": [
        {
          "base_snapshot_id": "sha256:...",
          "base_path": "wiki/startup.md",
          "relation": "same_path_modified"
        }
      ],
      "dependency_reduction_approval_ids": []
    },
    {
      "path": "wiki/overview.md",
      "classification": "declared_non_raw",
      "evidence": []
    }
  ],
  "unknown_paths": [],
  "raw_source_ids": ["project-source"],
  "candidate_evidence_revision_set_id": "sha256:..."
}
~~~

~~~json
{
  "schema_version": 1,
  "visibility_manifest_id": "sha256:...",
  "dependency_manifest_id": "sha256:...",
  "knowledge_base_id": "project-a",
  "snapshot_id": "sha256:...",
  "classification_status": "complete",
  "visibility_mode": "source_intersection",
  "allowed_raw_source_ids": ["project-source"],
  "target_scope": "kb_readers_with_all_raw_grants",
  "policy_version": "visibility-v1"
}
~~~

`files[].evidence` 表示有效 Evidence，而不只是 Candidate 文件中当前可见的 Evidence 标记：它必须包含沿 lineage 从 Base 继承的历史 Evidence 和本次新增 Evidence。Candidate Evidence Revision Set 必须从这些有效 Evidence 计算，保证标题修改或移动路径不会丢失仍保留内容的历史 Revision。

`visibility_manifest_id` 由规范 JSON 摘要生成；摘要输入不包含自身 ID。`quarantined` 模式不设置普通读者范围，所有常规内容读取入口拒绝访问。`kb_readers` 模式只声明目标读者范围（例如 `all_kb_readers`），本身不代表已授权；独立 Approval 必须引用该 `visibility_manifest_id`，绑定相同目标范围、授权人和理由，Release Event 再同时引用 Approval 与 Manifest。Manifest 不保存 Approval ID，避免 Approval 引用 Manifest、Manifest 又反向引用 Approval 的循环依赖。

- `classification` 只能是 `raw_derived`、`declared_non_raw` 或 `unknown`。没有 Evidence 不等于没有 Raw 依赖；不能仅凭“未发现 Evidence”自动认定为 `declared_non_raw`。
- Dependency Manifest 的摘要使用规范 JSON，独立于内容 Snapshot ID；因此 Snapshot ID 仍只代表文件内容，来源归属变化不会伪装成内容变化。
- `raw_source_ids` 是整个 Snapshot 所有 `raw_derived` 文件依赖的 Source ID 并集，而不是本次 Job 的输入列表。
- `unknown_paths` 非空时，Visibility Manifest 的 `classification_status=unclassified`、`visibility_mode=quarantined`。普通 Reader / Search / Graph / Query / DeepQuery / Citation / Diff / 报告 / 导出接口一律拒绝内容读取。Phase 2A 当前不提供隔离预览或重新分类 UI；Import 操作者只能在原始源目录侧检查并重新发起受控导入，不能通过普通 Reader 绕过隔离。`kb.admin` 本身不绕过 Raw Grant。未完成分类前不得发布给普通 Reader 或 declassify 到 `kb_readers`。
- 全部文件都明确归属后，`classification_status=complete`。v1 默认 `source_intersection`：读者必须拥有 KB read，并拥有整个 Snapshot 依赖的全部 Raw Source read。
- `kb_readers`：可见于全部 KB reader，但必须经 `kb.declassify` 授权审核，记录目标范围、批准人、理由、Dependency Manifest ID 和策略版本；Worker 或普通发布请求不能自动扩大范围。
- v1 不提供页面级 ACL。只要 Snapshot 中存在来自受限 Raw 的派生内容，整个 Snapshot 按上述规则保护。

**首次 Import 的依赖归属：**

- 优先从现有 Wiki Evidence / 来源登记中解析 `source_id + revision`。
- 管理员必须对未带 Evidence 的文件显式声明 `declared_non_raw`，或通过 Import Dependency Map 指定其 Raw 来源。
- 无法确认来源的文件标记为 `unknown`，不能推断为公开内容；导入可保留为 quarantined Snapshot，但所有普通内容 API 均不可读取；当前版本不提供隔离预览或重新分类 API。
- 后续补齐归属时生成新的 Dependency / Visibility Manifest，并进入审核或受控管理操作；不能原地覆盖历史 Manifest。

**增量 Update 的依赖继承与内容血缘：**

- 以 Base Snapshot 的 Dependency Manifest 为起点。Raw 依赖跟随内容血缘，不跟随当前路径，也不能只根据 Candidate 最终 Evidence 重算。
- 同路径文件只要在 Base 中存在，无论内容摘要是否变化，都必须继承该路径的全部原依赖；标题修改、格式调整或 Evidence 未覆盖旧段落，都不能自动缩小依赖。
- 移动、复制、拆分或合并文件时，Candidate 必须为每个输出文件提供 lineage，列出 base_snapshot_id、base_path 和关系类型（same_path_unchanged、same_path_modified、moved、copied、split、merged）。多个来源的依赖取并集。内容摘要完全相同且 Base 匹配唯一时，服务端可自动建立血缘；匹配不唯一时必须合并所有可能来源的依赖，不能任选一个。移动后同时修改内容、复制后再编辑等情况必须显式提供血缘映射。
- 最终 Evidence 和显式 Raw 来源声明只能增加依赖，不能覆盖或删除从 Base 血缘继承的依赖。新文件若无法证明为独立非 Raw 内容、也没有完整血缘映射，必须标记 unknown，不能因缺少 Evidence 自动变成 declared_non_raw。
- 删除一个文件只移除该路径自身的依赖；若任一保留文件的 lineage 仍指向它，来源依赖必须继续保留。无法确定某个新路径是否保留了旧内容时，按 unknown 处理并隔离。
- 对修改后仍保留的文件，普通编辑、Diff、Evidence 缺失或文本片段删除都不能自动缩小来源依赖。只有显式 Dependency Reduction Review 才能移除某个来源：审核人必须同时具有该 Source 的当前 raw.read Grant 和 kb.dependency.reduce 权限，检查对应历史来源 Revision 与最终 Candidate 文件，确认受限派生内容已完全移除，并记录被移除的 Source、Base Snapshot / 路径、Candidate Snapshot / 路径 / 文件摘要、精确 Revision、理由、审核人和时间。新 Dependency Manifest 必须引用该不可变审批记录。若历史 Revision 不可用或审核人没有 Grant，不能批准依赖缩减；只能保守保留原依赖。
- kb.dependency.reduce 只用于证明内容依赖已移除；若内容仍然 Raw-derived、只是希望扩大读者范围，必须另走 kb.declassify，不能以依赖缩减代替公开审批。
- Candidate 的依赖并集由所有最终保留文件及其完整 lineage 计算，不能直接使用 Job Input Revision Set 代替。

**统一执行点：**

- Candidate、报告、Diff、Reader、Search、Graph、Query、Citation、导出和附件读取都必须引用同一 `visibility_manifest_id` 并在服务端执行访问检查；不能只保护 Raw 文件接口或前端入口。
- 发布事务必须校验 Candidate 绑定的 Dependency / Visibility Manifest 完整、不可变且策略合法；审核人必须具备全部依赖 Raw Source 的读取权限。扩大到 `kb_readers` 时还必须有 `kb.declassify`。
- Head 保存 `current_visibility_manifest_id`，每条 Release Event 保存 `target_visibility_manifest_id`。回滚必须恢复目标历史 Release 对应的同一份 Visibility Manifest，不得沿用当前 Head 的权限，也不得把受限 Snapshot 自动变成公开 Snapshot。
- Raw Grant 撤销后，所有读取入口按当前 Grant 重新判定；历史 Release / Approval 不会绕过当前授权。
- Snapshot 内容 ID 与 Dependency / Visibility Manifest ID 分离。同一内容重新导入，只有 Snapshot ID、Dependency Manifest ID 和 Visibility Manifest ID 全部相同才是 no-op；若来源归属或可见性变化，必须产生新的候选 / 受控 Release 并推进 Release Sequence，不能静默复用旧权限记录。

## 5. Job / Attempt 契约

### 5.1 Job 输入

~~~json
{
  "contract_version": "1",
  "idempotency_key": "ingest-project-a-20261213-01",
  "knowledge_base_id": "project-a",
  "operation": "update",
  "base_snapshot_id": "sha256:...",
  "base_release_sequence": 12,
  "raw_source_ids": ["project-source"],
  "job_input_revision_set_id": "sha256:...",
  "request": {
    "goal": "更新启动流程和依赖关系",
    "selected_paths": []
  }
}
~~~

`base_snapshot_id` 与 `base_release_sequence` 必须在创建 Job 时从同一个 Head 事务读取并固定。后续任何 Release（包括回滚）都会推进 sequence，因此仅 Snapshot ID 相同不代表 Job 基线仍然有效。

operation 为 ingest、update 或 import。Import 由平台 Snapshot Service 执行，不启动 Ingest / Update 生产 ACP；导入 Candidate 后仍进入同一必需报告与人工审核链路，AI Review 可由独立 Review Worker 执行。Ingest / Update 由 Production Worker 执行。首次 Import 的 base 可为空；后续 Import 必须同时绑定当前 Snapshot ID 和 Release Sequence。


#### 显式 Re-import 已有 Wiki

已完成 Initial Import 的知识库可通过 `POST /api/v1/knowledge-bases/{knowledge_base_id}/reimport` 显式导入当前 Wiki 目录中的人工编辑。请求包含：

- `contract_version`、`idempotency_key`、`reason`。
- `file_classifications`：可选的路径到 Raw Source ID 列表映射。空列表表示尝试将文件声明为非 Raw；若该文件继承了 Base Raw 依赖或 Evidence，继承的 Raw 限制优先，空列表不能清除它们。只有最终分类确实为 `declared_non_raw` 且 KB 配置了 Raw Source 时，调用者才必须持有 `kb.declassify`。未声明的新文件或被修改后无法继承分类的文件保持 unknown，并阻断 Re-import。
- 声明只能增加 Raw 依赖，不能删除 Base 的 Raw 依赖或 Evidence。Raw 依赖缩减仍必须走独立的 Dependency Reduction Approval。

Re-import 要求 `kb.import`，并要求调用者对所有配置的 Raw Source 持有 `raw.read`。平台固定当前 Published Head、Wiki 内容摘要和 Raw Revision Set；校验路径、文件清单、依赖、可见性与内容稳定性后，将目录复制到内容寻址 Artifact Store。原 Wiki 目录只读，不会被覆盖；Published Head 不会因 Re-import 改变。

Re-import 创建 `operation=import` Job 和 FROZEN Freeze Intent，不进入 Ingest / Update Production Worker 的 Job Claim 队列，也不启动用于改写 Wiki 的 ACP Agent。Worker Reconciler 对冻结快照生成 Lint、Source Verification、AI Review 和 Agent Runtime 报告，再交付为 `pending_review` Candidate。只有现有 Review / Approval / Publish 流程可以改变读者可见的 Published Head。相同幂等请求返回原 Job / Candidate；内容相同的 Snapshot 由 Artifact Store 复用。只有 Snapshot ID、Dependency Manifest ID 和 Visibility Manifest ID 均与 Published Head 相同时才返回 no-op；若内容相同但来源归属或可见性 Manifest 发生变化，仍创建 Candidate，审核发布后推进 Release Sequence。

若 Re-import API 在 Candidate Freeze 前异常退出，Worker 会在 Import Freeze Lease 过期后将 Job / Attempt 标记为 interrupted，再把 PREPARING Intent 标记 ABORTED；仍在运行的旧 API 请求因 fencing 校验失败，不能继续交付。原 Head 和原始 Wiki 文件保持不变。FROZEN 之后由 Reconciler 完成同一交付事务，不能重新生成或覆盖 Candidate。


### 5.2 Job 与 Attempt 分离

Job 代表用户的一次逻辑请求；Attempt 代表某个 Worker 的一次实际执行。Job 的输入、Base Snapshot、Base Release Sequence 和 Job Input Revision Set 在创建后不可变；重试只增加 Attempt，不改变输入。

| 字段 | Job | Attempt |
|---|---|---|
| 身份 | job_id、active_attempt_id | attempt_id / attempt_no |
| 幂等 | owner + KB + operation + idempotency_key | job_id + attempt_no |
| 输入 | request digest、base Snapshot、base release sequence、Job Input Revision Set、Skill fingerprint | worker_id、attempt_generation、lease_generation、工作区 |
| 状态 | queued / claimed / running / validating / freezing / delivered / failed / interrupted / cancel_requested / cancelled | claimed / running / validating / freezing / succeeded / failed / interrupted / cancel_requested / cancelled / superseded |
| 产物 | 最多一个 Candidate | 可有日志和临时产物，不得自行登记 Candidate |

`attempt_generation` 标识 Job 的第几次实际执行，每次 Retry 严格递增；`lease_generation` 是 Worker Lease 的 fencing token，每次 Worker 领取 / Retry 发生所有权变化时递增。Job 同时保存当前 `active_attempt_id`。Reconciler 不冒充 Worker、不续用旧 Worker Lease；它通过 SQLite 写事务串行接管已冻结制品。任何旧 Attempt 的写入或交付都必须被 active_attempt_id、attempt_generation 和 lease_generation 共同约束。

每个 Job 最多一个 Candidate，逻辑唯一键为 `candidate.job_id`；该唯一约束只是最后一道防线，不能替代 Attempt / Freeze Intent 仲裁。若用户要基于不同输入重跑，必须创建新 Job。

Job 状态转换规则：

| 当前状态 | 触发条件 | 下一状态 |
|---|---|---|
| queued | Worker 原子领取并获得 Lease | claimed |
| claimed | Worker 已启动 Agent | running |
| running | Skill 执行完成，进入检查 | validating |
| validating | 完整 Snapshot 可稳定冻结 | freezing |
| freezing | Snapshot / Candidate / Job 交付事务完成 | delivered |
| queued | 领取前取消 | cancelled |
| claimed / running / validating / freezing | 收到取消请求 | cancel_requested；在取消与交付事务中先提交者获胜 |
| 任一非终态活动状态 | 不可恢复错误 | failed |
| 任一持有 Lease 的状态 | Lease 过期 | interrupted |
| interrupted | 当前 Attempt 有完整 FROZEN Intent、无取消且尚未 Retry | delivered，由 Reconciler 完成同一交付事务 |
| interrupted | 确认旧 Agent 停止并显式 Retry | queued，并创建新 Attempt |
| cancel_requested | Worker / Agent 已停止，非提交 Intent 已 ABORTED | cancelled；Attempt 同步 cancelled | 不创建 Candidate，清理无引用 staging |

取消请求与最终交付使用同一 SQLite 写事务串行仲裁：若交付先提交，Job 已是 delivered，取消请求返回 `ALREADY_DELIVERED`；若取消请求先提交，Job 进入 `cancel_requested`，之后的交付事务必须拒绝。待 Worker / Agent 停止并完成 Intent 清理后，再将 Job / Attempt 置为 cancelled。成功交付时 Attempt 与 Job delivered 在同一事务进入 succeeded / delivered；Retry 成功时旧 Attempt 进入 superseded。`cancel_requested` 和 `cancelled` 均不可 Retry。

Candidate 的状态独立于 Job。Job delivered 后即终态；Candidate 后续可进入 approved、rejected、changes_requested、published 或 stale，不回写 Job 状态。

### 5.3 租约和 fencing

- Worker 领取 Job 时，在 SQLite 事务内校验 `active_attempt_id`，分配 `worker_id`、`lease_expires_at` 和递增 `lease_generation`。Reconciler 不改变 Worker 的 lease_generation；它依赖单实例 SQLite 的写事务串行化来竞争交付与 Retry。
- Heartbeat 延长当前租约；所有进度、Freeze Intent 创建 / 更新和交付请求都必须携带当前 `attempt_id + attempt_generation + lease_generation`。
- 过期租约的旧 Worker 即使恢复，也不能更新状态、创建 Freeze Intent 或交付候选。
- 每个 Attempt 的工作区完全隔离，不能复用可变目录。
- 租约过期后标记 interrupted。确认旧 ACP / Agent 进程停止前，不启动可能重复写入的 Retry。
- Retry 必须通过一个 SQLite 事务完成：确认 Job 尚未 delivered / cancelled；将旧 Attempt 的非终态 Freeze Intent 标记为 `SUPERSEDED`；递增 `attempt_generation` 和 `lease_generation`；切换 `active_attempt_id` 并创建新 Attempt。固定沿用 Job 的 Base、Base Release Sequence 和 Job Input Revision Set。
- Retry 与 Reconciler 的交付事务必须竞争同一 Job 行锁 / SQLite 写事务，不能在事务外先判断再提交。

### 5.4 冻结交付协议

跨文件系统与 SQLite 不做虚假的分布式事务，使用持久 Freeze Intent。一个 Job 同一时刻最多有一个未终结 Intent。

Freeze Intent 至少包含：

~~~json
{
  "intent_id": "freeze_...",
  "job_id": "job_...",
  "attempt_id": "attempt_...",
  "attempt_generation": 2,
  "lease_generation": 7,
  "candidate_id": "candidate_...",
  "snapshot_id": "sha256:...",
  "state": "FROZEN"
}
~~~

Intent 状态只能按以下规则转换。数据库必须保证同一 Job 最多一个 state 为 PREPARING / FROZEN 的活动 Intent（例如对活动状态建立部分唯一索引）；终态 Intent 永不复活：

| 状态 | 含义 | 允许的下一状态 |
|---|---|---|
| PREPARING | Control Plane 已持久化冻结意图，正在复制 / 校验 staging | FROZEN、ABORTED、SUPERSEDED |
| FROZEN | Snapshot 与依赖 / 可见性制品已不可变落盘并完成摘要校验，等待 DB 交付 | COMMITTED、ABORTED、SUPERSEDED |
| COMMITTED | Snapshot、Candidate、报告索引与 Job delivered 已在同一 DB 事务提交 | 终态 |
| ABORTED | 取消、校验失败或无法恢复，交付权已撤销 | 终态 |
| SUPERSEDED | Retry 已原子地废弃旧 Attempt 的交付权 | 终态 |

交付步骤：

1. Worker 请求冻结；Control Plane 在一个 SQLite 事务中校验 Job 仍为 validating、无取消请求、Attempt 是 active Attempt 且 generation 匹配，然后创建 PREPARING Intent 并将 Job 转为 freezing。
2. Control Plane 从 Attempt Workspace 复制到 staging；自行重算 Snapshot Manifest、Dependency Manifest 和 Visibility Manifest，不信任 Worker 自报摘要。
3. 对 staging 副本运行 Lint / 必需报告；确认稳定后原子 rename 到 Artifact Store。所有制品只读后，将 Intent 转为 FROZEN。
4. 最终 SQLite 交付事务必须同时校验：Job 状态为 freezing，或因 Lease 过期进入 interrupted 但尚未 Retry；`active_attempt_id`、`attempt_generation`、`lease_generation` 与 Intent 完全一致；Intent 仍为当前 FROZEN；没有已提交的取消请求；Candidate / Snapshot / Dependency / Visibility / Report 绑定一致。通过后在同一事务插入 Candidate、报告索引，更新 Job 为 delivered，并把 Intent 标记 COMMITTED。
5. 若进程在 FROZEN 与 DB 提交之间崩溃，Reconciler 可以接管并提交同一 Intent。Reconciler 在 BEGIN IMMEDIATE 写事务中重新校验上述 Job / Attempt / generation / cancellation 条件；不依赖旧 Worker Lease，也不修改 Worker 的 lease_generation。单实例 SQLite 保证 Reconciler 与 Retry 的最终事务串行竞争。
6. 若 Intent 仍为 PREPARING，Reconciler 不得猜测或直接交付；先确认旧 Agent / Worker 已停止，再将 Intent 标记 ABORTED，清理 staging，Job 进入 interrupted，等待显式 Retry。只有完整、不可变且摘要已复核的 FROZEN Intent 才允许 Reconciler 完成交付。
7. Retry 与 Reconciler 最终交付事务原子竞争：若 Reconciler 先提交，Job 已 delivered，Retry 被拒绝；若 Retry 先提交，旧 Intent 被标记 SUPERSEDED 且 generation 已递增，Reconciler 必须拒绝旧制品。旧 Intent 永远不能在新 Attempt 启动后复活。
8. 取消请求先在 SQLite 事务中将 Job 置为 `cancel_requested`，从而阻止后续交付；确认 Worker / Agent 停止后，将未提交 Intent 标记 ABORTED，并将 Job / Attempt 置为 cancelled。若交付事务先提交，Job 已为 delivered，取消 API 返回 `ALREADY_DELIVERED`，不得撤销 Candidate。
9. COMMITTED 后重复交付请求返回原 Candidate；ABORTED / SUPERSEDED 制品只能作为无引用制品清理，不能再次登记。

## 6. Candidate 与报告契约

### 6.1 Candidate

~~~json
{
  "candidate_id": "candidate_...",
  "job_id": "job_...",
  "knowledge_base_id": "project-a",
  "base_snapshot_id": "sha256:...",
  "base_release_sequence": 12,
  "candidate_snapshot_id": "sha256:...",
  "job_input_revision_set_id": "sha256:...",
  "candidate_evidence_revision_set_id": "sha256:...",
  "dependency_manifest_id": "sha256:...",
  "visibility_manifest_id": "sha256:...",
  "raw_source_ids": ["project-source"],
  "visibility_mode": "source_intersection",
  "classification_status": "complete",
  "status": "pending_review",
  "created_by": "principal_...",
  "created_at": "2026-12-13T10:30:00.000Z"
}
~~~

Candidate 一旦创建即不可变。其 `raw_source_ids` 和可见性必须来自整个 Candidate 的 Dependency / Visibility Manifest，不能从 Job 本次输入列表直接复制。状态：

~~~text
pending_review -> approved -> published
       |             |
       |             +-> stale（Base Snapshot 或 Base Release Sequence 已变化）
       +-> changes_requested -> 新 Job / 新 Candidate
       +-> rejected
~~~

changes_requested 不允许原地修改旧 Candidate；新一轮修改必须生成新 Snapshot、依赖 / 可见性制品和 Candidate，旧意见保留并可追溯。

### 6.2 Report

三类必需报告：

| report_type | 检查对象 | 必须包含 |
|---|---|---|
| lint | 完整 Candidate 文件树 | Validator 版本、Snapshot ID、PASS / ISSUES / BLOCKED、findings、Evidence 语法计数、内容核验限制 |
| source_verification | Candidate 中每条 Evidence | Base / Candidate、Job Input Revision Set、Candidate Evidence Revision Set、逐条 locator、verified / unverified / contradicted、failure_code（RAW_ACCESS_DENIED / REVISION_UNAVAILABLE / RETRYABLE_ERROR / CONTRADICTED）、失败原因、覆盖统计；状态 PASS / PARTIAL / BLOCKED / FAIL |
| ai_review | Base 与 Candidate Diff | 模型 / Skill / Prompt 标识、Base / Candidate、两个 Revision Set ID、Dependency / Visibility Manifest ID、覆盖范围、findings 和建议；状态 PASS / ISSUES / BLOCKED / FAIL |

每份报告至少包含：

~~~json
{
  "report_id": "report_...",
  "report_type": "source_verification",
  "report_version": 1,
  "base_snapshot_id": "sha256:...",
  "candidate_snapshot_id": "sha256:...",
  "job_input_revision_set_id": "sha256:...",
  "candidate_evidence_revision_set_id": "sha256:...",
  "dependency_manifest_id": "sha256:...",
  "visibility_manifest_id": "sha256:...",
  "status": "PARTIAL",
  "coverage": {
    "total": 20,
    "verified": 18,
    "unverified": 2,
    "contradicted": 0
  },
  "tool_version": "implementation-version",
  "created_at": "2026-12-13T10:30:00.000Z"
}
~~~

Lint 不读取 Raw 时，两个 Revision Set 字段可以为 null；Source Verification / AI Review 必须绑定 Candidate Evidence Revision Set，且明确记录其使用的 Job Input Revision Set。报告 JSON 文件存 Artifact Store，SQLite 存索引和绑定字段。报告创建后不可覆盖；重跑生成新 report_id。任何 Snapshot、Revision Set、Dependency / Visibility Manifest 或策略绑定不一致都标记 stale，不得参与批准。



### 6.3 Evidence 关键性与 Waiver

- 每条 Evidence 的关键性为 critical、non_critical 或 unclassified；未分类按 critical 处理。
- contradicted 一律阻断；critical / unclassified 的 unverified 阻断。
- 只有 failure_code=REVISION_UNAVAILABLE 的 non-critical Evidence 才允许逐项 waiver。审核人必须具有该 Source 的当前 raw.read Grant 和批准权限；Waiver 记录 finding_id、report_id、source_id、revision、failure_code、理由、Principal、Grant 检查结果和时间。
- RAW_ACCESS_DENIED 不可 waiver；RETRYABLE_ERROR 必须重试或按失败处理，不得以 Waiver 掩盖；contradicted、关键 / 未分类 Evidence 未核验均硬阻断。
- Waiver 不把 unverified 改成 verified，不移除 Dependency Manifest 中的 Raw 依赖，也不代表内容已安全公开。Waiver 仅可在默认 source_intersection 范围下满足 non-critical Evidence 的批准门禁；若申请 kb_readers declassification 或 Dependency Reduction，相关 Evidence 必须全部可核验，不能依赖 Waiver。
- AI Review 的非阻断建议可被接受或记录理由后豁免。
- Lint BLOCKED / ISSUES、报告缺失、绑定失效、关键 Evidence 未核验或任何 Evidence 矛盾均不可 waiver。

## 7. Review / Approval 契约

Review Round 绑定：

~~~text
candidate_id
base_snapshot_id
base_release_sequence
candidate_snapshot_id
job_input_revision_set_id
candidate_evidence_revision_set_id
dependency_manifest_id
visibility_manifest_id
lint_report_id
source_verification_report_id
ai_review_report_id
policy_version
~~~

审核记录追加保存，不覆盖旧意见。Review Round 固定 Base Snapshot / Base Dependency / Base Visibility、Candidate Snapshot / Dependency / Visibility、报告集合与策略版本；Decision / Approval 不可变追加并复制上述绑定及报告摘要，Waiver 逐条绑定 Finding 和原报告。后端接口包括 Candidate 列表 / 详情、Base-to-Candidate Markdown Diff、Review Decision、Publish、Release History 和 Rollback；Diff 同时校验 Base 与 Candidate 的 Raw Grant，限制单文件 256 KiB、总 Diff 512 KiB、最多 100 个变更文件。所有写接口要求登录态 CSRF 校验，并在 SQLite 写事务内重新检查当前角色和基线。

一个 Review Decision 包含：

- decision：approve / reject / request_changes
- principal_id、created_at、reason
- 逐条 Evidence 关键性分类与 Waiver
- Dependency Reduction Approval：绑定 Base Snapshot / Dependency Manifest、Candidate Snapshot / 路径 / 文件摘要、被移除的 Raw Source IDs 和精确 Revision、审核人、理由及时间；新 Dependency Manifest 引用该审批 ID
- 绑定的报告 ID 集合和报告摘要
- target_visibility；若扩大到 kb_readers，还需 declassification 权限和理由

Review Decision / Approval 必须不可变地复制 Review Round 的 `base_release_sequence`、Candidate、两个 Revision Set ID、Dependency Manifest ID、Visibility Manifest ID、报告 ID 集合及报告摘要，不能只保存一个 approve 状态。若 target_visibility 为 `kb_readers`，Approval 还必须绑定该次 declassification 的目标范围、授权人和理由。批准前服务端重新检查所有硬门禁、报告绑定、Base Snapshot 与 Base Release Sequence 是否仍有效、审核人权限和目标读者范围。审核人必须持有 Candidate Dependency Manifest 中全部 Raw Source 的当前 `raw.read` Grant；对可用的 Evidence Revision，Source Verification 必须已按精确 Revision 核验。若某条 non-critical Evidence 因 `REVISION_UNAVAILABLE` 无法读取，审核人可以在保有该 Source 当前 Grant 的前提下查看不可用诊断并逐项 Waiver，不要求其读取不存在的 Revision；这不适用于 `RAW_ACCESS_DENIED` 或 `RETRYABLE_ERROR`。Dependency Reduction 还必须具有 `kb.dependency.reduce`，并实际读取被移除依赖对应的精确历史 Revision 与最终 Candidate 文件；历史内容不可用时不得批准缩减。扩大到 `kb_readers` 时还必须有 `kb.declassify`，且相关 Evidence 不得依赖 Waiver。客户端展示的 PASS 不能替代服务端复核。



## 8. Published Head / Release 契约

### 8.1 正式指针

~~~json
{
  "knowledge_base_id": "project-a",
  "current_snapshot_id": "sha256:...",
  "current_visibility_manifest_id": "sha256:...",
  "release_sequence": 12,
  "status": "published",
  "updated_at": "2026-12-13T10:30:00.000Z",
  "updated_by": "principal_..."
}
~~~

SQLite 的 knowledge_base_heads 是唯一权威指针。Reader 必须在请求开始时原子读取并固定 `current_snapshot_id + current_visibility_manifest_id + release_sequence`。Artifact Store 中 Snapshot 目录是否存在不代表它已经正式发布。

### 8.2 Release Event

~~~json
{
  "release_id": "release_...",
  "knowledge_base_id": "project-a",
  "sequence": 13,
  "action": "publish",
  "from_snapshot_id": "sha256:...",
  "to_snapshot_id": "sha256:...",
  "target_visibility_manifest_id": "sha256:...",
  "rollback_target_release_id": null,
  "base_release_sequence": 12,
  "candidate_id": "candidate_...",
  "approval_id": "approval_...",
  "idempotency_key": "publish-candidate-...",
  "actor_principal_id": "principal_...",
  "reason": "Approved candidate",
  "created_at": "2026-12-13T10:30:00.000Z"
}
~~~

`sequence` 是 Knowledge Base 级单调递增序列，从 initial_import 的 1 开始；initial_import、publish 和 rollback 每次都递增，任何操作都不能回退或重置它。`base_release_sequence` 是本次发布所依据的 Head 序列，必须与 Candidate / Approval 绑定值一致。

首次 Import 是特殊的 initial_import Release：要求管理员显式操作、完整 Snapshot 稳定且 Lint PASS；同时必须生成 Dependency / Visibility Manifest。Evidence footnote 中的 source / revision 自动形成 Raw 依赖与 Revision Set；Dependency Manifest 同时固定每个依赖 Raw Source 的 adapter / location / ref 配置摘要。Import 操作者必须对每个依赖 Source 持有当前 `raw.read`；若最终目标为 `all_kb_readers`，或在配置了 Raw Sources 的 KB 中显式将无 Evidence 文件声明为 `declared_non_raw`，必须显式持有 `kb.declassify`，系统管理员不隐式绕过。后续读取若 source ID 被移除或同 ID 的配置摘要发生变化则 fail closed。没有 Evidence 的文件必须显式分类为非 Raw 或映射到配置中的 Raw Source。无法确认的路径或未配置的 Evidence Source 标记 unknown。若有 unknown 内容，Head 初始化为 quarantined，所有正常 Reader / Search / Graph / Query / DeepQuery API 均拒绝内容读取。当前 Phase 2A 尚未提供隔离预览 / 重新分类 UI；不得将 quarantined 内容作为普通知识发布。不伪装成普通 Candidate Approval。Evidence 内容核验状态仍为 NOT_CHECKED。后续发布必须有有效 Approval。

相同内容重新导入，只有 Snapshot ID、Dependency Manifest ID 和 Visibility Manifest ID 全部相同才是 no-op。若来源归属或可见性变化，即使 Snapshot ID 相同，也必须走受控候选 / 发布流程并推进 sequence。

### 8.3 发布原子性与并发

发布事务使用 BEGIN IMMEDIATE 并校验：

- `expected_current_snapshot_id == knowledge_base_heads.current_snapshot_id`
- `expected_current_release_sequence == knowledge_base_heads.release_sequence`
- Candidate 的 `base_snapshot_id + base_release_sequence` 同时等于当前 Head；不能只比较 Snapshot ID
- Candidate Snapshot 已冻结，且 Candidate / Approval / Reports / Dependency Manifest / Visibility Manifest 的 ID 完全一致
- Approval 绑定同一 `base_release_sequence`，报告和策略未过期，硬门禁通过
- 当前 Principal 有发布权限，且目标可见范围合法；依赖清单完整，unknown 内容不能发布给普通 Reader
- 所需 Snapshot Index 已 ready

通过后同一事务插入 Release Event（sequence = 当前 sequence + 1）、更新 Head 的 Snapshot / Visibility Manifest / sequence，并将 Candidate 标记为 published。失败返回明确错误码，不修改任何正式状态。

建议错误码：

| Code | 含义 |
|---|---|
| BASE_SNAPSHOT_MISMATCH | 当前 Snapshot 与 Candidate 基线不同，必须重新生成并审核 |
| BASE_RELEASE_SEQUENCE_MISMATCH | 中间发生过发布或回滚；即使 Snapshot ID 恢复相同，旧 Candidate / Approval 也必须失效 |
| CANDIDATE_NOT_FROZEN | Candidate 制品不存在或摘要不匹配 |
| APPROVAL_STALE | Approval 绑定的 Candidate / Base / Release Sequence / Reports 不一致 |
| REVIEW_BLOCKED | 存在不可豁免的审核阻断项 |
| REPORT_MISSING | 必需报告不存在或未完成 |
| RAW_ACCESS_DENIED | 当前 Principal 无权访问依赖 Raw 或精确 Revision；不得通过 Waiver 绕过 |
| VISIBILITY_MANIFEST_INVALID | 依赖或可见性制品缺失、冲突或策略不合法 |
| VISIBILITY_APPROVAL_INVALID | kb_readers 发布缺少与当前 Visibility Manifest 精确绑定的初始 declassification 或 Review Approval |
| DEPENDENCY_LINEAGE_UNRESOLVED | 无法确认保留内容的来源血缘；将相关路径标记 unknown 并隔离 |
| DEPENDENCY_REDUCTION_DENIED | 缺少当前 Raw Grant / kb.dependency.reduce 权限，或精确历史 Revision 不可用；保留原依赖 |
| INDEX_NOT_READY | 必需索引未准备完成，保持旧版正式指针 |
| IDEMPOTENCY_CONFLICT | 同一幂等 Key 对应不同请求 |

### 8.4 Rollback

Rollback 创建新的 Release Event，action=rollback，记录 from / to、操作者、理由和幂等 Key；不删除或改写旧 Release。请求必须指定 `rollback_target_release_id`，不能只指定 Snapshot ID，因为同一 Snapshot 内容可能在不同 Release 中绑定不同来源归属。目标 Snapshot 必须存在、曾经发布过，并恢复该目标历史 Release 绑定的同一个 `target_visibility_manifest_id`，不得套用当前 Head 的可见性，也不得重新推断或扩大目标范围。

回滚前校验目标历史 Release 的 Visibility Manifest 仍完整、策略允许；Reader 仍按该 Manifest 与当前 Raw Grants 做实时授权检查。若 Raw Grant 已撤销，相关用户仍不可读取，不得因回滚恢复旧权限。回滚事务使用 expected-current Snapshot + expected-current Release Sequence 原子校验；回滚成功后 sequence 继续递增，不恢复历史 sequence。此前基于旧 sequence 的 Candidate / Approval 全部 stale，即使目标 Snapshot ID 被回滚到相同值也不能复活。



## 9. Index / Citation 契约

- Index 的逻辑主键为 (knowledge_base_id, snapshot_id, index_type, index_version)。
- Index 状态为 building / ready / failed；只读 ready 索引。
- 新 Snapshot 发布前准备好必需索引；失败不改变 Head。旧索引保留以支持回滚和历史引用。
- 每个 Reader / Search / Graph / Query 请求固定一个 Snapshot ID 和与之对应的 visibility_manifest_id，所有页面、摘要、图谱节点和引用返回同一版本对。
- Query Citation：knowledge_base_id + snapshot_id + visibility_manifest_id + page_path + optional heading/anchor。
- DeepQuery Run 创建时必须原子固定 knowledge_base_id、wiki_snapshot_id、visibility_manifest_id 和 run_input_revision_set_id；该 Run 产生的所有 DeepQuery Citation 原样继承这组版本绑定。
- DeepQuery Citation：knowledge_base_id + wiki_snapshot_id + visibility_manifest_id + run_input_revision_set_id + source_id + revision + path + locator + file_sha256 + parser_version。这里的 visibility_manifest_id 始终指向该引用所绑定的 Wiki Snapshot 的可见性版本；Candidate Evidence Citation 另绑定整个 candidate_evidence_revision_set_id。
- Citation 是不可变的历史定位信息，不是永久授权凭证。解析时必须校验 Visibility Manifest 确实属于引用的 KB / Snapshot，再按请求时 Principal 的当前 KB Role 和 Raw Grant 重新授权；历史 Manifest 或历史 Approval 不恢复已撤销的 Grant。
- 若历史 Snapshot / Visibility Manifest 不存在、摘要不匹配或当前 Principal 不再有权访问，返回不可解析 / RAW_ACCESS_DENIED；禁止静默替换为当前 Head 的 Snapshot 或 Visibility Manifest。
- Snapshot ID 过期或制品缺失时返回不可解析状态，不允许静默解析到当前最新版。

## 10. 逻辑持久化映射

以下为目标逻辑实体，物理表可按实现合并，但唯一约束、事务边界和审计语义必须保留。

| 实体 / 表 | 关键字段 | 存储位置 | 写入者 |
|---|---|---|---|
| knowledge_base_heads | knowledge_base_id、current_snapshot_id、current_visibility_manifest_id、release_sequence、status、updated_by、updated_at | SQLite | Import / Publish Service |
| snapshots | knowledge_base_id、snapshot_id、snapshot_scheme、manifest_path、file_count、total_bytes、source_path、created_by、created_at | SQLite + Artifact Store | Snapshot Service |
| initial_import_requests | knowledge_base_id、idempotency_key、request_digest、snapshot_id、dependency_manifest_id、visibility_manifest_id、result_json、created_by、created_at | SQLite | Import Service |
| snapshot_dependency_manifests | dependency_manifest_id、snapshot_id、path_dependencies（raw_source_ids / evidence_refs / revision_refs）、unknown_paths、raw_source_ids、revision_set、source_config_digests、file_lineage、dependency_reduction_approval_ids | SQLite + Artifact Store | Snapshot / Import Service |
| snapshot_visibility_manifests | visibility_manifest_id、dependency_manifest_id、visibility_mode、classification_status、target_scope、policy_version | SQLite + Artifact Store | Snapshot Service |
| production_jobs | job_id、owner、operation、base_snapshot、base_release_sequence、job_input_revision_set、active_attempt_id、attempt_generation、request_digest、status | SQLite | API / Job Service |
| job_attempts | attempt_id、job_id、attempt_generation、worker、lease_generation、workspace、status | SQLite + jobs/ | Worker / Job Service |
| job_events | job_id、cursor、event_type、message、created_at | SQLite | Job Service |
| freeze_intents | intent_id、job_id、attempt_id、attempt_generation、lease_generation、candidate_id、snapshot_id、dependency_manifest_id、visibility_manifest_id、state | SQLite | Snapshot Service |
| candidates | candidate_id、job_id、base_snapshot、base_release_sequence、candidate_snapshot、job_input_revision_set、candidate_evidence_revision_set、dependency_manifest_id、visibility_manifest_id、status | SQLite | Candidate Service |
| validation_reports | report_id、type、base、candidate、job_input_revision_set、candidate_evidence_revision_set、dependency_manifest_id、visibility_manifest_id、path、status | SQLite + artifacts/reports | Validator / Review Worker |
| review_rounds | candidate_id、round、base_release_sequence、revision_set_ids、dependency_manifest_id、visibility_manifest_id、report_set、policy_version、status | SQLite | Review Service |
| review_decisions | decision_id、approval_id、decision、principal、base_snapshot_id、base_release_sequence、base_dependency_manifest_id、base_visibility_manifest_id、candidate_id、revision_set_ids、dependency_manifest_id、visibility_manifest_id、report_set、report_summary、target_visibility_scope、reason、evidence_classifications、waivers、dependency_reduction_approvals、idempotency_key、created_at | SQLite（append-only） | Review Service |
| release_events | release_id、sequence、from、to、target_visibility_manifest_id、rollback_target_release_id、base_release_sequence、action、actor、reason | SQLite | Publish Service |
| kb_principal_grants | principal、kb_id、role | SQLite | Admin Service |
| raw_source_grants | principal、kb_id、source_id、permission | SQLite | Admin Service |
| audit_events | actor、action、resource、reason、request_id、created_at | SQLite append-only | Control Plane |
| snapshot_indexes | kb_id、snapshot_id、index_type、version、status、path | SQLite + indexes/ | Index Builder |

既有 Run / Chat 和生产 Job 共用实例 SQLite，但状态机独立。发布事务同时校验 Head、Candidate、Approval 和 Release。

### RunStore 迁移

当前 RunStore schema：`v15`。版本来自 SQLite `PRAGMA user_version`，与 Contract v1、Manifest 的 `schema_version` 及 Wiki 内容格式无关。新库从 0 初始化；既有 v3 至 v14 可增量升级，其他未知版本拒绝打开。

| 引入版本 | 持久化变化 |
|---|---|
| v6 | 浏览器身份与历史 Run / Chat 归属 |
| v7 | 生产 Job、Attempt、候选与校验报告 |
| v8 | 本地账号和登录会话 |
| v9 | KB 角色、Raw 授权、特殊权限与审计 |
| v10 | Snapshot、依赖与可见性清单、首次导入幂等记录、Release Event 和 Head |
| v11 | `production_workers` 独立记录 Worker 心跳有效期，不与 Job 租约混用 |
| v12 | Review Round / Decision，审核决定与发布事件不可变保护 |
| v13 | 历史 Run / Chat 的可见性绑定 |
| v14 | 生产 Attempt 进程监督与安全重试 |
| v15 | `auth_login_rate_limits` 保存客户端和全局登录额度 |

升级前停止 API 和所有 Worker，备份数据库及其引用的文件制品；SQLite 备份不包含 Artifact Store。迁移失败应整体回滚，不得以空库替换旧数据。恢复后核对历史会话与正式 Head。操作步骤见 [Web README](../apps/web/README.md)。

新增迁移时，追加上表并同步仓库和 Web 的 README、两份架构文档以及本文的当前版本声明。安装 Web 开发依赖后，在仓库根目录运行 `python -m pytest -q apps/web/backend/tests/test_schema_docs.py`，对照新建数据库校验版本。

## 11. Phase 0 场景走查

### 11.1 两个并发 Candidate

初始 Head 为 S0、release_sequence=10：

1. Job-A / Candidate-A 与 Job-B / Candidate-B 均固定 base=S0、base_release_sequence=10。
2. A、B 可并行生产、核验和审核。
3. A 先发布：事务确认 Head=S0 且 sequence=10，写 Release A，Head 更新为 SA、sequence=11。
4. 执行回滚：Head 恢复到 S0，但新增 rollback Release，sequence=12。
5. B 再发布：虽然 Head Snapshot ID 又等于 S0，但 sequence=12 不等于 Candidate-B.base_release_sequence=10，返回 BASE_RELEASE_SEQUENCE_MISMATCH；旧 Approval 不复活。
6. B 必须重新基于当前 Head（S0 / sequence=12）创建 Job、生成新 Candidate、运行所有报告并重新审核。

### 11.2 Worker 中断

1. Job 固定 S0、base_release_sequence=10 和 Job Input Revision Set R0；Attempt-1 获得 attempt_generation=1、lease_generation=1 和独立工作区。
2. 若 Attempt-1 只创建 PREPARING Intent 后崩溃，确认旧 Agent 停止后，Retry 事务将旧 Intent 标记 SUPERSEDED，再递增 generation 并创建 Attempt-2；旧 Reconciler 不能交付。
3. 若 Attempt-1 已形成 FROZEN 制品，Reconciler 与 Retry 在 SQLite 事务中竞争：Reconciler 先提交则 Job delivered、Retry 被拒绝；Retry 先提交则旧 Intent SUPERSEDED、Reconciler 被拒绝。
4. 取消与交付同样串行裁决：取消先提交则 ABORTED / cancelled；交付先提交则返回已交付。
5. 任意旧 Worker 即使恢复，也因 active_attempt_id、attempt_generation 或 lease_generation 不匹配而无法写入或交付。
6. Job 的 Candidate 唯一约束作为最后防线，不能代替上述交付权仲裁。

### 11.3 两个 Raw 权限不同的账号

假设 KB 配置了 Raw-A / Raw-B：

| Principal | KB Role | Raw-A | Raw-B |
|---|---|---|---|
| Alice | reader + producer + reviewer | read | deny |
| Bob | reader + producer | deny | read |

- Alice 创建只读取 Raw-A 的 DeepQuery / Job 可以继续；请求 Raw-B 时 API 返回 RAW_ACCESS_DENIED，Worker 不会拿到 Raw-B 路径。
- Bob 对 Raw-B 同理；不能通过直接调用文件接口、猜测候选 ID 或复用 Alice 的 Run ID 取得 Raw-A。
- 假设当前 Snapshot 有 Raw-A 派生页面；本次 Job 只读取 Raw-B 并更新另一页面，同时仅修改 Raw-A 页面标题。Candidate 必须继承 Raw-A 依赖及其历史 Evidence，整个 Snapshot 的依赖并集为 Raw-A + Raw-B；Bob 只有 Raw-B 权限，仍不能读取 Snapshot、Diff、报告或派生内容。
- Reader、Search、Graph、Query、Citation、Diff、报告和导出都读取同一 Visibility Manifest；不能只在 Raw 文件接口做 ACL。
- 若确需让全部 KB Reader 查看派生内容，必须由具备全部相关 Raw 读取权限和 kb.declassify 的授权人明确批准目标范围并填写理由。
- 撤销 Alice 的 Raw-A Grant 后，服务端读取时立即重新检查，不因旧报告、旧 Release 或已登录 Cookie 而继续放行。

### 11.4 同一 Source 的多 Revision Evidence

1. Base Snapshot 中保留 Source-A / R0 的 Evidence。
2. 本次 Job 只读取 Source-A / R1，并新增引用 R1 的内容。
3. Candidate Evidence Revision Set 必须同时包含 (Source-A, R0) 与 (Source-A, R1)；Job Input Revision Set 只包含 R1。
4. Source Verification 分别读取 R0、R1 的精确内容并校验 locator / file hash。
5. 若审核人仍有 Source-A 的当前 Grant，但 R0 已被仓库清理，R0 标记 unverified / REVISION_UNAVAILABLE；若为 non-critical，可逐项 Waiver 并保留 Raw-A 依赖，只能按 source_intersection 发布。若审核人没有当前 Grant，记为 RAW_ACCESS_DENIED，不得 Waiver；critical / unclassified 仍阻断。

### 11.5 首次 Import 的未知来源

1. 首次 Import 扫描已有 Evidence 和来源登记，并要求管理员显式声明未带 Evidence 文件的来源归属。
2. 已确认非 Raw 的文件标记 declared_non_raw；能识别来源的文件标记 raw_derived；无法确认的文件标记 unknown。
3. unknown_paths 非空时，Visibility Manifest 标记 unclassified / quarantined；普通 Reader API 无权读取内容，仅原 Import 操作者可在仍具备源目录读取权限和 kb.import 时使用专用分类预览。
4. 补齐依赖映射后生成新的 Dependency / Visibility Manifest，经过规定的审核或受控发布；不能把旧 Manifest 原地改成公开。

### 11.6 修改、移动和复制后的 Raw 内容血缘

1. Base Snapshot 的 wiki/startup.md 含 Raw-A 派生段落，Candidate 只修改标题，且最终 Evidence 没有覆盖该段落；修改后的文件必须继承 Raw-A 依赖及其历史 Evidence。
2. 将该页移动到新路径、复制到另一页，或拆分 / 合并到多个页面时，所有输出文件通过 lineage 映射继承来源依赖；复制与移动不能清除 Raw-A。
3. 仅删除旧路径不够；只要任何保留文件仍引用该来源血缘，Candidate 的 Raw 依赖并集仍包含 Raw-A。
4. 若要从修改后的保留文件中移除 Raw-A，必须通过 kb.dependency.reduce 审批，审核人读取精确历史 Revision 和最终文件并留下不可变记录；历史 Revision 不可用时不得缩减。缺少或无法确认血缘时标记 unknown 并隔离。

### 11.7 相同 Snapshot 的历史可见性引用

1. 同一 snapshot_id 曾分别绑定 Visibility Manifest V0、V1。
2. 在 V0 下生成的 Query / DeepQuery Citation 必须保留 V0 的 visibility_manifest_id，不能只存 Snapshot ID。
3. 解析历史引用时先确认 V0 确实属于该 Snapshot，再按当前 Principal 的 KB Role / Raw Grant 重新授权；Grant 撤销后拒绝访问，不得替换为 V1 或当前 Head 的 Manifest。

### 11.8 历史 Revision 不可用与授权不足

1. Reviewer 仍有 Source-A 的当前 raw.read Grant，但精确历史 Revision R0 已不可恢复：标记 REVISION_UNAVAILABLE。
2. 若 Evidence 为 non-critical，可基于失败诊断逐项 Waiver；Evidence 仍为 unverified，Raw 依赖不变，发布范围仍为 source_intersection。
3. 若 Reviewer 缺少当前 Grant，标记 RAW_ACCESS_DENIED，不允许 Waiver；若 Evidence 为 critical / unclassified，或错误为临时故障 / 内容矛盾，同样不能放行。

## 12. 按依赖排序的 PR 计划

| 顺序 | 对应 Issue | PR 范围 | 主要验收 |
|---|---|---|---|
| 0 | #3 | 本 PR：架构、数据契约、状态机、场景走查和迁移顺序；不改运行行为 | 并发 / 回滚、Freeze Intent 竞争、Raw 依赖继承、多 Revision Evidence、首次 Import unknown 五个场景可按契约推演 |
| 1 | #4 | 迁入 Skills / Web / Parser，保持旧功能等价；统一 Parser；增加 legacy Snapshot Adapter；SQLite v6 数据迁移演练 | 旧测试、共享 Fixture、历史会话不丢失 |
| 2 | #5 | Job / Attempt / Lease / fencing / Freeze Intent / Candidate 交付 | Reconciler、Retry、Cancel 并发时最多一个交付权，旧 Intent 不复活 |
| 3 | #6 | Trusted Principal、KB Role、Raw Source Grant、Snapshot Dependency / Visibility Manifest 和服务端访问检查 | 两账号 Raw 权限隔离；增量更新继承旧依赖；所有 Reader / Diff / 报告入口使用同一 Visibility Manifest |
| 4 | #7 | 首次 Import、Review Gate、Approval、原子 Publish / Rollback | A/B 并发、Release Sequence 防旧 Approval 复活、回滚可见性继承、首次 Import unknown 分类 |
| 5 | #8 | Reader / Search / Graph / Query 统一读取正式 Snapshot 和版本化索引 | 更新、发布、回滚时所有读取入口版本一致 |
| 6 | #9 | Candidate Diff、报告展示、审核意见、Waiver 和审计工作台 | 要求修改后新 Candidate 重新审核，历史意见不丢 |

#5 与 #6 在 #4 完成后可以并行；#7 必须同时依赖二者。#8 依赖 #7 的正式指针；#9 在稳定发布路径上完善 UI。每个 PR 只增加一个可验收的能力边界，不一次性重写所有模块。

## 13. 设计边界与未决项

- v1 是单实例、单机 SQLite；不承诺多机共享 SQLite、分布式 Worker 或跨站点调度。
- v1 使用整个 Snapshot 级 Raw 派生可见性，不实现页面级 ACL。
- v1 可信身份 Provider 采用 Engineer Wiki 内置 Local Account Provider（用户名 / 密码）；不依赖外部身份服务。账号、密码、Session、管理员 Bootstrap 与兼容迁移见 [Local Account Authentication](architecture/local-authentication.md)。契约不把匿名浏览器 ID 当成账号。
- Agent Runtime 必须能限制生产 Worker 的写入范围；无法约束的 Runtime 不允许直接参与正式生产任务。
- AI Review 模型、Prompt 和 Skill Fingerprint 作为报告 provenance 保存；不把模型判断当作结构校验或来源核验。
- Snapshot Hash v1 复用现有 Wiki Lint 算法；若未来要改变清单范围或规范化规则，必须升级 snapshot_scheme，不能悄悄改变已有 ID 的含义。


## 14. Authorization Runtime v1 implementation status

The runtime implementation is introduced incrementally:

- SQLite schema v9 persists `principal_kb_roles`, `raw_source_grants`, `principal_permissions`, and `audit_events`.
- A Principal is derived only from a valid local account Session. Its stable ID is derived from the immutable local user ID; clients cannot submit a Principal or role claim.
- KB roles are scoped by `(principal_id, knowledge_base_id, role)`. Role permissions are additive and default-deny.
- `raw.read` is a separate grant scoped by Principal + Knowledge Base + configured Raw Source ID. Neither the system bootstrap administrator nor the KB `admin` role implies `raw.read`.
- `kb.dependency.reduce` and `kb.declassify` require explicit special-permission grants and a non-empty audit reason.
- Role / Raw Grant mutations are restricted to a system administrator or a Principal with KB `admin` management capability. Raw grants are accepted only for a Source present in that KB's instance allow-list.
- Authorization mutations write an audit event in the same SQLite transaction. Revocation takes effect on the next permission check.

Runtime endpoints in this slice:

- `GET /api/v1/auth/principal?knowledge_base_id=...`
- `PUT /api/v1/admin/knowledge-bases/{kb}/principals/{user}/roles`
- `DELETE /api/v1/admin/knowledge-bases/{kb}/principals/{user}/roles/{role}`
- `PUT|DELETE /api/v1/admin/knowledge-bases/{kb}/principals/{user}/raw-sources/{source}`
- `PUT|DELETE /api/v1/admin/knowledge-bases/{kb}/principals/{user}/permissions[/{permission}]`
- `GET /api/v1/admin/audit-events` (system administrator only)

Reader, Search and Graph check KB access and release visibility. Historical Run, Chat and citation access also checks ownership and the pinned visibility binding against current grants. DeepQuery rechecks `raw.read` before materializing source content.

Reviewers need `kb.review` and the applicable Base and Candidate Raw grants. A Publisher with only `kb.publish` can discover approved, non-stale candidates through `publishable-candidates` and publish with the matching approval and base. This does not grant access to Candidate Detail, Diff, reports, Evidence or Raw bytes. See [Review Center](review-center.md).
