# Engineer Wiki 部署、环境变量与运维排障手册

本手册面向部署与运维人员，汇总当前 `main` 分支已落地的环境配置、多 Agent Runtime 切换、HTTPS 反向代理生产部署与常见错误码排障。

---

## 1. 配置文件与目录契约（当前实现）

- 配置文件默认位于 `apps/web/config.yaml`（由 `apps/web/config.example.yaml` 复制生成，或运行 `engineer-wiki-doctor --init-config` 安全初始化）。
- `config.yaml` 使用 `extra="forbid"` 严格校验，**不支持未知字段**（架构设计文档中的 `runtime_root` 为后续演进目标，当前不可写入 `config.yaml`）。
- 所有运行态数据统一持久化在 `<workspace_root>/runtime/`：
  - `runtime/state/runs.sqlite3`：RunStore（当前 schema `v15`）、用户与会话、RBAC、审批与发布记录。
  - `runtime/artifacts/knowledge-bases/<kb-id>/`：不可变 Published Snapshot、Dependency/Visibility Manifest、Candidate 与四类不可变报告。
  - `runtime/jobs/`、`runtime/indexes/`：隔离生产工作区与版本化搜索索引。

---

## 2. 完整环境变量参考

| 环境变量 | 适用进程 | 默认值 | 说明 |
|---|---|---|---|
| `ENGINEER_WIKI_AGENT_RUNTIME` | Web API、Launch、Query/DeepQuery/Production Worker、Doctor | `trae-acp` | 选择 Agent Runtime：`trae-acp`、`claude-acp`、`codex-acp`、`custom-acp`。非 `trae-acp` 运行时默认 `require_skills=False`，不强制安装全局 TRAE Skills。 |
| `ENGINEER_WIKI_CLAUDE_ACP_BIN` | Workers / Probe / Doctor | `claude-code-acp` | 覆盖 `claude-acp` 可执行文件或路径。 |
| `ENGINEER_WIKI_CODEX_ACP_BIN` | Workers / Probe / Doctor | `codex-acp` | 覆盖 `codex-acp` 可执行文件或路径。 |
| `ENGINEER_WIKI_ACP_READ_COMMAND` | Workers / Probe / Doctor | *(当选用 `custom-acp` 时必填，或回退 `ENGINEER_WIKI_ACP_COMMAND`)* | 自定义只读 ACP 命令（支持 JSON 数组或命令行字符串，用于 Query / DeepQuery / AI Review）。 |
| `ENGINEER_WIKI_ACP_COMMAND` | Workers / Probe / Doctor | *(可选)* | `custom-acp` 只读模式的回退命令（未设 `ENGINEER_WIKI_ACP_READ_COMMAND` 时使用）。 |
| `ENGINEER_WIKI_ACP_WRITE_COMMAND` | Production Worker / Doctor | *(当选用 `custom-acp` 写入时必填)* | 自定义可写 ACP 命令（用于 Production Ingest / Update，拒绝静默复用只读命令）。 |
| `ENGINEER_WIKI_API_PORT` | Launch / Vite dev proxy | `8000` | Web API 监听端口（`engineer-wiki-launch --api-port <port>` 会自动传递）。 |
| `ENGINEER_WIKI_SERVE_DIST` | Web API | `0` | 设为 `1` 时由 FastAPI 单端口托管 `apps/web/frontend/dist`（对应 `engineer-wiki-launch --serve-dist`）。 |

---

## 3. 挂载外部只读 MCP Server（例如 multi-repo 代码导航）

可在 `apps/web/config.yaml` 的每个知识库下通过 `mcp_servers` 显式白名单挂载外部只读 MCP Server（支持 `stdio`、`http`、`sse`，每库最多 8 个），供 **DeepQueryWorker** 和 **ProductionWorker** 的 ACP 会话做跨仓代码搜索、符号定义与调用链导航：

```yaml
knowledge_bases:
  - knowledge_base_id: platform
    display_name: 平台工程知识库
    path: knowledge/platform
    raw_sources:
      - id: main-repo
        adapter: git
        location: D:/repos/main-repo
        ref: main
    mcp_servers:
      - name: multi-repo
        transport: stdio
        command: python
        args: ["-B", "/path/to/multi-repo-mcp/server.py"]
        env_vars: ["MULTI_REPO_TOKEN"]
        allowed_tools: ["repo_map", "search_symbol", "trace_callers"]
        description: "多仓库代码搜索与符号调用链导航（只读）"
```

安全与隔离边界：
- **最小挂载范围**：仅在用户通过 `raw.read` 授权校验后挂载给 `DeepQueryWorker` 与 `ProductionWorker`，**绝不挂载给 Wiki-only `QueryWorker` 或独立 `AI Review`**。
- **密钥隔离**：敏感凭据通过 `env_vars`（stdio）或 `env_headers`（http/sse）从宿主机环境变量按需读取，不写入 Prompt，也不会通过 `/api/v1/knowledge-bases` 返回给浏览器。
- **严格只读权限放行**：`allowed_tools` 仅对 `read` / `search` / `fetch` / `other` 类型工具生效且只授 `allow_once`；任何 `execute` / `edit` / `delete` / `move` / `switch_mode` 权限请求一律拒绝。
- **证据核验不变**：外部 MCP 返回结果仅作定位导航，不可直接充当 Evidence / Citation；最终引用仍通过 `need_files` 与现有 Evidence Contract 核验。
- 运行 `engineer-wiki-doctor` 会自动检查已配置 MCP Server 的命令是否存在以及 `env_vars` / `env_headers` 环境变量是否已设置。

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
