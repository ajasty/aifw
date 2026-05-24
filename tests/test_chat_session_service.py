from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from llm_backends.base import ProviderCapabilities
from backend.services.chat_session_service import ChatSessionService
from backend.services.workspace_access import TOP_PROJECT_NAME


class _LLMRunThreadProvider:
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="llm_run",
            supports_remote_threads=True,
            supports_response_retrieval=True,
            supports_usage_metrics=True,
            supports_reasoning_effort=True,
            supports_web_search=False,
        )

    def list_models(self) -> list[str]:
        return ["example"]


class ChatSessionServiceTests(unittest.TestCase):
    def test_append_user_message_persists_without_creating_assistant_turn(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="shell",
            )

            message = backend.chat_session_service.append_user_message(
                conversation.id,
                "Queue this up while the agent is busy.",
            )
            history = backend.message_repository.list_by_conversation(conversation.id)

            self.assertEqual(message.role, "user")
            self.assertEqual(message.content_markdown, "Queue this up while the agent is busy.")
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0].role, "user")
            self.assertEqual(history[0].content_markdown, "Queue this up while the agent is busy.")

    def test_clear_chat_history_hides_messages_and_resets_context(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="shell",
            )
            agent = backend.agent_service.ensure_default_agent()
            instances = backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[agent.id],
                active_agent_id=agent.id,
            )
            backend.agent_instance_repository.update_openai_response_id(instances[0].id, "resp_old")
            first = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="old question",
                status="complete",
            )
            backend.message_repository.create(
                conversation_id=conversation.id,
                role="assistant",
                content_markdown="old answer",
                status="complete",
            )
            backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="old compact context",
                through_message_id=first.id,
                created_by_agent_id=agent.id,
                created_by_agent_name=agent.name,
            )

            result = backend.conversation_service.clear_chat_history(conversation.id)

            self.assertEqual(result["hidden_message_count"], 2)
            self.assertEqual(result["cleared_summary_count"], 1)
            self.assertEqual(result["cleared_response_id_count"], 1)
            self.assertEqual(backend.message_repository.list_by_conversation(conversation.id), [])
            hidden_messages = backend.message_repository.list_by_conversation(conversation.id, include_hidden=True)
            self.assertEqual(len(hidden_messages), 2)
            self.assertTrue(all(message.hidden for message in hidden_messages))
            self.assertIsNone(backend.conversation_summary_repository.get_latest(conversation.id))
            self.assertIsNone(backend.agent_instance_repository.get(instances[0].id).openai_response_id)

    def test_complete_assistant_message_decodes_html_entities(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="shell",
            )
            agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[agent.id],
                active_agent_id=agent.id,
            )
            prepared = backend.chat_session_service.prepare_manual_agent_response(
                conversation.id,
                agent_id=agent.id,
            )

            message = backend.chat_session_service.complete_assistant_message(
                conversation.id,
                prepared.target_agent_instance.id,
                prepared.assistant_message.id,
                "I can&amp;#39;t find &amp;amp; fix",
                remote_response_id=None,
                provider_name="test",
            )

            self.assertEqual(message.content_markdown, "I can't find & fix")

    def test_llm_run_response_id_is_stored_and_reused_for_remote_threads(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            provider = _LLMRunThreadProvider()
            backend.llm_provider = provider
            backend.chat_session_service._llm_provider = provider
            backend.conversation_service._llm_provider = provider

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[agent.id],
                active_agent_id=agent.id,
            )
            prepared = backend.chat_session_service.prepare_send(conversation.id, "Start the thread.")

            backend.chat_session_service.complete_assistant_message(
                conversation.id,
                prepared.active_agent_instance.id,
                prepared.assistant_message.id,
                "Started.",
                remote_response_id="resp_1",
                provider_name="llm_run",
            )
            stored_instance = backend.agent_instance_repository.get(prepared.active_agent_instance.id)
            self.assertIsNotNone(stored_instance)
            self.assertEqual(stored_instance.openai_response_id, "llm_run:resp_1")

            next_prepared = backend.chat_session_service.prepare_send(conversation.id, "Continue.")

            self.assertEqual(next_prepared.previous_response_id, "resp_1")

    def test_update_summary_settings_persists_auto_compress_config(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            summary_agent = backend.agent_service.create_agent(name="compact-agent")

            updated = backend.conversation_service.update_summary_settings(
                conversation.id,
                auto_compress_enabled=True,
                auto_compress_threshold_chars=131072,
                summary_agent_id=summary_agent.id,
            )

            self.assertTrue(updated.auto_compress_enabled)
            self.assertEqual(updated.auto_compress_threshold_chars, 131072)
            self.assertEqual(updated.summary_agent_id, summary_agent.id)

            reloaded = backend.conversation_service.get_conversation(conversation.id)
            assert reloaded is not None
            self.assertTrue(reloaded.auto_compress_enabled)
            self.assertEqual(reloaded.auto_compress_threshold_chars, 131072)
            self.assertEqual(reloaded.summary_agent_id, summary_agent.id)

            with self.assertRaises(ValueError):
                backend.conversation_service.update_summary_settings(
                    conversation.id,
                    auto_compress_enabled=True,
                    auto_compress_threshold_chars=0,
                    summary_agent_id=summary_agent.id,
                )

            archived_agent = backend.agent_service.create_agent(name="archived-agent")
            backend.agent_service.archive_agent(archived_agent.id)
            with self.assertRaises(ValueError):
                backend.conversation_service.update_summary_settings(
                    conversation.id,
                    auto_compress_enabled=True,
                    auto_compress_threshold_chars=65536,
                    summary_agent_id=archived_agent.id,
                )

    def test_prepare_manual_agent_response_uses_selected_agent_without_persisting_user_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            self.assertEqual(project.name, TOP_PROJECT_NAME)
            self.assertEqual(root_node.title, "Linux")
            self.assertEqual(root_node.node_type, "category")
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

    def test_prepare_manual_agent_response_carries_agent_context_window_override(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )

            default_agent = backend.agent_service.ensure_default_agent()
            deep_agent = backend.agent_service.create_agent(name="deep-agent", context_window=32768)
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id, deep_agent.id],
                active_agent_id=deep_agent.id,
            )

            backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="Summarize the latest state.",
                status="complete",
                content_structured_json={
                    "participant_kind": "human",
                    "participant_name": "User",
                },
            )

            prepared = backend.chat_session_service.prepare_manual_agent_response(
                conversation.id,
                agent_id=deep_agent.id,
            )

            self.assertEqual(prepared.target_agent.id, deep_agent.id)
            self.assertEqual(prepared.effective_config.context_window, 32768)

    def test_prepare_manual_agent_response_reinforces_strict_agent_output_format(self) -> None:
        instructions = ChatSessionService._compose_manual_response_instructions(
            base_instructions="Return exactly one direct media URL or markdown image. Do not add prose.",
            human_name="Bill",
            active_agent_name="Memography",
        )

        self.assertIn("Return exactly one direct media URL", instructions)
        self.assertIn("exact output format", instructions)
        self.assertIn("media-only URL or image response", instructions)
        self.assertIn("meme-generator pages", instructions)
        self.assertIn(".webp", instructions)
        self.assertIn("Do not invent connector-local agent records", instructions)
        self.assertNotIn("Continue the conversation naturally", instructions)

    def test_prepare_agent_summary_response_uses_summary_mode_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )

            default_agent = backend.agent_service.ensure_default_agent()
            summary_agent = backend.agent_service.create_agent(name="summary-agent")
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id, summary_agent.id],
                active_agent_id=default_agent.id,
            )

            backend.message_repository.create(
                conversation_id=conversation.id,
                role="assistant",
                content_markdown="I inspected jsondb/include/GenPtr.hpp and found the root issue.",
                status="complete",
                agent_name_snapshot="summary-agent",
                content_structured_json={
                    "participant_kind": "agent",
                    "participant_name": "summary-agent",
                },
            )

            prepared = backend.chat_session_service.prepare_manual_agent_response(
                conversation.id,
                agent_id=summary_agent.id,
                response_mode="summary",
            )

            self.assertIn("[Agent work summary trigger]", prepared.latest_user_text)
            self.assertEqual(prepared.request_messages[-1]["content"], prepared.latest_user_text)
            self.assertIn("Agent work summary mode:", prepared.instructions)
            self.assertIn("Do not continue the main task", prepared.instructions)
            self.assertEqual(
                (prepared.assistant_message.content_structured_json or {}).get("response_mode"),
                "agent_work_summary",
            )

    def test_prepare_send_uses_stored_conversation_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            default_agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id],
                active_agent_id=default_agent.id,
            )
            old_user = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="Old detail that should be summarized away.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            old_assistant = backend.message_repository.create(
                conversation_id=conversation.id,
                role="assistant",
                content_markdown="Old assistant detail that should not replay.",
                status="complete",
                content_structured_json={"participant_kind": "agent", "participant_name": "Default"},
            )
            for index in range(1, 4):
                backend.message_repository.create(
                    conversation_id=conversation.id,
                    role="user" if index % 2 else "assistant",
                    content_markdown=f"Recent detail {index} after the summary.",
                    status="complete",
                    content_structured_json={
                        "participant_kind": "human" if index % 2 else "agent",
                        "participant_name": "User" if index % 2 else "Default",
                    },
                )
            backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Compact durable state from the old turns.",
                manual_append_markdown="Pinned manual appendix.",
                through_message_id=old_assistant.id,
                created_by_agent_id=default_agent.id,
                created_by_agent_name=default_agent.name,
            )

            prepared = backend.chat_session_service.prepare_send(
                conversation.id,
                "New detail after the summary.",
            )

            serialized = "\n".join(item["content"] for item in prepared.request_messages)
            self.assertEqual(prepared.tool_loop_context_messages, [])
            self.assertIn("[Conversation summary through message", prepared.request_messages[0]["content"])
            self.assertIn("Compact durable state from the old turns.", serialized)
            self.assertIn("Pinned manual appendix.", serialized)
            self.assertIn("Recent detail 1 after the summary.", serialized)
            self.assertIn("New detail after the summary.", serialized)
            self.assertNotIn("Old detail that should be summarized away.", serialized)
            self.assertNotIn("Old assistant detail that should not replay.", serialized)

    def test_prepare_send_preserves_last_four_messages_even_when_summary_covers_them(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            default_agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id],
                active_agent_id=default_agent.id,
            )
            messages = []
            for index in range(1, 6):
                messages.append(
                    backend.message_repository.create(
                        conversation_id=conversation.id,
                        role="user" if index % 2 else "assistant",
                        content_markdown=f"Visible transcript message {index}.",
                        status="complete",
                        content_structured_json={
                            "participant_kind": "human" if index % 2 else "agent",
                            "participant_name": "User" if index % 2 else "Default",
                        },
                    )
                )
            backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Legacy summary that claims to cover the current tail.",
                through_message_id=messages[-1].id,
                created_by_agent_id=default_agent.id,
                created_by_agent_name=default_agent.name,
            )

            prepared = backend.chat_session_service.prepare_send(
                conversation.id,
                "Newest user message.",
            )

            serialized = "\n".join(item["content"] for item in prepared.request_messages)
            self.assertIn("Legacy summary that claims to cover the current tail.", serialized)
            self.assertIn("Visible transcript message 3.", serialized)
            self.assertIn("Visible transcript message 4.", serialized)
            self.assertIn("Visible transcript message 5.", serialized)
            self.assertIn("Newest user message.", serialized)
            self.assertNotIn("Visible transcript message 1.", serialized)
            self.assertNotIn("Visible transcript message 2.", serialized)

    def test_manual_agent_response_uses_stored_conversation_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            default_agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id],
                active_agent_id=default_agent.id,
            )
            old_user = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="Old detail that should be summarized away.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            old_assistant = backend.message_repository.create(
                conversation_id=conversation.id,
                role="assistant",
                content_markdown="Old assistant detail that should not replay.",
                status="complete",
                content_structured_json={"participant_kind": "agent", "participant_name": "Default"},
            )
            new_user = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="New detail after the summary.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            for index in range(2, 5):
                backend.message_repository.create(
                    conversation_id=conversation.id,
                    role="assistant" if index % 2 else "user",
                    content_markdown=f"Recent detail {index} after the summary.",
                    status="complete",
                    content_structured_json={
                        "participant_kind": "agent" if index % 2 else "human",
                        "participant_name": "Default" if index % 2 else "User",
                    },
                )
            backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Compact durable state from the old turns.",
                through_message_id=old_assistant.id,
                created_by_agent_id=default_agent.id,
                created_by_agent_name=default_agent.name,
            )

            prepared = backend.chat_session_service.prepare_manual_agent_response(
                conversation.id,
                agent_id=default_agent.id,
            )

            serialized = "\n".join(item["content"] for item in prepared.request_messages)
            self.assertEqual(prepared.tool_loop_context_messages, [])
            self.assertIn("[Conversation summary through message", prepared.request_messages[0]["content"])
            self.assertIn("Compact durable state from the old turns.", serialized)
            self.assertIn("New detail after the summary.", serialized)
            self.assertIn("Recent detail 4 after the summary.", serialized)
            self.assertNotIn("Old detail that should be summarized away.", serialized)
            self.assertNotIn("Old assistant detail that should not replay.", serialized)

    def test_update_conversation_summary_append_preserves_generated_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            summary = backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Original summary.",
                through_message_id=42,
                created_by_agent_id=None,
                created_by_agent_name="summarizer",
            )

            updated = backend.chat_session_service.update_conversation_summary_append(
                conversation.id,
                summary_id=summary.id,
                manual_append_markdown="  Manual appended detail.  ",
            )

            self.assertEqual(updated.id, summary.id)
            self.assertEqual(updated.summary_markdown, "Original summary.")
            self.assertEqual(updated.manual_append_markdown, "Manual appended detail.")
            self.assertEqual(updated.through_message_id, 42)
            self.assertIsNone(updated.error_text)
            self.assertEqual(backend.conversation_summary_repository.get_latest(conversation.id), updated)

            cleared = backend.chat_session_service.update_conversation_summary_append(
                conversation.id,
                summary_id=summary.id,
                manual_append_markdown="   ",
            )
            self.assertEqual(cleared.manual_append_markdown, "")

    def test_update_conversation_summary_edits_generated_and_appendix_text(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            summary = backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Original summary.",
                manual_append_markdown="Original appendix.",
                through_message_id=42,
                created_by_agent_id=None,
                created_by_agent_name="summarizer",
            )

            updated = backend.chat_session_service.update_conversation_summary(
                conversation.id,
                summary_id=summary.id,
                summary_markdown="  Edited generated summary.  ",
                manual_append_markdown="  Edited manual appendix.  ",
            )

            self.assertEqual(updated.id, summary.id)
            self.assertEqual(updated.summary_markdown, "Edited generated summary.")
            self.assertEqual(updated.manual_append_markdown, "Edited manual appendix.")
            self.assertEqual(updated.through_message_id, 42)
            self.assertIsNone(updated.error_text)
            self.assertEqual(backend.conversation_summary_repository.get_latest(conversation.id), updated)

            with self.assertRaisesRegex(ValueError, "cannot be empty"):
                backend.chat_session_service.update_conversation_summary(
                    conversation.id,
                    summary_id=summary.id,
                    summary_markdown=" ",
                    manual_append_markdown=" ",
                )

    def test_prepare_conversation_summary_uses_summarizer_agent_without_visible_message(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            summarizer = backend.agent_service.create_agent(name="summarizer", context_window=32768)
            first = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="First chunk.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            second = backend.message_repository.create(
                conversation_id=conversation.id,
                role="assistant",
                content_markdown="Second chunk.",
                status="complete",
                content_structured_json={"participant_kind": "agent", "participant_name": "Default"},
            )
            for index in range(1, 5):
                backend.message_repository.create(
                    conversation_id=conversation.id,
                    role="user" if index % 2 else "assistant",
                    content_markdown=f"Preserved tail chunk {index}.",
                    status="complete",
                    content_structured_json={
                        "participant_kind": "human" if index % 2 else "agent",
                        "participant_name": "User" if index % 2 else "Default",
                    },
                )
            backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Existing summary.",
                manual_append_markdown="Manual note that must not be rewritten by the summarizer.",
                through_message_id=first.id,
                created_by_agent_id=summarizer.id,
                created_by_agent_name=summarizer.name,
            )
            before_messages = backend.message_repository.list_by_conversation(conversation.id)

            prepared = backend.chat_session_service.prepare_conversation_summary(
                conversation.id,
                summarizer_agent=summarizer,
            )
            after_messages = backend.message_repository.list_by_conversation(conversation.id)

            serialized = "\n".join(item["content"] for item in prepared.request_messages)
            self.assertEqual(before_messages, after_messages)
            self.assertEqual(prepared.summarizer_agent.id, summarizer.id)
            self.assertEqual(prepared.effective_config.context_window, 32768)
            self.assertEqual(prepared.through_message_id, second.id)
            self.assertIn("Existing summary.", serialized)
            self.assertNotIn("Manual note that must not be rewritten by the summarizer.", serialized)
            self.assertIn("Second chunk.", serialized)
            self.assertNotIn("First chunk.", serialized)
            self.assertNotIn("Preserved tail chunk 1.", serialized)
            self.assertNotIn("Preserved tail chunk 4.", serialized)
            self.assertIn("[Conversation summary trigger]", prepared.latest_user_text)

    def test_prepare_conversation_summary_requires_messages_before_preserved_tail(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="kernel",
            )
            summarizer = backend.agent_service.create_agent(name="summarizer", context_window=32768)
            for index in range(1, 5):
                backend.message_repository.create(
                    conversation_id=conversation.id,
                    role="user",
                    content_markdown=f"Only preserved message {index}.",
                    status="complete",
                    content_structured_json={"participant_kind": "human", "participant_name": "User"},
                )

            with self.assertRaisesRegex(ValueError, "preserving the latest four"):
                backend.chat_session_service.prepare_conversation_summary(
                    conversation.id,
                    summarizer_agent=summarizer,
                )


if __name__ == "__main__":
    unittest.main()
