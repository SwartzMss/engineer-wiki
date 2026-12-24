# Raw Revision Impact Analysis

## Purpose

Raw Revision Impact Analysis compares the immutable Raw Source revisions cited by the currently published Wiki Snapshot with the currently configured and authorized Raw Sources. It maps verifiable changes back to Wiki pages and Evidence statements, then lets a maintainer select pages for a new Update Production Job.

It is a conservative navigation aid, not a semantic proof that a statement is wrong. It never edits Raw Sources or the published Wiki.

## Data flow

1. Resolve the current Published Head and its immutable Dependency / Visibility Manifests.
2. Require `kb.produce` and `raw.read` for every Raw Source used by the published Snapshot. Configuration drift is rejected before analysis.
3. Read each page's existing `path_dependencies[].evidence_refs` and resolve the matching Markdown footnote (ignoring illustrative footnotes inside fenced code blocks) to its statement excerpt and optional `file_sha256`.
4. Build a metadata-only catalog of each current local Raw Source. A Git branch / ref is resolved from the local clone; analysis does not fetch remote updates. The Filesystem adapter streams file bytes only to calculate SHA-256; it does not archive or return those bytes.
5. Compare each Evidence Revision with the current Source revision. At most 20 distinct historical Git revisions are reopened per Source in one analysis; excess revisions are reported as unknown rather than causing unbounded work.
   - **Git:** reopen the exact historical commit and compare old / current file Blob SHA values. A changed or deleted referenced file marks that Evidence as affected. If the historical commit cannot be reopened, impact is unknown.
   - **Filesystem:** the adapter does not retain historical file bytes. When the source inventory changes, compare the current file SHA-256 with the `file_sha256` recorded in the Evidence footnote. Missing file hash, missing file, or unreadable inventory is reported conservatively; the service never treats current bytes as historical bytes.
6. When `engineer-wiki-code-intel` is installed, changed source files are additionally propagated through the cached revision-pinned Code Graph (symbols, transitive callers, and candidate concepts) to surface indirect impacts, alongside Wiki health diagnostics (line-range drift, page freshness, and orphan pages).
7. Aggregate Evidence findings by Wiki page. A page is `affected` if at least one referenced file changed; otherwise it is `unknown` if one or more dependencies cannot be mapped or compared. Pages with only unchanged references are omitted from the affected-page list.
8. A maintainer selects affected and, when appropriate, unknown pages. The UI submits a normal `update` Production Job. The existing production API pins the then-current Published Head and Raw Revision Set; the resulting Candidate must pass the normal Lint, Source Verification, AI Review and human review path.

## API

`GET /api/v1/knowledge-bases/{knowledge_base_id}/raw-impact`

The response binds the analysis to `snapshot_id` and `release_sequence`, and includes:

- per-Source previous and current revisions, status and changed-file counts;
- affected / unknown Wiki pages;
- Evidence Source, Revision, Locator, Raw path and the cited statement excerpt;
- optional Code-Intel transitive propagation and Wiki diagnostics (line drift, freshness, orphan pages);
- explicit limitations and summary counts.

The endpoint requires `kb.produce` plus `raw.read` grants for the published Snapshot's Raw Source dependencies. It does not reveal absolute source locations or Raw Source file contents.

## Status semantics

| Status | Meaning |
|---|---|
| `affected` | A referenced Raw file changed or was deleted. |
| `unaffected` | The referenced Revision is still current, or the referenced file digest is unchanged. |
| `unknown` | Historical content, Evidence Locator, dependency classification, or file digest is insufficient to establish impact. |
| `changed_unreferenced` | The Source revision changed, but all comparable cited files remain identical. |

Git comparison is file-level (augmented by optional Code-Intel symbol/caller propagation and line-drift checks). A changed file is conservatively considered relevant to every Evidence Locator in that file; this does not claim the specific line range or paragraph changed semantically. Filesystem comparison is exact only when the Evidence includes `file_sha256`.

## Update boundary

- Selected paths are passed as `ProductionJobInput.selected_paths`; no special production path or alternate Candidate format is introduced.
- The UI sends the analyzed `snapshot_id`, `release_sequence`, and `expected_raw_revisions` as preconditions. The Job is created only if the existing Production Job transaction still sees that exact Head and Raw Revisions; otherwise the API returns `HEAD_CHANGED` or `RAW_REVISION_CHANGED` and the maintainer must refresh the analysis.
- The Job is pinned by the existing server-side production API to that Published Head and the current Raw Revision Set.
- A new Candidate is created in the existing isolated workspace and re-runs the existing validation / review pipeline.
- The analysis itself is read-only and does not modify the source, Wiki, manifests, or Evidence.
