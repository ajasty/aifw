from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import re
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from backend.data.db import Database, DatabaseConfig
from backend.data.repositories.conversation_repository import ConversationRepository
from backend.data.repositories.message_repository import MessageRepository
from backend.data.repositories.project_repository import ProjectRepository
from backend.data.repositories.tree_repository import TreeRepository
from backend.data.repositories.user_repository import UserRepository
from backend.services.workspace_access import TOP_PROJECT_NAME
from cli import admin_tool


class AdminToolTests(unittest.TestCase):
    def test_list_nodes_add_and_remove_permission(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            self._seed_workspace(db_path)

            output = self._run_cli("--db", str(db_path), "list_nodes")
            self.assertIn("Project", output)
            project_node = self._node_by_title(db_path, "Project")
            stable_id = output.split("\t")[1]
            self.assertTrue(stable_id.startswith("node_"))

            output = self._run_cli("--db", str(db_path), "list_nodes", "0")
            self.assertIn("Project", output)

            output = self._run_cli("--db", str(db_path), "add_perm", "alice", "Project", "read,write")
            self.assertIn("added", output)

            conn = sqlite3.connect(db_path)
            try:
                rights = {
                    row[0]
                    for row in conn.execute(
                        """
                        SELECT agr.right_name
                        FROM access_group_rights agr
                        JOIN access_groups grantee ON grantee.id = agr.grantee_group_id
                        JOIN access_groups target ON target.id = agr.target_group_id
                        WHERE grantee.name = 'user:alice' AND target.name = ?
                        """,
                        (f"node:{project_node.id}",),
                    ).fetchall()
                }
                self.assertEqual(rights, {"visibility", "browse", "write"})
                row = conn.execute("SELECT access_group_id FROM tree_nodes WHERE id = ?", (project_node.id,)).fetchone()
                self.assertIsNotNone(row[0])
                event = conn.execute(
                    "SELECT event_name, payload_json FROM change_events ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(event[0], "workspace.visibility_changed")
                payload = json.loads(event[1])
                self.assertEqual(payload["reason"], "permission_added")
                self.assertEqual(payload["affected_user_ids"], [1])
            finally:
                conn.close()

            output = self._run_cli("--db", str(db_path), "rm_perm", "alice", "Project", "write")
            self.assertIn("removed write", output)

            conn = sqlite3.connect(db_path)
            try:
                rights = {
                    row[0]
                    for row in conn.execute(
                        """
                        SELECT agr.right_name
                        FROM access_group_rights agr
                        JOIN access_groups grantee ON grantee.id = agr.grantee_group_id
                        JOIN access_groups target ON target.id = agr.target_group_id
                        WHERE grantee.name = 'user:alice' AND target.name = ?
                        """,
                        (f"node:{project_node.id}",),
                    ).fetchall()
                }
                self.assertEqual(rights, {"visibility", "browse"})
            finally:
                conn.close()

            output = self._run_cli("--db", str(db_path), "migrate_node_ids")
            self.assertIn("missing=0", output)
            output = self._run_cli("--db", str(db_path), "add_perm", "alice", stable_id, "join")
            self.assertIn("added join", output)

            output = self._run_cli(
                "--db",
                str(db_path),
                "set_remote_alias",
                "Project",
                "127.0.0.1",
                "8766",
                "--remote-path",
                "/Shared",
                "--label",
                "Shard",
            )
            self.assertIn("127.0.0.1:8766/Shared", output)

            output = self._run_cli("--db", str(db_path), "resolve_remote_alias", "Project")
            self.assertIn('"host": "127.0.0.1"', output)
            self.assertIn('"path": "/Shared"', output)

            node = TreeRepository(Database(db_path)).get(project_node.id)
            self.assertIsNotNone(node)
            self.assertIsNotNone(node.remote_alias)
            self.assertEqual(node.remote_alias.host, "127.0.0.1")

            conn = sqlite3.connect(db_path)
            try:
                event = conn.execute(
                    "SELECT event_name, payload_json FROM change_events ORDER BY id DESC LIMIT 1"
                ).fetchone()
                self.assertEqual(event[0], "workspace.changed")
                payload = json.loads(event[1])
                self.assertEqual(payload["reason"], "remote_alias_updated")
                self.assertEqual(payload["node_id"], project_node.id)
            finally:
                conn.close()

    def test_dump_and_restore_db(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            source_path = Path(temp_dir) / "source.sqlite3"
            target_path = Path(temp_dir) / "target.sqlite3"
            self._seed_workspace(source_path)

            dump = self._run_cli("--db", str(source_path), "dump_db")
            self.assertIn("CREATE TABLE users", dump)

            stderr = io.StringIO()
            with patch.object(sys, "stdin", io.StringIO(dump)), redirect_stderr(stderr):
                exit_code = admin_tool.main(["--db", str(target_path), "restore_db"])
            self.assertEqual(exit_code, 0, stderr.getvalue())

            output = self._run_cli("--db", str(target_path), "list_users")
            self.assertIn("alice", output)

    def test_add_credentials_command_updates_user_credentials(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            self._seed_workspace(db_path)

            output = self._run_cli(
                "--db",
                str(db_path),
                "add_credentials",
                "alice",
                json.dumps(
                    [
                        {
                            "grantor": "Linux Dev",
                            "rights": ["view_agent_instructions"],
                            "write_access": True,
                            "payload": {"agent": "linux-dev"},
                        },
                        {
                            "name": "billing",
                            "grantor": "Billing",
                            "payload": {"plan": "test"},
                        },
                    ]
                ),
            )
            self.assertIn("updated credentials for alice", output)

            database = Database(db_path)
            user = UserRepository(database).get_by_login_name("alice")
            self.assertIsNotNone(user)
            assert user is not None
            credentials = UserRepository(database).get_credentials(user.id, credential_names=["linux dev", "missing"])
            self.assertEqual(len(credentials), 1)
            self.assertEqual(credentials[0]["name"], "linux_dev")
            self.assertTrue(credentials[0]["write_access"])
            self.assertEqual(credentials[0]["payload"], {"agent": "linux-dev"})

    def test_dump_and_restore_node_subtree_stops_at_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            db_path = Path(temp_dir) / "workspace.sqlite3"
            self._seed_workspace(db_path)
            database = Database(db_path)
            tree_repository = TreeRepository(database)
            project_node = self._node_by_title(db_path, "Project")
            source_category = tree_repository.create(
                project_id=project_node.project_id,
                parent_id=project_node.id,
                node_type="category",
                title="Source",
                metadata_json={},
            )
            chat_node = tree_repository.create(
                project_id=project_node.project_id,
                parent_id=source_category.id,
                node_type="conversation",
                title="Chat",
                metadata_json={},
            )
            conversation = ConversationRepository(database).create(
                project_id=project_node.project_id,
                tree_node_id=chat_node.id,
                title="Chat",
                created_by_user_id=None,
                model_override=None,
                response_profile_override=None,
                reasoning_effort_override=None,
                instruction_override=None,
                temperature_override=None,
                inherits_project_defaults=True,
            )
            MessageRepository(database).create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="hello from source",
                status="complete",
            )
            alias_node = tree_repository.create(
                project_id=project_node.project_id,
                parent_id=project_node.id,
                node_type="category",
                title="Alias",
                metadata_json={
                    admin_tool.REMOTE_ALIAS_METADATA_KEY: admin_tool.remote_alias_metadata(
                        "127.0.0.1",
                        9876,
                        "/Remote",
                        "Remote",
                    )
                },
            )
            tree_repository.create(
                project_id=project_node.project_id,
                parent_id=alias_node.id,
                node_type="category",
                title="ShouldNotDump",
                metadata_json={},
            )

            dump = self._run_cli("--db", str(db_path), "dump_node", "Project")
            self.assertIn('"title": "Source"', dump)
            self.assertIn('"title": "Alias"', dump)
            self.assertNotIn("ShouldNotDump", dump)
            self.assertIn("hello from source", dump)

            root_dump = self._run_cli("--db", str(db_path), "dump_node", "0")
            root_payload = json.loads(root_dump)
            self.assertEqual(root_payload["source"]["id"], 0)
            self.assertEqual(root_payload["source"]["node_type"], "root")
            self.assertIn('"title": "Project"', root_dump)

            stderr = io.StringIO()
            with patch.object(sys, "stdin", io.StringIO(dump)), redirect_stderr(stderr):
                exit_code = admin_tool.main(["--db", str(db_path), "restore_node", "Project/Restored"])
            self.assertEqual(exit_code, 0, stderr.getvalue())

            output = self._run_cli("--db", str(db_path), "list_nodes", "Project", "--recursive")
            self.assertIn("Project/Restored/Source/Chat", output)
            self.assertIn("Project/Restored/Alias", output)
            self.assertNotIn("Project/Restored/Alias/ShouldNotDump", output)

            conn = sqlite3.connect(db_path)
            try:
                restored_root = conn.execute("SELECT id FROM tree_nodes WHERE title = 'Restored'").fetchone()[0]
                restored_source = conn.execute(
                    "SELECT id FROM tree_nodes WHERE title = 'Source' AND parent_id = ?",
                    (restored_root,),
                ).fetchone()[0]
                restored_chat = conn.execute(
                    "SELECT id FROM tree_nodes WHERE title = 'Chat' AND parent_id = ?",
                    (restored_source,),
                ).fetchone()[0]
                restored_conversation = conn.execute(
                    "SELECT id FROM conversations WHERE tree_node_id = ?",
                    (restored_chat,),
                ).fetchone()[0]
                message = conn.execute(
                    "SELECT content_markdown FROM messages WHERE conversation_id = ?",
                    (restored_conversation,),
                ).fetchone()[0]
            finally:
                conn.close()
            self.assertEqual(message, "hello from source")

    def test_mysql_dump_and_restore_json(self) -> None:
        config = DatabaseConfig.mysql(
            host="db.example.test",
            port=3306,
            user="admin",
            password="secret",
            database="workspace",
        )
        source_conn = _FakeMySQLConnection(
            columns={
                "tree_nodes": ["id", "title"],
                "users": ["id", "login_name"],
            },
            rows={
                "tree_nodes": [{"id": 10, "title": "Project"}],
                "users": [{"id": 1, "login_name": "alice"}],
            },
        )
        output = io.StringIO()
        with patch.object(admin_tool, "Database", return_value=_FakeDatabase(source_conn)):
            admin_tool._dump_db(config, output)

        payload = json.loads(output.getvalue())
        self.assertEqual(payload["format"], admin_tool.MYSQL_DUMP_FORMAT)
        self.assertEqual([table["name"] for table in payload["tables"]], ["tree_nodes", "users"])

        target_conn = _FakeMySQLConnection(
            columns={
                "tree_nodes": ["id", "title"],
                "users": ["id", "login_name"],
            },
            rows={
                "tree_nodes": [{"id": 99, "title": "Old"}],
                "users": [{"id": 99, "login_name": "old"}],
            },
        )
        target_db = _FakeDatabase(target_conn)
        with patch.object(admin_tool, "Database", return_value=target_db), redirect_stderr(io.StringIO()):
            admin_tool._restore_db(config, io.StringIO(output.getvalue()), replace=True)

        self.assertTrue(target_db.initialized)
        self.assertEqual(target_conn.rows["tree_nodes"], [{"id": 10, "title": "Project"}])
        self.assertEqual(target_conn.rows["users"], [{"id": 1, "login_name": "alice"}])

    def test_database_config_accepts_stripped_mysql_yaml(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "db.yaml"
            config_path.write_text(
                "\n".join(
                    [
                        "backend: mysql",
                        "mysql:",
                        "  host: db.example.test",
                        "  port: 3307",
                        "  user: admin",
                        "  password: secret",
                        "  database: workspace",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                config=config_path,
                backend=None,
                db=None,
                mysql_host=None,
                mysql_port=None,
                mysql_user=None,
                mysql_password=None,
                mysql_database=None,
            )

            config = admin_tool._database_config_from_args(args)

            self.assertEqual(config.backend, "mysql")
            self.assertEqual(config.mysql_host, "db.example.test")
            self.assertEqual(config.mysql_port, 3307)
            self.assertEqual(config.mysql_user, "admin")
            self.assertEqual(config.mysql_password, "secret")
            self.assertEqual(config.mysql_database, "workspace")

    def test_database_config_accepts_flat_mysql_db_stanza(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "db.yaml"
            config_path.write_text(
                "\n".join(
                    [
                        "db:",
                        "  backend: mysql",
                        "  host: db.example.test",
                        "  port: 3308",
                        "  user: root",
                        "  password: root-secret",
                        "  database: workspace_flat",
                        "",
                    ]
                ),
                encoding="utf-8",
            )
            args = argparse.Namespace(
                config=config_path,
                backend=None,
                db=None,
                mysql_host=None,
                mysql_port=None,
                mysql_user=None,
                mysql_password=None,
                mysql_database=None,
            )

            config = admin_tool._database_config_from_args(args)

            self.assertEqual(config.backend, "mysql")
            self.assertEqual(config.mysql_host, "db.example.test")
            self.assertEqual(config.mysql_port, 3308)
            self.assertEqual(config.mysql_user, "root")
            self.assertEqual(config.mysql_password, "root-secret")
            self.assertEqual(config.mysql_database, "workspace_flat")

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
        project = next(
            item
            for item in ProjectRepository(database).list_all(include_archived=True)
            if item.name == TOP_PROJECT_NAME
        )
        top_root = TreeRepository(database).get_project_root(project.id)
        if top_root is None:
            raise AssertionError("top project root was not initialized")
        TreeRepository(database).create(
            project_id=project.id,
            parent_id=top_root.id,
            node_type="category",
            title="Project",
            metadata_json={},
        )

    def _node_by_title(self, db_path: Path, title: str):
        database = Database(db_path)
        for node in TreeRepository(database).list_all(include_archived_conversations=True):
            if node.title == title:
                return node
        raise AssertionError(f"Node {title!r} was not found")

    def _run_cli(self, *args: str) -> str:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            exit_code = admin_tool.main(list(args))
        self.assertEqual(exit_code, 0, stderr.getvalue())
        return stdout.getvalue()


class _FakeCursor:
    def __init__(self, rows: list[dict[str, object]] | None = None) -> None:
        self._rows = list(rows or [])

    @property
    def rowcount(self) -> int:
        return len(self._rows)

    def fetchone(self) -> dict[str, object] | None:
        return self._rows[0] if self._rows else None

    def fetchall(self) -> list[dict[str, object]]:
        return list(self._rows)


class _FakeMySQLConnection:
    def __init__(self, *, columns: dict[str, list[str]], rows: dict[str, list[dict[str, object]]]) -> None:
        self.columns = {name: list(values) for name, values in columns.items()}
        self.rows = {name: [dict(row) for row in values] for name, values in rows.items()}

    def execute(self, query: str, params: tuple[object, ...] | None = None) -> _FakeCursor:
        params = params or ()
        if "information_schema.tables" in query:
            return _FakeCursor([{"table_name": table_name} for table_name in sorted(self.columns)])
        if "information_schema.columns" in query:
            return _FakeCursor([{"column_name": column} for column in self.columns[str(params[0])]])
        if query.strip().upper().startswith("SET FOREIGN_KEY_CHECKS"):
            return _FakeCursor()
        delete_match = re.search(r"DELETE\s+FROM\s+`([^`]+)`", query, re.IGNORECASE)
        if delete_match is not None:
            self.rows[delete_match.group(1)] = []
            return _FakeCursor()
        select_match = re.search(r"SELECT\s+.+\s+FROM\s+`([^`]+)`", query, re.IGNORECASE | re.DOTALL)
        if select_match is not None:
            return _FakeCursor(self.rows[select_match.group(1)])
        raise AssertionError(f"unexpected fake MySQL query: {query}")

    def executemany(self, query: str, param_sets: list[list[object]]) -> _FakeCursor:
        table_match = re.search(r"INSERT\s+INTO\s+`([^`]+)`", query, re.IGNORECASE)
        columns_match = re.search(r"\((`[^)]+`(?:,\s*`[^)]+`)*)\)\s+VALUES", query, re.IGNORECASE)
        if table_match is None or columns_match is None:
            raise AssertionError(f"unexpected fake MySQL insert: {query}")
        table_name = table_match.group(1)
        columns = [part.strip().strip("`") for part in columns_match.group(1).split(",")]
        self.rows.setdefault(table_name, [])
        for values in param_sets:
            self.rows[table_name].append(dict(zip(columns, values, strict=True)))
        return _FakeCursor()


class _FakeDatabase:
    display_name = "mysql://admin@db.example.test:3306/workspace"

    def __init__(self, conn: _FakeMySQLConnection) -> None:
        self.conn = conn
        self.initialized = False

    def initialize(self) -> None:
        self.initialized = True

    def connection(self) -> "_FakeDatabase":
        return self

    def __enter__(self) -> _FakeMySQLConnection:
        return self.conn

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        return None


if __name__ == "__main__":
    unittest.main()
