from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from backend.logging_utils import get_backend_logger, log_web_request

from .base import (
    LLMProviderError,
    ProviderCapabilities,
    ProviderFunctionTool,
    ProviderResponse,
    ProviderStreamEvent,
    ProviderStreamRequest,
)


DEFAULT_EXTERNAL_BASE_URL = "http://127.0.0.1:8080"
DEFAULT_EXTERNAL_TOOL_FORMAT = "auto"
LOGGER = get_backend_logger("external")
_REMOTE_FILE_TOOL_NAMES = (
    "file.read",
    "file.write",
    "file.mkdir",
    "file.move",
    "file.patch",
    "file.list",
    "file.classify",
    "file.stat",
    "file.search_text",
)
_OPENAI_HARMONY_TOOL_FORMAT = "openai_harmony"
_HARMONY_TOOL_CALL_RE = re.compile(
    r"to=(?P<recipient>functions\.[A-Za-z0-9_.]+)\b(?:(?!<\|message\|>).)*<\|message\|>(?P<body>.*?)(?:<\|call\|>)",
    re.DOTALL,
)


@dataclass(slots=True, frozen=True)
class ExternalProviderConfig:
    base_url: str = DEFAULT_EXTERNAL_BASE_URL
    api_key: str | None = None
    request_timeout_seconds: float = 600.0
    max_tool_rounds: int = 6
    tool_format: str = DEFAULT_EXTERNAL_TOOL_FORMAT


@dataclass(slots=True, frozen=True)
class _ExternalToolCall:
    call_id: str
    name: str
    arguments: dict[str, Any]


@dataclass(slots=True)
class _ExternalParsedEvent:
    type: str
    response_id: str | None = None
    delta: str = ""
    text: str = ""
    usage: dict[str, int] | None = None
    incomplete_reason: str | None = None
    error_message: str | None = None
    phase: str | None = None
    tool_calls: list[_ExternalToolCall] | None = None


@dataclass(slots=True)
class _ExternalRoundResult:
    response_id: str | None = None
    text: str = ""
    usage: dict[str, int] | None = None
    completed: bool = False
    incomplete_reason: str | None = None
    error_message: str | None = None
    tool_calls: list[_ExternalToolCall] | None = None


class ExternalProvider:
    def __init__(self, config: ExternalProviderConfig | None = None) -> None:
        self._config = config or ExternalProviderConfig()
        self._capabilities_cache: ProviderCapabilities | None = None
        self._supports_streaming = True
        self._supports_tools = False
        self._configured_tool_format = _normalize_tool_format(self._config.tool_format)
        self._reported_tool_format = DEFAULT_EXTERNAL_TOOL_FORMAT

    def capabilities(self) -> ProviderCapabilities:
        if self._capabilities_cache is not None:
            return self._capabilities_cache

        try:
            payload = self._request_json(
                "GET",
                "/v1/capabilities",
                auth_token=self._config.api_key,
                timeout=min(self._config.request_timeout_seconds, 30.0),
            )
        except Exception as exc:
            LOGGER.warning("external_provider_capabilities_failed error=%s", exc)
            payload = {}
        self._supports_streaming = _as_bool(payload.get("supports_streaming"), default=True)
        self._supports_tools = _as_bool(payload.get("supports_tools"), default=False)
        self._reported_tool_format = _normalize_tool_format(payload.get("tool_format") or payload.get("tool_protocol"))
        self._capabilities_cache = ProviderCapabilities(
            provider_name="external",
            supports_remote_threads=_as_bool(payload.get("supports_remote_threads"), default=False),
            supports_response_retrieval=_as_bool(payload.get("supports_response_retrieval"), default=False),
            supports_usage_metrics=_as_bool(payload.get("supports_usage_metrics"), default=False),
            supports_reasoning_effort=_as_bool(payload.get("supports_reasoning_effort"), default=False),
            supports_web_search=_as_bool(payload.get("supports_web_search"), default=False),
        )
        return self._capabilities_cache

    def list_models(self) -> list[str]:
        try:
            payload = self._request_json(
                "GET",
                "/v1/models",
                auth_token=self._config.api_key,
                timeout=min(self._config.request_timeout_seconds, 30.0),
            )
        except Exception as exc:
            LOGGER.warning("external_provider_list_models_failed error=%s", exc)
            return []
        models = payload.get("models")
        if not isinstance(models, list):
            return []
        names: list[str] = []
        for item in models:
            if isinstance(item, dict):
                name = str(item.get("id") or item.get("name") or "").strip()
            else:
                name = str(item or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    def _effective_tool_format(self, model: str) -> str:
        if self._reported_tool_format != DEFAULT_EXTERNAL_TOOL_FORMAT:
            return self._reported_tool_format
        if self._configured_tool_format != DEFAULT_EXTERNAL_TOOL_FORMAT:
            return self._configured_tool_format
        normalized_model = str(model or "").strip().lower()
        if normalized_model.startswith("gpt-oss") or "gpt-oss" in normalized_model:
            return _OPENAI_HARMONY_TOOL_FORMAT
        return "native" if self._supports_tools else DEFAULT_EXTERNAL_TOOL_FORMAT

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        if not response_id.strip():
            raise LLMProviderError("A response ID is required to retrieve a stored response.")
        payload = self._request_json(
            "GET",
            f"/v1/responses/{urllib.parse.quote(response_id, safe='')}",
            auth_token=self._resolve_auth_token(request),
            timeout=self._config.request_timeout_seconds,
        )
        return _provider_response_from_payload(payload)

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        capabilities = self.capabilities()
        del capabilities  # cached for side effects

        tools = self._build_tools(request)
        tool_format = self._effective_tool_format(request.model)
        if tools and (self._supports_tools or tool_format == _OPENAI_HARMONY_TOOL_FORMAT):
            yield from self._stream_response_with_tool_loops(
                request,
                tools=tools,
                tool_format=tool_format,
                stop_requested=stop_requested,
            )
            return

        if self._supports_streaming:
            yield from self._stream_simple_response(
                request,
                tools=[],
                tool_format=tool_format,
                stop_requested=stop_requested,
            )
            return

        yield from self._sync_response_as_stream(
            request,
            tools=[],
            tool_format=tool_format,
            stop_requested=stop_requested,
        )

    def _stream_simple_response(
        self,
        request: ProviderStreamRequest,
        *,
        tools: list[dict[str, Any]],
        tool_format: str,
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[ProviderStreamEvent]:
        payload = self._build_payload(
            request,
            tools=tools,
            tool_format=tool_format,
            previous_response_id=request.previous_response_id,
            tool_outputs=[],
        )
        response_id: str | None = None
        for parsed in self._iter_stream_events(
            payload,
            auth_token=self._resolve_auth_token(request),
            stop_requested=stop_requested,
        ):
            if parsed.type == "response.created":
                response_id = parsed.response_id or response_id
                yield ProviderStreamEvent(type="response.created", response_id=response_id, phase="thinking")
            elif parsed.type == "progress":
                yield ProviderStreamEvent(type="progress", response_id=parsed.response_id or response_id, phase=parsed.phase)
            elif parsed.type == "response.output_text.delta":
                yield ProviderStreamEvent(type="response.output_text.delta", response_id=parsed.response_id or response_id, delta=parsed.delta, phase="streaming")
            elif parsed.type == "response.output_text.done":
                yield ProviderStreamEvent(type="response.output_text.done", response_id=parsed.response_id or response_id, text=parsed.text, phase="streaming")
            elif parsed.type == "response.completed":
                yield ProviderStreamEvent(
                    type="response.completed",
                    response_id=parsed.response_id or response_id,
                    text=parsed.text,
                    usage=parsed.usage,
                    phase="finalizing",
                )
                return
            elif parsed.type == "response.incomplete":
                yield ProviderStreamEvent(
                    type="response.incomplete",
                    response_id=parsed.response_id or response_id,
                    text=parsed.text,
                    usage=parsed.usage,
                    incomplete_reason=parsed.incomplete_reason,
                    phase="finalizing",
                )
                return
            elif parsed.type == "response.failed":
                yield ProviderStreamEvent(
                    type="response.failed",
                    response_id=parsed.response_id or response_id,
                    error_message=parsed.error_message or "Response failed",
                    phase="finalizing",
                )
                return
            elif parsed.type == "error":
                yield ProviderStreamEvent(
                    type="error",
                    response_id=parsed.response_id or response_id,
                    error_message=parsed.error_message or "Unknown streaming error",
                    phase="finalizing",
                )
                return
            elif parsed.type == "response.requires_tool_outputs":
                raise LLMProviderError("External provider requested tool outputs, but no tool handling path was available.")
        raise LLMProviderError("Response stream ended before a completed event was received.")

    def _sync_response_as_stream(
        self,
        request: ProviderStreamRequest,
        *,
        tools: list[dict[str, Any]],
        tool_format: str,
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[ProviderStreamEvent]:
        if stop_requested and stop_requested():
            return
        payload = self._build_payload(
            request,
            tools=tools,
            tool_format=tool_format,
            previous_response_id=request.previous_response_id,
            tool_outputs=[],
        )
        result = self._post_sync_response(payload, auth_token=self._resolve_auth_token(request))
        response_id = result.response_id
        if response_id:
            yield ProviderStreamEvent(type="response.created", response_id=response_id, phase="thinking")
        if result.tool_calls:
            raise LLMProviderError("External provider requested tool outputs, but no tool handling path was available.")
        if result.error_message:
            raise LLMProviderError(result.error_message)
        if result.incomplete_reason is not None:
            yield ProviderStreamEvent(
                type="response.incomplete",
                response_id=response_id,
                text=result.text,
                usage=result.usage,
                incomplete_reason=result.incomplete_reason,
                phase="finalizing",
            )
            return
        if result.text:
            yield ProviderStreamEvent(type="response.output_text.delta", response_id=response_id, delta=result.text, phase="streaming")
        yield ProviderStreamEvent(
            type="response.completed",
            response_id=response_id,
            text=result.text,
            usage=result.usage,
            phase="finalizing",
        )

    def _stream_response_with_tool_loops(
        self,
        request: ProviderStreamRequest,
        *,
        tools: list[dict[str, Any]],
        tool_format: str,
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[ProviderStreamEvent]:
        previous_response_id = request.previous_response_id
        tool_outputs: list[dict[str, str]] = []

        for round_index in range(max(1, self._config.max_tool_rounds)):
            if stop_requested and stop_requested():
                return
            payload = self._build_payload(
                request,
                tools=tools,
                tool_format=tool_format,
                previous_response_id=previous_response_id,
                tool_outputs=tool_outputs,
            )

            if self._supports_streaming:
                result = _ExternalRoundResult()
                for parsed in self._iter_stream_events(
                    payload,
                    auth_token=self._resolve_auth_token(request),
                    stop_requested=stop_requested,
                ):
                    if parsed.type == "response.created":
                        result.response_id = parsed.response_id or result.response_id
                        if round_index == 0:
                            yield ProviderStreamEvent(type="response.created", response_id=result.response_id, phase="thinking")
                        else:
                            yield ProviderStreamEvent(type="progress", response_id=result.response_id, phase="thinking")
                    elif parsed.type == "progress":
                        yield ProviderStreamEvent(type="progress", response_id=parsed.response_id or result.response_id, phase=parsed.phase)
                    elif parsed.type == "response.output_text.delta":
                        if parsed.delta:
                            result.text += parsed.delta
                    elif parsed.type == "response.output_text.done":
                        if parsed.text:
                            result.text = parsed.text
                    elif parsed.type == "response.completed":
                        result.completed = True
                        result.response_id = parsed.response_id or result.response_id
                        result.text = _prefer_longer_text(result.text, parsed.text)
                        result.usage = parsed.usage or result.usage
                    elif parsed.type == "response.incomplete":
                        result.response_id = parsed.response_id or result.response_id
                        result.text = _prefer_longer_text(result.text, parsed.text)
                        result.usage = parsed.usage or result.usage
                        result.incomplete_reason = parsed.incomplete_reason or "unknown_reason"
                    elif parsed.type == "response.requires_tool_outputs":
                        result.response_id = parsed.response_id or result.response_id
                        result.usage = parsed.usage or result.usage
                        result.tool_calls = parsed.tool_calls or []
                    elif parsed.type == "response.failed":
                        raise LLMProviderError(parsed.error_message or "Response failed")
                    elif parsed.type == "error":
                        raise LLMProviderError(parsed.error_message or "Unknown streaming error")
            else:
                result = self._post_sync_response(payload, auth_token=self._resolve_auth_token(request))
                if result.response_id:
                    if round_index == 0:
                        yield ProviderStreamEvent(type="response.created", response_id=result.response_id, phase="thinking")
                    else:
                        yield ProviderStreamEvent(type="progress", response_id=result.response_id, phase="thinking")

            if stop_requested and stop_requested():
                return
            if result.error_message:
                raise LLMProviderError(result.error_message)
            if result.incomplete_reason is not None:
                raise LLMProviderError(f"Response incomplete: {result.incomplete_reason}")
            if tool_format == _OPENAI_HARMONY_TOOL_FORMAT and not result.tool_calls:
                harmony_calls = _extract_harmony_tool_calls(result.text, tools)
                if harmony_calls:
                    result.tool_calls = harmony_calls
            if result.tool_calls:
                if round_index + 1 >= max(1, self._config.max_tool_rounds):
                    raise LLMProviderError("External provider exceeded the maximum number of tool rounds.")
                previous_response_id = result.response_id or previous_response_id
                yield ProviderStreamEvent(
                    type="progress",
                    response_id=previous_response_id,
                    phase=_classify_tool_phase(result.tool_calls),
                )
                tool_outputs = self._build_tool_outputs(
                    result.tool_calls,
                    request=request,
                    tools=tools,
                    tool_format=tool_format,
                    stop_requested=stop_requested,
                )
                continue
            if not result.completed:
                raise LLMProviderError("Response stream ended before a completed event was received.")
            if result.text:
                yield ProviderStreamEvent(
                    type="response.output_text.delta",
                    response_id=result.response_id,
                    delta=result.text,
                    phase="streaming",
                )
            yield ProviderStreamEvent(
                type="response.completed",
                response_id=result.response_id,
                text=result.text,
                usage=result.usage,
                phase="finalizing",
            )
            return

        raise LLMProviderError("External provider exceeded the maximum number of tool rounds.")

    def _build_payload(
        self,
        request: ProviderStreamRequest,
        *,
        tools: list[dict[str, Any]],
        tool_format: str,
        previous_response_id: str | None,
        tool_outputs: list[dict[str, str]],
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": request.model,
            "messages": list(request.messages),
            "latest_user_text": request.latest_user_text,
            "instructions": request.instructions,
            "metadata": {
                "client": "openai_workspace_client",
                "conversation_id": request.conversation_id,
                "assistant_message_id": request.assistant_message_id,
            },
        }
        if request.temperature is not None:
            payload["temperature"] = request.temperature
        if request.reasoning_effort:
            payload["reasoning_effort"] = request.reasoning_effort
        if previous_response_id:
            payload["previous_response_id"] = previous_response_id
        if request.conversation_id is not None:
            payload["conversation_id"] = request.conversation_id
        if request.assistant_message_id is not None:
            payload["assistant_message_id"] = request.assistant_message_id
        if tools:
            payload["tools"] = _decorate_tools_for_transport(tools, tool_format=tool_format)
        if tool_format and tool_format != DEFAULT_EXTERNAL_TOOL_FORMAT:
            payload["tool_format"] = tool_format
        if tool_outputs:
            payload["tool_outputs"] = tool_outputs
        return payload

    def _build_tools(self, request: ProviderStreamRequest) -> list[dict[str, Any]]:
        tools: list[dict[str, Any]] = []
        if request.backend_tools and request.backend_tool_callback is not None:
            tools.extend(
                {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters_json_schema": dict(tool.parameters_json_schema),
                }
                for tool in request.backend_tools
            )
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            tools.extend(_remote_file_tools())
        return tools

    def _build_tool_outputs(
        self,
        tool_calls: list[_ExternalToolCall],
        *,
        request: ProviderStreamRequest,
        tools: list[dict[str, Any]],
        tool_format: str,
        stop_requested: Callable[[], bool] | None,
    ) -> list[dict[str, str]]:
        outputs: list[dict[str, str]] = []
        harmony_name_by_tool_name = _harmony_name_by_tool_name(tools)
        for call in tool_calls:
            if stop_requested and stop_requested():
                break
            LOGGER.info("tool_call_requested name=%s arguments=%s", call.name, json.dumps(call.arguments, ensure_ascii=False))
            result = ""
            try:
                if call.name in _REMOTE_FILE_TOOL_NAMES:
                    if request.remote_tool_callback is None:
                        result = f"Tool {call.name} is not available."
                    else:
                        result = str(request.remote_tool_callback(call.name, dict(call.arguments), stop_requested))
                elif request.backend_tool_callback is None:
                    result = f"Tool {call.name} is not available."
                else:
                    result = str(request.backend_tool_callback(call.name, dict(call.arguments), stop_requested))
            except Exception as exc:
                LOGGER.warning("tool_call_failed name=%s error=%s", call.name, exc)
                result = f"Tool {call.name} failed: {exc}"
            LOGGER.info("tool_result_returned name=%s chars=%s", call.name, len(result))
            output_payload = {"tool_call_id": call.call_id, "output": result}
            if tool_format == _OPENAI_HARMONY_TOOL_FORMAT:
                output_payload["tool_name"] = call.name
                harmony_name = harmony_name_by_tool_name.get(call.name)
                if harmony_name:
                    output_payload["harmony_name"] = harmony_name
                    output_payload["recipient"] = f"functions.{harmony_name}"
            outputs.append(output_payload)
        return outputs

    def _post_sync_response(self, payload: dict[str, Any], *, auth_token: str | None) -> _ExternalRoundResult:
        response_payload = self._request_json(
            "POST",
            "/v1/responses",
            body=payload,
            auth_token=auth_token,
            timeout=self._config.request_timeout_seconds,
        )
        return _round_result_from_sync_payload(response_payload)

    def _iter_stream_events(
        self,
        payload: dict[str, Any],
        *,
        auth_token: str | None,
        stop_requested: Callable[[], bool] | None,
    ) -> Iterable[_ExternalParsedEvent]:
        url = self._url("/v1/responses/stream")
        request = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=self._build_headers(auth_token=auth_token, content_type="application/json", accept="application/x-ndjson"),
            method="POST",
        )
        log_web_request(LOGGER, method="POST", url=url, detail=f"model={payload.get('model')}")
        try:
            with urllib.request.urlopen(request, timeout=self._config.request_timeout_seconds) as response:
                while True:
                    if stop_requested and stop_requested():
                        return
                    raw_line = response.readline()
                    if not raw_line:
                        break
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if not line:
                        continue
                    try:
                        payload_json = json.loads(line)
                    except json.JSONDecodeError as exc:
                        raise LLMProviderError(f"External provider returned malformed JSON: {exc}") from exc
                    if not isinstance(payload_json, dict):
                        continue
                    parsed = _parsed_event_from_payload(payload_json)
                    if parsed is not None:
                        yield parsed
        except urllib.error.HTTPError as exc:
            raise LLMProviderError(_http_error_message(exc, default_prefix="External provider HTTP error")) from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach external provider.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "External provider streaming connection failed.") from exc

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        auth_token: str | None,
        timeout: float,
    ) -> dict[str, Any]:
        url = self._url(path)
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=data,
            headers=self._build_headers(
                auth_token=auth_token,
                content_type="application/json" if body is not None else None,
                accept="application/json",
            ),
            method=method,
        )
        log_web_request(LOGGER, method=method, url=url, detail=f"body={'yes' if body is not None else 'no'}")
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            raise LLMProviderError(_http_error_message(exc, default_prefix="External provider HTTP error")) from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach external provider.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "External provider request failed.") from exc
        if not raw.strip():
            return {}
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise LLMProviderError(f"External provider returned malformed JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise LLMProviderError("External provider returned a non-object JSON payload.")
        if "error" in payload and isinstance(payload.get("error"), dict):
            raise LLMProviderError(str(payload["error"].get("message") or "External provider request failed."))
        return payload

    def _url(self, path: str) -> str:
        return _normalize_base_url(self._config.base_url) + path

    @staticmethod
    def _build_headers(
        *,
        auth_token: str | None,
        content_type: str | None,
        accept: str | None,
    ) -> dict[str, str]:
        headers = {"User-Agent": "openai-workspace-client/1.0"}
        if content_type:
            headers["Content-Type"] = content_type
        if accept:
            headers["Accept"] = accept
        token = str(auth_token or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def _resolve_auth_token(self, request: ProviderStreamRequest) -> str | None:
        configured = str(self._config.api_key or "").strip()
        if configured:
            return configured
        request_token = str(request.api_key or "").strip()
        return request_token or None


def _provider_response_from_payload(payload: dict[str, Any]) -> ProviderResponse:
    error_payload = payload.get("error")
    if isinstance(error_payload, dict):
        return ProviderResponse(
            response_id=_clean_optional_text(payload.get("response_id")),
            status="failed",
            text="",
            usage=_usage_payload(payload.get("usage")),
            error_message=str(error_payload.get("message") or "External provider request failed."),
        )
    return ProviderResponse(
        response_id=_clean_optional_text(payload.get("response_id")),
        status=str(payload.get("status") or ""),
        text=str(payload.get("text") or ""),
        usage=_usage_payload(payload.get("usage")),
        error_message=_clean_optional_text(payload.get("error_message")),
        incomplete_reason=_clean_optional_text(payload.get("incomplete_reason")),
    )


def _round_result_from_sync_payload(payload: dict[str, Any]) -> _ExternalRoundResult:
    error_payload = payload.get("error")
    if isinstance(error_payload, dict):
        return _ExternalRoundResult(
            response_id=_clean_optional_text(payload.get("response_id")),
            error_message=str(error_payload.get("message") or "External provider request failed."),
            usage=_usage_payload(payload.get("usage")),
        )
    status = str(payload.get("status") or "").strip().lower()
    return _ExternalRoundResult(
        response_id=_clean_optional_text(payload.get("response_id")),
        text=str(payload.get("text") or ""),
        usage=_usage_payload(payload.get("usage")),
        completed=status == "completed",
        incomplete_reason=_clean_optional_text(payload.get("incomplete_reason")) if status == "incomplete" else None,
        error_message=_clean_optional_text(payload.get("error_message")) if status in {"failed", "error"} else None,
        tool_calls=_tool_calls_from_payload(payload.get("tool_calls")) if status == "requires_tool_outputs" else None,
    )


def _parsed_event_from_payload(payload: dict[str, Any]) -> _ExternalParsedEvent | None:
    if "status" in payload and "type" not in payload:
        result = _round_result_from_sync_payload(payload)
        if result.error_message:
            return _ExternalParsedEvent(type="error", response_id=result.response_id, error_message=result.error_message)
        if result.tool_calls:
            return _ExternalParsedEvent(
                type="response.requires_tool_outputs",
                response_id=result.response_id,
                usage=result.usage,
                tool_calls=result.tool_calls,
            )
        if result.incomplete_reason is not None:
            return _ExternalParsedEvent(
                type="response.incomplete",
                response_id=result.response_id,
                text=result.text,
                usage=result.usage,
                incomplete_reason=result.incomplete_reason,
            )
        return _ExternalParsedEvent(
            type="response.completed",
            response_id=result.response_id,
            text=result.text,
            usage=result.usage,
        )

    event_type = str(payload.get("type") or "").strip().lower()
    if not event_type:
        return None
    if event_type in {"response.started", "response.created"}:
        return _ExternalParsedEvent(type="response.created", response_id=_clean_optional_text(payload.get("response_id")))
    if event_type in {"response.phase", "progress"}:
        return _ExternalParsedEvent(
            type="progress",
            response_id=_clean_optional_text(payload.get("response_id")),
            phase=_normalize_phase(payload.get("phase")),
        )
    if event_type in {"response.delta", "response.output_text.delta"}:
        return _ExternalParsedEvent(
            type="response.output_text.delta",
            response_id=_clean_optional_text(payload.get("response_id")),
            delta=str(payload.get("delta") or ""),
        )
    if event_type in {"response.output_text.done"}:
        return _ExternalParsedEvent(
            type="response.output_text.done",
            response_id=_clean_optional_text(payload.get("response_id")),
            text=str(payload.get("text") or ""),
        )
    if event_type == "response.requires_tool_outputs":
        return _ExternalParsedEvent(
            type="response.requires_tool_outputs",
            response_id=_clean_optional_text(payload.get("response_id")),
            usage=_usage_payload(payload.get("usage")),
            tool_calls=_tool_calls_from_payload(payload.get("tool_calls")),
        )
    if event_type == "response.completed":
        return _ExternalParsedEvent(
            type="response.completed",
            response_id=_clean_optional_text(payload.get("response_id")),
            text=str(payload.get("text") or ""),
            usage=_usage_payload(payload.get("usage")),
        )
    if event_type == "response.incomplete":
        return _ExternalParsedEvent(
            type="response.incomplete",
            response_id=_clean_optional_text(payload.get("response_id")),
            text=str(payload.get("text") or ""),
            usage=_usage_payload(payload.get("usage")),
            incomplete_reason=_clean_optional_text(payload.get("incomplete_reason")),
        )
    if event_type in {"response.failed", "response.error"}:
        return _ExternalParsedEvent(
            type="response.failed",
            response_id=_clean_optional_text(payload.get("response_id")),
            error_message=_clean_optional_text(payload.get("error_message"))
            or _error_message_from_payload(payload.get("error"))
            or "Response failed",
        )
    if event_type == "error":
        return _ExternalParsedEvent(
            type="error",
            response_id=_clean_optional_text(payload.get("response_id")),
            error_message=_error_message_from_payload(payload.get("error"))
            or _clean_optional_text(payload.get("message"))
            or "Unknown streaming error",
        )
    return None


def _tool_calls_from_payload(value: object) -> list[_ExternalToolCall]:
    if not isinstance(value, list):
        return []
    calls: list[_ExternalToolCall] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        function = item.get("function")
        function_name = None
        function_arguments: object = None
        if isinstance(function, dict):
            function_name = function.get("name")
            function_arguments = function.get("arguments")
        name = _clean_optional_text(item.get("name") or function_name)
        if not name:
            continue
        call_id = _clean_optional_text(item.get("id")) or _clean_optional_text(item.get("call_id")) or uuid.uuid4().hex
        arguments = item.get("arguments")
        if arguments is None and function_arguments is not None:
            arguments = function_arguments
        if isinstance(arguments, dict):
            normalized_arguments = dict(arguments)
        elif isinstance(arguments, str):
            try:
                parsed = json.loads(arguments)
            except json.JSONDecodeError:
                parsed = {}
            normalized_arguments = dict(parsed) if isinstance(parsed, dict) else {}
        else:
            normalized_arguments = {}
        calls.append(_ExternalToolCall(call_id=call_id, name=name, arguments=normalized_arguments))
    return calls


def _remote_file_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "file.read",
            "description": "Read a UTF-8 text file from the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "File path to read."},
                },
            },
        },
        {
            "name": "file.write",
            "description": "Write text or base64-decoded bytes to a file on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path", "content"],
                "properties": {
                    "path": {"type": "string", "description": "Target file path."},
                    "content": {"type": "string", "description": "Full replacement content as UTF-8 text or base64 data."},
                    "encoding": {
                        "type": "string",
                        "description": "Content encoding. Use 'utf-8' for text or 'base64' for binary data.",
                        "enum": ["utf-8", "base64"],
                    },
                },
            },
        },
        {
            "name": "file.mkdir",
            "description": "Create a directory on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "Directory path to create."},
                    "parents": {"type": "boolean", "description": "Create parent directories as needed."},
                    "exist_ok": {"type": "boolean", "description": "Do not fail if the directory already exists."},
                },
            },
        },
        {
            "name": "file.move",
            "description": "Move or rename a file or directory on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["old_path", "new_path"],
                "properties": {
                    "old_path": {"type": "string", "description": "Existing source path."},
                    "new_path": {"type": "string", "description": "Destination path."},
                    "create_parent": {"type": "boolean", "description": "Create destination parent directories as needed."},
                    "overwrite": {"type": "boolean", "description": "Replace an existing destination file if true."},
                },
            },
        },
        {
            "name": "file.patch",
            "description": "Apply a textual patch to a file on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path", "patch"],
                "properties": {
                    "path": {"type": "string", "description": "Target file path."},
                    "patch": {"type": "string", "description": "Patch text to apply."},
                },
            },
        },
        {
            "name": "file.list",
            "description": "List files or directories under a path on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "Directory path to list."},
                },
            },
        },
        {
            "name": "file.classify",
            "description": "Classify a file or directory on the executor machine, similar to the unix file command.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "Path to classify."},
                },
            },
        },
        {
            "name": "file.stat",
            "description": "Return file or directory metadata for a path on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {"type": "string", "description": "Path to inspect."},
                },
            },
        },
        {
            "name": "file.search_text",
            "description": "Search for text within files on the executor machine.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path", "query"],
                "properties": {
                    "path": {"type": "string", "description": "Directory or file path to search."},
                    "query": {"type": "string", "description": "Text or pattern to search for."},
                },
            },
        },
    ]


def _decorate_tools_for_transport(tools: list[dict[str, Any]], *, tool_format: str) -> list[dict[str, Any]]:
    if tool_format != _OPENAI_HARMONY_TOOL_FORMAT:
        return [dict(tool) for tool in tools]
    harmony_name_by_tool_name = _harmony_name_by_tool_name(tools)
    decorated: list[dict[str, Any]] = []
    for tool in tools:
        payload = dict(tool)
        tool_name = str(tool.get("name") or "").strip()
        harmony_name = harmony_name_by_tool_name.get(tool_name)
        if harmony_name:
            payload["harmony_name"] = harmony_name
            payload["namespace"] = "functions"
            payload["recipient"] = f"functions.{harmony_name}"
        decorated.append(payload)
    return decorated


def _extract_harmony_tool_calls(text: str, tools: list[dict[str, Any]]) -> list[_ExternalToolCall]:
    normalized = str(text or "").strip()
    if not normalized:
        return []
    tool_name_by_harmony_name = _tool_name_by_harmony_name(tools)
    calls: list[_ExternalToolCall] = []
    for match in _HARMONY_TOOL_CALL_RE.finditer(normalized):
        recipient = str(match.group("recipient") or "").strip()
        harmony_name = recipient.removeprefix("functions.").strip()
        tool_name = tool_name_by_harmony_name.get(harmony_name)
        if not tool_name:
            tool_name = harmony_name if harmony_name in {str(tool.get("name") or "").strip() for tool in tools} else ""
        if not tool_name:
            continue
        raw_arguments = str(match.group("body") or "").strip()
        try:
            parsed_arguments = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError:
            parsed_arguments = {}
        arguments = dict(parsed_arguments) if isinstance(parsed_arguments, dict) else {}
        calls.append(
            _ExternalToolCall(
                call_id=uuid.uuid4().hex,
                name=tool_name,
                arguments=arguments,
            )
        )
    return calls


def _tool_name_by_harmony_name(tools: list[dict[str, Any]]) -> dict[str, str]:
    return {
        harmony_name: tool_name
        for tool_name, harmony_name in _harmony_name_by_tool_name(tools).items()
    }


def _harmony_name_by_tool_name(tools: list[dict[str, Any]]) -> dict[str, str]:
    assigned: dict[str, str] = {}
    used: set[str] = set()
    for tool in tools:
        tool_name = str(tool.get("name") or "").strip()
        if not tool_name:
            continue
        preferred = str(tool.get("harmony_name") or "").strip()
        candidate = preferred or _make_harmony_tool_name(tool_name)
        unique = candidate
        suffix = 2
        while unique in used:
            unique = f"{candidate}_{suffix}"
            suffix += 1
        used.add(unique)
        assigned[tool_name] = unique
    return assigned


def _make_harmony_tool_name(tool_name: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_]+", "_", str(tool_name or "").strip()).strip("_")
    if not normalized:
        normalized = "tool"
    if normalized[0].isdigit():
        normalized = f"tool_{normalized}"
    return normalized


def _normalize_base_url(base_url: str) -> str:
    normalized = str(base_url or "").strip().rstrip("/")
    return normalized or DEFAULT_EXTERNAL_BASE_URL


def _usage_payload(value: object) -> dict[str, int] | None:
    if not isinstance(value, dict):
        return None
    payload: dict[str, int] = {}
    for key, raw in value.items():
        try:
            payload[str(key)] = int(raw)
        except (TypeError, ValueError):
            continue
    return payload or None


def _prefer_longer_text(current_text: str, candidate_text: str) -> str:
    current = current_text or ""
    candidate = candidate_text or ""
    return candidate if len(candidate) >= len(current) else current


def _as_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"", "none"}:
        return default
    return normalized not in {"false", "0", "no", "off"}


def _normalize_tool_format(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in {"", "none"}:
        return DEFAULT_EXTERNAL_TOOL_FORMAT
    if normalized == "harmony":
        return _OPENAI_HARMONY_TOOL_FORMAT
    if normalized in {"native", _OPENAI_HARMONY_TOOL_FORMAT, DEFAULT_EXTERNAL_TOOL_FORMAT}:
        return normalized
    return DEFAULT_EXTERNAL_TOOL_FORMAT


def _normalize_phase(value: object) -> str | None:
    text = _clean_optional_text(value)
    if text is None:
        return None
    normalized = text.lower()
    if normalized == "calling_tools":
        return "running_tools"
    return normalized


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _error_message_from_payload(value: object) -> str | None:
    if isinstance(value, dict):
        return _clean_optional_text(value.get("message")) or _clean_optional_text(value.get("code"))
    return _clean_optional_text(value)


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
            message = _error_message_from_payload(error) or _clean_optional_text(payload.get("message"))
            if message:
                return message
        return body
    return f"{default_prefix} {exc.code}"


def _classify_tool_phase(tool_calls: list[_ExternalToolCall]) -> str:
    if any(call.name in {"agent.consult", "agent.address"} for call in tool_calls):
        return "consulting_agent"
    return "running_tools"


__all__ = [
    "DEFAULT_EXTERNAL_BASE_URL",
    "ExternalProvider",
    "ExternalProviderConfig",
]
