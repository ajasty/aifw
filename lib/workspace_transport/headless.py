from __future__ import annotations

import queue
import threading
from dataclasses import dataclass

from lib.runtime_config import BACKEND_REQUEST_TIMEOUT_SECONDS

from .http_common import HTTPWorkspaceClientCore


@dataclass(slots=True)
class ExecutorEvent:
    event: str
    data: object


class ExecutorJSONConnection:
    def __init__(self, *, host: str, port: int, debug: bool = False) -> None:
        self._client = HTTPWorkspaceClientCore(host=host, port=port, debug=debug, debug_label="headless")
        self._reader_thread: threading.Thread | None = None
        self._event_queue: queue.Queue[ExecutorEvent] = queue.Queue()
        self._closed = False
        self._close_lock = threading.Lock()
        self._connection_closed_enqueued = False

    @property
    def client_id(self) -> str | None:
        return self._client.client_id

    @property
    def is_connected(self) -> bool:
        return self._client.client_id is not None and not self._closed

    def connect(self) -> None:
        if self._reader_thread is not None:
            return
        self._closed = False
        self._connection_closed_enqueued = False
        self._client.open_session()
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True, name="workspace-executor-reader")
        self._reader_thread.start()
        ready = self.next_event(timeout=BACKEND_REQUEST_TIMEOUT_SECONDS)
        if ready is None or ready.event != "server.ready":
            raise RuntimeError("Backend did not send server.ready.")

    def close(self) -> None:
        with self._close_lock:
            had_live_resources = self._reader_thread is not None or self._client.client_id is not None
            self._closed = True
            self._client.close_session()

        thread = self._reader_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.2)
        if thread is not threading.current_thread():
            self._reader_thread = None

        if had_live_resources and not self._connection_closed_enqueued:
            self._connection_closed_enqueued = True
            self._event_queue.put(ExecutorEvent(event="connection.closed", data=None))

    def request(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float = BACKEND_REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, object]:
        self.connect()
        return self._client.request(method, params, timeout=timeout)

    def next_event(self, *, timeout: float | None = None) -> ExecutorEvent | None:
        try:
            return self._event_queue.get(timeout=timeout)
        except queue.Empty:
            return None

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                for payload in self._client.poll_events(timeout=1.0):
                    event_name = str(payload.get("event") or "")
                    if event_name:
                        self._event_queue.put(ExecutorEvent(event=event_name, data=payload.get("data")))
        except Exception:
            pass
        finally:
            self.close()


__all__ = ["ExecutorEvent", "ExecutorJSONConnection"]
