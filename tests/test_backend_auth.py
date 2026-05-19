from __future__ import annotations

from dataclasses import replace
import tempfile
import unittest
from pathlib import Path

from backend.auth import hash_password, reset_current_user, set_current_user, verify_password
from backend.json_server import WorkspaceJSONServer
from backend.container import build_backend_services
from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION


def _auth_params(**values: object) -> dict[str, object]:
    return {PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION, **values}


class BackendAuthTests(unittest.TestCase):
    def test_password_hash_roundtrip(self) -> None:
        encoded = hash_password("correct horse battery staple")
        self.assertTrue(verify_password("correct horse battery staple", encoded))
        self.assertFalse(verify_password("wrong password", encoded))

    def test_login_required_session_uses_db_identity_and_blocks_non_admin_settings_updates(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            user = backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            with self.assertRaises(PermissionError):
                server.dispatch(client_id, {"method": "settings.get", "params": {}})

            status = server.dispatch(client_id, {"method": "auth.status", "params": _auth_params()})
            self.assertFalse(status["authenticated"])
            self.assertFalse(status["guest"])
            self.assertEqual(status["protocol_version"], WORKSPACE_PROTOCOL_VERSION)

            login = server.dispatch(
                client_id,
                {"method": "auth.login", "params": _auth_params(login_name="alice", password="pw123")},
            )
            self.assertTrue(login["authenticated"])
            self.assertEqual(login["user_id"], user.id)
            self.assertEqual(login["user_role"], "user")

            settings = server.dispatch(client_id, {"method": "settings.get", "params": {}})
            self.assertEqual(settings["authenticated_user_id"], user.id)
            self.assertEqual(settings["login_name"], "alice")
            self.assertEqual(settings["user_display_name"], "Alice")
            self.assertEqual(settings["user_role"], "user")
            self.assertFalse(settings["can_manage_global_settings"])

            with self.assertRaises(PermissionError):
                server.dispatch(
                    client_id,
                    {"method": "settings.update", "params": {"default_model": "gpt-5-mini"}},
                )

    def test_admin_login_tracks_created_by_user_and_tool_request_user_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            server = WorkspaceJSONServer(
                ("127.0.0.1", 0),
                backend,
                agent_registration_timeout_seconds=1.0,
            )
            client_id = server.open_client_session()
            server.dispatch(
                client_id,
                {"method": "auth.login", "params": _auth_params(login_name="root", password="adminpw")},
            )

            created = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_project",
                    "params": {"name": "Me", "description": ""},
                },
            )
            project = created["project"]
            root_node = created["root_node"]
            self.assertEqual(project["name"], "top")
            self.assertEqual(root_node["node_type"], "category")
            self.assertEqual(root_node["title"], "Me")
            self.assertEqual(root_node["metadata_json"]["created_by_user_id"], admin.id)

            conversation_payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_conversation",
                    "params": {"selected_node_id": root_node["id"], "title": "firewall"},
                },
            )
            conversation = conversation_payload["conversation"]
            self.assertEqual(conversation["created_by_user_id"], admin.id)

            request_payload = server.dispatch(
                client_id,
                {
                    "method": "tool.create_request",
                    "params": {
                        "conversation_id": conversation["id"],
                        "tool_name": "file.read",
                        "arguments": {"path": "/tmp/example.txt"},
                    },
                },
            )
            self.assertEqual(request_payload["tool_request"]["requested_by_user_id"], admin.id)

    def test_executor_login_is_authenticated_but_not_admin(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            executor = backend.user_repository.create(
                login_name="builder",
                display_name="Builder",
                password_hash=hash_password("execpw"),
                role="executor",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            login = server.dispatch(
                client_id,
                {"method": "auth.login", "params": _auth_params(login_name="builder", password="execpw")},
            )
            self.assertTrue(login["authenticated"])
            self.assertFalse(login["guest"])
            self.assertEqual(login["user_role"], "executor")
            self.assertEqual(login["user_id"], executor.id)

            settings = server.dispatch(client_id, {"method": "settings.get", "params": {}})
            self.assertEqual(settings["user_role"], "executor")
            self.assertFalse(settings["can_manage_global_settings"])

            with self.assertRaises(PermissionError):
                server.dispatch(
                    client_id,
                    {"method": "settings.update", "params": {"default_model": "gpt-5-mini"}},
                )

    def test_executor_register_requires_executor_or_admin_role(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            user = backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            executor_user = backend.user_repository.create(
                login_name="builder",
                display_name="Builder",
                password_hash=hash_password("execpw"),
                role="executor",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            user_client = server.open_client_session()
            server.dispatch(
                user_client,
                {"method": "auth.login", "params": _auth_params(login_name="alice", password="pw123")},
            )
            with self.assertRaises(PermissionError):
                server.dispatch(
                    user_client,
                    {
                        "method": "executor.register",
                        "params": {
                            "name": "user-executor",
                            "scope": "global",
                            "unsafe_full_access": True,
                            "supported_tools": ["file.read"],
                        },
                    },
                )

            executor_client = server.open_client_session()
            registration = server.dispatch(
                executor_client,
                {"method": "auth.login", "params": _auth_params(login_name="builder", password="execpw")},
            )
            self.assertEqual(registration["user_id"], executor_user.id)
            payload = server.dispatch(
                executor_client,
                {
                    "method": "executor.register",
                    "params": {
                        "name": "builder-executor",
                        "scope": "global",
                        "unsafe_full_access": True,
                        "supported_tools": ["file.read"],
                    },
                },
            )
            self.assertEqual(payload["executor"]["name"], "builder-executor")

    def test_get_credentials_is_admin_only_and_filters_requested_names(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            user = backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("userpw"),
                role="user",
            )
            backend.user_repository.add_credentials(
                user.id,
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
                ],
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            admin_client = server.open_client_session()
            server.dispatch(
                admin_client,
                {"method": "auth.login", "params": _auth_params(login_name="root", password="adminpw")},
            )
            result = server.dispatch(
                admin_client,
                {
                    "method": "credentials.get",
                    "params": {"user_id": user.id, "credentials": ["linux dev", "missing"]},
                },
            )
            self.assertEqual(result["user_id"], user.id)
            self.assertEqual(len(result["credentials"]), 1)
            self.assertEqual(result["credentials"][0]["name"], "linux_dev")
            self.assertTrue(result["credentials"][0]["write_access"])
            self.assertEqual(result["credentials"][0]["payload"], {"agent": "linux-dev"})

            missing = server.dispatch(
                admin_client,
                {
                    "method": "get_credentials",
                    "params": {"user_id": user.id, "credentials": ["missing"]},
                },
            )
            self.assertEqual(missing, {})

            token = set_current_user(admin)
            try:
                self.assertIn(
                    "get_credentials",
                    [tool.name for tool in server._identity_tool_definitions_for_current_user()],
                )
            finally:
                reset_current_user(token)
            token = set_current_user(user)
            try:
                self.assertNotIn(
                    "get_credentials",
                    [tool.name for tool in server._identity_tool_definitions_for_current_user()],
                )
            finally:
                reset_current_user(token)

            user_client = server.open_client_session()
            server.dispatch(
                user_client,
                {"method": "auth.login", "params": _auth_params(login_name="alice", password="userpw")},
            )
            with self.assertRaises(PermissionError):
                server.dispatch(
                    user_client,
                    {
                        "method": "credentials.get",
                        "params": {"user_id": user.id, "credentials": ["linux_dev"]},
                    },
                )

    def test_agent_connector_register_requires_agent_connector_role(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            connector_user = backend.user_repository.create(
                login_name="research-connector",
                display_name="Research Connector",
                password_hash=hash_password("connectorpw"),
                role="agent_connector",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            user_client = server.open_client_session()
            server.dispatch(
                user_client,
                {"method": "auth.login", "params": _auth_params(login_name="alice", password="pw123")},
            )
            with self.assertRaises(PermissionError):
                server.dispatch(
                    user_client,
                    {
                        "method": "agent_connector.register",
                        "params": {"name": "bad connector"},
                    },
                )

            connector_client = server.open_client_session()
            login = server.dispatch(
                connector_client,
                {
                    "method": "auth.login",
                    "params": _auth_params(login_name="research-connector", password="connectorpw"),
                },
            )
            self.assertEqual(login["user_id"], connector_user.id)
            self.assertEqual(login["user_role"], "agent_connector")
            registered = server.dispatch(
                connector_client,
                {
                    "method": "agent_connector.register",
                    "params": {
                        "name": "Research Connector",
                        "admin_agent_login": "research-admin",
                        "agent_login_names": ["research-admin"],
                    },
                },
            )
            self.assertEqual(registered["agent_connector"]["user_id"], connector_user.id)
            self.assertEqual(registered["agent_connector"]["login_name"], "research-connector")
            self.assertEqual(registered["agent_connector"]["admin_agent_login"], "research-admin")

            heartbeat = server.dispatch(connector_client, {"method": "agent_connector.heartbeat", "params": {}})
            self.assertEqual(heartbeat["agent_connector"]["login_name"], "research-connector")
            self.assertEqual(heartbeat["refreshed_agent_login_names"], [])
            provisioned = server.dispatch(
                connector_client,
                {
                    "method": "agent_connector.provision_agent_login",
                    "params": {
                        "login_name": "Research-Agent",
                        "display_name": "Research Agent",
                        "password": "agentpw",
                    },
                },
            )
            agent_user = backend.user_repository.get_by_login_name("research-agent")
            self.assertIsNotNone(agent_user)
            assert agent_user is not None
            self.assertEqual(provisioned["agent_login"]["login_name"], "research-agent")
            self.assertEqual(provisioned["agent_login"]["role"], "agent")
            self.assertTrue(provisioned["agent_login"]["created"])
            self.assertTrue(verify_password("agentpw", backend.user_repository.get_password_hash("research-agent")))
            agent_client = server.open_client_session()
            server.dispatch(
                agent_client,
                {
                    "method": "auth.login",
                    "params": _auth_params(login_name="research-agent", password="agentpw"),
                },
            )
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Research Agent", "supported_response_modes": ["text"]},
                },
            )
            with server._agent_registrations_lock:
                server._agent_registrations[agent_client] = replace(
                    server._agent_registrations[agent_client],
                    last_heartbeat_at="2000-01-01T00:00:00.000+00:00",
                )
            refreshed = server.dispatch(
                connector_client,
                {
                    "method": "agent_connector.heartbeat",
                    "params": {"agent_login_names": ["research-admin", "research-agent"]},
                },
            )
            self.assertEqual(
                refreshed["agent_connector"]["agent_login_names"],
                ["research-admin", "research-agent"],
            )
            self.assertEqual(refreshed["refreshed_agent_login_names"], ["research-agent"])
            self.assertIn(
                "research-agent",
                [registration.login_name for registration in server._list_agent_registrations()],
            )
            with server._agent_registrations_lock:
                server._agent_registrations[agent_client] = replace(
                    server._agent_registrations[agent_client],
                    last_heartbeat_at="2000-01-01T00:00:00.000+00:00",
                )
            omitted = server.dispatch(
                connector_client,
                {
                    "method": "agent_connector.heartbeat",
                    "params": {"agent_login_names": ["research-admin"]},
                },
            )
            self.assertEqual(omitted["refreshed_agent_login_names"], [])
            self.assertNotIn(
                "research-agent",
                [registration.login_name for registration in server._list_agent_registrations()],
            )
            unregistered = server.dispatch(connector_client, {"method": "agent_connector.unregister", "params": {}})
            self.assertTrue(unregistered["unregistered"])

    def test_noauth_assigns_unique_guest_sessions_and_allows_guest_workspace_actions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_a = server.open_client_session()
            client_b = server.open_client_session()

            status_a = server.dispatch(client_a, {"method": "auth.status", "params": _auth_params()})
            status_b = server.dispatch(client_b, {"method": "auth.status", "params": _auth_params()})

            self.assertFalse(status_a["authenticated"])
            self.assertTrue(status_a["guest"])
            self.assertEqual(status_a["user_role"], "guest")
            self.assertTrue(str(status_a["login_name"]).startswith("guest"))
            self.assertTrue(str(status_b["login_name"]).startswith("guest"))
            self.assertNotEqual(status_a["login_name"], status_b["login_name"])

            project_payload = server.dispatch(
                client_a,
                {
                    "method": "workspace.create_project",
                    "params": {"name": "Me", "description": ""},
                },
            )
            self.assertEqual(project_payload["project"]["name"], "top")
            self.assertEqual(project_payload["root_node"]["metadata_json"]["created_by_user_id"], status_a["user_id"])

    def test_auth_status_and_login_reject_protocol_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash=hash_password("pw123"),
                role="user",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            with self.assertRaises(ValueError) as missing_status:
                server.dispatch(client_id, {"method": "auth.status", "params": {}})
            self.assertIn("Protocol version mismatch", str(missing_status.exception))

            with self.assertRaises(ValueError) as wrong_login:
                server.dispatch(
                    client_id,
                    {
                        "method": "auth.login",
                        "params": {
                            "protocol_version": WORKSPACE_PROTOCOL_VERSION + 1,
                            "login_name": "alice",
                            "password": "pw123",
                        },
                    },
                )
            self.assertIn("Protocol version mismatch", str(wrong_login.exception))


if __name__ == "__main__":
    unittest.main()
