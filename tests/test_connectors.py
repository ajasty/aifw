from __future__ import annotations

import base64
import tempfile
import queue
import threading
import unittest
from pathlib import Path

from backend.auth import hash_password
from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from cli import admin_tool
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

    def test_remote_file_write_routes_by_node_ref_authority(self) -> None:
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
                self.assertEqual(method, "workspace.write_file")
                self.assertEqual(params["node_id"], "127.0.0.1:9100/web/README.md")
                self.assertEqual(params["content"], "# Saved\n")
                return {
                    "node_id": params["node_id"],
                    "path": "web / README.md",
                    "content": params["content"],
                    "truncated": False,
                    "read_only": False,
                    "written": True,
                }

            backend.workspace_service._remote_request = fake_remote_request

            payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.write_file",
                    "params": {"node_id": "127.0.0.1:9100/web/README.md", "content": "# Saved\n"},
                },
            )

            self.assertTrue(payload["written"])
            self.assertEqual(payload["content"], "# Saved\n")

    def test_remote_interface_nodes_proxy_descriptor_updates_and_actions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            server = WorkspaceJSONServer(("0.0.0.0", 8765), backend)
            client_id = server.open_client_session()
            backend.workspace_service.create_remote_alias(
                0,
                title="Device",
                host="127.0.0.1",
                port=9100,
                remote_node_id="/",
            )

            def fake_remote_request(_alias, method, params, *, timeout_seconds=None):
                del timeout_seconds
                if method == "workspace.list":
                    return {
                        "requested_path": "/",
                        "resolved_path": "/",
                        "current_node_id": None,
                        "current_node_type": "root",
                        "entries": [
                            {
                                "node_id": "panel/network",
                                "project_id": 1,
                                "node_type": "interface",
                                "title": "Network Panel",
                                "path": "panel / network",
                                "is_container": False,
                                "child_count": 0,
                                "conversation_id": None,
                                "remote_alias": None,
                                "local_alias": None,
                            }
                        ],
                    }
                if method == "workspace.read_interface":
                    self.assertEqual(params["node_id"], "127.0.0.1:9100/panel/network")
                    return {
                        "node_id": "panel/network",
                        "title": "Network Panel",
                        "path": "panel / network",
                        "descriptor_json": {
                            "fields": [
                                {"id": "ssid", "widget": "text", "label": "SSID"},
                                {"id": "dhcp", "widget": "checkbox", "label": "Use DHCP"},
                            ],
                            "actions": [{"id": "apply", "label": "Apply", "style": "primary"}],
                        },
                        "state_json": {"values": {"ssid": "lab-ap", "dhcp": True}},
                        "state_token": "s1",
                    }
                if method == "workspace.read_interface_updates":
                    self.assertEqual(params["node_id"], "127.0.0.1:9100/panel/network")
                    self.assertEqual(params["since_state_token"], "s1")
                    self.assertEqual(params["timeout_seconds"], 5.0)
                    return {
                        "node_id": "panel/network",
                        "changes": [{"field_id": "ssid", "value": "lab-ap-2"}],
                        "state_token": "s2",
                    }
                if method == "workspace.update_interface":
                    self.assertEqual(params["node_id"], "127.0.0.1:9100/panel/network")
                    self.assertEqual(params["base_state_token"], "s2")
                    self.assertEqual(params["changes"], [{"field_id": "ssid", "value": "lab-ap-3"}])
                    return {
                        "node_id": "panel/network",
                        "changes": [{"field_id": "ssid", "value": "lab-ap-3"}],
                        "state_token": "s3",
                    }
                if method == "workspace.invoke_interface_action":
                    self.assertEqual(params["node_id"], "127.0.0.1:9100/panel/network")
                    self.assertEqual(params["action_id"], "apply")
                    self.assertEqual(params["arguments_json"], {})
                    self.assertEqual(params["base_state_token"], "s3")
                    return {
                        "node_id": "panel/network",
                        "action_result_json": {"ok": True},
                        "state_token": "s4",
                    }
                raise AssertionError(f"Unexpected method: {method}")

            backend.workspace_service._remote_request = fake_remote_request

            snapshot = backend.workspace_service.load_workspace()
            panel_node = next(node for node in snapshot.tree_nodes if node.node_type == "interface")
            self.assertEqual(panel_node.title, "Network Panel")
            self.assertEqual(panel_node.id, "127.0.0.1:9100/panel/network")

            descriptor_payload = server.dispatch(
                client_id,
                {"method": "workspace.read_interface", "params": {"node_id": panel_node.id}},
            )
            self.assertEqual(descriptor_payload["node_id"], "127.0.0.1:9100/panel/network")
            self.assertEqual(descriptor_payload["descriptor_json"]["fields"][0]["id"], "ssid")
            self.assertEqual(descriptor_payload["state_json"]["values"]["ssid"], "lab-ap")

            updates_payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.read_interface_updates",
                    "params": {
                        "node_id": panel_node.id,
                        "since_state_token": "s1",
                        "timeout_seconds": 5.0,
                    },
                },
            )
            self.assertEqual(updates_payload["state_token"], "s2")
            self.assertEqual(updates_payload["changes"][0]["value"], "lab-ap-2")

            updated_payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.update_interface",
                    "params": {
                        "node_id": panel_node.id,
                        "base_state_token": "s2",
                        "changes": [{"field_id": "ssid", "value": "lab-ap-3"}],
                    },
                },
            )
            self.assertEqual(updated_payload["state_token"], "s3")

            action_payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.invoke_interface_action",
                    "params": {
                        "node_id": panel_node.id,
                        "action_id": "apply",
                        "arguments_json": {},
                        "base_state_token": "s3",
                    },
                },
            )
            self.assertEqual(action_payload["state_token"], "s4")
            self.assertTrue(action_payload["action_result_json"]["ok"])

    def test_dial_in_connector_registers_nodes_and_handles_interface_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            connector_user = backend.user_repository.create(
                login_name="device-connector",
                display_name="Device Connector",
                password_hash=hash_password("connectorpw"),
                role="connector",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            ui_client = server.open_client_session()
            server.dispatch(
                ui_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "alice",
                        "password": "pw123",
                    },
                },
            )
            connector_client = server.open_client_session()
            login = server.dispatch(
                connector_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "device-connector",
                        "password": "connectorpw",
                    },
                },
            )
            self.assertEqual(login["user_id"], connector_user.id)
            self.assertEqual(login["user_role"], "connector")

            registered = server.dispatch(
                connector_client,
                {
                    "method": "connector.register",
                    "params": {
                        "name": "Lab Device",
                        "mount_title": "Lab Device",
                        "root_child_count": 2,
                        "supported_methods": ["workspace.list", "workspace.read_interface"],
                    },
                },
            )
            mount_node_id = registered["connector"]["mount_node_id"]
            self.assertEqual(mount_node_id, "connector:device-connector")
            qualified_mount_node_id = f"{server.node_authority}/{mount_node_id}"

            snapshot = server.dispatch(ui_client, {"method": "workspace.load", "params": {}})
            mount_node = next(node for node in snapshot["tree_nodes"] if node["id"] == qualified_mount_node_id)
            self.assertEqual(mount_node["title"], "Lab Device")
            self.assertEqual(mount_node["node_type"], "category")

            list_result = _dispatch_in_thread(
                server,
                ui_client,
                {"method": "workspace.list_node_children", "params": {"node_id": qualified_mount_node_id}},
            )
            list_event = _next_connector_request(server, connector_client)
            self.assertEqual(list_event["method"], "workspace.list")
            self.assertEqual(list_event["params"], {"path": "/"})
            server.dispatch(
                connector_client,
                {
                    "method": "connector.reply",
                    "params": {
                        "request_id": list_event["request_id"],
                        "ok": True,
                        "result": {
                            "requested_path": "/",
                            "resolved_path": "/",
                            "current_node_id": None,
                            "current_node_type": "root",
                            "entries": [
                                {
                                    "node_id": "network",
                                    "project_id": 1,
                                    "node_type": "interface",
                                    "title": "Network",
                                    "path": "Config / Network",
                                    "is_container": False,
                                    "child_count": 0,
                                    "conversation_id": None,
                                    "remote_alias": None,
                                    "local_alias": None,
                                },
                                {
                                    "node_id": "scripts/main.py",
                                    "project_id": 1,
                                    "node_type": "file",
                                    "title": "main.py",
                                    "path": "Scripts / main.py",
                                    "is_container": False,
                                    "child_count": 0,
                                    "conversation_id": None,
                                    "remote_alias": None,
                                    "local_alias": None,
                                    "metadata_json": {
                                        "context_type": "source.python",
                                        "language": "python",
                                        "mime_type": "text/x-python",
                                    },
                                }
                            ],
                        },
                    },
                },
            )
            listed = list_result.get(timeout=2.0)
            child = listed["tree_nodes"][0]
            self.assertEqual(child["id"], f"{server.node_authority}/connector:device-connector/network")
            self.assertEqual(child["node_type"], "interface")
            file_child = listed["tree_nodes"][1]
            self.assertEqual(file_child["node_type"], "file")
            self.assertEqual(file_child["metadata_json"]["context_type"], "source.python")
            self.assertEqual(file_child["metadata_json"]["language"], "python")

            read_result = _dispatch_in_thread(
                server,
                ui_client,
                {
                    "method": "workspace.read_interface",
                    "params": {"node_id": child["id"]},
                },
            )
            read_event = _next_connector_request(server, connector_client)
            self.assertEqual(read_event["method"], "workspace.read_interface")
            self.assertEqual(read_event["params"], {"node_id": "network"})
            server.dispatch(
                connector_client,
                {
                    "method": "connector.reply",
                    "params": {
                        "request_id": read_event["request_id"],
                        "ok": True,
                        "result": {
                            "node_id": "network",
                            "descriptor_json": {
                                "fields": [{"id": "ssid", "widget": "text", "label": "SSID"}],
                                "actions": [{"id": "apply", "label": "Apply"}],
                            },
                            "state_json": {"values": {"ssid": "lab-ap"}},
                            "state_token": "s1",
                        },
                    },
                },
            )
            payload = read_result.get(timeout=2.0)
            self.assertEqual(payload["node_id"], f"{server.node_authority}/connector:device-connector/network")
            self.assertEqual(payload["state_json"]["values"]["ssid"], "lab-ap")

    def test_dial_in_connector_mount_path_requires_write_access(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            alice = backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            connector_user = backend.user_repository.create(
                login_name="device-connector",
                display_name="Device Connector",
                password_hash=hash_password("connectorpw"),
                role="connector",
            )
            backend.user_repository.create(
                login_name="bob",
                display_name="Bob",
                password_hash=hash_password("bobpw"),
                role="user",
            )
            project = backend.project_repository.create(
                name="Shared",
                description="",
                created_by_user_id=alice.id,
                default_model=None,
                default_response_profile=None,
                default_reasoning_effort=None,
                instruction_text="",
                default_temperature=None,
                inherit_by_default=True,
            )
            root = backend.tree_repository.create(
                project_id=project.id,
                parent_id=None,
                node_type="project",
                title="Shared",
                metadata_json={},
            )
            devices = backend.tree_repository.create(
                project_id=project.id,
                parent_id=root.id,
                node_type="category",
                title="Devices",
                metadata_json={},
            )
            admin_tool._change_perm(backend.database, "alice", "Shared", "read,write", add=True)
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            connector_client = server.open_client_session()
            server.dispatch(
                connector_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "device-connector",
                        "password": "connectorpw",
                    },
                },
            )
            register_request = {
                "method": "connector.register",
                "params": {
                    "name": "Lab Device",
                    "mount_path": "Shared/Devices/Lab Device",
                    "root_child_count": 2,
                    "supported_methods": ["workspace.list"],
                },
            }
            with self.assertRaises(LookupError):
                server.dispatch(connector_client, register_request)

            admin_tool._change_perm(backend.database, "device-connector", "Shared/Devices", "read", add=True)
            with self.assertRaises(PermissionError):
                server.dispatch(connector_client, register_request)

            admin_tool._change_perm(backend.database, "device-connector", "Shared/Devices", "write", add=True)
            registered = server.dispatch(connector_client, register_request)
            self.assertEqual(registered["connector"]["user_id"], connector_user.id)
            self.assertEqual(registered["connector"]["mount_node_id"], "connector:device-connector")
            self.assertEqual(registered["connector"]["mount_parent_id"], devices.id)
            self.assertEqual(registered["connector"]["mount_title"], "Lab Device")
            self.assertEqual(registered["connector"]["mount_path"], "Shared/Devices/Lab Device")

            ui_client = server.open_client_session()
            server.dispatch(
                ui_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "alice",
                        "password": "pw123",
                    },
                },
            )
            qualified_mount_node_id = f"{server.node_authority}/connector:device-connector"
            qualified_devices_node_id = f"{server.node_authority}/{devices.id}"
            snapshot = server.dispatch(ui_client, {"method": "workspace.load", "params": {}})
            mount_node = next(node for node in snapshot["tree_nodes"] if node["id"] == qualified_mount_node_id)
            self.assertEqual(mount_node["parent_id"], qualified_devices_node_id)
            self.assertEqual(mount_node["metadata_json"]["path"], "Shared/Devices/Lab Device")

            children = server.dispatch(
                ui_client,
                {"method": "workspace.list_node_children", "params": {"node_id": qualified_devices_node_id}},
            )
            self.assertEqual(children["tree_nodes"][0]["id"], qualified_mount_node_id)

            browse = server.dispatch(ui_client, {"method": "workspace.list", "params": {"path": "Shared/Devices"}})
            self.assertEqual(browse["entries"][0]["node_id"], qualified_mount_node_id)

            bob_client = server.open_client_session()
            server.dispatch(
                bob_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "bob",
                        "password": "bobpw",
                    },
                },
            )
            bob_snapshot = server.dispatch(bob_client, {"method": "workspace.load", "params": {}})
            self.assertFalse(any(node["id"] == qualified_mount_node_id for node in bob_snapshot["tree_nodes"]))
            with self.assertRaises(PermissionError):
                server.dispatch(
                    bob_client,
                    {"method": "workspace.list_node_children", "params": {"node_id": qualified_mount_node_id}},
                )

    def test_dial_in_connector_reconnect_replaces_stale_registration(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            backend.user_repository.create(
                login_name="device-connector",
                display_name="Device Connector",
                password_hash=hash_password("connectorpw"),
                role="connector",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            ui_client = server.open_client_session()
            server.dispatch(
                ui_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "alice",
                        "password": "pw123",
                    },
                },
            )
            first_connector = server.open_client_session()
            server.dispatch(
                first_connector,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "device-connector",
                        "password": "connectorpw",
                    },
                },
            )
            server.dispatch(
                first_connector,
                {
                    "method": "connector.register",
                    "params": {
                        "name": "ESP32 Device",
                        "mount_title": "ESP32 Device",
                        "root_child_count": 1,
                        "supported_methods": ["workspace.list"],
                    },
                },
            )

            second_connector = server.open_client_session()
            server.dispatch(
                second_connector,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "device-connector",
                        "password": "connectorpw",
                    },
                },
            )
            reconnected = server.dispatch(
                second_connector,
                {
                    "method": "connector.register",
                    "params": {
                        "name": "ESP32 Device v2",
                        "mount_title": "ESP32 Device v2",
                        "root_child_count": 2,
                        "supported_methods": ["workspace.list"],
                    },
                },
            )
            self.assertEqual(reconnected["connector"]["mount_node_id"], "connector:device-connector")
            with self.assertRaises(PermissionError):
                server.dispatch(first_connector, {"method": "connector.heartbeat", "params": {}})

            snapshot = server.dispatch(ui_client, {"method": "workspace.load", "params": {}})
            mount_nodes = [
                node for node in snapshot["tree_nodes"]
                if node["id"] == f"{server.node_authority}/connector:device-connector"
            ]
            self.assertEqual(len(mount_nodes), 1)
            self.assertEqual(mount_nodes[0]["title"], "ESP32 Device v2")
            self.assertEqual(mount_nodes[0]["metadata_json"]["remote_child_count"], 2)
            changed = _next_workspace_changed(server, ui_client, reason="connector_reconnected")
            self.assertEqual(changed["data"]["replaced_client_ids"], [first_connector])

            server.close_client_session(second_connector)
            disconnected = _next_workspace_changed(server, ui_client, reason="connector_disconnected")
            self.assertEqual(disconnected["data"]["client_id"], second_connector)
            snapshot = server.dispatch(ui_client, {"method": "workspace.load", "params": {}})
            self.assertFalse(
                any(node["id"] == f"{server.node_authority}/connector:device-connector" for node in snapshot["tree_nodes"])
            )

    def test_dial_in_connector_handles_interface_file_upload_chunks(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            backend.user_repository.create(
                login_name="device-connector",
                display_name="Device Connector",
                password_hash=hash_password("connectorpw"),
                role="connector",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            ui_client = server.open_client_session()
            server.dispatch(
                ui_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "alice",
                        "password": "pw123",
                    },
                },
            )
            connector_client = server.open_client_session()
            server.dispatch(
                connector_client,
                {
                    "method": "auth.login",
                    "params": {
                        PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                        "login_name": "device-connector",
                        "password": "connectorpw",
                    },
                },
            )
            server.dispatch(
                connector_client,
                {
                    "method": "connector.register",
                    "params": {
                        "name": "Lab Device",
                        "mount_title": "Lab Device",
                        "root_child_count": 1,
                        "supported_methods": [
                            "workspace.begin_interface_upload",
                            "workspace.upload_interface_file_chunk",
                            "workspace.finish_interface_upload",
                            "workspace.cancel_interface_upload",
                        ],
                    },
                },
            )
            node_id = f"{server.node_authority}/connector:device-connector/network"

            begin_result = _dispatch_in_thread(
                server,
                ui_client,
                {
                    "method": "workspace.begin_interface_upload",
                    "params": {
                        "node_id": node_id,
                        "field_id": "firmware",
                        "filename": "fw.bin",
                        "size_bytes": 5,
                        "content_type": "application/octet-stream",
                        "requested_chunk_size": 65536,
                        "base_state_token": "s1",
                        "client_upload_id": "client-upload-1",
                        "last_modified_ms": 1234,
                    },
                },
            )
            begin_event = _next_connector_request(server, connector_client)
            self.assertEqual(begin_event["method"], "workspace.begin_interface_upload")
            self.assertEqual(
                begin_event["params"],
                {
                    "node_id": "network",
                    "field_id": "firmware",
                    "filename": "fw.bin",
                    "size_bytes": 5,
                    "content_type": "application/octet-stream",
                    "requested_chunk_size": 65536,
                    "base_state_token": "s1",
                    "client_upload_id": "client-upload-1",
                    "last_modified_ms": 1234,
                },
            )
            server.dispatch(
                connector_client,
                {
                    "method": "connector.reply",
                    "params": {
                        "request_id": begin_event["request_id"],
                        "ok": True,
                        "result": {
                            "upload_id": "upload-1",
                            "accepted": True,
                            "chunk_size": 5,
                            "throttle_ms": 10,
                        },
                    },
                },
            )
            self.assertEqual(begin_result.get(timeout=2.0)["upload_id"], "upload-1")

            chunk_data = base64.b64encode(b"hello").decode("ascii")
            chunk_result = _dispatch_in_thread(
                server,
                ui_client,
                {
                    "method": "workspace.upload_interface_file_chunk",
                    "params": {
                        "node_id": node_id,
                        "field_id": "firmware",
                        "upload_id": "upload-1",
                        "offset": 0,
                        "sequence": 0,
                        "data_base64": chunk_data,
                        "chunk_byte_length": 5,
                    },
                },
            )
            chunk_event = _next_connector_request(server, connector_client)
            self.assertEqual(chunk_event["method"], "workspace.upload_interface_file_chunk")
            self.assertEqual(
                chunk_event["params"],
                {
                    "node_id": "network",
                    "field_id": "firmware",
                    "upload_id": "upload-1",
                    "offset": 0,
                    "sequence": 0,
                    "data_base64": chunk_data,
                    "chunk_byte_length": 5,
                },
            )
            server.dispatch(
                connector_client,
                {
                    "method": "connector.reply",
                    "params": {
                        "request_id": chunk_event["request_id"],
                        "ok": True,
                        "result": {
                            "upload_id": "upload-1",
                            "accepted": True,
                            "bytes_received": 5,
                            "throttle_ms": 1,
                        },
                    },
                },
            )
            self.assertEqual(chunk_result.get(timeout=2.0)["bytes_received"], 5)

            finish_result = _dispatch_in_thread(
                server,
                ui_client,
                {
                    "method": "workspace.finish_interface_upload",
                    "params": {
                        "node_id": node_id,
                        "field_id": "firmware",
                        "upload_id": "upload-1",
                        "total_bytes": 5,
                        "base_state_token": "s1",
                    },
                },
            )
            finish_event = _next_connector_request(server, connector_client)
            self.assertEqual(finish_event["method"], "workspace.finish_interface_upload")
            self.assertEqual(
                finish_event["params"],
                {
                    "node_id": "network",
                    "field_id": "firmware",
                    "upload_id": "upload-1",
                    "total_bytes": 5,
                    "base_state_token": "s1",
                },
            )
            server.dispatch(
                connector_client,
                {
                    "method": "connector.reply",
                    "params": {
                        "request_id": finish_event["request_id"],
                        "ok": True,
                        "result": {
                            "node_id": "network",
                            "state_json": {
                                "values": {
                                    "uploads": {
                                        "firmware": {
                                            "filename": "fw.bin",
                                            "size_bytes": 5,
                                            "status": "stored",
                                        }
                                    }
                                }
                            },
                            "state_token": "s2",
                        },
                    },
                },
            )
            payload = finish_result.get(timeout=2.0)
            self.assertEqual(payload["node_id"], node_id)
            self.assertEqual(payload["state_json"]["values"]["uploads"]["firmware"]["status"], "stored")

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
            self.assertEqual(entries["README.md"]["metadata_json"]["context_type"], "text.markdown")

            src_listing = connector.dispatch("workspace.list", {"path": "src"})
            app_entry = src_listing["entries"][0]
            self.assertEqual(app_entry["metadata_json"]["context_type"], "source.python")
            self.assertEqual(app_entry["metadata_json"]["language"], "python")
            app_node_id = app_entry["node_id"]
            preview = connector.dispatch("workspace.read_file", {"node_id": app_node_id})
            self.assertIn("print('hello')", preview["content"])
            self.assertTrue(preview["read_only"])
            self.assertEqual(preview["metadata_json"]["context_type"], "source.python")
            self.assertEqual(preview["language"], "python")

            src_listing_by_node = connector.dispatch("workspace.list", {"node_id": "127.0.0.1:9100/src"})
            self.assertEqual(src_listing_by_node["entries"][0]["title"], "app.py")

    def test_directory_connector_writes_when_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("print('hello')\n", encoding="utf-8")
            connector = DirectoryConnector(root=root, host="127.0.0.1", port=9100, read_only=False)

            health = connector.health_payload()
            self.assertFalse(health["read_only"])
            self.assertIn("workspace.write_file", health["supported_methods"])

            src_listing = connector.dispatch("workspace.list", {"path": "src"})
            app_entry = src_listing["entries"][0]
            self.assertFalse(app_entry["metadata_json"]["read_only"])

            write = connector.dispatch(
                "workspace.write_file",
                {"node_id": app_entry["node_id"], "content": "print('saved')\n"},
            )
            self.assertTrue(write["written"])
            self.assertFalse(write["read_only"])
            self.assertEqual((root / "src" / "app.py").read_text(encoding="utf-8"), "print('saved')\n")

            created = connector.dispatch("workspace.create_category", {"parent": "src", "title": "nested"})
            self.assertEqual(created["node"]["title"], "nested")
            self.assertTrue((root / "src" / "nested").is_dir())

            renamed = connector.dispatch(
                "workspace.update_category_settings",
                {"node_id": created["node"]["id"], "title": "renamed"},
            )
            self.assertEqual(renamed["node"]["title"], "renamed")
            self.assertTrue((root / "src" / "renamed").is_dir())

            moved = connector.dispatch(
                "workspace.move_node",
                {"node_id": "src/app.py", "new_parent_id": "src/renamed"},
            )
            self.assertEqual(moved["node"]["title"], "app.py")
            self.assertTrue((root / "src" / "renamed" / "app.py").is_file())

            deleted = connector.dispatch("workspace.delete_node", {"node_id": "src/renamed"})
            self.assertEqual(deleted["deleted_node_id"], "127.0.0.1:9100/src/renamed")
            self.assertFalse((root / "src" / "renamed").exists())

    def test_directory_connector_rejects_writes_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "app.py").write_text("print('hello')\n", encoding="utf-8")
            connector = DirectoryConnector(root=root, host="127.0.0.1", port=9100)

            with self.assertRaises(PermissionError):
                connector.dispatch("workspace.write_file", {"path": "app.py", "content": "print('saved')\n"})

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


def _dispatch_in_thread(
    server: WorkspaceJSONServer,
    client_id: str,
    request: dict[str, object],
) -> queue.Queue[dict[str, object]]:
    result_queue: queue.Queue[dict[str, object]] = queue.Queue(maxsize=1)

    def _run() -> None:
        try:
            result_queue.put(server.dispatch(client_id, request))
        except BaseException as exc:
            result_queue.put({"__error__": exc})

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    return _RaisingQueue(result_queue, thread)


def _next_connector_request(server: WorkspaceJSONServer, connector_client: str) -> dict[str, object]:
    for _attempt in range(20):
        for event in server.poll_client_events(connector_client, timeout_seconds=0.1):
            if event.get("event") == "connector.request":
                data = event.get("data")
                if isinstance(data, dict):
                    return data
    raise AssertionError("Timed out waiting for connector.request event.")


def _next_workspace_changed(server: WorkspaceJSONServer, client_id: str, *, reason: str) -> dict[str, object]:
    for _attempt in range(20):
        for event in server.poll_client_events(client_id, timeout_seconds=0.1):
            if event.get("event") != "workspace.changed":
                continue
            data = event.get("data")
            if isinstance(data, dict) and data.get("reason") == reason:
                return event
    raise AssertionError(f"Timed out waiting for workspace.changed reason={reason!r}.")


class _RaisingQueue(queue.Queue):
    def __init__(self, inner: queue.Queue[dict[str, object]], thread: threading.Thread) -> None:
        super().__init__(maxsize=1)
        self._inner = inner
        self._thread = thread

    def get(self, *args, **kwargs):  # type: ignore[override]
        payload = self._inner.get(*args, **kwargs)
        self._thread.join(timeout=1.0)
        if "__error__" in payload:
            raise payload["__error__"]
        return payload


if __name__ == "__main__":
    unittest.main()
