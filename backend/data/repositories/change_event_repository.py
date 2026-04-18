from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from backend.data.db import Database, utc_now


@dataclass(slots=True)
class ChangeEvent:
    id: int
    origin_server_id: str
    event_name: str
    payload: dict[str, Any]
    created_at: str


class ChangeEventRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def append(self, *, origin_server_id: str, event_name: str, payload: dict[str, Any]) -> int:
        timestamp = utc_now()
        encoded_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO change_events (
                    origin_server_id, event_name, payload_json, created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (origin_server_id, event_name, encoded_payload, timestamp),
            )
        return int(cursor.lastrowid)

    def list_since(self, after_id: int, *, limit: int = 500) -> list[ChangeEvent]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM change_events
                WHERE id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (after_id, limit),
            ).fetchall()
        return [self._row_to_change_event(row) for row in rows]

    def latest_id(self) -> int:
        with self._database.connection() as conn:
            row = conn.execute("SELECT COALESCE(MAX(id), 0) AS max_id FROM change_events").fetchone()
        if row is None:
            return 0
        return int(row["max_id"] or 0)

    def prune_older_than_id(self, minimum_id_to_keep: int) -> None:
        with self._database.connection() as conn:
            conn.execute("DELETE FROM change_events WHERE id < ?", (minimum_id_to_keep,))

    @staticmethod
    def _row_to_change_event(row: object) -> ChangeEvent:
        payload = {}
        try:
            payload = json.loads(str(row["payload_json"] or "{}"))
        except (TypeError, ValueError, json.JSONDecodeError):
            payload = {}
        return ChangeEvent(
            id=int(row["id"]),
            origin_server_id=str(row["origin_server_id"]),
            event_name=str(row["event_name"]),
            payload=payload if isinstance(payload, dict) else {},
            created_at=str(row["created_at"]),
        )
