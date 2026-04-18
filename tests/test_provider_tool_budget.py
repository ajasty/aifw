from __future__ import annotations

import json
import unittest

from backend.llm_backends.base import format_tool_error_result, tool_result_was_explicitly_rejected


class ProviderToolBudgetTests(unittest.TestCase):
    def test_rejection_detector_handles_raw_and_wrapped_messages(self) -> None:
        self.assertTrue(
            tool_result_was_explicitly_rejected(
                "Rejected repeated read_file call within the short-window controller cooldown."
            )
        )
        self.assertTrue(
            tool_result_was_explicitly_rejected(
                "Tool read_file failed: Rejected repeated read_file call within the short-window controller cooldown."
            )
        )
        self.assertTrue(
            tool_result_was_explicitly_rejected("Tool request rejected by executor operator.")
        )
        self.assertTrue(
            tool_result_was_explicitly_rejected(
                format_tool_error_result("read_file", "Rejected repeated read_file call.")
            )
        )
        self.assertFalse(tool_result_was_explicitly_rejected("Tool read_file failed: Path does not exist."))

    def test_tool_error_result_is_structured_json(self) -> None:
        payload = json.loads(format_tool_error_result("read_file", "Path does not exist."))

        self.assertEqual(payload["status"], "tool_failed")
        self.assertEqual(payload["tool"], "read_file")
        self.assertEqual(payload["error"]["message"], "Path does not exist.")

    def test_tool_error_result_marks_rejections(self) -> None:
        payload = json.loads(format_tool_error_result("read_file", "Rejected repeated read_file call."))

        self.assertEqual(payload["status"], "tool_rejected")
        self.assertEqual(payload["tool"], "read_file")

    def test_tool_error_result_preserves_structured_diagnostics(self) -> None:
        payload = json.loads(
            format_tool_error_result(
                "apply_patch",
                '{"status":"patch_failed","error":{"message":"no match"}}',
            )
        )

        self.assertEqual(payload["status"], "patch_failed")
        self.assertEqual(payload["tool"], "apply_patch")
        self.assertEqual(payload["error"]["message"], "no match")


if __name__ == "__main__":
    unittest.main()
