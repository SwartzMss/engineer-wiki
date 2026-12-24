# Phase 1：Wiki Skills 与 Validator 迁入

> **[历史迁移归档 — 已完成]** 本文记录早期三仓合并至 Monorepo 期间的迁移步骤与基线验收，仅供历史追溯；当前最新部署与架构请以根 `README.md`、`docs/architecture.md` 及 `docs/deployment.md` 为准。

本阶段将 `engineer-llm-wiki` 的 Skill 契约、文档、候选 Validator 和回归测试迁入 Monorepo 的 `packages/wiki-skills`。目标是统一维护入口，同时保留 Agent 对五个 Skill 的独立发现与调用。

## 迁移来源

来源仓库：`SwartzMss/engineer-llm-wiki`

固定迁移基线：`9a173af197667b15f0102820ce2bcc401db3f773`。

| 旧仓库路径 | Monorepo 路径 |
|---|---|
| 根目录 `SKILL.md` | `packages/wiki-skills/SKILL.md` |
| 根目录 `README.md`、`LICENSE` | `packages/wiki-skills/` |
| `skills/wiki-*/SKILL.md` | `packages/wiki-skills/skills/wiki-*/SKILL.md` |
| `skills/*/references/` | 对应 Skill 内部的 `references/` |
| `skills/wiki-lint/` | `packages/wiki-skills/skills/wiki-lint/`（内部工具，不是独立 Skill） |
| `docs/` | `packages/wiki-skills/docs/` |
| `tests/` | `packages/wiki-skills/tests/` |
| `.github/workflows/ci.yml` | `/.github/workflows/wiki-skills.yml`（合并平台 CI） |

## 保持的功能契约

- 五个 Skill 名称保持：`wiki-init`、`wiki-ingest`、`wiki-query`、`wiki-deepquery`、`wiki-update`。
- 聚合入口名称保持：`llm-wiki`。
- Query 仍严格 Wiki-only；DeepQuery 仍只读 Wiki + 授权 Raw；两者均不写入 Wiki。
- Ingest / Update 保留候选 Diff、Validator、Evidence 语法和快照校验。
- Validator 仍为 Python 标准库实现，不增加第三方依赖；原测试与 fixture 一并迁移。
- 原 DOCX CLI / Python API、JSON 输出、SHA-256 和 Locator 契约不变。

## Skill 自包含与发现

每个独立 Skill 的引用资料都放在该 Skill 自己的 `references/` 目录，避免从 Skill 目录通过 `../../docs` 引用外部文件。

- `wiki-init`、`wiki-deepquery`、`wiki-ingest`、`wiki-update` 各自携带 Document Parser 使用说明。
- `wiki-ingest` 和 `wiki-update` 各自携带候选校验指南、Lint 规则和 Validator 脚本副本，以支持单独安装。
- 两份 Validator 副本由 canonical `skills/wiki-lint/scripts/validate.py` 维护；CI 检查副本逐字节一致。
- `wiki-lint` 目录只是内部工具目录，不注册为独立 Agent Skill。

## 统一安装

在线环境从 Monorepo 根目录运行：

```bash
python packages/wiki-skills/scripts/install.py --target <agent-skills-directory>
```

安装器使用当前 Python 解释器把 `packages/wiki-document` 安装到对应环境，然后复制聚合入口和五个独立 Skill。用户不再单独克隆或安装 `engineer-wiki-document` 旧仓库。

离线环境使用完整 bundle：

```bash
python packages/wiki-skills/scripts/build_offline.py --output dist/wiki-skills-offline
python packages/wiki-skills/scripts/install.py --target <agent-skills-directory> --offline
```

离线 bundle 包含 Skills 和与当前 OS / CPU / Python 主次版本匹配的 Parser Wheelhouse。CI 在干净虚拟环境中验证安装器使用 `--no-index` 完成安装，并实际解析 DOCX 段落和表格 Locator、运行 Validator。

安装器要求调用方显式传入 Agent 的 Skills 目录，不猜测宿主路径。已有受管目录默认不覆盖；只有 `--force` 会替换安装器管理的目录。

## 版本边界

- 不在本阶段定义统一平台版本；等待 Web 迁移后统一确定。
- Parser 输出契约版本保持 `1.0.0`。
- Parser Python 分发元数据暂保留 `0.1.0`，避免迁移期破坏旧安装检查。
- 不创建 Skills 或 Parser 的独立 GitHub Release；离线包作为 Monorepo CI Artifacts 交付。

## 尚未完成

- Web Worker 尚未切换为引用 Monorepo 内的 Parser 包；随 Web 迁移完成。
- 真实 TRAE ACP 环境加载并调用 `wiki-query` / `wiki-deepquery` 仍需人工验收，记录在 Issue #2。
- 旧 config.yaml、SQLite schema v6 和会话备份 / 恢复演练仍属于部署迁移验收。
