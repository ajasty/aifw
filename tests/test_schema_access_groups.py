from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.data.db import Database
from backend.data import schema


class SchemaAccessGroupTests(unittest.TestCase):
    def test_mysql_unique_index_parser_finds_columns(self) -> None:
        table_name, column_names = schema._parse_mysql_index_create_statement(
            "CREATE UNIQUE INDEX uq_tree_nodes_stable_id ON tree_nodes(stable_id)"
        )

        self.assertEqual(table_name, "tree_nodes")
        self.assertEqual(column_names, ["stable_id"])

    def test_sqlite_schema_creates_access_group_tables_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            Database(db_path).initialize()

            conn = sqlite3.connect(db_path)
            try:
                tables = _table_names(conn)
                self.assertTrue(
                    {
                        "access_groups",
                        "access_group_users",
                        "access_group_groups",
                        "access_group_rights",
                    }.issubset(tables)
                )
                self.assertIn("access_group_ids_json", _column_names(conn, "users"))
                self.assertIn("access_group_id", _column_names(conn, "projects"))
                self.assertIn("access_group_id", _column_names(conn, "tree_nodes"))
                self.assertIn("stable_id", _column_names(conn, "tree_nodes"))

                conn.execute(
                    """
                    INSERT INTO users (login_name, display_name, password_hash, role, disabled, created_at, updated_at)
                    VALUES ('alice', 'Alice', 'hash', 'user', 0, 'now', 'now')
                    """
                )
                row = conn.execute("SELECT access_group_ids_json FROM users WHERE login_name = 'alice'").fetchone()
                self.assertEqual(row[0], "[]")
                conn.execute(
                    """
                    INSERT INTO access_groups (name, description, created_by_user_id, archived, created_at, updated_at)
                    VALUES ('project-linux', '', 1, 0, 'now', 'now')
                    """
                )
                conn.execute(
                    """
                    INSERT INTO access_groups (name, description, created_by_user_id, archived, created_at, updated_at)
                    VALUES ('maintainers', '', 1, 0, 'now', 'now')
                    """
                )
                conn.execute("INSERT INTO access_group_users (group_id, user_id, created_at) VALUES (2, 1, 'now')")
                conn.execute("INSERT INTO access_group_groups (group_id, member_group_id, created_at) VALUES (1, 2, 'now')")
                conn.execute(
                    """
                    INSERT INTO access_group_rights (
                        grantee_group_id, target_group_id, right_name, created_at, updated_at
                    )
                    VALUES (2, 1, 'write', 'now', 'now')
                    """
                )
            finally:
                conn.close()

    def test_sqlite_migration_adds_access_group_columns_to_existing_tables(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            conn = sqlite3.connect(db_path)
            try:
                conn.executescript(
                    """
                    CREATE TABLE users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        login_name TEXT NOT NULL,
                        display_name TEXT NOT NULL,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL CHECK(role IN ('admin', 'executor', 'guest', 'user')),
                        disabled INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE projects (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        name TEXT NOT NULL,
                        description TEXT NOT NULL DEFAULT '',
                        created_by_user_id INTEGER NULL,
                        default_model TEXT NULL,
                        default_response_profile TEXT NULL,
                        default_reasoning_effort TEXT NULL,
                        instruction_text TEXT NOT NULL DEFAULT '',
                        default_temperature REAL NULL,
                        inherit_by_default INTEGER NOT NULL DEFAULT 1,
                        archived INTEGER NOT NULL DEFAULT 0,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    CREATE TABLE tree_nodes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        project_id INTEGER NOT NULL,
                        parent_id INTEGER NULL,
                        node_type TEXT NOT NULL CHECK(node_type IN ('project', 'category', 'conversation')),
                        title TEXT NOT NULL,
                        sort_order INTEGER NOT NULL DEFAULT 0,
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );

                    INSERT INTO users (login_name, display_name, password_hash, role, disabled, created_at, updated_at)
                    VALUES ('legacy', 'Legacy', 'hash', 'user', 0, 'then', 'then');

                    INSERT INTO projects (
                        name, description, created_by_user_id, default_model, default_response_profile,
                        default_reasoning_effort, instruction_text, default_temperature, inherit_by_default,
                        archived, created_at, updated_at
                    )
                    VALUES ('Legacy Project', '', 1, NULL, NULL, NULL, '', NULL, 1, 0, 'then', 'then');

                    INSERT INTO tree_nodes (
                        project_id, parent_id, node_type, title, sort_order, metadata_json, created_at, updated_at
                    )
                    VALUES (1, NULL, 'project', 'Legacy Project', 0, '{}', 'then', 'then');
                    """
                )
                conn.commit()
            finally:
                conn.close()

            Database(db_path).initialize()

            conn = sqlite3.connect(db_path)
            try:
                self.assertIn("access_group_ids_json", _column_names(conn, "users"))
                self.assertIn("access_group_id", _column_names(conn, "projects"))
                self.assertIn("access_group_id", _column_names(conn, "tree_nodes"))
                self.assertIn("stable_id", _column_names(conn, "tree_nodes"))
                self.assertIn("access_groups", _table_names(conn))
                row = conn.execute("SELECT access_group_ids_json FROM users WHERE login_name = 'legacy'").fetchone()
                self.assertEqual(row[0], "[]")
                row = conn.execute("SELECT stable_id FROM tree_nodes WHERE id = 1").fetchone()
                self.assertTrue(str(row[0]).startswith("node_"))
            finally:
                conn.close()


def _table_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {str(row[0]) for row in rows}


def _column_names(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(row[1]) for row in rows}


if __name__ == "__main__":
    unittest.main()
