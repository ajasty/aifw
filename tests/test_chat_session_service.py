from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services


class ChatSessionServiceTests(unittest.TestCase):
    def test_prepare_manual_agent_response_uses_selected_agent_without_persisting_user_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(project.name, "Linux")
            category_node = backend.workspace_service.create_category(root_node.id, title="net")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                category_node.id,
                title="firewall",
            )

            default_agent = backend.agent_service.ensure_default_agent()
            qwen_agent = backend.agent_service.create_agent(name="qwen-agent")
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id, qwen_agent.id],
                active_agent_id=default_agent.id,
            )

            backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="What should we inspect next?",
                status="complete",
                content_structured_json={
                    "participant_kind": "human",
                    "participant_name": "User",
                },
            )

            before_messages = backend.message_repository.list_by_conversation(conversation.id)
            prepared = backend.chat_session_service.prepare_manual_agent_response(
                conversation.id,
                agent_id=qwen_agent.id,
            )
            after_messages = backend.message_repository.list_by_conversation(conversation.id)

            self.assertEqual(prepared.target_agent.id, qwen_agent.id)
            self.assertEqual(prepared.target_agent_instance.agent_id, qwen_agent.id)
            self.assertEqual(prepared.assistant_message.id, after_messages[-1].id)
            self.assertEqual(prepared.assistant_message.role, "assistant")
            self.assertEqual(prepared.assistant_message.status, "streaming")
            self.assertEqual(prepared.assistant_message.agent_name_snapshot, "qwen-agent")
            self.assertEqual(prepared.previous_response_id, None)
            self.assertEqual(len(after_messages), len(before_messages) + 1)
            self.assertEqual(sum(1 for item in after_messages if item.role == "user"), 1)

            self.assertEqual(
                prepared.request_messages[0],
                {
                    "role": "user",
                    "content": "[Human participant: User]\nWhat should we inspect next?",
                },
            )
            self.assertEqual(prepared.request_messages[-1]["role"], "user")
            self.assertIn("[Manual agent response trigger]", prepared.request_messages[-1]["content"])
            self.assertIn("qwen-agent", prepared.request_messages[-1]["content"])
            self.assertEqual(prepared.latest_user_text, prepared.request_messages[-1]["content"])
            self.assertIn("Manual response mode:", prepared.instructions)
            self.assertIn("You are currently responding as the agent 'qwen-agent'.", prepared.instructions)


if __name__ == "__main__":
    unittest.main()
