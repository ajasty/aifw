from __future__ import annotations

from workspace_backend_config import load_workspace_backend_config


_backend_config = load_workspace_backend_config()

BACKEND_DEFAULT_HOST = _backend_config.server.host
BACKEND_DEFAULT_PORT = _backend_config.server.port
BACKEND_CONNECT_TIMEOUT_SECONDS = 1.5
BACKEND_REQUEST_TIMEOUT_SECONDS = 60.0
BACKEND_STARTUP_TIMEOUT_SECONDS = 8.0
