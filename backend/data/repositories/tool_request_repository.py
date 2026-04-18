from __future__ import annotations

import json
import sqlite3
from typing import Any, Sequence

from backend.data.db import Database, utc_now
from backend.models.tool_request import ToolRequest


class ToolRequestRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def create(
        self,
        *,
        conversation_id: int,
        tool_name: str,
        arguments_json: dict[str, Any],
        requested_by_user_id: int | None = None,
        requested_by_client_id: str | None = None,
        request_message_id: int | None = None,
        assistant_message_id: int | None = None,
    ) -> ToolRequest:
        timestamp = utc_now()
        encoded_arguments = json.dumps(arguments_json, ensure_ascii=False, sort_keys=True)
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO tool_requests (
                    conversation_id,
                    tool_name,
                    arguments_json,
                    status,
                    requested_by_user_id,
                    requested_by_client_id,
                    request_message_id,
                    assistant_message_id,
                    created_at,
                    updated_at
                )
                VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    tool_name,
                    encoded_arguments,
                    requested_by_user_id,
                    requested_by_client_id,
                    request_message_id,
                    assistant_message_id,
                    timestamp,
                    timestamp,
                ),
            )
            row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (int(cursor.lastrowid),)).fetchone()
        if row is None:
            raise LookupError("Tool request could not be reloaded after create")
        return self._row_to_tool_request(row)

    def get(self, tool_request_id: int) -> ToolRequest | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (tool_request_id,)).fetchone()
        return self._row_to_tool_request(row) if row is not None else None

    def list_requests(
        self,
        *,
        conversation_id: int | None = None,
        statuses: Sequence[str] | None = None,
        claimed_by_client_id: str | None = None,
        limit: int = 200,
    ) -> list[ToolRequest]:
        clauses: list[str] = []
        params: list[object] = []
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if statuses:
            placeholders = ", ".join("?" for _ in statuses)
            clauses.append(f"status IN ({placeholders})")
            params.extend(statuses)
        if claimed_by_client_id is not None:
            clauses.append("claimed_by_client_id = ?")
            params.append(claimed_by_client_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)
        query = f"""
            SELECT * FROM tool_requests
            {where_sql}
            ORDER BY created_at ASC, id ASC
            LIMIT ?
        """
        with self._database.connection() as conn:
            rows = conn.execute(query, params).fetchall()
        return [self._row_to_tool_request(row) for row in rows]

    def claim(
        self,
        *,
        tool_request_id: int,
        claimed_by_client_id: str,
        claimed_by_name: str,
        claimed_by_unsafe: bool,
        lease_expires_at: str,
        allowed_from_statuses: Sequence[str] = ("pending", "timed_out"),
    ) -> ToolRequest | None:
        current = self.get(tool_request_id)
        if current is None:
            return None
        if current.status == "claimed" and current.claimed_by_client_id == claimed_by_client_id:
            return self._update_claim(
                current=current,
                claimed_by_client_id=claimed_by_client_id,
                claimed_by_name=claimed_by_name,
                claimed_by_unsafe=claimed_by_unsafe,
                lease_expires_at=lease_expires_at,
            )
        if current.status not in allowed_from_statuses:
            return None
        return self._update_claim(
            current=current,
            claimed_by_client_id=claimed_by_client_id,
            claimed_by_name=claimed_by_name,
            claimed_by_unsafe=claimed_by_unsafe,
            lease_expires_at=lease_expires_at,
        )

    def renew_claims(self, *, claimed_by_client_id: str, lease_expires_at: str) -> list[ToolRequest]:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE tool_requests
                SET lease_expires_at = ?, updated_at = ?
                WHERE claimed_by_client_id = ? AND status = 'claimed'
                """,
                (lease_expires_at, timestamp, claimed_by_client_id),
            )
        return self.list_requests(claimed_by_client_id=claimed_by_client_id, statuses=("claimed",))

    def complete(self, *, tool_request_id: int, claimed_by_client_id: str, result_json: dict[str, Any]) -> ToolRequest | None:
        return self._finish(
            tool_request_id=tool_request_id,
            claimed_by_client_id=claimed_by_client_id,
            status="complete",
            result_json=result_json,
            error_text=None,
        )

    def fail(self, *, tool_request_id: int, claimed_by_client_id: str, error_text: str) -> ToolRequest | None:
        return self._finish(
            tool_request_id=tool_request_id,
            claimed_by_client_id=claimed_by_client_id,
            status="error",
            result_json=None,
            error_text=error_text,
        )

    def cancel(self, *, tool_request_id: int, claimed_by_client_id: str, error_text: str | None = None) -> ToolRequest | None:
        return self._finish(
            tool_request_id=tool_request_id,
            claimed_by_client_id=claimed_by_client_id,
            status="cancelled",
            result_json=None,
            error_text=error_text,
        )

    def system_update_status(
        self,
        *,
        tool_request_id: int,
        status: str,
        error_text: str | None = None,
    ) -> ToolRequest | None:
        current = self.get(tool_request_id)
        if current is None or current.status in {"complete", "error", "cancelled", "timed_out"}:
            return current
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE tool_requests
                SET status = ?,
                    error_text = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ? AND updated_at = ?
                """,
                (status, error_text, timestamp, current.id, current.updated_at),
            )
            if int(cursor.rowcount or 0) <= 0:
                return None
            row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (current.id,)).fetchone()
        return self._row_to_tool_request(row) if row is not None else None

    def expire_claims(self, *, cutoff_timestamp: str) -> list[ToolRequest]:
        timestamp = utc_now()
        stale = self.list_stale_claims(cutoff_timestamp=cutoff_timestamp)
        if not stale:
            return []
        expired: list[ToolRequest] = []
        with self._database.connection() as conn:
            for current in stale:
                cursor = conn.execute(
                    """
                    UPDATE tool_requests
                    SET status = 'timed_out',
                        claimed_by_client_id = NULL,
                        claimed_by_name = NULL,
                        claimed_by_unsafe = 0,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE id = ? AND updated_at = ?
                    """,
                    (timestamp, current.id, current.updated_at),
                )
                if int(cursor.rowcount or 0) <= 0:
                    continue
                row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (current.id,)).fetchone()
                if row is not None:
                    expired.append(self._row_to_tool_request(row))
        return expired

    def release_claims_for_client(self, *, claimed_by_client_id: str, next_status: str = "timed_out") -> list[ToolRequest]:
        claims = self.list_requests(claimed_by_client_id=claimed_by_client_id, statuses=("claimed",))
        if not claims:
            return []
        timestamp = utc_now()
        released: list[ToolRequest] = []
        with self._database.connection() as conn:
            for current in claims:
                cursor = conn.execute(
                    """
                    UPDATE tool_requests
                    SET status = ?,
                        claimed_by_client_id = NULL,
                        claimed_by_name = NULL,
                        claimed_by_unsafe = 0,
                        lease_expires_at = NULL,
                        updated_at = ?
                    WHERE id = ? AND updated_at = ?
                    """,
                    (next_status, timestamp, current.id, current.updated_at),
                )
                if int(cursor.rowcount or 0) <= 0:
                    continue
                row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (current.id,)).fetchone()
                if row is not None:
                    released.append(self._row_to_tool_request(row))
        return released

    def list_stale_claims(self, *, cutoff_timestamp: str) -> list[ToolRequest]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM tool_requests
                WHERE status = 'claimed' AND lease_expires_at IS NOT NULL AND lease_expires_at <= ?
                ORDER BY lease_expires_at ASC, id ASC
                """,
                (cutoff_timestamp,),
            ).fetchall()
        return [self._row_to_tool_request(row) for row in rows]

    def _update_claim(
        self,
        *,
        current: ToolRequest,
        claimed_by_client_id: str,
        claimed_by_name: str,
        claimed_by_unsafe: bool,
        lease_expires_at: str,
    ) -> ToolRequest | None:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE tool_requests
                SET status = 'claimed',
                    claimed_by_client_id = ?,
                    claimed_by_name = ?,
                    claimed_by_unsafe = ?,
                    lease_expires_at = ?,
                    updated_at = ?
                WHERE id = ? AND updated_at = ?
                """,
                (
                    claimed_by_client_id,
                    claimed_by_name,
                    int(claimed_by_unsafe),
                    lease_expires_at,
                    timestamp,
                    current.id,
                    current.updated_at,
                ),
            )
            if int(cursor.rowcount or 0) <= 0:
                return None
            row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (current.id,)).fetchone()
        return self._row_to_tool_request(row) if row is not None else None

    def _finish(
        self,
        *,
        tool_request_id: int,
        claimed_by_client_id: str,
        status: str,
        result_json: dict[str, Any] | None,
        error_text: str | None,
    ) -> ToolRequest | None:
        current = self.get(tool_request_id)
        if current is None or current.status != "claimed" or current.claimed_by_client_id != claimed_by_client_id:
            return None
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE tool_requests
                SET status = ?,
                    result_json = ?,
                    error_text = ?,
                    lease_expires_at = NULL,
                    updated_at = ?
                WHERE id = ? AND updated_at = ?
                """,
                (
                    status,
                    json.dumps(result_json, ensure_ascii=False, sort_keys=True) if result_json is not None else None,
                    error_text,
                    timestamp,
                    current.id,
                    current.updated_at,
                ),
            )
            if int(cursor.rowcount or 0) <= 0:
                return None
            row = conn.execute("SELECT * FROM tool_requests WHERE id = ?", (current.id,)).fetchone()
        return self._row_to_tool_request(row) if row is not None else None

    @staticmethod
    def _row_to_tool_request(row: sqlite3.Row) -> ToolRequest:
        arguments: dict[str, Any] = {}
        result: dict[str, Any] | None = None
        try:
            parsed_arguments = json.loads(str(row["arguments_json"] or "{}"))
            if isinstance(parsed_arguments, dict):
                arguments = parsed_arguments
        except (TypeError, ValueError, json.JSONDecodeError):
            arguments = {}
        try:
            parsed_result = json.loads(str(row["result_json"] or "null"))
            if isinstance(parsed_result, dict):
                result = parsed_result
        except (TypeError, ValueError, json.JSONDecodeError):
            result = None
        return ToolRequest(
            id=int(row["id"]),
            conversation_id=int(row["conversation_id"]),
            tool_name=str(row["tool_name"]),
            arguments_json=arguments,
            status=str(row["status"]),
            requested_by_user_id=int(row["requested_by_user_id"]) if row["requested_by_user_id"] is not None else None,
            requested_by_client_id=str(row["requested_by_client_id"]) if row["requested_by_client_id"] is not None else None,
            request_message_id=int(row["request_message_id"]) if row["request_message_id"] is not None else None,
            assistant_message_id=int(row["assistant_message_id"]) if row["assistant_message_id"] is not None else None,
            claimed_by_client_id=str(row["claimed_by_client_id"]) if row["claimed_by_client_id"] is not None else None,
            claimed_by_name=str(row["claimed_by_name"]) if row["claimed_by_name"] is not None else None,
            claimed_by_unsafe=bool(row["claimed_by_unsafe"]),
            result_json=result,
            error_text=str(row["error_text"]) if row["error_text"] is not None else None,
            lease_expires_at=str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )
