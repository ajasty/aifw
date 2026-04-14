from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services


class AgentAddressServiceTests(unittest.TestCase):
    def test_address_delivers_agent_handoff_message_to_other_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(project.name, "Linux")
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
            self.assertEqual(handoff_message.role, "user")
            self.assertEqual(handoff_message.agent_name_snapshot, "router-agent")
            self.assertIn("[Agent handoff]", handoff_message.content_markdown)
            self.assertIn("Addressed to: qwen-agent", handoff_message.content_markdown)
            self.assertIn("destination country notes", handoff_message.content_markdown)

            structured = dict(handoff_message.content_structured_json or {})
            self.assertEqual(structured.get("participant_kind"), "agent")
            self.assertEqual(structured.get("participant_name"), "router-agent")
            self.assertEqual(structured.get("kind"), "agent_address")
            self.assertEqual(structured.get("target_agent_name"), "qwen-agent")
            self.assertEqual(structured.get("source_conversation_id"), source_conversation.id)

            payload = backend.conversation_service.build_message_payload(handoff_message)
            self.assertEqual(payload["visual_role"], "assistant")
            self.assertEqual(payload["display_role"], "Agent")
            self.assertIn("agent router-agent", str(payload["meta_text"]))


if __name__ == "__main__":
    unittest.main()
