from __future__ import annotations

import json
import threading
import time
import uuid
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import parse as urllib_parse
from urllib import request as urllib_request

from lib.runtime_config import BACKEND_CONNECT_TIMEOUT_SECONDS
from lib.workspace_protocol.version import (
    PROTOCOL_VERSION_FIELD,
    PROTOCOL_VERSION_HEADER,
    WORKSPACE_PROTOCOL_VERSION,
    protocol_version_payload,
)


CLIENT_ID_HEADER = "X-Workspace-Client-ID"
AUTH_PROTOCOL_METHODS = frozenset({"auth.status", "auth.login", "auth.logout"})
DebugLogger = Callable[[dict[str, object]], None]
_SENSITIVE_DEBUG_KEY_PARTS = ("password", "api_key", "authorization", "secret", "token", "cookie")
_REDACTED_DEBUG_VALUE = "[redacted]"


def build_base_url(host: str, port: int) -> str:
    return f"http://{host}:{int(port)}"


class HTTPWorkspaceClientCore:
    def __init__(self, *, host: str, port: int, debug: bool = False, debug_label: str = "workspace") -> None:
        self._host = host
        self._port = port
        self._base_url = build_base_url(host, port)
        self._debug = bool(debug)
        self._debug_label = str(debug_label or "workspace")
        self._client_id: str | None = None
        self._session_lock = threading.Lock()

    @property
    def client_id(self) -> str | None:
        return self._client_id

    def open_session(self) -> str:
        with self._session_lock:
            if self._client_id is not None:
                return self._client_id
            payload = _post_json(
                f"{self._base_url}/session/open",
                protocol_version_payload(),
                timeout=BACKEND_CONNECT_TIMEOUT_SECONDS,
                debug_logger=self._debug_logger if self._debug else None,
            )
            result = payload.get("result")
            if not isinstance(result, dict):
                raise RuntimeError("Backend session.open returned an invalid payload.")
            _require_matching_protocol_version(result.get(PROTOCOL_VERSION_FIELD))
            client_id = str(result.get("client_id") or "").strip()
            if not client_id:
                raise RuntimeError("Backend did not return a client_id.")
            self._client_id = client_id
            return client_id

    def close_session(self) -> None:
        with self._session_lock:
            client_id = self._client_id
            self._client_id = None
        if not client_id:
            return
        debug_logger = None
        if self._debug:
            def debug_logger(record: dict[str, object]) -> None:
                self._debug_logger({"client_id": client_id, **record})
        try:
            _post_json(
                f"{self._base_url}/session/close",
                {},
                headers={CLIENT_ID_HEADER: client_id},
                timeout=BACKEND_CONNECT_TIMEOUT_SECONDS,
                debug_logger=debug_logger,
            )
        except Exception:
            return

    def request(
        self,
        method: str,
        params: dict[str, object] | None,
        *,
        timeout: float,
    ) -> dict[str, object]:
        client_id = self.open_session()
        request_params = dict(params or {})
        if method in AUTH_PROTOCOL_METHODS:
            request_params[PROTOCOL_VERSION_FIELD] = WORKSPACE_PROTOCOL_VERSION
        payload = {
            "id": uuid.uuid4().hex,
            "method": method,
            "params": request_params,
        }
        response = _post_json(
            f"{self._base_url}/rpc",
            payload,
            headers={CLIENT_ID_HEADER: client_id},
            timeout=timeout,
            debug_logger=self._debug_logger if self._debug else None,
        )
        if not bool(response.get("ok")):
            error = response.get("error")
            if isinstance(error, dict):
                raise RuntimeError(str(error.get("message") or f"Backend request failed: {method}"))
            raise RuntimeError(f"Backend request failed: {method}")
        result = response.get("result")
        return dict(result) if isinstance(result, dict) else {}

    def poll_events(self, *, timeout: float) -> list[dict[str, object]]:
        client_id = self.open_session()
        payload = _get_json(
            f"{self._base_url}/events",
            params={"client_id": client_id, "timeout": timeout},
            timeout=max(timeout, 0.0) + BACKEND_CONNECT_TIMEOUT_SECONDS + 1.0,
            debug_logger=self._debug_logger if self._debug else None,
        )
        events = payload.get("events")
        if not isinstance(events, list):
            return []
        return [item for item in events if isinstance(item, dict)]

    def _debug_logger(self, record: dict[str, object]) -> None:
        if not self._debug:
            return
        emit_transport_debug(
            {
                "label": self._debug_label,
                "role": "client",
                "base_url": self._base_url,
                "client_id": self._client_id,
                **record,
            }
        )


def fetch_backend_health(
    host: str,
    port: int,
    *,
    timeout: float = BACKEND_CONNECT_TIMEOUT_SECONDS,
    debug: bool = False,
) -> dict[str, object]:
    debug_logger = _standalone_debug_logger(host=host, port=port, label="health") if debug else None
    return _get_json(f"{build_base_url(host, port)}/healthz", timeout=timeout, debug_logger=debug_logger)


def _post_json(
    url: str,
    payload: dict[str, object],
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
    debug_logger: DebugLogger | None = None,
) -> dict[str, object]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib_request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    return _load_json_response(request, timeout=timeout, debug_logger=debug_logger, request_payload=payload)


def _get_json(
    url: str,
    *,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
    debug_logger: DebugLogger | None = None,
) -> dict[str, object]:
    final_url = url
    if params:
        query = urllib_parse.urlencode({key: value for key, value in params.items() if value is not None})
        if query:
            separator = "&" if "?" in url else "?"
            final_url = f"{url}{separator}{query}"
    request = urllib_request.Request(final_url, method="GET")
    request.add_header("Accept", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    return _load_json_response(request, timeout=timeout, debug_logger=debug_logger)


def _load_json_response(
    request: urllib_request.Request,
    *,
    timeout: float,
    debug_logger: DebugLogger | None = None,
    request_payload: dict[str, object] | None = None,
) -> dict[str, object]:
    started = time.monotonic()
    if debug_logger is not None:
        debug_logger(
            {
                "direction": "request",
                "method": request.get_method(),
                "url": request.full_url,
                "timeout_seconds": timeout,
                "headers": dict(request.header_items()),
                "payload": request_payload,
            }
        )
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            status = int(getattr(response, "status", 0) or 0)
            body = response.read()
    except urllib_error.HTTPError as exc:
        body = exc.read()
        if debug_logger is not None:
            debug_logger(
                {
                    "direction": "response",
                    "method": request.get_method(),
                    "url": request.full_url,
                    "ok": False,
                    "status": exc.code,
                    "elapsed_ms": _elapsed_ms(started),
                    "bytes": len(body),
                    "payload": _decode_json_for_debug(body),
                    "error": str(exc.reason or f"HTTP {exc.code}"),
                }
            )
        message = _extract_error_message(body) or exc.reason or f"HTTP {exc.code}"
        raise RuntimeError(str(message)) from exc
    except urllib_error.URLError as exc:
        if debug_logger is not None:
            debug_logger(
                {
                    "direction": "response",
                    "method": request.get_method(),
                    "url": request.full_url,
                    "ok": False,
                    "elapsed_ms": _elapsed_ms(started),
                    "error": str(exc.reason or exc),
                }
            )
        raise RuntimeError(str(exc.reason or exc)) from exc

    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        if debug_logger is not None:
            debug_logger(
                {
                    "direction": "response",
                    "method": request.get_method(),
                    "url": request.full_url,
                    "ok": False,
                    "status": status,
                    "elapsed_ms": _elapsed_ms(started),
                    "bytes": len(body),
                    "error": "Backend returned invalid JSON.",
                    "body": body.decode("utf-8", errors="replace"),
                }
            )
        raise RuntimeError("Backend returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        if debug_logger is not None:
            debug_logger(
                {
                    "direction": "response",
                    "method": request.get_method(),
                    "url": request.full_url,
                    "ok": False,
                    "status": status,
                    "elapsed_ms": _elapsed_ms(started),
                    "bytes": len(body),
                    "payload": payload,
                    "error": "Backend returned an unexpected response shape.",
                }
            )
        raise RuntimeError("Backend returned an unexpected response shape.")
    if debug_logger is not None:
        debug_logger(
            {
                "direction": "response",
                "method": request.get_method(),
                "url": request.full_url,
                "ok": True,
                "status": status,
                "elapsed_ms": _elapsed_ms(started),
                "bytes": len(body),
                "payload": payload,
            }
        )
    return payload


def emit_transport_debug(record: dict[str, object]) -> None:
    payload = {"type": "workspace_transport.debug", "thread": threading.current_thread().name, **record}
    redacted = redact_transport_debug_payload(payload)
    try:
        print(json.dumps(redacted, ensure_ascii=False, default=str), flush=True)
    except Exception:
        print(f"workspace_transport.debug {redacted!r}", flush=True)


def redact_transport_debug_payload(value: object) -> object:
    if isinstance(value, dict):
        redacted: dict[str, object] = {}
        for key, item in value.items():
            key_text = str(key)
            if _is_sensitive_debug_key(key_text):
                redacted[key_text] = _REDACTED_DEBUG_VALUE
            else:
                redacted[key_text] = redact_transport_debug_payload(item)
        return redacted
    if isinstance(value, list):
        return [redact_transport_debug_payload(item) for item in value]
    if isinstance(value, tuple):
        return [redact_transport_debug_payload(item) for item in value]
    return value


def _standalone_debug_logger(*, host: str, port: int, label: str) -> DebugLogger:
    base_url = build_base_url(host, port)

    def _log(record: dict[str, object]) -> None:
        emit_transport_debug({"label": label, "role": "client", "base_url": base_url, **record})

    return _log


def _is_sensitive_debug_key(key: str) -> bool:
    normalized = key.strip().lower().replace("-", "_")
    return any(part in normalized for part in _SENSITIVE_DEBUG_KEY_PARTS)


def _elapsed_ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


def _decode_json_for_debug(body: bytes) -> object:
    if not body:
        return None
    try:
        return json.loads(body.decode("utf-8"))
    except Exception:
        return body.decode("utf-8", errors="replace")


def _extract_error_message(body: bytes) -> str | None:
    if not body:
        return None
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if isinstance(error, dict):
        message = str(error.get("message") or "").strip()
        if message:
            return message
    message = str(payload.get("message") or "").strip()
    return message or None


def _require_matching_protocol_version(value: object) -> None:
    try:
        version = int(str(value).strip())
    except Exception as exc:
        raise RuntimeError(
            f"Backend protocol version mismatch: client={WORKSPACE_PROTOCOL_VERSION} backend={value or 'missing'}."
        ) from exc
    if version != WORKSPACE_PROTOCOL_VERSION:
        raise RuntimeError(
            f"Backend protocol version mismatch: client={WORKSPACE_PROTOCOL_VERSION} backend={version}."
        )


__all__ = [
    "CLIENT_ID_HEADER",
    "PROTOCOL_VERSION_HEADER",
    "HTTPWorkspaceClientCore",
    "build_base_url",
    "emit_transport_debug",
    "fetch_backend_health",
    "redact_transport_debug_payload",
]
