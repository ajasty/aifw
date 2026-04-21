from __future__ import annotations

import unittest

from lib.conversation_locator import resolve_workspace_target


class WorkspaceTargetResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace_payload = {
            "tree_nodes": [
                {"id": 5, "project_id": 1, "parent_id": None, "node_type": "project", "title": "Workspace"},
                {"id": 11, "project_id": 1, "parent_id": 5, "node_type": "category", "title": "Inbox"},
                {"id": 31, "project_id": 1, "parent_id": 11, "node_type": "conversation", "title": "Daily"},
            ],
            "conversations_by_tree_node": {
                "31": {"id": 21, "title": "Daily"},
            },
        }

    def test_resolve_global_target(self) -> None:
        resolved = resolve_workspace_target(
            self.workspace_payload,
            node_id=None,
            conversation_id=None,
            target_ref=None,
            global_target=True,
        )

        self.assertEqual(resolved.node_type, "global")
        self.assertIsNone(resolved.node_id)
        self.assertEqual(resolved.path_label, "Global")

    def test_resolve_category_by_path(self) -> None:
        resolved = resolve_workspace_target(
            self.workspace_payload,
            node_id=None,
            conversation_id=None,
            target_ref="Workspace / Inbox",
            global_target=False,
        )

        self.assertEqual(resolved.node_type, "category")
        self.assertEqual(resolved.node_id, 11)
        self.assertEqual(resolved.path_label, "Workspace / Inbox")

    def test_resolve_conversation_by_conversation_id(self) -> None:
        resolved = resolve_workspace_target(
            self.workspace_payload,
            node_id=None,
            conversation_id=21,
            target_ref=None,
            global_target=False,
        )

        self.assertEqual(resolved.node_type, "conversation")
        self.assertEqual(resolved.node_id, 31)
        self.assertEqual(resolved.conversation_id, 21)

    def test_resolve_qualified_node_ref_preserves_protocol_node_id(self) -> None:
        workspace_payload = {
            "tree_nodes": [
                {
                    "id": "127.0.0.1:8765/5",
                    "project_id": 1,
                    "parent_id": None,
                    "node_type": "project",
                    "title": "Workspace",
                },
                {
                    "id": "127.0.0.1:8765/11",
                    "project_id": 1,
                    "parent_id": "127.0.0.1:8765/5",
                    "node_type": "category",
                    "title": "Inbox",
                },
            ],
            "conversations_by_tree_node": {},
        }

        resolved = resolve_workspace_target(
            workspace_payload,
            node_id="127.0.0.1:8765/11",
            conversation_id=None,
            target_ref=None,
            global_target=False,
        )

        self.assertEqual(resolved.node_type, "category")
        self.assertEqual(resolved.node_id, "127.0.0.1:8765/11")


if __name__ == "__main__":
    unittest.main()
