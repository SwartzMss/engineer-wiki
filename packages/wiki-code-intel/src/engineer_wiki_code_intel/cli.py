"""CLI for Engineer Wiki Code Intelligence PoC (Issue #14)."""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path

from .analyzer import extract_code_graph
from .concepts import discover_concepts
from .impact import analyze_changed_files_impact, git_changed_files
from .investigation import CodeInvestigationSession
from .store import CodeGraphStore


def build_index(
    repo: Path,
    db: Path,
    *,
    source_id: str = "local-repo",
    prefer_git: bool = True,
) -> dict:
    started = time.perf_counter()
    snapshot = extract_code_graph(repo, source_id=source_id, prefer_git=prefer_git)
    extract_ms = round((time.perf_counter() - started) * 1000.0, 2)

    t_concepts = time.perf_counter()
    concepts = discover_concepts(snapshot)
    concept_ms = round((time.perf_counter() - t_concepts) * 1000.0, 2)

    t_store = time.perf_counter()
    store = CodeGraphStore(db)
    stats = store.write_snapshot(snapshot, concepts)
    store_ms = round((time.perf_counter() - t_store) * 1000.0, 2)

    total_ms = round((time.perf_counter() - started) * 1000.0, 2)
    stats["timings_ms"] = {
        "extract": extract_ms,
        "concepts": concept_ms,
        "sqlite_write": store_ms,
        "total": total_ms,
    }
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Engineer Wiki Code Intelligence PoC CLI (Issue #14)"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_idx = sub.add_parser("index", help="解析源码仓库并构建 SQLite Code Graph 与候选概念索引")
    p_idx.add_argument("--repo", type=Path, required=True)
    p_idx.add_argument("--db", type=Path, required=True)
    p_idx.add_argument("--source-id", default="local-repo")
    p_idx.add_argument("--no-git", action="store_true", help="强制使用 Filesystem Revision v1")

    p_find = sub.add_parser("find-symbol", help="按名称检索符号并输出绑定 Revision 的源码证据")
    p_find.add_argument("--db", type=Path, required=True)
    p_find.add_argument("query")
    p_find.add_argument("--limit", type=int, default=20)

    p_trace = sub.add_parser("trace", help="跨文件追踪调用链并输出可审计的工具调用记录")
    p_trace.add_argument("--db", type=Path, required=True)
    p_trace.add_argument("--repo", type=Path, default=None)
    p_trace.add_argument("symbol_id")
    p_trace.add_argument("--direction", choices=["callees", "callers"], default="callees")
    p_trace.add_argument("--depth", type=int, default=4)

    p_concepts = sub.add_parser("concepts", help="列出基于源码证据发现的候选架构概念")
    p_concepts.add_argument("--db", type=Path, required=True)

    p_imp = sub.add_parser("impact", help="分析变更文件或 Git Diff 对符号、概念和 Wiki 页面的保守影响")
    p_imp.add_argument("--db", type=Path, required=True)
    p_imp.add_argument("--repo", type=Path, default=None)
    p_imp.add_argument("--base-ref", default=None, help="Git diff 基准提交")
    p_imp.add_argument("--head-ref", default="HEAD", help="Git diff 目标提交")
    p_imp.add_argument("--changed-file", action="append", default=[], help="手动指定变更的相对文件路径（可重复）")
    p_imp.add_argument("--wiki-root", type=Path, default=None, help="可选：映射受影响的 Wiki 页面")
    p_imp.add_argument("--depth", type=int, default=3)

    args = parser.parse_args(argv)

    if args.command == "index":
        result = build_index(
            args.repo,
            args.db,
            source_id=args.source_id,
            prefer_git=not args.no_git,
        )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    store = CodeGraphStore(args.db)

    if args.command == "find-symbol":
        session = CodeInvestigationSession(store)
        matches = session.find_symbol(args.query, limit=args.limit)
        print(
            json.dumps(
                {"matches": matches, "investigation": session.export_investigation_report()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "trace":
        session = CodeInvestigationSession(store, repo_root=args.repo)
        result = session.trace_call_chain(
            args.symbol_id, direction=args.direction, max_depth=args.depth
        )
        print(
            json.dumps(
                {"trace_result": result, "investigation": session.export_investigation_report()},
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.command == "concepts":
        print(json.dumps(store.list_concepts(), ensure_ascii=False, indent=2))
        return 0

    changed = list(args.changed_file)
    if args.base_ref:
        repo_path = args.repo or Path(store.metadata().root_path)
        changed.extend(git_changed_files(repo_path, args.base_ref, args.head_ref))
    impact = analyze_changed_files_impact(
        store,
        changed,
        wiki_root=args.wiki_root,
        max_propagation_depth=args.depth,
    )
    print(json.dumps(impact, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
