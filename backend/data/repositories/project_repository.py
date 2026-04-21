from __future__ import annotations

import sqlite3

from backend.data.db import Database, utc_now
from backend.models.project import Project


class ProjectRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def create(
        self,
        *,
        name: str,
        description: str,
        created_by_user_id: int | None,
        default_model: str | None,
        default_response_profile: str | None,
        default_reasoning_effort: str | None,
        instruction_text: str,
        default_temperature: float | None,
        inherit_by_default: bool,
        archived: bool = False,
        instruction_mode: str = "inherit",
    ) -> Project:
        timestamp = utc_now()
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO projects (
                    name, description, created_by_user_id, default_model, default_response_profile, default_reasoning_effort,
                    instruction_text, instruction_mode, default_temperature, inherit_by_default, archived, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    name,
                    description,
                    created_by_user_id,
                    _clean_optional_text(default_model),
                    _clean_optional_text(default_response_profile),
                    _clean_optional_text(default_reasoning_effort),
                    instruction_text.strip(),
                    _normalize_instruction_mode(instruction_mode),
                    default_temperature,
                    1 if inherit_by_default else 0,
                    1 if archived else 0,
                    timestamp,
                    timestamp,
                ),
            )
            project_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return self._row_to_project(row)

    def list_all(self, *, include_archived: bool = False) -> list[Project]:
        with self._database.connection() as conn:
            rows = conn.execute(
                """
                SELECT * FROM projects
                WHERE ? = 1 OR archived = 0
                ORDER BY updated_at DESC, id DESC
                """,
                (1 if include_archived else 0,),
            ).fetchall()
        return [self._row_to_project(row) for row in rows]

    def get(self, project_id: int) -> Project | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return self._row_to_project(row) if row else None

    def update(
        self,
        project_id: int,
        *,
        name: str,
        description: str,
        default_model: str | None,
        default_response_profile: str | None,
        default_reasoning_effort: str | None,
        instruction_text: str,
        default_temperature: float | None,
        inherit_by_default: bool,
        archived: bool,
        instruction_mode: str = "inherit",
    ) -> Project:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE projects
                SET name = ?, description = ?, default_model = ?, default_response_profile = ?,
                    default_reasoning_effort = ?, instruction_text = ?, instruction_mode = ?, default_temperature = ?,
                    inherit_by_default = ?, archived = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name,
                    description,
                    _clean_optional_text(default_model),
                    _clean_optional_text(default_response_profile),
                    _clean_optional_text(default_reasoning_effort),
                    instruction_text.strip(),
                    _normalize_instruction_mode(instruction_mode),
                    default_temperature,
                    1 if inherit_by_default else 0,
                    1 if archived else 0,
                    timestamp,
                    project_id,
                ),
            )
            row = conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        if row is None:
            raise LookupError(f"Project {project_id} was not found")
        return self._row_to_project(row)

    def delete(self, project_id: int) -> None:
        with self._database.connection() as conn:
            conn.execute("DELETE FROM projects WHERE id = ?", (project_id,))

    def get_state_summary(self, *, include_archived: bool = False) -> tuple[int, str]:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS item_count, COALESCE(MAX(updated_at), '') AS max_updated_at
                FROM projects
                WHERE ? = 1 OR archived = 0
                """,
                (1 if include_archived else 0,),
            ).fetchone()
        if row is None:
            return 0, ""
        return int(row["item_count"] or 0), str(row["max_updated_at"] or "")

    @staticmethod
    def _row_to_project(row: sqlite3.Row) -> Project:
        return Project(
            id=int(row["id"]),
            name=str(row["name"]),
            description=str(row["description"] or ""),
            created_by_user_id=int(row["created_by_user_id"]) if row["created_by_user_id"] is not None else None,
            default_model=_clean_optional_text(row["default_model"]),
            default_response_profile=_clean_optional_text(row["default_response_profile"]),
            default_reasoning_effort=_clean_optional_text(row["default_reasoning_effort"]),
            instruction_text=str(row["instruction_text"] or ""),
            instruction_mode=(
                _normalize_instruction_mode(row["instruction_mode"])
                if _row_has_key(row, "instruction_mode")
                else "inherit"
            ),
            default_temperature=float(row["default_temperature"]) if row["default_temperature"] is not None else None,
            inherit_by_default=bool(row["inherit_by_default"]),
            archived=bool(row["archived"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            access_group_id=(
                int(row["access_group_id"])
                if _row_has_key(row, "access_group_id") and row["access_group_id"] is not None
                else None
            ),
        )


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_instruction_mode(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized == "overwrite":
        normalized = "override"
    return normalized if normalized in {"inherit", "override", "append"} else "inherit"


def _row_has_key(row: sqlite3.Row, key: str) -> bool:
    try:
        return key in row.keys()
    except AttributeError:
        return key in row
