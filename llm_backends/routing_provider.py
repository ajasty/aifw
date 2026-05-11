from __future__ import annotations

from dataclasses import dataclass, replace

from .base import LLMProvider, LLMProviderError, ProviderCapabilities, ProviderKind, ProviderResponse, ProviderStreamRequest


_KNOWN_PROVIDER_NAMES: tuple[ProviderKind, ...] = ("openai", "ollama", "external", "llm_run", "vllm", "claude")


@dataclass(slots=True, frozen=True)
class ResolvedProvider:
    provider_name: ProviderKind
    provider: LLMProvider
    model: str
    qualified_model: str
    capabilities: ProviderCapabilities


def split_model_reference(model: str) -> tuple[ProviderKind | None, str]:
    normalized = str(model or "").strip()
    if not normalized:
        return None, ""
    prefix, separator, remainder = normalized.partition(":")
    candidate = prefix.strip().lower().replace("-", "_")
    if separator and candidate in _KNOWN_PROVIDER_NAMES:
        return candidate, remainder.strip()
    return None, normalized


def qualify_model_name(provider_name: ProviderKind, model: str) -> str:
    normalized_model = str(model or "").strip()
    if not normalized_model:
        return ""
    return f"{provider_name}:{normalized_model}"


def resolve_provider_for_model(provider: LLMProvider, model: str) -> ResolvedProvider:
    resolver = getattr(provider, "resolve_provider", None)
    if callable(resolver):
        resolved = resolver(model)
        if isinstance(resolved, ResolvedProvider):
            return resolved
    requested_provider_name, normalized_model = split_model_reference(model)
    capabilities = provider.capabilities()
    provider_name = capabilities.provider_name
    if requested_provider_name is not None and requested_provider_name != provider_name:
        raise LLMProviderError(
            f"Model '{model}' requires provider '{requested_provider_name}', "
            f"but the backend is configured for '{provider_name}'."
        )
    return ResolvedProvider(
        provider_name=provider_name,
        provider=provider,
        model=normalized_model,
        qualified_model=qualify_model_name(provider_name, normalized_model),
        capabilities=capabilities,
    )


def list_enabled_provider_names(provider: LLMProvider) -> list[ProviderKind]:
    getter = getattr(provider, "enabled_provider_names", None)
    if callable(getter):
        names = getter()
        ordered: list[ProviderKind] = []
        for item in names:
            normalized = str(item or "").strip().lower().replace("-", "_")
            if normalized in _KNOWN_PROVIDER_NAMES and normalized not in ordered:
                ordered.append(normalized)
        if ordered:
            return ordered
    return [provider.capabilities().provider_name]


def provider_capabilities_by_name(provider: LLMProvider) -> dict[ProviderKind, ProviderCapabilities]:
    getter = getattr(provider, "provider_capabilities_by_name", None)
    if callable(getter):
        mapping = getter()
        if isinstance(mapping, dict):
            payload: dict[ProviderKind, ProviderCapabilities] = {}
            for key, value in mapping.items():
                normalized = str(key or "").strip().lower().replace("-", "_")
                if normalized in _KNOWN_PROVIDER_NAMES and isinstance(value, ProviderCapabilities):
                    payload[normalized] = value
            if payload:
                return payload
    capabilities = provider.capabilities()
    return {capabilities.provider_name: capabilities}


class RoutingProvider:
    def __init__(self, *, default_provider_name: ProviderKind, providers: dict[ProviderKind, LLMProvider]) -> None:
        normalized_providers: dict[ProviderKind, LLMProvider] = {}
        for key, value in providers.items():
            normalized = str(key or "").strip().lower().replace("-", "_")
            if normalized in _KNOWN_PROVIDER_NAMES:
                normalized_providers[normalized] = value
        if not normalized_providers:
            raise ValueError("RoutingProvider requires at least one enabled provider.")
        if default_provider_name not in normalized_providers:
            raise ValueError(f"Default provider '{default_provider_name}' is not enabled.")
        self._default_provider_name = default_provider_name
        self._providers = normalized_providers

    def capabilities(self) -> ProviderCapabilities:
        return self._providers[self._default_provider_name].capabilities()

    def list_models(self) -> list[str]:
        if len(self._providers) == 1:
            return list(self._providers[self._default_provider_name].list_models())
        ordered: list[str] = []
        for provider_name in self.enabled_provider_names():
            provider = self._providers[provider_name]
            for model in provider.list_models():
                qualified = qualify_model_name(provider_name, model)
                if qualified and qualified not in ordered:
                    ordered.append(qualified)
        return ordered

    def stream_response(self, request: ProviderStreamRequest, *, stop_requested=None):
        resolved = self.resolve_provider(request.model)
        delegated_request = replace(request, model=resolved.model)
        yield from resolved.provider.stream_response(delegated_request, stop_requested=stop_requested)

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        resolved = self.resolve_provider(request.model)
        delegated_request = replace(request, model=resolved.model)
        return resolved.provider.retrieve_response(delegated_request, response_id)

    def resolve_provider(self, model: str) -> ResolvedProvider:
        requested_provider_name, normalized_model = split_model_reference(model)
        if not normalized_model:
            raise LLMProviderError("A model name is required.")
        provider_name = requested_provider_name or self._default_provider_name
        provider = self._providers.get(provider_name)
        if provider is None:
            if requested_provider_name is not None:
                raise LLMProviderError(f"Provider '{requested_provider_name}' is not enabled.")
            enabled = ", ".join(self.enabled_provider_names())
            raise LLMProviderError(
                f"Default provider '{provider_name}' is not enabled. Enabled providers: {enabled or 'none'}."
            )
        capabilities = provider.capabilities()
        return ResolvedProvider(
            provider_name=provider_name,
            provider=provider,
            model=normalized_model,
            qualified_model=qualify_model_name(provider_name, normalized_model),
            capabilities=capabilities,
        )

    def enabled_provider_names(self) -> list[ProviderKind]:
        ordered: list[ProviderKind] = []
        if self._default_provider_name in self._providers:
            ordered.append(self._default_provider_name)
        for provider_name in _KNOWN_PROVIDER_NAMES:
            if provider_name in self._providers and provider_name not in ordered:
                ordered.append(provider_name)
        return ordered

    def provider_capabilities_by_name(self) -> dict[ProviderKind, ProviderCapabilities]:
        capabilities_by_name: dict[ProviderKind, ProviderCapabilities] = {}
        for provider_name, provider in self._providers.items():
            try:
                capabilities_by_name[provider_name] = provider.capabilities()
            except Exception:
                continue
        if capabilities_by_name:
            return capabilities_by_name
        return {
            self._default_provider_name: self._providers[self._default_provider_name].capabilities()
        }


__all__ = [
    "ResolvedProvider",
    "RoutingProvider",
    "list_enabled_provider_names",
    "provider_capabilities_by_name",
    "qualify_model_name",
    "resolve_provider_for_model",
    "split_model_reference",
]
