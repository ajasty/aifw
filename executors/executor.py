from __future__ import annotations

import argparse
import base64
from contextlib import suppress
import difflib
import getpass
import hashlib
import json
import mimetypes
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
import time
from typing import Any, Callable

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

try:
    from lib.runtime_config import BACKEND_DEFAULT_HOST, BACKEND_DEFAULT_PORT
except ModuleNotFoundError:
    BACKEND_DEFAULT_HOST = "127.0.0.1"
    BACKEND_DEFAULT_PORT = 8765

from lib.conversation_locator import ResolvedWorkspaceTarget, resolve_workspace_target
from executors.patch_tools import apply_apply_patch, extract_patch_paths, is_apply_patch_format
from backend.config import load_workspace_backend_config
from lib.workspace_transport.headless import ExecutorJSONConnection
from executors.tool_support import coerce_file_read_line_range


VERBOSE = False
HEARTBEAT_INTERVAL_SECONDS = 10.0
_LAST_TOOL_STATE_SUMMARY: dict[int, str] = {}


def _vprint(*args: object, **kwargs: object) -> None:
    if VERBOSE:
        print(*args, **kwargs)


class BaseExecutorToolRunner:
    def __init__(
        self,
        *,
        roots: list[str],
        unsafe_full_access: bool,
        default_root: Path | None,
    ) -> None:
        self._roots = [Path(root).expanduser().resolve(strict=False) for root in roots]
        self._unsafe_full_access = unsafe_full_access
        self._default_root = (
            default_root.expanduser().resolve(strict=False)
            if default_root is not None
            else Path.cwd().resolve(strict=False)
        )

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del request_context
        raise NotImplementedError

    def supported_tools(self) -> list[str]:
        raise NotImplementedError

    def close(self) -> None:
        return None

    def should_stop(self) -> bool:
        return False

    def allowed_roots(self) -> list[Path]:
        return list(self._roots)

    def default_root(self) -> Path:
        return self._default_root

    def _resolve_optional_path(self, raw_path: object) -> Path | None:
        text = str(raw_path or "").strip()
        if not text:
            return None
        return self._resolve_path(text)

    def _resolve_existing_path(self, raw_path: object, *, label: str = "Path") -> Path:
        path = self._resolve_path(raw_path)
        if not path.exists():
            raise RuntimeError(self._missing_path_message(raw_path, resolved=path, label=label))
        return path

    def _missing_path_message(
        self,
        raw_path: object,
        *,
        resolved: Path | None = None,
        label: str = "Path",
    ) -> str:
        path = resolved if resolved is not None else self._resolve_path(raw_path)
        suggestions = self._suggest_missing_paths(raw_path, resolved=path)
        if not suggestions:
            return f"{label} does not exist: {path}"
        if len(suggestions) == 1:
            return f"{label} does not exist: {path}. Did you mean: {suggestions[0]}?"
        joined = "; ".join(str(item) for item in suggestions)
        return f"{label} does not exist: {path}. Did you mean one of: {joined}?"

    def _suggest_missing_paths(self, raw_path: object, *, resolved: Path) -> list[Path]:
        if self._unsafe_full_access:
            search_roots = [self._default_root]
        else:
            search_roots = list(self._roots)
        if not search_roots:
            return []
        raw_text = str(raw_path or "").strip()
        candidate = Path(raw_text).expanduser() if raw_text else resolved
        parts = [part for part in candidate.parts if part not in {"", os.sep}]
        if not parts:
            parts = [part for part in resolved.parts if part not in {"", os.sep}]
        suffixes: list[tuple[int, Path]] = []
        max_suffix_parts = min(len(parts), 6)
        for size in range(max_suffix_parts, 0, -1):
            suffixes.append((size, Path(*parts[-size:])))
        matches: dict[Path, int] = {}
        for root in search_roots:
            resolved_root = root.expanduser().resolve(strict=False)
            for size, suffix in suffixes:
                proposal = (resolved_root / suffix).resolve(strict=False)
                if proposal == resolved or not proposal.exists():
                    continue
                prior_score = matches.get(proposal, 0)
                if size > prior_score:
                    matches[proposal] = size
        ranked = sorted(matches.items(), key=lambda item: (-item[1], len(str(item[0])), str(item[0])))
        return [path for path, _score in ranked[:3]]

    def _read_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_existing_path(arguments.get("path"))
        line_range = coerce_file_read_line_range(arguments)
        if line_range is None:
            content = path.read_text(encoding="utf-8", errors="replace")
            return {"path": str(path), "content": content, "size": len(content)}
        line_start, line_end = line_range
        content = _read_text_line_range(path, line_start=line_start, line_end=line_end)
        return {
            "path": str(path),
            "content": content,
            "size": len(content),
            "line_start": line_start,
            "line_end": line_end,
        }

    def _write_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_path(arguments.get("path"))
        before_snapshot = _read_text_snapshot(path)
        encoding = str(arguments.get("encoding") or "utf-8").strip().lower() or "utf-8"
        content = str(arguments.get("content") or "")
        if encoding in {"utf-8", "utf8", "text"}:
            data = content.encode("utf-8")
            resolved_encoding = "utf-8"
        elif encoding == "base64":
            try:
                data = base64.b64decode(content.encode("ascii"), validate=True)
            except Exception as exc:
                raise RuntimeError("write_file received invalid base64 content.") from exc
            resolved_encoding = "base64"
        else:
            raise RuntimeError("write_file encoding must be 'utf-8' or 'base64'.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        result: dict[str, Any] = {"path": str(path), "bytes_written": len(data), "encoding": resolved_encoding}
        if resolved_encoding == "utf-8":
            result["changed_files"] = _patch_success_result([path], {path: before_snapshot})["changed_files"]
        return result

    def _mkdir_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_path(arguments.get("path"))
        parents = bool(arguments.get("parents", True))
        exist_ok = bool(arguments.get("exist_ok", True))
        path.mkdir(parents=parents, exist_ok=exist_ok)
        return {
            "path": str(path),
            "created": True,
            "parents": parents,
            "exist_ok": exist_ok,
        }

    def _move_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        old_path = self._resolve_path(arguments.get("old_path") or arguments.get("src_path") or arguments.get("path"))
        new_path = self._resolve_path(arguments.get("new_path") or arguments.get("dst_path") or arguments.get("target_path"))
        if not old_path.exists():
            raise RuntimeError(
                self._missing_path_message(
                    arguments.get("old_path") or arguments.get("src_path") or arguments.get("path"),
                    resolved=old_path,
                    label="Source path",
                )
            )
        create_parent = bool(arguments.get("create_parent", True))
        overwrite = bool(arguments.get("overwrite", False))
        if new_path.exists():
            if not overwrite:
                raise RuntimeError(f"Destination path already exists: {new_path}")
            if new_path.is_dir() and not old_path.is_dir():
                raise RuntimeError(f"Cannot overwrite directory destination with file source: {new_path}")
            if new_path.is_file():
                new_path.unlink()
        elif create_parent:
            new_path.parent.mkdir(parents=True, exist_ok=True)
        old_path.replace(new_path)
        return {
            "old_path": str(old_path),
            "new_path": str(new_path),
            "moved": True,
            "create_parent": create_parent,
            "overwrite": overwrite,
        }

    def _patch_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        patch_text = str(arguments.get("patch") or "")
        if not patch_text.strip():
            raise RuntimeError("apply_patch requires a non-empty patch.")
        if is_apply_patch_format(patch_text):
            patch_paths = [self._resolve_path(path) for path in extract_patch_paths(patch_text)]
            before_snapshots = _snapshot_text_files(patch_paths)
            try:
                changed_paths = apply_apply_patch(patch_text, resolve_path=self._resolve_path)
            except Exception as exc:
                raise RuntimeError(
                    self._format_patch_failure(str(exc), arguments, patch_text, candidate_paths=patch_paths)
                ) from exc
            return _patch_success_result(changed_paths, before_snapshots)
        path = self._resolve_patch_target(arguments, patch_text)
        before_snapshots = _snapshot_text_files([path])
        patch_binary = shutil.which("patch")
        if patch_binary is None:
            raise RuntimeError("The system 'patch' command is not available on this executor.")
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False) as handle:
            handle.write(patch_text)
            patch_file = Path(handle.name)
        try:
            completed = subprocess.run(
                [patch_binary, "--silent", "--forward", str(path), str(patch_file)],
                capture_output=True,
                text=True,
                check=False,
            )
        finally:
            try:
                patch_file.unlink()
            except OSError:
                pass
        if completed.returncode != 0:
            detail = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(
                self._format_patch_failure(
                    detail or f"patch exited with status {completed.returncode}",
                    arguments,
                    patch_text,
                    candidate_paths=[path],
                )
            )
        return _patch_success_result([path], before_snapshots)

    def _resolve_patch_target(self, arguments: dict[str, Any], patch_text: str) -> Path:
        explicit_path = str(arguments.get("path") or "").strip()
        if explicit_path:
            return self._resolve_path(explicit_path)
        patch_paths = extract_patch_paths(patch_text)
        if len(patch_paths) == 1:
            return self._resolve_path(patch_paths[0])
        if not patch_paths:
            raise RuntimeError("apply_patch requires a path or a patch body with a target file.")
        raise RuntimeError(
            "apply_patch patch body references multiple files; provide an explicit path or use apply_patch format."
        )

    def _format_patch_failure(
        self,
        detail: str,
        arguments: dict[str, Any],
        patch_text: str,
        *,
        candidate_paths: list[Path],
    ) -> str:
        resolved_paths = list(candidate_paths)
        explicit_path = str(arguments.get("path") or "").strip()
        if explicit_path:
            with suppress(Exception):
                explicit_resolved = self._resolve_path(explicit_path)
                if explicit_resolved not in resolved_paths:
                    resolved_paths.append(explicit_resolved)
        if not resolved_paths:
            for raw_path in extract_patch_paths(patch_text)[:3]:
                with suppress(Exception):
                    resolved_paths.append(self._resolve_path(raw_path))
        return _format_patch_failure_with_recovery(
            detail,
            patch_text=patch_text,
            candidate_paths=_dedupe_resolved_paths(resolved_paths),
            suggest_missing_paths=self._suggest_missing_paths,
        )

    def _list_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_existing_path(arguments.get("path"))
        if path.is_file():
            return {"path": str(path), "entries": [{"name": path.name, "type": "file"}]}
        sort_mode = str(arguments.get("sort") or "alpha").strip().lower()
        if sort_mode not in {"alpha", "size", "modified"}:
            raise RuntimeError("list_files sort must be one of: alpha, size, modified.")
        reverse_value = arguments.get("reversed", arguments.get("reverse", False))
        if reverse_value is None:
            reverse = False
        elif isinstance(reverse_value, bool):
            reverse = reverse_value
        else:
            raise RuntimeError("list_files reversed must be a boolean.")
        entries: list[dict[str, Any]] = []
        for entry in sorted(path.iterdir(), key=_list_entry_sort_key(sort_mode), reverse=reverse):
            entry_type = "directory" if entry.is_dir() else "file"
            entries.append({"name": entry.name, "path": str(entry), "type": entry_type})
        return {"path": str(path), "entries": entries}

    def _find_files(self, arguments: dict[str, Any]) -> dict[str, Any]:
        base_path = self._resolve_existing_path(arguments.get("path"))
        query = str(arguments.get("query") or "").strip()
        glob = str(arguments.get("glob") or "").strip()
        limit = _clamp_int(arguments.get("limit"), default=100, minimum=1, maximum=1000)
        include_directories = bool(arguments.get("include_directories", False))
        if not query and not glob:
            raise RuntimeError("find_files requires a non-empty query or glob.")
        normalized_query = query.lower()
        matches: list[dict[str, Any]] = []
        candidates = [base_path] if base_path.is_file() else sorted(base_path.rglob("*"))
        for candidate in candidates:
            if candidate == base_path and candidate.is_dir():
                continue
            if candidate.is_dir() and not include_directories:
                continue
            relative_text = str(candidate.relative_to(base_path)) if base_path.is_dir() else candidate.name
            haystacks = {candidate.name.lower(), relative_text.lower()}
            if normalized_query and not any(normalized_query in haystack for haystack in haystacks):
                if not glob:
                    continue
            if glob and not (
                candidate.match(glob)
                or Path(relative_text).match(glob)
                or candidate.name == glob
            ):
                if normalized_query:
                    pass
                else:
                    continue
            matches.append(
                {
                    "name": candidate.name,
                    "path": str(candidate),
                    "type": "directory" if candidate.is_dir() else "file",
                }
            )
            if len(matches) >= limit:
                break
        return {
            "path": str(base_path),
            "query": query,
            "glob": glob,
            "matches": matches,
        }

    def _stat_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_existing_path(arguments.get("path"))
        stat = path.stat()
        return {
            "path": str(path),
            "exists": True,
            "is_file": path.is_file(),
            "is_dir": path.is_dir(),
            "size": int(stat.st_size),
            "mtime": float(stat.st_mtime),
        }

    def _classify_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_existing_path(arguments.get("path"))
        stat = path.stat()
        description = ""
        mime_type = ""
        mime_encoding = ""
        file_binary = shutil.which("file")
        if file_binary is not None:
            try:
                description_result = subprocess.run(
                    [file_binary, "--brief", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                if description_result.returncode == 0:
                    description = description_result.stdout.strip()
                mime_result = subprocess.run(
                    [file_binary, "--brief", "--mime", str(path)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                if mime_result.returncode == 0:
                    mime_text = mime_result.stdout.strip()
                    if ";" in mime_text:
                        mime_type, _, rest = mime_text.partition(";")
                        match = re.search(r"charset=([A-Za-z0-9._-]+)", rest)
                        if match:
                            mime_encoding = match.group(1)
                    else:
                        mime_type = mime_text
            except Exception:
                description = ""
                mime_type = ""
                mime_encoding = ""
        if not mime_type:
            guessed_type, guessed_encoding = mimetypes.guess_type(str(path))
            mime_type = guessed_type or ("inode/directory" if path.is_dir() else "application/octet-stream")
            mime_encoding = guessed_encoding or ""
        if not description:
            description = "directory" if path.is_dir() else "data"
        return {
            "path": str(path),
            "exists": True,
            "is_file": path.is_file(),
            "is_dir": path.is_dir(),
            "size": int(stat.st_size),
            "mtime": float(stat.st_mtime),
            "description": description,
            "mime_type": mime_type,
            "mime_encoding": mime_encoding,
            "extension": path.suffix.lower(),
        }

    def _search_text(self, arguments: dict[str, Any]) -> dict[str, Any]:
        base_path = self._resolve_existing_path(arguments.get("path"))
        query = str(arguments.get("query") or "").strip()
        limit = _clamp_int(arguments.get("limit"), default=200, minimum=1, maximum=2000)
        if not query:
            raise RuntimeError("search_text requires a non-empty query.")
        regex = re.compile(re.escape(query))
        matches: list[dict[str, Any]] = []
        paths = [base_path] if base_path.is_file() else sorted(base_path.rglob("*"))
        for candidate in paths:
            if not candidate.is_file():
                continue
            try:
                text = candidate.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for line_number, line in enumerate(text.splitlines(), start=1):
                if not regex.search(line):
                    continue
                matches.append({"path": str(candidate), "line": line_number, "text": line})
                if len(matches) >= limit:
                    return {"path": str(base_path), "query": query, "matches": matches}
        return {"path": str(base_path), "query": query, "matches": matches}

    def _shell_exec(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if not self._unsafe_full_access:
            raise RuntimeError("exec_command is only available in unsafe mode.")
        command = str(arguments.get("cmd") or arguments.get("command") or "").strip()
        if not command:
            raise RuntimeError("exec_command requires a non-empty cmd.")
        cwd_path = self._resolve_optional_path(arguments.get("workdir") or arguments.get("cwd"))
        cwd = str(cwd_path) if cwd_path is not None else None
        completed = subprocess.run(
            ["bash", "-lc", command],
            capture_output=True,
            text=True,
            cwd=cwd,
            check=False,
        )
        return {
            "command": command,
            "cwd": cwd,
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
        }

    def _run_argv_command(
        self,
        argv: list[str],
        *,
        cwd: Path | None,
        timeout_seconds: int,
    ) -> dict[str, Any]:
        if not argv:
            raise RuntimeError("Command argv must not be empty.")
        try:
            completed = subprocess.run(
                argv,
                capture_output=True,
                text=True,
                cwd=str(cwd) if cwd is not None else None,
                check=False,
                timeout=timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise RuntimeError(f"Command not found: {argv[0]}") from exc
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout if isinstance(exc.stdout, str) else (exc.stdout or b"").decode("utf-8", errors="replace")
            stderr = exc.stderr if isinstance(exc.stderr, str) else (exc.stderr or b"").decode("utf-8", errors="replace")
            return {
                "argv": list(argv),
                "cwd": str(cwd) if cwd is not None else None,
                "returncode": None,
                "stdout": stdout,
                "stderr": stderr,
                "timed_out": True,
                "timeout_seconds": timeout_seconds,
            }
        return {
            "argv": list(argv),
            "cwd": str(cwd) if cwd is not None else None,
            "returncode": completed.returncode,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "timed_out": False,
            "timeout_seconds": timeout_seconds,
        }

    def _resolve_path(self, raw_path: object) -> Path:
        text = str(raw_path or "").strip()
        if not text:
            if self._unsafe_full_access:
                return Path.cwd().resolve(strict=False)
            if self._roots:
                return self._roots[0]
            raise RuntimeError("A path is required.")
        if not self._unsafe_full_access and text == "/":
            if self._roots:
                return self._roots[0]
            raise RuntimeError("Safe executor mode requires at least one allowed root.")
        candidate = Path(text).expanduser()
        if self._unsafe_full_access:
            return candidate.resolve(strict=False)
        if not self._roots:
            raise RuntimeError("Safe executor mode requires at least one allowed root.")
        for root in self._roots:
            resolved = (
                (root / candidate).resolve(strict=False)
                if not candidate.is_absolute()
                else candidate.resolve(strict=False)
            )
            if resolved == root:
                return resolved
            try:
                resolved.relative_to(root)
                return resolved
            except ValueError:
                continue
        resolved_candidate = candidate.resolve(strict=False)
        suggestions = self._suggest_missing_paths(text, resolved=resolved_candidate)
        if suggestions:
            if len(suggestions) == 1:
                raise RuntimeError(
                    f"Path '{text}' is outside the allowed roots. Did you mean: {suggestions[0]}?"
                )
            joined = "; ".join(str(item) for item in suggestions)
            raise RuntimeError(
                f"Path '{text}' is outside the allowed roots. Did you mean one of: {joined}?"
            )
        raise RuntimeError(f"Path '{text}' is outside the allowed roots.")


class BaseExecutorApp:
    description = "Headless executor client for remote tool requests"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        del parser

    def validate_args(self, parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
        del parser, args

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> BaseExecutorToolRunner:
        raise NotImplementedError

    def startup(self, *, args: argparse.Namespace, runner: BaseExecutorToolRunner) -> None:
        del args, runner

    def supports_workspace_target(self) -> bool:
        return True

    def requires_workspace_target(self, args: argparse.Namespace) -> bool:
        del args
        return self.supports_workspace_target()

    def build_registration_payload(
        self,
        *,
        args: argparse.Namespace,
        runner: BaseExecutorToolRunner,
        roots: list[str],
        resolved: ResolvedWorkspaceTarget | None,
    ) -> dict[str, object]:
        if resolved is None:
            raise RuntimeError("This executor requires a workspace target or --global.")
        return {
            "name": str(args.name or "").strip() or socket.gethostname(),
            "scope": resolved.node_type,
            "target_node_id": resolved.node_id,
            "allowed_roots": roots,
            "unsafe_full_access": bool(args.unsafe_full_access),
            "supported_tools": runner.supported_tools(),
        }

    def registration_label(
        self,
        *,
        registration: dict[str, object],
        resolved: ResolvedWorkspaceTarget | None,
    ) -> str:
        executor = registration.get("executor", {}) if isinstance(registration, dict) else {}
        name = str(executor.get("name") or "").strip() or "executor"
        if resolved is None or resolved.node_type == "global":
            return f"Executor '{name}' attached to Global"
        if resolved.node_type == "conversation" and resolved.conversation_id is not None:
            return f"Executor '{name}' attached to conversation {resolved.conversation_id}: {resolved.path_label}"
        return f"Executor '{name}' attached to {resolved.node_type} {resolved.path_label}"

    def run(self, argv: list[str] | None = None) -> int:
        argv_list = list(argv) if argv is not None else sys.argv[1:]
        pre_parser = argparse.ArgumentParser(add_help=False)
        pre_parser.add_argument("--config", type=Path, default=None)
        pre_args, _ = pre_parser.parse_known_args(argv_list)
        loaded_config = (
            load_workspace_backend_config(pre_args.config)
            if pre_args.config is not None
            else load_workspace_backend_config()
        )

        parser = argparse.ArgumentParser(description=self.description)
        if self.supports_workspace_target():
            parser.add_argument("target", nargs="?", help="Conversation, category, or project title/path")
            parser.add_argument("--conversation-id", type=int, default=None, help="Join a conversation by numeric ID")
            parser.add_argument("--node-id", default=None, help="Join a project/category/conversation by node ref")
            parser.add_argument(
                "--global",
                dest="global_target",
                action="store_true",
                help="Attach at Global so the executor is available to all descendant conversations",
            )
        else:
            parser.set_defaults(target=None, conversation_id=None, node_id=None, global_target=False)
        parser.add_argument("--config", type=Path, default=pre_args.config, help="Optional YAML config path")
        parser.add_argument(
            "--host",
            default=loaded_config.server.host or BACKEND_DEFAULT_HOST,
            help=f"Backend host, default {loaded_config.server.host or BACKEND_DEFAULT_HOST}",
        )
        parser.add_argument(
            "--port",
            type=int,
            default=loaded_config.server.port or BACKEND_DEFAULT_PORT,
            help=f"Backend port, default {loaded_config.server.port or BACKEND_DEFAULT_PORT}",
        )
        parser.add_argument("--login", default="", help="Backend login name for executor authentication")
        parser.add_argument("--password", default="", help="Backend password for executor authentication")
        parser.add_argument("--name", default=socket.gethostname(), help="Executor name shown to the backend")
        parser.add_argument("--root", action="append", default=[], help="Allowed root directory in safe mode; repeatable")
        parser.add_argument("--secure", action="store_true", help="Explicit alias for safe mode (the default)")
        parser.add_argument("--unsafe-full-access", action="store_true", help="Allow unrestricted paths and exec_command")
        parser.add_argument("--prompt", action="store_true", help="Prompt for y/n approval before executing each tool request")
        parser.add_argument("--verbose", action="store_true", help="Print tool request/result payloads")
        self.add_arguments(parser)
        args = parser.parse_args(argv_list)
        self.validate_args(parser, args)

        global VERBOSE
        VERBOSE = bool(args.verbose)

        needs_target = self.requires_workspace_target(args)
        selectors = [
            bool(getattr(args, "global_target", False)),
            getattr(args, "conversation_id", None) is not None,
            getattr(args, "node_id", None) is not None,
            bool(str(getattr(args, "target", "") or "").strip()),
        ]
        if sum(1 for item in selectors if item) > 1:
            parser.error("Choose exactly one target selector: positional target, --conversation-id, --node-id, or --global.")
        if needs_target and not any(selectors):
            parser.error("Provide a target path, --conversation-id, --node-id, or --global.")

        roots = [str(Path(root).expanduser().resolve(strict=False)) for root in args.root]
        default_root = Path.cwd().resolve(strict=False)
        if not args.unsafe_full_access and not roots:
            roots = [str(default_root)]
        if args.unsafe_full_access:
            os.chdir("/")

        connection = ExecutorJSONConnection(host=str(args.host), port=int(args.port))
        runner = self.create_runner(args=args, roots=roots, default_root=default_root)
        stop_event = threading.Event()
        heartbeat: threading.Thread | None = None
        exit_code = 0
        previous_sigterm_handler = signal.getsignal(signal.SIGTERM)

        def _handle_sigterm(signum, frame) -> None:
            del signum, frame
            if stop_event.is_set():
                return
            print("Stopping executor...", flush=True)
            stop_event.set()
            connection.close()

        signal.signal(signal.SIGTERM, _handle_sigterm)

        try:
            self.startup(args=args, runner=runner)
            connection.connect()
            auth_status = _authenticate_executor_connection(
                connection,
                login_name=str(args.login or "").strip(),
                password=str(args.password or ""),
            )
            auth_display_name = str(auth_status.get("display_name") or auth_status.get("login_name") or "").strip()
            auth_role = str(auth_status.get("user_role") or "").strip()
            if auth_display_name:
                role_suffix = f" ({auth_role})" if auth_role else ""
                print(f"Executor backend identity: {auth_display_name}{role_suffix}", flush=True)
            resolved: ResolvedWorkspaceTarget | None = None
            if needs_target:
                workspace = connection.request("workspace.load")
                resolved = resolve_workspace_target(
                    workspace,
                    node_id=args.node_id,
                    conversation_id=args.conversation_id,
                    target_ref=args.target,
                    global_target=bool(getattr(args, "global_target", False)),
                )
            registration = connection.request(
                "executor.register",
                self.build_registration_payload(
                    args=args,
                    runner=runner,
                    roots=roots,
                    resolved=resolved,
                ),
            )
            print(self.registration_label(registration=registration, resolved=resolved), flush=True)
            advertised_tools = registration.get("executor", {}).get("supported_tools")
            if isinstance(advertised_tools, list) and advertised_tools:
                print(f"Advertised tools: {', '.join(str(item) for item in advertised_tools)}", flush=True)
            if not args.unsafe_full_access:
                print(f"Safe mode roots: {', '.join(roots)}", flush=True)
            else:
                print("Unsafe full access enabled", flush=True)

            heartbeat = threading.Thread(
                target=_heartbeat_loop,
                args=(connection, stop_event),
                daemon=True,
                name="workspace-executor-heartbeat",
            )
            heartbeat.start()

            initial_requests = registration.get("tool_requests")
            if isinstance(initial_requests, list):
                for item in initial_requests:
                    if stop_event.is_set():
                        break
                    if isinstance(item, dict):
                        _handle_tool_request(
                            connection,
                            runner,
                            item,
                            stop_event=stop_event,
                            prompt_on_request=bool(args.prompt),
                        )

            while not stop_event.is_set():
                event = connection.next_event(timeout=1.0)
                if event is None:
                    continue
                if event.event == "connection.closed":
                    if stop_event.is_set():
                        break
                    raise RuntimeError("Backend connection closed.")
                if event.event != "tool.requested":
                    continue
                payload = event.data if isinstance(event.data, dict) else {}
                tool_request = payload.get("tool_request")
                if not isinstance(tool_request, dict):
                    continue
                _handle_tool_request(
                    connection,
                    runner,
                    tool_request,
                    stop_event=stop_event,
                    prompt_on_request=bool(args.prompt),
                )
        except KeyboardInterrupt:
            print("Stopping executor...", flush=True)
            exit_code = 130
        except Exception as exc:
            if stop_event.is_set():
                exit_code = 0
            else:
                print(str(exc), flush=True)
                exit_code = 1
        finally:
            stop_event.set()
            if connection.is_connected:
                try:
                    connection.request("executor.unregister", {}, timeout=5.0)
                except Exception:
                    pass
            connection.close()
            if heartbeat is not None:
                heartbeat.join(timeout=1.0)
            runner.close()
            signal.signal(signal.SIGTERM, previous_sigterm_handler)
        return exit_code


def _heartbeat_loop(connection: ExecutorJSONConnection, stop_event: threading.Event) -> None:
    while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
        try:
            connection.request("executor.heartbeat", {"lease_seconds": 30}, timeout=10.0)
        except Exception:
            return


def _authenticate_executor_connection(
    connection: ExecutorJSONConnection,
    *,
    login_name: str,
    password: str,
) -> dict[str, object]:
    status = connection.request("auth.status", {}, timeout=15.0)
    normalized_login = str(login_name or "").strip()
    if normalized_login:
        password_optional = bool(status.get("sqlite_allow_all_logins", False))
        resolved_password = _resolve_executor_password(
            login_name=normalized_login,
            provided_password=password,
            password_optional=password_optional,
        )
        status = connection.request(
            "auth.login",
            {
                "login_name": normalized_login,
                "password": resolved_password,
            },
            timeout=30.0,
        )
    if bool(status.get("authenticated")) or bool(status.get("guest")):
        return status
    if bool(status.get("auth_required")):
        raise RuntimeError(
            "Backend authentication is required for executors. "
            "Start this executor with --login <name> and --password <password>, or run the backend with --noauth."
        )
    raise RuntimeError("Executor could not establish an authenticated backend session.")


def _resolve_executor_password(
    *,
    login_name: str,
    provided_password: str,
    password_optional: bool,
) -> str:
    if str(provided_password or ""):
        return str(provided_password)
    if password_optional:
        return ""
    if sys.stdin.isatty():
        return getpass.getpass(f"Backend password for executor login '{login_name}': ")
    raise RuntimeError(
        f"Backend password is required for executor login '{login_name}'. "
        "Pass it with --password or use a backend mode that allows passwordless login."
    )


def _handle_tool_request(
    connection: ExecutorJSONConnection,
    runner: BaseExecutorToolRunner,
    tool_request: dict[str, object],
    *,
    stop_event: threading.Event,
    prompt_on_request: bool = False,
) -> None:
    if stop_event.is_set():
        return
    tool_request_id = int(tool_request.get("id"))
    tool_name = str(tool_request.get("tool_name") or "").strip()
    arguments = tool_request.get("arguments_json")
    if not isinstance(arguments, dict):
        arguments = {}

    _print_tool_request(tool_request_id, tool_name, arguments)
    try:
        connection.request("tool.claim", {"tool_request_id": tool_request_id}, timeout=15.0)
    except Exception as exc:
        if stop_event.is_set():
            return
        error_text = str(exc)
        print(f"Could not claim tool request {tool_request_id}: {error_text}", flush=True)
        _print_tool_request_state(connection, tool_request_id, label="Claim failure")
        restart_hint = _claim_failure_restart_hint(error_text)
        if restart_hint:
            print(restart_hint, flush=True)
        return

    if prompt_on_request and not _confirm_tool_request(tool_request_id, tool_name, arguments):
        if stop_event.is_set():
            return
        error_text = "Tool request rejected by executor operator."
        try:
            connection.request(
                "tool.submit_error",
                {"tool_request_id": tool_request_id, "error_text": error_text},
                timeout=60.0,
            )
        except Exception as exc:
            if stop_event.is_set():
                return
            print(f"Failed to submit rejection for tool request {tool_request_id}: {exc}", flush=True)
            _print_tool_request_state(connection, tool_request_id, label="Rejection state")
            return
        _print_tool_error(tool_request_id, tool_name, error_text)
        return

    try:
        result = runner.execute(tool_name, arguments, request_context=tool_request)
    except Exception as exc:
        if stop_event.is_set():
            return
        error_text = str(exc)
        try:
            connection.request(
                "tool.submit_error",
                {"tool_request_id": tool_request_id, "error_text": error_text},
                timeout=60.0,
            )
        except Exception as submit_exc:
            if stop_event.is_set():
                return
            print(f"Failed to submit error for tool request {tool_request_id}: {submit_exc}", flush=True)
            _print_tool_request_state(connection, tool_request_id, label="Error submit state")
            _print_tool_error(tool_request_id, tool_name, error_text)
            return
        _print_tool_error(tool_request_id, tool_name, error_text)
        return

    if stop_event.is_set():
        return
    try:
        connection.request(
            "tool.submit_result",
            {"tool_request_id": tool_request_id, "result": result},
            timeout=60.0,
        )
    except Exception as exc:
        if stop_event.is_set():
            return
        print(f"Failed to submit result for tool request {tool_request_id}: {exc}", flush=True)
        _print_tool_request_state(connection, tool_request_id, label="Result submit state")
        return
    _print_tool_result(tool_request_id, tool_name, result)
    if runner.should_stop():
        stop_event.set()


def _print_tool_request(tool_request_id: int, tool_name: str, arguments: dict[str, Any]) -> None:
    _vprint(f"\n=== Tool Request {tool_request_id}: {tool_name} ===", flush=True)
    _vprint(_format_console_json(arguments), flush=True)


def _print_tool_result(tool_request_id: int, tool_name: str, result: dict[str, Any]) -> None:
    _vprint(f"=== Tool Result {tool_request_id}: {tool_name} ===", flush=True)
    _vprint(_format_console_json(result), flush=True)


def _print_tool_error(tool_request_id: int, tool_name: str, error_text: str) -> None:
    _vprint(f"=== Tool Error {tool_request_id}: {tool_name} ===", flush=True)
    _vprint(error_text, flush=True)


def _confirm_tool_request(tool_request_id: int, tool_name: str, arguments: dict[str, Any]) -> bool:
    del tool_name, arguments
    prompt = f"Approve tool request {tool_request_id}? [y/N]: "
    try:
        answer = input(prompt)
    except EOFError:
        return False
    return answer.strip().lower() in {"y", "yes"}


def _format_console_json(payload: object) -> str:
    try:
        return json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True)
    except TypeError:
        return str(payload)


def _claim_failure_restart_hint(error_text: str) -> str | None:
    if "Path '/'" not in error_text or "outside the allowed roots" not in error_text:
        return None
    return (
        "The connected backend is likely still running older safe-root validation. "
        "Restart the backend/app so '/' maps to this executor's current safe root."
    )


def _print_tool_request_state(
    connection: ExecutorJSONConnection,
    tool_request_id: int,
    *,
    label: str,
) -> None:
    tool_request = _fetch_tool_request(connection, tool_request_id)
    if tool_request is None:
        return
    summary = _summarize_tool_request_state(tool_request)
    if _LAST_TOOL_STATE_SUMMARY.get(tool_request_id) == summary:
        return
    _LAST_TOOL_STATE_SUMMARY[tool_request_id] = summary
    print(f"{label} for tool request {tool_request_id}: {summary}", flush=True)


def _fetch_tool_request(
    connection: ExecutorJSONConnection,
    tool_request_id: int,
) -> dict[str, object] | None:
    try:
        payload = connection.request(
            "tool.get_request",
            {"tool_request_id": tool_request_id},
            timeout=15.0,
        )
    except Exception:
        return None
    tool_request = payload.get("tool_request")
    return dict(tool_request) if isinstance(tool_request, dict) else None


def _summarize_tool_request_state(tool_request: dict[str, object]) -> str:
    status = str(tool_request.get("status") or "").strip() or "unknown"
    parts = [f"status={status}"]
    claimed_by = str(
        tool_request.get("claimed_by_name") or tool_request.get("claimed_by_client_id") or ""
    ).strip()
    if claimed_by:
        parts.append(f"claimed_by={claimed_by}")
    error_text = str(tool_request.get("error_text") or "").strip()
    if error_text:
        parts.append(f"error={error_text}")
    updated_at = str(tool_request.get("updated_at") or "").strip()
    if updated_at:
        parts.append(f"updated_at={updated_at}")
    return ", ".join(parts)


def _clamp_int(value: object, *, default: int, minimum: int, maximum: int) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(resolved, maximum))


def _list_entry_sort_key(sort_mode: str) -> Callable[[Path], object]:
    if sort_mode == "size":
        return lambda item: (_entry_stat(item)[0], item.name.lower())
    if sort_mode == "modified":
        return lambda item: (_entry_stat(item)[1], item.name.lower())
    return lambda item: item.name.lower()


def _entry_stat(path: Path) -> tuple[int, float]:
    try:
        stat = path.stat()
    except OSError:
        return 0, 0.0
    return int(stat.st_size), float(stat.st_mtime)


def _patch_success_result(changed_paths: list[Path], before_snapshots: dict[Path, str | None]) -> dict[str, Any]:
    paths = _dedupe_resolved_paths(changed_paths)
    changed_files: list[dict[str, Any]] = []
    for path in paths:
        before_text = before_snapshots.get(path)
        after_text = _read_text_snapshot(path)
        changed_files.append(
            {
                "path": str(path),
                "before_sha256": _sha256_text(before_text),
                "after_sha256": _sha256_text(after_text),
                "before_line_count": _line_count(before_text),
                "after_line_count": _line_count(after_text),
                "changed_ranges": _summarize_changed_ranges(before_text, after_text),
            }
        )
    return {
        "path": str(paths[0]) if paths else "",
        "paths": [str(path) for path in paths],
        "patched": True,
        "changed_files": changed_files,
    }


def _snapshot_text_files(paths: list[Path]) -> dict[Path, str | None]:
    return {path: _read_text_snapshot(path) for path in _dedupe_resolved_paths(paths)}


def _read_text_snapshot(path: Path) -> str | None:
    if not path.exists() or not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def _read_text_line_range(path: Path, *, line_start: int, line_end: int) -> str:
    lines: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_number, line_text in enumerate(handle, start=1):
            if line_number < line_start:
                continue
            if line_number > line_end:
                break
            lines.append(line_text)
    return "".join(lines)


def _summarize_changed_ranges(before_text: str | None, after_text: str | None) -> list[dict[str, Any]]:
    if before_text == after_text:
        return []
    if before_text is None:
        after_lines = _split_snapshot_lines(after_text)
        return [
            {
                "change_type": "added_file",
                "old_start": None,
                "old_end": None,
                "new_start": 1 if after_lines else None,
                "new_end": len(after_lines) if after_lines else None,
                "removed_lines": 0,
                "added_lines": len(after_lines),
                "preview_source": "after",
                "preview": _line_preview(after_lines, 0, len(after_lines)),
            }
        ]
    if after_text is None:
        before_lines = _split_snapshot_lines(before_text)
        return [
            {
                "change_type": "deleted_file",
                "old_start": 1 if before_lines else None,
                "old_end": len(before_lines) if before_lines else None,
                "new_start": None,
                "new_end": None,
                "removed_lines": len(before_lines),
                "added_lines": 0,
                "preview_source": "before",
                "preview": _line_preview(before_lines, 0, len(before_lines)),
            }
        ]

    before_lines = _split_snapshot_lines(before_text)
    after_lines = _split_snapshot_lines(after_text)
    ranges: list[dict[str, Any]] = []
    matcher = difflib.SequenceMatcher(a=before_lines, b=after_lines, autojunk=False)
    for tag, old_start, old_end, new_start, new_end in matcher.get_opcodes():
        if tag == "equal":
            continue
        preview_source = "after" if new_end > new_start else "before"
        preview_lines = after_lines if preview_source == "after" else before_lines
        preview_start = new_start if preview_source == "after" else old_start
        preview_end = new_end if preview_source == "after" else old_end
        ranges.append(
            {
                "change_type": tag,
                "old_start": old_start + 1 if old_end > old_start else None,
                "old_end": old_end if old_end > old_start else None,
                "new_start": new_start + 1 if new_end > new_start else None,
                "new_end": new_end if new_end > new_start else None,
                "removed_lines": old_end - old_start,
                "added_lines": new_end - new_start,
                "preview_source": preview_source,
                "preview": _line_preview(preview_lines, preview_start, preview_end),
            }
        )
        if len(ranges) >= 6:
            break
    return ranges


def _format_patch_failure_with_recovery(
    detail: str,
    *,
    patch_text: str,
    candidate_paths: list[Path],
    suggest_missing_paths: Callable[..., list[Path]],
) -> str:
    paths = _dedupe_resolved_paths(candidate_paths)
    anchors = _extract_patch_anchor_lines(patch_text)
    payload: dict[str, Any] = {
        "status": "patch_failed",
        "error": {
            "message": _truncate_text(str(detail or "").strip() or "patch failed", 700),
        },
        "recovery": {
            "format": "patch_failure_recovery_v1",
            "failed_patch_anchors": [_truncate_text(anchor, 240) for anchor in anchors[:8]],
            "targets": [],
            "recommended_next_step": (
                "Use the target diagnostics below to construct a corrected patch. "
                "If the needed edit location is still unclear, request one narrow read_span around the relevant lines."
            ),
        },
    }
    if not paths:
        payload["recovery"]["target_resolution"] = "no_target_file_resolved"
    for path in paths[:3]:
        text = _read_text_snapshot(path)
        if text is None:
            target: dict[str, Any] = {
                "path": str(path),
                "exists": False,
            }
            suggestions = suggest_missing_paths(str(path), resolved=path)
            if suggestions:
                target["suggested_existing_paths"] = [str(item) for item in suggestions[:3]]
            payload["recovery"]["targets"].append(target)
            continue
        file_lines = _split_snapshot_lines(text)
        target = {
            "path": str(path),
            "exists": True,
            "sha256": _sha256_text(text),
            "line_count": len(file_lines),
        }
        matches = _find_anchor_matches(file_lines, anchors)
        if matches:
            target["matching_anchors"] = [
                {
                    "line": line_number,
                    "text": _truncate_text(anchor, 240),
                }
                for line_number, anchor in matches[:5]
            ]
            excerpt_line = matches[0][0]
            target["excerpt_around_first_anchor"] = _line_excerpt_records(file_lines, excerpt_line, context=4)
        elif file_lines:
            target["matching_anchors"] = []
            target["current_file_start"] = _line_excerpt_records(file_lines, 1, context=0, max_lines=10)
        payload["recovery"]["targets"].append(target)
    return _json_diagnostic(payload, max_chars=4000)


def _extract_patch_anchor_lines(patch_text: str) -> list[str]:
    anchors: list[str] = []
    for raw_line in patch_text.splitlines():
        if not raw_line:
            continue
        if raw_line.startswith(("--- ", "+++ ", "*** ", "@@")):
            continue
        if raw_line[0] not in {" ", "-"}:
            continue
        anchor = raw_line[1:].strip()
        if len(anchor) < 6 or not re.search(r"[A-Za-z0-9_]", anchor):
            continue
        if anchor not in anchors:
            anchors.append(anchor)
        if len(anchors) >= 12:
            break
    return anchors


def _find_anchor_matches(lines: list[str], anchors: list[str]) -> list[tuple[int, str]]:
    matches: list[tuple[int, str]] = []
    for anchor in anchors:
        normalized_anchor = anchor.strip()
        for index, line in enumerate(lines, start=1):
            stripped = line.strip()
            if stripped == normalized_anchor or normalized_anchor in stripped:
                matches.append((index, stripped))
                break
        if len(matches) >= 6:
            break
    return matches


def _line_preview(lines: list[str], start: int, end: int, *, context: int = 2, max_lines: int = 14) -> list[dict[str, Any]]:
    if not lines:
        return []
    start_index = max(0, start - context)
    end_index = min(len(lines), max(end + context, start_index + 1))
    if end_index - start_index > max_lines:
        end_index = start_index + max_lines
    return [{"line": index + 1, "text": lines[index]} for index in range(start_index, end_index)]


def _line_excerpt(lines: list[str], line_number: int, *, context: int = 3, max_lines: int = 14) -> list[str]:
    if not lines:
        return []
    start_index = max(0, int(line_number) - 1 - context)
    end_index = min(len(lines), start_index + max_lines)
    return [f"{index + 1}: {lines[index]}" for index in range(start_index, end_index)]


def _line_excerpt_records(
    lines: list[str],
    line_number: int,
    *,
    context: int = 3,
    max_lines: int = 14,
) -> list[dict[str, Any]]:
    if not lines:
        return []
    start_index = max(0, int(line_number) - 1 - context)
    end_index = min(len(lines), start_index + max_lines)
    return [
        {
            "line": index + 1,
            "text": _truncate_text(lines[index], 260),
        }
        for index in range(start_index, end_index)
    ]


def _split_snapshot_lines(text: str | None) -> list[str]:
    if text is None:
        return []
    return text.splitlines()


def _line_count(text: str | None) -> int | None:
    if text is None:
        return None
    return len(text.splitlines())


def _sha256_text(text: str | None) -> str | None:
    if text is None:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _limit_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 80)].rstrip() + "\n[patch recovery context truncated by executor]"


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return text[: max(0, max_chars - 24)].rstrip() + " [truncated]"


def _json_diagnostic(payload: dict[str, Any], *, max_chars: int) -> str:
    text = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=False)
    if len(text) <= max_chars:
        return text
    recovery = payload.get("recovery")
    if isinstance(recovery, dict):
        recovery["truncated"] = True
        for target in recovery.get("targets") or []:
            if not isinstance(target, dict):
                continue
            if "excerpt_around_first_anchor" in target:
                target["excerpt_around_first_anchor"] = target["excerpt_around_first_anchor"][:4]
            if "current_file_start" in target:
                target["current_file_start"] = target["current_file_start"][:4]
            if "matching_anchors" in target:
                target["matching_anchors"] = target["matching_anchors"][:3]
    return json.dumps(payload, sort_keys=True, ensure_ascii=False)


def _dedupe_resolved_paths(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    deduped: list[Path] = []
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(path)
    return deduped


def main(argv: list[str] | None = None) -> int:
    del argv
    print("Use executors/file_executor.py or executors/document_executor.py.", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
