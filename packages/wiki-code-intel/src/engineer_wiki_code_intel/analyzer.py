"""Multi-language static Code Graph extractor (zero external dependencies).

Supported languages in PoC:
- Python (.py): full stdlib `ast` extraction for imports, classes, functions,
  methods, module constants, and intra/cross-file call resolution.
- TypeScript / JavaScript (.ts, .tsx, .js, .jsx, .mjs): structural extraction
  of imports, exported/top-level classes and functions, and call sites.
- C / C++ (.c, .h, .cc, .cpp, .cxx, .hpp): structural extraction of #include,
  classes/structs, free functions / methods, constexpr constants, and call sites.

Every extracted entity carries explicit source_id, revision, and line-range
locator. Unresolvable dynamic calls or external targets are preserved with
`resolution_status="unresolved"` rather than guessed.
"""

from __future__ import annotations

import ast
import posixpath
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from .models import CallEdge, FileEdge, FileNode, ModuleEdge, SourceRevision, SymbolNode
from .revision import iter_safe_files, resolve_source_revision, sha256_bytes

SUPPORTED_EXTENSIONS = frozenset(
    {
        ".py",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".cxx",
        ".hpp",
    }
)

_LANGUAGE_BY_EXT = {
    ".py": "python",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".c": "c",
    ".h": "cpp",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hpp": "cpp",
}

_TS_KEYWORDS = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "return",
        "typeof",
        "new",
        "super",
        "await",
        "function",
        "class",
    }
)
_CPP_KEYWORDS = frozenset(
    {
        "if",
        "for",
        "while",
        "switch",
        "catch",
        "return",
        "sizeof",
        "alignof",
        "static_cast",
        "dynamic_cast",
        "reinterpret_cast",
        "const_cast",
        "decltype",
        "noexcept",
    }
)


@dataclass(frozen=True)
class CodeGraphSnapshot:
    source_revision: SourceRevision
    files: tuple[FileNode, ...]
    symbols: tuple[SymbolNode, ...]
    file_edges: tuple[FileEdge, ...]
    call_edges: tuple[CallEdge, ...]
    module_edges: tuple[ModuleEdge, ...]


def _module_name_for_path(rel_path: str) -> str:
    parts = Path(rel_path).parts
    if len(parts) == 1:
        return Path(rel_path).stem
    # Group up to two meaningful directory segments (skip generic 'src'/'backend' wrappers when deeper).
    dir_parts = list(parts[:-1])
    if len(dir_parts) >= 3 and dir_parts[0] in {"packages", "apps"}:
        return "/".join(dir_parts[:2])
    if len(dir_parts) >= 2:
        return "/".join(dir_parts[:2])
    return dir_parts[0]


def _python_module_key(rel_path: str) -> str:
    p = rel_path[:-3] if rel_path.endswith(".py") else rel_path
    if p.endswith("/__init__"):
        p = p[: -len("/__init__")]
    return p.replace("/", ".")


def _build_python_module_index(py_files: list[str]) -> dict[str, str]:
    """Map full and suffix Python dotted module names to repo-relative file paths."""
    mapping: dict[str, str] = {}
    suffix_collisions: set[str] = set()
    for rel in py_files:
        full_mod = _python_module_key(rel)
        mapping[full_mod] = rel
        segments = full_mod.split(".")
        # Also index suffix paths starting after 'src' / 'backend' / package roots.
        for idx in range(1, len(segments)):
            suffix = ".".join(segments[idx:])
            if suffix in mapping and mapping[suffix] != rel:
                suffix_collisions.add(suffix)
            else:
                mapping[suffix] = rel
    for col in suffix_collisions:
        mapping.pop(col, None)
    return mapping


def _resolve_python_import(
    current_rel: str,
    module_name: str | None,
    level: int,
    py_index: dict[str, str],
    all_files_set: set[str],
) -> str | None:
    if level > 0:
        cur_dir = posixpath.dirname(current_rel)
        parts = [p for p in cur_dir.split("/") if p]
        # level=1 stays in current package dir; level=2 goes up one dir, etc.
        up = level - 1
        if up > len(parts):
            return None
        base_parts = parts[: len(parts) - up] if up > 0 else parts
        target_parts = base_parts + ([p for p in (module_name or "").split(".") if p])
        cand_file = "/".join(target_parts) + ".py"
        cand_pkg = "/".join(target_parts + ["__init__.py"])
        if cand_file in all_files_set:
            return cand_file
        if cand_pkg in all_files_set:
            return cand_pkg
        return None
    if not module_name:
        return None
    if module_name in py_index:
        return py_index[module_name]
    # Try parent package if importing a symbol from a module
    parts = module_name.split(".")
    while len(parts) > 1:
        parts.pop()
        cand = ".".join(parts)
        if cand in py_index:
            return py_index[cand]
    return None


def _extract_python_file(
    rel_path: str,
    text: str,
    file_sha: str,
    rev: SourceRevision,
    py_index: dict[str, str],
    all_files_set: set[str],
) -> tuple[FileNode, list[SymbolNode], list[FileEdge], list[tuple[str, str, int, dict[str, str]]]]:
    """Parse one Python file via stdlib AST.

    Returns (FileNode, symbols, file_edges, raw_calls) where each raw_call is:
    (caller_symbol_id, callee_expr, line_no, import_bindings_map).
    """
    lines = text.splitlines()
    mod_name = _module_name_for_path(rel_path)
    try:
        tree = ast.parse(text, filename=rel_path)
    except SyntaxError:
        node = FileNode(
            file_path=rel_path,
            module_name=mod_name,
            language="python",
            file_sha256=file_sha,
            line_count=len(lines),
            revision=rev.revision,
            source_id=rev.source_id,
            docstring="",
        )
        return node, [], [], []

    file_doc = (ast.get_docstring(tree) or "").strip()
    file_node = FileNode(
        file_path=rel_path,
        module_name=mod_name,
        language="python",
        file_sha256=file_sha,
        line_count=len(lines),
        revision=rev.revision,
        source_id=rev.source_id,
        docstring=file_doc[:400],
    )

    symbols: list[SymbolNode] = []
    file_edges: list[FileEdge] = []
    # local_alias -> (target_file, target_symbol_or_None)
    import_bindings: dict[str, str] = {}

    for stmt in ast.walk(tree):
        if isinstance(stmt, ast.Import):
            for alias in stmt.names:
                target = _resolve_python_import(rel_path, alias.name, 0, py_index, all_files_set)
                bound_name = alias.asname or alias.name.split(".")[0]
                if target:
                    import_bindings[bound_name] = f"{target}::*"
                file_edges.append(
                    FileEdge(
                        source_file=rel_path,
                        target_file=target,
                        import_expr=alias.name,
                        line_number=stmt.lineno,
                        resolution_status="resolved" if target else "unresolved",
                        source_id=rev.source_id,
                        revision=rev.revision,
                        locator=rev.format_locator(rel_path, stmt.lineno, stmt.lineno),
                    )
                )
        elif isinstance(stmt, ast.ImportFrom):
            base_target = _resolve_python_import(
                rel_path, stmt.module, stmt.level, py_index, all_files_set
            )
            for alias in stmt.names:
                if alias.name == "*":
                    continue
                # `from . import helper` / `from pkg import mod` may name a submodule:
                # prefer that file over the package `__init__.py` before falling back.
                sub_mod = f"{stmt.module}.{alias.name}" if stmt.module else alias.name
                sub_target = _resolve_python_import(
                    rel_path, sub_mod, stmt.level, py_index, all_files_set
                )
                if sub_target is not None and sub_target != base_target:
                    target = sub_target
                    binding = f"{sub_target}::*"
                else:
                    target = base_target
                    binding = f"{target}::{alias.name}" if target else None
                bound_name = alias.asname or alias.name
                if binding:
                    import_bindings[bound_name] = binding
                expr = ("." * stmt.level) + (stmt.module or "") + f":{alias.name}"
                file_edges.append(
                    FileEdge(
                        source_file=rel_path,
                        target_file=target,
                        import_expr=expr,
                        line_number=stmt.lineno,
                        resolution_status="resolved" if target else "unresolved",
                        source_id=rev.source_id,
                        revision=rev.revision,
                        locator=rev.format_locator(rel_path, stmt.lineno, stmt.lineno),
                    )
                )

    raw_calls: list[tuple[str, str, int, dict[str, str]]] = []

    def _call_name(call_node: ast.Call) -> str | None:
        func = call_node.func
        if isinstance(func, ast.Name):
            return func.id
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name):
                return f"{func.value.id}.{func.attr}"
            return func.attr
        return None

    def _collect_calls(body_nodes: list[ast.stmt], caller_id: str) -> None:
        for stmt in body_nodes:
            # Do not descend into nested class/function definitions when attributing calls.
            stack: list[ast.AST] = [stmt]
            while stack:
                cur = stack.pop()
                if cur is not stmt and isinstance(
                    cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                ):
                    continue
                if isinstance(cur, ast.Call):
                    cname = _call_name(cur)
                    if cname:
                        raw_calls.append((caller_id, cname, cur.lineno, import_bindings))
                stack.extend(ast.iter_child_nodes(cur))

    seen_symbol_ids: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            bases = [ast.unparse(b) for b in node.bases] if hasattr(ast, "unparse") else []
            sig = f"class {node.name}({', '.join(bases)})" if bases else f"class {node.name}"
            cls_id = _allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{node.name}", node.lineno)
            symbols.append(
                SymbolNode(
                    symbol_id=cls_id,
                    name=node.name,
                    qualified_name=node.name,
                    kind="class",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=node.lineno,
                    end_line=end_ln,
                    signature=sig,
                    docstring=(ast.get_docstring(node) or "").strip()[:300],
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, node.lineno, end_ln),
                )
            )
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    m_end = getattr(item, "end_lineno", item.lineno) or item.lineno
                    arg_names = [a.arg for a in item.args.args]
                    prefix = "async def" if isinstance(item, ast.AsyncFunctionDef) else "def"
                    m_sig = f"{prefix} {node.name}.{item.name}({', '.join(arg_names)})"
                    m_id = _allocate_symbol_id(
                        seen_symbol_ids, f"{rel_path}::{node.name}.{item.name}", item.lineno
                    )
                    symbols.append(
                        SymbolNode(
                            symbol_id=m_id,
                            name=item.name,
                            qualified_name=f"{node.name}.{item.name}",
                            kind="method",
                            file_path=rel_path,
                            module_name=mod_name,
                            start_line=item.lineno,
                            end_line=m_end,
                            signature=m_sig,
                            docstring=(ast.get_docstring(item) or "").strip()[:300],
                            source_id=rev.source_id,
                            revision=rev.revision,
                            locator=rev.format_locator(rel_path, item.lineno, m_end),
                        )
                    )
                    _collect_calls(item.body, m_id)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
            arg_names = [a.arg for a in node.args.args]
            prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
            sig = f"{prefix} {node.name}({', '.join(arg_names)})"
            fn_id = _allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{node.name}", node.lineno)
            symbols.append(
                SymbolNode(
                    symbol_id=fn_id,
                    name=node.name,
                    qualified_name=node.name,
                    kind="function",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=node.lineno,
                    end_line=end_ln,
                    signature=sig,
                    docstring=(ast.get_docstring(node) or "").strip()[:300],
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, node.lineno, end_ln),
                )
            )
            _collect_calls(node.body, fn_id)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id.isupper() and len(target.id) >= 3:
                    end_ln = getattr(node, "end_lineno", node.lineno) or node.lineno
                    c_id = _allocate_symbol_id(
                        seen_symbol_ids, f"{rel_path}::{target.id}", node.lineno
                    )
                    symbols.append(
                        SymbolNode(
                            symbol_id=c_id,
                            name=target.id,
                            qualified_name=target.id,
                            kind="constant",
                            file_path=rel_path,
                            module_name=mod_name,
                            start_line=node.lineno,
                            end_line=end_ln,
                            signature=target.id,
                            docstring="",
                            source_id=rev.source_id,
                            revision=rev.revision,
                            locator=rev.format_locator(rel_path, node.lineno, end_ln),
                        )
                    )

    return file_node, symbols, file_edges, raw_calls


def _strip_dot_slash(path: str) -> str:
    """Normalize backslashes and strip only leading './' segments without touching '.github' etc."""
    cleaned = path.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    return cleaned.lstrip("/")


def _allocate_symbol_id(seen: set[str], base_id: str, start_line: int) -> str:
    """Return a unique symbol_id within a file, preserving `base_id` when unambiguous."""
    if base_id not in seen:
        seen.add(base_id)
        return base_id
    candidate = f"{base_id}@L{start_line}"
    if candidate not in seen:
        seen.add(candidate)
        return candidate
    suffix = 2
    while f"{candidate}#{suffix}" in seen:
        suffix += 1
    unique = f"{candidate}#{suffix}"
    seen.add(unique)
    return unique


def _find_brace_block_end(lines: list[str], start_idx: int) -> int:
    depth = 0
    seen_open = False
    for idx in range(start_idx, len(lines)):
        line = lines[idx]
        for ch in line:
            if ch == "{":
                depth += 1
                seen_open = True
            elif ch == "}":
                depth -= 1
                if seen_open and depth <= 0:
                    return idx + 1
    return start_idx + 1


def _resolve_ts_import(current_rel: str, spec: str, all_files_set: set[str]) -> str | None:
    if not spec.startswith("."):
        return None
    cur_dir = posixpath.dirname(current_rel)
    joined = posixpath.normpath(posixpath.join(cur_dir, spec))
    candidates = [
        joined,
        f"{joined}.ts",
        f"{joined}.tsx",
        f"{joined}.js",
        f"{joined}.jsx",
        f"{joined}.mjs",
        f"{joined}/index.ts",
        f"{joined}/index.tsx",
        f"{joined}/index.js",
    ]
    for cand in candidates:
        if cand in all_files_set:
            return cand
    return None


def _extract_ts_js_file(
    rel_path: str,
    text: str,
    file_sha: str,
    rev: SourceRevision,
    all_files_set: set[str],
) -> tuple[FileNode, list[SymbolNode], list[FileEdge], list[tuple[str, str, int, dict[str, str]]]]:
    lines = text.splitlines()
    lang = _LANGUAGE_BY_EXT[Path(rel_path).suffix.lower()]
    mod_name = _module_name_for_path(rel_path)
    file_node = FileNode(
        file_path=rel_path,
        module_name=mod_name,
        language=lang,
        file_sha256=file_sha,
        line_count=len(lines),
        revision=rev.revision,
        source_id=rev.source_id,
        docstring="",
    )
    symbols: list[SymbolNode] = []
    file_edges: list[FileEdge] = []
    import_bindings: dict[str, str] = {}
    raw_calls: list[tuple[str, str, int, dict[str, str]]] = []

    imp_re = re.compile(r"""^\s*import\s+(?:(?P<clause>[^;]+?)\s+from\s+)?["'](?P<spec>[^"']+)["']""")
    fn_re = re.compile(
        r"""^\s*(?:export\s+(?:default\s+)?)?(?:async\s+)?function\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*\("""
    )
    arrow_re = re.compile(
        r"""^\s*(?:export\s+)?const\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>"""
    )
    cls_re = re.compile(
        r"""^\s*(?:export\s+(?:default\s+)?)?class\s+(?P<name>[A-Za-z_$][A-Za-z0-9_$]*)"""
    )
    call_re = re.compile(r"""\b([A-Za-z_$][A-Za-z0-9_$]*)\s*\(""")

    seen_symbol_ids: set[str] = set()
    for idx, line in enumerate(lines):
        lineno = idx + 1
        m_imp = imp_re.match(line)
        if m_imp:
            spec = m_imp.group("spec")
            target = _resolve_ts_import(rel_path, spec, all_files_set)
            clause = m_imp.group("clause") or ""
            if target and clause:
                for ident in re.findall(r"[A-Za-z_$][A-Za-z0-9_$]*", clause):
                    if ident not in {"type", "as", "default"}:
                        import_bindings[ident] = f"{target}::{ident}"
            file_edges.append(
                FileEdge(
                    source_file=rel_path,
                    target_file=target,
                    import_expr=spec,
                    line_number=lineno,
                    resolution_status="resolved" if target else "unresolved",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, lineno),
                )
            )
            continue

        m_cls = cls_re.match(line)
        if m_cls:
            name = m_cls.group("name")
            end_ln = _find_brace_block_end(lines, idx)
            symbols.append(
                SymbolNode(
                    symbol_id=_allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{name}", lineno),
                    name=name,
                    qualified_name=name,
                    kind="class",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=lineno,
                    end_line=end_ln,
                    signature=line.strip().rstrip("{").strip(),
                    docstring="",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, end_ln),
                )
            )
            continue

        m_fn = fn_re.match(line) or arrow_re.match(line)
        if m_fn:
            name = m_fn.group("name")
            end_ln = _find_brace_block_end(lines, idx)
            sym_id = _allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{name}", lineno)
            symbols.append(
                SymbolNode(
                    symbol_id=sym_id,
                    name=name,
                    qualified_name=name,
                    kind="function",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=lineno,
                    end_line=end_ln,
                    signature=line.strip().rstrip("{").strip(),
                    docstring="",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, end_ln),
                )
            )
            for body_idx in range(idx + 1, min(end_ln, len(lines))):
                for call_match in call_re.finditer(lines[body_idx]):
                    callee = call_match.group(1)
                    if callee not in _TS_KEYWORDS and callee != name:
                        raw_calls.append((sym_id, callee, body_idx + 1, import_bindings))

    return file_node, symbols, file_edges, raw_calls


def _extract_cpp_file(
    rel_path: str,
    text: str,
    file_sha: str,
    rev: SourceRevision,
    all_files_set: set[str],
) -> tuple[FileNode, list[SymbolNode], list[FileEdge], list[tuple[str, str, int, dict[str, str]]]]:
    lines = text.splitlines()
    lang = _LANGUAGE_BY_EXT[Path(rel_path).suffix.lower()]
    mod_name = _module_name_for_path(rel_path)
    file_node = FileNode(
        file_path=rel_path,
        module_name=mod_name,
        language=lang,
        file_sha256=file_sha,
        line_count=len(lines),
        revision=rev.revision,
        source_id=rev.source_id,
        docstring="",
    )
    symbols: list[SymbolNode] = []
    file_edges: list[FileEdge] = []
    raw_calls: list[tuple[str, str, int, dict[str, str]]] = []

    inc_re = re.compile(r'^\s*#\s*include\s*[<"]([^">]+)[">]')
    const_re = re.compile(r"^\s*(?:static\s+)?constexpr\s+[\w:<>&*\s]+?\b([A-Za-z_][A-Za-z0-9_]*)\s*=")
    cls_re = re.compile(r"^\s*(?:class|struct)\s+([A-Za-z_][A-Za-z0-9_]*)\b[^;]*\{?")
    fn_re = re.compile(
        r"^\s*(?:inline\s+|static\s+|virtual\s+|constexpr\s+)*[\w:<>&*\s]+?\b([A-Za-z_][A-Za-z0-9_:]*)\s*\([^;{}]*\)\s*(?:const\s*)?\{"
    )
    call_re = re.compile(r"(?:\b[A-Za-z_][A-Za-z0-9_]*\s*(?:\.|->)\s*)?([A-Za-z_][A-Za-z0-9_]*)\s*\(")

    seen_symbol_ids: set[str] = set()
    cur_dir = posixpath.dirname(rel_path)
    for idx, line in enumerate(lines):
        lineno = idx + 1
        m_inc = inc_re.match(line)
        if m_inc:
            inc = m_inc.group(1)
            rel_cand = posixpath.normpath(posixpath.join(cur_dir, inc))
            target = rel_cand if rel_cand in all_files_set else (inc if inc in all_files_set else None)
            file_edges.append(
                FileEdge(
                    source_file=rel_path,
                    target_file=target,
                    import_expr=inc,
                    line_number=lineno,
                    resolution_status="resolved" if target else "unresolved",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, lineno),
                )
            )
            continue

        m_const = const_re.match(line)
        if m_const:
            name = m_const.group(1)
            symbols.append(
                SymbolNode(
                    symbol_id=_allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{name}", lineno),
                    name=name,
                    qualified_name=name,
                    kind="constant",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=lineno,
                    end_line=lineno,
                    signature=line.strip().rstrip(";"),
                    docstring="",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, lineno),
                )
            )
            continue

        m_cls = cls_re.match(line)
        if m_cls and not line.strip().endswith(";"):
            name = m_cls.group(1)
            end_ln = _find_brace_block_end(lines, idx)
            symbols.append(
                SymbolNode(
                    symbol_id=_allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{name}", lineno),
                    name=name,
                    qualified_name=name,
                    kind="class",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=lineno,
                    end_line=end_ln,
                    signature=line.strip().rstrip("{").strip(),
                    docstring="",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, end_ln),
                )
            )
            continue

        m_fn = fn_re.match(line)
        if m_fn:
            name = m_fn.group(1)
            if name in _CPP_KEYWORDS:
                continue
            end_ln = _find_brace_block_end(lines, idx)
            sym_id = _allocate_symbol_id(seen_symbol_ids, f"{rel_path}::{name}", lineno)
            symbols.append(
                SymbolNode(
                    symbol_id=sym_id,
                    name=name.split("::")[-1],
                    qualified_name=name,
                    kind="function",
                    file_path=rel_path,
                    module_name=mod_name,
                    start_line=lineno,
                    end_line=end_ln,
                    signature=line.strip().rstrip("{").strip(),
                    docstring="",
                    source_id=rev.source_id,
                    revision=rev.revision,
                    locator=rev.format_locator(rel_path, lineno, end_ln),
                )
            )
            for body_idx in range(idx + 1, min(end_ln, len(lines))):
                for call_match in call_re.finditer(lines[body_idx]):
                    callee = call_match.group(1)
                    if callee not in _CPP_KEYWORDS and callee != name:
                        raw_calls.append((sym_id, callee, body_idx + 1, {}))

    return file_node, symbols, file_edges, raw_calls


def extract_code_graph_from_blobs(
    source_rev: SourceRevision,
    file_blobs: list[tuple[str, bytes]] | tuple[tuple[str, bytes], ...],
) -> CodeGraphSnapshot:
    """Extract File, Symbol, Call, and Module graphs from revision-pinned in-memory blobs."""
    normalized: list[tuple[str, bytes]] = sorted(
        (
            _strip_dot_slash(rel),
            raw,
        )
        for rel, raw in file_blobs
        if Path(rel).suffix.lower() in SUPPORTED_EXTENSIONS
    )
    all_rel_paths = [rel for rel, _ in normalized]
    all_files_set = set(all_rel_paths)
    py_index = _build_python_module_index([rel for rel in all_rel_paths if rel.endswith(".py")])

    files: list[FileNode] = []
    symbols: list[SymbolNode] = []
    file_edges: list[FileEdge] = []
    pending_calls: list[tuple[str, str, str, int, dict[str, str]]] = []

    for rel, raw_bytes in normalized:
        text = raw_bytes.decode("utf-8", errors="replace")
        file_sha = sha256_bytes(raw_bytes)
        ext = Path(rel).suffix.lower()
        if ext == ".py":
            fnode, syms, fedges, rcalls = _extract_python_file(
                rel, text, file_sha, source_rev, py_index, all_files_set
            )
        elif ext in {".ts", ".tsx", ".js", ".jsx", ".mjs"}:
            fnode, syms, fedges, rcalls = _extract_ts_js_file(
                rel, text, file_sha, source_rev, all_files_set
            )
        else:
            fnode, syms, fedges, rcalls = _extract_cpp_file(
                rel, text, file_sha, source_rev, all_files_set
            )
        files.append(fnode)
        symbols.extend(syms)
        file_edges.extend(fedges)
        for caller_id, callee_expr, lineno, bindings in rcalls:
            pending_calls.append((rel, caller_id, callee_expr, lineno, bindings))

    # Build symbol lookup tables for conservative call resolution.
    symbols_by_id: dict[str, SymbolNode] = {sym.symbol_id: sym for sym in symbols}
    symbols_by_file_name: dict[tuple[str, str], str] = {}
    unique_by_name: dict[str, str | None] = {}
    for sym in symbols:
        symbols_by_file_name[(sym.file_path, sym.qualified_name)] = sym.symbol_id
        symbols_by_file_name.setdefault((sym.file_path, sym.name), sym.symbol_id)
        if sym.name in unique_by_name:
            unique_by_name[sym.name] = None  # ambiguous across repo
        else:
            unique_by_name[sym.name] = sym.symbol_id

    call_edges: list[CallEdge] = []
    seen_calls: set[tuple[str, str | None, str, int]] = set()
    for rel, caller_id, callee_expr, lineno, bindings in pending_calls:
        resolved_target: str | None = None
        caller_sym = symbols_by_id.get(caller_id)
        caller_class = (
            caller_sym.qualified_name.split(".")[0]
            if caller_sym and caller_sym.kind == "method" and "." in caller_sym.qualified_name
            else None
        )

        # 1. self.method() / cls.method() inside same class
        if callee_expr.startswith(("self.", "cls.")) and caller_class:
            method_name = callee_expr.split(".", 1)[1]
            resolved_target = symbols_by_file_name.get((rel, f"{caller_class}.{method_name}"))

        # 2. Direct local file symbol
        if resolved_target is None and (rel, callee_expr) in symbols_by_file_name:
            resolved_target = symbols_by_file_name[(rel, callee_expr)]

        # 3. Imported symbol or imported module.symbol
        if resolved_target is None:
            if "." in callee_expr:
                head, tail = callee_expr.split(".", 1)
                bound = bindings.get(head)
                if bound:
                    target_file, target_sym = bound.split("::", 1)
                    if target_sym == "*":
                        resolved_target = symbols_by_file_name.get((target_file, tail))
                    else:
                        resolved_target = symbols_by_file_name.get(
                            (target_file, f"{target_sym}.{tail}")
                        )
            else:
                bound = bindings.get(callee_expr)
                if bound:
                    target_file, target_sym = bound.split("::", 1)
                    if target_sym != "*":
                        resolved_target = symbols_by_file_name.get((target_file, target_sym))

        # 4. Unique global symbol fallback (only when unambiguous across the entire repository)
        if resolved_target is None and "." not in callee_expr:
            resolved_target = unique_by_name.get(callee_expr)

        if resolved_target == caller_id:
            continue

        dedup_key = (caller_id, resolved_target, callee_expr, lineno)
        if dedup_key in seen_calls:
            continue
        seen_calls.add(dedup_key)

        call_edges.append(
            CallEdge(
                caller_symbol_id=caller_id,
                callee_symbol_id=resolved_target,
                callee_name=callee_expr,
                file_path=rel,
                line_number=lineno,
                resolution_status="resolved" if resolved_target else "unresolved",
                source_id=source_rev.source_id,
                revision=source_rev.revision,
                locator=source_rev.format_locator(rel, lineno, lineno),
            )
        )

    # Module Graph derived from resolved FileEdges + cross-module CallEdges
    module_by_file = {f.file_path: f.module_name for f in files}
    module_weights: Counter[tuple[str, str]] = Counter()
    for fe in file_edges:
        if fe.target_file and fe.target_file in module_by_file:
            src_mod = module_by_file.get(fe.source_file)
            dst_mod = module_by_file.get(fe.target_file)
            if src_mod and dst_mod and src_mod != dst_mod:
                module_weights[(src_mod, dst_mod)] += 1
    for ce in call_edges:
        if ce.callee_symbol_id and ce.callee_symbol_id in symbols_by_id:
            src_mod = module_by_file.get(ce.file_path)
            dst_mod = symbols_by_id[ce.callee_symbol_id].module_name
            if src_mod and dst_mod and src_mod != dst_mod:
                module_weights[(src_mod, dst_mod)] += 1

    module_edges = [
        ModuleEdge(
            source_module=src_mod,
            target_module=dst_mod,
            weight=weight,
            source_id=source_rev.source_id,
            revision=source_rev.revision,
        )
        for (src_mod, dst_mod), weight in sorted(module_weights.items())
    ]

    return CodeGraphSnapshot(
        source_revision=source_rev,
        files=tuple(files),
        symbols=tuple(symbols),
        file_edges=tuple(file_edges),
        call_edges=tuple(call_edges),
        module_edges=tuple(module_edges),
    )


def extract_code_graph(
    repo_root: Path,
    *,
    source_id: str = "local-repo",
    prefer_git: bool = True,
) -> CodeGraphSnapshot:
    """Extract File, Symbol, Call, and Module graphs for a source repository."""
    resolved_root = repo_root.expanduser().resolve(strict=True)
    source_rev = resolve_source_revision(resolved_root, source_id=source_id, prefer_git=prefer_git)
    safe_files = iter_safe_files(resolved_root, include_extensions=SUPPORTED_EXTENSIONS)
    blobs: list[tuple[str, bytes]] = []
    for rel, path in safe_files:
        try:
            blobs.append((rel, path.read_bytes()))
        except OSError:
            continue
    return extract_code_graph_from_blobs(source_rev, blobs)
