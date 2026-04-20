from __future__ import annotations

from dataclasses import dataclass
import json
import os
import re
from copy import deepcopy
from typing import Any, Callable, Iterable

from backend.logging_utils import get_backend_logger, log_web_request

from .base import (
    LLMProviderError,
    ProviderCapabilities,
    ProviderFunctionTool,
    ProviderResponse,
    ProviderStreamEvent,
    ProviderStreamRequest,
    format_tool_error_result,
)


ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_WEB_SEARCH_TOOL_TYPE = "web_search_20260209"
DEFAULT_CLAUDE_MAX_TOKENS = 8192
DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS = 600.0
DEFAULT_CLAUDE_MAX_TOOL_ROUNDS = 6
LOGGER = get_backend_logger("claude")

CLAUDE_MODELS = [
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
    "claude-haiku-4-5",
    "claude-haiku-4-5-20251001",
    "claude-sonnet-4-5",
    "claude-opus-4-1-20250805",
    "claude-opus-4-20250514",
    "claude-sonnet-4-20250514",
    "claude-3-7-sonnet-20250219",
    "claude-3-5-haiku-latest",
]


@dataclass(slots=True, frozen=True)
class ClaudeProviderConfig:
    api_key: str | None = None
    request_timeout_seconds: float = DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS
    max_tool_rounds: int = DEFAULT_CLAUDE_MAX_TOOL_ROUNDS
    max_tokens: int = DEFAULT_CLAUDE_MAX_TOKENS


@dataclass(slots=True)
class _ClaudeToolUse:
    tool_use_id: str
    anthropic_name: str
    original_name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class _ClaudeContentBlock:
    index: int
    block_type: str
    text: str = ""
    thinking: str = ""
    signature: str = ""
    tool_use_id: str = ""
    anthropic_name: str = ""
    original_name: str = ""
    input_value: dict[str, Any] | None = None
    input_json_parts: list[str] | None = None


@dataclass(slots=True)
class _ClaudeToolResult:
    tool_use_id: str
    content: str
    is_error: bool = False


class ClaudeProvider:
    def __init__(self, config: ClaudeProviderConfig | None = None) -> None:
        self._config = config or ClaudeProviderConfig()

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="claude",
            supports_remote_threads=False,
            supports_response_retrieval=False,
            supports_usage_metrics=True,
            supports_reasoning_effort=True,
            supports_web_search=True,
        )

    def list_models(self) -> list[str]:
        return list(CLAUDE_MODELS)

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        del request, response_id
        raise LLMProviderError("Claude Messages API responses are not retrievable by response ID.")

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        api_key = self._resolved_api_key()
        if not api_key:
            raise LLMProviderError("No Anthropic API key is configured. Set ANTHROPIC_API_KEY or provider.claude.api_key.")

        client = _build_claude_client(api_key, timeout_seconds=self._config.request_timeout_seconds)
        tool_specs, tool_name_map, has_client_tools = _build_claude_tools(request)
        if has_client_tools:
            yield from self._stream_response_with_client_tools(
                client,
                request,
                tool_specs=tool_specs,
                tool_name_map=tool_name_map,
                stop_requested=stop_requested,
            )
            return
        yield from self._stream_single_response(
            client,
            request,
            tool_specs=tool_specs,
            stop_requested=stop_requested,
        )

    def _stream_single_response(
        self,
        client: object,
        request: ProviderStreamRequest,
        *,
        tool_specs: list[dict[str, object]],
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[ProviderStreamEvent]:
        messages, system_text = _prepare_claude_messages(request.messages, request.instructions)
        kwargs = self._build_request_kwargs(
            request,
            messages=messages,
            system_text=system_text,
            tool_specs=tool_specs,
            enable_thinking=True,
        )
        _log_claude_request(request, kwargs, tool_specs=tool_specs, tool_round=None)
        accumulator = _ClaudeStreamAccumulator(emit_text=True, tool_name_map={})
        stream = None
        try:
            stream = client.messages.create(**kwargs)
            for raw_event in stream:
                if stop_requested and stop_requested():
                    _close_stream(stream)
                    return
                yield from accumulator.handle_event(raw_event)
        except Exception as exc:  # pragma: no cover - network path
            message = getattr(exc, "message", "") or str(exc)
            raise LLMProviderError(message or "Unexpected Anthropic SDK error") from exc
        finally:
            _close_stream(stream)

        yield from accumulator.final_events()

    def _stream_response_with_client_tools(
        self,
        client: object,
        request: ProviderStreamRequest,
        *,
        tool_specs: list[dict[str, object]],
        tool_name_map: dict[str, str],
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[ProviderStreamEvent]:
        messages, system_text = _prepare_claude_messages(request.messages, request.instructions)
        productive_tool_rounds = 0
        round_index = 0

        while True:
            current_round_index = round_index
            round_index += 1
            kwargs = self._build_request_kwargs(
                request,
                messages=messages,
                system_text=system_text,
                tool_specs=tool_specs,
                enable_thinking=False,
            )
            _log_claude_request(request, kwargs, tool_specs=tool_specs, tool_round=current_round_index + 1)
            accumulator = _ClaudeStreamAccumulator(
                emit_text=False,
                tool_name_map=tool_name_map,
                first_round=current_round_index == 0,
            )
            stream = None
            try:
                stream = client.messages.create(**kwargs)
                for raw_event in stream:
                    if stop_requested and stop_requested():
                        _close_stream(stream)
                        return
                    yield from accumulator.handle_event(raw_event)
            except Exception as exc:  # pragma: no cover - network path
                message = getattr(exc, "message", "") or str(exc)
                raise LLMProviderError(message or "Unexpected Anthropic SDK error") from exc
            finally:
                _close_stream(stream)

            accumulator.raise_for_incomplete()
            tool_calls = accumulator.tool_calls()
            if not tool_calls:
                final_text = accumulator.text()
                if final_text:
                    yield ProviderStreamEvent(
                        type="response.output_text.delta",
                        response_id=accumulator.response_id,
                        delta=final_text,
                        phase="streaming",
                    )
                yield ProviderStreamEvent(
                    type="response.completed",
                    response_id=accumulator.response_id,
                    text=final_text,
                    usage=accumulator.usage,
                    phase="finalizing",
                )
                return

            if stop_requested and stop_requested():
                return
            yield ProviderStreamEvent(
                type="progress",
                response_id=accumulator.response_id,
                phase=_classify_backend_tool_phase(tool_calls),
            )
            messages.append({"role": "assistant", "content": accumulator.assistant_content_blocks()})
            tool_results = _execute_tool_calls(
                tool_calls,
                request=request,
                stop_requested=stop_requested,
            )
            if not tool_results:
                return
            if tool_results:
                productive_tool_rounds += 1
                if productive_tool_rounds > max(1, int(self._config.max_tool_rounds)):
                    raise LLMProviderError("Claude exceeded the maximum number of backend tool rounds.")
            messages.append(
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": result.tool_use_id,
                            "content": result.content,
                            **({"is_error": True} if result.is_error else {}),
                        }
                        for result in tool_results
                    ],
                }
            )

    def _build_request_kwargs(
        self,
        request: ProviderStreamRequest,
        *,
        messages: list[dict[str, object]],
        system_text: str,
        tool_specs: list[dict[str, object]],
        enable_thinking: bool,
    ) -> dict[str, object]:
        max_tokens = max(1024, int(self._config.max_tokens or DEFAULT_CLAUDE_MAX_TOKENS))
        thinking = (
            _thinking_payload(request.model, request.reasoning_effort, max_tokens=max_tokens)
            if enable_thinking
            else None
        )
        output_config = _output_config_payload(request.model, request.reasoning_effort)
        kwargs: dict[str, object] = {
            "model": request.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if system_text:
            kwargs["system"] = system_text
        if request.temperature is not None and thinking is None and _supports_sampling_parameters(request.model):
            kwargs["temperature"] = request.temperature
        if thinking is not None:
            kwargs["thinking"] = thinking
        if output_config is not None:
            kwargs["output_config"] = output_config
        if tool_specs:
            kwargs["tools"] = tool_specs
        return kwargs

    def _resolved_api_key(self) -> str:
        return (self._config.api_key or os.environ.get("ANTHROPIC_API_KEY", "")).strip()


class _ClaudeStreamAccumulator:
    def __init__(
        self,
        *,
        emit_text: bool,
        tool_name_map: dict[str, str],
        first_round: bool = True,
    ) -> None:
        self.emit_text = emit_text
        self.tool_name_map = tool_name_map
        self.first_round = first_round
        self.response_id: str | None = None
        self.usage: dict[str, int] | None = None
        self.stop_reason: str | None = None
        self.saw_message_stop = False
        self._blocks: dict[int, _ClaudeContentBlock] = {}

    def handle_event(self, raw_event: object) -> Iterable[ProviderStreamEvent]:
        event_type = str(_get_attr(raw_event, "type") or "")
        if event_type == "message_start":
            message = _get_attr(raw_event, "message")
            self.response_id = _clean_optional_text(_get_attr(message, "id")) or self.response_id
            self.usage = _merge_usage(self.usage, _extract_usage_payload(_get_attr(message, "usage")))
            yield ProviderStreamEvent(
                type="response.created" if self.first_round else "progress",
                response_id=self.response_id,
                phase="thinking",
            )
            return
        if event_type == "content_block_start":
            self._handle_content_block_start(raw_event)
            return
        if event_type == "content_block_delta":
            yield from self._handle_content_block_delta(raw_event)
            return
        if event_type == "content_block_stop":
            yield from self._handle_content_block_stop(raw_event)
            return
        if event_type == "message_delta":
            delta = _get_attr(raw_event, "delta")
            self.stop_reason = _clean_optional_text(_get_attr(delta, "stop_reason")) or self.stop_reason
            self.usage = _merge_usage(self.usage, _extract_usage_payload(_get_attr(raw_event, "usage")))
            return
        if event_type == "message_stop":
            self.saw_message_stop = True
            return
        if event_type == "error":
            error = _get_attr(raw_event, "error")
            raise LLMProviderError(_extract_error_message(error) or "Unknown Anthropic streaming error")
        if "web_search" in event_type:
            yield ProviderStreamEvent(type="progress", response_id=self.response_id, phase="searching_web")
            return
        if "thinking" in event_type:
            yield ProviderStreamEvent(type="progress", response_id=self.response_id, phase="thinking")

    def final_events(self) -> Iterable[ProviderStreamEvent]:
        self.raise_for_incomplete()
        final_text = self.text()
        yield ProviderStreamEvent(
            type="response.completed",
            response_id=self.response_id,
            text=final_text,
            usage=self.usage,
            phase="finalizing",
        )

    def raise_for_incomplete(self) -> None:
        if not self.saw_message_stop:
            raise LLMProviderError("Claude stream ended before a message_stop event was received.")
        if str(self.stop_reason or "").strip().lower() == "max_tokens":
            raise LLMProviderError("Response incomplete: max_tokens")

    def text(self) -> str:
        chunks: list[str] = []
        for block in self._ordered_blocks():
            if block.block_type == "text" and block.text:
                chunks.append(block.text)
        return "".join(chunks).strip()

    def assistant_content_blocks(self) -> list[dict[str, object]]:
        content: list[dict[str, object]] = []
        for block in self._ordered_blocks():
            if block.block_type == "text" and block.text.strip():
                content.append({"type": "text", "text": block.text})
            elif block.block_type == "tool_use" and block.tool_use_id and block.anthropic_name:
                content.append(
                    {
                        "type": "tool_use",
                        "id": block.tool_use_id,
                        "name": block.anthropic_name,
                        "input": _tool_input(block),
                    }
                )
        return content

    def tool_calls(self) -> list[_ClaudeToolUse]:
        calls: list[_ClaudeToolUse] = []
        for block in self._ordered_blocks():
            if block.block_type != "tool_use" or not block.tool_use_id or not block.anthropic_name:
                continue
            original_name = block.original_name or self.tool_name_map.get(block.anthropic_name) or block.anthropic_name
            calls.append(
                _ClaudeToolUse(
                    tool_use_id=block.tool_use_id,
                    anthropic_name=block.anthropic_name,
                    original_name=original_name,
                    arguments=_tool_input(block),
                )
            )
        return calls

    def _handle_content_block_start(self, raw_event: object) -> None:
        index = _safe_int(_get_attr(raw_event, "index"))
        if index is None:
            return
        content_block = _get_attr(raw_event, "content_block")
        block_type = str(_get_attr(content_block, "type") or "").strip()
        block = _ClaudeContentBlock(index=index, block_type=block_type)
        if block_type == "text":
            block.text = str(_get_attr(content_block, "text") or "")
        elif block_type == "thinking":
            block.thinking = str(_get_attr(content_block, "thinking") or "")
        elif block_type == "tool_use":
            block.tool_use_id = str(_get_attr(content_block, "id") or "")
            block.anthropic_name = str(_get_attr(content_block, "name") or "")
            block.original_name = self.tool_name_map.get(block.anthropic_name, block.anthropic_name)
            value = _get_attr(content_block, "input")
            block.input_value = dict(value) if isinstance(value, dict) else None
            block.input_json_parts = []
        self._blocks[index] = block

    def _handle_content_block_delta(self, raw_event: object) -> Iterable[ProviderStreamEvent]:
        index = _safe_int(_get_attr(raw_event, "index"))
        if index is None:
            return
        block = self._blocks.setdefault(index, _ClaudeContentBlock(index=index, block_type=""))
        delta = _get_attr(raw_event, "delta")
        delta_type = str(_get_attr(delta, "type") or "").strip()
        if delta_type == "text_delta":
            text = str(_get_attr(delta, "text") or "")
            if text:
                block.block_type = block.block_type or "text"
                block.text += text
                if self.emit_text:
                    yield ProviderStreamEvent(
                        type="response.output_text.delta",
                        response_id=self.response_id,
                        delta=text,
                        phase="streaming",
                    )
            return
        if delta_type == "thinking_delta":
            thinking = str(_get_attr(delta, "thinking") or "")
            if thinking:
                block.block_type = block.block_type or "thinking"
                block.thinking += thinking
                if self.emit_text:
                    yield ProviderStreamEvent(
                        type="response.thinking.delta",
                        response_id=self.response_id,
                        delta=thinking,
                        phase="thinking",
                    )
            return
        if delta_type == "signature_delta":
            block.signature += str(_get_attr(delta, "signature") or "")
            return
        if delta_type == "input_json_delta":
            block.block_type = block.block_type or "tool_use"
            if block.input_json_parts is None:
                block.input_json_parts = []
            block.input_json_parts.append(str(_get_attr(delta, "partial_json") or ""))
            yield ProviderStreamEvent(type="progress", response_id=self.response_id, phase="running_tools")
            return
        if "web_search" in delta_type:
            yield ProviderStreamEvent(type="progress", response_id=self.response_id, phase="searching_web")

    def _handle_content_block_stop(self, raw_event: object) -> Iterable[ProviderStreamEvent]:
        index = _safe_int(_get_attr(raw_event, "index"))
        if index is None:
            return
        block = self._blocks.get(index)
        if block is None:
            return
        if block.block_type == "thinking" and self.emit_text and block.thinking:
            yield ProviderStreamEvent(
                type="response.thinking.done",
                response_id=self.response_id,
                text=block.thinking,
                phase="thinking",
            )
        if block.block_type == "tool_use":
            block.input_value = _tool_input(block)
            yield ProviderStreamEvent(type="progress", response_id=self.response_id, phase="running_tools")

    def _ordered_blocks(self) -> list[_ClaudeContentBlock]:
        return [self._blocks[index] for index in sorted(self._blocks)]


def _build_claude_client(api_key: str, *, timeout_seconds: float):
    try:
        from anthropic import Anthropic
    except ImportError as exc:  # pragma: no cover - environment-specific
        raise LLMProviderError("The official Anthropic Python SDK is not installed. Install the `anthropic` package.") from exc
    return Anthropic(api_key=api_key, timeout=max(1.0, float(timeout_seconds)))


def _prepare_claude_messages(
    messages: list[dict[str, str]],
    instructions: str,
) -> tuple[list[dict[str, object]], str]:
    system_parts: list[str] = []
    if instructions.strip():
        system_parts.append(instructions.strip())
    prepared: list[dict[str, object]] = []
    for message in messages:
        role = str(message.get("role") or "").strip().lower()
        content = str(message.get("content") or "").strip()
        if not content:
            continue
        if role == "system":
            system_parts.append(content)
            continue
        claude_role = "assistant" if role == "assistant" else "user"
        _append_claude_text_message(prepared, role=claude_role, text=content)
    if not prepared:
        prepared.append({"role": "user", "content": "Continue."})
    return prepared, "\n\n".join(part for part in system_parts if part).strip()


def _append_claude_text_message(messages: list[dict[str, object]], *, role: str, text: str) -> None:
    clean = text.strip()
    if not clean:
        return
    if messages and messages[-1].get("role") == role and isinstance(messages[-1].get("content"), str):
        messages[-1]["content"] = f"{messages[-1]['content']}\n\n{clean}"
        return
    messages.append({"role": role, "content": clean})


def _build_claude_tools(
    request: ProviderStreamRequest,
) -> tuple[list[dict[str, object]], dict[str, str], bool]:
    tool_specs: list[dict[str, object]] = []
    tool_name_map: dict[str, str] = {}
    used_names: set[str] = set()
    has_client_tools = bool(request.backend_tools and request.backend_tool_callback is not None)
    if not has_client_tools and request.allow_web_tools and _should_enable_web_search(request.reasoning_effort):
        tool_specs.append({"type": ANTHROPIC_WEB_SEARCH_TOOL_TYPE, "name": "web_search"})
        used_names.add("web_search")
    if has_client_tools:
        for tool in request.backend_tools:
            anthropic_name = _anthropic_tool_name(tool.name, used_names)
            used_names.add(anthropic_name)
            tool_name_map[anthropic_name] = tool.name
            tool_specs.append(_provider_function_tool_to_claude(tool, anthropic_name=anthropic_name))
    return tool_specs, tool_name_map, has_client_tools


def _provider_function_tool_to_claude(tool: ProviderFunctionTool, *, anthropic_name: str) -> dict[str, object]:
    description = tool.description
    if anthropic_name != tool.name:
        description = f"{description}\n\nInternal tool name: {tool.name}"
    return {
        "name": anthropic_name,
        "description": description,
        "input_schema": deepcopy(tool.parameters_json_schema),
    }


def _anthropic_tool_name(tool_name: str, used_names: set[str]) -> str:
    normalized = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(tool_name or "").strip()).strip("_")
    if not normalized:
        normalized = "tool"
    if len(normalized) > 64:
        normalized = normalized[:64].rstrip("_") or "tool"
    candidate = normalized
    suffix = 2
    while candidate in used_names:
        suffix_text = f"_{suffix}"
        candidate = f"{normalized[: 64 - len(suffix_text)].rstrip('_')}{suffix_text}" or f"tool_{suffix}"
        suffix += 1
    return candidate


def _thinking_payload(model: str, reasoning_effort: str | None, *, max_tokens: int) -> dict[str, object] | None:
    normalized = _normalize_reasoning_effort(reasoning_effort)
    if normalized in {"", "none", "minimal"}:
        return None
    if _supports_adaptive_thinking(model):
        return {"type": "adaptive", "display": "summarized"}
    if not _supports_manual_thinking(model):
        return None
    budget = {
        "low": 1024,
        "medium": 4096,
        "high": 8192,
        "xhigh": 12000,
        "max": 16000,
    }.get(normalized, 4096)
    budget = max(1024, min(int(budget), max(1024, int(max_tokens) - 1024)))
    if budget >= max_tokens:
        return None
    return {"type": "enabled", "budget_tokens": budget}


def _output_config_payload(model: str, reasoning_effort: str | None) -> dict[str, object] | None:
    effort = _claude_effort(model, reasoning_effort)
    if effort is None:
        return None
    return {"effort": effort}


def _claude_effort(model: str, reasoning_effort: str | None) -> str | None:
    if not _supports_effort_parameter(model):
        return None
    normalized = _normalize_reasoning_effort(reasoning_effort)
    if normalized in {"", "none"}:
        return None
    if normalized == "minimal":
        return "low"
    if normalized == "xhigh" and not _supports_xhigh_effort(model):
        return "max"
    if normalized in {"low", "medium", "high", "xhigh", "max"}:
        return normalized
    return "medium"


def _normalize_reasoning_effort(reasoning_effort: str | None) -> str:
    return str(reasoning_effort or "").strip().lower()


def _supports_adaptive_thinking(model: str) -> bool:
    normalized = str(model or "").strip().lower()
    return normalized.startswith(("claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6"))


def _supports_effort_parameter(model: str) -> bool:
    normalized = str(model or "").strip().lower()
    return normalized.startswith(("claude-opus-4-7", "claude-opus-4-6", "claude-sonnet-4-6", "claude-opus-4-5"))


def _supports_xhigh_effort(model: str) -> bool:
    return str(model or "").strip().lower().startswith("claude-opus-4-7")


def _supports_manual_thinking(model: str) -> bool:
    normalized = str(model or "").strip().lower()
    if _supports_adaptive_thinking(normalized):
        return False
    return normalized.startswith(
        (
            "claude-opus-4",
            "claude-sonnet-4",
            "claude-haiku-4-5",
            "claude-3-7-sonnet",
        )
    )


def _supports_sampling_parameters(model: str) -> bool:
    return not str(model or "").strip().lower().startswith("claude-opus-4-7")


def _execute_tool_calls(
    tool_calls: list[_ClaudeToolUse],
    *,
    request: ProviderStreamRequest,
    stop_requested: Callable[[], bool] | None,
) -> list[_ClaudeToolResult]:
    results: list[_ClaudeToolResult] = []
    for call in tool_calls:
        if stop_requested and stop_requested():
            break
        LOGGER.info(
            "tool_call_requested name=%s anthropic_name=%s arguments=%s",
            call.original_name,
            call.anthropic_name,
            json.dumps(call.arguments, ensure_ascii=False),
        )
        result = ""
        is_error = False
        try:
            if request.backend_tool_callback is None:
                result = format_tool_error_result(
                    call.original_name,
                    f"Tool {call.original_name} is not available.",
                    status="tool_unavailable",
                )
                is_error = True
            else:
                result = str(request.backend_tool_callback(call.original_name, dict(call.arguments), stop_requested))
        except Exception as exc:
            LOGGER.warning("tool_call_failed name=%s error=%s", call.original_name, exc)
            result = format_tool_error_result(call.original_name, exc)
            is_error = True
        LOGGER.info("tool_result_returned name=%s chars=%s", call.original_name, len(result))
        results.append(_ClaudeToolResult(tool_use_id=call.tool_use_id, content=result, is_error=is_error))
    return results


def _classify_backend_tool_phase(tool_calls: list[_ClaudeToolUse]) -> str:
    if any(call.original_name in {"agent.consult", "agent.address"} for call in tool_calls):
        return "consulting_agent"
    return "running_tools"


def _tool_input(block: _ClaudeContentBlock) -> dict[str, Any]:
    raw = "".join(block.input_json_parts or []).strip()
    if raw:
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return dict(parsed)
    if block.input_value is not None:
        return dict(block.input_value)
    if not raw:
        return {}
    return {}


def _log_claude_request(
    request: ProviderStreamRequest,
    kwargs: dict[str, object],
    *,
    tool_specs: list[dict[str, object]],
    tool_round: int | None,
) -> None:
    detail_parts = [f"model={request.model}", f"max_tokens={kwargs.get('max_tokens')}"]
    if "thinking" in kwargs:
        detail_parts.append("thinking=enabled")
    if tool_specs:
        names = [str(tool.get("name") or tool.get("type") or "") for tool in tool_specs]
        detail_parts.append("tools=" + ",".join(name for name in names if name))
    if tool_round is not None:
        detail_parts.append(f"backend_tool_round={tool_round}")
    log_web_request(LOGGER, method="POST", url=ANTHROPIC_MESSAGES_URL, detail=" ".join(detail_parts))


def _should_enable_web_search(reasoning_effort: str | None) -> bool:
    return str(reasoning_effort or "").strip().lower() != "minimal"


def _close_stream(stream: object | None) -> None:
    close = getattr(stream, "close", None)
    if callable(close):
        close()


def _merge_usage(current: dict[str, int] | None, update: dict[str, int] | None) -> dict[str, int] | None:
    if not update:
        return current
    merged = dict(current or {})
    for key, value in update.items():
        if key == "output_tokens" and key in merged:
            merged[key] = max(int(merged[key]), int(value))
        else:
            merged[key] = int(value)
    input_tokens = int(merged.get("input_tokens", 0))
    output_tokens = int(merged.get("output_tokens", 0))
    if input_tokens or output_tokens:
        merged["total_tokens"] = input_tokens + output_tokens
    return merged or None


def _extract_usage_payload(value: object) -> dict[str, int] | None:
    if value is None:
        return None
    fields = [
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "server_tool_use_input_tokens",
    ]
    payload: dict[str, int] = {}
    for field_name in fields:
        field_value = _get_attr(value, field_name)
        numeric = _safe_int(field_value)
        if numeric is not None:
            payload[field_name] = numeric
    return payload or None


def _extract_error_message(error: object) -> str | None:
    if error is None:
        return None
    message = _clean_optional_text(_get_attr(error, "message"))
    if message:
        return message
    return _clean_optional_text(error)


def _get_attr(value: object, name: str) -> object | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _safe_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


__all__ = [
    "ANTHROPIC_WEB_SEARCH_TOOL_TYPE",
    "CLAUDE_MODELS",
    "DEFAULT_CLAUDE_MAX_TOKENS",
    "DEFAULT_CLAUDE_MAX_TOOL_ROUNDS",
    "DEFAULT_CLAUDE_REQUEST_TIMEOUT_SECONDS",
    "ClaudeProvider",
    "ClaudeProviderConfig",
]
