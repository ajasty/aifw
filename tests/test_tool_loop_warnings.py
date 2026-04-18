from __future__ import annotations

import unittest

from backend.llm_backends.tool_loop_warnings import ToolLoopTrace, ToolLoopWarningState, traces_from_function_tool_calls


class ToolLoopWarningTests(unittest.TestCase):
    def test_loop_warnings_are_disabled(self) -> None:
        state = ToolLoopWarningState(window_size=6, repeat_threshold=3)

        self.assertIsNone(
            state.observe(
                [
                    ToolLoopTrace(
                        name="read_span",
                        arguments={"path": "HTTPServer.hpp", "start_line": 1, "end_line": 40},
                        result_text="Tool read_span failed: Rejected reread.",
                    )
                ]
            )
        )
        self.assertIsNone(
            state.observe(
                [
                    ToolLoopTrace(
                        name="file.patch",
                        arguments={"path": "HTTPServer.hpp"},
                        result_text="Tool file.patch failed: Unable to match patch hunk.",
                    )
                ]
            )
        )

        for _ in range(8):
            self.assertIsNone(
                state.observe(
                    [
                        ToolLoopTrace(
                            name="search_code_lexical",
                            arguments={"path": "HTTPServer.hpp", "query": "void stop"},
                            result_text='{"matches":[]}',
                        )
                    ]
                )
            )

    def test_function_tool_call_traces_parse_json_arguments(self) -> None:
        traces = traces_from_function_tool_calls(
            [
                {
                    "function": {
                        "name": "file.read",
                        "arguments": '{"path":"README.md"}',
                    }
                }
            ],
            ["ok"],
        )

        self.assertEqual(traces, [ToolLoopTrace(name="file.read", arguments={"path": "README.md"}, result_text="ok")])


if __name__ == "__main__":
    unittest.main()
