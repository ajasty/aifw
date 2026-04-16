from __future__ import annotations

import json
import unittest

from llm_backends.tool_loop_compaction import compact_tool_loop_messages


class ToolLoopCompactionTests(unittest.TestCase):
    def test_dedupes_identical_rounds_and_keeps_latest_copy(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Looking for the file the first time.",
                "tool_calls": [
                    {"function": {"name": "file.find", "arguments": '{"query":"Index.hpp"}'}},
                ],
            },
            {"role": "tool", "tool_name": "file.find", "content": '{"matches":[{"path":"a"}]}'},
            {
                "role": "assistant",
                "content": "Now reading it.",
                "tool_calls": [
                    {"function": {"name": "read_span", "arguments": '{"path":"a","start_line":1,"end_line":10}'}},
                ],
            },
            {"role": "tool", "tool_name": "read_span", "content": "line one\nline two"},
            {
                "role": "assistant",
                "content": "Looking for the file again.",
                "tool_calls": [
                    {"function": {"name": "file.find", "arguments": '{"query":"Index.hpp"}'}},
                ],
            },
            {"role": "tool", "tool_name": "file.find", "content": '{"matches":[{"path":"a"}]}'},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        self.assertEqual(compacted[0:2], messages[0:2])
        self.assertEqual(len(compacted), 6)
        self.assertEqual(compacted[2]["tool_calls"][0]["function"]["name"], "read_span")
        self.assertEqual(compacted[4]["tool_calls"][0]["function"]["name"], "file.find")
        self.assertEqual(compacted[4]["content"], "Looking for the file again.")
        self.assertEqual(compacted[-1]["role"], "tool")
        self.assertEqual(compacted[-1]["content"], '{"matches":[{"path":"a"}]}')

    def test_distinct_rounds_are_preserved(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read the file.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": '{"path":"a"}'}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "old raw result"},
            {
                "role": "assistant",
                "content": "Search for another symbol.",
                "tool_calls": [
                    {"function": {"name": "symbol_lookup", "arguments": '{"name":"Index"}'}},
                ],
            },
            {"role": "tool", "tool_name": "symbol_lookup", "content": '{"symbols":[{"name":"Index"}]}'},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        self.assertEqual(compacted, messages)
    
    def test_dedupes_same_call_and_result_even_if_assistant_text_differs(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Try reading it.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "same result"},
            {
                "role": "assistant",
                "content": "Read it one more time.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "same result"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        self.assertEqual(len(compacted), 4)
        self.assertEqual(compacted[-2]["tool_calls"][0]["function"]["name"], "read_file")
        self.assertEqual(compacted[-2]["content"], "Read it one more time.")
        self.assertEqual(compacted[-1]["content"], "same result")

    def test_keeps_latest_large_tool_output_raw(self) -> None:
        large_content = "prefix\n" + ("A" * 1400) + "\nsuffix"
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read the file.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": large_content},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        self.assertEqual(len(compacted), 4)
        self.assertEqual(compacted[-1]["content"], large_content)

    def test_elides_large_tool_call_arguments_but_keeps_latest_tool_output_raw(self) -> None:
        large_content = "prefix\n" + ("A" * 1400) + "\nsuffix"
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Write the file.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "file.write",
                            "arguments": {"path": "a", "content": large_content},
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "file.write", "content": large_content},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        arguments = compacted[-2]["tool_calls"][0]["function"]["arguments"]
        self.assertIn("tool argument elided by orchestrator", arguments["content"])
        self.assertIn("sha256=", arguments["content"])
        self.assertLessEqual(len(arguments["content"]), 1005)
        self.assertEqual(compacted[-1]["content"], large_content)

    def test_elides_large_json_string_tool_call_arguments(self) -> None:
        large_content = "prefix\n" + ("A" * 1400) + "\nsuffix"
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Write the file.",
                "tool_calls": [
                    {
                        "function": {
                            "name": "file.write",
                            "arguments": json.dumps({"path": "a", "content": large_content}),
                        }
                    },
                ],
            },
            {"role": "tool", "tool_name": "file.write", "content": "ok"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        arguments = compacted[-2]["tool_calls"][0]["function"]["arguments"]
        self.assertIsInstance(arguments, str)
        self.assertIn("tool argument elided by orchestrator", arguments)
        self.assertIn("sha256=", arguments)
        self.assertLess(len(arguments), len(messages[-2]["tool_calls"][0]["function"]["arguments"]))

    def test_elides_large_tool_outputs_for_older_retained_rounds(self) -> None:
        large_content = "prefix\n" + ("A" * 1400) + "\nsuffix"
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
            {
                "role": "assistant",
                "content": "Read the older file.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": large_content},
            {
                "role": "assistant",
                "content": "Read a different file now.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "b"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": "small result"},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        self.assertEqual(len(compacted), 6)
        self.assertIn("tool output elided by orchestrator", compacted[3]["content"])
        self.assertLessEqual(len(compacted[3]["content"]), 1005)
        self.assertEqual(compacted[-1]["content"], "small result")

    def test_dedupes_large_tool_results_even_if_older_copy_is_already_elided(self) -> None:
        large_content = "prefix\n" + ("A" * 1400) + "\nsuffix"
        older_copy = compact_tool_loop_messages(
            [
                {"role": "system", "content": "Instructions"},
                {"role": "user", "content": "Help me"},
                {
                    "role": "assistant",
                    "content": "Read the file once.",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "a"}}},
                    ],
                },
                {"role": "tool", "tool_name": "read_file", "content": large_content},
            ],
            base_message_count=2,
            max_raw_rounds=1,
        )

        messages = older_copy + [
            {
                "role": "assistant",
                "content": "Read the file again.",
                "tool_calls": [
                    {"function": {"name": "read_file", "arguments": {"path": "a"}}},
                ],
            },
            {"role": "tool", "tool_name": "read_file", "content": large_content},
        ]

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)

        self.assertEqual(len(compacted), 4)
        self.assertEqual(compacted[-2]["content"], "Read the file again.")
        self.assertEqual(compacted[-1]["content"], large_content)

    def test_keeps_only_newest_fifty_tool_calls(self) -> None:
        messages = [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "Help me"},
        ]
        for index in range(55):
            messages.extend(
                [
                    {
                        "role": "assistant",
                        "content": f"Read file {index}.",
                        "tool_calls": [
                            {"function": {"name": "read_file", "arguments": {"path": f"{index}.py"}}},
                        ],
                    },
                    {"role": "tool", "tool_name": "read_file", "content": f"content {index}"},
                ]
            )

        compacted = compact_tool_loop_messages(messages, base_message_count=2, max_raw_rounds=1)
        tool_call_messages = [
            message
            for message in compacted
            if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list)
        ]

        self.assertEqual(len(tool_call_messages), 50)
        self.assertEqual(tool_call_messages[0]["tool_calls"][0]["function"]["arguments"]["path"], "5.py")
        self.assertEqual(tool_call_messages[-1]["tool_calls"][0]["function"]["arguments"]["path"], "54.py")
        self.assertEqual(len([message for message in compacted if message.get("role") == "tool"]), 50)


if __name__ == "__main__":
    unittest.main()
