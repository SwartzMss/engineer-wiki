# 最小知识模型

Engineer LLM Wiki 只定义少量稳定概念。其余知识结构由 Agent 根据工程内容决定。

## 核心概念

| 概念 | 含义 | 约束 |
|---|---|---|
| Source | 一个原始资料来源 | 有稳定身份，可通过 Adapter 访问 |
| Revision | Source 的一个不可变版本 | 代码使用完整 commit；普通文件使用内容清单摘要 |
| Page | 一篇长期维护的 Markdown 知识页面 | 是 Wiki 的主要知识载体，不要求固定类型或 frontmatter |
| Evidence | 支撑某段知识的原始来源定位 | 就近写在页面中，包含 Source、Revision 和 Locator |

页面之间使用普通 Markdown 链接表达关系。关系不需要单独的实体文件。

## 不强制定义的概念

Module、Topic、Workflow、Interface、Concept、Decision、Entity、Claim 等可以作为页面标题、章节、术语或自然语言表达，但不是必须遵循的全局实体清单。

- 不要求每个模块、函数、接口或流程都生成页面。
- 不要求每个事实单独创建 Claim 文件。
- 不要求每条 Evidence 单独创建 YAML 文件。
- 不要求 Page-Source Map。更新时可以从页面内的 Evidence 引用反向定位；规模确实需要时再生成可重建索引。
- 不要求 Profile、固定页面类型或固定目录树。

## Wiki 工作区

推荐的最小布局：

```text
workspace/
├── AGENTS.md              # 可选：该 Wiki 的本地约定
├── sources.yaml           # 原始来源登记
└── wiki/
    ├── index.md           # 导航入口
    ├── overview.md        # 整体认知，可按需生成
    └── ...                # Agent 自主组织的知识页面
```

`index.md` 是推荐入口；`overview.md` 在整体概览有价值时创建。其他目录和页面由 Agent 根据内容决定。没有实际内容时，不创建空目录或占位页面。

## Source 登记

多来源或需要持续更新时，在工作区根目录维护简洁的 `sources.yaml`：

```yaml
schema_version: 1
sources:
  - id: product-code
    adapter: git
    location: ../product
    revision: <full-commit-sha>
  - id: design-docs
    adapter: filesystem
    location: ../design
    revision: sha256:<inventory-digest>
```

字段说明：

- `id`：稳定的来源标识。
- `adapter`：当前可用的来源访问方式，例如 `git` 或 `filesystem`。
- `location`：获授权的来源位置，不得包含凭据。
- `revision`：最近登记或本次分析使用的不可变版本。

`location` 相对 Wiki 工作区根目录解析。`id` 在该 Wiki 工作区内必须唯一且稳定。若 Evidence 使用 Source ID，必须能通过 `sources.yaml` 解析；不创建登记文件的一次性单来源任务，应在 Evidence 的 `source` 字段中直接写入足以唯一识别来源的稳定位置。

单一来源的简单临时任务可以直接在 Evidence 中记录来源，不必为了形式创建登记文件。历史 Revision 由页面 Evidence 引用保留，不要求在登记文件中复制完整历史。

## Evidence 写法

Evidence 应靠近它支持的陈述。推荐使用 Markdown 脚注，保持人类可读并便于检查：

```markdown
休眠入口由 `PowerManager::suspend()` 触发。[^ev-001]

[^ev-001]: source=product-code; revision=<full-commit-sha>; locator=git.line_range(src/power.cpp#L20-L48); kind=implementation
```

设计文档示例：

```markdown
该接口的设计目标是保证唤醒请求可重入。[^ev-002]

[^ev-002]: source=design-docs; revision=sha256:<inventory-digest>; locator=filesystem.line_range(power/design.md#L12-L27); kind=design-intent

DOCX 表格证据示例：

```markdown
电源管理要求包含 500 ms 的超时约束。[^ev-003]

[^ev-003]: source=design-docs; revision=sha256:<inventory-digest>; locator=document.block(power/design.docx#table:2/row:3/cell:1); file_sha256=<original-file-sha256>; parser_version=1.0.0; kind=design-intent
```
```

最小格式为：

```text
source=<source-id-or-stable-location>; revision=<immutable-revision>; locator=<adapter-locator>[; file_sha256=<sha256>][; parser_version=<version>][; kind=<short-token>]
```

- `source`、`revision` 和 `locator` 必须各出现一次；`kind` 可选，仅作分类 token，不是封闭枚举。 文档 Locator 必须同时记录原始文件 `file_sha256` 和 `parser_version`。
- 如果 `source` 是 ID，必须能在 `sources.yaml` 中找到；没有登记文件时，`source` 必须是足以唯一识别来源的稳定位置。
- Git 行范围使用 `git.line_range(<repo-relative-path>#L<start>-L<end>)`；Filesystem 行范围使用 `filesystem.line_range(<source-relative-path>#L<start>-L<end>)`；单行也允许简写为 `#L<line>`（等价于 `#L<line>-L<line>`）。行号从 1 开始。
- DOCX 使用 `document.block(<source-relative-path>#<block-locator>)`；block locator 如 `paragraph:12`、`table:2/row:3/cell:1`。
- Locator 路径使用相对来源根目录的 POSIX 路径，并按[Filesystem Source 规则](filesystem-source.md)进行百分号编码；行范围分隔符 `#L` 保持原样。
- 字段以分号分隔；字段值不得包含未转义分号。若 `source` 使用位置而非 ID，该位置使用稳定的 POSIX 相对路径并进行百分号编码。`kind` 使用单个短 token，例如 `implementation`、`design-intent` 或 `test-result`。

要求：

- 引用必须能定位到精确 Source、不可变 Revision 和 Adapter 原生 Locator。
- Evidence 应支持其紧邻的陈述；不要在页面末尾堆砌无法对应具体内容的参考资料。
- 推断、假设、未知和来源冲突应在正文中明确说明。
- 不是每个普通解释句都需要独立脚注；重要工程事实、实现行为、设计约束和关键关系必须可追溯。

## 多来源知识

不同来源可能重复、互补或冲突。Agent 应自主判断如何综合，但必须保留事实边界：

- 代码证据说明指定 Revision 中实际观察到的实现。
- 设计文档说明其 Revision 中表达的设计意图或要求。
- 测试证据只说明对应测试及其配置实际验证的内容。
- 已有 Markdown 说明文档若被用户明确纳入 Raw Source，只能作为待核验资料；不能自动成为当前事实。
- 不能确认的结论标记为推断或未知；冲突应并列说明，不得静默选择。
