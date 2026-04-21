from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.data.db import Database
from backend.data.schema_migrations import CURRENT_SCHEMA_VERSION, TOP_PROJECT_NAME
from lib.workspace_protocol.entities import CATEGORY_SETTINGS_KEY


class SchemaMigrationTests(unittest.TestCase):
    def test_initialize_records_current_schema_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            Database(db_path).initialize()

            with sqlite3.connect(db_path) as conn:
                row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()

            self.assertIsNotNone(row)
            self.assertEqual(row[0], CURRENT_SCHEMA_VERSION)

    def test_initialize_bootstraps_legacy_database_without_schema_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            with sqlite3.connect(db_path) as conn:
                conn.execute(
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
                    )
                    """
                )

            Database(db_path).initialize()

            with sqlite3.connect(db_path) as conn:
                row = conn.execute("SELECT version FROM schema_version WHERE id = 1").fetchone()

            self.assertIsNotNone(row)
            self.assertEqual(row[0], CURRENT_SCHEMA_VERSION)

    def test_initialize_rejects_future_schema_version(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            with sqlite3.connect(db_path) as conn:
                conn.execute(
                    """
                    CREATE TABLE schema_version (
                        id INTEGER PRIMARY KEY CHECK(id = 1),
                        version INTEGER NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    "INSERT INTO schema_version (id, version, updated_at) VALUES (1, ?, 'future')",
                    (CURRENT_SCHEMA_VERSION + 1,),
                )

            with self.assertRaises(RuntimeError):
                Database(db_path).initialize()

    def test_v2_migration_folds_legacy_project_roots_under_top(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            Database(db_path).initialize()

            with sqlite3.connect(db_path) as conn:
                legacy_project_id = conn.execute(
                    """
                    INSERT INTO projects (
                        name, description, created_by_user_id, default_model, default_response_profile,
                        default_reasoning_effort, instruction_text, instruction_mode, default_temperature,
                        inherit_by_default, archived, created_at, updated_at
                    )
                    VALUES ('Legacy Project', 'Old description', NULL, 'gpt-5-mini', NULL,
                            'high', 'Legacy rules', 'append', 0.3, 1, 0, 'then', 'then')
                    """
                ).lastrowid
                legacy_root_id = conn.execute(
                    """
                    INSERT INTO tree_nodes (
                        stable_id, project_id, parent_id, node_type, title, sort_order,
                        metadata_json, created_at, updated_at
                    )
                    VALUES ('node_legacy_root', ?, NULL, 'project', 'Legacy Project', 0, '{}', 'then', 'then')
                    """,
                    (legacy_project_id,),
                ).lastrowid
                legacy_child_id = conn.execute(
                    """
                    INSERT INTO tree_nodes (
                        stable_id, project_id, parent_id, node_type, title, sort_order,
                        metadata_json, created_at, updated_at
                    )
                    VALUES ('node_legacy_child', ?, ?, 'category', 'Notes', 0, '{}', 'then', 'then')
                    """,
                    (legacy_project_id, legacy_root_id),
                ).lastrowid
                conn.execute(
                    """
                    INSERT INTO conversations (project_id, tree_node_id, title, created_at, updated_at)
                    VALUES (?, ?, 'Planning', 'then', 'then')
                    """,
                    (legacy_project_id, legacy_child_id),
                )
                conn.execute("UPDATE schema_version SET version = 1 WHERE id = 1")

            Database(db_path).initialize()

            with sqlite3.connect(db_path) as conn:
                top_project = conn.execute(
                    "SELECT id, archived FROM projects WHERE name = ?",
                    (TOP_PROJECT_NAME,),
                ).fetchone()
                assert top_project is not None
                top_project_id = int(top_project[0])
                self.assertEqual(int(top_project[1]), 0)

                top_root = conn.execute(
                    "SELECT id, metadata_json FROM tree_nodes WHERE project_id = ? AND parent_id IS NULL",
                    (top_project_id,),
                ).fetchone()
                assert top_root is not None
                top_root_id = int(top_root[0])
                self.assertTrue(json.loads(top_root[1])["hidden"])

                legacy_project = conn.execute(
                    "SELECT archived FROM projects WHERE id = ?",
                    (legacy_project_id,),
                ).fetchone()
                self.assertEqual(int(legacy_project[0]), 1)

                moved_root = conn.execute(
                    """
                    SELECT project_id, parent_id, node_type, title, metadata_json
                    FROM tree_nodes
                    WHERE id = ?
                    """,
                    (legacy_root_id,),
                ).fetchone()
                self.assertEqual(int(moved_root[0]), top_project_id)
                self.assertEqual(int(moved_root[1]), top_root_id)
                self.assertEqual(moved_root[2], "category")
                self.assertEqual(moved_root[3], "Legacy Project")
                metadata = json.loads(moved_root[4])
                self.assertEqual(metadata["legacy_project_id"], legacy_project_id)
                self.assertEqual(metadata[CATEGORY_SETTINGS_KEY]["description"], "Old description")
                self.assertEqual(metadata[CATEGORY_SETTINGS_KEY]["default_model"], "gpt-5-mini")
                self.assertEqual(metadata[CATEGORY_SETTINGS_KEY]["instruction_text"], "Legacy rules")

                moved_child = conn.execute(
                    "SELECT project_id FROM tree_nodes WHERE id = ?",
                    (legacy_child_id,),
                ).fetchone()
                self.assertEqual(int(moved_child[0]), top_project_id)
                moved_conversation = conn.execute(
                    "SELECT project_id FROM conversations WHERE tree_node_id = ?",
                    (legacy_child_id,),
                ).fetchone()
                self.assertEqual(int(moved_conversation[0]), top_project_id)


if __name__ == "__main__":
    unittest.main()
