from __future__ import annotations

import unittest

from llm_backends.base import tool_result_was_explicitly_rejected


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
        self.assertFalse(tool_result_was_explicitly_rejected("Tool read_file failed: Path does not exist."))


if __name__ == "__main__":
    unittest.main()
