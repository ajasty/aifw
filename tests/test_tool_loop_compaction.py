from __future__ import annotations

import unittest

from llm_backends.tool_loop_compaction import compact_tool_loop_messages


class ToolLoopCompactionTests(unittest.TestCase):
    def test_drops_older_read_list_rounds_and_keeps_latest(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read the file once.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a.py"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "old"},
            {
                "role": "assistant",
                "content": "Read the file again.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a.py"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "new"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted, [*messages[:2], *messages[4:]])

    def test_preserves_non_read_list_tool_rounds_before_latest_read(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Run the build.",
                "tool_calls": [
                    {"function": {"name": "run_build", "arguments": {"argv": ["make"]}}},
                ],
            },
            {"role": "tool", "tool_name": "run_build", "content": "failed"},
            {
                "role": "assistant",
                "content": "List files.",
                "tool_calls": [
                    {"function": {"name": "list_files", "arguments": {"path": "."}}},
                ],
            },
            {"role": "tool", "tool_name": "list_files", "content": "files"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted, messages)

    def test_preserves_read_list_rounds_for_different_targets(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read the first file.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a.py"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "a"},
            {
                "role": "assistant",
                "content": "Read the second file.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "b.py"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "b"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted, messages)

    def test_preserves_different_read_span_ranges_for_same_file(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read first span.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_span",
                            "arguments": {"path": "a.py", "start_line": 1, "end_line": 20},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "read_span", "content": "span one"},
            {
                "role": "assistant",
                "content": "Read second span.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_span",
                            "arguments": {"path": "a.py", "start_line": 80, "end_line": 120},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "read_span", "content": "span two"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted, messages)

    def test_preserves_different_read_span_alias_ranges_for_same_file(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read first span.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_span",
                            "arguments": {"path": "a.py", "line_start": 1, "line_end": 20},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "read_span", "content": "span one"},
            {
                "role": "assistant",
                "content": "Read second span.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "read_span",
                            "arguments": {"path": "a.py", "line_start": 80, "line_end": 120},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "read_span", "content": "span two"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted, messages)

    def test_preserves_different_read_file_ranges_for_same_file(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read first chunk.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "file.read",
                            "arguments": {"path": "a.py", "line_start": 1, "line_end": 200},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "file.read", "content": "chunk one"},
            {
                "role": "assistant",
                "content": "Read second chunk.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "file.read",
                            "arguments": {"path": "a.py", "line_start": 201, "line_end": 400},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "file.read", "content": "chunk two"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted, messages)

    def test_filters_mixed_tool_call_message_by_call_id(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read and build.",
                "tool_calls": [
                    {"id": "call_read_old", "function": {"name": "file.read", "arguments": '{"path":"a.py"}'}},
                    {"id": "call_build", "function": {"name": "run_build", "arguments": '{"argv":["make"]}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_read_old", "content": "old read"},
            {"role": "tool", "tool_call_id": "call_build", "content": "build output"},
            {
                "role": "assistant",
                "content": "Read current file.",
                "tool_calls": [
                    {"id": "call_read_new", "function": {"name": "file.read", "arguments": '{"path":"a.py"}'}},
                ],
            },
            {"role": "tool", "tool_call_id": "call_read_new", "content": "new read"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2)

        self.assertEqual(compacted[2]["tool_calls"], [messages[2]["tool_calls"][1]])
        self.assertNotIn(messages[3], compacted)
        self.assertIn(messages[4], compacted)
        self.assertEqual(compacted[-2:], messages[-2:])


if __name__ == "__main__":
    unittest.main()
