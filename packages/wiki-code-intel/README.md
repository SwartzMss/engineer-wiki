# `packages/wiki-code-intel` — Code Intelligence PoC (Issue #14)

面向 [Issue #14](https://github.com/SwartzMss/engineer-wiki/issues/14) 的轻量级、可自托管 **Code Intelligence & Concept Discovery PoC**。

## 设计边界（遵循 Issue #14 原则）

1. **零外部运行时依赖**：仅使用 Python 标准库（`ast`、`sqlite3`、`re`、`hashlib`），不引入重型图数据库、向量数据库或外部服务。
2. **与 Knowledge Graph 严格解耦**：不修改 `apps/web` 的 RunStore schema（`v15`）或 Wiki 页面关系图。`Code Graph` 独立建模文件、符号、调用与模块依赖，仅通过绑定不可变 `source_id` + `revision` + `locator` 的 Evidence 与 Wiki 页面关联。
3. **来源与版本是唯一事实基准**：`code_graph.sqlite3` 是可重建的派生索引；干净 Git 仓库固定精确 Commit SHA，存在未提交变更或非 Git 目录时使用 Filesystem Revision v1（`sha256:...`），不把脏工作树伪装成干净 Commit。
4. **可审计的 Agentic DeepQuery 工具层**：`CodeInvestigationSession` 自动记录每一步工具调用、参数、Revision、源码行级 Evidence 与未解析调用，避免模型凭空臆造代码调查结论。
5. **保守影响分析**：变更文件通过符号与调用图传播到候选概念与 Wiki 页面；未纳入索引或无法映射的文件/脚注一律显式标为 `unknown`。

## 快速使用

```bash
# 安装可编辑包（无额外第三方依赖）
python -m pip install -e packages/wiki-code-intel

# 1. 为仓库构建 SQLite Code Graph 与候选概念索引
python -m engineer_wiki_code_intel index \
  --repo . \
  --db /tmp/code_graph.sqlite3 \
  --source-id engineer-wiki

# 2. 按符号名检索并输出可验证源码 Locator
python -m engineer_wiki_code_intel find-symbol --db /tmp/code_graph.sqlite3 import_initial

# 3. 跨文件追踪调用链（含可审计 Tool Trace）
python -m engineer_wiki_code_intel trace \
  --db /tmp/code_graph.sqlite3 \
  "apps/web/backend/engineer_wiki_web/snapshot_service.py::SnapshotService.import_initial" \
  --direction callees --depth 3

# 4. 查看基于源码证据发现的候选概念
python -m engineer_wiki_code_intel concepts --db /tmp/code_graph.sqlite3

# 5. 分析文件变更对符号、调用方、概念和 Wiki 页面的保守影响
python -m engineer_wiki_code_intel impact \
  --db /tmp/code_graph.sqlite3 \
  --changed-file apps/web/backend/engineer_wiki_web/paths.py \
  --wiki-root apps/web/examples/wiki
```

## 评估报告

在真实仓库（`engineer-wiki` 自身）上的索引性能、解析覆盖率、跨文件追踪实测数据与演进路线见 [`docs/poc-evaluation.md`](docs/poc-evaluation.md)。
