from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
from contextlib import suppress
from dataclasses import asdict, replace
from dataclasses import field
import json
import mimetypes
import os
import queue
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from aiohttp import WSMsgType, web

from backend.auth import reset_current_user, set_current_user
from backend.container import BackendServices, build_backend_services
from backend.logging_utils import configure_backend_logging, get_backend_logger
from backend.metrics import build_api_metrics_snapshot
from backend.data.db import DatabaseConfig
from backend.data.repositories.change_event_repository import ChangeEventRepository
from executors.memory_executor import MEMORY_TOOL_NAMES
from executors.repo_memory.controller_policy import REPO_MEMORY_PROMPT_BLOCK
from executors.repo_memory.tools import REPO_MEMORY_TOOL_DEFINITIONS, REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME
from executors.tool_support import (
    BUILTIN_EXECUTOR_TOOL_DEFINITIONS,
    EMAIL_TOOL_NAMES,
    FILE_READ_RANGE_ARGUMENT_KEYS,
    FILE_READ_RANGE_REJECTION,
    WEB_IMAGE_SEARCH_TOOL,
    canonical_executor_tool_name,
    executor_tool_equivalent_names,
    preferred_tool_format_for_model,
    render_tool_format_guidance,
)
from backend.llm_backends.base import (
    LLMProviderError,
    ProviderFunctionTool,
    ProviderResponse,
    ProviderStreamRequest,
    format_tool_error_result,
)
from backend.models.category_settings import CategorySettings
from backend.models.tree_node import TreeNode
from backend.models.tool_request import ExecutorRegistration, ToolRequest
from backend.models.user import User
from backend.llm_backends.factory import ProviderConfig
from backend.llm_backends.routing_provider import list_enabled_provider_names, provider_capabilities_by_name, resolve_provider_for_model
from backend.services.agent_consult_service import CONSULT_CONTEXT_MODES
from backend.services.workspace_access import WorkspaceAccessPolicy
from lib.workspace_protocol.version import (
    PROTOCOL_VERSION_FIELD,
    PROTOCOL_VERSION_HEADER,
    WORKSPACE_PROTOCOL_VERSION,
    protocol_version_payload,
)
from backend.config import load_workspace_backend_config
from backend.web_image_search import WebImageSearchClient, format_web_image_search_result
from lib.workspace_paths import get_app_paths
from lib.node_refs import backend_authority, local_sql_node_id, maybe_local_sql_node_id, qualify_node_id

from .serializers import (
    serialize_agent,
    serialize_agent_instance,
    serialize_executor_registration,
    serialize_category_settings,
    serialize_category_summary,
    serialize_conversation_snapshot,
    serialize_conversation,
    serialize_dataclass,
    serialize_effective_config,
    serialize_move_targets,
    serialize_project_summary,
    serialize_tool_request,
    serialize_tree_node,
    serialize_workspace_browse_result,
    serialize_workspace_snapshot,
)


class UserCancelledError(RuntimeError):
    pass


LOGGER = get_backend_logger("server")
DEFAULT_TOOL_LEASE_SECONDS = 30
REMOTE_TOOL_WAIT_TIMEOUT_SECONDS = 180.0
CLIENT_SESSION_IDLE_SECONDS = 45.0
MAX_EVENT_POLL_SECONDS = 25.0
VISIBILITY_CHANGED_EVENT = "workspace.visibility_changed"
DIRECT_MEDIA_URL_RE = re.compile(
    r"https?://[^\s<>()\"']+\.(?:gif|jpe?g|png|webp|avif)(?:\?[^\s<>()\"']*)?",
    re.IGNORECASE,
)
IMAGE_CACHE_KEY_RE = re.compile(r"^[a-f0-9]{64}\.(?:gif|jpe?g|png|webp|avif)$", re.IGNORECASE)
IMAGE_CACHE_MAX_STORE_BYTES = 16 * 1024 * 1024
VISIBILITY_INVALIDATION_REASONS = frozenset(
    {
        "permission_added",
        "permission_removed",
        "permission_changed",
        "access_groups_changed",
        "user_created",
        "user_role_changed",
        "user_enabled",
        "user_disabled",
    }
)

_EXECUTOR_FUNCTION_TOOLS = (
    *BUILTIN_EXECUTOR_TOOL_DEFINITIONS,
    *REPO_MEMORY_TOOL_DEFINITIONS,
)
_EXECUTOR_FUNCTION_TOOL_BY_NAME = {tool.name: tool for tool in _EXECUTOR_FUNCTION_TOOLS}
_EMAIL_TOOL_NAMES = frozenset(EMAIL_TOOL_NAMES)


@dataclass(slots=True)
class ActiveStream:
    stream_id: str
    client_id: str
    conversation_id: int
    agent_instance_id: int
    assistant_message_id: int
    stop_event: threading.Event
    started_monotonic: float
    last_activity_monotonic: float
    first_output_monotonic: float | None = None
    phase: str = "starting"
    last_event_type: str = ""
    response_id: str = ""
    auth_user: User | None = None
    thinking_message_id: int | None = None
    thinking_feedback: str = ""


@dataclass(slots=True)
class ClientSession:
    client_id: str
    user: User | None = None
    event_queue: queue.Queue[dict[str, object] | None] = field(default_factory=queue.Queue)
    last_seen_monotonic: float = field(default_factory=time.monotonic)


class WorkspaceJSONServer:
    def __init__(
        self,
        server_address: tuple[str, int],
        backend_services: BackendServices,
        managed_token: str | None = None,
    ) -> None:
        self.server_address = (server_address[0], int(server_address[1]))
        self.backend = backend_services
        self._llm_provider = backend_services.llm_provider
        self._web_image_search_client = WebImageSearchClient()
        self._image_cache_dir = get_app_paths().base_dir / "image-cache"
        self._managed_token = (managed_token or "").strip() or None
        self._server_id = uuid.uuid4().hex
        self._clients: dict[str, Callable[[dict[str, object]], None]] = {}
        self._clients_lock = threading.Lock()
        self._executors: dict[str, ExecutorRegistration] = {}
        self._executors_lock = threading.Lock()
        self._streams: dict[str, ActiveStream] = {}
        self._streams_lock = threading.Lock()
        self._summary_jobs_by_conversation: dict[int, str] = {}
        self._summary_jobs_lock = threading.Lock()
        self._change_event_repository: ChangeEventRepository = backend_services.change_event_repository
        self._last_seen_change_event_id = self._change_event_repository.latest_id()
        self._change_poller_stop = threading.Event()
        self._change_poller_thread: threading.Thread | None = None
        self._tool_lease_poller_stop = threading.Event()
        self._tool_lease_poller_thread: threading.Thread | None = None
        self._client_sessions: dict[str, ClientSession] = {}
        self._client_sessions_lock = threading.Lock()
        self._client_reaper_stop = threading.Event()
        self._client_reaper_thread: threading.Thread | None = None
        self._app = web.Application()
        self._app.router.add_post("/session/open", self._handle_session_open)
        self._app.router.add_post("/session/close", self._handle_session_close)
        self._app.router.add_post("/rpc", self._handle_rpc)
        self._app.router.add_get("/events", self._handle_events)
        self._app.router.add_get("/healthz", self._handle_health)
        self._app.router.add_get("/ws", self._handle_websocket)
        self._app.router.add_get("/image-cache/{cache_key}", self._handle_image_cache_get)
        self._app.router.add_route("OPTIONS", "/{tail:.*}", self._handle_options)
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_event: asyncio.Event | None = None

    @property
    def node_authority(self) -> str:
        return backend_authority(self.server_address[0], self.server_address[1])

    def _node_param(self, params: dict[str, object], name: str) -> int:
        value = params.get(name)
        if value is None:
            raise ValueError(f"Missing required node parameter: {name}")
        return local_sql_node_id(value, expected_authority=self.node_authority)

    def _node_or_ref_param(self, params: dict[str, object], name: str) -> object:
        value = params.get(name)
        if value is None:
            raise ValueError(f"Missing required node parameter: {name}")
        try:
            return local_sql_node_id(value, expected_authority=self.node_authority)
        except ValueError as exc:
            if "/" in str(value):
                return value
            raise exc

    def _optional_node_param(self, value: object) -> int | None:
        return maybe_local_sql_node_id(value, expected_authority=self.node_authority)

    def _serialize_node(self, node: TreeNode) -> dict[str, object]:
        return serialize_tree_node(node, node_authority=self.node_authority)

    def _serialize_conversation(self, conversation: object) -> dict[str, object]:
        return serialize_conversation(conversation, node_authority=self.node_authority)

    def _serialize_event_payload(self, data: dict[str, object]) -> dict[str, object]:
        payload = dict(data)
        for key in ("node_id", "target_node_id"):
            if payload.get(key) is not None:
                payload[key] = qualify_node_id(payload[key], authority=self.node_authority)
        return payload

    def __enter__(self) -> WorkspaceJSONServer:
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        del exc_type, exc, tb
        self.server_close()

    def start(self) -> tuple[str, int]:
        if self._loop is not None:
            return self.server_address
        self._loop = asyncio.new_event_loop()
        self._stop_event = asyncio.Event()
        asyncio.set_event_loop(self._loop)
        self._runner = web.AppRunner(self._app, access_log=None)
        self._loop.run_until_complete(self._runner.setup())
        self._site = web.TCPSite(self._runner, self.server_address[0], self.server_address[1])
        self._loop.run_until_complete(self._site.start())
        site_server = getattr(self._site, "_server", None)
        sockets = getattr(site_server, "sockets", None)
        if sockets:
            sockname = sockets[0].getsockname()
            self.server_address = (str(sockname[0]), int(sockname[1]))
        return self.server_address

    def serve_forever(self) -> None:
        if self._loop is None or self._stop_event is None:
            self.start()
        assert self._loop is not None
        assert self._stop_event is not None
        self._loop.run_until_complete(self._stop_event.wait())

    def start_change_poller(self) -> None:
        if self._change_poller_thread is not None:
            return
        self._change_poller_thread = threading.Thread(
            target=self._poll_change_events,
            daemon=True,
            name=f"workspace-change-poller-{self._server_id[:8]}",
        )
        self._change_poller_thread.start()

    def start_tool_lease_poller(self) -> None:
        if self._tool_lease_poller_thread is not None:
            return
        self._tool_lease_poller_thread = threading.Thread(
            target=self._poll_tool_leases,
            daemon=True,
            name=f"workspace-tool-lease-poller-{self._server_id[:8]}",
        )
        self._tool_lease_poller_thread.start()

    def start_client_reaper(self) -> None:
        if self._client_reaper_thread is not None:
            return
        self._client_reaper_thread = threading.Thread(
            target=self._poll_client_sessions,
            daemon=True,
            name=f"workspace-client-reaper-{self._server_id[:8]}",
        )
        self._client_reaper_thread.start()

    def open_client_session(self) -> str:
        client_id = uuid.uuid4().hex
        session = ClientSession(client_id=client_id)
        if self.backend.auth_service.no_auth:
            session.user = self.backend.auth_service.issue_guest_user()
        with self._client_sessions_lock:
            self._client_sessions[client_id] = session
        self.register_client(client_id, lambda payload: self._enqueue_client_event(client_id, payload))
        self._enqueue_client_event(
            client_id,
            {"type": "event", "event": "server.ready", "data": {"client_id": client_id, **self._auth_status_payload(session)}},
        )
        return client_id

    def close_client_session(self, client_id: str) -> None:
        session = None
        with self._client_sessions_lock:
            session = self._client_sessions.pop(client_id, None)
        self.unregister_client(client_id)
        if session is not None:
            try:
                session.event_queue.put_nowait(None)
            except Exception:
                pass

    def poll_client_events(self, client_id: str, *, timeout_seconds: float) -> list[dict[str, object]]:
        session = self._get_client_session(client_id)
        if session is None:
            raise LookupError(f"Client session {client_id} was not found.")
        session.last_seen_monotonic = time.monotonic()
        bounded_timeout = max(0.0, min(float(timeout_seconds), MAX_EVENT_POLL_SECONDS))
        if bounded_timeout <= 0.0:
            return self._drain_client_events(session)
        try:
            item = session.event_queue.get(timeout=bounded_timeout)
        except queue.Empty:
            session.last_seen_monotonic = time.monotonic()
            return []
        if item is None:
            raise LookupError(f"Client session {client_id} is closed.")
        events = [item]
        events.extend(self._drain_client_events(session))
        session.last_seen_monotonic = time.monotonic()
        return events

    def _drain_client_events(self, session: ClientSession) -> list[dict[str, object]]:
        drained: list[dict[str, object]] = []
        while True:
            try:
                item = session.event_queue.get_nowait()
            except queue.Empty:
                break
            if item is None:
                break
            drained.append(item)
            if len(drained) >= 99:
                break
        return drained

    def _get_client_session(self, client_id: str) -> ClientSession | None:
        with self._client_sessions_lock:
            return self._client_sessions.get(client_id)

    def touch_client_session(self, client_id: str) -> None:
        session = self._get_client_session(client_id)
        if session is not None:
            session.last_seen_monotonic = time.monotonic()

    def _enqueue_client_event(self, client_id: str, payload: dict[str, object]) -> None:
        session = self._get_client_session(client_id)
        if session is None:
            return
        try:
            session.event_queue.put_nowait(payload)
        except Exception:
            return

    def _poll_client_sessions(self) -> None:
        while not self._client_reaper_stop.wait(5.0):
            stale_client_ids: list[str] = []
            now = time.monotonic()
            with self._client_sessions_lock:
                for client_id, session in list(self._client_sessions.items()):
                    if now - session.last_seen_monotonic > CLIENT_SESSION_IDLE_SECONDS:
                        stale_client_ids.append(client_id)
            for client_id in stale_client_ids:
                self.close_client_session(client_id)

    def register_client(self, client_id: str, sender: Callable[[dict[str, object]], None]) -> None:
        with self._clients_lock:
            self._clients[client_id] = sender

    def unregister_client(self, client_id: str) -> None:
        with self._clients_lock:
            self._clients.pop(client_id, None)
        with self._executors_lock:
            executor = self._executors.pop(client_id, None)
        if executor is not None:
            released = self.backend.tool_request_service.release_claims_for_client(client_id=client_id)
            for tool_request in released:
                self._broadcast_tool_state("tool.requeued", tool_request, {"reason": "executor_disconnected"})
                self._send_tool_requested_to_matching_executors(tool_request)

    def send_event(self, client_id: str, event: str, data: dict[str, object]) -> None:
        sender = None
        with self._clients_lock:
            sender = self._clients.get(client_id)
        if sender is None:
            return
        sender({"type": "event", "event": event, "data": data})

    def health_payload(self) -> dict[str, object]:
        return {
            "ok": True,
            **protocol_version_payload(),
            "server": "openai_workspace_backend",
            "transport": "http_poll",
            "transports": ["http_poll", "websocket"],
            "websocket_path": "/ws",
            "llm_provider": self._llm_provider.capabilities().provider_name,
            "managed_token": self._managed_token,
            "enabled_llm_providers": list_enabled_provider_names(self.backend.llm_provider),
            "auth_required": not self.backend.auth_service.no_auth,
            "no_auth": self.backend.auth_service.no_auth,
        }

    async def _handle_options(self, request: web.Request) -> web.Response:
        del request
        return self._json_response({}, status=204)

    async def _handle_health(self, request: web.Request) -> web.Response:
        del request
        return self._json_response(self.health_payload())

    async def _handle_image_cache_get(self, request: web.Request) -> web.StreamResponse:
        cache_key = str(request.match_info.get("cache_key") or "").strip()
        if not IMAGE_CACHE_KEY_RE.match(cache_key):
            raise web.HTTPNotFound()
        root = self._image_cache_dir.resolve(strict=False)
        path = (root / cache_key).resolve(strict=False)
        try:
            path.relative_to(root)
        except ValueError:
            raise web.HTTPNotFound()
        if not path.exists() or not path.is_file():
            raise web.HTTPNotFound()
        content_type = mimetypes.guess_type(str(path))[0] or "application/octet-stream"
        response = web.FileResponse(path, headers={"Cache-Control": "public, max-age=31536000, immutable"})
        response.content_type = content_type
        return response

    async def _handle_session_open(self, request: web.Request) -> web.Response:
        try:
            payload = await self._decode_request_payload(request)
        except Exception as exc:
            return self._error_response(str(exc), status=400)
        try:
            self._require_matching_protocol_version(payload.get(PROTOCOL_VERSION_FIELD))
        except ValueError as exc:
            return self._error_response(str(exc), status=426)
        client_id = self.open_client_session()
        return self._json_response({"ok": True, "result": {"client_id": client_id, **protocol_version_payload()}})

    async def _handle_session_close(self, request: web.Request) -> web.Response:
        client_id = self._extract_client_id_from_request(request)
        if not client_id:
            return self._error_response("Missing X-Workspace-Client-ID header.", status=400)
        self.close_client_session(client_id)
        return self._json_response({"ok": True, "result": {}})

    async def _handle_events(self, request: web.Request) -> web.Response:
        client_id = str(request.query.get("client_id") or "").strip()
        if not client_id:
            return self._error_response("Missing client_id query parameter.", status=400)
        timeout_text = str(request.query.get("timeout") or "1.0").strip()
        try:
            timeout = float(timeout_text)
        except ValueError:
            timeout = 1.0
        try:
            events = await asyncio.to_thread(self.poll_client_events, client_id, timeout_seconds=timeout)
        except LookupError as exc:
            return self._error_response(str(exc), status=410)
        return self._json_response({"ok": True, "events": events})

    async def _handle_rpc(self, request: web.Request) -> web.Response:
        request_id = None
        try:
            payload = await self._decode_request_payload(request)
            request_id = payload.get("id")
            method = str(payload.get("method") or "").strip()
            client_id = self._extract_client_id_from_request(request)
            if not client_id and method != "ping":
                raise ValueError("Missing X-Workspace-Client-ID header.")
            if client_id:
                self.touch_client_session(client_id)
            result = await asyncio.to_thread(self.dispatch, client_id, payload)
            return self._json_response({"type": "response", "id": request_id, "ok": True, "result": result})
        except Exception as exc:
            return self._json_response(
                {"type": "response", "id": request_id, "ok": False, "error": {"message": str(exc)}},
                status=400,
            )

    async def _handle_websocket(self, request: web.Request) -> web.StreamResponse:
        try:
            self._require_matching_protocol_version(
                request.query.get(PROTOCOL_VERSION_FIELD) or request.headers.get(PROTOCOL_VERSION_HEADER)
            )
        except ValueError as exc:
            return self._error_response(str(exc), status=426)
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        client_id = self.open_client_session()
        send_lock = asyncio.Lock()
        send_task = asyncio.create_task(self._websocket_send_loop(ws, client_id=client_id, send_lock=send_lock))
        try:
            async for message in ws:
                if message.type == WSMsgType.TEXT:
                    text = str(message.data or "").strip()
                    if not text:
                        continue
                    request_id = None
                    try:
                        payload = json.loads(text)
                        if not isinstance(payload, dict):
                            raise ValueError("Each request must be a JSON object.")
                        request_id = payload.get("id")
                        self.touch_client_session(client_id)
                        result = await asyncio.to_thread(self.dispatch, client_id, payload)
                        response = {"type": "response", "id": request_id, "ok": True, "result": result}
                    except Exception as exc:
                        response = {
                            "type": "response",
                            "id": request_id,
                            "ok": False,
                            "error": {"message": str(exc)},
                        }
                    await self._websocket_send_json(ws, response, send_lock=send_lock)
                    continue
                if message.type == WSMsgType.ERROR:
                    LOGGER.debug("backend_ws_error client_id=%s error=%s", client_id, ws.exception())
                    break
                if message.type in {WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED}:
                    break
        finally:
            send_task.cancel()
            with suppress(asyncio.CancelledError):
                await send_task
            self.close_client_session(client_id)
            with suppress(Exception):
                await ws.close()
        return ws

    async def _websocket_send_loop(
        self,
        ws: web.WebSocketResponse,
        *,
        client_id: str,
        send_lock: asyncio.Lock,
    ) -> None:
        while not ws.closed:
            try:
                events = await asyncio.to_thread(self.poll_client_events, client_id, timeout_seconds=1.0)
            except LookupError:
                break
            except Exception:
                continue
            for payload in events:
                await self._websocket_send_json(ws, payload, send_lock=send_lock)

    async def _websocket_send_json(
        self,
        ws: web.WebSocketResponse,
        payload: dict[str, object],
        *,
        send_lock: asyncio.Lock,
    ) -> None:
        async with send_lock:
            if ws.closed:
                return
            await ws.send_str(json.dumps(payload, ensure_ascii=False))

    async def _decode_request_payload(self, request: web.Request) -> dict[str, object]:
        payload = await request.json()
        if not isinstance(payload, dict):
            raise ValueError("Request body must be a JSON object.")
        return payload

    def _extract_client_id_from_request(self, request: web.Request) -> str:
        return str(request.headers.get("X-Workspace-Client-ID") or "").strip()

    @staticmethod
    def _require_matching_protocol_version(value: object) -> None:
        try:
            version = _parse_protocol_version(value)
        except ValueError as exc:
            raise ValueError(
                f"Protocol version mismatch: client={_format_protocol_version(value)} "
                f"backend={WORKSPACE_PROTOCOL_VERSION}."
            ) from exc
        if version != WORKSPACE_PROTOCOL_VERSION:
            raise ValueError(
                f"Protocol version mismatch: client={_format_protocol_version(value)} "
                f"backend={WORKSPACE_PROTOCOL_VERSION}."
            )

    def _error_response(self, message: str, *, status: int) -> web.Response:
        return self._json_response({"ok": False, "error": {"message": message}}, status=status)

    def _json_response(self, payload: dict[str, object], *, status: int = 200) -> web.Response:
        response = web.json_response(payload, status=status, dumps=lambda value: json.dumps(value, ensure_ascii=False))
        response.headers["Cache-Control"] = "no-store"
        response.headers["Access-Control-Allow-Origin"] = "*"
        response.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
        response.headers["Access-Control-Allow-Headers"] = (
            "Content-Type, X-Workspace-Client-ID, X-Workspace-Protocol-Version"
        )
        return response

    def broadcast_event(self, event: str, data: dict[str, object], *, persist: bool = True) -> None:
        if not persist:
            self._broadcast_event_local(event, data)
            return
        event_id = self._record_change_event(event, data)
        self._broadcast_event_local(event, self._with_change_event_id(data, event_id))

    def _broadcast_event_local(self, event: str, data: dict[str, object]) -> None:
        with self._clients_lock:
            senders = list(self._clients.items())
        for client_id, sender in senders:
            session = self._get_client_session(client_id)
            payload_data = self._event_payload_for_session(event, data, session)
            if payload_data is None:
                continue
            sender({"type": "event", "event": event, "data": payload_data})

    def _event_payload_for_session(
        self,
        event: str,
        data: dict[str, object],
        session: ClientSession | None,
    ) -> dict[str, object] | None:
        if event == "settings.changed" and "settings" in data:
            user = self._refresh_session_user(session) if session is not None else None
            token = set_current_user(user)
            try:
                return {"settings": self._settings_snapshot()}
            finally:
                reset_current_user(token)
        if self._is_visibility_invalidation_event(event, data):
            return self._visibility_invalidation_payload_for_session(data, session)
        if not self._event_targets_visible_to_session(event, data, session):
            return None
        return self._serialize_event_payload(data)

    def _is_visibility_invalidation_event(self, event: str, data: dict[str, object]) -> bool:
        if event == VISIBILITY_CHANGED_EVENT:
            return True
        if event != "workspace.changed":
            return False
        return str(data.get("reason") or "").strip() in VISIBILITY_INVALIDATION_REASONS

    def _visibility_invalidation_payload_for_session(
        self,
        data: dict[str, object],
        session: ClientSession | None,
    ) -> dict[str, object] | None:
        if session is None or session.user is None:
            return None
        affected_user_ids = self._event_user_ids(data)
        if affected_user_ids and session.user.id not in affected_user_ids:
            return None
        reason = str(data.get("reason") or "visibility_changed")
        if reason == "user_disabled":
            session.user = None
            return self._visibility_invalidation_payload(data, reason=reason, requires_auth_refresh=True)
        user = self._refresh_session_user(session)
        if user is None:
            return None
        return self._visibility_invalidation_payload(data, reason=reason)

    @staticmethod
    def _visibility_invalidation_payload(
        data: dict[str, object],
        *,
        reason: str,
        requires_auth_refresh: bool = False,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "reason": reason,
            "scope": "visibility",
            "requires_workspace_reload": True,
        }
        if requires_auth_refresh:
            payload["requires_auth_refresh"] = True
        change_event_id = _coerce_int(data.get("change_event_id"))
        if change_event_id is not None:
            payload["change_event_id"] = change_event_id
        return payload

    def _event_targets_visible_to_session(
        self,
        event: str,
        data: dict[str, object],
        session: ClientSession | None,
    ) -> bool:
        if event.startswith("tool."):
            conversation_id = self._event_conversation_id(data)
            if conversation_id is None:
                return True
            return self._session_can_access_conversation(session, conversation_id)
        if event not in {"workspace.changed", "conversation.changed"}:
            return True
        conversation_id = self._event_conversation_id(data)
        if conversation_id is not None:
            return self._session_can_access_conversation(session, conversation_id)
        node_id = self._event_node_id(data)
        if node_id is not None:
            return self._session_can_access_node(session, node_id)
        project_id = self._event_project_id(data)
        if project_id is not None:
            return self._session_can_access_project(session, project_id)
        return True

    @staticmethod
    def _event_conversation_id(data: dict[str, object]) -> int | None:
        direct = _coerce_int(data.get("conversation_id"))
        if direct is not None:
            return direct
        tool_request = data.get("tool_request")
        if isinstance(tool_request, dict):
            return _coerce_int(tool_request.get("conversation_id"))
        return None

    @staticmethod
    def _event_node_id(data: dict[str, object]) -> int | None:
        direct = _coerce_node_int(data.get("node_id"))
        if direct is not None:
            return direct
        return _coerce_node_int(data.get("target_node_id"))

    @staticmethod
    def _event_project_id(data: dict[str, object]) -> int | None:
        return _coerce_int(data.get("project_id"))

    @staticmethod
    def _event_user_ids(data: dict[str, object]) -> set[int]:
        ids: set[int] = set()
        raw_values = data.get("affected_user_ids")
        if isinstance(raw_values, (list, tuple, set)):
            for raw_value in raw_values:
                user_id = _coerce_int(raw_value)
                if user_id is not None:
                    ids.add(user_id)
        for key in ("affected_user_id",):
            user_id = _coerce_int(data.get(key))
            if user_id is not None:
                ids.add(user_id)
        return ids

    def _session_can_access_conversation(self, session: ClientSession | None, conversation_id: int) -> bool:
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return False
        user = self._refresh_session_user(session) if session is not None else None
        project = self.backend.project_repository.get(conversation.project_id)
        if project is None:
            return False
        path = self._build_raw_node_path(conversation.tree_node_id)
        return WorkspaceAccessPolicy(self.backend.database).user_can_access_node_path(
            user,
            project,
            path,
            right="browse",
        )

    def _session_can_access_node(self, session: ClientSession | None, node_id: int) -> bool:
        node = self.backend.tree_repository.get(node_id)
        if node is None:
            return False
        user = self._refresh_session_user(session) if session is not None else None
        project = self.backend.project_repository.get(node.project_id)
        if project is None:
            return False
        path = self._build_raw_node_path(node.id)
        return WorkspaceAccessPolicy(self.backend.database).user_can_access_node_path(
            user,
            project,
            path,
            right="visibility",
        )

    def _session_can_access_project(self, session: ClientSession | None, project_id: int) -> bool:
        user = self._refresh_session_user(session) if session is not None else None
        project = self.backend.project_repository.get(project_id)
        if project is None:
            return False
        root_node = self.backend.tree_repository.get_project_root(project_id)
        return WorkspaceAccessPolicy(self.backend.database).user_can_access_project(
            user,
            project,
            root_node=root_node,
            right="visibility",
        )

    def _build_raw_node_path(self, node_id: int) -> list[TreeNode]:
        path: list[TreeNode] = []
        current = self.backend.tree_repository.get(node_id)
        while current is not None:
            path.append(current)
            if current.parent_id is None:
                break
            current = self.backend.tree_repository.get(current.parent_id)
        return list(reversed(path))

    def _record_change_event(self, event: str, data: dict[str, object]) -> int:
        event_id = self._change_event_repository.append(
            origin_server_id=self._server_id,
            event_name=event,
            payload=data,
        )
        self._last_seen_change_event_id = max(self._last_seen_change_event_id, event_id)
        if event_id > 6000 and event_id % 1000 == 0:
            try:
                self._change_event_repository.prune_older_than_id(event_id - 5000)
            except Exception:
                pass
        return event_id

    @staticmethod
    def _with_change_event_id(data: dict[str, object], event_id: int) -> dict[str, object]:
        payload = dict(data)
        payload["change_event_id"] = event_id
        return payload

    def _poll_change_events(self) -> None:
        while not self._change_poller_stop.wait(0.35):
            try:
                events = self._change_event_repository.list_since(self._last_seen_change_event_id)
            except Exception:
                continue
            if not events:
                continue
            for event in events:
                self._last_seen_change_event_id = max(self._last_seen_change_event_id, event.id)
                if event.origin_server_id == self._server_id:
                    continue
                self._broadcast_event_local(event.event_name, self._with_change_event_id(event.payload, event.id))

    def server_close(self) -> None:
        change_poller_stop = getattr(self, "_change_poller_stop", None)
        if change_poller_stop is not None:
            change_poller_stop.set()
        change_poller_thread = getattr(self, "_change_poller_thread", None)
        if change_poller_thread is not None and change_poller_thread.is_alive():
            change_poller_thread.join(timeout=1.0)
        tool_lease_poller_stop = getattr(self, "_tool_lease_poller_stop", None)
        if tool_lease_poller_stop is not None:
            tool_lease_poller_stop.set()
        tool_lease_poller_thread = getattr(self, "_tool_lease_poller_thread", None)
        if tool_lease_poller_thread is not None and tool_lease_poller_thread.is_alive():
            tool_lease_poller_thread.join(timeout=1.0)
        client_reaper_stop = getattr(self, "_client_reaper_stop", None)
        if client_reaper_stop is not None:
            client_reaper_stop.set()
        client_reaper_thread = getattr(self, "_client_reaper_thread", None)
        if client_reaper_thread is not None and client_reaper_thread.is_alive():
            client_reaper_thread.join(timeout=1.0)
        with self._client_sessions_lock:
            client_ids = list(self._client_sessions.keys())
        for client_id in client_ids:
            self.close_client_session(client_id)
        LOGGER.info("backend_server_close")
        stop_event = self._stop_event
        if stop_event is not None:
            stop_event.set()
        loop = self._loop
        runner = self._runner
        if loop is not None:
            if runner is not None:
                with suppress(Exception):
                    loop.run_until_complete(runner.cleanup())
            asyncio.set_event_loop(None)
            with suppress(Exception):
                loop.close()
        self._runner = None
        self._site = None
        self._loop = None
        self._stop_event = None

    def dispatch(self, client_id: str, request: dict[str, object]) -> dict[str, object]:
        method = str(request.get("method") or "").strip()
        params = request.get("params")
        if not method:
            raise ValueError("Request is missing method.")
        if params is None:
            params = {}
        if not isinstance(params, dict):
            raise ValueError("params must be an object.")
        session = self._require_client_session(client_id) if client_id else None
        current_user = self._refresh_session_user(session) if session is not None else None
        token = set_current_user(current_user)
        try:
            if method == "ping":
                return self.health_payload()
            if method == "auth.status":
                return self._auth_status(client_id, params)
            if method == "auth.login":
                return self._auth_login(client_id, params)
            if method == "auth.logout":
                return self._auth_logout(client_id)
            if self._method_requires_identity(method) and current_user is None:
                raise PermissionError("Authentication is required for this method.")
            if method == "settings.get":
                return self._settings_snapshot()
            if method == "settings.update":
                return self._settings_update(params)
            if method == "agents.list":
                include_archived = bool(params.get("include_archived", False))
                return {"agents": [serialize_agent(agent) for agent in self.backend.agent_service.list_agents(include_archived=include_archived)]}
            if method == "agents.get":
                agent_id = _require_int(params, "agent_id")
                agent = self.backend.agent_service.get_agent(agent_id)
                if agent is None:
                    raise LookupError(f"Agent {agent_id} was not found")
                return {"agent": serialize_agent(agent)}
            if method == "agents.create":
                return self._agents_create(params)
            if method == "agents.update":
                return self._agents_update(params)
            if method == "agents.archive":
                return self._agents_archive(params)
            if method == "agents.address":
                return self._agents_address(params)
            if method == "agents.consult":
                return self._agents_consult(params)
            if method == "workspace.load":
                return serialize_workspace_snapshot(
                    self.backend.workspace_service.load_workspace(),
                    node_authority=self.node_authority,
                )
            if method == "workspace.list":
                return serialize_workspace_browse_result(
                    self.backend.workspace_service.list_channels(str(params.get("path") or "/")),
                    node_authority=self.node_authority,
                )
            if method == "workspace.list_node_children":
                children = self.backend.workspace_service.list_node_children(
                    self._node_or_ref_param(params, "node_id")
                )
                return {
                    "tree_nodes": [
                        serialize_tree_node(node, node_authority=self.node_authority)
                        for node in children
                    ]
                }
            if method == "workspace.read_file":
                return self.backend.workspace_service.read_file(
                    self._node_or_ref_param(params, "node_id"),
                    max_bytes=int(params.get("max_bytes") or 65536),
                )
            if method == "workspace.get_state_token":
                return {"token": self.backend.workspace_service.get_state_token()}
            if method == "workspace.get_node":
                node_id = self._node_param(params, "node_id")
                node = self.backend.workspace_service.get_node(node_id)
                if node is None:
                    raise LookupError(f"Tree node {node_id} was not found")
                return self._serialize_node(node)
            if method == "workspace.get_project":
                project_id = _require_int(params, "project_id")
                project = self.backend.workspace_service.get_project(project_id)
                if project is None:
                    raise LookupError(f"Project {project_id} was not found")
                return serialize_dataclass(project)
            if method == "workspace.get_conversation_for_node":
                node_id = self._node_param(params, "node_id")
                conversation = self.backend.workspace_service.get_conversation_for_node(node_id)
                if conversation is None:
                    raise LookupError(f"Conversation for node {node_id} was not found")
                return self._serialize_conversation(conversation)
            if method == "workspace.get_node_path":
                node_id = self._node_param(params, "node_id")
                return {
                    "path": [
                        self._serialize_node(node)
                        for node in self.backend.workspace_service.get_node_path(node_id)
                    ]
                }
            if method == "workspace.get_project_summary":
                project_id = _require_int(params, "project_id")
                return serialize_project_summary(
                    self.backend.workspace_service.get_project_summary(project_id),
                    node_authority=self.node_authority,
                )
            if method == "workspace.get_category_settings":
                node_id = self._node_param(params, "node_id")
                return serialize_category_settings(self.backend.workspace_service.get_category_settings(node_id))
            if method == "workspace.get_category_summary":
                node_id = self._node_param(params, "node_id")
                return serialize_category_summary(
                    self.backend.workspace_service.get_category_summary(node_id),
                    node_authority=self.node_authority,
                )
            if method == "workspace.resolve_remote_alias":
                remote_alias = self.backend.workspace_service.resolve_remote_alias(self._node_param(params, "node_id"))
                payload = serialize_dataclass(remote_alias)
                payload["mount_node_id"] = (
                    qualify_node_id(payload["mount_node_id"], authority=self.node_authority)
                    if payload.get("mount_node_id") is not None
                    else None
                )
                return {"remote_alias": payload}
            if method == "workspace.set_remote_alias":
                return self._workspace_set_remote_alias(params)
            if method == "workspace.clear_remote_alias":
                return self._workspace_clear_remote_alias(params)
            if method == "workspace.list_move_targets":
                node_id = self._node_param(params, "node_id")
                return {
                    "targets": serialize_move_targets(
                        self.backend.workspace_service.list_move_targets(node_id),
                        node_authority=self.node_authority,
                    )
                }
            if method == "workspace.get_category_drop_options":
                options = self.backend.workspace_service.get_category_drop_options(
                    self._node_param(params, "node_id"),
                    self._node_param(params, "target_parent_id"),
                )
                payload = serialize_dataclass(options)
                payload["source_node_id"] = qualify_node_id(payload["source_node_id"], authority=self.node_authority)
                payload["target_parent_id"] = qualify_node_id(payload["target_parent_id"], authority=self.node_authority)
                return {
                    "options": payload
                }
            if method == "workspace.create_project":
                return self._workspace_create_project(params)
            if method == "workspace.update_project_settings":
                return self._workspace_update_project(params)
            if method == "workspace.create_category":
                return self._workspace_create_category(params)
            if method == "workspace.create_remote_alias":
                return self._workspace_create_remote_alias(params)
            if method == "workspace.create_local_alias":
                return self._workspace_create_local_alias(params)
            if method == "workspace.update_category_settings":
                return self._workspace_update_category(params)
            if method == "workspace.create_conversation":
                return self._workspace_create_conversation(params)
            if method == "workspace.move_node":
                return self._workspace_move_node(params)
            if method == "workspace.delete_node":
                return self._workspace_delete_node(params)
            if method == "conversation.get_snapshot":
                conversation_id = _require_int(params, "conversation_id")
                snapshot = serialize_conversation_snapshot(
                    self.backend.conversation_service.get_snapshot(conversation_id),
                    node_authority=self.node_authority,
                )
                snapshot["executors"] = [
                    serialize_executor_registration(executor, node_authority=self.node_authority)
                    for executor in self._list_executors_for_snapshot(conversation_id)
                ]
                snapshot["state_token"] = self._conversation_state_token(
                    conversation_id,
                    base_token=str(snapshot.get("state_token") or ""),
                )
                snapshot["global_state_token"] = self.backend.workspace_service.get_state_token()
                return snapshot
            if method == "conversation.get_state_token":
                conversation_id = _require_int(params, "conversation_id")
                return {"token": self._conversation_state_token(conversation_id)}
            if method == "conversation.get":
                conversation_id = _require_int(params, "conversation_id")
                conversation = self.backend.conversation_service.get_conversation(conversation_id)
                if conversation is None:
                    raise LookupError(f"Conversation {conversation_id} was not found")
                return self._serialize_conversation(conversation)
            if method == "conversation.set_agent_roster":
                return self._conversation_set_agent_roster(params)
            if method in {"conversation.set_disabled_executors", "conversation.set_disabled_global_executors"}:
                return self._conversation_set_disabled_executors(params)
            if method == "conversation.update_settings":
                return self._conversation_update_settings(params)
            if method == "conversation.update_summary_settings":
                return self._conversation_update_summary_settings(params)
            if method == "conversation.export_markdown":
                conversation_id = _require_int(params, "conversation_id")
                return {"markdown": self.backend.conversation_service.export_transcript_markdown(conversation_id)}
            if method == "conversation.upload_file":
                return self._conversation_upload_file(client_id, params)
            if method == "metrics.get_snapshot":
                return build_api_metrics_snapshot(
                    self.backend.settings_service,
                    self.backend.message_repository,
                    self.backend.llm_provider.capabilities(),
                )
            if method == "executor.register":
                return self._executor_register(client_id, params)
            if method == "executor.list_global":
                return self._executor_list_global()
            if method == "executor.heartbeat":
                return self._executor_heartbeat(client_id, params)
            if method == "executor.unregister":
                return self._executor_unregister(client_id)
            if method == "tool.create_request":
                return self._tool_create_request(client_id, params)
            if method == "tool.get_request":
                tool_request_id = _require_int(params, "tool_request_id")
                tool_request = self.backend.tool_request_service.get_request(tool_request_id)
                if tool_request is None:
                    raise LookupError(f"Tool request {tool_request_id} was not found")
                return {"tool_request": serialize_tool_request(tool_request)}
            if method == "tool.list_requests":
                return self._tool_list_requests(client_id, params)
            if method == "tool.claim":
                return self._tool_claim(client_id, params)
            if method == "tool.submit_result":
                return self._tool_submit_result(client_id, params)
            if method == "tool.submit_error":
                return self._tool_submit_error(client_id, params)
            if method == "chat.send":
                return self._chat_send(client_id, params)
            if method == "chat.append_message":
                return self._chat_append_message(params)
            if method == "chat.respond_as_agent":
                return self._chat_respond_as_agent(client_id, params)
            if method == "chat.summarize_agent":
                return self._chat_summarize_agent(client_id, params)
            if method == "chat.generate_summary":
                return self._chat_generate_summary(client_id, params)
            if method == "chat.update_summary_append":
                return self._chat_update_summary_append(params)
            if method == "chat.stop":
                return self._chat_stop(params)
            raise ValueError(f"Unknown method: {method}")
        finally:
            reset_current_user(token)

    @staticmethod
    def _method_requires_identity(method: str) -> bool:
        return method not in {
            "ping",
            "auth.status",
            "auth.login",
            "auth.logout",
            "executor.register",
            "executor.list_global",
            "executor.heartbeat",
            "executor.unregister",
            "tool.get_request",
            "tool.list_requests",
            "tool.claim",
            "tool.submit_result",
            "tool.submit_error",
        }

    def _require_client_session(self, client_id: str) -> ClientSession:
        session = self._get_client_session(client_id)
        if session is None:
            raise LookupError(f"Client session {client_id} was not found.")
        return session

    def _refresh_session_user(self, session: ClientSession | None) -> User | None:
        if session is None or session.user is None:
            return None
        refreshed = self.backend.user_repository.get(session.user.id)
        if refreshed is None or refreshed.disabled:
            session.user = None
            return None
        session.user = refreshed
        return refreshed

    @staticmethod
    def _serialize_user(user: User | None) -> dict[str, object] | None:
        if user is None:
            return None
        return {
            "id": user.id,
            "login_name": user.login_name,
            "display_name": user.display_name,
            "role": user.role,
            "disabled": user.disabled,
            "created_at": user.created_at,
            "updated_at": user.updated_at,
        }

    def _auth_status_payload(self, session: ClientSession) -> dict[str, object]:
        user = self._refresh_session_user(session)
        is_guest = user is not None and user.role == "guest" and not user.disabled
        is_authenticated = user is not None and user.role != "guest" and not user.disabled
        return {
            **protocol_version_payload(),
            "authenticated": is_authenticated,
            "guest": is_guest,
            "auth_required": not self.backend.auth_service.no_auth,
            "no_auth": self.backend.auth_service.no_auth,
            "sqlite_allow_all_logins": self.backend.auth_service.sqlite_allow_all_logins,
            "user_id": user.id if user is not None else None,
            "login_name": user.login_name if user is not None else "",
            "display_name": user.display_name if user is not None else "",
            "user_role": user.role if user is not None else "",
            "user": self._serialize_user(user),
        }

    def _settings_snapshot_for_user(self, user: User | None) -> dict[str, object]:
        token = set_current_user(user)
        try:
            return self._settings_snapshot()
        finally:
            reset_current_user(token)

    def _auth_status(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_matching_protocol_version(params.get(PROTOCOL_VERSION_FIELD))
        session = self._require_client_session(client_id)
        return self._auth_status_payload(session)

    def _auth_login(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_matching_protocol_version(params.get(PROTOCOL_VERSION_FIELD))
        session = self._require_client_session(client_id)
        result = self.backend.auth_service.authenticate(
            login_name=_require_str(params, "login_name"),
            password=str(params.get("password") or ""),
        )
        session.user = result.user
        snapshot = self._settings_snapshot_for_user(result.user)
        self.send_event(client_id, "settings.changed", {"settings": snapshot})
        payload = self._auth_status_payload(session)
        payload["settings"] = snapshot
        return payload

    def _auth_logout(self, client_id: str) -> dict[str, object]:
        session = self._require_client_session(client_id)
        session.user = self.backend.auth_service.issue_guest_user() if self.backend.auth_service.no_auth else None
        snapshot = self._settings_snapshot_for_user(session.user)
        self.send_event(client_id, "settings.changed", {"settings": snapshot})
        payload = self._auth_status_payload(session)
        payload["settings"] = snapshot
        return payload

    def _conversation_state_token(self, conversation_id: int, *, base_token: str = "") -> str:
        base = base_token or self.backend.conversation_service.get_state_token(conversation_id)
        executors = self._list_executors_for_snapshot(conversation_id)
        executor_signature = ",".join(
            sorted(
                (
                    f"{executor.client_id}:{executor.name}:{executor.scope}:{executor.target_node_id or 0}:"
                    f"{executor.target_path_label}:{executor.executor_key or ''}:{int(executor.enabled_for_conversation)}:"
                    f"{int(executor.unsafe_full_access)}:{','.join(executor.allowed_roots)}:"
                    f"{','.join(sorted(executor.supported_tools))}:{executor.description}"
                )
                for executor in executors
            )
        )
        return f"{base}|executors:{len(executors)}:{executor_signature}"

    def _settings_update(self, params: dict[str, object]) -> dict[str, object]:
        if not self.backend.settings_service.current_user_is_admin():
            raise PermissionError("Only admin accounts can update workspace-wide settings.")
        setters = {
            "api_key": self.backend.settings_service.set_api_key,
            "admin_api_key": self.backend.settings_service.set_admin_api_key,
            "agent_instructions": self.backend.settings_service.set_agent_instructions,
            "default_model": self.backend.settings_service.set_default_model,
            "default_response_profile": self.backend.settings_service.set_default_response_profile,
            "default_reasoning_effort": self.backend.settings_service.set_default_reasoning_effort,
            "default_instruction_text": self.backend.settings_service.set_default_instruction_text,
            "default_temperature": self.backend.settings_service.set_default_temperature,
            "new_conversation_inherits_project_settings": self.backend.settings_service.set_new_conversations_inherit_project_settings,
            "auto_generate_titles": self.backend.settings_service.set_auto_generate_titles,
        }
        for key, value in params.items():
            setter = setters.get(key)
            if setter is None:
                continue
            setter(value)
        snapshot = self._settings_snapshot()
        self.broadcast_event("settings.changed", {"settings": snapshot})
        return snapshot

    def _settings_snapshot(self) -> dict[str, object]:
        snapshot = self.backend.settings_service.export_for_json()
        capabilities = self._llm_provider.capabilities()
        capabilities_by_provider = provider_capabilities_by_name(self._llm_provider)
        snapshot["llm_provider"] = capabilities.provider_name
        snapshot["provider_capabilities"] = asdict(capabilities)
        snapshot["provider_capabilities_by_name"] = {
            provider_name: asdict(payload)
            for provider_name, payload in capabilities_by_provider.items()
        }
        snapshot["enabled_llm_providers"] = list_enabled_provider_names(self._llm_provider)
        snapshot["available_models"] = self._llm_provider.list_models()
        snapshot["auth_required"] = not self.backend.auth_service.no_auth
        snapshot["no_auth"] = self.backend.auth_service.no_auth
        snapshot["sqlite_allow_all_logins"] = self.backend.auth_service.sqlite_allow_all_logins
        return snapshot

    def _agents_create(self, params: dict[str, object]) -> dict[str, object]:
        agent = self.backend.agent_service.create_agent(
            name=_require_str(params, "name"),
            description=str(params.get("description") or ""),
            model=_optional_str(params.get("model")),
            response_profile=_optional_str(params.get("response_profile")),
            reasoning_effort=_optional_str(params.get("reasoning_effort")),
            instruction_text=str(params.get("instruction_text") or ""),
            instruction_mode=_optional_str(params.get("instruction_mode")) or "append",
            temperature=_optional_float(params.get("temperature")),
            context_window=_optional_positive_int(params.get("context_window"), name="context_window"),
        )
        self.broadcast_event("workspace.changed", {"reason": "agent_created", "agent_id": agent.id})
        return {"agent": serialize_agent(agent)}

    def _agents_update(self, params: dict[str, object]) -> dict[str, object]:
        agent = self.backend.agent_service.update_agent(
            _require_int(params, "agent_id"),
            name=_require_str(params, "name"),
            description=str(params.get("description") or ""),
            model=_optional_str(params.get("model")),
            response_profile=_optional_str(params.get("response_profile")),
            reasoning_effort=_optional_str(params.get("reasoning_effort")),
            instruction_text=str(params.get("instruction_text") or ""),
            instruction_mode=_optional_str(params.get("instruction_mode")) or "append",
            temperature=_optional_float(params.get("temperature")),
            context_window=_optional_positive_int(params.get("context_window"), name="context_window"),
            archived=bool(params.get("archived", False)),
        )
        self.broadcast_event("workspace.changed", {"reason": "agent_updated", "agent_id": agent.id})
        return {"agent": serialize_agent(agent)}

    def _agents_archive(self, params: dict[str, object]) -> dict[str, object]:
        agent = self.backend.agent_service.archive_agent(
            _require_int(params, "agent_id"),
            archived=bool(params.get("archived", True)),
        )
        self.broadcast_event("workspace.changed", {"reason": "agent_updated", "agent_id": agent.id})
        return {"agent": serialize_agent(agent)}

    def _agents_consult(self, params: dict[str, object]) -> dict[str, object]:
        consultation = self.backend.agent_consult_service.consult(
            conversation_id=_require_int(params, "conversation_id"),
            target_agent_id=_require_int(params, "target_agent_id"),
            task_text=_require_str(params, "task_text"),
            caller_agent_instance_id=_optional_int(params.get("caller_agent_instance_id")),
            context_mode=_optional_str(params.get("context_mode")) or "isolated",
        )
        return {"consultation": serialize_dataclass(consultation)}

    def _agents_address(self, params: dict[str, object]) -> dict[str, object]:
        delivery = self.backend.agent_address_service.address(
            source_conversation_id=_require_int(params, "source_conversation_id"),
            target_conversation_id=_optional_int(params.get("target_conversation_id")),
            target_conversation_ref=_optional_str(params.get("target_conversation_ref")),
            target_agent_ref=_require_str(params, "target_agent_ref"),
            task_text=_require_str(params, "task_text"),
            caller_agent_instance_id=_optional_int(params.get("caller_agent_instance_id")),
        )
        target_conversation = self.backend.conversation_service.get_conversation(delivery.target_conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_addressed",
                "conversation_id": delivery.target_conversation_id,
                "node_id": target_conversation.tree_node_id if target_conversation is not None else None,
                "message_id": delivery.message_id,
            },
        )
        return {"delivery": serialize_dataclass(delivery)}

    def _workspace_create_project(self, params: dict[str, object]) -> dict[str, object]:
        project, root_node = self.backend.workspace_service.create_project(
            _require_str(params, "name"),
            str(params.get("description") or ""),
            default_model=_optional_str(params.get("default_model")),
            default_response_profile=_optional_str(params.get("default_response_profile")),
            default_reasoning_effort=_optional_str(params.get("default_reasoning_effort")),
            instruction_text=str(params.get("instruction_text") or ""),
            instruction_mode=_optional_str(params.get("instruction_mode")) or "inherit",
            default_temperature=_optional_float(params.get("default_temperature")),
            inherit_by_default=_optional_bool(params.get("inherit_by_default")),
            archived=bool(params.get("archived", False)),
        )
        payload = {
            "project": serialize_dataclass(project),
            "root_node": self._serialize_node(root_node),
        }
        self.broadcast_event("workspace.changed", {"reason": "project_created", "project_id": project.id, "node_id": root_node.id})
        return payload

    def _workspace_update_project(self, params: dict[str, object]) -> dict[str, object]:
        project_id = _require_int(params, "project_id")
        current_project = self.backend.workspace_service.get_project(project_id)
        if current_project is None:
            raise LookupError(f"Project {project_id} was not found")
        project, root_node = self.backend.workspace_service.update_project_settings(
            project_id,
            name=_require_str(params, "name"),
            description=str(params.get("description") or ""),
            default_model=_optional_str(params.get("default_model")),
            default_response_profile=_optional_str(params.get("default_response_profile")),
            default_reasoning_effort=_optional_str(params.get("default_reasoning_effort")),
            instruction_text=str(params.get("instruction_text") or ""),
            instruction_mode=_optional_str(params.get("instruction_mode")) or current_project.instruction_mode,
            default_temperature=_optional_float(params.get("default_temperature")),
            inherit_by_default=_require_bool(params, "inherit_by_default"),
            archived=bool(params.get("archived", False)),
        )
        self.broadcast_event("workspace.changed", {"reason": "project_updated", "project_id": project.id, "node_id": root_node.id})
        return {
            "project": serialize_dataclass(project),
            "root_node": self._serialize_node(root_node),
        }

    def _workspace_create_category(self, params: dict[str, object]) -> dict[str, object]:
        selected_node_id = (
            params.get("selected_node_id")
            if params.get("selected_node_id") is not None
            else params.get("parent_node_id", params.get("parent", 0))
        )
        node = self.backend.workspace_service.create_category(
            local_sql_node_id(selected_node_id, expected_authority=self.node_authority),
            title=_require_str(params, "title"),
            description=str(params.get("description") or ""),
            default_model=_optional_str(params.get("default_model")),
            default_response_profile=_optional_str(params.get("default_response_profile")),
            default_reasoning_effort=_optional_str(params.get("default_reasoning_effort")),
            instruction_text=str(params.get("instruction_text") or ""),
            instruction_mode=_optional_str(params.get("instruction_mode")) or "inherit",
            default_temperature=_optional_float(params.get("default_temperature")),
            can_read_parent_memories=bool(params.get("can_read_parent_memories", True)),
        )
        self.broadcast_event("workspace.changed", {"reason": "category_created", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_create_remote_alias(self, params: dict[str, object]) -> dict[str, object]:
        parent_node_id = (
            params.get("parent_node_id")
            if params.get("parent_node_id") is not None
            else params.get("selected_node_id", params.get("parent", 0))
        )
        node = self.backend.workspace_service.create_remote_alias(
            local_sql_node_id(parent_node_id, expected_authority=self.node_authority),
            title=_require_str(params, "title"),
            host=_require_str(params, "host"),
            port=_require_int(params, "port"),
            remote_node_id=str(params.get("remote_node_id") or params.get("path") or "/"),
            label=str(params.get("label") or ""),
        )
        self.broadcast_event(
            "workspace.changed",
            {"reason": "remote_alias_created", "project_id": node.project_id, "node_id": node.id},
        )
        return {"node": self._serialize_node(node)}

    def _workspace_update_category(self, params: dict[str, object]) -> dict[str, object]:
        node_id = self._node_param(params, "node_id")
        current_settings = self.backend.workspace_service.get_category_settings(node_id)
        node = self.backend.workspace_service.update_category_settings(
            node_id,
            title=_require_str(params, "title"),
            description=str(params.get("description") or ""),
            default_model=_optional_str(params.get("default_model")),
            default_response_profile=_optional_str(params.get("default_response_profile")),
            default_reasoning_effort=_optional_str(params.get("default_reasoning_effort")),
            instruction_text=str(params.get("instruction_text") or ""),
            instruction_mode=_optional_str(params.get("instruction_mode")) or current_settings.instruction_mode,
            default_temperature=_optional_float(params.get("default_temperature")),
            can_read_parent_memories=bool(params.get("can_read_parent_memories", True)),
        )
        self.broadcast_event("workspace.changed", {"reason": "category_updated", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_set_remote_alias(self, params: dict[str, object]) -> dict[str, object]:
        node = self.backend.workspace_service.set_remote_alias(
            self._node_param(params, "node_id"),
            host=_require_str(params, "host"),
            port=_require_int(params, "port"),
            path=str(params.get("path") or "/"),
            label=str(params.get("label") or ""),
        )
        self.broadcast_event("workspace.changed", {"reason": "remote_alias_updated", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_clear_remote_alias(self, params: dict[str, object]) -> dict[str, object]:
        node = self.backend.workspace_service.clear_remote_alias(self._node_param(params, "node_id"))
        self.broadcast_event("workspace.changed", {"reason": "remote_alias_cleared", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_create_local_alias(self, params: dict[str, object]) -> dict[str, object]:
        node = self.backend.workspace_service.create_local_alias(
            self._node_param(params, "parent_node_id"),
            self._node_param(params, "target_node_id"),
            title=_optional_str(params.get("title")),
        )
        self.broadcast_event("workspace.changed", {"reason": "local_alias_created", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_create_conversation(self, params: dict[str, object]) -> dict[str, object]:
        tree_node, conversation = self.backend.workspace_service.create_conversation_with_project_defaults(
            self._node_param(params, "selected_node_id"),
            title=str(params.get("title") or "New Chat"),
        )
        self.broadcast_event(
            "workspace.changed",
            {"reason": "conversation_created", "project_id": conversation.project_id, "node_id": tree_node.id, "conversation_id": conversation.id},
        )
        return {
            "tree_node": self._serialize_node(tree_node),
            "conversation": self._serialize_conversation(conversation),
        }

    def _workspace_move_node(self, params: dict[str, object]) -> dict[str, object]:
        node = self.backend.workspace_service.move_node(
            self._node_param(params, "node_id"),
            self._node_param(params, "new_parent_id"),
        )
        self.broadcast_event("workspace.changed", {"reason": "node_moved", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_delete_node(self, params: dict[str, object]) -> dict[str, object]:
        node_id = self._node_param(params, "node_id")
        node = self.backend.workspace_service.get_node(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        self.backend.workspace_service.delete_or_archive_node(node_id)
        self.broadcast_event("workspace.changed", {"reason": "node_deleted", "project_id": node.project_id, "node_id": node_id})
        return {"deleted_node_id": qualify_node_id(node_id, authority=self.node_authority)}

    def _conversation_update_settings(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.update_conversation_settings(
            conversation_id,
            title=_require_str(params, "title"),
            inherits_project_defaults=_require_bool(params, "inherits_project_defaults"),
            model_override=_optional_str(params.get("model_override")),
            response_profile_override=_optional_str(params.get("response_profile_override")),
            reasoning_effort_override=_optional_str(params.get("reasoning_effort_override")),
            instruction_override=_optional_str(params.get("instruction_override")),
            temperature_override=_optional_float(params.get("temperature_override")),
            allow_remote_file_tools=_optional_bool(params.get("allow_remote_file_tools")),
            apply_global_agent_instructions=bool(params.get("apply_global_agent_instructions", False)),
        )
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "conversation_updated",
                "scope": "metadata",
                "project_id": conversation.project_id,
                "conversation_id": conversation.id,
                "node_id": conversation.tree_node_id,
            },
        )
        return {"conversation": self._serialize_conversation(conversation)}

    def _conversation_update_summary_settings(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.update_summary_settings(
            conversation_id,
            auto_compress_enabled=_require_bool(params, "auto_compress_enabled"),
            auto_compress_threshold_chars=_require_int(params, "auto_compress_threshold_chars"),
            summary_agent_id=_optional_int(params.get("summary_agent_id")),
        )
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "summary_settings_updated",
                "conversation_id": conversation.id,
                "node_id": conversation.tree_node_id,
            },
        )
        return {"conversation": self._serialize_conversation(conversation)}

    def _conversation_set_agent_roster(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        agent_instances = self.backend.conversation_service.replace_agent_roster(
            conversation_id,
            ordered_agent_ids=_list_of_ints(params.get("agent_ids")),
            active_agent_id=_require_int(params, "active_agent_id"),
        )
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "participants_updated",
                "conversation_id": conversation.id,
                "node_id": conversation.tree_node_id,
            },
        )
        return {"agent_instances": [serialize_agent_instance(item) for item in agent_instances]}

    def _conversation_set_disabled_executors(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.update_disabled_executor_keys(
            conversation_id,
            _list_of_str(params.get("disabled_executor_keys")),
        )
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "executors_updated",
                "conversation_id": conversation.id,
                "node_id": conversation.tree_node_id,
            },
        )
        return {"conversation": self._serialize_conversation(conversation)}

    def _executor_register(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if not self.backend.auth_service.no_auth:
            if user is None or user.disabled or user.role not in {"admin", "executor"}:
                raise PermissionError("Executor registration requires an executor or admin account.")
        registration = self.backend.tool_request_service.sanitize_registration(
            client_id=client_id,
            name=_optional_str(params.get("name")) or "",
            conversation_ids=_list_of_ints(params.get("conversation_ids")),
            target_node_id=self._optional_node_param(params.get("target_node_id")),
            allowed_roots=_list_of_str(params.get("allowed_roots")),
            unsafe_full_access=bool(params.get("unsafe_full_access", False)),
            supported_tools=_list_of_str(params.get("supported_tools")),
            scope=_optional_str(params.get("scope")) or "conversation",
            executor_key=_optional_str(params.get("executor_key")),
            description=str(params.get("description") or ""),
        )
        with self._executors_lock:
            self._executors[client_id] = registration
        matching_requests = self.backend.tool_request_service.list_matching_requests_for_executor(registration)
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "executor_registered",
                "client_id": client_id,
                "scope": registration.scope,
                "target_node_id": registration.target_node_id,
            },
            persist=False,
        )
        return {
            "client_id": client_id,
            "executor": serialize_executor_registration(registration, node_authority=self.node_authority),
            "tool_requests": [serialize_tool_request(request) for request in matching_requests],
        }

    def _executor_list_global(self) -> dict[str, object]:
        return {
            "executors": [
                serialize_executor_registration(registration, node_authority=self.node_authority)
                for registration in self._list_global_executors()
            ]
        }

    def _executor_heartbeat(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        lease_seconds = _optional_int(params.get("lease_seconds")) or DEFAULT_TOOL_LEASE_SECONDS
        registration = self._require_executor_registration(client_id)
        registration = self.backend.tool_request_service.touch_registration(registration)
        with self._executors_lock:
            self._executors[client_id] = registration
        claimed = self.backend.tool_request_service.renew_claims(
            registration=registration,
            lease_seconds=lease_seconds,
        )
        return {
            "executor": serialize_executor_registration(registration, node_authority=self.node_authority),
            "renewed_tool_request_ids": [request.id for request in claimed],
        }

    def _executor_unregister(self, client_id: str) -> dict[str, object]:
        with self._executors_lock:
            executor = self._executors.pop(client_id, None)
        if executor is None:
            return {"client_id": client_id, "released_tool_request_ids": []}
        released = self.backend.tool_request_service.release_claims_for_client(client_id=client_id)
        for tool_request in released:
            self._broadcast_tool_state("tool.requeued", tool_request, {"reason": "executor_unregistered"})
            self._send_tool_requested_to_matching_executors(tool_request)
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "executor_unregistered",
                "client_id": client_id,
                "scope": executor.scope,
                "target_node_id": executor.target_node_id,
            },
            persist=False,
        )
        return {
            "client_id": client_id,
            "released_tool_request_ids": [request.id for request in released],
        }

    def _tool_create_request(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        tool_request = self.backend.tool_request_service.create_request(
            conversation_id=conversation_id,
            tool_name=_require_str(params, "tool_name"),
            arguments_json=_require_dict(params, "arguments"),
            requested_by_user_id=self.backend.settings_service.get_current_user_id(),
            requested_by_client_id=client_id,
            request_message_id=_optional_int(params.get("request_message_id")),
            assistant_message_id=_optional_int(params.get("assistant_message_id")),
        )
        self._send_tool_requested_to_matching_executors(tool_request)
        self._broadcast_tool_state("tool.created", tool_request, {"requested_by_client_id": client_id})
        return {"tool_request": serialize_tool_request(tool_request)}

    def _tool_list_requests(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        limit = _optional_int(params.get("limit")) or 200
        conversation_id = _optional_int(params.get("conversation_id"))
        statuses = _list_of_str(params.get("statuses"))
        requests = self.backend.tool_request_service.list_requests(
            conversation_id=conversation_id,
            statuses=statuses or None,
            claimed_by_client_id=_optional_str(params.get("claimed_by_client_id")),
            limit=max(1, min(limit, 500)),
        )
        only_matching_executor = bool(params.get("only_matching_executor", False))
        if only_matching_executor:
            registration = self._require_executor_registration(client_id)
            requests = [
                request
                for request in requests
                if self.backend.tool_request_service.executor_matches_conversation(registration, request.conversation_id)
                and self.backend.tool_request_service.executor_supports_tool(registration, request.tool_name)
            ]
        return {"tool_requests": [serialize_tool_request(request) for request in requests]}

    def _tool_claim(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        registration = self._require_executor_registration(client_id)
        lease_seconds = _optional_int(params.get("lease_seconds")) or DEFAULT_TOOL_LEASE_SECONDS
        tool_request = self.backend.tool_request_service.claim_request(
            tool_request_id=_require_int(params, "tool_request_id"),
            registration=registration,
            lease_seconds=lease_seconds,
        )
        self._broadcast_tool_state("tool.claimed", tool_request)
        return {"tool_request": serialize_tool_request(tool_request)}

    def _tool_submit_result(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        registration = self._require_executor_registration(client_id)
        tool_request_id = _require_int(params, "tool_request_id")
        result_json = self._prepare_executor_result_for_storage(
            tool_request_id=tool_request_id,
            result_json=_require_dict(params, "result"),
            registration=registration,
        )
        tool_request = self.backend.tool_request_service.submit_result(
            tool_request_id=tool_request_id,
            client_id=client_id,
            result_json=result_json,
        )
        self._broadcast_tool_state("tool.completed", tool_request)
        return {"tool_request": serialize_tool_request(tool_request)}

    def _tool_submit_error(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_executor_registration(client_id)
        tool_request = self.backend.tool_request_service.submit_error(
            tool_request_id=_require_int(params, "tool_request_id"),
            client_id=client_id,
            error_text=_require_str(params, "error_text"),
        )
        self._broadcast_tool_state("tool.failed", tool_request)
        return {"tool_request": serialize_tool_request(tool_request)}

    def _prepare_executor_result_for_storage(
        self,
        *,
        tool_request_id: int,
        result_json: dict[str, object],
        registration: ExecutorRegistration,
    ) -> dict[str, object]:
        tool_request = self.backend.tool_request_service.get_request(tool_request_id)
        if tool_request is None or tool_request.tool_name != "cache_image":
            return result_json
        return self._store_cached_image_result(result_json, registration=registration)

    def _store_cached_image_result(
        self,
        result_json: dict[str, object],
        *,
        registration: ExecutorRegistration | None = None,
    ) -> dict[str, object]:
        encoded = str(result_json.get("content_base64") or "").strip()
        sha256 = str(result_json.get("sha256") or "").strip().lower()
        extension = _normalize_image_cache_extension(result_json.get("extension"))
        if not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise ValueError("cache_image result requires a valid sha256.")
        data = (
            _decode_cached_image_base64(encoded)
            if encoded
            else self._read_executor_cached_image_file(result_json, registration=registration)
        )
        if not data:
            raise ValueError("cache_image result contained no image bytes.")
        if len(data) > IMAGE_CACHE_MAX_STORE_BYTES:
            raise ValueError(f"cache_image result exceeds backend cache limit of {IMAGE_CACHE_MAX_STORE_BYTES} bytes.")
        actual_sha256 = _sha256_hex(data)
        if actual_sha256 != sha256:
            raise ValueError("cache_image result sha256 did not match content.")
        cache_key = f"{sha256}{extension}"
        self._image_cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self._image_cache_dir / cache_key
        if not cache_path.exists():
            cache_path.write_bytes(data)
        cached_url = self._image_cache_url(cache_key)
        stored = dict(result_json)
        stored.pop("content_base64", None)
        stored.pop("cache_file_path", None)
        stored.update(
            {
                "cache_key": cache_key,
                "cached_url": cached_url,
                "backend_cached": True,
                "size_bytes": len(data),
            }
        )
        return stored

    def _read_executor_cached_image_file(
        self,
        result_json: dict[str, object],
        *,
        registration: ExecutorRegistration | None,
    ) -> bytes:
        if registration is None:
            raise ValueError("cache_image file result requires executor registration.")
        raw_path = str(result_json.get("cache_file_path") or "").strip()
        if not raw_path:
            raise ValueError("cache_image result requires cache_file_path or content_base64.")
        path = Path(raw_path).expanduser().resolve(strict=False)
        if not registration.unsafe_full_access:
            allowed = [Path(root).expanduser().resolve(strict=False) for root in registration.allowed_roots]
            if not any(_path_is_relative_to(path, root) for root in allowed):
                raise ValueError("cache_image cache_file_path is outside the executor allowed roots.")
        if not path.exists() or not path.is_file():
            raise ValueError("cache_image cache_file_path does not exist.")
        size = path.stat().st_size
        if size > IMAGE_CACHE_MAX_STORE_BYTES:
            raise ValueError(f"cache_image file exceeds backend cache limit of {IMAGE_CACHE_MAX_STORE_BYTES} bytes.")
        return path.read_bytes()

    def _image_cache_url(self, cache_key: str) -> str:
        host, port = self.server_address
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        return f"http://{host}:{int(port)}/image-cache/{cache_key}"

    def _chat_send(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        text = _require_str(params, "text")
        titled_conversation = self._auto_title_from_first_user_message(conversation_id, text)
        prepared = self.backend.chat_session_service.prepare_send(conversation_id, text)
        expose_web_image_search = self._should_expose_web_image_search(
            instructions=prepared.instructions,
            agent_name=prepared.active_agent.name,
            latest_user_text=prepared.latest_user_text,
        )
        backend_tools = self._build_backend_function_tools(
            conversation_id=conversation_id,
            caller_agent_instance_id=prepared.active_agent_instance.id,
            include_web_image_search=expose_web_image_search,
        )
        resolved_provider = resolve_provider_for_model(self._llm_provider, prepared.effective_config.model)
        request = ProviderStreamRequest(
            api_key=self.backend.settings_service.get_resolved_api_key(),
            model=prepared.effective_config.model,
            messages=prepared.request_messages,
            latest_user_text=prepared.latest_user_text,
            instructions=self._augment_instructions_with_backend_tools(
                prepared.instructions,
                backend_tools=backend_tools,
                model=resolved_provider.model,
            ),
            tool_loop_context_messages=prepared.tool_loop_context_messages,
            temperature=prepared.temperature,
            context_window=prepared.effective_config.context_window,
            reasoning_effort=prepared.reasoning_effort,
            previous_response_id=prepared.previous_response_id,
            conversation_id=conversation_id,
            assistant_message_id=prepared.assistant_message.id,
            allow_web_tools=not expose_web_image_search,
            backend_tools=backend_tools,
            backend_tool_callback=lambda tool_name, arguments, stop_requested=None: self._execute_backend_function_tool(
                requested_by_client_id=client_id,
                conversation_id=conversation_id,
                caller_agent_instance_id=prepared.active_agent_instance.id,
                assistant_message_id=prepared.assistant_message.id,
                tool_name=tool_name,
                arguments=arguments,
                stop_requested=stop_requested,
            ),
        )
        stream = ActiveStream(
            stream_id=uuid.uuid4().hex,
            client_id=client_id,
            conversation_id=conversation_id,
            agent_instance_id=prepared.active_agent_instance.id,
            assistant_message_id=prepared.assistant_message.id,
            stop_event=threading.Event(),
            started_monotonic=time.monotonic(),
            last_activity_monotonic=time.monotonic(),
            auth_user=self._refresh_session_user(self._require_client_session(client_id)),
        )
        with self._streams_lock:
            self._streams[stream.stream_id] = stream

        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "chat_prepared",
                "conversation_id": conversation_id,
                "node_id": prepared.conversation.tree_node_id,
                "assistant_message_id": prepared.assistant_message.id,
                "user_message_id": prepared.user_message.id,
            },
        )

        worker = threading.Thread(
            target=self._run_chat_stream,
            args=(stream, request, prepared.conversation.tree_node_id),
            daemon=True,
            name=f"workspace-chat-{stream.stream_id[:8]}",
        )
        worker.start()
        return {
            "stream_id": stream.stream_id,
            "conversation_id": conversation_id,
            "assistant_message_id": prepared.assistant_message.id,
            "user_message_id": prepared.user_message.id,
            "user_message": serialize_dataclass(prepared.user_message),
            "assistant_message": serialize_dataclass(prepared.assistant_message),
            "effective_config": serialize_effective_config(prepared.effective_config),
        }

    def _chat_append_message(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        text = _require_str(params, "text")
        titled_conversation = self._auto_title_from_first_user_message(conversation_id, text)
        user_message = self.backend.chat_session_service.append_user_message(conversation_id, text)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "message_appended",
                "conversation_id": conversation_id,
                "node_id": titled_conversation.tree_node_id,
                "user_message_id": user_message.id,
            },
        )
        return {
            "conversation_id": conversation_id,
            "user_message_id": user_message.id,
            "user_message": serialize_dataclass(user_message),
        }

    def _chat_respond_as_agent(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        agent_id = _require_int(params, "agent_id")
        prepared, stream = self._start_manual_agent_response_stream(
            client_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
        )
        return {
            "stream_id": stream.stream_id,
            "conversation_id": conversation_id,
            "assistant_message_id": prepared.assistant_message.id,
            "assistant_message": serialize_dataclass(prepared.assistant_message),
            "effective_config": serialize_effective_config(prepared.effective_config),
        }

    def _chat_summarize_agent(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        agent_id = _require_int(params, "agent_id")
        prepared, stream = self._start_manual_agent_response_stream(
            client_id,
            conversation_id=conversation_id,
            agent_id=agent_id,
            response_mode="summary",
        )
        return {
            "stream_id": stream.stream_id,
            "conversation_id": conversation_id,
            "assistant_message_id": prepared.assistant_message.id,
            "assistant_message": serialize_dataclass(prepared.assistant_message),
            "effective_config": serialize_effective_config(prepared.effective_config),
        }

    def _chat_generate_summary(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        summary_agent_id = _optional_int(params.get("agent_id")) or conversation.summary_agent_id
        if summary_agent_id is not None:
            summarizer = self.backend.agent_service.get_agent(summary_agent_id)
            if summarizer is None:
                raise LookupError(f"Summary agent {summary_agent_id} was not found.")
        else:
            summarizer = self.backend.agent_service.get_agent_by_name("summarizer")
        if summarizer is None:
            raise LookupError("Choose a summary agent or create an agent named 'summarizer' before generating chat summaries.")
        prepared = self.backend.chat_session_service.prepare_conversation_summary(
            conversation_id,
            summarizer_agent=summarizer,
        )
        job_id = uuid.uuid4().hex
        with self._summary_jobs_lock:
            existing_job_id = self._summary_jobs_by_conversation.get(conversation_id)
            if existing_job_id:
                return {
                    "status": "already_running",
                    "summary_job_id": existing_job_id,
                    "conversation_id": conversation_id,
                }
            self._summary_jobs_by_conversation[conversation_id] = job_id

        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "summary_started",
                "conversation_id": conversation_id,
                "node_id": prepared.conversation.tree_node_id,
                "summary_job_id": job_id,
            },
        )
        worker = threading.Thread(
            target=self._run_conversation_summary_job,
            args=(job_id, prepared),
            daemon=True,
            name=f"workspace-summary-{job_id[:8]}",
        )
        worker.start()
        return {
            "status": "started",
            "summary_job_id": job_id,
            "conversation_id": conversation_id,
            "through_message_id": prepared.through_message_id,
            "effective_config": serialize_effective_config(prepared.effective_config),
        }

    def _chat_update_summary_append(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        summary_id = _require_int(params, "summary_id")
        manual_append_markdown = str(params.get("manual_append_markdown") or "")
        summary = self.backend.chat_session_service.update_conversation_summary_append(
            conversation_id,
            summary_id=summary_id,
            manual_append_markdown=manual_append_markdown,
        )
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "summary_updated",
                "conversation_id": conversation_id,
                "node_id": conversation.tree_node_id if conversation is not None else None,
                "summary_id": summary.id,
                "through_message_id": summary.through_message_id,
                "source": "manual_append",
            },
        )
        return {"summary": serialize_dataclass(summary)}

    def _start_manual_agent_response_stream(
        self,
        client_id: str,
        *,
        conversation_id: int,
        agent_id: int,
        response_mode: str = "manual",
    ):
        prepared = self.backend.chat_session_service.prepare_manual_agent_response(
            conversation_id,
            agent_id=agent_id,
            response_mode=response_mode,
        )
        expose_backend_tools = response_mode != "summary"
        expose_web_image_search = (
            expose_backend_tools
            and self._should_expose_web_image_search(
                instructions=prepared.instructions,
                agent_name=prepared.target_agent.name,
                latest_user_text=prepared.latest_user_text,
            )
        )
        backend_tools = (
            self._build_backend_function_tools(
                conversation_id=conversation_id,
                caller_agent_instance_id=prepared.target_agent_instance.id,
                include_web_image_search=expose_web_image_search,
            )
            if expose_backend_tools
            else []
        )
        resolved_provider = resolve_provider_for_model(self._llm_provider, prepared.effective_config.model)
        request = ProviderStreamRequest(
            api_key=self.backend.settings_service.get_resolved_api_key(),
            model=prepared.effective_config.model,
            messages=prepared.request_messages,
            latest_user_text=prepared.latest_user_text,
            instructions=(
                self._augment_instructions_with_backend_tools(
                    prepared.instructions,
                    backend_tools=backend_tools,
                    model=resolved_provider.model,
                )
                if backend_tools
                else prepared.instructions
            ),
            tool_loop_context_messages=prepared.tool_loop_context_messages,
            temperature=prepared.temperature,
            context_window=prepared.effective_config.context_window,
            reasoning_effort=prepared.reasoning_effort,
            previous_response_id=prepared.previous_response_id,
            conversation_id=conversation_id,
            assistant_message_id=prepared.assistant_message.id,
            allow_web_tools=expose_backend_tools and not expose_web_image_search,
            backend_tools=backend_tools,
            backend_tool_callback=lambda tool_name, arguments, stop_requested=None: self._execute_backend_function_tool(
                requested_by_client_id=client_id,
                conversation_id=conversation_id,
                caller_agent_instance_id=prepared.target_agent_instance.id,
                assistant_message_id=prepared.assistant_message.id,
                tool_name=tool_name,
                arguments=arguments,
                stop_requested=stop_requested,
            ),
        )
        stream = ActiveStream(
            stream_id=uuid.uuid4().hex,
            client_id=client_id,
            conversation_id=conversation_id,
            agent_instance_id=prepared.target_agent_instance.id,
            assistant_message_id=prepared.assistant_message.id,
            stop_event=threading.Event(),
            started_monotonic=time.monotonic(),
            last_activity_monotonic=time.monotonic(),
            auth_user=self._refresh_session_user(self._require_client_session(client_id)),
        )
        with self._streams_lock:
            self._streams[stream.stream_id] = stream

        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "chat_prepared",
                "conversation_id": conversation_id,
                "node_id": prepared.conversation.tree_node_id,
                "assistant_message_id": prepared.assistant_message.id,
            },
        )

        worker = threading.Thread(
            target=self._run_chat_stream,
            args=(stream, request, prepared.conversation.tree_node_id),
            daemon=True,
            name=f"workspace-chat-{stream.stream_id[:8]}",
        )
        worker.start()
        return prepared, stream

    def _auto_title_from_first_user_message(self, conversation_id: int, text: str):
        original_conversation = self.backend.conversation_service.get_conversation(conversation_id)
        titled_conversation = self.backend.conversation_service.auto_title_from_first_user_message(conversation_id, text)
        if original_conversation is not None and titled_conversation.title != original_conversation.title:
            self.broadcast_event(
                "workspace.changed",
                {
                    "reason": "conversation_updated",
                    "scope": "metadata",
                    "project_id": titled_conversation.project_id,
                    "conversation_id": titled_conversation.id,
                    "node_id": titled_conversation.tree_node_id,
                },
            )
        return titled_conversation

    def _chat_stop(self, params: dict[str, object]) -> dict[str, object]:
        stream_id = _optional_str(params.get("stream_id"))
        conversation_id = _optional_int(params.get("conversation_id"))
        stopped_ids: list[str] = []
        with self._streams_lock:
            for active_stream in list(self._streams.values()):
                if stream_id and active_stream.stream_id != stream_id:
                    continue
                if conversation_id is not None and active_stream.conversation_id != conversation_id:
                    continue
                active_stream.stop_event.set()
                stopped_ids.append(active_stream.stream_id)
        return {"stopped_stream_ids": stopped_ids}

    def _poll_tool_leases(self) -> None:
        while not self._tool_lease_poller_stop.wait(1.0):
            try:
                timed_out = self.backend.tool_request_service.expire_stale_claims()
            except Exception:
                continue
            for tool_request in timed_out:
                self._broadcast_tool_state("tool.requeued", tool_request, {"reason": "lease_expired"})
                self._send_tool_requested_to_matching_executors(tool_request)

    def _require_executor_registration(self, client_id: str) -> ExecutorRegistration:
        with self._executors_lock:
            registration = self._executors.get(client_id)
        if registration is None:
            raise PermissionError("This client is not registered as an executor.")
        return registration

    def _send_tool_requested_to_matching_executors(self, tool_request: ToolRequest) -> None:
        payload = {
            "tool_request": serialize_tool_request(tool_request),
        }
        for registration in self._list_executors_for_request(tool_request):
            self.send_event(
                registration.client_id,
                "tool.requested",
                payload,
            )

    def _has_matching_executor_for_tool(self, conversation_id: int, tool_name: str) -> bool:
        return bool(self._list_executors_for_tool(conversation_id, tool_name))

    def _list_registered_executors(self) -> list[ExecutorRegistration]:
        with self._executors_lock:
            return list(self._executors.values())

    def _list_global_executors(self) -> list[ExecutorRegistration]:
        registrations = self._list_registered_executors()
        matching = [
            self._decorate_executor_registration(registration)
            for registration in registrations
            if registration.scope == "global"
        ]
        return sorted(
            matching,
            key=lambda registration: (
                str(registration.name or "").strip().lower(),
                registration.client_id,
            ),
        )

    def _list_executors_for_snapshot(self, conversation_id: int) -> list[ExecutorRegistration]:
        registrations = self._list_registered_executors()
        matching = [
            registration
            for registration in registrations
            if self.backend.tool_request_service.executor_targets_conversation(registration, conversation_id)
        ]
        decorated = [
            replace(
                self._decorate_executor_registration(registration),
                enabled_for_conversation=self.backend.tool_request_service.executor_matches_conversation(
                    registration,
                    conversation_id,
                ),
            )
            for registration in matching
        ]
        return sorted(
            decorated,
            key=lambda registration: (
                _executor_scope_sort_order(registration.scope),
                str(registration.name or "").strip().lower(),
                registration.client_id,
            ),
        )

    def _list_executors_for_conversation(self, conversation_id: int) -> list[ExecutorRegistration]:
        registrations = self._list_registered_executors()
        matching = [
            registration
            for registration in registrations
            if self.backend.tool_request_service.executor_matches_conversation(registration, conversation_id)
        ]
        return sorted(
            matching,
            key=lambda registration: (
                _executor_scope_sort_order(registration.scope),
                str(registration.name or "").strip().lower(),
                registration.client_id,
            ),
        )

    def _list_executors_for_tool(self, conversation_id: int, tool_name: str) -> list[ExecutorRegistration]:
        registrations = self._list_registered_executors()
        matching = [
            registration
            for registration in registrations
            if self.backend.tool_request_service.executor_matches_conversation(registration, conversation_id)
            and self._executor_registration_exposes_tool(registration, tool_name)
        ]
        return sorted(
            matching,
            key=lambda registration: (
                _executor_scope_sort_order(registration.scope),
                str(registration.name or "").strip().lower(),
                registration.client_id,
            ),
        )

    def _decorate_executor_registration(self, registration: ExecutorRegistration) -> ExecutorRegistration:
        return replace(
            registration,
            target_path_label=self._executor_target_path_label(registration),
        )

    def _executor_target_path_label(self, registration: ExecutorRegistration) -> str:
        if registration.scope == "global":
            return "Global"
        if registration.target_node_id is None:
            return ""
        path = self.backend.workspace_service.get_node_path(registration.target_node_id)
        if not path:
            return ""
        return " / ".join(node.title for node in path)

    def _list_executors_for_request(self, tool_request: ToolRequest) -> list[ExecutorRegistration]:
        matching, _ = self._matching_executors_for_request(
            conversation_id=tool_request.conversation_id,
            tool_name=tool_request.tool_name,
            arguments=dict(tool_request.arguments_json or {}),
        )
        return matching

    def _matching_executors_for_request(
        self,
        *,
        conversation_id: int,
        tool_name: str,
        arguments: dict[str, object],
    ) -> tuple[list[ExecutorRegistration], list[str]]:
        candidates = self._list_executors_for_tool(conversation_id, tool_name)
        matching: list[ExecutorRegistration] = []
        rejections: list[str] = []
        for registration in candidates:
            mismatch = self.backend.tool_request_service.executor_request_mismatch_reason(
                registration,
                tool_name,
                arguments,
            )
            if mismatch is None:
                matching.append(registration)
                continue
            rejections.append(f"{registration.name}: {mismatch}")
        return matching, rejections

    def _execute_remote_tool_request(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int | None,
        tool_name: str,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        refreshed = self._run_remote_tool_request(
            requested_by_client_id=requested_by_client_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            tool_name=tool_name,
            arguments=arguments,
            stop_requested=stop_requested,
        )
        if refreshed.status == "complete":
            result_text = self._format_remote_tool_result(refreshed)
            self._persist_tool_message(conversation_id=conversation_id, tool_request=refreshed, content=result_text)
            return result_text
        if refreshed.status == "error":
            error_text = refreshed.error_text or "Remote executor reported an error without details."
            result_text = format_tool_error_result(tool_name, error_text)
            self._persist_tool_message(
                conversation_id=conversation_id,
                tool_request=refreshed,
                content=result_text,
            )
            return result_text
        if refreshed.status == "cancelled":
            message = refreshed.error_text or f"Tool {tool_name} was cancelled."
            result_text = format_tool_error_result(tool_name, message, status="tool_cancelled")
            self._persist_tool_message(conversation_id=conversation_id, tool_request=refreshed, content=result_text)
            return result_text
        raise LLMProviderError(f"Remote tool request {refreshed.id} ended in unexpected status '{refreshed.status}'.")

    def _run_remote_tool_request(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int | None,
        tool_name: str,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> ToolRequest:
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        if not self._has_matching_executor_for_tool(conversation_id, tool_name):
            raise LLMProviderError(
                f"No connected executor currently advertises tool '{tool_name}' for conversation {conversation_id}."
            )
        matching_executors, rejected_executors = self._matching_executors_for_request(
            conversation_id=conversation_id,
            tool_name=tool_name,
            arguments=arguments,
        )
        if not matching_executors:
            rejection_text = "; ".join(rejected_executors[:3]).strip()
            if len(rejected_executors) > 3:
                rejection_text += f"; and {len(rejected_executors) - 3} more"
            detail = f" {rejection_text}" if rejection_text else ""
            raise LLMProviderError(
                f"No connected executor can handle tool '{tool_name}' for conversation {conversation_id}.{detail}"
            )
        request_arguments = self._augment_tool_arguments_for_request(
            conversation_id=conversation_id,
            tool_name=tool_name,
            arguments=arguments,
            matching_executors=matching_executors,
        )
        tool_request = self.backend.tool_request_service.create_request(
            conversation_id=conversation_id,
            tool_name=tool_name,
            arguments_json=request_arguments,
            requested_by_user_id=self.backend.settings_service.get_current_user_id(),
            requested_by_client_id=requested_by_client_id,
            assistant_message_id=assistant_message_id,
        )
        self._send_tool_requested_to_matching_executors(tool_request)
        self._broadcast_tool_state("tool.created", tool_request, {"requested_by_client_id": requested_by_client_id})

        deadline = time.monotonic() + REMOTE_TOOL_WAIT_TIMEOUT_SECONDS
        while time.monotonic() < deadline:
            if stop_requested and stop_requested():
                cancelled = self.backend.tool_request_service.cancel_request(
                    tool_request_id=tool_request.id,
                    error_text=f"Tool {tool_name} cancelled because the response was stopped.",
                )
                if cancelled is not None:
                    self._broadcast_tool_state("tool.failed", cancelled)
                    return cancelled
                raise LLMProviderError(f"Tool {tool_name} cancelled because the response was stopped.")
            refreshed = self.backend.tool_request_service.get_request(tool_request.id)
            if refreshed is None:
                raise LLMProviderError(f"Remote tool request {tool_request.id} disappeared.")
            if refreshed.status in {"complete", "error", "cancelled"}:
                return refreshed
            time.sleep(0.25)

        timed_out = self.backend.tool_request_service.mark_timed_out(
            tool_request_id=tool_request.id,
            error_text=f"Remote tool request {tool_request.id} for {tool_name} timed out waiting for an executor result.",
        )
        if timed_out is not None:
            self._broadcast_tool_state("tool.failed", timed_out)
        raise LLMProviderError(
            f"Remote tool request {tool_request.id} for {tool_name} timed out waiting for an executor result."
        )

    def _augment_tool_arguments_for_request(
        self,
        *,
        conversation_id: int,
        tool_name: str,
        arguments: dict[str, object],
        matching_executors: list[ExecutorRegistration],
    ) -> dict[str, object]:
        del matching_executors
        payload = dict(arguments)
        if canonical_executor_tool_name(tool_name) in MEMORY_TOOL_NAMES:
            payload.setdefault("chat_context", self._build_chat_context(conversation_id))
        return payload

    def _build_chat_context(self, conversation_id: int) -> dict[str, object]:
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        project = self.backend.workspace_service.get_project(conversation.project_id)
        if project is None:
            raise LookupError(f"Project {conversation.project_id} was not found")
        path = self.backend.conversation_service.get_path(conversation_id)
        return {
            "conversation_id": conversation.id,
            "conversation_title": conversation.title,
            "project_id": project.id,
            "project_title": project.name,
            "path": [
                {
                    "id": node.id,
                    "node_type": node.node_type,
                    "title": node.title,
                    "can_read_parent_memories": CategorySettings.from_metadata_json(node.metadata_json).can_read_parent_memories
                    if node.node_type == "category"
                    else None,
                }
                for node in path
            ],
        }

    def _conversation_upload_file(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        filename = _optional_str(params.get("filename"))
        path = _resolve_upload_destination(
            path=_optional_str(params.get("path")),
            filename=filename,
        )
        content = _require_str(params, "content")
        encoding = _optional_str(params.get("encoding")) or "base64"
        if encoding not in {"utf-8", "base64"}:
            raise ValueError("conversation.upload_file requires encoding to be 'utf-8' or 'base64'.")
        refreshed = self._run_remote_tool_request(
            requested_by_client_id=client_id,
            conversation_id=conversation_id,
            assistant_message_id=None,
            tool_name="write_file",
            arguments={
                "path": path,
                "content": content,
                "encoding": encoding,
            },
            stop_requested=None,
        )
        if refreshed.status == "error":
            raise RuntimeError(refreshed.error_text or f"Upload to {path} failed.")
        if refreshed.status == "cancelled":
            raise RuntimeError(refreshed.error_text or f"Upload to {path} was cancelled.")
        return {
            "tool_request": serialize_tool_request(refreshed),
            "result": dict(refreshed.result_json or {}),
        }

    def _build_backend_function_tools(
        self,
        *,
        conversation_id: int,
        caller_agent_instance_id: int,
        include_web_image_search: bool = False,
    ) -> list[ProviderFunctionTool]:
        tools: list[ProviderFunctionTool] = []
        snapshot = self.backend.conversation_service.get_snapshot(conversation_id)
        agents_by_id = {agent.id: agent for agent in snapshot.agents}
        target_labels: list[str] = []
        target_details: list[str] = []
        for agent_instance in snapshot.agent_instances:
            if agent_instance.id == caller_agent_instance_id:
                continue
            agent = agents_by_id.get(agent_instance.agent_id)
            if agent is None or agent.archived:
                continue
            label = self._agent_consult_target_label(agent.name, agent_instance.id)
            target_labels.append(label)
            description = str(agent.description or "").strip()
            if description:
                target_details.append(f"{label}: {description}")
        if target_labels:
            description_lines = [
                "Privately consult another agent that is already participating in this conversation.",
                "Use this when another agent likely has relevant expertise or you want a second opinion.",
                "The consulted agent sees who the human is and which agent is asking, and replies to you rather than directly to the human.",
                "Available target labels: " + ", ".join(target_labels),
            ]
            if target_details:
                description_lines.append("Target notes: " + " | ".join(target_details))
            tools.append(
                ProviderFunctionTool(
                name="agent.consult",
                description=" ".join(description_lines),
                parameters_json_schema={
                    "type": "object",
                    "required": ["target_agent", "task"],
                    "properties": {
                        "target_agent": {
                            "type": "string",
                            "description": "Exact conversation participant label to consult.",
                            "enum": target_labels,
                        },
                        "task": {
                            "type": "string",
                            "description": "The specific question or task for the consulted agent.",
                        },
                        "context_mode": {
                            "type": "string",
                            "description": (
                                "How much visible conversation context to include. "
                                "Use isolated unless transcript context is necessary."
                            ),
                            "enum": sorted(CONSULT_CONTEXT_MODES),
                        },
                    },
                },
            )
            )
            tools.append(
                ProviderFunctionTool(
                    name="agent.instruct",
                    description=(
                        "Trigger another agent that is already participating in this conversation to write the next reply "
                        "using the current transcript. This is equivalent to manually using Reply as Selected for that agent. "
                        "Available target labels: " + ", ".join(target_labels)
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "required": ["target_agent"],
                        "properties": {
                            "target_agent": {
                                "type": "string",
                                "description": "Exact conversation participant label to trigger.",
                                "enum": target_labels,
                            },
                        },
                    },
                )
            )
        if self._can_address_other_conversations(conversation_id):
            tools.append(
                ProviderFunctionTool(
                    name="agent.address",
                    description=(
                        "Send a task into another conversation for a specific agent participant there. "
                        "Use this when the human asks you to tell another chat's agent to do something. "
                        "Provide the destination as a slash-separated workspace path like "
                        "'Project / Category / Conversation' or as a numeric conversation id. "
                        "Provide the target agent as an exact agent name when unique in that conversation, "
                        "or as an exact label like 'Researcher [instance:12]'."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "required": ["target_conversation", "target_agent", "task"],
                        "properties": {
                            "target_conversation": {
                                "type": "string",
                                "description": (
                                    "Destination conversation path like 'Project / Category / Conversation' "
                                    "or a numeric conversation id."
                                ),
                            },
                            "target_agent": {
                                "type": "string",
                                "description": (
                                    "Exact agent name in that conversation when unique, or an exact label "
                                    "like 'Researcher [instance:12]'."
                                ),
                            },
                            "task": {
                                "type": "string",
                                "description": "The instruction to deliver to that agent in the destination conversation.",
                            },
                        },
                    },
                )
            )
        if include_web_image_search:
            tools.append(WEB_IMAGE_SEARCH_TOOL)
        tools.extend(self._list_known_executor_tools_for_conversation(conversation_id))
        return tools

    @staticmethod
    def _should_expose_web_image_search(
        *,
        instructions: str,
        agent_name: str,
        latest_user_text: str,
    ) -> bool:
        text = f"{agent_name}\n{instructions}\n{latest_user_text}".lower()
        image_markers = [
            "meme",
            "memography",
            "reaction image",
            "reaction gif",
            "direct image",
            "direct media",
            "media-only",
            "image url",
            "gif/jpg",
            ".gif",
            ".jpg",
            ".jpeg",
            ".png",
            ".webp",
            ".avif",
            "picture",
            "photo",
        ]
        return any(marker in text for marker in image_markers)

    def _augment_instructions_with_backend_tools(
        self,
        instructions: str,
        *,
        backend_tools: list[ProviderFunctionTool],
        model: str,
    ) -> str:
        if not backend_tools:
            return instructions
        lines = [instructions.strip()] if instructions.strip() else []
        consult_tool = next((tool for tool in backend_tools if tool.name == "agent.consult"), None)
        if consult_tool is not None:
            target_schema = consult_tool.parameters_json_schema.get("properties", {}).get("target_agent", {})
            target_labels = target_schema.get("enum") if isinstance(target_schema, dict) else None
            if isinstance(target_labels, list) and target_labels:
                lines.extend(
                    [
                        "A private consultation tool is available.",
                        "Use `agent.consult` when another participating agent has relevant expertise or a second opinion would materially help.",
                        "Available consultation targets: " + ", ".join(str(item) for item in target_labels),
                    ]
                )
        if any(tool.name == "agent.address" for tool in backend_tools):
            lines.extend(
                [
                    "A cross-conversation agent handoff tool is available.",
                    "Use `agent.address` when the human asks you to tell a named agent in a different conversation to do something.",
                    "Pass the destination chat as its workspace path or conversation id, and the target agent by exact name when unique.",
                ]
            )
        if any(tool.name == "web_image_search" for tool in backend_tools):
            has_cache_image = any(tool.name == "cache_image" for tool in backend_tools)
            lines.extend(
                [
                    "A direct image search tool is available.",
                    "Use `web_image_search` for meme, reaction image, GIF, or image-only requests; prefer it over ordinary web search for those tasks.",
                    "Do not call or write `web_fetch` or `web_search` for image-only requests.",
                    (
                        "The tool returns ranked direct media URLs. If `cache_image` is available, call `cache_image` "
                        "with the `best_url`, then return `cache_image`'s `cached_url` exactly and no other text."
                        if has_cache_image
                        else "The tool returns ranked direct media URLs. If your required final output is image-only, return the tool result's `best_url` exactly and no other text."
                    ),
                ]
            )
        elif any(tool.name == "cache_image" for tool in backend_tools):
            lines.extend(
                [
                    "A connected image-cache executor is available.",
                    "Use `cache_image` to turn direct remote image URLs into backend-local cached URLs before returning image-only answers.",
                ]
            )
        instruct_tool = next((tool for tool in backend_tools if tool.name == "agent.instruct"), None)
        if instruct_tool is not None:
            target_schema = instruct_tool.parameters_json_schema.get("properties", {}).get("target_agent", {})
            target_labels = target_schema.get("enum") if isinstance(target_schema, dict) else None
            lines.extend(
                [
                    "A current-conversation agent trigger tool is available.",
                    "Use `agent.instruct` when you want another participating agent to write the next reply in this same conversation.",
                ]
            )
            if isinstance(target_labels, list) and target_labels:
                lines.append("Available instruction targets: " + ", ".join(str(item) for item in target_labels))
        file_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name).startswith("file.")
        ]
        if file_tools:
            lines.extend(
                [
                    "Connected executor file tools are available for reading and editing local files on a joined executor.",
                    "Use them instead of guessing file contents when the user asks about files or code.",
                    "Available file tools: " + ", ".join(file_tools),
                ]
            )
        document_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name).startswith("document.")
        ]
        if document_tools:
            lines.extend(
                [
                    "Connected document tools are available for structured reads of local PDFs and Office documents.",
                    "Prefer the document read tool over raw file reads for PDF, DOC(X), PPT(X), and XLS(X) files when you need model-friendly structure.",
                ]
            )
        email_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name).startswith("email.")
        ]
        if email_tools:
            lines.extend(
                [
                    "Connected email tools are available for mailbox browsing, message reads, attachment reads, and sending mail.",
                    "Use the message-listing tool before message reads or copy/move/delete operations when you need to narrow down which message UIDs to act on.",
                ]
            )
        memory_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name) in MEMORY_TOOL_NAMES
        ]
        if memory_tools:
            lines.extend(
                [
                    "A connected memory executor is available for category-scoped saved memories.",
                    "Use the memory lookup tool before writing when you want to reuse or confirm an existing memory.",
                    "Use the memory write tool only for durable facts or preferences that should be remembered beyond this reply.",
                ]
            )
        git_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name).startswith("git.")
        ]
        if git_tools:
            lines.extend(
                [
                    "Connected git tools are available on an executor that explicitly enabled git access.",
                    "Use the git command tool with explicit argv when git state or history is needed.",
                ]
            )
        build_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name).startswith("build.")
        ]
        if build_tools:
            lines.extend(
                [
                    "Connected build tools are available on an executor that explicitly enabled build commands.",
                    "Use the build command tool only for concrete build/test tasks, because build systems may execute repository code.",
                ]
            )
        browser_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name).startswith("browser.")
        ]
        if browser_tools:
            lines.extend(
                [
                    "Connected browser tools are available for reading or changing the current browser URL.",
                    "Use the browser URL tools to inspect the current page or navigate when that would help complete the task.",
                ]
            )
        shell_tools = [
            tool.name for tool in backend_tools if canonical_executor_tool_name(tool.name) == "shell.exec"
        ]
        if shell_tools:
            lines.extend(
                [
                    "A connected unsafe executor can run shell commands.",
                    "Use the shell command tool only when file tools are insufficient and you can name the exact command and why it is needed.",
                ]
            )
        repo_memory_tools = [tool.name for tool in backend_tools if tool.name in REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME]
        if repo_memory_tools:
            lines.extend(
                [
                    "Connected repository-memory tools are available for indexed symbol lookup, lexical search, and structured repository notes.",
                    REPO_MEMORY_PROMPT_BLOCK.strip(),
                ]
            )
        tool_format = preferred_tool_format_for_model(model)
        tool_guidance = render_tool_format_guidance(backend_tools, tool_format=tool_format)
        if tool_guidance:
            lines.append(tool_guidance)
        return "\n\n".join(line for line in lines if line.strip())

    def _list_known_executor_tools_for_conversation(self, conversation_id: int) -> list[ProviderFunctionTool]:
        tools: list[ProviderFunctionTool] = []
        seen: set[str] = set()
        for registration in self._list_executors_for_conversation(conversation_id):
            has_repo_memory_read_file = self.backend.tool_request_service.executor_supports_tool(
                registration,
                "read_file",
            )
            for tool_name, tool in _EXECUTOR_FUNCTION_TOOL_BY_NAME.items():
                canonical_tool_name = canonical_executor_tool_name(tool_name)
                if canonical_tool_name == "file.read" and has_repo_memory_read_file:
                    continue
                if canonical_tool_name in seen:
                    continue
                if not self._executor_registration_exposes_tool(registration, tool_name):
                    continue
                seen.add(canonical_tool_name)
                tools.append(tool)
        return tools

    def _executor_registration_exposes_tool(self, registration: ExecutorRegistration, tool_name: str) -> bool:
        normalized = str(tool_name or "").strip()
        if not normalized:
            return False
        equivalent_names = executor_tool_equivalent_names(normalized)
        canonical_tool_name = canonical_executor_tool_name(normalized)
        if canonical_tool_name in _EMAIL_TOOL_NAMES:
            advertised = {str(item or "").strip() for item in registration.supported_tools}
            return any(name in advertised for name in equivalent_names)
        return any(
            self.backend.tool_request_service.executor_supports_tool(registration, name)
            for name in equivalent_names
        )

    def _execute_backend_function_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        caller_agent_instance_id: int,
        assistant_message_id: int,
        tool_name: str,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        if tool_name == "agent.consult":
            return self._execute_agent_consult_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        if tool_name == "agent.instruct":
            return self._execute_agent_instruct_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        if tool_name == "agent.address":
            return self._execute_agent_address_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        if tool_name == "web_image_search":
            return self._execute_web_image_search_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        remote_tool_name = canonical_executor_tool_name(tool_name)
        if remote_tool_name == "file.read" and any(key in arguments for key in FILE_READ_RANGE_ARGUMENT_KEYS):
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name=tool_name,
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=FILE_READ_RANGE_REJECTION,
                arguments=arguments,
                structured_json={"rejected": True, "arguments": dict(arguments)},
            )
            return FILE_READ_RANGE_REJECTION
        if tool_name in _EXECUTOR_FUNCTION_TOOL_BY_NAME or remote_tool_name in _EXECUTOR_FUNCTION_TOOL_BY_NAME:
            request_tool_name = tool_name if tool_name in _EXECUTOR_FUNCTION_TOOL_BY_NAME else remote_tool_name
            return self._execute_remote_tool_request(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                assistant_message_id=assistant_message_id,
                tool_name=request_tool_name,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        return format_tool_error_result(tool_name, f"Unknown backend tool: {tool_name}", status="unknown_tool")

    def _execute_web_image_search_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        if stop_requested and stop_requested():
            return format_tool_error_result(
                "web_image_search",
                "Tool web_image_search cancelled because the response was stopped.",
                status="tool_cancelled",
            )
        query = _optional_str(arguments.get("query")) or ""
        if not query.strip():
            return format_tool_error_result(
                "web_image_search",
                "Tool web_image_search requires a non-empty query.",
                status="invalid_tool_arguments",
            )
        max_results = _optional_int(arguments.get("max_results")) or 5
        try:
            result = self._web_image_search_client.search(query, max_results=max_results)
            result_text = format_web_image_search_result(result)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="web_image_search",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=result_text,
                arguments=arguments,
                structured_json={
                    "kind": "web_image_search",
                    "query": query,
                    "best_url": str(result.get("best_url") or ""),
                    "result_count": len(result.get("results") or []) if isinstance(result.get("results"), list) else 0,
                },
            )
            return result_text
        except Exception as exc:
            error_text = format_tool_error_result("web_image_search", exc)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="web_image_search",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=error_text,
                arguments=arguments,
                structured_json={
                    "kind": "web_image_search",
                    "query": query,
                    "error": str(exc),
                },
            )
            return error_text

    @staticmethod
    def _normalize_media_only_final_text(request: ProviderStreamRequest, text: str) -> str:
        stripped = str(text or "").strip()
        if not stripped or not _request_uses_web_image_search(request):
            return stripped
        urls = [match.group(0).rstrip(".,;!") for match in DIRECT_MEDIA_URL_RE.finditer(stripped)]
        if urls:
            return next((url for url in urls if "/image-cache/" in url), urls[0])
        if "NO_VALID_IMAGE_URL" in stripped:
            return "NO_VALID_IMAGE_URL"
        return stripped

    def _execute_agent_consult_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        caller_agent_instance_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        if stop_requested and stop_requested():
            return format_tool_error_result(
                "agent.consult",
                "Tool agent.consult cancelled because the response was stopped.",
                status="tool_cancelled",
            )

        target_label = _optional_str(arguments.get("target_agent")) or ""
        task_text = _optional_str(arguments.get("task")) or ""
        context_mode = _optional_str(arguments.get("context_mode")) or "isolated"
        if not target_label:
            return format_tool_error_result(
                "agent.consult",
                "Tool agent.consult requires a non-empty target_agent.",
                status="invalid_tool_arguments",
            )
        if not task_text.strip():
            return format_tool_error_result(
                "agent.consult",
                "Tool agent.consult requires a non-empty task.",
                status="invalid_tool_arguments",
            )
        if context_mode not in CONSULT_CONTEXT_MODES:
            allowed = ", ".join(sorted(CONSULT_CONTEXT_MODES))
            return format_tool_error_result(
                "agent.consult",
                f"Tool agent.consult requires context_mode to be one of: {allowed}.",
                status="invalid_tool_arguments",
                extra={"allowed_context_modes": sorted(CONSULT_CONTEXT_MODES)},
            )

        try:
            target_agent_id, target_agent_name, resolved_label = self._resolve_agent_consult_target(
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                target_label=target_label,
            )
            consultation = self.backend.agent_consult_service.consult(
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                target_agent_id=target_agent_id,
                task_text=task_text,
                context_mode=context_mode,
            )
            result_text = self._format_agent_consult_result(
                target_label=resolved_label,
                target_agent_name=target_agent_name,
                task_text=task_text,
                consultation_text=consultation.text,
            )
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="agent.consult",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=result_text,
                arguments=arguments,
                structured_json={
                    "kind": "agent_consult",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_agent_id": target_agent_id,
                    "target_agent_name": target_agent_name,
                    "target_agent_label": resolved_label,
                    "task_text": task_text,
                    "context_mode": consultation.context_mode,
                    "consultation_model": consultation.model,
                    "consultation_response_id": consultation.response_id,
                    "usage": consultation.usage,
                },
            )
            return result_text
        except Exception as exc:
            error_text = format_tool_error_result("agent.consult", exc)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="agent.consult",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=error_text,
                arguments=arguments,
                structured_json={
                    "kind": "agent_consult",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_agent_label": target_label,
                    "task_text": task_text,
                    "context_mode": context_mode,
                    "error": str(exc),
                },
            )
            return error_text

    def _execute_agent_instruct_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        caller_agent_instance_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        if stop_requested and stop_requested():
            return format_tool_error_result(
                "agent.instruct",
                "Tool agent.instruct cancelled because the response was stopped.",
                status="tool_cancelled",
            )

        target_label = _optional_str(arguments.get("target_agent")) or ""
        if not target_label:
            return format_tool_error_result(
                "agent.instruct",
                "Tool agent.instruct requires a non-empty target_agent.",
                status="invalid_tool_arguments",
            )

        try:
            target_agent_id, target_agent_name, resolved_label = self._resolve_agent_consult_target(
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                target_label=target_label,
            )
            prepared, stream = self._start_manual_agent_response_stream(
                requested_by_client_id,
                conversation_id=conversation_id,
                agent_id=target_agent_id,
            )
            result_text = self._format_agent_instruct_result(
                target_label=resolved_label,
                target_agent_name=target_agent_name,
                stream_id=stream.stream_id,
                assistant_message_id=prepared.assistant_message.id,
            )
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="agent.instruct",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=result_text,
                arguments=arguments,
                structured_json={
                    "kind": "agent_instruct",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_agent_id": target_agent_id,
                    "target_agent_name": target_agent_name,
                    "target_agent_label": resolved_label,
                    "triggered_stream_id": stream.stream_id,
                    "triggered_assistant_message_id": prepared.assistant_message.id,
                    "status": "started",
                },
            )
            return result_text
        except Exception as exc:
            error_text = format_tool_error_result("agent.instruct", exc)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="agent.instruct",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=error_text,
                arguments=arguments,
                structured_json={
                    "kind": "agent_instruct",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_agent_label": target_label,
                    "error": str(exc),
                },
            )
            return error_text

    def _execute_agent_address_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        caller_agent_instance_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        if stop_requested and stop_requested():
            return format_tool_error_result(
                "agent.address",
                "Tool agent.address cancelled because the response was stopped.",
                status="tool_cancelled",
            )

        target_conversation = _optional_str(arguments.get("target_conversation")) or ""
        target_agent = _optional_str(arguments.get("target_agent")) or ""
        task_text = _optional_str(arguments.get("task")) or ""
        if not target_conversation.strip():
            return format_tool_error_result(
                "agent.address",
                "Tool agent.address requires a non-empty target_conversation.",
                status="invalid_tool_arguments",
            )
        if not target_agent.strip():
            return format_tool_error_result(
                "agent.address",
                "Tool agent.address requires a non-empty target_agent.",
                status="invalid_tool_arguments",
            )
        if not task_text.strip():
            return format_tool_error_result(
                "agent.address",
                "Tool agent.address requires a non-empty task.",
                status="invalid_tool_arguments",
            )

        try:
            delivery = self.backend.agent_address_service.address(
                source_conversation_id=conversation_id,
                target_conversation_ref=target_conversation,
                target_agent_ref=target_agent,
                task_text=task_text,
                caller_agent_instance_id=caller_agent_instance_id,
            )
            result_text = self._format_agent_address_result(delivery=delivery)
            target_conversation_record = self.backend.conversation_service.get_conversation(delivery.target_conversation_id)
            self.broadcast_event(
                "conversation.changed",
                {
                    "reason": "agent_addressed",
                    "conversation_id": delivery.target_conversation_id,
                    "node_id": target_conversation_record.tree_node_id if target_conversation_record is not None else None,
                    "message_id": delivery.message_id,
                },
            )
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="agent.address",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=result_text,
                arguments=arguments,
                structured_json={
                    "kind": "agent_address",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_conversation_id": delivery.target_conversation_id,
                    "target_conversation_title": delivery.target_conversation_title,
                    "target_path_label": delivery.target_path_label,
                    "target_agent_id": delivery.target_agent_id,
                    "target_agent_instance_id": delivery.target_agent_instance_id,
                    "target_agent_name": delivery.target_agent_name,
                    "target_agent_is_active": delivery.target_agent_is_active,
                    "delivered_message_id": delivery.message_id,
                    "task_text": delivery.text,
                    "status": delivery.status,
                },
            )
            return result_text
        except Exception as exc:
            error_text = format_tool_error_result("agent.address", exc)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="agent.address",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=error_text,
                arguments=arguments,
                structured_json={
                    "kind": "agent_address",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_conversation": target_conversation,
                    "target_agent": target_agent,
                    "task_text": task_text,
                    "error": str(exc),
                },
            )
            return error_text

    def _resolve_agent_consult_target(
        self,
        *,
        conversation_id: int,
        caller_agent_instance_id: int,
        target_label: str,
    ) -> tuple[int, str, str]:
        requested = target_label.strip()
        snapshot = self.backend.conversation_service.get_snapshot(conversation_id)
        agents_by_id = {agent.id: agent for agent in snapshot.agents}
        available_labels: list[str] = []
        for agent_instance in snapshot.agent_instances:
            if agent_instance.id == caller_agent_instance_id:
                continue
            agent = agents_by_id.get(agent_instance.agent_id)
            if agent is None or agent.archived:
                continue
            label = self._agent_consult_target_label(agent.name, agent_instance.id)
            available_labels.append(label)
            if label == requested:
                return agent.id, agent.name, label
        available = ", ".join(available_labels) or "none"
        raise LookupError(
            f"Unknown agent consultation target '{requested}'. Available targets: {available}."
        )

    @staticmethod
    def _agent_consult_target_label(agent_name: str, agent_instance_id: int) -> str:
        return f"{agent_name.strip() or 'Agent'} [instance:{agent_instance_id}]"

    @staticmethod
    def _format_agent_consult_result(
        *,
        target_label: str,
        target_agent_name: str,
        task_text: str,
        consultation_text: str,
    ) -> str:
        lines = [
            f"Consultation from {target_label}",
            f"Agent name: {target_agent_name}",
            "Task:",
            task_text.strip(),
            "",
            "Answer:",
            consultation_text.strip() or "(No answer returned.)",
        ]
        return "\n".join(lines).strip()

    @staticmethod
    def _format_agent_address_result(*, delivery) -> str:
        status_line = (
            "Target agent is currently active in that conversation."
            if delivery.target_agent_is_active
            else "Target agent is not currently active there; the handoff was recorded in the chat."
        )
        lines = [
            f"Delivered task to {delivery.target_agent_name}",
            f"Destination: {delivery.target_path_label}",
            f"Conversation id: {delivery.target_conversation_id}",
            f"Message id: {delivery.message_id}",
            status_line,
            "",
            "Task:",
            delivery.text.strip(),
        ]
        return "\n".join(lines).strip()

    @staticmethod
    def _format_agent_instruct_result(
        *,
        target_label: str,
        target_agent_name: str,
        stream_id: str,
        assistant_message_id: int,
    ) -> str:
        lines = [
            f"Triggered {target_label} to reply in this conversation.",
            f"Agent name: {target_agent_name}",
            f"Stream id: {stream_id}",
            f"Assistant message id: {assistant_message_id}",
        ]
        return "\n".join(lines).strip()

    def _can_address_other_conversations(self, conversation_id: int) -> bool:
        snapshot = self.backend.workspace_service.load_workspace()
        conversation_ids = [conversation.id for conversation in snapshot.conversations_by_tree_node.values()]
        return any(item != conversation_id for item in conversation_ids)

    def _persist_inline_tool_message(
        self,
        *,
        conversation_id: int,
        tool_name: str,
        assistant_message_id: int,
        requested_by_client_id: str,
        content: str,
        arguments: dict[str, object] | None = None,
        structured_json: dict[str, object] | None = None,
    ) -> None:
        payload = {
            "tool_name": tool_name,
            "assistant_message_id": assistant_message_id,
            "requested_by_client_id": requested_by_client_id,
        }
        if arguments is not None:
            payload["arguments"] = dict(arguments)
        if structured_json:
            payload.update(structured_json)
        self.backend.message_repository.create(
            conversation_id=conversation_id,
            role="tool",
            content_markdown=content,
            status="complete",
            content_structured_json=payload,
        )
        self.backend.conversation_repository.touch(conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {"reason": "tool_result", "conversation_id": conversation_id, "tool_name": tool_name},
        )

    def _record_thinking_feedback(self, stream: ActiveStream, feedback: str, *, replace: bool) -> None:
        text = str(feedback or "")
        if not text.strip():
            return
        if replace:
            stream.thinking_feedback = text.strip()
        else:
            stream.thinking_feedback = f"{stream.thinking_feedback}{text}".strip()
        content = stream.thinking_feedback.strip()
        if not content:
            return
        structured_json = {
            "kind": "thinking_feedback",
            "tool_name": "thinking",
            "assistant_message_id": stream.assistant_message_id,
            "requested_by_client_id": stream.client_id,
        }
        if stream.thinking_message_id is None:
            message = self.backend.message_repository.create(
                conversation_id=stream.conversation_id,
                role="tool",
                content_markdown=content,
                status="complete",
                content_structured_json=structured_json,
            )
            stream.thinking_message_id = message.id
        else:
            message = self.backend.message_repository.update_content(
                stream.thinking_message_id,
                content,
                status="complete",
            )
            self.backend.message_repository.update_structured_json(message.id, structured_json)
        self.backend.conversation_repository.touch(stream.conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "thinking_feedback",
                "conversation_id": stream.conversation_id,
                "assistant_message_id": stream.assistant_message_id,
                "message_id": stream.thinking_message_id,
            },
        )

    def _persist_tool_message(self, *, conversation_id: int, tool_request: ToolRequest, content: str) -> None:
        self.backend.message_repository.create(
            conversation_id=conversation_id,
            role="tool",
            content_markdown=content,
            status="complete",
            content_structured_json={
                "tool_request_id": tool_request.id,
                "tool_name": tool_request.tool_name,
                "arguments": tool_request.arguments_json,
                "assistant_message_id": tool_request.assistant_message_id,
                "result": tool_request.result_json,
                "error": tool_request.error_text,
                "claimed_by_client_id": tool_request.claimed_by_client_id,
                "claimed_by_name": tool_request.claimed_by_name,
                "claimed_by_unsafe": tool_request.claimed_by_unsafe,
            },
        )
        self.backend.conversation_repository.touch(conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {"reason": "tool_result", "conversation_id": conversation_id, "tool_request_id": tool_request.id},
        )

    @staticmethod
    def _format_remote_tool_result(tool_request: ToolRequest) -> str:
        if tool_request.result_json is None:
            return format_tool_error_result(
                tool_request.tool_name,
                f"Tool {tool_request.tool_name} returned no result.",
                status="tool_returned_no_result",
            )
        return json.dumps(tool_request.result_json, ensure_ascii=False, indent=2, sort_keys=True)

    def _broadcast_tool_state(
        self,
        event_name: str,
        tool_request: ToolRequest,
        extra: dict[str, object] | None = None,
    ) -> None:
        payload: dict[str, object] = {"tool_request": serialize_tool_request(tool_request)}
        if extra:
            payload.update(extra)
        self.broadcast_event(event_name, payload)

    def _run_conversation_summary_job(self, job_id: str, prepared) -> None:
        conversation_id = prepared.conversation.id
        summary_text = ""
        response_completed = False
        error_text = ""
        request = ProviderStreamRequest(
            api_key=self.backend.settings_service.get_resolved_api_key(),
            model=prepared.effective_config.model,
            messages=prepared.request_messages,
            latest_user_text=prepared.latest_user_text,
            instructions=prepared.instructions,
            temperature=prepared.temperature,
            context_window=prepared.effective_config.context_window,
            reasoning_effort=prepared.reasoning_effort,
            previous_response_id=None,
            conversation_id=conversation_id,
            allow_web_tools=False,
            backend_tools=[],
        )
        try:
            for event in self._llm_provider.stream_response(request, stop_requested=None):
                if event.type == "response.output_text.delta":
                    summary_text += event.delta or ""
                    continue
                if event.type == "response.output_text.done":
                    if event.text:
                        summary_text = event.text
                    continue
                if event.type == "response.completed":
                    response_completed = True
                    if event.text:
                        summary_text = _prefer_longer_text(summary_text, event.text)
                    continue
                if event.type == "response.incomplete":
                    reason = event.incomplete_reason or "unknown_reason"
                    raise LLMProviderError(f"Response incomplete: {reason}")
                if event.type == "response.failed":
                    raise LLMProviderError(event.error_message or "Response failed")
                if event.type == "error":
                    raise LLMProviderError(event.error_message or "Unknown streaming error")

            if not response_completed:
                raise LLMProviderError("Response stream ended before a completed event was received.")
            final_summary = summary_text.strip()
            if not final_summary:
                raise LLMProviderError("The summarizer returned an empty summary.")
            summary = self.backend.conversation_summary_repository.create(
                conversation_id=conversation_id,
                summary_markdown=final_summary,
                through_message_id=prepared.through_message_id,
                created_by_agent_id=prepared.summarizer_agent.id,
                created_by_agent_name=prepared.summarizer_agent.name,
                status="complete",
            )
            self.backend.conversation_repository.touch(conversation_id)
            self.broadcast_event(
                "conversation.changed",
                {
                    "reason": "summary_updated",
                    "conversation_id": conversation_id,
                    "node_id": prepared.conversation.tree_node_id,
                    "summary_job_id": job_id,
                    "summary_id": summary.id,
                    "through_message_id": summary.through_message_id,
                },
            )
        except Exception as exc:
            error_text = str(exc).strip() or "Unknown summary error"
            with suppress(Exception):
                self.backend.conversation_summary_repository.create(
                    conversation_id=conversation_id,
                    summary_markdown="",
                    through_message_id=prepared.through_message_id,
                    created_by_agent_id=prepared.summarizer_agent.id,
                    created_by_agent_name=prepared.summarizer_agent.name,
                    status="error",
                    error_text=error_text,
                )
                self.backend.conversation_repository.touch(conversation_id)
            self.broadcast_event(
                "conversation.changed",
                {
                    "reason": "summary_failed",
                    "conversation_id": conversation_id,
                    "node_id": prepared.conversation.tree_node_id,
                    "summary_job_id": job_id,
                    "error": error_text,
                },
            )
        finally:
            with self._summary_jobs_lock:
                if self._summary_jobs_by_conversation.get(conversation_id) == job_id:
                    self._summary_jobs_by_conversation.pop(conversation_id, None)

    def _run_chat_stream(
        self,
        stream: ActiveStream,
        request: ProviderStreamRequest,
        tree_node_id: int,
    ) -> None:
        token = set_current_user(stream.auth_user)
        full_text = ""
        response_id = ""
        usage_payload: dict[str, int] | None = None
        pending_delta = ""
        last_delta_emit = time.monotonic()
        response_completed = False
        incomplete_reason: str | None = None
        self.send_event(
            stream.client_id,
            "chat.started",
            {
                "stream_id": stream.stream_id,
                "conversation_id": stream.conversation_id,
                "assistant_message_id": stream.assistant_message_id,
                "phase": stream.phase,
            },
        )
        notifier = threading.Thread(
            target=self._run_progress_notifier,
            args=(stream,),
            daemon=True,
            name=f"workspace-progress-{stream.stream_id[:8]}",
        )
        notifier.start()
        try:
            for event in self._llm_provider.stream_response(request, stop_requested=stream.stop_event.is_set):
                if stream.stop_event.is_set() and not response_completed:
                    raise UserCancelledError("Stopped by client.")
                event_type = event.type
                if event_type == "response.created":
                    response_id = event.response_id or response_id
                    self._mark_stream_progress(stream, phase="thinking", event_type=event_type, response_id=response_id)
                elif event_type == "response.output_text.delta":
                    self._mark_stream_progress(stream, phase="streaming", event_type=event_type, response_id=response_id)
                    delta = event.delta or ""
                    if delta:
                        full_text += delta
                        pending_delta += delta
                        now = time.monotonic()
                        if len(pending_delta) >= 512 or (now - last_delta_emit) >= 0.075:
                            self._flush_chat_delta(stream, pending_delta)
                            self.broadcast_event(
                                "conversation.changed",
                                {"reason": "stream_delta", "conversation_id": stream.conversation_id, "stream_id": stream.stream_id},
                            )
                            pending_delta = ""
                            last_delta_emit = now
                elif event_type == "response.output_text.done":
                    self._mark_stream_progress(stream, phase="streaming", event_type=event_type, response_id=response_id)
                    if pending_delta:
                        self._flush_chat_delta(stream, pending_delta)
                        self.broadcast_event(
                            "conversation.changed",
                            {"reason": "stream_delta", "conversation_id": stream.conversation_id, "stream_id": stream.stream_id},
                        )
                        pending_delta = ""
                        last_delta_emit = time.monotonic()
                    final_text = event.text
                    if final_text:
                        full_text = final_text
                elif event_type == "progress":
                    self._mark_stream_progress(
                        stream,
                        phase=event.phase or _classify_progress_phase(event_type=event_type),
                        event_type=event_type,
                        response_id=event.response_id or response_id,
                    )
                elif event_type in {"response.thinking.delta", "response.thinking.done"}:
                    self._mark_stream_progress(stream, phase="thinking", event_type=event_type, response_id=event.response_id or response_id)
                    feedback = event.delta if event_type.endswith(".delta") else event.text
                    self._record_thinking_feedback(
                        stream,
                        feedback,
                        replace=event_type == "response.thinking.done",
                    )
                elif event_type == "response.completed":
                    self._mark_stream_progress(stream, phase="finalizing", event_type=event_type, response_id=response_id)
                    if pending_delta:
                        self._flush_chat_delta(stream, pending_delta)
                        self.broadcast_event(
                            "conversation.changed",
                            {"reason": "stream_delta", "conversation_id": stream.conversation_id, "stream_id": stream.stream_id},
                        )
                        pending_delta = ""
                    response_completed = True
                    response_id = event.response_id or response_id
                    output_text = event.text
                    if output_text:
                        full_text = _prefer_longer_text(full_text, output_text)
                    usage_payload = event.usage or usage_payload
                elif event_type == "response.incomplete":
                    self._mark_stream_progress(stream, phase="finalizing", event_type=event_type, response_id=response_id)
                    response_id = event.response_id or response_id
                    output_text = event.text
                    if output_text:
                        full_text = _prefer_longer_text(full_text, output_text)
                    usage_payload = event.usage or usage_payload
                    incomplete_reason = str(event.incomplete_reason or "unknown_reason")
                elif event_type == "response.failed":
                    self._mark_stream_progress(stream, phase="finalizing", event_type=event_type, response_id=response_id)
                    response_id = event.response_id or response_id
                    detail = event.error_message or "Response failed"
                    raise LLMProviderError(str(detail))
                elif event_type == "error":
                    self._mark_stream_progress(stream, phase="finalizing", event_type=event_type, response_id=response_id)
                    detail = event.error_message or "Unknown streaming error"
                    raise LLMProviderError(detail)
                else:
                    self._mark_stream_progress(
                        stream,
                        phase=event.phase or _classify_progress_phase(event_type=event_type),
                        event_type=event_type,
                        response_id=event.response_id or response_id,
                    )

            if stream.stop_event.is_set() and not response_completed:
                raise UserCancelledError("Stopped by client.")
            if incomplete_reason is not None:
                raise LLMProviderError(f"Response incomplete: {incomplete_reason}")
            if not response_completed:
                raise LLMProviderError("Response stream ended before a completed event was received.")
            request_provider = resolve_provider_for_model(self._llm_provider, request.model)
            if response_id and request_provider.capabilities.supports_response_retrieval:
                finalized_response = self._retrieve_canonical_response(
                    request,
                    response_id,
                    current_text=full_text,
                    reasoning_requested=bool(request.reasoning_effort),
                )
                finalized_text = finalized_response.text
                if finalized_text and (not full_text or len(finalized_text) >= len(full_text)):
                    full_text = finalized_text
                usage_payload = finalized_response.usage or usage_payload
                finalized_status = finalized_response.status.lower()
                if finalized_status == "failed":
                    detail = finalized_response.error_message or "Response failed"
                    raise LLMProviderError(str(detail))
                if finalized_status == "incomplete":
                    reason = finalized_response.incomplete_reason or "unknown_reason"
                    raise LLMProviderError(f"Response incomplete: {reason}")
            if not full_text.strip():
                if stream.thinking_feedback.strip():
                    raise LLMProviderError(
                        "Response completed without final output text after producing thinking feedback."
                    )
                raise LLMProviderError("Response completed without final output text.")
            full_text = self._normalize_media_only_final_text(request, full_text)

            message = self.backend.chat_session_service.complete_assistant_message(
                stream.conversation_id,
                stream.agent_instance_id,
                stream.assistant_message_id,
                full_text,
                response_id or None,
                request_provider.provider_name,
                usage_payload,
                self._stream_timing(stream),
            )
            self._finish_stream(stream)
            self.send_event(
                stream.client_id,
                "chat.completed",
                {
                    "stream_id": stream.stream_id,
                    "conversation_id": stream.conversation_id,
                    "response_id": response_id,
                    "message": serialize_dataclass(message),
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {"reason": "chat_completed", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
            )
        except UserCancelledError:
            if pending_delta:
                self._flush_chat_delta(stream, pending_delta)
            message = self.backend.chat_session_service.cancel_assistant_message(
                stream.conversation_id,
                stream.agent_instance_id,
                stream.assistant_message_id,
                full_text,
                resolve_provider_for_model(self._llm_provider, request.model).provider_name,
                usage_payload,
                self._stream_timing(stream),
            )
            self._finish_stream(stream)
            self.send_event(
                stream.client_id,
                "chat.cancelled",
                {
                    "stream_id": stream.stream_id,
                    "conversation_id": stream.conversation_id,
                    "response_id": response_id,
                    "message": serialize_dataclass(message),
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {"reason": "chat_cancelled", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
            )
        except Exception as exc:
            if pending_delta:
                self._flush_chat_delta(stream, pending_delta)
            recovered = self._recover_completed_response_after_stream_error(
                request=request,
                stream=stream,
                current_text=full_text,
                response_id=response_id,
                usage_payload=usage_payload,
            )
            if recovered is not None:
                message, recovered_response_id = recovered
                self._finish_stream(stream)
                self.send_event(
                    stream.client_id,
                    "chat.completed",
                    {
                        "stream_id": stream.stream_id,
                        "conversation_id": stream.conversation_id,
                        "response_id": recovered_response_id,
                        "message": serialize_dataclass(message),
                    },
                )
                self.broadcast_event(
                    "conversation.changed",
                    {"reason": "chat_completed", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
                )
                return
            message = self.backend.chat_session_service.mark_assistant_error(
                stream.conversation_id,
                stream.agent_instance_id,
                stream.assistant_message_id,
                str(exc),
                resolve_provider_for_model(self._llm_provider, request.model).provider_name,
                response_id or None,
                self._stream_timing(stream),
            )
            self._finish_stream(stream)
            self.send_event(
                stream.client_id,
                "chat.failed",
                {
                    "stream_id": stream.stream_id,
                    "conversation_id": stream.conversation_id,
                    "response_id": response_id,
                    "error": str(exc),
                    "message": serialize_dataclass(message),
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {"reason": "chat_failed", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
            )
        finally:
            self._finish_stream(stream)
            reset_current_user(token)

    def _recover_completed_response_after_stream_error(
        self,
        *,
        request: ProviderStreamRequest,
        stream: ActiveStream,
        current_text: str,
        response_id: str,
        usage_payload: dict[str, int] | None,
    ) -> tuple[object, str | None] | None:
        request_provider = resolve_provider_for_model(self._llm_provider, request.model)
        if not response_id or not request_provider.capabilities.supports_response_retrieval:
            return None
        try:
            finalized_response = self._retrieve_canonical_response(
                request,
                response_id,
                current_text=current_text,
                reasoning_requested=bool(request.reasoning_effort),
            )
        except Exception:
            return None

        finalized_status = finalized_response.status.lower()
        if finalized_status != "completed":
            return None

        finalized_text = finalized_response.text
        finalized_usage = finalized_response.usage or usage_payload
        message = self.backend.chat_session_service.complete_assistant_message(
            stream.conversation_id,
            stream.agent_instance_id,
            stream.assistant_message_id,
            finalized_text or current_text,
            response_id,
            request_provider.provider_name,
            finalized_usage,
            self._stream_timing(stream),
        )
        return message, response_id

    def _run_progress_notifier(self, stream: ActiveStream) -> None:
        while True:
            with self._streams_lock:
                active_stream = self._streams.get(stream.stream_id)
                if active_stream is not stream:
                    return
                self.send_event(
                    stream.client_id,
                    "chat.progress",
                    {
                        "stream_id": stream.stream_id,
                        "conversation_id": stream.conversation_id,
                        "assistant_message_id": stream.assistant_message_id,
                        "phase": stream.phase,
                        "last_event_type": stream.last_event_type,
                        "response_id": stream.response_id or None,
                        "elapsed_seconds": round(max(0.0, time.monotonic() - stream.started_monotonic), 1),
                        "idle_seconds": round(max(0.0, time.monotonic() - stream.last_activity_monotonic), 1),
                        **self._stream_timing(stream),
                    },
                )
            time.sleep(1.0)

    def _finish_stream(self, stream: ActiveStream) -> None:
        with self._streams_lock:
            self._streams.pop(stream.stream_id, None)

    def _mark_stream_progress(
        self,
        stream: ActiveStream,
        *,
        phase: str,
        event_type: str | None,
        response_id: str | None,
    ) -> None:
        now = time.monotonic()
        previous_phase = stream.phase
        if phase == "streaming" and stream.first_output_monotonic is None:
            stream.first_output_monotonic = now
        stream.phase = phase
        stream.last_event_type = str(event_type or "")
        stream.last_activity_monotonic = now
        if response_id:
            stream.response_id = response_id
        if phase != previous_phase:
            self.send_event(
                stream.client_id,
                "chat.progress",
                {
                    "stream_id": stream.stream_id,
                    "conversation_id": stream.conversation_id,
                    "assistant_message_id": stream.assistant_message_id,
                    "phase": stream.phase,
                    "last_event_type": stream.last_event_type,
                    "response_id": stream.response_id or None,
                    "elapsed_seconds": round(max(0.0, now - stream.started_monotonic), 1),
                    "idle_seconds": 0.0,
                    **self._stream_timing(stream, now=now),
                },
            )

    def _stream_timing(self, stream: ActiveStream, *, now: float | None = None) -> dict[str, float]:
        current = now if now is not None else time.monotonic()
        total_seconds = max(0.0, current - stream.started_monotonic)
        if stream.first_output_monotonic is None:
            thinking_seconds = total_seconds
            response_seconds = 0.0
        else:
            thinking_seconds = max(0.0, stream.first_output_monotonic - stream.started_monotonic)
            response_seconds = max(0.0, current - stream.first_output_monotonic)
        return {
            "thinking_seconds": round(thinking_seconds, 1),
            "response_seconds": round(response_seconds, 1),
            "total_seconds": round(total_seconds, 1),
        }

    def _flush_chat_delta(self, stream: ActiveStream, delta: str) -> None:
        if not delta:
            return
        message = self.backend.chat_session_service.append_assistant_delta(
            stream.conversation_id,
            stream.assistant_message_id,
            delta,
        )
        self.send_event(
            stream.client_id,
            "chat.delta",
            {
                "stream_id": stream.stream_id,
                "conversation_id": stream.conversation_id,
                "assistant_message_id": stream.assistant_message_id,
                "delta": delta,
                "message": serialize_dataclass(message),
            },
        )

    def _retrieve_canonical_response(
        self,
        request: ProviderStreamRequest,
        response_id: str,
        *,
        current_text: str,
        reasoning_requested: bool,
    ) -> ProviderResponse:
        last_error: Exception | None = None
        best_response: ProviderResponse | None = None
        best_text = current_text or ""
        stable_reads = 0
        deadline = time.monotonic() + (12.0 if reasoning_requested else 3.0)

        while time.monotonic() < deadline:
            try:
                response = self._llm_provider.retrieve_response(request, response_id)
            except Exception as exc:
                last_error = exc
                time.sleep(0.35)
                continue

            status = response.status.lower()
            response_text = response.text
            if len(response_text) >= len(best_text):
                if response_text == best_text:
                    stable_reads += 1
                else:
                    best_text = response_text
                    stable_reads = 0
                best_response = response
            elif best_response is None:
                best_response = response

            if status in {"failed", "incomplete"}:
                return response

            minimum_stable_reads = 3 if reasoning_requested else 1
            if status == "completed" and best_response is not None and stable_reads >= minimum_stable_reads:
                return best_response

            time.sleep(0.35)

        if last_error is not None:
            raise last_error
        if best_response is not None:
            return best_response
        return self._llm_provider.retrieve_response(request, response_id)

def serve_json_server(
    *,
    host: str,
    port: int,
    database_path: Path | None = None,
    database_config: DatabaseConfig | None = None,
    provider_config: ProviderConfig | None = None,
    log_path: Path | None = None,
    managed_token: str | None = None,
    managed_state_file: Path | None = None,
    sqlite_allow_all_logins: bool = False,
    no_auth: bool = False,
) -> None:
    resolved_log_path = configure_backend_logging(log_path)
    LOGGER.info(
        "backend_starting host=%s port=%s provider=%s log=%s",
        host,
        port,
        provider_config.provider if provider_config is not None else "openai",
        resolved_log_path,
    )
    backend = build_backend_services(
        database_path=database_path,
        database_config=database_config,
        provider_config=provider_config,
        sqlite_allow_all_logins=sqlite_allow_all_logins,
        no_auth=no_auth,
    )
    with WorkspaceJSONServer((host, port), backend, managed_token=managed_token) as server:
        server.start_change_poller()
        server.start_tool_lease_poller()
        server.start_client_reaper()
        address = server.start()
        provider_capabilities = backend.llm_provider.capabilities()
        if managed_token and managed_state_file is not None:
            managed_state_file.parent.mkdir(parents=True, exist_ok=True)
            managed_state_file.write_text(
                json.dumps({"pid": os.getpid(), "token": managed_token}, ensure_ascii=False),
                encoding="utf-8",
            )
        print(
            json.dumps(
                {
                    "type": "server",
                    "status": "listening",
                    **protocol_version_payload(),
                    "host": address[0],
                    "port": address[1],
                    "transport": "http_poll",
                    "transports": ["http_poll", "websocket"],
                    "websocket_path": "/ws",
                    "llm_provider": provider_capabilities.provider_name,
                    "enabled_llm_providers": list_enabled_provider_names(backend.llm_provider),
                    "database_backend": backend.database.backend,
                    "database": backend.database.display_name,
                }
            ),
            flush=True,
        )
        LOGGER.info(
            "backend_listening host=%s port=%s transports=%s provider=%s database_backend=%s database=%s",
            address[0],
            address[1],
            "http_poll,websocket",
            provider_capabilities.provider_name,
            backend.database.backend,
            backend.database.display_name,
        )
        server.serve_forever()
    if managed_state_file is not None:
        try:
            managed_state_file.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config", type=Path, default=None)
    pre_args, _ = pre_parser.parse_known_args(argv_list)
    loaded_config = load_workspace_backend_config(pre_args.config) if pre_args.config is not None else load_workspace_backend_config()

    parser = argparse.ArgumentParser(description="OpenAI Workspace backend JSON server")
    parser.add_argument("--config", type=Path, default=pre_args.config, help="Optional YAML config path")
    parser.add_argument("--host", default=loaded_config.server.host, help=f"Bind host, default {loaded_config.server.host}")
    parser.add_argument("--port", type=int, default=loaded_config.server.port, help=f"Bind port, default {loaded_config.server.port}")
    parser.add_argument("--backend", choices=("sqlite", "mysql"), default=loaded_config.database.backend, help=f"Storage backend, default {loaded_config.database.backend}")
    parser.add_argument("--db", type=Path, default=loaded_config.database.sqlite_path, help="Optional path to the SQLite database")
    parser.add_argument("--mysql-host", default=loaded_config.database.mysql_host, help=f"MySQL host, default {loaded_config.database.mysql_host}")
    parser.add_argument("--mysql-port", type=int, default=loaded_config.database.mysql_port, help=f"MySQL port, default {loaded_config.database.mysql_port}")
    parser.add_argument("--mysql-user", default=loaded_config.database.mysql_user, help="MySQL username")
    parser.add_argument("--mysql-password", default=loaded_config.database.mysql_password, help="MySQL password")
    parser.add_argument("--mysql-database", default=loaded_config.database.mysql_database, help="MySQL database name")
    parser.add_argument("--llm-provider", choices=("openai", "ollama", "external", "vllm", "claude"), default=loaded_config.provider.kind, help=f"LLM backend provider, default {loaded_config.provider.kind}")
    parser.add_argument("--ollama-base-url", default=loaded_config.provider.ollama.base_url, help=f"Ollama base URL, default {loaded_config.provider.ollama.base_url}")
    parser.add_argument("--ollama-api-key", default=loaded_config.provider.ollama.api_key, help="Optional Ollama API key for hosted web search/fetch tools")
    parser.add_argument("--ollama-request-timeout", type=float, default=loaded_config.provider.ollama.request_timeout_seconds, help=f"Ollama request timeout in seconds, default {loaded_config.provider.ollama.request_timeout_seconds}")
    parser.add_argument("--ollama-stream-idle-timeout", type=float, default=loaded_config.provider.ollama.stream_idle_timeout_seconds, help=f"Ollama stream idle timeout in seconds, default {loaded_config.provider.ollama.stream_idle_timeout_seconds}")
    parser.add_argument("--ollama-max-tool-rounds", type=int, default=loaded_config.provider.ollama.max_tool_rounds, help=f"Maximum Ollama tool rounds before failing, default {loaded_config.provider.ollama.max_tool_rounds}")
    parser.add_argument("--external-base-url", default=loaded_config.provider.external.base_url, help=f"External provider base URL, default {loaded_config.provider.external.base_url}")
    parser.add_argument("--external-api-key", default=loaded_config.provider.external.api_key, help="Optional external provider API key")
    parser.add_argument("--external-request-timeout", type=float, default=loaded_config.provider.external.request_timeout_seconds, help=f"External provider request timeout in seconds, default {loaded_config.provider.external.request_timeout_seconds}")
    parser.add_argument("--external-max-tool-rounds", type=int, default=loaded_config.provider.external.max_tool_rounds, help=f"Maximum external provider tool rounds before failing, default {loaded_config.provider.external.max_tool_rounds}")
    parser.add_argument(
        "--external-tool-format",
        default=loaded_config.provider.external.tool_format,
        help=f"External provider tool protocol, default {loaded_config.provider.external.tool_format}",
    )
    parser.add_argument("--vllm-base-url", default=loaded_config.provider.vllm.base_url, help=f"vLLM base URL, default {loaded_config.provider.vllm.base_url}")
    parser.add_argument("--vllm-api-key", default=loaded_config.provider.vllm.api_key, help="Optional vLLM API key")
    parser.add_argument("--vllm-request-timeout", type=float, default=loaded_config.provider.vllm.request_timeout_seconds, help=f"vLLM request timeout in seconds, default {loaded_config.provider.vllm.request_timeout_seconds}")
    parser.add_argument("--vllm-max-tool-rounds", type=int, default=loaded_config.provider.vllm.max_tool_rounds, help=f"Maximum vLLM tool rounds before failing, default {loaded_config.provider.vllm.max_tool_rounds}")
    parser.add_argument(
        "--vllm-tool-format",
        default=loaded_config.provider.vllm.tool_format,
        help=f"vLLM tool protocol, default {loaded_config.provider.vllm.tool_format}",
    )
    parser.add_argument(
        "--vllm-extra-body-json",
        default=loaded_config.provider.vllm.extra_body_json,
        help="Optional JSON object merged into vLLM chat-completions requests.",
    )
    parser.add_argument("--claude-api-key", default=loaded_config.provider.claude.api_key, help="Optional Anthropic API key")
    parser.add_argument("--claude-request-timeout", type=float, default=loaded_config.provider.claude.request_timeout_seconds, help=f"Claude request timeout in seconds, default {loaded_config.provider.claude.request_timeout_seconds}")
    parser.add_argument("--claude-max-tool-rounds", type=int, default=loaded_config.provider.claude.max_tool_rounds, help=f"Maximum Claude tool rounds before failing, default {loaded_config.provider.claude.max_tool_rounds}")
    parser.add_argument("--claude-max-tokens", type=int, default=loaded_config.provider.claude.max_tokens, help=f"Claude max output tokens per request, default {loaded_config.provider.claude.max_tokens}")
    parser.add_argument("--log-file", type=Path, default=loaded_config.logging.file, help="Optional backend log file path")
    parser.add_argument(
        "--sqlite-allow-all-logins",
        action="store_true",
        default=loaded_config.auth.sqlite_allow_all_logins,
        help="On SQLite only, allow any login name and auto-create missing local users.",
    )
    parser.add_argument(
        "--noauth",
        action="store_true",
        default=loaded_config.auth.no_auth,
        help="Allow anonymous guest sessions without an explicit login.",
    )
    parser.add_argument("--managed-token", default="", help=argparse.SUPPRESS)
    parser.add_argument("--managed-state-file", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv_list)
    database_config = None
    enabled_provider_names: list[str] = []
    if loaded_config.provider.enabled.openai:
        enabled_provider_names.append("openai")
    if loaded_config.provider.enabled.ollama:
        enabled_provider_names.append("ollama")
    if loaded_config.provider.enabled.external:
        enabled_provider_names.append("external")
    if loaded_config.provider.enabled.vllm:
        enabled_provider_names.append("vllm")
    if loaded_config.provider.enabled.claude:
        enabled_provider_names.append("claude")
    if str(args.llm_provider or "").strip().lower() not in enabled_provider_names:
        enabled_provider_names.insert(0, str(args.llm_provider or "openai").strip().lower())
    provider_config = ProviderConfig(
        provider=str(args.llm_provider or "openai"),
        enabled_providers=tuple(enabled_provider_names),
        ollama_base_url=str(args.ollama_base_url or "http://127.0.0.1:11434").strip() or "http://127.0.0.1:11434",
        ollama_api_key=str(args.ollama_api_key or "").strip() or None,
        ollama_request_timeout_seconds=max(1.0, float(args.ollama_request_timeout)),
        ollama_stream_idle_timeout_seconds=max(1.0, float(args.ollama_stream_idle_timeout)),
        ollama_max_tool_rounds=max(1, int(args.ollama_max_tool_rounds)),
        external_base_url=str(args.external_base_url or "http://127.0.0.1:8080").strip() or "http://127.0.0.1:8080",
        external_api_key=str(args.external_api_key or "").strip() or None,
        external_request_timeout_seconds=max(1.0, float(args.external_request_timeout)),
        external_max_tool_rounds=max(1, int(args.external_max_tool_rounds)),
        external_tool_format=str(args.external_tool_format or "auto").strip() or "auto",
        vllm_base_url=str(args.vllm_base_url or "http://127.0.0.1:8000").strip() or "http://127.0.0.1:8000",
        vllm_api_key=str(args.vllm_api_key or "").strip() or None,
        vllm_request_timeout_seconds=max(1.0, float(args.vllm_request_timeout)),
        vllm_max_tool_rounds=max(1, int(args.vllm_max_tool_rounds)),
        vllm_tool_format=str(args.vllm_tool_format or "auto").strip() or "auto",
        vllm_extra_body_json=str(args.vllm_extra_body_json or "").strip(),
        claude_api_key=str(args.claude_api_key or "").strip() or None,
        claude_request_timeout_seconds=max(1.0, float(args.claude_request_timeout)),
        claude_max_tool_rounds=max(1, int(args.claude_max_tool_rounds)),
        claude_max_tokens=max(1024, int(args.claude_max_tokens)),
    )
    if args.backend == "mysql":
        database_config = DatabaseConfig.mysql(
            host=str(args.mysql_host or "127.0.0.1"),
            port=int(args.mysql_port),
            user=str(args.mysql_user or "").strip(),
            password=str(args.mysql_password or ""),
            database=str(args.mysql_database or "").strip(),
        )
    try:
        serve_json_server(
            host=args.host,
            port=args.port,
            database_path=args.db,
            database_config=database_config,
            provider_config=provider_config,
            log_path=args.log_file,
            managed_token=str(args.managed_token or "").strip() or None,
            managed_state_file=args.managed_state_file,
            sqlite_allow_all_logins=bool(args.sqlite_allow_all_logins),
            no_auth=bool(args.noauth),
        )
    except KeyboardInterrupt:
        LOGGER.info("backend_stopped reason=keyboard_interrupt")
        return 130
    except Exception as exc:
        configure_backend_logging(args.log_file)
        LOGGER.exception("backend_failed error=%s", exc)
        print(f"Error: {exc}", file=sys.stderr, flush=True)
        return 1
    return 0


def _get_attr(value: object, name: str) -> str | object | None:
    if value is None:
        return None
    if isinstance(value, dict):
        return value.get(name)
    return getattr(value, name, None)


def _extract_usage_payload(value: object) -> dict[str, int] | None:
    if value is None:
        return None
    fields = [
        "input_tokens",
        "output_tokens",
        "total_tokens",
        "input_cached_tokens",
        "input_audio_tokens",
        "output_audio_tokens",
    ]
    payload: dict[str, int] = {}
    for field_name in fields:
        field_value = _get_attr(value, field_name)
        try:
            numeric = int(field_value)
        except (TypeError, ValueError):
            continue
        payload[field_name] = numeric
    return payload or None


def _extract_output_text_from_output_item(item: object) -> str:
    if item is None:
        return ""
    item_type = _get_attr(item, "type")
    role = _get_attr(item, "role")
    if item_type != "message" or role != "assistant":
        return ""
    content = _get_attr(item, "content")
    if not isinstance(content, list):
        return ""
    chunks: list[str] = []
    for part in content:
        if _get_attr(part, "type") != "output_text":
            continue
        text = _get_attr(part, "text")
        if text:
            chunks.append(str(text))
    return "".join(chunks).strip()


def _extract_output_text_from_response(response: object) -> str:
    output_text = _get_attr(response, "output_text")
    if output_text:
        return str(output_text)
    output = _get_attr(response, "output")
    if not isinstance(output, list):
        return ""
    chunks: list[str] = []
    for item in output:
        item_text = _extract_output_text_from_output_item(item)
        if item_text:
            chunks.append(item_text)
    return "\n\n".join(chunk for chunk in chunks if chunk).strip()


def _prefer_longer_text(current_text: str, candidate_text: str) -> str:
    current = current_text or ""
    candidate = candidate_text or ""
    return candidate if len(candidate) >= len(current) else current


def _classify_progress_phase(*, event_type: object, item: object | None = None, part: object | None = None) -> str:
    normalized = str(event_type or "").strip().lower()
    if "web_search" in normalized:
        return "searching_web"
    if "reasoning" in normalized:
        return "thinking"
    item_type = str(_get_attr(item, "type") or "").strip().lower()
    if item_type == "web_search_call":
        return "searching_web"
    if item_type == "reasoning":
        return "thinking"
    part_type = str(_get_attr(part, "type") or "").strip().lower()
    if "reasoning" in part_type:
        return "thinking"
    if "output_text" in normalized or part_type == "output_text":
        return "streaming"
    if normalized.endswith(".completed") or normalized.endswith(".done"):
        return "finalizing"
    return "thinking"


def _request_uses_web_image_search(request: ProviderStreamRequest) -> bool:
    return any(tool.name == "web_image_search" for tool in request.backend_tools)


def _normalize_image_cache_extension(value: object) -> str:
    extension = str(value or "").strip().lower()
    if not extension.startswith("."):
        extension = "." + extension
    if extension == ".jpeg":
        extension = ".jpg"
    if extension not in {".gif", ".jpg", ".png", ".webp", ".avif"}:
        raise ValueError("cache_image result extension must be gif, jpg, jpeg, png, webp, or avif.")
    return extension


def _decode_cached_image_base64(encoded: str) -> bytes:
    try:
        return base64.b64decode(encoded.encode("ascii"), validate=True)
    except (binascii.Error, UnicodeEncodeError) as exc:
        raise ValueError("cache_image result content_base64 is invalid.") from exc


def _path_is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _sha256_hex(data: bytes) -> str:
    import hashlib

    return hashlib.sha256(data).hexdigest()


def _executor_scope_sort_order(scope: object) -> int:
    normalized = str(scope or "").strip().lower()
    if normalized == "global":
        return 0
    if normalized == "project":
        return 1
    if normalized == "category":
        return 2
    if normalized == "conversation":
        return 3
    return 9


def _require_int(params: dict[str, object], name: str) -> int:
    value = params.get(name)
    if value is None:
        raise ValueError(f"Missing required integer parameter: {name}")
    return int(value)


def _optional_int(value: object) -> int | None:
    if value is None or value == "":
        return None
    return int(value)


def _coerce_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        return _optional_int(value)
    except (TypeError, ValueError):
        return None


def _coerce_node_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if value is None or value == "":
        return None
    try:
        return local_sql_node_id(value)
    except (TypeError, ValueError):
        return None


def _parse_protocol_version(value: object) -> int:
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError("Missing protocol version.")
    return int(str(value).strip())


def _format_protocol_version(value: object) -> str:
    if value is None or value == "":
        return "missing"
    return str(value)


def _optional_positive_int(value: object, *, name: str) -> int | None:
    parsed = _optional_int(value)
    if parsed is None:
        return None
    if parsed <= 0:
        raise ValueError(f"{name} must be a positive integer.")
    return parsed


def _require_bool(params: dict[str, object], name: str) -> bool:
    if name not in params:
        raise ValueError(f"Missing required boolean parameter: {name}")
    return _coerce_bool(params.get(name))


def _optional_bool(value: object) -> bool | None:
    if value is None:
        return None
    return _coerce_bool(value)


def _require_str(params: dict[str, object], name: str) -> str:
    value = str(params.get(name) or "").strip()
    if not value:
        raise ValueError(f"Missing required string parameter: {name}")
    return value


def _optional_str(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _resolve_upload_destination(*, path: str | None, filename: str | None) -> str:
    explicit_path = str(path or "").strip()
    if explicit_path:
        return explicit_path
    name = Path(str(filename or "").strip()).name
    if name:
        return name
    raise ValueError("conversation.upload_file requires either path or filename.")


def _optional_float(value: object) -> float | None:
    if value in {None, ""}:
        return None
    return float(value)


def _require_dict(params: dict[str, object], name: str) -> dict[str, object]:
    value = params.get(name)
    if not isinstance(value, dict):
        raise ValueError(f"Missing required object parameter: {name}")
    return dict(value)


def _list_of_ints(value: object) -> list[int]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Expected a list of integers.")
    return [int(item) for item in value]


def _list_of_str(value: object) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Expected a list of strings.")
    result: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if text:
            result.append(text)
    return result


def _coerce_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"Expected a boolean-compatible value, got {value!r}")


if __name__ == "__main__":
    raise SystemExit(main())
