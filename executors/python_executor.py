from __future__ import annotations

import argparse
from dataclasses import dataclass
import importlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import time
import traceback
from types import ModuleType
from typing import Any, Callable

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from executors.file_executor import FileExecutorApp, FileExecutorToolRunner
from executors.tool_support import GPT_EXECUTOR_TOOL_ALIASES, canonical_executor_tool_name


_ALIAS_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
_PYTHON_TOOL_NAMES = frozenset(
    {
        "python.load_module",
        "python.list_packages",
        "python.package_add",
        "python.call",
        "python.restart_worker",
        "python.retire_worker",
    }
)


@dataclass(slots=True)
class LoadedModule:
    alias: str
    internal_name: str
    path: Path
    module: ModuleType
    loaded_at: float
    is_package: bool


class PythonExecutionContext:
    """Narrow helper object for opt-in file access from loaded Python functions."""

    __slots__ = ("_list_files", "_read_file", "_write_file")

    def __init__(
        self,
        *,
        read_file: Callable[[str], str],
        write_file: Callable[[str, str], dict[str, Any]],
        list_files: Callable[[str], dict[str, Any]],
    ) -> None:
        self._read_file = read_file
        self._write_file = write_file
        self._list_files = list_files

    def read_file(self, path: str) -> str:
        return self._read_file(path)

    def write_file(self, path: str, data: str) -> dict[str, Any]:
        return self._write_file(path, data)

    def list_files(self, path: str) -> dict[str, Any]:
        return self._list_files(path)


class PythonFileExecutorToolRunner(FileExecutorToolRunner):
    """File executor plus per-worker Python module loading and function dispatch."""

    def __init__(
        self,
        *,
        roots: list[str],
        unsafe_full_access: bool,
        default_root: Path | None,
        enabled_capabilities: set[str] | None = None,
    ) -> None:
        super().__init__(
            roots=roots,
            unsafe_full_access=unsafe_full_access,
            default_root=default_root,
            enabled_capabilities=enabled_capabilities,
        )
        self.loaded_modules: dict[str, LoadedModule] = {}
        self._module_counter = 0
        self._retiring = False

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        tool_name = canonical_executor_tool_name(tool_name)
        if tool_name in _PYTHON_TOOL_NAMES:
            if tool_name == "python.retire_worker":
                return self._retire_worker()
            if tool_name == "python.restart_worker":
                return self._restart_worker()
            if self._retiring:
                raise RuntimeError("Python executor worker is retiring and is refusing new work.")
            if tool_name == "python.load_module":
                return self._load_module(arguments)
            if tool_name == "python.list_packages":
                return self._list_packages()
            if tool_name == "python.package_add":
                return self._package_add(arguments)
            if tool_name == "python.call":
                return self._call_loaded_function(arguments)
        if self._retiring:
            raise RuntimeError("Python executor worker is retiring and is refusing new work.")
        return super().execute(tool_name, arguments, request_context=request_context)

    def supported_tools(self) -> list[str]:
        tools = super().supported_tools()
        tools.extend(GPT_EXECUTOR_TOOL_ALIASES[name] for name in sorted(_PYTHON_TOOL_NAMES))
        return tools

    def should_stop(self) -> bool:
        return self._retiring

    def _load_module(self, arguments: dict[str, Any]) -> dict[str, Any]:
        alias = _require_alias(arguments.get("alias"))
        if alias in self.loaded_modules:
            raise RuntimeError(
                f"Python module alias '{alias}' is already loaded. "
                "Use a new alias or retire this worker to unload modules."
            )
        module_path, is_package = self._resolve_python_module_path(
            arguments.get("module_path"),
            is_package=bool(arguments.get("is_package", False)),
        )
        internal_name = self._next_internal_module_name(alias)
        module = self._exec_module_from_path(
            internal_name=internal_name,
            path=module_path,
            is_package=is_package,
        )
        loaded = LoadedModule(
            alias=alias,
            internal_name=internal_name,
            path=module_path,
            module=module,
            loaded_at=time.time(),
            is_package=is_package,
        )
        self.loaded_modules[alias] = loaded
        return {
            "alias": alias,
            "internal_name": internal_name,
            "module_path": str(module_path),
            "loaded": True,
            "is_package": is_package,
            "loaded_at": loaded.loaded_at,
            "functions": _public_callable_names(module),
        }

    def _list_packages(self) -> dict[str, Any]:
        return {
            "packages": [
                {
                    "name": _module_package_name(loaded),
                    "registered_name": loaded.alias,
                    "version": _module_version(loaded.module),
                    "module_path": str(loaded.path),
                    "is_package": loaded.is_package,
                }
                for loaded in sorted(self.loaded_modules.values(), key=lambda item: item.alias)
            ]
        }

    def _package_add(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not _is_virtualenv():
            result = _failure_result(
                "VirtualenvRequired",
                "python.package_add requires the executor to be running from a virtualenv. "
                "Start it with the venv's Python, for example .venv/bin/python executors/python_executor.py.",
            )
            result["python_executable"] = sys.executable
            result["venv"] = _venv_metadata()
            return result
        try:
            packages = self._normalize_package_specs(arguments)
            timeout_seconds = _coerce_timeout(arguments.get("timeout_seconds"), default=600)
        except RuntimeError as exc:
            return _failure_result("InvalidArguments", str(exc))
        argv = [sys.executable, "-m", "pip", "install"]
        if bool(arguments.get("upgrade", False)):
            argv.append("--upgrade")
        argv.extend(packages)
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                cwd=str(self.default_root()),
                check=False,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            return {
                "ok": False,
                "packages": packages,
                "argv": argv,
                "python_executable": sys.executable,
                "venv": _venv_metadata(),
                "returncode": None,
                "stdout": _decode_process_text(exc.stdout),
                "stderr": _decode_process_text(exc.stderr),
                "timed_out": True,
                "timeout_seconds": timeout_seconds,
                "restart_recommended": True,
            }
        importlib.invalidate_caches()
        return {
            "ok": completed.returncode == 0,
            "packages": packages,
            "argv": argv,
            "python_executable": sys.executable,
            "venv": _venv_metadata(),
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "timed_out": False,
            "timeout_seconds": timeout_seconds,
            "restart_recommended": completed.returncode == 0,
        }

    def _normalize_package_specs(self, arguments: dict[str, Any]) -> list[str]:
        raw_packages = arguments.get("packages")
        if raw_packages is None and "package" in arguments:
            raw_packages = [arguments.get("package")]
        if isinstance(raw_packages, str):
            raw_packages = [raw_packages]
        if not isinstance(raw_packages, list):
            raise RuntimeError("python.package_add requires packages as a non-empty list of package specs.")
        packages: list[str] = []
        for item in raw_packages:
            spec = str(item or "").strip()
            if not spec:
                continue
            if spec.startswith("-"):
                raise RuntimeError("python.package_add does not accept raw pip option specs.")
            if "file:" in spec.lower():
                raise RuntimeError("python.package_add does not accept file: URLs; pass a workspace path instead.")
            if _looks_like_local_package_path(spec):
                packages.append(str(self._resolve_existing_path(spec, label="Package path")))
                continue
            packages.append(spec)
        if not packages:
            raise RuntimeError("python.package_add requires at least one package spec.")
        return packages

    def _resolve_python_module_path(self, raw_path: object, *, is_package: bool) -> tuple[Path, bool]:
        path = self._resolve_existing_path(raw_path, label="Module path")
        if is_package:
            if path.is_dir():
                path = path / "__init__.py"
            if path.name != "__init__.py":
                raise RuntimeError("Package module_path must be a package directory or an __init__.py file.")
            if not path.exists() or not path.is_file():
                raise RuntimeError(f"Package __init__.py does not exist: {path}")
            return path, True
        if path.is_dir():
            init_path = path / "__init__.py"
            if init_path.exists():
                raise RuntimeError("Directory module_path requires is_package=true.")
            raise RuntimeError(f"Module path is a directory, not a Python file: {path}")
        if path.suffix != ".py":
            raise RuntimeError(f"Python module path must end with .py: {path}")
        return path, False

    def _exec_module_from_path(self, *, internal_name: str, path: Path, is_package: bool) -> ModuleType:
        importlib.invalidate_caches()
        search_locations = [str(path.parent)] if is_package else None
        spec = importlib.util.spec_from_file_location(
            internal_name,
            str(path),
            submodule_search_locations=search_locations,
        )
        if spec is None:
            raise RuntimeError(f"Could not create an import spec for Python module: {path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules[internal_name] = module
        try:
            source = path.read_bytes()
            code = compile(source, str(path), "exec")
            exec(code, module.__dict__)
        except Exception:
            _discard_internal_modules(internal_name)
            raise
        return module

    def _call_loaded_function(self, arguments: dict[str, Any]) -> dict[str, Any]:
        alias = str(arguments.get("alias") or "").strip()
        function_name = str(arguments.get("function") or "").strip()
        args = arguments.get("args", [])
        kwargs = arguments.get("kwargs", {})
        pass_context = bool(arguments.get("pass_context", False))
        if not alias:
            return _failure_result("InvalidArguments", "python.call requires an alias.")
        loaded = self.loaded_modules.get(alias)
        if loaded is None:
            return _failure_result("ModuleNotLoaded", f"No Python module is loaded for alias '{alias}'.")
        if not function_name:
            return _failure_result("InvalidArguments", "python.call requires a function name.")
        if function_name.startswith("_"):
            return _failure_result("PrivateFunctionRejected", f"Refusing to call private function '{function_name}'.")
        if not isinstance(args, list):
            return _failure_result("InvalidArguments", "python.call args must be a list.")
        if not isinstance(kwargs, dict):
            return _failure_result("InvalidArguments", "python.call kwargs must be an object.")
        fn = getattr(loaded.module, function_name, None)
        if not callable(fn):
            return _failure_result(
                "FunctionNotFound",
                f"Loaded module alias '{alias}' has no public callable '{function_name}'.",
            )
        try:
            if pass_context:
                result = fn(self._make_context(), *args, **kwargs)
            else:
                result = fn(*args, **kwargs)
        except Exception as exc:
            return _exception_result(exc)
        return _json_result(result)

    def _make_context(self) -> PythonExecutionContext:
        return PythonExecutionContext(
            read_file=lambda path: str(self._read_file({"path": path}).get("content") or ""),
            write_file=lambda path, data: self._write_file({"path": path, "content": data}),
            list_files=lambda path: self._list_path({"path": path}),
        )

    def _retire_worker(self) -> dict[str, Any]:
        self._retiring = True
        return {
            "ok": True,
            "retiring": True,
            "loaded_aliases": sorted(self.loaded_modules),
            "message": "Worker marked retiring; process restart is the module unload mechanism.",
        }

    def _restart_worker(self) -> dict[str, Any]:
        self._retiring = True
        return {
            "ok": True,
            "restart_requested": True,
            "loaded_aliases": sorted(self.loaded_modules),
            "message": "Worker marked for restart; supervisor should respawn after this process exits.",
        }

    def _next_internal_module_name(self, alias: str) -> str:
        self._module_counter += 1
        slug = re.sub(r"[^A-Za-z0-9_]+", "_", alias).strip("_") or "module"
        # import-as is a registry convenience, not a security boundary. The raw
        # user alias is intentionally not inserted into sys.modules.
        return f"_aifw_user_python_{slug}_{self._module_counter}"


class PythonExecutorApp(FileExecutorApp):
    description = "Headless Python-capable file executor client for remote tool requests"

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> PythonFileExecutorToolRunner:
        return PythonFileExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
            enabled_capabilities=set(getattr(args, "enabled_capabilities", [])),
        )

    def startup(self, *, args: argparse.Namespace, runner: PythonFileExecutorToolRunner) -> None:
        super().startup(args=args, runner=runner)
        print(
            "Warning: python_executor.py loads workspace Python code into this worker process. "
            "Use one worker process per user; retire the worker to unload modules.",
            flush=True,
        )
        if _is_virtualenv():
            print(f"Python package installs target virtualenv: {sys.prefix}", flush=True)
        else:
            print(
                "Warning: python_package_add is disabled because this executor is not running inside a virtualenv.",
                flush=True,
            )


def _require_alias(raw_alias: object) -> str:
    alias = str(raw_alias or "").strip()
    if not alias:
        raise RuntimeError("python.load_module requires an alias.")
    if not _ALIAS_RE.match(alias):
        raise RuntimeError(
            "Python module alias must start with a letter and contain only letters, digits, and underscores."
        )
    return alias


def _public_callable_names(module: ModuleType) -> list[str]:
    return sorted(
        name
        for name, value in vars(module).items()
        if not name.startswith("_") and callable(value)
    )


def _module_package_name(loaded: LoadedModule) -> str:
    if loaded.is_package and loaded.path.name == "__init__.py":
        return loaded.path.parent.name
    return loaded.path.stem


def _module_version(module: ModuleType) -> str | None:
    version = getattr(module, "__version__", None)
    if version is None:
        return None
    return str(version)


def _is_virtualenv() -> bool:
    return bool(
        getattr(sys, "real_prefix", None)
        or sys.prefix != getattr(sys, "base_prefix", sys.prefix)
    )


def _venv_metadata() -> dict[str, Any]:
    return {
        "active": _is_virtualenv(),
        "prefix": sys.prefix,
        "base_prefix": getattr(sys, "base_prefix", sys.prefix),
    }


def _looks_like_local_package_path(spec: str) -> bool:
    if "://" in spec:
        return False
    return (
        spec.startswith((".", "/", "~"))
        or "/" in spec
        or "\\" in spec
    )


def _coerce_timeout(raw_value: object, *, default: int) -> int:
    try:
        resolved = int(raw_value)
    except (TypeError, ValueError):
        return default
    return max(1, min(resolved, 3600))


def _decode_process_text(raw_value: str | bytes | None) -> str:
    if raw_value is None:
        return ""
    if isinstance(raw_value, str):
        return raw_value
    return raw_value.decode("utf-8", errors="replace")


def _json_result(result: Any) -> dict[str, Any]:
    result_type = type(result).__name__
    try:
        normalized = json.loads(json.dumps(result, allow_nan=False))
    except (TypeError, ValueError) as exc:
        return _failure_result(
            "SerializationError",
            f"Function returned a non-JSON-serializable result of type {result_type}.",
            result_type=result_type,
            repr_text=repr(result),
            traceback_text="".join(traceback.format_exception_only(type(exc), exc)).strip(),
        )
    return {
        "ok": True,
        "result": normalized,
        "result_type": result_type,
    }


def _exception_result(exc: BaseException) -> dict[str, Any]:
    return _failure_result(
        type(exc).__name__,
        str(exc),
        traceback_text=traceback.format_exc(),
    )


def _failure_result(
    error_type: str,
    message: str,
    *,
    result_type: str | None = None,
    repr_text: str | None = None,
    traceback_text: str | None = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {
        "type": error_type,
        "message": message,
    }
    if traceback_text:
        error["traceback"] = traceback_text
    if result_type is not None:
        error["result_type"] = result_type
    if repr_text is not None:
        error["repr"] = repr_text
    return {
        "ok": False,
        "error": error,
    }


def _discard_internal_modules(internal_name: str) -> None:
    prefix = f"{internal_name}."
    for name in list(sys.modules):
        if name == internal_name or name.startswith(prefix):
            sys.modules.pop(name, None)


ExecutorToolRunner = PythonFileExecutorToolRunner
PythonExecutor = PythonFileExecutorToolRunner


def main(argv: list[str] | None = None) -> int:
    return PythonExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
