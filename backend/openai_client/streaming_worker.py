from __future__ import annotations

import time

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from backend.openai_client.client import OpenAIClientError, OpenAIResponsesClient, ResponsesStreamRequest


class UserCancelledError(RuntimeError):
    pass


class StreamingWorker(QObject):
    delta_received = pyqtSignal(int, int, str)
    completed = pyqtSignal(int, int, str, str, object)
    cancelled = pyqtSignal(int, int, str, str, object)
    failed = pyqtSignal(int, int, str, str)
    status_changed = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, *, conversation_id: int, assistant_message_id: int, request: ResponsesStreamRequest) -> None:
        super().__init__()
        self._conversation_id = conversation_id
        self._assistant_message_id = assistant_message_id
        self._request = request
        self._client = OpenAIResponsesClient()
        self._stop_requested = False

    @pyqtSlot()
    def run(self) -> None:
        full_text = ""
        response_id = ""
        usage_payload: dict[str, int] | None = None
        pending_delta = ""
        last_delta_emit = time.monotonic()
        response_completed = False
        self.status_changed.emit("Streaming")
        try:
            for event in self._client.stream_response(self._request, stop_requested=self.is_stop_requested):
                if self._stop_requested and not response_completed:
                    raise UserCancelledError("Stopped by user.")
                event_type = _get_attr(event, "type")
                if event_type == "response.created":
                    response = _get_attr(event, "response")
                    response_id = _get_attr(response, "id") or response_id
                elif event_type == "response.output_text.delta":
                    delta = _get_attr(event, "delta") or ""
                    if delta:
                        full_text += delta
                        pending_delta += delta
                        now = time.monotonic()
                        if len(pending_delta) >= 512 or (now - last_delta_emit) >= 0.075:
                            self.delta_received.emit(self._conversation_id, self._assistant_message_id, pending_delta)
                            pending_delta = ""
                            last_delta_emit = now
                elif event_type == "response.output_text.done":
                    if pending_delta:
                        self.delta_received.emit(self._conversation_id, self._assistant_message_id, pending_delta)
                        pending_delta = ""
                        last_delta_emit = time.monotonic()
                    final_text = _get_attr(event, "text")
                    if final_text:
                        full_text = final_text
                elif event_type == "response.completed":
                    if pending_delta:
                        self.delta_received.emit(self._conversation_id, self._assistant_message_id, pending_delta)
                        pending_delta = ""
                        last_delta_emit = time.monotonic()
                    response_completed = True
                    response = _get_attr(event, "response")
                    response_id = _get_attr(response, "id") or response_id
                    output_text = _get_attr(response, "output_text")
                    if output_text:
                        full_text = output_text
                    usage_payload = _extract_usage_payload(_get_attr(response, "usage")) or usage_payload
                elif event_type == "error":
                    error = _get_attr(event, "error")
                    detail = _get_attr(error, "message") or _get_attr(event, "message") or "Unknown streaming error"
                    raise OpenAIClientError(detail)

            if self._stop_requested and not response_completed:
                raise UserCancelledError("Stopped by user.")
            self.completed.emit(self._conversation_id, self._assistant_message_id, full_text, response_id, usage_payload or {})
        except UserCancelledError as exc:
            if pending_delta:
                self.delta_received.emit(self._conversation_id, self._assistant_message_id, pending_delta)
            self.cancelled.emit(self._conversation_id, self._assistant_message_id, full_text, response_id, usage_payload or {})
        except Exception as exc:  # pragma: no cover - network path
            if pending_delta:
                self.delta_received.emit(self._conversation_id, self._assistant_message_id, pending_delta)
            self.failed.emit(self._conversation_id, self._assistant_message_id, str(exc), response_id)
        finally:
            self.status_changed.emit("Idle")
            self.finished.emit()

    @pyqtSlot()
    def request_stop(self) -> None:
        self._stop_requested = True

    def is_stop_requested(self) -> bool:
        return self._stop_requested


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
