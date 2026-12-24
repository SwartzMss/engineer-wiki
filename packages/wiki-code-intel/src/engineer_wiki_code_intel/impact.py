"""Conservative change impact mapping from source changes to symbols, concepts, and Wiki pages.

Follows Issue #14 and Engineer Wiki's conservative impact discipline:
- Maps changed source files -> directly defined symbols -> transitive call-graph
  callers -> affected Concepts -> Wiki pages citing those files in Evidence footnotes.
- Any changed file outside the indexed Code Graph, or any Wiki page with malformed/
  unmappable Evidence, is reported conservatively as `unknown` rather than claiming
  the page is unaffected.
"""

from __future__ import annotations

import re
import subprocess
from collections import deque
from pathlib import Path
from typing import Any
from urllib.parse import unquote_to_bytes

from .revision import iter_safe_files
from .store import CodeGraphStore

_LOCATOR_PATH_RE = re.compile(
    r"(?:git|filesystem)\.line_range\((?P<path>[^#)]+?)(?:#L\d+(?:-L\d+)?)?\)"
)
_FOOTNOTE_DEF_RE = re.compile(r"^\s{0,3}\[\^([^\]]+)\]:\s*(.*)$")
_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def _fenced_line_mask(lines: list[str]) -> list[bool]:
    """Mark lines inside fenced code blocks; illustrative footnotes there are not Evidence."""
    mask: list[bool] = []
    fence: tuple[str, int] | None = None
    for line in lines:
        match = _FENCE_RE.match(line)
        if fence is None:
            if match and not (match.group(1)[0] == "`" and "`" in line[match.end():]):
                fence = (match.group(1)[0], len(match.group(1)))
                mask.append(True)
            else:
                mask.append(False)
            continue
        mask.append(True)
        if (
            match
            and match.group(1)[0] == fence[0]
            and len(match.group(1)) >= fence[1]
            and not line[match.end():].strip()
        ):
            fence = None
    return mask


def _normalize_rel_path(value: str) -> str | None:
    """Percent-decode a Locator / changed-file path into a safe POSIX relative path.

    Only a literal leading `./` is removed (never `.lstrip("./")`, which would turn
    `.github/x.py` into `github/x.py`).
    """
    text = value.strip()
    if not text:
        return None
    try:
        text = unquote_to_bytes(text).decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        return None
    text = text.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if not text or text.startswith("/") or "\x00" in text:
        return None
    if any(part in {"", ".", ".."} for part in text.split("/")):
        return None
    return text


def git_changed_files(repo_root: Path, base_ref: str, head_ref: str = "HEAD") -> list[str]:
    """Return repo-relative POSIX paths changed between base_ref and head_ref."""
    completed = subprocess.run(
        ["git", "diff", "--name-only", f"{base_ref}..{head_ref}"],
        cwd=str(repo_root.expanduser().resolve()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if completed.returncode != 0:
        raise RuntimeError(f"git diff 失败：{completed.stderr.strip() or completed.returncode}")
    return sorted({line.strip() for line in completed.stdout.splitlines() if line.strip()})


def _scan_wiki_evidence_links(wiki_root: Path) -> tuple[dict[str, set[str]], list[dict[str, str]]]:
    """Scan Markdown Evidence footnotes to link source file paths -> Wiki page paths.

    Returns (source_path_to_wiki_pages, unknown_wiki_pages).
    Never mutates or assumes semantic truth of the Wiki.
    """
    source_to_pages: dict[str, set[str]] = {}
    unknown_pages: list[dict[str, str]] = []
    md_files = iter_safe_files(wiki_root, include_extensions=frozenset({".md"}))

    for rel_page, path in md_files:
        try:
            lines = path.read_text(encoding="utf-8-sig").splitlines()
        except (OSError, UnicodeError):
            unknown_pages.append({"page": rel_page, "reason": "无法读取 Markdown 文件"})
            continue

        definitions: dict[str, str] = {}
        current_id: str | None = None
        fenced = _fenced_line_mask(lines)
        for index, line in enumerate(lines):
            if fenced[index]:
                current_id = None
                continue
            match = _FOOTNOTE_DEF_RE.match(line)
            if match:
                current_id, body = match.groups()
                definitions[current_id] = body
            elif current_id and (line.startswith("    ") or line.startswith("\t")):
                definitions[current_id] += " " + line.strip()
            else:
                current_id = None

        for fn_id, body in definitions.items():
            if "locator=" not in body:
                continue
            loc_match = _LOCATOR_PATH_RE.search(body)
            cited_path = _normalize_rel_path(loc_match.group("path")) if loc_match else None
            if cited_path:
                source_to_pages.setdefault(cited_path, set()).add(rel_page)
            elif "document.block(" in body:
                # Document locators do not map to source Code Graph paths.
                continue
            else:
                unknown_pages.append(
                    {
                        "page": rel_page,
                        "reason": f"脚注 [^{fn_id}] 的 locator 无法映射到源码文件，保守标记为 unknown",
                    }
                )

    return source_to_pages, unknown_pages


def analyze_changed_files_impact(
    store: CodeGraphStore,
    changed_files: list[str],
    *,
    wiki_root: Path | None = None,
    max_propagation_depth: int = 3,
) -> dict[str, Any]:
    """Propagate changed source files through Code Graph to symbols, concepts, and Wiki pages."""
    rev = store.metadata()
    normalized_changes = sorted({
        path for path in (_normalize_rel_path(f) for f in changed_files) if path
    })

    direct_symbols: list[dict[str, Any]] = []
    unindexed_files: list[str] = []
    affected_files: set[str] = set()

    for rel in normalized_changes:
        syms = store.get_symbols_in_file(rel)
        deps = store.get_file_dependencies(rel)
        if not syms and not deps["imports"] and not deps["imported_by"]:
            unindexed_files.append(rel)
            continue
        affected_files.add(rel)
        direct_symbols.extend(syms)
        for imp_by in deps["imported_by"]:
            affected_files.add(imp_by["source_file"])

    # Transitive caller propagation up the call graph.
    visited_symbols: set[str] = {s["symbol_id"] for s in direct_symbols}
    propagated_callers: list[dict[str, Any]] = []
    queue: deque[tuple[str, int]] = deque([(s["symbol_id"], 0) for s in direct_symbols])
    depth_limit = max(0, min(max_propagation_depth, 6))

    while queue:
        sym_id, depth = queue.popleft()
        if depth >= depth_limit:
            continue
        for caller in store.get_callers(sym_id, limit=100):
            cid = caller["caller_symbol_id"]
            affected_files.add(caller["caller_file"])
            if cid not in visited_symbols:
                visited_symbols.add(cid)
                propagated_callers.append(
                    {
                        "symbol_id": cid,
                        "name": caller["caller_qualified_name"],
                        "file_path": caller["caller_file"],
                        "distance": depth + 1,
                        "call_site_locator": caller["locator"],
                    }
                )
                queue.append((cid, depth + 1))

    # Map affected symbols/files -> Concepts
    affected_concepts: list[dict[str, Any]] = []
    for concept in store.list_concepts():
        ev_files = {ev["file_path"] for ev in concept.get("evidence", [])}
        sym_overlap = sorted(visited_symbols & set(concept.get("symbol_ids", [])))
        file_overlap = sorted(affected_files & ev_files)
        if sym_overlap or file_overlap:
            affected_concepts.append(
                {
                    "concept_id": concept["concept_id"],
                    "name": concept["name"],
                    "status": concept["status"],
                    "matched_symbols": sym_overlap,
                    "matched_files": file_overlap,
                }
            )

    # Optional Wiki Evidence mapping (strictly separated Knowledge Graph <-> Code Graph bridge)
    affected_wiki_pages: list[dict[str, Any]] = []
    unknown_wiki_pages: list[dict[str, str]] = []
    if wiki_root is not None:
        source_to_pages, unknown_wiki_pages = _scan_wiki_evidence_links(wiki_root)
        page_reasons: dict[str, set[str]] = {}
        for src_file in sorted(affected_files | set(normalized_changes)):
            # Match exact relative path or suffix when Wiki cites a sub-source root (e.g. src/startup.cpp).
            for cited_path, pages in source_to_pages.items():
                if src_file == cited_path or src_file.endswith("/" + cited_path):
                    for page in pages:
                        page_reasons.setdefault(page, set()).add(src_file)
        for page in sorted(page_reasons):
            affected_wiki_pages.append(
                {
                    "wiki_page": page,
                    "impact_status": "affected",
                    "matched_source_files": sorted(page_reasons[page]),
                }
            )

    overall_status = "unknown" if unindexed_files else ("affected" if direct_symbols or affected_wiki_pages else "unaffected")
    return {
        "source_id": rev.source_id,
        "revision": rev.revision,
        "impact_status": overall_status,
        "changed_files": normalized_changes,
        "unindexed_or_unknown_files": unindexed_files,
        "directly_affected_symbols": [
            {
                "symbol_id": s["symbol_id"],
                "qualified_name": s["qualified_name"],
                "file_path": s["file_path"],
                "locator": s["locator"],
            }
            for s in direct_symbols
        ],
        "propagated_callers": propagated_callers,
        "affected_concepts": affected_concepts,
        "affected_wiki_pages": affected_wiki_pages,
        "unknown_wiki_pages": unknown_wiki_pages,
        "limitations": (
            "未纳入 Code Graph 的文件（如配置、非支持语言或动态加载路径）一律保守保留在 "
            "`unindexed_or_unknown_files`，不声称其无影响。"
        ),
    }
