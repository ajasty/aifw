from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import signal
import sqlite3
import sys
import threading
from typing import Callable
from urllib import error as urllib_error
from urllib import request as urllib_request

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

try:
    from lib.runtime_config import BACKEND_DEFAULT_HOST, BACKEND_DEFAULT_PORT
except ModuleNotFoundError:
    BACKEND_DEFAULT_HOST = "127.0.0.1"
    BACKEND_DEFAULT_PORT = 8765

from backend.config import (
    DEFAULT_OLLAMA_BASE_URL,
    _as_bool,
    _as_float,
    _as_int,
    _as_mapping,
    _as_path,
    _as_text,
    _load_yaml_mapping,
    load_workspace_backend_config,
)
from lib.workspace_paths import get_app_paths
from lib.workspace_transport.headless import ExecutorJSONConnection


DEFAULT_CONFIG_FILENAME = "agent-connector.yaml"
DEFAULT_DATABASE_FILENAME = "agent-connector.sqlite3"
DEFAULT_AGENT_MAX_CONTEXT_MESSAGES = 24
DEFAULT_AGENT_SQUELCH = 0.5
HEARTBEAT_INTERVAL_SECONDS = 10.0


@dataclass(slots=True)
class ConnectorBackendSettings:
    host: str = BACKEND_DEFAULT_HOST
    port: int = BACKEND_DEFAULT_PORT


@dataclass(slots=True)
class OllamaConnectorSettings:
    base_url: str = DEFAULT_OLLAMA_BASE_URL
    request_timeout_seconds: float = 600.0
    temperature: float | None = None


@dataclass(slots=True, frozen=True)
class ConnectorIdentitySettings:
    login_name: str = ""
    display_name: str = ""
    password: str = ""
    password_env: str = ""


@dataclass(slots=True, frozen=True)
class ConnectorAgentSeed:
    login_name: str
    display_name: str
    password: str = ""
    password_env: str = ""
    model: str = ""
    instructions: str = ""
    enabled: bool = True
    temperature: float | None = None
    max_context_messages: int = DEFAULT_AGENT_MAX_CONTEXT_MESSAGES
    respond_to_agent_messages: bool | None = None
    connector_admin: bool = False
    owner_user_ids: tuple[int, ...] = ()
    modifier_user_ids: tuple[int, ...] = ()


@dataclass(slots=True, frozen=True)
class ConnectorAgentRecord:
    id: int
    login_name: str
    display_name: str
    password: str
    password_env: str
    model: str
    instructions: str
    enabled: bool
    temperature: float | None
    max_context_messages: int
    respond_to_agent_messages: bool
    connector_admin: bool = False
    owner_user_ids: tuple[int, ...] = ()
    modifier_user_ids: tuple[int, ...] = ()


@dataclass(slots=True, frozen=True)
class ConnectorAdminSettings:
    admin_agent_login: str = ""
    admin_user_ids: tuple[int, ...] = ()


@dataclass(slots=True)
class AgentConnectorConfig:
    backend: ConnectorBackendSettings = field(default_factory=ConnectorBackendSettings)
    database_path: Path = field(default_factory=lambda: get_app_paths().base_dir / DEFAULT_DATABASE_FILENAME)
    ollama: OllamaConnectorSettings = field(default_factory=OllamaConnectorSettings)
    identity: ConnectorIdentitySettings = field(default_factory=ConnectorIdentitySettings)
    admin: ConnectorAdminSettings = field(default_factory=ConnectorAdminSettings)
    agents: list[ConnectorAgentSeed] = field(default_factory=list)
    verbose: bool = False


@dataclass(slots=True, frozen=True)
class RaiseHandDecision:
    speak: bool
    score: float
    reason: str


@dataclass(slots=True, frozen=True)
class ManagementCommand:
    action: str
    login_name: str = ""
    display_name: str = ""
    password: str = ""
    password_env: str = ""
    model: str = ""
    instructions: str = ""
    enabled: bool = True
    temperature: float | None = None
    max_context_messages: int = DEFAULT_AGENT_MAX_CONTEXT_MESSAGES
    respond_to_agent_messages: bool | None = None
    connector_admin: bool = False
    owner_user_ids: tuple[int, ...] = ()
    modifier_user_ids: tuple[int, ...] = ()


@dataclass(slots=True, frozen=True)
class BackendAgentProvisionResult:
    success: bool
    message: str
    login_name: str = ""
    user_id: int | None = None
    created: bool = False
    password_updated: bool = False


@dataclass(slots=True, frozen=True)
class ManagementExecutionResult:
    handled: bool
    success: bool
    message: str
    affected_login_name: str = ""
    updated_agent: ConnectorAgentRecord | None = None


BackendAgentProvisioner = Callable[[ConnectorAgentSeed, str], BackendAgentProvisionResult]


class AgentConnectorStore:
    def __init__(self, database_path: Path) -> None:
        self.database_path = database_path.expanduser()

    def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS agents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    login_name TEXT NOT NULL UNIQUE,
                    display_name TEXT NOT NULL DEFAULT '',
                    password TEXT NOT NULL DEFAULT '',
                    password_env TEXT NOT NULL DEFAULT '',
                    model TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    temperature REAL,
                    max_context_messages INTEGER NOT NULL DEFAULT 24,
                    respond_to_agent_messages INTEGER NOT NULL DEFAULT 0,
                    connector_admin INTEGER NOT NULL DEFAULT 0,
                    owner_user_ids_json TEXT NOT NULL DEFAULT '[]',
                    modifier_user_ids_json TEXT NOT NULL DEFAULT '[]',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS connector_settings (
                    key TEXT PRIMARY KEY,
                    value_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
                """
            )
            self._ensure_columns(conn)

    def upsert_agents(self, agents: list[ConnectorAgentSeed]) -> None:
        if not agents:
            return
        now = _utc_timestamp()
        with self._connect() as conn:
            for agent in agents:
                login_name = agent.login_name.strip()
                if not login_name:
                    raise ValueError("Agent login_name is required.")
                display_name = agent.display_name.strip() or login_name
                model = agent.model.strip()
                if agent.enabled and not model:
                    raise ValueError(f"Agent {login_name!r} needs a model.")
                existing = conn.execute("SELECT * FROM agents WHERE login_name = ?", (login_name,)).fetchone()
                if existing is None:
                    respond_to_agent_messages = bool(agent.respond_to_agent_messages)
                    conn.execute(
                        """
                        INSERT INTO agents (
                            login_name, display_name, password, password_env, model, instructions,
                            enabled, temperature, max_context_messages, respond_to_agent_messages,
                            connector_admin, owner_user_ids_json, modifier_user_ids_json,
                            created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            login_name,
                            display_name,
                            agent.password,
                            agent.password_env,
                            model,
                            agent.instructions,
                            1 if agent.enabled else 0,
                            agent.temperature,
                            max(1, int(agent.max_context_messages)),
                            1 if respond_to_agent_messages else 0,
                            1 if agent.connector_admin else 0,
                            _json_int_list(agent.owner_user_ids),
                            _json_int_list(agent.modifier_user_ids),
                            now,
                            now,
                        ),
                    )
                    continue
                if agent.password or agent.password_env:
                    password = agent.password
                    password_env = agent.password_env
                else:
                    password = str(existing["password"] or "")
                    password_env = str(existing["password_env"] or "")
                respond_to_agent_messages = (
                    bool(agent.respond_to_agent_messages)
                    if agent.respond_to_agent_messages is not None
                    else bool(existing["respond_to_agent_messages"])
                )
                conn.execute(
                    """
                    UPDATE agents
                    SET display_name = ?,
                        password = ?,
                        password_env = ?,
                        model = ?,
                        instructions = ?,
                        enabled = ?,
                        temperature = ?,
                        max_context_messages = ?,
                        respond_to_agent_messages = ?,
                        connector_admin = ?,
                        owner_user_ids_json = ?,
                        modifier_user_ids_json = ?,
                        updated_at = ?
                    WHERE login_name = ?
                    """,
                    (
                        display_name,
                        password,
                        password_env,
                        model,
                        agent.instructions,
                        1 if agent.enabled else 0,
                        agent.temperature,
                        max(1, int(agent.max_context_messages)),
                        1 if respond_to_agent_messages else 0,
                        1 if agent.connector_admin else 0,
                        _json_int_list(agent.owner_user_ids),
                        _json_int_list(agent.modifier_user_ids),
                        now,
                        login_name,
                    ),
                )

    def set_connector_admin_settings(self, settings: ConnectorAdminSettings) -> ConnectorAdminSettings:
        admin_agent_login = str(settings.admin_agent_login or "").strip()
        admin_user_ids = _parse_user_id_tuple(settings.admin_user_ids)
        timestamp = _utc_timestamp()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO connector_settings (key, value_json, updated_at)
                VALUES ('admin_agent_login', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (json.dumps(admin_agent_login), timestamp),
            )
            conn.execute(
                """
                INSERT INTO connector_settings (key, value_json, updated_at)
                VALUES ('admin_user_ids', ?, ?)
                ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
                """,
                (_json_int_list(admin_user_ids), timestamp),
            )
            if admin_agent_login:
                conn.execute(
                    "UPDATE agents SET connector_admin = CASE WHEN login_name = ? THEN 1 ELSE 0 END, updated_at = ?",
                    (admin_agent_login, timestamp),
                )
            else:
                conn.execute("UPDATE agents SET connector_admin = 0, updated_at = ?", (timestamp,))
        return ConnectorAdminSettings(admin_agent_login=admin_agent_login, admin_user_ids=admin_user_ids)

    def get_connector_admin_settings(self) -> ConnectorAdminSettings:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value_json FROM connector_settings WHERE key IN ('admin_agent_login', 'admin_user_ids')"
            ).fetchall()
        values = {str(row["key"]): str(row["value_json"] or "") for row in rows}
        admin_agent_login = _json_text(values.get("admin_agent_login"), default="")
        admin_user_ids = _parse_int_tuple_json(values.get("admin_user_ids"))
        return ConnectorAdminSettings(admin_agent_login=admin_agent_login, admin_user_ids=admin_user_ids)

    def get_agent_by_login(self, login_name: str) -> ConnectorAgentRecord | None:
        normalized = str(login_name or "").strip()
        if not normalized:
            return None
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM agents WHERE login_name = ?", (normalized,)).fetchone()
        return self._row_to_agent(row) if row is not None else None

    def list_agents(self, *, include_disabled: bool = True) -> list[ConnectorAgentRecord]:
        where = [] if include_disabled else ["enabled = 1"]
        query = "SELECT * FROM agents"
        if where:
            query += f" WHERE {' AND '.join(where)}"
        query += " ORDER BY id"
        with self._connect() as conn:
            rows = conn.execute(query).fetchall()
        return [self._row_to_agent(row) for row in rows]

    def update_agent_instructions(self, *, login_name: str, instructions: str) -> ConnectorAgentRecord:
        normalized = str(login_name or "").strip()
        if not normalized:
            raise ValueError("Agent login_name is required.")
        timestamp = _utc_timestamp()
        with self._connect() as conn:
            conn.execute(
                "UPDATE agents SET instructions = ?, updated_at = ? WHERE login_name = ?",
                (str(instructions or ""), timestamp, normalized),
            )
            row = conn.execute("SELECT * FROM agents WHERE login_name = ?", (normalized,)).fetchone()
        if row is None:
            raise LookupError(f"Agent {normalized!r} was not found.")
        return self._row_to_agent(row)

    def update_agent_flags(
        self,
        *,
        login_name: str,
        respond_to_agent_messages: bool | None = None,
    ) -> ConnectorAgentRecord:
        normalized = str(login_name or "").strip()
        if not normalized:
            raise ValueError("Agent login_name is required.")
        updates: dict[str, object] = {}
        if respond_to_agent_messages is not None:
            updates["respond_to_agent_messages"] = 1 if respond_to_agent_messages else 0
        if not updates:
            raise ValueError("No agent flags were provided.")
        timestamp = _utc_timestamp()
        assignments = ", ".join(f"{key} = ?" for key in updates)
        params = [*updates.values(), timestamp, normalized]
        with self._connect() as conn:
            conn.execute(
                f"UPDATE agents SET {assignments}, updated_at = ? WHERE login_name = ?",
                params,
            )
            row = conn.execute("SELECT * FROM agents WHERE login_name = ?", (normalized,)).fetchone()
        if row is None:
            raise LookupError(f"Agent {normalized!r} was not found.")
        return self._row_to_agent(row)

    def list_enabled_agents(self, *, login_names: set[str] | None = None) -> list[ConnectorAgentRecord]:
        where = ["enabled = 1"]
        params: list[object] = []
        normalized_logins = {item.strip().lower() for item in (login_names or set()) if item.strip()}
        if normalized_logins:
            placeholders = ", ".join("?" for _ in normalized_logins)
            where.append(f"LOWER(login_name) IN ({placeholders})")
            params.extend(sorted(normalized_logins))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM agents WHERE {' AND '.join(where)} ORDER BY id",
                params,
            ).fetchall()
        return [self._row_to_agent(row) for row in rows]

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.database_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _ensure_columns(conn: sqlite3.Connection) -> None:
        columns = {str(row["name"]) for row in conn.execute("PRAGMA table_info(agents)").fetchall()}
        definitions = {
            "display_name": "TEXT NOT NULL DEFAULT ''",
            "password": "TEXT NOT NULL DEFAULT ''",
            "password_env": "TEXT NOT NULL DEFAULT ''",
            "model": "TEXT NOT NULL DEFAULT ''",
            "instructions": "TEXT NOT NULL DEFAULT ''",
            "enabled": "INTEGER NOT NULL DEFAULT 1",
            "temperature": "REAL",
            "max_context_messages": "INTEGER NOT NULL DEFAULT 24",
            "respond_to_agent_messages": "INTEGER NOT NULL DEFAULT 0",
            "connector_admin": "INTEGER NOT NULL DEFAULT 0",
            "owner_user_ids_json": "TEXT NOT NULL DEFAULT '[]'",
            "modifier_user_ids_json": "TEXT NOT NULL DEFAULT '[]'",
            "created_at": "TEXT NOT NULL DEFAULT ''",
            "updated_at": "TEXT NOT NULL DEFAULT ''",
        }
        for name, definition in definitions.items():
            if name not in columns:
                conn.execute(f"ALTER TABLE agents ADD COLUMN {name} {definition}")

    @staticmethod
    def _row_to_agent(row: sqlite3.Row) -> ConnectorAgentRecord:
        temperature = row["temperature"]
        return ConnectorAgentRecord(
            id=int(row["id"]),
            login_name=str(row["login_name"] or ""),
            display_name=str(row["display_name"] or row["login_name"] or ""),
            password=str(row["password"] or ""),
            password_env=str(row["password_env"] or ""),
            model=str(row["model"] or ""),
            instructions=str(row["instructions"] or ""),
            enabled=bool(row["enabled"]),
            temperature=float(temperature) if temperature is not None else None,
            max_context_messages=max(1, int(row["max_context_messages"] or DEFAULT_AGENT_MAX_CONTEXT_MESSAGES)),
            respond_to_agent_messages=bool(row["respond_to_agent_messages"]),
            connector_admin=bool(row["connector_admin"]),
            owner_user_ids=_parse_int_tuple_json(row["owner_user_ids_json"]),
            modifier_user_ids=_parse_int_tuple_json(row["modifier_user_ids_json"]),
        )


class OllamaChatClient:
    def __init__(self, settings: OllamaConnectorSettings) -> None:
        self._settings = settings
        self._chat_url = f"{settings.base_url.rstrip('/')}/api/chat"

    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None,
    ) -> str:
        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if temperature is not None:
            payload["options"] = {"temperature": float(temperature)}
        response = self._post_json(payload, timeout=self._settings.request_timeout_seconds)
        message = response.get("message")
        if isinstance(message, dict):
            return str(message.get("content") or "")
        return str(response.get("response") or "")

    def _post_json(self, payload: dict[str, object], *, timeout: float) -> dict[str, object]:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib_request.Request(self._chat_url, data=data, method="POST")
        request.add_header("Content-Type", "application/json")
        request.add_header("Accept", "application/json")
        try:
            with urllib_request.urlopen(request, timeout=timeout) as response:
                body = response.read()
        except urllib_error.HTTPError as exc:
            body = exc.read()
            raise RuntimeError(_extract_http_error_message(body) or f"Ollama request failed: HTTP {exc.code}") from exc
        except urllib_error.URLError as exc:
            raise RuntimeError(f"Ollama request failed: {exc.reason or exc}") from exc
        try:
            decoded = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise RuntimeError("Ollama returned invalid JSON.") from exc
        if not isinstance(decoded, dict):
            raise RuntimeError("Ollama returned an unexpected response shape.")
        return decoded


class AgentConnectorRuntime:
    def __init__(
        self,
        *,
        config: AgentConnectorConfig,
        store: AgentConnectorStore,
        ollama: OllamaChatClient,
        stop_event: threading.Event,
        login_filter: set[str] | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.ollama = ollama
        self.stop_event = stop_event
        self._login_filter = {item.strip().lower() for item in (login_filter or set()) if item.strip()} or None
        self._workers: dict[str, AgentWorker] = {}
        self._lock = threading.RLock()
        self._connector_connection: ExecutorJSONConnection | None = None
        self._connector_request_lock: threading.RLock | None = None

    @property
    def workers(self) -> list["AgentWorker"]:
        with self._lock:
            return list(self._workers.values())

    def start_initial_agents(self, agents: list[ConnectorAgentRecord]) -> None:
        for agent in agents:
            self.refresh_agent(agent.login_name)

    def refresh_agent(self, login_name: str) -> None:
        record = self.store.get_agent_by_login(login_name)
        if record is None:
            return
        normalized = record.login_name.lower()
        with self._lock:
            existing = self._workers.get(normalized)
            if existing is not None and existing.is_alive:
                existing.agent = record
                if not record.enabled:
                    existing.stop()
                return
            if not record.enabled or not record.model.strip():
                return
            if self._login_filter is not None and normalized not in self._login_filter:
                return
            worker = AgentWorker(
                agent=record,
                config=self.config,
                ollama=self.ollama,
                stop_event=self.stop_event,
                manager=self,
            )
            self._workers[normalized] = worker
            worker.start()

    def set_connector_connection(
        self,
        connection: ExecutorJSONConnection | None,
        request_lock: threading.RLock | None,
    ) -> None:
        with self._lock:
            self._connector_connection = connection
            self._connector_request_lock = request_lock

    def execute_management_command(
        self,
        *,
        acting_agent: ConnectorAgentRecord,
        response_request: dict[str, object],
        command: ManagementCommand,
    ) -> ManagementExecutionResult:
        with self._lock:
            result = execute_management_command(
                self.store,
                acting_agent=acting_agent,
                response_request=response_request,
                command=command,
                backend_agent_provisioner=(
                    self._provision_backend_agent_login if self._connector_connection is not None else None
                ),
            )
            if result.affected_login_name:
                self.refresh_agent(result.affected_login_name)
                self._publish_connector_agent_roster()
            return result

    def _provision_backend_agent_login(
        self,
        seed: ConnectorAgentSeed,
        password: str,
    ) -> BackendAgentProvisionResult:
        connection = self._connector_connection
        request_lock = self._connector_request_lock
        if connection is None or request_lock is None:
            return BackendAgentProvisionResult(
                success=False,
                message="Connector backend registration is not available; backend agent login was not provisioned.",
            )
        with request_lock:
            payload = connection.request(
                "agent_connector.provision_agent_login",
                {
                    "login_name": seed.login_name,
                    "display_name": seed.display_name,
                    "password": password,
                },
                timeout=30.0,
            )
        agent_login = payload.get("agent_login") if isinstance(payload.get("agent_login"), dict) else {}
        return BackendAgentProvisionResult(
            success=True,
            message=str(payload.get("message") or ""),
            login_name=str(agent_login.get("login_name") or seed.login_name),
            user_id=_optional_int(agent_login.get("user_id")),
            created=bool(agent_login.get("created")),
            password_updated=bool(agent_login.get("password_updated")),
        )

    def _publish_connector_agent_roster(self) -> None:
        connection = self._connector_connection
        request_lock = self._connector_request_lock
        if connection is None or request_lock is None:
            return
        agent_login_names = [agent.login_name for agent in self.store.list_enabled_agents()]
        try:
            with request_lock:
                connection.request(
                    "agent_connector.heartbeat",
                    {
                        "admin_agent_login": self.config.admin.admin_agent_login,
                        "agent_login_names": agent_login_names,
                    },
                    timeout=10.0,
                )
        except Exception:
            return

    def stop_all(self) -> None:
        for worker in self.workers:
            worker.stop()

    def join_all(self, *, timeout: float) -> None:
        for worker in self.workers:
            worker.join(timeout=timeout)

    def any_worker_alive(self) -> bool:
        return any(worker.is_alive for worker in self.workers)

    def any_worker_error(self) -> bool:
        return any(worker.error is not None for worker in self.workers)


class AgentWorker:
    def __init__(
        self,
        *,
        agent: ConnectorAgentRecord,
        config: AgentConnectorConfig,
        ollama: OllamaChatClient,
        stop_event: threading.Event,
        manager: AgentConnectorRuntime | None = None,
    ) -> None:
        self.agent = agent
        self._config = config
        self._ollama = ollama
        self._stop_event = stop_event
        self._manager = manager
        self._connection: ExecutorJSONConnection | None = None
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._user_id: int | None = None
        self.error: BaseException | None = None

    @property
    def is_alive(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, daemon=True, name=f"agent-connector-{self.agent.login_name}")
        self._thread.start()

    def stop(self) -> None:
        connection = self._connection
        if connection is not None:
            connection.close()

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def run(self) -> None:
        connection = ExecutorJSONConnection(host=self._config.backend.host, port=self._config.backend.port)
        self._connection = connection
        try:
            connection.connect()
            auth_status = _authenticate_agent_connection(connection, agent=self.agent)
            self._user_id = _optional_int(auth_status.get("user_id"))
            display_name = self.agent.display_name or str(auth_status.get("display_name") or self.agent.login_name)
            registration = connection.request(
                "agent.register",
                {
                    "display_name": display_name,
                    "supported_response_modes": ["text"],
                },
                timeout=15.0,
            )
            registered_agent = registration.get("agent") if isinstance(registration.get("agent"), dict) else {}
            self._log(
                "registered "
                f"{registered_agent.get('display_name') or display_name} "
                f"as {self.agent.login_name} using {self.agent.model}"
            )
            self._heartbeat_thread = threading.Thread(
                target=_heartbeat_loop,
                args=(connection, self._stop_event),
                daemon=True,
                name=f"agent-heartbeat-{self.agent.login_name}",
            )
            self._heartbeat_thread.start()
            self._event_loop(connection)
        except BaseException as exc:
            self.error = exc
            if not self._stop_event.is_set():
                self._log(f"stopped: {exc}")
        finally:
            if connection.is_connected:
                try:
                    connection.request("agent.unregister", {}, timeout=5.0)
                except Exception:
                    pass
            connection.close()
            if self._heartbeat_thread is not None:
                self._heartbeat_thread.join(timeout=1.0)

    def _event_loop(self, connection: ExecutorJSONConnection) -> None:
        while not self._stop_event.is_set():
            event = connection.next_event(timeout=1.0)
            if event is None:
                continue
            if event.event == "connection.closed":
                if self._stop_event.is_set():
                    return
                raise RuntimeError("Backend connection closed.")
            if event.event == "chat.message":
                self._handle_chat_message(connection, _as_event_payload(event.data))
                continue
            if event.event == "agent.response_requested":
                self._handle_response_requested(connection, _as_event_payload(event.data))
                continue
            if self._config.verbose:
                self._log(f"{event.event}: {event.data}")

    def _handle_chat_message(self, connection: ExecutorJSONConnection, payload: dict[str, object]) -> None:
        message = _as_mapping(payload.get("message"))
        if not message:
            return
        conversation_id = _optional_int(payload.get("conversation_id"))
        if conversation_id is None:
            return
        if not _should_consider_chat_message(
            message,
            own_user_id=self._user_id,
            own_login_name=self.agent.login_name,
            own_display_name=self.agent.display_name,
            respond_to_agent_messages=self.agent.respond_to_agent_messages,
        ):
            return
        squelch = _event_squelch(payload)
        message_id = _optional_int(message.get("id"))
        if self._config.verbose:
            self._log(
                f"heard {message.get('role') or 'message'} "
                f"in conversation {conversation_id}: {_single_line(str(message.get('content_markdown') or ''))}"
            )
        snapshot = connection.request(
            "conversation.get_snapshot",
            {"conversation_id": conversation_id},
            timeout=30.0,
        )
        decision_messages = build_raise_hand_decision_messages(
            agent=self.agent,
            snapshot=snapshot,
            event_payload=payload,
            latest_message=message,
        )
        raw_decision = self._ollama.chat(
            model=self.agent.model,
            messages=decision_messages,
            temperature=_agent_temperature(self.agent, self._config.ollama),
        )
        decision = parse_raise_hand_decision(raw_decision, threshold=squelch)
        if not decision.speak:
            if self._config.verbose:
                self._log(f"staying quiet, score={decision.score:.2f}, squelch={squelch:.2f}")
            return
        params: dict[str, object] = {
            "conversation_id": conversation_id,
            "reason": decision.reason or f"score={decision.score:.2f} >= squelch={squelch:.2f}",
        }
        cause_request_id = str(payload.get("cause_request_id") or "").strip()
        if cause_request_id:
            params["cause_request_id"] = cause_request_id
        if message_id is not None:
            params["cause_message_id"] = message_id
        response_request = connection.request("agent.raise_hand", params, timeout=30.0).get("response_request")
        if self._config.verbose:
            status = response_request.get("status") if isinstance(response_request, dict) else "unknown"
            self._log(f"raised hand, score={decision.score:.2f}, status={status}")

    def _handle_response_requested(self, connection: ExecutorJSONConnection, payload: dict[str, object]) -> None:
        response_request = _as_mapping(payload.get("response_request"))
        request_id = str(response_request.get("id") or "").strip()
        conversation_id = _optional_int(response_request.get("conversation_id") or payload.get("conversation_id"))
        if not request_id or conversation_id is None:
            return
        self._log(f"response requested: {request_id}")
        snapshot = connection.request(
            "conversation.get_snapshot",
            {"conversation_id": conversation_id},
            timeout=30.0,
        )
        management_result = self._maybe_handle_management_request(
            snapshot=snapshot,
            event_payload=payload,
            response_request=response_request,
        )
        if management_result is not None:
            connection.request(
                "agent.response.submit",
                {
                    "response_request_id": request_id,
                    "text": management_result,
                },
                timeout=30.0,
            )
            self._log(f"submitted management result: {request_id}")
            return
        response_messages = build_response_messages(
            agent=self.agent,
            snapshot=snapshot,
            event_payload=payload,
            response_request=response_request,
        )
        response_text = self._ollama.chat(
            model=self.agent.model,
            messages=response_messages,
            temperature=_agent_temperature(self.agent, self._config.ollama),
        ).strip()
        if not response_text:
            self._log(f"response request {request_id} produced empty text; skipping submit")
            return
        connection.request(
            "agent.response.submit",
            {
                "response_request_id": request_id,
                "text": response_text,
            },
            timeout=30.0,
        )
        self._log(f"submitted response: {request_id}")

    def _maybe_handle_management_request(
        self,
        *,
        snapshot: dict[str, object],
        event_payload: dict[str, object],
        response_request: dict[str, object],
    ) -> str | None:
        if self._manager is None:
            return None
        requester_user_id = _management_authorizing_user_id(
            snapshot=snapshot,
            response_request=response_request,
        )
        management_response_request = dict(response_request)
        if requester_user_id is not None:
            management_response_request["requested_by_user_id"] = requester_user_id
        admin_settings = self._manager.store.get_connector_admin_settings()
        allowed_user_ids = self.agent.owner_user_ids + self.agent.modifier_user_ids
        can_use_admin_agent = _is_authorized_connector_admin_request(
            acting_agent=self.agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
        )
        if not can_use_admin_agent and requester_user_id not in allowed_user_ids:
            return None
        host_command = parse_management_command_payload(_as_mapping(response_request.get("host_payload_json")))
        if host_command.action != "none":
            result = self._manager.execute_management_command(
                acting_agent=self.agent,
                response_request=management_response_request,
                command=host_command,
            )
            if result.updated_agent is not None and result.updated_agent.login_name == self.agent.login_name:
                self.agent = result.updated_agent
            return result.message
        request_text = _management_request_text(snapshot=snapshot, response_request=response_request)
        command = parse_management_command_from_request_text(request_text)
        raw_command = ""
        if command.action == "none":
            command_messages = build_management_command_messages(
                agent=self.agent,
                snapshot=snapshot,
                event_payload=event_payload,
                response_request=management_response_request,
            )
            raw_command = self._ollama.chat(
                model=self.agent.model,
                messages=command_messages,
                temperature=0.0,
            )
            command = parse_management_command(raw_command)
        if command.action == "none" and _looks_like_management_request(request_text):
            return (
                "I did not modify the connector. I could not extract a supported connector "
                "management command from that request, so no create/update/list/verify action was run."
            )
        if command.action == "none":
            return None
        result = self._manager.execute_management_command(
            acting_agent=self.agent,
            response_request=management_response_request,
            command=command,
        )
        if result.updated_agent is not None and result.updated_agent.login_name == self.agent.login_name:
            self.agent = result.updated_agent
        return result.message

    def _log(self, message: str) -> None:
        print(f"[agent:{self.agent.login_name}] {message}", flush=True)


def default_agent_connector_config_path() -> Path:
    return get_app_paths().base_dir / DEFAULT_CONFIG_FILENAME


def load_agent_connector_config(config_path: Path | None = None) -> AgentConnectorConfig:
    backend_config = load_workspace_backend_config()
    default_path = default_agent_connector_config_path()
    path = config_path.expanduser() if config_path is not None else default_path
    if path.exists():
        payload = _load_yaml_mapping(path)
    elif config_path is not None:
        raise FileNotFoundError(f"Agent connector config was not found: {path}")
    else:
        payload = {}

    backend_payload = _as_mapping(payload.get("backend")) or _as_mapping(payload.get("server"))
    database_payload = _as_mapping(payload.get("database")) or _as_mapping(payload.get("db"))
    ollama_payload = _as_mapping(payload.get("ollama")) or _as_mapping(payload.get("llm"))
    connector_payload = _as_mapping(payload.get("connector")) or _as_mapping(payload.get("agent_connector"))
    agent_seeds = _parse_agent_seeds(payload.get("agents") or payload.get("seed_agents"))
    admin_agent_login = _as_text(
        connector_payload.get("admin_agent_login")
        or connector_payload.get("admin_agent")
        or payload.get("admin_agent_login"),
        "",
    )
    if not admin_agent_login:
        admin_agent_login = _first_seeded_connector_admin_login(agent_seeds)
    admin_user_ids = _parse_user_id_tuple(
        connector_payload.get("admin_user_ids")
        or connector_payload.get("connector_admin_user_ids")
        or payload.get("admin_user_ids")
        or payload.get("connector_admin_user_ids")
    )

    database_path = (
        _as_path(database_payload.get("path"))
        or _as_path(database_payload.get("sqlite_path"))
        or _as_path(payload.get("database_path"))
        or (get_app_paths().base_dir / DEFAULT_DATABASE_FILENAME)
    )
    temperature = _optional_float(ollama_payload.get("temperature"))
    config = AgentConnectorConfig(
        backend=ConnectorBackendSettings(
            host=_as_text(backend_payload.get("host"), backend_config.server.host or BACKEND_DEFAULT_HOST),
            port=_as_int(backend_payload.get("port"), backend_config.server.port or BACKEND_DEFAULT_PORT),
        ),
        database_path=database_path,
        ollama=OllamaConnectorSettings(
            base_url=_as_text(ollama_payload.get("base_url"), DEFAULT_OLLAMA_BASE_URL),
            request_timeout_seconds=max(1.0, _as_float(ollama_payload.get("request_timeout_seconds"), 600.0)),
            temperature=temperature,
        ),
        identity=ConnectorIdentitySettings(
            login_name=_as_text(connector_payload.get("login_name") or connector_payload.get("login"), ""),
            display_name=_as_text(connector_payload.get("display_name") or connector_payload.get("name"), ""),
            password=_as_text(connector_payload.get("password"), ""),
            password_env=_as_text(connector_payload.get("password_env"), ""),
        ),
        admin=ConnectorAdminSettings(admin_agent_login=admin_agent_login, admin_user_ids=admin_user_ids),
        agents=agent_seeds,
        verbose=_as_bool(payload.get("verbose"), default=False),
    )
    return config


def build_raise_hand_decision_messages(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    snapshot: dict[str, object],
    event_payload: dict[str, object],
    latest_message: dict[str, object],
) -> list[dict[str, str]]:
    squelch = _event_squelch(event_payload)
    system_prompt = _agent_system_prompt(
        agent=agent,
        event_payload=event_payload,
        task=(
            "You are deciding whether to ask for permission to speak in this chat. "
            "Return exactly one JSON object with keys speak, score, and reason. "
            "speak must be true only if your response would be clearly useful. "
            "score is your response value from 0.0 to 1.0."
        ),
    )
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(_snapshot_transcript_messages(snapshot, max_messages=agent.max_context_messages))
    latest_role = str(latest_message.get("role") or "message")
    latest_text = str(latest_message.get("content_markdown") or "")
    messages.append(
        {
            "role": "user",
            "content": (
                f"Latest chat event role: {latest_role}\n"
                f"Latest chat event text:\n{latest_text}\n\n"
                f"Squelch threshold: {squelch:.2f}\n"
                "Should you raise your hand to speak? Return JSON only."
            ),
        }
    )
    return messages


def build_response_messages(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    snapshot: dict[str, object],
    event_payload: dict[str, object],
    response_request: dict[str, object],
) -> list[dict[str, str]]:
    system_prompt = _agent_system_prompt(
        agent=agent,
        event_payload=event_payload,
        task=(
            "You were explicitly invited to respond in this chat. "
            "Write the next chat message as yourself. Be helpful, concise, and direct. "
            "This connector has no general tool access, so do not claim to inspect files, run commands, or take external actions. "
            "If the user asks you to create, update, list, or verify connector agents, do not claim the action happened "
            "unless this connector has already returned a persisted management receipt in this same response path."
        ),
    )
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(_snapshot_transcript_messages(snapshot, max_messages=agent.max_context_messages))
    reason = str(response_request.get("reason") or "").strip()
    cause_request_id = str(response_request.get("cause_request_id") or "").strip()
    details = []
    if reason:
        details.append(f"Request reason: {reason}")
    if cause_request_id:
        details.append(f"Cause/request id: {cause_request_id}")
    details_text = "\n".join(details) if details else "No extra request details were provided."
    messages.append({"role": "user", "content": f"Now respond to the accepted agent request.\n{details_text}"})
    return messages


def build_management_command_messages(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    snapshot: dict[str, object],
    event_payload: dict[str, object],
    response_request: dict[str, object],
) -> list[dict[str, str]]:
    requester_user_id = _optional_int(response_request.get("requested_by_user_id"))
    supported_actions = (
        "Supported connector management actions are: "
        "none, create_agent, update_instructions, update_agent_settings, list_agents, verify_agent. "
        "create_agent accepts login_name, display_name, model, password_env or password, instructions, enabled, "
        "temperature, max_context_messages, respond_to_agent_messages, owner_user_ids, "
        "and modifier_user_ids. update_instructions accepts login_name and instructions. "
        "update_agent_settings accepts login_name and agent flags such as respond_to_agent_messages. "
        "list_agents takes no required fields. verify_agent accepts login_name. "
        "If the request is ordinary conversation, return {\"action\":\"none\"}."
    )
    authority = (
        f"Acting hosted agent connector_admin={bool(agent.connector_admin)}. "
        f"Requesting backend user id={requester_user_id if requester_user_id is not None else 'unknown'}."
    )
    system_prompt = _agent_system_prompt(
        agent=agent,
        event_payload=event_payload,
        task=(
            "You are checking whether this accepted request is asking you to modify the external agent connector. "
            "Return exactly one JSON object and no prose. "
            "Never claim that a connector management action succeeded; only extract the command. "
            f"{supported_actions} {authority}"
        ),
    )
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(_snapshot_transcript_messages(snapshot, max_messages=agent.max_context_messages))
    reason = str(response_request.get("reason") or "").strip()
    details = reason or "No explicit request reason was provided."
    messages.append(
        {
            "role": "user",
            "content": (
                "Extract a connector management command from this accepted agent request if one exists.\n"
                f"Request details:\n{details}\n\n"
                "Return JSON only."
            ),
        }
    )
    return messages


def _management_request_text(
    *,
    snapshot: dict[str, object],
    response_request: dict[str, object],
) -> str:
    parts: list[str] = []
    reason = str(response_request.get("reason") or "").strip()
    if reason:
        parts.append(reason)
    raw_messages = snapshot.get("messages")
    if isinstance(raw_messages, list):
        cause_message_id = _optional_int(response_request.get("cause_message_id"))
        candidate_messages = raw_messages[-8:]
        if cause_message_id is not None:
            matched = [
                item
                for item in raw_messages
                if _optional_int(_as_mapping(item).get("id")) == cause_message_id
            ]
            candidate_messages = matched or candidate_messages[-3:]
        else:
            candidate_messages = candidate_messages[-3:]
        for raw_message in candidate_messages:
            message = _as_mapping(raw_message)
            role = str(message.get("role") or "").strip().lower()
            if role not in {"user", "human"}:
                continue
            content = str(message.get("content_markdown") or "").strip()
            if content:
                parts.append(content)
    return "\n".join(parts)


def _management_authorizing_user_id(
    *,
    snapshot: dict[str, object],
    response_request: dict[str, object],
) -> int | None:
    requester_user_id = _optional_int(response_request.get("requested_by_user_id"))
    request_kind = str(response_request.get("request_kind") or "").strip().lower()
    target_user_id = _optional_int(response_request.get("target_user_id"))
    if request_kind != "raise_hand" or requester_user_id != target_user_id:
        return requester_user_id
    cause_message_id = _optional_int(response_request.get("cause_message_id"))
    if cause_message_id is None:
        return requester_user_id
    raw_messages = snapshot.get("messages")
    if not isinstance(raw_messages, list):
        return requester_user_id
    for raw_message in raw_messages:
        message = _as_mapping(raw_message)
        if _optional_int(message.get("id")) != cause_message_id:
            continue
        role = str(message.get("role") or "").strip().lower()
        if role in {"user", "human"}:
            return _optional_int(message.get("user_id")) or requester_user_id
        return requester_user_id
    return requester_user_id


def _looks_like_management_request(text: str) -> bool:
    lowered = str(text or "").lower()
    return (
        _looks_like_create_agent_request(lowered)
        or _looks_like_list_agents_request(lowered)
        or _looks_like_verify_agent_request(lowered)
        or ("respond_to_agent_messages" in lowered and "agent" in lowered)
        or ("instruction" in lowered and "agent" in lowered and any(word in lowered for word in ("update", "change", "set")))
    )


def _looks_like_create_agent_request(lowered: str) -> bool:
    return "agent" in lowered and any(
        word in lowered
        for word in ("create", "add", "new", "make", "provision", "instantiate", "spin up")
    )


def _looks_like_list_agents_request(lowered: str) -> bool:
    return "agent" in lowered and any(
        phrase in lowered
        for phrase in ("list", "current", "show", "what agents", "which agents", "any other agents")
    )


def _looks_like_verify_agent_request(lowered: str) -> bool:
    return "agent" in lowered and any(word in lowered for word in ("verify", "status", "check", "exists", "created"))


def parse_raise_hand_decision(text: str, *, threshold: float) -> RaiseHandDecision:
    payload = _extract_first_json_object(text)
    if not isinstance(payload, dict):
        return RaiseHandDecision(speak=False, score=0.0, reason="")
    raw_speak = payload.get("speak", payload.get("raise_hand", payload.get("respond", False)))
    wants_to_speak = _truthy(raw_speak)
    score_default = 1.0 if wants_to_speak else 0.0
    score = _clamp_float(payload.get("score", payload.get("value", score_default)), default=score_default)
    reason = _single_line(str(payload.get("reason") or payload.get("summary") or ""), limit=240)
    return RaiseHandDecision(
        speak=bool(wants_to_speak and score >= _clamp_float(threshold, default=DEFAULT_AGENT_SQUELCH)),
        score=score,
        reason=reason,
    )


def parse_management_command(text: str) -> ManagementCommand:
    payload = _extract_first_json_object(text)
    if not isinstance(payload, dict):
        return ManagementCommand(action="none")
    return parse_management_command_payload(payload)


def parse_management_command_payload(payload: dict[str, object]) -> ManagementCommand:
    if not isinstance(payload, dict) or not payload:
        return ManagementCommand(action="none")
    params = _as_mapping(payload.get("params")) or _as_mapping(payload.get("parameters"))
    if not params:
        params = _as_mapping(payload.get("arguments")) or _as_mapping(payload.get("input"))
    values = {**payload, **params}
    host = _as_text(values.get("host") or values.get("target_host"), "").lower().replace("-", "_")
    if host and host not in {"agent_connector", "connector", "host"}:
        return ManagementCommand(action="none")
    action = _normalize_management_action(
        values.get("action")
        or values.get("connector_action")
        or values.get("operation")
        or values.get("tool")
        or values.get("tool_name")
        or values.get("type")
    )
    if action == "none":
        return ManagementCommand(action="none")
    login_name = _as_text(
        values.get("login_name") or values.get("login") or values.get("target_login_name") or values.get("target"),
        "",
    )
    display_name = _as_text(values.get("display_name") or values.get("name"), "")
    if action == "create_agent" and not login_name:
        login_name = _login_name_from_display_name(display_name)
    return ManagementCommand(
        action=action,
        login_name=login_name,
        display_name=display_name,
        password=_as_text(values.get("password"), ""),
        password_env=_as_text(values.get("password_env"), ""),
        model=_as_text(values.get("model"), ""),
        instructions=_as_text(
            values.get("instructions") or values.get("instruction") or values.get("new_instructions"),
            "",
        ),
        enabled=_as_bool(values.get("enabled"), default=True),
        temperature=_optional_float(values.get("temperature")),
        max_context_messages=max(
            1,
            _as_int(values.get("max_context_messages"), DEFAULT_AGENT_MAX_CONTEXT_MESSAGES),
        ),
        respond_to_agent_messages=_optional_bool(values.get("respond_to_agent_messages")),
        connector_admin=_as_bool(values.get("connector_admin") or values.get("admin"), default=False),
        owner_user_ids=_parse_user_id_tuple(values.get("owner_user_ids") or values.get("owners") or values.get("owner_ids")),
        modifier_user_ids=_parse_user_id_tuple(
            values.get("modifier_user_ids") or values.get("modifiers") or values.get("modify_user_ids")
        ),
    )


def parse_management_command_from_request_text(text: str) -> ManagementCommand:
    source = " ".join(str(text or "").split())
    if not source:
        return ManagementCommand(action="none")
    lowered = source.lower()
    if _looks_like_list_agents_request(lowered):
        return ManagementCommand(action="list_agents")
    if _looks_like_verify_agent_request(lowered):
        login_name, display_name = _extract_agent_reference(source)
        return ManagementCommand(action="verify_agent", login_name=login_name, display_name=display_name)
    if not _looks_like_create_agent_request(lowered):
        return ManagementCommand(action="none")
    display_name = _extract_named_value(source) or _extract_agent_name_after_create(source)
    login_name = _extract_labeled_value(source, ("login_name", "login")) or _login_name_from_display_name(display_name)
    model = _extract_labeled_value(source, ("model",))
    password_env = _extract_labeled_value(source, ("password_env", "password env", "env"))
    password = _extract_labeled_value(source, ("password",))
    if not login_name and not display_name and not model:
        return ManagementCommand(action="none")
    return ManagementCommand(
        action="create_agent",
        login_name=login_name,
        display_name=display_name,
        password=password,
        password_env=password_env,
        model=model,
    )


def _extract_named_value(text: str) -> str:
    patterns = [
        r"\bnamed\s+['\"]([^'\"]+)['\"]",
        r"\bcalled\s+['\"]([^'\"]+)['\"]",
        r"\bnamed\s+([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        r"\bcalled\s+([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        r"\bname\s*[:=]\s*['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return _clean_extracted_name(match.group(1))
    return ""


def _extract_agent_name_after_create(text: str) -> str:
    match = re.search(
        r"\b(?:create|add|make|provision|instantiate|spin\s+up)\s+(?:a\s+|an\s+|new\s+)*agent\s+['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    value = re.split(r"\b(?:using|with|model|password|instructions?)\b", match.group(1), maxsplit=1, flags=re.IGNORECASE)[0]
    return _clean_extracted_name(value)


def _extract_agent_reference(text: str) -> tuple[str, str]:
    named = _extract_named_value(text)
    if named:
        return _login_name_from_display_name(named), named
    labeled = _extract_labeled_value(text, ("login_name", "login"))
    if labeled:
        return labeled, ""
    match = re.search(
        r"\bagent\s+['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return "", ""
    display_name = _clean_extracted_name(
        re.split(r"\b(?:status|exists|created|verify|check)\b", match.group(1), maxsplit=1, flags=re.IGNORECASE)[0]
    )
    return _login_name_from_display_name(display_name), display_name


def _extract_labeled_value(text: str, labels: tuple[str, ...]) -> str:
    for label in labels:
        escaped = re.escape(label).replace("\\ ", r"\s+")
        pattern = rf"\b{escaped}\b\s*(?:is|=|:)?\s*['\"]?([A-Za-z0-9_./:+-]+)"
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            value = match.group(1).strip().strip("'\".,;")
            if value.lower() not in {"is", "as", "to", "the", "a", "an"}:
                return value
    return ""


def _clean_extracted_name(value: str) -> str:
    text = " ".join(str(value or "").split()).strip(" '\".,;")
    text = re.split(r"\s*,?\s*(?:using|with|model|password|instructions?)\b", text, maxsplit=1, flags=re.IGNORECASE)[0]
    return text.strip(" '\".,;")


def _strip_leading_agent_name_marker(value: str) -> str:
    return re.sub(r"^(?:named|called)\s+", "", str(value or "").strip(), count=1).strip()


def _login_name_from_display_name(display_name: str) -> str:
    normalized = re.sub(r"[^a-z0-9_-]+", "-", str(display_name or "").strip().lower())
    normalized = normalized.strip("-_")
    return normalized


def execute_management_command(
    store: AgentConnectorStore,
    *,
    acting_agent: ConnectorAgentRecord,
    response_request: dict[str, object],
    command: ManagementCommand,
    backend_agent_provisioner: BackendAgentProvisioner | None = None,
) -> ManagementExecutionResult:
    if command.action == "none":
        return ManagementExecutionResult(handled=False, success=True, message="")
    requester_user_id = _optional_int(response_request.get("requested_by_user_id"))
    admin_settings = store.get_connector_admin_settings()
    if command.action == "create_agent":
        return _execute_create_agent_command(
            store,
            acting_agent=acting_agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
            command=command,
            backend_agent_provisioner=backend_agent_provisioner,
        )
    if command.action == "update_instructions":
        return _execute_update_instructions_command(
            store,
            acting_agent=acting_agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
            command=command,
        )
    if command.action == "update_agent_settings":
        return _execute_update_agent_settings_command(
            store,
            acting_agent=acting_agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
            command=command,
        )
    if command.action == "list_agents":
        return _execute_list_agents_command(
            store,
            acting_agent=acting_agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
        )
    if command.action == "verify_agent":
        return _execute_verify_agent_command(
            store,
            acting_agent=acting_agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
            command=command,
        )
    return ManagementExecutionResult(
        handled=True,
        success=False,
        message=f"Connector management action {command.action!r} is not supported.",
    )


def _execute_create_agent_command(
    store: AgentConnectorStore,
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    requester_user_id: int | None,
    command: ManagementCommand,
    backend_agent_provisioner: BackendAgentProvisioner | None,
) -> ManagementExecutionResult:
    if not _is_authorized_connector_admin_request(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        requester_user_id=requester_user_id,
    ):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=(
                "I cannot create connector agents because this request was not made to the connector "
                "admin-agent by a backend user with connector admin rights."
            ),
        )
    raw_display_name = command.display_name.strip()
    display_name = _strip_leading_agent_name_marker(raw_display_name)
    login_name = command.login_name.strip()
    if raw_display_name != display_name and login_name == _login_name_from_display_name(raw_display_name):
        login_name = _login_name_from_display_name(display_name)
    login_name = login_name or _login_name_from_display_name(display_name)
    model = command.model.strip()
    if not login_name or not model:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message="To create a connector agent I need at least login_name and model.",
        )
    existing = store.get_agent_by_login(login_name)
    owner_user_ids = command.owner_user_ids
    if not owner_user_ids and requester_user_id is not None:
        owner_user_ids = (requester_user_id,)
    password = command.password
    password_env = command.password_env
    provision_password = password
    if backend_agent_provisioner is not None and not provision_password:
        if password_env:
            provision_password = os.environ.get(password_env, "")
            if not provision_password:
                return ManagementExecutionResult(
                    handled=True,
                    success=False,
                    message=(
                        f"I did not create connector agent {login_name!r}; password_env {password_env!r} "
                        "is not set in the connector process."
                    ),
                )
        else:
            provision_password = secrets.token_urlsafe(32)
            password = provision_password
    seed = ConnectorAgentSeed(
        login_name=login_name,
        display_name=display_name or login_name,
        password=password,
        password_env=password_env,
        model=model,
        instructions=command.instructions,
        enabled=command.enabled,
        temperature=command.temperature,
        max_context_messages=command.max_context_messages,
        respond_to_agent_messages=command.respond_to_agent_messages,
        connector_admin=False,
        owner_user_ids=owner_user_ids,
        modifier_user_ids=command.modifier_user_ids,
    )
    backend_result: BackendAgentProvisionResult | None = None
    if backend_agent_provisioner is not None:
        backend_result = backend_agent_provisioner(seed, provision_password)
        if not backend_result.success:
            return ManagementExecutionResult(
                handled=True,
                success=False,
                message=(
                    f"I did not create connector agent {login_name!r}; backend role=agent login "
                    f"was not provisioned. {backend_result.message}"
                ).strip(),
            )
    store.upsert_agents([seed])
    record = store.get_agent_by_login(login_name)
    if record is None:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=f"Agent {login_name!r} could not be loaded after creation.",
        )
    return ManagementExecutionResult(
        handled=True,
        success=True,
        message=_format_create_agent_receipt(record, existed=existing is not None, backend_result=backend_result),
        affected_login_name=record.login_name,
        updated_agent=record,
    )


def _execute_update_instructions_command(
    store: AgentConnectorStore,
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    requester_user_id: int | None,
    command: ManagementCommand,
) -> ManagementExecutionResult:
    target_login = command.login_name.strip() or acting_agent.login_name
    instructions = command.instructions
    if not instructions.strip():
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message="I need non-empty instructions to update an agent.",
        )
    target = store.get_agent_by_login(target_login)
    if target is None:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=f"Connector agent {target_login!r} was not found.",
        )
    if not _can_modify_connector_agent(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        target_agent=target,
        requester_user_id=requester_user_id,
    ):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=(
                f"I cannot update {target.login_name}'s instructions because the requesting user "
                "does not own or have modify rights on that connector agent."
            ),
        )
    updated = store.update_agent_instructions(login_name=target.login_name, instructions=instructions)
    return ManagementExecutionResult(
        handled=True,
        success=True,
        message=f"Updated instructions for connector agent {updated.display_name} ({updated.login_name}).",
        affected_login_name=updated.login_name,
        updated_agent=updated,
    )


def _execute_update_agent_settings_command(
    store: AgentConnectorStore,
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    requester_user_id: int | None,
    command: ManagementCommand,
) -> ManagementExecutionResult:
    target_login = command.login_name.strip() or acting_agent.login_name
    target = store.get_agent_by_login(target_login)
    if target is None:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=f"Connector agent {target_login!r} was not found.",
        )
    if command.respond_to_agent_messages is None:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message="I need an agent flag to update, such as respond_to_agent_messages.",
        )
    if not _can_modify_connector_agent(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        target_agent=target,
        requester_user_id=requester_user_id,
    ):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=(
                f"I cannot update {target.login_name}'s settings because the requesting user "
                "does not own or have modify rights on that connector agent."
            ),
        )
    updated = store.update_agent_flags(
        login_name=target.login_name,
        respond_to_agent_messages=command.respond_to_agent_messages,
    )
    return ManagementExecutionResult(
        handled=True,
        success=True,
        message=(
            f"Updated settings for connector agent {updated.display_name} ({updated.login_name}): "
            f"respond_to_agent_messages={str(updated.respond_to_agent_messages).lower()}."
        ),
        affected_login_name=updated.login_name,
        updated_agent=updated,
    )


def _execute_list_agents_command(
    store: AgentConnectorStore,
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    requester_user_id: int | None,
) -> ManagementExecutionResult:
    all_agents = store.list_agents(include_disabled=True)
    if _is_authorized_connector_admin_request(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        requester_user_id=requester_user_id,
    ):
        visible_agents = all_agents
    else:
        visible_agents = [
            agent
            for agent in all_agents
            if _requester_can_read_connector_agent(agent, requester_user_id=requester_user_id)
            or agent.login_name == acting_agent.login_name
        ]
    if not visible_agents:
        return ManagementExecutionResult(
            handled=True,
            success=True,
            message="No connector-local agents are visible to this request.",
        )
    lines = ["Connector-local agents:"]
    lines.extend(f"- {_format_agent_record_summary(agent)}" for agent in visible_agents)
    return ManagementExecutionResult(
        handled=True,
        success=True,
        message="\n".join(lines),
    )


def _execute_verify_agent_command(
    store: AgentConnectorStore,
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    requester_user_id: int | None,
    command: ManagementCommand,
) -> ManagementExecutionResult:
    target_login = command.login_name.strip() or _login_name_from_display_name(command.display_name)
    if not target_login:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message="I need a connector agent login_name to verify.",
        )
    target = store.get_agent_by_login(target_login)
    if target is None:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=f"Connector agent {target_login!r} was not found in this connector's database.",
        )
    if not _is_authorized_connector_admin_request(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        requester_user_id=requester_user_id,
    ) and not (
        _requester_can_read_connector_agent(target, requester_user_id=requester_user_id)
        or target.login_name == acting_agent.login_name
    ):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=f"I cannot verify {target.login_name}; the requesting user does not have rights on it.",
        )
    return ManagementExecutionResult(
        handled=True,
        success=True,
        message="Connector agent verified:\n- " + _format_agent_record_summary(target),
        affected_login_name=target.login_name,
        updated_agent=target if target.login_name == acting_agent.login_name else None,
    )


def _can_modify_connector_agent(
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    target_agent: ConnectorAgentRecord,
    requester_user_id: int | None,
) -> bool:
    if _is_authorized_connector_admin_request(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        requester_user_id=requester_user_id,
    ):
        return True
    if requester_user_id is None:
        return False
    return requester_user_id in target_agent.owner_user_ids or requester_user_id in target_agent.modifier_user_ids


def _requester_can_read_connector_agent(
    agent: ConnectorAgentRecord,
    *,
    requester_user_id: int | None,
) -> bool:
    if requester_user_id is None:
        return False
    return requester_user_id in agent.owner_user_ids or requester_user_id in agent.modifier_user_ids


def _format_create_agent_receipt(
    record: ConnectorAgentRecord,
    *,
    existed: bool,
    backend_result: BackendAgentProvisionResult | None,
) -> str:
    verb = "Updated" if existed else "Created"
    lines = [
        f"{verb} connector-local agent record:",
        f"- {_format_agent_record_summary(record)}",
    ]
    if backend_result is None:
        lines.append("- Backend role=agent login: not provisioned by this connector process.")
    else:
        backend_verb = "created" if backend_result.created else "updated"
        if not backend_result.password_updated and not backend_result.created:
            backend_verb = "verified"
        user_text = f" user_id={backend_result.user_id}" if backend_result.user_id is not None else ""
        lines.append(f"- Backend role=agent login: {backend_verb} {backend_result.login_name}{user_text}.")
    lines.append("- Receipt source: connector database readback after write.")
    return "\n".join(lines)


def _format_agent_record_summary(agent: ConnectorAgentRecord) -> str:
    flags: list[str] = []
    flags.append("enabled" if agent.enabled else "disabled")
    if agent.connector_admin:
        flags.append("connector_admin")
    if agent.respond_to_agent_messages:
        flags.append("respond_to_agent_messages")
    credential = "password_env:" + agent.password_env if agent.password_env else ("password configured" if agent.password else "no credential")
    owners = ",".join(str(item) for item in agent.owner_user_ids) or "none"
    modifiers = ",".join(str(item) for item in agent.modifier_user_ids) or "none"
    return (
        f"id={agent.id} login={agent.login_name} display={agent.display_name!r} "
        f"model={agent.model or 'unset'} status={'+'.join(flags)} "
        f"credential={credential} owners={owners} modifiers={modifiers}"
    )


def _is_authorized_connector_admin_request(
    *,
    acting_agent: ConnectorAgentRecord,
    admin_settings: ConnectorAdminSettings,
    requester_user_id: int | None,
) -> bool:
    if requester_user_id is None:
        return False
    admin_login = str(admin_settings.admin_agent_login or "").strip()
    if not admin_login:
        return False
    if acting_agent.login_name != admin_login or not acting_agent.connector_admin:
        return False
    return requester_user_id in admin_settings.admin_user_ids


def _first_seeded_connector_admin_login(agents: list[ConnectorAgentSeed]) -> str:
    for agent in agents:
        if agent.connector_admin:
            return agent.login_name
    return ""


def _parse_agent_seeds(raw_agents: object) -> list[ConnectorAgentSeed]:
    if raw_agents is None:
        return []
    if isinstance(raw_agents, dict):
        iterable: list[object] = []
        for login_name, payload in raw_agents.items():
            item = dict(_as_mapping(payload))
            item.setdefault("login_name", login_name)
            iterable.append(item)
    elif isinstance(raw_agents, list):
        iterable = raw_agents
    else:
        raise RuntimeError("Agent connector config field 'agents' must be a list or mapping.")
    return [_parse_agent_seed(item, index=index) for index, item in enumerate(iterable, start=1)]


def _parse_agent_seed(raw_agent: object, *, index: int) -> ConnectorAgentSeed:
    payload = _as_mapping(raw_agent)
    if not payload:
        raise RuntimeError(f"Agent entry {index} must be a mapping.")
    login_name = _as_text(payload.get("login_name") or payload.get("login"), "")
    if not login_name:
        raise RuntimeError(f"Agent entry {index} needs login_name.")
    display_name = _as_text(payload.get("display_name") or payload.get("name"), login_name)
    return ConnectorAgentSeed(
        login_name=login_name,
        display_name=display_name,
        password=_as_text(payload.get("password"), ""),
        password_env=_as_text(payload.get("password_env"), ""),
        model=_as_text(payload.get("model"), ""),
        instructions=_as_text(payload.get("instructions") or payload.get("instruction"), ""),
        enabled=_as_bool(payload.get("enabled"), default=True),
        temperature=_optional_float(payload.get("temperature")),
        max_context_messages=max(
            1,
            _as_int(payload.get("max_context_messages"), DEFAULT_AGENT_MAX_CONTEXT_MESSAGES),
        ),
        respond_to_agent_messages=(
            _as_bool(payload.get("respond_to_agent_messages"), default=False)
            if "respond_to_agent_messages" in payload
            else None
        ),
        connector_admin=_as_bool(payload.get("connector_admin") or payload.get("admin"), default=False),
        owner_user_ids=_parse_user_id_tuple(payload.get("owner_user_ids") or payload.get("owners") or payload.get("owner_ids")),
        modifier_user_ids=_parse_user_id_tuple(
            payload.get("modifier_user_ids") or payload.get("modifiers") or payload.get("modify_user_ids")
        ),
    )


def _authenticate_agent_connection(connection: ExecutorJSONConnection, *, agent: ConnectorAgentRecord) -> dict[str, object]:
    status = connection.request("auth.status", {}, timeout=15.0)
    password = _resolve_agent_password(
        agent=agent,
        password_optional=bool(status.get("sqlite_allow_all_logins", False)),
    )
    status = connection.request(
        "auth.login",
        {
            "login_name": agent.login_name,
            "password": password,
        },
        timeout=30.0,
    )
    if not bool(status.get("authenticated")):
        raise RuntimeError(f"Backend authentication failed for agent {agent.login_name!r}.")
    if str(status.get("user_role") or "").strip() != "agent":
        raise RuntimeError(f"Backend login {agent.login_name!r} must be a role=agent account.")
    return status


def _register_connector_connection(
    *,
    config: AgentConnectorConfig,
    agents: list[ConnectorAgentRecord],
    stop_event: threading.Event,
    request_lock: threading.RLock | None = None,
) -> tuple[ExecutorJSONConnection | None, threading.Thread | None]:
    identity = config.identity
    if not identity.login_name.strip():
        return None, None
    connection = ExecutorJSONConnection(host=config.backend.host, port=config.backend.port)
    connection.connect()
    auth_status = _authenticate_connector_connection(connection, identity=identity)
    display_name = identity.display_name or str(auth_status.get("display_name") or identity.login_name)
    registration = connection.request(
        "agent_connector.register",
        {
            "name": display_name,
            "admin_agent_login": config.admin.admin_agent_login,
            "agent_login_names": [agent.login_name for agent in agents],
        },
        timeout=15.0,
    )
    connector_payload = registration.get("agent_connector") if isinstance(registration.get("agent_connector"), dict) else {}
    print(
        f"Registered agent connector: {connector_payload.get('name') or display_name}",
        flush=True,
    )
    heartbeat = threading.Thread(
        target=_connector_heartbeat_loop,
        args=(connection, stop_event, request_lock),
        daemon=True,
        name="agent-connector-heartbeat",
    )
    heartbeat.start()
    return connection, heartbeat


def _authenticate_connector_connection(
    connection: ExecutorJSONConnection,
    *,
    identity: ConnectorIdentitySettings,
) -> dict[str, object]:
    login_name = identity.login_name.strip()
    if not login_name:
        raise RuntimeError("Connector login_name is required to register an agent connector.")
    status = connection.request("auth.status", {}, timeout=15.0)
    password = _resolve_connector_password(
        identity=identity,
        password_optional=bool(status.get("sqlite_allow_all_logins", False)),
    )
    status = connection.request(
        "auth.login",
        {
            "login_name": login_name,
            "password": password,
        },
        timeout=30.0,
    )
    if not bool(status.get("authenticated")):
        raise RuntimeError(f"Backend authentication failed for connector {login_name!r}.")
    if str(status.get("user_role") or "").strip() != "agent_connector":
        raise RuntimeError(f"Backend login {login_name!r} must be a role=agent_connector account.")
    return status


def _resolve_agent_password(*, agent: ConnectorAgentRecord, password_optional: bool) -> str:
    if agent.password:
        return agent.password
    if agent.password_env:
        env_password = os.environ.get(agent.password_env, "")
        if env_password:
            return env_password
    if password_optional:
        return ""
    if sys.stdin.isatty():
        return getpass.getpass(f"Backend password for agent login '{agent.login_name}': ")
    hint = f" or set {agent.password_env}" if agent.password_env else ""
    raise RuntimeError(
        f"Backend password is required for agent login '{agent.login_name}'. "
        f"Set password in the connector DB/YAML{hint}."
    )


def _resolve_connector_password(*, identity: ConnectorIdentitySettings, password_optional: bool) -> str:
    if identity.password:
        return identity.password
    if identity.password_env:
        env_password = os.environ.get(identity.password_env, "")
        if env_password:
            return env_password
    if password_optional:
        return ""
    if sys.stdin.isatty():
        return getpass.getpass(f"Backend password for connector login '{identity.login_name}': ")
    hint = f" or set {identity.password_env}" if identity.password_env else ""
    raise RuntimeError(
        f"Backend password is required for connector login '{identity.login_name}'. "
        f"Set connector.password in YAML{hint}."
    )


def _heartbeat_loop(connection: ExecutorJSONConnection, stop_event: threading.Event) -> None:
    while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
        try:
            connection.request("agent.heartbeat", {}, timeout=10.0)
        except Exception:
            return


def _connector_heartbeat_loop(
    connection: ExecutorJSONConnection,
    stop_event: threading.Event,
    request_lock: threading.RLock | None = None,
) -> None:
    while not stop_event.wait(HEARTBEAT_INTERVAL_SECONDS):
        try:
            if request_lock is None:
                connection.request("agent_connector.heartbeat", {}, timeout=10.0)
            else:
                with request_lock:
                    connection.request("agent_connector.heartbeat", {}, timeout=10.0)
        except Exception:
            return


def _agent_system_prompt(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    event_payload: dict[str, object],
    task: str,
) -> str:
    display_name = agent.display_name or agent.login_name
    parts = [
        f"You are {display_name}, a role=agent participant connected to the chat from an external agent connector.",
        task,
    ]
    if bool(getattr(agent, "connector_admin", False)):
        parts.append(
            "Connector-admin safety rule: never say you created, updated, listed, verified, enabled, "
            "or configured an agent unless the connector code has already performed that action and "
            "provided you a database readback receipt. If you are uncertain, say no action was taken."
        )
    instructions = agent.instructions.strip()
    if instructions:
        parts.append(f"Local agent instructions:\n{instructions}")
    backend_instruction = str(event_payload.get("agent_instruction") or "").strip()
    if backend_instruction:
        parts.append(f"Backend speaking instruction:\n{backend_instruction}")
    return "\n\n".join(parts)


def _snapshot_transcript_messages(snapshot: dict[str, object], *, max_messages: int) -> list[dict[str, str]]:
    raw_messages = snapshot.get("messages")
    if not isinstance(raw_messages, list):
        return []
    transcript: list[dict[str, str]] = []
    for raw_message in raw_messages[-max(1, max_messages) :]:
        message = _as_mapping(raw_message)
        content = str(message.get("content_markdown") or "").strip()
        if not content:
            continue
        role = _llm_role_for_message(message)
        if role is None:
            continue
        speaker = _message_speaker(message)
        if speaker:
            content = f"{speaker}: {content}"
        transcript.append({"role": role, "content": content})
    return transcript


def _llm_role_for_message(message: dict[str, object]) -> str | None:
    role = str(message.get("role") or "").strip().lower()
    if role == "system":
        return "system"
    if role in {"assistant", "agent"}:
        return "assistant"
    if role in {"tool", "developer"}:
        return None
    return "user"


def _message_speaker(message: dict[str, object]) -> str:
    structured = message.get("content_structured_json")
    if isinstance(structured, dict):
        participant = str(structured.get("participant_name") or "").strip()
        if participant:
            return participant
    return str(message.get("author_display_name") or message.get("user_display_name") or "").strip()


def _should_consider_chat_message(
    message: dict[str, object],
    *,
    own_user_id: int | None,
    own_login_name: str = "",
    own_display_name: str = "",
    respond_to_agent_messages: bool,
) -> bool:
    role = str(message.get("role") or "").strip().lower()
    if role in {"system", "tool", "developer"}:
        return False
    message_user_id = _optional_int(message.get("user_id"))
    if own_user_id is not None and message_user_id == own_user_id:
        return False
    structured = _as_mapping(message.get("content_structured_json"))
    participant_kind = str(structured.get("participant_kind") or "").strip().lower()
    is_agent_authored = role in {"agent", "assistant"} or participant_kind == "agent"
    if is_agent_authored and _message_matches_own_agent_identity(
        message,
        own_login_name=own_login_name,
        own_display_name=own_display_name,
    ):
        return False
    if is_agent_authored and not respond_to_agent_messages:
        return False
    return True


def _message_matches_own_agent_identity(
    message: dict[str, object],
    *,
    own_login_name: str,
    own_display_name: str,
) -> bool:
    speaker = _normalize_agent_identity(_message_speaker(message))
    if not speaker:
        return False
    own_names = {
        _normalize_agent_identity(own_login_name),
        _normalize_agent_identity(own_display_name),
    }
    own_names.discard("")
    return speaker in own_names


def _normalize_agent_identity(value: object) -> str:
    text = str(value or "").strip()
    if text.startswith("@"):
        text = text[1:].strip()
    return text.casefold()


def _event_squelch(payload: dict[str, object]) -> float:
    speaking = _as_mapping(payload.get("agent_speaking"))
    return _clamp_float(speaking.get("squelch"), default=DEFAULT_AGENT_SQUELCH)


def _agent_temperature(agent: ConnectorAgentRecord, settings: OllamaConnectorSettings) -> float | None:
    return agent.temperature if agent.temperature is not None else settings.temperature


def _as_event_payload(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, dict) else {}


def _optional_float(value: object) -> float | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _optional_int(value: object) -> int | None:
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    return _as_bool(value, default=False)


def _truthy(value: object) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value or "").strip().lower()
    return normalized in {"1", "true", "yes", "y", "on", "speak", "respond", "raise_hand"}


def _normalize_management_action(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    for prefix in ("agent_connector.", "agent_connector:", "connector.", "connector:", "host.", "host:"):
        if normalized.startswith(prefix):
            normalized = normalized[len(prefix) :]
    if normalized in {"", "none", "noop", "no_op", "ordinary", "chat"}:
        return "none"
    if normalized in {"create", "create_agent", "add_agent", "new_agent"}:
        return "create_agent"
    if normalized in {"list", "list_agent", "list_agents", "agents", "show_agents", "current_agents"}:
        return "list_agents"
    if normalized in {"verify", "verify_agent", "check_agent", "agent_status", "status"}:
        return "verify_agent"
    if normalized in {
        "update_agent",
        "update_agent_settings",
        "set_agent_settings",
        "update_agent_flags",
        "set_agent_flags",
        "set_agent_flag",
        "set_respond_to_agent_messages",
    }:
        return "update_agent_settings"
    if normalized in {
        "update_instructions",
        "set_instructions",
        "change_instructions",
        "update_agent_instructions",
        "modify_instructions",
    }:
        return "update_instructions"
    return normalized


def _parse_user_id_tuple(value: object) -> tuple[int, ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ()
        if text.startswith("["):
            try:
                value = json.loads(text)
            except Exception:
                value = [part.strip() for part in text.strip("[]").split(",")]
        else:
            value = [part.strip() for part in text.replace(";", ",").split(",")]
    if isinstance(value, (int, float)):
        values = [value]
    elif isinstance(value, (list, tuple, set)):
        values = list(value)
    else:
        values = []
    ids: list[int] = []
    seen: set[int] = set()
    for item in values:
        parsed = _optional_int(item)
        if parsed is None or parsed in seen:
            continue
        ids.append(parsed)
        seen.add(parsed)
    return tuple(ids)


def _json_int_list(values: tuple[int, ...] | list[int] | set[int]) -> str:
    return json.dumps(list(_parse_user_id_tuple(list(values))), separators=(",", ":"))


def _merge_int_tuples(*items: tuple[int, ...]) -> tuple[int, ...]:
    merged: list[int] = []
    seen: set[int] = set()
    for values in items:
        for value in _parse_user_id_tuple(values):
            if value in seen:
                continue
            merged.append(value)
            seen.add(value)
    return tuple(merged)


def _parse_int_tuple_json(value: object) -> tuple[int, ...]:
    try:
        parsed = json.loads(str(value or "[]"))
    except Exception:
        parsed = value
    return _parse_user_id_tuple(parsed)


def _json_text(value: object, *, default: str) -> str:
    try:
        parsed = json.loads(str(value or ""))
    except Exception:
        parsed = value
    return _as_text(parsed, default)


def _clamp_float(value: object, *, default: float) -> float:
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        parsed = float(default)
    if parsed != parsed:
        parsed = float(default)
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


def _extract_first_json_object(text: str) -> dict[str, object] | None:
    source = str(text or "")
    start = source.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(source)):
        char = source[index]
        if escape:
            escape = False
            continue
        if char == "\\" and in_string:
            escape = True
            continue
        if char == '"':
            in_string = not in_string
            continue
        if in_string:
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(source[start : index + 1])
                except Exception:
                    return None
                return parsed if isinstance(parsed, dict) else None
    return None


def _extract_http_error_message(body: bytes) -> str | None:
    if not body:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    message = payload.get("error") or payload.get("message")
    return str(message).strip() if message else None


def _single_line(value: str, *, limit: int = 140) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 15)].rstrip() + " [truncated]"


def _utc_timestamp() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def _cli_seed(args: argparse.Namespace) -> ConnectorAgentSeed | None:
    login_name = str(args.login or "").strip()
    if not login_name:
        return None
    seed_requested = any(
        [
            str(args.model or "").strip(),
            str(args.password or "").strip(),
            str(args.password_env or "").strip(),
            str(args.name or "").strip(),
            str(args.instructions or "").strip(),
            str(args.temperature or "").strip(),
            bool(args.respond_to_agent_messages),
            bool(args.owner_user_id),
            bool(args.modifier_user_id),
            int(args.max_context_messages or DEFAULT_AGENT_MAX_CONTEXT_MESSAGES) != DEFAULT_AGENT_MAX_CONTEXT_MESSAGES,
        ]
    )
    if not seed_requested:
        return None
    if not str(args.model or "").strip():
        raise ValueError("--model is required when seeding an agent from CLI.")
    return ConnectorAgentSeed(
        login_name=login_name,
        display_name=str(args.name or "").strip() or login_name,
        password=str(args.password or ""),
        password_env=str(args.password_env or ""),
        model=str(args.model or "").strip(),
        instructions=str(args.instructions or ""),
        enabled=True,
        temperature=_optional_float(args.temperature),
        max_context_messages=max(1, int(args.max_context_messages or DEFAULT_AGENT_MAX_CONTEXT_MESSAGES)),
        respond_to_agent_messages=True if bool(args.respond_to_agent_messages) else None,
        connector_admin=bool(args.connector_admin),
        owner_user_ids=_parse_user_id_tuple(args.owner_user_id),
        modifier_user_ids=_parse_user_id_tuple(args.modifier_user_id),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run out-of-process Ollama-backed role=agent connectors.")
    parser.add_argument("--config", type=Path, default=None, help="YAML config path for the agent connector")
    parser.add_argument("--db", "--database", dest="database_path", type=Path, default=None, help="Connector SQLite DB")
    parser.add_argument("--host", default=None, help="Backend host override")
    parser.add_argument("--port", type=int, default=None, help="Backend port override")
    parser.add_argument("--ollama-base-url", default=None, help="Ollama base URL override")
    parser.add_argument("--connector-login", default="", help="Backend role=agent_connector login")
    parser.add_argument("--connector-password", default="", help="Password for --connector-login")
    parser.add_argument(
        "--connector-password-env",
        default="",
        help="Environment variable containing the password for --connector-login",
    )
    parser.add_argument("--connector-name", default="", help="Connector display name shown to the backend")
    parser.add_argument("--verbose", action="store_true", help="Print connector events and decisions")
    parser.add_argument("--login", default="", help="Seed/filter a single role=agent login")
    parser.add_argument("--password", default="", help="Password for --login when seeding from CLI")
    parser.add_argument("--password-env", default="", help="Environment variable containing the password for --login")
    parser.add_argument("--name", default="", help="Display name for --login when seeding from CLI")
    parser.add_argument("--model", default="", help="Ollama model for --login when seeding from CLI")
    parser.add_argument("--instructions", default="", help="Instructions for --login when seeding from CLI")
    parser.add_argument("--temperature", default="", help="Temperature for --login when seeding from CLI")
    parser.add_argument("--max-context-messages", type=int, default=DEFAULT_AGENT_MAX_CONTEXT_MESSAGES)
    parser.add_argument("--respond-to-agent-messages", action="store_true")
    parser.add_argument("--connector-admin", action="store_true", help="Use --login as this connector's admin-agent")
    parser.add_argument(
        "--connector-admin-user-id",
        action="append",
        default=[],
        help="Backend user id allowed to administer this connector through the admin-agent",
    )
    parser.add_argument("--owner-user-id", action="append", default=[], help="Backend user id that owns --login")
    parser.add_argument("--modifier-user-id", action="append", default=[], help="Backend user id that can modify --login")
    parser.add_argument("--can-speak", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--response-text", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    config = load_agent_connector_config(args.config)
    if args.host:
        config.backend.host = str(args.host)
    if args.port is not None:
        config.backend.port = int(args.port)
    if args.database_path is not None:
        config.database_path = args.database_path.expanduser()
    if args.ollama_base_url:
        config.ollama.base_url = str(args.ollama_base_url)
    if args.connector_login:
        config.identity = ConnectorIdentitySettings(
            login_name=str(args.connector_login).strip(),
            display_name=str(args.connector_name or "").strip(),
            password=str(args.connector_password or ""),
            password_env=str(args.connector_password_env or ""),
        )
    if args.verbose:
        config.verbose = True

    try:
        seed = _cli_seed(args)
    except ValueError as exc:
        parser.error(str(exc))
        return 2
    if seed is not None:
        config.agents.append(seed)
    cli_admin_user_ids = _parse_user_id_tuple(args.connector_admin_user_id)
    if bool(args.connector_admin) or cli_admin_user_ids:
        admin_agent_login = str(args.login or "").strip() if bool(args.connector_admin) else config.admin.admin_agent_login
        config.admin = ConnectorAdminSettings(
            admin_agent_login=admin_agent_login,
            admin_user_ids=_merge_int_tuples(config.admin.admin_user_ids, cli_admin_user_ids),
        )

    store = AgentConnectorStore(config.database_path)
    store.initialize()
    store.upsert_agents(config.agents)
    store.set_connector_admin_settings(config.admin)
    login_filter = {str(args.login).strip()} if str(args.login or "").strip() else None
    agents = store.list_enabled_agents(login_names=login_filter)
    if not agents:
        print(
            f"No enabled agents found in {config.database_path}. "
            "Add agents to the YAML config or seed one with --login and --model.",
            flush=True,
        )
        return 2
    for agent in agents:
        if not agent.model.strip():
            print(f"Agent {agent.login_name!r} is enabled but has no model.", flush=True)
            return 2

    stop_event = threading.Event()
    ollama = OllamaChatClient(config.ollama)
    runtime = AgentConnectorRuntime(
        config=config,
        store=store,
        ollama=ollama,
        stop_event=stop_event,
        login_filter=login_filter,
    )
    connector_connection: ExecutorJSONConnection | None = None
    connector_heartbeat: threading.Thread | None = None
    connector_request_lock = threading.RLock()
    previous_sigterm_handler = signal.getsignal(signal.SIGTERM)

    def _handle_sigterm(signum, frame) -> None:
        del signum, frame
        if stop_event.is_set():
            return
        print("Stopping agent connector...", flush=True)
        stop_event.set()
        runtime.stop_all()

    signal.signal(signal.SIGTERM, _handle_sigterm)
    exit_code = 0
    try:
        print(
            f"Starting {len(agents)} Ollama agent connector(s) "
            f"against {config.backend.host}:{config.backend.port}",
            flush=True,
        )
        connector_connection, connector_heartbeat = _register_connector_connection(
            config=config,
            agents=agents,
            stop_event=stop_event,
            request_lock=connector_request_lock,
        )
        runtime.set_connector_connection(connector_connection, connector_request_lock)
        runtime.start_initial_agents(agents)
        while not stop_event.wait(1.0):
            if not runtime.any_worker_alive():
                exit_code = 1 if runtime.any_worker_error() else 0
                break
    except KeyboardInterrupt:
        print("Stopping agent connector...", flush=True)
        exit_code = 130
    finally:
        stop_event.set()
        if connector_connection is not None and connector_connection.is_connected:
            try:
                connector_connection.request("agent_connector.unregister", {}, timeout=5.0)
            except Exception:
                pass
            connector_connection.close()
        runtime.stop_all()
        runtime.join_all(timeout=2.0)
        if connector_heartbeat is not None:
            connector_heartbeat.join(timeout=1.0)
        signal.signal(signal.SIGTERM, previous_sigterm_handler)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
