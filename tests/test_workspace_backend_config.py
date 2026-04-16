from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from workspace_backend_config import (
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

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "backend-config.yaml"
            save_workspace_backend_config(config, config_path=path)
            loaded = load_workspace_backend_config(path)

        self.assertEqual(loaded.auth.saved_login_name, "alice")
        self.assertEqual(loaded.auth.saved_password, "s3cr3t")
        self.assertEqual(loaded.provider.ollama.request_timeout_seconds, 123.0)
        self.assertEqual(loaded.provider.ollama.stream_idle_timeout_seconds, 45.0)


if __name__ == "__main__":
    unittest.main()
