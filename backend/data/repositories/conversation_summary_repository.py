from __future__ import annotations

import sqlite3

from backend.data.db import Database, utc_now
from backend.models.conversation_summary import ConversationSummary


class ConversationSummaryRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def get_latest(self, conversation_id: int, *, complete_only: bool = True) -> ConversationSummary | None:
        status_clause = "AND status = 'complete'" if complete_only else ""
        with self._database.connection() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM conversation_summaries
                WHERE conversation_id = ?
                {status_clause}
                ORDER BY updated_at DESC, id DESC
                LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
        return self._row_to_summary(row) if row else None

    def create(
        self,
        *,
        conversation_id: int,
        summary_markdown: str,
        through_message_id: int,
        created_by_agent_id: int | None,
        created_by_agent_name: str,
        status: str = "complete",
        error_text: str | None = None,
        manual_append_markdown: str | None = None,
    ) -> ConversationSummary:
        normalized_status = status.strip().lower()
        if normalized_status not in {"complete", "error"}:
            raise ValueError(f"Unsupported conversation summary status: {status}")
        timestamp = utc_now()
        with self._database.connection() as conn:
            preserved_append = (
                manual_append_markdown.strip()
                if manual_append_markdown is not None
                else self._latest_manual_append_markdown(conn, conversation_id)
            )
            cursor = conn.execute(
                """
                INSERT INTO conversation_summaries (
                    conversation_id, summary_markdown, manual_append_markdown, through_message_id, created_by_agent_id,
                    created_by_agent_name, status, error_text, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    summary_markdown.strip(),
                    preserved_append,
                    through_message_id,
                    created_by_agent_id,
                    created_by_agent_name.strip(),
                    normalized_status,
                    error_text.strip() if error_text else None,
                    timestamp,
                    timestamp,
                ),
            )
            summary_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM conversation_summaries WHERE id = ?", (summary_id,)).fetchone()
        if row is None:
            raise LookupError(f"Conversation summary {summary_id} was not found after creation")
        return self._row_to_summary(row)

    def update_markdown(
        self,
        *,
        summary_id: int,
        conversation_id: int,
        summary_markdown: str,
    ) -> ConversationSummary:
        normalized_markdown = summary_markdown.strip()
        if not normalized_markdown:
            raise ValueError("Conversation summary cannot be empty.")
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE conversation_summaries
                SET summary_markdown = ?, status = 'complete', error_text = NULL, updated_at = ?
                WHERE id = ? AND conversation_id = ?
                """,
                (normalized_markdown, timestamp, summary_id, conversation_id),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Conversation summary {summary_id} was not found")
            row = conn.execute("SELECT * FROM conversation_summaries WHERE id = ?", (summary_id,)).fetchone()
        if row is None:
            raise LookupError(f"Conversation summary {summary_id} was not found after update")
        return self._row_to_summary(row)

    def update_texts(
        self,
        *,
        summary_id: int,
        conversation_id: int,
        summary_markdown: str,
        manual_append_markdown: str,
    ) -> ConversationSummary:
        normalized_summary = summary_markdown.strip()
        normalized_append = manual_append_markdown.strip()
        if not normalized_summary and not normalized_append:
            raise ValueError("Conversation summary cannot be empty.")
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE conversation_summaries
                SET summary_markdown = ?, manual_append_markdown = ?,
                    status = 'complete', error_text = NULL, updated_at = ?
                WHERE id = ? AND conversation_id = ?
                """,
                (normalized_summary, normalized_append, timestamp, summary_id, conversation_id),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Conversation summary {summary_id} was not found")
            row = conn.execute("SELECT * FROM conversation_summaries WHERE id = ?", (summary_id,)).fetchone()
        if row is None:
            raise LookupError(f"Conversation summary {summary_id} was not found after update")
        return self._row_to_summary(row)

    def update_manual_append(
        self,
        *,
        summary_id: int,
        conversation_id: int,
        manual_append_markdown: str,
    ) -> ConversationSummary:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE conversation_summaries
                SET manual_append_markdown = ?, status = 'complete', error_text = NULL, updated_at = ?
                WHERE id = ? AND conversation_id = ?
                """,
                (manual_append_markdown.strip(), timestamp, summary_id, conversation_id),
            )
            if cursor.rowcount == 0:
                raise LookupError(f"Conversation summary {summary_id} was not found")
            row = conn.execute("SELECT * FROM conversation_summaries WHERE id = ?", (summary_id,)).fetchone()
        if row is None:
            raise LookupError(f"Conversation summary {summary_id} was not found after update")
        return self._row_to_summary(row)

    def clear_for_conversation(self, conversation_id: int) -> int:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE conversation_summaries
                SET summary_markdown = '',
                    manual_append_markdown = '',
                    through_message_id = 0,
                    status = 'error',
                    error_text = 'Hidden by chat history clear',
                    updated_at = ?
                WHERE conversation_id = ?
                  AND (
                    status = 'complete'
                    OR COALESCE(summary_markdown, '') != ''
                    OR COALESCE(manual_append_markdown, '') != ''
                    OR through_message_id != 0
                  )
                """,
                (timestamp, conversation_id),
            )
        return int(cursor.rowcount or 0)

    def get_state_summary(self, conversation_id: int) -> tuple[int, str, int, int]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS item_count,
                    COALESCE(MAX(updated_at), '') AS max_updated_at,
                    COALESCE(MAX(id), 0) AS max_id,
                    COALESCE(MAX(through_message_id), 0) AS max_through_message_id
                FROM conversation_summaries
                WHERE conversation_id = ?
                """,
                (conversation_id,),
            ).fetchone()
        if row is None:
            return 0, "", 0, 0
        return (
            int(row["item_count"] or 0),
            str(row["max_updated_at"] or ""),
            int(row["max_id"] or 0),
            int(row["max_through_message_id"] or 0),
        )

    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> ConversationSummary:
        return ConversationSummary(
            id=int(row["id"]),
            conversation_id=int(row["conversation_id"]),
            summary_markdown=str(row["summary_markdown"] or ""),
            manual_append_markdown=str(ConversationSummaryRepository._row_get(row, "manual_append_markdown") or ""),
            through_message_id=int(row["through_message_id"] or 0),
            created_by_agent_id=int(row["created_by_agent_id"]) if row["created_by_agent_id"] is not None else None,
            created_by_agent_name=str(row["created_by_agent_name"] or ""),
            status=str(row["status"] or "complete"),
            error_text=str(row["error_text"]) if row["error_text"] else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )

    @staticmethod
    def _latest_manual_append_markdown(conn, conversation_id: int) -> str:
        row = conn.execute(
            """
            SELECT manual_append_markdown
            FROM conversation_summaries
            WHERE conversation_id = ? AND status = 'complete'
            ORDER BY updated_at DESC, id DESC
            LIMIT 1
            """,
            (conversation_id,),
        ).fetchone()
        if row is None:
            return ""
        return str(ConversationSummaryRepository._row_get(row, "manual_append_markdown") or "")

    @staticmethod
    def _row_get(row, name: str):
        try:
            return row[name]
        except (KeyError, IndexError):
            return None
