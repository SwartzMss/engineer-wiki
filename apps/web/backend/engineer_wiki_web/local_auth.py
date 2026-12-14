from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .run_store import RunStore, _timestamp

_USERNAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{2,63}$")
_MIN_PASSWORD_LENGTH = 12
_MAX_PASSWORD_LENGTH = 1024
_IDLE_TTL = timedelta(hours=12)
_ABSOLUTE_TTL = timedelta(days=30)
_LOGIN_WINDOW = timedelta(minutes=15)
_MAX_LOGIN_FAILURES = 10
_PASSWORDS = PasswordHasher()
_DUMMY_HASH = _PASSWORDS.hash(secrets.token_urlsafe(32))


class LoginRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=_MAX_PASSWORD_LENGTH)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        normalized = value.strip()
        if not _USERNAME_RE.fullmatch(normalized):
            raise ValueError("用户名必须为 3–64 位字母、数字、点、下划线或连字符")
        return normalized


class CreateUserRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=_MIN_PASSWORD_LENGTH, max_length=_MAX_PASSWORD_LENGTH)
    display_name: str | None = Field(default=None, max_length=128)
    is_admin: bool = False
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("username")
    @classmethod
    def validate_username(cls, value: str) -> str:
        return LoginRequest.validate_username(value)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("必须填写操作原因")
        return value.strip()


class UserEnabledRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    enabled: bool
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("必须填写操作原因")
        return value.strip()


class PasswordResetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=False)

    password: str = Field(min_length=_MIN_PASSWORD_LENGTH, max_length=_MAX_PASSWORD_LENGTH)
    reason: str = Field(min_length=1, max_length=1000)

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("必须填写操作原因")
        return value.strip()


@dataclass(frozen=True)
class AuthenticatedSession:
    session_token: str
    csrf_token: str
    user: dict[str, Any]


class AuthenticationError(RuntimeError):
    pass


class LoginRateLimited(AuthenticationError):
    pass


class LocalAuthStore:
    """Local username/password accounts and opaque browser sessions."""

    def __init__(self, run_store: RunStore) -> None:
        self.run_store = run_store

    @staticmethod
    def _username_key(username: str) -> str:
        return username.strip().casefold()

    @staticmethod
    def _digest(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    @staticmethod
    def _public_user(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "user_id": row["user_id"],
            "username": row["username"],
            "display_name": row["display_name"],
            "is_admin": bool(row["is_admin"]),
            "enabled": bool(row["enabled"]),
            "created_at": row["created_at"],
            "last_login_at": row["last_login_at"],
        }

    @staticmethod
    def _audit_user_mutation(
        connection: sqlite3.Connection, actor_principal_id: str, action: str,
        user_id: str, reason: str, metadata: dict[str, Any],
    ) -> None:
        connection.execute(
            """INSERT INTO audit_events
               (event_id,actor_principal_id,action,target_type,target_id,outcome,
                reason,metadata_json,created_at)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            ("audit_" + uuid.uuid4().hex, actor_principal_id, action, "user",
             user_id, "changed", reason, json.dumps(metadata, sort_keys=True), _timestamp()),
        )

    def create_user(
        self, username: str, password: str, *, actor_principal_id: str,
        reason: str, display_name: str | None = None, is_admin: bool = False,
    ) -> dict[str, Any]:
        request = LoginRequest(username=username, password=password)
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise ValueError(f"密码至少需要 {_MIN_PASSWORD_LENGTH} 个字符")
        if not reason or not reason.strip():
            raise ValueError("创建用户必须填写原因")
        username_key = self._username_key(request.username)
        password_hash = _PASSWORDS.hash(password)
        now = _timestamp()
        with self.run_store._transaction() as connection:
            duplicate = connection.execute(
                "SELECT 1 FROM users WHERE username_key=?", (username_key,)
            ).fetchone()
            if duplicate:
                raise AuthenticationError("用户名已存在")
            user_id = "user_" + uuid.uuid4().hex
            connection.execute(
                """INSERT INTO users
                   (user_id,username,username_key,display_name,password_hash,is_admin,enabled,
                    created_at,updated_at)
                   VALUES (?,?,?,?,?,?,1,?,?)""",
                (user_id, request.username, username_key,
                 ((display_name or "").strip() or request.username), password_hash,
                 int(is_admin), now, now),
            )
            row = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            self._audit_user_mutation(
                connection, actor_principal_id, "user.create", user_id, reason,
                {"username": request.username, "is_admin": bool(is_admin)},
            )
            return self._public_user(row)

    def list_users(self) -> list[dict[str, Any]]:
        with self.run_store._connection() as connection:
            rows = connection.execute(
                "SELECT * FROM users ORDER BY created_at ASC, username_key ASC"
            ).fetchall()
        return [self._public_user(row) for row in rows]

    def set_user_enabled(
        self, user_id: str, enabled: bool, *, actor_principal_id: str, reason: str,
    ) -> dict[str, Any]:
        if not reason or not reason.strip():
            raise ValueError("修改用户状态必须填写原因")
        with self.run_store._transaction() as connection:
            row = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                raise AuthenticationError("用户不存在")
            if not enabled and row["is_admin"]:
                active_admins = connection.execute(
                    "SELECT COUNT(*) FROM users WHERE is_admin=1 AND enabled=1"
                ).fetchone()[0]
                if active_admins <= 1:
                    raise ValueError("不能停用最后一个启用状态的系统管理员")
            now = _timestamp()
            connection.execute(
                "UPDATE users SET enabled=?,updated_at=? WHERE user_id=?",
                (int(enabled), now, user_id),
            )
            if not enabled:
                connection.execute(
                    "UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                    (now, user_id),
                )
            updated = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            self._audit_user_mutation(
                connection, actor_principal_id, "user.enable" if enabled else "user.disable",
                user_id, reason, {"enabled": bool(enabled), "sessions_revoked": not enabled},
            )
            return self._public_user(updated)

    def reset_password(
        self, user_id: str, password: str, *, actor_principal_id: str, reason: str,
    ) -> dict[str, Any]:
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise ValueError(f"密码至少需要 {_MIN_PASSWORD_LENGTH} 个字符")
        if not reason or not reason.strip():
            raise ValueError("重置密码必须填写原因")
        password_hash = _PASSWORDS.hash(password)
        now = _timestamp()
        with self.run_store._transaction() as connection:
            row = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            if row is None:
                raise AuthenticationError("用户不存在")
            connection.execute(
                "UPDATE users SET password_hash=?,updated_at=? WHERE user_id=?",
                (password_hash, now, user_id),
            )
            connection.execute(
                "UPDATE auth_sessions SET revoked_at=? WHERE user_id=? AND revoked_at IS NULL",
                (now, user_id),
            )
            updated = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            self._audit_user_mutation(
                connection, actor_principal_id, "user.password.reset", user_id, reason,
                {"sessions_revoked": True},
            )
            return self._public_user(updated)

    def create_initial_admin(self, username: str, password: str, display_name: str | None = None) -> dict[str, Any]:
        request = LoginRequest(username=username, password=password)
        if len(password) < _MIN_PASSWORD_LENGTH:
            raise ValueError(f"密码至少需要 {_MIN_PASSWORD_LENGTH} 个字符")
        username_key = self._username_key(request.username)
        password_hash = _PASSWORDS.hash(password)
        now = _timestamp()
        with self.run_store._transaction() as connection:
            existing_admin = connection.execute(
                "SELECT 1 FROM users WHERE is_admin=1 AND enabled=1 LIMIT 1"
            ).fetchone()
            if existing_admin:
                raise AuthenticationError("管理员已初始化；拒绝重复 Bootstrap")
            duplicate = connection.execute(
                "SELECT 1 FROM users WHERE username_key=?", (username_key,)
            ).fetchone()
            if duplicate:
                raise AuthenticationError("用户名已存在")
            user_id = "user_" + uuid.uuid4().hex
            connection.execute(
                """INSERT INTO users
                   (user_id,username,username_key,display_name,password_hash,is_admin,enabled,
                    created_at,updated_at)
                   VALUES (?,?,?,?,?,1,1,?,?)""",
                (user_id, request.username, username_key, display_name or request.username,
                 password_hash, now, now),
            )
            row = connection.execute("SELECT * FROM users WHERE user_id=?", (user_id,)).fetchone()
            return self._public_user(row)

    def _check_throttle(self, connection: sqlite3.Connection, username_key: str, client_key: str, now: datetime) -> None:
        row = connection.execute(
            """SELECT failure_count,window_started_at,blocked_until
               FROM auth_login_attempts WHERE username_key=? AND client_key=?""",
            (username_key, client_key),
        ).fetchone()
        if row is None:
            return
        timestamp = _timestamp(now)
        if row["blocked_until"] and row["blocked_until"] > timestamp:
            raise LoginRateLimited("登录失败次数过多，请稍后重试")
        try:
            started = datetime.fromisoformat(row["window_started_at"].replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return
        if now - started < _LOGIN_WINDOW and row["failure_count"] >= _MAX_LOGIN_FAILURES:
            raise LoginRateLimited("登录失败次数过多，请稍后重试")

    def _record_failure(self, username_key: str, client_key: str) -> None:
        now = datetime.now(timezone.utc)
        timestamp = _timestamp(now)
        with self.run_store._transaction() as connection:
            stale_before = _timestamp(now - timedelta(days=1))
            connection.execute("DELETE FROM auth_login_attempts WHERE updated_at<?", (stale_before,))
            row = connection.execute(
                """SELECT failure_count,window_started_at FROM auth_login_attempts
                   WHERE username_key=? AND client_key=?""",
                (username_key, client_key),
            ).fetchone()
            if row is None:
                count, started = 1, timestamp
            else:
                try:
                    window_start = datetime.fromisoformat(row["window_started_at"].replace("Z", "+00:00"))
                except (TypeError, ValueError):
                    window_start = now - _LOGIN_WINDOW
                if now - window_start >= _LOGIN_WINDOW:
                    count, started = 1, timestamp
                else:
                    count, started = int(row["failure_count"]) + 1, row["window_started_at"]
            blocked_until = _timestamp(now + timedelta(minutes=5)) if count >= _MAX_LOGIN_FAILURES else None
            connection.execute(
                """INSERT INTO auth_login_attempts
                   (username_key,client_key,failure_count,window_started_at,blocked_until,updated_at)
                   VALUES (?,?,?,?,?,?)
                   ON CONFLICT(username_key,client_key) DO UPDATE SET
                     failure_count=excluded.failure_count,
                     window_started_at=excluded.window_started_at,
                     blocked_until=excluded.blocked_until,
                     updated_at=excluded.updated_at""",
                (username_key, client_key, count, started, blocked_until, timestamp),
            )

    def authenticate(self, username: str, password: str, client_key: str) -> AuthenticatedSession:
        request = LoginRequest(username=username, password=password)
        username_key = self._username_key(request.username)
        client_digest = self._digest(client_key or "unknown")
        now = datetime.now(timezone.utc)
        with self.run_store._connection() as connection:
            self._check_throttle(connection, username_key, client_digest, now)
            row = connection.execute(
                "SELECT * FROM users WHERE username_key=?", (username_key,)
            ).fetchone()
        encoded_hash = row["password_hash"] if row is not None else _DUMMY_HASH
        verified = False
        try:
            verified = _PASSWORDS.verify(encoded_hash, password)
        except (VerifyMismatchError, VerificationError, InvalidHashError):
            verified = False
        if row is None or not row["enabled"] or not verified:
            self._record_failure(username_key, client_digest)
            raise AuthenticationError("用户名或密码错误")
        replacement_hash = _PASSWORDS.hash(password) if _PASSWORDS.check_needs_rehash(encoded_hash) else None

        now = datetime.now(timezone.utc)
        timestamp = _timestamp(now)
        session_token = secrets.token_urlsafe(32)
        csrf_token = secrets.token_urlsafe(32)
        session_id = "auth_" + uuid.uuid4().hex
        with self.run_store._transaction() as connection:
            current = connection.execute(
                "SELECT * FROM users WHERE user_id=? AND enabled=1", (row["user_id"],)
            ).fetchone()
            if current is None:
                raise AuthenticationError("用户名或密码错误")
            if replacement_hash is None:
                connection.execute(
                    "UPDATE users SET last_login_at=?,updated_at=? WHERE user_id=?",
                    (timestamp, timestamp, current["user_id"]),
                )
            else:
                connection.execute(
                    """UPDATE users SET password_hash=?,last_login_at=?,updated_at=?
                       WHERE user_id=?""",
                    (replacement_hash, timestamp, timestamp, current["user_id"]),
                )
            connection.execute(
                "DELETE FROM auth_login_attempts WHERE username_key=? AND client_key=?",
                (username_key, client_digest),
            )
            connection.execute(
                """INSERT INTO auth_sessions
                   (session_id,user_id,token_hash,created_at,last_seen_at,idle_expires_at,
                    absolute_expires_at,revoked_at)
                   VALUES (?,?,?,?,?,?,?,NULL)""",
                (session_id, current["user_id"], self._digest(session_token), timestamp,
                 timestamp, _timestamp(now + _IDLE_TTL), _timestamp(now + _ABSOLUTE_TTL)),
            )
            public_user = self._public_user(current)
        return AuthenticatedSession(session_token, csrf_token, public_user)

    def get_session(self, token: str | None) -> dict[str, Any] | None:
        if not token or len(token) > 256:
            return None
        digest = self._digest(token)
        now = datetime.now(timezone.utc)
        timestamp = _timestamp(now)
        with self.run_store._transaction() as connection:
            row = connection.execute(
                """SELECT s.session_id,s.user_id,u.user_id,u.username,u.display_name,u.is_admin,
                          u.enabled,u.created_at,u.last_login_at,s.absolute_expires_at
                   FROM auth_sessions s JOIN users u ON u.user_id=s.user_id
                   WHERE s.token_hash=? AND s.revoked_at IS NULL
                     AND s.idle_expires_at>? AND s.absolute_expires_at>? AND u.enabled=1""",
                (digest, timestamp, timestamp),
            ).fetchone()
            if row is None:
                return None
            idle_expiry = min(now + _IDLE_TTL,
                              datetime.fromisoformat(row["absolute_expires_at"].replace("Z", "+00:00")))
            connection.execute(
                "UPDATE auth_sessions SET last_seen_at=?,idle_expires_at=? WHERE session_id=?",
                (timestamp, _timestamp(idle_expiry), row["session_id"]),
            )
            return self._public_user(row)

    def resolve_principal(self, token: str | None):
        """Resolve a valid browser session to a server-created authorization Principal."""
        user = self.get_session(token)
        if user is None:
            return None
        from .authorization import Principal
        return Principal.from_user(user)

    def revoke_session(self, token: str | None) -> None:
        if not token or len(token) > 256:
            return
        with self.run_store._transaction() as connection:
            connection.execute(
                "UPDATE auth_sessions SET revoked_at=? WHERE token_hash=? AND revoked_at IS NULL",
                (_timestamp(), self._digest(token)),
            )


def bootstrap_admin() -> None:
    import argparse
    import getpass
    from pathlib import Path

    from .settings import Settings

    parser = argparse.ArgumentParser(description="Initialize the first Engineer Wiki administrator")
    parser.add_argument("--workspace-root", type=Path, default=None,
                        help="Override the configured workspace root")
    args = parser.parse_args()
    settings = Settings.from_project()
    workspace_root = args.workspace_root.resolve() if args.workspace_root else settings.workspace_root
    username = input("管理员用户名: ").strip()
    password = getpass.getpass("管理员密码（至少 12 位）: ")
    confirmation = getpass.getpass("再次输入管理员密码: ")
    if password != confirmation:
        parser.error("两次输入的密码不一致")
    store = RunStore.for_workspace(workspace_root)
    try:
        user = LocalAuthStore(store).create_initial_admin(username, password)
    except (AuthenticationError, ValueError) as error:
        parser.error(str(error))
    print(f"已创建管理员：{user['username']}（{user['user_id']}）")
