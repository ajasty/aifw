from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from backend.data.db import Database, DatabaseConfig
from backend.data.repositories.project_repository import ProjectRepository
from backend.data.repositories.tree_repository import TreeRepository
from backend.data.repositories.user_repository import UserRepository
from executors.admin_executor import AdminExecutorToolRunner


class AdminExecutorTests(unittest.TestCase):
    def test_admin_executor_manages_users_permissions_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            self._seed_workspace(db_path)
            runner = AdminExecutorToolRunner(
                roots=[],
                unsafe_full_access=False,
                default_root=Path(temp_dir),
                database_config=DatabaseConfig.sqlite(db_path),
            )

            result = runner.execute(
                "admin_set_remote_alias",
                {
                    "node_path": "Project",
                    "host": "127.0.0.1",
                    "port": 9876,
                    "remote_path": "/Remote",
                    "label": "Remote",
                },
            )
            self.assertIn("127.0.0.1:9876/Remote", result["stdout"])

            result = runner.execute("admin_list_nodes", {"parent_node": "0", "recursive": True})
            self.assertIn("Project", result["stdout"])
            self.assertIn("node_", result["stdout"])

            result = runner.execute("admin_dump_node", {"node_path": "Project", "include_root": True})
            dump_payload = json.loads(str(result["stdout"]))
            self.assertEqual(dump_payload["format"], "aifw-admin-node-subtree-v1")
            self.assertEqual(dump_payload["source"]["title"], "Project")
            self.assertEqual(dump_payload["nodes"][0]["title"], "Project")

            result = runner.execute(
                "admin_add_perm",
                {"user_path": "alice", "node_path": "Project", "permission_set": "read,write"},
            )
            self.assertIn("added", result["stdout"])

            result = runner.execute("admin_list_perm", {"node_path": "Project"})
            self.assertIn("alice", result["stdout"])
            self.assertIn("write", result["stdout"])

            result = runner.execute(
                "admin_create_user",
                {"login": "bob", "name": "Bob", "password": "secret", "role": "user"},
            )
            self.assertIn("created user", result["stdout"])
            result = runner.execute(
                "admin_create_user",
                {"login": "sensor-hub", "name": "Sensor Hub", "password": "secret", "role": "connector"},
            )
            self.assertIn("created user", result["stdout"])

            runner.execute("admin_set_role", {"user_path": "bob", "role": "executor"})
            runner.execute("admin_set_password", {"user_path": "bob", "password": "new-secret"})
            runner.execute("admin_disable_user", {"user_path": "bob"})
            runner.execute("admin_enable_user", {"user_path": "bob"})
            runner.execute("admin_clear_remote_alias", {"node_path": "Project"})

            conn = sqlite3.connect(db_path)
            try:
                bob = conn.execute("SELECT role, disabled FROM users WHERE login_name = 'bob'").fetchone()
                self.assertEqual(bob, ("executor", 0))
                connector = conn.execute("SELECT role, disabled FROM users WHERE login_name = 'sensor-hub'").fetchone()
                self.assertEqual(connector, ("connector", 0))
                metadata = conn.execute("SELECT metadata_json FROM tree_nodes WHERE id = 1").fetchone()[0]
            finally:
                conn.close()
            self.assertNotIn("remote_alias", metadata)

    def _seed_workspace(self, db_path: Path) -> None:
        database = Database(db_path)
        database.initialize()
        user = UserRepository(database).create(
            login_name="alice",
            display_name="Alice",
            password_hash="",
            role="user",
            disabled=False,
        )
        project = ProjectRepository(database).create(
            name="Project",
            description="",
            created_by_user_id=user.id,
            default_model=None,
            default_response_profile=None,
            default_reasoning_effort=None,
            instruction_text="",
            default_temperature=None,
            inherit_by_default=True,
        )
        TreeRepository(database).create(
            project_id=project.id,
            parent_id=None,
            node_type="project",
            title=project.name,
            metadata_json={},
        )


if __name__ == "__main__":
    unittest.main()
