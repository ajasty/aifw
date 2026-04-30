from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from backend.config import (
    WorkspaceBackendConfig,
    load_workspace_backend_config,
    save_workspace_backend_config,
)


class WorkspaceBackendConfigTests(unittest.TestCase):
    def test_auth_saved_credentials_roundtrip(self) -> None:
        config = WorkspaceBackendConfig()
        config.auth.saved_login_name = "alice"
        config.auth.saved_password = "s3cr3t"
        config.provider.ollama.request_timeout_seconds = 123.0
        config.provider.ollama.stream_idle_timeout_seconds = 45.0
        config.agents.registration_timeout_seconds = 33.0

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "backend-config.yaml"
            save_workspace_backend_config(config, config_path=path)
            loaded = load_workspace_backend_config(path)

        self.assertEqual(loaded.auth.saved_login_name, "alice")
        self.assertEqual(loaded.auth.saved_password, "s3cr3t")
        self.assertEqual(loaded.provider.ollama.request_timeout_seconds, 123.0)
        self.assertEqual(loaded.provider.ollama.stream_idle_timeout_seconds, 45.0)
        self.assertEqual(loaded.agents.registration_timeout_seconds, 33.0)

    def test_db_stanza_alias(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "db.yaml"
            sqlite_path = Path(tmpdir) / "workspace.sqlite3"
            path.write_text(
                "\n".join(
                    [
                        "db:",
                        "  backend: sqlite",
                        f"  sqlite_path: {sqlite_path}",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            loaded = load_workspace_backend_config(path)

        self.assertEqual(loaded.database.backend, "sqlite")
        self.assertEqual(loaded.database.sqlite_path, sqlite_path)

    def test_agents_registration_timeout_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "backend.yaml"
            path.write_text(
                "\n".join(
                    [
                        "agents:",
                        "  registration_timeout_seconds: 12.5",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            loaded = load_workspace_backend_config(path)

        self.assertEqual(loaded.agents.registration_timeout_seconds, 12.5)


if __name__ == "__main__":
    unittest.main()
