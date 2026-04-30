from __future__ import annotations

import unittest
from unittest.mock import patch

from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION
from lib.workspace_transport.http_common import (
    HTTPWorkspaceClientCore,
    fetch_backend_health,
    redact_transport_debug_payload,
)


class ProtocolVersionTests(unittest.TestCase):
    def test_http_session_open_sends_and_checks_protocol_version(self) -> None:
        with patch("lib.workspace_transport.http_common._post_json") as post_json:
            post_json.return_value = {
                "ok": True,
                "result": {"client_id": "client-1", PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION},
            }
            client = HTTPWorkspaceClientCore(host="127.0.0.1", port=8765)

            self.assertEqual(client.open_session(), "client-1")

            self.assertEqual(post_json.call_args.args[1], {PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION})

    def test_http_session_open_rejects_backend_protocol_mismatch(self) -> None:
        with patch("lib.workspace_transport.http_common._post_json") as post_json:
            post_json.return_value = {
                "ok": True,
                "result": {"client_id": "client-1", PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION + 1},
            }
            client = HTTPWorkspaceClientCore(host="127.0.0.1", port=8765)

            with self.assertRaises(RuntimeError) as exc_info:
                client.open_session()

            self.assertIn("protocol version mismatch", str(exc_info.exception).lower())

    def test_auth_login_request_includes_protocol_version(self) -> None:
        with patch("lib.workspace_transport.http_common._post_json") as post_json:
            post_json.side_effect = [
                {
                    "ok": True,
                    "result": {"client_id": "client-1", PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION},
                },
                {
                    "type": "response",
                    "id": "response-1",
                    "ok": True,
                    "result": {"authenticated": False, PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION},
                },
            ]
            client = HTTPWorkspaceClientCore(host="127.0.0.1", port=8765)

            client.request("auth.login", {"login_name": "alice", "password": "pw123"}, timeout=1.0)

            rpc_payload = post_json.call_args_list[1].args[1]
            self.assertEqual(rpc_payload["params"][PROTOCOL_VERSION_FIELD], WORKSPACE_PROTOCOL_VERSION)
            self.assertEqual(rpc_payload["params"]["login_name"], "alice")

    def test_transport_debug_plumbing_passes_logger(self) -> None:
        with patch("lib.workspace_transport.http_common._post_json") as post_json:
            post_json.return_value = {
                "ok": True,
                "result": {"client_id": "client-1", PROTOCOL_VERSION_FIELD: WORKSPACE_PROTOCOL_VERSION},
            }
            client = HTTPWorkspaceClientCore(host="127.0.0.1", port=8765, debug=True)

            client.open_session()

            self.assertTrue(callable(post_json.call_args.kwargs.get("debug_logger")))

    def test_health_debug_plumbing_passes_logger(self) -> None:
        with patch("lib.workspace_transport.http_common._get_json") as get_json:
            get_json.return_value = {"ok": True}

            fetch_backend_health("127.0.0.1", 8765, debug=True)

            self.assertTrue(callable(get_json.call_args.kwargs.get("debug_logger")))

    def test_transport_debug_redacts_sensitive_fields(self) -> None:
        redacted = redact_transport_debug_payload(
            {
                "headers": {"Authorization": "Bearer abc", "Cookie": "session=abc", "Accept": "application/json"},
                "payload": {"password": "pw123", "api_key": "sk-test", "login_name": "alice"},
            }
        )

        self.assertEqual(redacted["headers"]["Authorization"], "[redacted]")
        self.assertEqual(redacted["headers"]["Cookie"], "[redacted]")
        self.assertEqual(redacted["headers"]["Accept"], "application/json")
        self.assertEqual(redacted["payload"]["password"], "[redacted]")
        self.assertEqual(redacted["payload"]["api_key"], "[redacted]")
        self.assertEqual(redacted["payload"]["login_name"], "alice")


if __name__ == "__main__":
    unittest.main()
