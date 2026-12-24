"""Evidence-grounded Concept Discovery over a CodeGraphSnapshot (Issue #14 PoC).

Design rules from Issue #14:
- Concepts are candidate architectural groupings derived deterministically from
  directory/module layout, file/class docstrings, and call-graph hub symbols.
- Every concept MUST carry concrete line-range Evidence anchored to the exact
  indexed SourceRevision.
- If a module has no verifiable symbols or documentation evidence, the concept
  is explicitly tagged `status="unknown"` with limitations rather than invented.
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict

from .analyzer import CodeGraphSnapshot
from .models import ConceptCandidate, ConceptEvidence, FileNode, SymbolNode


def _slugify(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", value.lower()).strip("-")
    return slug or "root"


def _human_title(module_name: str) -> str:
    parts = [p for p in re.split(r"[/_\-]+", module_name) if p]
    return " ".join(part.capitalize() for part in parts) or "Root Module"


def discover_concepts(snapshot: CodeGraphSnapshot) -> tuple[ConceptCandidate, ...]:
    """Propose evidence-backed architectural concepts from a CodeGraphSnapshot."""
    rev = snapshot.source_revision
    files_by_module: dict[str, list[FileNode]] = defaultdict(list)
    symbols_by_module: dict[str, list[SymbolNode]] = defaultdict(list)
    in_degree: Counter[str] = Counter()
    out_degree: Counter[str] = Counter()

    for f in snapshot.files:
        files_by_module[f.module_name].append(f)
    for s in snapshot.symbols:
        symbols_by_module[s.module_name].append(s)
    for edge in snapshot.call_edges:
        out_degree[edge.caller_symbol_id] += 1
        if edge.callee_symbol_id:
            in_degree[edge.callee_symbol_id] += 1

    concepts: list[ConceptCandidate] = []
    seen_concept_ids: set[str] = set()
    for mod in sorted(files_by_module):
        mod_files = sorted(files_by_module[mod], key=lambda item: item.file_path)
        mod_symbols = symbols_by_module.get(mod, [])
        # Rank symbols by architectural centrality (classes + high call-degree functions).
        ranked_symbols = sorted(
            mod_symbols,
            key=lambda s: (
                0 if s.kind == "class" else (1 if s.kind == "function" else 2),
                -(in_degree[s.symbol_id] + out_degree[s.symbol_id]),
                s.file_path,
                s.start_line,
            ),
        )
        key_symbols = ranked_symbols[:8]

        evidence: list[ConceptEvidence] = []
        for sym in key_symbols[:5]:
            excerpt = sym.docstring.splitlines()[0] if sym.docstring else sym.signature
            evidence.append(
                ConceptEvidence(
                    source_id=rev.source_id,
                    revision=rev.revision,
                    file_path=sym.file_path,
                    locator=sym.locator,
                    symbol_id=sym.symbol_id,
                    excerpt=excerpt[:160],
                )
            )

        doc_snippets = [f.docstring.splitlines()[0] for f in mod_files if f.docstring]
        if doc_snippets:
            summary = f"{doc_snippets[0]}（包含 {len(mod_files)} 个源码文件、{len(mod_symbols)} 个符号）"
        elif key_symbols:
            top_names = ", ".join(s.name for s in key_symbols[:4])
            summary = (
                f"源码模块 `{mod}`，核心符号包括 {top_names}"
                f"（共 {len(mod_files)} 个文件、{len(mod_symbols)} 个符号）"
            )
        else:
            summary = f"源码模块 `{mod}`（共 {len(mod_files)} 个文件，未提取到可验证符号定义）"

        if evidence:
            status = "verified"
            rationale = (
                f"由模块目录聚合与调用度排序提取；关联 {len(key_symbols)} 个代表性符号，"
                f"并附带 {len(evidence)} 条绑定 Revision `{rev.revision[:12]}` 的源码行级证据。"
            )
            limitations = (
                "静态提取仅覆盖可解析的语法定义与显式调用；动态派发、运行时配置或跨语言边界未自动推断。"
            )
        else:
            status = "unknown"
            rationale = "模块内未提取到受支持的类或函数符号，无法建立可验证的语义概念归属。"
            limitations = "当前 PoC 解析器未识别该模块中的符号或模块仅含非代码/宏定义，保持 unknown。"

        base_concept_id = f"concept:{_slugify(mod)}"
        concept_id = base_concept_id
        if concept_id in seen_concept_ids:
            import hashlib
            digest = hashlib.sha256(mod.encode("utf-8")).hexdigest()[:8]
            concept_id = f"{base_concept_id}-{digest}"
            suffix = 2
            while concept_id in seen_concept_ids:
                concept_id = f"{base_concept_id}-{digest}-{suffix}"
                suffix += 1
        seen_concept_ids.add(concept_id)

        concepts.append(
            ConceptCandidate(
                concept_id=concept_id,
                name=_human_title(mod),
                summary=summary,
                modules=(mod,),
                symbol_ids=tuple(s.symbol_id for s in key_symbols),
                evidence=tuple(evidence),
                status=status,
                rationale=rationale,
                limitations=limitations,
            )
        )

    return tuple(concepts)
