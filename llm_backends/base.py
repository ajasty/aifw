from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Literal, Protocol

from executors.tool_support import ProviderFunctionTool


ProviderKind = Literal["openai", "ollama", "external", "vllm"]


class LLMProviderError(RuntimeError):
    pass


def tool_result_was_explicitly_rejected(result_text: str) -> bool:
    normalized = str(result_text or "").strip()
    if not normalized:
        return False
    if normalized.startswith("Rejected "):
        return True
    lowered = normalized.lower()
    return (
        "failed: rejected " in lowered
        or "tool request rejected by executor operator." in lowered
    )


@dataclass(slots=True, frozen=True)
class ProviderCapabilities:
    provider_name: ProviderKind
    supports_remote_threads: bool
    supports_response_retrieval: bool
    supports_usage_metrics: bool
    supports_reasoning_effort: bool
    supports_web_search: bool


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
