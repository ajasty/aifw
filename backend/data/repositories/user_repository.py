from __future__ import annotations

import sqlite3

from backend.auth import normalize_login_name
from backend.data.db import Database, utc_now
from backend.data.repositories.identity_repository import ensure_default_identity_for_user
from backend.models.user import User


class UserRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def create(
        self,
        *,
        login_name: str,
        display_name: str,
        password_hash: str,
        role: str,
        disabled: bool = False,
    ) -> User:
        timestamp = utc_now()
        normalized_login = normalize_login_name(login_name)
        if not normalized_login:
            raise ValueError("login_name is required")
        clean_display_name = display_name.strip() or normalized_login
        normalized_role = _normalize_role(role)
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO users (
                    login_name, display_name, password_hash, role, access_group_ids_json,
                    disabled, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_login,
                    clean_display_name,
                    password_hash,
                    normalized_role,
                    "[]",
                    1 if disabled else 0,
                    timestamp,
                    timestamp,
                ),
            )
            row = conn.execute("SELECT * FROM users WHERE id = ?", (int(cursor.lastrowid),)).fetchone()
            if row is not None:
                ensure_default_identity_for_user(
                    conn,
                    user_id=int(row["id"]),
                    role=str(row["role"] or ""),
                    display_name=str(row["display_name"] or ""),
                )
        if row is None:
            raise LookupError("User could not be reloaded after create")
        return self._row_to_user(row)

    def get(self, user_id: int) -> User | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return self._row_to_user(row) if row is not None else None

    def get_by_login_name(self, login_name: str) -> User | None:
        normalized_login = normalize_login_name(login_name)
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM users WHERE login_name = ?", (normalized_login,)).fetchone()
        return self._row_to_user(row) if row is not None else None

    def get_password_hash(self, login_name: str) -> str:
        normalized_login = normalize_login_name(login_name)
        with self._database.connection() as conn:
            row = conn.execute("SELECT password_hash FROM users WHERE login_name = ?", (normalized_login,)).fetchone()
        if row is None:
            return ""
        return str(row["password_hash"] or "")

    def count(self) -> int:
        with self._database.connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS item_count FROM users").fetchone()
        return int(row["item_count"] or 0) if row is not None else 0

    def count_non_guest(self) -> int:
        with self._database.connection() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS item_count FROM users WHERE role IN ('admin', 'agent', 'agent_connector', 'connector', 'executor', 'user')"
            ).fetchone()
        return int(row["item_count"] or 0) if row is not None else 0

    def list_all(self) -> list[User]:
        with self._database.connection() as conn:
            rows = conn.execute("SELECT * FROM users ORDER BY login_name ASC, id ASC").fetchall()
        return [self._row_to_user(row) for row in rows]

    def update_password_hash(self, user_id: int, password_hash: str) -> User:
        return self._update_fields(user_id, {"password_hash": password_hash})

    def update_profile(
        self,
        user_id: int,
        *,
        display_name: str,
        role: str,
        disabled: bool,
    ) -> User:
        updated = self._update_fields(
            user_id,
            {
                "display_name": display_name.strip() or self._fallback_display_name(user_id),
                "role": _normalize_role(role),
                "disabled": 1 if disabled else 0,
            },
        )
        self.ensure_default_identity(updated)
        return updated

    def ensure_default_identity(self, user: User) -> None:
        with self._database.connection() as conn:
            ensure_default_identity_for_user(
                conn,
                user_id=user.id,
                role=user.role,
                display_name=user.display_name,
            )

    def touch_login(self, user_id: int) -> User:
        return self._update_fields(user_id, {})

    def ensure_sqlite_auto_user(self, *, login_name: str, role: str | None = None) -> User:
        existing = self.get_by_login_name(login_name)
        if existing is not None:
            return existing
        normalized_role = _normalize_role(role or ("admin" if self.count_non_guest() == 0 else "user"))
        return self.create(
            login_name=login_name,
            display_name=str(login_name or "").strip() or "User",
            password_hash="",
            role=normalized_role,
            disabled=False,
        )

    def create_guest_user(self) -> User:
        suffix = 1
        while True:
            login_name = f"guest{suffix:04d}"
            if self.get_by_login_name(login_name) is None:
                return self.create(
                    login_name=login_name,
                    display_name=login_name,
                    password_hash="",
                    role="guest",
                    disabled=False,
                )
            suffix += 1

    def _update_fields(self, user_id: int, fields: dict[str, object]) -> User:
        timestamp = utc_now()
        assignments = ", ".join(f"{name} = ?" for name in fields) if fields else ""
        params = list(fields.values())
        if assignments:
            query = f"UPDATE users SET {assignments}, updated_at = ? WHERE id = ?"
        else:
            query = "UPDATE users SET updated_at = ? WHERE id = ?"
        params.extend([timestamp, user_id])
        with self._database.connection() as conn:
            conn.execute(query, params)
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise LookupError(f"User {user_id} was not found")
        return self._row_to_user(row)

    def _fallback_display_name(self, user_id: int) -> str:
        current = self.get(user_id)
        if current is None:
            return "User"
        return current.display_name

    @staticmethod
    def _row_to_user(row: sqlite3.Row) -> User:
        return User(
            id=int(row["id"]),
            login_name=str(row["login_name"]),
            display_name=str(row["display_name"]),
            role=_normalize_role(row["role"]),
            disabled=bool(row["disabled"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            is_agent=_normalize_role(row["role"]) == "agent",
        )


def _normalize_role(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized == "agent":
        return "agent"
    if normalized in {"agent_connector", "agent-connector"}:
        return "agent_connector"
    if normalized == "connector":
        return "connector"
    if normalized == "guest":
        return "guest"
    if normalized == "executor":
        return "executor"
    return "admin" if normalized == "admin" else "user"
