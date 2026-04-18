from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Iterable


class OpenAIClientError(RuntimeError):
    pass


@dataclass(slots=True)
class ResponsesStreamRequest:
    api_key: str
    model: str
    input_data: str | list[dict[str, str]]
    instructions: str = ""
    temperature: float | None = None
    reasoning_effort: str | None = None
    previous_response_id: str | None = None


class OpenAIResponsesClient:
    def retrieve_response(self, api_key: str, response_id: str) -> object:
        if not api_key.strip():
            raise OpenAIClientError("No OpenAI API key is configured. Set OPENAI_API_KEY or add it in Settings.")
        if not response_id.strip():
            raise OpenAIClientError("A response ID is required to retrieve a stored response.")

        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - environment-specific
            raise OpenAIClientError("The official OpenAI Python SDK is not installed. Install the `openai` package.") from exc

        client = OpenAI(api_key=api_key)
        try:
            return client.responses.retrieve(response_id)
        except Exception as exc:  # pragma: no cover - network path
            message = getattr(exc, "message", "") or str(exc)
            raise OpenAIClientError(message or "Unexpected OpenAI SDK error") from exc

    def stream_response(
        self,
        request: ResponsesStreamRequest,
        *,
        stop_requested: Callable[[], bool] | None = None,
    ) -> Iterable[object]:
        if not request.api_key.strip():
            raise OpenAIClientError("No OpenAI API key is configured. Set OPENAI_API_KEY or add it in Settings.")

        try:
            from openai import OpenAI
        except ImportError as exc:  # pragma: no cover - environment-specific
            raise OpenAIClientError("The official OpenAI Python SDK is not installed. Install the `openai` package.") from exc

        client = OpenAI(api_key=request.api_key)
        resolved_reasoning_effort = _normalize_reasoning_effort(request.reasoning_effort)
        kwargs: dict[str, object] = {
            "model": request.model,
            "input": request.input_data,
            "stream": True,
            "store": True,
        }
        if _should_enable_web_search(resolved_reasoning_effort):
            kwargs["tools"] = [{"type": "web_search"}]
            kwargs["tool_choice"] = "auto"
        if request.instructions.strip():
            kwargs["instructions"] = request.instructions
        if request.temperature is not None:
            kwargs["temperature"] = request.temperature
        if resolved_reasoning_effort:
            kwargs["reasoning"] = {"effort": resolved_reasoning_effort}
        if request.previous_response_id:
            kwargs["previous_response_id"] = request.previous_response_id

        stream = None
        try:
            stream = client.responses.create(**kwargs)
            for event in stream:
                if stop_requested and stop_requested():
                    close = getattr(stream, "close", None)
                    if callable(close):
                        close()
                    break
                yield event
        except Exception as exc:  # pragma: no cover - network path
            message = getattr(exc, "message", "") or str(exc)
            raise OpenAIClientError(message or "Unexpected OpenAI SDK error") from exc
        finally:
            close = getattr(stream, "close", None)
            if callable(close):
                close()


def _normalize_reasoning_effort(reasoning_effort: str | None) -> str | None:
    normalized_effort = (reasoning_effort or "").strip().lower()
    return normalized_effort or None


def _should_enable_web_search(reasoning_effort: str | None) -> bool:
    # Keep web search off for the lightest "instant/minimal" mode and on
    # everywhere else.
    return reasoning_effort != "minimal"
