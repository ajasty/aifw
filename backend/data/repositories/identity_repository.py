from __future__ import annotations

import json
import re
import sqlite3

from backend.data.db import Database, utc_now
from backend.models.identity import Identity
from lib.stable_ids import generate_stable_id


HUMAN_IDENTITY_ROLES = {"admin", "user"}


class IdentityRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def get(self, identity_id: int) -> Identity | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM identities WHERE id = ?", (int(identity_id),)).fetchone()
        return _row_to_identity(row) if row is not None else None

    def get_for_user(self, identity_id: int, *, user_id: int) -> Identity | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM identities
                WHERE id = ? AND owner_user_id = ?
                """,
                (int(identity_id), int(user_id)),
            ).fetchone()
        return _row_to_identity(row) if row is not None else None

    def get_by_stable_id_for_user(self, stable_id: str, *, user_id: int) -> Identity | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM identities
                WHERE stable_id = ? AND owner_user_id = ?
                """,
                (stable_id.strip(), int(user_id)),
            ).fetchone()
        return _row_to_identity(row) if row is not None else None

    def get_by_stable_id(self, stable_id: str) -> Identity | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM identities
                WHERE stable_id = ?
                """,
                (stable_id.strip(),),
            ).fetchone()
        return _row_to_identity(row) if row is not None else None

    def list_for_user(self, user_id: int, *, include_disabled: bool = False) -> list[Identity]:
        disabled_clause = "" if include_disabled else " AND disabled = 0"
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM identities
                WHERE owner_user_id = ?{disabled_clause}
                ORDER BY
                    CASE kind
                        WHEN 'core' THEN 0
                        WHEN 'agent' THEN 1
                        ELSE 2
                    END,
                    display_name ASC,
                    id ASC
                """,
                (int(user_id),),
            ).fetchall()
        return [_row_to_identity(row) for row in rows]

    def get_default_for_user(self, user_id: int, *, role: str) -> Identity | None:
        kind = default_identity_kind_for_role(role)
        if kind is None:
            return None
        with self._database.connection() as conn:
            row = _get_active_identity_row(conn, user_id=int(user_id), kind=kind)
        return _row_to_identity(row) if row is not None else None

    def ensure_default_for_user(self, *, user_id: int, role: str, display_name: str) -> Identity | None:
        with self._database.connection() as conn:
            return ensure_default_identity_for_user(
                conn,
                user_id=int(user_id),
                role=role,
                display_name=display_name,
            )

    def ensure_defaults_for_all_users(self) -> int:
        created = 0
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT id, role, display_name
                FROM users
                ORDER BY id ASC
                """
            ).fetchall()
            for row in rows:
                kind = default_identity_kind_for_role(str(row["role"] or ""))
                if kind is None:
                    continue
                existing = _get_active_identity_row(conn, user_id=int(row["id"]), kind=kind)
                identity = ensure_default_identity_for_user(
                    conn,
                    user_id=int(row["id"]),
                    role=str(row["role"] or ""),
                    display_name=str(row["display_name"] or ""),
                )
                if existing is None and identity is not None:
                    created += 1
        return created

    def create_facet(
        self,
        *,
        owner_user_id: int,
        display_name: str,
        description: str = "",
        link_policy: str = "private",
    ) -> Identity:
        clean_display_name = display_name.strip()
        if not clean_display_name:
            raise ValueError("display_name is required")
        normalized_link_policy = _normalize_link_policy(link_policy)
        timestamp = utc_now()
        with self._database.connection() as conn:
            core = _get_active_identity_row(conn, user_id=int(owner_user_id), kind="core")
            if core is None:
                raise ValueError("Facets require a core identity.")
            cursor = conn.execute(
                """
                INSERT INTO identities (
                    stable_id, owner_user_id, parent_identity_id, kind, display_name, description,
                    link_policy, browser_storage_key, metadata_json, disabled, created_at, updated_at
                )
                VALUES (?, ?, ?, 'facet', ?, ?, ?, ?, '{}', 0, ?, ?)
                """,
                (
                    _unique_identity_stable_id(conn),
                    int(owner_user_id),
                    int(core["id"]),
                    clean_display_name,
                    description.strip(),
                    normalized_link_policy,
                    _unique_identity_storage_key(conn),
                    timestamp,
                    timestamp,
                ),
            )
            row = conn.execute("SELECT * FROM identities WHERE id = ?", (int(cursor.lastrowid),)).fetchone()
        if row is None:
            raise LookupError("Identity could not be reloaded after create")
        return _row_to_identity(row)

    def update_profile(
        self,
        identity_id: int,
        *,
        owner_user_id: int,
        display_name: str,
        description: str,
        link_policy: str,
    ) -> Identity:
        timestamp = utc_now()
        clean_display_name = display_name.strip()
        if not clean_display_name:
            raise ValueError("display_name is required")
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE identities
                SET display_name = ?, description = ?, link_policy = ?, updated_at = ?
                WHERE id = ? AND owner_user_id = ?
                """,
                (
                    clean_display_name,
                    description.strip(),
                    _normalize_link_policy(link_policy),
                    timestamp,
                    int(identity_id),
                    int(owner_user_id),
                ),
            )
            row = conn.execute(
                "SELECT * FROM identities WHERE id = ? AND owner_user_id = ?",
                (int(identity_id), int(owner_user_id)),
            ).fetchone()
        if row is None:
            raise LookupError(f"Identity {identity_id} was not found")
        return _row_to_identity(row)

    def alter(
        self,
        identity_id: int,
        *,
        actor_user_id: int,
        actor_is_admin: bool = False,
        description: str | None = None,
        link_policy: str | None = None,
        disabled: bool | None = None,
        exposures: list[dict[str, object]] | None = None,
        add_exposures: list[dict[str, object]] | None = None,
        remove_exposure_handles: list[str] | None = None,
        credentials: list[dict[str, object]] | None = None,
        add_credentials: list[dict[str, object]] | None = None,
        remove_credential_names: list[str] | None = None,
    ) -> Identity:
        timestamp = utc_now()
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM identities WHERE id = ?", (int(identity_id),)).fetchone()
            if row is None:
                raise LookupError(f"Identity {identity_id} was not found")
            if int(row["owner_user_id"]) != int(actor_user_id) and not actor_is_admin:
                raise PermissionError("You do not have rights to alter this identity.")

            updates: list[str] = []
            values: list[object] = []
            if description is not None:
                updates.append("description = ?")
                values.append(description.strip())
            if link_policy is not None:
                updates.append("link_policy = ?")
                values.append(_normalize_link_policy(link_policy))
            if disabled is not None:
                if bool(disabled) and str(row["kind"] or "") in {"core", "agent"}:
                    raise ValueError("Default identities cannot be disabled.")
                updates.append("disabled = ?")
                values.append(1 if bool(disabled) else 0)

            metadata = _json_object(_row_value(row, "metadata_json"))
            if exposures is not None or add_exposures is not None or remove_exposure_handles is not None:
                metadata["exposures"] = _alter_exposures(
                    conn,
                    existing=metadata.get("exposures"),
                    replace=exposures,
                    add=add_exposures,
                    remove_handles=remove_exposure_handles,
                    timestamp=timestamp,
                )
                updates.append("metadata_json = ?")
                values.append(json.dumps(metadata, sort_keys=True))
            if credentials is not None or add_credentials is not None or remove_credential_names is not None:
                metadata["credentials"] = _alter_credentials(
                    existing=metadata.get("credentials"),
                    replace=credentials,
                    add=add_credentials,
                    remove_names=remove_credential_names,
                    timestamp=timestamp,
                )
                if "metadata_json = ?" not in updates:
                    updates.append("metadata_json = ?")
                    values.append(json.dumps(metadata, sort_keys=True))
                else:
                    metadata_index = updates.index("metadata_json = ?")
                    values[metadata_index] = json.dumps(metadata, sort_keys=True)

            updates.append("updated_at = ?")
            values.append(timestamp)
            values.append(int(identity_id))
            conn.execute(
                f"""
                UPDATE identities
                SET {", ".join(updates)}
                WHERE id = ?
                """,
                values,
            )
            refreshed = conn.execute("SELECT * FROM identities WHERE id = ?", (int(identity_id),)).fetchone()
        if refreshed is None:
            raise LookupError(f"Identity {identity_id} was not found")
        return _row_to_identity(refreshed)

    def disable(self, identity_id: int, *, owner_user_id: int) -> Identity:
        timestamp = utc_now()
        with self._database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM identities WHERE id = ? AND owner_user_id = ?",
                (int(identity_id), int(owner_user_id)),
            ).fetchone()
            if row is None:
                raise LookupError(f"Identity {identity_id} was not found")
            if str(row["kind"] or "") in {"core", "agent"}:
                raise ValueError("Default identities cannot be disabled.")
            conn.execute(
                """
                UPDATE identities
                SET disabled = 1, updated_at = ?
                WHERE id = ? AND owner_user_id = ?
                """,
                (timestamp, int(identity_id), int(owner_user_id)),
            )
            refreshed = conn.execute(
                "SELECT * FROM identities WHERE id = ? AND owner_user_id = ?",
                (int(identity_id), int(owner_user_id)),
            ).fetchone()
        if refreshed is None:
            raise LookupError(f"Identity {identity_id} was not found")
        return _row_to_identity(refreshed)


def default_identity_kind_for_role(role: str) -> str | None:
    normalized = str(role or "").strip().lower()
    if normalized in HUMAN_IDENTITY_ROLES:
        return "core"
    if normalized == "agent":
        return "agent"
    return None


def _normalize_link_policy(value: str) -> str:
    normalized = str(value or "").strip().lower()
    return "disclosed" if normalized == "disclosed" else "private"


def ensure_default_identity_for_user(
    conn: object,
    *,
    user_id: int,
    role: str,
    display_name: str,
) -> Identity | None:
    kind = default_identity_kind_for_role(role)
    if kind is None:
        return None

    existing = _get_active_identity_row(conn, user_id=user_id, kind=kind)
    if existing is not None:
        return _row_to_identity(existing)

    timestamp = utc_now()
    clean_display_name = display_name.strip() or ("Agent" if kind == "agent" else "User")
    browser_storage_key = _unique_identity_storage_key(conn) if kind == "core" else None
    cursor = conn.execute(
        """
        INSERT INTO identities (
            stable_id, owner_user_id, parent_identity_id, kind, display_name, description,
            link_policy, browser_storage_key, metadata_json, disabled, created_at, updated_at
        )
        VALUES (?, ?, NULL, ?, ?, '', 'disclosed', ?, '{}', 0, ?, ?)
        """,
        (
            _unique_identity_stable_id(conn),
            int(user_id),
            kind,
            clean_display_name,
            browser_storage_key,
            timestamp,
            timestamp,
        ),
    )
    identity_id = int(cursor.lastrowid)
    row = conn.execute("SELECT * FROM identities WHERE id = ?", (identity_id,)).fetchone()
    if row is None:
        raise LookupError("Identity could not be reloaded after create")
    return _row_to_identity(row)


def _get_active_identity_row(conn: object, *, user_id: int, kind: str) -> object | None:
    return conn.execute(
        """
        SELECT *
        FROM identities
        WHERE owner_user_id = ? AND kind = ? AND disabled = 0
        ORDER BY id ASC
        LIMIT 1
        """,
        (int(user_id), kind),
    ).fetchone()


def _unique_identity_stable_id(conn: object) -> str:
    while True:
        stable_id = generate_stable_id("ident")
        row = conn.execute("SELECT id FROM identities WHERE stable_id = ? LIMIT 1", (stable_id,)).fetchone()
        if row is None:
            return stable_id


def _unique_identity_storage_key(conn: object) -> str:
    while True:
        storage_key = generate_stable_id("idstore")
        row = conn.execute(
            "SELECT id FROM identities WHERE browser_storage_key = ? LIMIT 1",
            (storage_key,),
        ).fetchone()
        if row is None:
            return storage_key


def _alter_exposures(
    conn: object,
    *,
    existing: object,
    replace: list[dict[str, object]] | None,
    add: list[dict[str, object]] | None,
    remove_handles: list[str] | None,
    timestamp: str,
) -> list[dict[str, object]]:
    exposures = (
        [_normalize_exposure(conn, item, timestamp=timestamp) for item in replace]
        if replace is not None
        else _normalize_existing_exposures(existing)
    )
    remove_set = {str(handle or "").strip() for handle in (remove_handles or []) if str(handle or "").strip()}
    if remove_set:
        exposures = [item for item in exposures if str(item.get("handle") or "") not in remove_set]
    for item in add or []:
        exposures.append(_normalize_exposure(conn, item, timestamp=timestamp))
    return exposures


def _normalize_existing_exposures(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    exposures: list[dict[str, object]] = []
    for item in value:
        if isinstance(item, dict):
            exposures.append(dict(item))
    return exposures


def _normalize_exposure(conn: object, item: dict[str, object], *, timestamp: str) -> dict[str, object]:
    if not isinstance(item, dict):
        raise ValueError("Exposure entries must be objects.")
    key = _clean_optional_text(item.get("key") or item.get("type") or item.get("name"))
    if key is None:
        raise ValueError("Exposure entries require key or type.")
    mode = str(item.get("disclosure_mode") or item.get("mode") or "verify_only").strip().lower()
    if mode not in {"verify_only", "reveal_value", "link_parent"}:
        raise ValueError("Exposure disclosure_mode must be verify_only, reveal_value, or link_parent.")
    handle = _clean_optional_text(item.get("handle")) or _unique_exposure_handle(conn)
    exposure: dict[str, object] = {
        "handle": handle,
        "key": key,
        "disclosure_mode": mode,
        "value": item.get("value"),
        "verification_state": str(item.get("verification_state") or "self_asserted").strip() or "self_asserted",
        "updated_at": timestamp,
    }
    if item.get("audience_kind") is not None:
        exposure["audience_kind"] = str(item.get("audience_kind") or "").strip()
    if item.get("audience_id") is not None:
        exposure["audience_id"] = str(item.get("audience_id") or "").strip()
    if item.get("expires_at") is not None:
        exposure["expires_at"] = str(item.get("expires_at") or "").strip()
    if item.get("private_label") is not None:
        exposure["private_label"] = str(item.get("private_label") or "").strip()
    return exposure


def _unique_exposure_handle(conn: object) -> str:
    while True:
        handle = generate_stable_id("exp")
        rows = conn.execute("SELECT metadata_json FROM identities").fetchall()
        if not any(_metadata_has_exposure_handle(_row_value(row, "metadata_json"), handle) for row in rows):
            return handle


def _metadata_has_exposure_handle(metadata_json: object, handle: str) -> bool:
    metadata = _json_object(metadata_json)
    exposures = metadata.get("exposures")
    if not isinstance(exposures, list):
        return False
    return any(isinstance(item, dict) and str(item.get("handle") or "") == handle for item in exposures)


def _alter_credentials(
    *,
    existing: object,
    replace: list[dict[str, object]] | None,
    add: list[dict[str, object]] | None,
    remove_names: list[str] | None,
    timestamp: str,
) -> list[dict[str, object]]:
    credentials = (
        [_normalize_credential(item, timestamp=timestamp) for item in replace]
        if replace is not None
        else _normalize_existing_credentials(existing)
    )
    remove_set = {
        _normalize_credential_name(name)
        for name in (remove_names or [])
        if _normalize_credential_name(name)
    }
    if remove_set:
        credentials = [
            item
            for item in credentials
            if _normalize_credential_name(item.get("name")) not in remove_set
        ]
    by_name: dict[str, dict[str, object]] = {
        _normalize_credential_name(item.get("name")): item
        for item in credentials
        if _normalize_credential_name(item.get("name"))
    }
    order = [
        _normalize_credential_name(item.get("name"))
        for item in credentials
        if _normalize_credential_name(item.get("name"))
    ]
    for item in add or []:
        credential = _normalize_credential(item, timestamp=timestamp)
        name = _normalize_credential_name(credential.get("name"))
        if not name:
            continue
        if name not in by_name:
            order.append(name)
        by_name[name] = credential
    seen: set[str] = set()
    merged: list[dict[str, object]] = []
    for name in order:
        if name in seen or name not in by_name:
            continue
        seen.add(name)
        merged.append(by_name[name])
    return merged


def _normalize_existing_credentials(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    credentials: list[dict[str, object]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, dict):
            continue
        credential = dict(item)
        name = _normalize_credential_name(credential.get("name") or credential.get("grantor"))
        if not name or name in seen:
            continue
        credential["name"] = name
        if not str(credential.get("grantor") or "").strip():
            credential["grantor"] = name
        seen.add(name)
        credentials.append(credential)
    return credentials


def _normalize_credential(item: dict[str, object], *, timestamp: str) -> dict[str, object]:
    if not isinstance(item, dict):
        raise ValueError("Credential entries must be objects.")
    grantor = _clean_optional_text(item.get("grantor") or item.get("issuer") or item.get("name"))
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
        "metadata",
    ):
        if key in item:
            credential[key] = item[key]
    return credential


def _normalize_credential_name(value: object) -> str:
    text = str(value or "").strip().lower()
    return re.sub(r"[^a-z0-9_.:-]+", "_", text).strip("_")


def _row_to_identity(row: sqlite3.Row | object) -> Identity:
    return Identity(
        id=int(_row_value(row, "id")),
        stable_id=str(_row_value(row, "stable_id") or ""),
        owner_user_id=int(_row_value(row, "owner_user_id")),
        parent_identity_id=_optional_int(_row_value(row, "parent_identity_id")),
        kind=str(_row_value(row, "kind") or "core"),
        display_name=str(_row_value(row, "display_name") or ""),
        description=str(_row_value(row, "description") or ""),
        link_policy=str(_row_value(row, "link_policy") or "private"),
        browser_storage_key=_clean_optional_text(_row_value(row, "browser_storage_key")),
        metadata_json=_json_object(_row_value(row, "metadata_json")),
        disabled=bool(_row_value(row, "disabled")),
        created_at=str(_row_value(row, "created_at") or ""),
        updated_at=str(_row_value(row, "updated_at") or ""),
    )


def _row_value(row: object, key: str) -> object:
    if isinstance(row, dict):
        return row.get(key)
    try:
        return row[key]
    except (TypeError, KeyError, IndexError):
        return None


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return dict(value)
    try:
        decoded = json.loads(str(value or "{}"))
    except json.JSONDecodeError:
        decoded = {}
    return dict(decoded) if isinstance(decoded, dict) else {}


__all__ = [
    "HUMAN_IDENTITY_ROLES",
    "IdentityRepository",
    "default_identity_kind_for_role",
    "ensure_default_identity_for_user",
]
