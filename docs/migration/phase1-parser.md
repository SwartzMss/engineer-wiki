# Phase 1：Document Parser 内部化

> **[历史迁移归档 — 已完成]** 本文记录早期三仓合并至 Monorepo 期间的迁移步骤与基线验收，仅供历史追溯；当前最新部署与架构请以根 `README.md`、`docs/architecture.md` 及 `docs/deployment.md` 为准。

本次迁移将 `engineer-wiki-document` 的实现纳入 Monorepo，目标是消除后续 Web / Skills 对独立 Parser 仓库的代码依赖，同时保留现有消费者契约。

## 迁移映射

| 旧仓库 | Monorepo |
|---|---|
| `src/engineer_wiki_document/` | `packages/wiki-document/src/engineer_wiki_document/` |
| `tests/test_parser.py` | `packages/wiki-document/tests/test_parser.py` |
| `scripts/build_offline.py` | `packages/wiki-document/scripts/build_offline.py` |
| `scripts/verify_offline_install.py` | `packages/wiki-document/scripts/verify_offline_install.py` |
| `pyproject.toml` | `packages/wiki-document/pyproject.toml` |
| `LICENSE` | `packages/wiki-document/LICENSE` |

## 保持不变的兼容契约

- Python import：`engineer_wiki_document`。
- CLI：`engineer-wiki-document`。
- API：`parse_document_bytes`、`parse_document_path`、`search_document`。
- 输出字段、DOCX 段落 / 表格 / 页眉 Locator、原始文件 SHA-256。
- DOCX ZIP 安全限制、错误处理和离线 wheelhouse 生成方式。

新增共享 fixture 测试，要求 Monorepo 内 Parser 对固定 DOCX 的 Source SHA-256、Parser Contract Version 和所有 block Locator / 内容与 Phase 0 基线一致。

## 版本与发布边界

- `PARSER_VERSION=1.0.0` 表示解析输出契约版本，保持不变。
- Python 项目元数据版本暂时保留 `0.1.0`，避免迁移期间破坏旧安装检查；它不是新的独立 Release。
- 本仓库只生成按 OS / Python ABI 区分的临时 CI 离线 Artifacts，不创建 Parser 独立 GitHub Release。
- 统一平台版本待 Skills 和 Web 迁移后确定。Web / Skills 迁入时应改为使用本仓库的同一份 Parser 源码，不再引用旧 Parser Git URL。

## 当前边界

这是 Issue #4 的一个独立迁移切片，不代表三个仓库已全部迁入。旧 Parser 仓库暂时保留，直到 Web / Skills 已切换并通过完整端到端验收。旧 config、SQLite schema v6 和会话备份 / 恢复演练仍属于 Web 部署迁移阶段。
