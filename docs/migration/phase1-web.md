# Phase 1：Web 前后端迁入与数据兼容

> **[历史迁移归档 — 已完成]** 本文记录早期三仓合并至 Monorepo 期间的迁移步骤与基线验收，仅供历史追溯；当前最新部署与架构请以根 `README.md`、`docs/architecture.md` 及 `docs/deployment.md` 为准。

本阶段将 `engineer-wiki-web` 迁入 `apps/web`，保持 Reader、Search、Graph、Query / DeepQuery、ACP Worker、前端交互、安装和离线 npm 能力。这里是代码迁移，不是 Web 功能重写，也不提前实现后续 Job / Review / Publish 控制面。

## 固定迁移基线

- 来源仓库：`SwartzMss/engineer-wiki-web`
- 来源分支：`main`
- 固定 Commit：`db920ade6d6f0f0e7484632dfcb98de7d002b074`
- 原 Web CI 与 Phase 0 跨仓验收使用同一基线。

## 目录映射

| 旧仓库 | Monorepo |
|---|---|
| `backend/engineer_wiki_web` | `apps/web/backend/engineer_wiki_web` |
| `backend/tests` | `apps/web/backend/tests` |
| `frontend/src`、`frontend/tests`、`frontend/e2e` | 对应 `apps/web/frontend/` |
| `frontend/package.json`、`package-lock.json`、Vite / Playwright 配置 | `apps/web/frontend/` |
| `frontend/offline` | `apps/web/frontend/offline` |
| `docs`、`examples/wiki` | `apps/web/docs`、`apps/web/examples/wiki` |
| `pyproject.toml` | `apps/web/pyproject.toml` |
| `config.yaml` | 转为 `apps/web/config.example.yaml`；实例运行配置不纳入 Git |
| `.github/workflows/ci.yml` | 根目录 `.github/workflows/wiki-web.yml` |

前后端代码和原有测试按固定 Commit 迁入。原有 77 MB npm cache 不是丢弃：Monorepo CI 从迁入的 `package-lock.json` 重新构建离线缓存、校验 Manifest，并将生成物写回 PR 分支。这样既保留内网离线安装能力，也避免把旧仓库的生成缓存当成源码版本继续维护。

## 统一 DOCX Parser

Web 不再通过 Git URL 固定旧 Parser Commit。唯一源码为 `packages/wiki-document`：

- Wiki Skills 安装器将 Parser 安装到 Agent 使用的 Python 环境。
- Web 安装器将同一份 Parser 安装到 Web / Worker 使用的 Python 环境。
- Web DeepQuery Worker 继续调用现有 Python API；Ingest / Update 继续使用现有 CLI。
- Parser import 名、CLI 名、JSON 输出、SHA-256、`PARSER_VERSION` 和 Evidence Locator 均不改变。

从 Monorepo 根目录执行一次 Web 安装命令即可同时安装 Parser 和 Web：

```bash
python apps/web/scripts/install.py
```

开发环境：

```bash
python apps/web/scripts/install.py --dev
```

若 Parser 依赖需要离线安装，可先构建与目标 OS / CPU / Python ABI 匹配的 Parser Wheelhouse，再传入 `--parser-wheelhouse`。Web 其余 Python 依赖的离线供应仍由部署环境的 Python Wheelhouse 管理；前端 npm cache 与 Python Wheelhouse 不混为一套材料。

## 配置迁移

- 运行配置位于 `apps/web/config.yaml`，该文件被 Git 忽略；仓库只提供 `apps/web/config.example.yaml`。
- 首次安装时复制示例配置，再编辑 Wiki 路径和 Raw Source allow-list。
- `workspace_root` 相对 `apps/web` 目录解析；知识库 path 相对 `workspace_root`；Raw Source 的相对路径也相对 `workspace_root`，绝对路径保持原有语义。
- **从旧仓迁移时，不要直接复制旧的相对 `workspace_root: ..`。** 旧值是相对旧 Web 项目目录解析的；迁入 `apps/web` 后会指向不同目录。应先记录旧配置解析后的绝对 workspace 路径，再把该绝对路径写入新配置。若要改成相对路径，先确认解析结果与旧路径完全一致。
- 将旧配置中的知识库相对路径按原 workspace 根目录核对；不要因为目录层级改变而误把 Wiki 指向新的空目录。

## SQLite、会话与运行数据

本 PR 不改变 RunStore schema，也不重写任何会话记录：

- 当前 schema v6 保持 v6；`runs`、`run_events`、`chat_sessions`、`chat_turns`、`browser_identities` 的结构和读写逻辑随原代码迁入。
- 已有 v6 数据库继续由原路径打开；原有 v3 / v4 / v5 → v6 迁移逻辑保持不变。本 PR 不提前增加 v7，后续 Job / Attempt 控制面再按 #3 契约单独增加 schema migration。
- 数据库位置仍是 `<workspace_root>/runtime/state/runs.sqlite3`。**保持 workspace_root 的解析结果不变，才能原位保留会话和历史。**
- `runtime/search-index` 是可重建索引；`runtime/state/chat-views` 是运行时只读视图，不作为 Wiki 正式内容。
- 迁移或升级前必须停止 Web API、Query Worker 和 DeepQuery Worker。停止后备份整个 `runtime/state` 目录；如数据库曾启用 WAL，确认所有进程已退出后再备份。不要在运行中的 SQLite 数据库上只复制单个主文件。
- 只有明确要移动 workspace 数据时才移动数据库；移动后必须同步更新配置，并在启动前校验数据库路径和备份可恢复性。

### 备份 / 恢复演练

停止 API 和两个 Worker 后，使用 SQLite Backup API 生成一致性备份：

```python
import sqlite3

with sqlite3.connect("runtime/state/runs.sqlite3") as source:
    with sqlite3.connect("runs.backup.sqlite3") as backup:
        source.backup(backup)
```

验证备份：

```sql
PRAGMA integrity_check;
PRAGMA user_version;
SELECT COUNT(*) FROM chat_sessions;
SELECT COUNT(*) FROM chat_turns;
SELECT COUNT(*) FROM runs;
```

恢复时先停止全部服务，将备份恢复到目标 workspace 的 `runtime/state/runs.sqlite3`，再启动 Web。确认 `PRAGMA integrity_check` 为 `ok`、schema 为预期版本、历史 Chat 和 Turn 数量与备份前一致。不要通过删除旧数据库来“修复”启动错误。

## 自动化验收

`.github/workflows/wiki-web.yml` 保留原 Web CI 的主要覆盖：

- Ubuntu / Windows、Python 3.11 后端测试。
- Node.js 22 前端单元测试、TypeScript 检查、Vite 构建和 Chromium E2E。
- Linux 与 Windows 的 npm 离线安装；缓存由当前 Lockfile 生成并检查 SHA-256 / size / npm major。
- 新增迁移兼容性测试：验证 app 目录定位、workspace 下 SQLite 路径和 schema v6 Chat 备份 / 恢复。

跨仓 Phase 0 Workflow 继续固定检出旧仓库 Commit，作为迁移前兼容基线；它不替代 Monorepo 自身测试。

## 仍需人工验收

- 在目标 TRAE ACP 环境实际加载并调用 `wiki-query` / `wiki-deepquery`；静态文件发现和 CI 不代表 Agent 已加载。
- 对真实旧 Web 实例执行一次配置核对、SQLite 备份 / 恢复和历史会话打开演练。
- 在受支持 Windows / Linux 环境分别执行 `docs/acceptance.md` 中的真实浏览器 + TRAE 项目。未执行的平台不宣称 ACP Chat 已验收。
- 旧 `engineer-wiki-web` 仓库在上述验收完成前保留，不提前归档。
