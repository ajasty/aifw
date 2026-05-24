from __future__ import annotations

import json
import sqlite3
from typing import Any

from backend.data.db import Database, utc_now
from backend.models.message import Message


class MessageRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def create(
        self,
        *,
        conversation_id: int,
        role: str,
        content_markdown: str,
        status: str,
        node_id: int | None = None,
        user_id: int | None = None,
        identity_id: int | None = None,
        agent_instance_id: int | None = None,
        agent_name_snapshot: str | None = None,
        content_structured_json: dict[str, Any] | None = None,
    ) -> Message:
        timestamp = utc_now()
        resolved_node_id = node_id if node_id is not None else self._node_id_for_conversation(conversation_id)
        with self._database.connection() as conn:
            identity = _resolve_message_identity(conn, user_id=user_id, identity_id=identity_id)
            cursor = conn.execute(
                """
                INSERT INTO messages (
                    conversation_id, node_id, role, content_markdown, user_id, identity_id,
                    identity_display_name_snapshot, identity_public_id_snapshot, identity_kind_snapshot,
                    identity_link_disclosed, agent_instance_id, agent_name_snapshot,
                    content_structured_json, status, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    resolved_node_id,
                    role,
                    content_markdown,
                    user_id,
                    identity["id"] if identity is not None else None,
                    str(identity.get("display_name") or "") if identity is not None else "",
                    str(identity.get("stable_id") or "") if identity is not None else "",
                    str(identity.get("kind") or "") if identity is not None else "",
                    1 if identity is not None and str(identity.get("link_policy") or "") == "disclosed" else 0,
                    agent_instance_id,
                    agent_name_snapshot.strip() if agent_name_snapshot else None,
                    json.dumps(content_structured_json) if content_structured_json is not None else None,
                    status,
                    timestamp,
                    timestamp,
                ),
            )
            message_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return self._row_to_message(row)

    def list_by_conversation(self, conversation_id: int, *, include_hidden: bool = False) -> list[Message]:
        node_id = self._node_id_for_conversation(conversation_id)
        hidden_clause = "" if include_hidden else "AND COALESCE(hidden, 0) = 0"
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT * FROM messages
                WHERE (node_id = ?
                   OR (node_id IS NULL AND conversation_id = ?))
                  {hidden_clause}
                ORDER BY created_at ASC, id ASC
                """,
                (node_id, conversation_id),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def list_assistant_messages_since(self, created_at: str) -> list[Message]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM messages
                WHERE role = 'assistant' AND created_at >= ? AND COALESCE(hidden, 0) = 0
                ORDER BY created_at ASC, id ASC
                """,
                (created_at,),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def hide_by_conversation(self, conversation_id: int) -> int:
        timestamp = utc_now()
        node_id = self._node_id_for_conversation(conversation_id)
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE messages
                SET hidden = 1, updated_at = ?
                WHERE (node_id = ?
                   OR (node_id IS NULL AND conversation_id = ?))
                  AND COALESCE(hidden, 0) = 0
                """,
                (timestamp, node_id, conversation_id),
            )
        return int(cursor.rowcount or 0)

    def get(self, message_id: int) -> Message | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        return self._row_to_message(row) if row else None

    def append_content(self, message_id: int, delta: str, *, status: str = "streaming") -> Message:
        timestamp = utc_now()
        with self._database.connection() as conn:
            if self._database.backend == "mysql":
                conn.execute(
                    """
                    UPDATE messages
                    SET content_markdown = CONCAT(COALESCE(content_markdown, ''), ?), status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (delta, status, timestamp, message_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE messages
                    SET content_markdown = COALESCE(content_markdown, '') || ?, status = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (delta, status, timestamp, message_id),
                )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row is None:
            raise LookupError(f"Message {message_id} was not found")
        return self._row_to_message(row)

    def update_content(self, message_id: int, content_markdown: str, *, status: str) -> Message:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE messages
                SET content_markdown = ?, status = ?, updated_at = ?
                WHERE id = ?
                """,
                (content_markdown, status, timestamp, message_id),
            )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row is None:
            raise LookupError(f"Message {message_id} was not found")
        return self._row_to_message(row)

    def update_status(self, message_id: int, status: str) -> Message:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute("UPDATE messages SET status = ?, updated_at = ? WHERE id = ?", (status, timestamp, message_id))
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row is None:
            raise LookupError(f"Message {message_id} was not found")
        return self._row_to_message(row)

    def update_structured_json(self, message_id: int, content_structured_json: dict[str, Any] | None) -> Message:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE messages
                SET content_structured_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    json.dumps(content_structured_json) if content_structured_json is not None else None,
                    timestamp,
                    message_id,
                ),
            )
            row = conn.execute("SELECT * FROM messages WHERE id = ?", (message_id,)).fetchone()
        if row is None:
            raise LookupError(f"Message {message_id} was not found")
        return self._row_to_message(row)

    def get_conversation_state_summary(self, conversation_id: int) -> tuple[int, str, int]:
        node_id = self._node_id_for_conversation(conversation_id)
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS item_count,
                    COALESCE(MAX(updated_at), '') AS max_updated_at,
                    COALESCE(MAX(id), 0) AS max_id
                FROM messages
                WHERE (node_id = ?
                   OR (node_id IS NULL AND conversation_id = ?))
                  AND COALESCE(hidden, 0) = 0
                """,
                (node_id, conversation_id),
            ).fetchone()
        if row is None:
            return 0, "", 0
        return (
            int(row["item_count"] or 0),
            str(row["max_updated_at"] or ""),
            int(row["max_id"] or 0),
        )

    @staticmethod
    def _row_to_message(row: sqlite3.Row) -> Message:
        structured = json.loads(row["content_structured_json"]) if row["content_structured_json"] else None
        return Message(
            id=int(row["id"]),
            conversation_id=int(row["conversation_id"]),
            node_id=int(row["node_id"]) if _row_get(row, "node_id") is not None else None,
            role=str(row["role"]),
            content_markdown=str(row["content_markdown"] or ""),
            hidden=bool(_row_get(row, "hidden") or False),
            user_id=int(row["user_id"]) if row["user_id"] is not None else None,
            identity_id=int(row["identity_id"]) if _row_get(row, "identity_id") is not None else None,
            identity=_identity_payload_from_message_row(row),
            identity_display_name_snapshot=str(_row_get(row, "identity_display_name_snapshot") or ""),
            identity_public_id_snapshot=str(_row_get(row, "identity_public_id_snapshot") or ""),
            identity_kind_snapshot=str(_row_get(row, "identity_kind_snapshot") or ""),
            identity_link_disclosed=bool(_row_get(row, "identity_link_disclosed") or False),
            agent_instance_id=int(row["agent_instance_id"]) if row["agent_instance_id"] is not None else None,
            agent_name_snapshot=str(row["agent_name_snapshot"]) if row["agent_name_snapshot"] else None,
            content_structured_json=structured,
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    def _node_id_for_conversation(self, conversation_id: int) -> int:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT tree_node_id
                FROM conversations
                WHERE id = ?
                """,
                (int(conversation_id),),
            ).fetchone()
        if row is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        return int(row["tree_node_id"])


def _row_get(row: sqlite3.Row, name: str):
    try:
        return row[name]
    except (KeyError, IndexError):
        return None


def _resolve_message_identity(conn: object, *, user_id: int | None, identity_id: int | None) -> dict[str, object] | None:
    if identity_id is not None:
        row = conn.execute(
            """
            SELECT id, stable_id, owner_user_id, kind, display_name, link_policy
            FROM identities
            WHERE id = ? AND disabled = 0
            """,
            (int(identity_id),),
        ).fetchone()
        if row is None:
            raise LookupError(f"Identity {identity_id} was not found")
        if user_id is not None and int(row["owner_user_id"]) != int(user_id):
            raise PermissionError("Identity does not belong to the message user.")
        return {
            "id": int(row["id"]),
            "stable_id": str(row["stable_id"] or ""),
            "kind": str(row["kind"] or ""),
            "display_name": str(row["display_name"] or ""),
            "link_policy": str(row["link_policy"] or "private"),
        }
    if user_id is None:
        return None
    row = conn.execute(
        """
        SELECT i.id, i.stable_id, i.kind, i.display_name, i.link_policy
        FROM identities i
        JOIN users u ON u.id = i.owner_user_id
        WHERE i.owner_user_id = ?
          AND i.disabled = 0
          AND i.kind = CASE
              WHEN u.role = 'agent' THEN 'agent'
              WHEN u.role IN ('admin', 'user') THEN 'core'
              ELSE ''
          END
        ORDER BY i.id ASC
        LIMIT 1
        """,
        (int(user_id),),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": int(row["id"]),
        "stable_id": str(row["stable_id"] or ""),
        "kind": str(row["kind"] or ""),
        "display_name": str(row["display_name"] or ""),
        "link_policy": str(row["link_policy"] or "private"),
    }


def _identity_payload_from_message_row(row: sqlite3.Row) -> dict[str, object] | None:
    identity_id = _row_get(row, "identity_id")
    stable_id = str(_row_get(row, "identity_public_id_snapshot") or "")
    display_name = str(_row_get(row, "identity_display_name_snapshot") or "")
    kind = str(_row_get(row, "identity_kind_snapshot") or "")
    if identity_id is None and not stable_id and not display_name:
        return None
    link_disclosed = bool(_row_get(row, "identity_link_disclosed") or False)
    payload: dict[str, object] = {
        "id": int(identity_id) if identity_id is not None else None,
        "stable_id": stable_id,
        "kind": kind,
        "display_name": display_name,
        "link_policy": "disclosed" if link_disclosed else "private",
    }
    user_id = _row_get(row, "user_id")
    payload["disclosed_owner_user_id"] = int(user_id) if link_disclosed and user_id is not None else None
    return payload
