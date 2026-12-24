from __future__ import annotations

import json
import sqlite3
import uuid
from dataclasses import dataclass

from pydantic import BaseModel, ConfigDict, Field

from .run_store import RunStore, _timestamp


@dataclass(frozen=True)
class Principal:
    """Server-authenticated identity. Never construct this from request payload fields."""

    principal_id: str
    issuer: str
    subject: str
    display_name: str
    user_id: str
    is_system_admin: bool

    @classmethod
    def from_user(cls, user: dict) -> "Principal":
        user_id = str(user["user_id"])
        return cls(
            principal_id=f"principal_{user_id.removeprefix('user_')}",
            issuer="engineer-wiki-local",
            subject=user_id,
            display_name=str(user["display_name"]),
            user_id=user_id,
            is_system_admin=bool(user["is_admin"]),
        )

    def public_dict(self) -> dict[str, str | bool]:
        return {
            "principal_id": self.principal_id,
            "issuer": self.issuer,
            "subject": self.subject,
            "display_name": self.display_name,
            "is_system_admin": self.is_system_admin,
        }


class RoleAssignmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    role: str = Field(min_length=1, max_length=32)
    reason: str | None = Field(default=None, max_length=1000)


class RawGrantRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    reason: str = Field(min_length=1, max_length=1000)


class SpecialPermissionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    permission: str = Field(min_length=1, max_length=64)
    reason: str = Field(min_length=1, max_length=1000)


class AuthorizationDenied(RuntimeError):
    def __init__(self, permission: str) -> None:
        super().__init__(f"缺少权限：{permission}")
        self.permission = permission


class AuthorizationStore:
    """SQLite-backed KB roles, explicit Raw grants and special permissions."""

    ROLE_PERMISSIONS = {
        "reader": frozenset({"kb.read"}),
        "producer": frozenset({"kb.read", "kb.produce"}),
        "reviewer": frozenset({"kb.read", "kb.review"}),
        "publisher": frozenset({"kb.read", "kb.publish"}),
        # KB admin manages KB policy; this does not imply raw.read.
        "admin": frozenset({"kb.read", "kb.admin", "kb.import",
                            "kb.manage_roles", "kb.manage_raw_grants"}),
    }
    ROLES = frozenset(ROLE_PERMISSIONS)
    SPECIAL_PERMISSIONS = frozenset({"kb.dependency.reduce", "kb.declassify"})

    def __init__(self, run_store: RunStore) -> None:
        self.run_store = run_store

    @staticmethod
    def _audit(
        connection: sqlite3.Connection,
        actor: Principal,
        action: str,
        target_type: str,
        target_id: str,
        outcome: str,
        reason: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        connection.execute(
            """INSERT INTO audit_events
               (event_id,actor_principal_id,action,target_type,target_id,outcome,
                reason,metadata_json,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("audit_" + uuid.uuid4().hex, actor.principal_id, action, target_type,
             target_id, outcome, reason, json.dumps(metadata or {}, sort_keys=True),
             _timestamp()),
        )

    def resolve_active_principal(self, principal_id: str) -> Principal | None:
        """Resolve a persisted run owner to an enabled local Principal.

        This is only for trusted Worker use: the ID comes from the Run row, never
        from an HTTP request. Browser-owner IDs and legacy runs fail closed.
        """
        if (
            not isinstance(principal_id, str)
            or len(principal_id) != 42
            or not principal_id.startswith("principal_")
            or any(char not in "0123456789abcdef" for char in principal_id[10:])
        ):
            return None
        user_id = "user_" + principal_id[10:]
        with self.run_store._connection() as connection:
            row = connection.execute(
                "SELECT user_id,display_name,is_admin,enabled FROM users WHERE user_id=?",
                (user_id,),
            ).fetchone()
        if row is None or not row["enabled"]:
            return None
        return Principal.from_user(dict(row))

    def roles_for(self, principal: Principal, knowledge_base_id: str) -> list[str]:
        with self.run_store._connection() as connection:
            rows = connection.execute(
                """SELECT role FROM principal_kb_roles
                   WHERE principal_id=? AND knowledge_base_id=? ORDER BY role""",
                (principal.principal_id, knowledge_base_id),
            ).fetchall()
        return [row["role"] for row in rows]

    def has_kb_permission(
        self, principal: Principal, knowledge_base_id: str, permission: str
    ) -> bool:
        if permission == "raw.read":
            return False
        # The bootstrap administrator can administer and read Wiki content, but
        # Raw Source access remains an explicit, independently revocable grant.
        if principal.is_system_admin and permission == "kb.read":
            return True
        roles = self.roles_for(principal, knowledge_base_id)
        if any(permission in self.ROLE_PERMISSIONS[role] for role in roles):
            return True
        if permission not in self.SPECIAL_PERMISSIONS:
            return False
        with self.run_store._connection() as connection:
            row = connection.execute(
                """SELECT 1 FROM principal_permissions
                   WHERE principal_id=? AND knowledge_base_id=? AND permission=?
                     AND revoked_at IS NULL""",
                (principal.principal_id, knowledge_base_id, permission),
            ).fetchone()
        return row is not None

    def has_raw_read(
        self, principal: Principal, knowledge_base_id: str, raw_source_id: str
    ) -> bool:
        with self.run_store._connection() as connection:
            row = connection.execute(
                """SELECT 1 FROM raw_source_grants
                   WHERE principal_id=? AND knowledge_base_id=? AND raw_source_id=?
                     AND permission='raw.read' AND revoked_at IS NULL""",
                (principal.principal_id, knowledge_base_id, raw_source_id),
            ).fetchone()
        return row is not None

    def require_kb_permission(
        self, principal: Principal, knowledge_base_id: str, permission: str
    ) -> None:
        if not self.has_kb_permission(principal, knowledge_base_id, permission):
            raise AuthorizationDenied(permission)

    def require_raw_read(
        self, principal: Principal, knowledge_base_id: str, raw_source_id: str
    ) -> None:
        if not self.has_raw_read(principal, knowledge_base_id, raw_source_id):
            raise AuthorizationDenied("raw.read")

    def _require_manage_in_tx(
        self,
        connection: sqlite3.Connection,
        actor: Principal,
        knowledge_base_id: str,
        *,
        permission: str = "kb.manage_roles",
        require_system_admin: bool = False,
    ) -> bool:
        """Verify live user enabled/admin status and KB manage permission on `connection`."""
        row = connection.execute(
            "SELECT enabled,is_admin FROM users WHERE user_id=?",
            (actor.user_id,),
        ).fetchone()
        if row is None or not row["enabled"]:
            raise AuthorizationDenied("system.admin" if require_system_admin else permission)
        is_sys_admin = bool(row["is_admin"])
        if is_sys_admin:
            return True
        if require_system_admin:
            raise AuthorizationDenied("system.admin")
        roles = [
            r["role"]
            for r in connection.execute(
                """SELECT role FROM principal_kb_roles
                   WHERE principal_id=? AND knowledge_base_id=?""",
                (actor.principal_id, knowledge_base_id),
            ).fetchall()
        ]
        if any(permission in self.ROLE_PERMISSIONS[role] for role in roles):
            return False
        raise AuthorizationDenied(permission)

    def require_manage(
        self,
        actor: Principal,
        knowledge_base_id: str,
        *,
        permission: str = "kb.manage_roles",
        require_system_admin: bool = False,
    ) -> bool:
        with self.run_store._connection() as connection:
            return self._require_manage_in_tx(
                connection,
                actor,
                knowledge_base_id,
                permission=permission,
                require_system_admin=require_system_admin,
            )

    def _require_manage(self, actor: Principal, knowledge_base_id: str) -> None:
        self.require_manage(actor, knowledge_base_id, permission="kb.manage_roles")

    @staticmethod
    def _require_target(connection: sqlite3.Connection, user_id: str) -> None:
        row = connection.execute(
            "SELECT 1 FROM users WHERE user_id=?", (user_id,)
        ).fetchone()
        if row is None:
            raise ValueError("目标用户不存在")

    def grant_role(
        self, actor: Principal, user_id: str, knowledge_base_id: str, role: str,
        reason: str | None = None,
    ) -> None:
        if role not in self.ROLES:
            raise ValueError("未知 Knowledge Base Role")
        with self.run_store._transaction() as connection:
            is_sys_admin = self._require_manage_in_tx(
                connection, actor, knowledge_base_id, permission="kb.manage_roles"
            )
            if not is_sys_admin and actor.user_id == user_id and role != "reader":
                raise AuthorizationDenied("kb.role.self_escalation_forbidden")
            self._require_target(connection, user_id)
            target_principal_id = f"principal_{user_id.removeprefix('user_')}"
            now = _timestamp()
            connection.execute(
                """INSERT INTO principal_kb_roles
                   (principal_id,user_id,knowledge_base_id,role,granted_by,created_at,updated_at)
                   VALUES (?,?,?,?,?,?,?)
                   ON CONFLICT(principal_id,knowledge_base_id,role) DO UPDATE SET
                     user_id=excluded.user_id,granted_by=excluded.granted_by,
                     updated_at=excluded.updated_at""",
                (target_principal_id, user_id, knowledge_base_id, role,
                 actor.principal_id, now, now),
            )
            self._audit(connection, actor, "kb.role.grant", "principal",
                        target_principal_id, "changed", reason,
                        {"knowledge_base_id": knowledge_base_id, "role": role})

    def revoke_role(
        self, actor: Principal, user_id: str, knowledge_base_id: str, role: str,
        reason: str | None = None,
    ) -> bool:
        if role not in self.ROLES:
            raise ValueError("未知 Knowledge Base Role")
        target_principal_id = f"principal_{user_id.removeprefix('user_')}"
        with self.run_store._transaction() as connection:
            self._require_manage_in_tx(
                connection, actor, knowledge_base_id, permission="kb.manage_roles"
            )
            cursor = connection.execute(
                """DELETE FROM principal_kb_roles
                   WHERE principal_id=? AND user_id=? AND knowledge_base_id=? AND role=?""",
                (target_principal_id, user_id, knowledge_base_id, role),
            )
            if cursor.rowcount:
                self._audit(connection, actor, "kb.role.revoke", "principal",
                            target_principal_id, "changed", reason,
                            {"knowledge_base_id": knowledge_base_id, "role": role})
            return bool(cursor.rowcount)

    def grant_raw_read(
        self, actor: Principal, user_id: str, knowledge_base_id: str,
        raw_source_id: str, reason: str | None = None,
    ) -> None:
        if not reason or not reason.strip():
            raise ValueError("授予 Raw Source 权限必须填写原因")
        target_principal_id = f"principal_{user_id.removeprefix('user_')}"
        with self.run_store._transaction() as connection:
            is_sys_admin = self._require_manage_in_tx(
                connection, actor, knowledge_base_id, permission="kb.manage_raw_grants"
            )
            if not is_sys_admin and actor.user_id == user_id:
                raise AuthorizationDenied("raw.read.self_grant_forbidden")
            self._require_target(connection, user_id)
            now = _timestamp()
            connection.execute(
                """INSERT INTO raw_source_grants
                   (grant_id,principal_id,user_id,knowledge_base_id,raw_source_id,
                    permission,granted_by,created_at,revoked_at)
                   VALUES (?,?,?,?,?,'raw.read',?,?,NULL)
                   ON CONFLICT(principal_id,knowledge_base_id,raw_source_id,permission)
                   DO UPDATE SET user_id=excluded.user_id,granted_by=excluded.granted_by,
                     created_at=excluded.created_at,revoked_at=NULL""",
                ("grant_" + uuid.uuid4().hex, target_principal_id, user_id,
                 knowledge_base_id, raw_source_id, actor.principal_id, now),
            )
            self._audit(connection, actor, "raw.grant", "raw_source",
                        f"{knowledge_base_id}/{raw_source_id}", "changed", reason,
                        {"principal_id": target_principal_id, "permission": "raw.read"})

    def revoke_raw_read(
        self, actor: Principal, user_id: str, knowledge_base_id: str,
        raw_source_id: str, reason: str | None = None,
    ) -> bool:
        if not reason or not reason.strip():
            raise ValueError("撤销 Raw Source 权限必须填写原因")
        target_principal_id = f"principal_{user_id.removeprefix('user_')}"
        with self.run_store._transaction() as connection:
            self._require_manage_in_tx(
                connection, actor, knowledge_base_id, permission="kb.manage_raw_grants"
            )
            cursor = connection.execute(
                """UPDATE raw_source_grants SET revoked_at=?
                   WHERE principal_id=? AND user_id=? AND knowledge_base_id=?
                     AND raw_source_id=? AND permission='raw.read' AND revoked_at IS NULL""",
                (_timestamp(), target_principal_id, user_id, knowledge_base_id, raw_source_id),
            )
            if cursor.rowcount:
                self._audit(connection, actor, "raw.revoke", "raw_source",
                            f"{knowledge_base_id}/{raw_source_id}", "changed", reason,
                            {"principal_id": target_principal_id, "permission": "raw.read"})
            return bool(cursor.rowcount)

    def grant_special_permission(
        self, actor: Principal, user_id: str, knowledge_base_id: str,
        permission: str, reason: str,
    ) -> None:
        if permission not in self.SPECIAL_PERMISSIONS:
            raise ValueError("未知特殊权限")
        if not reason or not reason.strip():
            raise ValueError("授予特殊权限必须填写原因")
        target_principal_id = f"principal_{user_id.removeprefix('user_')}"
        with self.run_store._transaction() as connection:
            self._require_manage_in_tx(
                connection, actor, knowledge_base_id, require_system_admin=True
            )
            self._require_target(connection, user_id)
            now = _timestamp()
            connection.execute(
                """INSERT INTO principal_permissions
                   (principal_id,user_id,knowledge_base_id,permission,granted_by,created_at,revoked_at)
                   VALUES (?,?,?,?,?,?,NULL)
                   ON CONFLICT(principal_id,knowledge_base_id,permission) DO UPDATE SET
                     user_id=excluded.user_id,granted_by=excluded.granted_by,
                     created_at=excluded.created_at,revoked_at=NULL""",
                (target_principal_id, user_id, knowledge_base_id, permission,
                 actor.principal_id, now),
            )
            self._audit(connection, actor, "permission.grant", "principal",
                        target_principal_id, "changed", reason,
                        {"knowledge_base_id": knowledge_base_id, "permission": permission})

    def revoke_special_permission(
        self, actor: Principal, user_id: str, knowledge_base_id: str,
        permission: str, reason: str,
    ) -> bool:
        if permission not in self.SPECIAL_PERMISSIONS:
            raise ValueError("未知特殊权限")
        if not reason or not reason.strip():
            raise ValueError("撤销特殊权限必须填写原因")
        target_principal_id = f"principal_{user_id.removeprefix('user_')}"
        with self.run_store._transaction() as connection:
            self._require_manage_in_tx(
                connection, actor, knowledge_base_id, require_system_admin=True
            )
            cursor = connection.execute(
                """UPDATE principal_permissions SET revoked_at=?
                   WHERE principal_id=? AND user_id=? AND knowledge_base_id=?
                     AND permission=? AND revoked_at IS NULL""",
                (_timestamp(), target_principal_id, user_id, knowledge_base_id, permission),
            )
            if cursor.rowcount:
                self._audit(connection, actor, "permission.revoke", "principal",
                            target_principal_id, "changed", reason,
                            {"knowledge_base_id": knowledge_base_id, "permission": permission})
            return bool(cursor.rowcount)

    def list_audit_events(self, limit: int = 100) -> list[dict]:
        with self.run_store._connection() as connection:
            rows = connection.execute(
                """SELECT event_id,actor_principal_id,action,target_type,target_id,
                          outcome,reason,metadata_json,created_at
                   FROM audit_events ORDER BY created_at DESC,event_id DESC LIMIT ?""",
                (max(1, min(limit, 500)),),
            ).fetchall()
        return [{**dict(row), "metadata": json.loads(row["metadata_json"])} for row in rows]

    def list_kb_access(
        self,
        actor: Principal,
        knowledge_base_id: str,
        configured_raw_sources: list[dict],
    ) -> dict:
        """Return safe per-user RBAC, raw.read, and special permission matrix for one KB."""
        allowed_source_ids = {item["id"] for item in configured_raw_sources}
        with self.run_store._connection() as connection:
            is_sys_admin = self._require_manage_in_tx(
                connection, actor, knowledge_base_id, permission="kb.manage_roles"
            )
            users = connection.execute(
                """SELECT user_id,username,display_name,is_admin,enabled
                   FROM users ORDER BY created_at ASC,username_key ASC"""
            ).fetchall()
            role_rows = connection.execute(
                """SELECT principal_id,role FROM principal_kb_roles
                   WHERE knowledge_base_id=? ORDER BY role""",
                (knowledge_base_id,),
            ).fetchall()
            raw_rows = connection.execute(
                """SELECT principal_id,raw_source_id FROM raw_source_grants
                   WHERE knowledge_base_id=? AND permission='raw.read' AND revoked_at IS NULL
                   ORDER BY raw_source_id""",
                (knowledge_base_id,),
            ).fetchall()
            special_rows = connection.execute(
                """SELECT principal_id,permission FROM principal_permissions
                   WHERE knowledge_base_id=? AND revoked_at IS NULL
                   ORDER BY permission""",
                (knowledge_base_id,),
            ).fetchall()

        roles_by_principal: dict[str, list[str]] = {}
        for row in role_rows:
            roles_by_principal.setdefault(row["principal_id"], []).append(row["role"])

        raw_by_principal: dict[str, list[str]] = {}
        for row in raw_rows:
            if row["raw_source_id"] in allowed_source_ids:
                raw_by_principal.setdefault(row["principal_id"], []).append(row["raw_source_id"])

        special_by_principal: dict[str, list[str]] = {}
        for row in special_rows:
            special_by_principal.setdefault(row["principal_id"], []).append(row["permission"])

        principals = []
        for user in users:
            user_id = str(user["user_id"])
            principal_id = f"principal_{user_id.removeprefix('user_')}"
            user_roles = roles_by_principal.get(principal_id, [])
            user_raw = raw_by_principal.get(principal_id, [])
            user_special = special_by_principal.get(principal_id, [])
            enabled = bool(user["enabled"])
            # Delegated KB admins should not enumerate unrelated disabled instance accounts
            # or discover which accounts hold global system-admin privileges.
            if not is_sys_admin and not enabled and not (user_roles or user_raw or user_special):
                continue
            principals.append({
                "user_id": user_id,
                "principal_id": principal_id,
                "username": str(user["username"]),
                "display_name": str(user["display_name"]),
                "is_admin": bool(user["is_admin"]) if is_sys_admin else False,
                "enabled": enabled,
                "roles": user_roles,
                "raw_sources": user_raw,
                "special_permissions": user_special,
            })

        return {
            "knowledge_base_id": knowledge_base_id,
            "configured_raw_sources": configured_raw_sources,
            "available_roles": sorted(self.ROLES),
            "available_special_permissions": sorted(self.SPECIAL_PERMISSIONS) if is_sys_admin else [],
            "principals": principals,
        }
