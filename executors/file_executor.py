from __future__ import annotations

import argparse
from pathlib import Path
import shutil
import sys
import time
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from executors.executor import BaseExecutorApp, BaseExecutorToolRunner
from executors.repo_memory.controller_policy import RepoMemoryControllerPolicy
from executors.repo_memory.tools import REPO_MEMORY_TOOL_NAMES, RepositoryMemoryToolbox
from executors.tool_support import canonical_executor_tool_name


_ENABLEABLE_CAPABILITIES = frozenset({"git", "build"})
_ALLOWED_BUILD_COMMAND_NAMES = frozenset(
    {
        "make",
        "cmake",
        "ctest",
        "ninja",
        "meson",
        "mvn",
        "mvnw",
        "gradle",
        "gradlew",
        "bazel",
        "bazelisk",
        "pants",
        "pantsd",
    }
)
_ALLOWED_BUILD_COMMAND_PATHS = frozenset(
    {
        "./mvnw",
        "./gradlew",
        "./bazelisk",
        "./pants",
    }
)


class FileExecutorToolRunner(BaseExecutorToolRunner):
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
        )
        self._enabled_capabilities = frozenset(enabled_capabilities or set())
        repo_roots = self.allowed_roots()
        if not repo_roots and default_root is not None:
            repo_roots = [default_root.expanduser().resolve(strict=False)]
        self._repo_roots = list(dict.fromkeys(repo_roots))
        self._repo_memory = RepositoryMemoryToolbox(
            roots=self._repo_roots,
            resolve_path=self._resolve_path,
        )
        self._repo_memory_tools = set(REPO_MEMORY_TOOL_NAMES)
        self._repo_policy = RepoMemoryControllerPolicy()

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        tool_name = canonical_executor_tool_name(tool_name)
        if tool_name in self._repo_memory_tools:
            return self._execute_repo_memory_tool(tool_name, arguments, request_context=request_context)
        if tool_name == "file.read":
            return self._read_file(arguments)
        if tool_name == "file.write":
            return self._write_file(arguments)
        if tool_name == "file.mkdir":
            return self._mkdir_path(arguments)
        if tool_name == "file.move":
            return self._move_path(arguments)
        if tool_name == "file.patch":
            return self._patch_file(arguments)
        if tool_name == "file.list":
            return self._list_path(arguments)
        if tool_name == "file.find":
            return self._find_files(arguments)
        if tool_name == "file.stat":
            return self._stat_path(arguments)
        if tool_name == "file.classify":
            return self._classify_path(arguments)
        if tool_name == "file.search_text":
            return self._search_text(arguments)
        if tool_name == "git.exec":
            return self._git_exec(arguments)
        if tool_name == "build.exec":
            return self._build_exec(arguments)
        if tool_name == "shell.exec":
            return self._shell_exec(arguments)
        raise RuntimeError(f"Unsupported tool: {tool_name}")

    def supported_tools(self) -> list[str]:
        tools = [
            "write_file",
            "create_directory",
            "move_file",
            "apply_patch",
            "list_files",
            "find_files",
            "stat_file",
            "classify_file",
            "search_text",
        ]
        if "git" in self._enabled_capabilities:
            tools.append("run_git")
        if "build" in self._enabled_capabilities:
            tools.append("run_build")
        tools.extend(REPO_MEMORY_TOOL_NAMES)
        if self._unsafe_full_access:
            tools.append("exec_command")
        return tools

    def enabled_capabilities(self) -> list[str]:
        return sorted(self._enabled_capabilities)

    def close(self) -> None:
        self._repo_memory.close()

    def repo_roots(self) -> list[Path]:
        return list(self._repo_roots)

    def index_repo_roots(self) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for root in self._repo_roots:
            if not root.exists() or not root.is_dir():
                results.append(
                    {
                        "root": str(root),
                        "indexed": False,
                        "reason": "missing_directory",
                    }
                )
                continue
            results.append(self._repo_memory.execute("reindex_repo", {"root": str(root)}))
        return results

    def _execute_repo_memory_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        normalized_arguments = self._normalize_repo_memory_arguments(arguments)
        scope_id = self._repo_policy_scope_id(request_context)
        if tool_name in {"read_file", "read_span", "get_file_hash", "reindex_file"}:
            normalized_arguments["path"] = str(
                self._resolve_existing_path(
                    arguments.get("path"),
                    label="Path",
                )
            )
        if tool_name == "reindex_repo":
            normalized_arguments["root"] = str(
                self._resolve_existing_path(
                    arguments.get("root"),
                    label="Repository root",
                )
            )
        current_file_hash = None
        if tool_name in {"read_file", "read_span"}:
            path_text = str(normalized_arguments.get("path") or "").strip()
            if path_text:
                current_file_hash = self._repo_memory.peek_file_hash(Path(path_text))
        self._repo_policy.before_call(
            tool_name,
            normalized_arguments,
            current_file_hash=current_file_hash,
            scope_id=scope_id,
        )
        result = self._repo_memory.execute(tool_name, normalized_arguments)
        self._repo_policy.record_result(tool_name, normalized_arguments, result, scope_id=scope_id)
        return result

    def _repo_policy_scope_id(self, request_context: dict[str, Any] | None) -> str | None:
        if not isinstance(request_context, dict):
            return None
        assistant_message_id = _coerce_optional_int(request_context.get("assistant_message_id"))
        if assistant_message_id is not None:
            return f"assistant:{assistant_message_id}"
        tool_request_id = _coerce_optional_int(request_context.get("id"))
        if tool_request_id is not None:
            return f"tool_request:{tool_request_id}"
        return None

    def _normalize_repo_memory_arguments(self, arguments: dict[str, Any]) -> dict[str, Any]:
        normalized = dict(arguments)
        if "path" in normalized:
            normalized["path"] = str(self._resolve_path(normalized.get("path")))
        if "root" in normalized:
            normalized["root"] = str(self._resolve_path(normalized.get("root")))
        note = normalized.get("note")
        if isinstance(note, dict) and note.get("path"):
            updated_note = dict(note)
            updated_note["path"] = str(self._resolve_path(updated_note.get("path")))
            normalized["note"] = updated_note
        return normalized

    def _git_exec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._require_enabled_capability("git", tool_name="run_git")
        argv = _coerce_argv(arguments.get("argv"))
        if not argv:
            raise RuntimeError("run_git requires a non-empty argv list such as ['status', '--short'].")
        cwd = self._resolve_optional_path(arguments.get("cwd")) or self.default_root()
        timeout_seconds = _coerce_timeout(arguments.get("timeout_seconds"), default=120)
        result = self._run_argv_command(["git", *argv], cwd=cwd, timeout_seconds=timeout_seconds)
        result["tool"] = "run_git"
        result["command"] = "git"
        return result

    def _build_exec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._require_enabled_capability("build", tool_name="run_build")
        argv = _coerce_argv(arguments.get("argv"))
        if not argv:
            raise RuntimeError(
                "run_build requires a non-empty argv list such as ['make', 'test'] or ['./gradlew', 'build']."
            )
        command = argv[0]
        if not _is_allowed_build_command(command):
            allowed = ", ".join(sorted(_ALLOWED_BUILD_COMMAND_NAMES))
            raise RuntimeError(
                f"run_build only allows whitelisted build tools. Unsupported command '{command}'. "
                f"Allowed commands include: {allowed}, plus approved local wrappers like ./gradlew and ./mvnw."
            )
        cwd = self._resolve_optional_path(arguments.get("cwd")) or self.default_root()
        timeout_seconds = _coerce_timeout(arguments.get("timeout_seconds"), default=900)
        result = self._run_argv_command(argv, cwd=cwd, timeout_seconds=timeout_seconds)
        result["tool"] = "run_build"
        result["command"] = command
        return result

    def _require_enabled_capability(self, capability: str, *, tool_name: str) -> None:
        if capability not in self._enabled_capabilities:
            raise RuntimeError(
                f"{tool_name} is not enabled for this executor. Restart with --enable {capability}."
            )


class FileExecutorApp(BaseExecutorApp):
    description = "Headless file executor client for remote tool requests"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--enable",
            action="append",
            default=[],
            metavar="CAPABILITY",
            help="Enable additional command capabilities such as git or build. Repeatable and comma-separated.",
        )
        parser.add_argument(
            "--index_repo",
            action="store_true",
            help="Force a repository-memory index build for the executor repo roots before serving tool requests",
        )

    def validate_args(self, parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
        enabled = _normalize_enabled_capabilities(getattr(args, "enable", []))
        unknown = sorted(enabled - _ENABLEABLE_CAPABILITIES)
        if unknown:
            parser.error(
                "Unknown --enable capability: "
                + ", ".join(unknown)
                + ". Supported values: "
                + ", ".join(sorted(_ENABLEABLE_CAPABILITIES))
            )
        args.enabled_capabilities = sorted(enabled)

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> FileExecutorToolRunner:
        return FileExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
            enabled_capabilities=set(getattr(args, "enabled_capabilities", [])),
        )

    def startup(self, *, args: argparse.Namespace, runner: BaseExecutorToolRunner) -> None:
        if not isinstance(runner, FileExecutorToolRunner):
            return
        enabled_capabilities = runner.enabled_capabilities()
        if enabled_capabilities:
            print("Enabled capabilities: " + ", ".join(enabled_capabilities), flush=True)
        if "build" in enabled_capabilities:
            print(
                "Warning: build-enabled executors can run project build tools, which may execute untrusted code.",
                flush=True,
            )
        if not getattr(args, "index_repo", False):
            return
        startup_roots = runner.repo_roots()
        if startup_roots:
            print(
                "Indexing repository memory roots: " + ", ".join(str(root) for root in startup_roots),
                flush=True,
            )
        started_indexing = time.monotonic()
        for result in runner.index_repo_roots():
            if not bool(result.get("indexed")):
                reason = str(result.get("reason") or "index_failed").strip()
                raise RuntimeError(f"Failed to index repository root {result.get('root')}: {reason}")
            print(
                "Indexed repo root "
                f"{result.get('root')}: "
                f"{int(result.get('file_count', 0) or 0)} files, "
                f"{int(result.get('symbol_count', 0) or 0)} symbols, "
                f"{int(result.get('edge_count', 0) or 0)} edges",
                flush=True,
            )
        print(
            f"Repository indexing complete in {time.monotonic() - started_indexing:.1f}s",
            flush=True,
        )


def _normalize_enabled_capabilities(raw_values: list[str]) -> set[str]:
    enabled: set[str] = set()
    for value in raw_values:
        for item in str(value or "").split(","):
            normalized = item.strip().lower()
            if normalized:
                enabled.add(normalized)
    return enabled


def _coerce_argv(raw_value: object) -> list[str]:
    if not isinstance(raw_value, list):
        return []
    argv: list[str] = []
    for item in raw_value:
        text = str(item or "").strip()
        if text:
            argv.append(text)
    return argv


def _coerce_timeout(raw_value: object, *, default: int) -> int:
    try:
        resolved = int(raw_value)
    except (TypeError, ValueError):
        return default
    return max(1, min(resolved, 3600))


def _coerce_optional_int(raw_value: object) -> int | None:
    try:
        return int(raw_value)
    except (TypeError, ValueError):
        return None


def _is_allowed_build_command(command: str) -> bool:
    normalized = str(command or "").strip().replace("\\", "/")
    if not normalized:
        return False
    if normalized in _ALLOWED_BUILD_COMMAND_PATHS:
        return True
    if "/" in normalized:
        return False
    if normalized not in _ALLOWED_BUILD_COMMAND_NAMES:
        return False
    return shutil.which(normalized) is not None or normalized.endswith("w")


ExecutorToolRunner = FileExecutorToolRunner


def main(argv: list[str] | None = None) -> int:
    return FileExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
