from __future__ import annotations

import argparse
import getpass
from pathlib import Path
import sys

from backend.auth import hash_password
from backend.data.db import Database, DatabaseConfig
from backend.data.repositories.user_repository import UserRepository
from backend.config import load_workspace_backend_config


def _database_from_args(args: argparse.Namespace) -> Database:
    loaded_config = load_workspace_backend_config(args.config) if args.config is not None else load_workspace_backend_config()
    backend_kind = str(args.backend or loaded_config.database.backend).strip().lower()
    if backend_kind == "mysql":
        config = DatabaseConfig.mysql(
            host=str(args.mysql_host or loaded_config.database.mysql_host).strip() or "127.0.0.1",
            port=int(args.mysql_port or loaded_config.database.mysql_port),
            user=str(args.mysql_user or loaded_config.database.mysql_user or "").strip(),
            password=str(args.mysql_password or loaded_config.database.mysql_password or ""),
            database=str(args.mysql_database or loaded_config.database.mysql_database or "").strip(),
        )
    else:
        sqlite_path = args.db or loaded_config.database.sqlite_path
        if sqlite_path is None:
            raise ValueError("A SQLite database path is required.")
        config = DatabaseConfig.sqlite(Path(sqlite_path))
    database = Database(config)
    database.initialize()
    return database


def _resolve_password(args: argparse.Namespace) -> str:
    password = str(args.password or "")
    if password:
        return password
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise ValueError("Passwords did not match.")
    if not first:
        raise ValueError("Password must not be empty.")
    return first


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Manage backend login users")
    parser.add_argument("--config", type=Path, default=None, help="Optional backend YAML config path")
    parser.add_argument("--backend", choices=("sqlite", "mysql"), default=None, help="Override storage backend")
    parser.add_argument("--db", type=Path, default=None, help="SQLite database path override")
    parser.add_argument("--mysql-host", default=None)
    parser.add_argument("--mysql-port", type=int, default=None)
    parser.add_argument("--mysql-user", default=None)
    parser.add_argument("--mysql-password", default=None)
    parser.add_argument("--mysql-database", default=None)

    subparsers = parser.add_subparsers(dest="command", required=True)

    create_parser = subparsers.add_parser("create", help="Create a login user")
    create_parser.add_argument("--login", required=True, help="Login name")
    create_parser.add_argument("--name", required=True, help="Display name")
    create_parser.add_argument(
        "--role",
        choices=("admin", "agent", "agent_connector", "connector", "executor", "guest", "user"),
        default="user",
    )
    create_parser.add_argument("--password", default="", help="Password. If omitted, prompt securely.")

    list_parser = subparsers.add_parser("list", help="List users")
    list_parser.add_argument("--disabled", action="store_true", help="Include disabled users in output")

    args = parser.parse_args(argv if argv is not None else sys.argv[1:])
    database = _database_from_args(args)
    repository = UserRepository(database)

    if args.command == "create":
        password = _resolve_password(args)
        user = repository.create(
            login_name=args.login,
            display_name=args.name,
            password_hash=hash_password(password),
            role=args.role,
            disabled=False,
        )
        print(f"created user id={user.id} login={user.login_name} role={user.role}")
        return 0

    users = repository.list_all()
    for user in users:
        if user.disabled and not args.disabled:
            continue
        print(f"{user.id}\t{user.login_name}\t{user.display_name}\t{user.role}\t{'disabled' if user.disabled else 'active'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
