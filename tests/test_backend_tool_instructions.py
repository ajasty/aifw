from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from models.tool_request import ExecutorRegistration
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
                supported_tools=["file.read"],
            )

            tools = server._build_backend_function_tools(
                conversation_id=conversation.id,
                caller_agent_instance_id=caller_agent_instance_id,
            )
            tool_names = {tool.name for tool in tools}

            self.assertIn("file.read", tool_names)
            self.assertFalse(any(name.startswith("email.") for name in tool_names))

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
                supported_tools=["email.list_messages", "email.read_message"],
            )

            tools = server._build_backend_function_tools(
                conversation_id=conversation.id,
                caller_agent_instance_id=caller_agent_instance_id,
            )
            tool_names = {tool.name for tool in tools}

            self.assertIn("email.list_messages", tool_names)
            self.assertIn("email.read_message", tool_names)
            self.assertNotIn("email.write_message", tool_names)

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
