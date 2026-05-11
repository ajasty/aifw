from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Literal, Protocol

from executors.tool_support import ProviderFunctionTool


ProviderKind = Literal["openai", "ollama", "external", "llm_run", "vllm", "claude"]


class LLMProviderError(RuntimeError):
    pass


def format_tool_error_result(
    tool_name: str,
    error: BaseException | str,
    *,
    status: str = "tool_failed",
    code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> str:
    message = str(error or "").strip() or "Tool failed."
    parsed = _parse_json_object(message)
    if parsed is not None and isinstance(parsed.get("status"), str):
        payload = dict(parsed)
        payload.setdefault("tool", tool_name)
        return json.dumps(payload, ensure_ascii=False, sort_keys=True)

    error_payload: dict[str, Any] = {"message": message}
    if code:
        error_payload["code"] = code
    if status == "tool_failed" and _message_looks_rejected(message):
        status = "tool_rejected"
    payload = {
        "status": status,
        "tool": tool_name,
        "error": error_payload,
    }
    if extra:
        payload.update(extra)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True)


def _parse_json_object(text: str) -> dict[str, Any] | None:
    value = str(text or "").strip()
    if not value.startswith("{"):
        return None
    try:
        parsed = json.loads(value)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def tool_result_was_explicitly_rejected(result_text: str) -> bool:
    normalized = str(result_text or "").strip()
    if not normalized:
        return False
    parsed = _parse_json_object(normalized)
    if parsed is not None:
        if str(parsed.get("status") or "").strip().lower() == "tool_rejected":
            return True
        error = parsed.get("error")
        if isinstance(error, dict) and _message_looks_rejected(str(error.get("message") or "")):
            return True
        return False
    if normalized.startswith("Rejected "):
        return True
    return _message_looks_rejected(normalized)


def _message_looks_rejected(message: str) -> bool:
    normalized = str(message or "").strip()
    if normalized.startswith("Rejected "):
        return True
    lowered = normalized.lower()
    return "failed: rejected " in lowered or "tool request rejected by executor operator." in lowered


@dataclass(slots=True, frozen=True)
class ProviderCapabilities:
    provider_name: ProviderKind
    supports_remote_threads: bool
    supports_response_retrieval: bool
    supports_usage_metrics: bool
    supports_reasoning_effort: bool
    supports_web_search: bool
    supports_model_inventory: bool = False
    supports_model_unload: bool = False


@dataclass(slots=True)
class ProviderStreamRequest:
    model: str
    messages: list[dict[str, str]]
    latest_user_text: str
    instructions: str = ""
    tool_loop_context_messages: list[dict[str, str]] = field(default_factory=list)
    temperature: float | None = None
    context_window: int | None = None
    reasoning_effort: str | None = None
    reasoning_visibility: str | None = None
    gpu_affinity: str = ""
    previous_response_id: str | None = None
    api_key: str = ""
    conversation_id: int | None = None
    assistant_message_id: int | None = None
    allow_web_tools: bool = True
    allow_remote_file_tools: bool = False
    remote_tool_callback: Callable[[str, dict[str, Any], Callable[[], bool] | None], str] | None = None
    backend_tools: list[ProviderFunctionTool] = field(default_factory=list)
    backend_tool_callback: Callable[[str, dict[str, Any], Callable[[], bool] | None], str] | None = None


@dataclass(slots=True)
class ProviderStreamEvent:
    type: str
    response_id: str | None = None
    delta: str = ""
    text: str = ""
    usage: dict[str, int] | None = None
    incomplete_reason: str | None = None
    error_message: str | None = None
    phase: str | None = None


@dataclass(slots=True)
class ProviderResponse:
    response_id: str | None
    status: str
    text: str
    usage: dict[str, int] | None = None
    error_message: str | None = None
    incomplete_reason: str | None = None


class LLMProvider(Protocol):
    def capabilities(self) -> ProviderCapabilities:
        ...

    def list_models(self) -> list[str]:
        ...

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        ...

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        ...
