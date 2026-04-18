from __future__ import annotations

import unittest

from services.conversation_service import ConversationService
from workspace_protocol.entities import Message


class ConversationServiceToolVisibilityTests(unittest.TestCase):
    def test_latest_iteration_tool_messages_only_include_latest_assistant_cycle(self) -> None:
        messages = [
            Message(id=1, conversation_id=1, role="user", content_markdown="first"),
            Message(id=2, conversation_id=1, role="assistant", content_markdown="first answer"),
            Message(id=3, conversation_id=1, role="tool", content_markdown="old tool"),
            Message(id=4, conversation_id=1, role="user", content_markdown="second"),
            Message(id=5, conversation_id=1, role="assistant", content_markdown="second answer"),
            Message(id=6, conversation_id=1, role="tool", content_markdown="latest tool"),
            Message(id=7, conversation_id=1, role="tool", content_markdown="latest tool 2"),
        ]

        visible_ids = ConversationService.latest_iteration_tool_message_ids(messages)

        self.assertEqual(visible_ids, {6, 7})

    def test_latest_iteration_tool_messages_can_use_explicit_assistant_link(self) -> None:
        messages = [
            Message(id=1, conversation_id=1, role="assistant", content_markdown="older answer"),
            Message(id=2, conversation_id=1, role="tool", content_markdown="older tool"),
            Message(id=3, conversation_id=1, role="assistant", content_markdown="latest answer"),
            Message(
                id=4,
                conversation_id=1,
                role="tool",
                content_markdown="linked latest tool",
                content_structured_json={"assistant_message_id": 3},
            ),
        ]

        visible_ids = ConversationService.latest_iteration_tool_message_ids(messages)

        self.assertEqual(visible_ids, {4})

    def test_latest_iteration_tool_messages_are_empty_without_assistant_messages(self) -> None:
        messages = [
            Message(id=1, conversation_id=1, role="user", content_markdown="question"),
            Message(id=2, conversation_id=1, role="tool", content_markdown="tool only"),
        ]

        visible_ids = ConversationService.latest_iteration_tool_message_ids(messages)

        self.assertEqual(visible_ids, set())

    def test_build_tool_message_payload_includes_request_arguments(self) -> None:
        service = object.__new__(ConversationService)
        message = Message(
            id=7,
            conversation_id=1,
            role="tool",
            content_markdown='{"ok": true}',
            content_structured_json={
                "tool_name": "list_files",
                "arguments": {"path": "."},
            },
        )

        payload = service.build_message_payload(message)

        self.assertIn("Tool request", str(payload["html"]))
        self.assertIn("list_files", str(payload["html"]))
        self.assertIn("Tool response", str(payload["html"]))

    def test_build_thinking_feedback_payload_uses_thinking_label(self) -> None:
        service = object.__new__(ConversationService)
        message = Message(
            id=8,
            conversation_id=1,
            role="tool",
            content_markdown="I should inspect the build file next.",
            content_structured_json={
                "kind": "thinking_feedback",
                "tool_name": "thinking",
                "assistant_message_id": 7,
            },
        )

        payload = service.build_message_payload(message)

        self.assertIn("Thinking feedback", str(payload["html"]))
        self.assertIn("I should inspect the build file next.", str(payload["html"]))
        self.assertNotIn("Tool request", str(payload["html"]))

    def test_has_other_human_participants_ignores_current_user_messages(self) -> None:
        messages = [
            Message(
                id=1,
                conversation_id=1,
                role="user",
                content_markdown="first",
                user_id=7,
                content_structured_json={"participant_kind": "human", "participant_name": "Bill"},
            ),
            Message(
                id=2,
                conversation_id=1,
                role="assistant",
                content_markdown="reply",
                content_structured_json={"participant_kind": "agent", "participant_name": "Default"},
            ),
            Message(
                id=3,
                conversation_id=1,
                role="user",
                content_markdown="second",
                user_id=7,
                content_structured_json={"participant_kind": "human", "participant_name": "Bill"},
            ),
        ]

        has_others = ConversationService.has_other_human_participants(
            messages,
            current_user_id=7,
            current_user_display_name="Bill",
        )

        self.assertFalse(has_others)

    def test_has_other_human_participants_detects_different_user_id(self) -> None:
        messages = [
            Message(
                id=1,
                conversation_id=1,
                role="user",
                content_markdown="mine",
                user_id=7,
                content_structured_json={"participant_kind": "human", "participant_name": "Bill"},
            ),
            Message(
                id=2,
                conversation_id=1,
                role="user",
                content_markdown="theirs",
                user_id=9,
                content_structured_json={"participant_kind": "human", "participant_name": "Alice"},
            ),
        ]

        has_others = ConversationService.has_other_human_participants(
            messages,
            current_user_id=7,
            current_user_display_name="Bill",
        )

        self.assertTrue(has_others)

    def test_has_other_human_participants_can_fall_back_to_participant_name(self) -> None:
        messages = [
            Message(
                id=1,
                conversation_id=1,
                role="user",
                content_markdown="legacy human",
                content_structured_json={"participant_kind": "human", "participant_name": "Alice"},
            ),
        ]

        has_others = ConversationService.has_other_human_participants(
            messages,
            current_user_id=7,
            current_user_display_name="Bill",
        )

        self.assertTrue(has_others)


if __name__ == "__main__":
    unittest.main()
