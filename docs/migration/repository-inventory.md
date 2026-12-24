# 三仓库盘点与迁移验收基线

> **[历史迁移归档 — 已完成]** 本文记录早期三仓合并至 Monorepo 期间的迁移步骤与基线验收，仅供历史追溯；当前最新部署与架构请以根 `README.md`、`docs/architecture.md` 及 `docs/deployment.md` 为准。

> 盘点日期：2026-12-13  
> 范围：三个现有仓库的 main 分支源码树、README、架构文档、项目配置、关键运行入口、测试目录和 GitHub Actions。  
> 本文是迁移前基线，不代表已经迁移或完成端到端验收。

## 1. 盘点快照

以下 SHA 是本次检查时各仓库 main 的 HEAD，后续比较和迁移验收应以明确的 commit SHA 为准，不使用浮动的默认分支状态。

| 仓库 | main HEAD | Tree 条目 | 文件 | 目录 | 主要职责 |
|---|---|---:|---:|---:|---|
| [engineer-llm-wiki](https://github.com/SwartzMss/engineer-llm-wiki/tree/9a173af197667b15f0102820ce2bcc401db3f773) | 9a173af197667b15f0102820ce2bcc401db3f773 | 55 | 34 | 21 | Skills、知识模型、来源和证据约束、候选校验 |
| [engineer-wiki-web](https://github.com/SwartzMss/engineer-wiki-web/tree/db920ade6d6f0f0e7484632dfcb98de7d002b074) | db920ade6d6f0f0e7484632dfcb98de7d002b074 | 106 | 90 | 16 | React / FastAPI 工作台、Reader、Search、Graph、ACP Workers |
| [engineer-wiki-document](https://github.com/SwartzMss/engineer-wiki-document/tree/994437c9cd9a736594b657390c719bb47a0e0a13) | 994437c9cd9a736594b657390c719bb47a0e0a13 | 21 | 14 | 7 | DOCX 解析 API、CLI、离线依赖 |

Tree 条目包含目录和文件。Web 仓库的文件 Blob 总量约 78.1 MB，其中 frontend/offline/npm-cache.tar.gz 单文件为 77,080,884 bytes；这是现有内网离线安装能力的一部分，迁移时不能当作普通构建缓存随意删除。

## 2. 仓库职责与目录盘点

### 2.1 engineer-llm-wiki：知识生产与维护

主要目录：

| 现有路径 | 内容 | 建议迁移位置 |
|---|---|---|
| SKILL.md | llm-wiki 统一路由入口，说明知识模型、规则和子 Skill 路由 | packages/wiki-skills/SKILL.md |
| skills/wiki-init | 来源初始化、Revision 固定、Wiki 工作区准备 | packages/wiki-skills/skills/wiki-init |
| skills/wiki-ingest | Raw 调查、首次知识生产、候选交付 | packages/wiki-skills/skills/wiki-ingest |
| skills/wiki-query | Wiki-only 查询 | packages/wiki-skills/skills/wiki-query |
| skills/wiki-deepquery | Wiki + 授权 Raw 的定向调查 | packages/wiki-skills/skills/wiki-deepquery |
| skills/wiki-update | 根据 Raw 变化更新知识 | packages/wiki-skills/skills/wiki-update |
| skills/wiki-lint | 内部 Validator、规则说明和脚本；该目录没有独立 SKILL.md | 保留在 packages/wiki-skills/skills/wiki-lint，作为内部质量工具 |
| docs | 架构、知识模型、Source Model、质量、工作流、候选校验、Parser 使用说明 | packages/wiki-skills/docs，再按主题整理公共文档 |
| tests | Validator 单元测试、有效 / 无效 Wiki fixture、Source Model 验收矩阵 | packages/wiki-skills/tests，跨模块样例另建顶层集成测试 |

当前是一个根级路由 Skill 加五个任务 Skill。用户常用的五个入口为 Init、Ingest、Query、DeepQuery、Update。Validator 已内嵌到 Ingest / Update 候选交付流程；不要在迁移时把 wiki-lint 误恢复成必须单独安装和调用的第六个任务入口。

Validator 位于 skills/wiki-lint/scripts/validate.py，使用 Python 标准库，只读检查完整候选目录；Ingest / Update 交付候选前自动调用。它能验证结构、Evidence 格式和文件快照，但不单独证明 Evidence 内容支持结论。来源核验、独立 AI Review 和人工批准仍是不同步骤。

当前仓库没有独立 Python 项目配置。CI 在 Ubuntu / Windows、Python 3.10 / 3.12 上执行 unittest 和已知有效 Wiki fixture 校验。Git 来源需要宿主提供 Git；Skill 本身依赖 Coding Agent 的文件读取和写入能力。

### 2.2 engineer-wiki-web：知识消费工作台

主要目录：

| 现有路径 | 内容 | 建议迁移位置 |
|---|---|---|
| backend/engineer_wiki_web | FastAPI、配置与路径校验、Reader、Search、Graph、ACP、RunStore、Query / DeepQuery Workers | apps/web/backend/engineer_wiki_web |
| backend/tests | 后端 API、身份、会话、路径、Reader、Search、Graph、ACP、Worker、SQLite 等测试 | apps/web/backend/tests |
| frontend/src | React / TypeScript 页面、对话工作区、Reader、Graph、API、状态与样式 | apps/web/frontend/src |
| frontend/tests | 前端单元测试 | apps/web/frontend/tests |
| frontend/e2e | Playwright 浏览器验收 | apps/web/frontend/e2e |
| frontend/offline | npm 离线缓存、Manifest | apps/web/frontend/offline |
| docs | Web 架构、目录接入、Search / Graph、ACP Worker、Parser、验收文档 | docs/web 或按主题合并到顶层 docs |
| examples | 演示 Markdown Wiki | examples/wiki 或顶层集成测试 fixture |
| config.yaml | 当前 Web 实例配置，定义 workspace_root、knowledge_bases 和可选 Raw Source 授权 | 每个部署实例独立提供；Monorepo 只保留 config.example.yaml 模板，不提交运行配置 |

后端主要模块：

- main.py：HTTP API。
- reader.py、search.py、graph.py：Markdown 读取、全文检索、显式页面链接图谱。
- query_worker.py、deepquery_worker.py：两个独立 ACP Worker。
- deepquery_snapshot.py、deepquery_view.py：Raw 固定 Revision、按需物化和只读 Agent 视图。
- acp_client.py、acp_process.py、acp_probe.py：ACP 调用、进程管理和预检。
- run_store.py、run_models.py：SQLite 会话、Query / DeepQuery Run、事件和状态持久化。
- production_store.py、production_models.py：独立的生产 Job / Attempt、Lease / fencing、Freeze Intent、Candidate 与不可变报告控制面。
- skill_discovery.py：检查当前用户级 TRAE Skill 文件。

前端是 React 19 / TypeScript / Vite 6。后端为 Python 3.11+、FastAPI、SQLite、ACP 1.1.0。Node.js 要求为 22。

当前 Web 明确是只读知识消费端：不生成、不修改、不审核、不发布 Wiki。Reader、Search、Graph 和 Chat 绑定同一 Wiki 内容快照；DeepQuery 在配置明确授权的 Raw Source 上定向调查，不自动扫描其他目录。

数据与配置边界：

- 当前 Web 的 config.yaml 位于 Web 项目根目录，定义 workspace_root、knowledge_bases；Knowledge Base 可显式登记 raw_sources 授权清单。
- Wiki 内的 sources.yaml 属于知识模型，记录 Source / Revision / Evidence 来源信息；Web 配置中的 raw_sources 是 DeepQuery 访问授权，两者不是同一份配置，迁移时需要校验关联。
- 当前 runtime/search-index 是可重建索引；runtime/state/runs.sqlite3 保存会话、Run、事件和回答（SQLite schema v6）；runtime/state/chat-views 是每轮构建的只读 Agent 查询视图。
- 旧版 RunStore 将运行数据放在 workspace_root/runtime 下。迁移目标增加独立 runtime_root，SQLite 位置为 runtime_root/state/runs.sqlite3；未显式配置时暂时回退旧路径，保证旧数据可继续读取。
- 每个 Web 部署实例独立提供 config.yaml、workspace 和 runtime 目录。实例配置不提交到 Monorepo；相同程序版本部署在两台机器时，各自使用本地 Wiki / Raw Sources 和本地 SQLite，不共享数据库文件。
- 配置路径必须由启动参数 --config 显式指定；未指定时从进程工作目录读取 config.yaml。workspace_root / runtime_root 相对配置文件目录解析，Knowledge Base path / Raw Source location 相对 workspace_root 解析。
- 当前 settings.py 通过 Path(__file__).resolve().parents[2] 定位源码根目录和 config.yaml。迁移时必须移除这种源码层级推导，不能只移动目录而不改路径解析。
- 当前浏览器身份是匿名 Cookie 身份，只隔离浏览器会话，不是真实员工认证、知识库 ACL 或审批授权。正式审核前必须补充可信身份和服务端权限校验。

当前 Web 测试包括 22 个后端测试模块、5 个前端单元测试模块和 1 个 Playwright E2E spec。CI 在 Ubuntu / Windows 使用 Python 3.11 跑后端；前端在 Node 22 下执行单测、TypeScript 检查、构建和 Chromium E2E，并在 Windows 验证 npm 离线安装和构建。

### 2.3 engineer-wiki-document：共享 DOCX 解析器

主要目录：

| 现有路径 | 内容 | 建议迁移位置 |
|---|---|---|
| src/engineer_wiki_document | Parser Python 模块和 CLI | packages/wiki-document/src/engineer_wiki_document |
| tests/test_parser.py | DOCX 段落、表格、页眉、Locator、CLI、错误路径测试 | packages/wiki-document/tests |
| scripts/build_offline.py | 构建平台 / Python ABI 对应的离线 wheelhouse | packages/wiki-document/scripts |
| scripts/verify_offline_install.py | 离线安装验证 | packages/wiki-document/scripts |
| .github/workflows/ci.yml | Windows / Ubuntu、Python 3.11 / 3.12 / 3.13 测试和离线构建 | 合并到 Monorepo CI |
| .github/workflows/release.yml | 独立 Release 分支和六种平台 / Python 离线包发布 | 取消独立 Release，纳入平台统一版本 / 离线交付 |

解析器当前支持 DOCX，提供：

- Python API：parse_document_bytes、parse_document_path、search_document。
- CLI：engineer-wiki-document parse/search。
- 段落、标题样式、表格单元格、页眉 / 页脚及稳定原文 Locator。
- 原始文件 SHA-256、解析器版本、块级 Locator。
- ZIP 条目数量、解压总量、单条目大小、压缩比等安全限制。

当前 Python 项目版本为 0.1.0，代码中的 PARSER_VERSION 为 1.0.0。两者可能分别代表分发包版本和解析输出契约版本；迁移前应明确命名和兼容策略，不要在合并时把两者直接混为一个版本字段。

## 3. 三仓库之间的真实依赖

### 3.1 DOCX Parser 是当前唯一明确的跨仓库代码依赖

| 调用方 | 当前调用方式 | 当前依赖方式 |
|---|---|---|
| Wiki Ingest / Update / DeepQuery Skill | CLI：engineer-wiki-document | Skill 文档要求在 Agent 可调用的 Python 环境安装独立包 |
| Web DeepQuery Worker | Python API：from engineer_wiki_document import ... | Web 的 pyproject.toml 通过 [document] extra 固定引用 Parser Git Commit 409cef298a7cc57cff9540b656d1d41ba82a4961 |

当前验收结果：Skill 安装说明所对应的 Parser Commit `994437c` 与 Web 固定依赖 `409cef2`，对共享 DOCX 的 CLI / Python API 完整 JSON 输出一致；解析契约版本均为 `1.0.0`，原始 SHA-256、段落、表格和页眉 Locator 一致。当前样例未发现输出漂移。

仍存在版本管理风险：

1. Web 固定引用一个 Parser Git SHA。
2. Skill 文档中的安装示例使用 Git 仓库地址，没有固定到同一 SHA。
3. 两边当前结果一致不代表未来任意 main 更新都兼容；迁移后必须统一源码版本并在 CI 保留 parity 测试。
4. Parser 的 Python 分发包版本 `0.1.0`、输出中的 `PARSER_VERSION=1.0.0` 和 Web Manifest 中记录的 `parser_version` 是不同维度，必须保持可追溯。

迁移建议：将 Parser 源码纳入 packages/wiki-document，保留 Python import 名 engineer_wiki_document、CLI 命令 engineer-wiki-document 和现有输出契约；由平台安装 / 离线打包流程将同一份源码安装到 Skill 与 Worker 使用的 Python 环境。取消对外 Git URL 依赖和独立 Release 流程，但不要破坏现有 CLI / API 消费者。

### 3.2 Skill 发现与安装是另一条集成边界

Web 的 skill_discovery.py 当前只检查两个 Skill：wiki-query 和 wiki-deepquery；检查位置是用户级 ~/.trae-cn/skills 与 ~/.trae/skills。Phase 0 集成测试已覆盖这两个目录的发现、重复目录不同版本冲突和升级后 Fingerprint 变化。它只证明存在有效的 SKILL.md，不证明 ACP Agent 已加载或实际调用；当前返回的 agent_load_state 仍为 unknown。

因此，Skills 迁入 Monorepo 后，不能假设 ACP Worker 会自动从 packages/wiki-skills 读取它们。需要明确平台 Skill 安装 / 同步机制，并保证：

- 五个任务 Skill 和根级 llm-wiki 路由入口仍可独立安装、调用。
- Web Query / DeepQuery Worker 发现的版本与用户实际安装版本一致。
- Ingest / Update 生产任务也能使用同一份 Skill 源码。
- 冲突、缺失、无效 Skill 和 Agent 实际加载状态继续分别报告，不伪造“已执行”。

### 3.3 Wiki 与 Web 的数据边界

- Wiki Skills 读 Raw Source，写入用户指定的 Wiki / Candidate 工作区。
- Web 当前读取配置中登记的 Markdown Wiki，不负责生成或修改。
- Web Query Worker 为 ACP Agent 构造固定快照的只读 Markdown 视图。
- Web DeepQuery Worker 在授权范围内读取固定 Raw Revision，并将 DOCX 解析 JSON 物化到本轮隔离目录。
- Web 的 SQLite、搜索索引和 Chat View 是运行数据，不是 Wiki 内容，也不是生产端 Candidate。

因此，合并后需要增加生产任务与候选交付接口，但不能让 Web Reader 直接读取 Agent 正在写入的工作目录。

## 4. 当前 CI 基线

本次检查到的各仓库最新 main Push CI：

| 仓库 | Workflow | 对应 commit | 结果 |
|---|---|---|---|
| engineer-llm-wiki | Wiki lint validator | 9a173af | Success |
| engineer-wiki-web | CI | db920ad | Success |
| engineer-wiki-document | CI | 994437c | Success |

对应运行记录：

- [Wiki lint validator #49075962914](https://github.com/SwartzMss/engineer-llm-wiki/actions/runs/49075962914)
- [Web CI #49067064722](https://github.com/SwartzMss/engineer-wiki-web/actions/runs/49067064722)
- [Document CI #47980291182](https://github.com/SwartzMss/engineer-wiki-document/actions/runs/47980291182)

以上是三个旧仓库各自 main 的原始 CI 基线。Monorepo 另已通过固定 Commit 的跨仓库验收： [Phase 0 Cross-Repository Acceptance #49099169635](https://github.com/SwartzMss/engineer-wiki/actions/runs/49099169635)。该 Workflow 在 Ubuntu / Windows、Python 3.11 上运行三个旧仓库的现有测试及四项共享 fixture 集成测试，两个平台均为 Success。

## 5. 迁移目录映射建议

    engineer-wiki/
    ├── apps/
    │   └── web/
    │       ├── backend/                 # 原 engineer-wiki-web/backend
    │       ├── frontend/                # 原 engineer-wiki-web/frontend
    │       └── tests/                   # 可选：跨前后端集成测试
    ├── packages/
    │   ├── wiki-skills/                 # 原 engineer-llm-wiki
    │   │   ├── SKILL.md
    │   │   ├── skills/
    │   │   ├── docs/
    │   │   └── tests/
    │   └── wiki-document/               # 原 engineer-wiki-document
    │       ├── pyproject.toml
    │       ├── src/engineer_wiki_document/
    │       ├── scripts/
    │       └── tests/
    ├── docs/
    │   ├── architecture.md
    │   ├── data-contracts.md
    │   ├── migration/
    │   └── deployment.md
    ├── examples/
    │   └── wiki/
    ├── config.example.yaml             # 仅配置模板，不放置部署实例的运行配置
    └── README.md

部署实例目录位于源码仓库之外，每个实例独立维护配置与数据：

    instance-a/
    ├── config.yaml
    ├── workspace/
    │   ├── wiki/
    │   └── raw/
    └── runtime/
        └── state/runs.sqlite3

这是逻辑迁移映射，不代表必须保留所有旧目录原样。迁移时需要逐项处理相对路径、Skill references、Python import、包安装、前端脚本、CI 工作目录和配置根目录。

## 6. 迁移前必须解决的事项

| 优先级 | 问题 | 原因 / 要求 |
|---|---|---|
| P0 | 实例配置与路径隔离 | 每个 Web 实例必须显式选择 config.yaml、Wiki / Raw Sources 和 runtime_root；配置路径不能依赖源码目录层级，实例之间不得共用 SQLite |
| P0 | Parser 单一版本 | Skill CLI 与 Web Python API 必须使用同一份 Parser 源码和输出契约 |
| P0 | Skill 安装与发现 | 保留 TRAE 用户级 Skill 安装兼容，并为生产 Worker 提供统一来源 |
| P0 | 正式 Wiki 与 Candidate 隔离 | 生产 Worker 只能写 Candidate；批准和发布必须绑定不可变快照 |
| P0 | 数据迁移 | 保留现有 Wiki 文件、sources.yaml、Web SQLite 会话和配置；不能静默重置 |
| P1 | CI 合并 | 合并 Python / Node / Windows / Linux / 离线依赖测试，不丢失现有门禁 |
| P1 | DOCX 离线交付 | 保留 Windows / Linux、Python ABI 对应的 Parser wheelhouse；纳入平台统一交付 |
| P1 | 文档与测试去重 | 统一 Parser 文档；为 CLI 与 Worker 建立共享 DOCX 样例和跨模块测试 |

额外注意：

- LLM Wiki 的 Skill references 使用相对路径。迁移时应保留 Skill 目录内部引用，不要把文档移出 Skill 目录后留下失效路径。
- wiki-lint 是 Ingest / Update 内部调用的 Validator，不应因目录重组而丢失。
- Web 的 77 MB npm 离线缓存需要保留并继续校验锁文件与 Manifest。Parser 的 Python wheelhouse 是另一套离线交付，不可混为 npm 缓存。
- 现有三个仓库的 License 都是 MIT；迁移时保留版权和许可文件的来源记录。

## 7. 迁移验收样例与执行结果

Monorepo 已建立并执行共享 fixture：

    tests/fixtures/engineering-wiki-sample/
    ├── raw/
    │   ├── src/startup.cpp
    │   └── docs/startup-design.docx
    ├── wiki/
    │   ├── index.md
    │   ├── architecture/startup.md
    │   └── sources.yaml
    └── expected/
        └── document-parser-contract.json

其中 C++ 文件通过 `.gitattributes` 固定 LF，DOCX 按二进制文件处理；Revision 测试直接按检出后的原始字节计算 SHA-256。Windows CI 显式启用 `core.autocrlf=true` 后重新检出，Windows / Linux 均通过。

跨仓库验收 Workflow： [#49099169635](https://github.com/SwartzMss/engineer-wiki/actions/runs/49099169635)。

| 验收项 | 实际结果 | 说明 |
|---|---|---|
| Wiki Validator | PASS | 两条 Evidence 语法通过；`evidence_content_status=NOT_CHECKED`，没有把结构检查冒充语义核验 |
| Web Reader / Search / Graph | PASS | 同一 Wiki 两页可读，人工维护备注保留，搜索命中 DOCX 结论，页面链接进入 Graph |
| Parser CLI / Python API | PASS | Skills 使用的 CLI 与 Web 固定 Parser API 输出完整 JSON 一致；SHA-256、版本和段落 / 表格 / 页眉 Locator 一致 |
| DeepQuery Evidence | PASS | 真实 Raw Catalog、按需物化和服务端引用校验通过，四条 DOCX Locator 绑定原始文件 SHA-256 和 Parser 版本 |
| TRAE Skill 发现 | PASS | wiki-query / wiki-deepquery 可发现；重复目录不同版本报告 conflict；升级后 Fingerprint 变化 |
| 旧仓库测试套件 | PASS | Wiki unittest、Document Parser pytest、Web backend pytest 均在 Windows / Linux 执行 |

限制必须保留：TRAE ACP 没有可移植的接口证明 Skill 已被 Agent 加载或真实调用。CI 只验证安装文件发现、冲突和 Fingerprint，不代表已经完成真实 ACP 对话验收。SQLite schema v6 / 实例配置的备份恢复演练属于 Phase 1 部署迁移，不在本次共享 fixture 验收中。

## 8. 本 Issue 状态

已完成：

- [x] 获取三个仓库的固定 Commit / Tree 基线并盘点模块、入口、依赖、配置、数据和 CI。
- [x] 建立含人工维护内容、Raw Revision 和 Evidence 的共享 Wiki / DOCX fixture。
- [x] 固定 Windows / Linux 下 fixture 原始字节和 Filesystem Revision v1。
- [x] 在 Windows / Linux 实际运行三个旧仓库的基线测试。
- [x] 用同一 DOCX 对比 Skill CLI 与 Web Worker Python API 输出。
- [x] 验证 Web DeepQuery 对 DOCX Evidence Locator、原始 SHA-256 和 Parser 版本的绑定。
- [x] 验证 Web Reader / Search / Graph 消费同一份 Wiki。
- [x] 验证旧版 TRAE Skill 的发现、冲突和 Fingerprint 更新行为。

仍待完成：

- [ ] 在受支持的 TRAE ACP 环境中人工执行 wiki-query / wiki-deepquery，确认真实 Agent 能加载并使用旧版 Skill；不能以文件发现结果代替。
- [ ] Phase 1 部署迁移时，对旧 config.yaml、SQLite schema v6 和已有会话执行备份 / 恢复演练。

因此，**Phase 0 的可自动化兼容性基线已完成**；真实 ACP 调用留作运行环境验收，配置 / SQLite 迁移演练纳入 Phase 1。Issue #2 暂不因静态 Skill 发现而宣称全部验收完成。
