from __future__ import annotations

import unittest
from unittest.mock import patch

from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION
from lib.workspace_transport.http_common import HTTPWorkspaceClientCore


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


if __name__ == "__main__":
    unittest.main()
