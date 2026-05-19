from __future__ import annotations

import json
import re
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
                    login_name, display_name, password_hash, role, access_group_ids_json, credentials_json,
                    disabled, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    normalized_login,
                    clean_display_name,
                    password_hash,
                    normalized_role,
                    "[]",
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

    def get_credentials(self, user_id: int, *, credential_names: list[str] | tuple[str, ...] | None = None) -> list[dict[str, object]]:
        with self._database.connection() as conn:
            row = conn.execute("SELECT credentials_json FROM users WHERE id = ?", (int(user_id),)).fetchone()
        if row is None:
            return []
        credentials = _parse_credentials_json(_row_value(row, "credentials_json"))
        requested_names = {
            _normalize_credential_name(name)
            for name in (credential_names or [])
            if _normalize_credential_name(name)
        }
        if not requested_names:
            return credentials
        return [
            credential
            for credential in credentials
            if _normalize_credential_name(credential.get("name") or credential.get("grantor")) in requested_names
        ]

    def add_credentials(self, user_id: int, credentials: list[dict[str, object]] | tuple[dict[str, object], ...]) -> list[dict[str, object]]:
        timestamp = utc_now()
        normalized_additions = [_normalize_credential(credential, timestamp=timestamp) for credential in credentials]
        if not normalized_additions:
            return self.get_credentials(user_id)
        with self._database.connection() as conn:
            row = conn.execute("SELECT credentials_json FROM users WHERE id = ?", (int(user_id),)).fetchone()
            if row is None:
                raise LookupError(f"User {user_id} was not found")
            merged = _merge_credentials(
                existing=_parse_credentials_json(_row_value(row, "credentials_json")),
                additions=normalized_additions,
            )
            conn.execute(
                "UPDATE users SET credentials_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(merged, sort_keys=True), timestamp, int(user_id)),
            )
        return merged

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
            credentials=_parse_credentials_json(_row_value(row, "credentials_json")),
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


def _parse_credentials_json(value: object) -> list[dict[str, object]]:
    try:
        raw = json.loads(str(value or "[]"))
    except json.JSONDecodeError:
        return []
    if not isinstance(raw, list):
        return []
    credentials: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            continue
        credential = dict(item)
        name = _normalize_credential_name(credential.get("name") or credential.get("grantor"))
        if not name or name in seen:
            continue
        credential["name"] = name
        if not str(credential.get("grantor") or "").strip():
            credential["grantor"] = name
        credentials.append(credential)
        seen.add(name)
    return credentials


def _normalize_credential(item: dict[str, object], *, timestamp: str) -> dict[str, object]:
    if not isinstance(item, dict):
        raise ValueError("Credential entries must be objects.")
    grantor = str(item.get("grantor") or item.get("issuer") or item.get("name") or "").strip()
    name = _normalize_credential_name(item.get("name") or grantor)
    if not name:
        raise ValueError("Credential entries require grantor or name.")
    credential: dict[str, object] = {
        "name": name,
        "grantor": grantor or name,
        "payload": item.get("payload") if "payload" in item else item.get("data", {}),
        "updated_at": timestamp,
    }
    for key in (
        "rights",
        "authentication",
        "scopes",
        "audience",
        "subject",
        "expires_at",
        "issued_at",
        "verified_at",
        "write_access",
        "read_access",
        "metadata",
    ):
        if key in item:
            credential[key] = item[key]
    return credential


def _merge_credentials(
    *,
    existing: list[dict[str, object]],
    additions: list[dict[str, object]],
) -> list[dict[str, object]]:
    by_name: dict[str, dict[str, object]] = {}
    order: list[str] = []
    for credential in existing:
        name = _normalize_credential_name(credential.get("name") or credential.get("grantor"))
        if not name:
            continue
        if name not in by_name:
            order.append(name)
        by_name[name] = credential
    for credential in additions:
        name = _normalize_credential_name(credential.get("name") or credential.get("grantor"))
        if not name:
            continue
        if name not in by_name:
            order.append(name)
        by_name[name] = credential
    return [by_name[name] for name in order if name in by_name]


def _normalize_credential_name(value: object) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[^a-z0-9_.:-]+", "_", text).strip("_")


def _row_value(row: sqlite3.Row | object, key: str) -> object:
    try:
        if isinstance(row, dict):
            return row.get(key)
        return row[key]  # type: ignore[index]
    except Exception:
        return None
