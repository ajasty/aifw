from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from backend.auth import hash_password
from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION
from llm_backends.base import ProviderCapabilities, ProviderResponse, ProviderStreamEvent, ProviderStreamRequest


def _auth_params(**values: object) -> dict[str, object]:
    return {PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION, **values}


class _StubProvider:
    def __init__(self) -> None:
        self.requests: list[ProviderStreamRequest] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="external",
            supports_remote_threads=False,
            supports_response_retrieval=False,
            supports_usage_metrics=False,
            supports_reasoning_effort=True,
            supports_web_search=False,
        )

    def list_models(self) -> list[str]:
        return ["stub-model"]

    def stream_response(self, request: ProviderStreamRequest, *, stop_requested=None):
        del stop_requested
        self.requests.append(request)
        yield ProviderStreamEvent(type="response.created", response_id="stub-response")
        yield ProviderStreamEvent(type="response.output_text.done", text="Stubbed agent reply.")
        yield ProviderStreamEvent(type="response.completed", response_id="stub-response", text="Stubbed agent reply.")

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        del request, response_id
        return ProviderResponse(response_id="stub-response", status="completed", text="Stubbed agent reply.")


class _ThinkingStubProvider(_StubProvider):
    def stream_response(self, request: ProviderStreamRequest, *, stop_requested=None):
        del stop_requested
        self.requests.append(request)
        yield ProviderStreamEvent(type="response.created", response_id="stub-response")
        yield ProviderStreamEvent(
            type="response.thinking.done",
            response_id="stub-response",
            text="I should inspect the current request.",
        )
        yield ProviderStreamEvent(type="response.output_text.done", text="Stubbed agent reply.")
        yield ProviderStreamEvent(type="response.completed", response_id="stub-response", text="Stubbed agent reply.")


class _ThinkingOnlyStubProvider(_StubProvider):
    def stream_response(self, request: ProviderStreamRequest, *, stop_requested=None):
        del stop_requested
        self.requests.append(request)
        yield ProviderStreamEvent(type="response.created", response_id="stub-response")
        yield ProviderStreamEvent(
            type="response.thinking.done",
            response_id="stub-response",
            text="I know what to send, but I forgot to send it.",
        )
        yield ProviderStreamEvent(type="response.completed", response_id="stub-response", text="")


class BackendAgentInstructTests(unittest.TestCase):
    def test_chat_send_appends_without_invoking_default_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _StubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()

            result = server.dispatch(
                client_id,
                {
                    "method": "chat.send",
                    "params": {"conversation_id": conversation.id, "text": "Only invited bots reply."},
                },
            )
            messages = backend.message_repository.list_by_conversation(conversation.id)

            self.assertIn("user_message", result)
            self.assertNotIn("stream_id", result)
            self.assertNotIn("assistant_message", result)
            self.assertEqual([message.role for message in messages], ["user"])
            self.assertEqual(stub_provider.requests, [])

    def test_backend_tools_include_agent_instruct_for_other_participants(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3")
            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="firewall")
            default_agent = backend.agent_service.ensure_default_agent()
            qwen_agent = backend.agent_service.create_agent(name="qwen-agent")
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id, qwen_agent.id],
                active_agent_id=default_agent.id,
            )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            snapshot = backend.conversation_service.get_snapshot(conversation.id)
            caller_agent_instance_id = next(item.id for item in snapshot.agent_instances if item.agent_id == default_agent.id)

            tools = server._build_backend_function_tools(
                conversation_id=conversation.id,
                caller_agent_instance_id=caller_agent_instance_id,
            )

            tool_names = [tool.name for tool in tools]
            self.assertIn("agent.consult", tool_names)
            self.assertIn("agent.instruct", tool_names)

    def test_agent_instruct_triggers_target_agent_reply(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _StubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="firewall")
            default_agent = backend.agent_service.ensure_default_agent()
            qwen_agent = backend.agent_service.create_agent(name="qwen-agent")
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id, qwen_agent.id],
                active_agent_id=default_agent.id,
            )
            snapshot = backend.conversation_service.get_snapshot(conversation.id)
            caller_agent_instance = next(item for item in snapshot.agent_instances if item.agent_id == default_agent.id)
            target_agent_instance = next(item for item in snapshot.agent_instances if item.agent_id == qwen_agent.id)

            backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="What should we check next?",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            caller_assistant_message = backend.message_repository.create(
                conversation_id=conversation.id,
                role="assistant",
                content_markdown="",
                status="streaming",
                agent_instance_id=caller_agent_instance.id,
                agent_name_snapshot=default_agent.name,
                content_structured_json={"participant_kind": "agent", "participant_name": default_agent.name},
            )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()

            result_text = server._execute_agent_instruct_tool(
                requested_by_client_id=client_id,
                conversation_id=conversation.id,
                caller_agent_instance_id=caller_agent_instance.id,
                assistant_message_id=caller_assistant_message.id,
                arguments={"target_agent": f"{qwen_agent.name} [instance:{target_agent_instance.id}]"},
                stop_requested=None,
            )

            self.assertIn("Triggered", result_text)
            self.assertIn("qwen-agent", result_text)

            deadline = time.monotonic() + 1.0
            target_reply = None
            while time.monotonic() < deadline:
                messages = backend.message_repository.list_by_conversation(conversation.id)
                target_reply = next(
                    (
                        item
                        for item in messages
                        if item.role == "assistant"
                        and item.agent_instance_id == target_agent_instance.id
                    ),
                    None,
                )
                if target_reply is not None and target_reply.status == "complete":
                    break
                time.sleep(0.02)

            self.assertIsNotNone(target_reply)
            assert target_reply is not None
            self.assertEqual(target_reply.status, "complete")
            self.assertEqual(target_reply.content_markdown, "Stubbed agent reply.")

            tool_messages = [
                item
                for item in backend.message_repository.list_by_conversation(conversation.id)
                if item.role == "tool" and (item.content_structured_json or {}).get("kind") == "agent_instruct"
            ]
            self.assertTrue(tool_messages)
            _wait_for_server_streams(server)

    def test_conversation_start_tool_creates_room_and_triggers_target_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _StubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, source_conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="orchestration",
            )
            default_agent = backend.agent_service.ensure_default_agent()
            qwen_agent = backend.agent_service.create_agent(name="qwen-agent")
            backend.conversation_service.replace_agent_roster(
                source_conversation.id,
                ordered_agent_ids=[default_agent.id],
                active_agent_id=default_agent.id,
            )
            source_snapshot = backend.conversation_service.get_snapshot(source_conversation.id)
            caller_agent_instance = source_snapshot.agent_instances[0]
            caller_assistant_message = backend.message_repository.create(
                conversation_id=source_conversation.id,
                role="assistant",
                content_markdown="",
                status="streaming",
                agent_instance_id=caller_agent_instance.id,
                agent_name_snapshot=default_agent.name,
                content_structured_json={"participant_kind": "agent", "participant_name": default_agent.name},
            )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()

            result_text = server._execute_conversation_start_tool(
                requested_by_client_id=client_id,
                conversation_id=source_conversation.id,
                caller_agent_instance_id=caller_agent_instance.id,
                assistant_message_id=caller_assistant_message.id,
                arguments={
                    "title": "Research Spike",
                    "target_agent": "qwen-agent",
                    "task": "Investigate latency and propose the safest first experiment.",
                },
                stop_requested=None,
            )
            _wait_for_server_streams(server)

            self.assertIn("Created conversation 'Research Spike'.", result_text)
            created_conversation = next(
                item for item in backend.conversation_repository.list_all() if item.title == "Research Spike"
            )
            created_snapshot = backend.conversation_service.get_snapshot(created_conversation.id)
            agents_by_id = {agent.id: agent for agent in created_snapshot.agents}
            target_instance = next(
                item for item in created_snapshot.agent_instances if item.agent_id == qwen_agent.id
            )
            self.assertTrue(target_instance.is_active)
            self.assertEqual(
                [agents_by_id[item.agent_id].name for item in created_snapshot.agent_instances],
                ["Default", "qwen-agent"],
            )

            created_messages = backend.message_repository.list_by_conversation(created_conversation.id)
            self.assertEqual(created_messages[0].role, "agent")
            self.assertEqual(created_messages[0].agent_name_snapshot, "Default")
            self.assertIn("qwen-agent, I started this conversation", created_messages[0].content_markdown)
            self.assertIn("safest first experiment", created_messages[0].content_markdown)
            target_reply = next(
                item
                for item in created_messages
                if item.role == "assistant" and item.agent_instance_id == target_instance.id
            )
            self.assertEqual(target_reply.status, "complete")
            self.assertEqual(target_reply.content_markdown, "Stubbed agent reply.")

            source_tool_messages = [
                item
                for item in backend.message_repository.list_by_conversation(source_conversation.id)
                if item.role == "tool" and (item.content_structured_json or {}).get("kind") == "conversation_start"
            ]
            self.assertEqual(len(source_tool_messages), 1)
            tool_payload = source_tool_messages[0].content_structured_json or {}
            self.assertEqual(tool_payload.get("target_conversation_id"), created_conversation.id)
            self.assertEqual(tool_payload.get("target_agent_name"), "qwen-agent")
            self.assertTrue((tool_payload.get("stream") or {}).get("stream_id"))
            self.assertTrue(stub_provider.requests)
            self.assertEqual(stub_provider.requests[-1].conversation_id, created_conversation.id)
            self.assertIn("safest first experiment", str(stub_provider.requests[-1].messages))

    def test_thinking_feedback_is_persisted_as_latest_tool_diagnostic(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _ThinkingStubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            default_agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[default_agent.id],
                active_agent_id=default_agent.id,
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()

            server.dispatch(
                client_id,
                {"method": "chat.send", "params": {"conversation_id": conversation.id, "text": "Handle this."}},
            )
            result = server.dispatch(
                client_id,
                {
                    "method": "chat.respond_as_agent",
                    "params": {"conversation_id": conversation.id, "agent_id": default_agent.id},
                },
            )
            _wait_for_server_streams(server)

            deadline = time.monotonic() + 1.0
            messages = []
            thinking_messages = []
            while time.monotonic() < deadline:
                messages = backend.message_repository.list_by_conversation(conversation.id)
                thinking_messages = [
                    item
                    for item in messages
                    if item.role == "tool"
                    and (item.content_structured_json or {}).get("kind") == "thinking_feedback"
                ]
                if thinking_messages:
                    break
                time.sleep(0.02)

            self.assertEqual(len(thinking_messages), 1)
            self.assertEqual(thinking_messages[0].content_markdown, "I should inspect the current request.")
            self.assertEqual(
                (thinking_messages[0].content_structured_json or {}).get("assistant_message_id"),
                result["assistant_message_id"],
            )
            visible_ids = backend.conversation_service.latest_iteration_tool_message_ids(messages)
            self.assertIn(thinking_messages[0].id, visible_ids)

    def test_thinking_only_response_marks_assistant_error(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _ThinkingOnlyStubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()
            project_payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_project",
                    "params": {"name": "Me", "description": ""},
                },
            )
            conversation_payload = server.dispatch(
                client_id,
                {
                    "method": "workspace.create_conversation",
                    "params": {
                        "selected_node_id": project_payload["root_node"]["id"],
                        "title": "memes",
                    },
                },
            )
            conversation_id = int(conversation_payload["conversation"]["id"])
            default_agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation_id,
                ordered_agent_ids=[default_agent.id],
                active_agent_id=default_agent.id,
            )

            server.dispatch(
                client_id,
                {
                    "method": "chat.send",
                    "params": {"conversation_id": conversation_id, "text": "itsthesamepicture.jpg"},
                },
            )
            result = server.dispatch(
                client_id,
                {
                    "method": "chat.respond_as_agent",
                    "params": {"conversation_id": conversation_id, "agent_id": default_agent.id},
                },
            )
            _wait_for_server_streams(server)

            message = backend.message_repository.get(int(result["assistant_message_id"]))
            self.assertIsNotNone(message)
            assert message is not None
            self.assertEqual(message.status, "error")
            self.assertIn("without final output text", message.content_markdown)

    def test_agent_summary_rpc_uses_summary_mode_without_backend_tools(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _StubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="firewall")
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
                content_markdown="Please summarize where we are.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()

            result = server._chat_summarize_agent(
                client_id,
                {"conversation_id": conversation.id, "agent_id": qwen_agent.id},
            )

            self.assertEqual(result["conversation_id"], conversation.id)
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline and not stub_provider.requests:
                time.sleep(0.02)
            self.assertTrue(stub_provider.requests)
            request = stub_provider.requests[-1]
            self.assertEqual(request.backend_tools, [])
            self.assertFalse(request.allow_web_tools)
            self.assertIn("[Agent work summary trigger]", request.latest_user_text)
            self.assertIn("Agent work summary mode:", request.instructions)

            summary_message = None
            deadline = time.monotonic() + 1.0
            while time.monotonic() < deadline:
                messages = backend.message_repository.list_by_conversation(conversation.id)
                summary_message = next(item for item in messages if item.id == result["assistant_message_id"])
                if summary_message.status == "complete":
                    break
                time.sleep(0.02)
            self.assertIsNotNone(summary_message)
            assert summary_message is not None
            self.assertEqual(summary_message.status, "complete")
            self.assertEqual((summary_message.content_structured_json or {}).get("response_mode"), "agent_work_summary")
            _wait_for_server_streams(server)

    def test_conversation_summary_rpc_stores_hidden_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _StubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider
            backend.user_repository.create(
                login_name="summarizer",
                display_name="Summarizer",
                password_hash=hash_password("agentpw"),
                role="agent",
            )

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="firewall")
            summarizer = backend.agent_service.create_agent(name="summarizer")
            user_message = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="Current chat state to summarize.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            for index in range(1, 5):
                backend.message_repository.create(
                    conversation_id=conversation.id,
                    role="assistant" if index % 2 else "user",
                    content_markdown=f"Recent tail state {index} that remains raw.",
                    status="complete",
                    content_structured_json={
                        "participant_kind": "agent" if index % 2 else "human",
                        "participant_name": "Default" if index % 2 else "User",
                    },
                )
            previous_summary = backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Earlier generated summary.",
                manual_append_markdown="Pinned manual appendix.",
                through_message_id=user_message.id,
                created_by_agent_id=summarizer.id,
                created_by_agent_name=summarizer.name,
            )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()
            summarizer_client = server.open_client_session()
            server.dispatch(
                summarizer_client,
                {"method": "auth.login", "params": _auth_params(login_name="summarizer", password="agentpw")},
            )
            server.dispatch(
                summarizer_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "Summarizer", "supported_response_modes": ["text"]},
                },
            )
            server.poll_client_events(summarizer_client, timeout_seconds=0.0)
            before_messages = backend.message_repository.list_by_conversation(conversation.id)

            result = server.dispatch(
                client_id,
                {"method": "chat.generate_summary", "params": {"conversation_id": conversation.id}},
            )

            self.assertEqual(result["conversation_id"], conversation.id)
            response_events = [
                event
                for event in server.poll_client_events(summarizer_client, timeout_seconds=0.0)
                if event.get("event") == "agent.response_requested"
            ]
            self.assertEqual(len(response_events), 1)
            response_request = response_events[0]["data"]["response_request"]
            request_text = "\n".join(item["content"] for item in response_request["host_payload_json"]["messages"])
            self.assertIn("[Conversation summary trigger]", request_text)
            self.assertIn("Earlier generated summary.", request_text)
            server.dispatch(
                summarizer_client,
                {
                    "method": "agent.response.submit",
                    "params": {"response_request_id": response_request["id"], "text": "Stubbed agent reply."},
                },
            )

            stored_summary = backend.conversation_summary_repository.get_latest(conversation.id)

            self.assertIsNotNone(stored_summary)
            assert stored_summary is not None
            self.assertEqual(stored_summary.summary_markdown, "Stubbed agent reply.")
            self.assertEqual(stored_summary.manual_append_markdown, "Pinned manual appendix.")
            self.assertEqual(stored_summary.created_by_agent_id, summarizer.id)
            self.assertEqual(backend.message_repository.list_by_conversation(conversation.id), before_messages)
            self.assertEqual(stub_provider.requests, [])
            _wait_for_server_summary_jobs(server)

    def test_conversation_summary_rpc_uses_configured_summary_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            stub_provider = _StubProvider()
            backend.llm_provider = stub_provider
            backend.chat_session_service._llm_provider = stub_provider
            backend.conversation_service._llm_provider = stub_provider
            backend.user_repository.create(
                login_name="compact-agent",
                display_name="compact-agent",
                password_hash=hash_password("agentpw"),
                role="agent",
            )

            _project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="firewall",
            )
            summary_agent = backend.agent_service.create_agent(name="compact-agent")
            backend.conversation_service.update_summary_settings(
                conversation.id,
                auto_compress_enabled=True,
                auto_compress_threshold_chars=65536,
                summary_agent_id=summary_agent.id,
            )
            user_message = backend.message_repository.create(
                conversation_id=conversation.id,
                role="user",
                content_markdown="Summarize using the configured agent.",
                status="complete",
                content_structured_json={"participant_kind": "human", "participant_name": "User"},
            )
            for index in range(1, 5):
                backend.message_repository.create(
                    conversation_id=conversation.id,
                    role="assistant" if index % 2 else "user",
                    content_markdown=f"Configured-agent tail state {index}.",
                    status="complete",
                    content_structured_json={
                        "participant_kind": "agent" if index % 2 else "human",
                        "participant_name": "Default" if index % 2 else "User",
                    },
                )

            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            server._llm_provider = stub_provider
            client_id = server.open_client_session()
            summary_agent_client = server.open_client_session()
            server.dispatch(
                summary_agent_client,
                {"method": "auth.login", "params": _auth_params(login_name="compact-agent", password="agentpw")},
            )
            server.dispatch(
                summary_agent_client,
                {
                    "method": "agent.register",
                    "params": {"display_name": "compact-agent", "supported_response_modes": ["text"]},
                },
            )
            server.poll_client_events(summary_agent_client, timeout_seconds=0.0)

            result = server.dispatch(
                client_id,
                {"method": "chat.generate_summary", "params": {"conversation_id": conversation.id}},
            )

            self.assertEqual(result["through_message_id"], user_message.id)
            response_events = [
                event
                for event in server.poll_client_events(summary_agent_client, timeout_seconds=0.0)
                if event.get("event") == "agent.response_requested"
            ]
            self.assertEqual(len(response_events), 1)
            response_request = response_events[0]["data"]["response_request"]
            request_text = "\n".join(item["content"] for item in response_request["host_payload_json"]["messages"])
            self.assertIn("compact-agent", response_request["host_payload_json"]["instructions"])
            self.assertIn("Summarize using the configured agent.", request_text)
            self.assertNotIn("Configured-agent tail state 1.", request_text)
            self.assertNotIn("Configured-agent tail state 4.", request_text)
            server.dispatch(
                summary_agent_client,
                {
                    "method": "agent.response.submit",
                    "params": {"response_request_id": response_request["id"], "text": "Configured summary."},
                },
            )

            stored_summary = backend.conversation_summary_repository.get_latest(conversation.id)

            self.assertIsNotNone(stored_summary)
            assert stored_summary is not None
            self.assertEqual(stored_summary.created_by_agent_id, summary_agent.id)
            self.assertEqual(stored_summary.created_by_agent_name, "compact-agent")
            self.assertEqual(stored_summary.summary_markdown, "Configured summary.")
            self.assertEqual(stub_provider.requests, [])
            _wait_for_server_summary_jobs(server)

    def test_update_conversation_summary_append_rpc_preserves_generated_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="firewall")
            summary = backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Original hidden summary.",
                through_message_id=7,
                created_by_agent_id=None,
                created_by_agent_name="summarizer",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            result = server._chat_update_summary_append(
                {
                    "conversation_id": conversation.id,
                    "summary_id": summary.id,
                    "manual_append_markdown": "Manual hidden appendix.",
                }
            )

            self.assertEqual(result["summary"]["id"], summary.id)
            self.assertEqual(result["summary"]["summary_markdown"], "Original hidden summary.")
            self.assertEqual(result["summary"]["manual_append_markdown"], "Manual hidden appendix.")
            self.assertEqual(result["summary"]["through_message_id"], 7)
            updated = backend.conversation_summary_repository.get_latest(conversation.id)
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated.summary_markdown, "Original hidden summary.")
            self.assertEqual(updated.manual_append_markdown, "Manual hidden appendix.")

    def test_update_conversation_summary_rpc_edits_generated_summary_and_appendix(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)

            project, root_node = backend.workspace_service.create_project("Linux", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="firewall")
            summary = backend.conversation_summary_repository.create(
                conversation_id=conversation.id,
                summary_markdown="Original hidden summary.",
                manual_append_markdown="Original hidden appendix.",
                through_message_id=7,
                created_by_agent_id=None,
                created_by_agent_name="summarizer",
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)

            result = server._chat_update_summary(
                {
                    "conversation_id": conversation.id,
                    "summary_id": summary.id,
                    "summary_markdown": "Edited hidden summary.",
                    "manual_append_markdown": "Edited hidden appendix.",
                }
            )

            self.assertEqual(result["summary"]["id"], summary.id)
            self.assertEqual(result["summary"]["summary_markdown"], "Edited hidden summary.")
            self.assertEqual(result["summary"]["manual_append_markdown"], "Edited hidden appendix.")
            self.assertEqual(result["summary"]["through_message_id"], 7)
            updated = backend.conversation_summary_repository.get_latest(conversation.id)
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated.summary_markdown, "Edited hidden summary.")
            self.assertEqual(updated.manual_append_markdown, "Edited hidden appendix.")


def _wait_for_server_streams(server: WorkspaceJSONServer, *, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    empty_since: float | None = None
    while time.monotonic() < deadline:
        with server._streams_lock:
            if not server._streams:
                if empty_since is None:
                    empty_since = time.monotonic()
                elif time.monotonic() - empty_since >= 0.05:
                    return
            else:
                empty_since = None
        time.sleep(0.02)


def _wait_for_server_summary_jobs(server: WorkspaceJSONServer, *, timeout: float = 1.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with server._summary_jobs_lock:
            if not server._summary_jobs_by_conversation:
                return
        time.sleep(0.02)


if __name__ == "__main__":
    unittest.main()
