# Engineer Wiki 部署、环境变量、MCP 与运维排障手册

本手册面向部署与运维人员，汇总当前 `main` 分支已落地的环境配置、多 Agent Runtime 切换、MCP 接入、HTTPS 反向代理生产部署与常见错误码排障。

---

## 1. 配置文件与目录契约（当前实现）

- 配置文件默认位于 `apps/web/config.yaml`（由 `apps/web/config.example.yaml` 复制生成，或运行 `engineer-wiki-doctor --init-config` 安全初始化）。
- `config.yaml` 使用 `extra="forbid"` 严格校验，**不支持未知字段**（架构设计文档中的 `runtime_root` 为后续演进目标，当前不可写入 `config.yaml`）。
- 所有运行态数据统一持久化在 `<workspace_root>/runtime/`：
  - `runtime/state/runs.sqlite3`：RunStore（当前 schema `v15`）、用户与会话、RBAC、审批与发布记录。
  - `runtime/state/code-intel/<kb-id>/`：按 Revision 缓存的可重建 SQLite 代码图谱索引（每库 LRU 上限 64 个）。
  - `runtime/artifacts/knowledge-bases/<kb-id>/`：不可变 Published Snapshot、Dependency/Visibility Manifest、Candidate 与四类不可变报告。
  - `runtime/jobs/`、`runtime/indexes/`：隔离生产工作区与版本化搜索索引。

---

## 2. 完整环境变量参考

| 环境变量 | 适用进程 | 默认值 | 说明 |
|---|---|---|---|
| `ENGINEER_WIKI_AGENT_RUNTIME` | Web API、Launch、Query/DeepQuery/Production Worker、Doctor | `trae-acp` | 选择 Agent Runtime：`trae-acp`、`claude-acp`、`codex-acp`、`custom-acp`。非 `trae-acp` 运行时默认 `require_skills=False`，不强制安装全局 TRAE Skills。 |
| `ENGINEER_WIKI_TRAE_COMMAND` | Workers / Probe / Doctor | `traecli` | 覆盖 `trae-acp` 可执行文件或命令路径。 |
| `ENGINEER_WIKI_CLAUDE_ACP_COMMAND` | Workers / Probe / Doctor | `claude-code-acp` | 覆盖 `claude-acp` 命令。 |
| `ENGINEER_WIKI_CODEX_ACP_COMMAND` | Workers / Probe / Doctor | `codex-acp` | 覆盖 `codex-acp` 命令。 |
| `ENGINEER_WIKI_CUSTOM_ACP_READ_COMMAND` | Workers / Probe / Doctor | *(必填，当选用 `custom-acp`)* | 自定义只读 ACP 命令（支持 JSON 数组或 shell 风格拆分，用于 Query / DeepQuery / AI Review）。 |
| `ENGINEER_WIKI_CUSTOM_ACP_WRITE_COMMAND` | Production Worker / Doctor | *(必填，当选用 `custom-acp`)* | 自定义可写 ACP 命令（用于 Production Ingest / Update）。 |
| `ENGINEER_WIKI_API_PORT` | Launch / Vite dev proxy | `8000` | Web API 监听端口（`engineer-wiki-launch --api-port <port>` 会自动传递）。 |
| `ENGINEER_WIKI_SERVE_DIST` | Web API | `0` | 设为 `1` 时由 FastAPI 单端口托管 `apps/web/frontend/dist`（对应 `engineer-wiki-launch --serve-dist`）。 |
| `ENGINEER_WIKI_CONFIG` | MCP / Doctor（通过 `--config`） | `apps/web/config.yaml` | 显式配置文件路径；CLI 支持 `--config <path>`。 |
| `ENGINEER_WIKI_MCP_PRINCIPAL` | `engineer-wiki-mcp` | *(或 `--principal` 参数)* | MCP 请求绑定的本地账号用户名，所有工具调用均按该账号实时校验 RBAC 与 Raw Grant。 |

---

## 3. `engineer-wiki-mcp` 完整工具与权限矩阵

`engineer-wiki-mcp` 通过 stdio JSON-RPC 2.0（支持协议版本 `2025-06-18` / `2025-03-26` / `2024-11-05`）向外部 IDE / Agent 客户端暴露只读知识库与源码能力，所有调用均复用本地账号 RBAC，不绕过 `source_intersection` 或 `quarantined` 隔离策略。

| 工具名 | 最低权限要求 | 功能说明 |
|---|---|---|
| `wiki_list_kbs` | 已启用本地账号 | 列出当前账号具备 `kb.read` 的知识库与发布状态。 |
| `wiki_list_pages` | `kb.read`（及快照可见性） | 列出指定知识库当前 Published Snapshot 的页面清单。 |
| `wiki_read_page` | `kb.read`（及快照可见性） | 读取指定页面完整 Markdown 与元信息。 |
| `wiki_search` | `kb.read`（及快照可见性） | 在当前 Published Snapshot 的版本化索引中全文检索。 |
| `wiki_graph` | `kb.read`（及快照可见性） | 返回当前 Published Snapshot 的页面链接图谱。 |
| `wiki_code_intel` | `kb.read` + 目标源 `raw.read` | 在固定 Revision 的 SQLite Code Graph 上执行符号检索、调用链追踪与概念/影响查询。 |
| `wiki_read_raw_evidence` | `kb.read` + 目标源 `raw.read` | 从固定 Revision 读取受限行范围源码或 DOCX 结构化 Block，返回规范 Evidence Locator。 |
| `wiki_raw_impact` | `kb.produce` + 依赖源全部 `raw.read` | 对比当前本地 Raw Source 与已发布快照的差异，返回受影响/未知页面与诊断信息。 |

### 客户端配置示例（Claude Desktop / Cursor / TRAE MCP）

```json
{
  "mcpServers": {
    "engineer-wiki": {
      "command": "/path/to/.venv/bin/engineer-wiki-mcp",
      "args": [
        "--config", "/path/to/engineer-wiki/apps/web/config.yaml",
        "--principal", "your.username"
      ]
    }
  }
}
```

---

## 4. 生产 HTTPS 反向代理部署

生产多人环境必须通过 HTTPS 反向代理暴露服务（启用 `__Host-` Secure Cookie），避免明文 HTTP 传输凭据与会话 Cookie。

### 4.1 构建前端并单端口运行 API

```bash
# 1. 构建前端静态产物
cd apps/web/frontend && npm run build

# 2. 启动自检（确认 Python、配置、管理员账号与知识库状态）
engineer-wiki-doctor

# 3. 仅监听本机回环地址，由反向代理终止 TLS
ENGINEER_WIKI_SERVE_DIST=1 uvicorn engineer_wiki_web.main:app --host 127.0.0.1 --port 8000
```

三个后台 Worker 建议通过 `systemd` / `supervisord` 独立守护（与 API 使用同一份 `config.yaml` 和工作区）：

```bash
engineer-wiki-query-worker
engineer-wiki-deepquery-worker
engineer-wiki-production-worker
```

> **提示**：开发或单机试用可直接使用一键启动器：`engineer-wiki-launch --serve-dist --api-port 8000`（纯阅读模式可加 `--web-only`；非 TRAE 运行时可加 `--runtime claude-acp` 或 `--skip-probe`）。

### 4.2 Caddy 反向代理示例（自动 HTTPS）

```caddyfile
wiki.example.internal {
    reverse_proxy 127.0.0.1:8000 {
        header_up Host {host}
        header_up X-Forwarded-Proto https
        header_up X-Forwarded-For {remote_host}
    }
}
```

### 4.3 Nginx 反向代理示例

```nginx
server {
    listen 443 ssl http2;
    server_name wiki.example.internal;

    ssl_certificate     /etc/ssl/certs/wiki.crt;
    ssl_certificate_key /etc/ssl/private/wiki.key;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_read_timeout 300s;
    }
}
```

---

## 5. 升级检查清单与常见错误码排障

### 5.1 版本升级前必做

1. **停止全部进程**（Web API + Query / DeepQuery / Production Workers）。
2. **离线备份 SQLite 与 Artifacts**：可使用 `python apps/web/scripts/field_acceptance_helper.py rehearse-backup --database <runs.sqlite3> --backup-out <backup.sqlite3>` 验证一致性备份。
3. 更新代码与依赖后运行 `engineer-wiki-doctor`，确认 schema 与配置全部 `OK` 后再重启服务。

### 5.2 常见错误码速查

| 错误码 / 现象 | 原因 | 处理方式 |
|---|---|---|
| `KB_NOT_IMPORTED` (409) | 知识库已在 `config.yaml` 登记，但尚未完成首次初始化 / Initial Import。 | 用具备 `kb.import` 的管理员账号登录 Web，在知识空间点击「立即初始化知识库」（支持新建脚手架或导入已有 Markdown 目录）。 |
| `KB_QUARANTINED` (423) | 当前 Published Snapshot 存在未分类（`unknown`）文件，普通阅读已关闭。 | 由 KB 管理员补齐文件来源分类并执行 Re-import → 审核 → 发布。 |
| `RAW_ACCESS_DENIED` (403) | 当前账号缺少对应 Raw Source 的 `raw.read` 授权（`admin` / `kb.read` 不隐式包含 `raw.read`）。 | 由系统管理员在「系统管理」中为该账号授予目标知识库的对应 `raw.read` 权限。 |
| `RAW_SOURCE_CONFIG_CHANGED` / `HEAD_CHANGED` (409) | `config.yaml` 中 Raw Source 定义变化，或分析/任务提交期间已有新 Release 发布。 | 刷新页面重新执行影响分析或新建任务；不要手动篡改数据库记录。 |
| `PRODUCTION_SKILL_UNAVAILABLE` (409) | 当前使用 `trae-acp` 运行时，但全局 `~/.trae*/skills` 缺少有效 `wiki-ingest` / `wiki-update` 或存在双目录指纹冲突。 | 运行 `python packages/wiki-skills/scripts/install.py --target ~/.trae/skills --force`（如同时使用 `~/.trae-cn/skills`，保持两处版本一致）；或切换非 TRAE 运行时。 |
| `CSRF_INVALID` (403) | 浏览器多标签页刷新或会话过期导致 CSRF Token 不匹配。 | 刷新页面或重新登录；确认反向代理未剥离 `Cookie` 或改写 `Origin`。 |
| 启动报 SQLite WAL 版本拒启 | 数据库已启用 WAL 模式，但当前 Python 内置 SQLite 未包含 WAL-reset 修复。 | 升级至包含 SQLite `3.51.3+`（或官方回移修复 `3.44.6+` / `3.50.7+`）的 Python 运行时，切勿强行删除 `-wal` 文件。 |
