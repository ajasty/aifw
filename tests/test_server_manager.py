from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import unittest

from cli.server_manager import load_server_manager_config


class ServerManagerConfigTests(unittest.TestCase):
    def test_loads_core_service_presets(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            backend_config = root / "backend.yaml"
            backend_config.write_text(
                """
server:
  host: 0.0.0.0
  port: 9876
""",
                encoding="utf-8",
            )
            manager_config = root / "server-manager.yaml"
            manager_config.write_text(
                """
base_dir: .
services:
  json_server:
    type: json_server
    config: backend.yaml
  agent_connector:
    type: agent_connector
    config: agent-connector.yaml
  web:
    type: web
    enabled: false
    host: 0.0.0.0
    port: 5174
""",
                encoding="utf-8",
            )

            config = load_server_manager_config(manager_config)
            services = {service.name: service for service in config.services}

            self.assertEqual(config.base_dir, root)
            self.assertEqual(
                services["json_server"].command,
                (sys.executable, "-m", "backend.json_server", "--config", str(backend_config)),
            )
            self.assertEqual(services["json_server"].wait_for.kind, "backend_health")
            self.assertEqual(services["json_server"].wait_for.host, "127.0.0.1")
            self.assertEqual(services["json_server"].wait_for.port, 9876)
            self.assertEqual(
                services["agent_connector"].command,
                (
                    sys.executable,
                    "-m",
                    "executors.agent_connector",
                    "--config",
                    str(root / "agent-connector.yaml"),
                ),
            )
            self.assertFalse(services["web"].enabled)
            self.assertEqual(services["web"].cwd, root / "web")
            self.assertEqual(
                services["web"].command,
                ("npm", "run", "dev", "--", "--host", "0.0.0.0", "--port", "5174"),
            )

    def test_top_level_connectors_infer_directory_service(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manager_config = root / "server-manager.yaml"
            manager_config.write_text(
                """
base_dir: .
connectors:
  docs:
    root: docs
    port: 9111
    writable: true
""",
                encoding="utf-8",
            )

            config = load_server_manager_config(manager_config)
            service = config.services[0]

            self.assertEqual(service.name, "docs")
            self.assertEqual(service.service_type, "directory_connector")
            self.assertEqual(
                service.command,
                (
                    sys.executable,
                    "-m",
                    "connectors.directory_connector",
                    str(root / "docs"),
                    "--port",
                    "9111",
                    "--writable",
                ),
            )

    def test_explicit_command_preserves_cwd_env_and_args(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            manager_config = root / "server-manager.yaml"
            manager_config.write_text(
                """
base_dir: .
services:
  custom:
    command: python3 -m example
    args: --flag value
    cwd: .
    env:
      EXAMPLE_MODE: test
    wait_for: none
""",
                encoding="utf-8",
            )

            config = load_server_manager_config(manager_config)
            service = config.services[0]

            self.assertEqual(service.command, ("python3", "-m", "example", "--flag", "value"))
            self.assertEqual(service.cwd, root)
            self.assertEqual(service.env, {"EXAMPLE_MODE": "test"})
            self.assertIsNone(service.wait_for)


if __name__ == "__main__":
    unittest.main()
