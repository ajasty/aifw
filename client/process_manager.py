from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
import uuid

from lib.runtime_config import BACKEND_CONNECT_TIMEOUT_SECONDS, BACKEND_STARTUP_TIMEOUT_SECONDS
from backend.config import load_workspace_backend_config
from lib.workspace_transport.http_common import fetch_backend_health


class BackendServerProcessManager:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        workdir: Path,
        config_path: Path | None = None,
        managed_state_path: Path | None = None,
        debug: bool = False,
    ) -> None:
        self._host = host
        self._port = port
        self._workdir = workdir
        self._config_path = config_path
        self._managed_state_path = managed_state_path
        self._debug = bool(debug)
        self._process: subprocess.Popen[str] | None = None
        self._launched = False
        self._managed_token: str | None = None
        self._owned_pid: int | None = None

    def ensure_running(self) -> None:
        self._refresh_target_from_config()
        if self._can_connect():
            self._adopt_existing_managed_backend()
            return
        if self._process is None or self._process.poll() is not None:
            self._launch()
        deadline = time.monotonic() + BACKEND_STARTUP_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if self._can_connect():
                self._adopt_existing_managed_backend()
                return
            if self._process is not None and self._process.poll() is not None:
                raise RuntimeError("The backend server exited during startup.")
            time.sleep(0.1)
        raise RuntimeError(f"Timed out waiting for backend server on {self._host}:{self._port}.")

    def shutdown(self) -> None:
        if not self._launched:
            return
        if self._process is not None:
            if self._process.poll() is not None:
                self._process = None
                self._clear_managed_state()
                return
            self._process.terminate()
            try:
                self._process.wait(timeout=0.25)
            except subprocess.TimeoutExpired:
                self._process.kill()
                try:
                    self._process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    pass
            finally:
                self._process = None
                self._clear_managed_state()
            return
        if self._owned_pid is not None:
            self._terminate_owned_pid(self._owned_pid)
        self._clear_managed_state()

    def _launch(self) -> None:
        self._managed_token = uuid.uuid4().hex
        command = [sys.executable, "-m", "backend.json_server"]
        if self._config_path is not None:
            command.extend(["--config", str(self._config_path)])
        else:
            command.extend(["--host", self._host, "--port", str(self._port)])
        if self._managed_token:
            command.extend(["--managed-token", self._managed_token])
        if self._managed_state_path is not None:
            command.extend(["--managed-state-file", str(self._managed_state_path)])
        if self._debug:
            command.append("--debug")
        stdout = None if self._debug else subprocess.DEVNULL
        stderr = None if self._debug else subprocess.DEVNULL
        self._process = subprocess.Popen(
            command,
            cwd=self._workdir,
            stdout=stdout,
            stderr=stderr,
            text=True,
        )
        self._launched = True
        self._owned_pid = self._process.pid

    def _refresh_target_from_config(self) -> None:
        if self._config_path is None:
            return
        try:
            config = load_workspace_backend_config(self._config_path)
        except Exception:
            return
        self._host = config.server.host
        self._port = int(config.server.port)

    def _can_connect(self) -> bool:
        try:
            fetch_backend_health(self._host, self._port, timeout=BACKEND_CONNECT_TIMEOUT_SECONDS, debug=self._debug)
            return True
        except Exception:
            return False

    def _adopt_existing_managed_backend(self) -> None:
        state = self._load_managed_state()
        if not state:
            return
        managed_token = str(state.get("token") or "").strip()
        managed_pid = _safe_int(state.get("pid"))
        if not managed_token or managed_pid is None:
            return
        if self._probe_managed_token() != managed_token:
            return
        self._launched = True
        self._managed_token = managed_token
        self._owned_pid = managed_pid

    def _probe_managed_token(self) -> str | None:
        try:
            response = fetch_backend_health(
                self._host,
                self._port,
                timeout=BACKEND_CONNECT_TIMEOUT_SECONDS,
                debug=self._debug,
            )
        except Exception:
            return None
        if not isinstance(response, dict) or not bool(response.get("ok")):
            return None
        token = str(response.get("managed_token") or "").strip()
        return token or None

    def _load_managed_state(self) -> dict[str, object] | None:
        if self._managed_state_path is None or not self._managed_state_path.exists():
            return None
        try:
            payload = json.loads(self._managed_state_path.read_text(encoding="utf-8"))
        except Exception:
            return None
        return payload if isinstance(payload, dict) else None

    def _clear_managed_state(self) -> None:
        self._owned_pid = None
        self._managed_token = None
        if self._managed_state_path is None:
            return
        try:
            self._managed_state_path.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass

    @staticmethod
    def _terminate_owned_pid(pid: int) -> None:
        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            return
        except OSError:
            return
        deadline = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            if not _pid_exists(pid):
                return
            time.sleep(0.05)
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return
        except OSError:
            return


def _safe_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _pid_exists(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True
