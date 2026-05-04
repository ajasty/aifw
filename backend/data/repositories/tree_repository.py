from __future__ import annotations

import json
import sqlite3
from typing import Any

from backend.data.db import Database, utc_now
from lib.local_aliases import LOCAL_ALIAS_METADATA_KEY, normalize_local_alias
from lib.remote_aliases import REMOTE_ALIAS_METADATA_KEY, normalize_remote_alias
from backend.models.tree_node import TreeNode
from lib.stable_ids import generate_stable_id


class TreeRepository:
    def __init__(self, database: Database) -> None:
        self._database = database

    def list_all(self, *, include_archived_conversations: bool = False) -> list[TreeNode]:
        query = """
            SELECT tn.*
            FROM tree_nodes tn
            LEFT JOIN conversations c ON c.tree_node_id = tn.id
            WHERE (? = 1)
               OR tn.node_type != 'conversation'
               OR COALESCE(c.archived, 0) = 0
            ORDER BY
                CASE tn.node_type WHEN 'project' THEN 0 ELSE 1 END,
                tn.project_id,
                COALESCE(tn.parent_id, 0),
                tn.sort_order,
                tn.id
        """
        with self._database.connection() as conn:
            rows = conn.execute(query, (1 if include_archived_conversations else 0,)).fetchall()
        return [self._row_to_node(row) for row in rows]

    def get(self, node_id: int) -> TreeNode | None:
        with self._database.connection() as conn:
            row = conn.execute("SELECT * FROM tree_nodes WHERE id = ?", (node_id,)).fetchone()
        return self._row_to_node(row) if row else None

    def get_project_root(self, project_id: int) -> TreeNode | None:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT * FROM tree_nodes
                WHERE project_id = ? AND node_type = 'project'
                ORDER BY id ASC
                LIMIT 1
                """,
                (project_id,),
            ).fetchone()
        return self._row_to_node(row) if row else None

    def create(
        self,
        *,
        project_id: int,
        parent_id: int | None,
        node_type: str,
        title: str,
        metadata_json: dict[str, Any] | None = None,
        can_have_children: bool | None = None,
        can_have_messages: bool | None = None,
        is_conversation: bool | None = None,
    ) -> TreeNode:
        timestamp = utc_now()
        sort_order = self.next_sort_order(project_id=project_id, parent_id=parent_id)
        flags = _node_flags_for_type(
            node_type,
            can_have_children=can_have_children,
            can_have_messages=can_have_messages,
            is_conversation=is_conversation,
        )
        with self._database.connection() as conn:
            cursor = conn.execute(
                """
                INSERT INTO tree_nodes (
                    stable_id, project_id, parent_id, node_type, title, sort_order,
                    can_have_children, can_have_messages, is_conversation,
                    metadata_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    self._next_stable_id(conn),
                    project_id,
                    parent_id,
                    node_type,
                    title,
                    sort_order,
                    1 if flags["can_have_children"] else 0,
                    1 if flags["can_have_messages"] else 0,
                    1 if flags["is_conversation"] else 0,
                    json.dumps(metadata_json or {}, sort_keys=True),
                    timestamp,
                    timestamp,
                ),
            )
            node_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM tree_nodes WHERE id = ?", (node_id,)).fetchone()
        return self._row_to_node(row)

    def update_title(self, node_id: int, title: str) -> TreeNode:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                "UPDATE tree_nodes SET title = ?, updated_at = ? WHERE id = ?",
                (title, timestamp, node_id),
            )
            row = conn.execute("SELECT * FROM tree_nodes WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            raise LookupError(f"Tree node {node_id} was not found")
        return self._row_to_node(row)

    def update_metadata(self, node_id: int, metadata_json: dict[str, Any]) -> TreeNode:
        timestamp = utc_now()
        with self._database.connection() as conn:
            conn.execute(
                "UPDATE tree_nodes SET metadata_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(metadata_json or {}, sort_keys=True), timestamp, node_id),
            )
            row = conn.execute("SELECT * FROM tree_nodes WHERE id = ?", (node_id,)).fetchone()
        if row is None:
            raise LookupError(f"Tree node {node_id} was not found")
        return self._row_to_node(row)

    def update_parent(self, node_id: int, parent_id: int | None) -> TreeNode:
        node = self.get(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        timestamp = utc_now()
        sort_order = self.next_sort_order(project_id=node.project_id, parent_id=parent_id)
        with self._database.connection() as conn:
            conn.execute(
                """
                UPDATE tree_nodes
                SET parent_id = ?, sort_order = ?, updated_at = ?
                WHERE id = ?
                """,
                (parent_id, sort_order, timestamp, node_id),
            )
            row = conn.execute("SELECT * FROM tree_nodes WHERE id = ?", (node_id,)).fetchone()
        return self._row_to_node(row)

    def delete_subtree(self, node_id: int) -> None:
        with self._database.connection() as conn:
            conn.execute("DELETE FROM tree_nodes WHERE id = ?", (node_id,))

    def next_sort_order(self, *, project_id: int, parent_id: int | None) -> int:
        with self._database.connection() as conn:
            row = conn.execute(
                """
                SELECT COALESCE(MAX(sort_order), -1) AS max_sort
                FROM tree_nodes
                WHERE project_id = ?
                  AND ((parent_id IS NULL AND ? IS NULL) OR parent_id = ?)
                """,
                (project_id, parent_id, parent_id),
            ).fetchone()
        max_sort = int(row["max_sort"]) if row and row["max_sort"] is not None else -1
        return max_sort + 1

    def _next_stable_id(self, conn: object) -> str:
        while True:
            stable_id = generate_stable_id("node")
            row = conn.execute("SELECT id FROM tree_nodes WHERE stable_id = ? LIMIT 1", (stable_id,)).fetchone()
            if row is None:
                return stable_id

    def get_state_summary(self, *, include_archived_conversations: bool = False) -> tuple[int, str]:
        query = """
            SELECT COUNT(*) AS item_count, COALESCE(MAX(tn.updated_at), '') AS max_updated_at
            FROM tree_nodes tn
            LEFT JOIN conversations c ON c.tree_node_id = tn.id
            WHERE (? = 1)
               OR tn.node_type != 'conversation'
               OR COALESCE(c.archived, 0) = 0
        """
        with self._database.connection() as conn:
            row = conn.execute(query, (1 if include_archived_conversations else 0,)).fetchone()
        if row is None:
            return 0, ""
        return int(row["item_count"] or 0), str(row["max_updated_at"] or "")

    @staticmethod
    def _row_to_node(row: sqlite3.Row) -> TreeNode:
        metadata = json.loads(row["metadata_json"] or "{}")
        stable_id = str(row["stable_id"] or "") if _row_has_key(row, "stable_id") else ""
        node_id = int(row["id"])
        return TreeNode(
            id=node_id,
            stable_id=stable_id,
            project_id=int(row["project_id"]),
            parent_id=int(row["parent_id"]) if row["parent_id"] is not None else None,
            access_group_id=(
                int(row["access_group_id"])
                if _row_has_key(row, "access_group_id") and row["access_group_id"] is not None
                else None
            ),
            node_type=str(row["node_type"]),
            title=str(row["title"]),
            sort_order=int(row["sort_order"]),
            can_have_children=_row_bool(row, "can_have_children", default=_default_can_have_children(str(row["node_type"]))),
            can_have_messages=_row_bool(row, "can_have_messages", default=str(row["node_type"]) == "conversation"),
            is_conversation=_row_bool(row, "is_conversation", default=str(row["node_type"]) == "conversation"),
            remote_alias=normalize_remote_alias(
                metadata.get(REMOTE_ALIAS_METADATA_KEY),
                mount_node_id=node_id,
                mount_stable_id=stable_id,
            ),
            local_alias=normalize_local_alias(
                metadata.get(LOCAL_ALIAS_METADATA_KEY),
                mount_node_id=node_id,
                mount_stable_id=stable_id,
            ),
            hidden=_metadata_bool(metadata, "hidden"),
            metadata_json=metadata,
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
        )


def _row_has_key(row: sqlite3.Row, key: str) -> bool:
    try:
        return key in row.keys()
    except AttributeError:
        return key in row


def _row_bool(row: sqlite3.Row, key: str, *, default: bool) -> bool:
    if not _row_has_key(row, key) or row[key] is None:
        return default
    return bool(row[key])


def _metadata_bool(metadata: object, key: str) -> bool:
    if not isinstance(metadata, dict):
        return False
    value = metadata.get(key)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    normalized = str(value).strip().lower()
    return normalized in {"1", "true", "yes", "on"}


def _default_can_have_children(node_type: str) -> bool:
    return node_type in {"project", "category", "conversation", "remote_alias"}


def _node_flags_for_type(
    node_type: str,
    *,
    can_have_children: bool | None,
    can_have_messages: bool | None,
    is_conversation: bool | None,
) -> dict[str, bool]:
    inferred_conversation = node_type == "conversation"
    return {
        "can_have_children": _default_can_have_children(node_type) if can_have_children is None else can_have_children,
        "can_have_messages": inferred_conversation if can_have_messages is None else can_have_messages,
        "is_conversation": inferred_conversation if is_conversation is None else is_conversation,
    }
