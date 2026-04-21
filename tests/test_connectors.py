from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from connectors.directory_connector import DirectoryConnector
from lib.workspace_protocol.entities import TreeNode
from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION


class ConnectorTests(unittest.TestCase):
    def test_create_category_parent_zero_creates_root_category(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_category",
                    "params": {"parent": 0, "title": "Root"},
                },
            )

            node = payload["node"]
            self.assertEqual(node["node_type"], "category")
            self.assertEqual(node["title"], "Root")
            self.assertIsNotNone(node["parent_id"])

    def test_create_remote_alias_creates_read_only_remote_alias_node(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_remote_alias",
                    "params": {
                        "parent": 0,
                        "title": "Files",
                        "host": "127.0.0.1",
                        "port": 9100,
                        "remote_node_id": "/",
                    },
                },
            )

            node = payload["node"]
            self.assertEqual(node["node_type"], "remote_alias")
            self.assertEqual(node["remote_alias"]["host"], "127.0.0.1")
            self.assertEqual(node["remote_alias"]["port"], 9100)
            self.assertTrue(node["metadata_json"]["read_only"])

    def test_remote_alias_mount_loads_shallow_and_browses_deeper_lazily(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            alias = backend.workspace_service.create_remote_alias(
                0,
                title="Files",
                host="127.0.0.1",
                port=9100,
                remote_node_id="/",
            )

            def fake_remote_request(_alias, method, params):
                self.assertEqual(method, "workspace.list")
                if params.get("path") == "/":
                    return {
                        "requested_path": "/",
                        "resolved_path": "/",
                        "current_node_id": None,
                        "current_node_type": "root",
                        "entries": [
                            {
                                "node_id": "127.0.0.1:9100/src",
                                "project_id": 1,
                                "node_type": "category",
                                "title": "src",
                                "path": "src",
                                "is_container": True,
                                "child_count": 1,
                                "conversation_id": None,
                                "remote_alias": None,
                                "local_alias": None,
                            }
                        ],
                    }
                self.assertEqual(params.get("node_id"), "127.0.0.1:9100/src")
                return {
                    "requested_path": "src",
                    "resolved_path": "src",
                    "current_node_id": "127.0.0.1:9100/src",
                    "current_node_type": "category",
                    "entries": [
                        {
                            "node_id": "127.0.0.1:9100/src/app.py",
                            "project_id": 1,
                            "node_type": "file",
                            "title": "app.py",
                            "path": "src / app.py",
                            "is_container": False,
                            "child_count": 0,
                            "conversation_id": None,
                            "remote_alias": None,
                            "local_alias": None,
                        }
                    ],
                }

            backend.workspace_service._remote_request = fake_remote_request

            snapshot = backend.workspace_service.load_workspace()
            nodes_by_title = {node.title: node for node in snapshot.tree_nodes}
            self.assertEqual(nodes_by_title["src"].parent_id, alias.id)
            self.assertNotIn("app.py", nodes_by_title)

            root_listing = backend.workspace_service.list_channels("Files")
            self.assertEqual([entry.title for entry in root_listing.entries], ["src"])
            src_listing = backend.workspace_service.list_channels("Files/src")
            self.assertEqual([entry.title for entry in src_listing.entries], ["app.py"])

    def test_remote_file_read_routes_by_node_ref_authority(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            server = WorkspaceJSONServer(("0.0.0.0", 8765), backend)
            client_id = server.open_client_session()
            backend.workspace_service.create_remote_alias(
                0,
                title="Files",
                host="127.0.0.1",
                port=9100,
                remote_node_id="/",
            )

            def fake_remote_request(_alias, method, params):
                self.assertEqual(method, "workspace.read_file")
                self.assertEqual(params["node_id"], "127.0.0.1:9100/web/README.md")
                return {
                    "node_id": params["node_id"],
                    "path": "web / README.md",
                    "content": "# Demo\n",
                    "truncated": False,
                    "read_only": True,
                }

            backend.workspace_service._remote_request = fake_remote_request

            payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.read_file",
                    "params": {"node_id": "127.0.0.1:9100/web/README.md"},
                },
            )

            self.assertEqual(payload["content"], "# Demo\n")

    def test_directory_connector_exposes_directories_and_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
            (root / "README.md").write_text("# Demo\n", encoding="utf-8")
            connector = DirectoryConnector(root=root, host="127.0.0.1", port=9100)

            status = connector.dispatch("auth.status", {PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION})
            self.assertFalse(status["auth_required"])

            listing = connector.dispatch("workspace.list", {"path": "/"})
            entries = {entry["title"]: entry for entry in listing["entries"]}
            self.assertEqual(entries["src"]["node_type"], "category")
            self.assertEqual(entries["README.md"]["node_type"], "file")

            src_listing = connector.dispatch("workspace.list", {"path": "src"})
            app_node_id = src_listing["entries"][0]["node_id"]
            preview = connector.dispatch("workspace.read_file", {"node_id": app_node_id})
            self.assertIn("print('hello')", preview["content"])
            self.assertTrue(preview["read_only"])

            src_listing_by_node = connector.dispatch("workspace.list", {"node_id": "127.0.0.1:9100/src"})
            self.assertEqual(src_listing_by_node["entries"][0]["title"], "app.py")


if __name__ == "__main__":
    unittest.main()
