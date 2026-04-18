from __future__ import annotations

import json
import sqlite3
from typing import Any

from backend.data.db import Database, utc_now


class AppSettingsRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def get(self, key: str, default: object | None = None) -> Any:
        with self._database.connection() as conn:
            row = conn.execute("SELECT value_json FROM app_settings WHERE `key` = ?", (key,)).fetchone()
        if row is None:
            return default
        try:
            return json.loads(str(row["value_json"]))
        except json.JSONDecodeError:
            return default

    def set(self, key: str, value: Any) -> None:
        timestamp = utc_now()
        payload = json.dumps(value)
        with self._database.connection() as conn:
            if self._database.backend == "mysql":
                conn.execute(
                    """
                    INSERT INTO app_settings (`key`, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON DUPLICATE KEY UPDATE
                        value_json = VALUES(value_json),
                        updated_at = VALUES(updated_at)
                    """,
                    (key, payload, timestamp),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO app_settings (`key`, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(`key`) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (key, payload, timestamp),
                )

    def delete(self, key: str) -> None:
        with self._database.connection() as conn:
            conn.execute("DELETE FROM app_settings WHERE `key` = ?", (key,))

    def get_many(self, keys: list[str]) -> dict[str, Any]:
        if not keys:
            return {}
        placeholders = ", ".join("?" for _ in keys)
        with self._database.connection() as conn:
            rows = conn.execute(
                f"SELECT `key`, value_json FROM app_settings WHERE `key` IN ({placeholders})",
                keys,
            ).fetchall()
        values: dict[str, Any] = {}
        for row in rows:
            key = str(row["key"])
            try:
                values[key] = json.loads(str(row["value_json"]))
            except json.JSONDecodeError:
                continue
        return values

    def get_state_summary(self) -> tuple[int, str]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS item_count, COALESCE(MAX(updated_at), '') AS max_updated_at
                FROM app_settings
                """,
            ).fetchone()
        if row is None:
            return 0, ""
        return int(row["item_count"] or 0), str(row["max_updated_at"] or "")
