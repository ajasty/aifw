from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import ClientSession, WorkspaceJSONServer
from backend.auth import hash_password


class EventVisibilityTests(unittest.TestCase):
    def test_visibility_invalidation_is_targeted_and_redacted(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            alice = backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash="",
                role="user",
            )
            bob = backend.user_repository.create(
                login_name="bob",
                display_name="Bob",
                password_hash="",
                role="user",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            event_data = {
                "reason": "permission_added",
                "affected_user_ids": [alice.id],
                "node_id": 77,
                "project_id": 3,
                "change_event_id": 42,
            }

            alice_payload = server._event_payload_for_session(
                "workspace.visibility_changed",
                event_data,
                ClientSession(client_id="alice", user=alice),
            )
            bob_payload = server._event_payload_for_session(
                "workspace.visibility_changed",
                event_data,
                ClientSession(client_id="bob", user=bob),
            )

            self.assertEqual(
                alice_payload,
                {
                    "reason": "permission_added",
                    "scope": "visibility",
                    "requires_workspace_reload": True,
                    "change_event_id": 42,
                },
            )
            self.assertIsNone(bob_payload)

            broad_payload = server._event_payload_for_session(
                "workspace.visibility_changed",
                {"reason": "access_groups_changed", "node_id": 99},
                ClientSession(client_id="bob", user=bob),
            )
            self.assertEqual(
                broad_payload,
                {
                    "reason": "access_groups_changed",
                    "scope": "visibility",
                    "requires_workspace_reload": True,
                },
            )

    def test_targeted_agent_response_request_broadcasts_are_not_sent_to_other_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            target_agent = backend.user_repository.create(
                login_name="consulting-agent",
                display_name="Consulting Agent",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            other_agent = backend.user_repository.create(
                login_name="named-researcher",
                display_name="Named Researcher",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            human = backend.user_repository.create(
                login_name="bill",
                display_name="Bill",
                password_hash=hash_password("userpw"),
                role="user",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            _project, root_node = backend.workspace_service.create_project("top", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="chat 1",
            )
            backend.conversation_subscription_repository.set_subscribed(
                node_id=conversation.tree_node_id,
                user_id=target_agent.id,
                subscribed=True,
            )
            backend.conversation_subscription_repository.set_subscribed(
                node_id=conversation.tree_node_id,
                user_id=other_agent.id,
                subscribed=True,
            )
            event_data = {
                "conversation_id": conversation.id,
                "node_id": conversation.tree_node_id,
                "response_request": {
                    "id": "agentreq_1",
                    "conversation_id": conversation.id,
                    "target_user_id": target_agent.id,
                    "target_login_name": target_agent.login_name,
                    "target_display_name": target_agent.display_name,
                    "requested_by_user_id": target_agent.id,
                    "request_kind": "raise_hand",
                    "status": "accepted",
                },
            }

            target_payload = server._event_payload_for_session(
                "agent.response_request.created",
                event_data,
                ClientSession(client_id="target", user=target_agent),
            )
            other_agent_payload = server._event_payload_for_session(
                "agent.response_request.created",
                event_data,
                ClientSession(client_id="other", user=other_agent),
            )
            human_payload = server._event_payload_for_session(
                "agent.response_request.created",
                event_data,
                ClientSession(client_id="human", user=human),
            )

            self.assertIsNotNone(target_payload)
            self.assertIsNone(other_agent_payload)
            self.assertIsNotNone(human_payload)

    def test_role_agent_conversation_events_require_subscription_or_attendance(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            subscribed_agent = backend.user_repository.create(
                login_name="subscribed-agent",
                display_name="Subscribed Agent",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            attending_agent = backend.user_repository.create(
                login_name="attending-agent",
                display_name="Attending Agent",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            visible_agent = backend.user_repository.create(
                login_name="visible-agent",
                display_name="Visible Agent",
                password_hash=hash_password("agentpw"),
                role="agent",
            )
            human = backend.user_repository.create(
                login_name="bill",
                display_name="Bill",
                password_hash=hash_password("userpw"),
                role="user",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            _project, root_node = backend.workspace_service.create_project("top", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="Thinking room",
            )
            backend.conversation_subscription_repository.set_subscribed(
                node_id=conversation.tree_node_id,
                user_id=subscribed_agent.id,
                subscribed=True,
            )
            backend.agent_conversation_membership_repository.set_membership(
                node_id=conversation.tree_node_id,
                user_id=attending_agent.id,
                invited_by_user_id=None,
                can_hear=True,
                can_speak=False,
            )
            event_data = {
                "conversation_id": conversation.id,
                "node_id": conversation.tree_node_id,
                "reason": "message_appended",
            }

            subscribed_payload = server._event_payload_for_session(
                "conversation.changed",
                event_data,
                ClientSession(client_id="subscribed", user=subscribed_agent),
            )
            attending_payload = server._event_payload_for_session(
                "conversation.changed",
                event_data,
                ClientSession(client_id="attending", user=attending_agent),
            )
            visible_payload = server._event_payload_for_session(
                "conversation.changed",
                event_data,
                ClientSession(client_id="visible", user=visible_agent),
            )
            human_payload = server._event_payload_for_session(
                "conversation.changed",
                event_data,
                ClientSession(client_id="human", user=human),
            )

            self.assertIsNotNone(subscribed_payload)
            self.assertIsNotNone(attending_payload)
            self.assertIsNone(visible_payload)
            self.assertIsNotNone(human_payload)


if __name__ == "__main__":
    unittest.main()
