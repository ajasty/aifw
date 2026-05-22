from __future__ import annotations

import unittest

from backend.services.tool_request_service import ToolRequestService
from lib.workspace_protocol.entities import Conversation, ExecutorRegistration, ToolRequest, TreeNode


class _ConversationRepositoryStub:
    def __init__(self, conversation: Conversation | None = None) -> None:
        self._conversation = conversation

    def get(self, conversation_id: int) -> Conversation | None:
        if self._conversation is None:
            return None
        if self._conversation.id != conversation_id:
            return None
        return self._conversation

    def get_by_tree_node_id(self, tree_node_id: int) -> Conversation | None:
        if self._conversation is None:
            return None
        if self._conversation.tree_node_id != tree_node_id:
            return None
        return self._conversation


class _TreeRepositoryStub:
    def __init__(self, nodes: list[TreeNode]) -> None:
        self._nodes = {node.id: node for node in nodes}

    def get(self, node_id: int) -> TreeNode | None:
        return self._nodes.get(node_id)


class ToolRequestServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.project_node = TreeNode(
            id=5,
            project_id=1,
            parent_id=None,
            node_type="project",
            title="Workspace",
            sort_order=0,
        )
        self.category_node = TreeNode(
            id=11,
            project_id=1,
            parent_id=5,
            node_type="category",
            title="Inbox",
            sort_order=0,
        )
        self.conversation_node = TreeNode(
            id=31,
            project_id=1,
            parent_id=11,
            node_type="conversation",
            title="mvls",
            sort_order=0,
        )
        self.conversation = Conversation(
            id=21,
            project_id=1,
            tree_node_id=31,
            title="mvls",
            model_override=None,
            response_profile_override=None,
            reasoning_effort_override=None,
            instruction_override=None,
            temperature_override=None,
            inherits_project_defaults=True,
            allow_remote_file_tools=False,
            apply_global_agent_instructions=False,
            disabled_executor_keys=[],
            remote_conversation_id=None,
            created_at="",
            updated_at="",
            archived=False,
        )
        self.service = ToolRequestService(  # type: ignore[arg-type]
            None,
            _ConversationRepositoryStub(self.conversation),
            _TreeRepositoryStub([self.project_node, self.category_node, self.conversation_node]),
        )

    def test_executor_request_mismatch_reason_reports_root_violation(self) -> None:
        allowed_root = "/mnt/vent/Music"
        registration = ExecutorRegistration(
            client_id="executor-1",
            name="arch",
            allowed_roots=[allowed_root],
            target_node_id=31,
            unsafe_full_access=False,
            supported_tools=["read_text_file"],
        )

        mismatch = self.service.executor_request_mismatch_reason(
            registration,
            "read_text_file",
            {"path": "/tmp/outside-root.txt"},
        )

        self.assertIsNotNone(mismatch)
        self.assertIn("outside the allowed roots", mismatch or "")
        self.assertIn(allowed_root, mismatch or "")

    def test_claim_failure_message_includes_current_owner(self) -> None:
        tool_request = ToolRequest(
            id=416,
            conversation_id=21,
            tool_name="read_text_file",
            status="claimed",
            claimed_by_client_id="other-client",
            claimed_by_name="other-executor",
        )

        message = self.service._claim_failure_message(
            tool_request_id=416,
            current=tool_request,
            client_id="executor-1",
        )

        self.assertIn("already claimed", message)
        self.assertIn("other-executor", message)

    def test_submit_failure_message_includes_terminal_status(self) -> None:
        tool_request = ToolRequest(
            id=417,
            conversation_id=21,
            tool_name="read_text_file",
            status="error",
            error_text="Path '/' is outside the allowed roots for executor 'arch'.",
        )

        message = self.service._submit_failure_message(
            tool_request_id=417,
            current=tool_request,
            client_id="executor-1",
            action="submit an error",
        )

        self.assertIn("is error", message)
        self.assertIn("outside the allowed roots", message)

    def test_empty_supported_tools_do_not_imply_git_or_build_capabilities(self) -> None:
        registration = ExecutorRegistration(
            client_id="executor-1",
            name="arch",
            allowed_roots=["/mnt/vent/Work/src/linux"],
            target_node_id=31,
            unsafe_full_access=False,
            supported_tools=[],
        )

        self.assertFalse(self.service.executor_supports_tool(registration, "run_git"))
        self.assertFalse(self.service.executor_supports_tool(registration, "run_build"))
        self.assertFalse(self.service.executor_supports_tool(registration, "list_email_messages"))

    def test_email_tools_must_be_explicitly_advertised(self) -> None:
        registration = ExecutorRegistration(
            client_id="executor-1",
            name="mail",
            allowed_roots=[],
            target_node_id=31,
            unsafe_full_access=False,
            supported_tools=["list_email_messages"],
        )

        self.assertTrue(self.service.executor_supports_tool(registration, "list_email_messages"))
        self.assertFalse(self.service.executor_supports_tool(registration, "read_email_message"))

    def test_cache_image_is_rootless_safe_when_explicitly_advertised(self) -> None:
        registration = ExecutorRegistration(
            client_id="image-cache-1",
            name="Images",
            allowed_roots=[],
            target_node_id=31,
            unsafe_full_access=False,
            supported_tools=["cache_image"],
        )

        self.assertTrue(self.service.executor_supports_tool(registration, "cache_image"))
        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "cache_image",
                {"url": "https://uploads.example.test/same-picture.png"},
            )
        )

    def test_gpt_tool_aliases_match_canonical_executor_advertisements(self) -> None:
        registration = ExecutorRegistration(
            client_id="executor-1",
            name="arch",
            allowed_roots=["/mnt/vent/Work/src/linux"],
            target_node_id=31,
            unsafe_full_access=False,
            supported_tools=["write_file", "run_git"],
        )

        self.assertTrue(self.service.executor_supports_tool(registration, "write_file"))
        self.assertTrue(self.service.executor_supports_tool(registration, "run_git"))
        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "write_file",
                {"path": "/mnt/vent/Work/src/linux/demo.txt", "content": "ok\n"},
            )
        )

    def test_python_load_module_uses_module_path_for_safe_root_validation(self) -> None:
        registration = ExecutorRegistration(
            client_id="python-1",
            name="Python",
            allowed_roots=["/workspace/project"],
            target_node_id=31,
            unsafe_full_access=False,
            supported_tools=[
                "python_load_module",
                "python_list_packages",
                "python_package_add",
                "python_call",
                "python_restart_worker",
                "python_retire_worker",
            ],
        )

        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "python_load_module",
                {"module_path": "/workspace/project/tools.py", "alias": "tools"},
            )
        )
        mismatch = self.service.executor_request_mismatch_reason(
            registration,
            "python_load_module",
            {"module_path": "/tmp/tools.py", "alias": "tools"},
        )
        self.assertIsNotNone(mismatch)
        self.assertIn("outside the allowed roots", mismatch or "")
        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "python_call",
                {"alias": "tools", "function": "add", "args": [1, 2]},
            )
        )
        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "python_list_packages",
                {},
            )
        )
        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "python_package_add",
                {"packages": ["requests==2.32.3"]},
            )
        )
        self.assertIsNone(
            self.service.executor_request_mismatch_reason(
                registration,
                "python_restart_worker",
                {},
            )
        )

    def test_global_executor_matches_conversation_when_not_disabled(self) -> None:
        registration = ExecutorRegistration(
            client_id="memory-client",
            name="Memory",
            allowed_roots=["/tmp/memory"],
            scope="global",
            executor_key="memory",
            supported_tools=["lookup_memory"],
        )

        self.assertTrue(self.service.executor_matches_conversation(registration, 21))

    def test_category_executor_matches_descendant_conversation(self) -> None:
        registration = ExecutorRegistration(
            client_id="memory-client",
            name="Memory",
            allowed_roots=["/tmp/memory"],
            scope="category",
            target_node_id=11,
            executor_key="memory",
            supported_tools=["lookup_memory"],
        )

        self.assertTrue(self.service.executor_matches_conversation(registration, 21))

    def test_project_executor_matches_descendant_conversation(self) -> None:
        registration = ExecutorRegistration(
            client_id="project-file",
            name="Project Files",
            allowed_roots=["/tmp/project"],
            scope="project",
            target_node_id=5,
            supported_tools=["read_text_file"],
        )

        self.assertTrue(self.service.executor_matches_conversation(registration, 21))

    def test_attached_executor_is_blocked_when_disabled_for_conversation(self) -> None:
        self.conversation.disabled_executor_keys = ["memory"]
        registration = ExecutorRegistration(
            client_id="memory-client",
            name="Memory",
            allowed_roots=["/tmp/memory"],
            scope="category",
            target_node_id=11,
            executor_key="memory",
            supported_tools=["lookup_memory"],
        )

        self.assertFalse(self.service.executor_matches_conversation(registration, 21))


if __name__ == "__main__":
    unittest.main()
