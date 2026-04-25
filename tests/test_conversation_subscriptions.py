from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer


class ConversationSubscriptionTests(unittest.TestCase):
    def test_subscribed_conversation_events_mark_updates_until_snapshot_read(self) -> None:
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
            _project, root_node = backend.workspace_service.create_project("Shared", "")
            _tree_node, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="Planning",
            )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            alice_client = server.open_client_session()
            bob_client = server.open_client_session()
            assert server._get_client_session(alice_client) is not None
            assert server._get_client_session(bob_client) is not None
            server._get_client_session(alice_client).user = alice
            server._get_client_session(bob_client).user = bob
            self._drain(server, alice_client)
            self._drain(server, bob_client)

            subscribed = server.dispatch(
                bob_client,
                {
                    "method": "conversation.subscription.set",
                    "params": {"conversation_id": conversation.id, "subscribed": True},
                },
            )
            self.assertTrue(subscribed["subscribed"])
            self.assertFalse(subscribed["subscription"]["has_updates"])
            self._drain(server, bob_client)

            server.dispatch(
                alice_client,
                {
                    "method": "chat.append_message",
                    "params": {"conversation_id": conversation.id, "text": "new update"},
                },
            )

            bob_events = self._drain(server, bob_client)
            changed = [
                event
                for event in bob_events
                if event.get("event") == "conversation.changed"
                and event.get("data", {}).get("conversation_id") == conversation.id
            ]
            self.assertTrue(changed)
            self.assertTrue(changed[-1]["data"]["subscription_update_available"])
            self.assertTrue(changed[-1]["data"]["subscription"]["has_updates"])

            workspace = server.dispatch(bob_client, {"method": "workspace.load", "params": {}})
            subscribed_node = next(
                node
                for node in workspace["tree_nodes"]
                if node["id"] == f"{server.node_authority}/{conversation.tree_node_id}"
            )
            self.assertTrue(subscribed_node["subscription"]["has_updates"])

            snapshot = server.dispatch(
                bob_client,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation.id}},
            )
            self.assertFalse(snapshot["tree_node"]["subscription"]["has_updates"])

            refreshed_workspace = server.dispatch(bob_client, {"method": "workspace.load", "params": {}})
            refreshed_node = next(
                node
                for node in refreshed_workspace["tree_nodes"]
                if node["id"] == f"{server.node_authority}/{conversation.tree_node_id}"
            )
            self.assertFalse(refreshed_node["subscription"]["has_updates"])

    def test_unsubscribed_visible_conversation_has_no_subscription_payload(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            user = backend.user_repository.create(
                login_name="alice",
                display_name="Alice",
                password_hash="",
                role="user",
            )
            _project, root_node = backend.workspace_service.create_project("Shared", "")
            _tree_node, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="Planning",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()
            assert server._get_client_session(client_id) is not None
            server._get_client_session(client_id).user = user
            self._drain(server, client_id)

            workspace = server.dispatch(client_id, {"method": "workspace.load", "params": {}})
            node = next(
                item
                for item in workspace["tree_nodes"]
                if item["id"] == f"{server.node_authority}/{conversation.tree_node_id}"
            )

            self.assertIsNone(node["subscription"])

    @staticmethod
    def _drain(server: WorkspaceJSONServer, client_id: str) -> list[dict[str, object]]:
        events: list[dict[str, object]] = []
        while True:
            batch = server.poll_client_events(client_id, timeout_seconds=0.0)
            if not batch:
                return events
            events.extend(batch)


if __name__ == "__main__":
    unittest.main()
