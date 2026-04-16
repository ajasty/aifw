from __future__ import annotations

import unittest
from unittest.mock import patch

from executors.executor import _authenticate_executor_connection, _resolve_executor_password


class _FakeConnection:
    def __init__(self, responses: dict[str, list[dict[str, object]]]) -> None:
        self._responses = {key: list(value) for key, value in responses.items()}
        self.calls: list[tuple[str, dict[str, object]]] = []

    def request(self, method: str, params: dict[str, object] | None = None, *, timeout: float = 0.0) -> dict[str, object]:
        del timeout
        payload = dict(params or {})
        self.calls.append((method, payload))
        queue = self._responses.get(method, [])
        if not queue:
            raise AssertionError(f"Unexpected request: {method}")
        return dict(queue.pop(0))


class ExecutorCLIAuthTests(unittest.TestCase):
    def test_authenticate_executor_connection_logs_in_when_credentials_are_provided(self) -> None:
        connection = _FakeConnection(
            {
                "auth.status": [
                    {
                        "authenticated": False,
                        "guest": False,
                        "auth_required": True,
                        "sqlite_allow_all_logins": False,
                    }
                ],
                "auth.login": [
                    {
                        "authenticated": True,
                        "guest": False,
                        "display_name": "Builder",
                        "login_name": "builder",
                        "user_role": "executor",
                    }
                ],
            }
        )

        status = _authenticate_executor_connection(connection, login_name="builder", password="secret")

        self.assertTrue(status["authenticated"])
        self.assertEqual(connection.calls[1], ("auth.login", {"login_name": "builder", "password": "secret"}))

    def test_authenticate_executor_connection_requires_login_when_backend_requires_auth(self) -> None:
        connection = _FakeConnection(
            {
                "auth.status": [
                    {
                        "authenticated": False,
                        "guest": False,
                        "auth_required": True,
                        "sqlite_allow_all_logins": False,
                    }
                ]
            }
        )

        with self.assertRaises(RuntimeError) as exc_info:
            _authenticate_executor_connection(connection, login_name="", password="")

        self.assertIn("--login", str(exc_info.exception))

    def test_resolve_executor_password_prompts_when_required(self) -> None:
        with patch("sys.stdin.isatty", return_value=True), patch("getpass.getpass", return_value="prompted-secret"):
            password = _resolve_executor_password(
                login_name="builder",
                provided_password="",
                password_optional=False,
            )

        self.assertEqual(password, "prompted-secret")


if __name__ == "__main__":
    unittest.main()
