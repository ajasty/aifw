from __future__ import annotations

import argparse
from contextlib import redirect_stderr, redirect_stdout
import io
from pathlib import Path
import sys
from typing import Any, Callable

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from backend.config import load_workspace_backend_config
from backend.data.db import Database, DatabaseConfig
from cli import admin_tool
from executors.executor import BaseExecutorApp, BaseExecutorToolRunner
from executors.tool_support import ADMIN_TOOL_NAMES, GPT_EXECUTOR_TOOL_ALIASES, canonical_executor_tool_name


ADMIN_ADVERTISED_TOOL_NAMES = tuple(GPT_EXECUTOR_TOOL_ALIASES[name] for name in ADMIN_TOOL_NAMES)


class AdminExecutorToolRunner(BaseExecutorToolRunner):
    def __init__(
        self,
        *,
        roots: list[str],
        unsafe_full_access: bool,
        default_root: Path | None,
        database_config: DatabaseConfig,
    ) -> None:
        super().__init__(roots=roots, unsafe_full_access=unsafe_full_access, default_root=default_root)
        self._database = Database(database_config)
        self._database.initialize()

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del request_context
        canonical_name = _normalize_admin_tool_name(tool_name)
        if canonical_name == "admin.set_remote_alias":
            return self._capture(
                lambda: admin_tool._set_remote_alias(
                    self._database,
                    _required_text(arguments, "node_path"),
                    _required_text(arguments, "host"),
                    _required_int(arguments, "port"),
                    str(arguments.get("remote_path") or "/"),
                    str(arguments.get("label") or ""),
                )
            )
        if canonical_name == "admin.clear_remote_alias":
            return self._capture(
                lambda: admin_tool._clear_remote_alias(self._database, _required_text(arguments, "node_path"))
            )
        if canonical_name == "admin.resolve_remote_alias":
            return self._capture(
                lambda: admin_tool._resolve_remote_alias(self._database, _required_text(arguments, "node_path"))
            )
        if canonical_name == "admin.list_nodes":
            return self._capture(
                lambda: admin_tool._list_nodes(
                    self._database,
                    parent_ref=str(arguments.get("parent_node") or "0"),
                    recursive=_bool_arg(arguments.get("recursive"), default=False),
                    include_archived=_bool_arg(arguments.get("include_archived"), default=False),
                )
            )
        if canonical_name == "admin.dump_node":
            return self._capture(
                lambda: admin_tool._dump_node_subtree(
                    self._database,
                    source_ref=_required_text(arguments, "node_path"),
                    output=sys.stdout,
                    include_root=_bool_arg(arguments.get("include_root"), default=False),
                    include_archived=_bool_arg(arguments.get("include_archived"), default=False),
                )
            )
        if canonical_name == "admin.add_perm":
            return self._capture(
                lambda: admin_tool._change_perm(
                    self._database,
                    _required_text(arguments, "user_path"),
                    _required_text(arguments, "node_path"),
                    _required_text(arguments, "permission_set"),
                    add=True,
                )
            )
        if canonical_name == "admin.rm_perm":
            return self._capture(
                lambda: admin_tool._change_perm(
                    self._database,
                    _required_text(arguments, "user_path"),
                    _required_text(arguments, "node_path"),
                    _required_text(arguments, "permission_set"),
                    add=False,
                )
            )
        if canonical_name == "admin.list_perm":
            return self._capture(
                lambda: admin_tool._list_perms(self._database, str(arguments.get("node_path") or ""))
            )
        if canonical_name == "admin.create_user":
            return self._capture(
                lambda: admin_tool._create_user(
                    self._database,
                    _required_text(arguments, "login"),
                    str(arguments.get("name") or ""),
                    _role_text(arguments.get("role"), default="user"),
                    _required_text(arguments, "password"),
                )
            )
        if canonical_name == "admin.set_password":
            return self._capture(
                lambda: admin_tool._set_password(
                    self._database,
                    _required_text(arguments, "user_path"),
                    _required_text(arguments, "password"),
                )
            )
        if canonical_name == "admin.set_role":
            return self._capture(
                lambda: admin_tool._set_role(
                    self._database,
                    _required_text(arguments, "user_path"),
                    _role_text(arguments.get("role"), default="user"),
                )
            )
        if canonical_name == "admin.enable_user":
            return self._capture(
                lambda: admin_tool._set_user_disabled(
                    self._database,
                    _required_text(arguments, "user_path"),
                    disabled=False,
                )
            )
        if canonical_name == "admin.disable_user":
            return self._capture(
                lambda: admin_tool._set_user_disabled(
                    self._database,
                    _required_text(arguments, "user_path"),
                    disabled=True,
                )
            )
        if canonical_name == "admin.list_users":
            return self._capture(
                lambda: admin_tool._list_users(
                    self._database,
                    include_disabled=bool(arguments.get("include_disabled", False)),
                )
            )
        raise RuntimeError(f"Unsupported admin tool: {tool_name}")

    def supported_tools(self) -> list[str]:
        return list(ADMIN_ADVERTISED_TOOL_NAMES)

    @staticmethod
    def _capture(action: Callable[[], None]) -> dict[str, Any]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            action()
        return {
            "ok": True,
            "stdout": stdout.getvalue().strip(),
            "stderr": stderr.getvalue().strip(),
        }


class AdminExecutorApp(BaseExecutorApp):
    description = "Temporary privileged admin executor for workspace database operations"

    def supports_workspace_target(self) -> bool:
        return False

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--admin-config",
            type=Path,
            default=None,
            help="Optional database config YAML; defaults to --config",
        )

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> AdminExecutorToolRunner:
        return AdminExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
            database_config=_database_config_from_backend_config(args.admin_config or args.config),
        )

    def build_registration_payload(
        self,
        *,
        args: argparse.Namespace,
        runner: BaseExecutorToolRunner,
        roots: list[str],
        resolved,
    ) -> dict[str, object]:
        del resolved
        return {
            "name": str(args.name or "").strip() or "Admin",
            "scope": "global",
            "target_node_id": None,
            "allowed_roots": roots,
            "unsafe_full_access": bool(args.unsafe_full_access),
            "supported_tools": runner.supported_tools(),
            "executor_key": "admin",
            "description": "Temporary privileged admin executor for users, permissions, and remote aliases.",
        }

    def registration_label(self, *, registration: dict[str, object], resolved) -> str:
        del registration, resolved
        return "Admin executor attached to Global"


def _database_config_from_backend_config(config_path: Path | None) -> DatabaseConfig:
    loaded = load_workspace_backend_config(config_path) if config_path is not None else load_workspace_backend_config()
    backend = str(loaded.database.backend or "").strip().lower()
    if backend == "mysql":
        return DatabaseConfig.mysql(
            host=str(loaded.database.mysql_host or "127.0.0.1").strip() or "127.0.0.1",
            port=int(loaded.database.mysql_port or 3306),
            user=str(loaded.database.mysql_user or "").strip(),
            password=str(loaded.database.mysql_password or ""),
            database=str(loaded.database.mysql_database or "").strip(),
        )
    sqlite_path = loaded.database.sqlite_path
    if sqlite_path is None:
        raise RuntimeError("Admin executor SQLite backend requires a sqlite_path in config.")
    return DatabaseConfig.sqlite(sqlite_path)


def _normalize_admin_tool_name(tool_name: str) -> str:
    canonical = canonical_executor_tool_name(tool_name)
    aliases = {
        "admin.list_perms": "admin.list_perm",
        "admin_list_perms": "admin.list_perm",
    }
    return aliases.get(canonical, canonical)


def _required_text(arguments: dict[str, Any], name: str) -> str:
    text = str(arguments.get(name) or "").strip()
    if not text:
        raise RuntimeError(f"{name} is required.")
    return text


def _required_int(arguments: dict[str, Any], name: str) -> int:
    try:
        return int(arguments.get(name))
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be an integer.") from exc


def _bool_arg(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if not text:
        return default
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return bool(value)


def _role_text(value: object, *, default: str) -> str:
    role = str(value or default).strip().lower()
    if role not in {"admin", "agent", "agent_connector", "connector", "executor", "guest", "user"}:
        raise RuntimeError("role must be one of: admin, agent, agent_connector, connector, executor, guest, user.")
    return role


def main(argv: list[str] | None = None) -> int:
    return AdminExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
