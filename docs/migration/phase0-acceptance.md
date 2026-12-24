# Phase 0 跨仓库验收

> **[历史迁移归档 — 已完成]** 本文记录早期三仓合并至 Monorepo 期间的迁移步骤与基线验收，仅供历史追溯；当前最新部署与架构请以根 `README.md`、`docs/architecture.md` 及 `docs/deployment.md` 为准。

## 目标

在三个旧仓库仍保持独立的情况下，用 Monorepo 中同一份共享样例验证 Wiki Validator、Markdown Web 读取、Parser CLI / Python API、Web DeepQuery Evidence 和旧版 TRAE Skill 发现行为。这里是迁移前基线，不代表业务代码已经迁入 Monorepo。

## 固定源码基线

CI 使用明确的 commit SHA，避免旧仓库 main 漂移导致同一验收输入得到不同结果。

| 能力 | 仓库 | 固定 Commit | 用途 |
|---|---|---|---|
| Wiki Skills / Validator | engineer-llm-wiki | `9a173af197667b15f0102820ce2bcc401db3f773` | Wiki Validator、旧版 Skill 文件 |
| Skill CLI Parser | engineer-wiki-document | `994437c9cd9a736594b657390c719bb47a0e0a13` | 复现 Skill 文档中未固定版本的安装方式 |
| Web Worker Parser | engineer-wiki-document | `409cef298a7cc57cff9540b656d1d41ba82a4961` | Web `pyproject.toml` 当前固定依赖 |
| Web | engineer-wiki-web | `db920ade6d6f0f0e7484632dfcb98de7d002b074` | Reader / Search / Graph / DeepQuery Worker / Skill Discovery |

两个 Parser Commit 的解析实现文件 SHA 相同；CI 仍分别检出，以验证当前 Skill CLI 与 Web Worker 的实际版本边界，而不是假设它们必然一致。

## 自动化验收

GitHub Actions 在 Ubuntu 和 Windows、Python 3.11 执行：

1. 运行三个旧仓库的现有测试套件（Wiki unittest、Document Parser pytest、Web backend pytest）。
2. 用旧版 Wiki Validator 检查共享 Wiki fixture，要求结构状态为 `PASS`、两条 Evidence 语法通过，同时明确断言 `evidence_content_status=NOT_CHECKED`。结构 PASS 不代表历史 Raw 内容已被重新读取或语义支持关系已验证。
3. 将同一 Wiki / Raw fixture 交给旧 Web Reader、Search 和 Graph；验证两页可读、人工维护备注仍在、全文搜索能定位 DOCX 相关结论、显式 Markdown 页面链接进入 Graph。
4. 分别用 Skill CLI 与 Web Worker Python API 解析同一 DOCX，比较完整 JSON 输出、原始 SHA-256、Parser 版本、段落 / 表格 / 页眉 Locator。
5. 使用旧 Web DeepQuery 的真实 Raw Catalog、按需物化和 `verify_deepquery_citations`，验证 DOCX 的四条 Evidence Locator、原始文件 SHA-256 和 Parser 版本。
6. 将旧版 `wiki-query` / `wiki-deepquery` Skill 安装到临时 TRAE 用户目录，检查发现、双目录版本冲突和文件升级后的 Fingerprint 变化。

CI 结果只证明 Skill 文件可发现、版本冲突可检测；ACP 没有提供可移植的 Skill 已加载状态查询接口，因此不会声称 Agent 已加载或真实执行过 Skill。实时 ACP 调用仍需在受支持的 TRAE 环境单独验收。

## 本地重跑

在 Monorepo 根目录执行，先将三个旧仓库检出到 `.baseline/` 下方表格所示目录。Parser Worker 版本先安装到当前 Python 环境，Skill CLI 版本安装到独立 target，避免两个版本互相覆盖：

```bash
python -m pip install -e .baseline/engineer-wiki-document-worker
python -m pip install --target .baseline/parser-skill .baseline/engineer-wiki-document-skill
python -m pip install -e ".baseline/engineer-wiki-web[dev]"
python -m unittest discover -s .baseline/engineer-llm-wiki/tests -v
python -m pytest -q .baseline/engineer-wiki-document-worker/tests
python -m pytest -q .baseline/engineer-wiki-web/backend/tests
python -m pytest -q tests/integration/test_phase0_acceptance.py -v
```

集成测试通过子进程调用 Skill CLI，并将 `.baseline/parser-skill` 放在该子进程的 `PYTHONPATH` 前端；当前测试进程则使用 Web 所固定的 Worker Parser 版本。

## 当前验收边界

- 已覆盖：固定输入、Revision、Wiki 结构、Web Reader / Search / Graph、Parser CLI / API 一致性、DeepQuery Evidence 验证、旧 Skill 发现 / 冲突 / Fingerprint 更新。
- 未覆盖：真实 TRAE ACP 对话中的 Skill 加载与模型调用；这需要实际 Agent Runtime，不能用文件存在或静态检查替代。
- 未覆盖：现有 Web SQLite schema v6 和实例配置迁移的实际备份 / 恢复演练；该项应在 Phase 1 部署迁移时执行。
