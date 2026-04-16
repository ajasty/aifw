from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from app.config import AVAILABLE_MODELS
from backend.logging_utils import get_backend_logger, log_web_request
from executors.tool_support import WEB_SEARCH_TOOL, tool_to_openai_responses_payload

from .base import (
    LLMProviderError,
    ProviderCapabilities,
    ProviderFunctionTool,
    ProviderResponse,
    ProviderStreamEvent,
    ProviderStreamRequest,
    tool_result_was_explicitly_rejected,
)


OPENAI_RESPONSES_URL = "https://api.openai.com/v1/responses"
LOGGER = get_backend_logger("openai")
MAX_BACKEND_TOOL_ROUNDS = 6


class OpenAIProvider:
    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="openai",
            supports_remote_threads=True,
            supports_response_retrieval=True,
            supports_usage_metrics=True,
            supports_reasoning_effort=True,
            supports_web_search=True,
        )

    def list_models(self) -> list[str]:
        return list(AVAILABLE_MODELS)

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        if not request.api_key.strip():
            raise LLMProviderError("No OpenAI API key is configured. Set OPENAI_API_KEY or add it in Settings.")
        if not response_id.strip():
            raise LLMProviderError("A response ID is required to retrieve a stored response.")

        client = _build_openai_client(request.api_key)
        log_web_request(LOGGER, method="GET", url=f"{OPENAI_RESPONSES_URL}/{response_id}", detail="purpose=retrieve_response")
        try:
            response = client.responses.retrieve(response_id)
        except Exception as exc:  # pragma: no cover - network path
            message = getattr(exc, "message", "") or str(exc)
            raise LLMProviderError(message or "Unexpected OpenAI SDK error") from exc
        return ProviderResponse(
            response_id=_clean_optional_text(_get_attr(response, "id")),
            status=str(_get_attr(response, "status") or ""),
            text=_extract_output_text_from_response(response),
            usage=_extract_usage_payload(_get_attr(response, "usage")),
            error_message=_extract_error_message(_get_attr(response, "error")),
            incomplete_reason=_extract_incomplete_reason(_get_attr(response, "incomplete_details")),
        )

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        if not request.api_key.strip():
            raise LLMProviderError("No OpenAI API key is configured. Set OPENAI_API_KEY or add it in Settings.")

        client = _build_openai_client(request.api_key)
        resolved_reasoning_effort = _normalize_reasoning_effort(request.reasoning_effort)
        if request.backend_tools and request.backend_tool_callback is not None:
            yield from self._stream_response_with_backend_tools(
                client,
                request,
                resolved_reasoning_effort=resolved_reasoning_effort,
                stop_requested=stop_requested,
            )
            return
        kwargs: dict[str, object] = {
            "model": request.model,
            "stream": True,
            "store": True,
        }
        if request.previous_response_id:
            kwargs["previous_response_id"] = request.previous_response_id
            kwargs["input"] = request.latest_user_text
        else:
            kwargs["input"] = request.messages
        if request.instructions.strip():
            kwargs["instructions"] = request.instructions
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if resolved_reasoning_effort:
            kwargs["reasoning"] = {"effort": resolved_reasoning_effort}
        if request.allow_web_tools and _should_enable_web_search(resolved_reasoning_effort):
            kwargs["tools"] = [{"type": "web_search"}]
            kwargs["tool_choice"] = "auto"
        detail_parts = [f"model={request.model}"]
        if request.previous_response_id:
            detail_parts.append(f"previous_response_id={request.previous_response_id}")
        if resolved_reasoning_effort:
            detail_parts.append(f"reasoning={resolved_reasoning_effort}")
        if "tools" in kwargs:
            detail_parts.append("tools=web_search")
        log_web_request(LOGGER, method="POST", url=OPENAI_RESPONSES_URL, detail=" ".join(detail_parts))

        stream = None
        try:
            stream = client.responses.create(**kwargs)
            for raw_event in stream:
                if stop_requested and stop_requested():
                    close = getattr(stream, "close", None)
                    if callable(close):
                        close()
                    break
                yield from _normalize_openai_event(raw_event)
        except Exception as exc:  # pragma: no cover - network path
            message = getattr(exc, "message", "") or str(exc)
            raise LLMProviderError(message or "Unexpected OpenAI SDK error") from exc
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()

    def _stream_response_with_backend_tools(
        self,
        client: object,
        request: ProviderStreamRequest,
        *,
        resolved_reasoning_effort: str | None,
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[ProviderStreamEvent]:
        input_payload: str | list[dict[str, object]] = (
            request.latest_user_text if request.previous_response_id else list(request.messages)
        )
        previous_response_id = request.previous_response_id
        productive_tool_rounds = 0
        round_index = 0

        while True:
            current_round_index = round_index
            round_index += 1
            kwargs, tool_names = _build_openai_request_kwargs(
                request,
                resolved_reasoning_effort=resolved_reasoning_effort,
                input_payload=input_payload,
                previous_response_id=previous_response_id,
                include_backend_tools=True,
            )
            detail_parts = [f"model={request.model}"]
            if previous_response_id:
                detail_parts.append(f"previous_response_id={previous_response_id}")
            if resolved_reasoning_effort:
                detail_parts.append(f"reasoning={resolved_reasoning_effort}")
            if tool_names:
                detail_parts.append(f"tools={','.join(tool_names)}")
            detail_parts.append(f"backend_tool_round={current_round_index + 1}")
            log_web_request(LOGGER, method="POST", url=OPENAI_RESPONSES_URL, detail=" ".join(detail_parts))

            stream = None
            round_text = ""
            response_id: str | None = None
            usage_payload: dict[str, int] | None = None
            response_completed = False
            incomplete_reason: str | None = None

            try:
                stream = client.responses.create(**kwargs)
                for raw_event in stream:
                    if stop_requested and stop_requested():
                        close = getattr(stream, "close", None)
                        if callable(close):
                            close()
                        return

                    event_type = str(_get_attr(raw_event, "type") or "")
                    if event_type == "response.created":
                        response = _get_attr(raw_event, "response")
                        response_id = _clean_optional_text(_get_attr(response, "id")) or response_id
                        if current_round_index == 0:
                            yield ProviderStreamEvent(
                                type="response.created",
                                response_id=response_id,
                                phase="thinking",
                            )
                        else:
                            yield ProviderStreamEvent(
                                type="progress",
                                response_id=response_id,
                                phase="thinking",
                            )
                    elif event_type == "response.output_text.delta":
                        delta = str(_get_attr(raw_event, "delta") or "")
                        if delta:
                            round_text += delta
                    elif event_type == "response.output_text.done":
                        final_chunk = str(_get_attr(raw_event, "text") or "")
                        if final_chunk:
                            round_text = final_chunk
                    elif event_type == "response.completed":
                        response = _get_attr(raw_event, "response")
                        response_completed = True
                        response_id = _clean_optional_text(_get_attr(response, "id")) or response_id
                        round_text = _prefer_longer_text(round_text, _extract_output_text_from_response(response))
                        usage_payload = _extract_usage_payload(_get_attr(response, "usage")) or usage_payload
                    elif event_type == "response.incomplete":
                        response = _get_attr(raw_event, "response")
                        response_id = _clean_optional_text(_get_attr(response, "id")) or response_id
                        round_text = _prefer_longer_text(round_text, _extract_output_text_from_response(response))
                        usage_payload = _extract_usage_payload(_get_attr(response, "usage")) or usage_payload
                        incomplete_reason = _extract_incomplete_reason(_get_attr(response, "incomplete_details")) or "unknown_reason"
                    elif event_type == "response.failed":
                        response = _get_attr(raw_event, "response")
                        raise LLMProviderError(
                            _extract_error_message(_get_attr(response, "error")) or "Response failed"
                        )
                    elif event_type == "error":
                        error = _get_attr(raw_event, "error")
                        raise LLMProviderError(
                            _extract_error_message(error)
                            or str(_get_attr(raw_event, "message") or "Unknown streaming error")
                        )
                    elif "web_search" in event_type:
                        yield ProviderStreamEvent(type="progress", response_id=response_id, phase="searching_web")
                    elif "reasoning" in event_type:
                        yield ProviderStreamEvent(type="progress", response_id=response_id, phase="thinking")
                    elif "function_call" in event_type or "tool_call" in event_type:
                        yield ProviderStreamEvent(type="progress", response_id=response_id, phase="running_tools")
            except Exception as exc:  # pragma: no cover - network path
                message = getattr(exc, "message", "") or str(exc)
                raise LLMProviderError(message or "Unexpected OpenAI SDK error") from exc
            finally:
                close = getattr(stream, "close", None)
                if callable(close):
                    close()

            if incomplete_reason is not None:
                raise LLMProviderError(f"Response incomplete: {incomplete_reason}")
            if not response_completed:
                raise LLMProviderError("Response stream ended before a completed event was received.")
            if not response_id:
                raise LLMProviderError("OpenAI did not return a response ID for the tool-enabled response.")

            finalized = _retrieve_raw_response(client, response_id)
            finalized_status = str(_get_attr(finalized, "status") or "").strip().lower()
            finalized_text = _prefer_longer_text(round_text, _extract_output_text_from_response(finalized))
            usage_payload = _extract_usage_payload(_get_attr(finalized, "usage")) or usage_payload
            if finalized_status == "failed":
                raise LLMProviderError(_extract_error_message(_get_attr(finalized, "error")) or "Response failed")
            if finalized_status == "incomplete":
                raise LLMProviderError(
                    f"Response incomplete: {_extract_incomplete_reason(_get_attr(finalized, 'incomplete_details')) or 'unknown_reason'}"
                )

            function_calls = _extract_function_calls_from_response(finalized)
            if function_calls:
                if stop_requested and stop_requested():
                    return
                yield ProviderStreamEvent(type="progress", response_id=response_id, phase=_classify_backend_tool_phase(function_calls))
                input_payload = _build_function_call_outputs(
                    function_calls,
                    request=request,
                    stop_requested=stop_requested,
                )
                if input_payload and not all(
                    tool_result_was_explicitly_rejected(str(item.get("output") or ""))
                    for item in input_payload
                ):
                    productive_tool_rounds += 1
                    if productive_tool_rounds > MAX_BACKEND_TOOL_ROUNDS:
                        raise LLMProviderError("OpenAI exceeded the maximum number of backend tool rounds.")
                previous_response_id = response_id
                continue

            if finalized_text:
                yield ProviderStreamEvent(
                    type="response.output_text.delta",
                    response_id=response_id,
                    delta=finalized_text,
                    phase="streaming",
                )
            yield ProviderStreamEvent(
                type="response.completed",
                response_id=response_id,
                text=finalized_text,
                usage=usage_payload,
                phase="finalizing",
            )
            return


def _build_openai_client(api_key: str):
    try:
        from openai import OpenAI
    except ImportError as exc:  # pragma: no cover - environment-specific
        raise LLMProviderError("The official OpenAI Python SDK is not installed. Install the `openai` package.") from exc
    return OpenAI(api_key=api_key)


@dataclass(slots=True, frozen=True)
class _OpenAIFunctionCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


def _build_openai_request_kwargs(
    request: ProviderStreamRequest,
    *,
    resolved_reasoning_effort: str | None,
    input_payload: str | list[dict[str, object]],
    previous_response_id: str | None,
    include_backend_tools: bool,
) -> tuple[dict[str, object], list[str]]:
    kwargs: dict[str, object] = {
        "model": request.model,
        "input": input_payload,
        "stream": True,
        "store": True,
    }
    if previous_response_id:
        kwargs["previous_response_id"] = previous_response_id
    if request.instructions.strip():
        kwargs["instructions"] = request.instructions
    if request.temperature is not None:
        kwargs["temperature"] = request.temperature
    if resolved_reasoning_effort:
        kwargs["reasoning"] = {"effort": resolved_reasoning_effort}

    tool_specs: list[dict[str, object]] = []
    tool_names: list[str] = []
    if request.allow_web_tools and _should_enable_web_search(resolved_reasoning_effort):
        tool_specs.append(tool_to_openai_responses_payload(WEB_SEARCH_TOOL))
        tool_names.append(WEB_SEARCH_TOOL.name)
    if include_backend_tools and request.backend_tools and request.backend_tool_callback is not None:
        for tool in request.backend_tools:
            tool_specs.append(_provider_function_tool_to_openai(tool))
            tool_names.append(tool.name)
    if tool_specs:
        kwargs["tools"] = tool_specs
        kwargs["tool_choice"] = "auto"
    return kwargs, tool_names


def _provider_function_tool_to_openai(tool: ProviderFunctionTool) -> dict[str, object]:
    return tool_to_openai_responses_payload(tool)


def _retrieve_raw_response(client: object, response_id: str) -> object:
    log_web_request(LOGGER, method="GET", url=f"{OPENAI_RESPONSES_URL}/{response_id}", detail="purpose=retrieve_response_raw")
    try:
        return client.responses.retrieve(response_id)
    except Exception as exc:  # pragma: no cover - network path
        message = getattr(exc, "message", "") or str(exc)
        raise LLMProviderError(message or "Unexpected OpenAI SDK error") from exc


def _extract_function_calls_from_response(response: object) -> list[_OpenAIFunctionCall]:
    output = _get_attr(response, "output")
    if not isinstance(output, list):
        return []
    calls: list[_OpenAIFunctionCall] = []
    for item in output:
        item_type = str(_get_attr(item, "type") or "").strip().lower()
        if item_type not in {"function_call", "custom_tool_call"}:
            continue
        name = _clean_optional_text(_get_attr(item, "name"))
        call_id = _clean_optional_text(_get_attr(item, "call_id")) or _clean_optional_text(_get_attr(item, "id"))
        if not name or not call_id:
            continue
        calls.append(
            _OpenAIFunctionCall(
                call_id=call_id,
                name=name,
                arguments=_parse_function_call_arguments(_get_attr(item, "arguments")),
            )
        )
    return calls


def _parse_function_call_arguments(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if value is None:
        return {}
    text = str(value).strip()
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return {}
    return dict(parsed) if isinstance(parsed, dict) else {}


def _build_function_call_outputs(
    function_calls: list[_OpenAIFunctionCall],
    *,
    request: ProviderStreamRequest,
    stop_requested: Callable[[], bool] | None,
) -> list[dict[str, str]]:
    outputs: list[dict[str, str]] = []
    for call in function_calls:
        if stop_requested and stop_requested():
            break
        LOGGER.info("tool_call_requested name=%s arguments=%s", call.name, json.dumps(call.arguments, ensure_ascii=False))
        result = ""
        try:
            if request.backend_tool_callback is None:
                result = f"Tool {call.name} is not available."
            else:
                result = str(request.backend_tool_callback(call.name, dict(call.arguments), stop_requested))
        except Exception as exc:
            LOGGER.warning("tool_call_failed name=%s error=%s", call.name, exc)
            result = f"Tool {call.name} failed: {exc}"
        LOGGER.info("tool_result_returned name=%s chars=%s", call.name, len(result))
        outputs.append(
            {
                "type": "function_call_output",
                "call_id": call.call_id,
                "output": result,
            }
        )
    return outputs


def _classify_backend_tool_phase(function_calls: list[_OpenAIFunctionCall]) -> str:
    if any(call.name in {"agent.consult", "agent.address"} for call in function_calls):
        return "consulting_agent"
    return "running_tools"


def _prefer_longer_text(current_text: str, candidate_text: str) -> str:
    current = current_text or ""
    candidate = candidate_text or ""
    return candidate if len(candidate) >= len(current) else current


def _normalize_openai_event(raw_event: object) -> Iterable[ProviderStreamEvent]:
    event_type = str(_get_attr(raw_event, "type") or "")
    if event_type == "response.created":
        response = _get_attr(raw_event, "response")
        yield ProviderStreamEvent(
            type="response.created",
            response_id=_clean_optional_text(_get_attr(response, "id")),
            phase="thinking",
        )
        return
    if event_type == "response.output_text.delta":
        delta = str(_get_attr(raw_event, "delta") or "")
        if delta:
            yield ProviderStreamEvent(type="response.output_text.delta", delta=delta, phase="streaming")
        return
    if event_type == "response.output_text.done":
        yield ProviderStreamEvent(
            type="response.output_text.done",
            text=str(_get_attr(raw_event, "text") or ""),
            phase="streaming",
        )
        return
    if event_type == "response.output_item.done":
        item = _get_attr(raw_event, "item")
        item_text = _extract_output_text_from_output_item(item)
        item_type = str(_get_attr(item, "type") or "").lower()
        if item_text:
            yield ProviderStreamEvent(type="response.output_text.done", text=item_text, phase="streaming")
        elif item_type == "web_search_call":
            yield ProviderStreamEvent(type="progress", phase="searching_web")
        elif item_type == "reasoning":
            yield ProviderStreamEvent(type="progress", phase="thinking")
        return
    if event_type == "response.content_part.done":
        part = _get_attr(raw_event, "part")
        part_type = str(_get_attr(part, "type") or "").lower()
        if part_type == "output_text":
            part_text = str(_get_attr(part, "text") or "")
            if part_text:
                yield ProviderStreamEvent(type="response.output_text.done", text=part_text, phase="streaming")
        elif "reasoning" in part_type:
            yield ProviderStreamEvent(type="progress", phase="thinking")
        return
    if event_type == "response.completed":
        response = _get_attr(raw_event, "response")
        yield ProviderStreamEvent(
            type="response.completed",
            response_id=_clean_optional_text(_get_attr(response, "id")),
            text=_extract_output_text_from_response(response),
            usage=_extract_usage_payload(_get_attr(response, "usage")),
            phase="finalizing",
        )
        return
    if event_type == "response.incomplete":
        response = _get_attr(raw_event, "response")
        yield ProviderStreamEvent(
            type="response.incomplete",
            response_id=_clean_optional_text(_get_attr(response, "id")),
            text=_extract_output_text_from_response(response),
            usage=_extract_usage_payload(_get_attr(response, "usage")),
            incomplete_reason=_extract_incomplete_reason(_get_attr(response, "incomplete_details")),
            phase="finalizing",
        )
        return
    if event_type == "response.failed":
        response = _get_attr(raw_event, "response")
        yield ProviderStreamEvent(
            type="response.failed",
            response_id=_clean_optional_text(_get_attr(response, "id")),
            error_message=_extract_error_message(_get_attr(response, "error")) or "Response failed",
            phase="finalizing",
        )
        return
    if event_type == "error":
        error = _get_attr(raw_event, "error")
        yield ProviderStreamEvent(
            type="error",
            error_message=_extract_error_message(error) or str(_get_attr(raw_event, "message") or "Unknown streaming error"),
            phase="finalizing",
        )
        return
    if "web_search" in event_type:
        yield ProviderStreamEvent(type="progress", phase="searching_web")
        return
    if "reasoning" in event_type:
        yield ProviderStreamEvent(type="progress", phase="thinking")


def _get_attr(value: object, name: str) -> str | object | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _extract_usage_payload(value: object) -> dict[str, int] | None:
    if value is None:
        return None
    fields = [
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "input_cached_tokens",
        "input_audio_tokens",
        "output_audio_tokens",
    ]
    payload: dict[str, int] = {}
    for field_name in fields:
        field_value = _get_attr(value, field_name)
        try:
            numeric = int(field_value)
        except (TypeError, ValueError):
            continue
        payload[field_name] = numeric
    return payload or None


def _extract_output_text_from_output_item(item: object) -> str:
    if item is None:
        return ""
    item_type = _get_attr(item, "type")
    role = _get_attr(item, "role")
    if item_type != "message" or role != "assistant":
        return ""
    content = _get_attr(item, "content")
    if not isinstance(content, list):
        return ""
    chunks: list[str] = []
    for part in content:
        if _get_attr(part, "type") != "output_text":
            continue
        text = _get_attr(part, "text")
        if text:
            chunks.append(str(text))
    return "".join(chunks).strip()


def _extract_output_text_from_response(response: object) -> str:
    output_text = _get_attr(response, "output_text")
    if output_text:
        return str(output_text)
    output = _get_attr(response, "output")
    if not isinstance(output, list):
        return ""
    chunks: list[str] = []
    for item in output:
        item_text = _extract_output_text_from_output_item(item)
        if item_text:
            chunks.append(item_text)
    return "\n\n".join(chunk for chunk in chunks if chunk).strip()


def _extract_error_message(error: object) -> str | None:
    message = _clean_optional_text(_get_attr(error, "message"))
    if message:
        return message
    return _clean_optional_text(error)


def _extract_incomplete_reason(details: object) -> str | None:
    return _clean_optional_text(_get_attr(details, "reason"))


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_reasoning_effort(reasoning_effort: str | None) -> str | None:
    normalized_effort = (reasoning_effort or "").strip().lower()
    return normalized_effort or None


def _should_enable_web_search(reasoning_effort: str | None) -> bool:
    return reasoning_effort != "minimal"
