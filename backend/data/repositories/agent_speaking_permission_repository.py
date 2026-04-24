from __future__ import annotations

from backend.data.db import Database, utc_now


DEFAULT_SQUELCH = 0.5


class AgentSpeakingPermissionRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def is_granted(self, *, conversation_id: int, user_id: int) -> bool:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT 1
                FROM agent_speaking_permissions
                WHERE conversation_id = ? AND user_id = ?
                """,
                (int(conversation_id), int(user_id)),
            ).fetchone()
        return row is not None

    def list_user_ids(self, conversation_id: int) -> set[int]:
        return set(self.list_permissions(conversation_id))

    def list_permissions(self, conversation_id: int) -> dict[int, float]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT user_id, squelch
                FROM agent_speaking_permissions
                WHERE conversation_id = ?
                ORDER BY user_id ASC
                """,
                (int(conversation_id),),
            ).fetchall()
        return {
            int(row["user_id"]): _normalize_squelch(row["squelch"])
            for row in rows
        }

    def get_squelch(self, *, conversation_id: int, user_id: int, default: float = DEFAULT_SQUELCH) -> float:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT squelch
                FROM agent_speaking_permissions
                WHERE conversation_id = ? AND user_id = ?
                """,
                (int(conversation_id), int(user_id)),
            ).fetchone()
        if row is None:
            return _normalize_squelch(default)
        return _normalize_squelch(row["squelch"])

    def set_granted(
        self,
        *,
        conversation_id: int,
        user_id: int,
        granted: bool,
        granted_by_user_id: int | None,
        squelch: float = DEFAULT_SQUELCH,
    ) -> bool:
        if not granted:
            with self._database.connection() as conn:
                cursor = conn.execute(
                    """
                    DELETE FROM agent_speaking_permissions
                    WHERE conversation_id = ? AND user_id = ?
                    """,
                    (int(conversation_id), int(user_id)),
                )
            return cursor.rowcount > 0

        timestamp = utc_now()
        normalized_squelch = _normalize_squelch(squelch)
        with self._database.connection() as conn:
            if self._database.backend == "mysql":
                conn.execute(
                    """
                    INSERT INTO agent_speaking_permissions (
                        conversation_id, user_id, granted_by_user_id, squelch, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON DUPLICATE KEY UPDATE
                        granted_by_user_id = VALUES(granted_by_user_id),
                        squelch = VALUES(squelch),
                        updated_at = VALUES(updated_at)
                    """,
                    (int(conversation_id), int(user_id), granted_by_user_id, normalized_squelch, timestamp, timestamp),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO agent_speaking_permissions (
                        conversation_id, user_id, granted_by_user_id, squelch, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(conversation_id, user_id) DO UPDATE SET
                        granted_by_user_id = excluded.granted_by_user_id,
                        squelch = excluded.squelch,
                        updated_at = excluded.updated_at
                    """,
                    (int(conversation_id), int(user_id), granted_by_user_id, normalized_squelch, timestamp, timestamp),
                )
        return True

    def get_state_summary(self, conversation_id: int) -> tuple[int, str]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS item_count, COALESCE(MAX(updated_at), '') AS max_updated_at
                FROM agent_speaking_permissions
                WHERE conversation_id = ?
                """,
                (int(conversation_id),),
            ).fetchone()
        if row is None:
            return 0, ""
        return int(row["item_count"] or 0), str(row["max_updated_at"] or "")


def _normalize_squelch(value: object) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return DEFAULT_SQUELCH
    if parsed != parsed:
        return DEFAULT_SQUELCH
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


__all__ = ["AgentSpeakingPermissionRepository"]
