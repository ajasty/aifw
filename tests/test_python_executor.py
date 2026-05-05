from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from executors.python_executor import PythonFileExecutorToolRunner


class PythonExecutorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self._temp_dir.name)
        self.runner = PythonFileExecutorToolRunner(
            roots=[str(self.root)],
            unsafe_full_access=False,
            default_root=self.root,
        )

    def tearDown(self) -> None:
        self.runner.close()
        self._temp_dir.cleanup()

    def test_loads_simple_module_and_calls_function(self) -> None:
        module_path = self.root / "tools.py"
        module_path.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

        load_result = self.runner.execute(
            "python_load_module",
            {
                "module_path": "tools.py",
                "alias": "tools_v1",
            },
        )
        call_result = self.runner.execute(
            "python_call",
            {
                "alias": "tools_v1",
                "function": "add",
                "args": [2, 3],
            },
        )

        self.assertTrue(load_result["loaded"])
        self.assertEqual(load_result["alias"], "tools_v1")
        self.assertIn("add", load_result["functions"])
        self.assertEqual(call_result, {"ok": True, "result": 5, "result_type": "int"})

    def test_loads_same_filename_under_different_aliases(self) -> None:
        first_path = self.root / "one" / "tools.py"
        second_path = self.root / "two" / "tools.py"
        first_path.parent.mkdir()
        second_path.parent.mkdir()
        first_path.write_text("def name():\n    return 'one'\n", encoding="utf-8")
        second_path.write_text("def name():\n    return 'two'\n", encoding="utf-8")

        self.runner.execute("python.load_module", {"module_path": "one/tools.py", "alias": "one_tools"})
        self.runner.execute("python.load_module", {"module_path": "two/tools.py", "alias": "two_tools"})

        self.assertEqual(
            self.runner.execute("python.call", {"alias": "one_tools", "function": "name"})["result"],
            "one",
        )
        self.assertEqual(
            self.runner.execute("python.call", {"alias": "two_tools", "function": "name"})["result"],
            "two",
        )

    def test_changed_module_can_coexist_under_new_alias(self) -> None:
        module_path = self.root / "versioned.py"
        module_path.write_text("def version():\n    return 1\n", encoding="utf-8")

        self.runner.execute("python_load_module", {"module_path": "versioned.py", "alias": "version_v1"})
        module_path.write_text("def version():\n    return 2\n", encoding="utf-8")
        self.runner.execute("python_load_module", {"module_path": "versioned.py", "alias": "version_v2"})

        self.assertEqual(
            self.runner.execute("python_call", {"alias": "version_v1", "function": "version"})["result"],
            1,
        )
        self.assertEqual(
            self.runner.execute("python_call", {"alias": "version_v2", "function": "version"})["result"],
            2,
        )

    def test_loads_basic_package_with_relative_import(self) -> None:
        package_dir = self.root / "package_tools"
        package_dir.mkdir()
        (package_dir / "__init__.py").write_text(
            "from .helper import value\n\n"
            "def get_value():\n"
            "    return value()\n",
            encoding="utf-8",
        )
        (package_dir / "helper.py").write_text("def value():\n    return 'package'\n", encoding="utf-8")

        self.runner.execute(
            "python_load_module",
            {
                "module_path": "package_tools",
                "alias": "package_tools",
                "is_package": True,
            },
        )
        result = self.runner.execute("python_call", {"alias": "package_tools", "function": "get_value"})

        self.assertEqual(result["result"], "package")

    def test_list_packages_reports_registered_names_and_versions(self) -> None:
        versioned_path = self.root / "versioned_tools.py"
        plain_path = self.root / "plain_tools.py"
        versioned_path.write_text("__version__ = '1.2.3'\n\ndef ping():\n    return 'pong'\n", encoding="utf-8")
        plain_path.write_text("def ping():\n    return 'plain'\n", encoding="utf-8")
        self.runner.execute(
            "python_load_module",
            {
                "module_path": "versioned_tools.py",
                "alias": "import_as_versioned",
            },
        )
        self.runner.execute(
            "python_load_module",
            {
                "module_path": "plain_tools.py",
                "alias": "import_as_plain",
            },
        )

        result = self.runner.execute("python_list_packages", {})
        packages = {item["registered_name"]: item for item in result["packages"]}

        self.assertEqual(packages["import_as_versioned"]["name"], "versioned_tools")
        self.assertEqual(packages["import_as_versioned"]["version"], "1.2.3")
        self.assertEqual(packages["import_as_versioned"]["module_path"], str(versioned_path))
        self.assertFalse(packages["import_as_versioned"]["is_package"])
        self.assertEqual(packages["import_as_plain"]["name"], "plain_tools")
        self.assertIsNone(packages["import_as_plain"]["version"])

    def test_package_add_requires_running_inside_virtualenv(self) -> None:
        with patch("executors.python_executor._is_virtualenv", return_value=False), patch(
            "executors.python_executor.subprocess.run"
        ) as run:
            result = self.runner.execute("python_package_add", {"packages": ["example-package==1.0"]})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "VirtualenvRequired")
        run.assert_not_called()

    def test_package_add_runs_current_interpreter_pip(self) -> None:
        completed = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout="installed\n",
            stderr="",
        )
        with patch("executors.python_executor._is_virtualenv", return_value=True), patch(
            "executors.python_executor.subprocess.run",
            return_value=completed,
        ) as run:
            result = self.runner.execute(
                "python_package_add",
                {
                    "packages": ["example-package==1.0"],
                    "upgrade": True,
                    "timeout_seconds": 123,
                },
            )

        argv = run.call_args.args[0]
        self.assertEqual(argv[:4], [result["python_executable"], "-m", "pip", "install"])
        self.assertIn("--upgrade", argv)
        self.assertIn("example-package==1.0", argv)
        self.assertEqual(run.call_args.kwargs["cwd"], str(self.root))
        self.assertEqual(run.call_args.kwargs["timeout"], 123)
        self.assertTrue(result["ok"])
        self.assertTrue(result["restart_recommended"])
        self.assertEqual(result["stdout"], "installed\n")

    def test_package_add_resolves_local_package_paths_inside_workspace(self) -> None:
        package_dir = self.root / "local_pkg"
        package_dir.mkdir()
        completed = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
        with patch("executors.python_executor._is_virtualenv", return_value=True), patch(
            "executors.python_executor.subprocess.run",
            return_value=completed,
        ) as run:
            result = self.runner.execute("python_package_add", {"packages": ["./local_pkg"]})

        self.assertTrue(result["ok"])
        self.assertIn(str(package_dir), run.call_args.args[0])

    def test_package_add_rejects_raw_pip_options(self) -> None:
        with patch("executors.python_executor._is_virtualenv", return_value=True), patch(
            "executors.python_executor.subprocess.run"
        ) as run:
            result = self.runner.execute("python_package_add", {"packages": ["--target=/tmp/out"]})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "InvalidArguments")
        run.assert_not_called()

    def test_rejects_module_outside_allowed_workspace(self) -> None:
        with tempfile.TemporaryDirectory() as outside_dir:
            outside_path = Path(outside_dir) / "outside.py"
            outside_path.write_text("def nope():\n    return True\n", encoding="utf-8")

            with self.assertRaises(RuntimeError) as exc_info:
                self.runner.execute(
                    "python_load_module",
                    {
                        "module_path": str(outside_path),
                        "alias": "outside",
                    },
                )

        self.assertIn("outside the allowed roots", str(exc_info.exception))

    def test_function_exception_returns_structured_error(self) -> None:
        module_path = self.root / "broken.py"
        module_path.write_text("def boom():\n    raise ValueError('bad input')\n", encoding="utf-8")
        self.runner.execute("python_load_module", {"module_path": "broken.py", "alias": "broken"})

        result = self.runner.execute("python_call", {"alias": "broken", "function": "boom"})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "ValueError")
        self.assertIn("bad input", result["error"]["message"])
        self.assertIn("Traceback", result["error"]["traceback"])

    def test_non_json_result_returns_structured_serialization_error(self) -> None:
        module_path = self.root / "objects.py"
        module_path.write_text("def make_object():\n    return object()\n", encoding="utf-8")
        self.runner.execute("python_load_module", {"module_path": "objects.py", "alias": "objects"})

        result = self.runner.execute("python_call", {"alias": "objects", "function": "make_object"})

        self.assertFalse(result["ok"])
        self.assertEqual(result["error"]["type"], "SerializationError")
        self.assertEqual(result["error"]["result_type"], "object")
        self.assertIn("object", result["error"]["repr"])

    def test_inherited_file_read_write_still_work(self) -> None:
        write_result = self.runner.execute("write_file", {"path": "notes/demo.txt", "content": "hello\n"})
        read_result = self.runner.execute("read_text_file", {"path": "notes/demo.txt"})

        self.assertEqual(Path(write_result["path"]), self.root / "notes" / "demo.txt")
        self.assertEqual(read_result["content"], "hello\n")

    def test_pass_context_allows_scoped_file_helpers(self) -> None:
        module_path = self.root / "writer.py"
        module_path.write_text(
            "def write_note(ctx, path, text):\n"
            "    ctx.write_file(path, text)\n"
            "    return {'written': path, 'content': ctx.read_file(path)}\n",
            encoding="utf-8",
        )
        self.runner.execute("python_load_module", {"module_path": "writer.py", "alias": "writer"})

        result = self.runner.execute(
            "python_call",
            {
                "alias": "writer",
                "function": "write_note",
                "pass_context": True,
                "args": ["notes/from_python.txt", "from python\n"],
            },
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["result"], {"written": "notes/from_python.txt", "content": "from python\n"})

    def test_retire_worker_marks_runner_and_refuses_new_calls(self) -> None:
        result = self.runner.execute("python_retire_worker", {})

        self.assertTrue(result["ok"])
        self.assertTrue(result["retiring"])
        self.assertTrue(self.runner.should_stop())
        with self.assertRaises(RuntimeError):
            self.runner.execute("python_call", {"alias": "missing", "function": "noop"})

    def test_restart_worker_marks_runner_for_stop(self) -> None:
        module_path = self.root / "tools.py"
        module_path.write_text("def ping():\n    return 'pong'\n", encoding="utf-8")
        self.runner.execute("python_load_module", {"module_path": "tools.py", "alias": "tools"})

        result = self.runner.execute("python_restart_worker", {})

        self.assertTrue(result["ok"])
        self.assertTrue(result["restart_requested"])
        self.assertEqual(result["loaded_aliases"], ["tools"])
        self.assertTrue(self.runner.should_stop())


if __name__ == "__main__":
    unittest.main()
