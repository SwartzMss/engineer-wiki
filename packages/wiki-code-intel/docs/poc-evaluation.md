# Issue #14 Code Intelligence PoC 评估报告

本报告记录 [Issue #14](https://github.com/SwartzMss/engineer-wiki/issues/14) 第一阶段 PoC（`packages/wiki-code-intel`）的架构验证与实测数据。

## 1. 架构与选型结论

| 维度 | PoC 实现方案 | 实测结论 |
|---|---|---|
| 图建模边界 | `Code Graph`（文件 / 符号 / 调用 / 模块）与现有 Wiki `Knowledge Graph` 完全独立，仅通过绑定不可变 `source_id + revision + locator` 的 Evidence 关联 | 无需修改 `apps/web` 的 RunStore `v15` schema 或现有页面关系图 |
| 存储引擎 | 单文件 SQLite（`code_graph.sqlite3`）关系表 + 索引，作为可随时重建的派生索引 | 实测在 136 文件 / 1,802 符号 / 15,291 调用边规模下，索引耗时 `< 2s`、符号检索 `~3ms`、3 跳跨文件追踪 `~23ms`、库体积 `~9.6 MiB`，**无需引入独立图数据库** |
| 语法解析 | 零外部依赖：Python 使用标准库 `ast`，TypeScript/JS 与 C/C++ 使用保守结构化提取 | Python 精度高；C/C++ 复杂宏/模板与 TS 泛型/重导出需在后续阶段引入 Tree-sitter 或 clangd 增强 |
| 概念发现 | 基于模块目录、Docstring、符号调用度聚合候选概念，强制附带行级源码 Evidence；无法提取可验证符号的模块显式标记 `status=unknown` | 避免 LLM 臆造模块归属；所有已验证概念均可直接跳回对应源码行范围 |
| Agentic 调查留痕 | `CodeInvestigationSession` 封装受控查询工具，自动追加记录 `ToolTraceEntry`（工具名、参数、Revision、Evidence Locator、未解析调用） | 满足可验证调查要求，防止模型未经工具读取即宣称完成跨文件追踪 |
| 变更影响分析 | 变更文件 → 直接符号 → 调用图传递调用方 → 候选概念 → Wiki Evidence 脚注映射；未索引文件与不可映射脚注保守标为 `unknown` | 可精准识别受影响调用链与引用页面，且不会给出虚假“无影响”结论 |

## 2. 代表性仓库实测数据（`engineer-wiki` 自身）

测试环境：Ubuntu 24.04 (Linux x86_64) / Python 3.12 / SQLite 3.45.1，全仓运行 `python -m engineer_wiki_code_intel index`。

### 2.1 索引覆盖与性能

| 指标 | 实测值 |
|---|---|
| 索引文件数 | 136（Python 107 / TypeScript 19 / JavaScript 9 / C++ 1） |
| 提取符号数（类 / 函数 / 方法 / 常量） | 1,802 |
| 文件导入边（总计 / 仓内解析） | 1,662 / 809（其余为标准库与第三方依赖，显式标记 `unresolved`） |
| 调用边（总计 / 仓内解析） | 15,291 / 4,692（其余为标准库、第三方库或动态属性调用，显式标记 `unresolved`） |
| 模块依赖边 | 4 |
| 发现候选概念 | 7（全部附带绑定 Revision 的源码行级 Evidence） |
| 总索引耗时 | **1.93 s**（解析 `1734 ms` + 概念发现 `14.5 ms` + SQLite 写入 `184 ms`） |
| SQLite 派生库大小 | **9.62 MiB**（10,088,448 bytes） |

### 2.2 查询、跨文件追踪与影响传播耗时

| 场景 | 实测耗时 | 结果摘要 |
|---|---|---|
| `find_symbol("import_initial")` | **2.99 ms** | 精确命中 `SnapshotService.import_initial` 及行范围 Locator |
| `trace_call_chain(SnapshotService.import_initial, depth=3)` | **23.32 ms** | 追踪 24 个符号、98 条边、**8 次跨文件调用跳数**，工具审计轨迹收集 119 条已验证 Locator |
| `analyze_changed_files_impact(["apps/web/backend/engineer_wiki_web/paths.py"])` | **72.77 ms** | 定位 12 个直接符号，沿调用图传播 235 个调用方，映射 2 个候选概念 |

## 3. Issue #14 验收标准对照

- [x] **多维关系与来源版本绑定**：从真实源码生成 File / Symbol / Call / Module 关系，每条节点与边携带 `source_id`、`revision` 与精确行范围 `locator`。
- [x] **概念发现与证据绑定**：核心概念关联到具体源码 Evidence；无符号可验证的模块显式标记 `unknown`。
- [x] **跨文件工具追踪与留痕**：`CodeInvestigationSession.trace_call_chain` 完成真实跨文件调用链追踪，并输出完整可复核 `investigation_report`。
- [x] **双图独立建模**：Code Graph 独立存储于 `code_graph.sqlite3`，不侵入现有 Wiki `Knowledge Graph` 与 RunStore `v15`。
- [x] **保守变更影响分析**：支持从变更文件/Git Diff 映射到符号、调用方、概念与 Wiki 页面；无法映射的部分显式标记 `unknown`。
- [x] **基于实测数据的技术选型**：SQLite 已证明足以支撑万级边规模的毫秒级查询，无需引入重型图数据库。

## 4. 已知限制与后续演进建议

1. **C/C++ 与复杂 TS 解析**：当前 PoC 对 C/C++ 与 TS/JS 采用保守正则/块结构提取，无法处理复杂宏展开、条件编译、重载决议与 TypeScript 类型推导；后续若纳入大型 C/C++ 仓库，应按实测需求评估可选的 `tree-sitter` 或 `clangd` / `compile_commands.json` 适配器。
2. **动态派发与依赖注入**：Python 动态属性调用、FastAPI `Depends` 与回调注册在静态调用图中显式保持 `unresolved`，避免误报错误调用链。
3. **增量更新**：当前全量重建在 136 文件仓库耗时 `< 2s`；当仓库规模扩大至数千文件时，可结合 Git Diff 做按文件增量替换，并定期做全量校验。
4. **ACP / DeepQuery 集成**：后续可将 `CodeInvestigationSession` 暴露为受控只读工具（与现有 `raw.read` 授权边界绑定），接入 `wiki-deepquery` Worker。
