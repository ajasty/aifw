from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
import json
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from lib.workspace_defaults import (
    ollama_model_supports_thinking,
    ollama_reasoning_requests_thinking,
    ollama_think_argument_for_reasoning_effort,
)
from backend.logging_utils import get_backend_logger, log_web_request
from executors.tool_support import (
    OPENAI_HARMONY_TOOL_FORMAT,
    REMOTE_FILE_TOOL_DEFINITIONS,
    REMOTE_FILE_TOOL_NAMES,
    WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
    extract_harmony_tool_calls,
    extract_xml_tool_calls_with_leading_text,
    harmony_name_by_tool_name,
    is_nemotron_model as _is_nemotron_model,
    preferred_tool_format_for_model,
    render_tool_format_guidance,
    tool_to_function_call_payload,
)
from .base import (
    LLMProviderError,
    ProviderCapabilities,
    ProviderFunctionTool,
    ProviderResponse,
    ProviderStreamEvent,
    ProviderStreamRequest,
    format_tool_error_result,
)
from .tool_loop_compaction import compact_tool_loop_messages
from .ollama_web_tools import (
    FallbackWebToolClient,
    FallbackWebToolConfig,
    OllamaWebToolClient,
    OllamaWebToolConfig,
    WebToolClient,
    format_web_fetch_result,
    format_web_search_result,
)


DEFAULT_OLLAMA_BASE_URL = "http://127.0.0.1:11434"
LOGGER = get_backend_logger("ollama")
_PARALLEL_READ_ONLY_TOOL_NAMES = frozenset(
    {
        "web_search",
        "web_fetch",
        "file.read",
        "file.list",
        "file.find",
        "file.classify",
        "file.stat",
        "file.search_text",
        "document.read",
        "browser.get_url",
    }
)


@dataclass(slots=True, frozen=True)
class OllamaProviderConfig:
    base_url: str = DEFAULT_OLLAMA_BASE_URL
    api_key: str | None = None
    request_timeout_seconds: float = 600.0
    stream_idle_timeout_seconds: float = 120.0
    web_tool_timeout_seconds: float = 30.0
    max_tool_rounds: int = 6


class OllamaProvider:
    def __init__(self, config: OllamaProviderConfig | None = None) -> None:
        self._config = config or OllamaProviderConfig()
        self._web_tool_client: WebToolClient = FallbackWebToolClient(
            FallbackWebToolConfig(request_timeout_seconds=self._config.web_tool_timeout_seconds)
        )
        if self._config.api_key:
            self._web_tool_client = OllamaWebToolClient(
                OllamaWebToolConfig(
                    api_key=self._config.api_key,
                    request_timeout_seconds=self._config.web_tool_timeout_seconds,
                )
            )

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            provider_name="ollama",
            supports_remote_threads=False,
            supports_response_retrieval=False,
            supports_usage_metrics=False,
            supports_reasoning_effort=False,
            supports_web_search=True,
        )

    def retrieve_response(self, request: ProviderStreamRequest, response_id: str) -> ProviderResponse:
        raise LLMProviderError("The configured Ollama backend does not support response retrieval.")

    def list_models(self) -> list[str]:
        endpoint = self._normalize_base_url(self._config.base_url) + "/api/tags"
        request = urllib.request.Request(endpoint, method="GET")
        log_web_request(LOGGER, method="GET", url=endpoint, detail="purpose=list_models")
        try:
            with urllib.request.urlopen(request, timeout=min(self._config.request_timeout_seconds, 10.0)) as response:
                payload = json.loads(response.read().decode("utf-8"))
        except Exception:
            return []
        models = payload.get("models")
        if not isinstance(models, list):
            return []
        names: list[str] = []
        for item in models:
            if not isinstance(item, dict):
                continue
            name = str(item.get("model") or item.get("name") or "").strip()
            if name and name not in names:
                names.append(name)
        return names

    def stream_response(
        self,
        request: ProviderStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[ProviderStreamEvent]:
        response_id = f"ollama-{uuid.uuid4().hex}"
        tool_name_map = _ollama_tool_name_map(request)
        available_tools = _available_ollama_tools(request)
        messages = self._build_messages(request)
        base_message_count = len(messages)
        productive_tool_rounds = 0
        empty_tool_intent_retries = 0
        max_tool_rounds = max(1, self._config.max_tool_rounds)
        yield ProviderStreamEvent(type="response.created", response_id=response_id, phase="thinking")

        while True:
            if stop_requested and stop_requested():
                return

            try:
                round_result = self._run_chat_round(
                    messages,
                    request,
                    response_id=response_id,
                    base_message_count=base_message_count,
                    tool_name_map=tool_name_map,
                    stop_requested=stop_requested,
                )
            except _OllamaStoppedError:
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
                assistant_message: dict[str, Any] = {
                    "role": "assistant",
                    "content": round_result.content,
                    "tool_calls": round_result.tool_calls,
                }
                if round_result.thinking:
                    assistant_message["thinking"] = round_result.thinking
                messages.append(assistant_message)

                yield ProviderStreamEvent(
                    type="progress",
                    response_id=response_id,
                    phase=_classify_tool_phase(round_result.tool_calls, tool_name_map=tool_name_map),
                )
                tool_messages = self._execute_tool_calls(
                    round_result.tool_calls,
                    request=request,
                    tool_name_map=tool_name_map,
                    stop_requested=stop_requested,
                )
                messages.extend(tool_messages)
                messages = compact_tool_loop_messages(messages, base_message_count=base_message_count)
                yield ProviderStreamEvent(type="progress", response_id=response_id, phase="thinking")
                if tool_messages:
                    productive_tool_rounds += 1
                    if productive_tool_rounds > max_tool_rounds:
                        raise LLMProviderError("Ollama exceeded the maximum number of tool rounds.")
                continue

            if (
                available_tools
                and not round_result.content.strip()
                and round_result.thinking.strip()
            ):
                if empty_tool_intent_retries < 1:
                    empty_tool_intent_retries += 1
                    messages.append(
                        {
                            "role": "system",
                            "content": (
                                "The previous assistant turn produced private thinking but no user-visible answer "
                                "and no tool call. If you intended to use a tool, emit the required tool call now. "
                                "Otherwise, provide the final answer."
                            ),
                        }
                    )
                    yield ProviderStreamEvent(type="progress", response_id=response_id, phase="thinking")
                    continue
                raise LLMProviderError("Ollama produced private thinking but no answer or tool call.")

            if round_result.content:
                yield ProviderStreamEvent(
                    type="response.output_text.delta",
                    response_id=response_id,
                    delta=round_result.content,
                    phase="streaming",
                )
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
        request: ProviderStreamRequest,
        *,
        response_id: str,
        base_message_count: int,
        tool_name_map: "_OllamaToolNameMap",
        stop_requested: Callable[[], bool] | None,
    ) -> "_OllamaRoundResult":
        if ollama_reasoning_requests_thinking(request.model, request.reasoning_effort) and not ollama_model_supports_thinking(request.model):
            raise LLMProviderError(
                f"Model '{request.model}' does not advertise Ollama thinking support. "
                "Use the instant/fast profile or switch to a thinking-capable Ollama model."
            )
        body: dict[str, Any] = {
            "model": request.model,
            "messages": messages,
            "stream": True,
        }
        think_argument = ollama_think_argument_for_reasoning_effort(request.model, request.reasoning_effort)
        if think_argument is not None:
            body["think"] = think_argument
        options: dict[str, object] = {}
        if request.temperature is not None:
            options["temperature"] = request.temperature
        if request.context_window is not None:
            options["num_ctx"] = request.context_window
        if options:
            body["options"] = options

        tools: list[dict[str, Any]] = []
        if request.allow_web_tools:
            tools.extend([_web_search_tool_spec(tool_name_map), _web_fetch_tool_spec(tool_name_map)])
        if request.backend_tools and request.backend_tool_callback is not None:
            tools.extend(_backend_function_tool_spec(tool, tool_name_map) for tool in request.backend_tools)
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            tools.extend(_file_tool_specs(tool_name_map))
        if tools:
            body["tools"] = tools
        if tools and _is_nemotron_model(request.model):
            body["tool_choice"] = "required"

        endpoint = self._normalize_base_url(self._config.base_url) + "/api/chat"
        payload = json.dumps(body).encode("utf-8")
        detail_parts = [f"model={request.model}"]
        if think_argument is not None:
            detail_parts.append(f"think={think_argument}")
        if request.context_window is not None:
            detail_parts.append(f"num_ctx={request.context_window}")
        tool_names = ["web_search", "web_fetch"] if request.allow_web_tools else []
        if request.backend_tools and request.backend_tool_callback is not None:
            tool_names.extend(tool.name for tool in request.backend_tools)
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            tool_names.extend(_remote_file_tool_names())
        detail_parts.append(f"tools={','.join(tool_names)}")
        if tools and _is_nemotron_model(request.model):
            detail_parts.append("tool_choice=required")
        LOGGER.info(
            "tools_exposed model=%s tools=%s hosted=%s remote_file_tools=%s",
            request.model,
            ",".join(tool_names),
            bool(self._config.api_key),
            bool(request.allow_remote_file_tools and request.remote_tool_callback is not None),
        )
        _log_ollama_request_payload(
            model=request.model,
            messages=messages,
            tools=tools,
            base_message_count=base_message_count,
            payload_bytes=len(payload),
        )
        log_web_request(LOGGER, method="POST", url=endpoint, detail=" ".join(detail_parts))
        http_request = urllib.request.Request(
            endpoint,
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )

        content_chunks: list[str] = []
        thinking_chunks: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        usage_payload: dict[str, int] | None = None

        try:
            with urllib.request.urlopen(http_request, timeout=None) as response:
                reader_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ollama-http")
                try:
                    while True:
                        raw_line = _read_ollama_stream_line(
                            response,
                            reader_executor=reader_executor,
                            stop_requested=stop_requested,
                        )
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8").strip()
                        if not line:
                            continue
                        try:
                            payload_json = json.loads(line)
                        except json.JSONDecodeError as exc:
                            raise LLMProviderError(f"Ollama returned malformed JSON: {exc}") from exc

                        message = payload_json.get("message")
                        if isinstance(message, dict):
                            thinking = str(message.get("thinking") or "")
                            content = str(message.get("content") or "")
                            if thinking:
                                thinking_chunks.append(thinking)
                            if content:
                                content_chunks.append(content)
                            raw_tool_calls = message.get("tool_calls")
                            if isinstance(raw_tool_calls, list):
                                tool_calls.extend(
                                    _tool_call_for_replay(item, tool_name_map=tool_name_map)
                                    for item in raw_tool_calls
                                    if isinstance(item, dict)
                                )
                            if _is_nemotron_model(request.model) and not tool_calls and content:
                                parsed_content, parsed_tool_calls = _extract_nemotron_tool_calls("".join(content_chunks))
                                if parsed_tool_calls:
                                    LOGGER.info(
                                        "tool_call_parsed_from_content model=%s count=%s",
                                        request.model,
                                        len(parsed_tool_calls),
                                    )
                                    content = parsed_content
                                    content_chunks = [content] if content else []
                                    tool_calls.extend(
                                        _tool_call_for_replay(item, tool_name_map=tool_name_map)
                                        for item in parsed_tool_calls
                                    )

                        if payload_json.get("done"):
                            usage_payload = _extract_usage_payload(payload_json)
                            _log_ollama_response_stats(request.model, payload_json)
                            break
                finally:
                    reader_executor.shutdown(wait=False, cancel_futures=True)
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise LLMProviderError(detail or f"Ollama HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach Ollama.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "Ollama streaming connection failed.") from exc

        content_text = "".join(content_chunks)
        thinking_text = "".join(thinking_chunks).strip()
        tool_format = preferred_tool_format_for_model(request.model)
        available_tools = _available_ollama_tools(request)
        if tool_format == OPENAI_HARMONY_TOOL_FORMAT and not tool_calls and available_tools:
            harmony_calls = extract_harmony_tool_calls(content_text, available_tools)
            if harmony_calls:
                LOGGER.info(
                    "tool_call_parsed_from_harmony model=%s count=%s source=content",
                    request.model,
                    len(harmony_calls),
                )
                content_text = ""
                tool_calls.extend(
                    _tool_call_from_canonical(tool_name, arguments, tool_name_map=tool_name_map)
                    for tool_name, arguments in harmony_calls
                )
        if not tool_calls and available_tools:
            json_calls = _extract_json_tool_calls_from_content(
                content_text,
                available_tools,
                tool_name_map=tool_name_map,
            )
            if json_calls:
                LOGGER.info(
                    "tool_call_parsed_from_json_content model=%s count=%s source=content",
                    request.model,
                    len(json_calls),
                )
                content_text = ""
                tool_calls.extend(json_calls)

        return _OllamaRoundResult(
            response_id=response_id,
            thinking=thinking_text,
            content=content_text,
            tool_calls=tool_calls,
            usage=usage_payload,
        )

    def _execute_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        *,
        request: ProviderStreamRequest,
        tool_name_map: "_OllamaToolNameMap",
        stop_requested: Callable[[], bool] | None,
    ) -> list[dict[str, str]]:
        prepared_calls: list[tuple[str, str, dict[str, Any]]] = []
        for call in tool_calls:
            function = call.get("function")
            if not isinstance(function, dict):
                continue
            wire_name = str(function.get("name") or "").strip()
            canonical_name = tool_name_map.canonical_name(wire_name)
            arguments = _parse_tool_arguments(function.get("arguments"))
            prepared_calls.append((wire_name, canonical_name, arguments))

        tool_messages: list[dict[str, str]] = []
        if len(prepared_calls) > 1 and all(
            canonical_name in _PARALLEL_READ_ONLY_TOOL_NAMES for _wire_name, canonical_name, _arguments in prepared_calls
        ):
            # Multi-file read/search rounds are common and safe to overlap.
            with ThreadPoolExecutor(max_workers=min(4, len(prepared_calls)), thread_name_prefix="ollama-tool") as executor:
                futures = []
                for _wire_name, canonical_name, arguments in prepared_calls:
                    LOGGER.info(
                        "tool_call_requested name=%s arguments=%s",
                        canonical_name,
                        json.dumps(arguments, ensure_ascii=False),
                    )
                    futures.append(
                        executor.submit(
                            self._execute_tool,
                            canonical_name,
                            arguments,
                            request=request,
                            stop_requested=stop_requested,
                        )
                    )
                for (wire_name, canonical_name, _arguments), future in zip(prepared_calls, futures):
                    result = future.result()
                    LOGGER.info("tool_result_returned name=%s chars=%s", canonical_name, len(result))
                    tool_messages.append(
                        {
                            "role": "tool",
                            "tool_name": wire_name,
                            "content": result,
                        }
                    )
            return tool_messages

        for wire_name, canonical_name, arguments in prepared_calls:
            LOGGER.info("tool_call_requested name=%s arguments=%s", canonical_name, json.dumps(arguments, ensure_ascii=False))
            result = self._execute_tool(canonical_name, arguments, request=request, stop_requested=stop_requested)
            LOGGER.info("tool_result_returned name=%s chars=%s", canonical_name, len(result))
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_name": wire_name,
                    "content": result,
                }
            )
        return tool_messages

    def _execute_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        request: ProviderStreamRequest,
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        try:
            if name == "web_search":
                if not request.allow_web_tools:
                    return format_tool_error_result(name, "web_search is not enabled for this request.", status="tool_unavailable")
                query = str(arguments.get("query") or "").strip()
                max_results = arguments.get("max_results")
                if not query:
                    return format_tool_error_result(name, "web_search requires a non-empty query.", status="invalid_tool_arguments")
                result = self._web_tool_client.web_search(query, _safe_int(max_results))
                return _truncate_tool_text(format_web_search_result(result))
            if name == "web_fetch":
                if not request.allow_web_tools:
                    return format_tool_error_result(name, "web_fetch is not enabled for this request.", status="tool_unavailable")
                url = str(arguments.get("url") or "").strip()
                if not url:
                    return format_tool_error_result(name, "web_fetch requires a non-empty URL.", status="invalid_tool_arguments")
                result = self._web_tool_client.web_fetch(url)
                return _truncate_tool_text(format_web_fetch_result(result))
            if request.backend_tool_callback is not None and any(tool.name == name for tool in request.backend_tools):
                return _truncate_tool_text(request.backend_tool_callback(name, arguments, stop_requested))
            if name in REMOTE_FILE_TOOL_NAMES:
                if not request.allow_remote_file_tools or request.remote_tool_callback is None:
                    return format_tool_error_result(name, f"{name} is not enabled for this conversation.", status="tool_unavailable")
                return _truncate_tool_text(request.remote_tool_callback(name, arguments, stop_requested))
            return format_tool_error_result(name, f"Unknown tool: {name}", status="unknown_tool")
        except Exception as exc:
            LOGGER.warning("tool_call_failed name=%s error=%s", name, exc)
            return format_tool_error_result(name, exc)

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        return base_url.rstrip("/") or DEFAULT_OLLAMA_BASE_URL

    @staticmethod
    def _build_messages(
        request: ProviderStreamRequest,
        *,
        source_messages: list[dict[str, str]] | None = None,
    ) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if request.instructions.strip():
            messages.append({"role": "system", "content": request.instructions.strip()})
        if request.allow_web_tools:
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "If web_search or web_fetch tools are available, use them for current or web-dependent "
                        "questions. When you use web information, include relevant source URLs in the answer unless "
                        "a stricter output format forbids extra text."
                    ),
                }
            )
        if request.backend_tools and any(tool.name == "web_image_search" for tool in request.backend_tools):
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "For meme, reaction image, GIF, and image-only requests, use web_image_search. "
                        "Do not write JSON tool-call objects as your final answer. "
                        "After web_image_search returns, use its best_url field for any media-only final response."
                    ),
                }
            )
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "If file tools are available, use them when the user asks you to inspect or modify files. "
                        "Prefer the file tools over guessing file contents."
                    ),
                }
            )
        if request.backend_tools and request.backend_tool_callback is not None:
            tool_names = ", ".join(tool.name for tool in request.backend_tools)
            messages.append(
                {
                    "role": "system",
                    "content": (
                        "Additional backend tools are available for expert consultation or server-side actions. "
                        f"Available backend tools: {tool_names}. Use them when they materially improve the answer."
                    ),
                }
            )
        tool_guidance = render_tool_format_guidance(
            _available_ollama_tools(request),
            tool_format=preferred_tool_format_for_model(request.model),
        )
        if tool_guidance:
            messages.append({"role": "system", "content": tool_guidance})
        input_messages = source_messages if source_messages is not None else request.messages
        for message in input_messages:
            role = str(message.get("role") or "").strip().lower()
            content = str(message.get("content") or "").strip()
            if role not in {"system", "user", "assistant"} or not content:
                continue
            messages.append({"role": role, "content": content})
        if not messages or messages[-1].get("role") != "user":
            latest = request.latest_user_text.strip()
            if latest:
                messages.append({"role": "user", "content": latest})
        return messages


@dataclass(slots=True)
class _OllamaRoundResult:
    response_id: str
    thinking: str
    content: str
    tool_calls: list[dict[str, Any]]
    usage: dict[str, int] | None


@dataclass(slots=True, frozen=True)
class _OllamaToolNameMap:
    canonical_to_wire: dict[str, str]
    wire_to_canonical: dict[str, str]

    def wire_name(self, canonical_name: str) -> str:
        normalized = str(canonical_name or "").strip()
        return self.canonical_to_wire.get(normalized, normalized)

    def canonical_name(self, wire_name: str) -> str:
        normalized = str(wire_name or "").strip()
        return self.wire_to_canonical.get(normalized, normalized)


class _OllamaStoppedError(RuntimeError):
    pass


def _ollama_tool_name_map(request: ProviderStreamRequest) -> _OllamaToolNameMap:
    tools = _available_ollama_tools(request)
    if preferred_tool_format_for_model(request.model) == OPENAI_HARMONY_TOOL_FORMAT:
        canonical_to_wire = harmony_name_by_tool_name(tools)
    else:
        canonical_to_wire = {tool.name: tool.name for tool in tools}
    wire_to_canonical = {wire_name: canonical_name for canonical_name, wire_name in canonical_to_wire.items()}
    for canonical_name in canonical_to_wire:
        wire_to_canonical.setdefault(canonical_name, canonical_name)
    return _OllamaToolNameMap(canonical_to_wire=canonical_to_wire, wire_to_canonical=wire_to_canonical)


def _available_ollama_tools(request: ProviderStreamRequest) -> list[ProviderFunctionTool]:
    tools: list[ProviderFunctionTool] = []
    if request.allow_web_tools:
        tools.extend([WEB_SEARCH_TOOL, WEB_FETCH_TOOL])
    if request.backend_tools and request.backend_tool_callback is not None:
        tools.extend(request.backend_tools)
    if request.allow_remote_file_tools and request.remote_tool_callback is not None:
        tools.extend(REMOTE_FILE_TOOL_DEFINITIONS)
    return tools


def _web_search_tool_spec(tool_name_map: _OllamaToolNameMap) -> dict[str, Any]:
    return _tool_spec_with_wire_name(WEB_SEARCH_TOOL, tool_name_map)


def _web_fetch_tool_spec(tool_name_map: _OllamaToolNameMap) -> dict[str, Any]:
    return _tool_spec_with_wire_name(WEB_FETCH_TOOL, tool_name_map)


def _backend_function_tool_spec(tool: ProviderFunctionTool, tool_name_map: _OllamaToolNameMap) -> dict[str, Any]:
    return _tool_spec_with_wire_name(tool, tool_name_map)


def _tool_spec_with_wire_name(tool: ProviderFunctionTool, tool_name_map: _OllamaToolNameMap) -> dict[str, Any]:
    payload = tool_to_function_call_payload(tool)
    function = payload.get("function")
    if isinstance(function, dict):
        function["name"] = tool_name_map.wire_name(tool.name)
    return payload


def _remote_file_tool_names() -> list[str]:
    return list(REMOTE_FILE_TOOL_NAMES)


def _classify_tool_phase(tool_calls: list[dict[str, Any]], *, tool_name_map: _OllamaToolNameMap) -> str:
    for call in tool_calls:
        function = call.get("function")
        if not isinstance(function, dict):
            continue
        name = tool_name_map.canonical_name(str(function.get("name") or "").strip())
        if name in {"agent.consult", "agent.address"}:
            return "consulting_agent"
    return "running_tools"


def _file_tool_specs(tool_name_map: _OllamaToolNameMap) -> list[dict[str, Any]]:
    return [_tool_spec_with_wire_name(tool, tool_name_map) for tool in REMOTE_FILE_TOOL_DEFINITIONS]


def _tool_call_for_replay(call: dict[str, Any], *, tool_name_map: _OllamaToolNameMap) -> dict[str, Any]:
    updated = dict(call)
    function = call.get("function")
    if isinstance(function, dict):
        updated_function = dict(function)
        canonical_name = tool_name_map.canonical_name(str(updated_function.get("name") or "").strip())
        updated_function["name"] = tool_name_map.wire_name(canonical_name)
        updated["function"] = updated_function
    return updated


def _canonical_tool_calls(tool_calls: list[dict[str, Any]], *, tool_name_map: _OllamaToolNameMap) -> list[dict[str, Any]]:
    canonicalized: list[dict[str, Any]] = []
    for call in tool_calls:
        updated = dict(call)
        function = call.get("function")
        if isinstance(function, dict):
            updated_function = dict(function)
            updated_function["name"] = tool_name_map.canonical_name(str(updated_function.get("name") or "").strip())
            updated["function"] = updated_function
        canonicalized.append(updated)
    return canonicalized


def _tool_call_from_canonical(
    tool_name: str,
    arguments: dict[str, Any],
    *,
    tool_name_map: _OllamaToolNameMap,
) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool_name_map.wire_name(tool_name),
            "arguments": dict(arguments),
        },
    }


def _extract_json_tool_calls_from_content(
    content: str,
    available_tools: list[ProviderFunctionTool],
    *,
    tool_name_map: _OllamaToolNameMap,
) -> list[dict[str, Any]]:
    text = _strip_json_tool_call_fence(content)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return []
    available_names = {tool.name for tool in available_tools}

    raw_calls: list[object]
    if isinstance(parsed, list):
        raw_calls = list(parsed)
    elif isinstance(parsed, dict) and isinstance(parsed.get("tool_calls"), list):
        raw_calls = list(parsed.get("tool_calls") or [])
    elif isinstance(parsed, dict):
        raw_calls = [parsed]
    else:
        return []

    calls: list[dict[str, Any]] = []
    for raw_call in raw_calls:
        if not isinstance(raw_call, dict):
            continue
        extracted = _extract_json_tool_call_parts(raw_call)
        if extracted is None:
            continue
        raw_name, arguments = extracted
        canonical_name = tool_name_map.canonical_name(_normalize_json_tool_name(raw_name))
        if canonical_name not in available_names:
            continue
        calls.append(_tool_call_from_canonical(canonical_name, arguments, tool_name_map=tool_name_map))
    return calls


def _strip_json_tool_call_fence(content: str) -> str:
    text = str(content or "").strip()
    if not text.startswith("```"):
        return text
    lines = text.splitlines()
    if len(lines) >= 3 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
        return "\n".join(lines[1:-1]).strip()
    return text


def _extract_json_tool_call_parts(raw_call: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    function = raw_call.get("function")
    if isinstance(function, dict):
        name = str(function.get("name") or "").strip()
        arguments = _parse_tool_arguments(function.get("arguments", raw_call.get("arguments")))
        return (name, arguments) if name else None

    name = str(
        raw_call.get("name")
        or raw_call.get("tool")
        or raw_call.get("tool_name")
        or ""
    ).strip()
    if not name:
        return None
    return name, _parse_tool_arguments(raw_call.get("arguments", raw_call.get("args")))


def _normalize_json_tool_name(tool_name: str) -> str:
    normalized = str(tool_name or "").strip()
    if normalized.startswith("functions."):
        normalized = normalized.removeprefix("functions.")
    return normalized


def _parse_tool_arguments(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        try:
            payload = json.loads(value)
        except json.JSONDecodeError:
            return {}
        return dict(payload) if isinstance(payload, dict) else {}
    return {}


def _read_ollama_stream_line(
    response: Any,
    *,
    reader_executor: ThreadPoolExecutor,
    stop_requested: Callable[[], bool] | None,
) -> bytes:
    future = reader_executor.submit(response.readline)
    while True:
        if stop_requested and stop_requested():
            _close_response(response)
            future.cancel()
            raise _OllamaStoppedError()
        try:
            return future.result(timeout=1.0)
        except FutureTimeoutError:
            continue


def _close_response(response: Any) -> None:
    close = getattr(response, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def _truncate_tool_text(text: str, *, limit: int = 12000) -> str:
    normalized = text.strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def _log_ollama_request_payload(
    *,
    model: str,
    messages: list[dict[str, Any]],
    tools: list[dict[str, Any]],
    base_message_count: int,
    payload_bytes: int,
) -> None:
    total = _summarize_ollama_messages(messages)
    base = _summarize_ollama_messages(messages[: max(0, base_message_count)])
    turn = _summarize_ollama_messages(messages[max(0, base_message_count) :])
    tool_schema_chars = len(json.dumps(tools, ensure_ascii=False))
    LOGGER.info(
        "ollama_request_payload "
        "model=%s payload_bytes=%s messages=%s message_json_chars=%s content_chars=%s "
        "role_counts=%s base_messages=%s base_tool_messages=%s base_tool_chars=%s "
        "turn_messages=%s turn_tool_messages=%s turn_tool_chars=%s "
        "assistant_tool_call_messages=%s assistant_tool_calls=%s assistant_tool_call_json_chars=%s "
        "thinking_chars=%s tool_count=%s tool_schema_chars=%s",
        model,
        payload_bytes,
        total["message_count"],
        total["message_json_chars"],
        total["content_chars"],
        total["role_counts"],
        base["message_count"],
        base["tool_messages"],
        base["tool_chars"],
        turn["message_count"],
        turn["tool_messages"],
        turn["tool_chars"],
        total["assistant_tool_call_messages"],
        total["assistant_tool_calls"],
        total["assistant_tool_call_json_chars"],
        total["thinking_chars"],
        len(tools),
        tool_schema_chars,
    )


def _summarize_ollama_messages(messages: list[dict[str, Any]]) -> dict[str, Any]:
    role_counts: dict[str, int] = {}
    content_chars = 0
    tool_messages = 0
    tool_chars = 0
    assistant_tool_call_messages = 0
    assistant_tool_calls = 0
    assistant_tool_call_json_chars = 0
    thinking_chars = 0
    for message in messages:
        role = str(message.get("role") or "unknown").strip().lower() or "unknown"
        role_counts[role] = role_counts.get(role, 0) + 1
        content = str(message.get("content") or "")
        content_chars += len(content)
        if role == "tool":
            tool_messages += 1
            tool_chars += len(content)
        thinking = str(message.get("thinking") or "")
        thinking_chars += len(thinking)
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            assistant_tool_call_messages += 1
            assistant_tool_calls += len(tool_calls)
            assistant_tool_call_json_chars += len(json.dumps(tool_calls, ensure_ascii=False))
    return {
        "message_count": len(messages),
        "message_json_chars": len(json.dumps(messages, ensure_ascii=False)),
        "content_chars": content_chars,
        "role_counts": _format_role_counts(role_counts),
        "tool_messages": tool_messages,
        "tool_chars": tool_chars,
        "assistant_tool_call_messages": assistant_tool_call_messages,
        "assistant_tool_calls": assistant_tool_calls,
        "assistant_tool_call_json_chars": assistant_tool_call_json_chars,
        "thinking_chars": thinking_chars,
    }


def _format_role_counts(role_counts: dict[str, int]) -> str:
    if not role_counts:
        return "-"
    return ",".join(f"{role}:{count}" for role, count in sorted(role_counts.items()))


def _log_ollama_response_stats(model: str, payload: dict[str, object]) -> None:
    LOGGER.info(
        "ollama_response_stats "
        "model=%s total_ms=%s load_ms=%s prompt_eval_count=%s prompt_eval_ms=%s "
        "eval_count=%s eval_ms=%s",
        model,
        _ns_to_ms(payload.get("total_duration")),
        _ns_to_ms(payload.get("load_duration")),
        _safe_int(payload.get("prompt_eval_count")),
        _ns_to_ms(payload.get("prompt_eval_duration")),
        _safe_int(payload.get("eval_count")),
        _ns_to_ms(payload.get("eval_duration")),
    )


def _ns_to_ms(value: object) -> int | None:
    raw = _safe_int(value)
    if raw is None:
        return None
    return max(0, raw // 1_000_000)


def _extract_nemotron_tool_calls(content: str) -> tuple[str, list[dict[str, Any]]]:
    leading_content, calls = extract_xml_tool_calls_with_leading_text(content)
    if not calls:
        return content, []
    tool_calls: list[dict[str, Any]] = []
    for function_name, arguments in calls:
        tool_calls.append(
            {
                "type": "function",
                "function": {
                    "name": function_name,
                    "arguments": arguments,
                },
            }
        )
    return leading_content, tool_calls


def _extract_usage_payload(payload: dict[str, object]) -> dict[str, int] | None:
    prompt_tokens = _safe_int(payload.get("prompt_eval_count"))
    output_tokens = _safe_int(payload.get("eval_count"))
    if prompt_tokens is None and output_tokens is None:
        return None
    usage: dict[str, int] = {}
    if prompt_tokens is not None:
        usage["input_tokens"] = prompt_tokens
    if output_tokens is not None:
        usage["output_tokens"] = output_tokens
    if prompt_tokens is not None or output_tokens is not None:
        usage["total_tokens"] = (prompt_tokens or 0) + (output_tokens or 0)
    return usage


def _safe_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
