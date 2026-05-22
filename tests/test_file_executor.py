from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest

from executors.file_executor import (
    FileExecutorToolRunner,
    _is_allowed_build_command,
    _normalize_enabled_capabilities,
)


class FileExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)

    def tearDown(self) -> None:
        self._temp_dir.cleanup()

    def test_normalize_enabled_capabilities_supports_comma_separated_values(self) -> None:
        enabled = _normalize_enabled_capabilities(["git,build", "git"])

        self.assertEqual(enabled, {"git", "build"})

    def test_supported_tools_reflect_enabled_capabilities(self) -> None:
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
            enabled_capabilities={"git", "build"},
        )
        self.addCleanup(runner.close)

        tools = runner.supported_tools()

        self.assertIn("run_git", tools)
        self.assertIn("run_build", tools)
        self.assertIn("classify_file", tools)
        self.assertNotIn("git.exec", tools)
        self.assertNotIn("file.classify", tools)

    def test_build_exec_rejects_non_whitelisted_command(self) -> None:
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
            enabled_capabilities={"build"},
        )
        self.addCleanup(runner.close)

        with self.assertRaises(RuntimeError) as exc_info:
            runner.execute("run_build", {"argv": ["python3", "-V"]})

        self.assertIn("whitelisted build tools", str(exc_info.exception))

    def test_file_read_accepts_line_range_arguments(self) -> None:
        source_path = self.root / "demo.py"
        source_path.write_text("def demo():\n    return 1\n\nprint(demo())\n", encoding="utf-8")
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        result = runner.execute(
            "file.read",
            {
                "path": str(source_path),
                "line_start": 1,
                "line_end": 2,
            },
        )

        self.assertEqual(result["content"], "def demo():\n    return 1\n")
        self.assertEqual(result["line_start"], 1)
        self.assertEqual(result["line_end"], 2)

    def test_file_patch_reports_changed_ranges(self) -> None:
        source_path = self.root / "demo.txt"
        source_path.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        result = runner.execute(
            "file.patch",
            {
                "patch": (
                    "*** Begin Patch\n"
                    "*** Update File: demo.txt\n"
                    "@@\n"
                    "-alpha\n"
                    "+alpha updated\n"
                    "*** End Patch\n"
                )
            },
        )

        self.assertTrue(result["patched"])
        self.assertEqual(result["path"], str(source_path))
        changed_files = result["changed_files"]
        self.assertEqual(changed_files[0]["path"], str(source_path))
        changed_range = changed_files[0]["changed_ranges"][0]
        self.assertEqual(changed_range["old_start"], 1)
        self.assertEqual(changed_range["new_start"], 1)
        self.assertEqual(changed_range["removed_lines"], 1)
        self.assertEqual(changed_range["added_lines"], 1)
        self.assertIn("alpha updated", [line["text"] for line in changed_range["preview"]])

    def test_file_write_reports_changed_ranges_for_text(self) -> None:
        source_path = self.root / "demo.txt"
        source_path.write_text("old\n", encoding="utf-8")
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        result = runner.execute("write_file", {"path": str(source_path), "content": "new\n"})

        changed_range = result["changed_files"][0]["changed_ranges"][0]
        self.assertEqual(changed_range["change_type"], "replace")
        self.assertEqual(changed_range["old_start"], 1)
        self.assertEqual(changed_range["new_start"], 1)
        self.assertIn("new", [line["text"] for line in changed_range["preview"]])

    def test_gpt_file_tool_aliases_execute_canonical_operations(self) -> None:
        source_path = self.root / "demo.txt"
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        write_result = runner.execute("write_file", {"path": str(source_path), "content": "hello\n"})
        list_result = runner.execute("list_files", {"path": str(self.root)})

        self.assertEqual(write_result["path"], str(source_path))
        self.assertTrue(any(item["name"] == "demo.txt" for item in list_result["entries"]))

    def test_file_list_supports_sort_and_reversed(self) -> None:
        alpha_path = self.root / "alpha.txt"
        beta_path = self.root / "beta.txt"
        gamma_path = self.root / "gamma.txt"
        alpha_path.write_text("a", encoding="utf-8")
        beta_path.write_text("bbbb", encoding="utf-8")
        gamma_path.write_text("gg", encoding="utf-8")
        os.utime(alpha_path, (1_700_000_000, 1_700_000_000))
        os.utime(beta_path, (1_700_000_020, 1_700_000_020))
        os.utime(gamma_path, (1_700_000_010, 1_700_000_010))
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        alpha_result = runner.execute("list_files", {"path": str(self.root), "reversed": True})
        size_result = runner.execute("list_files", {"path": str(self.root), "sort": "size", "reversed": True})
        modified_result = runner.execute("list_files", {"path": str(self.root), "sort": "modified"})

        self.assertEqual([entry["name"] for entry in alpha_result["entries"]], ["gamma.txt", "beta.txt", "alpha.txt"])
        self.assertEqual([entry["name"] for entry in size_result["entries"]], ["beta.txt", "gamma.txt", "alpha.txt"])
        self.assertEqual(
            [entry["name"] for entry in modified_result["entries"]],
            ["alpha.txt", "gamma.txt", "beta.txt"],
        )

    def test_file_list_rejects_string_reversed(self) -> None:
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        with self.assertRaises(RuntimeError) as exc_info:
            runner.execute("list_files", {"path": str(self.root), "reversed": "true"})

        self.assertIn("reversed must be a boolean", str(exc_info.exception))

    def test_file_list_rejects_unknown_sort(self) -> None:
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        with self.assertRaises(RuntimeError) as exc_info:
            runner.execute("list_files", {"path": str(self.root), "sort": "random"})

        self.assertIn("sort must be one of", str(exc_info.exception))

    def test_file_patch_failure_includes_recovery_context(self) -> None:
        source_path = self.root / "demo.txt"
        source_path.write_text("alpha\nbeta\ngamma\n", encoding="utf-8")
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )
        self.addCleanup(runner.close)

        with self.assertRaises(RuntimeError) as exc_info:
            runner.execute(
                "file.patch",
                {
                    "patch": (
                        "*** Begin Patch\n"
                        "*** Update File: demo.txt\n"
                        "@@\n"
                        "-missing\n"
                        "+replacement\n"
                        "*** End Patch\n"
                    )
                },
            )

        message = str(exc_info.exception)
        diagnostic = json.loads(message)
        self.assertEqual(diagnostic["status"], "patch_failed")
        self.assertEqual(diagnostic["recovery"]["format"], "patch_failure_recovery_v1")
        self.assertEqual(diagnostic["recovery"]["targets"][0]["path"], str(source_path))
        self.assertEqual(diagnostic["recovery"]["targets"][0]["matching_anchors"], [])
        self.assertIn("current_file_start", diagnostic["recovery"]["targets"][0])

    def test_allowed_build_command_helper_accepts_known_wrappers(self) -> None:
        self.assertTrue(_is_allowed_build_command("./gradlew"))
        self.assertFalse(_is_allowed_build_command("../gradlew"))

    def test_git_exec_runs_when_git_is_available(self) -> None:
        if shutil.which("git") is None:
            self.skipTest("git is not installed")
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
            enabled_capabilities={"git"},
        )
        self.addCleanup(runner.close)

        result = runner.execute("run_git", {"argv": ["--version"]})

        self.assertEqual(result["returncode"], 0)
        self.assertIn("git version", result["stdout"])

    def test_build_exec_runs_make_version_when_make_is_available(self) -> None:
        if shutil.which("make") is None:
            self.skipTest("make is not installed")
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
            enabled_capabilities={"build"},
        )
        self.addCleanup(runner.close)

        result = runner.execute("run_build", {"argv": ["make", "--version"]})

        self.assertEqual(result["returncode"], 0)
        self.assertEqual(result["command"], "make")

    def test_file_list_suggests_repo_rooted_path_for_missing_absolute_path(self) -> None:
        repo_parent = self.root / "jsondb"
        repo_root = repo_parent / "jsondb"
        include_dir = repo_root / "include"
        include_dir.mkdir(parents=True)
        runner = FileExecutorToolRunner(
            roots=[str(repo_root)],
            unsafe_full_access=False,
            default_root=repo_root,
        )
        self.addCleanup(runner.close)

        wrong_path = repo_parent / "include"
        with self.assertRaises(RuntimeError) as exc_info:
            runner.execute("list_files", {"path": str(wrong_path)})

        self.assertIn(f"Did you mean: {include_dir}", str(exc_info.exception))


if __name__ == "__main__":
    unittest.main()
