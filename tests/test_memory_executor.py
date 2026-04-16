from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from executors.memory_executor import MemoryExecutorToolRunner


def _chat_context(*, child_reads_parent: bool = True) -> dict[str, object]:
    return {
        "conversation_id": 56,
        "conversation_title": "mvls",
        "project_id": 12,
        "project_title": "Linux",
        "path": [
            {"id": 1, "node_type": "project", "title": "Linux"},
            {
                "id": 34,
                "node_type": "category",
                "title": "drivers",
                "can_read_parent_memories": True,
            },
            {
                "id": 35,
                "node_type": "category",
                "title": "hwmon",
                "can_read_parent_memories": child_reads_parent,
            },
            {"id": 56, "node_type": "conversation", "title": "mvls"},
        ],
    }


class MemoryExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)
        self.runner = MemoryExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )

    def tearDown(self) -> None:
        self.runner.close()
        self._temp_dir.cleanup()

    def test_memory_write_and_lookup_current_category(self) -> None:
        write_result = self.runner.execute(
            "write_memory",
            {
                "chat_context": _chat_context(),
                "summary": "Use mvls for hwmon testing",
                "facts": ["The device tree lives under drivers/hwmon."],
            },
        )

        lookup_result = self.runner.execute(
            "lookup_memory",
            {
                "chat_context": _chat_context(),
                "query": "hwmon testing",
                "limit": 5,
            },
        )

        self.assertTrue(write_result["written"])
        self.assertEqual(write_result["category"]["category_title"], "hwmon")
        self.assertEqual(len(lookup_result["memories"]), 1)
        self.assertEqual(lookup_result["memories"][0]["category_title"], "hwmon")

    def test_memory_write_can_target_parent_category(self) -> None:
        write_result = self.runner.execute(
            "write_memory",
            {
                "chat_context": _chat_context(),
                "summary": "Driver-wide convention",
                "facts": ["Use the shared helper for register dumps."],
                "scope": "parent_category",
            },
        )

        self.assertEqual(write_result["category"]["category_title"], "drivers")
        expected_dir = self.root / "project-12-linux" / "category-34-drivers" / "memories"
        self.assertTrue(expected_dir.is_dir())

    def test_memory_lookup_reads_parent_category_when_enabled(self) -> None:
        self.runner.execute(
            "write_memory",
            {
                "chat_context": _chat_context(),
                "summary": "Parent note",
                "facts": ["drivers parent memory"],
                "scope": "parent_category",
            },
        )

        lookup_result = self.runner.execute(
            "lookup_memory",
            {
                "chat_context": _chat_context(child_reads_parent=True),
                "query": "parent memory",
                "limit": 5,
            },
        )

        self.assertEqual(len(lookup_result["memories"]), 1)
        self.assertEqual(lookup_result["memories"][0]["category_title"], "drivers")

    def test_memory_lookup_stops_at_category_when_parent_reads_disabled(self) -> None:
        self.runner.execute(
            "write_memory",
            {
                "chat_context": _chat_context(),
                "summary": "Parent note",
                "facts": ["drivers parent memory"],
                "scope": "parent_category",
            },
        )

        lookup_result = self.runner.execute(
            "lookup_memory",
            {
                "chat_context": _chat_context(child_reads_parent=False),
                "query": "parent memory",
                "limit": 5,
            },
        )

        self.assertEqual(lookup_result["memories"], [])


if __name__ == "__main__":
    unittest.main()
