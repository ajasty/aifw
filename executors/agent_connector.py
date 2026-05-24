from __future__ import annotations

import argparse
from copy import deepcopy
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
import time
from typing import Any, Callable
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
    DEFAULT_CLAUDE_MAX_TOKENS,
    DEFAULT_CLAUDE_MAX_TOOL_ROUNDS,
    DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_EXTERNAL_BASE_URL,
    DEFAULT_LLM_RUN_BASE_URL,
    DEFAULT_OLLAMA_BASE_URL,
    DEFAULT_VLLM_BASE_URL,
    _as_bool,
    _as_float,
    _as_int,
    _as_mapping,
    _as_path,
    _as_text,
    _load_yaml_mapping,
    load_workspace_backend_config,
)
from llm_backends.base import LLMProvider, ProviderKind, ProviderStreamRequest, format_tool_error_result
from llm_backends.factory import ProviderConfig, build_provider
from llm_backends.llm_run_provider import LLMRunProvider, LLMRunProviderConfig
from llm_backends.vllm_provider import VLLMProviderConfig
from llm_backends.ollama_web_tools import (
    FallbackWebToolClient,
    FallbackWebToolConfig,
    format_web_fetch_result,
    format_web_search_result,
)
from llm_backends.routing_provider import resolve_provider_for_model
from executors.tool_support import (
    BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME,
    ProviderFunctionTool,
    WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
    extract_harmony_tool_calls,
    extract_xml_tool_calls,
    preferred_tool_format_for_model,
    render_tool_format_guidance,
    tool_to_function_call_payload,
)
from lib.workspace_defaults import (
    REASONING_EFFORT_OPTIONS,
    ollama_model_supports_thinking,
    ollama_reasoning_requests_thinking,
    ollama_think_argument_for_reasoning_effort,
)
from lib.workspace_paths import get_app_paths
from lib.workspace_transport.headless import ExecutorJSONConnection


DEFAULT_CONFIG_FILENAME = "agent-connector.yaml"
DEFAULT_DATABASE_FILENAME = "agent-connector.sqlite3"
DEFAULT_AGENT_MAX_CONTEXT_MESSAGES = 24
PRESERVED_SUMMARY_TAIL_MESSAGE_COUNT = 4
DEFAULT_AGENT_SQUELCH = 0.5
HEARTBEAT_INTERVAL_SECONDS = 10.0
AGENT_CONNECTOR_MAX_TOOL_ROUNDS = 6
AGENT_CONNECTOR_TOOL_TIMEOUT_SECONDS = 90.0
AGENT_CONNECTOR_TOOL_POLL_INITIAL_SECONDS = 0.5
AGENT_CONNECTOR_TOOL_POLL_MAX_SECONDS = 2.0
AGENT_CONNECTOR_TRACE_VALUE_LIMIT = 6000
CONNECTOR_MANAGEMENT_NOOP_TEXT = (
    "I did not modify the connector. I could not extract a supported connector "
    "management command from that request, so no create/update/list/verify action was run."
)


@dataclass(slots=True)
class ConnectorBackendSettings:
    host: str = BACKEND_DEFAULT_HOST
    port: int = BACKEND_DEFAULT_PORT


@dataclass(slots=True, frozen=True)
class AgentResponseTextParts:
    response_text: str
    thinking_text: str = ""


@dataclass(slots=True)
class OllamaConnectorSettings:
    base_url: str = DEFAULT_OLLAMA_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    stream_idle_timeout_seconds: float = 120.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS
    temperature: float | None = None


@dataclass(slots=True)
class OpenAIConnectorSettings:
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS
    temperature: float | None = None


@dataclass(slots=True)
class ExternalConnectorSettings:
    base_url: str = DEFAULT_EXTERNAL_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS
    tool_format: str = "auto"
    temperature: float | None = None


@dataclass(slots=True)
class LLMRunConnectorSettings:
    base_url: str = DEFAULT_LLM_RUN_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS
    temperature: float | None = None
    backends: tuple["LLMRunBackendSettings", ...] = field(default_factory=tuple)


@dataclass(slots=True, frozen=True)
class LLMRunBackendSettings:
    name: str = ""
    base_url: str = DEFAULT_LLM_RUN_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS


@dataclass(slots=True)
class VLLMConnectorSettings:
    base_url: str = DEFAULT_VLLM_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS
    tool_format: str = "auto"
    extra_body_json: str = ""
    temperature: float | None = None
    backends: tuple["VLLMBackendSettings", ...] = field(default_factory=tuple)


@dataclass(slots=True, frozen=True)
class VLLMBackendSettings:
    name: str = ""
    base_url: str = DEFAULT_VLLM_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = AGENT_CONNECTOR_MAX_TOOL_ROUNDS
    tool_format: str = "auto"
    extra_body_json: str = ""


@dataclass(slots=True)
class ClaudeConnectorSettings:
    api_key: str = ""
    request_timeout_seconds: float = DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS
    max_tool_rounds: int = DEFAULT_CLAUDE_MAX_TOOL_ROUNDS
    max_tokens: int = DEFAULT_CLAUDE_MAX_TOKENS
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
    reasoning_effort: str = ""
    instructions: str = ""
    enabled: bool = True
    temperature: float | None = None
    max_context_messages: int = DEFAULT_AGENT_MAX_CONTEXT_MESSAGES
    respond_to_agent_messages: bool | None = None
    connector_admin: bool = False
    owner_user_ids: tuple[int, ...] = ()
    modifier_user_ids: tuple[int, ...] = ()
    gpu_affinity: str = ""
    extra_tools: tuple[dict[str, object], ...] = ()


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
    gpu_affinity: str = ""
    extra_tools: tuple[dict[str, object], ...] = ()
    reasoning_effort: str = ""


@dataclass(slots=True, frozen=True)
class ConnectorAdminSettings:
    admin_agent_login: str = ""
    admin_user_ids: tuple[int, ...] = ()


@dataclass(slots=True)
class AgentConnectorConfig:
    backend: ConnectorBackendSettings = field(default_factory=ConnectorBackendSettings)
    database_path: Path = field(default_factory=lambda: get_app_paths().base_dir / DEFAULT_DATABASE_FILENAME)
    model_provider: ProviderKind = "ollama"
    enabled_model_providers: tuple[ProviderKind, ...] = ("ollama",)
    openai: OpenAIConnectorSettings = field(default_factory=OpenAIConnectorSettings)
    ollama: OllamaConnectorSettings = field(default_factory=OllamaConnectorSettings)
    external: ExternalConnectorSettings = field(default_factory=ExternalConnectorSettings)
    llm_run: LLMRunConnectorSettings = field(default_factory=LLMRunConnectorSettings)
    vllm: VLLMConnectorSettings = field(default_factory=VLLMConnectorSettings)
    claude: ClaudeConnectorSettings = field(default_factory=ClaudeConnectorSettings)
    identity: ConnectorIdentitySettings = field(default_factory=ConnectorIdentitySettings)
    admin: ConnectorAdminSettings = field(default_factory=ConnectorAdminSettings)
    agents: list[ConnectorAgentSeed] = field(default_factory=list)
    heartbeat_interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS
    verbose: bool = False
    debug: bool = False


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
    source_login_name: str = ""
    password: str = ""
    password_env: str = ""
    model: str = ""
    reasoning_effort: str | None = None
    instructions: str = ""
    enabled: bool = True
    temperature: float | None = None
    max_context_messages: int = DEFAULT_AGENT_MAX_CONTEXT_MESSAGES
    respond_to_agent_messages: bool | None = None
    connector_admin: bool = False
    owner_user_ids: tuple[int, ...] = ()
    modifier_user_ids: tuple[int, ...] = ()
    gpu_affinity: str = ""
    extra_tools: tuple[dict[str, object], ...] = ()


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
                    reasoning_effort TEXT NOT NULL DEFAULT '',
                    gpu_affinity TEXT NOT NULL DEFAULT '',
                    instructions TEXT NOT NULL DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    temperature REAL,
                    max_context_messages INTEGER NOT NULL DEFAULT 24,
                    respond_to_agent_messages INTEGER NOT NULL DEFAULT 0,
                    connector_admin INTEGER NOT NULL DEFAULT 0,
                    owner_user_ids_json TEXT NOT NULL DEFAULT '[]',
                    modifier_user_ids_json TEXT NOT NULL DEFAULT '[]',
                    extra_tools_json TEXT NOT NULL DEFAULT '[]',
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
                reasoning_effort = _normalize_agent_reasoning_effort(agent.reasoning_effort)
                gpu_affinity = _as_gpu_affinity(agent.gpu_affinity)
                if agent.enabled and not model:
                    raise ValueError(f"Agent {login_name!r} needs a model.")
                existing = conn.execute("SELECT * FROM agents WHERE login_name = ?", (login_name,)).fetchone()
                if existing is None:
                    respond_to_agent_messages = bool(agent.respond_to_agent_messages)
                    conn.execute(
                        """
                        INSERT INTO agents (
                            login_name, display_name, password, password_env, model, reasoning_effort, gpu_affinity, instructions,
                            enabled, temperature, max_context_messages, respond_to_agent_messages,
                            connector_admin, owner_user_ids_json, modifier_user_ids_json,
                            extra_tools_json, created_at, updated_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            login_name,
                            display_name,
                            agent.password,
                            agent.password_env,
                            model,
                            reasoning_effort,
                            gpu_affinity,
                            agent.instructions,
                            1 if agent.enabled else 0,
                            agent.temperature,
                            max(1, int(agent.max_context_messages)),
                            1 if respond_to_agent_messages else 0,
                            1 if agent.connector_admin else 0,
                            _json_int_list(agent.owner_user_ids),
                            _json_int_list(agent.modifier_user_ids),
                            _json_extra_tools(agent.extra_tools),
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
                        reasoning_effort = ?,
                        gpu_affinity = ?,
                        instructions = ?,
                        enabled = ?,
                        temperature = ?,
                        max_context_messages = ?,
                        respond_to_agent_messages = ?,
                        connector_admin = ?,
                        owner_user_ids_json = ?,
                        modifier_user_ids_json = ?,
                        extra_tools_json = ?,
                        updated_at = ?
                    WHERE login_name = ?
                    """,
                    (
                        display_name,
                        password,
                        password_env,
                        model,
                        reasoning_effort,
                        gpu_affinity,
                        agent.instructions,
                        1 if agent.enabled else 0,
                        agent.temperature,
                        max(1, int(agent.max_context_messages)),
                        1 if respond_to_agent_messages else 0,
                        1 if agent.connector_admin else 0,
                        _json_int_list(agent.owner_user_ids),
                        _json_int_list(agent.modifier_user_ids),
                        _json_extra_tools(agent.extra_tools),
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
        gpu_affinity: str | None = None,
        reasoning_effort: str | None = None,
    ) -> ConnectorAgentRecord:
        normalized = str(login_name or "").strip()
        if not normalized:
            raise ValueError("Agent login_name is required.")
        updates: dict[str, object] = {}
        if respond_to_agent_messages is not None:
            updates["respond_to_agent_messages"] = 1 if respond_to_agent_messages else 0
        if gpu_affinity is not None:
            updates["gpu_affinity"] = _as_gpu_affinity(gpu_affinity)
        if reasoning_effort is not None:
            updates["reasoning_effort"] = _normalize_agent_reasoning_effort(reasoning_effort)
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
            "reasoning_effort": "TEXT NOT NULL DEFAULT ''",
            "gpu_affinity": "TEXT NOT NULL DEFAULT ''",
            "instructions": "TEXT NOT NULL DEFAULT ''",
            "enabled": "INTEGER NOT NULL DEFAULT 1",
            "temperature": "REAL",
            "max_context_messages": "INTEGER NOT NULL DEFAULT 24",
            "respond_to_agent_messages": "INTEGER NOT NULL DEFAULT 0",
            "connector_admin": "INTEGER NOT NULL DEFAULT 0",
            "owner_user_ids_json": "TEXT NOT NULL DEFAULT '[]'",
            "modifier_user_ids_json": "TEXT NOT NULL DEFAULT '[]'",
            "extra_tools_json": "TEXT NOT NULL DEFAULT '[]'",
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
            reasoning_effort=_normalize_agent_reasoning_effort(row["reasoning_effort"]),
            gpu_affinity=str(row["gpu_affinity"] or ""),
            instructions=str(row["instructions"] or ""),
            enabled=bool(row["enabled"]),
            temperature=float(temperature) if temperature is not None else None,
            max_context_messages=max(1, int(row["max_context_messages"] or DEFAULT_AGENT_MAX_CONTEXT_MESSAGES)),
            respond_to_agent_messages=bool(row["respond_to_agent_messages"]),
            connector_admin=bool(row["connector_admin"]),
            owner_user_ids=_parse_int_tuple_json(row["owner_user_ids_json"]),
            modifier_user_ids=_parse_int_tuple_json(row["modifier_user_ids_json"]),
            extra_tools=_parse_extra_tools_json(row["extra_tools_json"]),
        )


class OllamaChatClient:
    def __init__(self, settings: OllamaConnectorSettings, *, debug: bool = False) -> None:
        self._settings = settings
        self._chat_url = f"{settings.base_url.rstrip('/')}/api/chat"
        self._debug = debug
        self._web_tool_client = FallbackWebToolClient(
            FallbackWebToolConfig(request_timeout_seconds=min(30.0, settings.request_timeout_seconds))
        )

    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None,
        reasoning_effort: str | None = None,
        gpu_affinity: str = "",
        backend_tools: list[ProviderFunctionTool] | None = None,
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None = None,
        allow_local_web_tools: bool = False,
        trace_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        available_tools = _available_agent_connector_tools(
            backend_tools=backend_tools or [],
            backend_tool_callback=backend_tool_callback,
            allow_local_web_tools=allow_local_web_tools,
        )
        working_messages = _messages_with_agent_connector_tool_guidance(
            messages,
            model=model,
            tools=available_tools,
        )

        max_tool_rounds = max(1, int(self._settings.max_tool_rounds))
        for _round in range(max_tool_rounds + 1):
            response = self._chat_round(
                model=model,
                messages=working_messages,
                temperature=temperature,
                reasoning_effort=reasoning_effort,
                tools=available_tools,
            )
            message = response.get("message")
            message_payload = dict(message) if isinstance(message, dict) else {}
            content = str(message_payload.get("content") or response.get("response") or "")
            thinking = str(message_payload.get("thinking") or response.get("thinking") or "").strip()
            if thinking and trace_callback is not None:
                trace_callback({"type": "thinking", "text": thinking, "round": _round})
            tool_calls = _extract_agent_connector_tool_calls(response, tools=available_tools, model=model)
            if not tool_calls:
                return content
            if _round >= max_tool_rounds:
                raise RuntimeError(f"Ollama exceeded the agent connector tool round limit ({max_tool_rounds}).")
            assistant_message: dict[str, Any] = {"role": "assistant", "content": content}
            raw_tool_calls = message_payload.get("tool_calls")
            if isinstance(raw_tool_calls, list):
                assistant_message["tool_calls"] = raw_tool_calls
            working_messages.append(assistant_message)
            for tool_name, arguments in tool_calls:
                if trace_callback is not None:
                    trace_callback(
                        {
                            "type": "tool_call",
                            "tool_name": tool_name,
                            "arguments": arguments,
                            "round": _round,
                        }
                    )
                result = self._execute_tool(
                    tool_name,
                    arguments,
                    backend_tools=backend_tools or [],
                    backend_tool_callback=backend_tool_callback,
                )
                if trace_callback is not None:
                    trace_callback(
                        {
                            "type": "tool_result",
                            "tool_name": tool_name,
                            "arguments": arguments,
                            "result": result,
                            "round": _round,
                        }
                    )
                working_messages.append(
                    {
                        "role": "tool",
                        "tool_name": tool_name,
                        "content": result,
                    }
                )
        raise RuntimeError(f"Ollama exceeded the agent connector tool round limit ({max_tool_rounds}).")

    def _chat_round(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float | None,
        reasoning_effort: str | None,
        tools: list[ProviderFunctionTool],
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "model": model,
            "messages": messages,
            "stream": False,
        }
        if ollama_reasoning_requests_thinking(model, reasoning_effort) and not ollama_model_supports_thinking(model):
            raise RuntimeError(
                f"Model '{model}' does not advertise Ollama thinking support. "
                "Use none/minimal/low thinking effort or switch to a thinking-capable Ollama model."
            )
        think_argument = ollama_think_argument_for_reasoning_effort(model, reasoning_effort)
        if think_argument is not None:
            payload["think"] = think_argument
        if temperature is not None:
            payload["options"] = {"temperature": float(temperature)}
        if tools:
            payload["tools"] = [tool_to_function_call_payload(tool) for tool in tools]
        if self._debug:
            _debug_dump("ollama.request", {"url": self._chat_url, "payload": payload})
        response = self._post_json(payload, timeout=self._settings.request_timeout_seconds)
        if self._debug:
            _debug_dump("ollama.response", response)
        return response

    def _execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        backend_tools: list[ProviderFunctionTool],
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None,
    ) -> str:
        name = str(tool_name or "").strip()
        try:
            if self._debug:
                _debug_dump("tool.request", {"tool_name": name, "arguments": arguments})
            if name == "web_search":
                query = str(arguments.get("query") or "").strip()
                max_results = _optional_int(arguments.get("max_results"))
                result = format_web_search_result(self._web_tool_client.web_search(query, max_results))
            elif name == "web_fetch":
                url = str(arguments.get("url") or "").strip()
                result = format_web_fetch_result(self._web_tool_client.web_fetch(url))
            elif backend_tool_callback is not None and any(tool.name == name for tool in backend_tools):
                result = backend_tool_callback(name, arguments)
            else:
                result = format_tool_error_result(name, f"Unknown or unavailable tool: {name}", status="unknown_tool")
            if self._debug:
                _debug_dump("tool.response", {"tool_name": name, "content": result})
            return result
        except Exception as exc:
            result = format_tool_error_result(name, exc)
            if self._debug:
                _debug_dump("tool.response.error", {"tool_name": name, "content": result})
            return result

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
            if self._debug:
                _debug_dump(
                    "ollama.response.error",
                    {
                        "url": self._chat_url,
                        "status": exc.code,
                        "body": body.decode("utf-8", errors="replace"),
                    },
                )
            raise RuntimeError(_extract_http_error_message(body) or f"Ollama request failed: HTTP {exc.code}") from exc
        except urllib_error.URLError as exc:
            if self._debug:
                _debug_dump("ollama.response.error", {"url": self._chat_url, "error": str(exc.reason or exc)})
            raise RuntimeError(f"Ollama request failed: {exc.reason or exc}") from exc
        try:
            decoded = json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise RuntimeError("Ollama returned invalid JSON.") from exc
        if not isinstance(decoded, dict):
            raise RuntimeError("Ollama returned an unexpected response shape.")
        return decoded


class LLMRunChatClient:
    def __init__(self, settings: LLMRunConnectorSettings, *, debug: bool = False) -> None:
        self._settings = settings
        self._debug = debug
        self._provider = LLMRunProvider(
            LLMRunProviderConfig(
                base_url=settings.base_url,
                api_key=settings.api_key.strip() or None,
                request_timeout_seconds=settings.request_timeout_seconds,
                max_tool_rounds=settings.max_tool_rounds,
            )
        )
        self._web_tool_client = FallbackWebToolClient(
            FallbackWebToolConfig(request_timeout_seconds=min(30.0, settings.request_timeout_seconds))
        )

    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None,
        reasoning_effort: str | None = None,
        gpu_affinity: str = "",
        backend_tools: list[ProviderFunctionTool] | None = None,
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None = None,
        allow_local_web_tools: bool = False,
        trace_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        tools = self._available_tools(
            backend_tools=backend_tools or [],
            backend_tool_callback=backend_tool_callback,
            allow_local_web_tools=allow_local_web_tools,
        )
        callback = None
        if tools:
            callback = lambda tool_name, arguments, _stop=None: self._execute_tool(
                tool_name,
                arguments,
                backend_tools=backend_tools or [],
                backend_tool_callback=backend_tool_callback,
                trace_callback=trace_callback,
            )
        resolved_provider = resolve_provider_for_model(self._provider, model)
        request = ProviderStreamRequest(
            model=resolved_provider.model,
            messages=list(messages),
            latest_user_text=_latest_user_text(messages),
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            # Trace callbacks also record tool calls/results. Do not force
            # llm-run visible reasoning here: that switches text models into an
            # internal structured-envelope mode and can fail otherwise normal
            # prose answers when the model emits the wrong JSON shape.
            reasoning_visibility=None,
            gpu_affinity=gpu_affinity,
            allow_web_tools=False,
            backend_tools=tools,
            backend_tool_callback=callback,
        )
        if self._debug:
            _debug_dump(
                "llm_run.request",
                {
                    "base_url": self._settings.base_url,
                    "model": resolved_provider.qualified_model,
                    "messages": messages,
                    "tool_names": [tool.name for tool in tools],
                },
            )

        full_text = ""
        completed = False
        for event in resolved_provider.provider.stream_response(request):
            if event.type == "response.output_text.delta":
                full_text += event.delta or ""
            elif event.type == "response.output_text.done":
                if event.text:
                    full_text = event.text
            elif event.type in {"response.thinking.delta", "response.thinking.done"}:
                feedback = event.delta if event.type.endswith(".delta") else event.text
                if feedback and trace_callback is not None:
                    trace_callback({"type": "thinking", "text": feedback, "round": 0})
            elif event.type == "response.completed":
                completed = True
                if event.text:
                    full_text = _prefer_longer_text(full_text, event.text)
            elif event.type == "response.incomplete":
                reason = event.incomplete_reason or "unknown_reason"
                raise RuntimeError(f"llm-run response incomplete: {reason}")
            elif event.type == "response.failed":
                raise RuntimeError(event.error_message or "llm-run response failed.")
            elif event.type == "error":
                raise RuntimeError(event.error_message or "Unknown llm-run streaming error.")

        if not completed:
            raise RuntimeError("llm-run response stream ended before completion.")
        if self._debug:
            _debug_dump("llm_run.response", {"text": full_text})
        return full_text

    @staticmethod
    def _available_tools(
        *,
        backend_tools: list[ProviderFunctionTool],
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None,
        allow_local_web_tools: bool,
    ) -> list[ProviderFunctionTool]:
        tools: list[ProviderFunctionTool] = []
        if allow_local_web_tools:
            tools.extend([WEB_SEARCH_TOOL, WEB_FETCH_TOOL])
        if backend_tool_callback is not None:
            tools.extend(backend_tools)
        return tools

    def _execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        backend_tools: list[ProviderFunctionTool],
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None,
        trace_callback: Callable[[dict[str, Any]], None] | None,
    ) -> str:
        name = str(tool_name or "").strip()
        if trace_callback is not None:
            trace_callback({"type": "tool_call", "tool_name": name, "arguments": arguments, "round": 0})
        try:
            if self._debug:
                _debug_dump("tool.request", {"tool_name": name, "arguments": arguments})
            if name == "web_search":
                query = str(arguments.get("query") or "").strip()
                max_results = _optional_int(arguments.get("max_results"))
                result = format_web_search_result(self._web_tool_client.web_search(query, max_results))
            elif name == "web_fetch":
                url = str(arguments.get("url") or "").strip()
                result = format_web_fetch_result(self._web_tool_client.web_fetch(url))
            elif backend_tool_callback is not None and any(tool.name == name for tool in backend_tools):
                result = backend_tool_callback(name, arguments)
            else:
                result = format_tool_error_result(name, f"Unknown or unavailable tool: {name}", status="unknown_tool")
            if self._debug:
                _debug_dump("tool.response", {"tool_name": name, "content": result})
        except Exception as exc:
            result = format_tool_error_result(name, exc)
            if self._debug:
                _debug_dump("tool.response.error", {"tool_name": name, "content": result})
        if trace_callback is not None:
            trace_callback({"type": "tool_result", "tool_name": name, "arguments": arguments, "result": result, "round": 0})
        return result


class ProviderChatClient:
    def __init__(
        self,
        provider_config: ProviderConfig,
        *,
        openai_api_key: str = "",
        debug: bool = False,
        provider: LLMProvider | None = None,
    ) -> None:
        self._provider_config = provider_config
        self._openai_api_key = str(openai_api_key or os.environ.get("OPENAI_API_KEY", "")).strip()
        self._debug = debug
        self._provider = provider or build_provider(provider_config)
        self._web_tool_client = FallbackWebToolClient(
            FallbackWebToolConfig(request_timeout_seconds=min(30.0, _provider_request_timeout(provider_config)))
        )

    def chat(
        self,
        *,
        model: str,
        messages: list[dict[str, str]],
        temperature: float | None,
        reasoning_effort: str | None = None,
        gpu_affinity: str = "",
        backend_tools: list[ProviderFunctionTool] | None = None,
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None = None,
        allow_local_web_tools: bool = False,
        trace_callback: Callable[[dict[str, Any]], None] | None = None,
    ) -> str:
        tools = self._available_tools(
            backend_tools=backend_tools or [],
            backend_tool_callback=backend_tool_callback,
            allow_local_web_tools=allow_local_web_tools,
        )
        callback = None
        if tools:
            callback = lambda tool_name, arguments, _stop=None: self._execute_tool(
                tool_name,
                arguments,
                backend_tools=backend_tools or [],
                backend_tool_callback=backend_tool_callback,
                trace_callback=trace_callback,
            )
        resolved_provider = resolve_provider_for_model(self._provider, model)
        request = ProviderStreamRequest(
            model=resolved_provider.model,
            messages=list(messages),
            latest_user_text=_latest_user_text(messages),
            temperature=temperature,
            reasoning_effort=reasoning_effort,
            # Trace callbacks also record tool calls/results. Do not force
            # llm-run visible reasoning here: that switches text models into an
            # internal structured-envelope mode and can fail otherwise normal
            # prose answers when the model emits the wrong JSON shape.
            reasoning_visibility=None,
            gpu_affinity=gpu_affinity,
            api_key=self._openai_api_key,
            allow_web_tools=False,
            backend_tools=tools,
            backend_tool_callback=callback,
        )
        if self._debug:
            _debug_dump(
                "provider.request",
                {
                    "provider": self._provider_config.provider,
                    "enabled_providers": list(self._provider_config.enabled_providers),
                    "model": resolved_provider.qualified_model,
                    "messages": messages,
                    "tool_names": [tool.name for tool in tools],
                },
            )

        full_text = ""
        completed = False
        for event in resolved_provider.provider.stream_response(request):
            if event.type == "response.output_text.delta":
                full_text += event.delta or ""
            elif event.type == "response.output_text.done":
                if event.text:
                    full_text = event.text
            elif event.type in {"response.thinking.delta", "response.thinking.done"}:
                feedback = event.delta if event.type.endswith(".delta") else event.text
                if feedback and trace_callback is not None:
                    trace_callback({"type": "thinking", "text": feedback, "round": 0})
            elif event.type == "response.completed":
                completed = True
                if event.text:
                    full_text = _prefer_longer_text(full_text, event.text)
            elif event.type == "response.incomplete":
                reason = event.incomplete_reason or "unknown_reason"
                raise RuntimeError(f"{self._provider_config.provider} response incomplete: {reason}")
            elif event.type == "response.failed":
                raise RuntimeError(event.error_message or f"{self._provider_config.provider} response failed.")
            elif event.type == "error":
                raise RuntimeError(event.error_message or f"Unknown {self._provider_config.provider} streaming error.")

        if not completed:
            raise RuntimeError(f"{self._provider_config.provider} response stream ended before completion.")
        if self._debug:
            _debug_dump("provider.response", {"text": full_text})
        return full_text

    @staticmethod
    def _available_tools(
        *,
        backend_tools: list[ProviderFunctionTool],
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None,
        allow_local_web_tools: bool,
    ) -> list[ProviderFunctionTool]:
        tools: list[ProviderFunctionTool] = []
        if allow_local_web_tools:
            tools.extend([WEB_SEARCH_TOOL, WEB_FETCH_TOOL])
        if backend_tool_callback is not None:
            tools.extend(backend_tools)
        return tools

    def _execute_tool(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        backend_tools: list[ProviderFunctionTool],
        backend_tool_callback: Callable[[str, dict[str, Any]], str] | None,
        trace_callback: Callable[[dict[str, Any]], None] | None,
    ) -> str:
        name = str(tool_name or "").strip()
        if trace_callback is not None:
            trace_callback({"type": "tool_call", "tool_name": name, "arguments": arguments, "round": 0})
        try:
            if self._debug:
                _debug_dump("tool.request", {"tool_name": name, "arguments": arguments})
            if name == "web_search":
                query = str(arguments.get("query") or "").strip()
                max_results = _optional_int(arguments.get("max_results"))
                result = format_web_search_result(self._web_tool_client.web_search(query, max_results))
            elif name == "web_fetch":
                url = str(arguments.get("url") or "").strip()
                result = format_web_fetch_result(self._web_tool_client.web_fetch(url))
            elif backend_tool_callback is not None and any(tool.name == name for tool in backend_tools):
                result = backend_tool_callback(name, arguments)
            else:
                result = format_tool_error_result(name, f"Unknown or unavailable tool: {name}", status="unknown_tool")
            if self._debug:
                _debug_dump("tool.response", {"tool_name": name, "content": result})
        except Exception as exc:
            result = format_tool_error_result(name, exc)
            if self._debug:
                _debug_dump("tool.response.error", {"tool_name": name, "content": result})
        if trace_callback is not None:
            trace_callback({"type": "tool_result", "tool_name": name, "arguments": arguments, "result": result, "round": 0})
        return result


AgentConnectorModelClient = OllamaChatClient | LLMRunChatClient | ProviderChatClient


class AgentConnectorRuntime:
    def __init__(
        self,
        *,
        config: AgentConnectorConfig,
        store: AgentConnectorStore,
        ollama: AgentConnectorModelClient,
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
                aggregate_heartbeat=self._connector_connection is not None,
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
            payload = _backend_request(
                connection,
                "agent_connector.provision_agent_login",
                {
                    "login_name": seed.login_name,
                    "display_name": seed.display_name,
                    "password": password,
                },
                timeout=30.0,
                debug=self.config.debug,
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
        agent_login_names = self.agent_heartbeat_login_names()
        try:
            with request_lock:
                _backend_request(
                    connection,
                    "agent_connector.heartbeat",
                    {
                        "admin_agent_login": self.config.admin.admin_agent_login,
                        "agent_login_names": agent_login_names,
                    },
                    timeout=10.0,
                    debug=self.config.debug,
                )
        except Exception:
            return

    def agent_heartbeat_login_names(self) -> list[str]:
        with self._lock:
            return sorted(
                worker.agent.login_name
                for worker in self._workers.values()
                if worker.is_alive and worker.agent.enabled and worker.agent.model.strip()
            )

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


def _backend_tool_timeout_extra(
    *,
    tool_request_id: int,
    last_status: str,
    tool_request: dict[str, Any],
) -> dict[str, object]:
    extra: dict[str, object] = {
        "tool_request_id": tool_request_id,
        "last_status": last_status or "unknown",
    }
    claimed_by_name = str(tool_request.get("claimed_by_name") or "").strip()
    claimed_by_client_id = str(tool_request.get("claimed_by_client_id") or "").strip()
    lease_expires_at = str(tool_request.get("lease_expires_at") or "").strip()
    if claimed_by_name:
        extra["claimed_by_name"] = claimed_by_name
    if claimed_by_client_id:
        extra["claimed_by_client_id"] = claimed_by_client_id
    if lease_expires_at:
        extra["lease_expires_at"] = lease_expires_at
    return extra


def _backend_tool_timeout_message(
    *,
    tool_name: str,
    tool_request_id: int,
    last_status: str,
    tool_request: dict[str, Any],
) -> str:
    status_label = last_status or "unknown"
    parts = [
        f"Timed out waiting for backend tool request {tool_request_id} for {tool_name}; "
        f"last status was {status_label}."
    ]
    claimed_by_name = str(tool_request.get("claimed_by_name") or "").strip()
    claimed_by_client_id = str(tool_request.get("claimed_by_client_id") or "").strip()
    lease_expires_at = str(tool_request.get("lease_expires_at") or "").strip()
    if claimed_by_name:
        parts.append(f"Claimed by executor '{claimed_by_name}'.")
    if claimed_by_client_id:
        parts.append(f"Executor client id: {claimed_by_client_id}.")
    if lease_expires_at:
        parts.append(f"Claim lease expires at: {lease_expires_at}.")
    if status_label == "claimed":
        parts.append(
            "The executor accepted the request but did not submit a result before the agent connector timeout; "
            "check that executor's logs or narrow the tool request."
        )
    return " ".join(parts)


class AgentWorker:
    def __init__(
        self,
        *,
        agent: ConnectorAgentRecord,
        config: AgentConnectorConfig,
        ollama: AgentConnectorModelClient,
        stop_event: threading.Event,
        manager: AgentConnectorRuntime | None = None,
        aggregate_heartbeat: bool = False,
    ) -> None:
        self.agent = agent
        self._config = config
        self._ollama = ollama
        self._stop_event = stop_event
        self._manager = manager
        self._aggregate_heartbeat = aggregate_heartbeat
        self._connection: ExecutorJSONConnection | None = None
        self._thread: threading.Thread | None = None
        self._heartbeat_thread: threading.Thread | None = None
        self._user_id: int | None = None
        self._processed_response_request_ids: set[str] = set()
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
            auth_status = _authenticate_agent_connection(connection, agent=self.agent, debug=self._config.debug)
            self._user_id = _optional_int(auth_status.get("user_id"))
            display_name = self.agent.display_name or str(auth_status.get("display_name") or self.agent.login_name)
            registration = _backend_request(
                connection,
                "agent.register",
                {
                    "display_name": display_name,
                    "supported_response_modes": ["text"],
                },
                timeout=15.0,
                debug=self._config.debug,
            )
            registered_agent = registration.get("agent") if isinstance(registration.get("agent"), dict) else {}
            self._log(
                "registered "
                f"{registered_agent.get('display_name') or display_name} "
                f"as {self.agent.login_name} using {self.agent.model}"
            )
            if not self._aggregate_heartbeat:
                self._heartbeat_thread = threading.Thread(
                    target=_heartbeat_loop,
                    args=(
                        connection,
                        self._stop_event,
                        self._config.heartbeat_interval_seconds,
                        self._config.debug,
                    ),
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
                    _backend_request(connection, "agent.unregister", {}, timeout=5.0, debug=self._config.debug)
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
            if self._config.debug:
                _debug_dump(
                    f"backend.event.{self.agent.login_name}.{event.event}",
                    {"event": event.event, "data": event.data},
                )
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
        addressed_reason = _addressed_agent_reason(message, agent=self.agent)
        is_management_request = False
        if self._config.verbose:
            self._log(
                f"heard {message.get('role') or 'message'} "
                f"in conversation {conversation_id}: {_single_line(str(message.get('content_markdown') or ''))}"
            )
        if not addressed_reason and _message_has_explicit_agent_address(message):
            if self._config.verbose:
                self._log("staying quiet, message was addressed to another agent")
            return
        latest_text = str(message.get("content_markdown") or "")
        if bool(self.agent.connector_admin) and _looks_like_management_request(latest_text):
            is_management_request = True
        if is_management_request:
            decision = RaiseHandDecision(
                speak=True,
                score=1.0,
                reason="connector management request",
            )
        elif addressed_reason:
            decision = RaiseHandDecision(speak=True, score=1.0, reason=addressed_reason)
        else:
            decision = RaiseHandDecision(
                speak=True,
                score=1.0,
                reason="latest user message",
            )
        if not decision.speak:
            if self._config.verbose:
                self._log(f"staying quiet, score={decision.score:.2f}, squelch={squelch:.2f}")
            return
        params: dict[str, object] = {
            "conversation_id": conversation_id,
            "reason": decision.reason or f"score={decision.score:.2f}, squelch={squelch:.2f}",
            "score": decision.score,
            "squelch": squelch,
        }
        cause_request_id = str(payload.get("cause_request_id") or "").strip()
        if cause_request_id:
            params["cause_request_id"] = cause_request_id
        if message_id is not None:
            params["cause_message_id"] = message_id
        response_request = _backend_request(
            connection,
            "agent.raise_hand",
            params,
            timeout=30.0,
            debug=self._config.debug,
        ).get("response_request")
        if self._config.verbose:
            status = response_request.get("status") if isinstance(response_request, dict) else "unknown"
            self._log(f"raised hand, score={decision.score:.2f}, status={status}")
        if isinstance(response_request, dict) and str(response_request.get("status") or "") == "accepted":
            # Accepted hands should become real agent work immediately. The backend
            # also emits agent.response_requested; _handle_response_requested dedupes
            # that later event so this fast path cannot double-submit.
            self._handle_response_requested(
                connection,
                {
                    **payload,
                    "response_request": response_request,
                },
            )

    def _handle_response_requested(self, connection: ExecutorJSONConnection, payload: dict[str, object]) -> None:
        response_request = _as_mapping(payload.get("response_request"))
        request_id = str(response_request.get("id") or "").strip()
        conversation_id = _optional_int(response_request.get("conversation_id") or payload.get("conversation_id"))
        if not request_id or conversation_id is None:
            return
        if request_id in self._processed_response_request_ids:
            if self._config.verbose:
                self._log(f"response request already processed: {request_id}")
            return
        self._processed_response_request_ids.add(request_id)
        backend_tools = _backend_tools_for_agent(self.agent, payload)
        backend_tool_names = [tool.name for tool in backend_tools]
        tool_suffix = f"; backend_tools={', '.join(backend_tool_names)}" if backend_tool_names else ""
        self._log(f"response requested: {request_id} in conversation {conversation_id}{tool_suffix}")
        summary_payload = _conversation_summary_host_payload(response_request)
        if summary_payload:
            self._handle_conversation_summary_requested(
                connection,
                response_request_id=request_id,
                summary_payload=summary_payload,
            )
            return
        snapshot = _backend_request(
            connection,
            "conversation.get_snapshot",
            {"conversation_id": conversation_id},
            timeout=30.0,
            debug=self._config.debug,
        )
        self._submit_agent_response_status(
            connection,
            response_request_id=request_id,
            phase="thinking",
            event_type="agent.response.started",
        )
        last_tool_result_event: dict[str, Any] = {}

        def trace_callback(event: dict[str, Any]) -> None:
            if str(event.get("type") or "").strip() == "tool_result":
                last_tool_result_event.clear()
                last_tool_result_event.update(event)
            self._submit_agent_response_trace(
                connection,
                response_request_id=request_id,
                event=event,
            )
        try:
            management_result = self._maybe_handle_management_request(
                snapshot=snapshot,
                event_payload=payload,
                response_request=response_request,
                trace_callback=trace_callback,
            )
        except Exception as exc:
            self._submit_agent_response_failure(
                connection,
                response_request_id=request_id,
                exc=exc,
            )
            self._log(f"submitted management failure: {request_id}: {exc}")
            return
        if management_result is not None:
            self._submit_agent_response_status(
                connection,
                response_request_id=request_id,
                phase="finalizing",
                event_type="agent.response.finalizing",
            )
            _backend_request(
                connection,
                "agent.response.submit",
                {
                    "response_request_id": request_id,
                    "text": management_result,
                },
                timeout=30.0,
                debug=self._config.debug,
            )
            self._log(f"submitted management result: {request_id}")
            return
        response_messages = build_response_messages(
            agent=self.agent,
            snapshot=snapshot,
            event_payload=payload,
            response_request=response_request,
        )
        try:
            raw_response_text = self._ollama.chat(
                model=self.agent.model,
                messages=response_messages,
                temperature=_agent_temperature(self.agent, _connector_model_settings(self._config)),
                reasoning_effort=_agent_reasoning_effort(self.agent),
                gpu_affinity=self.agent.gpu_affinity,
                backend_tools=backend_tools,
                backend_tool_callback=lambda tool_name, arguments: self._execute_backend_tool_request(
                    connection,
                    conversation_id=conversation_id,
                    tool_name=tool_name,
                    arguments=arguments,
                    request_message_id=_optional_int(response_request.get("cause_message_id")),
                ),
                allow_local_web_tools=True,
                trace_callback=trace_callback,
            )
            response_parts = _split_final_agent_response_text(raw_response_text)
            if response_parts.thinking_text:
                self._submit_agent_response_thinking(
                    connection,
                    response_request_id=request_id,
                    text=response_parts.thinking_text,
                    replace=False,
                )
            response_text = response_parts.response_text.strip()
        except Exception as exc:
            self._submit_agent_response_failure(
                connection,
                response_request_id=request_id,
                exc=exc,
            )
            self._log(f"submitted response failure: {request_id}: {exc}")
            return
        if _is_connector_management_artifact(response_text):
            self._log(f"response request {request_id} produced stale management artifact; skipping submit")
            self._submit_agent_response_status(
                connection,
                response_request_id=request_id,
                phase="idle",
                event_type="agent.response.skipped",
            )
            return
        if _looks_like_raw_tool_result_payload(response_text):
            if response_text != _trace_text(last_tool_result_event.get("result")).strip():
                raw_tool_event: dict[str, Any] = {
                    "type": "tool_result",
                    "tool_name": str(
                        last_tool_result_event.get("tool_name")
                        or _raw_tool_result_payload_tool_name(response_text)
                        or "tool"
                    ),
                    "result": response_text,
                }
                arguments = last_tool_result_event.get("arguments")
                if isinstance(arguments, dict):
                    raw_tool_event["arguments"] = arguments
                self._submit_agent_response_tool_trace(
                    connection,
                    response_request_id=request_id,
                    event=raw_tool_event,
                )
            self._submit_agent_response_status(
                connection,
                response_request_id=request_id,
                phase="idle",
                event_type="agent.response.raw_tool_output",
            )
            self._log(f"response request {request_id} produced raw tool output; skipped agent text submit")
            return
        if not response_text:
            self._log(f"response request {request_id} produced empty text; skipping submit")
            self._submit_agent_response_status(
                connection,
                response_request_id=request_id,
                phase="idle",
                event_type="agent.response.empty",
            )
            return
        self._submit_agent_response_status(
            connection,
            response_request_id=request_id,
            phase="finalizing",
            event_type="agent.response.finalizing",
        )
        _backend_request(
            connection,
            "agent.response.submit",
            {
                "response_request_id": request_id,
                "text": response_text,
            },
            timeout=30.0,
            debug=self._config.debug,
        )
        self._log(f"submitted response: {request_id}")

    def _handle_conversation_summary_requested(
        self,
        connection: ExecutorJSONConnection,
        *,
        response_request_id: str,
        summary_payload: dict[str, object],
    ) -> None:
        self._submit_agent_response_status(
            connection,
            response_request_id=response_request_id,
            phase="thinking",
            event_type="agent.response.started",
        )
        trace_callback = lambda event: self._submit_agent_response_trace(
            connection,
            response_request_id=response_request_id,
            event=event,
        )
        try:
            response_text = self._ollama.chat(
                model=self.agent.model,
                messages=_conversation_summary_messages_from_payload(summary_payload),
                temperature=_agent_temperature(self.agent, _connector_model_settings(self._config)),
                reasoning_effort=_agent_reasoning_effort(self.agent),
                gpu_affinity=self.agent.gpu_affinity,
                backend_tools=[],
                backend_tool_callback=None,
                allow_local_web_tools=False,
                trace_callback=trace_callback,
            ).strip()
        except Exception as exc:
            self._submit_agent_response_failure(
                connection,
                response_request_id=response_request_id,
                exc=exc,
            )
            self._log(f"submitted summary failure: {response_request_id}: {exc}")
            return
        if not response_text:
            self._submit_agent_response_failure(
                connection,
                response_request_id=response_request_id,
                exc=RuntimeError("The summarizer returned an empty summary."),
            )
            self._log(f"submitted empty summary failure: {response_request_id}")
            return
        self._submit_agent_response_status(
            connection,
            response_request_id=response_request_id,
            phase="finalizing",
            event_type="agent.response.finalizing",
        )
        _backend_request(
            connection,
            "agent.response.submit",
            {
                "response_request_id": response_request_id,
                "text": response_text,
            },
            timeout=30.0,
            debug=self._config.debug,
        )
        self._log(f"submitted conversation summary: {response_request_id}")

    def _submit_agent_response_failure(
        self,
        connection: ExecutorJSONConnection,
        *,
        response_request_id: str,
        exc: BaseException,
    ) -> None:
        self._submit_agent_response_status(
            connection,
            response_request_id=response_request_id,
            phase="finalizing",
            event_type="agent.response.error",
        )
        try:
            _backend_request(
                connection,
                "agent.response.submit",
                {
                    "response_request_id": response_request_id,
                    "text": _agent_response_failure_text(exc),
                    "error": True,
                },
                timeout=30.0,
                debug=self._config.debug,
            )
        except Exception as submit_exc:
            if self._config.verbose:
                self._log(f"response failure submit skipped: {submit_exc}")

    def _submit_agent_response_trace(
        self,
        connection: ExecutorJSONConnection,
        *,
        response_request_id: str,
        event: dict[str, Any],
    ) -> None:
        self._submit_agent_response_status(
            connection,
            response_request_id=response_request_id,
            phase=_agent_response_trace_phase(event),
            event_type=str(event.get("type") or ""),
            tool_name=str(event.get("tool_name") or ""),
        )
        event_type = str(event.get("type") or "").strip()
        if event_type == "thinking":
            text = _trace_text(event.get("text"))
            if text:
                self._submit_agent_response_thinking(
                    connection,
                    response_request_id=response_request_id,
                    text=text,
                    replace=False,
                )
            return
        if event_type in {"tool_call", "tool_result"}:
            self._submit_agent_response_tool_trace(
                connection,
                response_request_id=response_request_id,
                event=event,
            )
            return

    def _submit_agent_response_thinking(
        self,
        connection: ExecutorJSONConnection,
        *,
        response_request_id: str,
        text: str,
        replace: bool,
    ) -> None:
        if not str(text or "").strip():
            return
        try:
            _backend_request(
                connection,
                "agent.response.thinking",
                {
                    "response_request_id": response_request_id,
                    "delta": text,
                    "replace": replace,
                },
                timeout=10.0,
                debug=self._config.debug,
            )
        except Exception as exc:
            if self._config.verbose:
                self._log(f"thinking trace skipped: {exc}")

    def _submit_agent_response_tool_trace(
        self,
        connection: ExecutorJSONConnection,
        *,
        response_request_id: str,
        event: dict[str, Any],
    ) -> None:
        event_type = str(event.get("type") or "").strip()
        tool_name = str(event.get("tool_name") or "tool").strip() or "tool"
        params: dict[str, object] = {
            "response_request_id": response_request_id,
            "event_type": event_type,
            "tool_name": tool_name,
        }
        arguments = event.get("arguments")
        if isinstance(arguments, dict):
            redacted_arguments = _redact_trace_value(arguments)
            params["arguments"] = redacted_arguments if isinstance(redacted_arguments, dict) else {}
        if event_type == "tool_result":
            params["result"] = _trace_text(event.get("result"))
        try:
            _backend_request(
                connection,
                "agent.response.tool",
                params,
                timeout=10.0,
                debug=self._config.debug,
            )
        except Exception as exc:
            if self._config.verbose:
                self._log(f"tool trace skipped: {exc}")

    def _submit_agent_response_status(
        self,
        connection: ExecutorJSONConnection,
        *,
        response_request_id: str,
        phase: str,
        event_type: str = "",
        tool_name: str = "",
    ) -> None:
        params: dict[str, object] = {
            "response_request_id": response_request_id,
            "phase": phase,
        }
        if event_type:
            params["event_type"] = event_type
        if tool_name:
            params["tool_name"] = tool_name
        try:
            _backend_request(
                connection,
                "agent.response.status",
                params,
                timeout=5.0,
                debug=self._config.debug,
            )
        except Exception as exc:
            if self._config.verbose:
                self._log(f"response status skipped: {exc}")

    def _execute_backend_tool_request(
        self,
        connection: ExecutorJSONConnection,
        *,
        conversation_id: int,
        tool_name: str,
        arguments: dict[str, Any],
        request_message_id: int | None = None,
    ) -> str:
        params: dict[str, object] = {
            "conversation_id": conversation_id,
            "tool_name": tool_name,
            "arguments": arguments,
        }
        if request_message_id is not None:
            params["request_message_id"] = request_message_id
        if tool_name in {"read_context", "write_context", "update_context"}:
            method = {
                "read_context": "conversation_context.read",
                "write_context": "conversation_context.write",
                "update_context": "conversation_context.update",
            }[tool_name]
            context_params: dict[str, object] = {"conversation_id": conversation_id, **arguments}
            if request_message_id is not None and tool_name in {"write_context", "update_context"}:
                context_params["updated_by_message_id"] = request_message_id
            result = _backend_request(
                connection,
                method,
                context_params,
                timeout=30.0,
                debug=self._config.debug,
            )
            return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
        if tool_name == "agent.address":
            address_params: dict[str, object] = {
                "conversation_id": conversation_id,
                **arguments,
            }
            if not str(address_params.get("target_agent") or "").strip():
                address_params["target_agent"] = "@all"
            result = _backend_request(
                connection,
                "agent.address",
                address_params,
                timeout=max(
                    30.0,
                    min(
                        _connector_model_settings(self._config).request_timeout_seconds,
                        AGENT_CONNECTOR_TOOL_TIMEOUT_SECONDS,
                    )
                    + 5.0,
                ),
                debug=self._config.debug,
            )
            return str(result.get("result") or "")
        if tool_name in {"identity.create", "identity.alter", "get_credentials", "credentials.get"}:
            method = "get_credentials" if tool_name == "credentials.get" else tool_name
            result = _backend_request(
                connection,
                method,
                dict(arguments),
                timeout=30.0,
                debug=self._config.debug,
            )
            return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
        created = _backend_request(
            connection,
            "tool.create_request",
            params,
            timeout=30.0,
            debug=self._config.debug,
        )
        tool_request = _as_mapping(created.get("tool_request"))
        tool_request_id = _optional_int(tool_request.get("id"))
        if tool_request_id is None:
            return format_tool_error_result(tool_name, "Backend did not return a tool request id.")
        deadline = time.monotonic() + max(
            1.0,
            min(
                _connector_model_settings(self._config).request_timeout_seconds,
                AGENT_CONNECTOR_TOOL_TIMEOUT_SECONDS,
            ),
        )
        last_status = str(tool_request.get("status") or "").strip()
        last_tool_request = dict(tool_request)
        poll_delay = AGENT_CONNECTOR_TOOL_POLL_INITIAL_SECONDS
        while time.monotonic() < deadline and not self._stop_event.is_set():
            refreshed_payload = _backend_request(
                connection,
                "tool.get_request",
                {"tool_request_id": tool_request_id},
                timeout=15.0,
                debug=self._config.debug,
            )
            refreshed = _as_mapping(refreshed_payload.get("tool_request"))
            last_tool_request = dict(refreshed)
            status = str(refreshed.get("status") or "").strip()
            last_status = status or last_status
            if status == "complete":
                result = refreshed.get("result_json")
                if isinstance(result, dict):
                    return json.dumps(result, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                if result is not None:
                    return str(result)
                return format_tool_error_result(tool_name, "Tool completed with no result.", status="tool_failed")
            if status in {"error", "timed_out", "cancelled"}:
                error_text = str(refreshed.get("error_text") or f"Backend tool request {tool_request_id} ended as {status}.")
                return format_tool_error_result(tool_name, error_text, status=f"tool_{status}")
            time.sleep(max(0.0, min(poll_delay, deadline - time.monotonic())))
            poll_delay = min(AGENT_CONNECTOR_TOOL_POLL_MAX_SECONDS, poll_delay * 1.5)
        timeout_extra = _backend_tool_timeout_extra(
            tool_request_id=tool_request_id,
            last_status=last_status,
            tool_request=last_tool_request,
        )
        return format_tool_error_result(
            tool_name,
            _backend_tool_timeout_message(
                tool_name=tool_name,
                tool_request_id=tool_request_id,
                last_status=last_status,
                tool_request=last_tool_request,
            ),
            status="tool_timed_out",
            extra=timeout_extra,
        )

    def _maybe_handle_management_request(
        self,
        *,
        snapshot: dict[str, object],
        event_payload: dict[str, object],
        response_request: dict[str, object],
        trace_callback: Callable[[dict[str, Any]], None] | None = None,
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
            management_response_request["requesting_user_id"] = requester_user_id
        admin_settings = self._manager.store.get_connector_admin_settings()
        can_use_admin_agent = _is_authorized_connector_admin_request(
            acting_agent=self.agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
        )
        if not can_use_admin_agent:
            return None
        host_command = _parse_host_management_command_payload(_as_mapping(response_request.get("host_payload_json")))
        if host_command.action != "none":
            self._emit_management_tool_call(trace_callback, host_command)
            result = self._manager.execute_management_command(
                acting_agent=self.agent,
                response_request=management_response_request,
                command=host_command,
            )
            self._emit_management_tool_result(trace_callback, host_command, result.message)
            if result.updated_agent is not None and result.updated_agent.login_name == self.agent.login_name:
                self.agent = result.updated_agent
            return result.message
        request_text = _management_request_text(
            snapshot=snapshot,
            response_request=management_response_request,
        )
        if not _looks_like_management_request(request_text):
            return None
        if not can_use_admin_agent:
            return (
                "Connector management requires a structured admin-tool request to the connector "
                "admin agent by a backend user with connector admin rights."
            )
        direct_command = parse_management_command_from_request_text(request_text)
        if direct_command.action == "list_agents" or (
            direct_command.action == "create_agent" and direct_command.source_login_name
        ):
            self._emit_management_tool_call(trace_callback, direct_command)
            result = self._manager.execute_management_command(
                acting_agent=self.agent,
                response_request=management_response_request,
                command=direct_command,
            )
            self._emit_management_tool_result(trace_callback, direct_command, result.message)
            if result.updated_agent is not None and result.updated_agent.login_name == self.agent.login_name:
                self.agent = result.updated_agent
            return result.message
        tool_results: list[ManagementExecutionResult] = []

        def _management_tool_callback(tool_name: str, arguments: dict[str, Any]) -> str:
            result = self._execute_management_tool_request(
                response_request=management_response_request,
                tool_name=tool_name,
                arguments=arguments,
            )
            tool_results.append(result)
            return result.message

        response_text = self._ollama.chat(
            model=self.agent.model,
            messages=build_management_tool_messages(
                agent=self.agent,
                snapshot=snapshot,
                event_payload=event_payload,
                response_request=management_response_request,
                request_text=request_text,
            ),
            temperature=_agent_temperature(self.agent, _connector_model_settings(self._config)),
            reasoning_effort=_agent_reasoning_effort(self.agent),
            gpu_affinity=self.agent.gpu_affinity,
            backend_tools=_connector_management_tools(),
            backend_tool_callback=_management_tool_callback,
            allow_local_web_tools=False,
            trace_callback=trace_callback,
        ).strip()
        if response_text:
            fallback_command = parse_management_command(response_text)
            if fallback_command.action != "none":
                self._emit_management_tool_call(trace_callback, fallback_command)
                result = self._manager.execute_management_command(
                    acting_agent=self.agent,
                    response_request=management_response_request,
                    command=fallback_command,
                )
                self._emit_management_tool_result(trace_callback, fallback_command, result.message)
                if result.updated_agent is not None and result.updated_agent.login_name == self.agent.login_name:
                    self.agent = result.updated_agent
                return result.message
            if _looks_like_raw_management_json(response_text):
                return CONNECTOR_MANAGEMENT_NOOP_TEXT
            return response_text
        if tool_results:
            return tool_results[-1].message
        return CONNECTOR_MANAGEMENT_NOOP_TEXT

    def _execute_management_tool_request(
        self,
        *,
        response_request: dict[str, object],
        tool_name: str,
        arguments: dict[str, Any],
    ) -> ManagementExecutionResult:
        if self._manager is None:
            return ManagementExecutionResult(
                handled=True,
                success=False,
                message="Connector management is not available in this agent connector process.",
            )
        command = parse_management_command_payload({"action": tool_name, "arguments": arguments})
        if command.action == "none":
            return ManagementExecutionResult(
                handled=True,
                success=False,
                message=f"Connector management tool {tool_name!r} is not supported.",
            )
        result = self._manager.execute_management_command(
            acting_agent=self.agent,
            response_request=response_request,
            command=command,
        )
        if result.updated_agent is not None and result.updated_agent.login_name == self.agent.login_name:
            self.agent = result.updated_agent
        return result

    @staticmethod
    def _emit_management_tool_call(
        trace_callback: Callable[[dict[str, Any]], None] | None,
        command: ManagementCommand,
    ) -> None:
        if trace_callback is None or command.action == "none":
            return
        trace_callback(
            {
                "type": "tool_call",
                "tool_name": f"agent_connector.{command.action}",
                "arguments": _management_command_trace_arguments(command),
                "round": 0,
            }
        )

    @staticmethod
    def _emit_management_tool_result(
        trace_callback: Callable[[dict[str, Any]], None] | None,
        command: ManagementCommand,
        result: str,
    ) -> None:
        if trace_callback is None or command.action == "none":
            return
        trace_callback(
            {
                "type": "tool_result",
                "tool_name": f"agent_connector.{command.action}",
                "arguments": _management_command_trace_arguments(command),
                "result": result,
                "round": 0,
            }
        )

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
    provider_payload = _as_mapping(payload.get("provider"))
    provider_defaults = backend_config.provider
    openai_payload = _merge_mappings(_as_mapping(provider_payload.get("openai")), _as_mapping(payload.get("openai")))
    ollama_payload = _merge_mappings(
        _as_mapping(provider_payload.get("ollama")),
        _as_mapping(payload.get("ollama")) or _as_mapping(payload.get("llm")),
    )
    external_payload = _merge_mappings(_as_mapping(provider_payload.get("external")), _as_mapping(payload.get("external")))
    llm_run_payload = _merge_mappings(
        _as_mapping(provider_payload.get("llm_run")) or _as_mapping(provider_payload.get("llm-run")),
        _as_mapping(payload.get("llm_run")) or _as_mapping(payload.get("llm-run")),
    )
    vllm_payload = _merge_mappings(_as_mapping(provider_payload.get("vllm")), _as_mapping(payload.get("vllm")))
    claude_payload = _merge_mappings(_as_mapping(provider_payload.get("claude")), _as_mapping(payload.get("claude")))
    connector_payload = _as_mapping(payload.get("connector")) or _as_mapping(payload.get("agent_connector"))
    runtime_payload = _as_mapping(payload.get("runtime"))
    agent_seeds = _parse_agent_seeds(payload.get("agents") or payload.get("seed_agents"))
    model_provider = _normalize_model_provider(
        connector_payload.get("model_provider")
        or connector_payload.get("llm_provider")
        or runtime_payload.get("model_provider")
        or runtime_payload.get("llm_provider")
        or payload.get("model_provider")
        or payload.get("llm_provider")
        or provider_payload.get("kind")
        or _infer_model_provider_from_payloads(
            openai=openai_payload,
            ollama=ollama_payload,
            external=external_payload,
            llm_run=llm_run_payload,
            vllm=vllm_payload,
            claude=claude_payload,
        )
        or "ollama"
    )
    enabled_model_providers = _parse_enabled_model_providers(
        payload.get("enabled_model_providers")
        or payload.get("enabled_llm_providers")
        or provider_payload.get("enabled_providers"),
        _as_mapping(provider_payload.get("enabled")),
        default_provider_name=model_provider,
        explicit_enabled_section=isinstance(provider_payload.get("enabled"), dict),
    )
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
    common_max_tool_rounds = (
        connector_payload.get("max_tool_rounds")
        or runtime_payload.get("max_tool_rounds")
        or payload.get("max_tool_rounds")
    )
    common_temperature = (
        connector_payload.get("temperature")
        or runtime_payload.get("temperature")
        or payload.get("temperature")
    )
    llm_run_base_url = _as_text(llm_run_payload.get("base_url"), provider_defaults.llm_run.base_url or DEFAULT_LLM_RUN_BASE_URL)
    llm_run_api_key = _as_text(llm_run_payload.get("api_key"), provider_defaults.llm_run.api_key)
    llm_run_request_timeout_seconds = max(
        1.0,
        _as_float(llm_run_payload.get("request_timeout_seconds"), provider_defaults.llm_run.request_timeout_seconds),
    )
    llm_run_max_tool_rounds = max(
        1,
        _as_int(
            llm_run_payload.get("max_tool_rounds") or common_max_tool_rounds,
            provider_defaults.llm_run.max_tool_rounds,
        ),
    )
    vllm_base_url = _as_text(vllm_payload.get("base_url"), provider_defaults.vllm.base_url or DEFAULT_VLLM_BASE_URL)
    vllm_api_key = _as_text(vllm_payload.get("api_key"), provider_defaults.vllm.api_key)
    vllm_request_timeout_seconds = max(
        1.0,
        _as_float(vllm_payload.get("request_timeout_seconds"), provider_defaults.vllm.request_timeout_seconds),
    )
    vllm_max_tool_rounds = max(
        1,
        _as_int(vllm_payload.get("max_tool_rounds") or common_max_tool_rounds, provider_defaults.vllm.max_tool_rounds),
    )
    vllm_tool_format = _as_text(vllm_payload.get("tool_format"), provider_defaults.vllm.tool_format or "auto")
    vllm_extra_body_json = _as_provider_json_text(
        vllm_payload.get("extra_body_json") if "extra_body_json" in vllm_payload else vllm_payload.get("extra_body"),
        default=provider_defaults.vllm.extra_body_json,
    )
    config = AgentConnectorConfig(
        backend=ConnectorBackendSettings(
            host=_as_text(backend_payload.get("host"), backend_config.server.host or BACKEND_DEFAULT_HOST),
            port=_as_int(backend_payload.get("port"), backend_config.server.port or BACKEND_DEFAULT_PORT),
        ),
        database_path=database_path,
        model_provider=model_provider,
        enabled_model_providers=enabled_model_providers,
        openai=OpenAIConnectorSettings(
            api_key=_as_text(openai_payload.get("api_key"), ""),
            request_timeout_seconds=max(1.0, _as_float(openai_payload.get("request_timeout_seconds"), 600.0)),
            max_tool_rounds=max(1, _as_int(openai_payload.get("max_tool_rounds") or common_max_tool_rounds, AGENT_CONNECTOR_MAX_TOOL_ROUNDS)),
            temperature=_optional_float(openai_payload.get("temperature") if "temperature" in openai_payload else common_temperature),
        ),
        ollama=OllamaConnectorSettings(
            base_url=_as_text(ollama_payload.get("base_url"), provider_defaults.ollama.base_url or DEFAULT_OLLAMA_BASE_URL),
            api_key=_as_text(ollama_payload.get("api_key"), provider_defaults.ollama.api_key),
            request_timeout_seconds=max(
                1.0,
                _as_float(ollama_payload.get("request_timeout_seconds"), provider_defaults.ollama.request_timeout_seconds),
            ),
            stream_idle_timeout_seconds=max(
                1.0,
                _as_float(
                    ollama_payload.get("stream_idle_timeout_seconds"),
                    provider_defaults.ollama.stream_idle_timeout_seconds,
                ),
            ),
            max_tool_rounds=max(
                1,
                _as_int(
                    ollama_payload.get("max_tool_rounds") or common_max_tool_rounds,
                    provider_defaults.ollama.max_tool_rounds,
                ),
            ),
            temperature=_optional_float(ollama_payload.get("temperature") if "temperature" in ollama_payload else common_temperature),
        ),
        external=ExternalConnectorSettings(
            base_url=_as_text(external_payload.get("base_url"), provider_defaults.external.base_url or DEFAULT_EXTERNAL_BASE_URL),
            api_key=_as_text(external_payload.get("api_key"), provider_defaults.external.api_key),
            request_timeout_seconds=max(
                1.0,
                _as_float(external_payload.get("request_timeout_seconds"), provider_defaults.external.request_timeout_seconds),
            ),
            max_tool_rounds=max(
                1,
                _as_int(external_payload.get("max_tool_rounds") or common_max_tool_rounds, provider_defaults.external.max_tool_rounds),
            ),
            tool_format=_as_text(external_payload.get("tool_format"), provider_defaults.external.tool_format or "auto"),
            temperature=_optional_float(external_payload.get("temperature") if "temperature" in external_payload else common_temperature),
        ),
        llm_run=LLMRunConnectorSettings(
            base_url=llm_run_base_url,
            api_key=llm_run_api_key,
            request_timeout_seconds=llm_run_request_timeout_seconds,
            max_tool_rounds=llm_run_max_tool_rounds,
            temperature=_optional_float(llm_run_payload.get("temperature") if "temperature" in llm_run_payload else common_temperature),
            backends=_parse_llm_run_backend_settings(
                llm_run_payload,
                default_base_url=llm_run_base_url,
                default_api_key=llm_run_api_key,
                default_request_timeout_seconds=llm_run_request_timeout_seconds,
                default_max_tool_rounds=llm_run_max_tool_rounds,
            ),
        ),
        vllm=VLLMConnectorSettings(
            base_url=vllm_base_url,
            api_key=vllm_api_key,
            request_timeout_seconds=vllm_request_timeout_seconds,
            max_tool_rounds=vllm_max_tool_rounds,
            tool_format=vllm_tool_format,
            extra_body_json=vllm_extra_body_json,
            temperature=_optional_float(vllm_payload.get("temperature") if "temperature" in vllm_payload else common_temperature),
            backends=_parse_vllm_backend_settings(
                vllm_payload,
                default_base_url=vllm_base_url,
                default_api_key=vllm_api_key,
                default_request_timeout_seconds=vllm_request_timeout_seconds,
                default_max_tool_rounds=vllm_max_tool_rounds,
                default_tool_format=vllm_tool_format,
                default_extra_body_json=vllm_extra_body_json,
            ),
        ),
        claude=ClaudeConnectorSettings(
            api_key=_as_text(claude_payload.get("api_key"), provider_defaults.claude.api_key),
            request_timeout_seconds=max(
                1.0,
                _as_float(claude_payload.get("request_timeout_seconds"), provider_defaults.claude.request_timeout_seconds),
            ),
            max_tool_rounds=max(
                1,
                _as_int(claude_payload.get("max_tool_rounds") or common_max_tool_rounds, provider_defaults.claude.max_tool_rounds),
            ),
            max_tokens=max(1024, _as_int(claude_payload.get("max_tokens"), provider_defaults.claude.max_tokens)),
            temperature=_optional_float(claude_payload.get("temperature") if "temperature" in claude_payload else common_temperature),
        ),
        identity=ConnectorIdentitySettings(
            login_name=_as_text(connector_payload.get("login_name") or connector_payload.get("login"), ""),
            display_name=_as_text(connector_payload.get("display_name") or connector_payload.get("name"), ""),
            password=_as_text(connector_payload.get("password"), ""),
            password_env=_as_text(connector_payload.get("password_env"), ""),
        ),
        admin=ConnectorAdminSettings(admin_agent_login=admin_agent_login, admin_user_ids=admin_user_ids),
        agents=agent_seeds,
        heartbeat_interval_seconds=max(
            1.0,
            _as_float(
                connector_payload.get("heartbeat_interval_seconds")
                or runtime_payload.get("heartbeat_interval_seconds")
                or payload.get("heartbeat_interval_seconds"),
                HEARTBEAT_INTERVAL_SECONDS,
            ),
        ),
        verbose=_as_bool(payload.get("verbose"), default=False),
        debug=_as_bool(payload.get("debug"), default=False),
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
            "speak must be true if you want to offer a useful response, even when "
            "your score is below the squelch threshold. "
            "score is your response value from 0.0 to 1.0; the backend uses it "
            "to decide whether a raised hand can be auto-accepted."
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
                "Should you raise your hand to speak? If you want to speak but your score is "
                "below the threshold, still return speak=true with that lower score. Return JSON only."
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
    tool_context = _agent_tool_context_prompt(agent=agent, event_payload=event_payload)
    if _is_private_agent_command_response_request(response_request):
        host_payload = _as_mapping(response_request.get("host_payload_json"))
        private_text = str(host_payload.get("text") or response_request.get("reason") or "").strip()
        requester = _as_mapping(host_payload.get("requested_by"))
        requester_label = str(requester.get("display_name") or requester.get("login_name") or "the user").strip()
        task_parts = [
            "You received a private direct command, not a public chat turn.",
            "No conversation transcript is provided for this request.",
            "Use only the tools listed for this turn, and do not claim to inspect files, search the web, run commands, or take external actions unless a tool result from this response path supports it.",
            "Write a concise private reply to the requester after any required tool calls complete.",
        ]
        task_parts.append(tool_context or "No tools were advertised for this turn.")
        system_prompt = _agent_system_prompt(
            agent=agent,
            event_payload=event_payload,
            task=" ".join(task_parts),
        )
        return [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Private command from {requester_label}:\n{private_text}",
            },
        ]
    is_address_reply = _is_agent_address_response_request(response_request)
    task_parts = [
        "You were explicitly invited to respond in this chat.",
        (
            "Follow your local agent instructions before writing a final chat message. "
            "If those instructions require a tool call or consultation, call the tool first and wait for its result."
        ),
        "After required tools have returned, write the next chat message as yourself. Be helpful, concise, and direct.",
        (
            "Use only the tools listed for this turn, and do not claim to inspect files, search the web, "
            "run commands, or take external actions unless a tool result from this response path supports it."
        ),
    ]
    if is_address_reply:
        task_parts.append(
            "This request is an agent.address consultation addressed to you in this room. "
            "If it came from @all, you are one of the addressed agents. "
            "Reply here with your focused contribution as the final chat message. "
            "Do not call agent.address to reply or route your answer back to the source room."
        )
    if tool_context:
        task_parts.append(tool_context)
    else:
        task_parts.append("No tools were advertised for this turn.")
    task_parts.extend(
        [
            (
                "The transcript is history. Earlier failed attempts or tool errors may be useful context, but they do "
                "not describe current tool availability. Use the tools advertised for this turn as the source of truth "
                "for current capability, and do not simply repeat a prior failure when a new action can be attempted."
            ),
            (
                "Do not make raw tool output, raw JSON payloads, search result lists, or tool error strings your final "
                "chat answer. Use tool results to continue the task or write a concise human-readable result."
            ),
            (
                "If the user asks you to create, update, list, or verify connector agents, do not claim the action happened "
                "unless this connector has already returned a persisted management receipt in this same response path."
            ),
        ]
    )
    system_prompt = _agent_system_prompt(
        agent=agent,
        event_payload=event_payload,
        task=" ".join(task_parts),
    )
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(_snapshot_transcript_messages(snapshot, max_messages=agent.max_context_messages))
    reason = str(response_request.get("reason") or "").strip()
    cause_request_id = str(response_request.get("cause_request_id") or "").strip()
    details = []
    if reason and _should_include_response_request_reason(reason):
        details.append(f"Request note (non-authoritative): {reason}")
    if cause_request_id:
        details.append(f"Cause/request id: {cause_request_id}")
    details_text = "\n".join(details) if details else "No extra request details were provided."
    messages.append(
        {
            "role": "user",
            "content": f"Respond to the latest user message in the transcript.\n{details_text}",
        }
    )
    return messages


def _should_include_response_request_reason(reason: str) -> bool:
    normalized = _single_line(reason).casefold()
    if normalized == "latest user message":
        return False
    if "classifier" in normalized and "bypass" in normalized:
        return False
    return True


def _is_agent_address_response_request(response_request: dict[str, object]) -> bool:
    request_id = str(response_request.get("id") or "").strip()
    if request_id.startswith("agentaddr_"):
        return True
    reason = str(response_request.get("reason") or "").casefold()
    return "addressed @all request" in reason or "agent.address" in reason


def _is_private_agent_command_response_request(response_request: dict[str, object]) -> bool:
    host_payload = _as_mapping(response_request.get("host_payload_json"))
    return str(host_payload.get("kind") or "").strip() == "private_agent_command"


def _agent_tool_context_prompt(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    event_payload: dict[str, object],
) -> str:
    event_backend_tools = _backend_tools_from_event_payload(event_payload)
    agent_extra_tools = _extra_tools_for_agent(agent)
    backend_tools = _merge_provider_tools(event_backend_tools, agent_extra_tools)
    tools = _available_agent_connector_tools(
        backend_tools=backend_tools,
        backend_tool_callback=lambda _name, _arguments: "",
        allow_local_web_tools=True,
    )
    if not tools:
        return ""
    lines = [
        "Tools available to this connector turn: " + ", ".join(tool.name for tool in tools) + ".",
        (
            "Local connector tools are executed by this connector process. Backend tools are routed through the "
            "workspace backend to connected executors or backend services, including cross-conversation handoff."
        ),
    ]
    backend_tool_names = [tool.name for tool in event_backend_tools]
    if backend_tool_names:
        lines.append("Backend-advertised tools: " + ", ".join(backend_tool_names) + ".")
    if any(name in {"read_context", "write_context", "update_context"} for name in backend_tool_names):
        context_keys = _conversation_context_keys_from_event_payload(event_payload)
        lines.append(
            "Conversation contexts available through read_context/write_context/update_context: "
            + (", ".join(context_keys) if context_keys else "none yet")
            + "."
        )
    backend_tool_name_set = set(backend_tool_names)
    extra_tool_names = [tool.name for tool in agent_extra_tools if tool.name not in backend_tool_name_set]
    if extra_tool_names:
        lines.append(
            "Agent-configured extra tools: "
            + ", ".join(extra_tool_names)
            + ". These are loaded from this connector agent account and routed through the backend when called."
        )
    if "agent.address" in backend_tool_names:
        lines.append(
            "If your local instructions or the user's request call for consulting another room, "
            "call `agent.address` before writing a final answer. Do not simulate the consultation in prose."
        )
        lines.append(
            "For target_conversation, use the exact destination room named in your local instructions, "
            "for example `Thinking room`; never copy placeholder path text from a tool schema."
        )
        lines.append(
            "Always include target_agent. For thinking-room consultation, use target_agent=`@all`."
        )
    tool_guidance = _agent_tool_calling_guidance(model=agent.model, tools=tools)
    if tool_guidance:
        lines.append(tool_guidance)
    return "\n\n".join(lines)


def _backend_tools_from_event_payload(event_payload: dict[str, object]) -> list[ProviderFunctionTool]:
    raw_tools = event_payload.get("backend_tools")
    if not isinstance(raw_tools, list):
        return []
    tools: list[ProviderFunctionTool] = []
    seen: set[str] = set()
    for raw_tool in raw_tools:
        tool = _provider_tool_from_payload(raw_tool)
        if tool is None or tool.name in seen:
            continue
        seen.add(tool.name)
        tools.append(tool)
    return tools


def _conversation_context_keys_from_event_payload(event_payload: dict[str, object]) -> list[str]:
    raw_contexts = event_payload.get("conversation_contexts")
    if not isinstance(raw_contexts, list):
        return []
    keys: list[str] = []
    seen: set[str] = set()
    for raw_context in raw_contexts:
        context = _as_mapping(raw_context)
        key = str(context.get("key") or "").strip()
        if key and key not in seen:
            seen.add(key)
            keys.append(key)
    return keys


def _extra_tools_for_agent(agent: ConnectorAgentRecord | ConnectorAgentSeed) -> list[ProviderFunctionTool]:
    tools: list[ProviderFunctionTool] = []
    seen: set[str] = set()
    for raw_tool in getattr(agent, "extra_tools", ()) or ():
        tool = _provider_tool_from_payload(raw_tool)
        if tool is None or tool.name in seen:
            continue
        seen.add(tool.name)
        tools.append(tool)
    return tools


def _merge_provider_tools(*tool_groups: list[ProviderFunctionTool]) -> list[ProviderFunctionTool]:
    tools: list[ProviderFunctionTool] = []
    seen: set[str] = set()
    for group in tool_groups:
        for tool in group:
            if not tool.name or tool.name in seen:
                continue
            seen.add(tool.name)
            tools.append(tool)
    return tools


def _conversation_summary_host_payload(response_request: dict[str, object]) -> dict[str, object]:
    host_payload = _as_mapping(response_request.get("host_payload_json"))
    if str(host_payload.get("kind") or "").strip() != "conversation_summary":
        return {}
    return host_payload


def _conversation_summary_messages_from_payload(summary_payload: dict[str, object]) -> list[dict[str, str]]:
    messages: list[dict[str, str]] = []
    instructions = str(summary_payload.get("instructions") or "").strip()
    if instructions:
        messages.append({"role": "system", "content": instructions})
    raw_messages = summary_payload.get("messages")
    if isinstance(raw_messages, list):
        for raw_message in raw_messages:
            message = _as_mapping(raw_message)
            role = str(message.get("role") or "").strip().lower()
            content = str(message.get("content") or "").strip()
            if role not in {"system", "user", "assistant"} or not content:
                continue
            messages.append({"role": role, "content": content})
    if not messages:
        latest_user_text = str(summary_payload.get("latest_user_text") or "").strip()
        if latest_user_text:
            messages.append({"role": "user", "content": latest_user_text})
    return messages or [{"role": "user", "content": "Produce the hidden conversation summary."}]


def _provider_tool_from_payload(raw_tool: object) -> ProviderFunctionTool | None:
    payload = _as_mapping(raw_tool)
    name = str(payload.get("name") or "").strip()
    if not name:
        return None
    description = str(payload.get("description") or "").strip()
    schema = payload.get("parameters_json_schema") or payload.get("parameters")
    parameters_json_schema = dict(schema) if isinstance(schema, dict) else {"type": "object", "properties": {}}
    parameters_json_schema = _refresh_builtin_tool_schema(name, parameters_json_schema)
    return ProviderFunctionTool(
        name=name,
        description=description,
        parameters_json_schema=parameters_json_schema,
    )


def _refresh_builtin_tool_schema(tool_name: str, schema: dict[str, Any]) -> dict[str, Any]:
    builtin_tool = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME.get(tool_name)
    if builtin_tool is None:
        return schema
    builtin_schema = deepcopy(builtin_tool.parameters_json_schema)
    builtin_properties = _as_mapping(builtin_schema.get("properties"))
    if not builtin_properties:
        return schema
    incoming_properties = _as_mapping(schema.get("properties"))
    if set(builtin_properties).issubset(set(incoming_properties)):
        return schema
    refreshed = deepcopy(schema)
    refreshed["properties"] = {
        **dict(incoming_properties),
        **dict(builtin_properties),
    }
    if "required" in builtin_schema:
        refreshed["required"] = deepcopy(builtin_schema["required"])
    refreshed.setdefault("type", builtin_schema.get("type", "object"))
    refreshed.setdefault("additionalProperties", builtin_schema.get("additionalProperties", False))
    return refreshed


def _available_agent_connector_tools(
    *,
    backend_tools: list[ProviderFunctionTool],
    backend_tool_callback: Callable[[str, dict[str, Any]], str] | None,
    allow_local_web_tools: bool,
) -> list[ProviderFunctionTool]:
    tools: list[ProviderFunctionTool] = []
    seen: set[str] = set()

    def add(tool: ProviderFunctionTool) -> None:
        if not tool.name or tool.name in seen:
            return
        seen.add(tool.name)
        tools.append(tool)

    if allow_local_web_tools:
        add(WEB_SEARCH_TOOL)
        add(WEB_FETCH_TOOL)
    if backend_tool_callback is not None:
        for tool in backend_tools:
            add(tool)
    return tools


def _backend_tools_for_agent(
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    event_payload: dict[str, object],
) -> list[ProviderFunctionTool]:
    return _merge_provider_tools(
        _backend_tools_from_event_payload(event_payload),
        _extra_tools_for_agent(agent),
    )


def _agent_tool_calling_guidance(*, model: str, tools: list[ProviderFunctionTool]) -> str:
    if not tools:
        return ""
    guidance = render_tool_format_guidance(tools, tool_format=preferred_tool_format_for_model(model))
    if guidance:
        return guidance
    return (
        "When a tool is needed, use the native tool interface. If the runtime cannot emit a native tool call, "
        "emit exactly one JSON object and no final answer text in this shape: "
        "{\"tool_calls\":[{\"tool_name\":\"TOOL_NAME\",\"arguments\":{\"arg\":\"value\"}}]}. "
        "The connector will execute the tool and call you again with the result; then write the final answer."
    )


def _agent_response_trace_phase(event: dict[str, Any]) -> str:
    event_type = str(event.get("type") or "").strip()
    tool_name = str(event.get("tool_name") or "").strip()
    normalized_tool = tool_name.casefold()
    if event_type == "tool_call":
        if normalized_tool in {"web_search", "web_fetch", "web_image_search"}:
            return "searching_web"
        if normalized_tool == "agent.address":
            return "consulting_agent"
        return "running_tools"
    if event_type == "tool_result":
        return "thinking"
    if event_type == "thinking":
        return "thinking"
    return "thinking"


def _agent_response_failure_text(exc: BaseException) -> str:
    detail = str(exc or "").strip() or "Unknown response error."
    lowered = detail.lower()
    if "tool round" in lowered:
        return (
            "I could not complete that response because I hit the connector tool-round limit. "
            "The agent is still connected. Try again with a narrower request or fewer tool-driven steps."
        )
    if "ollama request failed" in lowered or "ollama returned" in lowered:
        return f"I could not complete that response because the local Ollama request failed: {detail}"
    if "llm-run" in lowered or "llm_run" in lowered:
        return f"I could not complete that response because the llm-run request failed: {detail}"
    if "external provider" in lowered or "openai" in lowered or "anthropic" in lowered or "claude" in lowered or "vllm" in lowered:
        return f"I could not complete that response because the model provider request failed: {detail}"
    return f"I could not complete that response: {detail}"


def _redact_trace_value(value: object) -> object:
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for key, item in value.items():
            key_text = str(key)
            if _trace_key_is_secret(key_text):
                redacted[key_text] = "***"
            else:
                redacted[key_text] = _redact_trace_value(item)
        return redacted
    if isinstance(value, list):
        return [_redact_trace_value(item) for item in value]
    return value


def _trace_key_is_secret(key: str) -> bool:
    normalized = str(key or "").strip().lower()
    return any(part in normalized for part in ("password", "token", "secret", "api_key", "apikey"))


def _trace_text(value: object) -> str:
    text = str(value or "").strip()
    if len(text) <= AGENT_CONNECTOR_TRACE_VALUE_LIMIT:
        return text
    omitted = len(text) - AGENT_CONNECTOR_TRACE_VALUE_LIMIT
    return f"{text[:AGENT_CONNECTOR_TRACE_VALUE_LIMIT].rstrip()}\n... ({omitted} chars omitted)"


def _messages_with_agent_connector_tool_guidance(
    messages: list[dict[str, str]],
    *,
    model: str,
    tools: list[ProviderFunctionTool],
) -> list[dict[str, Any]]:
    working_messages: list[dict[str, Any]] = [dict(message) for message in messages]
    guidance = _agent_tool_calling_guidance(model=model, tools=tools)
    if not guidance:
        return working_messages
    if any(guidance in str(message.get("content") or "") for message in working_messages):
        return working_messages
    for message in working_messages:
        if str(message.get("role") or "").strip() != "system":
            continue
        current = str(message.get("content") or "").strip()
        message["content"] = f"{current}\n\n{guidance}" if current else guidance
        return working_messages
    return [{"role": "system", "content": guidance}, *working_messages]


def _extract_agent_connector_tool_calls(
    response: dict[str, object],
    *,
    tools: list[ProviderFunctionTool],
    model: str,
) -> list[tuple[str, dict[str, Any]]]:
    if not tools:
        return []
    allowed_names = {tool.name for tool in tools}
    message = response.get("message")
    message_payload = dict(message) if isinstance(message, dict) else {}
    native_calls = _extract_native_tool_calls(message_payload.get("tool_calls"), allowed_names=allowed_names)
    if native_calls:
        return native_calls
    content = str(message_payload.get("content") or response.get("response") or "")
    tool_format = preferred_tool_format_for_model(model)
    if tool_format == "openai_harmony":
        return [
            (name, arguments)
            for name, arguments in extract_harmony_tool_calls(content, tools)
            if name in allowed_names
        ]
    if tool_format == "xml":
        return [
            (name, arguments)
            for name, arguments in extract_xml_tool_calls(content, tools)
            if name in allowed_names
        ]
    return _extract_json_tool_calls_from_content(content, allowed_names=allowed_names)


def _extract_native_tool_calls(raw_calls: object, *, allowed_names: set[str]) -> list[tuple[str, dict[str, Any]]]:
    if not isinstance(raw_calls, list):
        return []
    calls: list[tuple[str, dict[str, Any]]] = []
    for raw_call in raw_calls:
        payload = _as_mapping(raw_call)
        function = _as_mapping(payload.get("function"))
        requested_name = str(
            function.get("name")
            or payload.get("name")
            or payload.get("tool_name")
            or payload.get("tool")
            or payload.get("action")
            or ""
        ).strip()
        name = _resolve_allowed_tool_name(requested_name, allowed_names=allowed_names)
        if not name:
            continue
        arguments = _parse_tool_arguments(function.get("arguments", payload.get("arguments", payload.get("args"))))
        if not arguments:
            arguments = _inline_tool_arguments(payload)
        calls.append((name, arguments))
    return calls


def _extract_json_tool_calls_from_content(text: str, *, allowed_names: set[str]) -> list[tuple[str, dict[str, Any]]]:
    parsed = _extract_first_json_object(text)
    if not parsed:
        return []
    if isinstance(parsed.get("tool_calls"), list):
        raw_calls = list(parsed.get("tool_calls") or [])
    else:
        raw_calls = [parsed]
    calls: list[tuple[str, dict[str, Any]]] = []
    for raw_call in raw_calls:
        payload = _as_mapping(raw_call)
        function = _as_mapping(payload.get("function"))
        requested_name = str(
            function.get("name")
            or payload.get("name")
            or payload.get("tool_name")
            or payload.get("tool")
            or payload.get("action")
            or ""
        ).strip()
        name = _resolve_allowed_tool_name(requested_name, allowed_names=allowed_names)
        if not name:
            continue
        arguments = _parse_tool_arguments(function.get("arguments", payload.get("arguments", payload.get("args"))))
        if not arguments:
            arguments = _inline_tool_arguments(payload)
        calls.append((name, arguments))
    return calls


def _resolve_allowed_tool_name(requested_name: str, *, allowed_names: set[str]) -> str:
    name = str(requested_name or "").strip()
    if not name:
        return ""
    if name in allowed_names:
        return name
    normalized_name = _normalize_tool_name_for_match(name)
    for allowed_name in sorted(allowed_names):
        if _normalize_tool_name_for_match(allowed_name) == normalized_name:
            return allowed_name
    return ""


def _normalize_tool_name_for_match(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(value or "").strip().casefold()).strip("_")


def _inline_tool_arguments(payload: dict[str, object]) -> dict[str, Any]:
    ignored = {"action", "args", "arguments", "function", "name", "tool", "tool_calls", "tool_name"}
    return {key: value for key, value in payload.items() if key not in ignored}


def _parse_tool_arguments(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            return {}
        return dict(parsed) if isinstance(parsed, dict) else {}
    return {}


def _connector_management_tools() -> list[ProviderFunctionTool]:
    return [
        ProviderFunctionTool(
            name="create_agent",
            description=(
                "Create or update a connector-hosted role=agent. Use only for explicit connector-agent creation "
                "requests after requester authorization is available in the prompt."
            ),
            parameters_json_schema={
                "type": "object",
                "required": ["login_name", "model"],
                "properties": {
                    "login_name": {"type": "string", "description": "Normalized connector agent login, e.g. linux-dev."},
                    "display_name": {"type": "string", "description": "Human-readable display name."},
                    "model": {"type": "string", "description": "Model id to use for the connector agent."},
                    "source_login_name": {
                        "type": "string",
                        "description": "Existing connector agent login to copy instructions from.",
                    },
                    "reasoning_effort": {
                        "type": "string",
                        "description": "Optional thinking/reasoning effort: none, minimal, low, medium, high, or xhigh.",
                    },
                    "thinking_effort": {
                        "type": "string",
                        "description": "Alias for reasoning_effort.",
                    },
                    "instructions": {"type": "string", "description": "Initial full instructions for the connector agent."},
                    "password_env": {"type": "string", "description": "Environment variable containing the agent password."},
                    "password": {"type": "string", "description": "Raw password only when password_env is unavailable."},
                    "enabled": {"type": "boolean", "description": "Whether the agent starts enabled."},
                    "temperature": {"type": "number", "description": "Optional model temperature."},
                    "max_context_messages": {"type": "integer", "description": "Maximum transcript messages to include."},
                    "respond_to_agent_messages": {
                        "type": "boolean",
                        "description": "Whether this agent may respond to other agents' messages.",
                    },
                    "gpu_affinity": {"type": "string", "description": "Optional llm-run GPU/device affinity."},
                    "owner_user_ids": {"type": "array", "items": {"type": "integer"}},
                    "modifier_user_ids": {"type": "array", "items": {"type": "integer"}},
                    "extra_tools": {
                        "type": "array",
                        "description": "Optional extra backend tools available to this agent account.",
                        "items": {"type": "object"},
                    },
                },
            },
        ),
        ProviderFunctionTool(
            name="update_instructions",
            description="Replace an existing connector agent's full instructions.",
            parameters_json_schema={
                "type": "object",
                "required": ["login_name", "instructions"],
                "properties": {
                    "login_name": {"type": "string"},
                    "instructions": {"type": "string", "description": "The complete replacement instructions."},
                },
            },
        ),
        ProviderFunctionTool(
            name="update_agent_settings",
            description="Update supported connector agent settings such as reasoning_effort, respond_to_agent_messages, or gpu_affinity.",
            parameters_json_schema={
                "type": "object",
                "required": ["login_name"],
                "properties": {
                    "login_name": {"type": "string"},
                    "reasoning_effort": {
                        "type": "string",
                        "description": "Optional thinking/reasoning effort: none, minimal, low, medium, high, or xhigh.",
                    },
                    "thinking_effort": {
                        "type": "string",
                        "description": "Alias for reasoning_effort.",
                    },
                    "respond_to_agent_messages": {"type": "boolean"},
                    "gpu_affinity": {"type": "string"},
                },
            },
        ),
        ProviderFunctionTool(
            name="list_agents",
            description="List connector-local agents visible to the requesting user.",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
        ProviderFunctionTool(
            name="verify_agent",
            description="Read and verify one connector-local agent's settings and visibility.",
            parameters_json_schema={
                "type": "object",
                "required": ["login_name"],
                "properties": {
                    "login_name": {"type": "string"},
                    "display_name": {"type": "string"},
                },
            },
        ),
    ]


def build_management_tool_messages(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    snapshot: dict[str, object],
    event_payload: dict[str, object],
    response_request: dict[str, object],
    request_text: str = "",
) -> list[dict[str, str]]:
    requester_user_id = _optional_int(
        response_request.get("requesting_user_id")
        or response_request.get("authorizing_user_id")
        or response_request.get("cause_user_id")
        or response_request.get("requested_by_user_id")
    )
    authority = (
        f"Acting hosted agent connector_admin={bool(agent.connector_admin)}. "
        f"Requesting backend user id={requester_user_id if requester_user_id is not None else 'unknown'}. "
        "Use this requesting_user_id when a credential validation tool is available. "
        "Do not emit raw get_credentials JSON if get_credentials is not listed as an available tool."
    )
    system_prompt = _agent_system_prompt(
        agent=agent,
        event_payload=event_payload,
        task=(
            "You are handling a connector administration request. Use the provided connector management tools "
            "for create, list, verify, or update operations. Do not emit raw command JSON. Do not claim that an "
            "agent was created, updated, listed, or verified unless a management tool result says that happened. "
            "Ignore earlier failed attempts, refusals, or raw JSON in the transcript; this prompt's current "
            "request details and management tool results are authoritative. "
            "If the request is not connector administration or lacks required details, answer briefly without "
            f"calling a tool. {authority}"
        ),
    )
    messages = [{"role": "system", "content": system_prompt}]
    messages.extend(_snapshot_transcript_messages(snapshot, max_messages=agent.max_context_messages))
    reason = str(response_request.get("reason") or "").strip()
    details = str(request_text or "").strip()
    if not details:
        details = reason or "No explicit request reason was provided."
    messages.append(
        {
            "role": "user",
            "content": (
                "Handle this accepted connector-admin request by calling the appropriate management tool when "
                "an action is requested. After the tool returns, report the actual tool result.\n"
                f"Request details:\n{details}"
            ),
        }
    )
    return messages


def build_management_command_messages(
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
    snapshot: dict[str, object],
    event_payload: dict[str, object],
    response_request: dict[str, object],
) -> list[dict[str, str]]:
    requester_user_id = _optional_int(
        response_request.get("requesting_user_id")
        or response_request.get("authorizing_user_id")
        or response_request.get("cause_user_id")
        or response_request.get("requested_by_user_id")
    )
    supported_actions = (
        "Supported connector management actions are: "
        "none, create_agent, update_instructions, update_agent_settings, list_agents, verify_agent. "
        "create_agent accepts login_name, display_name, model, source_login_name, password_env or password, instructions, enabled, "
        "temperature, reasoning_effort or thinking_effort, max_context_messages, respond_to_agent_messages, gpu_affinity, owner_user_ids, "
        "modifier_user_ids, and extra_tools. update_instructions accepts login_name and instructions. "
        "update_agent_settings accepts login_name and settings such as reasoning_effort, thinking_effort, respond_to_agent_messages, or gpu_affinity. "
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
            matched_index = next(
                (
                    index
                    for index, item in enumerate(raw_messages)
                    if _optional_int(_as_mapping(item).get("id")) == cause_message_id
                ),
                None,
            )
            if matched_index is None:
                candidate_messages = candidate_messages[-3:]
            else:
                matched_message = _as_mapping(raw_messages[matched_index])
                matched_text = str(matched_message.get("content_markdown") or "").strip()
                if _is_management_context_followup(matched_text):
                    candidate_messages = raw_messages[max(0, matched_index - 6) : matched_index + 1]
                else:
                    candidate_messages = [raw_messages[matched_index]]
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


def _is_management_context_followup(text: str) -> bool:
    lowered = " ".join(str(text or "").lower().split()).strip(" .,!?:;")
    if not lowered:
        return False
    return lowered in {
        "create it",
        "create one",
        "create that",
        "make it",
        "make one",
        "make that",
        "add it",
        "add one",
        "add that",
        "provision it",
        "provision one",
        "provision that",
        "do it",
        "try again",
    }


def _management_authorizing_user_id(
    *,
    snapshot: dict[str, object],
    response_request: dict[str, object],
) -> int | None:
    explicit_requesting_user_id = _optional_int(
        response_request.get("requesting_user_id")
        or response_request.get("authorizing_user_id")
        or response_request.get("cause_user_id")
    )
    if explicit_requesting_user_id is not None:
        return explicit_requesting_user_id
    requester_user_id = _optional_int(
        response_request.get("requesting_user_id")
        or response_request.get("authorizing_user_id")
        or response_request.get("cause_user_id")
        or response_request.get("requested_by_user_id")
    )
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
        or _looks_like_update_instructions_request(lowered)
        or _looks_like_update_agent_settings_request(lowered)
        or _looks_like_agent_settings_request(lowered)
        or _looks_like_list_agents_request(lowered)
        or _looks_like_verify_agent_request(lowered)
        or ("respond_to_agent_messages" in lowered and "agent" in lowered)
    )


def _looks_like_create_agent_request(lowered: str) -> bool:
    return (
        _contains_agent_word(lowered)
        and _contains_any_word(
            lowered,
            ("create", "add", "new", "make", "provision", "instantiate", "spin up", "copy", "clone", "duplicate"),
        )
    ) or (
        _contains_any_word(lowered, ("copy", "clone", "duplicate"))
        and re.search(r"\b(?:as|to|into)\s+(?:a\s+|an\s+|new\s+)*(?:agent\s+)?", lowered) is not None
    )


def _looks_like_list_agents_request(lowered: str) -> bool:
    return _contains_agent_word(lowered) and _contains_any_word(
        lowered,
        ("list", "current", "show", "what agents", "which agents", "any other agents"),
    )


def _looks_like_agent_settings_request(lowered: str) -> bool:
    return (
        _contains_any_word(
            lowered,
            ("settings", "details", "configuration", "config", "instructions", "reasoning", "effort", "thinking"),
        )
        and (
            _contains_agent_word(lowered)
            or re.search(r"\b[\w.-]+\s+(?:settings|details|configuration|config)\b", lowered) is not None
        )
    )


def _looks_like_update_instructions_request(lowered: str) -> bool:
    return (
        _contains_any_word(lowered, ("instruction", "instructions"))
        and _contains_agent_word(lowered)
        and _contains_any_word(lowered, ("update", "change", "set", "replace"))
    )


def _looks_like_update_agent_settings_request(lowered: str) -> bool:
    return (
        _contains_agent_word(lowered)
        and _contains_any_word(lowered, ("update", "change", "set", "replace"))
        and _contains_any_word(
            lowered,
            ("reasoning", "effort", "thinking", "reasoning_effort", "thinking_effort", "respond_to_agent_messages", "gpu_affinity"),
        )
    )


def _looks_like_verify_agent_request(lowered: str) -> bool:
    return _contains_agent_word(lowered) and _contains_any_word(
        lowered,
        ("verify", "status", "check", "exists", "created"),
    )


def _contains_any_word(text: str, words: tuple[str, ...]) -> bool:
    return any(_contains_word(text, word) for word in words)


def _contains_word(text: str, word: str) -> bool:
    escaped = re.escape(word.strip()).replace(r"\ ", r"\s+")
    if not escaped:
        return False
    return re.search(rf"\b{escaped}\b", text) is not None


def _contains_agent_word(text: str) -> bool:
    return re.search(r"\bagents?\b", text) is not None


def parse_raise_hand_decision(text: str, *, threshold: float) -> RaiseHandDecision:
    del threshold
    payload = _extract_first_json_object(text)
    if not isinstance(payload, dict):
        return RaiseHandDecision(speak=False, score=0.0, reason="")
    raw_speak = payload.get("speak", payload.get("raise_hand", payload.get("respond", False)))
    wants_to_speak = _truthy(raw_speak)
    score_default = 1.0 if wants_to_speak else 0.0
    score = _clamp_float(payload.get("score", payload.get("value", score_default)), default=score_default)
    reason = _single_line(str(payload.get("reason") or payload.get("summary") or ""), limit=240)
    return RaiseHandDecision(
        speak=bool(wants_to_speak),
        score=score,
        reason=reason,
    )


def parse_management_command(text: str) -> ManagementCommand:
    payload = _extract_first_json_object(text)
    if not isinstance(payload, dict):
        return ManagementCommand(action="none")
    return parse_management_command_payload(payload)


def _looks_like_raw_management_json(text: str) -> bool:
    payload = _extract_first_json_object(text)
    if not isinstance(payload, dict):
        return False
    keys = {
        "action",
        "arguments",
        "connector_action",
        "host",
        "input",
        "operation",
        "parameters",
        "params",
        "target_host",
        "tool",
        "tool_calls",
        "tool_name",
        "type",
    }
    return any(key in payload for key in keys)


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
        source_login_name=_as_text(
            values.get("source_login_name")
            or values.get("source_login")
            or values.get("source_agent")
            or values.get("from_agent")
            or values.get("copy_from"),
            "",
        ),
        reasoning_effort=(
            _as_text(_first_present(values, ("reasoning_effort", "thinking_effort", "effort")), "")
            if any(key in values for key in ("reasoning_effort", "thinking_effort", "effort"))
            else None
        ),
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
        gpu_affinity=_as_gpu_affinity(values.get("gpu_affinity") or values.get("gpu") or values.get("device")),
        extra_tools=_parse_extra_tools(values.get("extra_tools"), context="management extra_tools", strict=False),
    )


def _management_command_host_payload(command: ManagementCommand) -> dict[str, object]:
    if command.action == "none":
        return {}
    arguments: dict[str, object] = {}
    if command.login_name:
        arguments["login_name"] = command.login_name
    if command.display_name:
        arguments["display_name"] = command.display_name
    if command.password:
        arguments["password"] = command.password
    if command.password_env:
        arguments["password_env"] = command.password_env
    if command.model:
        arguments["model"] = command.model
    if command.source_login_name:
        arguments["source_login_name"] = command.source_login_name
    if command.reasoning_effort is not None:
        arguments["reasoning_effort"] = command.reasoning_effort
    if command.gpu_affinity:
        arguments["gpu_affinity"] = command.gpu_affinity
    if command.instructions:
        arguments["instructions"] = command.instructions
    if command.action == "create_agent":
        arguments["enabled"] = bool(command.enabled)
        arguments["max_context_messages"] = int(command.max_context_messages)
    if command.temperature is not None:
        arguments["temperature"] = command.temperature
    if command.respond_to_agent_messages is not None:
        arguments["respond_to_agent_messages"] = bool(command.respond_to_agent_messages)
    if command.connector_admin:
        arguments["connector_admin"] = True
    if command.owner_user_ids:
        arguments["owner_user_ids"] = list(command.owner_user_ids)
    if command.modifier_user_ids:
        arguments["modifier_user_ids"] = list(command.modifier_user_ids)
    if command.extra_tools:
        arguments["extra_tools"] = list(command.extra_tools)
    return {
        "host": "agent_connector",
        "tool": command.action,
        "arguments": arguments,
    }


def _management_command_trace_arguments(command: ManagementCommand) -> dict[str, object]:
    payload = _management_command_host_payload(command)
    arguments = payload.get("arguments")
    if not isinstance(arguments, dict):
        return {}
    sanitized = dict(arguments)
    if "password" in sanitized:
        sanitized["password"] = "***"
    return sanitized


def _parse_host_management_command_payload(payload: dict[str, object]) -> ManagementCommand:
    if not isinstance(payload, dict) or not payload:
        return ManagementCommand(action="none")
    params = _as_mapping(payload.get("params")) or _as_mapping(payload.get("parameters"))
    if not params:
        params = _as_mapping(payload.get("arguments")) or _as_mapping(payload.get("input"))
    values = {**payload, **params}
    host = _as_text(values.get("host") or values.get("target_host"), "").lower().replace("-", "_")
    if host != "agent_connector":
        return ManagementCommand(action="none")
    return parse_management_command_payload(payload)


def parse_management_command_from_request_text(text: str) -> ManagementCommand:
    source = " ".join(str(text or "").split())
    if not source:
        return ManagementCommand(action="none")
    lowered = source.lower()
    if _looks_like_create_agent_request(lowered):
        source_login_name = _extract_clone_source_login_name(source)
        display_name = (
            _extract_named_value(source)
            or _extract_quoted_agent_name_after_new_agent(source)
            or _extract_clone_target_name(source)
            or _extract_agent_name_after_create(source)
        )
        login_name = _extract_labeled_value(source, ("login_name", "login")) or _login_name_from_display_name(display_name)
        model = _extract_labeled_value(source, ("model",))
        reasoning_effort = _extract_reasoning_effort_value(source)
        password_env = _extract_labeled_value(source, ("password_env", "password env", "env"))
        password = _extract_labeled_value(source, ("password",))
        instructions = _extract_labeled_text(source, ("instructions", "instruction", "system instructions", "system prompt"))
        if login_name or display_name or model:
            return ManagementCommand(
                action="create_agent",
                login_name=login_name,
                display_name=display_name,
                password=password,
                password_env=password_env,
                model=model,
                source_login_name=source_login_name,
                reasoning_effort=reasoning_effort if reasoning_effort else None,
                instructions=instructions,
            )
    if _looks_like_update_instructions_request(lowered):
        login_name = _extract_labeled_value(source, ("login_name", "login", "target_login_name", "target"))
        display_name = ""
        if not login_name:
            login_name, display_name = _extract_agent_settings_reference(source)
        instructions = (
            _extract_labeled_text(source, ("instructions", "instruction", "system instructions", "system prompt"))
            or _extract_replacement_instructions_text(source)
        )
        if login_name or display_name or instructions:
            return ManagementCommand(
                action="update_instructions",
                login_name=login_name,
                display_name=display_name,
                instructions=instructions,
            )
    if _looks_like_update_agent_settings_request(lowered):
        login_name, display_name = _extract_agent_settings_reference(source)
        reasoning_effort = _extract_reasoning_effort_value(source)
        if login_name or display_name or reasoning_effort:
            return ManagementCommand(
                action="update_agent_settings",
                login_name=login_name,
                display_name=display_name,
                reasoning_effort=reasoning_effort if reasoning_effort else None,
            )
    if _looks_like_agent_settings_request(lowered):
        login_name, display_name = _extract_agent_settings_reference(source)
        return ManagementCommand(action="verify_agent", login_name=login_name, display_name=display_name)
    if _looks_like_list_agents_request(lowered):
        return ManagementCommand(action="list_agents")
    if _looks_like_verify_agent_request(lowered):
        login_name, display_name = _extract_agent_reference(source)
        return ManagementCommand(action="verify_agent", login_name=login_name, display_name=display_name)
    return ManagementCommand(action="none")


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


def _extract_clone_source_login_name(text: str) -> str:
    patterns = [
        r"\b(?:copy|clone|duplicate)\s+(?:the\s+)?(?:agent\s+)?['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})['\"]?\s+(?:as|to|into)\b",
        r"\b(?:copy|clone|duplicate)\s+(?:the\s+)?(?:instructions|settings|configuration|config)\s+(?:from|of)\s+(?:agent\s+)?['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        r"\b(?:from|source)\s+(?:agent\s+)?['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})['\"]?",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            display_name = _clean_agent_reference(match.group(1))
            if display_name:
                return _login_name_from_display_name(display_name)
    return ""


def _extract_clone_target_name(text: str) -> str:
    match = re.search(
        (
            r"\b(?:copy|clone|duplicate)\s+(?:the\s+)?(?:agent\s+)?['\"]?"
            r"[A-Za-z0-9][A-Za-z0-9 _.-]{0,80}['\"]?\s+(?:as|to|into)\s+"
            r"(?:a\s+|an\s+|new\s+)*(?:agent\s+)?(?:named\s+|called\s+)?"
            r"['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})"
        ),
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    return _clean_extracted_name(match.group(1))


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


def _extract_quoted_agent_name_after_new_agent(text: str) -> str:
    match = re.search(
        r"\b(?:new|create|add|make|provision|instantiate|spin\s+up)\s+(?:a\s+|an\s+)*agent\s*,?\s*['\"]([^'\"]+)['\"]",
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return ""
    return _clean_extracted_name(match.group(1))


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


def _extract_agent_settings_reference(text: str) -> tuple[str, str]:
    patterns = [
        r"\b(?:settings|details|configuration|config|instructions|reasoning|effort|thinking)\s+(?:for|on|of)\s+agent\s+['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        r"\b(?:settings|details|configuration|config|instructions|reasoning|effort|thinking)\s+(?:for|on|of)\s+['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})\s+agent\b",
        r"\b(?:give|get|show|tell)\s+(?:me\s+)?(?:details|settings|configuration|config|instructions|reasoning|effort|thinking)\s+(?:for|on|of)\s+agent\s+['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        r"\bagent\s+['\"]?([A-Za-z0-9][A-Za-z0-9 _.-]{0,80})",
        r"\b([A-Za-z0-9][A-Za-z0-9_.-]{0,80})\s+(?:settings|details|configuration|config|instructions|reasoning|effort|thinking)\b",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if not match:
            continue
        display_name = _clean_agent_reference(match.group(1))
        if display_name:
            return _login_name_from_display_name(display_name), display_name
    return "", ""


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


def _extract_reasoning_effort_value(text: str) -> str:
    effort_values = "|".join(re.escape(item) for item in REASONING_EFFORT_OPTIONS)
    label = r"(?:reasoning[_\s-]*effort|thinking[_\s-]*effort|effort|reasoning|thinking)"
    patterns = [
        rf"\b{label}\b\s*(?:is|=|:|to)?\s*['\"]?({effort_values})\b",
        rf"\b(?:to|as)\s*['\"]?({effort_values})\b",
    ]
    source = str(text or "")
    lowered = source.lower()
    for pattern in patterns:
        match = re.search(pattern, source, flags=re.IGNORECASE)
        if match and ("reasoning" in lowered or "thinking" in lowered or "effort" in lowered):
            return _normalize_agent_reasoning_effort(match.group(1))
    return ""


def _extract_labeled_text(text: str, labels: tuple[str, ...]) -> str:
    for label in labels:
        escaped = re.escape(label).replace("\\ ", r"\s+")
        quoted_pattern = rf"\b{escaped}\b\s*(?:are|is|=|:)?\s*(['\"])(.*?)\1"
        quoted = re.search(quoted_pattern, text, flags=re.IGNORECASE)
        if quoted:
            return " ".join(quoted.group(2).split()).strip()
        bare_pattern = (
            rf"\b{escaped}\b\s*(?:are|is|=|:)\s*"
            rf"(.+?)(?=\s+\b(?:enabled|temperature|max_context_messages|respond_to_agent_messages|owners?|modifiers?)\b|$)"
        )
        bare = re.search(bare_pattern, text, flags=re.IGNORECASE)
        if bare:
            value = " ".join(bare.group(1).split()).strip(" '\".,;")
            if value:
                return value
    return ""


def _extract_replacement_instructions_text(text: str) -> str:
    patterns = [
        r"\binstructions?\s+(?:for|on|of)\s+(?:agent\s+)?['\"]?[A-Za-z0-9][A-Za-z0-9_.-]{0,80}['\"]?\s+(?:to|as)\s*(['\"])(.*?)\1",
        r"\bagent\s+['\"]?[A-Za-z0-9][A-Za-z0-9_.-]{0,80}['\"]?\s+instructions?\s+(?:to|as)\s*(['\"])(.*?)\1",
    ]
    for pattern in patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            return " ".join(match.group(2).split()).strip()
    bare_patterns = [
        r"\binstructions?\s+(?:for|on|of)\s+(?:agent\s+)?['\"]?[A-Za-z0-9][A-Za-z0-9_.-]{0,80}['\"]?\s+(?:to|as)\s*(.+)$",
        r"\bagent\s+['\"]?[A-Za-z0-9][A-Za-z0-9_.-]{0,80}['\"]?\s+instructions?\s+(?:to|as)\s*(.+)$",
    ]
    for pattern in bare_patterns:
        match = re.search(pattern, text, flags=re.IGNORECASE)
        if match:
            value = " ".join(match.group(1).split()).strip(" '\".,;")
            if value:
                return value
    return ""


def _clean_extracted_name(value: str) -> str:
    text = " ".join(str(value or "").split()).strip(" '\".,;")
    text = re.split(r"\s*,?\s*(?:using|with|model|password|instructions?)\b", text, maxsplit=1, flags=re.IGNORECASE)[0]
    return text.strip(" '\".,;")


def _clean_agent_reference(value: str) -> str:
    text = " ".join(str(value or "").split()).strip(" '\".,;:!")
    text = re.split(
        r"\s*,?\s*(?:including|specifically|with|and|to|as|etc\.?|settings|details|configuration|config|instructions|reasoning|effort|thinking)\b",
        text,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    text = re.sub(r"\s+agent$", "", text, flags=re.IGNORECASE).strip(" '\".,;:!")
    return text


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
    requester_user_id = _optional_int(
        response_request.get("requesting_user_id")
        or response_request.get("authorizing_user_id")
        or response_request.get("cause_user_id")
        or response_request.get("requested_by_user_id")
    )
    admin_settings = store.get_connector_admin_settings()
    if not _is_authorized_connector_admin_request(
        acting_agent=acting_agent,
        admin_settings=admin_settings,
        requester_user_id=requester_user_id,
    ):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=(
                "Connector management requires a structured admin-tool request to the connector "
                "admin agent by a backend user with connector admin rights."
            ),
        )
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
    source_agent: ConnectorAgentRecord | None = None
    source_login_name = command.source_login_name.strip()
    if source_login_name:
        source_agent = store.get_agent_by_login(source_login_name)
        if source_agent is None:
            return ManagementExecutionResult(
                handled=True,
                success=False,
                message=f"I did not create connector agent {login_name!r}; source agent {source_login_name!r} was not found.",
            )
        if not _is_authorized_connector_admin_request(
            acting_agent=acting_agent,
            admin_settings=admin_settings,
            requester_user_id=requester_user_id,
        ) and not _requester_can_read_connector_agent(source_agent, requester_user_id=requester_user_id):
            return ManagementExecutionResult(
                handled=True,
                success=False,
                message=(
                    f"I did not create connector agent {login_name!r}; the requesting user cannot read "
                    f"source agent {source_agent.login_name!r}."
                ),
            )
    model = command.model.strip()
    if not login_name or not model:
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message="To create a connector agent I need at least login_name and model.",
        )
    if command.reasoning_effort is not None and not _reasoning_effort_input_is_valid(command.reasoning_effort):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=(
                "Unsupported reasoning_effort. Use one of: "
                + ", ".join(REASONING_EFFORT_OPTIONS)
                + "."
            ),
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
        reasoning_effort=_normalize_agent_reasoning_effort(command.reasoning_effort),
        instructions=command.instructions if command.instructions.strip() or source_agent is None else source_agent.instructions,
        enabled=command.enabled,
        temperature=command.temperature,
        max_context_messages=command.max_context_messages,
        respond_to_agent_messages=command.respond_to_agent_messages,
        connector_admin=False,
        owner_user_ids=owner_user_ids,
        modifier_user_ids=command.modifier_user_ids,
        gpu_affinity=command.gpu_affinity,
        extra_tools=command.extra_tools,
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
    if (
        command.respond_to_agent_messages is None
        and not command.gpu_affinity
        and command.reasoning_effort is None
    ):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message="I need an agent setting to update, such as reasoning_effort, respond_to_agent_messages, or gpu_affinity.",
        )
    if command.reasoning_effort is not None and not _reasoning_effort_input_is_valid(command.reasoning_effort):
        return ManagementExecutionResult(
            handled=True,
            success=False,
            message=(
                "Unsupported reasoning_effort. Use one of: "
                + ", ".join(REASONING_EFFORT_OPTIONS)
                + "."
            ),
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
        gpu_affinity=command.gpu_affinity if command.gpu_affinity else None,
        reasoning_effort=command.reasoning_effort,
    )
    changed_fields: list[str] = []
    if command.reasoning_effort is not None:
        changed_fields.append(f"reasoning_effort={updated.reasoning_effort or 'default'}")
    if command.respond_to_agent_messages is not None:
        changed_fields.append(f"respond_to_agent_messages={str(updated.respond_to_agent_messages).lower()}")
    if command.gpu_affinity:
        changed_fields.append(f"gpu_affinity={updated.gpu_affinity or 'default'}")
    return ManagementExecutionResult(
        handled=True,
        success=True,
        message=(
            f"Updated settings for connector agent {updated.display_name} ({updated.login_name}): "
            f"{', '.join(changed_fields)}."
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
        message="Connector agent verified:\n" + _format_agent_record_details(target),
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
    extra_tools = ",".join(str(tool.get("name") or "") for tool in agent.extra_tools if str(tool.get("name") or "")) or "none"
    return (
        f"id={agent.id} login={agent.login_name} display={agent.display_name!r} "
        f"model={agent.model or 'unset'} reasoning_effort={agent.reasoning_effort or 'default'} "
        f"gpu_affinity={agent.gpu_affinity or 'default'} status={'+'.join(flags)} "
        f"credential={credential} owners={owners} modifiers={modifiers} extra_tools={extra_tools}"
    )


def _format_agent_record_details(agent: ConnectorAgentRecord) -> str:
    instructions = agent.instructions.strip() or "(empty)"
    temperature = "default" if agent.temperature is None else str(agent.temperature)
    return "\n".join(
        [
            f"- {_format_agent_record_summary(agent)}",
            f"- instructions: {instructions}",
            f"- temperature: {temperature}",
            f"- reasoning/thinking/effort: {agent.reasoning_effort or 'default'}",
            f"- gpu_affinity: {agent.gpu_affinity or 'default'}",
            f"- max_context_messages: {agent.max_context_messages}",
            f"- respond_to_agent_messages: {str(agent.respond_to_agent_messages).lower()}",
            f"- connector_admin: {str(agent.connector_admin).lower()}",
            "- extra_tools: "
            + (
                ", ".join(str(tool.get("name") or "") for tool in agent.extra_tools if str(tool.get("name") or ""))
                or "none"
            ),
        ]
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
        reasoning_effort=_normalize_agent_reasoning_effort(
            _first_present(payload, ("reasoning_effort", "thinking_effort", "effort"))
        ),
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
        gpu_affinity=_as_gpu_affinity(payload.get("gpu_affinity") or payload.get("gpu") or payload.get("device")),
        extra_tools=_parse_extra_tools(payload.get("extra_tools"), context=f"Agent entry {index} extra_tools"),
    )


def _authenticate_agent_connection(
    connection: ExecutorJSONConnection,
    *,
    agent: ConnectorAgentRecord,
    debug: bool = False,
) -> dict[str, object]:
    status = _backend_request(connection, "auth.status", {}, timeout=15.0, debug=debug)
    password = _resolve_agent_password(
        agent=agent,
        password_optional=bool(status.get("sqlite_allow_all_logins", False)),
    )
    status = _backend_request(
        connection,
        "auth.login",
        {
            "login_name": agent.login_name,
            "password": password,
        },
        timeout=30.0,
        debug=debug,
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
    agent_login_names_provider: Callable[[], list[str]] | None = None,
) -> tuple[ExecutorJSONConnection | None, threading.Thread | None]:
    identity = config.identity
    if not identity.login_name.strip():
        return None, None
    connection = ExecutorJSONConnection(host=config.backend.host, port=config.backend.port)
    connection.connect()
    auth_status = _authenticate_connector_connection(connection, identity=identity, debug=config.debug)
    display_name = identity.display_name or str(auth_status.get("display_name") or identity.login_name)
    registration = _backend_request(
        connection,
        "agent_connector.register",
        {
            "name": display_name,
            "admin_agent_login": config.admin.admin_agent_login,
            "agent_login_names": [agent.login_name for agent in agents],
        },
        timeout=15.0,
        debug=config.debug,
    )
    connector_payload = registration.get("agent_connector") if isinstance(registration.get("agent_connector"), dict) else {}
    print(
        f"Registered agent connector: {connector_payload.get('name') or display_name}",
        flush=True,
    )
    heartbeat = threading.Thread(
        target=_connector_heartbeat_loop,
        args=(
            connection,
            stop_event,
            config.heartbeat_interval_seconds,
            request_lock,
            config.debug,
            agent_login_names_provider,
        ),
        daemon=True,
        name="agent-connector-heartbeat",
    )
    heartbeat.start()
    return connection, heartbeat


def _authenticate_connector_connection(
    connection: ExecutorJSONConnection,
    *,
    identity: ConnectorIdentitySettings,
    debug: bool = False,
) -> dict[str, object]:
    login_name = identity.login_name.strip()
    if not login_name:
        raise RuntimeError("Connector login_name is required to register an agent connector.")
    status = _backend_request(connection, "auth.status", {}, timeout=15.0, debug=debug)
    password = _resolve_connector_password(
        identity=identity,
        password_optional=bool(status.get("sqlite_allow_all_logins", False)),
    )
    status = _backend_request(
        connection,
        "auth.login",
        {
            "login_name": login_name,
            "password": password,
        },
        timeout=30.0,
        debug=debug,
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


def _heartbeat_loop(
    connection: ExecutorJSONConnection,
    stop_event: threading.Event,
    heartbeat_interval_seconds: float,
    debug: bool = False,
) -> None:
    while not stop_event.wait(heartbeat_interval_seconds):
        if not bool(getattr(connection, "is_connected", True)):
            return
        try:
            _backend_request(connection, "agent.heartbeat", {}, timeout=10.0, debug=debug)
        except Exception as exc:
            if stop_event.is_set() or not bool(getattr(connection, "is_connected", True)):
                return
            if debug:
                _debug_dump("backend.heartbeat.error", {"method": "agent.heartbeat", "error": str(exc)})


def _connector_heartbeat_loop(
    connection: ExecutorJSONConnection,
    stop_event: threading.Event,
    heartbeat_interval_seconds: float,
    request_lock: threading.RLock | None = None,
    debug: bool = False,
    agent_login_names_provider: Callable[[], list[str]] | None = None,
) -> None:
    # Keep aggregate heartbeats independent from slower connector management
    # RPCs. The heartbeat is the liveness source for hosted role-agent workers,
    # so waiting behind a provisioning or roster-publish call can make agents
    # age out while they are otherwise healthy.
    del request_lock
    while not stop_event.wait(heartbeat_interval_seconds):
        if not bool(getattr(connection, "is_connected", True)):
            return
        params: dict[str, object] = {}
        if agent_login_names_provider is not None:
            params["agent_login_names"] = agent_login_names_provider()
        try:
            _backend_request(connection, "agent_connector.heartbeat", params, timeout=10.0, debug=debug)
        except Exception as exc:
            if stop_event.is_set() or not bool(getattr(connection, "is_connected", True)):
                return
            if debug:
                _debug_dump("backend.heartbeat.error", {"method": "agent_connector.heartbeat", "error": str(exc)})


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

    summary_message, summary_through_message_id = _snapshot_summary_context_message(snapshot)
    if summary_message is not None and summary_through_message_id > 0:
        preserved_tail_ids = _preserved_summary_tail_message_ids(raw_messages)
        transcript = [summary_message]
        transcript.extend(
            _snapshot_raw_messages_to_transcript(
                [
                    raw_message
                    for raw_message in raw_messages
                    if _snapshot_message_is_after_summary_boundary(
                        raw_message,
                        through_message_id=summary_through_message_id,
                        preserved_tail_ids=preserved_tail_ids,
                    )
                ]
            )
        )
        return transcript

    return _snapshot_raw_messages_to_transcript(raw_messages[-max(1, max_messages) :])


def _snapshot_summary_context_message(snapshot: dict[str, object]) -> tuple[dict[str, str] | None, int]:
    summary = _as_mapping(snapshot.get("summary"))
    if not summary:
        return None, 0
    through_message_id = _optional_int(summary.get("through_message_id")) or 0
    summary_text = str(summary.get("summary_markdown") or "").strip()
    manual_append = str(summary.get("manual_append_markdown") or "").strip()
    if through_message_id <= 0 or not (summary_text or manual_append):
        return None, through_message_id
    parts = [summary_text]
    if manual_append:
        parts.append(f"[Manual appended summary]\n{manual_append}")
    return {
        "role": "system",
        "content": "\n".join(
            [
                f"[Conversation summary through message {through_message_id}]",
                "\n\n".join(part for part in parts if part).strip(),
            ]
        ).strip(),
    }, through_message_id


def _preserved_summary_tail_message_ids(raw_messages: list[object]) -> set[int]:
    visible_ids: list[int] = []
    for raw_message in raw_messages:
        message = _as_mapping(raw_message)
        if not _snapshot_message_is_model_visible(message):
            continue
        message_id = _optional_int(message.get("id"))
        if message_id is not None:
            visible_ids.append(message_id)
    return set(visible_ids[-PRESERVED_SUMMARY_TAIL_MESSAGE_COUNT:])


def _snapshot_message_is_after_summary_boundary(
    raw_message: object,
    *,
    through_message_id: int,
    preserved_tail_ids: set[int],
) -> bool:
    message = _as_mapping(raw_message)
    message_id = _optional_int(message.get("id"))
    if message_id is None:
        return False
    return message_id > through_message_id or message_id in preserved_tail_ids


def _snapshot_message_is_model_visible(message: dict[str, object]) -> bool:
    content = str(message.get("content_markdown") or "").strip()
    if not content:
        return False
    return _llm_role_for_message(message) is not None


def _snapshot_raw_messages_to_transcript(raw_messages: list[object]) -> list[dict[str, str]]:
    transcript: list[dict[str, str]] = []
    for raw_message in raw_messages:
        message = _as_mapping(raw_message)
        content = str(message.get("content_markdown") or "").strip()
        if not content:
            continue
        role = _llm_role_for_message(message)
        if role is None:
            continue
        if role == "assistant":
            response_parts = _split_final_agent_response_text(content)
            if response_parts.response_text and response_parts.response_text != content:
                content = response_parts.response_text
            elif _looks_like_leaked_internal_model_payload(content):
                continue
        speaker = _message_speaker(message)
        if speaker:
            content = f"{speaker}: {content}"
        transcript.append({"role": role, "content": content})
    return transcript


def _is_connector_management_artifact(content: str) -> bool:
    normalized = " ".join(str(content or "").split())
    if not normalized:
        return False
    marker = "I did not modify the connector. I could not extract a supported connector management command"
    return marker in normalized


def _looks_like_leaked_internal_model_payload(content: str) -> bool:
    normalized = " ".join(str(content or "").split())
    if not normalized:
        return False
    lowered = normalized.casefold()
    if lowered.startswith("i could not complete that response:"):
        return True
    if lowered.startswith("we need to respond to user:"):
        return True
    if "assistantmessage_or_tool_calls" in lowered:
        return True
    if _extract_leaked_structured_message_text(content):
        return True
    if _looks_like_raw_tool_result_payload(content):
        return True
    return False


def _split_final_agent_response_text(content: object) -> AgentResponseTextParts:
    text = str(content or "").strip()
    if not text:
        return AgentResponseTextParts(response_text="")
    text, think_blocks = _extract_think_blocks(text)
    thinking_parts = list(think_blocks)
    structured = _extract_leaked_structured_message(text)
    if structured is not None:
        if structured.thinking_text:
            thinking_parts.append(structured.thinking_text)
        text = structured.response_text
        text, nested_think_blocks = _extract_think_blocks(text)
        thinking_parts.extend(nested_think_blocks)
    return AgentResponseTextParts(
        response_text=text.strip(),
        thinking_text="\n\n".join(part.strip() for part in thinking_parts if part.strip()),
    )


def _extract_leaked_structured_message_text(content: str) -> str | None:
    structured = _extract_leaked_structured_message(content)
    return structured.response_text if structured is not None else None


def _extract_leaked_structured_message(content: str) -> AgentResponseTextParts | None:
    text = str(content or "").strip()
    if not text:
        return None
    parsed = _parse_json_value(text)
    visible_text = _message_text_from_structured_payload(parsed)
    if visible_text:
        return AgentResponseTextParts(
            response_text=visible_text,
            thinking_text=_message_thinking_from_structured_payload(parsed) or "",
        )

    lowered = text.casefold()
    compact_lowered = re.sub(r"\s+", "", lowered)
    if not (
        "assistantmessage_or_tool_calls" in compact_lowered
        or "message_or_tool_calls" in compact_lowered
        or 'assistanttype":"message"' in compact_lowered
        or '"type":"message"' in compact_lowered
    ):
        return None

    start = 0
    for marker in (
        "assistantmessage_or_tool_calls",
        "message_or_tool_calls",
        'assistanttype":"message"',
        '"type":"message"',
    ):
        marker_index = lowered.find(marker)
        if marker_index >= 0:
            start = marker_index
            break
    visible_text = _decode_json_string_field_after(text, "text", start=start)
    if not visible_text:
        return None
    thinking_text = text[:start].strip()
    return AgentResponseTextParts(response_text=visible_text, thinking_text=thinking_text)


def _parse_json_value(text: str) -> object | None:
    try:
        return json.loads(str(text or "").strip())
    except Exception:
        return None


def _message_text_from_structured_payload(payload: object) -> str | None:
    if isinstance(payload, dict):
        payload_type = str(payload.get("type") or payload.get("kind") or "").strip().lower()
        text = payload.get("text")
        if payload_type == "message" and isinstance(text, str) and text.strip():
            return text.strip()
        for key in ("message", "assistant", "assistant_message", "assistantmessage_or_tool_calls"):
            nested_text = _message_text_from_structured_payload(payload.get(key))
            if nested_text:
                return nested_text
    if isinstance(payload, list):
        for item in reversed(payload):
            nested_text = _message_text_from_structured_payload(item)
            if nested_text:
                return nested_text
    return None


def _message_thinking_from_structured_payload(payload: object) -> str | None:
    if isinstance(payload, dict):
        for key in ("thinking", "reasoning", "analysis"):
            text = payload.get(key)
            if isinstance(text, str) and text.strip():
                return text.strip()
        for key in ("message", "assistant", "assistant_message", "assistantmessage_or_tool_calls"):
            nested_text = _message_thinking_from_structured_payload(payload.get(key))
            if nested_text:
                return nested_text
    if isinstance(payload, list):
        for item in reversed(payload):
            nested_text = _message_thinking_from_structured_payload(item)
            if nested_text:
                return nested_text
    return None


def _decode_json_string_field_after(text: str, field_name: str, *, start: int = 0) -> str | None:
    pattern = re.compile(rf'"{re.escape(field_name)}"\s*:\s*"', re.IGNORECASE | re.DOTALL)
    match = pattern.search(text, max(0, start))
    if not match:
        return None
    quote_index = match.end() - 1
    try:
        value, _end = json.JSONDecoder().raw_decode(text[quote_index:])
    except json.JSONDecodeError:
        return None
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _extract_think_blocks(text: str) -> tuple[str, list[str]]:
    thinking_parts: list[str] = []

    def replace(match: re.Match[str]) -> str:
        thinking = str(match.group(1) or "").strip()
        if thinking:
            thinking_parts.append(thinking)
        return ""

    stripped = re.sub(
        r"(?is)<think(?:ing)?\b[^>]*>(.*?)</think(?:ing)?>",
        replace,
        str(text or ""),
    )
    return stripped, thinking_parts


def _looks_like_raw_tool_result_payload(content: str) -> bool:
    try:
        payload = json.loads(str(content or "").strip())
    except Exception:
        return False
    if not isinstance(payload, dict):
        return False
    keys = set(payload)
    if {"status", "tool"} <= keys and str(payload.get("status") or "").startswith("tool_"):
        return True
    if {"content", "path"} <= keys and ({"sha256", "size"} & keys):
        return True
    if {"entries", "path"} <= keys:
        return True
    if {"matches", "query"} <= keys:
        return True
    return False


def _raw_tool_result_payload_tool_name(content: str) -> str:
    try:
        payload = json.loads(str(content or "").strip())
    except Exception:
        return "tool"
    if not isinstance(payload, dict):
        return "tool"
    tool_name = str(payload.get("tool") or "").strip()
    if tool_name:
        return tool_name
    keys = set(payload)
    if {"content", "path"} <= keys and ({"sha256", "size"} & keys):
        return "read_file"
    if {"entries", "path"} <= keys:
        return "list_files"
    if {"matches", "query"} <= keys:
        return "search_text"
    return "tool"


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


def _addressed_agent_reason(
    message: dict[str, object],
    *,
    agent: ConnectorAgentRecord | ConnectorAgentSeed,
) -> str:
    content = str(message.get("content_markdown") or "").strip()
    if not content:
        return ""
    addressed_names = _extract_addressed_agent_names(content)
    if not addressed_names:
        return ""
    normalized_names = {_normalize_address_name(item) for item in addressed_names}
    if "all" in normalized_names:
        return "directly addressed to @all"
    if not normalized_names & _addressable_agent_names(agent):
        return ""
    label = agent.display_name.strip() or agent.login_name.strip() or "agent"
    return f"directly addressed to {label}"


def _message_has_explicit_agent_address(message: dict[str, object]) -> bool:
    content = str(message.get("content_markdown") or "").strip()
    return bool(content and _extract_addressed_agent_names(content))


def _extract_addressed_agent_names(content: str) -> list[str]:
    text = str(content or "")
    position = len(text) - len(text.lstrip())
    names: list[str] = []
    while position < len(text) and text[position] == "@":
        match = re.match(r"@([A-Za-z0-9][A-Za-z0-9_.-]{0,80})\b", text[position:])
        if match is None:
            break
        end = position + match.end()
        next_char = text[end : end + 1]
        if next_char and not next_char.isspace() and next_char not in {",", ":", ";"}:
            return names
        names.append(match.group(1))
        position = end
        while position < len(text) and text[position] in {",", ":", ";"}:
            position += 1
        while position < len(text) and text[position].isspace():
            position += 1
    return names


def _addressable_agent_names(agent: ConnectorAgentRecord | ConnectorAgentSeed) -> set[str]:
    names = {
        _normalize_address_name(agent.login_name),
        _normalize_address_name(agent.display_name),
    }
    if getattr(agent, "connector_admin", False):
        names.add("admin")
    names.discard("")
    return names


def _normalize_address_name(value: object) -> str:
    normalized = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().casefold())
    return normalized.strip("-")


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


def _merge_mappings(*mappings: dict[str, object]) -> dict[str, object]:
    merged: dict[str, object] = {}
    for mapping in mappings:
        if mapping:
            merged.update(mapping)
    return merged


def _first_present(mapping: dict[str, object], keys: tuple[str, ...], default: object = None) -> object:
    for key in keys:
        if key in mapping:
            return mapping.get(key)
    return default


def _infer_model_provider_from_payloads(
    *,
    openai: dict[str, object],
    ollama: dict[str, object],
    external: dict[str, object],
    llm_run: dict[str, object],
    vllm: dict[str, object],
    claude: dict[str, object],
) -> ProviderKind | None:
    for provider_name, provider_payload in (
        ("openai", openai),
        ("external", external),
        ("llm_run", llm_run),
        ("vllm", vllm),
        ("claude", claude),
        ("ollama", ollama),
    ):
        if provider_payload:
            return provider_name
    return None


def _parse_enabled_model_providers(
    raw_values: object,
    enabled_payload: dict[str, object],
    *,
    default_provider_name: ProviderKind,
    explicit_enabled_section: bool,
) -> tuple[ProviderKind, ...]:
    if explicit_enabled_section:
        enabled: list[ProviderKind] = []
        for provider_name in ("openai", "ollama", "external", "llm_run", "vllm", "claude"):
            key = "llm-run" if provider_name == "llm_run" and "llm-run" in enabled_payload else provider_name
            if _as_bool(enabled_payload.get(key), default=provider_name == default_provider_name):
                enabled.append(provider_name)
        return _normalize_enabled_model_providers(enabled, default_provider_name=default_provider_name)
    return _normalize_enabled_model_providers(raw_values, default_provider_name=default_provider_name)


def _as_provider_json_text(value: object, *, default: str = "") -> str:
    if value is None:
        return str(default or "")
    if isinstance(value, dict):
        return json.dumps(value, separators=(",", ":"), sort_keys=True)
    return _as_text(value, str(default or ""))


def _json_mapping_from_text(value: object, *, field_name: str) -> dict[str, object]:
    text = str(value or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{field_name} must decode to a JSON object.")
    return dict(payload)


def _parse_llm_run_backend_settings(
    payload: dict[str, object],
    *,
    default_base_url: str,
    default_api_key: str,
    default_request_timeout_seconds: float,
    default_max_tool_rounds: int,
) -> tuple[LLMRunBackendSettings, ...]:
    raw_backends = payload.get("backends") or payload.get("servers") or payload.get("endpoints")
    if isinstance(raw_backends, dict):
        raw_items: list[tuple[str, object]] = [(str(key), value) for key, value in raw_backends.items()]
    elif isinstance(raw_backends, list):
        raw_items = [(str(index + 1), value) for index, value in enumerate(raw_backends)]
    else:
        raw_items = []
    backends: list[LLMRunBackendSettings] = []
    for index, (fallback_name, item) in enumerate(raw_items):
        if isinstance(item, str):
            item_payload: dict[str, object] = {"base_url": item, "name": fallback_name}
        else:
            item_payload = _as_mapping(item)
            if "name" not in item_payload and not str(fallback_name).isdigit():
                item_payload["name"] = fallback_name
        base_url = _as_text(item_payload.get("base_url") or item_payload.get("url"), default_base_url)
        if not base_url:
            continue
        backends.append(
            LLMRunBackendSettings(
                name=_as_text(item_payload.get("name") or item_payload.get("id"), f"llm_run_{index + 1}"),
                base_url=base_url,
                api_key=_as_text(item_payload.get("api_key"), default_api_key),
                request_timeout_seconds=max(
                    1.0,
                    _as_float(item_payload.get("request_timeout_seconds"), default_request_timeout_seconds),
                ),
                max_tool_rounds=max(
                    1,
                    _as_int(item_payload.get("max_tool_rounds"), default_max_tool_rounds),
                ),
            )
        )
    return tuple(backends)


def _parse_vllm_backend_settings(
    payload: dict[str, object],
    *,
    default_base_url: str,
    default_api_key: str,
    default_request_timeout_seconds: float,
    default_max_tool_rounds: int,
    default_tool_format: str,
    default_extra_body_json: str,
) -> tuple[VLLMBackendSettings, ...]:
    raw_backends = payload.get("backends") or payload.get("servers") or payload.get("endpoints")
    if isinstance(raw_backends, dict):
        raw_items: list[tuple[str, object]] = [(str(key), value) for key, value in raw_backends.items()]
    elif isinstance(raw_backends, list):
        raw_items = [(str(index + 1), value) for index, value in enumerate(raw_backends)]
    else:
        raw_items = []
    backends: list[VLLMBackendSettings] = []
    for index, (fallback_name, item) in enumerate(raw_items):
        if isinstance(item, str):
            item_payload: dict[str, object] = {"base_url": item, "name": fallback_name}
        else:
            item_payload = _as_mapping(item)
            if "name" not in item_payload and not str(fallback_name).isdigit():
                item_payload["name"] = fallback_name
        base_url = _as_text(item_payload.get("base_url") or item_payload.get("url"), default_base_url)
        if not base_url:
            continue
        extra_body_source = (
            item_payload.get("extra_body_json") if "extra_body_json" in item_payload else item_payload.get("extra_body")
        )
        backends.append(
            VLLMBackendSettings(
                name=_as_text(item_payload.get("name") or item_payload.get("id"), f"vllm_{index + 1}"),
                base_url=base_url,
                api_key=_as_text(item_payload.get("api_key"), default_api_key),
                request_timeout_seconds=max(
                    1.0,
                    _as_float(item_payload.get("request_timeout_seconds"), default_request_timeout_seconds),
                ),
                max_tool_rounds=max(
                    1,
                    _as_int(item_payload.get("max_tool_rounds"), default_max_tool_rounds),
                ),
                tool_format=_as_text(item_payload.get("tool_format"), default_tool_format),
                extra_body_json=_as_provider_json_text(extra_body_source, default=default_extra_body_json),
            )
        )
    return tuple(backends)


def _connector_model_settings(
    config: AgentConnectorConfig,
) -> (
    OpenAIConnectorSettings
    | OllamaConnectorSettings
    | ExternalConnectorSettings
    | LLMRunConnectorSettings
    | VLLMConnectorSettings
    | ClaudeConnectorSettings
):
    provider_name = _normalize_model_provider(config.model_provider)
    if provider_name == "openai":
        return config.openai
    if provider_name == "external":
        return config.external
    if provider_name == "llm_run":
        return config.llm_run
    if provider_name == "vllm":
        return config.vllm
    if provider_name == "claude":
        return config.claude
    return config.ollama


def build_agent_connector_model_client(
    config: AgentConnectorConfig,
) -> AgentConnectorModelClient:
    return ProviderChatClient(
        _provider_config_from_connector_config(config),
        openai_api_key=config.openai.api_key,
        debug=config.debug,
    )


def _agent_temperature(
    agent: ConnectorAgentRecord,
    settings: (
        OpenAIConnectorSettings
        | OllamaConnectorSettings
        | ExternalConnectorSettings
        | LLMRunConnectorSettings
        | VLLMConnectorSettings
        | ClaudeConnectorSettings
    ),
) -> float | None:
    return agent.temperature if agent.temperature is not None else settings.temperature


def _provider_config_from_connector_config(config: AgentConnectorConfig) -> ProviderConfig:
    provider_name = _normalize_model_provider(config.model_provider)
    enabled = _normalize_enabled_model_providers(config.enabled_model_providers, default_provider_name=provider_name)
    return ProviderConfig(
        provider=provider_name,
        enabled_providers=enabled,
        ollama_base_url=config.ollama.base_url,
        ollama_api_key=config.ollama.api_key.strip() or None,
        ollama_request_timeout_seconds=max(1.0, float(config.ollama.request_timeout_seconds)),
        ollama_stream_idle_timeout_seconds=max(1.0, float(config.ollama.stream_idle_timeout_seconds)),
        ollama_max_tool_rounds=max(1, int(config.ollama.max_tool_rounds)),
        external_base_url=config.external.base_url,
        external_api_key=config.external.api_key.strip() or None,
        external_request_timeout_seconds=max(1.0, float(config.external.request_timeout_seconds)),
        external_max_tool_rounds=max(1, int(config.external.max_tool_rounds)),
        external_tool_format=str(config.external.tool_format or "auto").strip() or "auto",
        llm_run_base_url=config.llm_run.base_url,
        llm_run_api_key=config.llm_run.api_key.strip() or None,
        llm_run_request_timeout_seconds=max(1.0, float(config.llm_run.request_timeout_seconds)),
        llm_run_max_tool_rounds=max(1, int(config.llm_run.max_tool_rounds)),
        llm_run_backends=tuple(
            LLMRunProviderConfig(
                base_url=backend.base_url,
                api_key=backend.api_key.strip() or None,
                request_timeout_seconds=max(1.0, float(backend.request_timeout_seconds)),
                max_tool_rounds=max(1, int(backend.max_tool_rounds)),
                name=backend.name,
            )
            for backend in config.llm_run.backends
        ),
        vllm_base_url=config.vllm.base_url,
        vllm_api_key=config.vllm.api_key.strip() or None,
        vllm_request_timeout_seconds=max(1.0, float(config.vllm.request_timeout_seconds)),
        vllm_max_tool_rounds=max(1, int(config.vllm.max_tool_rounds)),
        vllm_tool_format=str(config.vllm.tool_format or "auto").strip() or "auto",
        vllm_extra_body_json=str(config.vllm.extra_body_json or "").strip(),
        vllm_backends=tuple(
            VLLMProviderConfig(
                base_url=backend.base_url,
                api_key=backend.api_key.strip() or None,
                request_timeout_seconds=max(1.0, float(backend.request_timeout_seconds)),
                max_tool_rounds=max(1, int(backend.max_tool_rounds)),
                tool_format=str(backend.tool_format or "auto").strip() or "auto",
                extra_body=_json_mapping_from_text(backend.extra_body_json, field_name="vllm backend extra_body_json"),
                name=backend.name,
            )
            for backend in config.vllm.backends
        ),
        claude_api_key=config.claude.api_key.strip() or None,
        claude_request_timeout_seconds=max(1.0, float(config.claude.request_timeout_seconds)),
        claude_max_tool_rounds=max(1, int(config.claude.max_tool_rounds)),
        claude_max_tokens=max(1024, int(config.claude.max_tokens)),
    )


def _provider_request_timeout(provider_config: ProviderConfig) -> float:
    provider_name = _normalize_model_provider(provider_config.provider)
    if provider_name == "ollama":
        return max(1.0, float(provider_config.ollama_request_timeout_seconds))
    if provider_name == "external":
        return max(1.0, float(provider_config.external_request_timeout_seconds))
    if provider_name == "llm_run":
        return max(1.0, float(provider_config.llm_run_request_timeout_seconds))
    if provider_name == "vllm":
        return max(1.0, float(provider_config.vllm_request_timeout_seconds))
    if provider_name == "claude":
        return max(1.0, float(provider_config.claude_request_timeout_seconds))
    return 600.0


def _latest_user_text(messages: list[dict[str, str]]) -> str:
    for message in reversed(messages):
        if str(message.get("role") or "").strip().lower() == "user":
            return str(message.get("content") or "")
    return str(messages[-1].get("content") or "") if messages else ""


def _prefer_longer_text(current_text: str, candidate_text: str) -> str:
    current = current_text or ""
    candidate = candidate_text or ""
    return candidate if len(candidate) >= len(current) else current


def _normalize_model_provider(value: object) -> ProviderKind:
    normalized = str(value or "").strip().lower().replace("-", "_")
    return normalized if normalized in {"openai", "ollama", "external", "llm_run", "vllm", "claude"} else "ollama"


def _normalize_enabled_model_providers(
    values: object,
    *,
    default_provider_name: ProviderKind,
) -> tuple[ProviderKind, ...]:
    if isinstance(values, str):
        raw_values: list[object] = [part.strip() for part in values.replace(";", ",").split(",")]
    elif isinstance(values, (list, tuple, set)):
        raw_values = list(values)
    else:
        raw_values = []
    ordered: list[ProviderKind] = []
    for item in raw_values:
        normalized = _normalize_model_provider(item)
        if normalized not in ordered:
            ordered.append(normalized)
    if default_provider_name not in ordered:
        ordered.insert(0, default_provider_name)
    return tuple(ordered or [default_provider_name])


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


def _normalize_agent_reasoning_effort(value: object) -> str:
    text = str(value or "").strip().lower()
    if text in {"", "default", "inherit", "unset"}:
        return ""
    if text in REASONING_EFFORT_OPTIONS:
        return text
    return ""


def _agent_reasoning_effort(agent: ConnectorAgentRecord | ConnectorAgentSeed) -> str | None:
    value = _normalize_agent_reasoning_effort(getattr(agent, "reasoning_effort", ""))
    if value in {"", "none"}:
        return None
    return value


def _reasoning_effort_input_is_valid(value: object) -> bool:
    text = str(value or "").strip().lower()
    return text in {"", "default", "inherit", "unset"} or text in REASONING_EFFORT_OPTIONS


def _as_gpu_affinity(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if lowered in {"none", "null", "auto", "default"}:
        return ""
    if lowered.isdigit():
        return f"cuda:{lowered}"
    if lowered.startswith("gpu") and lowered.removeprefix("gpu").isdigit():
        return f"cuda:{lowered.removeprefix('gpu')}"
    if lowered.startswith("cuda") and lowered.removeprefix("cuda").isdigit():
        return f"cuda:{lowered.removeprefix('cuda')}"
    return text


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
    if normalized in {"create", "create_agent", "add_agent", "new_agent", "copy_agent", "clone_agent", "duplicate_agent"}:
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
    return "none"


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


def _parse_extra_tools(
    value: object,
    *,
    context: str = "extra_tools",
    strict: bool = True,
) -> tuple[dict[str, object], ...]:
    if value is None:
        return ()
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return ()
        try:
            value = json.loads(text)
        except Exception:
            if strict:
                raise RuntimeError(f"{context} must be a JSON array of tool objects.")
            return ()
    if not isinstance(value, (list, tuple)):
        if strict:
            raise RuntimeError(f"{context} must be an array of tool objects.")
        return ()
    tools: list[dict[str, object]] = []
    seen: set[str] = set()
    for index, raw_tool in enumerate(value, start=1):
        tool = _provider_tool_from_payload(raw_tool)
        if tool is None:
            if strict:
                raise RuntimeError(f"{context}[{index}] needs a non-empty name.")
            continue
        if tool.name in seen:
            continue
        seen.add(tool.name)
        tools.append(
            {
                "name": tool.name,
                "description": tool.description,
                "parameters_json_schema": tool.parameters_json_schema,
            }
        )
    return tuple(tools)


def _json_extra_tools(values: tuple[dict[str, object], ...] | list[dict[str, object]]) -> str:
    return json.dumps(
        list(_parse_extra_tools(list(values))),
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )


def _parse_extra_tools_json(value: object) -> tuple[dict[str, object], ...]:
    try:
        parsed = json.loads(str(value or "[]"))
    except Exception:
        parsed = []
    return _parse_extra_tools(parsed, strict=False)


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


def _debug_dump(label: str, payload: object) -> None:
    try:
        body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    except Exception:
        body = repr(payload)
    print(f"[agent-connector:debug] {label}:\n{body}", flush=True)


def _should_debug_backend_method(method: str) -> bool:
    return str(method or "").strip() not in {
        "agent.heartbeat",
        "agent_connector.heartbeat",
        "tool.get_request",
    }


def _configure_line_buffered_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(line_buffering=True, write_through=True)
        except Exception:
            pass


def _backend_request(
    connection: ExecutorJSONConnection,
    method: str,
    params: dict[str, object],
    *,
    timeout: float,
    debug: bool = False,
) -> dict[str, object]:
    debug_backend_method = debug and _should_debug_backend_method(method)
    if debug_backend_method:
        _debug_dump(f"backend.request.{method}", {"method": method, "params": params})
    response = connection.request(method, params, timeout=timeout)
    if debug_backend_method:
        _debug_dump(f"backend.response.{method}", response)
    return response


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
            str(args.gpu_affinity or "").strip(),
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
        gpu_affinity=_as_gpu_affinity(args.gpu_affinity),
    )


def main(argv: list[str] | None = None) -> int:
    _configure_line_buffered_stdio()
    parser = argparse.ArgumentParser(description="Run out-of-process role=agent connectors.")
    parser.add_argument("--config", type=Path, default=None, help="YAML config path for the agent connector")
    parser.add_argument("--db", "--database", dest="database_path", type=Path, default=None, help="Connector SQLite DB")
    parser.add_argument("--host", default=None, help="Backend host override")
    parser.add_argument("--port", type=int, default=None, help="Backend port override")
    parser.add_argument(
        "--llm-provider",
        choices=("openai", "ollama", "external", "llm_run", "llm-run", "vllm", "claude"),
        default=None,
        help="Model provider for connector agents",
    )
    parser.add_argument("--openai-api-key", default=None, help="Optional OpenAI API key for connector agents")
    parser.add_argument("--ollama-base-url", default=None, help="Ollama base URL override")
    parser.add_argument("--external-base-url", default=None, help="External provider base URL override")
    parser.add_argument("--external-api-key", default=None, help="Optional external provider bearer token")
    parser.add_argument("--llm-run-base-url", default=None, help="llm-run base URL override")
    parser.add_argument("--llm-run-api-key", default=None, help="Optional llm-run bearer token")
    parser.add_argument("--vllm-base-url", default=None, help="vLLM OpenAI-compatible base URL override")
    parser.add_argument("--vllm-api-key", default=None, help="Optional vLLM bearer token")
    parser.add_argument("--claude-api-key", default=None, help="Optional Anthropic API key for Claude")
    parser.add_argument("--connector-login", default="", help="Backend role=agent_connector login")
    parser.add_argument("--connector-password", default="", help="Password for --connector-login")
    parser.add_argument(
        "--connector-password-env",
        default="",
        help="Environment variable containing the password for --connector-login",
    )
    parser.add_argument("--connector-name", default="", help="Connector display name shown to the backend")
    parser.add_argument("--verbose", action="store_true", help="Print connector events and decisions")
    parser.add_argument("--debug", action="store_true", help="Dump full backend and model-provider request/response JSON")
    parser.add_argument("--login", default="", help="Seed/filter a single role=agent login")
    parser.add_argument("--password", default="", help="Password for --login when seeding from CLI")
    parser.add_argument("--password-env", default="", help="Environment variable containing the password for --login")
    parser.add_argument("--name", default="", help="Display name for --login when seeding from CLI")
    parser.add_argument("--model", default="", help="Model for --login when seeding from CLI")
    parser.add_argument("--instructions", default="", help="Instructions for --login when seeding from CLI")
    parser.add_argument("--temperature", default="", help="Temperature for --login when seeding from CLI")
    parser.add_argument("--gpu-affinity", default="", help="GPU/device affinity for --login when using llm-run")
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
    if args.llm_provider:
        config.model_provider = _normalize_model_provider(args.llm_provider)
        config.enabled_model_providers = _normalize_enabled_model_providers(
            config.enabled_model_providers,
            default_provider_name=config.model_provider,
        )
    if args.openai_api_key is not None:
        config.openai.api_key = str(args.openai_api_key or "")
    if args.ollama_base_url:
        config.ollama.base_url = str(args.ollama_base_url)
        if not args.llm_provider:
            config.model_provider = "ollama"
            config.enabled_model_providers = _normalize_enabled_model_providers(
                config.enabled_model_providers,
                default_provider_name=config.model_provider,
            )
    if args.external_base_url:
        config.external.base_url = str(args.external_base_url)
        if not args.llm_provider:
            config.model_provider = "external"
            config.enabled_model_providers = _normalize_enabled_model_providers(
                config.enabled_model_providers,
                default_provider_name=config.model_provider,
            )
    if args.external_api_key is not None:
        config.external.api_key = str(args.external_api_key or "")
    if args.llm_run_base_url:
        config.llm_run.base_url = str(args.llm_run_base_url)
        config.llm_run.backends = ()
        if not args.llm_provider:
            config.model_provider = "llm_run"
            config.enabled_model_providers = _normalize_enabled_model_providers(
                config.enabled_model_providers,
                default_provider_name=config.model_provider,
            )
    if args.llm_run_api_key is not None:
        config.llm_run.api_key = str(args.llm_run_api_key or "")
    if args.vllm_base_url:
        config.vllm.base_url = str(args.vllm_base_url)
        if not args.llm_provider:
            config.model_provider = "vllm"
            config.enabled_model_providers = _normalize_enabled_model_providers(
                config.enabled_model_providers,
                default_provider_name=config.model_provider,
            )
    if args.vllm_api_key is not None:
        config.vllm.api_key = str(args.vllm_api_key or "")
    if args.claude_api_key is not None:
        config.claude.api_key = str(args.claude_api_key or "")
    if args.connector_login:
        config.identity = ConnectorIdentitySettings(
            login_name=str(args.connector_login).strip(),
            display_name=str(args.connector_name or "").strip(),
            password=str(args.connector_password or ""),
            password_env=str(args.connector_password_env or ""),
        )
    if args.verbose:
        config.verbose = True
    if args.debug:
        config.debug = True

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
    model_client = build_agent_connector_model_client(config)
    runtime = AgentConnectorRuntime(
        config=config,
        store=store,
        ollama=model_client,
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
            agent_login_names_provider=runtime.agent_heartbeat_login_names,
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
                _backend_request(
                    connector_connection,
                    "agent_connector.unregister",
                    {},
                    timeout=5.0,
                    debug=config.debug,
                )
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
