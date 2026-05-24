from __future__ import annotations

from copy import deepcopy
import json
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable

from backend.logging_utils import get_backend_logger, log_web_request
from executors.tool_support import (
    OPENAI_HARMONY_TOOL_FORMAT,
    REMOTE_FILE_TOOL_DEFINITIONS,
    REMOTE_FILE_TOOL_NAMES,
    XML_TOOL_FORMAT,
    extract_harmony_tool_calls,
    extract_xml_tool_calls_with_leading_text,
    preferred_tool_format_for_model,
    tool_to_canonical_payload,
)

from .base import (
    LLMProviderError,
    ProviderCapabilities,
    ProviderResponse,
    ProviderStreamEvent,
    ProviderStreamRequest,
    format_tool_error_result,
)
from .tool_loop_compaction import compact_tool_loop_messages


DEFAULT_VLLM_BASE_URL = "http://127.0.0.1:8000"
DEFAULT_VLLM_TOOL_FORMAT = "auto"
LOGGER = get_backend_logger("vllm")


@dataclass(slots=True, frozen=True)
class VLLMProviderConfig:
    base_url: str = DEFAULT_VLLM_BASE_URL
    api_key: str | None = None
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = 6
    tool_format: str = DEFAULT_VLLM_TOOL_FORMAT
    extra_body: dict[str, object] = field(default_factory=dict)
    name: str = ""


@dataclass(slots=True, frozen=True)
class _VLLMToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class _NativeToolCallBuffer:
    call_id: str
    name_parts: list[str] = field(default_factory=list)
    argument_parts: list[str] = field(default_factory=list)


@dataclass(slots=True)
class _VLLMRoundResult:
    content: str
    thinking: str
    tool_calls: list[_VLLMToolCall]
    usage: dict[str, int] | None
    incomplete_reason: str | None = None


class VLLMProvider:
    def __init__(self, config: VLLMProviderConfig | None = None) -> None:
        self._config = config or VLLMProviderConfig()
        self._configured_tool_format = _normalize_tool_format(self._config.tool_format)

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="vllm",
            supports_remote_threads=False,
            supports_response_retrieval=False,
            supports_usage_metrics=False,
            supports_reasoning_effort=False,
            supports_web_search=False,
        )

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        raise LLMProviderError("The configured vLLM backend does not support response retrieval.")

    def list_models(self) -> list[str]:
        try:
            payload = self._request_json("GET", "/models", timeout=min(self._config.request_timeout_seconds, 30.0))
        except Exception as exc:
            LOGGER.warning("vllm_list_models_failed error=%s", exc)
            return []
        raw_models = payload.get("data")
        if not isinstance(raw_models, list):
            raw_models = payload.get("models")
        if not isinstance(raw_models, list):
            return []
        names: list[str] = []
        for item in raw_models:
            if isinstance(item, dict):
                name = str(item.get("id") or item.get("name") or "").strip()
            else:
                name = str(item or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        response_id = f"vllm-{uuid.uuid4().hex}"
        available_tools = self._build_available_tools(request)
        tool_format = self._effective_tool_format(request.model)
        messages = self._build_messages(request)
        base_message_count = len(messages)
        productive_tool_rounds = 0

        yield ProviderStreamEvent(type="response.created", response_id=response_id, phase="thinking")
        max_rounds = max(1, self._config.max_tool_rounds if available_tools else 1)
        round_index = 0
        while True:
            if stop_requested and stop_requested():
                return
            if round_index > 0:
                yield ProviderStreamEvent(type="progress", response_id=response_id, phase="thinking")
            round_index += 1
            round_result = self._run_chat_round(
                messages,
                request=request,
                available_tools=available_tools,
                tool_format=tool_format,
                stop_requested=stop_requested,
            )
            if stop_requested and stop_requested():
                return
            if round_result.thinking:
                yield ProviderStreamEvent(
                    type="response.thinking.done",
                    response_id=response_id,
                    text=round_result.thinking,
                    phase="thinking",
                )
                yield ProviderStreamEvent(type="progress", response_id=response_id, phase="thinking")
            if round_result.tool_calls:
                messages.append(_assistant_message_with_tool_calls(round_result.content, round_result.tool_calls))
                yield ProviderStreamEvent(
                    type="progress",
                    response_id=response_id,
                    phase=_classify_tool_phase(round_result.tool_calls),
                )
                tool_messages = self._execute_tool_calls(
                    round_result.tool_calls,
                    request=request,
                    stop_requested=stop_requested,
                )
                messages.extend(tool_messages)
                messages = compact_tool_loop_messages(messages, base_message_count=base_message_count)
                if tool_messages:
                    productive_tool_rounds += 1
                    if productive_tool_rounds > max_rounds:
                        raise LLMProviderError("vLLM exceeded the maximum number of tool rounds.")
                continue
            if round_result.content:
                yield ProviderStreamEvent(
                    type="response.output_text.delta",
                    response_id=response_id,
                    delta=round_result.content,
                    phase="streaming",
                )
            if round_result.incomplete_reason is not None:
                yield ProviderStreamEvent(
                    type="response.incomplete",
                    response_id=response_id,
                    text=round_result.content,
                    usage=round_result.usage,
                    incomplete_reason=round_result.incomplete_reason,
                    phase="finalizing",
                )
                return
            yield ProviderStreamEvent(
                type="response.completed",
                response_id=response_id,
                text=round_result.content,
                usage=round_result.usage,
                phase="finalizing",
            )
            return

    def _run_chat_round(
        self,
        messages: list[dict[str, Any]],
        *,
        request: ProviderStreamRequest,
        available_tools: list[dict[str, Any]],
        tool_format: str,
        stop_requested: Callable[[], bool] | None,
    ) -> _VLLMRoundResult:
        body = self._build_round_request_body(
            messages,
            request=request,
            available_tools=available_tools,
            tool_format=tool_format,
        )
        tool_names = [str(tool.get("name") or "").strip() for tool in available_tools]
        detail_parts = [f"model={request.model}", f"tool_format={tool_format}"]
        if tool_names:
            detail_parts.append(f"tools={','.join(name for name in tool_names if name)}")
        endpoint = self._url("/chat/completions")
        payload = json.dumps(body).encode("utf-8")
        log_web_request(LOGGER, method="POST", url=endpoint, detail=" ".join(detail_parts))

        native_tool_calls: dict[int, _NativeToolCallBuffer] = {}
        content_chunks: list[str] = []
        thinking_chunks: list[str] = []
        usage_payload: dict[str, int] | None = None
        finish_reason: str | None = None
        headers = self._build_headers(content_type="application/json", accept="text/event-stream")
        http_request = urllib.request.Request(endpoint, data=payload, headers=headers, method="POST")

        try:
            with urllib.request.urlopen(http_request, timeout=self._config.request_timeout_seconds) as response:
                for event in _iter_sse_payloads(response, stop_requested=stop_requested):
                    if stop_requested and stop_requested():
                        return _VLLMRoundResult(content="", thinking="", tool_calls=[], usage=usage_payload)
                    error_payload = event.get("error")
                    if isinstance(error_payload, dict):
                        raise LLMProviderError(
                            _clean_optional_text(error_payload.get("message")) or "vLLM request failed."
                        )
                    if event.get("error") and not isinstance(error_payload, dict):
                        raise LLMProviderError(_clean_optional_text(event.get("error")) or "vLLM request failed.")
                    usage_payload = _usage_payload(event.get("usage")) or usage_payload
                    choices = event.get("choices")
                    if not isinstance(choices, list):
                        continue
                    for choice in choices:
                        if not isinstance(choice, dict):
                            continue
                        finish_reason = _clean_optional_text(choice.get("finish_reason")) or finish_reason
                        delta = choice.get("delta")
                        if not isinstance(delta, dict):
                            delta = choice.get("message") if isinstance(choice.get("message"), dict) else {}
                        content_chunks.extend(_extract_delta_content(delta))
                        thinking_chunks.extend(_extract_delta_thinking(delta))
                        raw_tool_calls = delta.get("tool_calls")
                        if isinstance(raw_tool_calls, list):
                            _merge_native_tool_call_deltas(native_tool_calls, raw_tool_calls)
        except urllib.error.HTTPError as exc:
            raise LLMProviderError(_http_error_message(exc, default_prefix="vLLM HTTP error")) from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach vLLM.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "vLLM streaming connection failed.") from exc

        content_text = "".join(content_chunks)
        thinking_text = "".join(thinking_chunks)
        extracted_thinking, content_text = _split_leading_think_block(content_text)
        if extracted_thinking:
            thinking_text = "\n\n".join(part for part in [thinking_text.strip(), extracted_thinking] if part).strip()
        tool_calls = _finalize_native_tool_calls(native_tool_calls)
        if tool_format == OPENAI_HARMONY_TOOL_FORMAT and not tool_calls and available_tools:
            tool_calls = [
                _VLLMToolCall(call_id=uuid.uuid4().hex, name=tool_name, arguments=dict(arguments))
                for tool_name, arguments in extract_harmony_tool_calls(content_text, available_tools)
            ]
            if tool_calls:
                content_text = ""
        if tool_format == XML_TOOL_FORMAT and not tool_calls and available_tools:
            leading_text, xml_calls = extract_xml_tool_calls_with_leading_text(content_text, available_tools)
            tool_calls = [
                _VLLMToolCall(call_id=uuid.uuid4().hex, name=tool_name, arguments=dict(arguments))
                for tool_name, arguments in xml_calls
            ]
            if tool_calls:
                content_text = leading_text

        incomplete_reason = None
        if finish_reason and finish_reason not in {"stop", "tool_calls"}:
            incomplete_reason = finish_reason
        return _VLLMRoundResult(
            content=content_text,
            thinking=thinking_text,
            tool_calls=tool_calls,
            usage=usage_payload,
            incomplete_reason=incomplete_reason,
        )

    def _build_round_request_body(
        self,
        messages: list[dict[str, Any]],
        *,
        request: ProviderStreamRequest,
        available_tools: list[dict[str, Any]],
        tool_format: str,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": request.model,
            "messages": deepcopy(messages),
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        if request.temperature is not None:
            body["temperature"] = request.temperature
        if tool_format == "native" and available_tools:
            body["tools"] = [_tool_payload_to_native_spec(tool) for tool in available_tools]
            body["tool_choice"] = "auto"
        for key, value in self._config.extra_body.items():
            normalized_key = str(key or "").strip()
            if not normalized_key or normalized_key in {"model", "messages", "stream"}:
                continue
            if normalized_key == "stream_options" and isinstance(value, dict):
                merged_stream_options = dict(body.get("stream_options") or {})
                for option_key, option_value in value.items():
                    merged_stream_options[str(option_key)] = deepcopy(option_value)
                if "include_usage" not in merged_stream_options:
                    merged_stream_options["include_usage"] = True
                body["stream_options"] = merged_stream_options
                continue
            body[normalized_key] = deepcopy(value)
        return body

    def _build_available_tools(self, request: ProviderStreamRequest) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        if request.backend_tools and request.backend_tool_callback is not None:
            for tool in request.backend_tools:
                tools.append(tool_to_canonical_payload(tool))
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            for tool in REMOTE_FILE_TOOL_DEFINITIONS:
                tools.append(tool_to_canonical_payload(tool))
        return tools

    def _effective_tool_format(self, model: str) -> str:
        if self._configured_tool_format != DEFAULT_VLLM_TOOL_FORMAT:
            return self._configured_tool_format
        inferred = preferred_tool_format_for_model(model)
        return inferred or "native"

    def _execute_tool_calls(
        self,
        tool_calls: list[_VLLMToolCall],
        *,
        request: ProviderStreamRequest,
        stop_requested: Callable[[], bool] | None,
    ) -> list[dict[str, str]]:
        backend_tool_names = {tool.name for tool in request.backend_tools}
        tool_messages: list[dict[str, str]] = []
        for call in tool_calls:
            if stop_requested and stop_requested():
                break
            LOGGER.info("tool_call_requested name=%s arguments=%s", call.name, json.dumps(call.arguments, ensure_ascii=False))
            result = ""
            try:
                if request.backend_tool_callback is not None and call.name in backend_tool_names:
                    result = str(request.backend_tool_callback(call.name, dict(call.arguments), stop_requested))
                elif call.name in REMOTE_FILE_TOOL_NAMES:
                    if not request.allow_remote_file_tools or request.remote_tool_callback is None:
                        result = format_tool_error_result(
                            call.name,
                            f"{call.name} is not enabled for this conversation.",
                            status="tool_unavailable",
                        )
                    else:
                        result = str(request.remote_tool_callback(call.name, dict(call.arguments), stop_requested))
                else:
                    result = format_tool_error_result(call.name, f"Unknown tool: {call.name}", status="unknown_tool")
            except Exception as exc:
                LOGGER.warning("tool_call_failed name=%s error=%s", call.name, exc)
                result = format_tool_error_result(call.name, exc)
            LOGGER.info("tool_result_returned name=%s chars=%s", call.name, len(result))
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.call_id,
                    "content": _truncate_tool_text(result),
                }
            )
        return tool_messages

    def _request_json(self, method: str, path: str, *, timeout: float) -> dict[str, Any]:
        url = self._url(path)
        headers = self._build_headers(content_type=None, accept="application/json")
        http_request = urllib.request.Request(url, headers=headers, method=method)
        log_web_request(LOGGER, method=method, url=url, detail="purpose=request_json")
        try:
            with urllib.request.urlopen(http_request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise LLMProviderError(_http_error_message(exc, default_prefix="vLLM HTTP error")) from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach vLLM.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "vLLM request failed.") from exc
        if not raw.strip():
            return {}
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMProviderError(f"vLLM returned malformed JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise LLMProviderError("vLLM returned a non-object JSON payload.")
        return payload

    def _build_headers(self, *, content_type: str | None, accept: str | None) -> dict[str, str]:
        headers = {"User-Agent": "openai-workspace-client/1.0"}
        if content_type:
            headers["Content-Type"] = content_type
        if accept:
            headers["Accept"] = accept
        token = str(self._config.api_key or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _url(self, path: str) -> str:
        return _normalize_base_url(self._config.base_url) + "/v1" + path

    @staticmethod
    def _build_messages(
        request: ProviderStreamRequest,
        *,
        source_messages: list[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if request.instructions.strip():
            messages.append({"role": "system", "content": request.instructions.strip()})
        input_messages = source_messages if source_messages is not None else request.messages
        for message in input_messages:
            role = str(message.get("role") or "").strip().lower()
            if role not in {"system", "user", "assistant"}:
                continue
            content = str(message.get("content") or "")
            if not content and role != "assistant":
                continue
            messages.append({"role": role, "content": content})
        latest = request.latest_user_text.strip()
        if latest and (not messages or messages[-1].get("role") != "user" or messages[-1].get("content") != latest):
            messages.append({"role": "user", "content": latest})
        return messages


class VLLMPoolProvider:
    def __init__(self, configs: tuple[VLLMProviderConfig, ...]) -> None:
        normalized_configs = tuple(configs) or (VLLMProviderConfig(),)
        self._providers = tuple(VLLMProvider(config) for config in normalized_configs)
        self._configs = normalized_configs

    def capabilities(self) -> ProviderCapabilities:
        capabilities = [provider.capabilities() for provider in self._providers]
        return ProviderCapabilities(
            provider_name="vllm",
            supports_remote_threads=any(item.supports_remote_threads for item in capabilities),
            supports_response_retrieval=any(item.supports_response_retrieval for item in capabilities),
            supports_usage_metrics=any(item.supports_usage_metrics for item in capabilities),
            supports_reasoning_effort=any(item.supports_reasoning_effort for item in capabilities),
            supports_web_search=any(item.supports_web_search for item in capabilities),
            supports_model_inventory=any(item.supports_model_inventory for item in capabilities),
            supports_model_unload=any(item.supports_model_unload for item in capabilities),
        )

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        raise LLMProviderError("The configured vLLM backends do not support response retrieval.")

    def list_models(self) -> list[str]:
        ordered: list[str] = []
        for provider in self._providers:
            try:
                models = provider.list_models()
            except Exception:
                continue
            for model in models:
                normalized = str(model or "").strip()
                if normalized and normalized not in ordered:
                    ordered.append(normalized)
        return ordered

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        candidate_indices = self._candidate_provider_indices(request)
        if not candidate_indices:
            candidate_indices = tuple(range(len(self._providers)))
        last_error: Exception | None = None
        attempted_labels: list[str] = []
        for provider_index in candidate_indices:
            attempted_labels.append(_backend_label(self._configs[provider_index], provider_index))
            provider = self._providers[provider_index]
            yielded_event = False
            try:
                for event in provider.stream_response(request, stop_requested=stop_requested):
                    yielded_event = True
                    yield event
                return
            except Exception as exc:
                if yielded_event:
                    raise
                last_error = exc
                continue
        if last_error is not None:
            labels = ", ".join(attempted_labels)
            raise LLMProviderError(
                f"All candidate vLLM backends failed before starting a response"
                f" ({labels or 'none'}); last error: {last_error}"
            ) from last_error

    def _candidate_provider_indices(self, request: ProviderStreamRequest) -> tuple[int, ...]:
        model = str(request.model or "").strip()
        if not model:
            raise LLMProviderError("A model name is required.")
        indices: list[int] = []
        for index, provider in enumerate(self._providers):
            try:
                models = provider.list_models()
            except Exception:
                continue
            if model in {str(item or "").strip() for item in models}:
                indices.append(index)
        return tuple(indices)


def _backend_label(config: VLLMProviderConfig, index: int) -> str:
    name = str(config.name or "").strip()
    base_url = str(config.base_url or "").strip()
    if name and base_url:
        return f"{name}={base_url}"
    return name or base_url or f"backend_{index + 1}"


def _normalize_base_url(base_url: str) -> str:
    normalized = str(base_url or "").strip().rstrip("/")
    if not normalized:
        return DEFAULT_VLLM_BASE_URL
    if normalized.endswith("/v1"):
        normalized = normalized[: -len("/v1")]
    return normalized or DEFAULT_VLLM_BASE_URL


def _normalize_tool_format(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in {"", "none"}:
        return DEFAULT_VLLM_TOOL_FORMAT
    if normalized == "harmony":
        return OPENAI_HARMONY_TOOL_FORMAT
    if normalized in {DEFAULT_VLLM_TOOL_FORMAT, "native", OPENAI_HARMONY_TOOL_FORMAT, XML_TOOL_FORMAT}:
        return normalized
    return DEFAULT_VLLM_TOOL_FORMAT


def _iter_sse_payloads(response: Any, *, stop_requested: Callable[[], bool] | None) -> Iterable[dict[str, Any]]:
    data_lines: list[str] = []
    while True:
        if stop_requested and stop_requested():
            return
        raw_line = response.readline()
        if not raw_line:
            if data_lines:
                payload = _parse_sse_data_lines(data_lines)
                if payload is not None:
                    yield payload
            return
        line = raw_line.decode("utf-8", errors="replace").rstrip("\r\n")
        if not line:
            payload = _parse_sse_data_lines(data_lines)
            data_lines = []
            if payload is None:
                continue
            yield payload
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].lstrip())


def _parse_sse_data_lines(lines: list[str]) -> dict[str, Any] | None:
    if not lines:
        return None
    text = "\n".join(lines).strip()
    if not text or text == "[DONE]":
        return None
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise LLMProviderError(f"vLLM returned malformed streaming JSON: {exc}") from exc
    if not isinstance(payload, dict):
        return None
    return payload


def _extract_delta_content(delta: dict[str, Any]) -> list[str]:
    content = delta.get("content")
    if isinstance(content, str):
        return [content]
    if not isinstance(content, list):
        return []
    chunks: list[str] = []
    for item in content:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "")
        if text:
            chunks.append(text)
    return chunks


def _extract_delta_thinking(delta: dict[str, Any]) -> list[str]:
    chunks: list[str] = []
    for key in ("reasoning_content", "reasoning", "thinking"):
        value = delta.get(key)
        if isinstance(value, str) and value:
            chunks.append(value)
    return chunks


def _split_leading_think_block(text: str) -> tuple[str, str]:
    value = str(text or "")
    stripped = value.lstrip()
    if not stripped.startswith("<think>"):
        return "", value
    end_index = stripped.find("</think>")
    if end_index < 0:
        return "", value
    thinking = stripped[len("<think>") : end_index].strip()
    remainder = stripped[end_index + len("</think>") :].lstrip()
    return thinking, remainder


def _merge_native_tool_call_deltas(
    buffers: dict[int, _NativeToolCallBuffer],
    raw_tool_calls: list[dict[str, Any]],
) -> None:
    for raw_call in raw_tool_calls:
        if not isinstance(raw_call, dict):
            continue
        index = _safe_int(raw_call.get("index"))
        if index is None:
            index = len(buffers)
        buffer = buffers.setdefault(index, _NativeToolCallBuffer(call_id=uuid.uuid4().hex))
        call_id = _clean_optional_text(raw_call.get("id"))
        if call_id:
            buffer.call_id = call_id
        function = raw_call.get("function")
        if not isinstance(function, dict):
            continue
        name = _clean_optional_text(function.get("name"))
        if name:
            buffer.name_parts.append(name)
        arguments = function.get("arguments")
        if arguments is not None:
            buffer.argument_parts.append(str(arguments))


def _finalize_native_tool_calls(buffers: dict[int, _NativeToolCallBuffer]) -> list[_VLLMToolCall]:
    calls: list[_VLLMToolCall] = []
    for index in sorted(buffers):
        buffer = buffers[index]
        name = "".join(buffer.name_parts).strip()
        if not name:
            continue
        raw_arguments = "".join(buffer.argument_parts).strip()
        arguments = _parse_json_arguments(raw_arguments)
        calls.append(
            _VLLMToolCall(
                call_id=buffer.call_id,
                name=name,
                arguments=arguments,
            )
        )
    return calls


def _assistant_message_with_tool_calls(content: str, tool_calls: list[_VLLMToolCall]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": content or "",
        "tool_calls": [
            {
                "id": call.call_id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in tool_calls
        ],
    }


def _parse_json_arguments(text: str) -> dict[str, Any]:
    if not text:
        return {}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return dict(payload) if isinstance(payload, dict) else {}


def _tool_payload_to_native_spec(payload: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": str(payload.get("name") or ""),
            "description": str(payload.get("description") or ""),
            "parameters": dict(payload.get("parameters_json_schema") or {}),
        },
    }


def _usage_payload(value: object) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    fields = {
        "input_tokens": value.get("prompt_tokens"),
        "output_tokens": value.get("completion_tokens"),
        "total_tokens": value.get("total_tokens"),
    }
    payload: dict[str, int] = {}
    for key, raw in fields.items():
        numeric = _safe_int(raw)
        if numeric is not None:
            payload[key] = numeric
    return payload or None


def _classify_tool_phase(tool_calls: list[_VLLMToolCall]) -> str:
    if any(call.name in {"agent.consult", "agent.address"} for call in tool_calls):
        return "consulting_agent"
    return "running_tools"


def _truncate_tool_text(text: str, *, limit: int = 12000) -> str:
    normalized = str(text or "").strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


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


def _http_error_message(exc: urllib.error.HTTPError, *, default_prefix: str) -> str:
    body = ""
    try:
        body = exc.read().decode("utf-8", errors="replace").strip()
    except Exception:
        body = ""
    if body:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, dict):
            error = payload.get("error")
            if isinstance(error, dict):
                message = _clean_optional_text(error.get("message"))
                if message:
                    return message
            message = _clean_optional_text(payload.get("message"))
            if message:
                return message
        return body
    return f"{default_prefix} {exc.code}"


__all__ = [
    "DEFAULT_VLLM_BASE_URL",
    "VLLMPoolProvider",
    "VLLMProvider",
    "VLLMProviderConfig",
]
