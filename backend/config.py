from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
from typing import Any

from lib.workspace_paths import default_backend_database_path, default_workspace_base_dir

DEFAULT_CONFIG_FILENAME = "backend-config.yaml"
DEFAULT_BACKEND_HOST = "127.0.0.1"
DEFAULT_BACKEND_PORT = 8765
DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
DEFAULT_EXTERNAL_BASE_URL = "http://127.0.0.1:8080"
DEFAULT_LLM_RUN_BASE_URL = "http://127.0.0.1:9596"
DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS = 600.0
DEFAULT_CLAUDE_MAX_TOOL_ROUNDS = 6
DEFAULT_CLAUDE_MAX_TOKENS = 8192
DEFAULT_AGENT_REGISTRATION_TIMEOUT_SECONDS = 45.0


@dataclass(slots=True)
class ServerSettings:
    host: str = DEFAULT_BACKEND_HOST
    port: int = DEFAULT_BACKEND_PORT


@dataclass(slots=True)
class DatabaseSettings:
    backend: str = "sqlite"
    sqlite_path: Path | None = None
    mysql_host: str = "127.0.0.1"
    mysql_port: int = 3306
    mysql_user: str = ""
    mysql_password: str = ""
    mysql_database: str = ""


@dataclass(slots=True)
class OllamaProviderSettings:
    base_url: str = DEFAULT_OLLAMA_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    stream_idle_timeout_seconds: float = 120.0
    max_tool_rounds: int = 6


@dataclass(slots=True)
class ExternalProviderSettings:
    base_url: str = DEFAULT_EXTERNAL_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = 6
    tool_format: str = "auto"


@dataclass(slots=True)
class LLMRunProviderSettings:
    base_url: str = DEFAULT_LLM_RUN_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = 6


@dataclass(slots=True)
class VLLMProviderSettings:
    base_url: str = DEFAULT_VLLM_BASE_URL
    api_key: str = ""
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = 6
    tool_format: str = "auto"
    extra_body_json: str = ""


@dataclass(slots=True)
class ClaudeProviderSettings:
    api_key: str = ""
    request_timeout_seconds: float = DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS
    max_tool_rounds: int = DEFAULT_CLAUDE_MAX_TOOL_ROUNDS
    max_tokens: int = DEFAULT_CLAUDE_MAX_TOKENS


@dataclass(slots=True)
class EnabledProviderSettings:
    openai: bool = True
    ollama: bool = False
    external: bool = False
    llm_run: bool = False
    vllm: bool = False
    claude: bool = False


@dataclass(slots=True)
class ProviderSettings:
    kind: str = "openai"
    enabled: EnabledProviderSettings = field(default_factory=EnabledProviderSettings)
    ollama: OllamaProviderSettings = field(default_factory=OllamaProviderSettings)
    external: ExternalProviderSettings = field(default_factory=ExternalProviderSettings)
    llm_run: LLMRunProviderSettings = field(default_factory=LLMRunProviderSettings)
    vllm: VLLMProviderSettings = field(default_factory=VLLMProviderSettings)
    claude: ClaudeProviderSettings = field(default_factory=ClaudeProviderSettings)


@dataclass(slots=True)
class LoggingSettings:
    file: Path | None = None


@dataclass(slots=True)
class AuthSettings:
    sqlite_allow_all_logins: bool = False
    no_auth: bool = False
    saved_login_name: str = ""
    saved_password: str = ""


@dataclass(slots=True)
class AgentSettings:
    registration_timeout_seconds: float = DEFAULT_AGENT_REGISTRATION_TIMEOUT_SECONDS


@dataclass(slots=True)
class WorkspaceBackendConfig:
    server: ServerSettings = field(default_factory=ServerSettings)
    database: DatabaseSettings = field(default_factory=DatabaseSettings)
    provider: ProviderSettings = field(default_factory=ProviderSettings)
    auth: AuthSettings = field(default_factory=AuthSettings)
    agents: AgentSettings = field(default_factory=AgentSettings)
    logging: LoggingSettings = field(default_factory=LoggingSettings)


def default_backend_config_path(*, base_dir: Path | None = None) -> Path:
    root = base_dir or default_workspace_base_dir()
    return root / DEFAULT_CONFIG_FILENAME


def load_workspace_backend_config(
    config_path: Path | None = None,
    *,
    default_sqlite_path: Path | None = None,
    create_if_missing: bool = False,
) -> WorkspaceBackendConfig:
    path = config_path or default_backend_config_path()
    fallback_sqlite_path = default_sqlite_path or default_backend_database_path(base_dir=path.parent)
    if create_if_missing:
        ensure_workspace_backend_config(path, default_sqlite_path=fallback_sqlite_path)

    if not path.exists():
        config = WorkspaceBackendConfig()
        config.database.sqlite_path = fallback_sqlite_path
        return config

    payload = _load_yaml_mapping(path)
    config = _config_from_mapping(payload, default_sqlite_path=fallback_sqlite_path)
    if config.database.sqlite_path is None:
        config.database.sqlite_path = fallback_sqlite_path
    return config


def ensure_workspace_backend_config(
    config_path: Path | None = None,
    *,
    default_sqlite_path: Path | None = None,
) -> Path:
    path = config_path or default_backend_config_path()
    if path.exists():
        return path
    sqlite_path = default_sqlite_path or default_backend_database_path(base_dir=path.parent)
    config = WorkspaceBackendConfig()
    config.database.sqlite_path = sqlite_path
    return save_workspace_backend_config(config, config_path=path)


def save_workspace_backend_config(
    config: WorkspaceBackendConfig,
    *,
    config_path: Path | None = None,
) -> Path:
    path = config_path or default_backend_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(workspace_backend_config_to_yaml(config), encoding="utf-8")
    return path


def workspace_backend_config_to_yaml(config: WorkspaceBackendConfig) -> str:
    sqlite_path = config.database.sqlite_path or default_backend_database_path()
    log_path = config.logging.file
    lines = [
        "# Backend runtime configuration for OpenAI Workspace Client",
        "# Edit host, port, database, and provider settings here.",
        "",
        "server:",
        f"  host: {json.dumps(config.server.host)}",
        f"  port: {int(config.server.port)}",
        "",
        "database:",
        f"  backend: {json.dumps(config.database.backend)}",
        f"  sqlite_path: {json.dumps(str(sqlite_path))}",
        "  mysql:",
        f"    host: {json.dumps(config.database.mysql_host)}",
        f"    port: {int(config.database.mysql_port)}",
        f"    user: {json.dumps(config.database.mysql_user)}",
        f"    password: {json.dumps(config.database.mysql_password)}",
        f"    database: {json.dumps(config.database.mysql_database)}",
        "",
        "provider:",
        f"  kind: {json.dumps(config.provider.kind)}",
        "  # Enable more than one provider to allow mixed-provider agents.",
        "  # When multiple providers are enabled, use model names like",
        "  # 'openai:gpt-5', 'ollama:qwen3:8b', 'llm_run:example',",
        "  # 'vllm:meta-llama/Llama-3.1-8B-Instruct', or",
        "  # 'claude:claude-sonnet-4-6' to target a specific backend.",
        "  enabled:",
        f"    openai: {json.dumps(bool(config.provider.enabled.openai))}",
        f"    ollama: {json.dumps(bool(config.provider.enabled.ollama))}",
        f"    external: {json.dumps(bool(config.provider.enabled.external))}",
        f"    llm_run: {json.dumps(bool(config.provider.enabled.llm_run))}",
        f"    vllm: {json.dumps(bool(config.provider.enabled.vllm))}",
        f"    claude: {json.dumps(bool(config.provider.enabled.claude))}",
        "  ollama:",
        f"    base_url: {json.dumps(config.provider.ollama.base_url)}",
        f"    api_key: {json.dumps(config.provider.ollama.api_key)}",
        f"    request_timeout_seconds: {float(config.provider.ollama.request_timeout_seconds)}",
        f"    stream_idle_timeout_seconds: {float(config.provider.ollama.stream_idle_timeout_seconds)}",
        f"    max_tool_rounds: {int(config.provider.ollama.max_tool_rounds)}",
        "  external:",
        f"    base_url: {json.dumps(config.provider.external.base_url)}",
        f"    api_key: {json.dumps(config.provider.external.api_key)}",
        f"    request_timeout_seconds: {float(config.provider.external.request_timeout_seconds)}",
        f"    max_tool_rounds: {int(config.provider.external.max_tool_rounds)}",
        f"    tool_format: {json.dumps(config.provider.external.tool_format)}",
        "  llm_run:",
        f"    base_url: {json.dumps(config.provider.llm_run.base_url)}",
        f"    api_key: {json.dumps(config.provider.llm_run.api_key)}",
        f"    request_timeout_seconds: {float(config.provider.llm_run.request_timeout_seconds)}",
        f"    max_tool_rounds: {int(config.provider.llm_run.max_tool_rounds)}",
        "  vllm:",
        f"    base_url: {json.dumps(config.provider.vllm.base_url)}",
        f"    api_key: {json.dumps(config.provider.vllm.api_key)}",
        f"    request_timeout_seconds: {float(config.provider.vllm.request_timeout_seconds)}",
        f"    max_tool_rounds: {int(config.provider.vllm.max_tool_rounds)}",
        f"    tool_format: {json.dumps(config.provider.vllm.tool_format)}",
        f"    extra_body_json: {json.dumps(config.provider.vllm.extra_body_json)}",
        "  claude:",
        f"    api_key: {json.dumps(config.provider.claude.api_key)}",
        f"    request_timeout_seconds: {float(config.provider.claude.request_timeout_seconds)}",
        f"    max_tool_rounds: {int(config.provider.claude.max_tool_rounds)}",
        f"    max_tokens: {int(config.provider.claude.max_tokens)}",
        "",
        "auth:",
        f"  sqlite_allow_all_logins: {json.dumps(bool(config.auth.sqlite_allow_all_logins))}",
        f"  no_auth: {json.dumps(bool(config.auth.no_auth))}",
        f"  saved_login_name: {json.dumps(config.auth.saved_login_name)}",
        f"  saved_password: {json.dumps(config.auth.saved_password)}",
        "",
        "agents:",
        f"  registration_timeout_seconds: {float(config.agents.registration_timeout_seconds)}",
        "",
        "logging:",
        f"  file: {json.dumps(str(log_path) if log_path is not None else '')}",
        "",
    ]
    return "\n".join(lines)


def _config_from_mapping(payload: dict[str, object], *, default_sqlite_path: Path) -> WorkspaceBackendConfig:
    server_payload = _as_mapping(payload.get("server"))
    database_payload = _as_mapping(payload.get("database")) or _as_mapping(payload.get("db"))
    if not database_payload and _looks_like_database_payload(payload):
        database_payload = _as_mapping(payload)
    mysql_payload = _as_mapping(database_payload.get("mysql"))
    if not mysql_payload and _normalize_database_backend(database_payload.get("backend")) == "mysql":
        mysql_payload = database_payload
    provider_payload = _as_mapping(payload.get("provider"))
    provider_enabled_payload = _as_mapping(provider_payload.get("enabled"))
    ollama_payload = _as_mapping(provider_payload.get("ollama"))
    external_payload = _as_mapping(provider_payload.get("external"))
    llm_run_payload = _as_mapping(provider_payload.get("llm_run")) or _as_mapping(provider_payload.get("llm-run"))
    vllm_payload = _as_mapping(provider_payload.get("vllm"))
    claude_payload = _as_mapping(provider_payload.get("claude"))
    auth_payload = _as_mapping(payload.get("auth"))
    agents_payload = _as_mapping(payload.get("agents")) or _as_mapping(payload.get("agent"))
    logging_payload = _as_mapping(payload.get("logging"))
    provider_kind = _normalize_provider_kind(provider_payload.get("kind"))
    provider_enabled = _provider_enabled_settings(
        provider_enabled_payload,
        default_provider_kind=provider_kind,
        explicit_enabled_section=isinstance(provider_payload.get("enabled"), dict),
    )

    config = WorkspaceBackendConfig(
        server=ServerSettings(
            host=_as_text(server_payload.get("host"), DEFAULT_BACKEND_HOST),
            port=_as_int(server_payload.get("port"), DEFAULT_BACKEND_PORT),
        ),
        database=DatabaseSettings(
            backend=_normalize_database_backend(database_payload.get("backend")),
            sqlite_path=_as_path(database_payload.get("sqlite_path")) or default_sqlite_path,
            mysql_host=_as_text(mysql_payload.get("host"), "127.0.0.1"),
            mysql_port=_as_int(mysql_payload.get("port"), 3306),
            mysql_user=_as_text(mysql_payload.get("user"), ""),
            mysql_password=_as_text(mysql_payload.get("password"), ""),
            mysql_database=_as_text(mysql_payload.get("database"), ""),
        ),
        provider=ProviderSettings(
            kind=provider_kind,
            enabled=provider_enabled,
            ollama=OllamaProviderSettings(
                base_url=_as_text(ollama_payload.get("base_url"), DEFAULT_OLLAMA_BASE_URL),
                api_key=_as_text(ollama_payload.get("api_key"), ""),
                request_timeout_seconds=max(1.0, _as_float(ollama_payload.get("request_timeout_seconds"), 600.0)),
                stream_idle_timeout_seconds=max(
                    1.0,
                    _as_float(ollama_payload.get("stream_idle_timeout_seconds"), 120.0),
                ),
                max_tool_rounds=max(1, _as_int(ollama_payload.get("max_tool_rounds"), 6)),
            ),
            external=ExternalProviderSettings(
                base_url=_as_text(external_payload.get("base_url"), DEFAULT_EXTERNAL_BASE_URL),
                api_key=_as_text(external_payload.get("api_key"), ""),
                request_timeout_seconds=max(1.0, _as_float(external_payload.get("request_timeout_seconds"), 600.0)),
                max_tool_rounds=max(1, _as_int(external_payload.get("max_tool_rounds"), 6)),
                tool_format=_normalize_external_tool_format(external_payload.get("tool_format")),
            ),
            llm_run=LLMRunProviderSettings(
                base_url=_as_text(llm_run_payload.get("base_url"), DEFAULT_LLM_RUN_BASE_URL),
                api_key=_as_text(llm_run_payload.get("api_key"), ""),
                request_timeout_seconds=max(1.0, _as_float(llm_run_payload.get("request_timeout_seconds"), 600.0)),
                max_tool_rounds=max(1, _as_int(llm_run_payload.get("max_tool_rounds"), 6)),
            ),
            vllm=VLLMProviderSettings(
                base_url=_as_text(vllm_payload.get("base_url"), DEFAULT_VLLM_BASE_URL),
                api_key=_as_text(vllm_payload.get("api_key"), ""),
                request_timeout_seconds=max(1.0, _as_float(vllm_payload.get("request_timeout_seconds"), 600.0)),
                max_tool_rounds=max(1, _as_int(vllm_payload.get("max_tool_rounds"), 6)),
                tool_format=_normalize_external_tool_format(vllm_payload.get("tool_format")),
                extra_body_json=_as_text(vllm_payload.get("extra_body_json"), ""),
            ),
            claude=ClaudeProviderSettings(
                api_key=_as_text(claude_payload.get("api_key"), ""),
                request_timeout_seconds=max(
                    1.0,
                    _as_float(
                        claude_payload.get("request_timeout_seconds"),
                        DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS,
                    ),
                ),
                max_tool_rounds=max(
                    1,
                    _as_int(claude_payload.get("max_tool_rounds"), DEFAULT_CLAUDE_MAX_TOOL_ROUNDS),
                ),
                max_tokens=max(1024, _as_int(claude_payload.get("max_tokens"), DEFAULT_CLAUDE_MAX_TOKENS)),
            ),
        ),
        auth=AuthSettings(
            sqlite_allow_all_logins=_as_bool(auth_payload.get("sqlite_allow_all_logins"), default=False),
            no_auth=_as_bool(auth_payload.get("no_auth"), default=False),
            saved_login_name=_as_text(auth_payload.get("saved_login_name"), ""),
            saved_password=_as_text(auth_payload.get("saved_password"), ""),
        ),
        agents=AgentSettings(
            registration_timeout_seconds=max(
                1.0,
                _as_float(
                    agents_payload.get("registration_timeout_seconds")
                    or agents_payload.get("timeout_seconds")
                    or payload.get("agent_registration_timeout_seconds"),
                    DEFAULT_AGENT_REGISTRATION_TIMEOUT_SECONDS,
                ),
            ),
        ),
        logging=LoggingSettings(
            file=_as_path(logging_payload.get("file")),
        ),
    )
    return config


def _load_yaml_mapping(path: Path) -> dict[str, object]:
    text = path.read_text(encoding="utf-8")
    stripped = text.lstrip()
    if stripped.startswith("{"):
        payload = json.loads(text)
        if not isinstance(payload, dict):
            raise RuntimeError(f"Config file {path} must contain a top-level object.")
        return payload

    try:
        import yaml  # type: ignore
    except Exception:
        payload = _parse_simple_yaml_mapping(text)
    else:
        payload = yaml.safe_load(text)  # type: ignore[attr-defined]
    if payload is None:
        return {}
    if not isinstance(payload, dict):
        raise RuntimeError(f"Config file {path} must contain a top-level mapping.")
    return payload


def _parse_simple_yaml_mapping(text: str) -> dict[str, object]:
    root: dict[str, object] = {}
    stack: list[tuple[int, dict[str, object]]] = [(-1, root)]

    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        line = _strip_yaml_comment(raw_line).rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent % 2 != 0:
            raise RuntimeError(f"Unsupported YAML indentation on line {line_number}. Use multiples of two spaces.")
        stripped = line.strip()
        if ":" not in stripped:
            raise RuntimeError(f"Unsupported YAML line {line_number}: expected key: value.")
        key, raw_value = stripped.split(":", 1)
        key = key.strip()
        value_text = raw_value.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]
        if not key:
            raise RuntimeError(f"Unsupported YAML line {line_number}: missing key.")
        if value_text == "":
            child: dict[str, object] = {}
            parent[key] = child
            stack.append((indent, child))
            continue
        parent[key] = _parse_yaml_scalar(value_text)

    return root


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for index, char in enumerate(line):
        if char == "\\" and in_double and not escaped:
            escaped = True
            continue
        if char == "'" and not in_double and not escaped:
            in_single = not in_single
        elif char == '"' and not in_single and not escaped:
            in_double = not in_double
        elif char == "#" and not in_single and not in_double:
            return line[:index]
        escaped = False
    return line


def _parse_yaml_scalar(value: str) -> object:
    normalized = value.strip()
    if normalized in {"null", "Null", "NULL", "~"}:
        return None
    if normalized in {"true", "True", "TRUE"}:
        return True
    if normalized in {"false", "False", "FALSE"}:
        return False
    if (normalized.startswith('"') and normalized.endswith('"')) or (
        normalized.startswith("'") and normalized.endswith("'")
    ):
        quote = normalized[0]
        inner = normalized[1:-1]
        if quote == '"':
            return json.loads(normalized)
        return inner.replace("''", "'")
    try:
        return int(normalized)
    except ValueError:
        pass
    try:
        return float(normalized)
    except ValueError:
        pass
    return normalized


def _as_mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, dict) else {}


def _looks_like_database_payload(value: dict[str, object]) -> bool:
    return any(key in value for key in ("backend", "sqlite_path", "mysql"))


def _as_text(value: object, default: str) -> str:
    if value is None:
        return default
    text = str(value).strip()
    return text if text else default


def _as_int(value: object, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: object, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _as_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if not normalized:
        return default
    return normalized not in {"false", "0", "no", "off"}


def _as_path(value: object) -> Path | None:
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    return Path(text).expanduser()


def _normalize_database_backend(value: object) -> str:
    normalized = str(value or "").strip().lower()
    return normalized if normalized in {"sqlite", "mysql"} else "sqlite"


def _normalize_provider_kind(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    return normalized if normalized in {"openai", "ollama", "external", "llm_run", "vllm", "claude"} else "openai"


def _normalize_external_tool_format(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in {"", "none"}:
        return "auto"
    if normalized == "harmony":
        return "openai_harmony"
    if normalized in {"auto", "native", "openai_harmony", "xml"}:
        return normalized
    return "auto"


def _provider_enabled_settings(
    payload: dict[str, object],
    *,
    default_provider_kind: str,
    explicit_enabled_section: bool,
) -> EnabledProviderSettings:
    if explicit_enabled_section:
        enabled = EnabledProviderSettings(
            openai=_as_bool(payload.get("openai"), default=default_provider_kind == "openai"),
            ollama=_as_bool(payload.get("ollama"), default=default_provider_kind == "ollama"),
            external=_as_bool(payload.get("external"), default=default_provider_kind == "external"),
            llm_run=_as_bool(
                payload.get("llm_run") if "llm_run" in payload else payload.get("llm-run"),
                default=default_provider_kind == "llm_run",
            ),
            vllm=_as_bool(payload.get("vllm"), default=default_provider_kind == "vllm"),
            claude=_as_bool(payload.get("claude"), default=default_provider_kind == "claude"),
        )
    else:
        enabled = EnabledProviderSettings(
            openai=default_provider_kind == "openai",
            ollama=default_provider_kind == "ollama",
            external=default_provider_kind == "external",
            llm_run=default_provider_kind == "llm_run",
            vllm=default_provider_kind == "vllm",
            claude=default_provider_kind == "claude",
        )
    if not any((enabled.openai, enabled.ollama, enabled.external, enabled.llm_run, enabled.vllm, enabled.claude)):
        setattr(enabled, default_provider_kind, True)
    return enabled


__all__ = [
    "DEFAULT_BACKEND_HOST",
    "DEFAULT_BACKEND_PORT",
    "DEFAULT_AGENT_REGISTRATION_TIMEOUT_SECONDS",
    "AgentSettings",
    "WorkspaceBackendConfig",
    "default_backend_config_path",
    "default_backend_database_path",
    "default_workspace_base_dir",
    "ensure_workspace_backend_config",
    "load_workspace_backend_config",
    "save_workspace_backend_config",
    "workspace_backend_config_to_yaml",
]
