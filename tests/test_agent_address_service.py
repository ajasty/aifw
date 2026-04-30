from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.auth import hash_password
from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from backend.services.workspace_access import TOP_PROJECT_NAME
from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION


class AgentAddressServiceTests(unittest.TestCase):
    def test_address_delivers_agent_handoff_message_to_other_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(project.name, TOP_PROJECT_NAME)
            self.assertEqual(root_node.title, "Linux")
            net_node = backend.workspace_service.create_category(root_node.id, title="net")
            _, source_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="router",
            )
            _, target_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="firewall",
            )

            default_agent = backend.agent_service.ensure_default_agent()
            router_agent = backend.agent_service.create_agent(name="router-agent")
            qwen_agent = backend.agent_service.create_agent(name="qwen-agent")

            backend.conversation_service.replace_agent_roster(
                source_conversation.id,
                ordered_agent_ids=[router_agent.id],
                active_agent_id=router_agent.id,
            )
            backend.conversation_service.replace_agent_roster(
                target_conversation.id,
                ordered_agent_ids=[default_agent.id, qwen_agent.id],
                active_agent_id=default_agent.id,
            )

            delivery = backend.agent_address_service.address(
                source_conversation_id=source_conversation.id,
                target_conversation_ref="Linux / net / firewall",
                target_agent_ref="qwen-agent",
                task_text="Write a script to list current TCP outgoing connections with destination country notes.",
            )

            self.assertEqual(delivery.source_conversation_id, source_conversation.id)
            self.assertEqual(delivery.target_conversation_id, target_conversation.id)
            self.assertEqual(delivery.target_agent_name, "qwen-agent")
            self.assertFalse(delivery.target_agent_is_active)

            messages = backend.message_repository.list_by_conversation(target_conversation.id)
            self.assertEqual(len(messages), 1)
            handoff_message = messages[0]
            self.assertEqual(handoff_message.id, delivery.message_id)
            self.assertEqual(handoff_message.role, "agent")
            self.assertEqual(handoff_message.agent_name_snapshot, "router-agent")
            self.assertIn("qwen-agent, I need your help", handoff_message.content_markdown)
            self.assertIn("Addressed to: qwen-agent", handoff_message.content_markdown)
            self.assertIn("destination country notes", handoff_message.content_markdown)

            structured = dict(handoff_message.content_structured_json or {})
            self.assertEqual(structured.get("participant_kind"), "agent")
            self.assertEqual(structured.get("participant_role"), "agent")
            self.assertEqual(structured.get("participant_name"), "router-agent")
            self.assertEqual(structured.get("kind"), "agent_address")
            self.assertEqual(structured.get("target_agent_name"), "qwen-agent")
            self.assertEqual(structured.get("source_conversation_id"), source_conversation.id)

    def test_address_all_delivers_handoff_with_target_roster_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            net_node = backend.workspace_service.create_category(root_node.id, title="net")
            _, source_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="router",
            )
            _, target_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="thinking room",
            )

            router_agent = backend.agent_service.create_agent(name="router-agent")
            analyst_agent = backend.agent_service.create_agent(name="analyst-agent")
            critic_agent = backend.agent_service.create_agent(name="critic-agent")

            backend.conversation_service.replace_agent_roster(
                source_conversation.id,
                ordered_agent_ids=[router_agent.id],
                active_agent_id=router_agent.id,
            )
            backend.conversation_service.replace_agent_roster(
                target_conversation.id,
                ordered_agent_ids=[router_agent.id, analyst_agent.id, critic_agent.id],
                active_agent_id=analyst_agent.id,
            )

            delivery = backend.agent_address_service.address(
                source_conversation_id=source_conversation.id,
                target_conversation_ref="Linux / net / thinking room",
                target_agent_ref="@all",
                task_text="Compare likely failure modes and suggest the safest next test.",
            )

            self.assertEqual(delivery.target_conversation_id, target_conversation.id)
            self.assertEqual(delivery.target_agent_name, "@all")
            self.assertEqual(delivery.target_agent_id, 0)
            self.assertEqual(delivery.target_agent_instance_id, 0)

            messages = backend.message_repository.list_by_conversation(target_conversation.id)
            self.assertEqual(len(messages), 1)
            handoff_message = messages[0]
            self.assertEqual(handoff_message.id, delivery.message_id)
            self.assertEqual(handoff_message.role, "agent")
            self.assertIn("@all, I need focused input", handoff_message.content_markdown)
            self.assertIn("Addressed to: everyone here", handoff_message.content_markdown)
            self.assertIn("reply once in this thinking room", handoff_message.content_markdown)
            self.assertIn("safest next test", handoff_message.content_markdown)

            structured = dict(handoff_message.content_structured_json or {})
            self.assertEqual(structured.get("kind"), "agent_address_all")
            self.assertEqual(structured.get("target_selector"), "@all")
            self.assertEqual(structured.get("caller_agent_name"), "router-agent")
            self.assertNotIn("target_agent_ids", structured)
            self.assertNotIn("target_agent_names", structured)

    def test_address_all_tool_dispatches_to_registered_role_agent_attendees(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            helper_user = backend.user_repository.create(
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

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            net_node = backend.workspace_service.create_category(root_node.id, title="net")
            _, source_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="router",
            )
            _, target_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="thinking room",
            )
            router_agent = backend.agent_service.create_agent(name="router-agent")
            backend.conversation_service.replace_agent_roster(
                source_conversation.id,
                ordered_agent_ids=[router_agent.id],
                active_agent_id=router_agent.id,
            )
            active_instance = backend.conversation_service.get_active_agent_instance(source_conversation.id)
            assert active_instance is not None
            backend.agent_conversation_membership_repository.set_membership(
                node_id=target_conversation.tree_node_id,
                user_id=helper_user.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=False,
                source="test",
            )

            result_text = server._execute_agent_address_tool(
                requested_by_client_id=admin_client,
                conversation_id=source_conversation.id,
                caller_agent_instance_id=active_instance.id,
                assistant_message_id=999,
                arguments={
                    "target_conversation": "Linux / net / thinking room",
                    "target_agent": "@all",
                    "task": "Give one diagnostic suggestion.",
                    "timeout_seconds": 0,
                },
                stop_requested=None,
            )

            self.assertIn("Registered role=agent attendees requested: 1", result_text)
            self.assertIn("Timed out:", result_text)
            self.assertIn("Helper", result_text)

            requests = backend.agent_response_request_repository.list_by_conversation(
                target_conversation.id,
                statuses={"accepted"},
            )
            self.assertEqual(len(requests), 1)
            self.assertEqual(requests[0].target_user_id, helper_user.id)
            self.assertEqual(requests[0].request_kind, "direct")
            self.assertIsNotNone(requests[0].cause_message_id)

            response_events = [
                event for event in _drain(server, agent_client)
                if event.get("event") == "agent.response_requested"
            ]
            self.assertEqual(len(response_events), 1)
            self.assertEqual(
                response_events[0]["data"]["response_request"]["id"],
                requests[0].id,
            )

    def test_role_agent_address_all_targets_attendees_in_destination_room(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            backend.user_repository.create(
                login_name="root",
                display_name="Root",
                password_hash=hash_password("adminpw"),
                role="admin",
            )
            consulting_user = backend.user_repository.create(
                login_name="consulting-agent",
                display_name="Consulting Agent",
                password_hash=hash_password("consultpw"),
                role="agent",
            )
            helper_user = backend.user_repository.create(
                login_name="thinking-helper",
                display_name="Thinking Helper",
                password_hash=hash_password("helppw"),
                role="agent",
            )
            local_user = backend.user_repository.create(
                login_name="local-helper",
                display_name="Local Helper",
                password_hash=hash_password("localpw"),
                role="agent",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            admin_client = server.open_client_session()
            consulting_client = server.open_client_session()
            helper_client = server.open_client_session()
            local_client = server.open_client_session()
            _login(server, admin_client, "root", "adminpw")
            _login(server, consulting_client, "consulting-agent", "consultpw")
            _login(server, helper_client, "thinking-helper", "helppw")
            _login(server, local_client, "local-helper", "localpw")
            for client_id, display_name in (
                (consulting_client, "Consulting Agent"),
                (helper_client, "Thinking Helper"),
                (local_client, "Local Helper"),
            ):
                server.dispatch(
                    client_id,
                    {
                        "method": "agent.register",
                        "params": {"display_name": display_name, "supported_response_modes": ["text"]},
                    },
                )
                _drain(server, client_id)

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            net_node = backend.workspace_service.create_category(root_node.id, title="net")
            _, source_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="router",
            )
            _, target_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                net_node.id,
                title="thinking room",
            )
            backend.agent_conversation_membership_repository.set_membership(
                node_id=source_conversation.tree_node_id,
                user_id=consulting_user.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=True,
                source="test",
            )
            backend.agent_conversation_membership_repository.set_membership(
                node_id=source_conversation.tree_node_id,
                user_id=local_user.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=True,
                source="test",
            )
            backend.agent_conversation_membership_repository.set_membership(
                node_id=target_conversation.tree_node_id,
                user_id=helper_user.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=True,
                source="test",
            )

            result = server.dispatch(
                consulting_client,
                {
                    "method": "agent.address",
                    "params": {
                        "conversation_id": source_conversation.id,
                        "target_conversation": "Linux / net / thinking room",
                        "target_agent": "@all",
                        "task": "Give one diagnostic suggestion.",
                        "timeout_seconds": 0,
                    },
                },
            )

            self.assertEqual(result["delivery"]["target_conversation_id"], target_conversation.id)
            self.assertIn("Registered role=agent attendees requested: 1", result["result"])
            target_messages = backend.message_repository.list_by_conversation(target_conversation.id)
            source_messages = backend.message_repository.list_by_conversation(source_conversation.id)
            self.assertEqual(len(target_messages), 1)
            self.assertEqual(source_messages, [])
            self.assertEqual(target_messages[0].role, "agent")
            self.assertEqual(target_messages[0].user_id, consulting_user.id)
            self.assertIn("@all, I need focused input", target_messages[0].content_markdown)
            self.assertEqual(
                (target_messages[0].content_structured_json or {}).get("caller_agent_name"),
                "Consulting Agent",
            )
            self.assertEqual(
                (target_messages[0].content_structured_json or {}).get("caller_user_id"),
                consulting_user.id,
            )
            requests = backend.agent_response_request_repository.list_by_conversation(
                target_conversation.id,
                statuses={"accepted"},
            )
            self.assertEqual([request.target_user_id for request in requests], [helper_user.id])
            helper_events = [
                event for event in _drain(server, helper_client)
                if event.get("event") == "agent.response_requested"
            ]
            local_events = [
                event for event in _drain(server, local_client)
                if event.get("event") == "agent.response_requested"
            ]
            self.assertEqual(len(helper_events), 1)
            self.assertEqual(helper_events[0]["data"]["conversation_id"], target_conversation.id)
            self.assertEqual(
                [],
                [
                    tool.get("name")
                    for tool in helper_events[0]["data"].get("backend_tools", [])
                    if isinstance(tool, dict) and tool.get("name") == "agent.address"
                ],
            )
            self.assertEqual(local_events, [])

def _login(server: WorkspaceJSONServer, client_id: str, login_name: str, password: str) -> None:
    server.dispatch(
        client_id,
        {
            "method": "auth.login",
            "params": {
                PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION,
                "login_name": login_name,
                "password": password,
            },
        },
    )


def _drain(server: WorkspaceJSONServer, client_id: str) -> list[dict[str, object]]:
    return server.poll_client_events(client_id, timeout_seconds=0.0)


if __name__ == "__main__":
    unittest.main()
