from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable
import urllib.parse

from .base import LLMProviderError, ProviderCapabilities, ProviderResponse, ProviderStreamEvent, ProviderStreamRequest
from .external_provider import (
    DEFAULT_EXTERNAL_TOOL_FORMAT,
    ExternalProvider,
    ExternalProviderConfig,
)


DEFAULT_LLM_RUN_BASE_URL = "http://127.0.0.1:9596"


@dataclass(slots=True, frozen=True)
class LLMRunProviderConfig:
    base_url: str = DEFAULT_LLM_RUN_BASE_URL
    api_key: str | None = None
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = 6
    name: str = ""


class LLMRunProvider(ExternalProvider):
    """Client for the llm-run `/v1/responses` provider protocol."""

    def __init__(self, config: LLMRunProviderConfig | None = None) -> None:
        self._llm_run_config = config or LLMRunProviderConfig()
        super().__init__(
            ExternalProviderConfig(
                base_url=self._llm_run_config.base_url,
                api_key=self._llm_run_config.api_key,
                request_timeout_seconds=self._llm_run_config.request_timeout_seconds,
                max_tool_rounds=self._llm_run_config.max_tool_rounds,
                tool_format=DEFAULT_EXTERNAL_TOOL_FORMAT,
                provider_name="llm_run",
            )
        )

    def _effective_tool_format(self, model: str) -> str:
        del model
        return DEFAULT_EXTERNAL_TOOL_FORMAT

    def list_models(self) -> list[str]:
        return self.available_models()

    def available_model_details(self) -> list[dict[str, object]]:
        return _model_items_from_payload(
            self._request_json(
                "GET",
                "/v1/models/available",
                auth_token=self._config.api_key,
                timeout=min(self._config.request_timeout_seconds, 30.0),
            )
        )

    def available_models(self) -> list[str]:
        return _model_ids(self.available_model_details())

    def loaded_model_details(self) -> list[dict[str, object]]:
        return _model_items_from_payload(
            self._request_json(
                "GET",
                "/v1/models/loaded",
                auth_token=self._config.api_key,
                timeout=min(self._config.request_timeout_seconds, 30.0),
            )
        )

    def loaded_models(self) -> list[str]:
        return _model_ids(self.loaded_model_details())

    def unload_model(self, model_id: str) -> dict[str, object]:
        normalized_model_id = str(model_id or "").strip()
        if not normalized_model_id:
            raise LLMProviderError("A model id is required to unload an llm-run model.")
        return self._request_json(
            "POST",
            f"/v1/models/{urllib.parse.quote(normalized_model_id, safe='')}/unload",
            body={},
            auth_token=self._config.api_key,
            timeout=min(self._config.request_timeout_seconds, 30.0),
        )


class LLMRunPoolProvider:
    def __init__(self, configs: tuple[LLMRunProviderConfig, ...]) -> None:
        normalized_configs = tuple(configs) or (LLMRunProviderConfig(),)
        self._providers = tuple(LLMRunProvider(config) for config in normalized_configs)
        self._configs = normalized_configs
        self._response_routes: dict[str, int] = {}

    def capabilities(self) -> ProviderCapabilities:
        capabilities = [provider.capabilities() for provider in self._providers]
        return ProviderCapabilities(
            provider_name="llm_run",
            supports_remote_threads=any(item.supports_remote_threads for item in capabilities),
            supports_response_retrieval=any(item.supports_response_retrieval for item in capabilities),
            supports_usage_metrics=any(item.supports_usage_metrics for item in capabilities),
            supports_reasoning_effort=any(item.supports_reasoning_effort for item in capabilities),
            supports_web_search=any(item.supports_web_search for item in capabilities),
            supports_model_inventory=any(item.supports_model_inventory for item in capabilities),
            supports_model_unload=any(item.supports_model_unload for item in capabilities),
        )

    def list_models(self) -> list[str]:
        return _unique_model_ids(self._models_from_all("available_models"))

    def available_models(self) -> list[str]:
        return self.list_models()

    def loaded_models(self) -> list[str]:
        return _unique_model_ids(self._models_from_all("loaded_models"))

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        provider_index = self._select_provider_index(request)
        provider = self._providers[provider_index]
        for event in provider.stream_response(request, stop_requested=stop_requested):
            self._remember_response_route(event.response_id, provider_index)
            yield event

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        provider_index = self._provider_index_for_response_id(response_id)
        if provider_index is not None:
            return self._providers[provider_index].retrieve_response(request, response_id)
        last_error: Exception | None = None
        for index, provider in enumerate(self._providers):
            try:
                response = provider.retrieve_response(request, response_id)
            except Exception as exc:
                last_error = exc
                continue
            self._remember_response_route(response.response_id or response_id, index)
            return response
        if last_error is not None:
            raise LLMProviderError(str(last_error)) from last_error
        raise LLMProviderError(f"Response id {response_id!r} was not found on any llm-run backend.")

    def _models_from_all(self, method_name: str) -> list[str]:
        models: list[str] = []
        for provider in self._providers:
            getter = getattr(provider, method_name)
            try:
                models.extend(str(item) for item in getter())
            except Exception:
                continue
        return models

    def _select_provider_index(self, request: ProviderStreamRequest) -> int:
        previous_response_id = str(request.previous_response_id or "").strip()
        if previous_response_id:
            routed_index = self._provider_index_for_response_id(previous_response_id)
            if routed_index is not None:
                return routed_index
            resolved_index = self._discover_provider_index_for_response_id(request, previous_response_id)
            if resolved_index is not None:
                return resolved_index

        model = str(request.model or "").strip()
        if not model:
            raise LLMProviderError("A model name is required.")
        gpu_affinity = str(getattr(request, "gpu_affinity", "") or "").strip()
        loaded_index = self._first_provider_with_model(model, loaded=True, gpu_affinity=gpu_affinity)
        if loaded_index is not None:
            return loaded_index
        available_index = self._first_provider_with_model(model, loaded=False, gpu_affinity=gpu_affinity)
        if available_index is not None:
            return available_index
        backend_labels = ", ".join(_backend_label(config, index) for index, config in enumerate(self._configs))
        raise LLMProviderError(
            f"Model {model!r} is not loaded or available on any configured llm-run backend"
            f" ({backend_labels or 'none'})."
        )

    def _first_provider_with_model(self, model: str, *, loaded: bool, gpu_affinity: str) -> int | None:
        method_name = "loaded_model_details" if loaded else "available_model_details"
        for index, provider in enumerate(self._providers):
            getter = getattr(provider, method_name)
            try:
                model_items = list(getter())
            except Exception:
                continue
            if any(_model_item_matches(item, model=model, gpu_affinity=gpu_affinity, loaded=loaded) for item in model_items):
                return index
        return None

    def _provider_index_for_response_id(self, response_id: str) -> int | None:
        normalized = str(response_id or "").strip()
        if not normalized:
            return None
        index = self._response_routes.get(normalized)
        if index is None or index < 0 or index >= len(self._providers):
            return None
        return index

    def _discover_provider_index_for_response_id(self, request: ProviderStreamRequest, response_id: str) -> int | None:
        last_error: Exception | None = None
        for index, provider in enumerate(self._providers):
            try:
                provider.retrieve_response(request, response_id)
            except Exception as exc:
                last_error = exc
                continue
            self._remember_response_route(response_id, index)
            return index
        del last_error
        return None

    def _remember_response_route(self, response_id: str | None, provider_index: int) -> None:
        normalized = str(response_id or "").strip()
        if normalized:
            self._response_routes[normalized] = provider_index


def _model_items_from_payload(payload: dict[str, object]) -> list[dict[str, object]]:
    models = payload.get("models")
    if not isinstance(models, list):
        return []
    items: list[dict[str, object]] = []
    for item in models:
        if isinstance(item, dict):
            items.append(dict(item))
        elif str(item or "").strip():
            items.append({"id": str(item).strip()})
    return items


def _model_ids(items: list[dict[str, object]]) -> list[str]:
    names: list[str] = []
    for item in items:
        name = str(item.get("id") or item.get("name") or "").strip()
        if name and name not in names:
            names.append(name)
    return names


def _unique_model_ids(models: list[str]) -> list[str]:
    ordered: list[str] = []
    for model in models:
        normalized = str(model or "").strip()
        if normalized and normalized not in ordered:
            ordered.append(normalized)
    return ordered


def _model_item_matches(item: dict[str, object], *, model: str, gpu_affinity: str, loaded: bool) -> bool:
    model_id = str(item.get("id") or item.get("name") or "").strip()
    if model_id != model:
        return False
    affinity = str(gpu_affinity or "").strip()
    if not affinity:
        return True
    device_values = _model_item_device_values(item)
    if any(_gpu_affinity_matches(value, affinity) for value in device_values):
        return True
    if loaded or _model_item_loaded(item):
        return False
    return not device_values or any(str(value or "").strip().lower() == "auto" for value in device_values)


def _model_item_loaded(item: dict[str, object]) -> bool:
    value = item.get("loaded")
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    return str(value).strip().lower() in {"1", "true", "yes", "loaded"}


def _model_item_device_values(item: dict[str, object]) -> list[str]:
    values: list[str] = []
    for key in ("device", "configured_device", "resolved_device", "device_map", "gpu_affinity"):
        _append_device_values(values, item.get(key))
    memory = item.get("memory")
    if isinstance(memory, dict):
        by_device = memory.get("by_device")
        if isinstance(by_device, dict):
            values.extend(str(key) for key in by_device.keys())
    return [value for value in values if value]


def _append_device_values(values: list[str], value: object) -> None:
    if value is None:
        return
    if isinstance(value, str):
        text = value.strip()
        if text:
            values.append(text)
        return
    if isinstance(value, (int, float)):
        values.append(str(value))
        return
    if isinstance(value, list | tuple | set):
        for item in value:
            _append_device_values(values, item)
        return
    if isinstance(value, dict):
        for key, item in value.items():
            _append_device_values(values, key)
            _append_device_values(values, item)


def _gpu_affinity_matches(value: str, affinity: str) -> bool:
    candidate = str(value or "").strip().lower()
    target = str(affinity or "").strip().lower()
    if not candidate or not target:
        return False
    if candidate == target:
        return True
    candidate_index = _gpu_index(candidate)
    target_index = _gpu_index(target)
    return candidate_index is not None and candidate_index == target_index


def _gpu_index(value: str) -> str | None:
    text = str(value or "").strip().lower()
    if text.isdigit():
        return text
    for prefix in ("cuda:", "cuda", "gpu:", "gpu"):
        if text.startswith(prefix):
            suffix = text.removeprefix(prefix).strip()
            return suffix if suffix.isdigit() else None
    return None


def _backend_label(config: LLMRunProviderConfig, index: int) -> str:
    name = str(config.name or "").strip()
    base_url = str(config.base_url or "").strip()
    if name and base_url:
        return f"{name}={base_url}"
    return name or base_url or f"backend_{index + 1}"


__all__ = [
    "DEFAULT_LLM_RUN_BASE_URL",
    "LLMRunPoolProvider",
    "LLMRunProvider",
    "LLMRunProviderConfig",
]
