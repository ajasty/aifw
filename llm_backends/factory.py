from __future__ import annotations

from dataclasses import dataclass
import json
import os

from .claude_provider import (
    DEFAULT_CLAUDE_MAX_TOKENS,
    DEFAULT_CLAUDE_MAX_TOOL_ROUNDS,
    DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS,
    ClaudeProvider,
    ClaudeProviderConfig,
)
from .base import LLMProvider, ProviderKind
from .external_provider import DEFAULT_EXTERNAL_BASE_URL, ExternalProvider, ExternalProviderConfig
from .llm_run_provider import DEFAULT_LLM_RUN_BASE_URL, LLMRunPoolProvider, LLMRunProvider, LLMRunProviderConfig
from .ollama_provider import DEFAULT_OLLAMA_BASE_URL, OllamaProvider, OllamaProviderConfig
from .openai_provider import OpenAIProvider
from .routing_provider import RoutingProvider
from .vllm_provider import DEFAULT_VLLM_BASE_URL, VLLMPoolProvider, VLLMProvider, VLLMProviderConfig


@dataclass(slots=True, frozen=True)
class ProviderConfig:
    provider: ProviderKind = "openai"
    enabled_providers: tuple[ProviderKind, ...] = ("openai",)
    ollama_base_url: str = DEFAULT_OLLAMA_BASE_URL
    ollama_api_key: str | None = None
    ollama_request_timeout_seconds: float = 600.0
    ollama_stream_idle_timeout_seconds: float = 120.0
    ollama_max_tool_rounds: int = 6
    external_base_url: str = DEFAULT_EXTERNAL_BASE_URL
    external_api_key: str | None = None
    external_request_timeout_seconds: float = 600.0
    external_max_tool_rounds: int = 6
    external_tool_format: str = "auto"
    llm_run_base_url: str = DEFAULT_LLM_RUN_BASE_URL
    llm_run_api_key: str | None = None
    llm_run_request_timeout_seconds: float = 600.0
    llm_run_max_tool_rounds: int = 6
    llm_run_backends: tuple[LLMRunProviderConfig, ...] = ()
    vllm_base_url: str = DEFAULT_VLLM_BASE_URL
    vllm_api_key: str | None = None
    vllm_request_timeout_seconds: float = 600.0
    vllm_max_tool_rounds: int = 6
    vllm_tool_format: str = "auto"
    vllm_extra_body_json: str = ""
    vllm_backends: tuple[VLLMProviderConfig, ...] = ()
    claude_api_key: str | None = None
    claude_request_timeout_seconds: float = DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS
    claude_max_tool_rounds: int = DEFAULT_CLAUDE_MAX_TOOL_ROUNDS
    claude_max_tokens: int = DEFAULT_CLAUDE_MAX_TOKENS


def build_provider(config: ProviderConfig | None = None) -> LLMProvider:
    resolved = config or ProviderConfig()
    default_provider_name = _normalize_provider_name(resolved.provider)
    enabled_provider_names = _normalize_enabled_provider_names(
        default_provider_name=default_provider_name,
        configured=resolved.enabled_providers,
    )
    providers: dict[ProviderKind, LLMProvider] = {}
    for provider_name in enabled_provider_names:
        providers[provider_name] = _build_single_provider(provider_name, resolved)
    if len(providers) == 1:
        return next(iter(providers.values()))
    return RoutingProvider(default_provider_name=default_provider_name, providers=providers)


def _build_single_provider(provider_name: ProviderKind, resolved: ProviderConfig) -> LLMProvider:
    if provider_name == "ollama":
        return OllamaProvider(
            OllamaProviderConfig(
                base_url=resolved.ollama_base_url,
                api_key=(resolved.ollama_api_key or os.environ.get("OLLAMA_API_KEY", "")).strip() or None,
                request_timeout_seconds=max(1.0, float(resolved.ollama_request_timeout_seconds)),
                stream_idle_timeout_seconds=max(1.0, float(resolved.ollama_stream_idle_timeout_seconds)),
                max_tool_rounds=max(1, int(resolved.ollama_max_tool_rounds)),
            )
        )
    if provider_name == "external":
        env_external_base_url = os.environ.get("EXTERNAL_PROVIDER_BASE_URL", "").strip()
        resolved_external_base_url = str(resolved.external_base_url or "").strip()
        if env_external_base_url and (
            not resolved_external_base_url or resolved_external_base_url == DEFAULT_EXTERNAL_BASE_URL
        ):
            resolved_external_base_url = env_external_base_url
        return ExternalProvider(
            ExternalProviderConfig(
                base_url=resolved_external_base_url or DEFAULT_EXTERNAL_BASE_URL,
                api_key=(
                    resolved.external_api_key
                    or os.environ.get("EXTERNAL_PROVIDER_API_KEY", "")
                ).strip()
                or None,
                request_timeout_seconds=max(1.0, float(resolved.external_request_timeout_seconds)),
                max_tool_rounds=max(1, int(resolved.external_max_tool_rounds)),
                tool_format=str(resolved.external_tool_format or "auto").strip() or "auto",
            )
        )
    if provider_name == "llm_run":
        llm_run_backends = _llm_run_backend_configs(resolved)
        if len(llm_run_backends) > 1:
            return LLMRunPoolProvider(llm_run_backends)
        return LLMRunProvider(llm_run_backends[0])
    if provider_name == "vllm":
        vllm_backends = _vllm_backend_configs(resolved)
        if len(vllm_backends) > 1:
            return VLLMPoolProvider(vllm_backends)
        return VLLMProvider(vllm_backends[0])
    if provider_name == "claude":
        return ClaudeProvider(
            ClaudeProviderConfig(
                api_key=(resolved.claude_api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip() or None,
                request_timeout_seconds=max(1.0, float(resolved.claude_request_timeout_seconds)),
                max_tool_rounds=max(1, int(resolved.claude_max_tool_rounds)),
                max_tokens=max(1024, int(resolved.claude_max_tokens)),
            )
        )
    return OpenAIProvider()


def _normalize_enabled_provider_names(
    *,
    default_provider_name: ProviderKind,
    configured: tuple[ProviderKind, ...],
) -> tuple[ProviderKind, ...]:
    ordered: list[ProviderKind] = []
    for provider_name in configured:
        normalized = _normalize_provider_name(provider_name)
        if normalized in _KNOWN_PROVIDER_NAMES and normalized not in ordered:
            ordered.append(normalized)
    if default_provider_name not in ordered:
        ordered.insert(0, default_provider_name)
    if not ordered:
        ordered.append(default_provider_name)
    return tuple(ordered)


_KNOWN_PROVIDER_NAMES: tuple[ProviderKind, ...] = ("openai", "ollama", "external", "llm_run", "vllm", "claude")


def _normalize_provider_name(value: object) -> ProviderKind:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in _KNOWN_PROVIDER_NAMES:
        return normalized
    return "openai"


def _llm_run_backend_configs(resolved: ProviderConfig) -> tuple[LLMRunProviderConfig, ...]:
    if resolved.llm_run_backends:
        configs: list[LLMRunProviderConfig] = []
        for index, config in enumerate(resolved.llm_run_backends):
            configs.append(
                LLMRunProviderConfig(
                    base_url=str(config.base_url or DEFAULT_LLM_RUN_BASE_URL).strip() or DEFAULT_LLM_RUN_BASE_URL,
                    api_key=(config.api_key or "").strip() or None,
                    request_timeout_seconds=max(1.0, float(config.request_timeout_seconds)),
                    max_tool_rounds=max(1, int(config.max_tool_rounds)),
                    name=str(config.name or f"llm_run_{index + 1}").strip(),
                )
            )
        return tuple(configs)

    env_llm_run_base_url = os.environ.get("LLM_RUN_BASE_URL", "").strip()
    resolved_llm_run_base_url = str(resolved.llm_run_base_url or "").strip()
    if env_llm_run_base_url and (
        not resolved_llm_run_base_url or resolved_llm_run_base_url == DEFAULT_LLM_RUN_BASE_URL
    ):
        resolved_llm_run_base_url = env_llm_run_base_url
    return (
        LLMRunProviderConfig(
            base_url=resolved_llm_run_base_url or DEFAULT_LLM_RUN_BASE_URL,
            api_key=(
                resolved.llm_run_api_key
                or os.environ.get("LLM_RUN_API_KEY", "")
            ).strip()
            or None,
            request_timeout_seconds=max(1.0, float(resolved.llm_run_request_timeout_seconds)),
            max_tool_rounds=max(1, int(resolved.llm_run_max_tool_rounds)),
        ),
    )


def _vllm_backend_configs(resolved: ProviderConfig) -> tuple[VLLMProviderConfig, ...]:
    if resolved.vllm_backends:
        configs: list[VLLMProviderConfig] = []
        for index, config in enumerate(resolved.vllm_backends):
            configs.append(
                VLLMProviderConfig(
                    base_url=str(config.base_url or DEFAULT_VLLM_BASE_URL).strip() or DEFAULT_VLLM_BASE_URL,
                    api_key=(config.api_key or "").strip() or None,
                    request_timeout_seconds=max(1.0, float(config.request_timeout_seconds)),
                    max_tool_rounds=max(1, int(config.max_tool_rounds)),
                    tool_format=str(config.tool_format or "auto").strip() or "auto",
                    extra_body=dict(config.extra_body or {}),
                    name=str(config.name or f"vllm_{index + 1}").strip(),
                )
            )
        return tuple(configs)

    env_vllm_base_url = os.environ.get("VLLM_BASE_URL", "").strip()
    resolved_vllm_base_url = str(resolved.vllm_base_url or "").strip()
    if env_vllm_base_url and (not resolved_vllm_base_url or resolved_vllm_base_url == DEFAULT_VLLM_BASE_URL):
        resolved_vllm_base_url = env_vllm_base_url
    return (
        VLLMProviderConfig(
            base_url=resolved_vllm_base_url or DEFAULT_VLLM_BASE_URL,
            api_key=(resolved.vllm_api_key or os.environ.get("VLLM_API_KEY", "")).strip() or None,
            request_timeout_seconds=max(1.0, float(resolved.vllm_request_timeout_seconds)),
            max_tool_rounds=max(1, int(resolved.vllm_max_tool_rounds)),
            tool_format=str(resolved.vllm_tool_format or "auto").strip() or "auto",
            extra_body=_parse_json_mapping(
                resolved.vllm_extra_body_json,
                field_name="vllm_extra_body_json",
            ),
        ),
    )


def _parse_json_mapping(raw_value: str | None, *, field_name: str) -> dict[str, object]:
    text = str(raw_value or "").strip()
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} must be valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ValueError(f"{field_name} must decode to a JSON object.")
    return dict(payload)
