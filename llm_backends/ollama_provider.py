from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import re
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from app.config import ollama_model_supports_thinking, ollama_reasoning_requests_thinking, ollama_think_argument_for_reasoning_effort
from backend.logging_utils import get_backend_logger, log_web_request
from .base import (
    LLMProviderError,
    ProviderCapabilities,
    ProviderFunctionTool,
    ProviderResponse,
    ProviderStreamEvent,
    ProviderStreamRequest,
)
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
        messages = self._build_messages(request)
        yield ProviderStreamEvent(type="response.created", response_id=response_id, phase="thinking")

        for _ in range(max(1, self._config.max_tool_rounds)):
            if stop_requested and stop_requested():
                return

            try:
                round_result = self._run_chat_round(messages, request, response_id=response_id, stop_requested=stop_requested)
            except _OllamaStoppedError:
                return
            if round_result.thinking:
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

                yield ProviderStreamEvent(type="progress", response_id=response_id, phase="searching_web")
                tool_messages = self._execute_tool_calls(round_result.tool_calls, request=request, stop_requested=stop_requested)
                messages.extend(tool_messages)
                continue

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

        raise LLMProviderError("Ollama exceeded the maximum number of tool rounds.")

    def _run_chat_round(
        self,
        messages: list[dict[str, Any]],
        request: ProviderStreamRequest,
        *,
        response_id: str,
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
        if options:
            body["options"] = options

        tools: list[dict[str, Any]] = [_web_search_tool_spec(), _web_fetch_tool_spec()]
        if request.backend_tools and request.backend_tool_callback is not None:
            tools.extend(_backend_function_tool_spec(tool) for tool in request.backend_tools)
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            tools.extend(_file_tool_specs())
        body["tools"] = tools
        if _is_nemotron_model(request.model):
            body["tool_choice"] = "required"

        endpoint = self._normalize_base_url(self._config.base_url) + "/api/chat"
        payload = json.dumps(body).encode("utf-8")
        detail_parts = [f"model={request.model}"]
        if think_argument is not None:
            detail_parts.append(f"think={think_argument}")
        tool_names = ["web_search", "web_fetch"]
        if request.backend_tools and request.backend_tool_callback is not None:
            tool_names.extend(tool.name for tool in request.backend_tools)
        if request.allow_remote_file_tools and request.remote_tool_callback is not None:
            tool_names.extend(_remote_file_tool_names())
        detail_parts.append(f"tools={','.join(tool_names)}")
        if _is_nemotron_model(request.model):
            detail_parts.append("tool_choice=required")
        LOGGER.info(
            "tools_exposed model=%s tools=%s hosted=%s remote_file_tools=%s",
            request.model,
            ",".join(tool_names),
            bool(self._config.api_key),
            bool(request.allow_remote_file_tools and request.remote_tool_callback is not None),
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
            with urllib.request.urlopen(http_request, timeout=self._config.request_timeout_seconds) as response:
                while True:
                    if stop_requested and stop_requested():
                        raise _OllamaStoppedError()
                    raw_line = response.readline()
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
                            tool_calls.extend(item for item in raw_tool_calls if isinstance(item, dict))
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
                                tool_calls.extend(parsed_tool_calls)

                    if payload_json.get("done"):
                        usage_payload = _extract_usage_payload(payload_json)
                        break
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise LLMProviderError(detail or f"Ollama HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach Ollama.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "Ollama streaming connection failed.") from exc

        return _OllamaRoundResult(
            response_id=response_id,
            thinking="".join(thinking_chunks).strip(),
            content="".join(content_chunks),
            tool_calls=tool_calls,
            usage=usage_payload,
        )

    def _execute_tool_calls(
        self,
        tool_calls: list[dict[str, Any]],
        *,
        request: ProviderStreamRequest,
        stop_requested: Callable[[], bool] | None,
    ) -> list[dict[str, str]]:
        prepared_calls: list[tuple[str, dict[str, Any]]] = []
        for call in tool_calls:
            function = call.get("function")
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "").strip()
            arguments = function.get("arguments")
            if not isinstance(arguments, dict):
                arguments = {}
            prepared_calls.append((name, arguments))

        tool_messages: list[dict[str, str]] = []
        if len(prepared_calls) > 1 and all(name in _PARALLEL_READ_ONLY_TOOL_NAMES for name, _arguments in prepared_calls):
            # Multi-file read/search rounds are common and safe to overlap.
            with ThreadPoolExecutor(max_workers=min(4, len(prepared_calls)), thread_name_prefix="ollama-tool") as executor:
                futures = []
                for name, arguments in prepared_calls:
                    LOGGER.info("tool_call_requested name=%s arguments=%s", name, json.dumps(arguments, ensure_ascii=False))
                    futures.append(
                        executor.submit(
                            self._execute_tool,
                            name,
                            arguments,
                            request=request,
                            stop_requested=stop_requested,
                        )
                    )
                for (name, _arguments), future in zip(prepared_calls, futures):
                    result = future.result()
                    LOGGER.info("tool_result_returned name=%s chars=%s", name, len(result))
                    tool_messages.append(
                        {
                            "role": "tool",
                            "tool_name": name,
                            "content": result,
                        }
                    )
            return tool_messages

        for name, arguments in prepared_calls:
            LOGGER.info("tool_call_requested name=%s arguments=%s", name, json.dumps(arguments, ensure_ascii=False))
            result = self._execute_tool(name, arguments, request=request, stop_requested=stop_requested)
            LOGGER.info("tool_result_returned name=%s chars=%s", name, len(result))
            tool_messages.append(
                {
                    "role": "tool",
                    "tool_name": name,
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
                query = str(arguments.get("query") or "").strip()
                max_results = arguments.get("max_results")
                if not query:
                    return "web_search requires a non-empty query."
                result = self._web_tool_client.web_search(query, _safe_int(max_results))
                return _truncate_tool_text(format_web_search_result(result))
            if name == "web_fetch":
                url = str(arguments.get("url") or "").strip()
                if not url:
                    return "web_fetch requires a non-empty URL."
                result = self._web_tool_client.web_fetch(url)
                return _truncate_tool_text(format_web_fetch_result(result))
            if request.backend_tool_callback is not None and any(tool.name == name for tool in request.backend_tools):
                return _truncate_tool_text(request.backend_tool_callback(name, arguments, stop_requested))
            if name in _REMOTE_FILE_TOOL_NAMES:
                if not request.allow_remote_file_tools or request.remote_tool_callback is None:
                    return f"{name} is not enabled for this conversation."
                return _truncate_tool_text(request.remote_tool_callback(name, arguments, stop_requested))
            return f"Unknown tool: {name}"
        except Exception as exc:
            LOGGER.warning("tool_call_failed name=%s error=%s", name, exc)
            return f"Tool {name} failed: {exc}"

    @staticmethod
    def _normalize_base_url(base_url: str) -> str:
        return base_url.rstrip("/") or DEFAULT_OLLAMA_BASE_URL

    @staticmethod
    def _build_messages(request: ProviderStreamRequest) -> list[dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if request.instructions.strip():
            messages.append({"role": "system", "content": request.instructions.strip()})
        messages.append(
            {
                "role": "system",
                "content": (
                    "If web_search or web_fetch tools are available, use them for current or web-dependent "
                    "questions. When you use web information, include relevant source URLs in the answer."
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
        for message in request.messages:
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


class _OllamaStoppedError(RuntimeError):
    pass


def _web_search_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": "Search the web for current information and return ranked results with titles, URLs, and snippets.",
            "parameters": {
                "type": "object",
                "required": ["query"],
                "properties": {
                    "query": {"type": "string", "description": "The web search query."},
                    "max_results": {"type": "integer", "description": "Maximum number of search results to return, up to 10."},
                },
            },
        },
    }


def _web_fetch_tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "web_fetch",
            "description": "Fetch a web page by URL and return its main content.",
            "parameters": {
                "type": "object",
                "required": ["url"],
                "properties": {
                    "url": {"type": "string", "description": "The URL to fetch."},
                },
            },
        },
    }


def _backend_function_tool_spec(tool: ProviderFunctionTool) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": tool.parameters_json_schema,
        },
    }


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


def _remote_file_tool_names() -> list[str]:
    return list(_REMOTE_FILE_TOOL_NAMES)


def _file_tool_specs() -> list[dict[str, Any]]:
    return [
        {
            "type": "function",
            "function": {
                "name": "file.read",
                "description": "Read a UTF-8 text file from the executor machine.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "File path to read."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file.write",
                "description": "Write text or base64-decoded bytes to a file on the executor machine.",
                "parameters": {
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
        },
        {
            "type": "function",
            "function": {
                "name": "file.mkdir",
                "description": "Create a directory on the executor machine.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Directory path to create."},
                        "parents": {"type": "boolean", "description": "Create parent directories as needed."},
                        "exist_ok": {"type": "boolean", "description": "Do not fail if the directory already exists."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file.move",
                "description": "Move or rename a file or directory on the executor machine.",
                "parameters": {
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
        },
        {
            "type": "function",
            "function": {
                "name": "file.patch",
                "description": "Apply a textual patch to a file on the executor machine.",
                "parameters": {
                    "type": "object",
                    "required": ["path", "patch"],
                    "properties": {
                        "path": {"type": "string", "description": "Target file path."},
                        "patch": {"type": "string", "description": "Patch text to apply."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file.list",
                "description": "List files or directories under a path on the executor machine.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Directory path to list."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file.classify",
                "description": "Classify a file or directory on the executor machine, similar to the unix file command.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Path to classify."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file.stat",
                "description": "Return file or directory metadata for a path on the executor machine.",
                "parameters": {
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Path to inspect."},
                    },
                },
            },
        },
        {
            "type": "function",
            "function": {
                "name": "file.search_text",
                "description": "Search for text within files on the executor machine.",
                "parameters": {
                    "type": "object",
                    "required": ["path", "query"],
                    "properties": {
                        "path": {"type": "string", "description": "Directory or file path to search."},
                        "query": {"type": "string", "description": "Text or pattern to search for."},
                    },
                },
            },
        },
    ]


def _truncate_tool_text(text: str, *, limit: int = 12000) -> str:
    normalized = text.strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def _is_nemotron_model(model: str) -> bool:
    return model.strip().lower().startswith("nemotron-3-super")


_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call>\s*<function=(?P<name>[^>\n]+)>\s*(?P<body>.*?)</function>\s*</tool_call>",
    re.IGNORECASE | re.DOTALL,
)
_TOOL_PARAMETER_RE = re.compile(
    r"<parameter=(?P<name>[^>\n]+)>\s*(?P<value>.*?)</parameter>",
    re.IGNORECASE | re.DOTALL,
)


def _extract_nemotron_tool_calls(content: str) -> tuple[str, list[dict[str, Any]]]:
    matches = list(_TOOL_CALL_BLOCK_RE.finditer(content))
    if not matches:
        return content, []
    tool_calls: list[dict[str, Any]] = []
    for match in matches:
        function_name = match.group("name").strip()
        body = match.group("body")
        arguments: dict[str, Any] = {}
        for parameter_match in _TOOL_PARAMETER_RE.finditer(body):
            parameter_name = parameter_match.group("name").strip()
            raw_value = parameter_match.group("value").strip()
            arguments[parameter_name] = _coerce_tool_argument(raw_value)
        if function_name:
            tool_calls.append(
                {
                    "type": "function",
                    "function": {
                        "name": function_name,
                        "arguments": arguments,
                    },
                }
            )
    leading_content = content[: matches[0].start()].strip() if matches else content
    return leading_content, tool_calls


def _coerce_tool_argument(raw_value: str) -> Any:
    text = raw_value.strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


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
