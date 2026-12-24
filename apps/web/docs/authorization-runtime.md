# Web Authorization Runtime (Phase 2)

## Account provisioning and administration

- Initialize the first administrator with `engineer-wiki-admin`.
- Create local accounts with `engineer-wiki-user --username <username> --admin-username <admin> --reason "<reason>"`. The CLI authenticates the named system administrator, prompts for the administrator password and the new user's password, and can create another administrator with `--is-admin`.
- System administrators can also use the authenticated `/api/v1/admin/users` APIs to list and create accounts, enable / disable accounts, and reset passwords. Every mutation requires a reason, same-origin validation, and the session CSRF token.
- Disabling an account or resetting its password revokes its active sessions. The last enabled system administrator cannot be disabled.
- User creation, enable / disable, and password reset are recorded in the SQLite `audit_events` table in the same transaction as the mutation. System administrators can inspect the bounded event list at `/api/v1/admin/audit-events`.
- Grant the account a Knowledge Base role and any required Raw Source grants through the authenticated `/api/v1/admin/knowledge-bases/{knowledge_base_id}/principals/{user_id}/roles` and `/raw-sources/{raw_source_id}` endpoints. Creating an account does not implicitly grant access.

## Enforced in this change

- Browser access to the Knowledge Base catalog and all Reader, Search, Graph, page, asset, Chat, Query Run, and DeepQuery Run APIs requires a valid local account session.
- A Knowledge Base is listed only when the authenticated Principal currently has `kb.read`. Direct requests are checked again at the API boundary; hiding a Knowledge Base in the UI is not an authorization control.
- Raw Source definitions are omitted from catalog and detail responses unless the Principal has the matching `raw.read` grant. `kb.read` does not imply `raw.read`.
- Query and Chat ownership is bound to the server-derived `principal_id`, not the legacy browser identity cookie. The existing owner foreign-key registry stores Principal IDs with a null browser-token hash; cookie lookup can never resolve them. Knowing another user's Chat / Run / Evidence ID does not grant access.
- Mutating authenticated API calls require the session CSRF token and same-origin validation.
- DeepQuery creation stores a server-side authorization snapshot containing the submitting Principal ID and the exact configured Raw Source IDs. The Worker requires this snapshot to match the persisted Run owner and current Knowledge Base configuration before execution.
- Query and DeepQuery Workers resolve the persisted Run owner back to an enabled local Principal. They recheck current KB / Raw grants and the current configuration during execution checkpoints. A revoked grant or changed Raw allow-list stops the Worker. Legacy browser-owned queued Runs and DeepQuery Runs without a valid authorization snapshot fail closed.
- DeepQuery parent context is owner-scoped. The parent and every ancestor in the investigation chain must belong to the same Principal, use the same Wiki Snapshot, and contain a valid Raw Source authorization snapshot consistent with their stored result. Parent Raw grants are rechecked before their context is reused.

## Current runtime status (Published Snapshots & Manifests)

The production Head (`knowledge_base_heads`), immutable Snapshot Artifact Store, Dependency / Visibility Manifests, and Candidate / Review / Publish / Rollback APIs are now **fully implemented**.

- Reader, Search, Graph, Query, DeepQuery, and Release history resolve the immutable Published Snapshot and its Visibility Manifest (`kb_readers`, `source_intersection`, or `quarantined`).
- Under `source_intersection`, readers must hold `kb.read` plus `raw.read` for every Raw Source in the Snapshot's Dependency Manifest; `quarantined` Snapshots fail closed for normal reading.
- System-level special permissions (`kb.declassify`, `kb.dependency.reduce`) can only be granted or revoked by a system administrator; non-system KB admins cannot self-grant `raw.read` or non-reader roles.

## Follow-up acceptance

1. A published Snapshot must be resolved with its immutable `snapshot_id` and `visibility_manifest_id`.
2. Unknown or quarantined classification must fail closed for Reader, Search, Graph, Query, Citation, Diff, reports, and exports.
3. Under `source_intersection`, a Reader must hold `kb.read` and `raw.read` for every Raw Source in that Snapshot's dependency manifest.
4. Implemented: a `kb_readers` Head is served only when its current Release traces to either a successful Initial Import request plus its `kb.initial_import` authorization audit event, or an immutable `approve` Review Decision whose Candidate, Review Round, Snapshot and Visibility Manifest all match exactly. Rollback must trace to the exact approved target Release; missing or mismatched provenance fails closed with `VISIBILITY_APPROVAL_INVALID`.
5. Historical Run / Candidate / Evidence references must be checked against their pinned manifests and the Principal's current grants; revoked grants must not be restored by historical approvals.
