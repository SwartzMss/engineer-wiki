# 候选校验与审核

## 输入

- Wiki 工作区或候选 Diff。
- 本次变更目标和涉及的 Raw Sources（如适用）。
- 可用的 `sources.yaml` 和页面 Evidence。
- 如果需要人工批准，提供变更前的基线工作区和完整候选 Wiki 工作区；仅有不完整 Diff 时不能完成候选快照绑定。

缺少来源访问能力时，仍可检查页面结构和引用格式，但必须说明无法执行的来源核验。

## 默认候选校验

Ingest 和 Update 在交付前都会对完整候选 Wiki 根目录运行检查器。从当前独立 Skill 目录运行；每个需要候选校验的 Skill 都随附同一份 Validator：

```bash
python scripts/validate.py <candidate-wiki-root> --json
```

如果提供了变更前基线目录，再增加 `--base <base-wiki-root>`，让报告同时记录 `base_snapshot` 和 `candidate_snapshot`。脚本要求 Python 3.10+，只使用标准库，以只读方式检查候选文件。

退出码和报告解释：

- `0`：确定性结构检查通过；不代表 Evidence 内容或语义已验证。
- `1`：发现结构 / 格式问题，必须逐项处理。
- `2`：无法完整枚举或计算快照，结果为 BLOCKED。
- `evidence_content_status=NOT_CHECKED`：脚本只校验 Evidence 语法和 Locator 格式，不会重新打开 Raw 历史版本，也不会判断证据是否支持陈述。

脚本缺失或无法运行时，明确报告确定性检查未执行；不得把 Agent 手工阅读规则描述成自动化检查通过。脚本支持 `sources.yaml` 当前定义的最小 block 格式；不支持 YAML anchor、alias、flow collection 等高级语法，遇到时会报告错误，不猜测解析。

根据退出码和 JSON 报告确定性状态。有问题时修正候选后重跑。仍有问题、检查阻塞或无法运行时，交付候选 Diff 和具体问题，并标为待处理。只有退出码 `0` 才能报告确定性检查通过。

## 进入人工批准时

按[候选快照规则](lint-rules.md#候选快照)保留基线并冻结完整候选。重新执行确定性检查时传入冻结的候选和 `--base <base-wiki-root>`。清单须覆盖完整发布范围，包括未跟踪文件和隐藏文件。普通 Git Diff 无法代替候选快照。

随后进行来源核验与语义审核：

1. Markdown 文件可读取，内部链接和索引链接有效。
2. 空 Markdown 文件由脚本报告为 Warning；占位页面、重复页面和知识组织质量由 AI Review 判断，不能伪装成确定性检查。
3. 重要结论附近有 Evidence 引用；脚本检查脚注引用 / 定义完整性和 Evidence 字段格式，是否应有 Evidence 以及 Evidence 是否支持陈述由 AI Review 判断。
4. 按[Evidence 规则](lint-rules.md#evidence)核对脚注。每条 Evidence 都应解析到唯一 Source、不可变 Revision 和精确 Locator。
5. Locator 格式符合对应 Adapter 约定；DOCX 使用 `document.block(path#block-locator)`，并检查 `file_sha256` 与 `parser_version`；有能力时运行 `engineer-wiki-document parse <file>`，确认原始 SHA-256、解析器版本和 block Locator 均匹配。旧版 .doc、.pdf 的历史引用，以及 CLI 不可用或解析失败的引用，标记未验证，不得判为 PASS。若命令不在 PATH，使用已安装该包的 Python 环境执行 `-m engineer_wiki_document parse <file>`。
6. 来源版本、页面 Evidence 和 `sources.yaml` 登记之间没有明显不一致；页面 Evidence 可以引用其实际使用的历史 Revision，但不得被误报为当前版本证据。
7. 不把当前代码、设计意图、测试结果和其他说明资料混为同一种证据。
8. 没有明显秘密、凭据、Token 或不必要的敏感内容。

确定性检查和 AI Review 都必须从同一不可变候选快照读取。阶段结束时重新计算摘要，确认快照仍与记录一致；仅对可写工作目录前后计算摘要不足以证明审查期间内容未变化。

如果确定性检查发现结构错误，列出具体文件和位置，不进入语义 PASS 结论。

如果无法提供稳定、不可变的候选快照，或无法完整枚举发布范围并计算摘要，仍可报告已完成的结构 / 语义检查，但必须标记候选快照未验证，不得建议进入人工批准。

### AI Review

对同一份冻结候选快照执行只读语义审核。审核者应：

- 将生成内容视为待验证假设。
- 重新打开重要结论对应的原始来源，而不是只读生成者摘要。
- 检查事实、范围和措辞是否得到 Evidence 支持。
- 检查系统主线、关键模块、接口、流程和重要异常是否存在明显遗漏。
- 检查代码、设计、测试和历史资料之间的冲突是否被正确保留。
- 检查是否把局部结论泛化到未检查的平台、配置或版本。
- 检查页面之间是否重复、矛盾或互相引用错误。
- 提出有证据和定位的具体修正建议。
- 确认本阶段审核的仍是确定性检查记录的同一 `candidate_snapshot` 和 `base_snapshot`；结束时重新计算候选摘要。任何变化都会使本次 Review 无效。

如果当前环境无法提供独立上下文，明确记录 `independent_review: not_run`。同一 Agent 的自我检查不能冒充独立 Review。

## 输出

简洁报告包含：

- 确定性检查：PASS / ISSUES / BLOCKED。
- AI Review：PASS / REVISE / NOT_RUN。
- `base_snapshot` 和 `candidate_snapshot`；无法计算时明确标记未验证。
- 候选快照是否在整个 Lint 过程中保持不变，以及是否具备进入人工批准的条件。
- 发现的问题、严重程度、文件位置和对应来源证据。
- 未检查范围及能力限制。
- 建议的下一步。

只有确定性检查通过、AI Review 实际完成并通过，且候选快照完整有效并保持不变，才建议进入人工批准。

## 权限

只读检查。不修改候选，不批准、不提交、不推送、不合并、不发布。
