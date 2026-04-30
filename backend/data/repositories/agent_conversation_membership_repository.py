from __future__ import annotations

import sqlite3

from backend.data.db import Database, utc_now
from backend.models.agent_conversation_membership import AgentConversationMembership
from backend.data.repositories.agent_speaking_permission_repository import DEFAULT_SQUELCH


class AgentConversationMembershipRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def list_by_node(self, node_id: int, *, can_hear_only: bool = False) -> dict[int, AgentConversationMembership]:
        params: list[object] = [int(node_id)]
        hear_clause = ""
        if can_hear_only:
            hear_clause = " AND can_hear = 1"
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM agent_conversation_memberships
                WHERE node_id = ?{hear_clause}
                ORDER BY user_id ASC
                """,
                params,
            ).fetchall()
        return {int(row["user_id"]): self._row_to_membership(row) for row in rows}

    def list_for_user(self, user_id: int, *, can_hear_only: bool = False) -> dict[int, AgentConversationMembership]:
        params: list[object] = [int(user_id)]
        hear_clause = ""
        if can_hear_only:
            hear_clause = " AND can_hear = 1"
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT *
                FROM agent_conversation_memberships
                WHERE user_id = ?{hear_clause}
                ORDER BY node_id ASC
                """,
                params,
            ).fetchall()
        return {int(row["node_id"]): self._row_to_membership(row) for row in rows}

    def get(self, *, node_id: int, user_id: int) -> AgentConversationMembership | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT *
                FROM agent_conversation_memberships
                WHERE node_id = ? AND user_id = ?
                """,
                (int(node_id), int(user_id)),
            ).fetchone()
        return self._row_to_membership(row) if row is not None else None

    def can_hear(self, *, node_id: int, user_id: int) -> bool:
        membership = self.get(node_id=node_id, user_id=user_id)
        return bool(membership and membership.can_hear)

    def can_speak(self, *, node_id: int, user_id: int) -> bool:
        membership = self.get(node_id=node_id, user_id=user_id)
        return bool(membership and membership.can_hear and membership.can_speak)

    def get_squelch(self, *, node_id: int, user_id: int, default: float = DEFAULT_SQUELCH) -> float:
        membership = self.get(node_id=node_id, user_id=user_id)
        if membership is None:
            return _normalize_squelch(default)
        return _normalize_squelch(membership.squelch)

    def set_membership(
        self,
        *,
        node_id: int,
        user_id: int,
        invited_by_user_id: int | None,
        can_hear: bool = True,
        can_speak: bool = False,
        squelch: float = DEFAULT_SQUELCH,
        room_instructions: str = "",
        source: str = "manual",
    ) -> AgentConversationMembership:
        timestamp = utc_now()
        normalized_squelch = _normalize_squelch(squelch)
        normalized_source = str(source or "manual").strip() or "manual"
        with self._database.connection() as conn:
            if self._database.backend == "mysql":
                conn.execute(
                    """
                    INSERT INTO agent_conversation_memberships (
                        node_id, user_id, invited_by_user_id, can_hear, can_speak, squelch,
                        room_instructions, source, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON DUPLICATE KEY UPDATE
                        invited_by_user_id = VALUES(invited_by_user_id),
                        can_hear = VALUES(can_hear),
                        can_speak = VALUES(can_speak),
                        squelch = VALUES(squelch),
                        room_instructions = VALUES(room_instructions),
                        source = VALUES(source),
                        updated_at = VALUES(updated_at)
                    """,
                    (
                        int(node_id),
                        int(user_id),
                        invited_by_user_id,
                        1 if can_hear else 0,
                        1 if can_speak else 0,
                        normalized_squelch,
                        room_instructions.strip(),
                        normalized_source,
                        timestamp,
                        timestamp,
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO agent_conversation_memberships (
                        node_id, user_id, invited_by_user_id, can_hear, can_speak, squelch,
                        room_instructions, source, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(node_id, user_id) DO UPDATE SET
                        invited_by_user_id = excluded.invited_by_user_id,
                        can_hear = excluded.can_hear,
                        can_speak = excluded.can_speak,
                        squelch = excluded.squelch,
                        room_instructions = excluded.room_instructions,
                        source = excluded.source,
                        updated_at = excluded.updated_at
                    """,
                    (
                        int(node_id),
                        int(user_id),
                        invited_by_user_id,
                        1 if can_hear else 0,
                        1 if can_speak else 0,
                        normalized_squelch,
                        room_instructions.strip(),
                        normalized_source,
                        timestamp,
                        timestamp,
                    ),
                )
            row = conn.execute(
                """
                SELECT *
                FROM agent_conversation_memberships
                WHERE node_id = ? AND user_id = ?
                """,
                (int(node_id), int(user_id)),
            ).fetchone()
        if row is None:
            raise LookupError(f"Agent membership for node {node_id} and user {user_id} was not found")
        return self._row_to_membership(row)

    def remove(self, *, node_id: int, user_id: int) -> bool:
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                DELETE FROM agent_conversation_memberships
                WHERE node_id = ? AND user_id = ?
                """,
                (int(node_id), int(user_id)),
            )
        return cursor.rowcount > 0

    def get_state_summary(self, node_id: int) -> tuple[int, str]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS item_count, COALESCE(MAX(updated_at), '') AS max_updated_at
                FROM agent_conversation_memberships
                WHERE node_id = ?
                """,
                (int(node_id),),
            ).fetchone()
        if row is None:
            return 0, ""
        return int(row["item_count"] or 0), str(row["max_updated_at"] or "")

    @staticmethod
    def _row_to_membership(row: sqlite3.Row) -> AgentConversationMembership:
        return AgentConversationMembership(
            node_id=int(row["node_id"]),
            user_id=int(row["user_id"]),
            invited_by_user_id=int(row["invited_by_user_id"]) if row["invited_by_user_id"] is not None else None,
            can_hear=bool(row["can_hear"]),
            can_speak=bool(row["can_speak"]),
            squelch=_normalize_squelch(row["squelch"]),
            room_instructions=str(row["room_instructions"] or ""),
            source=str(row["source"] or "manual"),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


def _normalize_squelch(value: object) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SQUELCH
    if parsed != parsed:
        return DEFAULT_SQUELCH
    return max(0.0, min(1.0, parsed))


__all__ = ["AgentConversationMembershipRepository"]
