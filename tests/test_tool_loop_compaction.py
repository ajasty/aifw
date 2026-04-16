from __future__ import annotations

import unittest

from llm_backends.tool_loop_compaction import compact_tool_loop_messages


class ToolLoopCompactionTests(unittest.TestCase):
    def test_compaction_is_disabled_and_preserves_messages(self) -> None:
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
            {"role": "tool", "tool_name": "read_file", "content": "A" * 2000},
            {
                "role": "assistant",
                "content": "Read the file again.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a.py"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "A" * 2000},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=0)

        self.assertEqual(compacted, messages)
        self.assertIsNot(compacted, messages)


if __name__ == "__main__":
    unittest.main()
