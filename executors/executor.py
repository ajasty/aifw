from __future__ import annotations

import argparse
import base64
import getpass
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
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

try:
    from runtime_config import BACKEND_DEFAULT_HOST, BACKEND_DEFAULT_PORT
except ModuleNotFoundError:
    BACKEND_DEFAULT_HOST = "127.0.0.1"
    BACKEND_DEFAULT_PORT = 8765

from conversation_locator import ResolvedWorkspaceTarget, resolve_workspace_target
from patch_tools import apply_apply_patch, extract_patch_paths, is_apply_patch_format
from workspace_backend_config import load_workspace_backend_config
from workspace_transport.headless import ExecutorJSONConnection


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
        content = path.read_text(encoding="utf-8", errors="replace")
        return {"path": str(path), "content": content, "size": len(content)}

    def _write_file(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_path(arguments.get("path"))
        encoding = str(arguments.get("encoding") or "utf-8").strip().lower() or "utf-8"
        content = str(arguments.get("content") or "")
        if encoding in {"utf-8", "utf8", "text"}:
            data = content.encode("utf-8")
            resolved_encoding = "utf-8"
        elif encoding == "base64":
            try:
                data = base64.b64decode(content.encode("ascii"), validate=True)
            except Exception as exc:
                raise RuntimeError("file.write received invalid base64 content.") from exc
            resolved_encoding = "base64"
        else:
            raise RuntimeError("file.write encoding must be 'utf-8' or 'base64'.")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return {"path": str(path), "bytes_written": len(data), "encoding": resolved_encoding}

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
            raise RuntimeError("file.patch requires a non-empty patch.")
        if is_apply_patch_format(patch_text):
            changed_paths = apply_apply_patch(patch_text, resolve_path=self._resolve_path)
            primary_path = str(changed_paths[0]) if changed_paths else ""
            return {
                "path": primary_path,
                "paths": [str(path) for path in changed_paths],
                "patched": True,
            }
        path = self._resolve_patch_target(arguments, patch_text)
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
            raise RuntimeError(detail or f"patch exited with status {completed.returncode}")
        return {"path": str(path), "patched": True}

    def _resolve_patch_target(self, arguments: dict[str, Any], patch_text: str) -> Path:
        explicit_path = str(arguments.get("path") or "").strip()
        if explicit_path:
            return self._resolve_path(explicit_path)
        patch_paths = extract_patch_paths(patch_text)
        if len(patch_paths) == 1:
            return self._resolve_path(patch_paths[0])
        if not patch_paths:
            raise RuntimeError("file.patch requires a path or a patch body with a target file.")
        raise RuntimeError(
            "file.patch patch body references multiple files; provide an explicit path or use apply_patch format."
        )

    def _list_path(self, arguments: dict[str, Any]) -> dict[str, Any]:
        path = self._resolve_existing_path(arguments.get("path"))
        if path.is_file():
            return {"path": str(path), "entries": [{"name": path.name, "type": "file"}]}
        entries: list[dict[str, Any]] = []
        for entry in sorted(path.iterdir(), key=lambda item: item.name.lower()):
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
            raise RuntimeError("file.find requires a non-empty query or glob.")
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
            raise RuntimeError("file.search_text requires a non-empty query.")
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
            raise RuntimeError("shell.exec is only available in unsafe mode.")
        command = str(arguments.get("command") or "").strip()
        if not command:
            raise RuntimeError("shell.exec requires a non-empty command.")
        cwd_path = self._resolve_optional_path(arguments.get("cwd"))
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
            parser.add_argument("--node-id", type=int, default=None, help="Join a project/category/conversation by node ID")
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
        parser.add_argument("--unsafe-full-access", action="store_true", help="Allow unrestricted paths and shell.exec")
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


def main(argv: list[str] | None = None) -> int:
    del argv
    print("Use executors/file_executor.py or executors/document_executor.py.", flush=True)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
