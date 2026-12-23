"""Engineer Wiki Code Intelligence PoC (Issue #14).

Lightweight, SQLite-backed Code Graph, Concept Discovery, auditable Agentic
DeepQuery investigation tools, and conservative change impact mapping.
"""

from .analyzer import (
    SUPPORTED_EXTENSIONS,
    CodeGraphSnapshot,
    extract_code_graph,
    extract_code_graph_from_blobs,
)
from .concepts import discover_concepts
from .impact import analyze_changed_files_impact, git_changed_files
from .investigation import CodeInvestigationSession
from .models import (
    CallEdge,
    ConceptCandidate,
    ConceptEvidence,
    FileEdge,
    FileNode,
    ModuleEdge,
    SourceRevision,
    SymbolNode,
    ToolTraceEntry,
)
from .revision import compute_filesystem_revision, resolve_source_revision
from .store import CodeGraphStore

__all__ = [
    "CallEdge",
    "CodeGraphSnapshot",
    "CodeGraphStore",
    "CodeInvestigationSession",
    "ConceptCandidate",
    "ConceptEvidence",
    "FileEdge",
    "FileNode",
    "ModuleEdge",
    "SUPPORTED_EXTENSIONS",
    "SourceRevision",
    "SymbolNode",
    "ToolTraceEntry",
    "analyze_changed_files_impact",
    "compute_filesystem_revision",
    "discover_concepts",
    "extract_code_graph",
    "extract_code_graph_from_blobs",
    "git_changed_files",
    "resolve_source_revision",
]
