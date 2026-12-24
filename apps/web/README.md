# Engineer Wiki Web

面向工程师的轻量级 Wiki 阅读与问答工作台。支持普通 Markdown 目录，不限定知识生成工具。

| 功能 | 说明 |
|---|---|
| 冷启动初始化（Web Init） | 在 Web 端完成 Raw Source 轻量发现、能力体检、基线 `index.md` 生成或已有目录导入，一键建立 Release #1 |
| 系统管理与授权 | 管理员可视化创建/启停本地账号、分配 KB 角色、授予/撤销 `raw.read` 与特殊权限，查看运行时状态与审计日志 |
| 普通对话 | 通过可插拔 ACP Runtime 查询 Published Wiki 快照，支持页面引用、多轮对话、历史和取消 |
| 深度对话 | 结合 Wiki、固定 Revision 代码图谱（`wiki-code-intel`）与按需源码/DOCX 证据核验 |
| 引用阅读 | 从对话打开 Markdown 正文，浏览页内链接、图片和 Mermaid 图表 |
| 知识生产 | 提交 Ingest / Update，由独立 Worker 交付候选并自动执行确定性 Lint、来源核验与只读 AI Review |
| 影响诊断与发布 | 行号漂移、页面新鲜度、孤儿页与调用链传递影响分析；一键定向 Update；审核审批、原子发布与回滚 |
| 只读 MCP Server | 通过 `engineer-wiki-mcp` 以实时 ACL 约束开放给本地 Coding Agents |

首次导入建立正式版本。此后编辑原目录不会自动发布；显式重新导入也要经过候选审核。详见[架构与职责](docs/architecture.md)和[实机验收](docs/acceptance.md)。

Reader 支持 Wiki 目录内的 PNG、JPEG、GIF、WebP、AVIF、BMP 图片，图片资源必须位于当前 Wiki 目录内，单文件不超过 10 MiB。Reader 和 Chat 均支持 Mermaid 围栏代码块；Mermaid 在浏览器端按需加载，生成的 SVG 会经过清理。远程图片、SVG 图片和原始 HTML 不会被加载或执行。

## 快速开始

环境：Python 3.11、Node.js 22、npm 10。Reader、Search、Graph 不需要 TRAE；Chat 需要已安装、登录且支持 ACP v1 / session/load 的 TRAE CLI。

### 1. 准备配置与一键体检

Monorepo 中 Web 位于 `apps/web`：

~~~text
engineer-wiki/
├── apps/web/
│   ├── config.example.yaml
│   ├── config.yaml              # 本机 / 部署实例配置，不提交 Git
│   └── examples/wiki/
├── packages/wiki-document/
├── packages/wiki-code-intel/
├── packages/wiki-skills/
└── knowledge/                   # 可选：自己的知识目录
~~~

首次运行前，可直接运行 `engineer-wiki-doctor --init-config`（或手动将 `apps/web/config.example.yaml` 复制为 `apps/web/config.yaml`），再按实际环境编辑。

- `workspace_root`：相对于 `apps/web` 目录解析，也可以填写绝对路径；用于 Wiki 相对路径及 Web 运行数据，不限制显式配置的 DeepQuery Raw Source。
- `knowledge_bases[].path`：相对于 `workspace_root`，填写 Wiki 的 Markdown 目录（为空或尚不存在时，可在 Web 端使用「一键初始化知识库」冷启动）。
- `knowledge_bases[].raw_sources[].location`：可以使用相对路径或磁盘绝对路径；Web 只访问受信任配置中明确登记的来源。

默认配置读取 `apps/web/examples/wiki`。接入其他 Wiki 时，只需修改配置中的 path，不要求复制知识文件。迁移旧 Web 实例时，不要直接沿用旧的相对 `workspace_root`；先阅读 [Web 迁移与数据兼容](../../docs/migration/phase1-web.md)，确保数据库和会话仍指向原来的 workspace。

### 2. 安装依赖与初始化管理员

从 Monorepo 根目录执行。安装器会自动把共享 DOCX Parser、代码图谱引擎（`wiki-code-intel`）和 Web 后端安装到同一个 Python 环境，还可通过 `--skills-target` 一步同步全局 Wiki Skills：

Linux：

~~~bash
python3.11 -m venv .venv
.venv/bin/python apps/web/scripts/install.py --skills-target ~/.trae/skills --force-skills
npm --prefix apps/web/frontend ci
.venv/bin/engineer-wiki-doctor --init-config
.venv/bin/engineer-wiki-admin
~~~

Windows PowerShell：

~~~powershell
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe apps/web/scripts/install.py --skills-target "$HOME\.trae\skills" --force-skills
npm --prefix apps/web/frontend ci
.\.venv\Scripts\engineer-wiki-doctor.exe --init-config
.\.venv\Scripts\engineer-wiki-admin.exe
~~~

开发环境额外安装测试依赖（离线内网可传 `--wheelhouse <dir>`）：

~~~bash
.venv/bin/python apps/web/scripts/install.py --dev
~~~

#### 内网离线安装前端 npm 依赖

`apps/web/frontend/offline/npm-cache.tar.gz` 是由当前 `package-lock.json` 生成的 npm 离线缓存，包含锁定的前端 npm 包，以及 Linux x64 / Windows x64 所需的可选原生依赖。其他操作系统或 CPU 架构不在当前离线包覆盖范围内。内网机器无需访问 npm registry：

~~~bash
node apps/web/frontend/scripts/install-offline.mjs
~~~

要求 Node.js 22，且 npm 主版本与 `apps/web/frontend/offline/manifest.json` 中记录的一致。安装脚本会校验锁文件和压缩包摘要，再通过 `npm ci --offline` 安装到 `apps/web/frontend/node_modules`；安装完成后会清理临时缓存。

离线包只包含前端 npm 依赖，不包含 Python wheels。Playwright 的 npm 包已包含在缓存中，但 Chromium 浏览器本体不属于 npm 依赖；如需在完全离线环境运行 E2E 测试，需要另行准备浏览器文件。

修改 `apps/web/frontend/package.json` 或 `package-lock.json` 后，在可访问 npm registry 的环境运行：

~~~bash
node apps/web/frontend/scripts/create-offline-cache.mjs
~~~

将更新后的 `package-lock.json`、`offline/npm-cache.tar.gz` 和 `offline/manifest.json` 一并提交。Monorepo CI 会验证 Linux / Windows 离线安装，并在缓存变化时更新 PR 分支。

#### DOCX Parser 与离线 Python 依赖

DOCX Parser 源码位于 `packages/wiki-document`，Web 安装器会自动安装它，Worker 和五个 Wiki Skills 使用同一份 Parser 实现。用户不需要单独克隆 Parser 仓库，也不再依赖 Git Commit URL。

若需在无网络环境安装 Parser，先按目标 OS / CPU / Python 主次版本构建 wheelhouse：

~~~bash
python packages/wiki-document/scripts/build_offline.py --output dist/wiki-document-offline
python apps/web/scripts/install.py --parser-wheelhouse dist/wiki-document-offline/wheelhouse
~~~

该参数使用本地 Wheelhouse 安装 Parser 和其运行依赖。Web 后端其他 Python 依赖仍需由目标环境预先准备，或使用公司内部 Python Wheelhouse；前端 npm 离线缓存与 Python Wheelhouse 是两套独立材料。

### 3. 启动工作台

安装并登录 TRAE CLI（或通过 `--runtime` 配置其他 ACP 运行时），先用 `engineer-wiki-doctor` 确认环境就绪，再运行启动器：

Linux：

~~~bash
.venv/bin/engineer-wiki-doctor
.venv/bin/engineer-wiki-launch
~~~

Windows PowerShell：

~~~powershell
.\.venv\Scripts\engineer-wiki-doctor.exe
.\.venv\Scripts\engineer-wiki-launch.exe
~~~

完整启动器默认先执行两轮 ACP 诊断，再启动 API、前端和问答 / 生产 Worker。常用参数：

- `--web-only`：仅启动 Web API 和前端，跳过 ACP 诊断和 Worker（适合浏览、管理授权与 Web Init）。
- `--skip-probe`：跳过启动前的两轮真实 ACP 诊断，适合日常快速重启。
- `--serve-dist`：由 FastAPI 直接托管已构建的 `apps/web/frontend/dist`，无需常驻 Node/Vite（单端口 `http://127.0.0.1:<api-port>`）。
- `--api-port 8080` / `--frontend-port 15173`：自定义 API 与前端开发端口（Vite 代理自动联动 `--api-port`）。
- `--runtime <id>`：切换 ACP 运行时（默认 `trae-acp`，支持 `claude-acp` / `codex-acp` / `custom-acp`，也可用 `ENGINEER_WIKI_AGENT_RUNTIME` 指定）。
- 首次登录管理员后，可在顶部「系统管理」为账号授予 KB 角色与 `raw.read`，再对尚未初始化的知识库完成 **Web 一键 Init**。

## 运行边界与数据

- 默认启动器仅监听 127.0.0.1，并关闭 Uvicorn 的代理头解析（开发用 Vite 代理不是受信任的身份来源）。团队使用同源 HTTPS 反向代理时，应独立启动 FastAPI、构建 frontend/dist 并按下面的信任边界配置反向代理；Worker 与 SQLite 仍在同一服务端。
- 通过 `engineer-wiki-admin` 初始化首个管理员。登录会话确定账号身份，写请求校验 CSRF。当前问答历史按账号 Principal 隔离，读取时重新检查授权。旧匿名浏览器身份不授予知识库角色或 Raw 权限，也不会自动合并到管理员账号。
- 普通 Query 只读 Wiki。DeepQuery 只能按固定 Revision 调查已配置且当前账号持有 `raw.read` 的来源。管理员身份不能替代 Raw 授权。部署时还需限制 Agent 所在服务账号的文件与网络权限。
- `kb.produce`、`kb.review`、`kb.publish` 分别控制生产、审核和发布。仅有发布权限时，发布队列只提供符合条件的候选摘要，不开放 Diff、报告或原始证据。
- Chat 回答中的 Footnotes / 脚注属于模型生成内容，若出现会默认折叠并标注“未经独立验证”；独立 `citations` 字段由 Web 校验页面是否属于当前快照，并单独显示为可点击 Wiki 页面入口。该校验只确认页面归属，不代表逐条事实已完成证据级验证。
- 当前 RunStore schema：`v15`。`runtime/state/runs.sqlite3` 保存会话、任务、审核与发布记录；`runtime/search-index` 可重建。备份、恢复或升级前停止后端及 Worker，另行保存文件制品。见[迁移说明](../../docs/data-contracts.md#runstore-迁移)。
- POSIX 系统将搜索索引目录限制为 0700、数据库文件限制为 0600。Windows 的文件权限依赖配置工作区的 ACL，应用不会擅自重写 ACL；请确保工作区 ACL 仅授予预期用户。
- 同一 Chat 绑定固定 Wiki 内容快照；刷新后快照变化应新建会话。

### 登录限流与反向代理

账号登录入口对每个通过请求格式和 Origin 检查的凭据尝试，在 Argon2 校验前原子占用 SQLite 中的额度：

| 范围 | 默认额度 | 处理 |
|---|---|---|
| 用户名 + 客户端 | 15 分钟内 10 次失败或进行中的尝试 | 成功登录清除该组合；达到上限后至少阻止 5 分钟，且直到失败窗口结束 |
| 客户端 | 1 分钟内 30 次获准校验 | 计入成功及失败的尝试；成功不重置 |
| 全局（同一 Run Store） | 1 分钟内 120 次获准校验 | 跨用户名、客户端及共享同一 SQLite 的 API 进程；成功不重置 |

拒绝请求返回 HTTP 429 / `LOGIN_RATE_LIMITED`，`Retry-After` 指示剩余等待秒数；拒绝不会延长窗口或触发密码哈希。聚合窗口从首个获准请求开始，不是滑动窗口。已有认证会话不受登录限流影响；部署在共享 NAT / 代理后的用户可能共享客户端额度。全局额度饱和时，新登录（包括使用同一认证方法的管理 CLI）也会暂时受限，因此应同时在反向代理层限制请求速率和并发；此机制不是完整的 DDoS 防御。

应用仅使用 ASGI server 已解析的 `request.client.host`，不读取 `X-Forwarded-For`、`Forwarded` 或 `X-Real-IP` 作为客户端身份。远程部署必须显式配置代理信任边界，例如单跳、与后端同机的可信代理：

~~~bash
python -m uvicorn engineer_wiki_web.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips 127.0.0.1
~~~

- 仅允许可信代理访问后端端口；不要使用 `--forwarded-allow-ips '*'`，不要将 API 端口直接暴露给用户。
- 代理必须**覆盖**来自外部请求的 `X-Forwarded-For` 和 `X-Forwarded-Proto`，使用其实际连接对端 IP 与 HTTPS 协议；保留原始 Host。清除不使用的客户端身份头。多跳代理需另行建立并验证完整信任链，不可直接沿用单跳配置。
- 直接访问或不需要代理头的部署应显式使用 `--no-proxy-headers`。未正确转发客户端 IP 时，同一个代理后的用户将共享限额，而不是信任未经验证的请求头。

从 v15 起，`auth_login_rate_limits` 持久化客户端和全局额度，原有账号、会话与组合限流记录继续保留。

### 账号会话续期

每次认证都从 SQLite 检查账号是否启用、会话是否撤销，以及空闲 / 绝对过期时间，不缓存认证状态。账号会话空闲有效期为 12 小时，绝对有效期为 30 天。普通读取不获取写锁；距离上次持久化 Touch 达到 60 秒时，才在短写事务中重新检查有效性并更新 `last_seen_at` 与 `idle_expires_at`，且不超过绝对到期时间。并发请求共享同一持久化窗口，不依赖单进程内存。空闲时间以最近一次持久化 Touch 为准，因此实际最后一次活动可能比记录晚不足 60 秒（会话最多提前不足 60 秒空闲过期）；撤销、停用与绝对过期仍实时校验。

### SQLite 并发与数据库维护

Run Store 默认沿用 SQLite 的 rollback journal（新库通常为 DELETE），不在 API 或 Worker 启动时自动切换持久化的 journal mode。支持管理员在满足版本和存储条件后离线启用 WAL。WAL 可让读事务与写事务并行，但同一数据库仍只有一个写者；不适合 SMB / NFS / 网络共享盘。[SQLite 官方 WAL 说明（含 WAL-reset 数据损坏问题）](https://sqlite.org/wal.html#the_wal_reset_bug)。因旧版 SQLite 存在 WAL-reset 竞态，程序仅允许已确认修复的上游版本（3.51.3+、3.44.6 系列修复版本或 3.50.7 系列修复版本）启用 / 打开 WAL；版本指 Python 实际链接的 SQLite 库，而不是系统 sqlite3 命令的版本。第三方更早版本的补丁无法自动识别，保守拒绝。

- 单条查询使用短连接；Chat、DeepQuery 和 Production Job / Attempt / Candidate 等多表聚合读取使用短只读事务，避免同一次响应混合不同提交版本。原子领取、状态变更、事件和租约续期保持 `BEGIN IMMEDIATE`；在获取写锁后计算租约到期时间，避免锁等待消耗有效租期。
- 所有 Run Store 连接启用外键约束、5 秒普通语句 busy timeout 与 FULL 同步级别。写事务在执行任何业务 SQL 之前，对 BEGIN IMMEDIATE 的 SQLITE_BUSY 使用最长 20 秒的有限退避重试（单次等待最多 1 秒）；事务正文和提交不会自动重放。数据库压力或锁竞争仍可能造成暂时不可用；避免长事务和事务内模型、子进程、网络或大文件 I/O。
- WAL 使用 SQLite 默认自动 checkpoint；不要在服务运行时手动删除 `runs.sqlite3-wal` 或 `runs.sqlite3-shm`，不要只复制主数据库作为备份。

维护命令以当前 `config.yaml` 的 workspace_root 为准（也可在子命令前显式指定 `--workspace-root`）。检查运行库、模式和 schema：

~~~bash
python -m engineer_wiki_web.database_maintenance status
~~~

停止所有 API、Query / DeepQuery / Production Worker 和管理 CLI，确认没有外部 SQLite 连接。在受控、本地磁盘上的安全目录生成**新文件**备份（拒绝覆盖已有文件，校验 integrity_check / foreign_key_check）：

~~~bash
python -m engineer_wiki_web.database_maintenance backup runs.backup.sqlite3 --offline-confirmed
~~~

确认所有进程使用上述安全 SQLite 版本、数据库在同一台机器的本地文件系统、已完成备份与恢复演练后，可以启用 WAL；旧环境推荐保留 DELETE。

~~~bash
python -m engineer_wiki_web.database_maintenance journal-mode wal --offline-confirmed --local-filesystem-confirmed
~~~

如需回退，仍须先停止所有进程，并使用支持 WAL 的运行库：

~~~bash
python -m engineer_wiki_web.database_maintenance journal-mode delete --offline-confirmed
~~~

两个确认参数是管理员声明，不是自动检测进程或文件系统的保证。备份是独立 DELETE 模式的 SQLite 文件，**只包含数据库**，不包含 Wiki、Raw、Candidate / Snapshot artifacts 等文件。恢复前停止所有进程，备份当前完整 workspace 状态，将原数据库及相关 sidecar 文件整体移至安全留存目录，再将核验过的备份放回 `runtime/state/runs.sqlite3`；不要让旧 WAL / SHM 文件与恢复后的主文件混用。工作区的持久化 artifacts 需使用同一停机时间点的文件备份；恢复数据库和 artifacts 后再启动服务。备份文件和目录必须保持与原数据库同等级的访问权限，Windows 需配置 ACL。

并发回归测试可在目标机器复跑：

~~~bash
python -m pytest -q -s apps/web/backend/tests/test_sqlite_concurrency.py
~~~

测试使用独立进程并发领取 Query / DeepQuery / Production 任务、写事件、续租并读取会话和任务快照，验证无重复领取、事件游标完整、Job/Attempt 一致和备份恢复。未经 WAL 修复的运行库跳过 WAL 实跑用例，仍执行 DELETE 和版本拒绝测试。无需 schema 迁移。

## 开发与验收

后端使用 Python / FastAPI / SQLite；前端使用 React / TypeScript / Vite。

~~~bash
# Monorepo 根目录
python apps/web/scripts/install.py --dev
python -m pytest apps/web/backend/tests

# 前端
npm --prefix apps/web/frontend ci
npm --prefix apps/web/frontend test
npm --prefix apps/web/frontend run build
cd apps/web/frontend && npx playwright install chromium
npm --prefix apps/web/frontend run test:e2e
~~~

CI 在 Ubuntu 和 Windows 上执行后端测试，在 Ubuntu 上执行前端单元测试、构建及 Chromium 浏览器交互测试，并在 Ubuntu / Windows 上验证 npm 离线安装。模拟 API / ACP 测试不代替真实 TRAE 实机验收。



- [架构与职责](docs/architecture.md)
- [Wiki 目录接入](docs/directory-reader.md)
- [Search 与 Graph](docs/search-and-navigation.md)
- [TRAE ACP 问答](docs/query-worker.md)
- [MVP 实机验收清单](docs/acceptance.md)
- [Monorepo Web 迁移与数据兼容](../../docs/migration/phase1-web.md)
