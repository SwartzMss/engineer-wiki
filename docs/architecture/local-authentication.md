# Local Account Authentication

> Status: v1 local accounts, Argon2id login, opaque sessions, first-admin bootstrap, audited user management, server-derived Principal, KB Role / Raw Grant persistence, grant-management APIs, KB read gates, account-owned Run isolation and DeepQuery Worker Raw checks are implemented. Snapshot-derived Raw visibility and Candidate / Diff / Review / Publish authorization remain follow-up work.

## 1. Decision

Engineer Wiki v1 owns its user accounts and credentials. It does not require an external SSO, OIDC, LDAP, OAuth, or identity-provider service.

The authentication boundary remains provider-neutral:

- `LocalAccountProvider` authenticates a username and password against the instance account store.
- It returns a server-created `Principal`; callers never submit a trusted `principal_id`.
- Authorization consumes the Principal and evaluates KB Roles and Raw Source Grants separately.
- A future OIDC/LDAP adapter may implement the same interface without changing authorization or persisted audit identities.

The initial deployment target is a single self-hosted instance with SQLite. This is not a distributed identity service.

## 2. Account lifecycle

### 2.1 Bootstrap

- No public self-registration endpoint.
- The first administrator is created by the local CLI command `engineer-wiki-admin`.
- Bootstrap is permitted only when the account store contains no active administrator.
- The command prompts interactively for username and password; password input is hidden and never accepted as a command-line argument. The command refuses to create another enabled administrator.
- Bootstrap must run on the host with access to the instance runtime directory. It must not be exposed as an unauthenticated HTTP endpoint.
- Before the first account is created, the service retains the legacy read-only mode for migration compatibility. Keep an unbootstrapped instance on loopback or a trusted network and run bootstrap before exposing it to a wider network. After the first account exists, KB and Run APIs require a valid account session; disabling every account does not reopen anonymous access.
- If the instance already has an administrator, bootstrap refuses to create another one. Additional accounts are created by an authenticated administrator.

### 2.2 User management

V1 supports:

- Create user with a unique normalized username.
- List users without exposing password hashes or session secrets.
- Enable / disable account; disabling revokes all active sessions and cannot disable the last enabled system administrator.
- Reset password by an administrator; reset revokes all active sessions.
- Change own password after verifying the current password.
- Revoke all active sessions for a user.
- List users and account status without exposing password hashes or session secrets.

Email address, phone number, public invitation, self-service recovery, and external identity linking are out of scope for v1. Username is the stable human-facing login identifier; the immutable internal user ID is the Principal subject.

### 2.3 Password policy and storage

- Store only an Argon2id password hash using a maintained implementation (`argon2-cffi`); never store plaintext or reversible encryption.
- Use library-generated salts and current recommended Argon2id parameters. Persist the encoded hash so parameters can be upgraded on successful login.
- Enforce a minimum password length of 12 characters; allow long passphrases and password managers. Do not impose arbitrary composition rules or silent truncation.
- Passwords and hashes must never appear in API responses, logs, audit events, URLs, exception messages, or telemetry.
- Login errors must not reveal whether a username exists.
- Apply per-account and per-client throttling to login attempts, with bounded temporary lockout/backoff. Do not permanently lock an account solely due to unauthenticated requests.

## 3. Browser session

- Successful login creates a cryptographically random opaque session token (at least 256 bits).
- Store only a SHA-256 digest of the token in SQLite; return the raw token only in the cookie.
- Cookie: `HttpOnly`, `SameSite=Lax`, `Path=/`, and `Secure` on HTTPS. Use a host-only cookie; do not use a broad Domain attribute.
- Session rows bind to user ID, creation time, last-seen time, expiry, and revocation state.
- Rotate the session on login and password change. Logout revokes the current session. Admin reset/disable can revoke all sessions for that account.
- Enforce idle and absolute expiry server-side. The browser cannot extend a session by editing cookie contents.
- State-changing requests require same-origin validation and a CSRF token/header. CORS must not become an authentication bypass.
- Login, logout, session inspection, and password change return `Cache-Control: no-store`.
- The existing anonymous browser owner remains only a legacy owner for old Run / Chat data. It is never silently upgraded to an authenticated user or an approval Principal.

## 4. Runtime endpoints implemented in the first authentication slice

- `POST /api/v1/auth/login`: validates local username/password and issues an opaque session.
- `GET /api/v1/auth/session`: returns the current authenticated account or `authenticated: false`, plus `setup_required` before bootstrap.
- `POST /api/v1/auth/logout`: revokes the current session and requires same-origin plus double-submit CSRF validation.
- `GET /api/v1/admin/users` / `POST /api/v1/admin/users`: list and create local accounts.
- `PATCH /api/v1/admin/users/{user_id}`: enable / disable an account.
- `POST /api/v1/admin/users/{user_id}/password-reset`: reset a password and revoke sessions.
- Login errors are generic; failed attempts are throttled per normalized username and client address.
- Sessions have a 12-hour idle timeout and a 30-day absolute timeout. Only the SHA-256 digest of the session token is persisted.

Once account mode is active, Reader / Search / Graph / Page / Asset and chat / Run APIs require `kb.read`; Chat and Run ownership is bound to the immutable local user ID rather than the anonymous browser owner. DeepQuery Worker resolves the Run owner server-side, builds its Raw Catalog only from currently granted Sources, and rechecks `raw.read` before every search, materialization and final citation. Run, session and Evidence reads recheck current grants, so revocation blocks previously stored Raw-derived answers and previews. System administrators receive `kb.read` for administration but never receive `raw.read` implicitly.

## 5. Principal and authorization boundary

A successful authentication resolves to a server-trusted Principal:

```json
{
  "principal_id": "principal_<stable-id>",
  "issuer": "engineer-wiki-local",
  "subject": "user_<immutable-id>",
  "display_name": "Reviewer"
}
```

The client may receive display-safe identity fields, but may not choose or override `principal_id`, issuer, subject, roles, or Raw Grants.

Authentication answers **who is signed in**. Authorization answers **what that Principal may do**. They remain separate:

- KB Role grants reader, producer, reviewer, publisher, or admin capabilities per Knowledge Base.
- Raw Source Grant independently grants `raw.read` for a specific Principal + KB + Source.
- `kb.dependency.reduce` and `kb.declassify` remain explicit special permissions.
- Admin does not imply Raw read, reviewer, publisher, or declassification unless those grants are separately assigned.
- Every API, Worker materialization, Candidate / Diff / Report read, Review, Approval, Publish, and Rollback path performs server-side authorization.

## 6. Data model

Logical tables (SQLite schema v9 is implemented for the authorization tables):

- `users`: immutable user ID, normalized username, display name, encoded password hash, enabled state, timestamps.
- `raw_source_grants`: Principal + Knowledge Base + allow-listed Raw Source + `raw.read`.
- `principal_permissions`: explicit `kb.dependency.reduce` / `kb.declassify` grants.
- `audit_events`: actor Principal, action, target, outcome, reason, metadata and timestamp.
- `auth_sessions`: session ID, user ID, token digest, CSRF token digest, created / last-seen / expires timestamps, revoked timestamp.
- `login_attempts` or equivalent bounded throttle state: normalized account key, client bucket, failure window and retry-after.
- `principal_kb_roles`: Principal + Knowledge Base + Role.
- `raw_source_grants`: Principal + Knowledge Base + Raw Source + permission.
- `principal_permissions`: explicit special permissions such as `kb.dependency.reduce` and `kb.declassify`, if not represented by a dedicated grant table.
- `audit_events`: actor Principal, action, target, outcome, reason, timestamp and relevant immutable artifact IDs; never credentials or session tokens.

All authorization mutations are auditable and take effect on the next request. Revocation must not be cached beyond the request.

## 7. API surface

Proposed v1 endpoints:

- `POST /api/v1/auth/login`
- `POST /api/v1/auth/logout`
- `GET /api/v1/auth/session`
- `POST /api/v1/auth/password`
- `GET /api/v1/admin/users`
- `POST /api/v1/admin/users`
- `PATCH /api/v1/admin/users/{user_id}`
- `POST /api/v1/admin/users/{user_id}/password-reset`
- `GET /api/v1/admin/users/{user_id}/sessions`
- `DELETE /api/v1/admin/users/{user_id}/sessions`

These endpoints are subject to explicit route-level permissions. The first administrator bootstrap is a local CLI operation, not an HTTP endpoint.

## 8. Migration and compatibility

- Extend the existing SQLite schema transactionally; do not create a second database and do not discard Run / Chat / browser identity data.
- Existing anonymous browser identities and their legacy-owned Run / Chat records remain isolated and are not assigned to the first administrator.
- During the transition, unauthenticated read-only access may be retained only for an explicitly configured single-user local mode. Network/multi-user deployments must fail closed for protected content and all production, review, approval, and publish operations until local accounts are initialized.
- Do not infer that `127.0.0.1` is safe when the service is reachable through a reverse proxy or tunnel. Deployment mode must be explicit and validated.
- Existing APIs must not treat a missing session as the legacy owner for any protected operation.

## 9. Security acceptance tests

1. Bootstrap succeeds exactly once and refuses to run when an administrator already exists.
2. Password hashes are Argon2id; plaintext passwords never appear in SQLite, logs, events, or API output.
3. Unknown username and wrong password return indistinguishable public errors.
4. Login rotates the prior anonymous/browser session and creates a new opaque session.
5. Expired, revoked, disabled-user, and password-reset sessions are rejected.
6. Cookie flags and CSRF / Origin checks protect state-changing routes.
7. User A cannot read User B's protected sessions, Runs, Candidate, reports, or Raw-derived content by guessing IDs or calling APIs directly.
8. Admin account management does not implicitly grant Raw Source read or declassification.
9. Legacy anonymous Run / Chat data remains inaccessible to new accounts unless explicitly migrated under an audited, operator-approved procedure.
10. Schema upgrade is transactional and preserves all existing rows and indexes.

## 10. Out of scope

External SSO/OIDC/LDAP, MFA/TOTP, public registration, email-based recovery, multi-instance shared identity, and fine-grained page ACL are deferred. The provider interface must leave room for these without requiring them in the self-hosted v1.


## 8. Remaining authorization boundary

The current runtime slice does not yet provide Snapshot Visibility Manifest filtering for Wiki pages derived from restricted Raw Sources. Reader / Search / Graph currently enforce the Knowledge Base role, while per-page Raw-derived visibility must be connected to the immutable Visibility Manifest introduced by the publication workflow. Candidate, Diff, Review, Approval, Publish and Rollback endpoints must also enforce their respective permissions when those APIs are implemented. These are explicit follow-up requirements; do not infer that KB-level read permission alone proves Raw-derived page visibility.
