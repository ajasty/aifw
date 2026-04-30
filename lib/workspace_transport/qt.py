from __future__ import annotations

import threading

from PyQt6.QtCore import QObject, pyqtSignal

from lib.runtime_config import BACKEND_REQUEST_TIMEOUT_SECONDS

from .http_common import HTTPWorkspaceClientCore


class JSONServerConnection(QObject):
    event_received = pyqtSignal(str, object)
    connection_lost = pyqtSignal(str)

    def __init__(self, *, host: str, port: int, parent: QObject | None = None, debug: bool = False) -> None:
        super().__init__(parent)
        self._client = HTTPWorkspaceClientCore(host=host, port=port, debug=debug, debug_label="qt")
        self._reader_thread: threading.Thread | None = None
        self._closed = False

    def connect_to_server(self) -> None:
        if self._reader_thread is not None:
            return
        self._closed = False
        self._client.open_session()
        self._reader_thread = threading.Thread(target=self._read_loop, daemon=True, name="workspace-json-reader")
        self._reader_thread.start()

    def close(self) -> None:
        self._closed = True
        self._client.close_session()
        thread = self._reader_thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.2)
        self._reader_thread = None

    def request(
        self,
        method: str,
        params: dict[str, object] | None = None,
        *,
        timeout: float = BACKEND_REQUEST_TIMEOUT_SECONDS,
    ) -> dict[str, object]:
        self.connect_to_server()
        return self._client.request(method, params, timeout=timeout)

    def _read_loop(self) -> None:
        try:
            while not self._closed:
                for payload in self._client.poll_events(timeout=1.0):
                    event_name = str(payload.get("event") or "")
                    if event_name:
                        self.event_received.emit(event_name, payload.get("data"))
        except Exception as exc:
            if not self._closed:
                self.connection_lost.emit(str(exc))
        finally:
            if not self._closed:
                self.connection_lost.emit("Backend connection closed.")
            self.close()


__all__ = ["JSONServerConnection"]
