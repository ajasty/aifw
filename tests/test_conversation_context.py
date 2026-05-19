from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from backend.container import build_backend_services
from backend.json_server import WorkspaceJSONServer
from backend.services.workspace_access import TOP_PROJECT_NAME
from executors.agent_connector import ConnectorAgentSeed, _agent_tool_context_prompt


class ConversationContextTests(unittest.TestCase):
    def test_context_rpc_persists_metadata_and_revisions(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            _project, root_node = backend.workspace_service.create_project(TOP_PROJECT_NAME, "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="code",
            )
            message = backend.chat_session_service.append_user_message(conversation.id, "Start coding.")
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            client_id = server.open_client_session()

            written = server.dispatch(
                client_id,
                {
                    "method": "conversation_context.write",
                    "params": {
                        "conversation_id": conversation.id,
                        "key": "code_development",
                        "payload": {
                            "files_open": ["config/agent-connector-vllm.yaml"],
                            "current_goals": ["add context tools"],
                        },
                        "updated_by_message_id": message.id,
                    },
                },
            )

            self.assertEqual(written["context"]["revision"], 1)
            self.assertEqual(written["context"]["updated_by_message_id"], message.id)
            self.assertEqual(written["conversation_contexts"][0]["key"], "code_development")

            token_before = server.dispatch(
                client_id,
                {"method": "conversation.get_state_token", "params": {"conversation_id": conversation.id}},
            )["token"]
            updated = server.dispatch(
                client_id,
                {
                    "method": "conversation_context.update",
                    "params": {
                        "conversation_id": conversation.id,
                        "key": "code_development",
                        "updates": {"current_status": "implemented"},
                        "remove_keys": ["files_open"],
                        "base_revision": 1,
                    },
                },
            )
            token_after = server.dispatch(
                client_id,
                {"method": "conversation.get_state_token", "params": {"conversation_id": conversation.id}},
            )["token"]

            self.assertEqual(updated["context"]["revision"], 2)
            self.assertEqual(updated["context"]["payload"]["current_status"], "implemented")
            self.assertNotIn("files_open", updated["context"]["payload"])
            self.assertNotEqual(token_before, token_after)

            read = server.dispatch(
                client_id,
                {
                    "method": "conversation_context.read",
                    "params": {"conversation_id": conversation.id, "key": "code_development"},
                },
            )
            self.assertEqual(read["revision"], 2)
            self.assertEqual(read["context"]["payload"], updated["context"]["payload"])

            snapshot = server.dispatch(
                client_id,
                {"method": "conversation.get_snapshot", "params": {"conversation_id": conversation.id}},
            )
            self.assertEqual(snapshot["conversation_contexts"][0]["key"], "code_development")
            self.assertEqual(snapshot["conversation_contexts"][0]["revision"], 2)

            with self.assertRaisesRegex(ValueError, "revision conflict"):
                server.dispatch(
                    client_id,
                    {
                        "method": "conversation_context.write",
                        "params": {
                            "conversation_id": conversation.id,
                            "key": "code_development",
                            "payload": {},
                            "base_revision": 1,
                        },
                    },
                )

    def test_context_tools_and_prompt_hint_use_available_keys(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            backend = build_backend_services(Path(temp_dir) / "workspace.sqlite3", no_auth=True)
            _project, root_node = backend.workspace_service.create_project(TOP_PROJECT_NAME, "")
            _, conversation = backend.workspace_service.create_conversation_with_project_defaults(
                root_node.id,
                title="code",
            )
            agent = backend.agent_service.ensure_default_agent()
            backend.conversation_service.replace_agent_roster(
                conversation.id,
                ordered_agent_ids=[agent.id],
                active_agent_id=agent.id,
            )
            backend.conversation_context_repository.write(
                conversation_id=conversation.id,
                key="code_development",
                payload={"current_status": "testing"},
            )
            server = WorkspaceJSONServer(("127.0.0.1", 0), backend)
            snapshot = backend.conversation_service.get_snapshot(conversation.id)
            caller_agent_instance_id = snapshot.agent_instances[0].id

            tools = server._build_backend_function_tools(
                conversation_id=conversation.id,
                caller_agent_instance_id=caller_agent_instance_id,
            )
            tool_names = {tool.name for tool in tools}
            self.assertTrue({"read_context", "write_context", "update_context"}.issubset(tool_names))

            instructions = server._augment_instructions_with_backend_tools(
                "Help with the code.",
                backend_tools=tools,
                model="gpt-5.4",
                conversation_contexts=backend.conversation_context_repository.list_metadata(conversation.id),
            )
            self.assertIn("Conversation contexts available through read_context/write_context/update_context", instructions)
            self.assertIn("code_development", instructions)

            result = server._execute_backend_function_tool(
                requested_by_client_id="client-1",
                conversation_id=conversation.id,
                caller_agent_instance_id=caller_agent_instance_id,
                assistant_message_id=0,
                tool_name="read_context",
                arguments={"key": "code_development"},
                stop_requested=None,
            )
            self.assertEqual(json.loads(result)["context"]["payload"]["current_status"], "testing")

    def test_agent_connector_context_prompt_uses_event_metadata_without_listing_tool(self) -> None:
        prompt = _agent_tool_context_prompt(
            agent=ConnectorAgentSeed(login_name="helper", display_name="Helper", model="gpt-5.4"),
            event_payload={
                "backend_tools": [
                    {"name": "read_context", "description": "", "parameters_json_schema": {"type": "object"}},
                    {"name": "write_context", "description": "", "parameters_json_schema": {"type": "object"}},
                    {"name": "update_context", "description": "", "parameters_json_schema": {"type": "object"}},
                ],
                "conversation_contexts": [{"key": "code_development", "revision": 4}],
            },
        )

        self.assertIn("Conversation contexts available through read_context/write_context/update_context", prompt)
        self.assertIn("code_development", prompt)
        self.assertNotIn("list_context", prompt)

