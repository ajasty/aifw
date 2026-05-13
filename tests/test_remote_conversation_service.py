from __future__ import annotations

import unittest

from client.remote_services import RemoteChatSessionService, RemoteCommandResult, RemoteConversationService
from lib.workspace_protocol.entities import Message


class _DummySettingsService:
    pass


class _FakeConnection:
    def __init__(self, payload: dict[str, object]) -> None:
        self.payload = payload
        self.requests: list[tuple[str, dict[str, object]]] = []

    def request(self, method: str, params: dict[str, object] | None = None) -> dict[str, object]:
        self.requests.append((method, dict(params or {})))
        return dict(self.payload)


class RemoteChatSessionServiceTests(unittest.TestCase):
    def test_invite_command_result_does_not_require_stream_id_for_request_reply(self) -> None:
        service = RemoteChatSessionService(
            _FakeConnection(
                {
                    "command": "invite",
                    "conversation_id": 10,
                    "message": "Invited Helper.",
                }
            )
        )

        result = service.send_message(10, "!invite helper")

        self.assertIsInstance(result, RemoteCommandResult)
        assert isinstance(result, RemoteCommandResult)
        self.assertEqual(result.command, "invite")
        self.assertEqual(result.message, "Invited Helper.")

    def test_invite_command_result_does_not_require_user_message_for_send_only(self) -> None:
        service = RemoteChatSessionService(
            _FakeConnection(
                {
                    "command": "invite",
                    "conversation_id": 10,
                    "message": "Invited Helper.",
                }
            )
        )

        result = service.append_message(10, "!invite helper")

        self.assertIsInstance(result, RemoteCommandResult)

    def test_send_message_accepts_append_only_response(self) -> None:
        service = RemoteChatSessionService(
            _FakeConnection(
                {
                    "conversation_id": 10,
                    "user_message_id": 7,
                    "user_message": {
                        "id": 7,
                        "conversation_id": 10,
                        "role": "user",
                        "content_markdown": "hello invited bots",
                        "created_at": "",
                        "updated_at": "",
                    },
                }
            )
        )

        result = service.send_message(10, "hello invited bots")

        self.assertIsInstance(result, Message)
        assert isinstance(result, Message)
        self.assertEqual(result.content_markdown, "hello invited bots")

    def test_update_conversation_summary_sends_generated_and_appendix_text(self) -> None:
        connection = _FakeConnection(
            {
                "summary": {
                    "id": 9,
                    "conversation_id": 10,
                    "summary_markdown": "Edited generated summary.",
                    "manual_append_markdown": "Edited appendix.",
                    "through_message_id": 42,
                    "created_by_agent_id": None,
                    "created_by_agent_name": "summarizer",
                    "status": "complete",
                    "error_text": None,
                    "created_at": "",
                    "updated_at": "",
                }
            }
        )
        service = RemoteChatSessionService(connection)

        result = service.update_conversation_summary(
            10,
            summary_id=9,
            summary_markdown="Edited generated summary.",
            manual_append_markdown="Edited appendix.",
        )

        self.assertEqual(result.summary_markdown, "Edited generated summary.")
        self.assertEqual(result.manual_append_markdown, "Edited appendix.")
        self.assertEqual(
            connection.requests,
            [
                (
                    "chat.update_summary",
                    {
                        "conversation_id": 10,
                        "summary_id": 9,
                        "summary_markdown": "Edited generated summary.",
                        "manual_append_markdown": "Edited appendix.",
                    },
                )
            ],
        )


class RemoteConversationServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.service = RemoteConversationService(connection=None, settings_service=_DummySettingsService())

    def test_latest_iteration_tool_message_ids_matches_local_behavior(self) -> None:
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

        visible_ids = self.service.latest_iteration_tool_message_ids(messages)

        self.assertEqual(visible_ids, {4})

    def test_latest_iteration_tool_message_ids_matches_agent_response_request_trace(self) -> None:
        messages = [
            Message(id=1, conversation_id=1, role="user", content_markdown="question"),
            Message(
                id=2,
                conversation_id=1,
                role="tool",
                content_markdown="connector trace",
                content_structured_json={
                    "kind": "thinking_feedback",
                    "response_request_id": "agentreq_123",
                },
            ),
            Message(
                id=3,
                conversation_id=1,
                role="agent",
                content_markdown="agent answer",
                content_structured_json={"response_request_id": "agentreq_123"},
            ),
        ]

        visible_ids = self.service.latest_iteration_tool_message_ids(messages)

        self.assertEqual(visible_ids, {2})

    def test_build_message_payload_includes_visual_and_display_roles(self) -> None:
        message = Message(
            id=7,
            conversation_id=1,
            role="user",
            content_markdown="hello",
            content_structured_json={"participant_kind": "agent", "participant_name": "Planner"},
        )

        payload = self.service.build_message_payload(message)

        self.assertEqual(payload["visual_role"], "assistant")
        self.assertEqual(payload["display_role"], "Agent")
        self.assertEqual(payload["copy_text"], "hello")

    def test_build_message_payload_includes_raw_copy_text(self) -> None:
        markdown = "Answer\n\n```python\nprint('ok')\n```"
        message = Message(
            id=11,
            conversation_id=1,
            role="assistant",
            content_markdown=markdown,
        )

        payload = self.service.build_message_payload(message)

        self.assertEqual(payload["copy_text"], markdown)
        self.assertIn("copy-code-button", str(payload["html"]))

    def test_build_tool_message_payload_includes_request_arguments(self) -> None:
        message = Message(
            id=8,
            conversation_id=1,
            role="tool",
            content_markdown='{"ok": true}',
            content_structured_json={
                "tool_name": "read_file",
                "arguments": {"path": "README.md"},
            },
        )

        payload = self.service.build_message_payload(message)

        self.assertIn("Tool request", str(payload["html"]))
        self.assertIn("read_file", str(payload["html"]))
        self.assertIn("README.md", str(payload["html"]))
        self.assertIn("Tool response", str(payload["html"]))

    def test_build_thinking_feedback_payload_uses_thinking_label(self) -> None:
        message = Message(
            id=9,
            conversation_id=1,
            role="tool",
            content_markdown="I should inspect the build file next.",
            content_structured_json={
                "kind": "thinking_feedback",
                "tool_name": "thinking",
                "assistant_message_id": 7,
            },
        )

        payload = self.service.build_message_payload(message)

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

        has_others = self.service.has_other_human_participants(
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

        has_others = self.service.has_other_human_participants(
            messages,
            current_user_id=7,
            current_user_display_name="Bill",
        )

        self.assertTrue(has_others)


if __name__ == "__main__":
    unittest.main()
