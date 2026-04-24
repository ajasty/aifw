from __future__ import annotations

import json
from typing import Any, Iterable

from backend.data.db import Database
from backend.models.project import Project
from backend.models.tree_node import TreeNode
from backend.models.user import User


TOP_PROJECT_NAME = "top"
PERSONAL_PROJECT_NAME = "Me"
RIGHTS_THAT_GRANT: dict[str, set[str]] = {
    "visibility": {"visibility", "browse", "admin", "ownership"},
    "browse": {"browse", "admin", "ownership"},
    "read": {"browse", "admin", "ownership"},
    "join": {"join", "admin", "ownership"},
    "write": {"write", "admin", "ownership"},
    "admin": {"admin", "ownership"},
    "moderate": {"moderate", "admin", "ownership"},
    "ownership": {"ownership"},
}


def is_personal_project_name(value: str) -> bool:
    return str(value or "").strip().casefold() == PERSONAL_PROJECT_NAME.casefold()


def is_top_project_name(value: str) -> bool:
    return str(value or "").strip().casefold() == TOP_PROJECT_NAME.casefold()


def user_owns_personal_project(project: Project, user_id: int | None) -> bool:
    return (
        user_id is not None
        and project.created_by_user_id == user_id
        and not project.archived
        and is_personal_project_name(project.name)
    )


class WorkspaceAccessPolicy:
    def __init__(self, database: Database) -> None:
        self._database = database
        self._user_group_cache: dict[int, set[int]] = {}
        self._target_rights_cache: dict[int, dict[int, set[str]]] = {}

    def user_can_access_project(
        self,
        user: User | None,
        project: Project | None,
        *,
        right: str,
        root_node: TreeNode | None = None,
    ) -> bool:
        if project is None or project.archived:
            return False
        if self._user_has_global_project_access(user, project):
            return True
        target_group_ids = {
            group_id
            for group_id in (
                getattr(project, "access_group_id", None),
                getattr(root_node, "access_group_id", None),
            )
            if group_id is not None
        }
        return self.user_has_any_target_group_right(user, target_group_ids, right)

    def user_can_access_node(
        self,
        user: User | None,
        node: TreeNode | None,
        *,
        right: str,
    ) -> bool:
        if node is None:
            return False
        target_group_id = getattr(node, "access_group_id", None)
        if target_group_id is None:
            return False
        return self.user_has_any_target_group_right(user, {target_group_id}, right)

    def user_can_access_node_path(
        self,
        user: User | None,
        project: Project | None,
        path: Iterable[TreeNode],
        *,
        right: str,
    ) -> bool:
        path_items = list(path)
        root_node = path_items[0] if path_items else None
        if self.user_can_access_project(user, project, right=right, root_node=root_node):
            return True
        return any(self.user_can_access_node(user, node, right=right) for node in path_items)

    def user_can_moderate_conversation_path(
        self,
        user: User | None,
        project: Project | None,
        path: Iterable[TreeNode],
        conversation: Any,
    ) -> bool:
        if project is None or project.archived or user is None or user.disabled:
            return False
        if user.role == "admin":
            return True
        user_id = getattr(user, "id", None)
        if user_id is not None and getattr(conversation, "created_by_user_id", None) == user_id:
            return True
        if user_id is not None and project.created_by_user_id == user_id:
            return True
        if user_owns_personal_project(project, user_id):
            return True
        path_items = list(path)
        target_group_ids = {
            group_id
            for group_id in (
                getattr(project, "access_group_id", None),
                *(getattr(node, "access_group_id", None) for node in path_items),
            )
            if group_id is not None
        }
        return self.user_has_any_target_group_right(user, target_group_ids, "moderate")

    def user_has_any_target_group_right(
        self,
        user: User | None,
        target_group_ids: set[int],
        right: str,
    ) -> bool:
        if user is None or user.disabled or not target_group_ids:
            return False
        if user.role == "admin":
            return True
        accepted_rights = RIGHTS_THAT_GRANT.get(str(right or "").strip().lower(), {right})
        target_rights = self._target_rights_for_user(user.id)
        for target_group_id in target_group_ids:
            if target_rights.get(target_group_id, set()) & accepted_rights:
                return True
        return False

    @staticmethod
    def _user_has_global_project_access(user: User | None, project: Project) -> bool:
        if is_top_project_name(project.name):
            return user is None or not user.disabled
        if user is None or user.disabled:
            return False
        if user.role == "admin":
            return True
        return user_owns_personal_project(project, user.id)

    def _target_rights_for_user(self, user_id: int) -> dict[int, set[str]]:
        if user_id in self._target_rights_cache:
            return self._target_rights_cache[user_id]
        group_ids = self._expanded_user_group_ids(user_id)
        if not group_ids:
            self._target_rights_cache[user_id] = {}
            return {}
        placeholders = ", ".join("?" for _ in group_ids)
        with self._database.connection() as conn:
            rows = conn.execute(
                f"""
                SELECT target_group_id, right_name
                FROM access_group_rights
                WHERE grantee_group_id IN ({placeholders})
                """,
                tuple(sorted(group_ids)),
            ).fetchall()
        rights_by_target: dict[int, set[str]] = {}
        for row in rows:
            target_group_id = _optional_int(_row_value(row, "target_group_id"))
            right_name = str(_row_value(row, "right_name") or "").strip().lower()
            if target_group_id is None or not right_name:
                continue
            rights_by_target.setdefault(target_group_id, set()).add(right_name)
        self._target_rights_cache[user_id] = rights_by_target
        return rights_by_target

    def _expanded_user_group_ids(self, user_id: int) -> set[int]:
        if user_id in self._user_group_cache:
            return set(self._user_group_cache[user_id])
        with self._database.connection() as conn:
            direct_group_ids = self._direct_user_group_ids(conn, user_id)
            expanded_group_ids = set(direct_group_ids)
            frontier = set(direct_group_ids)
            while frontier:
                placeholders = ", ".join("?" for _ in frontier)
                rows = conn.execute(
                    f"""
                    SELECT group_id
                    FROM access_group_groups
                    WHERE member_group_id IN ({placeholders})
                    """,
                    tuple(sorted(frontier)),
                ).fetchall()
                next_frontier = {
                    group_id
                    for row in rows
                    if (group_id := _optional_int(_row_value(row, "group_id"))) is not None
                    and group_id not in expanded_group_ids
                }
                expanded_group_ids.update(next_frontier)
                frontier = next_frontier
        self._user_group_cache[user_id] = set(expanded_group_ids)
        return expanded_group_ids

    @staticmethod
    def _direct_user_group_ids(conn: Any, user_id: int) -> set[int]:
        rows = conn.execute(
            "SELECT group_id FROM access_group_users WHERE user_id = ?",
            (user_id,),
        ).fetchall()
        group_ids = {
            group_id
            for row in rows
            if (group_id := _optional_int(_row_value(row, "group_id"))) is not None
        }
        row = conn.execute(
            "SELECT access_group_ids_json FROM users WHERE id = ?",
            (user_id,),
        ).fetchone()
        if row is None:
            return group_ids
        try:
            values = json.loads(str(_row_value(row, "access_group_ids_json") or "[]"))
        except json.JSONDecodeError:
            values = []
        if isinstance(values, list):
            group_ids.update(group_id for value in values if (group_id := _optional_int(value)) is not None)
        return group_ids


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _row_value(row: Any, name: str) -> Any:
    if isinstance(row, dict):
        return row.get(name)
    return row[name]


__all__ = [
    "PERSONAL_PROJECT_NAME",
    "TOP_PROJECT_NAME",
    "WorkspaceAccessPolicy",
    "is_personal_project_name",
    "is_top_project_name",
    "user_owns_personal_project",
]
