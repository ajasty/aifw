from __future__ import annotations

import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path

from backend.auth import reset_current_user, set_current_user
from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from llm_backends.base import ProviderStreamRequest
from backend.models.tool_request import ExecutorRegistration, ToolRequest
from executors.tool_support import ProviderFunctionTool


class BackendToolInstructionTests(unittest.TestCase):
    def test_email_tools_are_not_exposed_without_email_executor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Inbox")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id
                server._executors["file-client"] = ExecutorRegistration(
                    client_id="file-client",
                    name="Files",
                    allowed_roots=[temp_dir],
                    scope="conversation",
                    target_node_id=conversation.tree_node_id,
                    supported_tools=["read_text_file"],
                )

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                )
            tool_names = {tool.name for tool in tools}

            self.assertIn("read_text_file", tool_names)
            self.assertNotIn("file.read", tool_names)
            self.assertFalse(any(name.startswith("email.") for name in tool_names))
            self.assertNotIn("web_image_search", tool_names)

    def test_web_image_search_tool_is_exposed_for_image_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Memes")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                    include_web_image_search=True,
                )
            tool_names = {tool.name for tool in tools}

            self.assertIn("web_image_search", tool_names)

    def test_cache_image_executor_tool_is_exposed_when_registered(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Memes")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id
                server._executors["image-cache-client"] = ExecutorRegistration(
                    client_id="image-cache-client",
                    name="Image Cache",
                    allowed_roots=[],
                    scope="conversation",
                    target_node_id=conversation.tree_node_id,
                    executor_key="image-cache",
                    supported_tools=["cache_image"],
                )

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                    include_web_image_search=True,
                )
            tool_names = {tool.name for tool in tools}

            self.assertIn("web_image_search", tool_names)
            self.assertIn("cache_image", tool_names)

    def test_web_image_search_instructions_tell_image_agents_to_use_best_url(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)

        instructions = server._augment_instructions_with_backend_tools(
            "Return exactly one direct media URL.",
            backend_tools=[
                ProviderFunctionTool(
                    name="web_image_search",
                    description="Search images.",
                    parameters_json_schema={"type": "object", "properties": {}},
                ),
                ProviderFunctionTool(
                    name="cache_image",
                    description="Cache images.",
                    parameters_json_schema={"type": "object", "properties": {}},
                )
            ],
            model="gpt-5.4",
        )

        self.assertIn("web_image_search", instructions)
        self.assertIn("best_url", instructions)
        self.assertIn("cache_image", instructions)
        self.assertIn("cached_url", instructions)
        self.assertIn("Do not call or write `web_fetch`", instructions)
        self.assertIn("no other text", instructions)

    def test_role_agent_address_tool_does_not_advertise_placeholder_path(self) -> None:
        tool = WorkspaceJSONServer._role_agent_address_tool_definition()
        schema_text = str(tool.parameters_json_schema)

        self.assertNotIn("Project / Category / Conversation", tool.description)
        self.assertNotIn("Project / Category / Conversation", schema_text)
        self.assertIn("Thinking room", tool.description)
        self.assertIn("Thinking room", schema_text)
        self.assertIn("Always provide target_agent", tool.description)
        self.assertIn("thinking-room consultation use '@all'", schema_text)

    def test_conversation_start_tool_is_exposed_for_personal_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Main")
            qwen_agent = backend.agent_service.create_agent(name="qwen-agent")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                )

        start_tool = next(tool for tool in tools if tool.name == "conversation.start")
        self.assertIn("fresh chat/thread", start_tool.description)
        self.assertIn(f"qwen-agent (id {qwen_agent.id})", start_tool.description)
        self.assertEqual(start_tool.parameters_json_schema["required"], ["title", "target_agent", "task"])

    def test_conversation_start_instructions_are_conservative(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)

        instructions = server._augment_instructions_with_backend_tools(
            "Be helpful.",
            backend_tools=[
                ProviderFunctionTool(
                    name="conversation.start",
                    description="Create a conversation.",
                    parameters_json_schema={"type": "object", "properties": {}},
                )
            ],
            model="gpt-5.4",
        )

        self.assertIn("conversation.start", instructions)
        self.assertIn("fresh conversation", instructions)
        self.assertIn("Use `agent.address` instead", instructions)

    def test_identity_tool_definitions_are_conservative(self) -> None:
        create_tool = WorkspaceJSONServer._identity_create_tool_definition()
        alter_tool = WorkspaceJSONServer._identity_alter_tool_definition()

        self.assertEqual(create_tool.name, "identity.create")
        self.assertIn("explicitly asks", create_tool.description)
        self.assertIn("name", create_tool.parameters_json_schema["required"])
        self.assertEqual(alter_tool.name, "identity.alter")
        self.assertIn("does not rename", alter_tool.description)
        self.assertIn("add_exposures", alter_tool.parameters_json_schema["properties"])
        self.assertIn("add_credentials", alter_tool.parameters_json_schema["properties"])
        self.assertNotIn("name", alter_tool.parameters_json_schema["properties"])

    def test_media_only_response_is_normalized_to_direct_image_url(self) -> None:
        request = ProviderStreamRequest(
            model="gpt-5.4",
            messages=[],
            latest_user_text="same picture",
            backend_tools=[
                ProviderFunctionTool(
                    name="web_image_search",
                    description="Search images.",
                    parameters_json_schema={"type": "object", "properties": {}},
                )
            ],
        )

        text = WorkspaceJSONServer._normalize_media_only_final_text(
            request,
            "The best image URL is:\nhttps://uploads.dailydot.com/2024/06/theyre-the-same-picture-2.png",
        )

        self.assertEqual(text, "https://uploads.dailydot.com/2024/06/theyre-the-same-picture-2.png")

    def test_file_executor_prefers_repo_memory_read_file_and_gpt_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Code")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id
                server._executors["file-client"] = ExecutorRegistration(
                    client_id="file-client",
                    name="Files",
                    allowed_roots=[temp_dir],
                    scope="conversation",
                    target_node_id=conversation.tree_node_id,
                    supported_tools=["write_file", "list_files", "read_file"],
                )

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                )
            tool_names = {tool.name for tool in tools}

            self.assertIn("read_file", tool_names)
            self.assertIn("write_file", tool_names)
            self.assertIn("list_files", tool_names)
            self.assertNotIn("read_text_file", tool_names)
            self.assertNotIn("file.write", tool_names)

    def test_tool_create_request_reports_executor_root_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Music")
            safe_root = "/mnt/vent/Music"
            with self._session_identity(server, client_id):
                server._executors["file-client"] = ExecutorRegistration(
                    client_id="file-client",
                    name="Files",
                    allowed_roots=[safe_root],
                    scope="conversation",
                    target_node_id=conversation.tree_node_id,
                    supported_tools=["write_file"],
                )

                payload = server.dispatch(
                    client_id,
                    {
                        "method": "tool.create_request",
                        "params": {
                            "conversation_id": conversation.id,
                            "tool_name": "write_file",
                            "arguments": {
                                "path": str(Path(temp_dir) / "outside.txt"),
                                "content": "x",
                            },
                        },
                    },
                )

            tool_request = payload["tool_request"]
            self.assertEqual(tool_request["status"], "error")
            self.assertIn("No connected executor can handle tool 'write_file'", tool_request["error_text"])
            self.assertIn("outside the allowed roots", tool_request["error_text"])
            self.assertIn(safe_root, tool_request["error_text"])

    def test_remote_tool_result_uses_compact_json(self) -> None:
        result = WorkspaceJSONServer._format_remote_tool_result(
            ToolRequest(
                id=5452,
                conversation_id=73,
                tool_name="list_files",
                result_json={
                    "path": "/mnt/vent/Music",
                    "entries": [
                        {"name": "A", "path": "/mnt/vent/Music/A", "type": "directory"},
                        {"name": "B", "path": "/mnt/vent/Music/B", "type": "directory"},
                    ],
                },
            )
        )

        self.assertNotIn("\n", result)
        self.assertIn('"entries":[', result)

    def test_python_executor_tools_are_exposed_as_gpt_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Code")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id
                server._executors["python-client"] = ExecutorRegistration(
                    client_id="python-client",
                    name="Python",
                    allowed_roots=[temp_dir],
                    scope="conversation",
                    target_node_id=conversation.tree_node_id,
                    supported_tools=[
                        "python_load_module",
                        "python_list_packages",
                        "python_package_add",
                        "python_call",
                        "python_restart_worker",
                        "python_retire_worker",
                    ],
                )

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                )
            tool_names = {tool.name for tool in tools}

            self.assertIn("python_load_module", tool_names)
            self.assertIn("python_list_packages", tool_names)
            self.assertIn("python_package_add", tool_names)
            self.assertIn("python_call", tool_names)
            self.assertIn("python_restart_worker", tool_names)
            self.assertIn("python_retire_worker", tool_names)
            self.assertNotIn("python.load_module", tool_names)

    def test_email_tools_are_exposed_when_email_executor_is_attached(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend, server, client_id, conversation = self._build_noauth_conversation(temp_dir, title="Inbox")
            with self._session_identity(server, client_id):
                snapshot = backend.conversation_service.get_snapshot(conversation.id)
                caller_agent_instance_id = snapshot.agent_instances[0].id
                server._executors["email-client"] = ExecutorRegistration(
                    client_id="email-client",
                    name="Email",
                    allowed_roots=[],
                    scope="conversation",
                    target_node_id=conversation.tree_node_id,
                    executor_key="email",
                    supported_tools=["list_email_messages", "read_email_message"],
                )

                tools = server._build_backend_function_tools(
                    conversation_id=conversation.id,
                    caller_agent_instance_id=caller_agent_instance_id,
                )
            tool_names = {tool.name for tool in tools}

            self.assertIn("list_email_messages", tool_names)
            self.assertIn("read_email_message", tool_names)
            self.assertNotIn("send_email", tool_names)
            self.assertFalse(any(name.startswith("email.") for name in tool_names))

    def _build_noauth_conversation(self, temp_dir: str, *, title: str):
        backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
        server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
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
                "params": {"selected_node_id": project_payload["root_node"]["id"], "title": title},
            },
        )
        conversation = backend.conversation_repository.get(int(conversation_payload["conversation"]["id"]))
        self.assertIsNotNone(conversation)
        assert conversation is not None
        default_agent = backend.agent_service.ensure_default_agent()
        backend.conversation_service.replace_agent_roster(
            conversation.id,
            ordered_agent_ids=[default_agent.id],
            active_agent_id=default_agent.id,
        )
        return backend, server, client_id, conversation

    @contextmanager
    def _session_identity(self, server: WorkspaceJSONServer, client_id: str):
        session = server._get_client_session(client_id)
        self.assertIsNotNone(session)
        token = set_current_user(session.user if session is not None else None)
        try:
            yield
        finally:
            reset_current_user(token)

    def test_file_read_line_range_routes_to_remote_executor(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)
        persisted_messages: list[dict[str, object]] = []
        remote_calls: list[dict[str, object]] = []

        def fake_persist_inline_tool_message(**kwargs: object) -> None:
            persisted_messages.append(dict(kwargs))

        def fake_remote_call(**kwargs: object) -> str:
            remote_calls.append(dict(kwargs))
            return "ok"

        server._persist_inline_tool_message = fake_persist_inline_tool_message  # type: ignore[method-assign]
        server._execute_remote_tool_request = fake_remote_call  # type: ignore[method-assign]

        result = server._execute_backend_function_tool(
            requested_by_client_id="client-1",
            conversation_id=7,
            caller_agent_instance_id=3,
            assistant_message_id=11,
            tool_name="read_text_file",
            arguments={"path": "include/HTTPServer.hpp", "line_start": 1, "line_end": 20},
            stop_requested=None,
        )

        self.assertEqual(result, "ok")
        self.assertEqual(persisted_messages, [])
        self.assertEqual(len(remote_calls), 1)
        self.assertEqual(remote_calls[0]["tool_name"], "read_text_file")
        self.assertEqual(
            remote_calls[0]["arguments"],
            {"path": "include/HTTPServer.hpp", "line_start": 1, "line_end": 20},
        )

    def test_gpt_file_tool_alias_routes_to_canonical_executor_tool(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)
        remote_calls: list[dict[str, object]] = []

        def fake_remote_call(**kwargs: object) -> str:
            remote_calls.append(dict(kwargs))
            return "ok"

        server._execute_remote_tool_request = fake_remote_call  # type: ignore[method-assign]

        result = server._execute_backend_function_tool(
            requested_by_client_id="client-1",
            conversation_id=7,
            caller_agent_instance_id=3,
            assistant_message_id=11,
            tool_name="write_file",
            arguments={"path": "demo.txt", "content": "hello\n"},
            stop_requested=None,
        )

        self.assertEqual(result, "ok")
        self.assertEqual(remote_calls[0]["tool_name"], "write_file")

    def test_nemotron_instructions_include_xml_tool_whitelist(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a UTF-8 text file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "File path to read."},
                },
            },
        )

        instructions = server._augment_instructions_with_backend_tools(
            "Base instructions.",
            backend_tools=[tool],
            model="nemotron-3-super",
        )

        self.assertIn("Base instructions.", instructions)
        self.assertIn("XML tool calling is enabled for this model.", instructions)
        self.assertIn("<tool_call>", instructions)
        self.assertIn("- file.read:", instructions)

    def test_non_nemotron_instructions_do_not_include_xml_block(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a UTF-8 text file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "File path to read."},
                },
            },
        )

        instructions = server._augment_instructions_with_backend_tools(
            "Base instructions.",
            backend_tools=[tool],
            model="gpt-5.4",
        )

        self.assertIn("Base instructions.", instructions)
        self.assertNotIn("XML tool calling is enabled for this model.", instructions)


if __name__ == "__main__":
    unittest.main()
