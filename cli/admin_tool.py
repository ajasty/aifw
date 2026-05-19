from __future__ import annotations

import argparse
from dataclasses import asdict
import getpass
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any, TextIO


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))


from backend.auth import hash_password, normalize_login_name
from backend.config import load_workspace_backend_config
from backend.data.db import Database, DatabaseConfig, utc_now
from backend.data.repositories.change_event_repository import ChangeEventRepository
from backend.data.repositories.user_repository import UserRepository
from backend.data.schema import ensure_tree_node_stable_ids
from backend.services.workspace_access import TOP_PROJECT_NAME
from lib.remote_aliases import REMOTE_ALIAS_METADATA_KEY, normalize_remote_alias, remote_alias_metadata
from lib.stable_ids import generate_stable_id


VALID_RIGHTS = {"visibility", "browse", "join", "write", "admin", "moderate", "ownership"}
RIGHT_ALIASES = {
    "read": {"visibility", "browse"},
    "view": {"visibility", "browse"},
    "rw": {"visibility", "browse", "write"},
    "write": {"write"},
    "moderator": {"moderate"},
    "owner": {"visibility", "browse", "join", "write", "admin", "moderate", "ownership"},
    "full": {"visibility", "browse", "join", "write", "admin", "moderate", "ownership"},
    "all": {"visibility", "browse", "join", "write", "admin", "moderate", "ownership"},
}
MYSQL_DUMP_FORMAT = "aifw-admin-mysql-json-v1"
NODE_DUMP_FORMAT = "aifw-admin-node-subtree-v1"
ADMIN_CHANGE_EVENT_ORIGIN = "admin_tool"
VISIBILITY_CHANGED_EVENT = "workspace.visibility_changed"


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    try:
        config = _database_config_from_args(args)
        if args.command == "dump_db":
            _dump_db(config, sys.stdout)
        elif args.command == "restore_db":
            _restore_db(config, sys.stdin, replace=bool(args.replace))
        else:
            database = Database(config)
            database.initialize()
            _dispatch_database_command(database, args)
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Administrative tools for the workspace backend database")
    parser.add_argument("--config", type=Path, default=None, help="Optional backend YAML config path")
    parser.add_argument("--backend", choices=("sqlite", "mysql"), default=None, help="Override storage backend")
    parser.add_argument("--db", type=Path, default=None, help="SQLite database path override")
    parser.add_argument("--mysql-host", default=None)
    parser.add_argument("--mysql-port", type=int, default=None)
    parser.add_argument("--mysql-user", default=None)
    parser.add_argument("--mysql-password", default=None)
    parser.add_argument("--mysql-database", default=None)

    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("dump_db", help="Write a SQLite SQL dump or MySQL JSON dump to stdout")

    restore_parser = subparsers.add_parser("restore_db", help="Read a SQLite SQL dump or MySQL JSON dump from stdin")
    restore_parser.add_argument(
        "--replace",
        action="store_true",
        help="Replace the SQLite database file or clear MySQL tables before restoring",
    )

    list_nodes_parser = subparsers.add_parser("list_nodes", help="List tree nodes below a parent")
    list_nodes_parser.add_argument("parent_node", nargs="?", default="top", help="Parent path, node id, or 'top'")
    list_nodes_parser.add_argument("--recursive", action="store_true", help="List the full descendant subtree")
    list_nodes_parser.add_argument(
        "--include-archived",
        action="store_true",
        help="Include archived conversations when listing nodes",
    )

    dump_node_parser = subparsers.add_parser(
        "dump_node",
        help="Write a recursive JSON dump of a node's children to stdout",
    )
    dump_node_parser.add_argument("node_path", help="Source node path, integer id, or stable node id")
    dump_node_parser.add_argument(
        "--include-root",
        action="store_true",
        help="Include the selected node itself instead of only its children",
    )
    dump_node_parser.add_argument(
        "--include-archived",
        action="store_true",
        help="Include archived conversations in the subtree dump",
    )

    restore_node_parser = subparsers.add_parser(
        "restore_node",
        help="Restore a node-subtree JSON dump below a target path",
    )
    restore_node_parser.add_argument(
        "target_path",
        help="Existing project/category path, or a new category path below an existing project/category",
    )
    restore_node_parser.add_argument(
        "--replace",
        action="store_true",
        help="Delete existing children under the target path before restoring",
    )

    subparsers.add_parser("migrate_node_ids", help="Backfill missing stable node IDs")

    set_remote_parser = subparsers.add_parser("set_remote_alias", help="Attach a lazy remote alias to a node")
    set_remote_parser.add_argument("node_path", help="Local node path, integer id, or stable node id")
    set_remote_parser.add_argument("host", help="Remote backend host")
    set_remote_parser.add_argument("port", type=int, help="Remote backend port")
    set_remote_parser.add_argument("--remote-path", default="/", help="Remote path to mount, default /")
    set_remote_parser.add_argument("--label", default="", help="Optional display label for the remote")

    clear_remote_parser = subparsers.add_parser("clear_remote_alias", help="Remove a remote alias from a node")
    clear_remote_parser.add_argument("node_path", help="Local node path, integer id, or stable node id")

    resolve_remote_parser = subparsers.add_parser("resolve_remote_alias", help="Print a node's remote alias endpoint")
    resolve_remote_parser.add_argument("node_path", help="Local node path, integer id, or stable node id")

    add_perm_parser = subparsers.add_parser("add_perm", help="Grant rights from a user to a node")
    add_perm_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")
    add_perm_parser.add_argument("node_path", help="Node path or node id to modify")
    add_perm_parser.add_argument("permission_set", help="Comma/space separated rights, or aliases like read/rw/full")

    rm_perm_parser = subparsers.add_parser("rm_perm", help="Remove rights from a user to a node")
    rm_perm_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")
    rm_perm_parser.add_argument("node_path", help="Node path or node id to modify")
    rm_perm_parser.add_argument("permission_set", help="Comma/space separated rights, or aliases like read/rw/full")

    list_perms_parser = subparsers.add_parser("list_perms", help="List access-group grants")
    list_perms_parser.add_argument("node_path", nargs="?", default="", help="Optional node path or id filter")

    list_users_parser = subparsers.add_parser("list_users", help="List login users")
    list_users_parser.add_argument("--disabled", action="store_true", help="Include disabled users")

    create_user_parser = subparsers.add_parser("create_user", help="Create a login user")
    create_user_parser.add_argument("login", help="Login name")
    create_user_parser.add_argument("--name", default="", help="Display name; defaults to login")
    create_user_parser.add_argument(
        "--role",
        choices=("admin", "agent", "agent_connector", "connector", "executor", "guest", "user"),
        default="user",
    )

    create_connector_parser = subparsers.add_parser("create_connector", help="Create a dial-in workspace connector login")
    create_connector_parser.add_argument("login", help="Connector login name")
    create_connector_parser.add_argument("--name", default="", help="Display name; defaults to login")
    create_connector_parser.add_argument("--password", default="", help="Password; prompts securely if omitted")

    create_connector_parser = subparsers.add_parser("create_agent_connector", help="Create an agent-connector login")
    create_connector_parser.add_argument("login", help="Connector login name")
    create_connector_parser.add_argument("--name", default="", help="Display name; defaults to login")
    create_connector_parser.add_argument("--password", default="", help="Password; prompts securely if omitted")
    create_user_parser.add_argument("--password", default="", help="Password; prompts securely if omitted")

    set_password_parser = subparsers.add_parser("set_password", help="Set a login user's password")
    set_password_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")
    set_password_parser.add_argument("--password", default="", help="Password; prompts securely if omitted")

    set_role_parser = subparsers.add_parser("set_role", help="Set a login user's role")
    set_role_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")
    set_role_parser.add_argument(
        "role",
        choices=("admin", "agent", "agent_connector", "connector", "executor", "guest", "user"),
    )

    add_credentials_parser = subparsers.add_parser(
        "add_credentials",
        aliases=("add_credential",),
        help="Add or replace account-level credential JSON on a login user",
    )
    add_credentials_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")
    add_credentials_parser.add_argument(
        "credentials_json",
        help="Credential JSON object or array. Entries require name or grantor.",
    )

    enable_user_parser = subparsers.add_parser("enable_user", help="Enable a disabled login user")
    enable_user_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")

    disable_user_parser = subparsers.add_parser("disable_user", help="Disable a login user")
    disable_user_parser.add_argument("user_path", help="User login, user id, or user path ending in the login")

    return parser


def _database_config_from_args(args: argparse.Namespace) -> DatabaseConfig:
    loaded_config = load_workspace_backend_config(args.config) if args.config is not None else load_workspace_backend_config()
    if args.backend:
        backend_kind = str(args.backend).strip().lower()
    elif args.db is not None:
        backend_kind = "sqlite"
    else:
        backend_kind = str(loaded_config.database.backend).strip().lower()
    if backend_kind == "mysql":
        return DatabaseConfig.mysql(
            host=str(args.mysql_host or loaded_config.database.mysql_host).strip() or "127.0.0.1",
            port=int(args.mysql_port or loaded_config.database.mysql_port),
            user=str(args.mysql_user or loaded_config.database.mysql_user or "").strip(),
            password=str(args.mysql_password or loaded_config.database.mysql_password or ""),
            database=str(args.mysql_database or loaded_config.database.mysql_database or "").strip(),
        )
    sqlite_path = args.db or loaded_config.database.sqlite_path
    if sqlite_path is None:
        raise ValueError("A SQLite database path is required.")
    return DatabaseConfig.sqlite(Path(sqlite_path))


def _dispatch_database_command(database: Database, args: argparse.Namespace) -> None:
    if args.command == "list_nodes":
        _list_nodes(
            database,
            parent_ref=str(args.parent_node),
            recursive=bool(args.recursive),
            include_archived=bool(args.include_archived),
        )
    elif args.command == "migrate_node_ids":
        _migrate_node_ids(database)
    elif args.command == "dump_node":
        _dump_node_subtree(
            database,
            source_ref=args.node_path,
            output=sys.stdout,
            include_root=bool(args.include_root),
            include_archived=bool(args.include_archived),
        )
    elif args.command == "restore_node":
        _restore_node_subtree(database, target_path=args.target_path, input_stream=sys.stdin, replace=bool(args.replace))
    elif args.command == "set_remote_alias":
        _set_remote_alias(database, args.node_path, args.host, int(args.port), args.remote_path, args.label)
    elif args.command == "clear_remote_alias":
        _clear_remote_alias(database, args.node_path)
    elif args.command == "resolve_remote_alias":
        _resolve_remote_alias(database, args.node_path)
    elif args.command == "add_perm":
        _change_perm(database, args.user_path, args.node_path, args.permission_set, add=True)
    elif args.command == "rm_perm":
        _change_perm(database, args.user_path, args.node_path, args.permission_set, add=False)
    elif args.command == "list_perms":
        _list_perms(database, str(args.node_path or ""))
    elif args.command == "list_users":
        _list_users(database, include_disabled=bool(args.disabled))
    elif args.command == "create_user":
        _create_user(database, args.login, args.name, args.role, args.password)
    elif args.command == "create_connector":
        _create_user(database, args.login, args.name, "connector", args.password)
    elif args.command == "create_agent_connector":
        _create_user(database, args.login, args.name, "agent_connector", args.password)
    elif args.command == "set_password":
        _set_password(database, args.user_path, args.password)
    elif args.command == "set_role":
        _set_role(database, args.user_path, args.role)
    elif args.command in {"add_credentials", "add_credential"}:
        _add_credentials(database, args.user_path, args.credentials_json)
    elif args.command == "enable_user":
        _set_user_disabled(database, args.user_path, disabled=False)
    elif args.command == "disable_user":
        _set_user_disabled(database, args.user_path, disabled=True)
    else:
        raise ValueError(f"Unknown command: {args.command}")


def _append_workspace_change_event(
    database: Database,
    reason: str,
    *,
    project_id: int | None = None,
    node_id: int | None = None,
) -> None:
    payload: dict[str, object] = {"reason": reason}
    if project_id is not None:
        payload["project_id"] = project_id
    if node_id is not None:
        payload["node_id"] = node_id
    _append_change_event(database, "workspace.changed", payload)


def _append_visibility_change_event(
    database: Database,
    reason: str,
    *,
    affected_user_ids: list[int],
    changed_rights: list[str] | None = None,
) -> None:
    payload: dict[str, object] = {
        "reason": reason,
        "affected_user_ids": affected_user_ids,
    }
    if changed_rights is not None:
        payload["changed_rights"] = list(changed_rights)
    _append_change_event(database, VISIBILITY_CHANGED_EVENT, payload)


def _append_change_event(database: Database, event_name: str, payload: dict[str, object]) -> None:
    ChangeEventRepository(database).append(
        origin_server_id=ADMIN_CHANGE_EVENT_ORIGIN,
        event_name=event_name,
        payload=payload,
    )


def _dump_db(config: DatabaseConfig, output: TextIO) -> None:
    if config.backend == "mysql":
        _dump_mysql_db(config, output)
        return
    _dump_sqlite_db(config, output)


def _dump_sqlite_db(config: DatabaseConfig, output: TextIO) -> None:
    path = _sqlite_path(config)
    if not path.exists():
        raise FileNotFoundError(f"SQLite database was not found: {path}")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        for line in conn.iterdump():
            output.write(line)
            output.write("\n")
    finally:
        conn.close()


def _restore_db(config: DatabaseConfig, input_stream: TextIO, *, replace: bool) -> None:
    if config.backend == "mysql":
        _restore_mysql_db(config, input_stream, replace=replace)
        return
    _restore_sqlite_db(config, input_stream, replace=replace)


def _restore_sqlite_db(config: DatabaseConfig, input_stream: TextIO, *, replace: bool) -> None:
    path = _sqlite_path(config)
    script = input_stream.read()
    if not script.strip():
        raise ValueError("No SQL restore input was provided on stdin.")
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        if not replace and not _sqlite_database_is_empty(path):
            raise ValueError(f"Database already exists and is not empty: {path}. Use --replace to overwrite it.")
        if replace:
            path.unlink()
    conn = sqlite3.connect(path)
    try:
        conn.executescript(script)
        conn.commit()
    finally:
        conn.close()
    print(f"restored {path}", file=sys.stderr)


def _dump_mysql_db(config: DatabaseConfig, output: TextIO) -> None:
    database = Database(config)
    with database.connection() as conn:
        tables = _mysql_table_names(conn)
        payload: dict[str, object] = {
            "format": MYSQL_DUMP_FORMAT,
            "backend": "mysql",
            "generated_at": utc_now(),
            "tables": [],
        }
        dump_tables: list[dict[str, object]] = []
        for table in tables:
            columns = _mysql_column_names(conn, table)
            if not columns:
                continue
            select_columns = ", ".join(_quote_mysql_identifier(column) for column in columns)
            rows = conn.execute(f"SELECT {select_columns} FROM {_quote_mysql_identifier(table)}").fetchall()
            dump_tables.append(
                {
                    "name": table,
                    "columns": columns,
                    "rows": [
                        [_json_dump_value(_row_value(row, column)) for column in columns]
                        for row in rows
                    ],
                }
            )
        payload["tables"] = dump_tables
    json.dump(payload, output, ensure_ascii=False, indent=2)
    output.write("\n")


def _restore_mysql_db(config: DatabaseConfig, input_stream: TextIO, *, replace: bool) -> None:
    if not replace:
        raise ValueError("MySQL restore requires --replace so existing rows are not merged accidentally.")
    input_text = input_stream.read()
    if not input_text.strip():
        raise ValueError("No MySQL JSON restore input was provided on stdin.")
    try:
        payload = json.loads(input_text)
    except json.JSONDecodeError as exc:
        raise ValueError("MySQL restore expects a JSON dump produced by dump_db.") from exc
    if not isinstance(payload, dict) or payload.get("format") != MYSQL_DUMP_FORMAT:
        raise ValueError(f"MySQL restore expects format {MYSQL_DUMP_FORMAT!r}.")
    raw_tables = payload.get("tables")
    if not isinstance(raw_tables, list):
        raise ValueError("MySQL restore dump is missing a tables list.")

    database = Database(config)
    database.initialize()
    with database.connection() as conn:
        existing_tables = _mysql_table_names(conn)
        existing_table_set = set(existing_tables)
        normalized_tables: list[tuple[str, list[str], list[list[object]]]] = []
        for raw_table in raw_tables:
            if not isinstance(raw_table, dict):
                raise ValueError("MySQL restore table entries must be objects.")
            table_name = _mysql_dump_text(raw_table.get("name"), "table name")
            if table_name not in existing_table_set:
                raise ValueError(f"MySQL restore table {table_name!r} does not exist in the target schema.")
            columns = _mysql_dump_text_list(raw_table.get("columns"), f"{table_name} columns")
            rows = raw_table.get("rows")
            if not isinstance(rows, list):
                raise ValueError(f"MySQL restore table {table_name!r} is missing a rows list.")
            current_columns = set(_mysql_column_names(conn, table_name))
            missing_columns = [column for column in columns if column not in current_columns]
            if missing_columns:
                raise ValueError(
                    f"MySQL restore table {table_name!r} has unknown columns: {', '.join(missing_columns)}"
                )
            param_sets: list[list[object]] = []
            for raw_row in rows:
                if not isinstance(raw_row, list):
                    raise ValueError(f"MySQL restore row for table {table_name!r} must be a list.")
                if len(raw_row) != len(columns):
                    raise ValueError(f"MySQL restore row for table {table_name!r} has the wrong column count.")
                param_sets.append(list(raw_row))
            normalized_tables.append((table_name, columns, param_sets))

        conn.execute("SET FOREIGN_KEY_CHECKS = 0")
        try:
            for table in existing_tables:
                conn.execute(f"DELETE FROM {_quote_mysql_identifier(table)}")
            for table_name, columns, param_sets in normalized_tables:
                if not columns or not param_sets:
                    continue
                placeholders = ", ".join("?" for _ in columns)
                column_sql = ", ".join(_quote_mysql_identifier(column) for column in columns)
                insert_sql = (
                    f"INSERT INTO {_quote_mysql_identifier(table_name)} ({column_sql}) "
                    f"VALUES ({placeholders})"
                )
                conn.executemany(insert_sql, param_sets)
        finally:
            conn.execute("SET FOREIGN_KEY_CHECKS = 1")
    print(f"restored {database.display_name}", file=sys.stderr)


def _dump_node_subtree(
    database: Database,
    *,
    source_ref: str,
    output: TextIO,
    include_root: bool,
    include_archived: bool,
) -> None:
    with database.connection() as conn:
        rows = _load_visible_tree_rows(conn, include_archived=include_archived)
        rows_by_id = {int(_row_value(row, "id")): row for row in rows}
        source = None if _is_top_ref(source_ref) else _resolve_node_ref(rows, source_ref)
        source_id = 0 if source is None else int(_row_value(source, "id"))
        payload: dict[str, object] = {
            "format": NODE_DUMP_FORMAT,
            "generated_at": utc_now(),
            "source": {
                "path": "top" if source is None else _node_path(rows_by_id, source_id),
                "id": source_id,
                "stable_id": "" if source is None else str(_row_value(source, "stable_id") or ""),
                "node_type": "root" if source is None else str(_row_value(source, "node_type")),
                "title": "Everything" if source is None else str(_row_value(source, "title")),
            },
            "include_root": include_root,
            "stop_at_aliases": True,
            "nodes": [],
        }
        dump_nodes: list[dict[str, object]] = []
        for row, dump_id, parent_dump_id in _dumpable_subtree_rows(rows, source, include_root=include_root):
            node_payload = _dump_tree_node_payload(row, dump_id=dump_id, parent_dump_id=parent_dump_id)
            if str(_row_value(row, "node_type")) == "conversation":
                node_payload["conversation"] = _dump_conversation_payload(conn, int(_row_value(row, "id")))
            dump_nodes.append(node_payload)
        payload["nodes"] = dump_nodes
    json.dump(payload, output, ensure_ascii=False, indent=2)
    output.write("\n")


def _restore_node_subtree(
    database: Database,
    *,
    target_path: str,
    input_stream: TextIO,
    replace: bool,
) -> None:
    input_text = input_stream.read()
    if not input_text.strip():
        raise ValueError("No node subtree JSON restore input was provided on stdin.")
    try:
        payload = json.loads(input_text)
    except json.JSONDecodeError as exc:
        raise ValueError("restore_node expects a JSON dump produced by dump_node.") from exc
    if not isinstance(payload, dict) or payload.get("format") != NODE_DUMP_FORMAT:
        raise ValueError(f"restore_node expects format {NODE_DUMP_FORMAT!r}.")
    raw_nodes = payload.get("nodes")
    if not isinstance(raw_nodes, list):
        raise ValueError("Node subtree dump is missing a nodes list.")

    with database.connection() as conn:
        target = _ensure_restore_target_path(conn, target_path)
        if _is_alias_boundary(target):
            raise ValueError("Cannot restore below an alias node.")
        target_id = int(_row_value(target, "id"))
        project_id = int(_row_value(target, "project_id"))
        if replace:
            for child in _children(_load_visible_tree_rows(conn, include_archived=True), target_id):
                conn.execute("DELETE FROM tree_nodes WHERE id = ?", (int(_row_value(child, "id")),))

        node_id_by_dump_id: dict[str, int] = {}
        message_id_by_source_id: dict[int, int] = {}
        agent_instance_id_by_source_id: dict[int, int] = {}
        restored_count = 0
        for raw_node in raw_nodes:
            if not isinstance(raw_node, dict):
                raise ValueError("Node subtree dump entries must be objects.")
            dump_id = _node_dump_required_text(raw_node.get("dump_id"), "dump_id")
            parent_dump_id = str(raw_node.get("parent_dump_id") or "").strip()
            if parent_dump_id and parent_dump_id not in node_id_by_dump_id:
                raise ValueError(f"Node subtree dump parent {parent_dump_id!r} appears after its child.")
            parent_id = node_id_by_dump_id[parent_dump_id] if parent_dump_id else target_id
            node_id = _insert_restored_tree_node(conn, project_id=project_id, parent_id=parent_id, entry=raw_node)
            node_id_by_dump_id[dump_id] = node_id
            restored_count += 1
            if str(raw_node.get("node_type") or "").strip() == "conversation":
                _restore_conversation_payload(
                    conn,
                    project_id=project_id,
                    tree_node_id=node_id,
                    node_title=str(raw_node.get("title") or "New Chat"),
                    payload=raw_node.get("conversation"),
                    message_id_by_source_id=message_id_by_source_id,
                    agent_instance_id_by_source_id=agent_instance_id_by_source_id,
                )
    _append_workspace_change_event(database, "node_restored")
    print(f"restored {restored_count} node(s) under {target_path}", file=sys.stderr)


def _sqlite_path(config: DatabaseConfig) -> Path:
    if config.backend != "sqlite" or config.sqlite_path is None:
        raise ValueError("A SQLite database path is required.")
    return Path(config.sqlite_path)


def _mysql_table_names(conn: Any) -> list[str]:
    rows = conn.execute(
        """
        SELECT TABLE_NAME AS table_name
        FROM information_schema.tables
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_TYPE = 'BASE TABLE'
        ORDER BY TABLE_NAME
        """
    ).fetchall()
    return [str(_row_value(row, "table_name")) for row in rows]


def _mysql_column_names(conn: Any, table_name: str) -> list[str]:
    rows = conn.execute(
        """
        SELECT COLUMN_NAME AS column_name
        FROM information_schema.columns
        WHERE TABLE_SCHEMA = DATABASE()
          AND TABLE_NAME = ?
        ORDER BY ORDINAL_POSITION
        """,
        (table_name,),
    ).fetchall()
    return [str(_row_value(row, "column_name")) for row in rows]


def _quote_mysql_identifier(value: str) -> str:
    return f"`{value.replace('`', '``')}`"


def _json_dump_value(value: object) -> object:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    return str(value)


def _mysql_dump_text(value: object, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"MySQL restore dump has an empty {label}.")
    return text


def _mysql_dump_text_list(value: object, label: str) -> list[str]:
    if not isinstance(value, list):
        raise ValueError(f"MySQL restore dump {label} must be a list.")
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text:
            raise ValueError(f"MySQL restore dump {label} contains an empty value.")
        result.append(text)
    return result


def _dumpable_subtree_rows(rows: list[Any], source: Any, *, include_root: bool) -> list[tuple[Any, str, str | None]]:
    rows_by_parent: dict[int | None, list[Any]] = {}
    for row in rows:
        rows_by_parent.setdefault(_parent_id(row), []).append(row)
    selected: list[tuple[Any, str, str | None]] = []

    def visit(row: Any, parent_dump_id: str | None) -> None:
        dump_id = f"n{len(selected) + 1}"
        selected.append((row, dump_id, parent_dump_id))
        if _is_alias_boundary(row):
            return
        node_id = int(_row_value(row, "id"))
        for child in rows_by_parent.get(node_id, []):
            visit(child, dump_id)

    if source is None:
        for child in rows_by_parent.get(None, []):
            visit(child, None)
    elif include_root:
        visit(source, None)
    elif not _is_alias_boundary(source):
        for child in rows_by_parent.get(int(_row_value(source, "id")), []):
            visit(child, None)
    return selected


def _dump_tree_node_payload(row: Any, *, dump_id: str, parent_dump_id: str | None) -> dict[str, object]:
    metadata = _metadata_from_row(row)
    return {
        "dump_id": dump_id,
        "parent_dump_id": parent_dump_id,
        "source_id": int(_row_value(row, "id")),
        "source_stable_id": str(_row_value(row, "stable_id") or ""),
        "source_parent_id": _row_value(row, "parent_id"),
        "node_type": str(_row_value(row, "node_type")),
        "title": str(_row_value(row, "title")),
        "sort_order": int(_row_value(row, "sort_order") or 0),
        "metadata_json": metadata,
        "alias_boundary": REMOTE_ALIAS_METADATA_KEY in metadata,
        "created_at": str(_row_value(row, "created_at") or ""),
        "updated_at": str(_row_value(row, "updated_at") or ""),
    }


def _dump_conversation_payload(conn: Any, tree_node_id: int) -> dict[str, object] | None:
    row = conn.execute("SELECT * FROM conversations WHERE tree_node_id = ?", (tree_node_id,)).fetchone()
    if row is None:
        return None
    conversation = _row_to_json_dict(row)
    conversation_id = int(_row_value(row, "id"))
    conversation["agent_instances"] = [
        _row_to_json_dict(item)
        for item in conn.execute(
            """
            SELECT * FROM agent_instances
            WHERE conversation_id = ?
            ORDER BY sort_order ASC, id ASC
            """,
            (conversation_id,),
        ).fetchall()
    ]
    conversation["messages"] = [
        _row_to_json_dict(item)
        for item in conn.execute(
            """
            SELECT * FROM messages
            WHERE conversation_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (conversation_id,),
        ).fetchall()
    ]
    conversation["conversation_summaries"] = [
        _row_to_json_dict(item)
        for item in conn.execute(
            """
            SELECT * FROM conversation_summaries
            WHERE conversation_id = ?
            ORDER BY created_at ASC, id ASC
            """,
            (conversation_id,),
        ).fetchall()
    ]
    return conversation


def _ensure_restore_target_path(conn: Any, target_path: str) -> Any:
    rows = _load_visible_tree_rows(conn, include_archived=True)
    try:
        existing = _resolve_node_ref(rows, target_path)
    except LookupError:
        existing = None
    if existing is not None:
        _require_restore_container(existing)
        return existing

    segments = [segment.strip() for segment in re.split(r"[/\\]+", str(target_path or "")) if segment.strip()]
    if segments and _is_top_ref(segments[0]):
        segments = segments[1:]
    if not segments:
        raise ValueError("restore_node target path must name a project or category.")

    current_parent_id: int | None = None
    current: Any = None
    for segment in segments:
        matches = [
            row
            for row in rows
            if _parent_id(row) == current_parent_id and _title_key(_row_value(row, "title")) == _title_key(segment)
        ]
        if len(matches) > 1:
            ids = ", ".join(str(_row_value(row, "id")) for row in matches)
            raise ValueError(f"Target path {target_path!r} is ambiguous at segment {segment!r}; matching ids: {ids}")
        if matches:
            current = matches[0]
            _require_restore_container(current)
        else:
            if current is None:
                raise LookupError(
                    f"Target path {target_path!r} must start with an existing project; missing {segment!r}."
                )
            _require_restore_container(current)
            current = _insert_restore_category(
                conn,
                project_id=int(_row_value(current, "project_id")),
                parent_id=int(_row_value(current, "id")),
                title=segment,
            )
            rows.append(current)
        current_parent_id = int(_row_value(current, "id"))
    if current is None:
        raise LookupError(f"Target path {target_path!r} was not found.")
    return current


def _require_restore_container(row: Any) -> None:
    node_type = str(_row_value(row, "node_type"))
    if node_type not in {"project", "category"}:
        raise ValueError("restore_node target must be a project or category node.")


def _insert_restore_category(conn: Any, *, project_id: int, parent_id: int, title: str) -> Any:
    timestamp = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO tree_nodes (
            stable_id, project_id, parent_id, access_group_id, node_type, title, sort_order,
            metadata_json, created_at, updated_at
        )
        VALUES (?, ?, ?, NULL, 'category', ?, ?, '{}', ?, ?)
        """,
        (
            _next_stable_node_id(conn),
            project_id,
            parent_id,
            title,
            _next_sort_order_for_parent(conn, project_id=project_id, parent_id=parent_id),
            timestamp,
            timestamp,
        ),
    )
    node_id = int(cursor.lastrowid)
    return conn.execute("SELECT * FROM tree_nodes WHERE id = ?", (node_id,)).fetchone()


def _insert_restored_tree_node(conn: Any, *, project_id: int, parent_id: int, entry: dict[str, object]) -> int:
    raw_node_type = str(entry.get("node_type") or "").strip()
    node_type = "category" if raw_node_type == "project" else raw_node_type
    if node_type not in {"category", "conversation"}:
        raise ValueError(f"Cannot restore unsupported node type {raw_node_type!r}.")
    title = _node_dump_required_text(entry.get("title"), "title")
    raw_metadata = entry.get("metadata_json")
    metadata = raw_metadata if isinstance(raw_metadata, dict) else {}
    timestamp = utc_now()
    created_at = str(entry.get("created_at") or timestamp)
    updated_at = str(entry.get("updated_at") or timestamp)
    cursor = conn.execute(
        """
        INSERT INTO tree_nodes (
            stable_id, project_id, parent_id, access_group_id, node_type, title, sort_order,
            metadata_json, created_at, updated_at
        )
        VALUES (?, ?, ?, NULL, ?, ?, ?, ?, ?, ?)
        """,
        (
            _next_stable_node_id(conn),
            project_id,
            parent_id,
            node_type,
            title,
            _next_sort_order_for_parent(conn, project_id=project_id, parent_id=parent_id),
            json.dumps(metadata, sort_keys=True),
            created_at,
            updated_at,
        ),
    )
    return int(cursor.lastrowid)


def _restore_conversation_payload(
    conn: Any,
    *,
    project_id: int,
    tree_node_id: int,
    node_title: str,
    payload: object,
    message_id_by_source_id: dict[int, int],
    agent_instance_id_by_source_id: dict[int, int],
) -> int:
    conversation = payload if isinstance(payload, dict) else {}
    timestamp = utc_now()
    cursor = conn.execute(
        """
        INSERT INTO conversations (
            project_id, tree_node_id, title, created_by_user_id, model, system_prompt,
            model_override, response_profile_override, reasoning_effort_override,
            instruction_override, temperature_override,
            inherits_project_defaults, allow_remote_file_tools, apply_global_agent_instructions,
            disabled_global_executor_keys_json, auto_compress_enabled, auto_compress_threshold_chars,
            summary_agent_id, remote_conversation_id, created_at, updated_at, archived
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            project_id,
            tree_node_id,
            str(conversation.get("title") or node_title or "New Chat"),
            _existing_id_or_none(conn, "users", conversation.get("created_by_user_id")),
            str(conversation.get("model") or ""),
            str(conversation.get("system_prompt") or ""),
            _optional_text(conversation.get("model_override")),
            _optional_text(conversation.get("response_profile_override")),
            _optional_text(conversation.get("reasoning_effort_override")),
            _optional_text(conversation.get("instruction_override")),
            conversation.get("temperature_override"),
            _int_bool(conversation.get("inherits_project_defaults"), default=1),
            _int_bool(conversation.get("allow_remote_file_tools"), default=0),
            _int_bool(conversation.get("apply_global_agent_instructions"), default=0),
            _optional_json_text(conversation.get("disabled_global_executor_keys_json")) or "[]",
            _int_bool(conversation.get("auto_compress_enabled"), default=0),
            int(conversation.get("auto_compress_threshold_chars") or 65536),
            _existing_id_or_none(conn, "agents", conversation.get("summary_agent_id")),
            _optional_text(conversation.get("remote_conversation_id")),
            str(conversation.get("created_at") or timestamp),
            str(conversation.get("updated_at") or timestamp),
            _int_bool(conversation.get("archived"), default=0),
        ),
    )
    conversation_id = int(cursor.lastrowid)
    _restore_agent_instances(
        conn,
        conversation_id=conversation_id,
        rows=conversation.get("agent_instances"),
        agent_instance_id_by_source_id=agent_instance_id_by_source_id,
    )
    _restore_messages(
        conn,
        conversation_id=conversation_id,
        rows=conversation.get("messages"),
        message_id_by_source_id=message_id_by_source_id,
        agent_instance_id_by_source_id=agent_instance_id_by_source_id,
    )
    _restore_conversation_summaries(
        conn,
        conversation_id=conversation_id,
        rows=conversation.get("conversation_summaries"),
        message_id_by_source_id=message_id_by_source_id,
    )
    return conversation_id


def _restore_agent_instances(
    conn: Any,
    *,
    conversation_id: int,
    rows: object,
    agent_instance_id_by_source_id: dict[int, int],
) -> None:
    if not isinstance(rows, list):
        return
    timestamp = utc_now()
    for row in rows:
        if not isinstance(row, dict):
            continue
        agent_id = _existing_id_or_none(conn, "agents", row.get("agent_id"))
        if agent_id is None:
            continue
        cursor = conn.execute(
            """
            INSERT INTO agent_instances (
                conversation_id, agent_id, sort_order, is_active, openai_response_id, state_json,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                agent_id,
                int(row.get("sort_order") or 0),
                _int_bool(row.get("is_active"), default=0),
                _optional_text(row.get("openai_response_id")),
                _optional_json_text(row.get("state_json")),
                str(row.get("created_at") or timestamp),
                str(row.get("updated_at") or timestamp),
            ),
        )
        source_id = _optional_int(row.get("id"))
        if source_id is not None:
            agent_instance_id_by_source_id[source_id] = int(cursor.lastrowid)


def _restore_messages(
    conn: Any,
    *,
    conversation_id: int,
    rows: object,
    message_id_by_source_id: dict[int, int],
    agent_instance_id_by_source_id: dict[int, int],
) -> None:
    if not isinstance(rows, list):
        return
    timestamp = utc_now()
    for row in rows:
        if not isinstance(row, dict):
            continue
        source_agent_instance_id = _optional_int(row.get("agent_instance_id"))
        cursor = conn.execute(
            """
            INSERT INTO messages (
                conversation_id, role, content_markdown, user_id, agent_instance_id, agent_name_snapshot,
                content_structured_json, status, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                str(row.get("role") or "user"),
                str(row.get("content_markdown") or ""),
                _existing_id_or_none(conn, "users", row.get("user_id")),
                agent_instance_id_by_source_id.get(source_agent_instance_id or -1),
                _optional_text(row.get("agent_name_snapshot")),
                _optional_json_text(row.get("content_structured_json")),
                str(row.get("status") or "complete"),
                str(row.get("created_at") or timestamp),
                str(row.get("updated_at") or timestamp),
            ),
        )
        source_id = _optional_int(row.get("id"))
        if source_id is not None:
            message_id_by_source_id[source_id] = int(cursor.lastrowid)


def _restore_conversation_summaries(
    conn: Any,
    *,
    conversation_id: int,
    rows: object,
    message_id_by_source_id: dict[int, int],
) -> None:
    if not isinstance(rows, list):
        return
    timestamp = utc_now()
    for row in rows:
        if not isinstance(row, dict):
            continue
        source_through_message_id = _optional_int(row.get("through_message_id"))
        conn.execute(
            """
            INSERT INTO conversation_summaries (
                conversation_id, summary_markdown, manual_append_markdown, through_message_id,
                created_by_agent_id, created_by_agent_name, status, error_text, created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                conversation_id,
                str(row.get("summary_markdown") or ""),
                str(row.get("manual_append_markdown") or ""),
                message_id_by_source_id.get(source_through_message_id or -1, 0),
                _existing_id_or_none(conn, "agents", row.get("created_by_agent_id")),
                str(row.get("created_by_agent_name") or ""),
                str(row.get("status") or "complete"),
                _optional_text(row.get("error_text")),
                str(row.get("created_at") or timestamp),
                str(row.get("updated_at") or timestamp),
            ),
        )


def _next_sort_order_for_parent(conn: Any, *, project_id: int, parent_id: int | None) -> int:
    row = conn.execute(
        """
        SELECT COALESCE(MAX(sort_order), -1) AS max_sort
        FROM tree_nodes
        WHERE project_id = ?
          AND ((parent_id IS NULL AND ? IS NULL) OR parent_id = ?)
        """,
        (project_id, parent_id, parent_id),
    ).fetchone()
    if row is None:
        return 0
    max_sort = _row_value(row, "max_sort")
    return int(max_sort) + 1 if max_sort is not None else 0


def _next_stable_node_id(conn: Any) -> str:
    while True:
        stable_id = generate_stable_id("node")
        row = conn.execute("SELECT id FROM tree_nodes WHERE stable_id = ? LIMIT 1", (stable_id,)).fetchone()
        if row is None:
            return stable_id


def _existing_id_or_none(conn: Any, table_name: str, value: object) -> int | None:
    if table_name not in {"users", "agents"}:
        raise ValueError(f"Unsupported id lookup table: {table_name}")
    item_id = _optional_int(value)
    if item_id is None:
        return None
    row = conn.execute(f"SELECT id FROM {table_name} WHERE id = ? LIMIT 1", (item_id,)).fetchone()
    return item_id if row is not None else None


def _row_to_json_dict(row: Any) -> dict[str, object]:
    return {key: _json_dump_value(_row_value(row, key)) for key in _row_keys(row)}


def _row_keys(row: Any) -> list[str]:
    if isinstance(row, dict):
        return list(row.keys())
    return list(row.keys())


def _is_alias_boundary(row: Any) -> bool:
    return REMOTE_ALIAS_METADATA_KEY in _metadata_from_row(row)


def _node_dump_required_text(value: object, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"Node subtree dump has an empty {label}.")
    return text


def _optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _optional_json_text(value: object) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return json.dumps(value, sort_keys=True)


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _int_bool(value: object, *, default: int) -> int:
    if value is None:
        return default
    if isinstance(value, bool):
        return 1 if value else 0
    try:
        return 1 if int(value) else 0
    except (TypeError, ValueError):
        normalized = str(value).strip().lower()
        if not normalized:
            return default
        return 0 if normalized in {"false", "no", "off"} else 1


def _sqlite_database_is_empty(path: Path) -> bool:
    conn = sqlite3.connect(path)
    try:
        row = conn.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type IN ('table', 'index', 'trigger', 'view')"
        ).fetchone()
        return row is None or int(row[0] or 0) == 0
    finally:
        conn.close()


def _list_nodes(database: Database, *, parent_ref: str, recursive: bool, include_archived: bool) -> None:
    with database.connection() as conn:
        rows = _load_visible_tree_rows(conn, include_archived=include_archived)
        rows_by_id = {int(_row_value(row, "id")): row for row in rows}
        parent = None if _is_top_ref(parent_ref) else _resolve_node_ref(rows, parent_ref)
        parent_id = None if parent is None else int(_row_value(parent, "id"))
        selected = _descendants(rows, parent_id) if recursive else _children(rows, parent_id)
        for row in selected:
            node_id = int(_row_value(row, "id"))
            access_group_id = _row_value(row, "access_group_id")
            print(
                "\t".join(
                    [
                        str(node_id),
                        str(_row_value(row, "stable_id") or ""),
                        str(_row_value(row, "node_type")),
                        str(_row_value(row, "project_id")),
                        str(_row_value(row, "parent_id") or ""),
                        str(access_group_id or ""),
                        _node_path(rows_by_id, node_id),
                        _remote_alias_label(row),
                    ]
                )
            )


def _migrate_node_ids(database: Database) -> None:
    with database.connection() as conn:
        changed = ensure_tree_node_stable_ids(conn)
        row = conn.execute(
            """
            SELECT COUNT(*) AS missing_count
            FROM tree_nodes
            WHERE stable_id IS NULL OR stable_id = ''
            """
        ).fetchone()
    missing_count = int(_row_value(row, "missing_count") or 0) if row is not None else 0
    print(f"stable node ids backfilled={changed} missing={missing_count}")


def _set_remote_alias(database: Database, node_ref: str, host: str, port: int, remote_path: str, label: str) -> None:
    metadata_value = remote_alias_metadata(host, port, remote_path, label)
    with database.connection() as conn:
        rows = _load_visible_tree_rows(conn, include_archived=True)
        node = _resolve_node_ref(rows, node_ref)
        if str(_row_value(node, "node_type")) not in {"project", "category"}:
            raise ValueError("Remote aliases can only be attached to project or category nodes.")
        metadata = _metadata_from_row(node)
        metadata[REMOTE_ALIAS_METADATA_KEY] = metadata_value
        conn.execute(
            "UPDATE tree_nodes SET metadata_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(metadata, sort_keys=True), utc_now(), int(_row_value(node, "id"))),
        )
        node_id = int(_row_value(node, "id"))
        project_id = int(_row_value(node, "project_id"))
    _append_workspace_change_event(database, "remote_alias_updated", project_id=project_id, node_id=node_id)
    print(f"set remote alias on node {node_id} -> {host}:{port}{metadata_value['path']}")


def _clear_remote_alias(database: Database, node_ref: str) -> None:
    with database.connection() as conn:
        rows = _load_visible_tree_rows(conn, include_archived=True)
        node = _resolve_node_ref(rows, node_ref)
        metadata = _metadata_from_row(node)
        removed = metadata.pop(REMOTE_ALIAS_METADATA_KEY, None) is not None
        conn.execute(
            "UPDATE tree_nodes SET metadata_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(metadata, sort_keys=True), utc_now(), int(_row_value(node, "id"))),
        )
        node_id = int(_row_value(node, "id"))
        project_id = int(_row_value(node, "project_id"))
    if removed:
        _append_workspace_change_event(database, "remote_alias_cleared", project_id=project_id, node_id=node_id)
    print(f"{'cleared' if removed else 'no remote alias on'} node {node_id}")


def _resolve_remote_alias(database: Database, node_ref: str) -> None:
    with database.connection() as conn:
        rows = _load_visible_tree_rows(conn, include_archived=True)
        node = _resolve_node_ref(rows, node_ref)
    alias = normalize_remote_alias(
        _metadata_from_row(node).get(REMOTE_ALIAS_METADATA_KEY),
        mount_node_id=int(_row_value(node, "id")),
        mount_stable_id=str(_row_value(node, "stable_id") or ""),
        strict=True,
    )
    if alias is None:
        raise LookupError(f"Node {node_ref!r} is not a remote alias.")
    print(json.dumps(asdict(alias), sort_keys=True))


def _change_perm(database: Database, user_ref: str, node_ref: str, permission_set: str, *, add: bool) -> None:
    rights = _parse_permission_set(permission_set)
    with database.connection() as conn:
        user = _resolve_user_ref(conn, user_ref)
        rows = _load_visible_tree_rows(conn, include_archived=True)
        node = _resolve_node_ref(rows, node_ref)
        user_group_id = _ensure_user_group(conn, user)
        target_group_id = _ensure_node_group(conn, node)
        timestamp = utc_now()
        changed: list[str] = []
        for right in sorted(rights):
            if add:
                existing = conn.execute(
                    """
                    SELECT id FROM access_group_rights
                    WHERE grantee_group_id = ? AND target_group_id = ? AND right_name = ?
                    """,
                    (user_group_id, target_group_id, right),
                ).fetchone()
                if existing is None:
                    conn.execute(
                        """
                        INSERT INTO access_group_rights (
                            grantee_group_id, target_group_id, right_name, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (user_group_id, target_group_id, right, timestamp, timestamp),
                    )
                    changed.append(right)
            else:
                cursor = conn.execute(
                    """
                    DELETE FROM access_group_rights
                    WHERE grantee_group_id = ? AND target_group_id = ? AND right_name = ?
                    """,
                    (user_group_id, target_group_id, right),
                )
                if cursor.rowcount:
                    changed.append(right)
        verb = "added" if add else "removed"
        node_id = int(_row_value(node, "id"))
        user_id = int(user["id"])
    if changed:
        _append_visibility_change_event(
            database,
            "permission_added" if add else "permission_removed",
            affected_user_ids=[user_id],
            changed_rights=changed,
        )
    print(f"{verb} {','.join(changed) if changed else 'no rights'} for {user['login_name']} on node {node_id}")


def _list_perms(database: Database, node_ref: str) -> None:
    with database.connection() as conn:
        target_group_id: int | None = None
        if node_ref.strip():
            rows = _load_visible_tree_rows(conn, include_archived=True)
            node = _resolve_node_ref(rows, node_ref)
            raw_group_id = _row_value(node, "access_group_id")
            if raw_group_id is None:
                return
            target_group_id = int(raw_group_id)
        params: tuple[object, ...] = ()
        where_clause = ""
        if target_group_id is not None:
            where_clause = "WHERE agr.target_group_id = ?"
            params = (target_group_id,)
        rows = conn.execute(
            f"""
            SELECT
                agr.id AS right_id,
                agr.right_name AS right_name,
                grantee.id AS grantee_group_id,
                grantee.name AS grantee_group_name,
                target.id AS target_group_id,
                target.name AS target_group_name,
                u.id AS user_id,
                u.login_name AS login_name
            FROM access_group_rights agr
            JOIN access_groups grantee ON grantee.id = agr.grantee_group_id
            JOIN access_groups target ON target.id = agr.target_group_id
            LEFT JOIN access_group_users agu ON agu.group_id = grantee.id
            LEFT JOIN users u ON u.id = agu.user_id
            {where_clause}
            ORDER BY target.name ASC, grantee.name ASC, agr.right_name ASC, u.login_name ASC
            """,
            params,
        ).fetchall()
        for row in rows:
            grantee = str(_row_value(row, "login_name") or _row_value(row, "grantee_group_name"))
            print(
                "\t".join(
                    [
                        str(_row_value(row, "right_id")),
                        grantee,
                        str(_row_value(row, "target_group_name")),
                        str(_row_value(row, "right_name")),
                    ]
                )
            )


def _list_users(database: Database, *, include_disabled: bool) -> None:
    for user in UserRepository(database).list_all():
        if user.disabled and not include_disabled:
            continue
        print(f"{user.id}\t{user.login_name}\t{user.display_name}\t{user.role}\t{'disabled' if user.disabled else 'active'}")


def _create_user(database: Database, login: str, display_name: str, role: str, password_arg: str) -> None:
    password = _resolve_password(password_arg)
    user = UserRepository(database).create(
        login_name=login,
        display_name=display_name.strip() or login,
        password_hash=hash_password(password),
        role=role,
        disabled=False,
    )
    _append_visibility_change_event(database, "user_created", affected_user_ids=[user.id])
    print(f"created user id={user.id} login={user.login_name} role={user.role}")


def _set_password(database: Database, user_ref: str, password_arg: str) -> None:
    password = _resolve_password(password_arg)
    repository = UserRepository(database)
    with database.connection() as conn:
        user = _resolve_user_ref(conn, user_ref)
    updated = repository.update_password_hash(int(user["id"]), hash_password(password))
    print(f"updated password for {updated.login_name}")


def _set_role(database: Database, user_ref: str, role: str) -> None:
    repository = UserRepository(database)
    with database.connection() as conn:
        user = _resolve_user_ref(conn, user_ref)
    current = repository.get(int(user["id"]))
    if current is None:
        raise LookupError(f"User {user_ref} was not found")
    updated = repository.update_profile(
        current.id,
        display_name=current.display_name,
        role=role,
        disabled=current.disabled,
    )
    _append_visibility_change_event(database, "user_role_changed", affected_user_ids=[updated.id])
    print(f"updated role for {updated.login_name} to {updated.role}")


def _add_credentials(database: Database, user_ref: str, credentials_json: str) -> None:
    repository = UserRepository(database)
    with database.connection() as conn:
        user = _resolve_user_ref(conn, user_ref)
    credentials = _parse_credentials_arg(credentials_json)
    updated_credentials = repository.add_credentials(int(user["id"]), credentials)
    added_names = sorted(
        {
            str(credential.get("name") or "").strip()
            for credential in credentials
            if str(credential.get("name") or "").strip()
        }
    )
    if not added_names:
        added_names = sorted(str(credential.get("name") or "").strip() for credential in updated_credentials)
    print(f"updated credentials for {user['login_name']}: {', '.join(name for name in added_names if name) or 'none'}")


def _set_user_disabled(database: Database, user_ref: str, *, disabled: bool) -> None:
    repository = UserRepository(database)
    with database.connection() as conn:
        user = _resolve_user_ref(conn, user_ref)
    current = repository.get(int(user["id"]))
    if current is None:
        raise LookupError(f"User {user_ref} was not found")
    updated = repository.update_profile(
        current.id,
        display_name=current.display_name,
        role=current.role,
        disabled=disabled,
    )
    _append_visibility_change_event(
        database,
        "user_disabled" if updated.disabled else "user_enabled",
        affected_user_ids=[updated.id],
    )
    print(f"{'disabled' if updated.disabled else 'enabled'} {updated.login_name}")


def _resolve_password(password_arg: str) -> str:
    if password_arg:
        return password_arg
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise ValueError("Passwords did not match.")
    if not first:
        raise ValueError("Password must not be empty.")
    return first


def _parse_credentials_arg(value: str) -> list[dict[str, object]]:
    try:
        payload = json.loads(str(value or "").strip())
    except json.JSONDecodeError as exc:
        raise ValueError("Credential argument must be a JSON object or array.") from exc
    if isinstance(payload, dict):
        return [dict(payload)]
    if isinstance(payload, list):
        credentials: list[dict[str, object]] = []
        for item in payload:
            if not isinstance(item, dict):
                raise ValueError("Credential array entries must be JSON objects.")
            credentials.append(dict(item))
        return credentials
    raise ValueError("Credential argument must be a JSON object or array.")


def _resolve_user_ref(conn: Any, ref: str) -> dict[str, object]:
    raw_ref = str(ref or "").strip()
    if not raw_ref:
        raise ValueError("User path is required.")
    user_id = _parse_id_ref(raw_ref)
    if user_id is not None:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            raise LookupError(f"User {raw_ref} was not found")
        return _row_to_dict(row)

    candidates = [raw_ref]
    parts = [part for part in re.split(r"[/\\]+", raw_ref) if part]
    if parts:
        candidates.append(parts[-1])
    normalized_candidates = [normalize_login_name(candidate) for candidate in candidates if candidate.strip()]
    for login_name in normalized_candidates:
        row = conn.execute("SELECT * FROM users WHERE login_name = ?", (login_name,)).fetchone()
        if row is not None:
            return _row_to_dict(row)

    display_key = raw_ref.casefold()
    rows = conn.execute("SELECT * FROM users").fetchall()
    display_matches = [
        _row_to_dict(row)
        for row in rows
        if str(_row_value(row, "display_name") or "").strip().casefold() == display_key
    ]
    if len(display_matches) == 1:
        return display_matches[0]
    if len(display_matches) > 1:
        raise ValueError(f"User reference {raw_ref!r} is ambiguous.")
    raise LookupError(f"User {raw_ref!r} was not found.")


def _ensure_user_group(conn: Any, user: dict[str, object]) -> int:
    user_id = int(user["id"])
    login_name = str(user["login_name"])
    group_name = f"user:{login_name}"
    group_id = _ensure_access_group(
        conn,
        name=group_name,
        description=f"Access group for user {login_name}",
        created_by_user_id=user_id,
    )
    existing = conn.execute(
        "SELECT group_id FROM access_group_users WHERE group_id = ? AND user_id = ?",
        (group_id, user_id),
    ).fetchone()
    if existing is None:
        conn.execute(
            "INSERT INTO access_group_users (group_id, user_id, created_at) VALUES (?, ?, ?)",
            (group_id, user_id, utc_now()),
        )
    _sync_user_access_group_json(conn, user_id, group_id)
    return group_id


def _ensure_node_group(conn: Any, node: Any) -> int:
    node_id = int(_row_value(node, "id"))
    project_id = int(_row_value(node, "project_id"))
    node_title = str(_row_value(node, "title"))
    existing_group_id = _row_value(node, "access_group_id")
    timestamp = utc_now()
    if existing_group_id is not None:
        group_id = int(existing_group_id)
        conn.execute("UPDATE access_groups SET archived = 0, updated_at = ? WHERE id = ?", (timestamp, group_id))
        if str(_row_value(node, "node_type")) == "project":
            conn.execute(
                "UPDATE projects SET access_group_id = ?, updated_at = ? WHERE id = ?",
                (group_id, timestamp, project_id),
            )
        return group_id
    group_id = _ensure_access_group(
        conn,
        name=f"node:{node_id}",
        description=f"Access group for node {node_id}: {node_title}",
        created_by_user_id=None,
    )
    conn.execute(
        "UPDATE tree_nodes SET access_group_id = ?, updated_at = ? WHERE id = ?",
        (group_id, timestamp, node_id),
    )
    if str(_row_value(node, "node_type")) == "project":
        conn.execute(
            "UPDATE projects SET access_group_id = ?, updated_at = ? WHERE id = ?",
            (group_id, timestamp, project_id),
        )
    return group_id


def _ensure_access_group(conn: Any, *, name: str, description: str, created_by_user_id: int | None) -> int:
    row = conn.execute("SELECT id, archived FROM access_groups WHERE name = ?", (name,)).fetchone()
    timestamp = utc_now()
    if row is not None:
        group_id = int(_row_value(row, "id"))
        if bool(_row_value(row, "archived")):
            conn.execute(
                "UPDATE access_groups SET archived = 0, updated_at = ? WHERE id = ?",
                (timestamp, group_id),
            )
        return group_id
    cursor = conn.execute(
        """
        INSERT INTO access_groups (name, description, created_by_user_id, archived, created_at, updated_at)
        VALUES (?, ?, ?, 0, ?, ?)
        """,
        (name, description, created_by_user_id, timestamp, timestamp),
    )
    return int(cursor.lastrowid)


def _sync_user_access_group_json(conn: Any, user_id: int, group_id: int) -> None:
    row = conn.execute("SELECT access_group_ids_json FROM users WHERE id = ?", (user_id,)).fetchone()
    if row is None:
        return
    try:
        values = json.loads(str(_row_value(row, "access_group_ids_json") or "[]"))
    except json.JSONDecodeError:
        values = []
    ids = {int(value) for value in values if _looks_like_int(value)}
    if group_id in ids:
        return
    ids.add(group_id)
    conn.execute(
        "UPDATE users SET access_group_ids_json = ?, updated_at = ? WHERE id = ?",
        (json.dumps(sorted(ids)), utc_now(), user_id),
    )


def _parse_permission_set(value: str) -> set[str]:
    raw_tokens = [token.strip().lower() for token in re.split(r"[,/+\s]+", str(value or "")) if token.strip()]
    if not raw_tokens:
        raise ValueError("Permission set is required.")
    rights: set[str] = set()
    unknown: list[str] = []
    for token in raw_tokens:
        if token in VALID_RIGHTS:
            rights.add(token)
        elif token in RIGHT_ALIASES:
            rights.update(RIGHT_ALIASES[token])
        else:
            unknown.append(token)
    if unknown:
        valid = ", ".join(sorted(VALID_RIGHTS | set(RIGHT_ALIASES)))
        raise ValueError(f"Unknown permission(s): {', '.join(unknown)}. Valid values: {valid}")
    return rights


def _load_visible_tree_rows(conn: Any, *, include_archived: bool) -> list[Any]:
    rows = conn.execute(
        """
        SELECT tn.*
        FROM tree_nodes tn
        LEFT JOIN conversations c ON c.tree_node_id = tn.id
        WHERE (? = 1)
           OR tn.node_type != 'conversation'
           OR COALESCE(c.archived, 0) = 0
        ORDER BY
            CASE tn.node_type WHEN 'project' THEN 0 ELSE 1 END,
            tn.project_id,
            COALESCE(tn.parent_id, 0),
            tn.sort_order,
            tn.id
        """,
        (1 if include_archived else 0,),
    ).fetchall()
    hidden_top_root_ids = {
        int(_row_value(row, "id"))
        for row in rows
        if _is_hidden_top_root_row(row)
    }
    if not hidden_top_root_ids:
        return rows

    visible_rows: list[dict[str, object]] = []
    for row in rows:
        node_id = int(_row_value(row, "id"))
        if node_id in hidden_top_root_ids:
            continue
        item = _row_to_dict(row)
        if _parent_id(row) in hidden_top_root_ids:
            item["parent_id"] = None
        visible_rows.append(item)
    return visible_rows


def _is_hidden_top_root_row(row: Any) -> bool:
    if _parent_id(row) is not None:
        return False
    if str(_row_value(row, "node_type") or "") != "project":
        return False
    if str(_row_value(row, "title") or "").strip().casefold() != TOP_PROJECT_NAME.casefold():
        return False
    return bool(_metadata_from_row(row).get("hidden", False))


def _resolve_node_ref(rows: list[Any], ref: str) -> Any:
    raw_ref = str(ref or "").strip()
    if not raw_ref:
        raise ValueError("Node path is required.")
    if _is_top_ref(raw_ref):
        raise ValueError("Node 0/top is a virtual root. Choose a concrete node for this command.")
    node_id = _parse_id_ref(raw_ref)
    if node_id is not None:
        for row in rows:
            if int(_row_value(row, "id")) == node_id:
                return row
        raise LookupError(f"Node {raw_ref} was not found.")
    stable_id = _parse_stable_node_ref(raw_ref)
    if stable_id is not None:
        for row in rows:
            if str(_row_value(row, "stable_id") or "") == stable_id:
                return row
        raise LookupError(f"Node {raw_ref} was not found.")

    segments = [segment.strip() for segment in re.split(r"[/\\]+", raw_ref) if segment.strip()]
    if segments and _is_top_ref(segments[0]):
        segments = segments[1:]
    if not segments:
        raise ValueError("'top' is not a node. Choose a concrete node.")

    current_parent_id: int | None = None
    current: Any = None
    for segment in segments:
        matches = [
            row
            for row in rows
            if _parent_id(row) == current_parent_id and _title_key(_row_value(row, "title")) == _title_key(segment)
        ]
        if not matches:
            raise LookupError(f"Node path {raw_ref!r} was not found at segment {segment!r}.")
        if len(matches) > 1:
            ids = ", ".join(str(_row_value(row, "id")) for row in matches)
            raise ValueError(f"Node path {raw_ref!r} is ambiguous at segment {segment!r}; matching ids: {ids}")
        current = matches[0]
        current_parent_id = int(_row_value(current, "id"))
    return current


def _children(rows: list[Any], parent_id: int | None) -> list[Any]:
    return [row for row in rows if _parent_id(row) == parent_id]


def _descendants(rows: list[Any], parent_id: int | None) -> list[Any]:
    selected: list[Any] = []
    stack = list(reversed(_children(rows, parent_id)))
    while stack:
        row = stack.pop()
        selected.append(row)
        node_id = int(_row_value(row, "id"))
        stack.extend(reversed(_children(rows, node_id)))
    return selected


def _node_path(rows_by_id: dict[int, Any], node_id: int) -> str:
    parts: list[str] = []
    current_id: int | None = node_id
    seen: set[int] = set()
    while current_id is not None and current_id not in seen:
        seen.add(current_id)
        row = rows_by_id.get(current_id)
        if row is None:
            break
        parts.append(str(_row_value(row, "title")))
        current_id = _parent_id(row)
    return "/".join(reversed(parts))


def _metadata_from_row(row: Any) -> dict[str, Any]:
    try:
        metadata = json.loads(str(_row_value(row, "metadata_json") or "{}"))
    except json.JSONDecodeError:
        metadata = {}
    return metadata if isinstance(metadata, dict) else {}


def _remote_alias_label(row: Any) -> str:
    alias = normalize_remote_alias(_metadata_from_row(row).get(REMOTE_ALIAS_METADATA_KEY))
    if alias is None:
        return ""
    return f"{alias.host}:{alias.port}{alias.path}"


def _parse_id_ref(value: str) -> int | None:
    text = str(value or "").strip()
    lowered = text.lower()
    if lowered.startswith("id:"):
        text = text[3:].strip()
    elif lowered.startswith("node:"):
        text = text[5:].strip()
    elif lowered.startswith("user:"):
        text = text[5:].strip()
    if text.isdigit():
        return int(text)
    return None


def _parse_stable_node_ref(value: str) -> str | None:
    text = str(value or "").strip()
    lowered = text.lower()
    if lowered.startswith("stable:"):
        text = text[7:].strip()
    elif lowered.startswith("node:"):
        text = text[5:].strip()
    if text.startswith("node_"):
        return text
    return None


def _is_top_ref(value: str) -> bool:
    normalized = str(value or "").strip().strip("/\\").casefold()
    return normalized in {"", "0", "all", "everything", "id:0", "node:0", "root", "top", "."}


def _parent_id(row: Any) -> int | None:
    value = _row_value(row, "parent_id")
    return int(value) if value is not None else None


def _title_key(value: object) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip()).casefold()


def _row_value(row: Any, name: str) -> Any:
    if isinstance(row, dict):
        return row.get(name)
    return row[name]


def _row_to_dict(row: Any) -> dict[str, object]:
    if isinstance(row, dict):
        return dict(row)
    return {key: row[key] for key in row.keys()}


def _looks_like_int(value: object) -> bool:
    try:
        int(value)
    except (TypeError, ValueError):
        return False
    return True


if __name__ == "__main__":
    raise SystemExit(main())
