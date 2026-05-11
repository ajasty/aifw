from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

from lib.workspace_protocol.version import PROTOCOL_VERSION_FIELD, WORKSPACE_PROTOCOL_VERSION
from lib.workspace_transport.http_common import (
    HTTPWorkspaceClientCore,
    fetch_backend_health,
    redact_transport_debug_payload,
)

PACKAGE_ROOT = Path(__file__).resolve().parent.parent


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

    def test_headless_transport_import_does_not_import_pyqt(self) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import sys; "
                    "import lib.workspace_transport.headless; "
                    "print(any(name.startswith('PyQt6') for name in sys.modules))"
                ),
            ],
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")

    def test_headless_executor_imports_do_not_require_pyqt(self) -> None:
        completed = subprocess.run(
            [
                sys.executable,
                "-c",
                (
                    "import importlib.abc\n"
                    "import sys\n"
                    "class BlockPyQt(importlib.abc.MetaPathFinder):\n"
                    "    def find_spec(self, fullname, path=None, target=None):\n"
                    "        if fullname.startswith('PyQt6'):\n"
                    "            raise ModuleNotFoundError('blocked PyQt6')\n"
                    "        return None\n"
                    "sys.meta_path.insert(0, BlockPyQt())\n"
                    "from lib.workspace_client import ExecutorJSONConnection\n"
                    "from lib.workspace_transport import *\n"
                    "from workspace_transport import *\n"
                    "import workspace_transport.headless\n"
                    "import executors.file_executor\n"
                    "print(any(name.startswith('PyQt6') for name in sys.modules))"
                ),
            ],
            cwd=str(PACKAGE_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "False")


if __name__ == "__main__":
    unittest.main()
