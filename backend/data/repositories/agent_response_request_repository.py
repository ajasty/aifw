from __future__ import annotations

import json
import sqlite3

from backend.data.db import Database, utc_now
from backend.models.agent_response_request import AgentResponseRequest


REQUEST_KINDS = {"direct", "raise_hand", "default_invite", "system"}
REQUEST_STATUSES = {"pending", "accepted", "declined", "completed", "expired", "cancelled"}


class AgentResponseRequestRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def create(
        self,
        *,
        request_id: str,
        conversation_id: int,
        target_user_id: int | None,
        target_login_name: str,
        target_display_name: str,
        request_kind: str,
        status: str = "pending",
        cause_request_id: str | None = None,
        cause_message_id: int | None = None,
        requested_by_user_id: int | None = None,
        requested_by_client_id: str | None = None,
        reason: str = "",
        host_payload_json: dict[str, object] | None = None,
    ) -> AgentResponseRequest:
        timestamp = utc_now()
        normalized_id = _clean_required_text(request_id, "request_id")
        normalized_kind = _normalize_request_kind(request_kind)
        normalized_status = _normalize_status(status)
        with self._database.connection() as conn:
            conn.execute(
                """
                INSERT INTO agent_response_requests (
                    id, conversation_id, target_user_id, target_login_name, target_display_name,
                    request_kind, status, cause_request_id, cause_message_id, requested_by_user_id,
                    requested_by_client_id, response_message_id, reason, host_payload_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    normalized_id,
                    int(conversation_id),
                    target_user_id,
                    target_login_name.strip(),
                    target_display_name.strip(),
                    normalized_kind,
                    normalized_status,
                    _clean_optional_text(cause_request_id),
                    cause_message_id,
                    requested_by_user_id,
                    _clean_optional_text(requested_by_client_id),
                    reason.strip(),
                    _json_object(host_payload_json),
                    timestamp,
                    timestamp,
                ),
            )
            row = conn.execute("SELECT * FROM agent_response_requests WHERE id = ?", (normalized_id,)).fetchone()
        if row is None:
            raise LookupError(f"Agent response request {normalized_id} was not found after create")
        return self._row_to_request(row)

    def get(self, request_id: str) -> AgentResponseRequest | None:
        with self._database.connection() as conn:
            row = conn.execute(
                "SELECT * FROM agent_response_requests WHERE id = ?",
                (_clean_required_text(request_id, "request_id"),),
            ).fetchone()
        return self._row_to_request(row) if row is not None else None

    def list_by_conversation(
        self,
        conversation_id: int,
        *,
        statuses: set[str] | None = None,
        limit: int = 100,
    ) -> list[AgentResponseRequest]:
        status_values = [_normalize_status(status) for status in sorted(statuses or set())]
        params: list[object] = [int(conversation_id)]
        status_clause = ""
        if status_values:
            placeholders = ", ".join("?" for _ in status_values)
            status_clause = f" AND status IN ({placeholders})"
            params.extend(status_values)
        params.append(max(1, min(int(limit), 500)))
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM agent_response_requests
                WHERE conversation_id = ?{status_clause}
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
        return [self._row_to_request(row) for row in rows]

    def get_state_summary(
        self,
        conversation_id: int,
        *,
        statuses: set[str] | None = None,
    ) -> tuple[int, str, str]:
        status_values = [_normalize_status(status) for status in sorted(statuses or set())]
        params: list[object] = [int(conversation_id)]
        status_clause = ""
        if status_values:
            placeholders = ", ".join("?" for _ in status_values)
            status_clause = f" AND status IN ({placeholders})"
            params.extend(status_values)
        with self._database.connection() as conn:
            row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS item_count,
                    COALESCE(MAX(updated_at), '') AS max_updated_at,
                    COALESCE(MAX(id), '') AS max_id
                FROM agent_response_requests
                WHERE conversation_id = ?{status_clause}
                """,
                params,
            ).fetchone()
        if row is None:
            return 0, "", ""
        return (
            int(row["item_count"] or 0),
            str(row["max_updated_at"] or ""),
            str(row["max_id"] or ""),
        )

    def accept(self, request_id: str) -> AgentResponseRequest:
        return self._update_fields(request_id, {"status": "accepted"})

    def decline(self, request_id: str) -> AgentResponseRequest:
        return self._update_fields(request_id, {"status": "declined"})

    def cancel(self, request_id: str) -> AgentResponseRequest:
        return self._update_fields(request_id, {"status": "cancelled"})

    def cancel_pending_raise_hands_for_agent(
        self,
        *,
        conversation_id: int,
        target_user_id: int,
        except_request_id: str | None = None,
        limit: int = 100,
    ) -> list[AgentResponseRequest]:
        timestamp = utc_now()
        params: list[object] = [int(conversation_id), int(target_user_id)]
        exclude_clause = ""
        excluded_id = _clean_optional_text(except_request_id)
        if excluded_id:
            exclude_clause = " AND id != ?"
            params.append(excluded_id)
        params.append(max(1, min(int(limit), 500)))
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM agent_response_requests
                WHERE conversation_id = ?
                  AND target_user_id = ?
                  AND request_kind = 'raise_hand'
                  AND status = 'pending'
                  {exclude_clause}
                ORDER BY updated_at DESC, id DESC
                LIMIT ?
                """,
                params,
            ).fetchall()
            ids = [str(row["id"]) for row in rows]
            if ids:
                placeholders = ", ".join("?" for _ in ids)
                conn.execute(
                    f"""
                    UPDATE agent_response_requests
                    SET status = 'cancelled', updated_at = ?
                    WHERE id IN ({placeholders})
                    """,
                    [timestamp, *ids],
                )
                refreshed = conn.execute(
                    f"SELECT * FROM agent_response_requests WHERE id IN ({placeholders})",
                    ids,
                ).fetchall()
            else:
                refreshed = []
        return [self._row_to_request(row) for row in refreshed]

    def complete(self, request_id: str, *, response_message_id: int) -> AgentResponseRequest:
        return self._update_fields(
            request_id,
            {
                "status": "completed",
                "response_message_id": int(response_message_id),
            },
        )

    def complete_private(self, request_id: str) -> AgentResponseRequest:
        return self._update_fields(
            request_id,
            {
                "status": "completed",
                "response_message_id": None,
            },
        )

    def _update_fields(self, request_id: str, fields: dict[str, object]) -> AgentResponseRequest:
        normalized_id = _clean_required_text(request_id, "request_id")
        if "status" in fields:
            fields = dict(fields)
            fields["status"] = _normalize_status(fields["status"])
        timestamp = utc_now()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        params = list(fields.values()) + [timestamp, normalized_id]
        with self._database.connection() as conn:
            conn.execute(
                f"UPDATE agent_response_requests SET {assignments}, updated_at = ? WHERE id = ?",
                params,
            )
            row = conn.execute("SELECT * FROM agent_response_requests WHERE id = ?", (normalized_id,)).fetchone()
        if row is None:
            raise LookupError(f"Agent response request {normalized_id} was not found")
        return self._row_to_request(row)

    @staticmethod
    def _row_to_request(row: sqlite3.Row) -> AgentResponseRequest:
        return AgentResponseRequest(
            id=str(row["id"]),
            conversation_id=int(row["conversation_id"]),
            target_user_id=int(row["target_user_id"]) if row["target_user_id"] is not None else None,
            target_login_name=str(row["target_login_name"] or ""),
            target_display_name=str(row["target_display_name"] or ""),
            request_kind=_normalize_request_kind(row["request_kind"]),
            status=_normalize_status(row["status"]),
            cause_request_id=_clean_optional_text(row["cause_request_id"]),
            cause_message_id=int(row["cause_message_id"]) if row["cause_message_id"] is not None else None,
            requested_by_user_id=(
                int(row["requested_by_user_id"]) if row["requested_by_user_id"] is not None else None
            ),
            requested_by_client_id=_clean_optional_text(row["requested_by_client_id"]),
            response_message_id=(
                int(row["response_message_id"]) if row["response_message_id"] is not None else None
            ),
            reason=str(row["reason"] or ""),
            host_payload_json=_parse_json_object(row["host_payload_json"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


def _normalize_request_kind(value: object) -> str:
    normalized = str(value or "direct").strip().lower()
    return normalized if normalized in REQUEST_KINDS else "direct"


def _normalize_status(value: object) -> str:
    normalized = str(value or "pending").strip().lower()
    return normalized if normalized in REQUEST_STATUSES else "pending"


def _clean_required_text(value: object, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} is required")
    return text


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _json_object(value: dict[str, object] | None) -> str:
    if not isinstance(value, dict):
        return "{}"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _parse_json_object(value: object) -> dict[str, object]:
    if isinstance(value, dict):
        return dict(value)
    try:
        parsed = json.loads(str(value or "{}"))
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


__all__ = ["AgentResponseRequestRepository"]
