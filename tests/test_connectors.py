from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from connectors.directory_connector import DirectoryConnector
from connectors.discord_connector import DiscordConnector
from lib.workspace_protocol.entities import TreeNode
from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION


class FakeDiscordClient:
    def __init__(self) -> None:
        self.bot_user = {
            "id": "999",
            "username": "aifwbot",
            "global_name": "AIFW Bot",
            "bot": True,
        }
        self.guilds = [
            {"id": "100", "name": "Lab"},
            {"id": "200", "name": "Other"},
        ]
        self.channels = {
            "100": [
                {"id": "11", "name": "general", "type": 0, "position": 0},
                {"id": "12", "name": "voice", "type": 2, "position": 1},
                {"id": "13", "name": "announcements", "type": 5, "position": 2},
            ],
            "200": [
                {"id": "21", "name": "random", "type": 0, "position": 0},
            ],
        }
        self.messages = {
            "11": [
                {
                    "id": "m2",
                    "timestamp": "2026-04-21T12:01:00.000000+00:00",
                    "content": "newest",
                    "author": {"id": "2", "username": "grace", "global_name": "Grace"},
                    "attachments": [],
                    "embeds": [],
                },
                {
                    "id": "m1",
                    "timestamp": "2026-04-21T12:00:00.000000+00:00",
                    "content": "hello from discord",
                    "author": {"id": "1", "username": "ada", "global_name": "Ada"},
                    "attachments": [],
                    "embeds": [],
                },
            ],
        }

    def get_bot_user(self):
        return self.bot_user

    def list_guilds(self):
        return list(self.guilds)

    def list_guild_channels(self, guild_id):
        return list(self.channels.get(str(guild_id), []))

    def list_channel_messages(self, channel_id, *, limit):
        return list(self.messages.get(str(channel_id), []))[:limit]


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

    def test_discord_connector_browses_guild_channels_and_messages(self) -> None:
        connector = DiscordConnector(
            host="127.0.0.1",
            port=9101,
            client=FakeDiscordClient(),
            guild_ids=["100"],
        )

        root_listing = connector.dispatch("workspace.list", {"path": "/"})
        self.assertEqual([entry["title"] for entry in root_listing["entries"]], ["contacts", "conversations"])

        guilds_listing = connector.dispatch("workspace.list", {"path": "conversations/guilds"})
        self.assertEqual([entry["title"] for entry in guilds_listing["entries"]], ["Lab"])

        channels_listing = connector.dispatch("workspace.list", {"node_id": "127.0.0.1:9101/conversations/guilds/100"})
        self.assertEqual([entry["title"] for entry in channels_listing["entries"]], ["#general", "#announcements"])
        self.assertTrue(all(entry["node_type"] == "file" for entry in channels_listing["entries"]))

        preview = connector.dispatch(
            "workspace.read_file",
            {"node_id": "127.0.0.1:9101/conversations/guilds/100/channels/11.md"},
        )
        self.assertIn("# #general", preview["content"])
        self.assertLess(preview["content"].find("hello from discord"), preview["content"].rfind("newest"))
        self.assertTrue(preview["read_only"])

    def test_discord_connector_contacts_preview_exposes_bot_identity(self) -> None:
        connector = DiscordConnector(host="127.0.0.1", port=9101, client=FakeDiscordClient())

        contacts_listing = connector.dispatch("workspace.list", {"path": "contacts"})
        self.assertEqual(contacts_listing["entries"][0]["title"], "bot.md")

        preview = connector.dispatch("workspace.read_file", {"node_id": contacts_listing["entries"][0]["node_id"]})
        self.assertIn("AIFW Bot", preview["content"])
        self.assertIn("Discord user ID: `999`", preview["content"])


if __name__ == "__main__":
    unittest.main()
