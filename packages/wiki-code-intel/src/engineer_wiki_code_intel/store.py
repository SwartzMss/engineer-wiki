"""SQLite-backed derived index for Code Graph and Concept Discovery (Issue #14 PoC).

Design invariants:
- Pure rebuildable derived index: never the source of truth (immutable source
  revisions remain the truth).
- Strictly independent of Engineer Wiki's Knowledge Graph and RunStore schema
  (no modifications to apps/web RunStore v15).
- Zero external database dependencies: uses Python stdlib sqlite3 with B-tree
  indexes and optional FTS5 symbol search when available.
"""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any

from .analyzer import CodeGraphSnapshot
from .models import ConceptCandidate, SourceRevision

SCHEMA_VERSION = 1

_SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS index_metadata (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    file_path TEXT PRIMARY KEY,
    module_name TEXT NOT NULL,
    language TEXT NOT NULL,
    file_sha256 TEXT NOT NULL,
    line_count INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    docstring TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS symbols (
    symbol_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    qualified_name TEXT NOT NULL,
    kind TEXT NOT NULL,
    file_path TEXT NOT NULL REFERENCES files(file_path) ON DELETE CASCADE,
    module_name TEXT NOT NULL,
    start_line INTEGER NOT NULL,
    end_line INTEGER NOT NULL,
    signature TEXT NOT NULL,
    docstring TEXT NOT NULL DEFAULT '',
    source_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    locator TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS file_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_file TEXT NOT NULL REFERENCES files(file_path) ON DELETE CASCADE,
    target_file TEXT,
    import_expr TEXT NOT NULL,
    line_number INTEGER NOT NULL,
    resolution_status TEXT NOT NULL,
    source_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    locator TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS call_edges (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    caller_symbol_id TEXT NOT NULL REFERENCES symbols(symbol_id) ON DELETE CASCADE,
    callee_symbol_id TEXT,
    callee_name TEXT NOT NULL,
    file_path TEXT NOT NULL,
    line_number INTEGER NOT NULL,
    resolution_status TEXT NOT NULL,
    source_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    locator TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS module_edges (
    source_module TEXT NOT NULL,
    target_module TEXT NOT NULL,
    weight INTEGER NOT NULL,
    source_id TEXT NOT NULL,
    revision TEXT NOT NULL,
    PRIMARY KEY (source_module, target_module)
);

CREATE TABLE IF NOT EXISTS concepts (
    concept_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    summary TEXT NOT NULL,
    modules_json TEXT NOT NULL,
    symbol_ids_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    status TEXT NOT NULL,
    rationale TEXT NOT NULL,
    limitations TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_files_module ON files(module_name);
CREATE INDEX IF NOT EXISTS idx_symbols_name ON symbols(name);
CREATE INDEX IF NOT EXISTS idx_symbols_file ON symbols(file_path);
CREATE INDEX IF NOT EXISTS idx_symbols_module ON symbols(module_name);
CREATE INDEX IF NOT EXISTS idx_file_edges_source ON file_edges(source_file);
CREATE INDEX IF NOT EXISTS idx_file_edges_target ON file_edges(target_file);
CREATE INDEX IF NOT EXISTS idx_call_edges_caller ON call_edges(caller_symbol_id);
CREATE INDEX IF NOT EXISTS idx_call_edges_callee ON call_edges(callee_symbol_id);
"""


class CodeGraphStore:
    """Persistent, rebuildable SQLite store for a single repository Code Graph."""

    def __init__(self, db_path: Path):
        self.db_path = db_path.expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as conn:
            conn.executescript(_SCHEMA_SQL)
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
            conn.commit()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        return conn

    def write_snapshot(
        self,
        snapshot: CodeGraphSnapshot,
        concepts: tuple[ConceptCandidate, ...] = (),
    ) -> dict[str, Any]:
        """Atomically replace the derived SQLite index for the given CodeGraphSnapshot."""
        rev = snapshot.source_revision
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for table in (
                    "concepts",
                    "module_edges",
                    "call_edges",
                    "file_edges",
                    "symbols",
                    "files",
                    "index_metadata",
                ):
                    conn.execute(f"DELETE FROM {table}")

                meta_rows = [
                    ("schema_version", str(SCHEMA_VERSION)),
                    ("source_id", rev.source_id),
                    ("adapter", rev.adapter),
                    ("revision", rev.revision),
                    ("root_path", rev.root_path),
                    ("is_dirty", "true" if rev.is_dirty else "false"),
                ]
                conn.executemany(
                    "INSERT INTO index_metadata(key, value) VALUES (?, ?)", meta_rows
                )

                conn.executemany(
                    """
                    INSERT INTO files(
                        file_path, module_name, language, file_sha256,
                        line_count, source_id, revision, docstring
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            f.file_path,
                            f.module_name,
                            f.language,
                            f.file_sha256,
                            f.line_count,
                            f.source_id,
                            f.revision,
                            f.docstring,
                        )
                        for f in snapshot.files
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO symbols(
                        symbol_id, name, qualified_name, kind, file_path, module_name,
                        start_line, end_line, signature, docstring, source_id, revision, locator
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            s.symbol_id,
                            s.name,
                            s.qualified_name,
                            s.kind,
                            s.file_path,
                            s.module_name,
                            s.start_line,
                            s.end_line,
                            s.signature,
                            s.docstring,
                            s.source_id,
                            s.revision,
                            s.locator,
                        )
                        for s in snapshot.symbols
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO file_edges(
                        source_file, target_file, import_expr, line_number,
                        resolution_status, source_id, revision, locator
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            e.source_file,
                            e.target_file,
                            e.import_expr,
                            e.line_number,
                            e.resolution_status,
                            e.source_id,
                            e.revision,
                            e.locator,
                        )
                        for e in snapshot.file_edges
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO call_edges(
                        caller_symbol_id, callee_symbol_id, callee_name, file_path,
                        line_number, resolution_status, source_id, revision, locator
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            c.caller_symbol_id,
                            c.callee_symbol_id,
                            c.callee_name,
                            c.file_path,
                            c.line_number,
                            c.resolution_status,
                            c.source_id,
                            c.revision,
                            c.locator,
                        )
                        for c in snapshot.call_edges
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO module_edges(
                        source_module, target_module, weight, source_id, revision
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    [
                        (m.source_module, m.target_module, m.weight, m.source_id, m.revision)
                        for m in snapshot.module_edges
                    ],
                )

                conn.executemany(
                    """
                    INSERT INTO concepts(
                        concept_id, name, summary, modules_json, symbol_ids_json,
                        evidence_json, status, rationale, limitations
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    [
                        (
                            c.concept_id,
                            c.name,
                            c.summary,
                            json.dumps(list(c.modules), ensure_ascii=False),
                            json.dumps(list(c.symbol_ids), ensure_ascii=False),
                            json.dumps([e.to_dict() for e in c.evidence], ensure_ascii=False),
                            c.status,
                            c.rationale,
                            c.limitations,
                        )
                        for c in concepts
                    ],
                )

                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return self.stats()

    def metadata(self) -> SourceRevision:
        with closing(self._connect()) as conn:
            rows = dict(conn.execute("SELECT key, value FROM index_metadata").fetchall())
        if not rows:
            raise ValueError("Code Graph SQLite 索引尚未初始化")
        return SourceRevision(
            source_id=rows["source_id"],
            adapter=rows["adapter"],  # type: ignore[arg-type]
            revision=rows["revision"],
            root_path=rows["root_path"],
            is_dirty=rows.get("is_dirty") == "true",
        )

    def stats(self) -> dict[str, Any]:
        with closing(self._connect()) as conn:
            meta = dict(conn.execute("SELECT key, value FROM index_metadata").fetchall())
            files_count = conn.execute("SELECT COUNT(*) FROM files").fetchone()[0]
            symbols_count = conn.execute("SELECT COUNT(*) FROM symbols").fetchone()[0]
            file_edges_total = conn.execute("SELECT COUNT(*) FROM file_edges").fetchone()[0]
            file_edges_resolved = conn.execute(
                "SELECT COUNT(*) FROM file_edges WHERE resolution_status = 'resolved'"
            ).fetchone()[0]
            call_edges_total = conn.execute("SELECT COUNT(*) FROM call_edges").fetchone()[0]
            call_edges_resolved = conn.execute(
                "SELECT COUNT(*) FROM call_edges WHERE resolution_status = 'resolved'"
            ).fetchone()[0]
            module_edges_count = conn.execute("SELECT COUNT(*) FROM module_edges").fetchone()[0]
            concepts_count = conn.execute("SELECT COUNT(*) FROM concepts").fetchone()[0]
            by_lang = {
                row["language"]: row["cnt"]
                for row in conn.execute(
                    "SELECT language, COUNT(*) AS cnt FROM files GROUP BY language ORDER BY language"
                ).fetchall()
            }
        return {
            "db_path": str(self.db_path),
            "db_size_bytes": self.db_path.stat().st_size if self.db_path.exists() else 0,
            "source_id": meta.get("source_id"),
            "adapter": meta.get("adapter"),
            "revision": meta.get("revision"),
            "is_dirty": meta.get("is_dirty") == "true",
            "files": files_count,
            "languages": by_lang,
            "symbols": symbols_count,
            "file_edges_total": file_edges_total,
            "file_edges_resolved": file_edges_resolved,
            "call_edges_total": call_edges_total,
            "call_edges_resolved": call_edges_resolved,
            "call_edges_unresolved": max(0, call_edges_total - call_edges_resolved),
            "module_edges": module_edges_count,
            "concepts": concepts_count,
        }

    def find_symbols(self, query: str, *, limit: int = 25) -> list[dict[str, Any]]:
        exact = query.strip()
        escaped = exact.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        pattern = f"%{escaped}%"
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT * FROM symbols
                WHERE name = ? OR qualified_name = ? OR symbol_id = ?
                   OR name LIKE ? ESCAPE '\\' OR qualified_name LIKE ? ESCAPE '\\'
                ORDER BY
                    CASE
                        WHEN symbol_id = ? THEN 0
                        WHEN name = ? THEN 1
                        WHEN qualified_name = ? THEN 2
                        ELSE 3
                    END,
                    file_path, start_line
                LIMIT ?
                """,
                (exact, exact, exact, pattern, pattern, exact, exact, exact, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_symbol(self, symbol_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT * FROM symbols WHERE symbol_id = ?", (symbol_id,)
            ).fetchone()
        return dict(row) if row else None

    def get_symbols_in_file(self, file_path: str) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                "SELECT * FROM symbols WHERE file_path = ? ORDER BY start_line",
                (file_path,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_callers(self, symbol_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT
                    c.caller_symbol_id,
                    s.name AS caller_name,
                    s.qualified_name AS caller_qualified_name,
                    s.file_path AS caller_file,
                    s.module_name AS caller_module,
                    c.line_number,
                    c.locator,
                    c.revision,
                    c.resolution_status
                FROM call_edges c
                JOIN symbols s ON s.symbol_id = c.caller_symbol_id
                WHERE c.callee_symbol_id = ?
                ORDER BY c.file_path, c.line_number
                LIMIT ?
                """,
                (symbol_id, max(1, min(limit, 200))),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_callees(
        self, symbol_id: str, *, include_unresolved: bool = False, limit: int = 50
    ) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if include_unresolved:
                rows = conn.execute(
                    """
                    SELECT
                        c.callee_symbol_id,
                        c.callee_name,
                        s.qualified_name AS callee_qualified_name,
                        s.file_path AS callee_file,
                        s.module_name AS callee_module,
                        s.locator AS callee_locator,
                        c.file_path AS call_site_file,
                        c.line_number,
                        c.locator AS call_site_locator,
                        c.revision,
                        c.resolution_status
                    FROM call_edges c
                    LEFT JOIN symbols s ON s.symbol_id = c.callee_symbol_id
                    WHERE c.caller_symbol_id = ?
                    ORDER BY c.line_number
                    LIMIT ?
                    """,
                    (symbol_id, max(1, min(limit, 200))),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT
                        c.callee_symbol_id,
                        c.callee_name,
                        s.qualified_name AS callee_qualified_name,
                        s.file_path AS callee_file,
                        s.module_name AS callee_module,
                        s.locator AS callee_locator,
                        c.file_path AS call_site_file,
                        c.line_number,
                        c.locator AS call_site_locator,
                        c.revision,
                        c.resolution_status
                    FROM call_edges c
                    JOIN symbols s ON s.symbol_id = c.callee_symbol_id
                    WHERE c.caller_symbol_id = ? AND c.resolution_status = 'resolved'
                    ORDER BY c.line_number
                    LIMIT ?
                    """,
                    (symbol_id, max(1, min(limit, 200))),
                ).fetchall()
        return [dict(r) for r in rows]

    def get_file_dependencies(self, file_path: str) -> dict[str, list[dict[str, Any]]]:
        with closing(self._connect()) as conn:
            outgoing = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM file_edges WHERE source_file = ? ORDER BY line_number",
                    (file_path,),
                ).fetchall()
            ]
            incoming = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM file_edges WHERE target_file = ? ORDER BY source_file, line_number",
                    (file_path,),
                ).fetchall()
            ]
        return {"imports": outgoing, "imported_by": incoming}

    def get_module_dependencies(self, module_name: str | None = None) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            if module_name is None:
                rows = conn.execute(
                    "SELECT * FROM module_edges ORDER BY weight DESC, source_module, target_module"
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM module_edges
                    WHERE source_module = ? OR target_module = ?
                    ORDER BY weight DESC, source_module, target_module
                    """,
                    (module_name, module_name),
                ).fetchall()
        return [dict(r) for r in rows]

    def list_concepts(self) -> list[dict[str, Any]]:
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT * FROM concepts ORDER BY concept_id").fetchall()
        results: list[dict[str, Any]] = []
        for r in rows:
            results.append(
                {
                    "concept_id": r["concept_id"],
                    "name": r["name"],
                    "summary": r["summary"],
                    "modules": json.loads(r["modules_json"]),
                    "symbol_ids": json.loads(r["symbol_ids_json"]),
                    "evidence": json.loads(r["evidence_json"]),
                    "status": r["status"],
                    "rationale": r["rationale"],
                    "limitations": r["limitations"],
                }
            )
        return results

    def get_concept(self, concept_id: str) -> dict[str, Any] | None:
        with closing(self._connect()) as conn:
            r = conn.execute(
                "SELECT * FROM concepts WHERE concept_id = ?", (concept_id,)
            ).fetchone()
        if r is None:
            return None
        return {
            "concept_id": r["concept_id"],
            "name": r["name"],
            "summary": r["summary"],
            "modules": json.loads(r["modules_json"]),
            "symbol_ids": json.loads(r["symbol_ids_json"]),
            "evidence": json.loads(r["evidence_json"]),
            "status": r["status"],
            "rationale": r["rationale"],
            "limitations": r["limitations"],
        }
