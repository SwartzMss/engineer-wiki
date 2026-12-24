"""Read-only Wiki freshness, citation line-drift, and orphan-page diagnostics.

Adapted conservatively from repo-qa's citation & staleness verification rules for
Engineer Wiki's Published Snapshot model:
- Line-drift checks inspect ONLY already-pinned source bytes read through
  `_read_catalogued_source_bytes` (never arbitrary working-tree files).
- Line-drift diagnostics enrich impact analysis and NEVER downgrade an affected
  or unknown Evidence status to unaffected.
- Orphan-page detection scans only immutable Published Snapshot Markdown files.
"""
from __future__ import annotations

from collections import deque
from pathlib import Path, PurePosixPath
import posixpath
import re
from typing import Any
from urllib.parse import unquote

LINE_DRIFT_WINDOW = 5
_MAX_DIAGNOSTIC_MARKDOWN_BYTES = 1024 * 1024
_BACKTICK_SPAN_RE = re.compile(r"`([^`\n]+)`")
_SYMBOL_TOKEN_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]{2,})(?:\(\))?$")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_EXTERNAL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_REF_DEF_RE = re.compile(r"^\s{0,3}\[([^\]]+)\]:\s*<?([^\s>]+)>?")


def extract_statement_symbols(
    statement: str | None,
    *,
    excluded_tokens: set[str] | None = None,
) -> list[str]:
    """Extract unambiguous backticked code identifiers (snake_case, CamelCase, or fn())."""
    if not isinstance(statement, str) or not statement.strip():
        return []
    excluded = {tok.casefold() for tok in (excluded_tokens or set()) if tok}
    symbols: list[str] = []
    seen: set[str] = set()
    for span in _BACKTICK_SPAN_RE.findall(statement):
        token = span.strip()
        if not token or "/" in token or "\\" in token or ":" in token or " " in token:
            continue
        match = _SYMBOL_TOKEN_RE.match(token)
        if not match:
            continue
        ident = match.group(1)
        if ident.casefold() in excluded:
            continue
        has_call_parens = token.endswith("()")
        has_underscore = "_" in ident
        is_camel = any(ch.islower() for ch in ident) and any(ch.isupper() for ch in ident)
        if (has_call_parens or has_underscore or is_camel) and ident not in seen:
            seen.add(ident)
            symbols.append(ident)
    return symbols


def _find_nearest_symbol_line(
    lines: list[str],
    symbols: list[str],
    target_line: int,
) -> int | None:
    """Return the 1-indexed line number closest to target_line containing any symbol."""
    best_line: int | None = None
    best_dist: int | None = None
    for idx, text in enumerate(lines, start=1):
        if any(sym in text for sym in symbols):
            dist = abs(idx - target_line)
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_line = idx
    return best_line


def evaluate_line_drift(
    current_lines: list[str],
    *,
    line_start: int,
    line_end: int,
    statement_excerpt: str | None,
    old_lines: list[str] | None = None,
    excluded_tokens: set[str] | None = None,
    window: int = LINE_DRIFT_WINDOW,
) -> dict[str, Any]:
    """Check whether a line_range citation's lines or referenced symbols drifted."""
    total_lines = len(current_lines)
    symbols = extract_statement_symbols(statement_excerpt, excluded_tokens=excluded_tokens)

    cited_slice_changed: bool | None = None
    if old_lines is not None and 1 <= line_start <= line_end:
        old_slice = old_lines[line_start - 1 : line_end] if line_end <= len(old_lines) else None
        cur_slice = current_lines[line_start - 1 : line_end] if line_end <= total_lines else None
        if old_slice is not None and cur_slice is not None:
            cited_slice_changed = old_slice != cur_slice
        elif old_slice is not None or cur_slice is not None:
            cited_slice_changed = True

    if line_start < 1 or line_end < line_start or line_end > total_lines:
        suggested = _find_nearest_symbol_line(current_lines, symbols, min(max(line_start, 1), max(total_lines, 1))) if symbols else None
        delta = (suggested - line_start) if suggested is not None else None
        return {
            "status": "out_of_bounds",
            "cited_line_start": line_start,
            "cited_line_end": line_end,
            "current_total_lines": total_lines,
            "checked_symbols": symbols,
            "missing_symbols": symbols,
            "suggested_line": suggested,
            "line_delta": delta,
            "cited_slice_changed": cited_slice_changed,
            "message": f"引用行范围 L{line_start}-L{line_end} 超出当前文件总行数（{total_lines} 行）。",
        }

    if not symbols:
        if cited_slice_changed is True:
            return {
                "status": "slice_changed",
                "cited_line_start": line_start,
                "cited_line_end": line_end,
                "current_total_lines": total_lines,
                "checked_symbols": [],
                "missing_symbols": [],
                "suggested_line": None,
                "line_delta": None,
                "cited_slice_changed": True,
                "message": f"引用行区间 L{line_start}-L{line_end} 内容在新版本中已发生变化。",
            }
        return {
            "status": "aligned",
            "cited_line_start": line_start,
            "cited_line_end": line_end,
            "current_total_lines": total_lines,
            "checked_symbols": [],
            "missing_symbols": [],
            "suggested_line": None,
            "line_delta": None,
            "cited_slice_changed": cited_slice_changed,
            "message": None,
        }

    exact_text = "\n".join(current_lines[line_start - 1 : line_end])
    missing_in_exact = [sym for sym in symbols if sym not in exact_text]
    if len(missing_in_exact) < len(symbols):
        return {
            "status": "aligned",
            "cited_line_start": line_start,
            "cited_line_end": line_end,
            "current_total_lines": total_lines,
            "checked_symbols": symbols,
            "missing_symbols": missing_in_exact,
            "suggested_line": None,
            "line_delta": 0,
            "cited_slice_changed": cited_slice_changed,
            "message": None,
        }

    win_start = max(0, line_start - 1 - window)
    win_end = min(total_lines, line_end + window)
    win_text = "\n".join(current_lines[win_start:win_end])
    if any(sym in win_text for sym in symbols):
        suggested = _find_nearest_symbol_line(current_lines, symbols, line_start)
        delta = (suggested - line_start) if suggested is not None else None
        delta_label = f"{delta:+d}" if delta is not None else "±"
        return {
            "status": "shifted",
            "cited_line_start": line_start,
            "cited_line_end": line_end,
            "current_total_lines": total_lines,
            "checked_symbols": symbols,
            "missing_symbols": symbols,
            "suggested_line": suggested,
            "line_delta": delta,
            "cited_slice_changed": cited_slice_changed,
            "message": (
                f"符号 {', '.join(symbols)} 不在原区间 L{line_start}-L{line_end} 内，"
                f"轻微偏移至第 {suggested} 行（{delta_label} 行）。"
            ),
        }

    suggested = _find_nearest_symbol_line(current_lines, symbols, line_start)
    if suggested is not None:
        delta = suggested - line_start
        return {
            "status": "drifted",
            "cited_line_start": line_start,
            "cited_line_end": line_end,
            "current_total_lines": total_lines,
            "checked_symbols": symbols,
            "missing_symbols": symbols,
            "suggested_line": suggested,
            "line_delta": delta,
            "cited_slice_changed": cited_slice_changed,
            "message": (
                f"符号 {', '.join(symbols)} 已从 L{line_start}-L{line_end} 漂移至第 {suggested} 行"
                f"（偏移 {delta:+d} 行），建议核对 Locator。"
            ),
        }

    return {
        "status": "symbol_missing",
        "cited_line_start": line_start,
        "cited_line_end": line_end,
        "current_total_lines": total_lines,
        "checked_symbols": symbols,
        "missing_symbols": symbols,
        "suggested_line": None,
        "line_delta": None,
        "cited_slice_changed": cited_slice_changed,
        "message": (
            f"符号 {', '.join(symbols)} 在当前文件全文中均未出现，可能已重命名或移除。"
        ),
    }


def _extract_relative_md_links(markdown_path: Path, page_rel: str, known_pages: set[str]) -> set[str]:
    """Return resolved relative `.md` targets inside known_pages, skipping fenced code blocks."""
    try:
        if markdown_path.stat().st_size > _MAX_DIAGNOSTIC_MARKDOWN_BYTES:
            return set()
        lines = markdown_path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, UnicodeError):
        return set()

    linked: set[str] = set()
    fence_char: str | None = None
    fence_len = 0
    page_dir = posixpath.dirname(page_rel)

    def _resolve_target(raw_target: str) -> None:
        cleaned = raw_target.strip().strip("<>")
        if not cleaned or cleaned.startswith("#") or _EXTERNAL_SCHEME_RE.match(cleaned):
            return
        path_part = unquote(cleaned.split("#", 1)[0].split("?", 1)[0]).replace("\\", "/")
        if not path_part or not path_part.lower().endswith(".md"):
            return
        joined = posixpath.normpath(posixpath.join(page_dir, path_part) if page_dir else path_part)
        if joined.startswith("../") or joined == ".." or joined.startswith("/"):
            return
        if joined in known_pages:
            linked.add(joined)

    for line in lines:
        fence_match = _FENCE_RE.match(line)
        if fence_char is None:
            if fence_match:
                marker = fence_match.group(1)
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        else:
            stripped = line.strip()
            if stripped.startswith(fence_char * fence_len) and not stripped.rstrip(fence_char):
                fence_char = None
                fence_len = 0
            continue

        for match in _MD_LINK_RE.finditer(line):
            _resolve_target(match.group(1))
        ref_match = _REF_DEF_RE.match(line)
        if ref_match and not ref_match.group(1).startswith("^"):
            _resolve_target(ref_match.group(2))

    return linked


def find_orphan_wiki_pages(
    wiki_root: Path,
    page_titles: dict[str, str],
) -> list[dict[str, str]]:
    """Find Published Snapshot Markdown pages unreachable from root index.md / README.md."""
    known_pages = set(page_titles)
    if len(known_pages) <= 1:
        return []

    entry_page: str | None = None
    for candidate in ("index.md", "README.md", "readme.md", "00-index.md"):
        if candidate in known_pages:
            entry_page = candidate
            break
    if entry_page is None:
        return []

    adjacency: dict[str, set[str]] = {}
    for rel in sorted(known_pages):
        md_file = wiki_root.joinpath(*PurePosixPath(rel).parts)
        adjacency[rel] = _extract_relative_md_links(md_file, rel, known_pages)

    visited: set[str] = {entry_page}
    queue: deque[str] = deque([entry_page])
    while queue:
        current = queue.popleft()
        for target in sorted(adjacency.get(current, set())):
            if target not in visited:
                visited.add(target)
                queue.append(target)

    orphans: list[dict[str, str]] = []
    for rel in sorted(known_pages - visited):
        orphans.append({
            "path": rel,
            "title": page_titles.get(rel) or PurePosixPath(rel).stem,
            "reason": f"未从入口页 {entry_page} 通过相对链接可达（孤儿页面）。",
        })
    return orphans


def classify_page_freshness(page_entry: dict[str, Any]) -> str:
    """Classify a Published Wiki page's freshness relative to current Raw Sources."""
    references = page_entry.get("references") or []
    if not references:
        return "untracked"
    affected = [r for r in references if r.get("status") == "affected"]
    if affected:
        has_direct = any(r.get("impact_kind") != "transitive_code_intel" for r in affected)
        return "stale_direct" if has_direct else "stale_transitive"
    if any(r.get("status") == "unknown" for r in references):
        return "unknown"
    if any(
        isinstance(r.get("previous_revision"), str)
        and isinstance(r.get("current_revision"), str)
        and r["previous_revision"] != r["current_revision"]
        for r in references
    ):
        return "needs_revision_bump"
    return "fresh"
