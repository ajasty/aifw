from __future__ import annotations

import sqlite3

from backend.data.db import Database, utc_now
from backend.models.agent import Agent


class AgentRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def list_all(self, *, include_archived: bool = False) -> list[Agent]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agents
                WHERE ? = 1 OR archived = 0
                ORDER BY
                    CASE WHEN builtin_key IS NULL OR builtin_key = '' THEN 1 ELSE 0 END,
                    LOWER(name),
                    name,
                    id ASC
                """,
                (1 if include_archived else 0,),
            ).fetchall()
        return [self._row_to_agent(row) for row in rows]

    def get(self, agent_id: int) -> Agent | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        return self._row_to_agent(row) if row else None

    def get_by_name(self, name: str, *, include_archived: bool = False) -> Agent | None:
        normalized = name.strip().casefold()
        if not normalized:
            return None
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM agents
                WHERE ? = 1 OR archived = 0
                ORDER BY LOWER(name), name, id ASC
                """,
                (1 if include_archived else 0,),
            ).fetchall()
        for row in rows:
            agent = self._row_to_agent(row)
            if agent.name.strip().casefold() == normalized:
                return agent
        return None

    def get_by_builtin_key(self, builtin_key: str) -> Agent | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM agents
                WHERE builtin_key = ?
                ORDER BY id ASC
                LIMIT 1
                """,
                (builtin_key.strip(),),
            ).fetchone()
        return self._row_to_agent(row) if row else None

    def ensure_default_agent(self) -> Agent:
        existing = self.get_by_builtin_key("default")
        if existing is not None:
            return existing
        return self.create(
            name="Default",
            description="Uses the conversation's inherited or legacy base configuration.",
            model=None,
            response_profile=None,
            reasoning_effort=None,
            instruction_text="",
            instruction_mode="append",
            temperature=None,
            context_window=None,
            builtin_key="default",
            archived=False,
        )

    def create(
        self,
        *,
        name: str,
        description: str,
        model: str | None,
        response_profile: str | None,
        reasoning_effort: str | None,
        instruction_text: str,
        instruction_mode: str,
        temperature: float | None,
        context_window: int | None,
        builtin_key: str | None = None,
        archived: bool = False,
    ) -> Agent:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO agents (
                    name, description, model, response_profile, reasoning_effort,
                    instruction_text, instruction_mode, temperature, context_window, builtin_key, archived,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name.strip() or "Untitled Agent",
                    description.strip(),
                    _clean_optional_text(model),
                    _clean_optional_text(response_profile),
                    _clean_optional_text(reasoning_effort),
                    instruction_text.strip(),
                    _normalize_instruction_mode(instruction_mode),
                    temperature,
                    context_window,
                    _clean_optional_text(builtin_key),
                    1 if archived else 0,
                    timestamp,
                    timestamp,
                ),
            )
            agent_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        return self._row_to_agent(row)

    def update(
        self,
        agent_id: int,
        *,
        name: str,
        description: str,
        model: str | None,
        response_profile: str | None,
        reasoning_effort: str | None,
        instruction_text: str,
        instruction_mode: str,
        temperature: float | None,
        context_window: int | None,
        archived: bool,
    ) -> Agent:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE agents
                SET name = ?, description = ?, model = ?, response_profile = ?, reasoning_effort = ?,
                    instruction_text = ?, instruction_mode = ?, temperature = ?, context_window = ?, archived = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name.strip() or "Untitled Agent",
                    description.strip(),
                    _clean_optional_text(model),
                    _clean_optional_text(response_profile),
                    _clean_optional_text(reasoning_effort),
                    instruction_text.strip(),
                    _normalize_instruction_mode(instruction_mode),
                    temperature,
                    context_window,
                    1 if archived else 0,
                    timestamp,
                    agent_id,
                ),
            )
            row = conn.execute("SELECT * FROM agents WHERE id = ?", (agent_id,)).fetchone()
        if row is None:
            raise LookupError(f"Agent {agent_id} was not found")
        return self._row_to_agent(row)

    def archive(self, agent_id: int, *, archived: bool = True) -> Agent:
        current = self.get(agent_id)
        if current is None:
            raise LookupError(f"Agent {agent_id} was not found")
        return self.update(
            agent_id,
            name=current.name,
            description=current.description,
            model=current.model,
            response_profile=current.response_profile,
            reasoning_effort=current.reasoning_effort,
            instruction_text=current.instruction_text,
            instruction_mode=current.instruction_mode,
            temperature=current.temperature,
            context_window=current.context_window,
            archived=archived,
        )

    def get_state_summary(self) -> tuple[int, str]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS item_count, COALESCE(MAX(updated_at), '') AS max_updated_at
                FROM agents
                """,
            ).fetchone()
        if row is None:
            return 0, ""
        return int(row["item_count"] or 0), str(row["max_updated_at"] or "")

    @staticmethod
    def _row_to_agent(row: sqlite3.Row) -> Agent:
        return Agent(
            id=int(row["id"]),
            name=str(row["name"]),
            description=str(row["description"] or ""),
            model=_clean_optional_text(row["model"]),
            response_profile=_clean_optional_text(row["response_profile"]),
            reasoning_effort=_clean_optional_text(row["reasoning_effort"]),
            instruction_text=str(row["instruction_text"] or ""),
            instruction_mode=_normalize_instruction_mode(row["instruction_mode"]),
            temperature=float(row["temperature"]) if row["temperature"] is not None else None,
            context_window=int(row["context_window"]) if row["context_window"] is not None else None,
            builtin_key=_clean_optional_text(row["builtin_key"]),
            archived=bool(row["archived"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_instruction_mode(value: object) -> str:
    normalized = str(value or "").strip().lower()
    return "override" if normalized == "override" else "append"
