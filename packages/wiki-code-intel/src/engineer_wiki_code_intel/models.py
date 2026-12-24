"""Data models for the Engineer Wiki Code Intelligence PoC (Issue #14).

Code Graph entities are strictly separate from Knowledge Graph Wiki pages.
Cross-graph links are always represented via immutable source revision + locator
Evidence references.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal
from urllib.parse import quote_from_bytes

AdapterKind = Literal["git", "filesystem"]
ResolutionStatus = Literal["resolved", "unresolved"]
EvidenceStatus = Literal["verified", "unknown"]


@dataclass(frozen=True)
class SourceRevision:
    source_id: str
    adapter: AdapterKind
    revision: str
    root_path: str
    is_dirty: bool = False

    def format_locator(self, rel_path: str, start_line: int, end_line: int) -> str:
        prefix = "git.line_range" if self.adapter == "git" else "filesystem.line_range"
        # Canonical RFC 3986 encoding matches wiki-lint validate.py Locator rules.
        encoded = quote_from_bytes(rel_path.encode("utf-8"), safe="/-._~")
        return f"{prefix}({encoded}#L{start_line}-L{end_line})"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FileNode:
    file_path: str
    module_name: str
    language: str
    file_sha256: str
    line_count: int
    revision: str
    source_id: str
    docstring: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class SymbolNode:
    symbol_id: str
    name: str
    qualified_name: str
    kind: str  # module | class | function | method | constant
    file_path: str
    module_name: str
    start_line: int
    end_line: int
    signature: str
    docstring: str
    source_id: str
    revision: str
    locator: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FileEdge:
    source_file: str
    target_file: str | None
    import_expr: str
    line_number: int
    resolution_status: ResolutionStatus
    source_id: str
    revision: str
    locator: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CallEdge:
    caller_symbol_id: str
    callee_symbol_id: str | None
    callee_name: str
    file_path: str
    line_number: int
    resolution_status: ResolutionStatus
    source_id: str
    revision: str
    locator: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ModuleEdge:
    source_module: str
    target_module: str
    weight: int
    source_id: str
    revision: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConceptEvidence:
    source_id: str
    revision: str
    file_path: str
    locator: str
    symbol_id: str | None = None
    excerpt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ConceptCandidate:
    concept_id: str
    name: str
    summary: str
    modules: tuple[str, ...]
    symbol_ids: tuple[str, ...]
    evidence: tuple[ConceptEvidence, ...]
    status: EvidenceStatus
    rationale: str
    limitations: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "concept_id": self.concept_id,
            "name": self.name,
            "summary": self.summary,
            "modules": list(self.modules),
            "symbol_ids": list(self.symbol_ids),
            "evidence": [item.to_dict() for item in self.evidence],
            "status": self.status,
            "rationale": self.rationale,
            "limitations": self.limitations,
        }


@dataclass(frozen=True)
class ToolTraceEntry:
    step: int
    tool_name: str
    arguments: dict[str, Any]
    revision: str
    result_summary: str
    evidence_locators: tuple[str, ...] = field(default_factory=tuple)
    unresolved_notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "step": self.step,
            "tool_name": self.tool_name,
            "arguments": self.arguments,
            "revision": self.revision,
            "result_summary": self.result_summary,
            "evidence_locators": list(self.evidence_locators),
            "unresolved_notes": list(self.unresolved_notes),
        }
