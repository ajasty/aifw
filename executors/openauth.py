from __future__ import annotations

import base64
import hashlib
import json
import queue
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from dataclasses import asdict, dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Protocol


DEFAULT_SUCCESS_HTML = (
    "<html><body><h1>Authentication complete</h1>"
    "<p>You can close this window and return to the executor.</p></body></html>"
)
DEFAULT_FAILURE_HTML = (
    "<html><body><h1>Authentication failed</h1>"
    "<p>Return to the executor for details.</p></body></html>"
)


class OpenAuthError(RuntimeError):
    pass


class OpenAuthTimeoutError(OpenAuthError):
    pass


class OpenAuthStateMismatchError(OpenAuthError):
    pass


@dataclass(slots=True)
class OpenAuthMetadata:
    issuer: str
    authorization_endpoint: str
    token_endpoint: str
    revocation_endpoint: str | None = None
    userinfo_endpoint: str | None = None
    device_authorization_endpoint: str | None = None
    raw_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class OpenAuthTokenSet:
    access_token: str
    token_type: str = "Bearer"
    refresh_token: str | None = None
    scope: str = ""
    expires_at: float | None = None
    issued_at: float = field(default_factory=time.time)
    raw_payload: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_token_response(
        cls,
        payload: dict[str, Any],
        *,
        now: float | None = None,
    ) -> "OpenAuthTokenSet":
        issued_at = float(now if now is not None else time.time())
        expires_at: float | None = None
        expires_in = payload.get("expires_in")
        if expires_in not in {None, ""}:
            try:
                expires_at = issued_at + max(0.0, float(expires_in))
            except (TypeError, ValueError):
                expires_at = None
        return cls(
            access_token=str(payload.get("access_token") or ""),
            token_type=str(payload.get("token_type") or "Bearer"),
            refresh_token=_clean_optional_text(payload.get("refresh_token")),
            scope=str(payload.get("scope") or ""),
            expires_at=expires_at,
            issued_at=issued_at,
            raw_payload=dict(payload),
        )

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> "OpenAuthTokenSet":
        data = dict(payload)
        raw_payload = data.get("raw_payload")
        if not isinstance(raw_payload, dict):
            data["raw_payload"] = {}
        return cls(**data)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def is_expired(self, *, leeway_seconds: float = 60.0) -> bool:
        if self.expires_at is None:
            return False
        return time.time() + max(0.0, float(leeway_seconds)) >= self.expires_at


@dataclass(slots=True)
class OpenAuthAuthorizationRequest:
    url: str
    redirect_uri: str
    state: str
    code_verifier: str


@dataclass(slots=True)
class OpenAuthCallbackResult:
    code: str | None = None
    state: str | None = None
    error: str | None = None
    error_description: str | None = None
    raw_params: dict[str, str] = field(default_factory=dict)


class OpenAuthTokenStore(Protocol):
    def load(self) -> OpenAuthTokenSet | None:
        ...

    def save(self, tokens: OpenAuthTokenSet) -> None:
        ...

    def clear(self) -> None:
        ...


class MemoryOpenAuthTokenStore:
    def __init__(self, initial_tokens: OpenAuthTokenSet | None = None) -> None:
        self._tokens = initial_tokens

    def load(self) -> OpenAuthTokenSet | None:
        return self._tokens

    def save(self, tokens: OpenAuthTokenSet) -> None:
        self._tokens = tokens

    def clear(self) -> None:
        self._tokens = None


class FileOpenAuthTokenStore:
    def __init__(self, path: str | Path) -> None:
        self._path = Path(path)

    def load(self) -> OpenAuthTokenSet | None:
        if not self._path.exists():
            return None
        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError, json.JSONDecodeError):
            return None
        if not isinstance(payload, dict):
            return None
        try:
            return OpenAuthTokenSet.from_dict(payload)
        except TypeError:
            return None

    def save(self, tokens: OpenAuthTokenSet) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = self._path.with_suffix(self._path.suffix + ".tmp")
        temp_path.write_text(json.dumps(tokens.to_dict(), indent=2, sort_keys=True), encoding="utf-8")
        temp_path.replace(self._path)

    def clear(self) -> None:
        try:
            self._path.unlink()
        except FileNotFoundError:
            return


@dataclass(slots=True)
class OpenAuthClientConfig:
    issuer: str
    client_id: str
    scopes: tuple[str, ...] = ()
    audience: str | None = None
    resource: str | None = None
    redirect_path: str = "/callback"
    timeout_seconds: float = 30.0
    authorization_extra_params: dict[str, str] = field(default_factory=dict)
    token_extra_params: dict[str, str] = field(default_factory=dict)


class OpenAuthLoopbackReceiver:
    def __init__(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        path: str = "/callback",
        success_html: str = DEFAULT_SUCCESS_HTML,
        failure_html: str = DEFAULT_FAILURE_HTML,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._path = _normalize_callback_path(path)
        self._success_html = success_html
        self._failure_html = failure_html
        self._results: queue.Queue[OpenAuthCallbackResult] = queue.Queue(maxsize=1)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    def __enter__(self) -> "OpenAuthLoopbackReceiver":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        del exc_type, exc, tb
        self.close()

    @property
    def redirect_uri(self) -> str:
        if self._server is None:
            raise RuntimeError("Loopback receiver has not been started.")
        host, port = self._server.server_address[:2]
        return f"http://{host}:{port}{self._path}"

    def start(self) -> None:
        if self._server is not None:
            return
        receiver = self

        class _CallbackHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlsplit(self.path)
                if parsed.path != receiver._path:
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain; charset=utf-8")
                    self.end_headers()
                    self.wfile.write(b"Not found")
                    return
                raw_query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                params = {
                    str(key): values[0] if values else ""
                    for key, values in raw_query.items()
                }
                result = OpenAuthCallbackResult(
                    code=_clean_optional_text(params.get("code")),
                    state=_clean_optional_text(params.get("state")),
                    error=_clean_optional_text(params.get("error")),
                    error_description=_clean_optional_text(params.get("error_description")),
                    raw_params=params,
                )
                try:
                    receiver._results.put_nowait(result)
                except queue.Full:
                    pass
                is_success = bool(result.code) and not result.error
                body = receiver._success_html if is_success else receiver._failure_html
                body_bytes = body.encode("utf-8")
                self.send_response(200 if is_success else 400)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

            def log_message(self, format: str, *args: object) -> None:
                del format, args
                return

        self._server = ThreadingHTTPServer((self._host, self._port), _CallbackHandler)
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            daemon=True,
            name="openauth-loopback",
        )
        self._thread.start()

    def wait_for_callback(self, timeout_seconds: float) -> OpenAuthCallbackResult:
        if self._server is None:
            self.start()
        try:
            return self._results.get(timeout=max(0.1, float(timeout_seconds)))
        except queue.Empty as exc:
            raise OpenAuthTimeoutError("Timed out waiting for the OpenAuth callback.") from exc

    def close(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None


class OpenAuthClient:
    def __init__(
        self,
        config: OpenAuthClientConfig,
        *,
        token_store: OpenAuthTokenStore | None = None,
    ) -> None:
        self._config = config
        self._token_store = token_store
        self._metadata: OpenAuthMetadata | None = None

    @property
    def config(self) -> OpenAuthClientConfig:
        return self._config

    def fetch_metadata(self, *, refresh: bool = False) -> OpenAuthMetadata:
        if self._metadata is not None and not refresh:
            return self._metadata
        issuer = _normalize_issuer(self._config.issuer)
        last_error: Exception | None = None
        for candidate_url in _metadata_urls_for_issuer(issuer):
            try:
                payload = self._http_json(candidate_url)
            except Exception as exc:
                last_error = exc
                continue
            authorization_endpoint = _clean_optional_text(payload.get("authorization_endpoint"))
            token_endpoint = _clean_optional_text(payload.get("token_endpoint"))
            if not authorization_endpoint or not token_endpoint:
                last_error = OpenAuthError(
                    f"OpenAuth discovery document at {candidate_url} is missing authorization or token endpoints."
                )
                continue
            self._metadata = OpenAuthMetadata(
                issuer=_clean_optional_text(payload.get("issuer")) or issuer,
                authorization_endpoint=authorization_endpoint,
                token_endpoint=token_endpoint,
                revocation_endpoint=_clean_optional_text(payload.get("revocation_endpoint")),
                userinfo_endpoint=_clean_optional_text(payload.get("userinfo_endpoint")),
                device_authorization_endpoint=_clean_optional_text(payload.get("device_authorization_endpoint")),
                raw_payload=payload,
            )
            return self._metadata
        if last_error is not None:
            raise OpenAuthError(f"Unable to discover OpenAuth metadata for issuer {issuer}: {last_error}") from last_error
        raise OpenAuthError(f"Unable to discover OpenAuth metadata for issuer {issuer}.")

    def load_tokens(self) -> OpenAuthTokenSet | None:
        if self._token_store is None:
            return None
        return self._token_store.load()

    def save_tokens(self, tokens: OpenAuthTokenSet) -> None:
        if self._token_store is not None:
            self._token_store.save(tokens)

    def clear_tokens(self) -> None:
        if self._token_store is not None:
            self._token_store.clear()

    def build_authorization_request(
        self,
        redirect_uri: str,
        *,
        state: str | None = None,
        scopes: list[str] | tuple[str, ...] | None = None,
        audience: str | None = None,
        resource: str | None = None,
        extra_params: dict[str, str] | None = None,
    ) -> OpenAuthAuthorizationRequest:
        metadata = self.fetch_metadata()
        verifier = _generate_code_verifier()
        resolved_state = state or secrets.token_urlsafe(24)
        params: dict[str, str] = {
            "client_id": self._config.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "state": resolved_state,
            "code_challenge": _pkce_code_challenge(verifier),
            "code_challenge_method": "S256",
        }
        resolved_scopes = tuple(scopes) if scopes is not None else self._config.scopes
        if resolved_scopes:
            params["scope"] = " ".join(item for item in resolved_scopes if str(item or "").strip())
        resolved_audience = audience if audience is not None else self._config.audience
        if resolved_audience:
            params["audience"] = resolved_audience
        resolved_resource = resource if resource is not None else self._config.resource
        if resolved_resource:
            params["resource"] = resolved_resource
        params.update({key: value for key, value in self._config.authorization_extra_params.items() if value})
        if extra_params:
            params.update({str(key): str(value) for key, value in extra_params.items() if str(value).strip()})
        return OpenAuthAuthorizationRequest(
            url=metadata.authorization_endpoint + "?" + urllib.parse.urlencode(params),
            redirect_uri=redirect_uri,
            state=resolved_state,
            code_verifier=verifier,
        )

    def exchange_code(
        self,
        *,
        code: str,
        redirect_uri: str,
        code_verifier: str,
    ) -> OpenAuthTokenSet:
        metadata = self.fetch_metadata()
        payload = self._http_json(
            metadata.token_endpoint,
            method="POST",
            form_data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": self._config.client_id,
                "code_verifier": code_verifier,
                **self._config.token_extra_params,
            },
        )
        tokens = OpenAuthTokenSet.from_token_response(payload)
        if not tokens.access_token:
            raise OpenAuthError("OpenAuth token response did not include an access_token.")
        self.save_tokens(tokens)
        return tokens

    def refresh_tokens(self, refresh_token: str) -> OpenAuthTokenSet:
        metadata = self.fetch_metadata()
        payload = self._http_json(
            metadata.token_endpoint,
            method="POST",
            form_data={
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
                "client_id": self._config.client_id,
                **self._config.token_extra_params,
            },
        )
        refreshed = OpenAuthTokenSet.from_token_response(payload)
        if not refreshed.access_token:
            raise OpenAuthError("OpenAuth refresh response did not include an access_token.")
        if not refreshed.refresh_token:
            refreshed.refresh_token = refresh_token
        self.save_tokens(refreshed)
        return refreshed

    def ensure_tokens(
        self,
        *,
        min_valid_seconds: float = 60.0,
        interactive: bool = False,
        callback_host: str = "127.0.0.1",
        callback_port: int = 0,
        timeout_seconds: float = 300.0,
        open_browser_fn: Any = None,
        extra_authorize_params: dict[str, str] | None = None,
    ) -> OpenAuthTokenSet:
        current = self.load_tokens()
        if current is not None and not current.is_expired(leeway_seconds=min_valid_seconds):
            return current
        if current is not None and current.refresh_token:
            return self.refresh_tokens(current.refresh_token)
        if interactive:
            return self.authorize_with_loopback(
                callback_host=callback_host,
                callback_port=callback_port,
                timeout_seconds=timeout_seconds,
                open_browser_fn=open_browser_fn,
                extra_authorize_params=extra_authorize_params,
            )
        raise OpenAuthError("No usable OpenAuth tokens are available.")

    def auth_headers(
        self,
        *,
        min_valid_seconds: float = 60.0,
        interactive: bool = False,
        callback_host: str = "127.0.0.1",
        callback_port: int = 0,
        timeout_seconds: float = 300.0,
        open_browser_fn: Any = None,
        extra_authorize_params: dict[str, str] | None = None,
    ) -> dict[str, str]:
        tokens = self.ensure_tokens(
            min_valid_seconds=min_valid_seconds,
            interactive=interactive,
            callback_host=callback_host,
            callback_port=callback_port,
            timeout_seconds=timeout_seconds,
            open_browser_fn=open_browser_fn,
            extra_authorize_params=extra_authorize_params,
        )
        return {"Authorization": f"{tokens.token_type or 'Bearer'} {tokens.access_token}"}

    def authorize_with_loopback(
        self,
        *,
        callback_host: str = "127.0.0.1",
        callback_port: int = 0,
        timeout_seconds: float = 300.0,
        open_browser_fn: Any = None,
        extra_authorize_params: dict[str, str] | None = None,
    ) -> OpenAuthTokenSet:
        browser_opener = open_browser_fn or webbrowser.open
        with OpenAuthLoopbackReceiver(
            host=callback_host,
            port=callback_port,
            path=self._config.redirect_path,
        ) as receiver:
            request = self.build_authorization_request(
                receiver.redirect_uri,
                extra_params=extra_authorize_params,
            )
            opened = browser_opener(request.url)
            if opened is False:
                raise OpenAuthError("Unable to open a browser for OpenAuth authorization.")
            callback = receiver.wait_for_callback(timeout_seconds)
        if callback.error:
            detail = callback.error_description or callback.error
            raise OpenAuthError(f"OpenAuth authorization failed: {detail}")
        if callback.state != request.state:
            raise OpenAuthStateMismatchError("OpenAuth callback state did not match the authorization request.")
        if not callback.code:
            raise OpenAuthError("OpenAuth callback did not include an authorization code.")
        return self.exchange_code(
            code=callback.code,
            redirect_uri=request.redirect_uri,
            code_verifier=request.code_verifier,
        )

    def _http_json(
        self,
        url: str,
        *,
        method: str = "GET",
        form_data: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        data: bytes | None = None
        headers = {"Accept": "application/json"}
        if form_data is not None:
            data = urllib.parse.urlencode(form_data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"
        request = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=self._config.timeout_seconds) as response:
                payload_bytes = response.read()
        except urllib.error.HTTPError as exc:
            payload_bytes = exc.read()
            message = _oauth_error_message(payload_bytes) or f"{exc.code} {exc.reason}"
            raise OpenAuthError(f"OpenAuth HTTP error from {url}: {message}") from exc
        except urllib.error.URLError as exc:
            raise OpenAuthError(f"Unable to reach OpenAuth endpoint {url}: {exc.reason}") from exc
        if not payload_bytes:
            return {}
        try:
            payload = json.loads(payload_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, json.JSONDecodeError) as exc:
            raise OpenAuthError(f"OpenAuth endpoint {url} returned invalid JSON.") from exc
        if not isinstance(payload, dict):
            raise OpenAuthError(f"OpenAuth endpoint {url} returned a non-object JSON payload.")
        if payload.get("error"):
            detail = str(payload.get("error_description") or payload.get("error") or "").strip()
            raise OpenAuthError(f"OpenAuth endpoint {url} returned an error: {detail}")
        return payload


def _normalize_issuer(value: str) -> str:
    issuer = str(value or "").strip()
    if not issuer:
        raise ValueError("issuer is required")
    return issuer.rstrip("/")


def _normalize_callback_path(value: str) -> str:
    text = str(value or "").strip() or "/callback"
    return text if text.startswith("/") else f"/{text}"


def _metadata_urls_for_issuer(issuer: str) -> list[str]:
    parsed = urllib.parse.urlsplit(issuer)
    base = f"{parsed.scheme}://{parsed.netloc}"
    path = parsed.path.rstrip("/")
    candidates = [
        f"{issuer}/.well-known/oauth-authorization-server",
        f"{issuer}/.well-known/openid-configuration",
    ]
    if path:
        candidates.extend(
            [
                f"{base}/.well-known/oauth-authorization-server{path}",
                f"{base}/.well-known/openid-configuration{path}",
            ]
        )
    return list(dict.fromkeys(candidates))


def _generate_code_verifier() -> str:
    verifier = secrets.token_urlsafe(64)
    return verifier[:96]


def _pkce_code_challenge(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")


def _oauth_error_message(payload_bytes: bytes) -> str | None:
    if not payload_bytes:
        return None
    try:
        payload = json.loads(payload_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, json.JSONDecodeError):
        return payload_bytes.decode("utf-8", errors="replace").strip() or None
    if not isinstance(payload, dict):
        return None
    error = str(payload.get("error") or "").strip()
    description = str(payload.get("error_description") or "").strip()
    if error and description:
        return f"{error}: {description}"
    return description or error or None


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


__all__ = [
    "DEFAULT_FAILURE_HTML",
    "DEFAULT_SUCCESS_HTML",
    "FileOpenAuthTokenStore",
    "MemoryOpenAuthTokenStore",
    "OpenAuthAuthorizationRequest",
    "OpenAuthCallbackResult",
    "OpenAuthClient",
    "OpenAuthClientConfig",
    "OpenAuthError",
    "OpenAuthLoopbackReceiver",
    "OpenAuthMetadata",
    "OpenAuthStateMismatchError",
    "OpenAuthTimeoutError",
    "OpenAuthTokenSet",
    "OpenAuthTokenStore",
]
