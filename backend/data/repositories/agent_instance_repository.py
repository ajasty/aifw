from __future__ import annotations

import json
import sqlite3

from backend.data.db import Database, utc_now
from backend.models.agent_instance import AgentInstance


class AgentInstanceRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def list_by_conversation(self, conversation_id: int) -> list[AgentInstance]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agent_instances
                WHERE conversation_id = ?
                ORDER BY sort_order ASC, id ASC
                """,
                (conversation_id,),
            ).fetchall()
        return [self._row_to_agent_instance(row) for row in rows]

    def get(self, agent_instance_id: int) -> AgentInstance | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM agent_instances WHERE id = ?", (agent_instance_id,)).fetchone()
        return self._row_to_agent_instance(row) if row else None

    def get_by_conversation_and_agent(self, conversation_id: int, agent_id: int) -> AgentInstance | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_instances
                WHERE conversation_id = ? AND agent_id = ?
                LIMIT 1
                """,
                (conversation_id, agent_id),
            ).fetchone()
        return self._row_to_agent_instance(row) if row else None

    def get_active(self, conversation_id: int) -> AgentInstance | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_instances
                WHERE conversation_id = ? AND is_active = 1
                ORDER BY sort_order ASC, id ASC
                LIMIT 1
                """,
                (conversation_id,),
            ).fetchone()
        return self._row_to_agent_instance(row) if row else None

    def create(
        self,
        *,
        conversation_id: int,
        agent_id: int,
        is_active: bool,
        openai_response_id: str | None = None,
        state_json: dict[str, object] | None = None,
    ) -> AgentInstance:
        timestamp = utc_now()
        sort_order = self.next_sort_order(conversation_id)
        with self._database.connection() as conn:
            if is_active:
                conn.execute("UPDATE agent_instances SET is_active = 0, updated_at = ? WHERE conversation_id = ?", (timestamp, conversation_id))
            cursor = conn.execute(
                """
                INSERT INTO agent_instances (
                    conversation_id, agent_id, sort_order, is_active, openai_response_id, state_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    conversation_id,
                    agent_id,
                    sort_order,
                    1 if is_active else 0,
                    _clean_optional_text(openai_response_id),
                    json.dumps(state_json, sort_keys=True) if state_json is not None else None,
                    timestamp,
                    timestamp,
                ),
            )
            created_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM agent_instances WHERE id = ?", (created_id,)).fetchone()
        return self._row_to_agent_instance(row)

    def set_active(self, conversation_id: int, agent_instance_id: int) -> AgentInstance:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                "UPDATE agent_instances SET is_active = 0, updated_at = ? WHERE conversation_id = ?",
                (timestamp, conversation_id),
            )
            conn.execute(
                """
                UPDATE agent_instances
                SET is_active = 1, updated_at = ?
                WHERE id = ? AND conversation_id = ?
                """,
                (timestamp, agent_instance_id, conversation_id),
            )
            row = conn.execute("SELECT * FROM agent_instances WHERE id = ?", (agent_instance_id,)).fetchone()
        if row is None:
            raise LookupError(f"Agent instance {agent_instance_id} was not found")
        return self._row_to_agent_instance(row)

    def delete(self, agent_instance_id: int) -> None:
        with self._database.connection() as conn:
            conn.execute("DELETE FROM agent_instances WHERE id = ?", (agent_instance_id,))

    def replace_for_conversation(
        self,
        conversation_id: int,
        *,
        ordered_agent_ids: list[int],
        active_agent_id: int,
    ) -> list[AgentInstance]:
        timestamp = utc_now()
        unique_agent_ids: list[int] = []
        for agent_id in ordered_agent_ids:
            if agent_id not in unique_agent_ids:
                unique_agent_ids.append(agent_id)
        if not unique_agent_ids:
            raise ValueError("A conversation must include at least one agent.")
        if active_agent_id not in unique_agent_ids:
            raise ValueError("The active agent must be in the conversation agent list.")

        with self._database.connection() as conn:
            existing_rows = conn.execute(
                """
                SELECT * FROM agent_instances
                WHERE conversation_id = ?
                ORDER BY sort_order ASC, id ASC
                """,
                (conversation_id,),
            ).fetchall()
            existing_by_agent_id = {int(row["agent_id"]): row for row in existing_rows}
            keep_ids = set(unique_agent_ids)

            for index, agent_id in enumerate(unique_agent_ids):
                existing = existing_by_agent_id.get(agent_id)
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO agent_instances (
                            conversation_id, agent_id, sort_order, is_active, openai_response_id, state_json, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            conversation_id,
                            agent_id,
                            index,
                            1 if agent_id == active_agent_id else 0,
                            None,
                            None,
                            timestamp,
                            timestamp,
                        ),
                    )
                    continue
                conn.execute(
                    """
                    UPDATE agent_instances
                    SET sort_order = ?, is_active = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (index, 1 if agent_id == active_agent_id else 0, timestamp, int(existing["id"])),
                )

            for row in existing_rows:
                if int(row["agent_id"]) in keep_ids:
                    continue
                conn.execute("DELETE FROM agent_instances WHERE id = ?", (int(row["id"]),))

            rows = conn.execute(
                """
                SELECT * FROM agent_instances
                WHERE conversation_id = ?
                ORDER BY sort_order ASC, id ASC
                """,
                (conversation_id,),
            ).fetchall()
        return [self._row_to_agent_instance(row) for row in rows]

    def update_openai_response_id(self, agent_instance_id: int, openai_response_id: str | None) -> AgentInstance:
        return self._update_fields(
            agent_instance_id,
            {"openai_response_id": _clean_optional_text(openai_response_id)},
        )

    def clear_openai_response_id(self, agent_instance_id: int) -> AgentInstance:
        return self.update_openai_response_id(agent_instance_id, None)

    def clear_openai_response_ids_for_conversation(self, conversation_id: int) -> int:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                UPDATE agent_instances
                SET openai_response_id = NULL, updated_at = ?
                WHERE conversation_id = ?
                  AND openai_response_id IS NOT NULL
                  AND openai_response_id != ''
                """,
                (timestamp, conversation_id),
            )
        return int(cursor.rowcount or 0)

    def next_sort_order(self, conversation_id: int) -> int:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(sort_order), -1) AS max_sort
                FROM agent_instances
                WHERE conversation_id = ?
                """,
                (conversation_id,),
            ).fetchone()
        max_sort = int(row["max_sort"]) if row and row["max_sort"] is not None else -1
        return max_sort + 1

    def get_conversation_state_summary(self, conversation_id: int) -> tuple[int, str, int, int]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS item_count,
                    COALESCE(MAX(updated_at), '') AS max_updated_at,
                    COALESCE(MAX(id), 0) AS max_id,
                    COALESCE(MAX(CASE WHEN is_active = 1 THEN agent_id ELSE 0 END), 0) AS active_agent_id
                FROM agent_instances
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
            int(row["active_agent_id"] or 0),
        )

    def _update_fields(self, agent_instance_id: int, fields: dict[str, object]) -> AgentInstance:
        if not fields:
            current = self.get(agent_instance_id)
            if current is None:
                raise LookupError(f"Agent instance {agent_instance_id} was not found")
            return current
        timestamp = utc_now()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        params = list(fields.values()) + [timestamp, agent_instance_id]
        with self._database.connection() as conn:
            conn.execute(
                f"UPDATE agent_instances SET {assignments}, updated_at = ? WHERE id = ?",
                params,
            )
            row = conn.execute("SELECT * FROM agent_instances WHERE id = ?", (agent_instance_id,)).fetchone()
        if row is None:
            raise LookupError(f"Agent instance {agent_instance_id} was not found")
        return self._row_to_agent_instance(row)

    @staticmethod
    def _row_to_agent_instance(row: sqlite3.Row) -> AgentInstance:
        state_json = json.loads(row["state_json"]) if row["state_json"] else None
        return AgentInstance(
            id=int(row["id"]),
            conversation_id=int(row["conversation_id"]),
            agent_id=int(row["agent_id"]),
            sort_order=int(row["sort_order"]),
            is_active=bool(row["is_active"]),
            openai_response_id=_clean_optional_text(row["openai_response_id"]),
            state_json=state_json,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None
