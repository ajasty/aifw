from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator, Literal, Sequence

from backend.data.schema import apply_schema, migrate_schema
from backend.data.schema_migrations import run_schema_migrations


BackendKind = Literal["sqlite", "mysql"]


def utc_now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="milliseconds")


@dataclass(slots=True)
class DatabaseConfig:
    backend: BackendKind = "sqlite"
    sqlite_path: Path | None = None
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str | None = None
    mysql_password: str | None = None
    mysql_database: str | None = None

    @classmethod
    def sqlite(cls, path: Path) -> DatabaseConfig:
        return cls(backend="sqlite", sqlite_path=path)

    @classmethod
    def mysql(
        cls,
        *,
        host: str,
        port: int,
        user: str,
        password: str | None,
        database: str,
    ) -> DatabaseConfig:
        return cls(
            backend="mysql",
            mysql_host=host,
            mysql_port=port,
            mysql_user=user,
            mysql_password=password,
            mysql_database=database,
        )


class CursorWrapper:
    def __init__(self, cursor: object) -> None:
        self._cursor = cursor

    @property
    def lastrowid(self) -> object:
        return getattr(self._cursor, "lastrowid", None)

    @property
    def rowcount(self) -> int:
        try:
            return int(getattr(self._cursor, "rowcount", 0) or 0)
        except (TypeError, ValueError):
            return 0

    def fetchone(self) -> object | None:
        return self._cursor.fetchone()

    def fetchall(self) -> list[object]:
        return list(self._cursor.fetchall())


class ConnectionWrapper:
    def __init__(self, connection: object, *, backend: BackendKind) -> None:
        self._connection = connection
        self._backend = backend

    def execute(self, query: str, params: Sequence[object] | None = None) -> CursorWrapper:
        cursor = self._connection.cursor()
        cursor.execute(_translate_query(query, backend=self._backend), tuple(params or ()))
        return CursorWrapper(cursor)

    def executemany(self, query: str, param_sets: Sequence[Sequence[object]]) -> CursorWrapper:
        cursor = self._connection.cursor()
        cursor.executemany(_translate_query(query, backend=self._backend), [tuple(values) for values in param_sets])
        return CursorWrapper(cursor)

    def executescript(self, script: str) -> None:
        if self._backend == "sqlite":
            self._connection.executescript(script)
            return
        for statement in script.split(";"):
            if statement.strip():
                self.execute(statement)


class Database:
    def __init__(self, config: DatabaseConfig | Path) -> None:
        if isinstance(config, Path):
            config = DatabaseConfig.sqlite(config)
        self._config = config
        if self._config.backend == "sqlite":
            if self._config.sqlite_path is None:
                raise ValueError("SQLite backend requires a database path.")
            self._config.sqlite_path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def backend(self) -> BackendKind:
        return self._config.backend

    @property
    def path(self) -> Path | str:
        if self._config.backend == "sqlite":
            return self._config.sqlite_path or ""
        return self.display_name

    @property
    def display_name(self) -> str:
        if self._config.backend == "sqlite":
            return str(self._config.sqlite_path)
        user = self._config.mysql_user or "unknown"
        database = self._config.mysql_database or "unknown"
        return f"mysql://{user}@{self._config.mysql_host}:{self._config.mysql_port}/{database}"

    def initialize(self) -> None:
        if self._config.backend == "mysql":
            self._ensure_mysql_database()

        with self.connection() as conn:
            try:
                apply_schema(conn, backend=self._config.backend)
            except sqlite3.OperationalError as exc:
                if self._config.backend != "sqlite" or "no such column" not in str(exc).lower():
                    raise
            migrate_schema(conn, backend=self._config.backend)
            run_schema_migrations(conn, backend=self._config.backend)
            apply_schema(conn, backend=self._config.backend)

    @contextmanager
    def connection(self) -> Iterator[ConnectionWrapper]:
        raw_connection = self._open_connection()
        wrapper = ConnectionWrapper(raw_connection, backend=self._config.backend)
        try:
            yield wrapper
            raw_connection.commit()
        except Exception:
            raw_connection.rollback()
            raise
        finally:
            raw_connection.close()

    def _open_connection(self) -> object:
        if self._config.backend == "sqlite":
            conn = sqlite3.connect(self._config.sqlite_path)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            return conn
        return self._connect_mysql()

    def _ensure_mysql_database(self) -> None:
        database_name = self._require_mysql_database()
        raw_connection = self._connect_mysql(database_override=None)
        try:
            with raw_connection.cursor() as cursor:
                cursor.execute(
                    f"CREATE DATABASE IF NOT EXISTS {_quote_mysql_identifier(database_name)} "
                    "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            raw_connection.commit()
        finally:
            raw_connection.close()

    def _connect_mysql(self, *, database_override: str | None = None) -> object:
        try:
            import pymysql
        except ImportError as exc:  # pragma: no cover - optional dependency path
            raise RuntimeError(
                "MySQL support requires the optional 'pymysql' package. Install it with 'pip install pymysql'."
            ) from exc

        user = (self._config.mysql_user or "").strip()
        if not user:
            raise ValueError("MySQL backend requires --mysql-user.")

        kwargs: dict[str, object] = {
            "host": self._config.mysql_host,
            "port": int(self._config.mysql_port),
            "user": user,
            "password": self._config.mysql_password or "",
            "charset": "utf8mb4",
            "autocommit": False,
            "cursorclass": pymysql.cursors.DictCursor,
        }
        database_name = self._config.mysql_database if database_override is None else database_override
        if database_name:
            kwargs["database"] = database_name
        return pymysql.connect(**kwargs)

    def _require_mysql_database(self) -> str:
        database_name = (self._config.mysql_database or "").strip()
        if not database_name:
            raise ValueError("MySQL backend requires --mysql-database.")
        return database_name


def _translate_query(query: str, *, backend: BackendKind) -> str:
    if backend == "sqlite":
        return query
    return query.replace("?", "%s")


def _quote_mysql_identifier(value: str) -> str:
    escaped = value.replace("`", "``")
    return f"`{escaped}`"
