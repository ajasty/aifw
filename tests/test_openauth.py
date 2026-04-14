from __future__ import annotations

import json
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request

from executors.openauth import (
    FileOpenAuthTokenStore,
    MemoryOpenAuthTokenStore,
    OpenAuthClient,
    OpenAuthClientConfig,
    OpenAuthLoopbackReceiver,
    OpenAuthTokenSet,
)


@dataclass(slots=True)
class _FakeIssuerState:
    issuer_path: str = "/issuer"
    token_requests: list[dict[str, str]] = field(default_factory=list)


class _FakeOpenAuthHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        server = self.server
        assert isinstance(server, ThreadingHTTPServer)
        state: _FakeIssuerState = getattr(server, "issuer_state")
        if self.path in {
            f"{state.issuer_path}/.well-known/oauth-authorization-server",
            f"{state.issuer_path}/.well-known/openid-configuration",
        }:
            base_url = getattr(server, "base_url")
            self._json_response(
                {
                    "issuer": f"{base_url}{state.issuer_path}",
                    "authorization_endpoint": f"{base_url}/authorize",
                    "token_endpoint": f"{base_url}/token",
                }
            )
            return
        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:  # noqa: N802
        server = self.server
        assert isinstance(server, ThreadingHTTPServer)
        state: _FakeIssuerState = getattr(server, "issuer_state")
        length = int(self.headers.get("Content-Length") or "0")
        payload = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8"), keep_blank_values=True)
        form = {str(key): values[0] if values else "" for key, values in payload.items()}
        state.token_requests.append(form)
        if self.path != "/token":
            self.send_response(404)
            self.end_headers()
            return
        grant_type = form.get("grant_type")
        if grant_type == "authorization_code":
            self._json_response(
                {
                    "access_token": f"access-for-{form.get('code', 'missing')}",
                    "refresh_token": "refresh-123",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "profile email",
                }
            )
            return
        if grant_type == "refresh_token":
            self._json_response(
                {
                    "access_token": f"refreshed-for-{form.get('refresh_token', 'missing')}",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                }
            )
            return
        self._json_response(
            {
                "error": "unsupported_grant_type",
                "error_description": f"Unsupported grant type: {grant_type}",
            },
            status=400,
        )

    def log_message(self, format: str, *args: object) -> None:
        del format, args
        return

    def _json_response(self, payload: dict[str, object], *, status: int = 200) -> None:
        encoded = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


class OpenAuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self._state = _FakeIssuerState()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), _FakeOpenAuthHandler)
        self._server.issuer_state = self._state  # type: ignore[attr-defined]
        host, port = self._server.server_address[:2]
        self.base_url = f"http://{host}:{port}"
        self._server.base_url = self.base_url  # type: ignore[attr-defined]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True, name="fake-openauth")
        self._thread.start()

    def tearDown(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=1.0)

    def _client(
        self,
        *,
        token_store=None,
    ) -> OpenAuthClient:
        return OpenAuthClient(
            OpenAuthClientConfig(
                issuer=f"{self.base_url}/issuer",
                client_id="executor-client",
                scopes=("profile", "email"),
                audience="workspace",
            ),
            token_store=token_store,
        )

    def test_build_authorization_request_includes_pkce_scope_and_audience(self) -> None:
        client = self._client()

        request = client.build_authorization_request("http://127.0.0.1:9000/callback")

        parsed = urllib.parse.urlsplit(request.url)
        params = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(parsed.path, "/authorize")
        self.assertEqual(params["client_id"], ["executor-client"])
        self.assertEqual(params["response_type"], ["code"])
        self.assertEqual(params["scope"], ["profile email"])
        self.assertEqual(params["audience"], ["workspace"])
        self.assertEqual(params["redirect_uri"], ["http://127.0.0.1:9000/callback"])
        self.assertEqual(params["state"], [request.state])
        self.assertEqual(params["code_challenge_method"], ["S256"])
        self.assertTrue(request.code_verifier)

    def test_exchange_code_persists_tokens_to_file_store(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = FileOpenAuthTokenStore(Path(temp_dir) / "tokens.json")
            client = self._client(token_store=store)

            tokens = client.exchange_code(
                code="demo-code",
                redirect_uri="http://127.0.0.1:9000/callback",
                code_verifier="verifier-123",
            )

            self.assertEqual(tokens.access_token, "access-for-demo-code")
            saved = store.load()
            self.assertIsNotNone(saved)
            assert saved is not None
            self.assertEqual(saved.access_token, "access-for-demo-code")
            self.assertEqual(self._state.token_requests[-1]["grant_type"], "authorization_code")
            self.assertEqual(self._state.token_requests[-1]["code_verifier"], "verifier-123")

    def test_ensure_tokens_refreshes_expired_cached_tokens(self) -> None:
        expired = OpenAuthTokenSet(
            access_token="expired",
            refresh_token="refresh-abc",
            expires_at=time.time() - 30,
        )
        store = MemoryOpenAuthTokenStore(expired)
        client = self._client(token_store=store)

        refreshed = client.ensure_tokens()

        self.assertEqual(refreshed.access_token, "refreshed-for-refresh-abc")
        self.assertEqual(refreshed.refresh_token, "refresh-abc")
        self.assertEqual(self._state.token_requests[-1]["grant_type"], "refresh_token")

    def test_loopback_receiver_returns_callback_payload(self) -> None:
        with OpenAuthLoopbackReceiver() as receiver:
            urllib.request.urlopen(f"{receiver.redirect_uri}?code=abc&state=xyz").read()
            result = receiver.wait_for_callback(2.0)

        self.assertEqual(result.code, "abc")
        self.assertEqual(result.state, "xyz")
        self.assertIsNone(result.error)

    def test_authorize_with_loopback_completes_end_to_end(self) -> None:
        store = MemoryOpenAuthTokenStore()
        client = self._client(token_store=store)

        def open_browser_fn(url: str) -> bool:
            params = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)
            redirect_uri = params["redirect_uri"][0]
            state = params["state"][0]

            def _send_callback() -> None:
                urllib.request.urlopen(f"{redirect_uri}?code=interactive&state={state}").read()

            threading.Thread(target=_send_callback, daemon=True).start()
            return True

        tokens = client.authorize_with_loopback(
            timeout_seconds=3.0,
            open_browser_fn=open_browser_fn,
        )

        self.assertEqual(tokens.access_token, "access-for-interactive")
        saved = store.load()
        self.assertIsNotNone(saved)
        assert saved is not None
        self.assertEqual(saved.access_token, "access-for-interactive")


if __name__ == "__main__":
    unittest.main()
