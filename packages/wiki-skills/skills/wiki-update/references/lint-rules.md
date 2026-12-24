# Evidence 与候选快照检查规则

## Evidence

在重要陈述附近检查 Markdown 脚注。最小格式为：

```text
source=<source-id-or-stable-location>; revision=<immutable-revision>; locator=<adapter-locator>[; kind=<short-token>]
```

- `source`、`revision`、`locator` 各出现一次。`kind` 是可选的单个分类 token，例如 `implementation`、`design-intent` 或 `test-result`。`document.block(...)` Locator 必须额外包含 `file_sha256` 和 `parser_version`，且各出现一次。字段值中不得出现未转义的分号。
- Source ID 必须能在工作区根目录的 `sources.yaml` 中解析到唯一来源。一次性单来源任务若没有登记文件，`source` 应使用可唯一识别来源的稳定 POSIX 相对路径，并进行百分号编码。
- Git Revision 使用完整 commit SHA，Filesystem Revision 使用 `sha256:<inventory-digest>`。引用可以绑定实际使用的历史版本。无法重新读取历史版本时，记录为未验证。
- 行范围使用 `git.line_range(<repo-relative-path>#L<start>-L<end>)` 或 `filesystem.line_range(<source-relative-path>#L<start>-L<end>)`；单行也允许简写为 `#L<line>`（等价于 `#L<line>-L<line>`）。行号从 1 开始，起止行均包含在范围内。
- Git 和 filesystem 来源中的 DOCX 均使用 `document.block(<source-relative-path>#<block-locator>)`，Revision 仍采用来源 Adapter 对应的格式。DOCX 段落示例：`document.block(specs/power.docx#paragraph:12)`；表格单元格示例：`document.block(specs/power.docx#table:2/row:3/cell:1)`；页眉 / 页脚示例：`document.block(specs/power.docx#section:1/header/paragraph:1)`。
- 文档 Evidence 还必须包含 `file_sha256=<64 位小写 SHA-256>` 和 `parser_version=<版本>`，分别绑定原始文档字节和解析器版本。普通源码 / 文本 Evidence 不要求这两个字段。
- Locator 的文件路径相对于来源根目录，使用下文的 POSIX 路径编码规则。路径中的 `#` 必须百分号编码；行范围语法 `#L` 和文档 block Locator 分隔符保留原样。逐条核对引用是否支持紧邻的陈述。

## 候选快照

分别从变更前的基线和冻结后的候选读取完整发布范围，为两者使用相同的清单算法。

1. 枚举发布根目录内的普通文件，包括未跟踪文件和隐藏文件。Git 自身的 `.git` 元数据不计入清单，其他排除项须明确记录。空目录不参与。遇到无法读取的文件、特殊文件、无法完整枚举的目录或无法用 UTF-8 表示的路径时，标记快照未验证。不得跟随符号链接、junction 或重解析点。
2. 对每个文件的原始字节计算小写 SHA-256。文件路径使用相对于发布根目录的 POSIX 路径，保留 `/` 和 RFC 3986 非保留字符（ASCII 字母、数字、`-`、`.`、`_`、`~`）。其余 UTF-8 字节使用大写 `%HH` 编码。拒绝绝对路径及 `.`、`..` 路径段。
3. 每条清单记录序列化为 `<encoded-path>\t<lowercase-file-sha256>\n`，其中分隔符为真正的制表符和 LF。按编码后路径的 UTF-8 字节升序排序，将记录拼接为无 BOM 的 UTF-8 字节并计算 SHA-256。两个快照 ID 均使用 `sha256:<inventory-digest>` 格式。

将 `base_snapshot` 和 `candidate_snapshot` 写入检查报告。确定性检查和 AI Review 从同一冻结候选读取，阶段结束时重新核对两个摘要。任一摘要变化时，重新冻结候选并重新检查。没有稳定快照或无法确认清单完整时，报告已完成的检查和限制，标记快照未验证。

## 确定性检查器

从当前 Skill 目录执行 `scripts/validate.py`（仓库内规范路径为 `packages/wiki-skills/skills/wiki-lint/scripts/validate.py`），不依赖第三方 Python 包：

```bash
python scripts/validate.py <candidate-wiki-root> --json
python scripts/validate.py <candidate-wiki-root> --base <base-wiki-root> --json
```

- 退出码 `0`：结构检查 PASS；`1`：发现结构 / 格式问题；`2`：快照无法完整计算，检查 BLOCKED。
- 检查器校验 Markdown UTF-8 可读性、行内链接和常见引用式链接定义的本地目标及标题锚点、脚注引用 / 定义、Evidence 字段 / Revision / Locator 语法，以及当前最小 `sources.yaml` block 格式。引用式链接按定义检查目标，也覆盖尚未引用的定义。HTML `href` 和复杂 Markdown 结构不在检查范围内。
- Snapshot 与 Filesystem Revision v1 使用相同的路径编码、编码后路径字节排序和 `<path> TAB <file-sha256> LF` 序列化。隐藏文件和未跟踪文件参与；仅排除 `.git` 元数据；空目录和文件元数据不参与。
- 符号链接、junction、reparse point、特殊文件、无法读取的文件、无法 UTF-8 编码的路径或不完整目录枚举会阻止 Snapshot 通过。检查结束时会重新计算基线和候选摘要，检测单次运行期间的变化；任一变化都会使结果 BLOCKED。
- `base_snapshot` 只有在提供 `--base` 时计算。检查器不会冻结目录；跨阶段审核仍必须使用只读候选副本或不可变归档。
- `evidence_content_status=NOT_CHECKED` 是有意的边界：脚本不访问 Raw，不验证历史 Revision 是否仍可读取，不验证 DOCX block Locator，也不判断 Evidence 是否支持陈述。上述内容必须由来源核验和 AI Review 完成。
- 当前 `sources.yaml` 解析器只支持本仓库定义的最小 block 结构（`schema_version: 1`、`sources:`、每项 `id/adapter/location/revision`）；不支持 YAML anchor、alias、flow collection 或任意 YAML 扩展。遇到不支持的语法会报错，不静默猜测。

检查器的自动化测试位于 `tests/test_wiki_lint_validator.py`，固定输入位于 `tests/fixtures/wiki-lint/`。CI 在 Ubuntu / Windows 和 Python 3.11 / 3.12 / 3.13 上运行。

