from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.auth import reset_current_user, set_current_user
from backend.container import build_backend_services
from backend.models.conversation import Conversation
from backend.models.tree_node import TreeNode
from backend.models.user import User
from backend.services.workspace_access import PERSONAL_PROJECT_NAME
from cli import admin_tool


class WorkspaceAccessTests(unittest.TestCase):
    def test_project_grant_makes_project_and_children_visible(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            alice, bob, root_node, category_node, conversation_node, conversation = self._seed_shared_workspace(backend)

            token = set_current_user(bob)
            try:
                initial_titles = {node.title for node in backend.workspace_service.load_workspace().tree_nodes}
            finally:
                reset_current_user(token)
            self.assertNotIn("Shared", initial_titles)
            self.assertNotIn("Research", initial_titles)

            admin_tool._change_perm(backend.database, "bob", "Shared", "read,write", add=True)

            token = set_current_user(bob)
            try:
                snapshot = backend.workspace_service.load_workspace()
                visible_titles = {node.title for node in snapshot.tree_nodes}
                visible_conversation = backend.conversation_service.get_conversation(conversation.id)
                new_category = backend.workspace_service.create_category(category_node.id, title="Notes")
            finally:
                reset_current_user(token)

            self.assertIn("Shared", visible_titles)
            self.assertIn("Research", visible_titles)
            self.assertIn("Planning", visible_titles)
            self.assertIsNotNone(visible_conversation)
            self.assertEqual(new_category.parent_id, category_node.id)
            self.assertEqual(root_node.project_id, category_node.project_id)
            self.assertEqual(conversation_node.project_id, category_node.project_id)
            self.assertEqual(alice.login_name, "alice")

    def test_category_grant_includes_ancestors_and_descendants_only(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            _, bob, _, category_node, _, conversation = self._seed_shared_workspace(backend)
            backend.tree_repository.create(
                project_id=category_node.project_id,
                parent_id=category_node.parent_id,
                node_type="category",
                title="Private",
                metadata_json={},
            )

            admin_tool._change_perm(backend.database, "bob", "Shared/Research", "read", add=True)

            token = set_current_user(bob)
            try:
                snapshot = backend.workspace_service.load_workspace()
                visible_titles = {node.title for node in snapshot.tree_nodes}
                visible_conversation = backend.conversation_service.get_conversation(conversation.id)
            finally:
                reset_current_user(token)

            self.assertIn("Shared", visible_titles)
            self.assertIn("Research", visible_titles)
            self.assertIn("Planning", visible_titles)
            self.assertNotIn("Private", visible_titles)
            self.assertIsNotNone(visible_conversation)

    def test_read_only_category_can_be_aliased_into_personal_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            _, bob, _, category_node, _, _ = self._seed_shared_workspace(backend)
            child_category = backend.tree_repository.create(
                project_id=category_node.project_id,
                parent_id=category_node.id,
                node_type="category",
                title="Methods",
                metadata_json={},
            )

            admin_tool._change_perm(backend.database, "bob", "Shared/Research", "read", add=True)

            token = set_current_user(bob)
            try:
                _, personal_root = backend.workspace_service.create_project(PERSONAL_PROJECT_NAME, "")
                snapshot = backend.workspace_service.load_workspace()
                options = backend.workspace_service.get_category_drop_options(category_node.id, personal_root.id)
                alias = backend.workspace_service.create_local_alias(personal_root.id, category_node.id)
                nested_options = backend.workspace_service.get_category_drop_options(child_category.id, alias.id)
                nested_alias = backend.workspace_service.create_local_alias(alias.id, child_category.id)
                with self.assertRaises(ValueError):
                    backend.workspace_service.update_category_settings(
                        alias.id,
                        title="Renamed Alias",
                        description="",
                        default_model=None,
                        default_response_profile=None,
                        default_reasoning_effort=None,
                        instruction_text="",
                        instruction_mode="override",
                        default_temperature=None,
                        can_read_parent_memories=True,
                    )
                refreshed = backend.workspace_service.load_workspace()
            finally:
                reset_current_user(token)

            self.assertTrue(options.can_alias)
            self.assertFalse(options.can_move)
            self.assertTrue(nested_options.can_alias)
            self.assertFalse(nested_options.can_move)
            self.assertEqual(alias.parent_id, personal_root.id)
            self.assertIsNotNone(alias.local_alias)
            self.assertEqual(alias.local_alias.target_node_id, category_node.id)
            self.assertEqual(nested_alias.parent_id, alias.id)
            aliases = [node for node in refreshed.tree_nodes if node.local_alias is not None]
            self.assertEqual([node.id for node in aliases], [alias.id, nested_alias.id])

    def test_write_access_allows_move_or_alias_drop_options(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            _, bob, root_node, category_node, _, _ = self._seed_shared_workspace(backend)
            destination = backend.tree_repository.create(
                project_id=root_node.project_id,
                parent_id=root_node.id,
                node_type="category",
                title="Destination",
                metadata_json={},
            )

            admin_tool._change_perm(backend.database, "bob", "Shared", "read,write", add=True)

            token = set_current_user(bob)
            try:
                _, personal_root = backend.workspace_service.create_project(PERSONAL_PROJECT_NAME, "")
                snapshot = backend.workspace_service.load_workspace()
                alias_parent = backend.workspace_service.create_local_alias(personal_root.id, category_node.id)
                options = backend.workspace_service.get_category_drop_options(category_node.id, destination.id)
                alias_options = backend.workspace_service.get_category_drop_options(destination.id, alias_parent.id)
                nested_alias = backend.workspace_service.create_local_alias(alias_parent.id, destination.id)
            finally:
                reset_current_user(token)

            self.assertTrue(options.can_alias)
            self.assertTrue(options.can_move)
            self.assertTrue(alias_options.can_alias)
            self.assertTrue(alias_options.can_move)
            self.assertEqual(nested_alias.parent_id, alias_parent.id)

    def test_move_into_alias_uses_target_as_backing_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            _, bob, root_node, category_node, _, _ = self._seed_shared_workspace(backend)
            movable = backend.tree_repository.create(
                project_id=root_node.project_id,
                parent_id=root_node.id,
                node_type="category",
                title="Movable",
                metadata_json={},
            )

            admin_tool._change_perm(backend.database, "bob", "Shared", "read,write", add=True)

            token = set_current_user(bob)
            try:
                _, personal_root = backend.workspace_service.create_project(PERSONAL_PROJECT_NAME, "")
                alias_parent = backend.workspace_service.create_local_alias(personal_root.id, category_node.id)
                moved = backend.workspace_service.move_node(movable.id, alias_parent.id)
            finally:
                reset_current_user(token)

            self.assertEqual(moved.parent_id, category_node.id)

    def test_write_access_can_toggle_node_hidden_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            _, bob, _, category_node, _, _ = self._seed_shared_workspace(backend)

            admin_tool._change_perm(backend.database, "bob", "Shared", "read,write", add=True)

            token = set_current_user(bob)
            try:
                hidden = backend.workspace_service.set_node_hidden(category_node.id, True)
                visible = backend.workspace_service.set_node_hidden(category_node.id, False)
            finally:
                reset_current_user(token)

            self.assertTrue(hidden.hidden)
            self.assertTrue(hidden.metadata_json["hidden"])
            self.assertFalse(visible.hidden)
            self.assertNotIn("hidden", visible.metadata_json)

    def _seed_shared_workspace(self, backend) -> tuple[User, User, TreeNode, TreeNode, TreeNode, Conversation]:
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
        root_node = backend.tree_repository.create(
            project_id=project.id,
            parent_id=None,
            node_type="project",
            title=project.name,
            metadata_json={},
        )
        category_node = backend.tree_repository.create(
            project_id=project.id,
            parent_id=root_node.id,
            node_type="category",
            title="Research",
            metadata_json={},
        )
        conversation_node = backend.tree_repository.create(
            project_id=project.id,
            parent_id=category_node.id,
            node_type="conversation",
            title="Planning",
            metadata_json={},
        )
        conversation = backend.conversation_repository.create(
            project_id=project.id,
            tree_node_id=conversation_node.id,
            title=conversation_node.title,
            created_by_user_id=alice.id,
            model_override=None,
            response_profile_override=None,
            reasoning_effort_override=None,
            instruction_override=None,
            temperature_override=None,
            inherits_project_defaults=True,
        )
        return alice, bob, root_node, category_node, conversation_node, conversation


if __name__ == "__main__":
    unittest.main()
