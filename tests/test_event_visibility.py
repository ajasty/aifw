from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import ClientSession, WorkspaceJSONServer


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


if __name__ == "__main__":
    unittest.main()
