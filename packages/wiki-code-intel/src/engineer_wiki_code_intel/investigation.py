"""Auditable Agentic DeepQuery investigation tools over CodeGraphStore (Issue #14 PoC).

Every tool call records an immutable ToolTraceEntry containing:
- step number, tool name, arguments
- pinned source revision
- concise result summary, returned Evidence locators, and unresolved gaps

This makes cross-file agent investigation verifiable rather than speculative.
"""

from __future__ import annotations

from collections import deque
from pathlib import Path
from typing import Any

from .models import ToolTraceEntry
from .store import CodeGraphStore

MAX_SOURCE_READ_LINES = 200


class CodeInvestigationSession:
    """Stateful, auditable code investigation toolset for Agentic DeepQuery."""

    def __init__(self, store: CodeGraphStore, repo_root: Path | None = None):
        self.store = store
        self.source_revision = store.metadata()
        # Never fall back to the process CWD: blob-built graphs have an empty root_path.
        if repo_root is not None:
            self.repo_root: Path | None = repo_root.expanduser().resolve(strict=True)
        elif self.source_revision.root_path:
            self.repo_root = Path(self.source_revision.root_path).resolve()
        else:
            self.repo_root = None
        self._trace: list[ToolTraceEntry] = []

    @property
    def trace(self) -> list[dict[str, Any]]:
        return [entry.to_dict() for entry in self._trace]

    def _record(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result_summary: str,
        evidence_locators: list[str],
        unresolved_notes: list[str] | None = None,
    ) -> None:
        self._trace.append(
            ToolTraceEntry(
                step=len(self._trace) + 1,
                tool_name=tool_name,
                arguments=arguments,
                revision=self.source_revision.revision,
                result_summary=result_summary,
                evidence_locators=tuple(dict.fromkeys(evidence_locators)),
                unresolved_notes=tuple(unresolved_notes or ()),
            )
        )

    def find_symbol(self, query: str, *, limit: int = 20) -> list[dict[str, Any]]:
        matches = self.store.find_symbols(query, limit=limit)
        locators = [item["locator"] for item in matches]
        unresolved = [] if matches else [f"未在当前 Code Graph 中找到符号 `{query}`"]
        self._record(
            "find_symbol",
            {"query": query, "limit": limit},
            f"命中 {len(matches)} 个符号",
            locators,
            unresolved,
        )
        return matches

    def get_callers(self, symbol_id: str, *, limit: int = 50) -> list[dict[str, Any]]:
        callers = self.store.get_callers(symbol_id, limit=limit)
        locators = [item["locator"] for item in callers]
        self._record(
            "get_callers",
            {"symbol_id": symbol_id, "limit": limit},
            f"找到 {len(callers)} 处调用方",
            locators,
        )
        return callers

    def get_callees(
        self, symbol_id: str, *, include_unresolved: bool = True, limit: int = 50
    ) -> list[dict[str, Any]]:
        callees = self.store.get_callees(
            symbol_id, include_unresolved=include_unresolved, limit=limit
        )
        locators = [item["call_site_locator"] for item in callees]
        unresolved = [
            f"未解析调用 `{item['callee_name']}` @ {item['call_site_locator']}"
            for item in callees
            if item["resolution_status"] != "resolved"
        ]
        self._record(
            "get_callees",
            {"symbol_id": symbol_id, "include_unresolved": include_unresolved, "limit": limit},
            f"找到 {len(callees)} 处被调用点（未解析 {len(unresolved)} 处）",
            locators,
            unresolved[:10],
        )
        return callees

    def trace_call_chain(
        self,
        start_symbol_id: str,
        *,
        direction: str = "callees",
        max_depth: int = 4,
        max_nodes: int = 40,
    ) -> dict[str, Any]:
        """Breadth-first call chain traversal across files with full locator provenance."""
        if direction not in {"callees", "callers"}:
            raise ValueError("direction 必须为 'callees' 或 'callers'")
        depth_limit = max(1, min(max_depth, 8))
        node_limit = max(1, min(max_nodes, 100))

        root_sym = self.store.get_symbol(start_symbol_id)
        if root_sym is None:
            self._record(
                "trace_call_chain",
                {"start_symbol_id": start_symbol_id, "direction": direction, "max_depth": depth_limit},
                "起始符号不存在",
                [],
                [f"起始符号不存在：{start_symbol_id}"],
            )
            return {
                "found": False,
                "start_symbol_id": start_symbol_id,
                "revision": self.source_revision.revision,
                "nodes": [],
                "edges": [],
                "cross_file_hops": 0,
            }

        visited: set[str] = {start_symbol_id}
        nodes: list[dict[str, Any]] = [root_sym]
        node_files: dict[str, str] = {start_symbol_id: root_sym["file_path"]}
        edges: list[dict[str, Any]] = []
        locators: list[str] = [root_sym["locator"]]
        unresolved: list[str] = []
        queue: deque[tuple[str, int]] = deque([(start_symbol_id, 0)])

        while queue and len(nodes) < node_limit:
            current_id, depth = queue.popleft()
            if depth >= depth_limit:
                continue
            if direction == "callees":
                neighbors = self.store.get_callees(current_id, include_unresolved=True, limit=50)
                for edge in neighbors:
                    if edge["resolution_status"] != "resolved" or not edge["callee_symbol_id"]:
                        unresolved.append(
                            f"{current_id} -> {edge['callee_name']} ({edge['call_site_locator']})"
                        )
                        continue
                    next_id = edge["callee_symbol_id"]
                    edges.append(
                        {
                            "from": current_id,
                            "to": next_id,
                            "call_site_locator": edge["call_site_locator"],
                            "cross_file": edge["call_site_file"] != edge["callee_file"],
                        }
                    )
                    locators.append(edge["call_site_locator"])
                    if next_id not in visited and len(nodes) < node_limit:
                        visited.add(next_id)
                        sym = self.store.get_symbol(next_id)
                        if sym:
                            nodes.append(sym)
                            locators.append(sym["locator"])
                            queue.append((next_id, depth + 1))
            else:
                neighbors = self.store.get_callers(current_id, limit=50)
                for edge in neighbors:
                    next_id = edge["caller_symbol_id"]
                    edges.append(
                        {
                            "from": next_id,
                            "to": current_id,
                            "call_site_locator": edge["locator"],
                            "cross_file": edge["caller_file"] != node_files.get(current_id),
                        }
                    )
                    locators.append(edge["locator"])
                    if next_id not in visited and len(nodes) < node_limit:
                        visited.add(next_id)
                        sym = self.store.get_symbol(next_id)
                        if sym:
                            nodes.append(sym)
                            node_files[next_id] = sym["file_path"]
                            locators.append(sym["locator"])
                            queue.append((next_id, depth + 1))

        cross_file_hops = sum(1 for e in edges if e["cross_file"])
        self._record(
            "trace_call_chain",
            {"start_symbol_id": start_symbol_id, "direction": direction, "max_depth": depth_limit},
            f"追踪到 {len(nodes)} 个符号、{len(edges)} 条边（跨文件 {cross_file_hops} 跳）",
            locators,
            unresolved[:10],
        )
        return {
            "found": True,
            "start_symbol_id": start_symbol_id,
            "direction": direction,
            "revision": self.source_revision.revision,
            "nodes": nodes,
            "edges": edges,
            "cross_file_hops": cross_file_hops,
            "unresolved_calls": unresolved[:20],
        }

    def get_module_dependencies(self, module_name: str | None = None) -> list[dict[str, Any]]:
        deps = self.store.get_module_dependencies(module_name)
        self._record(
            "get_module_dependencies",
            {"module_name": module_name},
            f"返回 {len(deps)} 条模块依赖边",
            [],
        )
        return deps

    def list_concepts(self) -> list[dict[str, Any]]:
        concepts = self.store.list_concepts()
        locators = [
            ev["locator"] for c in concepts for ev in c.get("evidence", [])[:2]
        ]
        self._record(
            "list_concepts",
            {},
            f"列出 {len(concepts)} 个候选概念",
            locators,
        )
        return concepts

    def read_source_evidence(
        self, file_path: str, start_line: int, end_line: int
    ) -> dict[str, Any]:
        """Read a bounded line range inside repo_root and return verified locator evidence."""
        if start_line < 1 or end_line < start_line:
            raise ValueError("行号范围无效")
        if end_line - start_line + 1 > MAX_SOURCE_READ_LINES:
            raise ValueError(f"单次读取行数不能超过 {MAX_SOURCE_READ_LINES} 行")
        if "\\" in file_path or file_path.startswith("/") or ".." in Path(file_path).parts:
            raise ValueError("源码路径必须为安全的仓库内相对路径")
        if self.repo_root is None:
            raise FileNotFoundError("当前 Code Graph 未绑定可读取的仓库根目录")

        target = (self.repo_root / file_path).resolve()
        if not target.is_relative_to(self.repo_root) or target.is_symlink() or not target.is_file():
            raise FileNotFoundError(f"源码文件不存在或超出仓库边界：{file_path}")

        all_lines = target.read_text(encoding="utf-8", errors="replace").splitlines()
        clamped_end = min(end_line, len(all_lines))
        if start_line > len(all_lines):
            raise ValueError("起始行号超出文件总行数")
        snippet = "\n".join(
            f"{idx}: {all_lines[idx - 1]}" for idx in range(start_line, clamped_end + 1)
        )
        locator = self.source_revision.format_locator(file_path, start_line, clamped_end)
        self._record(
            "read_source_evidence",
            {"file_path": file_path, "start_line": start_line, "end_line": clamped_end},
            f"读取 {file_path} 第 {start_line}-{clamped_end} 行",
            [locator],
        )
        return {
            "source_id": self.source_revision.source_id,
            "revision": self.source_revision.revision,
            "file_path": file_path,
            "start_line": start_line,
            "end_line": clamped_end,
            "locator": locator,
            "content": snippet,
        }

    def export_investigation_report(self) -> dict[str, Any]:
        """Return a structured, auditable record of all tool calls and verified evidence."""
        all_locators: list[str] = []
        all_unresolved: list[str] = []
        for entry in self._trace:
            all_locators.extend(entry.evidence_locators)
            all_unresolved.extend(entry.unresolved_notes)
        return {
            "source_id": self.source_revision.source_id,
            "adapter": self.source_revision.adapter,
            "revision": self.source_revision.revision,
            "tool_calls_count": len(self._trace),
            "verified_evidence_locators": list(dict.fromkeys(all_locators)),
            "unresolved_questions": list(dict.fromkeys(all_unresolved)),
            "trace": self.trace,
        }
