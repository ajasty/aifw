from __future__ import annotations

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

        self.assertIn("git.exec", tools)
        self.assertIn("build.exec", tools)
        self.assertIn("file.classify", tools)

    def test_build_exec_rejects_non_whitelisted_command(self) -> None:
        runner = FileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
            enabled_capabilities={"build"},
        )
        self.addCleanup(runner.close)

        with self.assertRaises(RuntimeError) as exc_info:
            runner.execute("build.exec", {"argv": ["python3", "-V"]})

        self.assertIn("whitelisted build tools", str(exc_info.exception))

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

        result = runner.execute("git.exec", {"argv": ["--version"]})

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

        result = runner.execute("build.exec", {"argv": ["make", "--version"]})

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
            runner.execute("file.list", {"path": str(wrong_path)})

        self.assertIn(f"Did you mean: {include_dir}", str(exc_info.exception))


if __name__ == "__main__":
    unittest.main()
