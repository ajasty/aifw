from __future__ import annotations

import json
import re
from typing import Any

from backend.data.db import Database
from backend.models.conversation_context import ConversationContext


CONVERSATION_CONTEXT_KEY_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,80}$")


class ConversationContextRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def get(self, conversation_id: int, key: str) -> ConversationContext | None:
        normalized_key = self.normalize_key(key)
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM conversation_contexts
                WHERE conversation_id = ? AND `key` = ?
                """,
                (conversation_id, normalized_key),
            ).fetchone()
        return self._row_to_context(row) if row is not None else None

    def list_metadata(self, conversation_id: int) -> list[dict[str, object]]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT conversation_id, `key`, revision, updated_by_message_id, updated_by_tool_request_id
                FROM conversation_contexts
                WHERE conversation_id = ?
                ORDER BY `key`
                """,
                (conversation_id,),
            ).fetchall()
        return [
            {
                "conversation_id": int(_row_value(row, "conversation_id") or 0),
                "key": str(_row_value(row, "key") or ""),
                "revision": int(_row_value(row, "revision") or 0),
                "updated_by_message_id": _optional_int(_row_value(row, "updated_by_message_id")),
                "updated_by_tool_request_id": _optional_int(_row_value(row, "updated_by_tool_request_id")),
            }
            for row in rows
        ]

    def get_state_summary(self, conversation_id: int) -> tuple[int, str]:
        metadata = self.list_metadata(conversation_id)
        signature = ",".join(
            (
                f"{item['key']}:{item['revision']}:"
                f"{item.get('updated_by_message_id') or ''}:{item.get('updated_by_tool_request_id') or ''}"
            )
            for item in metadata
        )
        return len(metadata), signature

    def write(
        self,
        *,
        conversation_id: int,
        key: str,
        payload: dict[str, Any],
        base_revision: int | None = None,
        updated_by_message_id: int | None = None,
        updated_by_tool_request_id: int | None = None,
    ) -> ConversationContext:
        normalized_key = self.normalize_key(key)
        normalized_payload = self.normalize_payload(payload)
        serialized_payload = json.dumps(normalized_payload, ensure_ascii=False, sort_keys=True)
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM conversation_contexts
                WHERE conversation_id = ? AND `key` = ?
                """,
                (conversation_id, normalized_key),
            ).fetchone()
            current = self._row_to_context(row) if row is not None else None
            if base_revision is not None:
                expected = current.revision if current is not None else 0
                if base_revision != expected:
                    raise ValueError(
                        f"Conversation context {normalized_key!r} revision conflict: "
                        f"expected {expected}, got {base_revision}."
                    )
            next_revision = (current.revision + 1) if current is not None else 1
            if current is None:
                conn.execute(
                    """
                    INSERT INTO conversation_contexts (
                        conversation_id, `key`, revision, payload_json,
                        updated_by_message_id, updated_by_tool_request_id
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        conversation_id,
                        normalized_key,
                        next_revision,
                        serialized_payload,
                        updated_by_message_id,
                        updated_by_tool_request_id,
                    ),
                )
            else:
                conn.execute(
                    """
                    UPDATE conversation_contexts
                    SET revision = ?, payload_json = ?,
                        updated_by_message_id = ?, updated_by_tool_request_id = ?
                    WHERE conversation_id = ? AND `key` = ?
                    """,
                    (
                        next_revision,
                        serialized_payload,
                        updated_by_message_id,
                        updated_by_tool_request_id,
                        conversation_id,
                        normalized_key,
                    ),
                )
            refreshed = conn.execute(
                """
                SELECT *
                FROM conversation_contexts
                WHERE conversation_id = ? AND `key` = ?
                """,
                (conversation_id, normalized_key),
            ).fetchone()
        if refreshed is None:
            raise LookupError(f"Conversation context {normalized_key!r} was not found after write")
        return self._row_to_context(refreshed)

    def update(
        self,
        *,
        conversation_id: int,
        key: str,
        updates: dict[str, Any],
        remove_keys: list[str] | None = None,
        base_revision: int | None = None,
        updated_by_message_id: int | None = None,
        updated_by_tool_request_id: int | None = None,
    ) -> ConversationContext:
        normalized_key = self.normalize_key(key)
        normalized_updates = self.normalize_payload(updates)
        current = self.get(conversation_id, normalized_key)
        payload = dict(current.payload if current is not None else {})
        for remove_key in remove_keys or []:
            text = str(remove_key or "").strip()
            if text:
                payload.pop(text, None)
        payload.update(normalized_updates)
        return self.write(
            conversation_id=conversation_id,
            key=normalized_key,
            payload=payload,
            base_revision=base_revision,
            updated_by_message_id=updated_by_message_id,
            updated_by_tool_request_id=updated_by_tool_request_id,
        )

    @staticmethod
    def normalize_key(value: str) -> str:
        key = str(value or "").strip()
        if not CONVERSATION_CONTEXT_KEY_RE.fullmatch(key):
            raise ValueError(
                "Conversation context key must be 1-80 characters using letters, numbers, underscore, dash, dot, or colon."
            )
        return key

    @staticmethod
    def normalize_payload(value: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ValueError("Conversation context payload must be a JSON object.")
        try:
            encoded = json.dumps(value, ensure_ascii=False, sort_keys=True)
            decoded = json.loads(encoded)
        except (TypeError, ValueError) as exc:
            raise ValueError("Conversation context payload must be JSON-serializable.") from exc
        if not isinstance(decoded, dict):
            raise ValueError("Conversation context payload must be a JSON object.")
        return decoded

    @staticmethod
    def _row_to_context(row: object) -> ConversationContext:
        try:
            payload = json.loads(str(_row_value(row, "payload_json") or "{}"))
        except json.JSONDecodeError:
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return ConversationContext(
            conversation_id=int(_row_value(row, "conversation_id") or 0),
            key=str(_row_value(row, "key") or ""),
            revision=int(_row_value(row, "revision") or 0),
            payload=payload,
            updated_by_message_id=_optional_int(_row_value(row, "updated_by_message_id")),
            updated_by_tool_request_id=_optional_int(_row_value(row, "updated_by_tool_request_id")),
        )


def _row_value(row: object, name: str) -> object:
    try:
        return row[name]  # type: ignore[index]
    except (KeyError, IndexError, TypeError):
        return None


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    return int(value)
