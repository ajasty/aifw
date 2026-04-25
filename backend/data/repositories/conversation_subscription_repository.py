from __future__ import annotations

import sqlite3

from backend.data.db import Database, utc_now
from lib.workspace_protocol.entities import ConversationSubscription


class ConversationSubscriptionRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def get(self, *, node_id: int, user_id: int) -> ConversationSubscription | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM conversation_subscriptions
                WHERE node_id = ? AND user_id = ?
                """,
                (int(node_id), int(user_id)),
            ).fetchone()
        return self._row_to_subscription(row) if row is not None else None

    def list_for_user(
        self,
        user_id: int,
        *,
        node_ids: set[int] | None = None,
    ) -> dict[int, ConversationSubscription]:
        params: list[object] = [int(user_id)]
        node_clause = ""
        if node_ids is not None:
            if not node_ids:
                return {}
            node_clause = " AND node_id IN (" + ", ".join("?" for _ in node_ids) + ")"
            params.extend(sorted(int(node_id) for node_id in node_ids))
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM conversation_subscriptions
                WHERE user_id = ?{node_clause}
                ORDER BY node_id ASC
                """,
                params,
            ).fetchall()
        return {int(row["node_id"]): self._row_to_subscription(row) for row in rows}

    def set_subscribed(
        self,
        *,
        node_id: int,
        user_id: int,
        subscribed: bool,
        current_event_id: int = 0,
    ) -> ConversationSubscription | None:
        if not subscribed:
            with self._database.connection() as conn:
                conn.execute(
                    """
                    DELETE FROM conversation_subscriptions
                    WHERE node_id = ? AND user_id = ?
                    """,
                    (int(node_id), int(user_id)),
                )
            return None

        timestamp = utc_now()
        event_id = max(0, int(current_event_id or 0))
        with self._database.connection() as conn:
            if self._database.backend == "mysql":
                conn.execute(
                    """
                    INSERT INTO conversation_subscriptions (
                        node_id, user_id, last_event_id, last_seen_event_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON DUPLICATE KEY UPDATE updated_at = VALUES(updated_at)
                    """,
                    (int(node_id), int(user_id), event_id, event_id, timestamp, timestamp),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO conversation_subscriptions (
                        node_id, user_id, last_event_id, last_seen_event_id, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id, user_id) DO UPDATE SET updated_at = excluded.updated_at
                    """,
                    (int(node_id), int(user_id), event_id, event_id, timestamp, timestamp),
                )
            row = conn.execute(
                """
                SELECT *
                FROM conversation_subscriptions
                WHERE node_id = ? AND user_id = ?
                """,
                (int(node_id), int(user_id)),
            ).fetchone()
        if row is None:
            raise LookupError(f"Subscription for node {node_id} and user {user_id} was not found")
        return self._row_to_subscription(row)

    def mark_updated(
        self,
        *,
        node_id: int,
        event_id: int,
        source_user_id: int | None = None,
    ) -> None:
        timestamp = utc_now()
        params: list[object] = [int(event_id), timestamp, int(node_id)]
        source_clause = ""
        if source_user_id is not None:
            source_clause = " AND user_id != ?"
            params.append(int(source_user_id))
        expression = "GREATEST(last_event_id, ?)" if self._database.backend == "mysql" else "MAX(last_event_id, ?)"
        with self._database.connection() as conn:
            conn.execute(
                f"""
                UPDATE conversation_subscriptions
                SET last_event_id = {expression}, updated_at = ?
                WHERE node_id = ?{source_clause}
                """,
                params,
            )

    def mark_seen(
        self,
        *,
        node_id: int,
        user_id: int,
    ) -> ConversationSubscription | None:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE conversation_subscriptions
                SET last_seen_event_id = last_event_id, updated_at = ?
                WHERE node_id = ? AND user_id = ?
                """,
                (timestamp, int(node_id), int(user_id)),
            )
            row = conn.execute(
                """
                SELECT *
                FROM conversation_subscriptions
                WHERE node_id = ? AND user_id = ?
                """,
                (int(node_id), int(user_id)),
            ).fetchone()
        return self._row_to_subscription(row) if row is not None else None

    @staticmethod
    def _row_to_subscription(row: sqlite3.Row) -> ConversationSubscription:
        last_event_id = int(row["last_event_id"] or 0)
        last_seen_event_id = int(row["last_seen_event_id"] or 0)
        return ConversationSubscription(
            node_id=int(row["node_id"]),
            user_id=int(row["user_id"]),
            subscribed=True,
            last_event_id=last_event_id,
            last_seen_event_id=last_seen_event_id,
            has_updates=last_event_id > last_seen_event_id,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


__all__ = ["ConversationSubscriptionRepository"]
