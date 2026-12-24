# Engineer Wiki

**Engineering Knowledge & Intelligence Platform**

面向研发团队的工程知识管理与智能分析平台。统一工程知识冷启动初始化（Web Init）、生产（Ingest / Update）、代码图谱与设计文档证据核验、知识健康诊断、候选审核与原子发布，并通过只读 MCP Server 开放给本地 Coding Agents。

## 当前能力概览

Monorepo 核心模块与实机验收闭环已全部完成并合入主干：

- **全链路治理闭环**：本地账号与 RBAC/Raw 授权（含 Web「系统管理」面板）→ Web 一键 Init → Production Worker（Ingest / Update）→ 确定性 Lint + 来源核验 + 只读 AI Review → 审核中心审批 → 原子发布与回滚。
- **代码图谱智能（`packages/wiki-code-intel`）**：固定 Revision 代码图谱与 SQLite 缓存，支持 DeepQuery / Production 的 `code_intel` 符号调用链导航，以及来源影响分析的传递调用传播。
- **知识健康与影响诊断**：Raw Revision 变更影响分析、行号漂移检测与建议行号、页面新鲜度分类、孤儿页面发现，并支持一键发起定向 Update。
- **多 Agent Runtime 与只读 MCP**：内置 `trae-acp` / `claude-acp` / `codex-acp` / `custom-acp` 可插拔 ACP 运行时注册表，以及零依赖、强制实时 ACL 的只读 stdio MCP Server（`engineer-wiki-mcp`）。

当前 RunStore schema：`v15`。升级前请先阅读[迁移与备份要求](docs/data-contracts.md#runstore-迁移)。

## Monorepo 布局

| 路径 | 职责 | 状态 |
|---|---|---|
| `packages/wiki-document` | DOCX Parser Python API、CLI、测试和离线 wheelhouse 构建 | 已合入 |
| `packages/wiki-code-intel` | 多语言（Python/TS/JS/C/C++）固定 Revision 代码图谱、调用链追踪与影响传播 | 已合入 |
| `packages/wiki-skills` | 聚合入口、五个独立 Skills（`wiki-init`/`ingest`/`query`/`deepquery`/`update`）、Validator 与离线 bundle | 已合入 |
| `apps/web` | React / FastAPI 工作台、Web Init、系统管理、Reader/Search/Graph、ACP Workers、`doctor` 与 `engineer-wiki-mcp` | 已合入 |

## 5 分钟本地快速上手

1. **安装 Python 依赖与本地包**（可选 `--skills-target` 一步同步全局 Wiki Skills）：

~~~bash
python3.11 -m venv .venv
.venv/bin/python apps/web/scripts/install.py --skills-target ~/.trae/skills --force-skills
npm --prefix apps/web/frontend ci
# 内网离线安装前端依赖请改用：node apps/web/frontend/scripts/install-offline.mjs
~~~

2. **生成配置并一键体检环境**：

~~~bash
.venv/bin/engineer-wiki-doctor --init-config
.venv/bin/engineer-wiki-doctor
~~~

3. **初始化首个系统管理员**：

~~~bash
.venv/bin/engineer-wiki-admin
~~~

4. **启动工作台**：

~~~bash
# 完整模式（API + 前端 + Query / DeepQuery / Production Workers）
.venv/bin/engineer-wiki-launch

# 日常快速启动 / 静态单端口模式 / 切换自定义 ACP 运行时
.venv/bin/engineer-wiki-launch --skip-probe --api-port 8000 --frontend-port 5173
.venv/bin/engineer-wiki-launch --serve-dist --skip-probe
.venv/bin/engineer-wiki-launch --runtime custom-acp
~~~

5. **浏览器完成授权与初始化**：
   - 打开工作台登录管理员账号，在「系统管理」为自己或团队成员授予 KB 角色与 `raw.read`；
   - 切回「知识阅读」，按向导一键完成 **Web Init**，即可开始阅读、问答与首次 Ingest。

6. **作为只读 MCP Server 接入本地 Coding Agent（Antigravity / Claude Code / Codex / Cursor）**：

~~~json
{
  "mcpServers": {
    "engineer-wiki": {
      "command": "/path/to/engineer-wiki/.venv/bin/engineer-wiki-mcp",
      "args": ["--config", "/path/to/engineer-wiki/apps/web/config.yaml", "--principal", "<local-username>"]
    }
  }
}
~~~

## 核心文档导航

- [部署、环境变量、MCP 与排障手册](docs/deployment.md) · [Web 工作台配置与离线安装](apps/web/README.md)
- [架构设计](docs/architecture.md) · [数据契约与迁移](docs/data-contracts.md)
- [审核与发布](docs/review-center.md) · [来源变更影响分析](docs/source-impact.md)
- [实机验收清单](apps/web/docs/acceptance.md) · [Monorepo 迁移记录](docs/migration/repository-inventory.md)

## 设计原则

1. 正式知识由不可变快照决定，所有生产写入必须先进入 Candidate 经校验与审核后再原子发布。
2. 服务端严格执行本地账号认证、KB 角色与独立的 `raw.read` 授权（Web 与 MCP 共用同一实时权限边界）。
3. 源码与文档证据严格绑定不可变 Revision（Git commit SHA / Filesystem SHA-256），绝不读取未提交脏工作区。
4. 保持轻量、单机 SQLite、自托管和内网离线可用。
