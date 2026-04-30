from __future__ import annotations

import argparse
from dataclasses import dataclass, field
import os
from pathlib import Path
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any

from backend.config import (
    _as_bool,
    _as_float,
    _as_int,
    _as_mapping,
    _as_path,
    _as_text,
    _load_yaml_mapping,
    load_workspace_backend_config,
)
from lib.workspace_transport.http_common import fetch_backend_health


DEFAULT_STOP_TIMEOUT_SECONDS = 5.0
DEFAULT_WAIT_TIMEOUT_SECONDS = 30.0
DEFAULT_WAIT_INTERVAL_SECONDS = 0.25
DEFAULT_RESTART_DELAY_SECONDS = 1.0


@dataclass(slots=True, frozen=True)
class WaitForConfig:
    kind: str
    host: str
    port: int
    timeout_seconds: float = DEFAULT_WAIT_TIMEOUT_SECONDS
    interval_seconds: float = DEFAULT_WAIT_INTERVAL_SECONDS


@dataclass(slots=True)
class ManagedServiceConfig:
    name: str
    service_type: str
    command: tuple[str, ...]
    cwd: Path
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    required: bool = True
    restart: str = "never"
    restart_delay_seconds: float = DEFAULT_RESTART_DELAY_SECONDS
    startup_delay_seconds: float = 0.0
    stop_timeout_seconds: float = DEFAULT_STOP_TIMEOUT_SECONDS
    wait_for: WaitForConfig | None = None
    log_file: Path | None = None


@dataclass(slots=True)
class ServerManagerConfig:
    path: Path
    base_dir: Path
    services: list[ManagedServiceConfig]


class ManagedProcess:
    def __init__(self, service: ManagedServiceConfig) -> None:
        self.service = service
        self.process: subprocess.Popen[str] | None = None
        self._output_thread: threading.Thread | None = None
        self._log_handle: Any | None = None
        self.reported_exit = False

    @property
    def is_running(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def start(self) -> None:
        if self.is_running:
            return
        self.reported_exit = False
        env = os.environ.copy()
        env.update(self.service.env)
        stdout = subprocess.PIPE
        if self.service.log_file is not None:
            self.service.log_file.parent.mkdir(parents=True, exist_ok=True)
            self._log_handle = self.service.log_file.open("a", encoding="utf-8", buffering=1)
        print(
            f"[manager] starting {self.service.name}: "
            f"{shlex.join(self.service.command)} (cwd={self.service.cwd})",
            flush=True,
        )
        self.process = subprocess.Popen(
            list(self.service.command),
            cwd=self.service.cwd,
            env=env,
            stdout=stdout,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            start_new_session=os.name != "nt",
        )
        self._output_thread = threading.Thread(
            target=self._pump_output,
            daemon=True,
            name=f"server-manager-output-{self.service.name}",
        )
        self._output_thread.start()

    def poll(self) -> int | None:
        if self.process is None:
            return None
        return self.process.poll()

    def terminate(self) -> None:
        process = self.process
        if process is None:
            self._close_log()
            return
        if process.poll() is None:
            print(f"[manager] stopping {self.service.name}", flush=True)
            _terminate_process_group(process)
            try:
                process.wait(timeout=self.service.stop_timeout_seconds)
            except subprocess.TimeoutExpired:
                print(f"[manager] killing {self.service.name}", flush=True)
                _kill_process_group(process)
                try:
                    process.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    pass
        if self._output_thread is not None:
            self._output_thread.join(timeout=1.0)
        self._close_log()

    def _pump_output(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        try:
            for line in process.stdout:
                stripped = line.rstrip("\n")
                print(f"[{self.service.name}] {stripped}", flush=True)
                if self._log_handle is not None:
                    self._log_handle.write(line)
                    self._log_handle.flush()
        finally:
            try:
                process.stdout.close()
            except Exception:
                pass

    def _close_log(self) -> None:
        if self._log_handle is None:
            return
        try:
            self._log_handle.close()
        finally:
            self._log_handle = None


class ServerManager:
    def __init__(self, config: ServerManagerConfig) -> None:
        self.config = config
        self._processes: list[ManagedProcess] = []
        self._stop_event = threading.Event()
        self._exit_code = 0

    def run(self) -> int:
        services = [service for service in self.config.services if service.enabled]
        if not services:
            print("[manager] no enabled services configured", flush=True)
            return 2

        previous_sigint = signal.getsignal(signal.SIGINT)
        previous_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGINT, self._handle_signal)
        signal.signal(signal.SIGTERM, self._handle_signal)
        try:
            self._start_services(services)
            return self._monitor_processes()
        finally:
            self._stop_event.set()
            self._stop_processes()
            signal.signal(signal.SIGINT, previous_sigint)
            signal.signal(signal.SIGTERM, previous_sigterm)

    def _handle_signal(self, signum: int, frame: object) -> None:
        del frame
        self._exit_code = 130 if signum == signal.SIGINT else 143
        if not self._stop_event.is_set():
            print("[manager] shutdown requested", flush=True)
        self._stop_event.set()

    def _start_services(self, services: list[ManagedServiceConfig]) -> None:
        for service in services:
            if self._stop_event.is_set():
                break
            managed = ManagedProcess(service)
            managed.start()
            self._processes.append(managed)
            if service.wait_for is not None:
                wait_for_target(service.wait_for, service_name=service.name, stop_event=self._stop_event)
            if service.startup_delay_seconds > 0:
                self._stop_event.wait(service.startup_delay_seconds)

    def _monitor_processes(self) -> int:
        while not self._stop_event.wait(0.25):
            for managed in list(self._processes):
                exit_code = managed.poll()
                if exit_code is None or managed.reported_exit:
                    continue
                managed.reported_exit = True
                service = managed.service
                print(f"[manager] {service.name} exited with code {exit_code}", flush=True)
                if _should_restart(service, exit_code):
                    if self._stop_event.wait(service.restart_delay_seconds):
                        break
                    managed.terminate()
                    managed.start()
                    continue
                if service.required:
                    self._exit_code = exit_code if exit_code else 0
                    self._stop_event.set()
                    break
        return self._exit_code

    def _stop_processes(self) -> None:
        for managed in reversed(self._processes):
            managed.terminate()


def load_server_manager_config(config_path: Path) -> ServerManagerConfig:
    path = config_path.expanduser().resolve()
    payload = _load_yaml_mapping(path)
    base_dir = _resolve_path(path.parent, payload.get("base_dir") or payload.get("project_root")) or path.parent
    services = [
        _parse_service(name, service_payload, base_dir=base_dir)
        for name, service_payload in _iter_service_payloads(payload)
    ]
    return ServerManagerConfig(path=path, base_dir=base_dir, services=services)


def wait_for_target(wait_for: WaitForConfig, *, service_name: str, stop_event: threading.Event) -> None:
    deadline = time.monotonic() + max(0.0, wait_for.timeout_seconds)
    last_error = ""
    print(
        f"[manager] waiting for {service_name} {wait_for.kind} on "
        f"{wait_for.host}:{wait_for.port}",
        flush=True,
    )
    while not stop_event.is_set() and time.monotonic() <= deadline:
        try:
            if wait_for.kind == "backend_health":
                response = fetch_backend_health(
                    wait_for.host,
                    wait_for.port,
                    timeout=min(1.0, wait_for.interval_seconds),
                    debug=False,
                )
                if isinstance(response, dict) and bool(response.get("ok")):
                    return
            elif wait_for.kind == "tcp":
                with socket.create_connection(
                    (wait_for.host, wait_for.port),
                    timeout=min(1.0, wait_for.interval_seconds),
                ):
                    return
            else:
                raise ValueError(f"Unsupported wait_for kind: {wait_for.kind}")
        except Exception as exc:
            last_error = str(exc)
        stop_event.wait(wait_for.interval_seconds)
    if stop_event.is_set():
        return
    detail = f": {last_error}" if last_error else ""
    raise TimeoutError(
        f"Timed out waiting for {service_name} {wait_for.kind} "
        f"on {wait_for.host}:{wait_for.port}{detail}"
    )


def print_plan(config: ServerManagerConfig) -> None:
    print(f"Config: {config.path}")
    print(f"Base:   {config.base_dir}")
    for service in config.services:
        status = "enabled" if service.enabled else "disabled"
        print(f"- {service.name} ({service.service_type}, {status})")
        print(f"  cwd: {service.cwd}")
        print(f"  command: {shlex.join(service.command)}")
        if service.wait_for is not None:
            print(
                f"  wait_for: {service.wait_for.kind} "
                f"{service.wait_for.host}:{service.wait_for.port}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a local AIFW service stack from YAML.")
    parser.add_argument("config", type=Path, help="Server manager YAML path")
    parser.add_argument("--dry-run", action="store_true", help="Print the process plan without starting services")
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        help="Only run the named service. May be passed more than once.",
    )
    args = parser.parse_args(argv)

    try:
        config = load_server_manager_config(args.config)
        if args.only:
            selected = {str(name).strip() for name in args.only if str(name).strip()}
            config.services = [service for service in config.services if service.name in selected]
        if args.dry_run:
            print_plan(config)
            return 0
        return ServerManager(config).run()
    except Exception as exc:
        print(f"[manager] error: {exc}", file=sys.stderr, flush=True)
        return 1


def _iter_service_payloads(payload: dict[str, object]) -> list[tuple[str, dict[str, object]]]:
    services_value = payload.get("services") or payload.get("processes")
    if services_value is not None:
        return _normalize_named_service_collection(services_value, default_type="")

    services: list[tuple[str, dict[str, object]]] = []
    for key in ("json_server", "backend", "agent_connector", "web"):
        if key in payload:
            service_payload = _normalize_service_payload(payload.get(key))
            service_payload.setdefault("type", key)
            services.append((key, service_payload))
    connectors_value = payload.get("connectors")
    if connectors_value is not None:
        for name, service_payload in _normalize_named_service_collection(connectors_value, default_type=""):
            service_payload.setdefault("type", _infer_connector_type(service_payload, fallback=name))
            services.append((name, service_payload))
    return services


def _normalize_named_service_collection(value: object, *, default_type: str) -> list[tuple[str, dict[str, object]]]:
    if isinstance(value, dict):
        result: list[tuple[str, dict[str, object]]] = []
        for raw_name, raw_payload in value.items():
            name = str(raw_name).strip()
            if not name:
                continue
            service_payload = _normalize_service_payload(raw_payload)
            if default_type:
                service_payload.setdefault("type", default_type)
            result.append((name, service_payload))
        return result
    if isinstance(value, list):
        result = []
        for item in value:
            service_payload = _normalize_service_payload(item)
            name = _as_text(service_payload.get("name"), "")
            if not name:
                name = _as_text(service_payload.get("id"), "")
            if not name:
                name = _as_text(service_payload.get("type") or service_payload.get("kind"), "")
            if not name:
                raise ValueError("List service entries need a name or type.")
            if default_type:
                service_payload.setdefault("type", default_type)
            result.append((name, service_payload))
        return result
    raise ValueError("services must be a mapping or list.")


def _normalize_service_payload(value: object) -> dict[str, object]:
    if value is None or value is True:
        return {}
    if value is False:
        return {"enabled": False}
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, (list, tuple)):
        return {"command": list(value)}
    if isinstance(value, str):
        return {"command": value}
    raise ValueError(f"Unsupported service payload: {value!r}")


def _parse_service(name: str, payload: dict[str, object], *, base_dir: Path) -> ManagedServiceConfig:
    service_type = _normalize_service_type(_as_text(payload.get("type") or payload.get("kind"), name))
    enabled = _as_bool(payload.get("enabled"), default=True)
    if _as_bool(payload.get("disabled"), default=False):
        enabled = False
    cwd = _service_cwd(service_type, payload, base_dir)
    command = _build_command(service_type, payload, base_dir=base_dir)
    return ManagedServiceConfig(
        name=name,
        service_type=service_type,
        command=command,
        cwd=cwd,
        env=_parse_env(payload.get("env") or payload.get("environment")),
        enabled=enabled,
        required=_as_bool(payload.get("required"), default=True),
        restart=_normalize_restart(_as_text(payload.get("restart"), "never")),
        restart_delay_seconds=max(0.0, _as_float(payload.get("restart_delay_seconds"), DEFAULT_RESTART_DELAY_SECONDS)),
        startup_delay_seconds=max(0.0, _as_float(payload.get("startup_delay_seconds"), 0.0)),
        stop_timeout_seconds=max(0.1, _as_float(payload.get("stop_timeout_seconds"), DEFAULT_STOP_TIMEOUT_SECONDS)),
        wait_for=_parse_wait_for(service_type, payload, base_dir=base_dir),
        log_file=_resolve_path(base_dir, payload.get("log_file") or payload.get("log")),
    )


def _build_command(service_type: str, payload: dict[str, object], *, base_dir: Path) -> tuple[str, ...]:
    explicit_command = payload.get("command") or payload.get("cmd")
    args = _normalize_args(payload.get("args"))
    if explicit_command is not None:
        return tuple([*_normalize_args(explicit_command), *args])

    python = _as_text(payload.get("python") or payload.get("python_executable"), sys.executable)
    if service_type in {"json_server", "backend", "backend_json_server"}:
        command = [python, "-m", "backend.json_server"]
        config_path = _resolve_path(base_dir, payload.get("config") or payload.get("config_path"))
        if config_path is not None:
            command.extend(["--config", str(config_path)])
        else:
            if payload.get("host") is not None:
                command.extend(["--host", _as_text(payload.get("host"), "127.0.0.1")])
            if payload.get("port") is not None:
                command.extend(["--port", str(_as_int(payload.get("port"), 8765))])
        return tuple([*command, *args])

    if service_type in {"agent_connector", "agent-connector"}:
        command = [python, "-m", "executors.agent_connector"]
        config_path = _resolve_path(base_dir, payload.get("config") or payload.get("config_path"))
        if config_path is not None:
            command.extend(["--config", str(config_path)])
        return tuple([*command, *args])

    if service_type in {"directory_connector", "directory"}:
        root = _resolve_path(base_dir, payload.get("root") or payload.get("path"))
        if root is None:
            raise ValueError(f"Directory connector {payload!r} needs root or path.")
        command = [python, "-m", "connectors.directory_connector", str(root)]
        _append_option(command, "--host", payload.get("host"))
        _append_option(command, "--port", payload.get("port"))
        _append_option(command, "--max-nodes", payload.get("max_nodes"))
        _append_option(command, "--max-write-bytes", payload.get("max_write_bytes"))
        if _as_bool(payload.get("writable"), default=False):
            command.append("--writable")
        return tuple([*command, *args])

    if service_type in {"discord_connector", "discord"}:
        command = [python, "-m", "connectors.discord_connector"]
        _append_option(command, "--host", payload.get("host"))
        _append_option(command, "--port", payload.get("port"))
        _append_option(command, "--bot-token", payload.get("bot_token"))
        _append_option(command, "--api-base-url", payload.get("api_base_url"))
        _append_option(command, "--max-nodes", payload.get("max_nodes"))
        _append_option(command, "--message-limit", payload.get("message_limit"))
        guild_ids = _normalize_args(payload.get("guild_ids") or payload.get("guild_id"))
        for guild_id in guild_ids:
            command.extend(["--guild-id", guild_id])
        return tuple([*command, *args])

    if service_type in {"module", "python_module"}:
        module = _as_text(payload.get("module"), "")
        if not module:
            raise ValueError("module services need a module value.")
        return tuple([python, "-m", module, *args])

    if service_type in {"web", "web_ui", "vite"}:
        npm = _as_text(payload.get("npm"), "npm")
        script = _as_text(payload.get("script"), "dev")
        command = [npm, "run", script]
        web_args: list[str] = []
        if payload.get("host") is not None:
            web_args.extend(["--host", _as_text(payload.get("host"), "127.0.0.1")])
        if payload.get("port") is not None:
            web_args.extend(["--port", str(_as_int(payload.get("port"), 5173))])
        if web_args:
            command.append("--")
            command.extend(web_args)
        return tuple([*command, *args])

    raise ValueError(f"Service {service_type!r} needs an explicit command.")


def _parse_wait_for(
    service_type: str,
    payload: dict[str, object],
    *,
    base_dir: Path,
) -> WaitForConfig | None:
    value = payload.get("wait_for")
    if value is None and service_type in {"json_server", "backend", "backend_json_server"}:
        return _backend_health_wait(payload, base_dir=base_dir, override={})
    if value is None:
        return None
    if value is False:
        return None
    if isinstance(value, str):
        normalized = value.strip().lower().replace("-", "_")
        if normalized in {"", "none", "false", "off"}:
            return None
        if normalized in {"backend", "backend_health"}:
            return _backend_health_wait(payload, base_dir=base_dir, override={})
        if normalized == "tcp":
            return _tcp_wait(payload, override={})
    override = _as_mapping(value)
    kind = _normalize_wait_kind(_as_text(override.get("kind") or override.get("type"), ""))
    if not kind and "backend_health" in override:
        kind = "backend_health"
        override = _as_mapping(override.get("backend_health"))
    if not kind and "tcp" in override:
        kind = "tcp"
        override = _as_mapping(override.get("tcp"))
    if kind == "backend_health":
        return _backend_health_wait(payload, base_dir=base_dir, override=override)
    if kind == "tcp":
        return _tcp_wait(payload, override=override)
    raise ValueError(f"Unsupported wait_for value: {value!r}")


def _backend_health_wait(
    payload: dict[str, object],
    *,
    base_dir: Path,
    override: dict[str, object],
) -> WaitForConfig:
    config_path = _resolve_path(base_dir, payload.get("config") or payload.get("config_path"))
    host = _as_text(override.get("host") or payload.get("host"), "")
    port = _as_int(override.get("port") or payload.get("port"), 0)
    if config_path is not None:
        try:
            backend_config = load_workspace_backend_config(config_path)
        except Exception:
            backend_config = None
        if backend_config is not None:
            host = host or backend_config.server.host
            port = port or int(backend_config.server.port)
    host = _health_probe_host(host or "127.0.0.1")
    port = port or 8765
    return WaitForConfig(
        kind="backend_health",
        host=host,
        port=port,
        timeout_seconds=max(0.1, _as_float(override.get("timeout_seconds"), DEFAULT_WAIT_TIMEOUT_SECONDS)),
        interval_seconds=max(0.05, _as_float(override.get("interval_seconds"), DEFAULT_WAIT_INTERVAL_SECONDS)),
    )


def _tcp_wait(payload: dict[str, object], *, override: dict[str, object]) -> WaitForConfig:
    host = _health_probe_host(_as_text(override.get("host") or payload.get("host"), "127.0.0.1"))
    port = _as_int(override.get("port") or payload.get("port"), 0)
    if port <= 0:
        raise ValueError("tcp wait_for needs a port.")
    return WaitForConfig(
        kind="tcp",
        host=host,
        port=port,
        timeout_seconds=max(0.1, _as_float(override.get("timeout_seconds"), DEFAULT_WAIT_TIMEOUT_SECONDS)),
        interval_seconds=max(0.05, _as_float(override.get("interval_seconds"), DEFAULT_WAIT_INTERVAL_SECONDS)),
    )


def _service_cwd(service_type: str, payload: dict[str, object], base_dir: Path) -> Path:
    explicit = _resolve_path(base_dir, payload.get("cwd") or payload.get("workdir"))
    if explicit is not None:
        return explicit
    if service_type in {"web", "web_ui", "vite"}:
        return base_dir / "web"
    return base_dir


def _parse_env(value: object) -> dict[str, str]:
    payload = _as_mapping(value)
    env: dict[str, str] = {}
    for key, raw_value in payload.items():
        name = str(key).strip()
        if not name or raw_value is None:
            continue
        env[name] = str(raw_value)
    return env


def _normalize_args(value: object) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return shlex.split(value)
    if isinstance(value, (list, tuple)):
        return [str(item) for item in value if item is not None]
    return [str(value)]


def _resolve_path(base_dir: Path, value: object) -> Path | None:
    path = _as_path(value)
    if path is None:
        return None
    if not path.is_absolute():
        path = base_dir / path
    return path.expanduser().resolve()


def _append_option(command: list[str], flag: str, value: object) -> None:
    if value is None:
        return
    text = str(value).strip()
    if not text:
        return
    command.extend([flag, text])


def _normalize_service_type(value: str) -> str:
    return value.strip().lower().replace("-", "_")


def _normalize_wait_kind(value: str) -> str:
    normalized = value.strip().lower().replace("-", "_")
    if normalized in {"backend", "health", "backend_health"}:
        return "backend_health"
    return normalized


def _normalize_restart(value: str) -> str:
    normalized = value.strip().lower().replace("-", "_")
    return normalized if normalized in {"never", "always", "on_failure"} else "never"


def _infer_connector_type(payload: dict[str, object], *, fallback: str) -> str:
    explicit = _as_text(payload.get("type") or payload.get("kind"), "")
    if explicit:
        return explicit
    if payload.get("root") is not None or payload.get("path") is not None:
        return "directory_connector"
    if payload.get("bot_token") is not None or payload.get("guild_ids") is not None:
        return "discord_connector"
    return fallback


def _health_probe_host(host: str) -> str:
    normalized = str(host or "").strip()
    if normalized in {"", "0.0.0.0", "::", "[::]"}:
        return "127.0.0.1"
    return normalized


def _should_restart(service: ManagedServiceConfig, exit_code: int) -> bool:
    if service.restart == "always":
        return True
    return service.restart == "on_failure" and exit_code != 0


def _terminate_process_group(process: subprocess.Popen[str]) -> None:
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        else:
            process.terminate()
    except ProcessLookupError:
        return
    except OSError:
        process.terminate()


def _kill_process_group(process: subprocess.Popen[str]) -> None:
    try:
        if os.name != "nt":
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        else:
            process.kill()
    except ProcessLookupError:
        return
    except OSError:
        process.kill()


if __name__ == "__main__":
    raise SystemExit(main())
