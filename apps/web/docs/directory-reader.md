# Markdown Wiki 目录接入

Web 只消费管理员显式配置的 Markdown 目录。无需 Git、Skill、Registry、Source Manifest、Claim / Evidence 文件或专用 Wiki Schema。

## 配置

所有配置集中在 Web 仓库根目录的 config.yaml：

```yaml
schema_version: 1
workspace_root: ../..
knowledge_bases:
  - knowledge_base_id: project
    display_name: 项目工程知识库
    path: knowledge/project-wiki/wiki
```

- workspace_root 相对于 Web 项目根目录解析，也可以是绝对路径；它是 Web 允许读取的工作区边界。
- knowledge_bases[].path 相对于 workspace_root，指向最终 Markdown Wiki 目录。
- 可以配置多个互相独立的知识库。
- 默认配置指向仓库内的 examples/wiki。

接入 Engineer LLM Wiki 时，将路径指向其最终 Wiki Markdown 目录，例如 knowledge/project-wiki/wiki。不要将源码仓库根目录、Skill 仓库或包含凭据和未授权资料的工作区交给 Web。

## 页面约定

最小 Wiki 只需要 Markdown 文件：

```text
wiki/
├── index.md
├── architecture/
│   ├── overview.md
│   └── startup.md
└── modules/
    ├── power.md
    └── network.md
```

- 递归读取 UTF-8 Markdown（扩展名 .md，大小写不敏感）。
- 不要求 Frontmatter、页面 ID、页面类型、审核状态或固定目录结构。Reader 不解析 YAML Frontmatter；如果仍保留旧 Frontmatter，它会作为 Markdown 内容显示。
- 页面标题优先取正文第一个一级标题（# Title）；没有一级标题时使用文件名。
- 页面 ID 由 Wiki 根目录相对路径的 SHA-256 派生。同一路径内容修改时 ID 保持不变；移动或重命名文件会产生新 ID。
- 页面之间使用普通相对 Markdown 链接。Graph 只展示这些显式链接。
- Raw Source、Revision、Locator、代码位置和外部资料链接可以写在正文、表格或脚注中。Web 将其作为普通 Markdown 内容呈现，不解析专有字段、不访问原始来源，也不证明来源当前仍然有效。
- 非 Markdown 文件不会成为页面、搜索结果或图谱节点；Reader 仅为 Markdown 图片引用提供独立的只读资源接口。
- 图片路径相对于当前 Markdown 页面解析，也支持以斜杠开头的 Wiki 根相对路径；只允许 PNG、JPEG、GIF、WebP、AVIF、BMP，单文件最大 10 MiB。拒绝远程 URL、SVG、符号链接、重解析点、挂载点、隐藏目录和 Wiki 根目录之外的路径。
- 图片资源接口绑定可见页面 ID 和当前 Markdown 快照，响应设置 nosniff、no-store 和 same-origin 资源策略。图片二进制不进入页面搜索索引，也不改变 Markdown snapshot_id。
- Mermaid 围栏代码块在浏览器端渲染。采用 strict 安全级别，禁用 HTML 标签、图表指令和图内链接，并清理生成的 SVG；解析失败时保留原始代码。普通代码块仍按代码显示。

## 隐藏与安全规则

- 隐藏目录、点开头条目、_meta、AGENTS.md、CLAUDE.md、GEMINI.md 等内部指令文件不会作为 Wiki 页面读取。
- 根级 log.md 作为生产端维护日志排除；子目录中的 log.md 可以是普通页面。
- 不读取符号链接、Windows 重解析点或工作区内部挂载点；拒绝路径穿越和不安全、不可移植的文件名。
- 单页最大 2 MiB，单次快照 Markdown 总量最大 64 MiB，目录条目最多 50,000，Markdown 文件最多 10,000。达到总量限制会拒绝快照，避免误报完整结果。
- 读取失败或非 UTF-8 页面会产生警告，不会被当作成功读取的知识页面。
- 管理员负责选择授权且可供消费的最终目录。Web 不负责识别生产端草稿，也不执行发布审核。

## 快照与缓存

正式知识库接入（Web 引导初始化或 Initial Import）后，Web Reader / Search / Graph / Query 统一读取 Artifact Store 中由 `knowledge_base_heads.current_snapshot_id` 指向的**不可变 Published Snapshot**，而不再直接读取外部可变 Wiki 目录。修改外部目录中的 Markdown 不会自动改变线上版本，必须通过显式 Re-import 或 Production Job 生成 Candidate，经审核与发布后原子切换 Head。

`snapshot_id` 采用 `wiki-inventory-v1`（`sha256:<inventory-digest>`）内容清单摘要。Reader 内部仍保留进程内文件级 LRU 缓存（最多 64 MiB / 10,000 条记录）用于加速读取；显式刷新及 ACP Worker 会校验不可变快照字节。Search 索引和 Chat 查询视图均为派生数据，不写入 Wiki 目录。

## Chat

Query Worker 从固定 Reader 快照中生成临时只读 Markdown 查询视图，并附带 .wiki-query-index.json 导航索引。Agent 按需搜索和读取页面；最终回答只引用实际读取过的页面 ID。Web 将引用绑定回当前 snapshot_id，并拒绝不存在或有歧义的页面引用。

Wiki 快照变化后，旧 Chat 仅供查看，继续追问需要新建会话。更多信息见 [TRAE ACP 问答](query-worker.md)。
