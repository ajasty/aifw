from __future__ import annotations

from dataclasses import dataclass
import os

from .base import LLMProvider, ProviderKind
from .external_provider import DEFAULT_EXTERNAL_BASE_URL, ExternalProvider, ExternalProviderConfig
from .ollama_provider import DEFAULT_OLLAMA_BASE_URL, OllamaProvider, OllamaProviderConfig
from .openai_provider import OpenAIProvider
from .routing_provider import RoutingProvider


@dataclass(slots=True, frozen=True)
class ProviderConfig:
    provider: ProviderKind = "openai"
    enabled_providers: tuple[ProviderKind, ...] = ("openai",)
    ollama_base_url: str = DEFAULT_OLLAMA_BASE_URL
    ollama_api_key: str | None = None
    ollama_max_tool_rounds: int = 6
    external_base_url: str = DEFAULT_EXTERNAL_BASE_URL
    external_api_key: str | None = None
    external_request_timeout_seconds: float = 600.0
    external_max_tool_rounds: int = 6
    external_tool_format: str = "auto"


def build_provider(config: ProviderConfig | None = None) -> LLMProvider:
    resolved = config or ProviderConfig()
    enabled_provider_names = _normalize_enabled_provider_names(
        default_provider_name=resolved.provider,
        configured=resolved.enabled_providers,
    )
    providers: dict[ProviderKind, LLMProvider] = {}
    for provider_name in enabled_provider_names:
        providers[provider_name] = _build_single_provider(provider_name, resolved)
    if len(providers) == 1:
        return next(iter(providers.values()))
    return RoutingProvider(default_provider_name=resolved.provider, providers=providers)


def _build_single_provider(provider_name: ProviderKind, resolved: ProviderConfig) -> LLMProvider:
    if provider_name == "ollama":
        return OllamaProvider(
            OllamaProviderConfig(
                base_url=resolved.ollama_base_url,
                api_key=(resolved.ollama_api_key or os.environ.get("OLLAMA_API_KEY", "")).strip() or None,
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
    return OpenAIProvider()


def _normalize_enabled_provider_names(
    *,
    default_provider_name: ProviderKind,
    configured: tuple[ProviderKind, ...],
) -> tuple[ProviderKind, ...]:
    ordered: list[ProviderKind] = []
    for provider_name in configured:
        normalized = str(provider_name or "").strip().lower()
        if normalized in {"openai", "ollama", "external"} and normalized not in ordered:
            ordered.append(normalized)
    if default_provider_name not in ordered:
        ordered.insert(0, default_provider_name)
    if not ordered:
        ordered.append(default_provider_name)
    return tuple(ordered)
