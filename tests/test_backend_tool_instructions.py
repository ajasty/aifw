from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from backend.models.tool_request import ExecutorRegistration
from executors.tool_support import ProviderFunctionTool


class BackendToolInstructionTests(unittest.TestCase):
    def test_email_tools_are_not_exposed_without_email_executor(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            _, root_node = backend.workspace_service.create_project("Mail", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="Inbox")
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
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

    def test_file_executor_prefers_repo_memory_read_file_and_gpt_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            _, root_node = backend.workspace_service.create_project("Files", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="Code")
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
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

    def test_email_tools_are_exposed_when_email_executor_is_attached(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            _, root_node = backend.workspace_service.create_project("Mail", "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(root_node.id, title="Inbox")
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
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

    def test_file_read_line_range_is_rejected_before_remote_executor(self) -> None:
        server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)
        persisted_messages: list[dict[str, object]] = []

        def fake_persist_inline_tool_message(**kwargs: object) -> None:
            persisted_messages.append(dict(kwargs))

        def fail_remote_call(**_kwargs: object) -> str:
            raise AssertionError("file.read line-range calls should be rejected before executor dispatch")

        server._persist_inline_tool_message = fake_persist_inline_tool_message  # type: ignore[method-assign]
        server._execute_remote_tool_request = fail_remote_call  # type: ignore[method-assign]

        result = server._execute_backend_function_tool(
            requested_by_client_id="client-1",
            conversation_id=7,
            caller_agent_instance_id=3,
            assistant_message_id=11,
            tool_name="read_text_file",
            arguments={"path": "include/HTTPServer.hpp", "line_start": 1, "line_end": 20},
            stop_requested=None,
        )

        self.assertIn("Rejected file.read call", result)
        self.assertEqual(len(persisted_messages), 1)
        self.assertEqual(persisted_messages[0]["tool_name"], "read_text_file")
        self.assertTrue(persisted_messages[0]["structured_json"]["rejected"])  # type: ignore[index]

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
