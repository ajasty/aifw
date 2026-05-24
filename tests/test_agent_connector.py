from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from backend.auth import hash_password
from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from backend.models.tool_request import ExecutorRegistration
from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION


def _auth_params(**values: object) -> dict[str, object]:
    return {PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION, **values}


class AgentConnectorTests(unittest.TestCase):
    def test_chat_invite_command_subscribes_available_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            registered = server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            self.assertEqual(registered["agent"]["user_id"], agent.id)
            _drain(server, agent_client)

            invited = server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            self.assertEqual(invited["command"], "invite")
            self.assertEqual(invited["target_user_id"], agent.id)
            self.assertTrue(invited["membership"]["can_hear"])
            self.assertTrue(invited["membership"]["can_speak"])
            self.assertTrue(invited["subscription"]["subscribed"])
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), [])

            snapshot = server.dispatch(
                admin_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation_id}},
            )
            self.assertEqual(snapshot["agent_registrations"][0]["user_id"], agent.id)
            self.assertTrue(snapshot["agent_registrations"][0]["can_speak"])
            server._executors["file-client"] = ExecutorRegistration(
                client_id="file-client",
                name="Files",
                allowed_roots=[temp_dir],
                scope="conversation",
                target_node_id=backend.conversation_service.get_conversation(conversation_id).tree_node_id,
                supported_tools=["read_file"],
            )

            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "welcome in"},
                },
            )
            chat_events = _events_named(_drain(server, agent_client), "chat.message")
            self.assertEqual(len(chat_events), 1)
            self.assertEqual(chat_events[0]["data"]["message"]["content_markdown"], "welcome in")
            self.assertEqual(
                {tool["name"] for tool in chat_events[0]["data"]["backend_tools"]},
                {"identity.alter", "read_context", "write_context", "update_context", "read_file"},
            )

            raised = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "I can answer"},
                },
            )
            self.assertEqual(raised["response_request"]["status"], "accepted")
            response_events = _events_named(_drain(server, agent_client), "agent.response_requested")
            self.assertEqual(len(response_events), 1)
            response_request = response_events[0]["data"]["response_request"]
            self.assertEqual(response_request["requesting_user_id"], agent.id)
            self.assertIsNone(response_request["cause_user_id"])
            self.assertEqual(
                {tool["name"] for tool in response_events[0]["data"]["backend_tools"]},
                {"identity.alter", "read_context", "write_context", "update_context", "read_file"},
            )

    def test_chat_help_command_returns_private_transient_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            _drain(server, agent_client)

            help_result = server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!help"},
                },
            )

            self.assertEqual(help_result["command"], "help")
            self.assertEqual(help_result["conversation_id"], conversation_id)
            self.assertIn("Backend chat commands", help_result["message"])
            self.assertIn("!invite <botname>", help_result["message"])
            self.assertIn("!join <path-or-id>", help_result["message"])
            self.assertEqual(
                [item["command"] for item in help_result["commands"]],
                ["!help", "!invite <botname>", "!remove <botname>", "!@<name> <message>"],
            )
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), [])
            self.assertEqual(_events_named(_drain(server, agent_client), "chat.message"), [])

    def test_chat_remove_command_unsubscribes_agent_from_chat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            conversation = backend.conversation_service.get_conversation(conversation_id)
            assert conversation is not None
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, agent_client)
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            _drain(server, agent_client)

            removed = server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!remove @helper"},
                },
            )

            self.assertEqual(removed["command"], "remove")
            self.assertEqual(removed["target_user_id"], agent.id)
            self.assertTrue(removed["removed"])
            self.assertFalse(removed["membership"]["can_hear"])
            self.assertFalse(removed["membership"]["can_speak"])
            self.assertFalse(removed["subscribed"])
            self.assertIsNone(removed["subscription"])
            self.assertIsNone(
                backend.agent_conversation_membership_repository.get(
                    node_id=conversation.tree_node_id,
                    user_id=agent.id,
                )
            )
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), [])

            snapshot = server.dispatch(
                admin_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation_id}},
            )
            self.assertEqual(snapshot["agent_registrations"], [])

            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "after removal"},
                },
            )
            self.assertEqual(len(_events_named(_drain(server, agent_client), "chat.message")), 0)

    def test_chat_remove_command_prevents_offline_agent_restore(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            first_agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, first_agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                first_agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, first_agent_client)
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            server.close_client_session(first_agent_client)

            removed = server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!remove Helper"},
                },
            )
            self.assertEqual(removed["command"], "remove")
            self.assertEqual(removed["target_user_id"], agent.id)
            self.assertTrue(removed["removed"])

            reconnected_agent_client = server.open_client_session()
            _login(server, reconnected_agent_client, "helper", "agentpw")
            registered = server.dispatch(
                reconnected_agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            self.assertEqual(registered["conversation_memberships"], [])

    def test_raise_hand_below_squelch_remains_pending_with_speaking_permission(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            server.dispatch(
                admin_client,
                {
                    "method": "agent.speaking_permission.set",
                    "params": {
                        "conversation_id": conversation_id,
                        "target_user_id": agent.id,
                        "can_speak": True,
                        "squelch": 0.8,
                    },
                },
            )
            _drain(server, agent_client)

            low_score = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {
                        "conversation_id": conversation_id,
                        "reason": "Maybe useful",
                        "score": 0.3,
                        "squelch": 0.8,
                    },
                },
            )
            self.assertEqual(low_score["response_request"]["status"], "pending")
            self.assertEqual(len(_events_named(_drain(server, agent_client), "agent.response_requested")), 0)

            high_score = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {
                        "conversation_id": conversation_id,
                        "reason": "Definitely useful",
                        "score": 0.9,
                        "squelch": 0.8,
                    },
                },
            )
            self.assertEqual(high_score["response_request"]["status"], "accepted")
            response_events = _events_named(_drain(server, agent_client), "agent.response_requested")
            self.assertEqual(len(response_events), 1)

            _drain(server, admin_client)
            thinking = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.thinking",
                    "params": {
                        "response_request_id": high_score["response_request"]["id"],
                        "delta": "I should inspect the requested file before answering.",
                    },
                },
            )
            self.assertEqual(thinking["message"]["role"], "tool")
            thinking_events = [
                event
                for event in _events_named(_drain(server, admin_client), "conversation.changed")
                if event["data"].get("reason") == "thinking_feedback"
            ]
            self.assertTrue(thinking_events)
            self.assertEqual(thinking_events[-1]["data"]["message"]["id"], thinking["message"]["id"])
            self.assertIn("inspect the requested file", thinking_events[-1]["data"]["message"]["content_markdown"])

    def test_agent_response_status_uses_chat_progress_update_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            _drain(server, admin_client)
            _drain(server, agent_client)

            raised = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "I can answer"},
                },
            )
            response_request_id = raised["response_request"]["id"]
            _drain(server, admin_client)
            _drain(server, agent_client)

            status = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.status",
                    "params": {
                        "response_request_id": response_request_id,
                        "phase": "running_tools",
                        "event_type": "tool_call",
                        "tool_name": "read_file",
                    },
                },
            )
            self.assertEqual(status["phase"], "running_tools")
            progress_events = _events_named(_drain(server, admin_client), "chat.progress")
            self.assertTrue(progress_events)
            self.assertEqual(progress_events[-1]["data"]["response_request_id"], response_request_id)
            self.assertEqual(progress_events[-1]["data"]["phase"], "running_tools")
            self.assertEqual(progress_events[-1]["data"]["tool_name"], "read_file")

            server.dispatch(
                agent_client,
                {
                    "method": "agent.response.submit",
                    "params": {"response_request_id": response_request_id, "text": "Done."},
                },
            )
            progress_events = _events_named(_drain(server, admin_client), "chat.progress")
            self.assertTrue(progress_events)
            self.assertEqual(progress_events[-1]["data"]["response_request_id"], response_request_id)
            self.assertEqual(progress_events[-1]["data"]["phase"], "idle")
            self.assertEqual(progress_events[-1]["data"]["agent_user_id"], agent.id)

    def test_agent_response_tool_persists_tool_trace_via_separate_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            _drain(server, admin_client)
            _drain(server, agent_client)

            raised = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "I can answer"},
                },
            )
            response_request_id = raised["response_request"]["id"]
            _drain(server, admin_client)
            _drain(server, agent_client)

            trace = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.tool",
                    "params": {
                        "response_request_id": response_request_id,
                        "event_type": "tool_call",
                        "tool_name": "read_file",
                        "arguments": {"path": "README.md"},
                    },
                },
            )
            trace_more = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.tool",
                    "params": {
                        "response_request_id": response_request_id,
                        "event_type": "tool_result",
                        "tool_name": "read_file",
                        "result": "hello",
                    },
                },
            )

            self.assertEqual(trace["message"]["role"], "tool")
            self.assertEqual(trace["message"]["user_id"], agent.id)
            self.assertEqual(trace["message"]["content_structured_json"]["kind"], "agent_response_tool_trace")
            self.assertEqual(trace["message"]["content_structured_json"]["response_request_id"], response_request_id)
            self.assertEqual(trace["message"]["id"], trace_more["message"]["id"])
            self.assertEqual(trace_more["message"]["content_structured_json"]["event_type"], "tool_result")
            self.assertEqual(trace_more["message"]["content_structured_json"]["result"], "hello")
            self.assertIn("Tool call", trace_more["message"]["content_markdown"])
            self.assertIn("Tool result", trace_more["message"]["content_markdown"])
            tool_events = [
                event
                for event in _events_named(_drain(server, admin_client), "conversation.changed")
                if event["data"].get("reason") == "agent_response_tool"
            ]
            self.assertTrue(tool_events)
            self.assertEqual(tool_events[-1]["data"]["message"]["id"], trace_more["message"]["id"])
            self.assertEqual(
                tool_events[-1]["data"]["message"]["content_structured_json"]["event_type"],
                "tool_result",
            )

    def test_registered_role_agent_receives_address_tool_when_other_room_exists(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, agent_client)

            _project, root_node = backend.workspace_service.create_project("Lab", "")
            _, source_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="source",
            )
            backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="thinking room",
            )
            backend.agent_conversation_membership_repository.set_membership(
                node_id=source_conversation.tree_node_id,
                user_id=agent.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=True,
                source="test",
            )

            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": source_conversation.id, "text": "consult the thinking room"},
                },
            )
            chat_events = _events_named(_drain(server, agent_client), "chat.message")

            self.assertEqual(len(chat_events), 1)
            self.assertIn(
                "agent.address",
                {tool["name"] for tool in chat_events[0]["data"]["backend_tools"]},
            )

    def test_chat_invite_command_errors_are_private_request_failures(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            conversation_id = _create_conversation(server, admin_client)

            with self.assertRaisesRegex(LookupError, "not available"):
                server.dispatch(
                    admin_client,
                    {
                        "method": "chat.append_message",
                        "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                    },
                )
            with self.assertRaisesRegex(LookupError, "was not found"):
                server.dispatch(
                    admin_client,
                    {
                        "method": "chat.append_message",
                        "params": {"conversation_id": conversation_id, "text": "!invite missing"},
                    },
                )
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), [])

    def test_private_agent_command_sends_transient_private_response(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, agent_client)

            with self.assertRaisesRegex(LookupError, "not in this chat"):
                server.dispatch(
                    admin_client,
                    {
                        "method": "chat.append_message",
                        "params": {"conversation_id": conversation_id, "text": "!@helper rotate credential"},
                    },
                )

            conversation = backend.conversation_service.get_conversation(conversation_id)
            assert conversation is not None
            backend.agent_conversation_membership_repository.set_membership(
                node_id=conversation.tree_node_id,
                user_id=agent.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=False,
                source="test",
            )
            backend.conversation_subscription_repository.set_subscribed(
                node_id=conversation.tree_node_id,
                user_id=agent.id,
                subscribed=True,
                current_event_id=0,
            )

            sent = server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!@helper rotate credential"},
                },
            )
            self.assertEqual(sent["command"], "private_agent_message")
            self.assertEqual(sent["target_user_id"], agent.id)
            self.assertEqual(sent["message"]["content_structured_json"]["kind"], "private_chat_message")
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), [])

            response_events = _events_named(_drain(server, agent_client), "agent.response_requested")
            self.assertEqual(len(response_events), 1)
            response_request = response_events[0]["data"]["response_request"]
            self.assertEqual(response_request["reason"], "rotate credential")
            self.assertEqual(response_request["requesting_user_id"], admin.id)
            self.assertIsNone(response_request["cause_user_id"])
            self.assertEqual(response_request["host_payload_json"]["kind"], "private_agent_command")
            self.assertTrue(response_request["host_payload_json"]["no_conversation_context"])

            completed = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.submit",
                    "params": {"response_request_id": response_request["id"], "text": "Done privately."},
                },
            )
            self.assertTrue(completed["private"])
            self.assertIsNone(completed["response_request"]["response_message_id"])
            private_events = _events_named(_drain(server, admin_client), "chat.private_response")
            self.assertEqual(len(private_events), 1)
            self.assertEqual(private_events[0]["data"]["message"]["content_markdown"], "Done privately.")
            self.assertEqual(
                private_events[0]["data"]["message"]["content_structured_json"]["kind"],
                "private_agent_response",
            )
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), [])

    def test_generate_summary_dispatches_to_summarizer_role_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            summarizer = backend.user_repository.create(
                login_name="summarizer",
                display_name="Summarizer",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            summarizer_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, summarizer_client, "summarizer", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                summarizer_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Summarizer", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, summarizer_client)
            for index in range(1, 7):
                backend.message_repository.create(
                    conversation_id=conversation_id,
                    role="user" if index % 2 else "assistant",
                    content_markdown=f"Summary source detail {index}.",
                    status="complete",
                    content_structured_json={
                        "participant_kind": "human" if index % 2 else "agent",
                        "participant_name": "Root" if index % 2 else "Default",
                    },
                )
            before_messages = backend.message_repository.list_by_conversation(conversation_id)

            result = server.dispatch(
                admin_client,
                {"method": "chat.generate_summary", "params": {"conversation_id": conversation_id}},
            )

            self.assertEqual(result["target_agent_login_name"], "summarizer")
            self.assertEqual(result["through_message_id"], before_messages[1].id)
            response_events = _events_named(_drain(server, summarizer_client), "agent.response_requested")
            self.assertEqual(len(response_events), 1)
            response_request = response_events[0]["data"]["response_request"]
            self.assertEqual(response_request["target_user_id"], summarizer.id)
            self.assertEqual(response_request["request_kind"], "system")
            self.assertEqual(response_request["host_payload_json"]["kind"], "conversation_summary")
            self.assertEqual(response_request["host_payload_json"]["summary_job_id"], result["summary_job_id"])
            request_text = "\n".join(
                item["content"] for item in response_request["host_payload_json"]["messages"]
            )
            self.assertIn("[Conversation summary trigger]", request_text)
            self.assertIn("Summary source detail 1.", request_text)

            snapshot = server.dispatch(
                admin_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation_id}},
            )
            self.assertNotIn(
                response_request["id"],
                [request["id"] for request in snapshot["agent_response_requests"]],
            )

            completed = server.dispatch(
                summarizer_client,
                {
                    "method": "agent.response.submit",
                    "params": {"response_request_id": response_request["id"], "text": "Compact hidden summary."},
                },
            )

            self.assertTrue(completed["private"])
            self.assertEqual(completed["summary"]["summary_markdown"], "Compact hidden summary.")
            stored_summary = backend.conversation_summary_repository.get_latest(conversation_id)
            self.assertIsNotNone(stored_summary)
            assert stored_summary is not None
            self.assertEqual(stored_summary.summary_markdown, "Compact hidden summary.")
            self.assertEqual(stored_summary.created_by_agent_id, None)
            self.assertEqual(stored_summary.created_by_agent_name, "Summarizer")
            self.assertEqual(backend.message_repository.list_by_conversation(conversation_id), before_messages)
            _wait_for_summary_jobs(server)

    def test_agent_register_restores_invited_subscriptions_after_reconnect(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            first_agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, first_agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                first_agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, first_agent_client)
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "!invite helper"},
                },
            )
            _drain(server, first_agent_client)

            server.close_client_session(first_agent_client)
            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "while you were away"},
                },
            )

            reconnected_agent_client = server.open_client_session()
            _login(server, reconnected_agent_client, "helper", "agentpw")
            registered = server.dispatch(
                reconnected_agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )

            restored = registered["conversation_memberships"]
            self.assertEqual(len(restored), 1)
            self.assertEqual(restored[0]["conversation_id"], conversation_id)
            self.assertTrue(restored[0]["can_hear"])
            self.assertTrue(restored[0]["can_speak"])
            self.assertTrue(restored[0]["subscription"]["has_updates"])

            replay_events = _events_named(_drain(server, reconnected_agent_client), "chat.message")
            self.assertEqual(len(replay_events), 1)
            self.assertEqual(replay_events[0]["data"]["reason"], "subscription_replay")
            self.assertEqual(replay_events[0]["data"]["message"]["content_markdown"], "while you were away")
            self.assertTrue(replay_events[0]["data"]["subscription_update_available"])
            self.assertEqual(replay_events[0]["data"]["agent_speaking"]["squelch"], 0.5)

    def test_registered_agent_must_join_before_hearing_chat(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            admin = backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)

            registered = server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "can_speak": False},
                },
            )
            self.assertEqual(registered["agent"]["user_id"], agent.id)
            self.assertEqual(registered["agent"]["login_name"], "helper")
            self.assertFalse(registered["agent"]["can_speak"])
            self.assertEqual(registered["agent"]["squelch"], 0.5)
            _drain(server, agent_client)

            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "any agent listening?"},
                },
            )
            self.assertEqual(len(_events_named(_drain(server, agent_client), "chat.message")), 0)

            membership = server.dispatch(
                admin_client,
                {
                    "method": "agent.conversation_membership.set",
                    "params": {
                        "conversation_id": conversation_id,
                        "target_user_id": agent.id,
                        "can_hear": True,
                        "can_speak": False,
                        "squelch": 0.5,
                    },
                },
            )
            self.assertTrue(membership["can_hear"])
            self.assertFalse(membership["can_speak"])

            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "any agent listening?"},
                },
            )
            chat_events = _events_named(_drain(server, agent_client), "chat.message")
            self.assertEqual(len(chat_events), 1)
            message = chat_events[0]["data"]["message"]
            self.assertEqual(message["role"], "user")
            self.assertEqual(message["content_markdown"], "any agent listening?")
            self.assertEqual(chat_events[0]["data"]["agent_speaking"]["squelch"], 0.5)
            self.assertIn("squelch threshold", chat_events[0]["data"]["agent_instruction"])

            raised = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "I can help", "cause_message_id": message["id"]},
                },
            )
            response_request = raised["response_request"]
            self.assertEqual(response_request["request_kind"], "raise_hand")
            self.assertEqual(response_request["status"], "pending")
            self.assertEqual(response_request["target_user_id"], agent.id)
            self.assertEqual(response_request["requested_by_user_id"], agent.id)
            self.assertEqual(response_request["cause_user_id"], admin.id)
            self.assertEqual(response_request["requesting_user_id"], admin.id)

            with self.assertRaises(PermissionError):
                server.dispatch(
                    agent_client,
                    {
                        "method": "agent.response_request.accept",
                        "params": {"response_request_id": response_request["id"]},
                    },
                )
            with self.assertRaises(PermissionError):
                server.dispatch(
                    agent_client,
                    {
                        "method": "agent.speaking_permission.set",
                        "params": {
                            "conversation_id": conversation_id,
                            "target_user_id": agent.id,
                            "can_speak": True,
                        },
                    },
                )
            with self.assertRaises(PermissionError):
                server.dispatch(
                    agent_client,
                    {
                        "method": "agent.response.submit",
                        "params": {"response_request_id": response_request["id"], "text": "not yet"},
                    },
                )

            self.assertEqual(agent.id, response_request["requested_by_user_id"])

    def test_subscribed_agent_receives_chat_without_membership(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "supported_response_modes": ["text"]},
                },
            )
            _drain(server, agent_client)

            subscribed = server.dispatch(
                agent_client,
                {
                    "method": "conversation.subscription.set",
                    "params": {"conversation_id": conversation_id, "subscribed": True},
                },
            )
            self.assertTrue(subscribed["subscribed"])
            _drain(server, agent_client)

            server.dispatch(
                admin_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation_id, "text": "subscribed agent listening?"},
                },
            )

            chat_events = _events_named(_drain(server, agent_client), "chat.message")
            self.assertEqual(len(chat_events), 1)
            self.assertEqual(chat_events[0]["data"]["message"]["content_markdown"], "subscribed agent listening?")
            self.assertFalse(chat_events[0]["data"]["agent_speaking"]["can_speak"])

            raised = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "I am subscribed and can help"},
                },
            )
            self.assertEqual(raised["response_request"]["status"], "pending")
            self.assertEqual(raised["response_request"]["target_user_id"], agent.id)

    def test_direct_request_and_can_speak_raise_hand_create_agent_messages(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            agent = backend.user_repository.create(
                login_name="helper",
                display_name="Helper",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            agent_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, agent_client, "helper", "agentpw")
            conversation_id = _create_conversation(server, admin_client)
            registered = server.dispatch(
                agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Helper", "can_speak": True},
                },
            )
            self.assertFalse(registered["agent"]["can_speak"])
            self.assertEqual(registered["agent"]["squelch"], 0.5)
            _drain(server, agent_client)
            server.dispatch(
                admin_client,
                {
                    "method": "agent.conversation_membership.set",
                    "params": {
                        "conversation_id": conversation_id,
                        "target_user_id": agent.id,
                        "can_hear": True,
                        "can_speak": False,
                        "squelch": 0.5,
                    },
                },
            )
            _drain(server, agent_client)

            direct = server.dispatch(
                admin_client,
                {
                    "method": "agent.response_request.create",
                    "params": {
                        "conversation_id": conversation_id,
                        "target_user_id": agent.id,
                        "cause_request_id": "root-request-1",
                        "reason": "please answer",
                        "host_payload": {
                            "host": "agent_connector",
                            "tool": "verify_agent",
                            "arguments": {"login_name": "helper"},
                        },
                    },
                },
            )
            response_request = direct["response_request"]
            self.assertEqual(response_request["status"], "accepted")
            self.assertEqual(response_request["target_user_id"], agent.id)
            self.assertEqual(response_request["cause_request_id"], "root-request-1")
            self.assertNotIn("host_payload_json", response_request)
            snapshot_before_submit = server.dispatch(
                admin_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation_id}},
            )
            self.assertNotIn("host_payload_json", snapshot_before_submit["agent_response_requests"][0])
            response_events = _events_named(_drain(server, agent_client), "agent.response_requested")
            self.assertEqual(len(response_events), 1)
            self.assertEqual(response_events[0]["data"]["agent_speaking"]["squelch"], 0.5)
            self.assertIn("agent.raise_hand", response_events[0]["data"]["agent_instruction"])
            self.assertEqual(
                response_events[0]["data"]["response_request"]["host_payload_json"],
                {
                    "host": "agent_connector",
                    "tool": "verify_agent",
                    "arguments": {"login_name": "helper"},
                },
            )
            thinking = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.thinking",
                    "params": {
                        "response_request_id": response_request["id"],
                        "delta": "\n\n**Thinking**\n\nI should verify the agent.",
                    },
                },
            )
            thinking_more = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.tool",
                    "params": {
                        "response_request_id": response_request["id"],
                        "event_type": "tool_call",
                        "tool_name": "verify_agent",
                        "arguments": {"login_name": "helper"},
                    },
                },
            )
            self.assertEqual(thinking["message"]["role"], "tool")
            self.assertEqual(thinking["message"]["content_structured_json"]["kind"], "thinking_feedback")
            self.assertEqual(
                thinking["message"]["content_structured_json"]["response_request_id"],
                response_request["id"],
            )
            self.assertNotEqual(thinking["message"]["id"], thinking_more["message"]["id"])
            self.assertEqual(thinking_more["message"]["content_structured_json"]["kind"], "agent_response_tool_trace")
            self.assertIn("verify_agent", thinking_more["message"]["content_markdown"])

            submitted = server.dispatch(
                agent_client,
                {
                    "method": "agent.response.submit",
                    "params": {
                        "response_request_id": response_request["id"],
                        "text": "Here is the agent&#39;s response &amp;amp; note.",
                    },
                },
            )
            self.assertEqual(submitted["message"]["role"], "agent")
            self.assertEqual(submitted["message"]["user_id"], agent.id)
            self.assertEqual(submitted["message"]["content_markdown"], "Here is the agent's response & note.")
            self.assertEqual(submitted["message"]["content_structured_json"]["response_request_id"], response_request["id"])
            self.assertEqual(submitted["response_request"]["status"], "completed")
            self.assertEqual(submitted["response_request"]["response_message_id"], submitted["message"]["id"])
            _drain(server, agent_client)

            raised = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "one more thing"},
                },
            )
            self.assertEqual(raised["response_request"]["status"], "pending")
            self.assertEqual(raised["response_request"]["request_kind"], "raise_hand")
            self.assertEqual(len(_events_named(_drain(server, agent_client), "agent.response_requested")), 0)
            raised_latest = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {"conversation_id": conversation_id, "reason": "actually, this is the latest hand"},
                },
            )
            self.assertEqual(raised_latest["response_request"]["status"], "pending")
            stale = backend.agent_response_request_repository.get(raised["response_request"]["id"])
            self.assertIsNotNone(stale)
            assert stale is not None
            self.assertEqual(stale.status, "cancelled")
            pending_snapshot = server.dispatch(
                admin_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation_id}},
            )
            pending_raise_hands = [
                request
                for request in pending_snapshot["agent_response_requests"]
                if request["request_kind"] == "raise_hand" and request["status"] == "pending"
            ]
            self.assertEqual([request["id"] for request in pending_raise_hands], [raised_latest["response_request"]["id"]])

            accepted = server.dispatch(
                admin_client,
                {
                    "method": "agent.response_request.accept",
                    "params": {"response_request_id": raised_latest["response_request"]["id"]},
                },
            )
            self.assertEqual(accepted["response_request"]["status"], "accepted")
            self.assertEqual(len(_events_named(_drain(server, agent_client), "agent.response_requested")), 1)
            _drain(server, agent_client)

            speaking = server.dispatch(
                admin_client,
                {
                    "method": "agent.speaking_permission.set",
                    "params": {
                        "conversation_id": conversation_id,
                        "target_user_id": agent.id,
                        "can_speak": True,
                        "squelch": 0.82,
                    },
                },
            )
            self.assertTrue(speaking["can_speak"])
            self.assertEqual(speaking["squelch"], 0.82)
            snapshot = server.dispatch(
                admin_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation_id}},
            )
            self.assertTrue(snapshot["can_moderate"])
            self.assertEqual(snapshot["agent_registrations"][0]["user_id"], agent.id)
            self.assertTrue(snapshot["agent_registrations"][0]["can_speak"])
            self.assertEqual(snapshot["agent_registrations"][0]["squelch"], 0.82)
            _drain(server, agent_client)

            host_payload = {
                "host": "agent_connector",
                "tool": "list_agents",
                "arguments": {},
            }
            raised_again = server.dispatch(
                agent_client,
                {
                    "method": "agent.raise_hand",
                    "params": {
                        "conversation_id": conversation_id,
                        "reason": "connector management: list_agents",
                        "host_payload": host_payload,
                    },
                },
            )
            self.assertEqual(raised_again["response_request"]["status"], "accepted")
            self.assertEqual(raised_again["response_request"]["request_kind"], "raise_hand")
            self.assertNotIn("host_payload_json", raised_again["response_request"])
            response_events = _events_named(_drain(server, agent_client), "agent.response_requested")
            self.assertEqual(len(response_events), 1)
            self.assertEqual(response_events[0]["data"]["agent_speaking"]["squelch"], 0.82)
            self.assertEqual(response_events[0]["data"]["response_request"]["host_payload_json"], host_payload)


def _login(server: WorkspaceJSONServer, client_id: str, login_name: str, password: str) -> None:
    server.dispatch(
        client_id,
        {"method": "auth.login", "params": _auth_params(login_name=login_name, password=password)},
    )


def _create_conversation(server: WorkspaceJSONServer, admin_client: str) -> int:
    created = server.dispatch(
        admin_client,
        {
            "method": "workspace.create_project",
            "params": {"name": "Lab", "description": ""},
        },
    )
    conversation_payload = server.dispatch(
        admin_client,
        {
            "method": "workspace.create_conversation",
            "params": {"selected_node_id": created["root_node"]["id"], "title": "agent poc"},
        },
    )
    return int(conversation_payload["conversation"]["id"])


def _drain(server: WorkspaceJSONServer, client_id: str) -> list[dict[str, object]]:
    return server.poll_client_events(client_id, timeout_seconds=0.0)


def _events_named(events: list[dict[str, object]], event_name: str) -> list[dict[str, object]]:
    return [event for event in events if event.get("event") == event_name]


def _wait_for_summary_jobs(server: WorkspaceJSONServer, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with server._summary_jobs_lock:
            if not server._summary_jobs_by_conversation:
                return
        time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
