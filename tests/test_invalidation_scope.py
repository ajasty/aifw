from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services


class InvalidationScopeTests(unittest.TestCase):
    def test_workspace_state_token_ignores_agent_roster_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(root_node.title, "Linux")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            default_agent = backend.agent_service.ensure_default_agent()
            extra_agent = backend.agent_service.create_agent(name="qwen-agent")
            before_token = backend.workspace_service.get_state_token()

            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id, extra_agent.id],
                active_agent_id=extra_agent.id,
            )

            after_token = backend.workspace_service.get_state_token()
            self.assertEqual(before_token, after_token)

    def test_workspace_state_token_ignores_disabled_executor_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(root_node.title, "Linux")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            before_token = backend.workspace_service.get_state_token()

            backend.conversation_service.update_disabled_executor_keys(
                conversation.id,
                ["memory"],
            )

            after_token = backend.workspace_service.get_state_token()
            self.assertEqual(before_token, after_token)

    def test_workspace_state_token_ignores_conversation_setting_changes_without_title_change(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(root_node.title, "Linux")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            before_token = backend.workspace_service.get_state_token()

            backend.conversation_service.update_conversation_settings(
                conversation.id,
                title=conversation.title,
                inherits_project_defaults=False,
                model_override="gpt-5-mini",
                response_profile_override=None,
                reasoning_effort_override=None,
                instruction_override="Respond tersely.",
                temperature_override=0.2,
                apply_global_agent_instructions=False,
            )

            after_token = backend.workspace_service.get_state_token()
            self.assertEqual(before_token, after_token)

    def test_workspace_state_token_changes_when_conversation_title_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(root_node.title, "Linux")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            before_token = backend.workspace_service.get_state_token()

            backend.conversation_service.update_conversation_settings(
                conversation.id,
                title="firewall status",
                inherits_project_defaults=conversation.inherits_project_defaults,
                model_override=conversation.model_override,
                response_profile_override=conversation.response_profile_override,
                reasoning_effort_override=conversation.reasoning_effort_override,
                instruction_override=conversation.instruction_override,
                temperature_override=conversation.temperature_override,
                apply_global_agent_instructions=conversation.apply_global_agent_instructions,
            )

            after_token = backend.workspace_service.get_state_token()
            self.assertNotEqual(before_token, after_token)


if __name__ == "__main__":
    unittest.main()
