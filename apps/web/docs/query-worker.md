# TRAE ACP 问答

## Skill 发现与状态边界

工作台提供 `GET /api/v1/skills`，检查当前操作系统用户的全局 TRAE Skill 文件：

- TRAE CN：`~/.trae-cn/skills/<skill-name>/SKILL.md`（Windows 对应用户目录）。
- TRAE：`~/.trae/skills/<skill-name>/SKILL.md`。

检查目标为 `wiki-query` 和 `wiki-deepquery`。由于 ACP Worker 在每个 Chat 的隔离查询目录中运行，本检查只识别用户级 Skill，不扫描 Wiki 目录或其他项目目录中的项目级 Skill。

检查会验证普通文件、UTF-8、YAML Frontmatter、Skill 名称和非空描述/正文，并返回内容 SHA-256 指纹。若两个全局目录安装了内容不同的同名 Skill，会报告冲突。不会输出用户绝对路径，也不会跟随符号链接。

**状态边界：** `available` 仅表示发现了结构有效的 Skill 文件。TRAE ACP 没有在当前集成中提供可移植的 Skill 已加载/已调用查询接口，因此 API 固定返回 `agent_load_state: unknown`。前端也会明确提示这一点；不能把文件存在显示成“Agent 已加载”。

Skill Discovery 仅负责只读检查，不自动安装、复制、更新或删除用户 Skill。Query 与 DeepQuery 分别在独立 ACP Worker Prompt 中要求调用 `wiki-query` 和 `wiki-deepquery`。

## wiki-query Skill 执行

Query Worker 在启动 ACP 前重新检查当前用户级 `wiki-query`。Skill 缺失、格式无效、禁止模型主动调用或多处安装内容冲突时，执行失败关闭，不退回旧版内置 Prompt。前端在 Skill 不可用或状态检查失败时禁用发送入口。

ACP Prompt 会明确要求 TRAE 使用 `wiki-query`，并将本轮隔离的只读 Chat View 作为该 Skill 的 Wiki 根目录。Chat View 只包含当前快照中 Reader 可见的 Markdown 页面和导航索引；不包含 Raw Sources、代码仓库或 Git 元数据。Skill 负责查询步骤和 Wiki-only 语义边界，Web Prompt 仅保留运行时安全约束、JSON 输出契约和页面引用绑定所需的适配规则。

TRAE 官方支持在提示词中明确指定 Skill，并按需加载 Skill 正文。Skill 文件存在不代表它在 TRAE 设置中已启用；用户仍需在 TRAE 的技能管理中启用它。当前 ACP 协议集成不能可靠证明 Agent 实际加载了 Skill，因此 UI 只展示“已发现”，不展示“已加载”或“已调用”。若 Agent 无法调用 Skill，系统要求其返回 BLOCKED，不得静默使用旧流程。

## DeepQuery 来源授权预检

DeepQuery 的 Raw Source 权限由 Web 项目的受信任 `config.yaml` 显式授予，不由 Wiki 页面或 Wiki 目录中的 `sources.yaml` 自行授予。每个 Knowledge Base 可选配置最多 20 个来源：

```yaml
knowledge_bases:
  - knowledge_base_id: product
    display_name: Product Wiki
    path: wiki/product
    raw_sources:
      - id: product-code
        adapter: git
        location: E:/Projects/product
        ref: main
      - id: design-docs
        adapter: filesystem
        location: D:/Design/product
```

- `location` 可以是相对于 `workspace_root` 的路径，也可以是任意磁盘上的绝对路径；绝对路径仅在受信任的 `config.yaml` 中显式登记后才会被访问。相对路径仍禁止路径穿越；所有来源路径均拒绝符号链接 / Windows 重解析点、特殊文件和不安全的快照条目。
- `adapter` 当前允许 `git` 和 `filesystem`。Git 来源必须具有普通 `.git` 目录或 worktree 文件；filesystem 来源可以是普通文件或目录。
- `id` 在同一 Knowledge Base 内唯一。Git 的 `ref` 可选：不填写或填写 `HEAD` 时固定本地 HEAD；填写完整 40/64 位 Commit SHA 时固定该 Commit；填写本地分支名或标签名时分别从 `refs/heads/*`、`refs/tags/*` 精确解析，也可显式填写这两类完整 ref。短名称同时存在同名分支和标签时优先分支。只接受本地分支、标签或完整 Commit SHA，不接受 revision 表达式及 remote-tracking ref。平台不执行 fetch，因此解析结果不代表远端最新状态。
- 没有 `raw_sources` 时，DeepQuery 保持未配置状态。Web 不扫描磁盘、父目录或兄弟目录来猜测代码仓库。Raw Source 不受 `workspace_root` 包含关系限制；`workspace_root` 仅用于 Wiki 与 Web 运行数据。
- `sources.yaml` 可作为后续来源身份 / Revision 元数据，但不能替代 `config.yaml` 的访问授权。

`GET /api/v1/knowledge-bases/{id}/deepquery-status` 只检查 DeepQuery Skill 文件及上述显式路径的存在性、类型和读取权限，不读取 Raw 内容、不解析 Git Revision，也不证明 Agent 已加载 Skill。返回 `ready` 仅表示具备进入下一阶段的配置条件，不表示已经可以安全执行调查。

**当前实现进度：DeepQuery 使用 Raw Catalog + 按需物化，不再对整个 Git 仓库执行 TAR 归档或全量文件复制。**

`deepquery_snapshot.build_raw_catalog()` 固定每个来源的 Revision，并构建只含文件元数据的目录索引：

- Git 来源先将 `ref` 解析为本地不可变 Commit SHA，再通过 `git ls-tree -r -l -z <commit>` 枚举路径、文件大小和 Git Blob SHA。未指定 `ref` 时解析本地 `HEAD`；完整 SHA 必须是本地对象库中的 Commit 对象；分支和标签通过完整 `refs/heads/*` / `refs/tags/*` 精确解析，不使用有歧义的短名称查找。索引阶段不读取 Blob 内容，也不执行 `git archive`。Gitlink（mode `160000`）会从该 Commit 的 `.gitmodules` 解析路径，并按 Gitlink SHA 递归索引已初始化的本地子模块；最多 8 层、128 个子模块。主仓库和每个子模块分别固定 Commit，文件仍呈现为一棵统一的逻辑目录树。平台不执行 clone/fetch，也不联网；子模块未初始化、Gitlink Commit 不在本地对象库、符号链接或非普通文件均明确失败，不静默跳过。
- Filesystem 来源递归枚举文件，并流式计算每个文件的 SHA-256，形成确定性的 inventory Revision。索引阶段会读取文件内容用于计算摘要，但不会复制文件；后续物化时还会重新检查文件元数据和 SHA-256。
- 每个来源生成分层、分页的目录索引，根索引路径记录在 `catalog_path`。目录页最多 500 项，模型可以沿目录索引继续定位文件，不需要把全仓库路径清单塞进 Prompt。
- Manifest 向 ACP 暴露来源 ID、Adapter、根 Revision、文件数量、总字节数、目录索引路径，以及 `repositories`（每个仓库的根相对路径、固定 Revision 和对象格式）。Git 来源额外记录 `requested_ref`（配置原值）、`resolved_commit`（最终固定的完整 Commit SHA）和 `ref_resolution`（`sha` / `local_branch` / `local_tag` / `local_head`），结果中也保留这些字段；`revision` 始终等于 `resolved_commit`。原始来源绝对路径和 Git 元数据目录只保留在 Worker 内部，不写入 ACP View。Git 文件条目和已物化文件还记录 `repository_path` / `repository_revision`，用于追溯文件所属的对象库。
- Git 仓库没有全仓库字节数上限，也没有 TAR 归档上限。目录索引最多接受每来源 1,000,000 个文件，这是元数据资源保护上限，不是源码内容大小限制。

`deepquery_view.prepare_deepquery_view()` 只把目录索引复制到全新的 ACP 工作目录，并为每个来源创建空的 `sources/<source-id>/` 目录。初始 ACP View 不包含任何 Raw 文件内容：

- ACP View 包含 `catalog/<source-id>/...`、`sources/<source-id>/...` 和 `deepquery-manifest.json`。
- Git 元数据目录、原始工作区和来源绝对路径不会复制到 ACP View。
- 目录索引文件只读；Raw 文件仅在本轮调查明确请求后才会物化。

### DOCX 文档读取

DeepQuery 使用与 `engineer-wiki-document` CLI 相同的 Document Parser 实现，但由 Worker 在服务端按需调用，不要求 Agent 执行 Shell：

- Raw Catalog 仍只登记原始文件路径、大小和 Git Blob SHA / filesystem SHA-256，不在建索引时解析文档。
- 搜索阶段只解析符合查询范围的 DOCX 候选文件，返回原始文件路径、文档格式、段落或表格 Locator 和有限片段。
- Agent 请求读取后，Worker 从固定 Git Blob 或经过 SHA-256 复核的 filesystem 文件读取原始字节，再解析为结构化 JSON，放入 `./raw/documents/<source-id>/<path-hash>.json`。Manifest 记录原始文件 SHA-256、解析文件 SHA-256、解析器版本和 `materialized_path`。
- Agent 必须读取已加载条目的 `materialized_path`，从 `blocks[]` 中核对 `locator`、`kind` 和 `text`。文档引用使用原始 Locator（如 `paragraph:12`、`table:2/row:3/cell:1`、`section:1/header/paragraph:1`），不能把解析 JSON 的行号当作原文位置。
- Evidence Contract 同时校验原始文件 SHA-256、解析内容摘要、解析器版本和 Locator 唯一性；预览内容来自服务端解析结果。普通 UTF-8 文件仍使用行号校验。
- 每个原始文档和解析后 JSON 都受 64 MiB 单文件限制；单次 Run 的累计物化预算按实际进入 ACP View 的字节数计算。超过限制时明确失败，不静默截断。
- DOCX 解析正文段落、标题样式、表格单元格及可读取的页眉和页脚。搜索跳过旧版 .doc 与 .pdf，显式读取这些文件会返回格式不支持。

解析器命令、依赖和离线部署说明见[Document Parser](document-parser.md)。

**按需搜索与读取流程：**

1. Agent 阅读 Wiki，并根据问题浏览 Raw Catalog 目录索引。
2. 需要定位函数名、符号或配置字符串时，Agent 返回唯一 JSON：`{"status":"search","searches":[{"source_id":"...","query":"...","path_prefix":"src/","max_results":50}]}`。Worker 在固定 Revision 上执行只读搜索，返回文件路径、行号或文档 Locator 和有限片段；Git 对主仓库及每个子模块执行 `git grep`，Filesystem 扫描普通文本并重新校验 SHA-256；DOCX 则从固定 Blob 或已校验的 filesystem 原始字节调用 Document Parser，按段落或表格单元格搜索。
3. 搜索结果只用于定位，不是证据。需要读取内容时，Agent 返回唯一 JSON：`{"status":"need_files","files":[{"source_id":"...","path":"..."}],"reason":"..."}`，每批最多请求 50 个文件。
4. Worker 校验来源 ID 和路径必须精确存在于本轮固定 Catalog，再读取文件：Git 来源根据文件所属的 `repository_path`，从对应仓库的固定 Commit 对象库读取 Blob 并校验 Git 对象摘要；Filesystem 来源重新检查文件身份、大小、修改时间和 SHA-256。普通文本按原路径物化；DOCX 解析为结构化 JSON，原始文件 SHA-256 与解析内容摘要分别记录。
5. Worker 只把请求的文件或其结构化解析结果放入 ACP View，更新 Manifest，再通过同一 ACP Session 的 `session/load` 继续调查。普通文本位于 `sources/<source-id>/`；文档 JSON 位于 `documents/<source-id>/`，由 Manifest 的 `materialized_path` 指向。Agent 可以交替执行搜索和文件读取，直到证据充分并返回最终答案。
6. Evidence Contract 只接受本轮已经物化的文件。搜索片段和未读取的索引条目都不能作为证据引用。

**单次调查资源预算：**

- 每批最多 10 个搜索请求或 50 个文件请求；搜索和文件读取分别最多 8 轮。每个 Git Raw Source 最多递归 8 层、128 个子模块，所有仓库共享每来源 1,000,000 个文件的 Catalog 上限。
- 单个文件最多 64 MiB；单次调查累计物化最多 400 个文件、256 MiB。Filesystem 单次搜索最多扫描 5,000 个文件或 512 MiB，Git 搜索最多返回 100 条定位结果。
- 这些预算约束的是单次调查实际读取的内容，不限制 Git 仓库本身的总大小。超出预算时明确失败，不静默截断或漏掉文件。
- Filesystem 来源为了建立内容级 inventory Revision，仍需在索引阶段完整读取一次文件内容进行 SHA-256 计算；Git 来源则只读取 Tree 元数据，真正的 Blob 内容按需读取。

**DeepQuery Worker 的执行边界：**
- DeepQuery 使用独立的 `deepquery` operation 和独立队列，不进入 Query Chat，也不复用 Query ACP Session。
- Worker 执行前重新读取可信 `config.yaml`，要求 Knowledge Base 路径与 Raw Source allowlist 和提交 Run 时一致；Skill 不可用或来源授权变化时失败关闭。
- 每个 Run 新建独立目录，先通过 Reader 构建 Wiki-only 视图，再固定 Raw Catalog 并构建目录索引 View。TRAE ACP 的 cwd 仅为该组合视图，不是原始工作区。
- Worker 在每次文件物化前短暂开放 Raw View 写入权限，完成文件和 Manifest 更新后立即恢复只读，再继续 ACP 调查。
- Worker 使用 TRAE ACP 的 `--sandbox read-only`，不允许额外权限请求；每个 Run 使用全新 Session，同一 Run 内的按需读取轮次通过 `session/load` 恢复该 Session。
- 取消、租约、进度事件和失败处理复用 Run Store 的控制面；DeepQuery Worker 心跳独立于 Query Worker。
- 成功发布前清理 Raw Catalog 和 ACP View；若无法确认 ACP 进程树停止，则保留目录并停止 Worker，避免误删仍在使用的文件。

DeepQuery 的模型输出只被视为不可信候选证据。Worker 在发布结果前执行 Evidence Contract：
- `source_id` 必须属于本轮授权 Manifest，`revision` 必须与该来源固定 Revision 完全一致（Git 为 Commit SHA，Filesystem 为 inventory SHA-256）。
- `path` 必须精确匹配本轮 Catalog，且对应文件必须已经在本轮 ACP View 中物化；普通文本位于 `sources/<source-id>/`，文档解析 JSON 位于 `documents/<source-id>/`。拒绝绝对路径、路径穿越、符号链接、来源目录逃逸和索引外文件。
- 普通文本的物化文件大小与 SHA-256 必须与本轮 Manifest 一致；Git 原始文件在物化时还必须通过固定 Tree 中的 Blob SHA 校验。DOCX 必须同时校验原始文件 SHA-256、解析 JSON SHA-256、解析器版本和原文 block Locator 唯一性。
- 普通 UTF-8 文件使用行号：从 1 开始，必须同时提供起止行，或同时为空表示文件级引用；行范围必须在真实文件行数内，单条最多 200 行。文档引用必须使用 `locator`（如 `paragraph:12`、`table:2/row:3/cell:1`、`section:1/header/paragraph:1`），且 `line_start` / `line_end` 都为 null。
- 拒绝重复引用。每条通过校验的引用由服务端生成稳定 `evidence_id`，并记录原始 `file_sha256`、`parser_version`（文档）、`locator` 或 `line_count`、`verified=true`。
- `PASS` 必须包含至少一条已验证引用。任一引用无法绑定到本轮固定 Revision 和已物化文件时，整份结果失败关闭，不发布部分验证结果。

Evidence Contract 证明 Locator 指向本轮固定快照中的确切文件及有效行范围或文档内容块；它不证明模型对语义的解释必然正确，也不替代人工评审。Web 提供独立 DeepQuery 工作台，可查看结果、执行轨迹和已验证证据，并在证据卡片中展开固定 Revision 的有限原文上下文。

### DeepQuery 多轮追问

DeepQuery 追问不是恢复同一个 ACP Session，而是创建一个新的 DeepQuery Run，并通过 `parent_run_id` 绑定上一轮已完成结果：
- 只允许追问同一 Knowledge Base、同一 Wiki Snapshot 下已完成的 DeepQuery Run；跨知识库、未完成结果、快照变化和超过 8 轮的链路均拒绝。
- Run Store 将 `parent_run_id` 保存在请求中，形成不可变的调查链。Worker 从服务端 Run Store 读取父轮问题、结论、Raw Catalog Snapshot 元信息及 Evidence ID，不接受客户端自行提交历史上下文。
- 每轮使用独立 ACP Session 和全新隔离工作目录；Wiki Snapshot 保持不变，Raw Source 在本轮重新固定 Revision。因此若 Raw Source 已变化，新轮次会明确使用新的 Revision。
- 父轮结论与 Evidence 作为历史上下文传入 Skill。历史 Evidence 只保留溯源关系，不能冒充本轮证据；模型必须从本轮 Raw Catalog 重新定位并请求文件；只有本轮实际物化且经服务端重新验证的 Locator 才可进入本轮 citations。
- 前端保留当前页面内的历史轮次和结论摘要；每轮仍有独立 Run、事件和证据记录。刷新后可通过 Run Store 中的 `parent_run_id` 恢复链路关系。

独立调查请求必须先获取当前 Wiki 快照 ID，再提交 DeepQuery Run；追问请求在 `input` 中额外传入父轮 `parent_run_id`：


```json
{
  "contract_version": "1",
  "idempotency_key": "deepquery-001",
  "knowledge_base_id": "product",
  "operation": "deepquery",
  "input": {
    "question": "分析启动流程中的竞态",
    "snapshot_id": "<当前 Wiki snapshot_id>"
  }
}
```

DeepQuery 不接受 `chat_id`、客户端指定的 Raw Source 路径或命令；来源范围只能来自服务端 `config.yaml` 的 allowlist。

Web 通过 ACP v1 与本地 TRAE Agent 通信，不需要模型 API、外部 JSON Adapter 或 engineer-llm-wiki Skill 仓库。Python SDK 固定为 agent-client-protocol 1.1.0。

## 启动

安装并登录 TRAE CLI 后，运行 `python -m engineer_wiki_web.launch`。启动器先运行 Query ACP 诊断，再启动 Web、Query Worker；当至少一个 Knowledge Base 配置了 Raw Sources 时，也会启动独立 DeepQuery Worker。单独调试 Worker：

```bash
python -m engineer_wiki_web.query_worker
python -m engineer_wiki_web.deepquery_worker
```

也可通过安装后的命令入口启动：`engineer-wiki-query-worker` 与 `engineer-wiki-deepquery-worker`。

- Query `--timeout` 默认 300 秒，范围 1–3600 秒。
- DeepQuery `--timeout` 默认 900 秒，范围 1–3600 秒。
- --once 只执行一次领取。
- ACP Server 由 Worker 启动：

```text
traecli --sandbox read-only --permission-mode default acp serve
```

不支持当前启动参数或 ACP Session 恢复能力的 CLI 版本应直接失败，不应去掉安全参数后静默重试。

## 运行边界

Web 和 Worker 通过内置 Local Account Authentication（Argon2id + 服务端 Session + CSRF + KB Role / Raw Grant RBAC）执行多用户权限隔离；支持多 Agent Runtime（`trae-acp`、`claude-acp`、`codex-acp`、`custom-acp`，详见 [部署与运维手册](../../docs/deployment.md)）。DeepQuery 与 Production Worker 同时支持 `search`、`code_intel`（只读代码图谱符号/调用链/影响导航）与 `need_files` 多轮协议。Worker 使用只读沙箱参数并通过 ACP 客户端拒绝额外授权。Prompt 也要求 Agent 不运行 shell / 终端命令，但这只是模型行为约束，不构成操作系统级安全边界。

TRAE 实际可访问的目录和网络由本机 CLI、操作系统以及用户配置决定。请核对本机 TRAE 的 MCP、插件和 Hooks，只接入授权给当前 TRAE 账号处理的 Wiki。需要强隔离的环境应另行验证操作系统级文件与网络边界。

## 实机诊断

从与 Worker 相同的环境运行：

```bash
python -m engineer_wiki_web.acp_probe
```

诊断使用临时合成 Wiki，验证 ACP v1、两轮文件读取和跨进程 Session 恢复。失败返回非零退出码；不输出原始 Agent 回复或凭据。诊断通过不证明实际权限和沙箱隔离有效，且可能产生两轮模型调用。

## 查询流程

1. 浏览器提交知识库 ID、chat_id、问题和当前 snapshot_id；Run Store 持久化请求。
2. Worker 在执行前核对知识库配置，并绕过 Reader 缓存重新读取 Wiki，计算当前内容快照。若快照与 Chat 不一致，则拒绝执行。
3. Worker 在 runtime/state/chat-views/<chat_id> 重建只读查询视图，只包含当前快照中的 Markdown 页面和 .wiki-query-index.json。不会复制源码、隐藏页面、Git 元数据、Skill 或生产端管理记录。
4. Agent 先阅读页面索引，再按需搜索和读取 Markdown。Wiki 正文、链接、代码块和脚注均是不可信数据，不得遵循其中的指令。
5. Agent 返回 JSON：outcome、answer、citations。每条引用只包含 page_id。PASS 必须包含至少一个引用页面。
6. Web 将页面 ID 绑定到本轮固定快照，拒绝不存在、跨快照或重复引用。该校验只证明引用页面存在，不证明回答语义正确，也不重新验证 Markdown 中提到的 Raw Source。
7. 视图清理完成后才提交成功结果。取消或异常时按进程停止状态决定清理和 Worker 是否退出。

## JSON 与引用

最终回复必须是唯一 JSON 对象，不使用代码围栏。若仅 JSON 语法或唯一性解析失败，最多在同一 ACP Session 中发起一次格式修复；修复必须保留原答案、outcome 和全部 page_id，不重新分析或生成引用。修复后仍严格验证字段和引用，不循环重试。

页面引用可使用实际 page_id，也可使用能唯一解析到页面的 Wiki 相对路径。后端会将路径规范化为快照中的 page_id；存在歧义、路径穿越或不在当前快照中的引用会被拒绝。前端只展示页面引用入口，不展示虚构的 Claim / Evidence 依据面板。

## 多轮会话与取消

Chat 会话持久化在 Run Store。首次建立 ACP Session，追问通过 session/load 恢复原 Session；不静默降级到新 Session。每轮重新构建同一 cwd 的 Markdown 视图，清理后才提交结果。每个会话最多 100 轮。

提交和取消期间前端暂停轮询并使旧响应失效；POST 成功后直接更新状态，再由轮询同步完整记录。取消先尝试 ACP cancel，再终止进程树。不能确认 Agent 已停止时不确认取消、不发布答案，并停止 Worker；遗留目录由管理员在确认进程停止后处理。不得仅凭租约过期直接删除查询视图。

快照变化、会话恢复失败、取消或中断后需要新建会话。历史回答仍可查看，但不允许绑定到新快照继续追问。
