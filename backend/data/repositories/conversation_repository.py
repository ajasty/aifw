from __future__ import annotations

import json
import sqlite3

from backend.data.db import Database, utc_now
from backend.models.conversation import Conversation


class ConversationRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def create(
        self,
        *,
        project_id: int,
        tree_node_id: int,
        title: str,
        created_by_user_id: int | None,
        model_override: str | None,
        response_profile_override: str | None,
        reasoning_effort_override: str | None,
        instruction_override: str | None,
        temperature_override: float | None,
        inherits_project_defaults: bool,
        allow_remote_file_tools: bool = False,
        apply_global_agent_instructions: bool = False,
        disabled_executor_keys: list[str] | None = None,
        remote_conversation_id: str | None = None,
        archived: bool = False,
        model_cache: str | None = None,
        instruction_cache: str | None = None,
    ) -> Conversation:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO conversations (
                    project_id, tree_node_id, title, created_by_user_id, model, system_prompt,
                    model_override, response_profile_override, reasoning_effort_override,
                    instruction_override, temperature_override,
                    inherits_project_defaults, allow_remote_file_tools, apply_global_agent_instructions,
                    disabled_global_executor_keys_json, remote_conversation_id,
                    created_at, updated_at, archived
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    tree_node_id,
                    title.strip() or "New Chat",
                    created_by_user_id,
                    _clean_optional_text(model_cache) or "",
                    (instruction_cache or "").strip(),
                    _clean_optional_text(model_override),
                    _clean_optional_text(response_profile_override),
                    _clean_optional_text(reasoning_effort_override),
                    _clean_optional_text(instruction_override),
                    temperature_override,
                    1 if inherits_project_defaults else 0,
                    1 if allow_remote_file_tools else 0,
                    1 if apply_global_agent_instructions else 0,
                    json.dumps(_normalize_string_list(disabled_executor_keys), sort_keys=True),
                    _clean_optional_text(remote_conversation_id),
                    timestamp,
                    timestamp,
                    1 if archived else 0,
                ),
            )
            conversation_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        return self._row_to_conversation(row)

    def list_all(self, *, include_archived: bool = False) -> list[Conversation]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM conversations
                WHERE ? = 1 OR archived = 0
                ORDER BY updated_at DESC, id DESC
                """,
                (1 if include_archived else 0,),
            ).fetchall()
        return [self._row_to_conversation(row) for row in rows]

    def get(self, conversation_id: int) -> Conversation | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        return self._row_to_conversation(row) if row else None

    def get_by_tree_node_id(self, tree_node_id: int) -> Conversation | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM conversations WHERE tree_node_id = ?", (tree_node_id,)).fetchone()
        return self._row_to_conversation(row) if row else None

    def update_title(self, conversation_id: int, title: str) -> Conversation:
        return self._update_fields(conversation_id, {"title": title.strip() or "New Chat"})

    def update_settings(
        self,
        conversation_id: int,
        *,
        title: str,
        model_override: str | None,
        response_profile_override: str | None,
        reasoning_effort_override: str | None,
        instruction_override: str | None,
        temperature_override: float | None,
        inherits_project_defaults: bool,
        allow_remote_file_tools: bool,
        apply_global_agent_instructions: bool,
        disabled_executor_keys: list[str] | None = None,
    ) -> Conversation:
        return self._update_fields(
            conversation_id,
            {
                "title": title.strip() or "New Chat",
                "model_override": _clean_optional_text(model_override),
                "response_profile_override": _clean_optional_text(response_profile_override),
                "reasoning_effort_override": _clean_optional_text(reasoning_effort_override),
                "instruction_override": _clean_optional_text(instruction_override),
                "temperature_override": temperature_override,
                "inherits_project_defaults": 1 if inherits_project_defaults else 0,
                "allow_remote_file_tools": 1 if allow_remote_file_tools else 0,
                "apply_global_agent_instructions": 1 if apply_global_agent_instructions else 0,
                "disabled_global_executor_keys_json": json.dumps(
                    _normalize_string_list(disabled_executor_keys),
                    sort_keys=True,
                ),
            },
        )

    def update_disabled_executor_keys(
        self,
        conversation_id: int,
        disabled_executor_keys: list[str],
    ) -> Conversation:
        return self._update_fields(
            conversation_id,
            {
                "disabled_global_executor_keys_json": json.dumps(
                    _normalize_string_list(disabled_executor_keys),
                    sort_keys=True,
                ),
            },
        )

    def update_summary_settings(
        self,
        conversation_id: int,
        *,
        auto_compress_enabled: bool,
        auto_compress_threshold_chars: int,
        summary_agent_id: int | None,
    ) -> Conversation:
        return self._update_fields(
            conversation_id,
            {
                "auto_compress_enabled": 1 if auto_compress_enabled else 0,
                "auto_compress_threshold_chars": int(auto_compress_threshold_chars),
                "summary_agent_id": summary_agent_id,
            },
        )

    def update_remote_conversation_id(self, conversation_id: int, remote_conversation_id: str | None) -> Conversation:
        return self._update_fields(conversation_id, {"remote_conversation_id": _clean_optional_text(remote_conversation_id)})

    def update_effective_config_cache(
        self,
        conversation_id: int,
        *,
        model: str,
        instruction_text: str,
    ) -> Conversation:
        return self._update_fields(
            conversation_id,
            {
                "model": model.strip(),
                "system_prompt": instruction_text.strip(),
            },
        )

    def touch(self, conversation_id: int) -> None:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (timestamp, conversation_id))

    def get_state_updated_at(self, conversation_id: int) -> str:
        with self._database.connection() as conn:
            row = conn.execute(
                "SELECT COALESCE(updated_at, '') AS updated_at FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
        if row is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        return str(row["updated_at"] or "")

    def archive(self, conversation_id: int, archived: bool = True) -> Conversation:
        return self._update_fields(conversation_id, {"archived": 1 if archived else 0})

    def _update_fields(self, conversation_id: int, fields: dict[str, object]) -> Conversation:
        if not fields:
            current = self.get(conversation_id)
            if current is None:
                raise LookupError(f"Conversation {conversation_id} was not found")
            return current

        timestamp = utc_now()
        assignments = ", ".join(f"{name} = ?" for name in fields)
        params = list(fields.values()) + [timestamp, conversation_id]
        with self._database.connection() as conn:
            conn.execute(
                f"UPDATE conversations SET {assignments}, updated_at = ? WHERE id = ?",
                params,
            )
            row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        if row is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        return self._row_to_conversation(row)

    @staticmethod
    def _row_to_conversation(row: sqlite3.Row) -> Conversation:
        return Conversation(
            id=int(row["id"]),
            project_id=int(row["project_id"]),
            tree_node_id=int(row["tree_node_id"]),
            title=str(row["title"]),
            created_by_user_id=int(row["created_by_user_id"]) if row["created_by_user_id"] is not None else None,
            model_override=_clean_optional_text(row["model_override"]),
            response_profile_override=_clean_optional_text(row["response_profile_override"]),
            reasoning_effort_override=_clean_optional_text(row["reasoning_effort_override"]),
            instruction_override=_clean_optional_text(row["instruction_override"]),
            temperature_override=float(row["temperature_override"]) if row["temperature_override"] is not None else None,
            inherits_project_defaults=bool(row["inherits_project_defaults"]),
            allow_remote_file_tools=bool(row["allow_remote_file_tools"]),
            apply_global_agent_instructions=bool(row["apply_global_agent_instructions"]),
            disabled_executor_keys=_load_string_list(row["disabled_global_executor_keys_json"]),
            remote_conversation_id=str(row["remote_conversation_id"]) if row["remote_conversation_id"] else None,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            archived=bool(row["archived"]),
            auto_compress_enabled=bool(_row_get(row, "auto_compress_enabled") or False),
            auto_compress_threshold_chars=int(_row_get(row, "auto_compress_threshold_chars") or 65536),
            summary_agent_id=(
                int(_row_get(row, "summary_agent_id"))
                if _row_get(row, "summary_agent_id") is not None
                else None
            ),
        )


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_string_list(values: list[str] | None) -> list[str]:
    ordered: list[str] = []
    seen: set[str] = set()
    for value in values or []:
        normalized = str(value or "").strip()
        if not normalized or normalized in seen:
            continue
        seen.add(normalized)
        ordered.append(normalized)
    return ordered


def _load_string_list(value: object) -> list[str]:
    if value is None:
        return []
    try:
        payload = json.loads(str(value))
    except (TypeError, ValueError, json.JSONDecodeError):
        return []
    if not isinstance(payload, list):
        return []
    return _normalize_string_list([str(item) for item in payload])


def _row_get(row: sqlite3.Row, name: str):
    try:
        return row[name]
    except (KeyError, IndexError):
        return None
