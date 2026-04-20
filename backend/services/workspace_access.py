from __future__ import annotations

from backend.models.project import Project


PERSONAL_PROJECT_NAME = "Me"


def is_personal_project_name(value: str) -> bool:
    return str(value or "").strip().casefold() == PERSONAL_PROJECT_NAME.casefold()


def user_owns_personal_project(project: Project, user_id: int | None) -> bool:
    return (
        user_id is not None
        and project.created_by_user_id == user_id
        and not project.archived
        and is_personal_project_name(project.name)
    )


__all__ = [
    "PERSONAL_PROJECT_NAME",
    "is_personal_project_name",
    "user_owns_personal_project",
]
