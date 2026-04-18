from __future__ import annotations

import json
import threading
import uuid
from typing import Any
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


def build_base_url(host: str, port: int) -> str:
    return f"http://{host}:{int(port)}"


class HTTPWorkspaceClientCore:
    def __init__(self, *, host: str, port: int) -> None:
        self._host = host
        self._port = port
        self._base_url = build_base_url(host, port)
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
        try:
            _post_json(
                f"{self._base_url}/session/close",
                {},
                headers={CLIENT_ID_HEADER: client_id},
                timeout=BACKEND_CONNECT_TIMEOUT_SECONDS,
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
        )
        events = payload.get("events")
        if not isinstance(events, list):
            return []
        return [item for item in events if isinstance(item, dict)]


def fetch_backend_health(host: str, port: int, *, timeout: float = BACKEND_CONNECT_TIMEOUT_SECONDS) -> dict[str, object]:
    return _get_json(f"{build_base_url(host, port)}/healthz", timeout=timeout)


def _post_json(
    url: str,
    payload: dict[str, object],
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
) -> dict[str, object]:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request = urllib_request.Request(url, data=data, method="POST")
    request.add_header("Content-Type", "application/json")
    request.add_header("Accept", "application/json")
    for key, value in (headers or {}).items():
        request.add_header(key, value)
    return _load_json_response(request, timeout=timeout)


def _get_json(
    url: str,
    *,
    params: dict[str, object] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float,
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
    return _load_json_response(request, timeout=timeout)


def _load_json_response(request: urllib_request.Request, *, timeout: float) -> dict[str, object]:
    try:
        with urllib_request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib_error.HTTPError as exc:
        body = exc.read()
        message = _extract_error_message(body) or exc.reason or f"HTTP {exc.code}"
        raise RuntimeError(str(message)) from exc
    except urllib_error.URLError as exc:
        raise RuntimeError(str(exc.reason or exc)) from exc

    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception as exc:
        raise RuntimeError("Backend returned invalid JSON.") from exc
    if not isinstance(payload, dict):
        raise RuntimeError("Backend returned an unexpected response shape.")
    return payload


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
    "fetch_backend_health",
]
