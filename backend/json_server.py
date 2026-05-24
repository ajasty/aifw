from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import hashlib
from contextlib import suppress
from dataclasses import asdict, replace
from dataclasses import field
from datetime import UTC, datetime
import html
import json
import logging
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

from backend.auth import hash_password, normalize_login_name, reset_current_user, set_current_user
from backend.container import BackendServices, build_backend_services
from backend.logging_utils import configure_backend_logging, flush_backend_logging, get_backend_logger
from backend.metrics import build_api_metrics_snapshot
from backend.data.db import DatabaseConfig, utc_now
from backend.data.repositories.change_event_repository import ChangeEventRepository
from executors.memory_executor import MEMORY_TOOL_NAMES
from executors.repo_memory.controller_policy import REPO_MEMORY_PROMPT_BLOCK
from executors.repo_memory.tools import REPO_MEMORY_TOOL_DEFINITIONS, REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME
from executors.tool_support import (
    BUILTIN_EXECUTOR_TOOL_DEFINITIONS,
    EMAIL_TOOL_NAMES,
    WEB_IMAGE_SEARCH_TOOL,
    canonical_executor_tool_name,
    executor_tool_equivalent_names,
    preferred_tool_format_for_model,
    render_tool_format_guidance,
    tool_to_canonical_payload,
)
from llm_backends.base import (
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
from lib.workspace_protocol.codec import workspace_browse_result_from_dict
from lib.workspace_protocol.contracts import WorkspaceBrowseEntry, WorkspaceBrowseResult
from lib.conversation_locator import resolve_workspace_target
from lib.workspace_protocol.entities import Agent, AgentRegistration, AgentResponseRequest, ConversationSubscription, Message
from llm_backends.factory import ProviderConfig
from llm_backends.routing_provider import list_enabled_provider_names, provider_capabilities_by_name, resolve_provider_for_model
from backend.services.agent_address_service import ADDRESS_ALL_TARGET
from backend.services.agent_consult_service import CONSULT_CONTEXT_MODES
from backend.services.workspace_access import WorkspaceAccessPolicy
from lib.workspace_protocol.version import (
    PROTOCOL_VERSION_FIELD,
    PROTOCOL_VERSION_HEADER,
    WORKSPACE_PROTOCOL_VERSION,
    protocol_version_payload,
)
from lib.workspace_transport.http_common import emit_transport_debug
from backend.config import DEFAULT_AGENT_REGISTRATION_TIMEOUT_SECONDS, load_workspace_backend_config
from backend.web_image_search import WebImageSearchClient, format_web_image_search_result
from lib.connector_mounts import connector_id_from_login
from lib.workspace_paths import get_app_paths
from lib.node_refs import backend_authority, local_sql_node_id, maybe_local_sql_node_id, parse_node_ref, qualify_node_id, qualify_optional_node_id

from .serializers import (
    serialize_agent,
    serialize_agent_instance,
    serialize_agent_registration,
    serialize_agent_response_request,
    serialize_executor_registration,
    serialize_category_settings,
    serialize_category_summary,
    serialize_conversation_snapshot,
    serialize_conversation,
    serialize_conversation_context,
    serialize_dataclass,
    serialize_effective_config,
    serialize_message,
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
AGENT_REGISTRATION_IDLE_SECONDS = DEFAULT_AGENT_REGISTRATION_TIMEOUT_SECONDS
MAX_EVENT_POLL_SECONDS = 25.0
VISIBILITY_CHANGED_EVENT = "workspace.visibility_changed"
DIRECT_MEDIA_URL_RE = re.compile(
    r"https?://[^\s<>()\"']+\.(?:gif|jpe?g|png|webp|avif)(?:\?[^\s<>()\"']*)?",
    re.IGNORECASE,
)
IMAGE_CACHE_KEY_RE = re.compile(r"^[a-f0-9]{64}\.(?:gif|jpe?g|png|webp|avif)$", re.IGNORECASE)
IMAGE_CACHE_MAX_STORE_BYTES = 16 * 1024 * 1024
DEFAULT_AGENT_SQUELCH = 0.5
ADDRESS_ALL_RESPONSE_TIMEOUT_SECONDS = 60.0
CONVERSATION_SUMMARY_AGENT_LOGIN_NAME = "summarizer"
CONVERSATION_SUMMARY_RESPONSE_TIMEOUT_SECONDS = 900.0
CONVERSATION_CONTEXT_TOOL_NAMES = frozenset({"read_context", "write_context", "update_context"})
BACKEND_CHAT_COMMANDS = (
    {
        "command": "!help",
        "description": "show this command list without posting to the room",
    },
    {
        "command": "!invite <botname>",
        "description": "invite an available role-agent bot into this conversation",
    },
    {
        "command": "!remove <botname>",
        "description": "remove a role-agent bot from this conversation",
    },
    {
        "command": "!@<name> <message>",
        "description": "send a private message to a present bot or chat member",
    },
)
CLIENT_LOCAL_CHAT_COMMANDS = (
    {
        "command": "!list [path]",
        "description": "TUI: list workspace categories and conversations",
    },
    {
        "command": "!join <path-or-id>",
        "description": "TUI: join a conversation before sending room messages",
    },
    {
        "command": "!request [message]",
        "description": "TUI: ask the active backend-managed agent to respond",
    },
    {
        "command": "!stop",
        "description": "TUI: stop the active backend-managed response stream",
    },
    {
        "command": "!refresh",
        "description": "TUI: reload the current conversation",
    },
    {
        "command": "!where",
        "description": "TUI: show the current conversation path",
    },
    {
        "command": "!quit",
        "description": "TUI: leave the client",
    },
)
AGENT_RESPONSE_REQUEST_BROADCAST_EVENTS = frozenset(
    {
        "agent.hand_raised",
        "agent.response_completed",
        "agent.response_request.created",
        "agent.response_request.updated",
    }
)
AGENT_RESPONSE_PROGRESS_PHASES = frozenset(
    {
        "starting",
        "thinking",
        "searching_web",
        "consulting_agent",
        "running_tools",
        "streaming",
        "finalizing",
        "idle",
        "stopping",
        "stopped",
        "error",
    }
)
CONNECTOR_NODE_PREFIX = "connector:"
CONNECTOR_REQUEST_TIMEOUT_SECONDS = 30.0
CONNECTOR_MOUNT_PARENT_PARAM_KEYS = (
    "mount_parent_node_id",
    "mount_parent_id",
    "mount_parent_path",
    "mount_parent",
)
DEFAULT_INTERFACE_UPLOAD_CHUNK_BYTES = 64 * 1024
MAX_INTERFACE_UPLOAD_CHUNK_BYTES = 256 * 1024
MAX_INTERFACE_UPLOAD_BYTES = 64 * 1024 * 1024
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


def _configure_line_buffered_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if not callable(reconfigure):
            continue
        try:
            reconfigure(line_buffering=True, write_through=True)
        except Exception:
            pass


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


@dataclass(slots=True)
class AgentConnectorRegistration:
    client_id: str
    user_id: int
    login_name: str
    display_name: str
    name: str
    admin_agent_login: str
    agent_login_names: list[str]
    registered_at: str
    last_heartbeat_at: str


@dataclass(slots=True)
class WorkspaceConnectorRegistration:
    client_id: str
    user_id: int
    login_name: str
    display_name: str
    name: str
    mount_node_id: str
    mount_parent_id: int | None
    mount_title: str
    mount_path: str
    root_child_count: int
    supported_methods: list[str]
    metadata_json: dict[str, object]
    registered_at: str
    last_heartbeat_at: str


@dataclass(slots=True)
class PendingConnectorRequest:
    request_id: str
    client_id: str
    method: str
    response_queue: queue.Queue[dict[str, object]]


class WorkspaceJSONServer:
    def __init__(
        self,
        server_address: tuple[str, int],
        backend_services: BackendServices,
        managed_token: str | None = None,
        debug_transport: bool = False,
        agent_registration_timeout_seconds: float = AGENT_REGISTRATION_IDLE_SECONDS,
    ) -> None:
        self.server_address = (server_address[0], int(server_address[1]))
        self.backend = backend_services
        self._llm_provider = backend_services.llm_provider
        self._web_image_search_client = WebImageSearchClient()
        self._image_cache_dir = get_app_paths().base_dir / "image-cache"
        self._managed_token = (managed_token or "").strip() or None
        self._debug_transport_enabled = bool(debug_transport)
        self._agent_registration_timeout_seconds = max(1.0, float(agent_registration_timeout_seconds))
        self._server_id = uuid.uuid4().hex
        self._clients: dict[str, Callable[[dict[str, object]], None]] = {}
        self._clients_lock = threading.Lock()
        self._executors: dict[str, ExecutorRegistration] = {}
        self._executors_lock = threading.Lock()
        self._agent_registrations: dict[str, AgentRegistration] = {}
        self._agent_registrations_lock = threading.Lock()
        self._agent_connectors: dict[str, AgentConnectorRegistration] = {}
        self._agent_connectors_lock = threading.Lock()
        self._workspace_connectors: dict[str, WorkspaceConnectorRegistration] = {}
        self._workspace_connectors_lock = threading.Lock()
        self._pending_connector_requests: dict[str, PendingConnectorRequest] = {}
        self._pending_connector_requests_lock = threading.Lock()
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

    def _serialize_subscription(self, subscription: ConversationSubscription | None) -> dict[str, object] | None:
        if subscription is None:
            return None
        payload = serialize_dataclass(subscription)
        payload["node_id"] = qualify_node_id(payload["node_id"], authority=self.node_authority)
        return payload

    def _serialize_event_payload(self, data: dict[str, object]) -> dict[str, object]:
        payload = dict(data)
        for key in ("node_id", "target_node_id"):
            if payload.get(key) is not None:
                payload[key] = qualify_node_id(payload[key], authority=self.node_authority)
        if isinstance(payload.get("subscription"), dict):
            subscription = dict(payload["subscription"])
            if subscription.get("node_id") is not None:
                subscription["node_id"] = qualify_node_id(subscription["node_id"], authority=self.node_authority)
            payload["subscription"] = subscription
        return payload

    def _debug_transport(self, record: dict[str, object]) -> None:
        if not self._debug_transport_enabled:
            return
        emit_transport_debug(
            {
                "label": "backend",
                "role": "server",
                "base_url": f"http://{self.server_address[0]}:{self.server_address[1]}",
                **record,
            }
        )

    def _debug_http_request(self, request: web.Request, payload: object | None = None) -> None:
        if not self._debug_transport_enabled:
            return
        self._debug_transport(
            {
                "direction": "request",
                "method": request.method,
                "url": str(request.rel_url),
                "client_id": self._extract_client_id_from_request(request),
                "headers": dict(request.headers),
                "payload": payload,
            }
        )

    def _debug_http_response(
        self,
        request: web.Request,
        payload: object | None,
        *,
        status: int = 200,
        ok: bool = True,
        elapsed_ms: int | None = None,
    ) -> None:
        if not self._debug_transport_enabled:
            return
        record: dict[str, object] = {
            "direction": "response",
            "method": request.method,
            "url": str(request.rel_url),
            "client_id": self._extract_client_id_from_request(request),
            "status": status,
            "ok": ok,
            "payload": payload,
        }
        if elapsed_ms is not None:
            record["elapsed_ms"] = elapsed_ms
        self._debug_transport(record)

    @staticmethod
    def _debug_elapsed_ms(started: float) -> int:
        return int((time.monotonic() - started) * 1000)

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
        with self._agent_registrations_lock:
            self._agent_registrations.pop(client_id, None)
        with self._agent_connectors_lock:
            self._agent_connectors.pop(client_id, None)
        with self._workspace_connectors_lock:
            workspace_connector = self._workspace_connectors.pop(client_id, None)
        self._fail_pending_connector_requests_for_client(client_id)
        if workspace_connector is not None:
            self.broadcast_event(
                "workspace.changed",
                {
                    "reason": "connector_disconnected",
                    "client_id": client_id,
                    "user_id": workspace_connector.user_id,
                    "login_name": workspace_connector.login_name,
                    "node_id": workspace_connector.mount_node_id,
                    "mount_parent_id": workspace_connector.mount_parent_id,
                    "mount_path": workspace_connector.mount_path,
                },
                persist=False,
            )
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
        self._debug_http_request(request)
        payload = self.health_payload()
        self._debug_http_response(request, payload)
        return self._json_response(payload)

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
        started = time.monotonic()
        try:
            payload = await self._decode_request_payload(request)
        except Exception as exc:
            response_payload = {"ok": False, "error": {"message": str(exc)}}
            self._debug_http_request(request)
            self._debug_http_response(
                request,
                response_payload,
                status=400,
                ok=False,
                elapsed_ms=self._debug_elapsed_ms(started),
            )
            return self._json_response(response_payload, status=400)
        self._debug_http_request(request, payload)
        try:
            self._require_matching_protocol_version(payload.get(PROTOCOL_VERSION_FIELD))
        except ValueError as exc:
            response_payload = {"ok": False, "error": {"message": str(exc)}}
            self._debug_http_response(
                request,
                response_payload,
                status=426,
                ok=False,
                elapsed_ms=self._debug_elapsed_ms(started),
            )
            return self._json_response(response_payload, status=426)
        client_id = self.open_client_session()
        response_payload = {"ok": True, "result": {"client_id": client_id, **protocol_version_payload()}}
        self._debug_http_response(request, response_payload, elapsed_ms=self._debug_elapsed_ms(started))
        return self._json_response(response_payload)

    async def _handle_session_close(self, request: web.Request) -> web.Response:
        self._debug_http_request(request)
        client_id = self._extract_client_id_from_request(request)
        if not client_id:
            response_payload = {"ok": False, "error": {"message": "Missing X-Workspace-Client-ID header."}}
            self._debug_http_response(request, response_payload, status=400, ok=False)
            return self._json_response(response_payload, status=400)
        self.close_client_session(client_id)
        response_payload = {"ok": True, "result": {}}
        self._debug_http_response(request, response_payload)
        return self._json_response(response_payload)

    async def _handle_events(self, request: web.Request) -> web.Response:
        started = time.monotonic()
        self._debug_http_request(request, dict(request.query))
        client_id = str(request.query.get("client_id") or "").strip()
        if not client_id:
            response_payload = {"ok": False, "error": {"message": "Missing client_id query parameter."}}
            self._debug_http_response(
                request,
                response_payload,
                status=400,
                ok=False,
                elapsed_ms=self._debug_elapsed_ms(started),
            )
            return self._json_response(response_payload, status=400)
        timeout_text = str(request.query.get("timeout") or "1.0").strip()
        try:
            timeout = float(timeout_text)
        except ValueError:
            timeout = 1.0
        try:
            events = await asyncio.to_thread(self.poll_client_events, client_id, timeout_seconds=timeout)
        except LookupError as exc:
            response_payload = {"ok": False, "error": {"message": str(exc)}}
            self._debug_http_response(
                request,
                response_payload,
                status=410,
                ok=False,
                elapsed_ms=self._debug_elapsed_ms(started),
            )
            return self._json_response(response_payload, status=410)
        response_payload = {"ok": True, "events": events}
        self._debug_http_response(request, response_payload, elapsed_ms=self._debug_elapsed_ms(started))
        return self._json_response(response_payload)

    async def _handle_rpc(self, request: web.Request) -> web.Response:
        started = time.monotonic()
        request_id = None
        request_logged = False
        try:
            payload = await self._decode_request_payload(request)
            self._debug_http_request(request, payload)
            request_logged = True
            request_id = payload.get("id")
            method = str(payload.get("method") or "").strip()
            client_id = self._extract_client_id_from_request(request)
            if not client_id and method != "ping":
                raise ValueError("Missing X-Workspace-Client-ID header.")
            if client_id:
                self.touch_client_session(client_id)
            result = await asyncio.to_thread(self.dispatch, client_id, payload)
            response_payload = {"type": "response", "id": request_id, "ok": True, "result": result}
            self._debug_http_response(request, response_payload, elapsed_ms=self._debug_elapsed_ms(started))
            return self._json_response(response_payload)
        except Exception as exc:
            response_payload = {"type": "response", "id": request_id, "ok": False, "error": {"message": str(exc)}}
            if not request_logged:
                self._debug_http_request(request)
            self._debug_http_response(
                request,
                response_payload,
                status=400,
                ok=False,
                elapsed_ms=self._debug_elapsed_ms(started),
            )
            return self._json_response(response_payload, status=400)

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
        event_payload = self._with_change_event_id(data, event_id)
        self._mark_subscription_update(event, event_payload, event_id)
        self._broadcast_event_local(event, event_payload)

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
        if event == "conversation.subscription.changed":
            return self._subscription_changed_payload_for_session(data, session)
        if not self._event_targets_visible_to_session(event, data, session):
            return None
        payload = self._serialize_event_payload(data)
        subscription = self._event_subscription_for_session(event, data, session)
        if subscription is not None and subscription.has_updates:
            payload["subscription_update_available"] = True
            payload["subscription"] = self._serialize_subscription(subscription)
        return payload

    def _subscription_changed_payload_for_session(
        self,
        data: dict[str, object],
        session: ClientSession | None,
    ) -> dict[str, object] | None:
        if session is None or session.user is None:
            return None
        user = self._refresh_session_user(session)
        if user is None:
            return None
        affected_user_ids = self._event_user_ids(data)
        if affected_user_ids and user.id not in affected_user_ids:
            return None
        if not self._event_targets_visible_to_session("conversation.changed", data, session):
            return None
        return self._serialize_event_payload(data)

    def _event_subscription_for_session(
        self,
        event: str,
        data: dict[str, object],
        session: ClientSession | None,
    ) -> ConversationSubscription | None:
        if event == "conversation.subscription.changed":
            return None
        conversation_id = self._event_conversation_id(data)
        if conversation_id is None or session is None:
            return None
        user = self._refresh_session_user(session)
        if user is None:
            return None
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return None
        return self.backend.conversation_subscription_repository.get(
            node_id=int(conversation.tree_node_id),
            user_id=user.id,
        )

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
        if event in AGENT_RESPONSE_REQUEST_BROADCAST_EVENTS and not self._agent_response_request_event_visible_to_session(
            data,
            session,
        ):
            return False
        if event.startswith("tool.") or event.startswith("agent.") or event.startswith("chat."):
            conversation_id = self._event_conversation_id(data)
            if conversation_id is None:
                return True
            if not self._session_can_access_conversation(session, conversation_id):
                return False
            return self._agent_session_can_receive_conversation_event(session, conversation_id)
        if event not in {"workspace.changed", "conversation.changed"}:
            return True
        conversation_id = self._event_conversation_id(data)
        if conversation_id is not None:
            if not self._session_can_access_conversation(session, conversation_id):
                return False
            return self._agent_session_can_receive_conversation_event(session, conversation_id)
        node_id = self._event_node_id(data)
        if node_id is not None:
            return self._session_can_access_node(session, node_id)
        project_id = self._event_project_id(data)
        if project_id is not None:
            return self._session_can_access_project(session, project_id)
        return True

    def _agent_session_can_receive_conversation_event(
        self,
        session: ClientSession | None,
        conversation_id: int,
    ) -> bool:
        if session is None:
            return True
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent":
            return True
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return False
        node_id = int(conversation.tree_node_id)
        subscription = self.backend.conversation_subscription_repository.get(
            node_id=node_id,
            user_id=user.id,
        )
        if subscription is not None and subscription.subscribed:
            return True
        return self.backend.agent_conversation_membership_repository.can_hear(
            node_id=node_id,
            user_id=user.id,
        )

    def _agent_response_request_event_visible_to_session(
        self,
        data: dict[str, object],
        session: ClientSession | None,
    ) -> bool:
        if session is None:
            return True
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent":
            return True
        response_request = data.get("response_request")
        request_payload = response_request if isinstance(response_request, dict) else {}
        target_user_id = _first_coerced_int(request_payload.get("target_user_id"), data.get("target_user_id"))
        requested_by_user_id = _first_coerced_int(
            request_payload.get("requested_by_user_id"),
            data.get("requested_by_user_id"),
        )
        target_login_name = str(
            request_payload.get("target_login_name")
            or data.get("target_login_name")
            or ""
        ).strip()
        if target_user_id is None and not target_login_name:
            return True
        if target_user_id is not None and target_user_id == user.id:
            return True
        if requested_by_user_id is not None and requested_by_user_id == user.id:
            return True
        if target_login_name and normalize_login_name(target_login_name) == normalize_login_name(user.login_name):
            return True
        return False

    def _response_request_visible_to_session(
        self,
        response_request: AgentResponseRequest,
        session: ClientSession | None,
    ) -> bool:
        if _response_request_is_conversation_summary(response_request):
            return False
        if not _response_request_is_private_agent_command(response_request):
            return True
        if session is None:
            return False
        user = self._refresh_session_user(session)
        if user is None:
            return False
        return user.id in {
            response_request.requested_by_user_id,
            response_request.target_user_id,
        }

    @staticmethod
    def _event_conversation_id(data: dict[str, object]) -> int | None:
        direct = _coerce_int(data.get("conversation_id"))
        if direct is not None:
            return direct
        response_request = data.get("response_request")
        if isinstance(response_request, dict):
            return _coerce_int(response_request.get("conversation_id"))
        message = data.get("message")
        if isinstance(message, dict):
            return _coerce_int(message.get("conversation_id"))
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

    def _session_can_access_conversation(
        self,
        session: ClientSession | None,
        conversation_id: int,
        *,
        right: str = "browse",
    ) -> bool:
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
            right=right,
        )

    def _session_can_moderate_conversation(self, session: ClientSession | None, conversation_id: int) -> bool:
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return False
        user = self._refresh_session_user(session) if session is not None else None
        project = self.backend.project_repository.get(conversation.project_id)
        if project is None:
            return False
        path = self._build_raw_node_path(conversation.tree_node_id)
        return WorkspaceAccessPolicy(self.backend.database).user_can_moderate_conversation_path(
            user,
            project,
            path,
            conversation,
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

    def _mark_subscription_update(self, event: str, data: dict[str, object], event_id: int) -> None:
        if event == "conversation.subscription.changed":
            return
        conversation_id = self._event_conversation_id(data)
        if conversation_id is None:
            return
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return
        source_user_id = self.backend.settings_service.get_current_user_id()
        try:
            self.backend.conversation_subscription_repository.mark_updated(
                node_id=int(conversation.tree_node_id),
                event_id=event_id,
                source_user_id=source_user_id,
            )
        except Exception:
            return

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
            if method == "identity.query":
                return self._identity_query(params)
            if method == "identity.list":
                return self._identity_list()
            if method == "identity.create":
                return self._identity_create(params)
            if method == "identity.update":
                return self._identity_update(params)
            if method == "identity.alter":
                return self._identity_alter(params)
            if method == "identity.disable":
                return self._identity_disable(params)
            if method in {"credentials.get", "get_credentials"}:
                return self._get_credentials(params)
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
                snapshot = self.backend.workspace_service.load_workspace()
                return serialize_workspace_snapshot(
                    self._workspace_snapshot_with_connectors(snapshot),
                    node_authority=self.node_authority,
                )
            if method == "workspace.list":
                return serialize_workspace_browse_result(
                    self._workspace_browse_result_with_connectors(
                        self.backend.workspace_service.list_channels(str(params.get("path") or "/"))
                    ),
                    node_authority=self.node_authority,
                )
            if method == "workspace.list_node_children":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                if connector_ref is not None:
                    return {
                        "tree_nodes": [
                            serialize_tree_node(node, node_authority=self.node_authority)
                            for node in self._workspace_connector_list_node_children(connector_ref)
                        ]
                    }
                node_id = self._node_or_ref_param(params, "node_id")
                children = self.backend.workspace_service.list_node_children(node_id)
                if isinstance(node_id, int):
                    children = [
                        *children,
                        *self._workspace_connector_mount_nodes_for_parent(node_id),
                    ]
                return {
                    "tree_nodes": [
                        serialize_tree_node(node, node_authority=self.node_authority)
                        for node in children
                    ]
                }
            if method == "workspace.read_file":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                if connector_ref is not None:
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.read_file",
                        {"max_bytes": int(params.get("max_bytes") or 65536)},
                    )
                return self.backend.workspace_service.read_file(
                    self._node_or_ref_param(params, "node_id"),
                    max_bytes=int(params.get("max_bytes") or 65536),
                )
            if method == "workspace.write_file":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                content = params.get("content")
                if not isinstance(content, str):
                    raise ValueError("Missing required string parameter: content")
                request_params = {
                    "content": content,
                    "max_bytes": int(params.get("max_bytes") or 65536),
                }
                if connector_ref is not None:
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.write_file",
                        request_params,
                    )
                return self.backend.workspace_service.write_file(
                    self._node_or_ref_param(params, "node_id"),
                    content=request_params["content"],
                    max_bytes=int(request_params["max_bytes"]),
                )
            if method == "workspace.read_interface":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                if connector_ref is not None:
                    return self._workspace_connector_request_node(connector_ref, "workspace.read_interface", {})
                return self.backend.workspace_service.read_interface(
                    self._node_or_ref_param(params, "node_id"),
                )
            if method == "workspace.read_interface_updates":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                if connector_ref is not None:
                    request_params: dict[str, object] = {}
                    since_state_token = _optional_str(params.get("since_state_token"))
                    timeout_seconds = _optional_float(params.get("timeout_seconds"))
                    if since_state_token:
                        request_params["since_state_token"] = since_state_token
                    if timeout_seconds is not None:
                        request_params["timeout_seconds"] = timeout_seconds
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.read_interface_updates",
                        request_params,
                        timeout_seconds=timeout_seconds,
                    )
                return self.backend.workspace_service.read_interface_updates(
                    self._node_or_ref_param(params, "node_id"),
                    since_state_token=_optional_str(params.get("since_state_token")),
                    timeout_seconds=_optional_float(params.get("timeout_seconds")),
                )
            if method == "workspace.update_interface":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                if connector_ref is not None:
                    request_params = {"changes": _list_of_dict(params.get("changes"))}
                    base_state_token = _optional_str(params.get("base_state_token"))
                    client_mutation_id = _optional_str(params.get("client_mutation_id"))
                    if base_state_token:
                        request_params["base_state_token"] = base_state_token
                    if client_mutation_id:
                        request_params["client_mutation_id"] = client_mutation_id
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.update_interface",
                        request_params,
                    )
                return self.backend.workspace_service.update_interface(
                    self._node_or_ref_param(params, "node_id"),
                    changes=_list_of_dict(params.get("changes")),
                    base_state_token=_optional_str(params.get("base_state_token")),
                    client_mutation_id=_optional_str(params.get("client_mutation_id")),
                )
            if method == "workspace.invoke_interface_action":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                if connector_ref is not None:
                    request_params = {
                        "action_id": _require_str(params, "action_id"),
                        "arguments_json": _require_dict(params, "arguments_json") if "arguments_json" in params else {},
                    }
                    base_state_token = _optional_str(params.get("base_state_token"))
                    if base_state_token:
                        request_params["base_state_token"] = base_state_token
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.invoke_interface_action",
                        request_params,
                    )
                return self.backend.workspace_service.invoke_interface_action(
                    self._node_or_ref_param(params, "node_id"),
                    action_id=_require_str(params, "action_id"),
                    arguments_json=_require_dict(params, "arguments_json") if "arguments_json" in params else {},
                    base_state_token=_optional_str(params.get("base_state_token")),
                )
            if method == "workspace.begin_interface_upload":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                request_params = _interface_upload_begin_params(params)
                if connector_ref is not None:
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.begin_interface_upload",
                        request_params,
                    )
                return self.backend.workspace_service.begin_interface_upload(
                    self._node_or_ref_param(params, "node_id"),
                    **request_params,
                )
            if method == "workspace.upload_interface_file_chunk":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                request_params = _interface_upload_chunk_params(params)
                if connector_ref is not None:
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.upload_interface_file_chunk",
                        request_params,
                    )
                return self.backend.workspace_service.upload_interface_file_chunk(
                    self._node_or_ref_param(params, "node_id"),
                    **request_params,
                )
            if method == "workspace.finish_interface_upload":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                request_params = _interface_upload_finish_params(params)
                if connector_ref is not None:
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.finish_interface_upload",
                        request_params,
                    )
                return self.backend.workspace_service.finish_interface_upload(
                    self._node_or_ref_param(params, "node_id"),
                    **request_params,
                )
            if method == "workspace.cancel_interface_upload":
                connector_ref = _parse_connector_node_id(params.get("node_id"))
                request_params = _interface_upload_cancel_params(params)
                if connector_ref is not None:
                    return self._workspace_connector_request_node(
                        connector_ref,
                        "workspace.cancel_interface_upload",
                        request_params,
                    )
                return self.backend.workspace_service.cancel_interface_upload(
                    self._node_or_ref_param(params, "node_id"),
                    **request_params,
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
            if method == "workspace.set_node_hidden":
                return self._workspace_set_node_hidden(params)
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
                seen_subscription = self.backend.workspace_service.mark_conversation_seen(conversation_id)
                if seen_subscription is not None:
                    serialized_seen_subscription = self._serialize_subscription(seen_subscription)
                    snapshot["tree_node"]["subscription"] = serialized_seen_subscription
                    for path_node in snapshot.get("path", []):
                        if isinstance(path_node, dict) and path_node.get("id") == serialized_seen_subscription["node_id"]:
                            path_node["subscription"] = serialized_seen_subscription
                snapshot["executors"] = [
                    serialize_executor_registration(executor, node_authority=self.node_authority)
                    for executor in self._list_executors_for_snapshot(conversation_id)
                ]
                snapshot["agent_registrations"] = [
                    serialize_agent_registration(registration)
                    for registration in self._list_agent_registrations_for_snapshot(conversation_id)
                ]
                snapshot["agent_response_requests"] = [
                    self._serialize_agent_response_request(response_request)
                    for response_request in self.backend.agent_response_request_repository.list_by_conversation(
                        conversation_id,
                        statuses={"pending", "accepted"},
                        limit=100,
                    )
                    if self._response_request_visible_to_session(response_request, session)
                ]
                snapshot["conversation_contexts"] = self._conversation_context_metadata_payload(conversation_id)
                snapshot["can_moderate"] = self._session_can_moderate_conversation(session, conversation_id)
                snapshot["state_token"] = self._conversation_state_token(
                    conversation_id,
                    base_token=str(snapshot.get("state_token") or ""),
                )
                snapshot["global_state_token"] = self.backend.workspace_service.get_state_token()
                return snapshot
            if method == "conversation.get_state_token":
                conversation_id = _require_int(params, "conversation_id")
                return {"token": self._conversation_state_token(conversation_id)}
            if method == "conversation_context.read":
                return self._conversation_context_read(session, params)
            if method == "conversation_context.write":
                return self._conversation_context_write(session, params)
            if method == "conversation_context.update":
                return self._conversation_context_update(session, params)
            if method == "conversation.subscription.set":
                return self._conversation_subscription_set(params)
            if method == "conversation.subscription.mark_read":
                return self._conversation_subscription_mark_read(params)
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
            if method == "agent.register":
                return self._agent_register(client_id, params)
            if method == "agent.unregister":
                return self._agent_unregister(client_id)
            if method == "agent.heartbeat":
                return self._agent_heartbeat(client_id)
            if method == "agent_connector.register":
                return self._agent_connector_register(client_id, params)
            if method == "agent_connector.unregister":
                return self._agent_connector_unregister(client_id)
            if method == "agent_connector.heartbeat":
                return self._agent_connector_heartbeat(client_id, params)
            if method == "agent_connector.provision_agent_login":
                return self._agent_connector_provision_agent_login(client_id, params)
            if method == "connector.register":
                return self._workspace_connector_register(client_id, params)
            if method == "connector.unregister":
                return self._workspace_connector_unregister(client_id)
            if method == "connector.heartbeat":
                return self._workspace_connector_heartbeat(client_id, params)
            if method == "connector.reply":
                return self._workspace_connector_reply(client_id, params)
            if method == "agent.response_request.create":
                return self._agent_response_request_create(client_id, params)
            if method == "agent.response_request.list":
                return self._agent_response_request_list(client_id, params)
            if method == "agent.response_request.accept":
                return self._agent_response_request_accept(client_id, params)
            if method == "agent.response_request.decline":
                return self._agent_response_request_decline(client_id, params)
            if method == "agent.speaking_permission.set":
                return self._agent_speaking_permission_set(client_id, params)
            if method == "agent.conversation_membership.set":
                return self._agent_conversation_membership_set(client_id, params)
            if method == "agent.raise_hand":
                return self._agent_raise_hand(client_id, params)
            if method == "agent.response.submit":
                return self._agent_response_submit(client_id, params)
            if method == "agent.response.status":
                return self._agent_response_status(client_id, params)
            if method == "agent.response.thinking":
                return self._agent_response_thinking(client_id, params)
            if method == "agent.response.tool":
                return self._agent_response_tool(client_id, params)
            if method == "agent.address":
                return self._agent_address(client_id, params)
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
                return self._chat_append_message(client_id, params)
            if method == "chat.clear_history":
                return self._chat_clear_history(client_id, params)
            if method == "chat.respond_as_agent":
                return self._chat_respond_as_agent(client_id, params)
            if method == "chat.summarize_agent":
                return self._chat_summarize_agent(client_id, params)
            if method == "chat.generate_summary":
                return self._chat_generate_summary(client_id, params)
            if method == "chat.update_summary":
                return self._chat_update_summary(params)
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
            "identity.query",
            "executor.register",
            "executor.list_global",
            "executor.heartbeat",
            "executor.unregister",
            "agent.unregister",
            "agent_connector.unregister",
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
            "is_agent": user.is_agent,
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
            "is_agent": bool(user.is_agent) if user is not None else False,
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
        agent_registrations = self._list_agent_registrations_for_snapshot(conversation_id)
        agent_registration_signature = ",".join(
            sorted(
                (
                    f"{registration.client_id}:{registration.user_id or 0}:{registration.login_name}:"
                    f"{registration.display_name}:{int(registration.can_speak)}:{registration.squelch:.4f}:"
                    f"{registration.last_heartbeat_at}"
                )
                for registration in agent_registrations
            )
        )
        request_summary = self.backend.agent_response_request_repository.get_state_summary(
            conversation_id,
            statuses={"pending", "accepted"},
        )
        conversation = self.backend.conversation_repository.get(conversation_id)
        membership_count = 0
        membership_updated_at = ""
        if conversation is not None:
            membership_count, membership_updated_at = (
                self.backend.agent_conversation_membership_repository.get_state_summary(conversation.tree_node_id)
            )
        current_user_id = self.backend.settings_service.get_current_user_id()
        subscription_signature = ""
        if conversation is not None and current_user_id is not None:
            subscription = self.backend.conversation_subscription_repository.get(
                node_id=int(conversation.tree_node_id),
                user_id=current_user_id,
            )
            if subscription is not None:
                subscription_signature = (
                    f"{subscription.user_id}:{subscription.identity_id or ''}:{subscription.last_event_id}:"
                    f"{subscription.last_seen_event_id}:{subscription.updated_at}"
                )
        context_count, context_signature = self.backend.conversation_context_repository.get_state_summary(
            conversation_id,
        )
        return (
            f"{base}|executors:{len(executors)}:{executor_signature}"
            f"|agent_registrations:{len(agent_registrations)}:{agent_registration_signature}"
            f"|agent_response_requests:{request_summary[0]}:{request_summary[1]}:{request_summary[2]}"
            f"|agent_memberships:{membership_count}:{membership_updated_at}"
            f"|conversation_contexts:{context_count}:{context_signature}"
            f"|subscription:{current_user_id or ''}:{subscription_signature}"
        )

    def _conversation_context_metadata_payload(self, conversation_id: int) -> list[dict[str, object]]:
        return self.backend.conversation_context_repository.list_metadata(conversation_id)

    def _conversation_context_read(
        self,
        session: ClientSession | None,
        params: dict[str, object],
    ) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_conversation_context_access(session, conversation_id, right="browse")
        key = self.backend.conversation_context_repository.normalize_key(_require_str(params, "key"))
        context = self.backend.conversation_context_repository.get(conversation_id, key)
        return {
            "context": serialize_conversation_context(context) if context is not None else None,
            "key": key,
            "revision": context.revision if context is not None else 0,
            "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
        }

    def _conversation_context_write(
        self,
        session: ClientSession | None,
        params: dict[str, object],
    ) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_conversation_context_access(session, conversation_id, right="write")
        context = self.backend.conversation_context_repository.write(
            conversation_id=conversation_id,
            key=_require_str(params, "key"),
            payload=_require_dict(params, "payload"),
            base_revision=_optional_int(params.get("base_revision")),
            updated_by_message_id=_first_coerced_int(params.get("updated_by_message_id"), params.get("message_id")),
            updated_by_tool_request_id=_first_coerced_int(
                params.get("updated_by_tool_request_id"),
                params.get("tool_request_id"),
            ),
        )
        self._broadcast_conversation_context_changed(conversation_id, key=context.key, revision=context.revision)
        return {
            "context": serialize_conversation_context(context),
            "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
        }

    def _conversation_context_update(
        self,
        session: ClientSession | None,
        params: dict[str, object],
    ) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_conversation_context_access(session, conversation_id, right="write")
        context = self.backend.conversation_context_repository.update(
            conversation_id=conversation_id,
            key=_require_str(params, "key"),
            updates=_require_dict(params, "updates"),
            remove_keys=_list_of_str(params.get("remove_keys")),
            base_revision=_optional_int(params.get("base_revision")),
            updated_by_message_id=_first_coerced_int(params.get("updated_by_message_id"), params.get("message_id")),
            updated_by_tool_request_id=_first_coerced_int(
                params.get("updated_by_tool_request_id"),
                params.get("tool_request_id"),
            ),
        )
        self._broadcast_conversation_context_changed(conversation_id, key=context.key, revision=context.revision)
        return {
            "context": serialize_conversation_context(context),
            "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
        }

    def _require_conversation_context_access(
        self,
        session: ClientSession | None,
        conversation_id: int,
        *,
        right: str,
    ) -> None:
        if not self._session_can_access_conversation(session, conversation_id, right=right):
            raise PermissionError(f"You do not have {right} access to conversation {conversation_id}.")

    def _broadcast_conversation_context_changed(self, conversation_id: int, *, key: str, revision: int) -> None:
        conversation = self.backend.conversation_repository.get(conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "conversation_context_updated",
                "conversation_id": conversation_id,
                "node_id": conversation.tree_node_id if conversation is not None else None,
                "context_key": key,
                "context_revision": revision,
            },
        )

    def _identity_list(self) -> dict[str, object]:
        user = self._require_current_user()
        identities = self.backend.identity_repository.list_for_user(user.id, include_disabled=True)
        return {"identities": [self._serialize_identity(identity, include_private=True) for identity in identities]}

    def _identity_query(self, params: dict[str, object]) -> dict[str, object]:
        stable_id = _optional_str(params.get("stable_id") or params.get("identity_stable_id"))
        if not stable_id:
            raise ValueError("identity.query requires stable_id.")
        identity = self.backend.identity_repository.get_by_stable_id(stable_id)
        if identity is None or identity.disabled:
            raise LookupError(f"Identity {stable_id} was not found")
        return {"identity": self._serialize_identity(identity, include_private=False)}

    def _identity_create(self, params: dict[str, object]) -> dict[str, object]:
        user = self._require_current_user()
        if user.role not in {"admin", "user"}:
            raise PermissionError("Only human users can create facets.")
        display_name = _optional_str(params.get("display_name") or params.get("name"))
        if display_name is None:
            raise ValueError("identity.create requires name.")
        identity = self.backend.identity_repository.create_facet(
            owner_user_id=user.id,
            display_name=display_name,
            description=_optional_str(params.get("description")) or "",
            link_policy=_optional_str(params.get("link_policy")) or "private",
        )
        add_exposures = _list_of_dict(params.get("exposures") or params.get("add_exposures"))
        add_credentials = _list_of_dict(params.get("credentials") or params.get("add_credentials"))
        if add_exposures or add_credentials:
            identity = self.backend.identity_repository.alter(
                identity.id,
                actor_user_id=user.id,
                actor_is_admin=user.role == "admin",
                add_exposures=add_exposures,
                add_credentials=add_credentials,
            )
        return {"identity": self._serialize_identity(identity, include_private=True)}

    def _identity_update(self, params: dict[str, object]) -> dict[str, object]:
        user = self._require_current_user()
        identity_id = _require_int(params, "identity_id")
        existing = self.backend.identity_repository.get_for_user(identity_id, user_id=user.id)
        if existing is None:
            raise LookupError(f"Identity {identity_id} was not found")
        identity = self.backend.identity_repository.update_profile(
            identity_id,
            owner_user_id=user.id,
            display_name=_optional_str(params.get("display_name")) or existing.display_name,
            description=_optional_str(params.get("description")) if "description" in params else existing.description,
            link_policy=_optional_str(params.get("link_policy")) or existing.link_policy,
        )
        return {"identity": self._serialize_identity(identity, include_private=True)}

    def _identity_alter(self, params: dict[str, object]) -> dict[str, object]:
        user = self._require_current_user()
        if "display_name" in params or "name" in params:
            raise ValueError("identity.alter does not change identity names.")
        identity_id = _optional_int(params.get("identity_id"))
        identity_stable_id = _optional_str(params.get("stable_id") or params.get("identity_stable_id"))
        existing = (
            self.backend.identity_repository.get(identity_id)
            if identity_id is not None
            else (
                self.backend.identity_repository.get_by_stable_id(identity_stable_id)
                if identity_stable_id
                else self.backend.identity_repository.get_default_for_user(user.id, role=user.role)
            )
        )
        if existing is None:
            raise LookupError("Identity was not found")
        if existing.owner_user_id != user.id and user.role != "admin":
            raise PermissionError("You do not have rights to alter this identity.")
        identity = self.backend.identity_repository.alter(
            existing.id,
            actor_user_id=user.id,
            actor_is_admin=user.role == "admin",
            description=str(params.get("description") or "").strip() if "description" in params else None,
            link_policy=_optional_str(params.get("link_policy")) if "link_policy" in params else None,
            disabled=_optional_bool(params.get("disabled")) if "disabled" in params else None,
            exposures=_list_of_dict(params.get("exposures")) if "exposures" in params else None,
            add_exposures=_list_of_dict(params.get("add_exposures")) if "add_exposures" in params else None,
            remove_exposure_handles=_list_of_str(params.get("remove_exposure_handles"))
            if "remove_exposure_handles" in params
            else None,
            credentials=_list_of_dict(params.get("credentials")) if "credentials" in params else None,
            add_credentials=_list_of_dict(params.get("add_credentials")) if "add_credentials" in params else None,
            remove_credential_names=_list_of_str(params.get("remove_credential_names"))
            if "remove_credential_names" in params
            else None,
        )
        return {"identity": self._serialize_identity(identity, include_private=True)}

    def _identity_disable(self, params: dict[str, object]) -> dict[str, object]:
        user = self._require_current_user()
        identity = self.backend.identity_repository.disable(_require_int(params, "identity_id"), owner_user_id=user.id)
        return {"identity": self._serialize_identity(identity, include_private=True)}

    def _get_credentials(self, params: dict[str, object]) -> dict[str, object]:
        user = self._require_current_user()
        if user.role != "admin":
            raise PermissionError("Only admin accounts can read user credentials.")
        target_user_id = _require_int(params, "user_id")
        credential_names = _credential_names_from_request(params.get("credentials") or params.get("credential_names"))
        if not credential_names:
            raise ValueError("get_credentials requires one or more credential names.")
        credentials = self.backend.user_repository.get_credentials(
            target_user_id,
            credential_names=credential_names,
        )
        if not credentials:
            return {}
        return {
            "user_id": target_user_id,
            "credentials": credentials,
        }

    def _require_current_user(self) -> User:
        user_id = self.backend.settings_service.get_current_user_id()
        if user_id is None:
            raise PermissionError("Authentication is required.")
        user = self.backend.user_repository.get(user_id)
        if user is None or user.disabled:
            raise PermissionError("Authentication is required.")
        return user

    def _serialize_identity(self, identity: object, *, include_private: bool = False) -> dict[str, object]:
        link_policy = str(getattr(identity, "link_policy", "private") or "private")
        payload: dict[str, object] = {
            "id": int(getattr(identity, "id")),
            "stable_id": str(getattr(identity, "stable_id", "") or ""),
            "kind": str(getattr(identity, "kind", "") or ""),
            "display_name": str(getattr(identity, "display_name", "") or ""),
            "description": str(getattr(identity, "description", "") or ""),
            "link_policy": link_policy,
            "disclosed_owner_user_id": (
                int(getattr(identity, "owner_user_id")) if link_policy == "disclosed" else None
            ),
            "disabled": bool(getattr(identity, "disabled", False)),
            "created_at": str(getattr(identity, "created_at", "") or ""),
            "updated_at": str(getattr(identity, "updated_at", "") or ""),
        }
        if include_private:
            payload["browser_storage_key"] = getattr(identity, "browser_storage_key", None)
            payload["parent_identity_id"] = getattr(identity, "parent_identity_id", None)
            payload["exposures"] = _identity_exposures(getattr(identity, "metadata_json", {}), include_private=True)
            payload["credentials"] = _identity_credentials(getattr(identity, "metadata_json", {}), include_private=True)
        else:
            payload["exposures"] = _identity_exposures(getattr(identity, "metadata_json", {}), include_private=False)
            payload["credentials"] = _identity_credentials(getattr(identity, "metadata_json", {}), include_private=False)
        return payload

    def _resolve_current_identity(self, params: dict[str, object]) -> object | None:
        user = self._require_current_user()
        identity_id = _optional_int(params.get("identity_id"))
        identity_stable_id = _optional_str(params.get("identity_stable_id")) or ""
        if identity_id is not None:
            identity = self.backend.identity_repository.get_for_user(identity_id, user_id=user.id)
        elif identity_stable_id:
            identity = self.backend.identity_repository.get_by_stable_id_for_user(identity_stable_id, user_id=user.id)
        else:
            identity = self.backend.identity_repository.get_default_for_user(user.id, role=user.role)
        if identity_id is not None or identity_stable_id:
            if identity is None or identity.disabled:
                raise LookupError("Identity was not found for the current user.")
        return identity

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
        inherit_by_default = current_project.inherit_by_default
        if "inherit_by_default" in params:
            inherit_by_default = _optional_bool(params.get("inherit_by_default"))
            if inherit_by_default is None:
                inherit_by_default = current_project.inherit_by_default
        project, root_node = self.backend.workspace_service.update_project_settings(
            project_id,
            name=_require_str(params, "name"),
            description=str(params.get("description") or "")
            if "description" in params
            else current_project.description,
            default_model=_optional_str(params.get("default_model"))
            if "default_model" in params
            else current_project.default_model,
            default_response_profile=_optional_str(params.get("default_response_profile"))
            if "default_response_profile" in params
            else current_project.default_response_profile,
            default_reasoning_effort=_optional_str(params.get("default_reasoning_effort"))
            if "default_reasoning_effort" in params
            else current_project.default_reasoning_effort,
            instruction_text=str(params.get("instruction_text") or "")
            if "instruction_text" in params
            else current_project.instruction_text,
            instruction_mode=_optional_str(params.get("instruction_mode")) or current_project.instruction_mode,
            default_temperature=_optional_float(params.get("default_temperature"))
            if "default_temperature" in params
            else current_project.default_temperature,
            inherit_by_default=inherit_by_default,
            archived=bool(params.get("archived", current_project.archived)),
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
        connector_ref = _parse_connector_node_id(selected_node_id)
        if connector_ref is not None:
            return self._workspace_connector_request_node(
                connector_ref,
                "workspace.create_category",
                {"title": _require_str(params, "title")},
            )
        if _looks_like_remote_node_ref(selected_node_id, self.node_authority):
            return self.backend.workspace_service.create_remote_category(
                selected_node_id,
                title=_require_str(params, "title"),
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
        raw_node_id = params.get("node_id")
        connector_ref = _parse_connector_node_id(raw_node_id)
        if connector_ref is not None:
            return self._workspace_connector_request_node(
                connector_ref,
                "workspace.update_category_settings",
                {"title": _require_str(params, "title")},
            )
        if _looks_like_remote_node_ref(raw_node_id, self.node_authority):
            return self.backend.workspace_service.update_remote_category_settings(
                raw_node_id,
                title=_require_str(params, "title"),
            )
        node_id = self._node_param(params, "node_id")
        current_settings = self.backend.workspace_service.get_category_settings(node_id)
        can_read_parent_memories = current_settings.can_read_parent_memories
        if "can_read_parent_memories" in params:
            can_read_parent_memories = _optional_bool(params.get("can_read_parent_memories"))
            if can_read_parent_memories is None:
                can_read_parent_memories = current_settings.can_read_parent_memories
        node = self.backend.workspace_service.update_category_settings(
            node_id,
            title=_require_str(params, "title"),
            description=str(params.get("description") or "")
            if "description" in params
            else current_settings.description,
            default_model=_optional_str(params.get("default_model"))
            if "default_model" in params
            else current_settings.default_model,
            default_response_profile=_optional_str(params.get("default_response_profile"))
            if "default_response_profile" in params
            else current_settings.default_response_profile,
            default_reasoning_effort=_optional_str(params.get("default_reasoning_effort"))
            if "default_reasoning_effort" in params
            else current_settings.default_reasoning_effort,
            instruction_text=str(params.get("instruction_text") or "")
            if "instruction_text" in params
            else current_settings.instruction_text,
            instruction_mode=_optional_str(params.get("instruction_mode")) or current_settings.instruction_mode,
            default_temperature=_optional_float(params.get("default_temperature"))
            if "default_temperature" in params
            else current_settings.default_temperature,
            can_read_parent_memories=can_read_parent_memories,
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

    def _workspace_set_node_hidden(self, params: dict[str, object]) -> dict[str, object]:
        node = self.backend.workspace_service.set_node_hidden(
            self._node_param(params, "node_id"),
            _require_bool(params, "hidden"),
        )
        self.broadcast_event(
            "workspace.changed",
            {"reason": "node_hidden_updated", "project_id": node.project_id, "node_id": node.id, "hidden": node.hidden},
        )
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
        raw_node_id = params.get("node_id")
        raw_parent_id = params.get("new_parent_id")
        connector_ref = _parse_connector_node_id(raw_node_id)
        if connector_ref is not None:
            target_ref = _parse_connector_node_id(raw_parent_id)
            if target_ref is None or target_ref[0] != connector_ref[0]:
                raise ValueError("Connector nodes can only be moved within the same connector mount.")
            registration = self._require_workspace_connector_by_connector_id(connector_ref[0])
            payload = self._workspace_connector_request(
                registration,
                "workspace.move_node",
                {
                    "node_id": connector_ref[1],
                    "new_parent_id": target_ref[1],
                },
            )
            return _qualify_connector_payload(
                payload,
                connector_id=connector_ref[0],
                node_authority=self.node_authority,
            )
        if _looks_like_remote_node_ref(raw_node_id, self.node_authority) or _looks_like_remote_node_ref(raw_parent_id, self.node_authority):
            return self.backend.workspace_service.move_remote_node(raw_node_id, raw_parent_id)
        node = self.backend.workspace_service.move_node(
            self._node_param(params, "node_id"),
            self._node_param(params, "new_parent_id"),
        )
        self.broadcast_event("workspace.changed", {"reason": "node_moved", "project_id": node.project_id, "node_id": node.id})
        return {"node": self._serialize_node(node)}

    def _workspace_delete_node(self, params: dict[str, object]) -> dict[str, object]:
        raw_node_id = params.get("node_id")
        connector_ref = _parse_connector_node_id(raw_node_id)
        if connector_ref is not None:
            return self._workspace_connector_request_node(connector_ref, "workspace.delete_node", {})
        if _looks_like_remote_node_ref(raw_node_id, self.node_authority):
            return self.backend.workspace_service.delete_remote_node(raw_node_id)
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
            allow_remote_file_tools=_optional_bool(params.get("allow_remote_file_tools")),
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

    def _conversation_subscription_set(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        subscribed = _require_bool(params, "subscribed")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        identity = self._resolve_current_identity(params) if subscribed else None
        subscription = self.backend.workspace_service.set_conversation_subscription(
            conversation_id,
            subscribed=subscribed,
            identity_id=getattr(identity, "id", None) if identity is not None else None,
            current_event_id=self._change_event_repository.latest_id(),
        )
        user_id = self.backend.settings_service.get_current_user_id()
        payload = {
            "reason": "conversation_subscribed" if subscribed else "conversation_unsubscribed",
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id,
            "affected_user_ids": [user_id] if user_id is not None else [],
            "subscribed": subscribed,
            "subscription": self._serialize_subscription(subscription),
        }
        self.broadcast_event("conversation.subscription.changed", payload)
        return {
            "conversation_id": conversation_id,
            "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
            "subscribed": subscribed,
            "subscription": self._serialize_subscription(subscription),
        }

    def _conversation_subscription_mark_read(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        user_id = self.backend.settings_service.get_current_user_id()
        previous = (
            self.backend.conversation_subscription_repository.get(
                node_id=int(conversation.tree_node_id),
                user_id=user_id,
            )
            if user_id is not None
            else None
        )
        subscription = self.backend.workspace_service.mark_conversation_seen(conversation_id)
        if subscription is not None and previous is not None and previous.has_updates:
            self.broadcast_event(
                "conversation.subscription.changed",
                {
                    "reason": "conversation_read",
                    "conversation_id": conversation_id,
                    "node_id": conversation.tree_node_id,
                    "affected_user_ids": [subscription.user_id],
                    "subscribed": True,
                    "subscription": self._serialize_subscription(subscription),
                },
            )
        return {
            "conversation_id": conversation_id,
            "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
            "subscribed": subscription is not None,
            "subscription": self._serialize_subscription(subscription),
        }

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

    def _agent_register(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.disabled or user.role != "agent":
            raise PermissionError("Agent registration requires role=agent.")
        timestamp = utc_now()
        registration = AgentRegistration(
            client_id=client_id,
            user_id=user.id,
            login_name=user.login_name,
            display_name=str(params.get("display_name") or user.display_name or user.login_name).strip(),
            can_speak=False,
            squelch=DEFAULT_AGENT_SQUELCH,
            supported_response_modes=_list_of_str(params.get("supported_response_modes")) or ["text"],
            registered_at=timestamp,
            last_heartbeat_at=timestamp,
        )
        with self._agent_registrations_lock:
            self._agent_registrations[client_id] = registration
        restored_memberships = self._agent_restored_conversation_memberships(registration)
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "agent_connector_registered",
                "client_id": client_id,
                "user_id": user.id,
            },
            persist=False,
        )
        self._send_agent_subscription_replay(registration, restored_memberships)
        return {
            "client_id": client_id,
            "agent": serialize_agent_registration(registration),
            "conversation_memberships": restored_memberships,
        }

    def _agent_unregister(self, client_id: str) -> dict[str, object]:
        with self._agent_registrations_lock:
            registration = self._agent_registrations.pop(client_id, None)
        if registration is not None:
            self.broadcast_event(
                "workspace.changed",
                {
                    "reason": "agent_connector_unregistered",
                    "client_id": client_id,
                    "user_id": registration.user_id,
                },
                persist=False,
            )
        return {
            "client_id": client_id,
            "unregistered": registration is not None,
        }

    def _agent_heartbeat(self, client_id: str) -> dict[str, object]:
        registration = self._require_agent_registration(client_id)
        refreshed = replace(registration, last_heartbeat_at=utc_now())
        with self._agent_registrations_lock:
            self._agent_registrations[client_id] = refreshed
        return {"agent": serialize_agent_registration(refreshed)}

    def _agent_connector_register(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.disabled or user.role != "agent_connector":
            raise PermissionError("Agent connector registration requires an agent_connector account.")
        timestamp = utc_now()
        registration = AgentConnectorRegistration(
            client_id=client_id,
            user_id=user.id,
            login_name=user.login_name,
            display_name=user.display_name,
            name=_optional_str(params.get("name")) or user.display_name or user.login_name,
            admin_agent_login=_optional_str(params.get("admin_agent_login")) or "",
            agent_login_names=_list_of_str(params.get("agent_login_names")),
            registered_at=timestamp,
            last_heartbeat_at=timestamp,
        )
        with self._agent_connectors_lock:
            self._agent_connectors[client_id] = registration
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "agent_connector_registered",
                "client_id": client_id,
                "user_id": user.id,
                "login_name": user.login_name,
            },
            persist=False,
        )
        return {
            "client_id": client_id,
            "agent_connector": serialize_dataclass(registration),
        }

    def _agent_connector_unregister(self, client_id: str) -> dict[str, object]:
        with self._agent_connectors_lock:
            registration = self._agent_connectors.pop(client_id, None)
        if registration is not None:
            self.broadcast_event(
                "workspace.changed",
                {
                    "reason": "agent_connector_unregistered",
                    "client_id": client_id,
                    "user_id": registration.user_id,
                    "login_name": registration.login_name,
                },
                persist=False,
            )
        return {
            "client_id": client_id,
            "unregistered": registration is not None,
        }

    def _agent_connector_heartbeat(self, client_id: str, params: dict[str, object] | None = None) -> dict[str, object]:
        with self._agent_connectors_lock:
            registration = self._agent_connectors.get(client_id)
        if registration is None:
            raise PermissionError("Agent connector is not registered.")
        timestamp = utc_now()
        updates: dict[str, object] = {"last_heartbeat_at": timestamp}
        params = params or {}
        agent_login_names_for_refresh: list[str] = []
        if "agent_login_names" in params:
            agent_login_names_for_refresh = _list_of_str(params.get("agent_login_names"))
            updates["agent_login_names"] = agent_login_names_for_refresh
        if "admin_agent_login" in params:
            updates["admin_agent_login"] = _optional_str(params.get("admin_agent_login")) or ""
        refreshed = replace(registration, **updates)
        with self._agent_connectors_lock:
            self._agent_connectors[client_id] = refreshed
        refreshed_agent_login_names = self._refresh_connector_agent_registrations(
            agent_login_names_for_refresh,
            timestamp=timestamp,
        )
        return {
            "agent_connector": serialize_dataclass(refreshed),
            "refreshed_agent_login_names": refreshed_agent_login_names,
        }

    def _refresh_connector_agent_registrations(
        self,
        agent_login_names: list[str],
        *,
        timestamp: str,
    ) -> list[str]:
        normalized_login_names = {
            normalize_login_name(login_name)
            for login_name in agent_login_names
            if str(login_name or "").strip()
        }
        normalized_login_names.discard("")
        if not normalized_login_names:
            return []
        refreshed_login_names: set[str] = set()
        with self._agent_registrations_lock:
            for client_id, registration in list(self._agent_registrations.items()):
                if normalize_login_name(registration.login_name) not in normalized_login_names:
                    continue
                self._agent_registrations[client_id] = replace(
                    registration,
                    last_heartbeat_at=timestamp,
                )
                refreshed_login_names.add(registration.login_name)
        return sorted(refreshed_login_names)

    def _agent_connector_provision_agent_login(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        registration = self._require_agent_connector_registration(client_id)
        login_name = normalize_login_name(_require_str(params, "login_name"))
        display_name = _optional_str(params.get("display_name")) or login_name
        password = _require_str(params, "password")
        existing = self.backend.user_repository.get_by_login_name(login_name)
        created = False
        password_updated = False
        if existing is None:
            user = self.backend.user_repository.create(
                login_name=login_name,
                display_name=display_name,
                password_hash=hash_password(password),
                role="agent",
                disabled=False,
            )
            created = True
            password_updated = True
        else:
            if existing.role != "agent":
                raise PermissionError(
                    f"Login {login_name!r} already exists with role={existing.role}; "
                    "agent connectors may only provision role=agent accounts."
                )
            user = self.backend.user_repository.update_profile(
                existing.id,
                display_name=display_name,
                role="agent",
                disabled=False,
            )
            user = self.backend.user_repository.update_password_hash(user.id, hash_password(password))
            password_updated = True
        with self._agent_connectors_lock:
            current = self._agent_connectors.get(client_id)
            if current is not None and login_name not in current.agent_login_names:
                self._agent_connectors[client_id] = replace(
                    current,
                    agent_login_names=[*current.agent_login_names, login_name],
                    last_heartbeat_at=utc_now(),
                )
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "user_created" if created else "user_role_changed",
                "connector_login_name": registration.login_name,
                "affected_user_ids": [user.id],
            },
        )
        return {
            "agent_login": {
                "user_id": user.id,
                "login_name": user.login_name,
                "display_name": user.display_name,
                "role": user.role,
                "created": created,
                "password_updated": password_updated,
            },
            "message": "backend agent login created" if created else "backend agent login updated",
        }

    def _workspace_connector_register(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if not self.backend.auth_service.no_auth:
            if user is None or user.disabled or user.role not in {"admin", "connector"}:
                raise PermissionError("Workspace connector registration requires a connector or admin account.")
        if user is None:
            raise PermissionError("Workspace connector registration requires an authenticated session.")
        timestamp = utc_now()
        connector_id = _connector_id_from_login(user.login_name)
        name = _optional_str(params.get("name")) or user.display_name or user.login_name
        mount_parent_id, mount_title, mount_path = self._workspace_connector_mount_fields(
            params,
            default_title=name,
        )
        metadata = _require_dict(params, "metadata_json") if "metadata_json" in params else {}
        metadata.setdefault("connector", name)
        metadata.setdefault("live_connector", True)
        metadata.setdefault("read_only", True)
        registration = WorkspaceConnectorRegistration(
            client_id=client_id,
            user_id=user.id,
            login_name=user.login_name,
            display_name=user.display_name,
            name=name,
            mount_node_id=_connector_mount_node_id(connector_id),
            mount_parent_id=mount_parent_id,
            mount_title=mount_title,
            mount_path=mount_path,
            root_child_count=max(0, _optional_int(params.get("root_child_count")) or 0),
            supported_methods=_list_of_str(params.get("supported_methods")),
            metadata_json=metadata,
            registered_at=timestamp,
            last_heartbeat_at=timestamp,
        )
        replaced_registrations: list[WorkspaceConnectorRegistration] = []
        with self._workspace_connectors_lock:
            for existing_client_id, existing in list(self._workspace_connectors.items()):
                if existing_client_id == client_id:
                    continue
                if _connector_id_from_login(existing.login_name) == connector_id:
                    replaced_registrations.append(self._workspace_connectors.pop(existing_client_id))
            self._workspace_connectors[client_id] = registration
        for replaced in replaced_registrations:
            self._fail_pending_connector_requests_for_client(replaced.client_id)
        self.broadcast_event(
            "workspace.changed",
            {
                "reason": "connector_reconnected" if replaced_registrations else "connector_registered",
                "client_id": client_id,
                "user_id": user.id,
                "login_name": user.login_name,
                "node_id": registration.mount_node_id,
                "mount_parent_id": registration.mount_parent_id,
                "mount_path": registration.mount_path,
                "replaced_client_ids": [item.client_id for item in replaced_registrations],
            },
            persist=False,
        )
        return {"client_id": client_id, "connector": serialize_dataclass(registration)}

    def _workspace_connector_unregister(self, client_id: str) -> dict[str, object]:
        with self._workspace_connectors_lock:
            registration = self._workspace_connectors.pop(client_id, None)
        self._fail_pending_connector_requests_for_client(client_id)
        if registration is not None:
            self.broadcast_event(
                "workspace.changed",
                {
                    "reason": "connector_unregistered",
                    "client_id": client_id,
                    "user_id": registration.user_id,
                    "login_name": registration.login_name,
                    "node_id": registration.mount_node_id,
                },
                persist=False,
            )
        return {"client_id": client_id, "unregistered": registration is not None}

    def _workspace_connector_heartbeat(self, client_id: str, params: dict[str, object] | None = None) -> dict[str, object]:
        registration = self._require_workspace_connector_registration(client_id)
        params = params or {}
        updates: dict[str, object] = {"last_heartbeat_at": utc_now()}
        if "root_child_count" in params:
            updates["root_child_count"] = max(0, _optional_int(params.get("root_child_count")) or 0)
        if "supported_methods" in params:
            updates["supported_methods"] = _list_of_str(params.get("supported_methods"))
        if _workspace_connector_has_mount_parent_param(params):
            mount_parent_id, mount_title, mount_path = self._workspace_connector_mount_fields(
                params,
                default_title=registration.mount_title,
                current_parent_id=registration.mount_parent_id,
            )
            updates["mount_parent_id"] = mount_parent_id
            updates["mount_title"] = mount_title
            updates["mount_path"] = mount_path
        elif "mount_title" in params or "title" in params:
            mount_title = _optional_str(params.get("mount_title")) or _optional_str(params.get("title")) or registration.mount_title
            updates["mount_title"] = mount_title
            updates["mount_path"] = self._workspace_connector_mount_path(
                parent_id=registration.mount_parent_id,
                mount_title=mount_title,
            )
        refreshed = replace(registration, **updates)
        with self._workspace_connectors_lock:
            self._workspace_connectors[client_id] = refreshed
        return {"connector": serialize_dataclass(refreshed)}

    def _workspace_connector_reply(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        request_id = _require_str(params, "request_id")
        with self._pending_connector_requests_lock:
            pending = self._pending_connector_requests.pop(request_id, None)
        if pending is None:
            raise LookupError(f"Connector request {request_id} was not found.")
        if pending.client_id != client_id:
            raise PermissionError("Connector request belongs to a different connector session.")
        ok = bool(params.get("ok", True))
        if ok:
            response = {
                "ok": True,
                "result": dict(params.get("result") or {}) if isinstance(params.get("result"), dict) else {},
            }
        else:
            response = {
                "ok": False,
                "error": str(params.get("error") or "Connector request failed."),
            }
        pending.response_queue.put(response)
        return {"request_id": request_id, "accepted": True}

    def _workspace_connector_mount_fields(
        self,
        params: dict[str, object],
        *,
        default_title: str,
        current_parent_id: int | None = None,
    ) -> tuple[int | None, str, str]:
        explicit_title = _optional_str(params.get("mount_title")) or _optional_str(params.get("title"))
        mount_path = _optional_str(params.get("mount_path"))
        parent_ref = _workspace_connector_parent_ref(params)
        if mount_path is not None:
            parent_ref, path_title = _split_connector_mount_path(mount_path)
            mount_title = explicit_title or path_title
        else:
            mount_title = explicit_title
        mount_title = (mount_title or default_title or "").strip()
        if not mount_title:
            raise ValueError("Connector mount title is required.")

        if mount_path is None and parent_ref is None and current_parent_id is not None:
            mount_parent_id = current_parent_id
            if self.backend.workspace_service.get_node(mount_parent_id) is None:
                raise LookupError(f"Connector mount parent {mount_parent_id} is not visible.")
        else:
            parent_node = self._workspace_connector_resolve_mount_parent(parent_ref)
            mount_parent_id = parent_node.id if parent_node is not None else None

        return (
            mount_parent_id,
            mount_title,
            self._workspace_connector_mount_path(parent_id=mount_parent_id, mount_title=mount_title),
        )

    def _workspace_connector_resolve_mount_parent(self, parent_ref: object) -> TreeNode | None:
        text = _strip_connector_mount_root_prefix(str(parent_ref or "").strip())
        if not text or _is_connector_root_mount_ref(text):
            self.backend.workspace_service._require_root_category_parent()
            return None
        try:
            parent_id = local_sql_node_id(text, expected_authority=self.node_authority)
        except ValueError:
            browse = self.backend.workspace_service.list_channels(text)
            if browse.current_node_id is None:
                self.backend.workspace_service._require_root_category_parent()
                return None
            parent_id = local_sql_node_id(browse.current_node_id, expected_authority=self.node_authority)
        parent = self.backend.workspace_service._require_container_node(parent_id)
        if parent.remote_alias is not None or parent.is_conversation:
            raise ValueError("Connector mount parent must be a local project or category.")
        return parent

    def _workspace_connector_mount_path(self, *, parent_id: int | None, mount_title: str) -> str:
        parent_path = self._workspace_connector_parent_path(parent_id)
        if not parent_path:
            return mount_title
        return f"{parent_path}/{mount_title}"

    def _workspace_connector_parent_path(self, parent_id: int | None) -> str:
        if parent_id is None:
            return ""
        try:
            path = self.backend.workspace_service.get_node_path(parent_id)
        except Exception:
            return ""
        return "/".join(node.title for node in path if str(node.title or "").strip())

    def _workspace_connector_mount_nodes_for_parent(self, parent_id: int | None) -> list[TreeNode]:
        with self._workspace_connectors_lock:
            connectors = [
                connector
                for connector in self._workspace_connectors.values()
                if connector.mount_parent_id == parent_id and self._workspace_connector_mount_visible(connector)
            ]
        nodes: list[TreeNode] = []
        for index, connector in enumerate(sorted(connectors, key=lambda item: item.mount_title.lower())):
            nodes.append(
                self._workspace_connector_mount_node(
                    connector,
                    parent_id=parent_id,
                    project_id=self._workspace_connector_project_id(connector),
                    sort_order=900000 + index,
                )
            )
        return nodes

    def _workspace_connector_project_id(self, registration: WorkspaceConnectorRegistration) -> int:
        if registration.mount_parent_id is not None:
            parent = self.backend.workspace_service.get_node(registration.mount_parent_id)
            if parent is not None:
                return parent.project_id
        return self._default_project_id()

    def _workspace_connector_mount_visible(self, registration: WorkspaceConnectorRegistration) -> bool:
        if registration.mount_parent_id is None:
            return True
        return self.backend.workspace_service.get_node(registration.mount_parent_id) is not None

    def _workspace_browse_result_with_connectors(self, result: WorkspaceBrowseResult) -> WorkspaceBrowseResult:
        try:
            parent_id = (
                None
                if result.current_node_id is None
                else local_sql_node_id(result.current_node_id, expected_authority=self.node_authority)
            )
        except ValueError:
            return result
        connector_nodes = self._workspace_connector_mount_nodes_for_parent(parent_id)
        if not connector_nodes:
            return result
        entries = [
            *result.entries,
            *(
                WorkspaceBrowseEntry(
                    node_id=node.id,
                    project_id=node.project_id,
                    node_type=node.node_type,
                    title=node.title,
                    path=str(node.metadata_json.get("path") or node.title),
                    is_container=node.can_have_children,
                    child_count=int(node.metadata_json.get("remote_child_count") or 0),
                    conversation_id=None,
                    remote_alias=None,
                    local_alias=None,
                    metadata_json=dict(node.metadata_json or {}),
                )
                for node in connector_nodes
            ),
        ]
        return replace(result, entries=entries)

    def _workspace_snapshot_with_connectors(self, snapshot):
        with self._workspace_connectors_lock:
            connectors = list(self._workspace_connectors.values())
        if not connectors:
            return snapshot
        default_project_id = snapshot.projects[0].id if snapshot.projects else 0
        visible_nodes_by_id = {node.id: node for node in snapshot.tree_nodes if isinstance(node.id, int)}
        connector_nodes: list[TreeNode] = []
        for index, connector in enumerate(sorted(connectors, key=lambda item: item.mount_title.lower())):
            parent_id = connector.mount_parent_id
            project_id = default_project_id
            if parent_id is not None:
                parent = visible_nodes_by_id.get(parent_id)
                if parent is None:
                    continue
                project_id = parent.project_id
            connector_nodes.append(
                self._workspace_connector_mount_node(
                    connector,
                    parent_id=parent_id,
                    project_id=project_id,
                    sort_order=900000 + index,
                )
            )
        return replace(snapshot, tree_nodes=[*snapshot.tree_nodes, *connector_nodes])

    def _workspace_connector_mount_node(
        self,
        registration: WorkspaceConnectorRegistration,
        *,
        parent_id: int | None,
        project_id: int,
        sort_order: int,
    ) -> TreeNode:
        metadata = dict(registration.metadata_json)
        metadata["connector_client_id"] = registration.client_id
        metadata["connector_login_name"] = registration.login_name
        metadata["remote_child_count"] = registration.root_child_count
        metadata["path"] = registration.mount_path
        return TreeNode(
            id=registration.mount_node_id,
            stable_id=f"live_{registration.mount_node_id}",
            project_id=project_id,
            parent_id=parent_id,
            node_type="category",
            title=registration.mount_title,
            sort_order=sort_order,
            access_group_id=None,
            remote_alias=None,
            local_alias=None,
            can_have_children=True,
            can_have_messages=False,
            is_conversation=False,
            metadata_json=metadata,
            created_at=registration.registered_at,
            updated_at=registration.last_heartbeat_at,
        )

    def _workspace_connector_list_node_children(self, connector_ref: tuple[str, str]) -> list[TreeNode]:
        connector_id, local_node_id = connector_ref
        registration = self._require_workspace_connector_by_connector_id(connector_id)
        params: dict[str, object] = {"path": "/"} if not local_node_id else {"node_id": local_node_id, "path": local_node_id}
        payload = self._workspace_connector_request(registration, "workspace.list", params)
        result = workspace_browse_result_from_dict(payload)
        project_id = self._workspace_connector_project_id(registration)
        parent_id = _connector_node_id(connector_id, local_node_id)
        return [
            self._workspace_connector_entry_to_tree_node(
                connector_id=connector_id,
                registration=registration,
                parent_id=parent_id,
                project_id=project_id,
                sort_order=index,
                entry=entry,
            )
            for index, entry in enumerate(result.entries)
        ]

    def _workspace_connector_request_node(
        self,
        connector_ref: tuple[str, str],
        method: str,
        params: dict[str, object],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        connector_id, local_node_id = connector_ref
        registration = self._require_workspace_connector_by_connector_id(connector_id)
        payload = self._workspace_connector_request(
            registration,
            method,
            {"node_id": local_node_id, **params},
            timeout_seconds=timeout_seconds,
        )
        return _qualify_connector_payload(
            payload,
            connector_id=connector_id,
            node_authority=self.node_authority,
        )

    def _workspace_connector_request(
        self,
        registration: WorkspaceConnectorRegistration,
        method: str,
        params: dict[str, object],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        if registration.supported_methods and method not in registration.supported_methods:
            raise RuntimeError(f"Connector {registration.name!r} does not support {method}.")
        request_id = uuid.uuid4().hex
        pending = PendingConnectorRequest(
            request_id=request_id,
            client_id=registration.client_id,
            method=method,
            response_queue=queue.Queue(maxsize=1),
        )
        with self._pending_connector_requests_lock:
            self._pending_connector_requests[request_id] = pending
        self.send_event(
            registration.client_id,
            "connector.request",
            {
                "request_id": request_id,
                "method": method,
                "params": params,
            },
        )
        timeout = CONNECTOR_REQUEST_TIMEOUT_SECONDS
        if timeout_seconds is not None:
            timeout = max(timeout, float(timeout_seconds) + 2.0)
        try:
            response = pending.response_queue.get(timeout=timeout)
        except queue.Empty as exc:
            with self._pending_connector_requests_lock:
                self._pending_connector_requests.pop(request_id, None)
            raise TimeoutError(f"Connector {registration.name!r} did not reply to {method}.") from exc
        if not bool(response.get("ok")):
            raise RuntimeError(str(response.get("error") or f"Connector request failed: {method}"))
        result = response.get("result")
        return dict(result) if isinstance(result, dict) else {}

    def _workspace_connector_entry_to_tree_node(
        self,
        *,
        connector_id: str,
        registration: WorkspaceConnectorRegistration,
        parent_id: str,
        project_id: int,
        sort_order: int,
        entry: object,
    ) -> TreeNode:
        local_node_id = str(getattr(entry, "node_id"))
        node_id = _connector_node_id(connector_id, local_node_id)
        metadata = dict(getattr(entry, "metadata_json", {}) or {})
        metadata.setdefault("read_only", True)
        metadata.update({
            "connector": registration.name,
            "live_connector": True,
            "path": str(getattr(entry, "path") or ""),
            "remote_child_count": int(getattr(entry, "child_count") or 0),
            "connector_login_name": registration.login_name,
        })
        return TreeNode(
            id=node_id,
            stable_id=f"live_{node_id}",
            project_id=project_id,
            parent_id=parent_id,
            node_type=str(getattr(entry, "node_type") or "category"),
            title=str(getattr(entry, "title") or local_node_id),
            sort_order=sort_order,
            access_group_id=None,
            remote_alias=None,
            local_alias=None,
            can_have_children=bool(getattr(entry, "is_container") or False),
            can_have_messages=str(getattr(entry, "node_type") or "") == "conversation",
            is_conversation=str(getattr(entry, "node_type") or "") == "conversation",
            metadata_json=metadata,
            created_at="",
            updated_at=registration.last_heartbeat_at,
        )

    def _default_project_id(self) -> int:
        snapshot = self.backend.workspace_service.load_workspace()
        return snapshot.projects[0].id if snapshot.projects else 0

    def _require_workspace_connector_registration(self, client_id: str) -> WorkspaceConnectorRegistration:
        with self._workspace_connectors_lock:
            registration = self._workspace_connectors.get(client_id)
        if registration is None:
            raise PermissionError("Workspace connector is not registered.")
        return registration

    def _require_workspace_connector_by_connector_id(self, connector_id: str) -> WorkspaceConnectorRegistration:
        with self._workspace_connectors_lock:
            for registration in self._workspace_connectors.values():
                if _connector_id_from_login(registration.login_name) == connector_id:
                    if not self._workspace_connector_mount_visible(registration):
                        raise PermissionError("Workspace connector mount is not visible.")
                    return registration
        raise LookupError(f"Workspace connector {connector_id!r} is not registered.")

    def _fail_pending_connector_requests_for_client(self, client_id: str) -> None:
        failed: list[PendingConnectorRequest] = []
        with self._pending_connector_requests_lock:
            for request_id, pending in list(self._pending_connector_requests.items()):
                if pending.client_id == client_id:
                    failed.append(self._pending_connector_requests.pop(request_id))
        for pending in failed:
            pending.response_queue.put(
                {
                    "ok": False,
                    "error": "Connector disconnected before replying.",
                }
            )

    def _agent_response_request_create(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_moderate_conversation(client_id, conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        request_kind = _optional_str(params.get("request_kind")) or "direct"
        target_user = self._resolve_agent_user(params, required=request_kind != "default_invite")
        host_payload_json = _host_payload_param(params)
        if host_payload_json and target_user is None:
            raise ValueError("Host payload requests must target one concrete agent user.")
        request = self._create_agent_response_request(
            conversation_id=conversation_id,
            target_user=target_user,
            request_kind=request_kind,
            status="accepted",
            cause_request_id=_optional_str(params.get("cause_request_id")),
            cause_message_id=_optional_int(params.get("cause_message_id")),
            requested_by_client_id=client_id,
            reason=str(params.get("reason") or ""),
            host_payload_json=host_payload_json,
            request_id=_optional_str(params.get("request_id")),
        )
        self._send_agent_response_request(request)
        self.broadcast_event(
            "agent.response_request.created",
            {
                "conversation_id": conversation_id,
                "node_id": conversation.tree_node_id,
                "response_request": self._serialize_agent_response_request(request),
            },
        )
        return {"response_request": self._serialize_agent_response_request(request)}

    def _agent_response_request_accept(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        response_request = self._require_agent_response_request(params)
        self._require_session_can_moderate_conversation(client_id, response_request.conversation_id)
        if response_request.status == "accepted":
            accepted = response_request
        elif response_request.status == "pending":
            accepted = self.backend.agent_response_request_repository.accept(response_request.id)
            if accepted.request_kind == "raise_hand" and accepted.target_user_id is not None:
                self._cancel_pending_raise_hands_for_agent(
                    conversation_id=accepted.conversation_id,
                    target_user_id=accepted.target_user_id,
                    except_request_id=accepted.id,
                    reason="agent_hand_unraised",
                )
            self._send_agent_response_request(accepted)
            self._broadcast_agent_response_request_update(
                accepted,
                reason="agent_response_request_accepted",
            )
        else:
            raise PermissionError(f"Response request {response_request.id} cannot be accepted from {response_request.status}.")
        return {"response_request": self._serialize_agent_response_request(accepted)}

    def _agent_response_request_decline(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        response_request = self._require_agent_response_request(params)
        self._require_session_can_moderate_conversation(client_id, response_request.conversation_id)
        if response_request.status == "declined":
            declined = response_request
        elif response_request.status == "pending":
            declined = self.backend.agent_response_request_repository.decline(response_request.id)
            self._broadcast_agent_response_request_update(
                declined,
                reason="agent_response_request_declined",
            )
        else:
            raise PermissionError(f"Response request {response_request.id} cannot be declined from {response_request.status}.")
        return {"response_request": self._serialize_agent_response_request(declined)}

    def _agent_speaking_permission_set(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_moderate_conversation(client_id, conversation_id)
        target_user = self._resolve_agent_user(params, required=True)
        assert target_user is not None
        granted = _require_bool(params, "can_speak")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        current_squelch = self.backend.agent_conversation_membership_repository.get_squelch(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            default=DEFAULT_AGENT_SQUELCH,
        )
        squelch = _normalize_squelch(params.get("squelch"), default=current_squelch)
        membership = self.backend.agent_conversation_membership_repository.set_membership(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            invited_by_user_id=self.backend.settings_service.get_current_user_id(),
            can_hear=True,
            can_speak=granted,
            squelch=squelch,
            source="speaking_permission",
        )
        self.backend.conversation_subscription_repository.set_subscribed(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            subscribed=True,
            current_event_id=self._change_event_repository.latest_id(),
        )
        accepted_requests = self._accept_pending_raise_hands_for_agent(
            conversation_id=conversation_id,
            target_user_id=target_user.id,
        ) if granted else []
        payload = {
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id,
            "target_user_id": target_user.id,
            "can_speak": granted,
            "can_hear": membership.can_hear,
            "squelch": squelch,
            "agent_instruction": _agent_squelch_instruction(squelch=squelch),
        }
        self.broadcast_event("agent.speaking_permission.changed", payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_speaking_permission_updated",
                **payload,
            },
        )
        return {
            "conversation_id": conversation_id,
            "target_user_id": target_user.id,
            "can_hear": membership.can_hear,
            "can_speak": granted,
            "squelch": squelch,
            "accepted_response_requests": [
                self._serialize_agent_response_request(response_request)
                for response_request in accepted_requests
            ],
        }

    def _agent_conversation_membership_set(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_moderate_conversation(client_id, conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        target_user = self._resolve_agent_user(params, required=True)
        assert target_user is not None
        can_hear = bool(params.get("can_hear", True))
        current_squelch = self.backend.agent_conversation_membership_repository.get_squelch(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            default=DEFAULT_AGENT_SQUELCH,
        )
        squelch = _normalize_squelch(params.get("squelch"), default=current_squelch)
        can_speak = bool(params.get("can_speak", False))
        if not can_hear:
            payload, _subscription, removed = self._remove_agent_conversation_membership(
                conversation_id=conversation_id,
                conversation_node_id=conversation.tree_node_id,
                target_user_id=target_user.id,
                squelch=squelch,
                reason="agent_membership_removed",
            )
            return {**payload, "removed": removed}

        membership = self.backend.agent_conversation_membership_repository.set_membership(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            invited_by_user_id=self.backend.settings_service.get_current_user_id(),
            can_hear=True,
            can_speak=can_speak,
            squelch=squelch,
            room_instructions=str(params.get("room_instructions") or params.get("instructions") or ""),
            source=_optional_str(params.get("source")) or "manual",
        )
        self.backend.conversation_subscription_repository.set_subscribed(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            subscribed=True,
            current_event_id=self._change_event_repository.latest_id(),
        )
        accepted_requests = self._accept_pending_raise_hands_for_agent(
            conversation_id=conversation_id,
            target_user_id=target_user.id,
        ) if membership.can_speak else []
        payload = {
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id,
            "target_user_id": target_user.id,
            "can_hear": membership.can_hear,
            "can_speak": membership.can_speak,
            "squelch": membership.squelch,
            "room_instructions": membership.room_instructions,
            "source": membership.source,
            "agent_instruction": _agent_squelch_instruction(squelch=membership.squelch),
        }
        self.broadcast_event("agent.conversation_membership.changed", payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_membership_updated",
                **payload,
            },
        )
        return {
            **payload,
            "accepted_response_requests": [
                self._serialize_agent_response_request(response_request)
                for response_request in accepted_requests
            ],
        }

    def _remove_agent_conversation_membership(
        self,
        *,
        conversation_id: int,
        conversation_node_id: int,
        target_user_id: int,
        squelch: float,
        reason: str,
    ) -> tuple[dict[str, object], ConversationSubscription | None, bool]:
        removed = self.backend.agent_conversation_membership_repository.remove(
            node_id=conversation_node_id,
            user_id=target_user_id,
        )
        subscription = self.backend.conversation_subscription_repository.set_subscribed(
            node_id=conversation_node_id,
            user_id=target_user_id,
            subscribed=False,
            current_event_id=self._change_event_repository.latest_id(),
        )
        self._cancel_pending_raise_hands_for_agent(
            conversation_id,
            target_user_id=target_user_id,
            reason=reason,
        )
        payload = {
            "conversation_id": conversation_id,
            "node_id": conversation_node_id,
            "target_user_id": target_user_id,
            "can_hear": False,
            "can_speak": False,
            "squelch": squelch,
        }
        self.broadcast_event(
            "conversation.subscription.changed",
            {
                "reason": reason,
                "conversation_id": conversation_id,
                "node_id": conversation_node_id,
                "affected_user_ids": [target_user_id],
                "subscribed": False,
                "subscription": self._serialize_subscription(subscription),
            },
        )
        self.broadcast_event("agent.conversation_membership.changed", payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": reason,
                **payload,
            },
        )
        return payload, subscription, removed

    def _agent_response_request_list(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_access_conversation(client_id, conversation_id)
        requests = self.backend.agent_response_request_repository.list_by_conversation(
            conversation_id,
            statuses=set(_list_of_str(params.get("statuses"))) or None,
            limit=_optional_int(params.get("limit")) or 100,
        )
        session = self._require_client_session(client_id)
        requests = [
            response_request
            for response_request in requests
            if self._response_request_visible_to_session(response_request, session)
        ]
        return {"response_requests": [self._serialize_agent_response_request(item) for item in requests]}

    def _agent_raise_hand(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        registration = self._require_agent_registration(client_id)
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent" or user.disabled:
            raise PermissionError("Only registered agent accounts can raise a hand.")
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_access_conversation(client_id, conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        if not self._agent_can_receive_chat_message(registration, conversation_id):
            raise PermissionError("Agent is not subscribed to or present in this conversation.")
        squelch = _normalize_squelch(
            params.get("squelch"),
            default=self._agent_squelch_for_conversation(registration, conversation_id),
        )
        score = _optional_score(params.get("score"))
        can_auto_accept = self._agent_can_speak_in_conversation(registration, conversation_id) and (
            score is None or score >= squelch
        )
        status = "accepted" if can_auto_accept else "pending"
        request = self._create_agent_response_request(
            conversation_id=conversation_id,
            target_user=user,
            request_kind="raise_hand",
            status=status,
            cause_request_id=_optional_str(params.get("cause_request_id")),
            cause_message_id=_optional_int(params.get("cause_message_id")),
            requested_by_client_id=client_id,
            reason=str(params.get("reason") or ""),
            host_payload_json=_host_payload_param(params),
            request_id=_optional_str(params.get("request_id")),
        )
        event_name = "agent.response_requested" if status == "accepted" else "agent.hand_raised"
        payload = {
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id,
            "response_request": self._serialize_agent_response_request(request),
        }
        if status == "accepted":
            self._cancel_pending_raise_hands_for_agent(
                conversation_id=conversation_id,
                target_user_id=user.id,
                except_request_id=request.id,
                reason="agent_hand_unraised",
            )
            self._send_agent_response_request(request)
            self.broadcast_event("agent.response_request.created", payload)
        else:
            self._cancel_pending_raise_hands_for_agent(
                conversation_id=conversation_id,
                target_user_id=user.id,
                except_request_id=request.id,
                reason="agent_hand_replaced",
            )
            self.broadcast_event(event_name, payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_response_request_created" if status == "accepted" else "agent_hand_raised",
                "conversation_id": conversation_id,
                "node_id": conversation.tree_node_id,
                "response_request_id": request.id,
                "target_user_id": request.target_user_id,
            },
        )
        return {"response_request": self._serialize_agent_response_request(request)}

    def _agent_response_submit(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_agent_registration(client_id)
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent" or user.disabled:
            raise PermissionError("Only registered agent accounts can submit agent responses.")
        request_id = _require_str(params, "response_request_id")
        response_request = self.backend.agent_response_request_repository.get(request_id)
        if response_request is None:
            raise LookupError(f"Agent response request {request_id} was not found")
        if response_request.target_user_id is not None and response_request.target_user_id != user.id:
            raise PermissionError("This response request belongs to a different agent.")
        if response_request.status != "accepted":
            raise PermissionError(f"Response request {request_id} is not accepted.")
        is_summary_request = _response_request_is_conversation_summary(response_request)
        if not is_summary_request:
            self._require_session_can_access_conversation(client_id, response_request.conversation_id)
        conversation = self.backend.conversation_service.get_conversation(response_request.conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {response_request.conversation_id} was not found")
        text = _decode_basic_html_entities(_require_str(params, "text"))
        if is_summary_request:
            return self._complete_conversation_summary_agent_response(
                response_request=response_request,
                conversation=conversation,
                text=text,
                error=_optional_bool(params.get("error")) is True,
            )
        if _response_request_is_private_agent_command(response_request):
            completed = self.backend.agent_response_request_repository.complete_private(response_request.id)
            private_message = _private_chat_message_payload(
                conversation_id=response_request.conversation_id,
                role="agent",
                text=text,
                participant_user=user,
                target_user=None,
                direction="response",
                request_id=response_request.id,
            )
            event_payload = {
                "conversation_id": response_request.conversation_id,
                "node_id": conversation.tree_node_id,
                "private": True,
                "target_user_id": response_request.requested_by_user_id,
                "agent_user_id": user.id,
                "response_request": self._serialize_agent_response_request(completed),
                "message": private_message,
            }
            delivered_to: set[str] = set()
            if response_request.requested_by_client_id:
                self.send_event(response_request.requested_by_client_id, "chat.private_response", event_payload)
                delivered_to.add(response_request.requested_by_client_id)
            if response_request.requested_by_user_id is not None:
                for target_client_id in self._client_ids_for_user(response_request.requested_by_user_id):
                    if target_client_id in delivered_to:
                        continue
                    self.send_event(target_client_id, "chat.private_response", event_payload)
                    delivered_to.add(target_client_id)
            self._emit_agent_response_progress(
                response_request=completed,
                conversation=conversation,
                user=user,
                phase="idle",
                event_type="agent.response.completed",
            )
            return {
                "private": True,
                "response_request": self._serialize_agent_response_request(completed),
                "message": private_message,
            }
        structured = {
            "participant_kind": "agent",
            "participant_role": "agent",
            "participant_name": user.display_name or user.login_name,
            "response_request_id": response_request.id,
            "request_kind": response_request.request_kind,
            "cause_request_id": response_request.cause_request_id,
            "cause_message_id": response_request.cause_message_id,
        }
        message = self.backend.message_repository.create(
            conversation_id=response_request.conversation_id,
            role="agent",
            content_markdown=text,
            status="complete",
            user_id=user.id,
            content_structured_json=structured,
        )
        completed = self.backend.agent_response_request_repository.complete(
            response_request.id,
            response_message_id=message.id,
        )
        if completed.target_user_id is not None:
            self._cancel_pending_raise_hands_for_agent(
                conversation_id=completed.conversation_id,
                target_user_id=completed.target_user_id,
                except_request_id=completed.id,
                reason="agent_hand_unraised",
            )
        self.backend.conversation_repository.touch(response_request.conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_message_submitted",
                "conversation_id": response_request.conversation_id,
                "node_id": conversation.tree_node_id,
                "message_id": message.id,
                "response_request_id": response_request.id,
            },
        )
        self.broadcast_event(
            "agent.response_completed",
            {
                "conversation_id": response_request.conversation_id,
                "node_id": conversation.tree_node_id,
                "response_request": self._serialize_agent_response_request(completed),
                "message": serialize_message(message),
            },
        )
        self._emit_agent_response_progress(
            response_request=completed,
            conversation=conversation,
            user=user,
            phase="idle",
            event_type="agent.response.completed",
        )
        self._notify_agent_chat_message(
            conversation_id=response_request.conversation_id,
            message=message,
            reason="agent_message_submitted",
            cause_request_id=response_request.id,
        )
        return {
            "response_request": self._serialize_agent_response_request(completed),
            "message": serialize_message(message),
        }

    def _agent_response_status(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_agent_registration(client_id)
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent" or user.disabled:
            raise PermissionError("Only registered agent accounts can update agent response status.")
        response_request = self._require_agent_response_request(params)
        if response_request.target_user_id is not None and response_request.target_user_id != user.id:
            raise PermissionError("This response request belongs to a different agent.")
        if response_request.status not in {"accepted", "completed"}:
            raise PermissionError(f"Response request {response_request.id} is not accepted.")
        if not _response_request_is_conversation_summary(response_request):
            self._require_session_can_access_conversation(client_id, response_request.conversation_id)
        conversation = self.backend.conversation_service.get_conversation(response_request.conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {response_request.conversation_id} was not found")
        phase = _normalize_agent_response_progress_phase(params.get("phase"))
        payload = self._emit_agent_response_progress(
            response_request=response_request,
            conversation=conversation,
            user=user,
            phase=phase,
            event_type=_optional_str(params.get("event_type")) or "",
            tool_name=_optional_str(params.get("tool_name")) or "",
        )
        return payload

    def _agent_response_thinking(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_agent_registration(client_id)
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent" or user.disabled:
            raise PermissionError("Only registered agent accounts can submit agent thinking feedback.")
        response_request = self._require_agent_response_request(params)
        if response_request.target_user_id is not None and response_request.target_user_id != user.id:
            raise PermissionError("This response request belongs to a different agent.")
        if response_request.status not in {"accepted", "completed"}:
            raise PermissionError(f"Response request {response_request.id} is not accepted.")
        self._require_session_can_access_conversation(client_id, response_request.conversation_id)
        conversation = self.backend.conversation_service.get_conversation(response_request.conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {response_request.conversation_id} was not found")
        text = str(params.get("text") if "text" in params else params.get("delta") or "")
        if not text.strip():
            return {"message": None}
        replace = _optional_bool(params.get("replace")) if "replace" in params else "text" in params
        existing = self._find_agent_response_thinking_message(response_request)
        previous = existing.content_markdown if existing is not None and not replace else ""
        content = f"{previous}{text}" if previous else text
        content = content.strip()
        structured_json = {
            "kind": "thinking_feedback",
            "tool_name": "thinking",
            "response_request_id": response_request.id,
            "request_kind": response_request.request_kind,
            "cause_request_id": response_request.cause_request_id,
            "cause_message_id": response_request.cause_message_id,
            "requested_by_client_id": response_request.requested_by_client_id,
            "agent_user_id": user.id,
            "agent_login_name": user.login_name,
            "agent_display_name": user.display_name or user.login_name,
        }
        if existing is None:
            message = self.backend.message_repository.create(
                conversation_id=response_request.conversation_id,
                role="tool",
                content_markdown=content,
                status="complete",
                user_id=user.id,
                content_structured_json=structured_json,
            )
        else:
            message = self.backend.message_repository.update_content(existing.id, content, status="complete")
            message = self.backend.message_repository.update_structured_json(message.id, structured_json)
        self.backend.conversation_repository.touch(response_request.conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "thinking_feedback",
                "conversation_id": response_request.conversation_id,
                "node_id": conversation.tree_node_id,
                "response_request_id": response_request.id,
                "message_id": message.id,
                "message": serialize_message(message),
            },
        )
        return {"message": serialize_message(message)}

    def _find_agent_response_thinking_message(self, response_request: AgentResponseRequest) -> Message | None:
        for message in reversed(self.backend.message_repository.list_by_conversation(response_request.conversation_id)):
            if message.role != "tool":
                continue
            structured = dict(message.content_structured_json or {})
            if structured.get("kind") != "thinking_feedback":
                continue
            if str(structured.get("response_request_id") or "") == response_request.id:
                return message
        return None

    def _agent_response_tool(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        self._require_agent_registration(client_id)
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent" or user.disabled:
            raise PermissionError("Only registered agent accounts can submit agent tool trace feedback.")
        response_request = self._require_agent_response_request(params)
        if response_request.target_user_id is not None and response_request.target_user_id != user.id:
            raise PermissionError("This response request belongs to a different agent.")
        if response_request.status not in {"accepted", "completed"}:
            raise PermissionError(f"Response request {response_request.id} is not accepted.")
        self._require_session_can_access_conversation(client_id, response_request.conversation_id)
        conversation = self.backend.conversation_service.get_conversation(response_request.conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {response_request.conversation_id} was not found")
        event_type = _normalize_agent_response_tool_event_type(params.get("event_type"))
        tool_name = _optional_str(params.get("tool_name")) or "tool"
        arguments = dict(params.get("arguments")) if isinstance(params.get("arguments"), dict) else {}
        result_payload = params.get("result")
        if isinstance(result_payload, (dict, list)):
            result = json.dumps(result_payload, ensure_ascii=False, indent=2, sort_keys=True)
        else:
            result = str(result_payload or "")
        content = _optional_str(params.get("content")) or _format_agent_response_tool_trace_content(
            event_type=event_type,
            tool_name=tool_name,
            arguments=arguments,
            result=result,
        )
        if not content.strip():
            return {"message": None}
        existing = self._find_agent_response_tool_trace_message(response_request)
        previous = existing.content_markdown if existing is not None else ""
        content = f"{previous}\n\n{content}".strip() if previous else content.strip()
        structured_json = {
            "kind": "agent_response_tool_trace",
            "tool_name": tool_name,
            "event_type": event_type,
            "response_request_id": response_request.id,
            "request_kind": response_request.request_kind,
            "cause_request_id": response_request.cause_request_id,
            "cause_message_id": response_request.cause_message_id,
            "requested_by_client_id": response_request.requested_by_client_id,
            "agent_user_id": user.id,
            "agent_login_name": user.login_name,
            "agent_display_name": user.display_name or user.login_name,
        }
        if arguments:
            structured_json["arguments"] = arguments
        if result:
            structured_json["result"] = result
        if existing is None:
            message = self.backend.message_repository.create(
                conversation_id=response_request.conversation_id,
                role="tool",
                content_markdown=content,
                status="complete",
                user_id=user.id,
                content_structured_json=structured_json,
            )
        else:
            message = self.backend.message_repository.update_content(existing.id, content, status="complete")
            message = self.backend.message_repository.update_structured_json(message.id, structured_json)
        self.backend.conversation_repository.touch(response_request.conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_response_tool",
                "conversation_id": response_request.conversation_id,
                "node_id": conversation.tree_node_id,
                "response_request_id": response_request.id,
                "tool_name": tool_name,
                "event_type": event_type,
                "message_id": message.id,
                "message": serialize_message(message),
            },
        )
        return {"message": serialize_message(message)}

    def _find_agent_response_tool_trace_message(self, response_request: AgentResponseRequest) -> Message | None:
        for message in reversed(self.backend.message_repository.list_by_conversation(response_request.conversation_id)):
            if message.role != "tool":
                continue
            structured = dict(message.content_structured_json or {})
            if structured.get("kind") != "agent_response_tool_trace":
                continue
            if str(structured.get("response_request_id") or "") == response_request.id:
                return message
        return None

    def _emit_agent_response_progress(
        self,
        *,
        response_request: AgentResponseRequest,
        conversation: object,
        user: User,
        phase: str,
        event_type: str = "",
        tool_name: str = "",
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "conversation_id": response_request.conversation_id,
            "node_id": getattr(conversation, "tree_node_id", None),
            "response_request_id": response_request.id,
            "agent_user_id": user.id,
            "agent_login_name": user.login_name,
            "agent_display_name": user.display_name or user.login_name,
            "phase": _normalize_agent_response_progress_phase(phase),
        }
        if event_type:
            payload["last_event_type"] = event_type
        if tool_name:
            payload["tool_name"] = tool_name

        if _response_request_is_private_agent_command(response_request):
            delivered_to: set[str] = set()
            if response_request.requested_by_client_id:
                self.send_event(response_request.requested_by_client_id, "chat.progress", payload)
                delivered_to.add(response_request.requested_by_client_id)
            if response_request.requested_by_user_id is not None:
                for target_client_id in self._client_ids_for_user(response_request.requested_by_user_id):
                    if target_client_id in delivered_to:
                        continue
                    self.send_event(target_client_id, "chat.progress", payload)
                    delivered_to.add(target_client_id)
            return payload

        self.broadcast_event("chat.progress", payload, persist=False)
        return payload

    def _agent_address(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        registration = self._require_agent_registration(client_id)
        session = self._require_client_session(client_id)
        user = self._refresh_session_user(session)
        if user is None or user.role != "agent" or user.disabled:
            raise PermissionError("Only registered agent accounts can use agent.address.")
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_access_conversation(client_id, conversation_id)
        if not self._agent_can_hear_conversation(registration, conversation_id):
            raise PermissionError("Agent is not present in this conversation.")
        target_conversation = _optional_str(params.get("target_conversation")) or ""
        target_agent = _optional_str(params.get("target_agent")) or ""
        task_text = _optional_str(params.get("task")) or ""
        if not target_conversation.strip():
            raise ValueError("agent.address requires target_conversation.")
        if not target_agent.strip():
            raise ValueError("agent.address requires target_agent.")
        if not task_text.strip():
            raise ValueError("agent.address requires task.")
        delivery = self.backend.agent_address_service.address(
            source_conversation_id=conversation_id,
            target_conversation_ref=target_conversation,
            target_agent_ref=target_agent,
            task_text=task_text,
            caller_agent_name=user.display_name or user.login_name,
            caller_agent_id=0,
            caller_user_id=user.id,
        )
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
        address_all_result = (
            self._dispatch_and_collect_address_all_responses(
                requested_by_client_id=client_id,
                delivery=delivery,
                timeout_seconds=_address_all_timeout_seconds(params.get("timeout_seconds")),
                stop_requested=None,
            )
            if delivery.target_agent_name == ADDRESS_ALL_TARGET
            else {}
        )
        result_text = self._format_agent_address_result(
            delivery=delivery,
            address_all_result=address_all_result,
        )
        return {
            "result": result_text,
            "delivery": serialize_dataclass(delivery),
            "address_all_result": address_all_result,
        }

    def _require_agent_registration(self, client_id: str) -> AgentRegistration:
        with self._agent_registrations_lock:
            registration = self._agent_registrations.get(client_id)
        if registration is None:
            raise PermissionError("Agent connector is not registered.")
        return registration

    def _require_agent_connector_registration(self, client_id: str) -> AgentConnectorRegistration:
        with self._agent_connectors_lock:
            registration = self._agent_connectors.get(client_id)
        if registration is None:
            raise PermissionError("Agent connector is not registered.")
        return registration

    def _list_agent_registrations(self) -> list[AgentRegistration]:
        with self._agent_registrations_lock:
            self._prune_stale_agent_registrations_locked()
            return list(self._agent_registrations.values())

    def _prune_stale_agent_registrations_locked(self) -> None:
        now = datetime.now(tz=UTC)
        stale_client_ids = [
            client_id
            for client_id, registration in self._agent_registrations.items()
            if self._agent_registration_is_stale(registration, now=now)
        ]
        for client_id in stale_client_ids:
            self._agent_registrations.pop(client_id, None)

    def _agent_registration_is_stale(self, registration: AgentRegistration, *, now: datetime) -> bool:
        last_heartbeat_at = _parse_utc_timestamp(registration.last_heartbeat_at or registration.registered_at)
        if last_heartbeat_at is None:
            return False
        age_seconds = (now - last_heartbeat_at).total_seconds()
        return age_seconds > self._agent_registration_timeout_seconds

    def _list_agent_registrations_for_snapshot(self, conversation_id: int) -> list[AgentRegistration]:
        registrations: list[AgentRegistration] = []
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return []
        memberships = self.backend.agent_conversation_membership_repository.list_by_node(
            conversation.tree_node_id,
            can_hear_only=True,
        )
        for registration in self._list_agent_registrations():
            if not self._agent_registration_can_access_conversation(registration, conversation_id):
                continue
            if registration.user_id is None or registration.user_id not in memberships:
                continue
            membership = memberships[registration.user_id]
            registrations.append(
                replace(
                    registration,
                    can_speak=membership.can_speak,
                    squelch=membership.squelch,
                )
            )
        return sorted(
            registrations,
            key=lambda registration: (
                registration.display_name.casefold(),
                registration.login_name.casefold(),
                registration.client_id,
            ),
        )

    def _agent_restored_conversation_memberships(self, registration: AgentRegistration) -> list[dict[str, object]]:
        if registration.user_id is None:
            return []
        memberships = self.backend.agent_conversation_membership_repository.list_for_user(
            registration.user_id,
            can_hear_only=True,
        )
        if not memberships:
            return []
        subscriptions = self.backend.conversation_subscription_repository.list_for_user(
            registration.user_id,
            node_ids=set(memberships),
        )
        restored: list[dict[str, object]] = []
        for node_id, membership in sorted(memberships.items()):
            conversation = self.backend.conversation_repository.get_by_tree_node_id(node_id)
            if conversation is None or conversation.archived:
                continue
            if not self._agent_registration_can_access_conversation(registration, conversation.id):
                continue
            payload = serialize_dataclass(membership)
            payload["conversation_id"] = conversation.id
            payload["subscription"] = self._serialize_subscription(subscriptions.get(node_id))
            restored.append(payload)
        return restored

    def _send_agent_subscription_replay(
        self,
        registration: AgentRegistration,
        restored_memberships: list[dict[str, object]],
    ) -> None:
        if registration.user_id is None:
            return
        for membership in restored_memberships:
            subscription = membership.get("subscription")
            if not isinstance(subscription, dict) or not bool(subscription.get("has_updates")):
                continue
            conversation_id = _optional_int(membership.get("conversation_id"))
            if conversation_id is None:
                continue
            conversation = self.backend.conversation_repository.get(conversation_id)
            if conversation is None:
                continue
            latest_message = self._latest_replayable_message(conversation_id)
            if latest_message is None:
                continue
            speaking_context = self._agent_speaking_context_payload(registration, conversation_id)
            self.send_event(
                registration.client_id,
                "chat.message",
                {
                    "conversation_id": conversation_id,
                    "node_id": conversation.tree_node_id,
                    "message": serialize_message(latest_message),
                    "reason": "subscription_replay",
                    "subscription_update_available": True,
                    "subscription": subscription,
                    "agent_speaking": speaking_context,
                    "agent_instruction": speaking_context["instruction"],
                },
            )

    def _latest_replayable_message(self, conversation_id: int) -> Message | None:
        for message in reversed(self.backend.message_repository.list_by_conversation(conversation_id)):
            role = str(message.role or "").strip().lower()
            if role in {"system", "tool", "developer"}:
                continue
            if str(message.status or "").strip().lower() != "complete":
                continue
            if not str(message.content_markdown or "").strip():
                continue
            return message
        return None

    def _require_session_can_access_conversation(self, client_id: str, conversation_id: int) -> None:
        session = self._require_client_session(client_id)
        if not self._session_can_access_conversation(session, conversation_id):
            raise PermissionError(f"Current session cannot access conversation {conversation_id}.")

    def _require_session_can_moderate_conversation(self, client_id: str, conversation_id: int) -> None:
        session = self._require_client_session(client_id)
        if not self._session_can_moderate_conversation(session, conversation_id):
            raise PermissionError(f"Current session cannot moderate conversation {conversation_id}.")

    def _agent_can_speak_in_conversation(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> bool:
        if registration.user_id is None:
            return False
        node_id = self._node_id_for_conversation(conversation_id)
        if node_id is None:
            return False
        return self.backend.agent_conversation_membership_repository.can_speak(
            node_id=node_id,
            user_id=registration.user_id,
        )

    def _agent_squelch_for_conversation(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> float:
        if registration.user_id is None:
            return DEFAULT_AGENT_SQUELCH
        node_id = self._node_id_for_conversation(conversation_id)
        if node_id is None:
            return DEFAULT_AGENT_SQUELCH
        return self.backend.agent_conversation_membership_repository.get_squelch(
            node_id=node_id,
            user_id=registration.user_id,
            default=DEFAULT_AGENT_SQUELCH,
        )

    def _agent_can_hear_conversation(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> bool:
        if registration.user_id is None:
            return False
        node_id = self._node_id_for_conversation(conversation_id)
        if node_id is None:
            return False
        return self.backend.agent_conversation_membership_repository.can_hear(
            node_id=node_id,
            user_id=registration.user_id,
        )

    def _agent_is_subscribed_to_conversation(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> bool:
        if registration.user_id is None:
            return False
        node_id = self._node_id_for_conversation(conversation_id)
        if node_id is None:
            return False
        subscription = self.backend.conversation_subscription_repository.get(
            node_id=node_id,
            user_id=registration.user_id,
        )
        return subscription is not None and subscription.subscribed

    def _agent_can_receive_chat_message(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> bool:
        return self._agent_can_hear_conversation(
            registration,
            conversation_id,
        ) or self._agent_is_subscribed_to_conversation(
            registration,
            conversation_id,
        )

    def _agent_speaking_context_payload(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> dict[str, object]:
        can_speak = self._agent_can_speak_in_conversation(registration, conversation_id)
        squelch = self._agent_squelch_for_conversation(registration, conversation_id)
        return {
            "can_speak": can_speak,
            "squelch": squelch,
            "instruction": _agent_squelch_instruction(squelch=squelch),
        }

    def _agent_registration_can_access_conversation(
        self,
        registration: AgentRegistration,
        conversation_id: int,
    ) -> bool:
        return self._session_can_access_conversation(
            self._get_client_session(registration.client_id),
            conversation_id,
        )

    def _node_id_for_conversation(self, conversation_id: int) -> int | None:
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            return None
        return int(conversation.tree_node_id)

    def _resolve_available_agent_for_invite(
        self,
        target: str,
        conversation_id: int,
    ) -> tuple[AgentRegistration, User]:
        normalized = _normalize_agent_invite_target(target)
        if not normalized:
            raise ValueError("Usage: !invite <botname>")
        registrations = [
            registration
            for registration in self._list_agent_registrations()
            if registration.user_id is not None
        ]
        login_matches = [
            registration
            for registration in registrations
            if normalize_login_name(registration.login_name) == normalized
        ]
        display_matches = [
            registration
            for registration in registrations
            if normalize_login_name(registration.display_name) == normalized
        ]
        matches = login_matches or display_matches
        if not matches:
            target_user = self.backend.user_repository.get_by_login_name(normalized)
            if target_user is None:
                display_users = [
                    user
                    for user in self.backend.user_repository.list_all()
                    if normalize_login_name(user.display_name) == normalized
                ]
                agent_display_users = [user for user in display_users if user.role == "agent"]
                if len(agent_display_users) > 1:
                    raise ValueError(f"Bot name {target!r} is ambiguous; invite by login name.")
                target_user = agent_display_users[0] if agent_display_users else None
            if target_user is None:
                raise LookupError(f"Bot {target!r} was not found.")
            if target_user.disabled or target_user.role != "agent":
                raise PermissionError(f"Bot {target!r} is not an enabled bot account.")
            raise LookupError(f"Bot {target!r} is not available.")
        users_by_id: dict[int, User] = {}
        for registration in matches:
            if registration.user_id is None:
                continue
            user = self.backend.user_repository.get(registration.user_id)
            if user is not None:
                users_by_id[user.id] = user
        if len(users_by_id) > 1:
            raise ValueError(f"Bot name {target!r} is ambiguous; invite by login name.")
        if not users_by_id:
            raise LookupError(f"Bot {target!r} was not found.")
        target_user = next(iter(users_by_id.values()))
        if target_user.disabled or target_user.role != "agent":
            raise PermissionError(f"Bot {target!r} is not an enabled bot account.")
        sorted_matches = sorted(
            matches,
            key=lambda item: (
                item.display_name.casefold(),
                item.login_name.casefold(),
                item.client_id,
            ),
        )
        text_capable = [
            registration
            for registration in sorted_matches
            if "text" in {mode.casefold() for mode in registration.supported_response_modes}
        ]
        if not text_capable:
            registration = sorted_matches[0]
            raise PermissionError(f"Bot {registration.display_name or registration.login_name} does not support text responses.")
        for registration in text_capable:
            if self._agent_registration_can_access_conversation(registration, conversation_id):
                return registration, target_user
        registration = text_capable[0]
        raise PermissionError(f"Bot {registration.display_name or registration.login_name} cannot access this conversation.")

    def _resolve_present_agent_for_remove(self, target: str, conversation_node_id: int) -> User:
        normalized = _normalize_agent_invite_target(target)
        if not normalized:
            raise ValueError("Usage: !remove <botname>")
        memberships = self.backend.agent_conversation_membership_repository.list_by_node(
            conversation_node_id,
            can_hear_only=True,
        )
        member_users_by_id = {
            user.id: user
            for user_id in sorted(memberships)
            for user in [self.backend.user_repository.get(user_id)]
            if user is not None and user.role == "agent"
        }
        registrations_by_user_id: dict[int, list[AgentRegistration]] = {}
        for registration in self._list_agent_registrations():
            if registration.user_id is None or registration.user_id not in member_users_by_id:
                continue
            registrations_by_user_id.setdefault(registration.user_id, []).append(registration)
        login_matches = [
            user
            for user in member_users_by_id.values()
            if normalize_login_name(user.login_name) == normalized
            or any(
                normalize_login_name(registration.login_name) == normalized
                for registration in registrations_by_user_id.get(user.id, [])
            )
        ]
        display_matches = [
            user
            for user in member_users_by_id.values()
            if normalize_login_name(user.display_name) == normalized
            or any(
                normalize_login_name(registration.display_name) == normalized
                for registration in registrations_by_user_id.get(user.id, [])
            )
        ]
        matches_by_id = {user.id: user for user in (login_matches or display_matches)}
        if len(matches_by_id) > 1:
            raise ValueError(f"Bot name {target!r} is ambiguous; remove by login name.")
        if matches_by_id:
            return next(iter(matches_by_id.values()))

        target_user = self.backend.user_repository.get_by_login_name(normalized)
        if target_user is None:
            display_users = [
                user
                for user in self.backend.user_repository.list_all()
                if normalize_login_name(user.display_name) == normalized and user.role == "agent"
            ]
            if len(display_users) > 1:
                raise ValueError(f"Bot name {target!r} is ambiguous; remove by login name.")
            target_user = display_users[0] if display_users else None
        if target_user is None:
            raise LookupError(f"Bot {target!r} was not found.")
        if target_user.role != "agent":
            raise PermissionError(f"Bot {target!r} is not a bot account.")
        raise LookupError(f"Bot {target!r} is not in this chat.")

    def _resolve_present_agent_for_private_message(
        self,
        target: str,
        conversation_id: int,
    ) -> tuple[AgentRegistration, User] | None:
        normalized = _normalize_private_message_target(target)
        if not normalized:
            raise ValueError("Usage: !@<name> <message>")
        registrations = [
            registration
            for registration in self._list_agent_registrations()
            if registration.user_id is not None
        ]
        login_matches = [
            registration
            for registration in registrations
            if normalize_login_name(registration.login_name) == normalized
        ]
        display_matches = [
            registration
            for registration in registrations
            if normalize_login_name(registration.display_name) == normalized
        ]
        matches = login_matches or display_matches
        if not matches:
            return None
        users_by_id: dict[int, User] = {}
        for registration in matches:
            if registration.user_id is None:
                continue
            user = self.backend.user_repository.get(registration.user_id)
            if user is not None:
                users_by_id[user.id] = user
        if len(users_by_id) > 1:
            raise ValueError(f"Name {target!r} is ambiguous; use login name.")
        if not users_by_id:
            return None
        target_user = next(iter(users_by_id.values()))
        if target_user.disabled or target_user.role != "agent":
            return None
        sorted_matches = sorted(
            matches,
            key=lambda item: (
                item.display_name.casefold(),
                item.login_name.casefold(),
                item.client_id,
            ),
        )
        text_capable = [
            registration
            for registration in sorted_matches
            if "text" in {mode.casefold() for mode in registration.supported_response_modes}
        ]
        if not text_capable:
            registration = sorted_matches[0]
            raise PermissionError(f"{registration.display_name or registration.login_name} does not support text responses.")
        for registration in text_capable:
            if not self._agent_registration_can_access_conversation(registration, conversation_id):
                continue
            if self._agent_can_hear_conversation(registration, conversation_id):
                return registration, target_user
        raise LookupError(f"{target!r} is not in this chat.")

    def _resolve_present_chat_member_for_private_message(self, target: str, conversation_id: int) -> User:
        normalized = _normalize_private_message_target(target)
        if not normalized:
            raise ValueError("Usage: !@<name> <message>")
        conversation = self.backend.conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        subscribed_user_ids = set(
            self.backend.conversation_subscription_repository.list_by_node(int(conversation.tree_node_id)).keys()
        )
        if not subscribed_user_ids:
            raise LookupError(f"{target!r} is not in this chat.")
        users = [
            user
            for user_id in sorted(subscribed_user_ids)
            for user in [self.backend.user_repository.get(user_id)]
            if user is not None and not user.disabled
        ]
        login_matches = [user for user in users if normalize_login_name(user.login_name) == normalized]
        display_matches = [user for user in users if normalize_login_name(user.display_name) == normalized]
        matches = login_matches or display_matches
        if not matches:
            raise LookupError(f"{target!r} is not in this chat.")
        user_ids = {user.id for user in matches}
        if len(user_ids) > 1:
            raise ValueError(f"Name {target!r} is ambiguous; use login name.")
        target_user = matches[0]
        if not self._client_ids_for_user(target_user.id):
            raise LookupError(f"{target!r} is not connected.")
        return target_user

    def _client_ids_for_user(self, user_id: int) -> list[str]:
        client_ids: list[str] = []
        with self._client_sessions_lock:
            sessions = list(self._client_sessions.values())
        for session in sessions:
            user = self._refresh_session_user(session)
            if user is not None and user.id == int(user_id):
                client_ids.append(session.client_id)
        return client_ids

    def _resolve_agent_user(self, params: dict[str, object], *, required: bool) -> User | None:
        target_user: User | None = None
        target_user_id = _optional_int(params.get("target_user_id"))
        if target_user_id is not None:
            target_user = self.backend.user_repository.get(target_user_id)
            if target_user is None:
                raise LookupError(f"Agent user {target_user_id} was not found")
        target_login_name = _optional_str(params.get("target_login_name"))
        if target_user is None and target_login_name:
            target_user = self.backend.user_repository.get_by_login_name(target_login_name)
            if target_user is None:
                raise LookupError(f"Agent user {target_login_name!r} was not found")
        if target_user is None:
            if required:
                raise ValueError("Agent response request requires target_user_id or target_login_name.")
            return None
        if target_user.disabled or target_user.role != "agent":
            raise PermissionError("Agent response request target must be an enabled role=agent user.")
        return target_user

    def _require_agent_response_request(self, params: dict[str, object]) -> AgentResponseRequest:
        request_id = _optional_str(params.get("response_request_id")) or _optional_str(params.get("request_id"))
        if not request_id:
            raise ValueError("Agent response request id is required.")
        response_request = self.backend.agent_response_request_repository.get(request_id)
        if response_request is None:
            raise LookupError(f"Agent response request {request_id} was not found")
        return response_request

    def _accept_pending_raise_hands_for_agent(
        self,
        *,
        conversation_id: int,
        target_user_id: int,
    ) -> list[AgentResponseRequest]:
        accepted_requests: list[AgentResponseRequest] = []
        pending_requests = [
            response_request
            for response_request in self.backend.agent_response_request_repository.list_by_conversation(
                conversation_id,
                statuses={"pending"},
                limit=100,
            )
            if response_request.request_kind == "raise_hand" and response_request.target_user_id == target_user_id
        ]
        if not pending_requests:
            return []
        response_request = pending_requests[0]
        accepted = self.backend.agent_response_request_repository.accept(response_request.id)
        self._cancel_pending_raise_hands_for_agent(
            conversation_id,
            target_user_id=target_user_id,
            except_request_id=accepted.id,
            reason="agent_hand_unraised",
        )
        self._send_agent_response_request(accepted)
        self._broadcast_agent_response_request_update(
            accepted,
            reason="agent_response_request_accepted",
        )
        accepted_requests.append(accepted)
        return accepted_requests

    def _cancel_pending_raise_hands_for_agent(
        self,
        conversation_id: int,
        *,
        target_user_id: int,
        except_request_id: str | None = None,
        reason: str,
    ) -> list[AgentResponseRequest]:
        cancelled = self.backend.agent_response_request_repository.cancel_pending_raise_hands_for_agent(
            conversation_id=conversation_id,
            target_user_id=target_user_id,
            except_request_id=except_request_id,
        )
        for response_request in cancelled:
            self._broadcast_agent_response_request_update(response_request, reason=reason)
        return cancelled

    def _create_agent_response_request(
        self,
        *,
        conversation_id: int,
        target_user: User | None,
        request_kind: str,
        status: str,
        cause_request_id: str | None,
        cause_message_id: int | None,
        requested_by_client_id: str | None,
        reason: str,
        host_payload_json: dict[str, object],
        request_id: str | None,
    ) -> AgentResponseRequest:
        return self.backend.agent_response_request_repository.create(
            request_id=request_id or f"agentreq_{uuid.uuid4().hex}",
            conversation_id=conversation_id,
            target_user_id=target_user.id if target_user is not None else None,
            target_login_name=target_user.login_name if target_user is not None else "",
            target_display_name=target_user.display_name if target_user is not None else "",
            request_kind=request_kind,
            status=status,
            cause_request_id=cause_request_id,
            cause_message_id=cause_message_id,
            requested_by_user_id=self.backend.settings_service.get_current_user_id(),
            requested_by_client_id=requested_by_client_id,
            reason=reason,
            host_payload_json=host_payload_json,
        )

    def _serialize_agent_response_request(
        self,
        response_request: AgentResponseRequest,
        *,
        include_host_payload: bool = False,
    ) -> dict[str, object]:
        payload = serialize_agent_response_request(response_request, include_host_payload=include_host_payload)
        cause_user_id = self._agent_response_request_cause_user_id(response_request)
        requesting_user_id = cause_user_id if cause_user_id is not None else response_request.requested_by_user_id
        payload["requesting_user_id"] = requesting_user_id
        payload["cause_user_id"] = cause_user_id
        return payload

    def _agent_response_request_cause_user_id(self, response_request: AgentResponseRequest) -> int | None:
        if response_request.cause_message_id is None:
            return None
        message = self.backend.message_repository.get(response_request.cause_message_id)
        if message is None:
            return None
        return _optional_int(getattr(message, "user_id", None))

    def _broadcast_agent_response_request_update(
        self,
        response_request: AgentResponseRequest,
        *,
        reason: str,
    ) -> None:
        conversation = self.backend.conversation_service.get_conversation(response_request.conversation_id)
        payload = {
            "conversation_id": response_request.conversation_id,
            "node_id": conversation.tree_node_id if conversation is not None else None,
            "response_request": self._serialize_agent_response_request(response_request),
        }
        self.broadcast_event("agent.response_request.updated", payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": reason,
                "conversation_id": response_request.conversation_id,
                "node_id": conversation.tree_node_id if conversation is not None else None,
                "response_request_id": response_request.id,
                "target_user_id": response_request.target_user_id,
            },
        )

    def _send_agent_response_request(self, request: AgentResponseRequest) -> list[str]:
        conversation = self.backend.conversation_service.get_conversation(request.conversation_id)
        if conversation is None:
            return []
        is_summary_request = _response_request_is_conversation_summary(request)
        payload = {
            "conversation_id": request.conversation_id,
            "node_id": conversation.tree_node_id,
            "response_request": self._serialize_agent_response_request(request, include_host_payload=True),
        }
        sent_client_ids: list[str] = []
        for registration in self._list_agent_registrations():
            if request.target_user_id is not None and registration.user_id != request.target_user_id:
                continue
            if (
                request.target_user_id is None
                and request.target_login_name
                and registration.login_name != request.target_login_name
            ):
                continue
            if not is_summary_request and not self._agent_registration_can_access_conversation(registration, request.conversation_id):
                continue
            speaking_context = (
                {
                    "can_speak": True,
                    "squelch": 0.0,
                    "instruction": "Hidden conversation-summary request; return only the summary text.",
                }
                if is_summary_request
                else self._agent_speaking_context_payload(registration, request.conversation_id)
            )
            agent_payload = {
                **payload,
                "agent_speaking": speaking_context,
                "agent_instruction": speaking_context["instruction"],
                "conversation_contexts": self._conversation_context_metadata_payload(request.conversation_id),
                "backend_tools": []
                if is_summary_request
                else self._backend_tools_payload_for_role_agent(
                    registration,
                    request.conversation_id,
                    latest_user_text=str(request.reason or ""),
                    include_agent_address=not self._response_request_is_agent_address_reply(request),
                ),
            }
            self.send_event(registration.client_id, "agent.response_requested", agent_payload)
            sent_client_ids.append(registration.client_id)
        return sent_client_ids

    def _response_request_is_agent_address_reply(self, request: AgentResponseRequest) -> bool:
        if str(request.id or "").startswith("agentaddr_"):
            return True
        if request.cause_message_id is None:
            return False
        message = self.backend.message_repository.get(request.cause_message_id)
        if message is None:
            return False
        structured = dict(message.content_structured_json or {})
        return str(structured.get("kind") or "").strip() in {"agent_address", "agent_address_all"}

    def _notify_agent_chat_message(
        self,
        *,
        conversation_id: int,
        message: Message,
        reason: str,
        cause_request_id: str | None = None,
    ) -> None:
        conversation = self.backend.conversation_repository.get(conversation_id)
        payload: dict[str, object] = {
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id if conversation is not None else None,
            "message": serialize_message(message),
            "reason": reason,
        }
        if cause_request_id:
            payload["cause_request_id"] = cause_request_id
        for registration in self._list_agent_registrations():
            if not self._agent_registration_can_access_conversation(registration, conversation_id):
                continue
            if not self._agent_can_receive_chat_message(registration, conversation_id):
                continue
            speaking_context = self._agent_speaking_context_payload(registration, conversation_id)
            agent_payload = {
                **payload,
                "agent_speaking": speaking_context,
                "agent_instruction": speaking_context["instruction"],
                "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
                "backend_tools": self._backend_tools_payload_for_role_agent(
                    registration,
                    conversation_id,
                    latest_user_text=message.content_markdown,
                ),
            }
            self.send_event(registration.client_id, "chat.message", agent_payload)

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
        matching_executors, rejected_executors = self._matching_executors_for_request(
            conversation_id=tool_request.conversation_id,
            tool_name=tool_request.tool_name,
            arguments=dict(tool_request.arguments_json or {}),
        )
        if not matching_executors and rejected_executors:
            error_text = self._format_remote_tool_rejection_error(
                conversation_id=tool_request.conversation_id,
                tool_name=tool_request.tool_name,
                rejected_executors=rejected_executors,
            )
            failed_request = self.backend.tool_request_service.mark_error(
                tool_request_id=tool_request.id,
                error_text=error_text,
            )
            tool_request = failed_request or self.backend.tool_request_service.get_request(tool_request.id) or tool_request
            self._broadcast_tool_state("tool.failed", tool_request, {"requested_by_client_id": client_id})
            return {"tool_request": serialize_tool_request(tool_request)}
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
        # Normal chat messages are append-only. Connector agents participate through
        # conversation membership/subscription events instead of the old built-in
        # active-agent streaming path.
        return self._chat_append_message(client_id, params)

    def _chat_append_message(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        text = _require_str(params, "text")
        if _parse_help_command(text):
            return self._chat_help(client_id, conversation_id)
        private_target = _parse_private_message_command(text)
        if private_target is not None:
            target, private_text = private_target
            return self._chat_private_message(client_id, conversation_id, target, private_text)
        invite_target = _parse_invite_command(text)
        if invite_target is not None:
            return self._chat_invite_agent(client_id, conversation_id, invite_target)
        remove_target = _parse_remove_command(text)
        if remove_target is not None:
            return self._chat_remove_agent(client_id, conversation_id, remove_target)
        titled_conversation = self._auto_title_from_first_user_message(conversation_id, text)
        identity = self._resolve_current_identity(params)
        user_message = self.backend.chat_session_service.append_user_message(
            conversation_id,
            text,
            human_name=getattr(identity, "display_name", None) if identity is not None else None,
            identity_id=getattr(identity, "id", None) if identity is not None else None,
        )
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "message_appended",
                "conversation_id": conversation_id,
                "node_id": titled_conversation.tree_node_id,
                "user_message_id": user_message.id,
            },
        )
        self._notify_agent_chat_message(
            conversation_id=conversation_id,
            message=user_message,
            reason="message_appended",
        )
        return {
            "conversation_id": conversation_id,
            "user_message_id": user_message.id,
            "user_message": serialize_message(user_message),
        }

    def _chat_help(self, client_id: str, conversation_id: int) -> dict[str, object]:
        self._require_session_can_access_conversation(client_id, conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        return {
            "command": "help",
            "conversation_id": conversation_id,
            "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
            "commands": [dict(item) for item in BACKEND_CHAT_COMMANDS],
            "local_commands": [dict(item) for item in CLIENT_LOCAL_CHAT_COMMANDS],
            "message": _chat_command_help_message(),
        }

    def _chat_clear_history(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        self._require_session_can_moderate_conversation(client_id, conversation_id)
        result = self.backend.conversation_service.clear_chat_history(conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        node_id = conversation.tree_node_id if conversation is not None else None
        payload: dict[str, object] = {
            "reason": "chat_history_cleared",
            "conversation_id": conversation_id,
            **result,
        }
        if node_id is not None:
            payload["node_id"] = node_id
        self.broadcast_event("conversation.changed", payload)
        return result

    def _chat_invite_agent(self, client_id: str, conversation_id: int, target: str) -> dict[str, object]:
        self._require_session_can_access_conversation(client_id, conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        registration, target_user = self._resolve_available_agent_for_invite(target, conversation_id)
        current_squelch = self.backend.agent_conversation_membership_repository.get_squelch(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            default=DEFAULT_AGENT_SQUELCH,
        )
        membership = self.backend.agent_conversation_membership_repository.set_membership(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            invited_by_user_id=self.backend.settings_service.get_current_user_id(),
            can_hear=True,
            can_speak=True,
            squelch=current_squelch,
            source="chat_invite",
        )
        subscription = self.backend.conversation_subscription_repository.set_subscribed(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            subscribed=True,
            current_event_id=self._change_event_repository.latest_id(),
        )
        payload = {
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id,
            "target_user_id": target_user.id,
            "can_hear": membership.can_hear,
            "can_speak": membership.can_speak,
            "squelch": membership.squelch,
            "room_instructions": membership.room_instructions,
            "source": membership.source,
            "agent_instruction": _agent_squelch_instruction(squelch=membership.squelch),
        }
        self.broadcast_event(
            "conversation.subscription.changed",
            {
                "reason": "agent_invited",
                "conversation_id": conversation_id,
                "node_id": conversation.tree_node_id,
                "affected_user_ids": [target_user.id],
                "subscribed": True,
                "subscription": self._serialize_subscription(subscription),
            },
        )
        self.broadcast_event("agent.conversation_membership.changed", payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_invited",
                **payload,
            },
        )
        return {
            "command": "invite",
            "conversation_id": conversation_id,
            "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
            "target_user_id": target_user.id,
            "agent": serialize_agent_registration(
                replace(
                    registration,
                    can_speak=membership.can_speak,
                    squelch=membership.squelch,
                )
            ),
            "membership": payload,
            "subscription": self._serialize_subscription(subscription),
            "message": f"Invited {registration.display_name or registration.login_name}.",
        }

    def _chat_remove_agent(self, client_id: str, conversation_id: int, target: str) -> dict[str, object]:
        self._require_session_can_moderate_conversation(client_id, conversation_id)
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        target_user = self._resolve_present_agent_for_remove(target, conversation.tree_node_id)
        current_squelch = self.backend.agent_conversation_membership_repository.get_squelch(
            node_id=conversation.tree_node_id,
            user_id=target_user.id,
            default=DEFAULT_AGENT_SQUELCH,
        )
        membership_payload, subscription, removed = self._remove_agent_conversation_membership(
            conversation_id=conversation_id,
            conversation_node_id=conversation.tree_node_id,
            target_user_id=target_user.id,
            squelch=current_squelch,
            reason="agent_removed",
        )
        display_name = target_user.display_name or target_user.login_name
        return {
            "command": "remove",
            "conversation_id": conversation_id,
            "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
            "target_user_id": target_user.id,
            "target_login_name": target_user.login_name,
            "target_display_name": display_name,
            "membership": membership_payload,
            "subscription": self._serialize_subscription(subscription),
            "subscribed": False,
            "removed": removed,
            "message": f"Removed {display_name}.",
        }

    def _chat_private_message(
        self,
        client_id: str,
        conversation_id: int,
        target: str,
        text: str,
    ) -> dict[str, object]:
        self._require_session_can_access_conversation(client_id, conversation_id)
        requester = self._require_current_user()
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")

        agent_target = self._resolve_present_agent_for_private_message(target, conversation_id)
        if agent_target is not None:
            registration, target_user = agent_target
            request = self._create_agent_response_request(
                conversation_id=conversation_id,
                target_user=target_user,
                request_kind="direct",
                status="accepted",
                cause_request_id=None,
                cause_message_id=None,
                requested_by_client_id=client_id,
                reason=text,
                host_payload_json={
                    "kind": "private_agent_command",
                    "target": target,
                    "text": text,
                    "no_conversation_context": True,
                    "requested_by": {
                        "user_id": requester.id,
                        "client_id": client_id,
                        "login_name": requester.login_name,
                        "display_name": requester.display_name,
                    },
                },
                request_id=None,
            )
            self._send_agent_response_request(request)
            outgoing_message = _private_chat_message_payload(
                conversation_id=conversation_id,
                role="user",
                text=text,
                participant_user=requester,
                target_user=target_user,
                direction="outbound",
                request_id=request.id,
            )
            return {
                "command": "private_agent_message",
                "conversation_id": conversation_id,
                "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
                "target_user_id": target_user.id,
                "target_login_name": target_user.login_name,
                "target_display_name": target_user.display_name or registration.display_name or registration.login_name,
                "response_request": self._serialize_agent_response_request(request),
                "message": outgoing_message,
                "status_message": f"Sent privately to {target_user.display_name or target_user.login_name}.",
            }

        target_user = self._resolve_present_chat_member_for_private_message(target, conversation_id)
        message_id_seed = f"private-user:{uuid.uuid4().hex}"
        outbound_message = _private_chat_message_payload(
            conversation_id=conversation_id,
            role="user",
            text=text,
            participant_user=requester,
            target_user=target_user,
            direction="outbound",
            request_id=message_id_seed,
        )
        inbound_message = _private_chat_message_payload(
            conversation_id=conversation_id,
            role="user",
            text=text,
            participant_user=requester,
            target_user=target_user,
            direction="inbound",
            request_id=message_id_seed,
        )
        event_payload = {
            "conversation_id": conversation_id,
            "node_id": conversation.tree_node_id,
            "private": True,
            "target_user_id": target_user.id,
            "sender_user_id": requester.id,
            "message": inbound_message,
        }
        for target_client_id in self._client_ids_for_user(target_user.id):
            self.send_event(target_client_id, "chat.private_message", event_payload)
        return {
            "command": "private_message",
            "conversation_id": conversation_id,
            "node_id": qualify_node_id(conversation.tree_node_id, authority=self.node_authority),
            "target_user_id": target_user.id,
            "target_login_name": target_user.login_name,
            "target_display_name": target_user.display_name,
            "message": outbound_message,
            "status_message": f"Sent privately to {target_user.display_name or target_user.login_name}.",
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
            "assistant_message": serialize_message(prepared.assistant_message),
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
            "assistant_message": serialize_message(prepared.assistant_message),
            "effective_config": serialize_effective_config(prepared.effective_config),
        }

    def _chat_generate_summary(self, client_id: str, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        conversation = self.backend.conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        configured_summary_agent_id = _optional_int(params.get("agent_id")) or conversation.summary_agent_id
        configured_summary_agent = (
            self.backend.agent_service.get_agent(configured_summary_agent_id)
            if configured_summary_agent_id is not None
            else self.backend.agent_service.get_agent_by_name(CONVERSATION_SUMMARY_AGENT_LOGIN_NAME)
        )
        if configured_summary_agent_id is not None and configured_summary_agent is None:
            raise LookupError(f"Summary agent {configured_summary_agent_id} was not found.")
        target_login_name = (
            configured_summary_agent.name
            if configured_summary_agent is not None and configured_summary_agent.name.strip()
            else CONVERSATION_SUMMARY_AGENT_LOGIN_NAME
        )
        summarizer_user = self.backend.user_repository.get_by_login_name(target_login_name)
        if summarizer_user is None and normalize_login_name(target_login_name) != CONVERSATION_SUMMARY_AGENT_LOGIN_NAME:
            summarizer_user = self.backend.user_repository.get_by_login_name(CONVERSATION_SUMMARY_AGENT_LOGIN_NAME)
        if summarizer_user is None or summarizer_user.disabled or summarizer_user.role != "agent":
            raise LookupError(
                f"Summary generation requires a connected role=agent login named "
                f"{target_login_name!r} or {CONVERSATION_SUMMARY_AGENT_LOGIN_NAME!r}."
            )
        using_configured_summary_agent = (
            configured_summary_agent is not None
            and normalize_login_name(summarizer_user.login_name) == normalize_login_name(target_login_name)
        )
        prepared = self.backend.chat_session_service.prepare_role_agent_conversation_summary(
            conversation_id,
            summarizer_login_name=summarizer_user.login_name,
            summarizer_display_name=summarizer_user.display_name or summarizer_user.login_name,
            base_instructions=configured_summary_agent.instruction_text if using_configured_summary_agent else "",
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

        request = self._create_agent_response_request(
            conversation_id=conversation_id,
            target_user=summarizer_user,
            request_kind="system",
            status="accepted",
            cause_request_id=None,
            cause_message_id=None,
            requested_by_client_id=client_id,
            reason=prepared.latest_user_text,
            host_payload_json={
                "kind": "conversation_summary",
                "summary_job_id": job_id,
                "through_message_id": prepared.through_message_id,
                "created_by_agent_id": configured_summary_agent.id if using_configured_summary_agent else None,
                "created_by_agent_name": (
                    configured_summary_agent.name if using_configured_summary_agent else prepared.summarizer_display_name
                ),
                "summarizer_login_name": prepared.summarizer_login_name,
                "summarizer_display_name": prepared.summarizer_display_name,
                "instructions": prepared.instructions,
                "latest_user_text": prepared.latest_user_text,
                "messages": prepared.request_messages,
            },
            request_id=f"summary_{job_id}",
        )
        sent_client_ids = self._send_agent_response_request(request)
        if not sent_client_ids:
            with self._summary_jobs_lock:
                if self._summary_jobs_by_conversation.get(conversation_id) == job_id:
                    self._summary_jobs_by_conversation.pop(conversation_id, None)
            self.backend.agent_response_request_repository.cancel(request.id)
            raise RuntimeError(
                f"Summary role-agent {summarizer_user.login_name!r} is not connected or cannot receive requests."
            )

        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "summary_started",
                "conversation_id": conversation_id,
                "node_id": prepared.conversation.tree_node_id,
                "summary_job_id": job_id,
                "response_request_id": request.id,
            },
        )
        worker = threading.Thread(
            target=self._watch_conversation_summary_agent_request,
            args=(job_id, request.id, prepared),
            daemon=True,
            name=f"workspace-summary-{job_id[:8]}",
        )
        worker.start()
        return {
            "status": "started",
            "summary_job_id": job_id,
            "response_request_id": request.id,
            "conversation_id": conversation_id,
            "through_message_id": prepared.through_message_id,
            "target_agent_login_name": summarizer_user.login_name,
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
                "summary": serialize_dataclass(summary),
            },
        )
        return {"summary": serialize_dataclass(summary)}

    def _chat_update_summary(self, params: dict[str, object]) -> dict[str, object]:
        conversation_id = _require_int(params, "conversation_id")
        summary_id = _require_int(params, "summary_id")
        summary_markdown = str(params.get("summary_markdown") or "")
        manual_append_markdown = str(params.get("manual_append_markdown") or "")
        summary = self.backend.chat_session_service.update_conversation_summary(
            conversation_id,
            summary_id=summary_id,
            summary_markdown=summary_markdown,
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
                "source": "manual_edit",
                "summary": serialize_dataclass(summary),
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
                    conversation_contexts=self._conversation_context_metadata_payload(conversation_id),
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
            raise LLMProviderError(
                self._format_remote_tool_rejection_error(
                    conversation_id=conversation_id,
                    tool_name=tool_name,
                    rejected_executors=rejected_executors,
                )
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

    @staticmethod
    def _format_remote_tool_rejection_error(
        *,
        conversation_id: int,
        tool_name: str,
        rejected_executors: list[str],
    ) -> str:
        rejection_text = "; ".join(rejected_executors[:3]).strip()
        if len(rejected_executors) > 3:
            rejection_text += f"; and {len(rejected_executors) - 3} more"
        detail = f" {rejection_text}" if rejection_text else ""
        return f"No connected executor can handle tool '{tool_name}' for conversation {conversation_id}.{detail}"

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
                        "Send a task into another conversation for a specific agent participant there, "
                        "or use target_agent='@all' to ask all eligible agents in that room to reply once. "
                        "Use this when the human asks you to tell another chat's agent to do something. "
                        "Provide the destination as the exact conversation title or workspace path from your "
                        "instructions, such as 'Thinking room', or as a numeric conversation id. "
                        "Do not copy placeholder path words unless those are the actual room names. "
                        "Always provide target_agent; use '@all' for thinking-room consultation. "
                        "Provide the target agent as an exact agent name when unique in that conversation, "
                        "as an exact label like 'Researcher [instance:12]', or as '@all'."
                    ),
                    parameters_json_schema={
                        "type": "object",
                        "required": ["target_conversation", "target_agent", "task"],
                        "properties": {
                            "target_conversation": {
                                "type": "string",
                                "description": (
                                    "Exact destination conversation title, workspace path, or numeric conversation id. "
                                    "Use the concrete room named in your instructions, such as 'Thinking room'."
                                ),
                            },
                            "target_agent": {
                                "type": "string",
                                "description": (
                                    "Exact agent name in that conversation when unique, or an exact label "
                                    "like 'Researcher [instance:12]'. Always provide this. Use '@all' to address "
                                    "all eligible agents in the destination room, including thinking-room consultation."
                                ),
                            },
                            "task": {
                                "type": "string",
                                "description": "The instruction to deliver to that agent in the destination conversation.",
                            },
                            "timeout_seconds": {
                                "type": "number",
                                "description": (
                                    "For target_agent='@all', how long to wait for first replies before returning "
                                    "the responses received so far. Defaults to 60 seconds."
                                ),
                            },
                        },
                    },
                )
            )
        tools.append(self._conversation_start_tool_definition())
        tools.extend(self._conversation_context_tool_definitions())
        tools.extend(self._identity_tool_definitions_for_current_user())
        if include_web_image_search:
            tools.append(WEB_IMAGE_SEARCH_TOOL)
        tools.extend(self._list_known_executor_tools_for_conversation(conversation_id))
        return tools

    def _backend_tools_payload_for_role_agent(
        self,
        registration: AgentRegistration,
        conversation_id: int,
        *,
        latest_user_text: str = "",
        include_agent_address: bool = True,
    ) -> list[dict[str, Any]]:
        _ = (registration, latest_user_text)
        tools: list[ProviderFunctionTool] = []
        if include_agent_address and self._can_address_other_conversations(conversation_id):
            tools.append(self._role_agent_address_tool_definition())
        tools.extend(self._conversation_context_tool_definitions())
        tools.append(self._identity_alter_tool_definition())
        tools.extend(self._list_known_executor_tools_for_conversation(conversation_id))
        return [tool_to_canonical_payload(tool) for tool in tools]

    @staticmethod
    def _role_agent_address_tool_definition() -> ProviderFunctionTool:
        return ProviderFunctionTool(
            name="agent.address",
            description=(
                "Send a task into another conversation for a specific agent participant there, "
                "or use target_agent='@all' to ask all eligible role=agent attendees in that destination room to reply once. "
                "Use this to consult a thinking room or tell another chat's agent to do something. "
                "The @all target is scoped to the destination conversation, not all agents globally. "
                "Use the concrete destination room from your instructions, such as 'Thinking room'. "
                "Always provide target_agent; use '@all' for thinking-room consultation."
            ),
            parameters_json_schema={
                "type": "object",
                "required": ["target_conversation", "target_agent", "task"],
                "properties": {
                    "target_conversation": {
                        "type": "string",
                        "description": (
                            "Exact destination conversation title, workspace path, or numeric conversation id. "
                            "Use the concrete room named in your instructions, such as 'Thinking room'."
                        ),
                    },
                    "target_agent": {
                        "type": "string",
                        "description": (
                            "Exact agent name in that conversation when unique, an exact label, or '@all' "
                            "for all eligible role=agent attendees in the destination conversation. "
                            "Always provide this; for thinking-room consultation use '@all'."
                        ),
                    },
                    "task": {
                        "type": "string",
                        "description": "The instruction to deliver in the destination conversation.",
                    },
                    "timeout_seconds": {
                        "type": "number",
                        "description": (
                            "For target_agent='@all', how long to wait for first replies before returning "
                            "the responses received so far. Defaults to 60 seconds."
                        ),
                    },
                },
            },
        )

    def _conversation_start_tool_definition(self) -> ProviderFunctionTool:
        available_agents = self._available_agent_ref_summary()
        return ProviderFunctionTool(
            name="conversation.start",
            description=(
                "Create a new personal conversation in the workspace, seed it with an agent-authored opening task, "
                "set the chosen personal agent as the active responder, and optionally start that agent's reply. "
                "Use this when the human asks you to start, open, or create a fresh chat/thread with another "
                "personal agent. Use agent.address instead when the destination conversation already exists. "
                f"Available personal agents: {available_agents}."
            ),
            parameters_json_schema={
                "type": "object",
                "required": ["title", "target_agent", "task"],
                "properties": {
                    "title": {
                        "type": "string",
                        "description": "Short title for the new conversation.",
                    },
                    "target_agent": {
                        "type": "string",
                        "description": "Exact personal agent name, or numeric agent id, that should reply first.",
                    },
                    "task": {
                        "type": "string",
                        "description": "Opening task or message to place in the new conversation for the target agent.",
                    },
                    "parent": {
                        "type": "string",
                        "description": (
                            "Optional parent workspace path, title, node id, or conversation id. "
                            "If omitted, the new conversation is created beside the current conversation."
                        ),
                    },
                    "additional_agents": {
                        "type": "array",
                        "description": "Optional additional personal agent names or ids to add to the new conversation roster.",
                        "items": {"type": "string"},
                    },
                    "include_self": {
                        "type": "boolean",
                        "description": "Whether to include the calling agent in the new conversation roster. Defaults to true.",
                    },
                    "start_response": {
                        "type": "boolean",
                        "description": "Whether to start the target agent's reply immediately. Defaults to true.",
                    },
                },
            },
        )

    @staticmethod
    def _conversation_context_tool_definitions() -> list[ProviderFunctionTool]:
        return [
            ProviderFunctionTool(
                name="read_context",
                description=(
                    "Read a named conversation context object. "
                    "Use this for compact working memory such as code_development status."
                ),
                parameters_json_schema={
                    "type": "object",
                    "required": ["key"],
                    "properties": {
                        "key": {
                            "type": "string",
                            "description": "Context key, for example code_development.",
                        },
                    },
                },
            ),
            ProviderFunctionTool(
                name="write_context",
                description=(
                    "Replace a named conversation context object. "
                    "Use base_revision from read_context when replacing an existing context."
                ),
                parameters_json_schema={
                    "type": "object",
                    "required": ["key", "payload"],
                    "properties": {
                        "key": {"type": "string", "description": "Context key to replace."},
                        "payload": {
                            "type": "object",
                            "description": "Full JSON object to store for this context.",
                        },
                        "base_revision": {
                            "type": "integer",
                            "description": "Optional revision to guard against overwriting newer context.",
                        },
                    },
                },
            ),
            ProviderFunctionTool(
                name="update_context",
                description=(
                    "Patch top-level keys in a named conversation context object. "
                    "Use this for small status updates after a task step."
                ),
                parameters_json_schema={
                    "type": "object",
                    "required": ["key", "updates"],
                    "properties": {
                        "key": {"type": "string", "description": "Context key to patch."},
                        "updates": {
                            "type": "object",
                            "description": "Top-level JSON object keys to add or replace.",
                        },
                        "remove_keys": {
                            "type": "array",
                            "description": "Optional top-level keys to remove.",
                            "items": {"type": "string"},
                        },
                        "base_revision": {
                            "type": "integer",
                            "description": "Optional revision to guard against overwriting newer context.",
                        },
                    },
                },
            ),
        ]

    def _identity_tool_definitions_for_current_user(self) -> list[ProviderFunctionTool]:
        role = self.backend.settings_service.get_current_user_role()
        if role == "admin":
            return [
                self._identity_create_tool_definition(),
                self._identity_alter_tool_definition(),
                self._get_credentials_tool_definition(),
            ]
        if role in {"admin", "user"}:
            return [self._identity_create_tool_definition(), self._identity_alter_tool_definition()]
        if role == "agent":
            return [self._identity_alter_tool_definition()]
        return []

    @staticmethod
    def _get_credentials_tool_definition() -> ProviderFunctionTool:
        return ProviderFunctionTool(
            name="get_credentials",
            description=(
                "Admin-only lookup for account-level credentials on a backend user. "
                "Returns a JSON object containing matching credentials, or an empty object when none match."
            ),
            parameters_json_schema={
                "type": "object",
                "required": ["user_id", "credentials"],
                "properties": {
                    "user_id": {
                        "type": "integer",
                        "description": "Backend user id whose credentials should be checked.",
                    },
                    "credentials": {
                        "type": "array",
                        "description": "Credential names to check for on that user account.",
                        "items": {"type": "string"},
                    },
                },
            },
        )

    @staticmethod
    def _identity_create_tool_definition() -> ProviderFunctionTool:
        return ProviderFunctionTool(
            name="identity.create",
            description=(
                "Create a child/local identity facet for the current authenticated human user. "
                "Use this only when the human explicitly asks to create a persona or identity."
            ),
            parameters_json_schema={
                "type": "object",
                "required": ["name"],
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Display name for the new child identity.",
                    },
                    "description": {
                        "type": "string",
                        "description": "Optional private profile note for the identity.",
                    },
                    "link_policy": {
                        "type": "string",
                        "description": "Whether this identity discloses linkage to the owning user.",
                        "enum": ["private", "disclosed"],
                    },
                    "exposures": {
                        "type": "array",
                        "description": "Optional exposure handles to attach to the new identity.",
                        "items": {"type": "object"},
                    },
                    "credentials": {
                        "type": "array",
                        "description": "Optional third-party credential JSON objects to attach to the new identity.",
                        "items": {"type": "object"},
                    },
                },
            },
        )

    @staticmethod
    def _identity_alter_tool_definition() -> ProviderFunctionTool:
        return ProviderFunctionTool(
            name="identity.alter",
            description=(
                "Alter non-name aspects of an identity you have rights to manage, including description, "
                "link policy, disabled state for facets, opaque exposure handles, and private credentials. "
                "This tool does not rename identities."
            ),
            parameters_json_schema={
                "type": "object",
                "required": [],
                "properties": {
                    "identity_id": {
                        "type": "integer",
                        "description": "Local numeric identity id. Use stable_id instead if only the public id is known.",
                    },
                    "stable_id": {
                        "type": "string",
                        "description": "Opaque stable identity id such as ident_...",
                    },
                    "description": {"type": "string"},
                    "link_policy": {"type": "string", "enum": ["private", "disclosed"]},
                    "disabled": {"type": "boolean"},
                    "exposures": {
                        "type": "array",
                        "description": "Replace the identity's exposure handle list.",
                        "items": {"type": "object"},
                    },
                    "add_exposures": {
                        "type": "array",
                        "description": "Append exposure handles without replacing existing ones.",
                        "items": {"type": "object"},
                    },
                    "remove_exposure_handles": {
                        "type": "array",
                        "description": "Exposure handles to remove from this identity.",
                        "items": {"type": "string"},
                    },
                    "credentials": {
                        "type": "array",
                        "description": "Replace the identity's private third-party credential JSON list.",
                        "items": {"type": "object"},
                    },
                    "add_credentials": {
                        "type": "array",
                        "description": "Add or replace credentials by name without replacing unrelated credentials.",
                        "items": {"type": "object"},
                    },
                    "remove_credential_names": {
                        "type": "array",
                        "description": "Credential names to remove from this identity.",
                        "items": {"type": "string"},
                    },
                },
            },
        )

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
        conversation_contexts: list[dict[str, object]] | None = None,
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
                    "Use `agent.address` when the human asks you to tell another room or a named agent in a different conversation to do something.",
                    "Pass the destination chat as its workspace path or conversation id, and the target agent by exact name when unique.",
                    "Use target_agent='@all' to ask all eligible agents in the destination room to reply there once.",
                ]
            )
        if any(tool.name == "conversation.start" for tool in backend_tools):
            lines.extend(
                [
                    "A personal conversation start tool is available.",
                    "Use `conversation.start` when the human asks you to create a fresh conversation or start a new chat with another personal agent.",
                    "Give the new conversation a short concrete title, pass the target personal agent by exact name or id, and provide the opening task.",
                    "Use `agent.address` instead when the destination conversation already exists.",
                ]
            )
        if any(tool.name in {"identity.create", "identity.alter"} for tool in backend_tools):
            lines.extend(
                [
                    "Identity management tools are available.",
                    "Use `identity.create` only when the human explicitly asks to create a new persona or child identity.",
                    "Use `identity.alter` to change non-name aspects such as description, link policy, disabled state, exposure handles, or credentials.",
                    "Do not use identity tools to rename an identity or to disclose parent/core linkage unless the human explicitly asks.",
                ]
            )
        if any(tool.name == "get_credentials" for tool in backend_tools):
            lines.extend(
                [
                    "An admin-only credential lookup tool is available.",
                    "Use `get_credentials` only when credential presence or details are needed for the current task.",
                    "Ask for a specific backend user id and credential names if they are not clear.",
                ]
            )
        if any(tool.name in CONVERSATION_CONTEXT_TOOL_NAMES for tool in backend_tools):
            context_keys = [
                str(item.get("key") or "").strip()
                for item in (conversation_contexts or [])
                if isinstance(item, dict) and str(item.get("key") or "").strip()
            ]
            lines.extend(
                [
                    "Conversation contexts available through read_context/write_context/update_context: "
                    + (", ".join(context_keys) if context_keys else "none yet")
                    + ".",
                    "Treat conversation context as working memory; latest user messages and tool results supersede it.",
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
        if tool_name == "conversation.start":
            return self._execute_conversation_start_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                caller_agent_instance_id=caller_agent_instance_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        if tool_name == "identity.create":
            return self._execute_identity_create_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        if tool_name == "identity.alter":
            return self._execute_identity_alter_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
                assistant_message_id=assistant_message_id,
                arguments=arguments,
                stop_requested=stop_requested,
            )
        if tool_name == "get_credentials":
            return self._execute_get_credentials_tool(
                requested_by_client_id=requested_by_client_id,
                conversation_id=conversation_id,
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
        if tool_name in CONVERSATION_CONTEXT_TOOL_NAMES:
            return self._execute_conversation_context_tool(
                conversation_id=conversation_id,
                assistant_message_id=assistant_message_id,
                tool_name=tool_name,
                arguments=arguments,
            )
        remote_tool_name = canonical_executor_tool_name(tool_name)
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

    def _execute_conversation_context_tool(
        self,
        *,
        conversation_id: int,
        assistant_message_id: int,
        tool_name: str,
        arguments: dict[str, object],
    ) -> str:
        try:
            if tool_name == "read_context":
                key = self.backend.conversation_context_repository.normalize_key(_require_str(arguments, "key"))
                context = self.backend.conversation_context_repository.get(conversation_id, key)
                result = {
                    "context": serialize_conversation_context(context) if context is not None else None,
                    "key": key,
                    "revision": context.revision if context is not None else 0,
                    "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
                }
            elif tool_name == "write_context":
                context = self.backend.conversation_context_repository.write(
                    conversation_id=conversation_id,
                    key=_require_str(arguments, "key"),
                    payload=_require_dict(arguments, "payload"),
                    base_revision=_optional_int(arguments.get("base_revision")),
                    updated_by_message_id=assistant_message_id,
                )
                self._broadcast_conversation_context_changed(
                    conversation_id,
                    key=context.key,
                    revision=context.revision,
                )
                result = {
                    "context": serialize_conversation_context(context),
                    "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
                }
            elif tool_name == "update_context":
                context = self.backend.conversation_context_repository.update(
                    conversation_id=conversation_id,
                    key=_require_str(arguments, "key"),
                    updates=_require_dict(arguments, "updates"),
                    remove_keys=_list_of_str(arguments.get("remove_keys")),
                    base_revision=_optional_int(arguments.get("base_revision")),
                    updated_by_message_id=assistant_message_id,
                )
                self._broadcast_conversation_context_changed(
                    conversation_id,
                    key=context.key,
                    revision=context.revision,
                )
                result = {
                    "context": serialize_conversation_context(context),
                    "conversation_contexts": self._conversation_context_metadata_payload(conversation_id),
                }
            else:
                return format_tool_error_result(tool_name, f"Unknown context tool: {tool_name}", status="unknown_tool")
        except Exception as exc:
            return format_tool_error_result(tool_name, str(exc), status="context_error")
        return json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)

    def _execute_identity_create_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        return self._execute_identity_management_tool(
            tool_name="identity.create",
            requested_by_client_id=requested_by_client_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            arguments=arguments,
            stop_requested=stop_requested,
            handler=lambda: self._identity_create(arguments),
        )

    def _execute_identity_alter_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        return self._execute_identity_management_tool(
            tool_name="identity.alter",
            requested_by_client_id=requested_by_client_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            arguments=arguments,
            stop_requested=stop_requested,
            handler=lambda: self._identity_alter(arguments),
        )

    def _execute_get_credentials_tool(
        self,
        *,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
    ) -> str:
        return self._execute_identity_management_tool(
            tool_name="get_credentials",
            requested_by_client_id=requested_by_client_id,
            conversation_id=conversation_id,
            assistant_message_id=assistant_message_id,
            arguments=arguments,
            stop_requested=stop_requested,
            handler=lambda: self._get_credentials(arguments),
        )

    def _execute_identity_management_tool(
        self,
        *,
        tool_name: str,
        requested_by_client_id: str,
        conversation_id: int,
        assistant_message_id: int,
        arguments: dict[str, object],
        stop_requested: Callable[[], bool] | None,
        handler: Callable[[], dict[str, object]],
    ) -> str:
        if stop_requested and stop_requested():
            return format_tool_error_result(
                tool_name,
                f"Tool {tool_name} cancelled because the response was stopped.",
                status="tool_cancelled",
            )
        try:
            result = handler()
            result_text = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name=tool_name,
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=result_text,
                arguments=arguments,
                structured_json={"kind": tool_name.replace(".", "_"), "result": result},
            )
            return result_text
        except Exception as exc:
            error_text = format_tool_error_result(tool_name, exc)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name=tool_name,
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=error_text,
                arguments=arguments,
                structured_json={"kind": tool_name.replace(".", "_"), "error": str(exc)},
            )
            return error_text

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
            address_all_result = (
                self._dispatch_and_collect_address_all_responses(
                    requested_by_client_id=requested_by_client_id,
                    delivery=delivery,
                    timeout_seconds=_address_all_timeout_seconds(arguments.get("timeout_seconds")),
                    stop_requested=stop_requested,
                )
                if delivery.target_agent_name == ADDRESS_ALL_TARGET
                else {}
            )
            result_text = self._format_agent_address_result(
                delivery=delivery,
                address_all_result=address_all_result,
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
                    "address_all_result": address_all_result,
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

    def _execute_conversation_start_tool(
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
                "conversation.start",
                "Tool conversation.start cancelled because the response was stopped.",
                status="tool_cancelled",
            )

        title = _optional_str(arguments.get("title")) or ""
        target_agent_ref = _optional_str(arguments.get("target_agent")) or ""
        task_text = _optional_str(arguments.get("task")) or ""
        if not title.strip():
            return format_tool_error_result(
                "conversation.start",
                "Tool conversation.start requires a non-empty title.",
                status="invalid_tool_arguments",
            )
        if not target_agent_ref.strip():
            return format_tool_error_result(
                "conversation.start",
                "Tool conversation.start requires a non-empty target_agent.",
                status="invalid_tool_arguments",
            )
        if not task_text.strip():
            return format_tool_error_result(
                "conversation.start",
                "Tool conversation.start requires a non-empty task.",
                status="invalid_tool_arguments",
            )

        include_self_value = _optional_bool(arguments.get("include_self")) if "include_self" in arguments else None
        start_response_value = _optional_bool(arguments.get("start_response")) if "start_response" in arguments else None
        include_self = True if include_self_value is None else include_self_value
        start_response = True if start_response_value is None else start_response_value
        parent_ref = _optional_str(arguments.get("parent")) or ""
        parent_node_id = self._optional_node_param(arguments.get("parent_node_id")) if "parent_node_id" in arguments else None
        additional_agent_refs = _list_of_str(arguments.get("additional_agents"))

        try:
            source_snapshot = self.backend.conversation_service.get_snapshot(conversation_id)
            caller_agent_instance = next(
                (item for item in source_snapshot.agent_instances if item.id == caller_agent_instance_id),
                None,
            )
            if caller_agent_instance is None:
                raise LookupError(
                    f"Calling agent instance {caller_agent_instance_id} is not part of conversation {conversation_id}."
                )
            caller_agent = self.backend.agent_service.get_agent(caller_agent_instance.agent_id)
            if caller_agent is None or caller_agent.archived:
                raise LookupError(f"Calling agent {caller_agent_instance.agent_id} was not found.")
            target_agent = self._resolve_personal_agent_ref(target_agent_ref)
            additional_agents = [
                self._resolve_personal_agent_ref(agent_ref)
                for agent_ref in additional_agent_refs
            ]
            ordered_agent_ids: list[int] = []
            ordered_agent_names: list[str] = []

            def append_agent(agent: Agent) -> None:
                if agent.id in ordered_agent_ids:
                    return
                ordered_agent_ids.append(agent.id)
                ordered_agent_names.append(agent.name)

            if include_self:
                append_agent(caller_agent)
            append_agent(target_agent)
            for agent in additional_agents:
                append_agent(agent)

            resolved_parent_node_id = (
                parent_node_id
                if parent_node_id is not None
                else self._resolve_conversation_start_parent_node_id(
                    source_conversation_id=conversation_id,
                    parent_ref=parent_ref,
                )
            )
            tree_node, new_conversation = self.backend.workspace_service.create_conversation_with_project_defaults(
                resolved_parent_node_id,
                title=title,
            )
            agent_instances = self.backend.conversation_service.replace_agent_roster(
                new_conversation.id,
                ordered_agent_ids=ordered_agent_ids,
                active_agent_id=target_agent.id,
            )
            target_agent_instance = next(
                (item for item in agent_instances if item.agent_id == target_agent.id),
                None,
            )
            caller_new_instance = next(
                (item for item in agent_instances if item.agent_id == caller_agent.id),
                None,
            )
            target_path_label = self._path_label_for_node(tree_node.id)
            source_path_label = " / ".join(node.title for node in source_snapshot.path)
            opening_message = self.backend.message_repository.create(
                conversation_id=new_conversation.id,
                role="agent",
                content_markdown=self._compose_conversation_start_message(
                    caller_agent_name=caller_agent.name,
                    target_agent_name=target_agent.name,
                    source_path_label=source_path_label,
                    task_text=task_text,
                ),
                status="complete",
                agent_instance_id=caller_new_instance.id if caller_new_instance is not None else None,
                agent_name_snapshot=caller_agent.name,
                content_structured_json={
                    "participant_kind": "agent",
                    "participant_role": "agent",
                    "participant_name": caller_agent.name,
                    "kind": "conversation_start",
                    "source_conversation_id": conversation_id,
                    "source_path_label": source_path_label,
                    "caller_agent_id": caller_agent.id,
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "caller_agent_name": caller_agent.name,
                    "target_conversation_id": new_conversation.id,
                    "target_path_label": target_path_label,
                    "target_agent_id": target_agent.id,
                    "target_agent_instance_id": target_agent_instance.id if target_agent_instance is not None else 0,
                    "target_agent_name": target_agent.name,
                },
            )
            self.backend.conversation_repository.touch(new_conversation.id)
            self.broadcast_event(
                "workspace.changed",
                {
                    "reason": "conversation_created",
                    "project_id": new_conversation.project_id,
                    "node_id": tree_node.id,
                    "conversation_id": new_conversation.id,
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {
                    "reason": "conversation_started",
                    "conversation_id": new_conversation.id,
                    "node_id": tree_node.id,
                    "message_id": opening_message.id,
                    "message": serialize_message(opening_message),
                },
            )

            stream_payload: dict[str, object] = {}
            if start_response:
                prepared, stream = self._start_manual_agent_response_stream(
                    requested_by_client_id,
                    conversation_id=new_conversation.id,
                    agent_id=target_agent.id,
                )
                stream_payload = {
                    "stream_id": stream.stream_id,
                    "assistant_message_id": prepared.assistant_message.id,
                    "assistant_message": serialize_message(prepared.assistant_message),
                    "effective_config": serialize_effective_config(prepared.effective_config),
                }

            result_text = self._format_conversation_start_result(
                conversation_title=new_conversation.title,
                conversation_id=new_conversation.id,
                target_path_label=target_path_label,
                target_agent_name=target_agent.name,
                opening_message_id=opening_message.id,
                roster_names=ordered_agent_names,
                stream_payload=stream_payload,
                task_text=task_text,
            )
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="conversation.start",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=result_text,
                arguments=arguments,
                structured_json={
                    "kind": "conversation_start",
                    "caller_agent_instance_id": caller_agent_instance_id,
                    "target_conversation_id": new_conversation.id,
                    "target_conversation_title": new_conversation.title,
                    "target_path_label": target_path_label,
                    "target_agent_id": target_agent.id,
                    "target_agent_name": target_agent.name,
                    "opening_message_id": opening_message.id,
                    "roster_agent_ids": ordered_agent_ids,
                    "roster_agent_names": ordered_agent_names,
                    "start_response": bool(start_response),
                    "stream": stream_payload,
                    "task_text": task_text,
                    "status": "started" if start_response else "created",
                },
            )
            return result_text
        except Exception as exc:
            error_text = format_tool_error_result("conversation.start", exc)
            self._persist_inline_tool_message(
                conversation_id=conversation_id,
                tool_name="conversation.start",
                assistant_message_id=assistant_message_id,
                requested_by_client_id=requested_by_client_id,
                content=error_text,
                arguments=arguments,
                structured_json={
                    "kind": "conversation_start",
                    "target_agent": target_agent_ref,
                    "title": title,
                    "task_text": task_text,
                    "error": str(exc),
                },
            )
            return error_text

    def _dispatch_and_collect_address_all_responses(
        self,
        *,
        requested_by_client_id: str,
        delivery,
        timeout_seconds: float,
        stop_requested: Callable[[], bool] | None,
    ) -> dict[str, object]:
        attendees = self._address_all_registered_agent_attendees(
            delivery=delivery,
            requested_by_client_id=requested_by_client_id,
        )
        dispatched: list[dict[str, object]] = []
        dispatch_errors: list[dict[str, object]] = []
        for _registration, user in attendees:
            request_id = f"agentaddr_{delivery.message_id}_{user.id}"
            reason = "\n".join(
                [
                    f"Addressed @all request from {delivery.caller_agent_name}.",
                    "Reply once in the thinking room with your focused contribution.",
                    "",
                    "Task:",
                    delivery.text.strip(),
                ]
            ).strip()
            try:
                request = self._create_agent_response_request(
                    conversation_id=delivery.target_conversation_id,
                    target_user=user,
                    request_kind="direct",
                    status="accepted",
                    cause_request_id=None,
                    cause_message_id=delivery.message_id,
                    requested_by_client_id=requested_by_client_id,
                    reason=reason,
                    host_payload_json={},
                    request_id=request_id,
                )
                self._send_agent_response_request(request)
                self._broadcast_address_all_response_request_created(request)
            except Exception as exc:
                dispatch_errors.append(
                    {
                        "target_user_id": user.id,
                        "target_login_name": user.login_name,
                        "target_display_name": user.display_name,
                        "status": "error",
                        "error": str(exc),
                    }
                )
                continue
            dispatched.append(
                {
                    "request_id": request.id,
                    "target_user_id": user.id,
                    "target_login_name": user.login_name,
                    "target_display_name": user.display_name,
                    "status": "dispatched",
                }
            )
        collected = self._collect_address_all_response_requests(
            dispatched=dispatched,
            timeout_seconds=timeout_seconds,
            stop_requested=stop_requested,
        )
        return {
            "target_kind": "role_agent",
            "timeout_seconds": timeout_seconds,
            "dispatched": dispatched,
            "dispatch_errors": dispatch_errors,
            **collected,
        }

    def _address_all_registered_agent_attendees(
        self,
        *,
        delivery,
        requested_by_client_id: str,
    ) -> list[tuple[AgentRegistration, User]]:
        conversation = self.backend.conversation_service.get_conversation(delivery.target_conversation_id)
        if conversation is None:
            return []
        memberships = self.backend.agent_conversation_membership_repository.list_by_node(
            conversation.tree_node_id,
            can_hear_only=True,
        )
        if not memberships:
            return []
        requesting_user_id = self._address_all_requesting_user_id(requested_by_client_id)
        attendees: list[tuple[AgentRegistration, User]] = []
        seen_user_ids: set[int] = set()
        for registration in self._list_agent_registrations():
            user_id = registration.user_id
            if user_id is None or user_id in seen_user_ids:
                continue
            if requesting_user_id is not None and user_id == requesting_user_id:
                continue
            if user_id not in memberships:
                continue
            if not self._agent_registration_can_access_conversation(registration, delivery.target_conversation_id):
                continue
            user = self.backend.user_repository.get(user_id)
            if user is None or user.disabled or user.role != "agent":
                continue
            attendees.append((registration, user))
            seen_user_ids.add(user_id)
        return sorted(
            attendees,
            key=lambda item: (
                item[1].display_name.casefold(),
                item[1].login_name.casefold(),
                item[1].id,
            ),
        )

    def _address_all_requesting_user_id(self, requested_by_client_id: str) -> int | None:
        session = self._get_client_session(requested_by_client_id)
        user = self._refresh_session_user(session) if session is not None else None
        if user is None or user.role != "agent":
            return None
        return user.id

    def _broadcast_address_all_response_request_created(self, request: AgentResponseRequest) -> None:
        conversation = self.backend.conversation_service.get_conversation(request.conversation_id)
        if conversation is None:
            return
        payload = {
            "conversation_id": request.conversation_id,
            "node_id": conversation.tree_node_id,
            "response_request": self._serialize_agent_response_request(request),
        }
        self.broadcast_event("agent.response_request.created", payload)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "agent_response_request_created",
                "conversation_id": request.conversation_id,
                "node_id": conversation.tree_node_id,
                "response_request_id": request.id,
                "target_user_id": request.target_user_id,
            },
        )

    def _collect_address_all_response_requests(
        self,
        *,
        dispatched: list[dict[str, object]],
        timeout_seconds: float,
        stop_requested: Callable[[], bool] | None,
    ) -> dict[str, object]:
        pending_by_id = {
            str(item.get("request_id") or ""): item
            for item in dispatched
            if str(item.get("request_id") or "").strip()
        }
        responses: list[dict[str, object]] = []
        finished: list[dict[str, object]] = []
        deadline = time.monotonic() + max(0.0, timeout_seconds)
        while pending_by_id:
            if stop_requested and stop_requested():
                break
            now = time.monotonic()
            for request_id, target in list(pending_by_id.items()):
                request = self.backend.agent_response_request_repository.get(request_id)
                if request is None:
                    finished.append({**target, "status": "missing"})
                    pending_by_id.pop(request_id, None)
                    continue
                if request.status == "completed" and request.response_message_id is not None:
                    message = self.backend.message_repository.get(request.response_message_id)
                    responses.append(
                        {
                            **target,
                            "status": "completed",
                            "response_message_id": request.response_message_id,
                            "text": message.content_markdown if message is not None else "",
                        }
                    )
                    pending_by_id.pop(request_id, None)
                    continue
                if request.status in {"cancelled", "declined", "expired"}:
                    finished.append({**target, "status": request.status})
                    pending_by_id.pop(request_id, None)
            if not pending_by_id or now >= deadline:
                break
            time.sleep(min(0.25, max(0.0, deadline - now)))
        timed_out = [{**target, "status": "timed_out"} for target in pending_by_id.values()]
        return {
            "responses": responses,
            "finished_without_response": finished,
            "timed_out": timed_out,
            "completed": len(responses),
            "requested": len(dispatched),
        }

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

    def _resolve_personal_agent_ref(self, agent_ref: str) -> Agent:
        requested = agent_ref.strip()
        if not requested:
            raise LookupError("Agent target is required.")
        if requested.isdigit():
            agent = self.backend.agent_service.get_agent(int(requested))
            if agent is None or agent.archived:
                raise LookupError(f"Agent {requested} was not found.")
            return agent
        matches = [
            agent
            for agent in self.backend.agent_service.list_agents()
            if not agent.archived and agent.name.strip().casefold() == requested.casefold()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            choices = ", ".join(f"{agent.name} (id {agent.id})" for agent in matches)
            raise LookupError(f"Agent name '{requested}' is ambiguous. Use one of these ids: {choices}.")
        raise LookupError(
            f"Unknown personal agent '{requested}'. Available personal agents: {self._available_agent_ref_summary()}."
        )

    def _available_agent_ref_summary(self) -> str:
        agents = [agent for agent in self.backend.agent_service.list_agents() if not agent.archived]
        if not agents:
            return "none"
        return ", ".join(f"{agent.name} (id {agent.id})" for agent in agents)

    def _resolve_conversation_start_parent_node_id(
        self,
        *,
        source_conversation_id: int,
        parent_ref: str,
    ) -> int:
        if parent_ref.strip():
            workspace_payload = serialize_workspace_snapshot(self.backend.workspace_service.load_workspace())
            target = resolve_workspace_target(
                workspace_payload,
                node_id=None,
                conversation_id=None,
                target_ref=parent_ref,
                global_target=False,
            )
            if target.node_id is None:
                raise LookupError(f"Workspace target '{parent_ref}' cannot contain a conversation.")
            return local_sql_node_id(target.node_id)

        source_conversation = self.backend.conversation_service.get_conversation(source_conversation_id)
        if source_conversation is None:
            raise LookupError(f"Conversation {source_conversation_id} was not found")
        source_node = self.backend.workspace_service.get_node(int(source_conversation.tree_node_id))
        if source_node is None:
            raise LookupError(f"Source conversation node {source_conversation.tree_node_id} was not found")
        return int(source_node.parent_id) if source_node.parent_id is not None else int(source_node.id)

    def _path_label_for_node(self, node_id: int) -> str:
        path = self.backend.workspace_service.get_node_path(node_id)
        return " / ".join(node.title for node in path) or str(node_id)

    @staticmethod
    def _compose_conversation_start_message(
        *,
        caller_agent_name: str,
        target_agent_name: str,
        source_path_label: str,
        task_text: str,
    ) -> str:
        lines = [
            f"{target_agent_name}, I started this conversation for focused work.",
            "",
            f"Started by: {caller_agent_name}",
            f"Source conversation: {source_path_label}",
            "",
            "Task:",
            task_text.strip(),
        ]
        return "\n".join(lines).strip()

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
    def _format_agent_address_result(
        *,
        delivery,
        address_all_result: dict[str, object] | None = None,
    ) -> str:
        address_all_result = address_all_result or {}
        if delivery.target_agent_name == ADDRESS_ALL_TARGET:
            responses = _list_of_mapping(address_all_result.get("responses"))
            timed_out = _list_of_mapping(address_all_result.get("timed_out"))
            dispatch_errors = _list_of_mapping(address_all_result.get("dispatch_errors"))
            finished_without_response = _list_of_mapping(address_all_result.get("finished_without_response"))
            requested = int(address_all_result.get("requested") or 0)
            lines = [
                f"Delivered @all task to {delivery.target_path_label}",
                f"Conversation id: {delivery.target_conversation_id}",
                f"Message id: {delivery.message_id}",
                f"Registered role=agent attendees requested: {requested}",
            ]
            if responses:
                lines.extend(
                    [
                        "",
                        "Thinking room responses:",
                    ]
                )
                for item in responses:
                    name = str(item.get("target_display_name") or item.get("target_login_name") or "Agent")
                    text = str(item.get("text") or "").strip() or "(empty response)"
                    lines.extend(["", f"{name}:", text])
            elif requested:
                lines.extend(["", "No responses were received before the timeout."])
            else:
                lines.extend(["", "No registered role=agent attendees were available in that room."])
            if timed_out:
                lines.extend(
                    [
                        "",
                        "Timed out:",
                        *(
                            f"- {item.get('target_display_name') or item.get('target_login_name') or 'Agent'}"
                            for item in timed_out
                        ),
                    ]
                )
            if finished_without_response:
                lines.extend(
                    [
                        "",
                        "Finished without response:",
                        *(
                            f"- {item.get('target_display_name') or item.get('target_login_name') or 'Agent'} "
                            f"({item.get('status')})"
                            for item in finished_without_response
                        ),
                    ]
                )
            if dispatch_errors:
                lines.extend(
                    [
                        "",
                        "Dispatch errors:",
                        *(
                            f"- {item.get('target_display_name') or item.get('target_login_name') or 'Agent'}: "
                            f"{item.get('error')}"
                            for item in dispatch_errors
                        ),
                    ]
                )
            lines.extend(["", "Task:", delivery.text.strip()])
            return "\n".join(lines).strip()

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
    def _format_conversation_start_result(
        *,
        conversation_title: str,
        conversation_id: int,
        target_path_label: str,
        target_agent_name: str,
        opening_message_id: int,
        roster_names: list[str],
        stream_payload: dict[str, object],
        task_text: str,
    ) -> str:
        lines = [
            f"Created conversation '{conversation_title}'.",
            f"Destination: {target_path_label}",
            f"Conversation id: {conversation_id}",
            f"Opening message id: {opening_message_id}",
            "Roster: " + (", ".join(roster_names) if roster_names else target_agent_name),
        ]
        stream_id = str(stream_payload.get("stream_id") or "").strip()
        assistant_message_id = stream_payload.get("assistant_message_id")
        if stream_id:
            lines.extend(
                [
                    f"Started {target_agent_name}'s reply.",
                    f"Stream id: {stream_id}",
                    f"Assistant message id: {assistant_message_id}",
                ]
            )
        else:
            lines.append(f"{target_agent_name}'s reply was not started.")
        lines.extend(["", "Task:", task_text.strip()])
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
        message = self.backend.message_repository.create(
            conversation_id=conversation_id,
            role="tool",
            content_markdown=content,
            status="complete",
            content_structured_json=payload,
        )
        self.backend.conversation_repository.touch(conversation_id)
        self.broadcast_event(
            "conversation.changed",
            {
                "reason": "tool_result",
                "conversation_id": conversation_id,
                "tool_name": tool_name,
                "message_id": message.id,
                "message": serialize_message(message),
            },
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
                "message": serialize_message(message),
            },
        )

    def _persist_tool_message(self, *, conversation_id: int, tool_request: ToolRequest, content: str) -> None:
        message = self.backend.message_repository.create(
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
            {
                "reason": "tool_result",
                "conversation_id": conversation_id,
                "tool_request_id": tool_request.id,
                "message_id": message.id,
                "message": serialize_message(message),
            },
        )

    @staticmethod
    def _format_remote_tool_result(tool_request: ToolRequest) -> str:
        if tool_request.result_json is None:
            return format_tool_error_result(
                tool_request.tool_name,
                f"Tool {tool_request.tool_name} returned no result.",
                status="tool_returned_no_result",
            )
        return json.dumps(tool_request.result_json, ensure_ascii=False, separators=(",", ":"), sort_keys=True)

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

    def _watch_conversation_summary_agent_request(self, job_id: str, request_id: str, prepared) -> None:
        conversation_id = prepared.conversation.id
        deadline = time.monotonic() + CONVERSATION_SUMMARY_RESPONSE_TIMEOUT_SECONDS
        error_text = ""
        while time.monotonic() < deadline:
            with self._summary_jobs_lock:
                if self._summary_jobs_by_conversation.get(conversation_id) != job_id:
                    return
            request = self.backend.agent_response_request_repository.get(request_id)
            if request is None:
                error_text = f"Summary request {request_id} disappeared before completion."
                break
            if request.status == "completed":
                with self._summary_jobs_lock:
                    if self._summary_jobs_by_conversation.get(conversation_id) == job_id:
                        self._summary_jobs_by_conversation.pop(conversation_id, None)
                return
            if request.status in {"cancelled", "declined", "expired"}:
                error_text = f"Summary request {request_id} ended with status {request.status}."
                break
            time.sleep(0.5)
        if not error_text:
            error_text = (
                f"Summary role-agent {prepared.summarizer_login_name!r} did not submit a summary within "
                f"{int(CONVERSATION_SUMMARY_RESPONSE_TIMEOUT_SECONDS)} seconds."
            )
            with suppress(Exception):
                self.backend.agent_response_request_repository.cancel(request_id)
        self._fail_conversation_summary_agent_request(job_id, prepared, error_text)

    def _fail_conversation_summary_agent_request(self, job_id: str, prepared, error_text: str) -> None:
        conversation_id = prepared.conversation.id
        with self._summary_jobs_lock:
            if self._summary_jobs_by_conversation.get(conversation_id) != job_id:
                return
            self._summary_jobs_by_conversation.pop(conversation_id, None)
        with suppress(Exception):
            self.backend.conversation_summary_repository.create(
                conversation_id=conversation_id,
                summary_markdown="",
                through_message_id=prepared.through_message_id,
                created_by_agent_id=None,
                created_by_agent_name=prepared.summarizer_display_name,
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

    def _complete_conversation_summary_agent_response(
        self,
        *,
        response_request: AgentResponseRequest,
        conversation,
        text: str,
        error: bool,
    ) -> dict[str, object]:
        host_payload = _conversation_summary_host_payload(response_request)
        job_id = str(host_payload.get("summary_job_id") or "").strip()
        current_job_id = ""
        with self._summary_jobs_lock:
            current_job_id = str(self._summary_jobs_by_conversation.get(response_request.conversation_id) or "")
        if job_id and current_job_id and current_job_id != job_id:
            raise PermissionError("This conversation summary request is no longer active.")
        final_summary = text.strip()
        error_text = ""
        if error:
            error_text = final_summary or "The summarizer failed before producing a summary."
            final_summary = ""
        elif not final_summary:
            error = True
            error_text = "The summarizer returned an empty summary."
        through_message_id = _optional_int(host_payload.get("through_message_id")) or 0
        created_by_agent_id = _optional_int(host_payload.get("created_by_agent_id"))
        created_by_agent_name = (
            _optional_str(host_payload.get("created_by_agent_name"))
            or response_request.target_display_name
            or response_request.target_login_name
            or CONVERSATION_SUMMARY_AGENT_LOGIN_NAME
        )
        summary = self.backend.conversation_summary_repository.create(
            conversation_id=response_request.conversation_id,
            summary_markdown=final_summary,
            through_message_id=through_message_id,
            created_by_agent_id=created_by_agent_id,
            created_by_agent_name=created_by_agent_name,
            status="error" if error else "complete",
            error_text=error_text if error else None,
        )
        completed = self.backend.agent_response_request_repository.complete_private(response_request.id)
        self.backend.conversation_repository.touch(response_request.conversation_id)
        with self._summary_jobs_lock:
            if job_id and self._summary_jobs_by_conversation.get(response_request.conversation_id) == job_id:
                self._summary_jobs_by_conversation.pop(response_request.conversation_id, None)
        event_payload = {
            "reason": "summary_failed" if error else "summary_updated",
            "conversation_id": response_request.conversation_id,
            "node_id": conversation.tree_node_id,
            "summary_job_id": job_id,
            "summary_id": summary.id,
            "through_message_id": summary.through_message_id,
            "source": "agent_connector",
            "summary": serialize_dataclass(summary),
        }
        if error:
            event_payload["error"] = error_text
        self.broadcast_event("conversation.changed", event_payload)
        return {
            "private": True,
            "response_request": self._serialize_agent_response_request(completed),
            "summary": serialize_dataclass(summary),
        }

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
                    "message": serialize_message(message),
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {"reason": "chat_completed", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
            )
            self._notify_agent_chat_message(
                conversation_id=stream.conversation_id,
                message=message,
                reason="chat_completed",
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
                    "message": serialize_message(message),
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {"reason": "chat_cancelled", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
            )
            self._notify_agent_chat_message(
                conversation_id=stream.conversation_id,
                message=message,
                reason="chat_cancelled",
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
                        "message": serialize_message(message),
                    },
                )
                self.broadcast_event(
                    "conversation.changed",
                    {"reason": "chat_completed", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
                )
                self._notify_agent_chat_message(
                    conversation_id=stream.conversation_id,
                    message=message,
                    reason="chat_completed",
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
                    "message": serialize_message(message),
                },
            )
            self.broadcast_event(
                "conversation.changed",
                {"reason": "chat_failed", "conversation_id": stream.conversation_id, "node_id": tree_node_id},
            )
            self._notify_agent_chat_message(
                conversation_id=stream.conversation_id,
                message=message,
                reason="chat_failed",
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
                "message": serialize_message(message),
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
    debug_transport: bool = False,
    agent_registration_timeout_seconds: float = AGENT_REGISTRATION_IDLE_SECONDS,
) -> None:
    _configure_line_buffered_stdio()
    resolved_log_path = configure_backend_logging(log_path, level=logging.DEBUG if debug_transport else logging.INFO)
    LOGGER.info(
        "backend_starting host=%s port=%s provider=%s log=%s",
        host,
        port,
        provider_config.provider if provider_config is not None else "openai",
        resolved_log_path,
    )
    flush_backend_logging(LOGGER)
    backend = build_backend_services(
        database_path=database_path,
        database_config=database_config,
        provider_config=provider_config,
        sqlite_allow_all_logins=sqlite_allow_all_logins,
        no_auth=no_auth,
    )
    with WorkspaceJSONServer(
        (host, port),
        backend,
        managed_token=managed_token,
        debug_transport=debug_transport,
        agent_registration_timeout_seconds=agent_registration_timeout_seconds,
    ) as server:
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
        flush_backend_logging(LOGGER)
        server.serve_forever()
    if managed_state_file is not None:
        try:
            managed_state_file.unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def main(argv: list[str] | None = None) -> int:
    _configure_line_buffered_stdio()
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
    parser.add_argument("--llm-provider", choices=("openai", "ollama", "external", "llm_run", "llm-run", "vllm", "claude"), default=loaded_config.provider.kind, help=f"LLM backend provider, default {loaded_config.provider.kind}")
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
    parser.add_argument("--llm-run-base-url", default=loaded_config.provider.llm_run.base_url, help=f"llm-run base URL, default {loaded_config.provider.llm_run.base_url}")
    parser.add_argument("--llm-run-api-key", default=loaded_config.provider.llm_run.api_key, help="Optional llm-run bearer token")
    parser.add_argument("--llm-run-request-timeout", type=float, default=loaded_config.provider.llm_run.request_timeout_seconds, help=f"llm-run request timeout in seconds, default {loaded_config.provider.llm_run.request_timeout_seconds}")
    parser.add_argument("--llm-run-max-tool-rounds", type=int, default=loaded_config.provider.llm_run.max_tool_rounds, help=f"Maximum llm-run tool rounds before failing, default {loaded_config.provider.llm_run.max_tool_rounds}")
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
    parser.add_argument(
        "--agent-registration-timeout",
        type=float,
        default=loaded_config.agents.registration_timeout_seconds,
        help=(
            "Seconds before an unrefreshed role=agent registration is treated as stale, "
            f"default {loaded_config.agents.registration_timeout_seconds}"
        ),
    )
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
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Print backend transport request/response debug records to stdout.",
    )
    args = parser.parse_args(argv_list)
    database_config = None
    enabled_provider_names: list[str] = []
    if loaded_config.provider.enabled.openai:
        enabled_provider_names.append("openai")
    if loaded_config.provider.enabled.ollama:
        enabled_provider_names.append("ollama")
    if loaded_config.provider.enabled.external:
        enabled_provider_names.append("external")
    if loaded_config.provider.enabled.llm_run:
        enabled_provider_names.append("llm_run")
    if loaded_config.provider.enabled.vllm:
        enabled_provider_names.append("vllm")
    if loaded_config.provider.enabled.claude:
        enabled_provider_names.append("claude")
    selected_provider_name = str(args.llm_provider or "openai").strip().lower().replace("-", "_")
    if selected_provider_name not in enabled_provider_names:
        enabled_provider_names.insert(0, selected_provider_name)
    provider_config = ProviderConfig(
        provider=selected_provider_name,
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
        llm_run_base_url=str(args.llm_run_base_url or "http://127.0.0.1:9596").strip() or "http://127.0.0.1:9596",
        llm_run_api_key=str(args.llm_run_api_key or "").strip() or None,
        llm_run_request_timeout_seconds=max(1.0, float(args.llm_run_request_timeout)),
        llm_run_max_tool_rounds=max(1, int(args.llm_run_max_tool_rounds)),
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
            debug_transport=bool(args.debug),
            agent_registration_timeout_seconds=max(1.0, float(args.agent_registration_timeout)),
        )
    except KeyboardInterrupt:
        LOGGER.info("backend_stopped reason=keyboard_interrupt")
        flush_backend_logging(LOGGER)
        return 130
    except Exception as exc:
        configure_backend_logging(args.log_file)
        LOGGER.exception("backend_failed error=%s", exc)
        flush_backend_logging(LOGGER)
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


def _decode_basic_html_entities(text: str) -> str:
    previous = str(text)
    for _ in range(3):
        current = html.unescape(previous)
        if current == previous:
            return current
        previous = current
    return previous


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


def _first_coerced_int(*values: object) -> int | None:
    for value in values:
        parsed = _coerce_int(value)
        if parsed is not None:
            return parsed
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


def _parse_utc_timestamp(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _parse_help_command(value: object) -> bool:
    text = str(value or "").strip()
    folded = text.casefold()
    if folded == "!help":
        return True
    if folded.startswith("!help "):
        raise ValueError("Usage: !help")
    return False


def _parse_invite_command(value: object) -> str | None:
    text = str(value or "").strip()
    if not text.casefold().startswith("!invite"):
        return None
    match = re.fullmatch(r"!invite(?:\s+(.+))?", text, flags=re.IGNORECASE)
    if match is None:
        return None
    target = str(match.group(1) or "").strip()
    if not target:
        raise ValueError("Usage: !invite <botname>")
    return target


def _parse_remove_command(value: object) -> str | None:
    text = str(value or "").strip()
    if not text.casefold().startswith("!remove"):
        return None
    match = re.fullmatch(r"!remove(?:\s+(.+))?", text, flags=re.IGNORECASE)
    if match is None:
        return None
    target = str(match.group(1) or "").strip()
    if not target:
        raise ValueError("Usage: !remove <botname>")
    return target


def _parse_private_message_command(value: object) -> tuple[str, str] | None:
    text = str(value or "").strip()
    if not text.startswith("!@"):
        return None
    match = re.fullmatch(r"!@([^\s]+)(?:\s+([\s\S]+))?", text)
    if match is None:
        raise ValueError("Usage: !@<name> <message>")
    target = str(match.group(1) or "").strip()
    message = str(match.group(2) or "").strip()
    if not target or not message:
        raise ValueError("Usage: !@<name> <message>")
    return target, message


def _chat_command_help_message() -> str:
    lines = ["Backend chat commands:"]
    for item in BACKEND_CHAT_COMMANDS:
        lines.append(f"  {item['command']:<24} {item['description']}")
    lines.append("")
    lines.append("Client-local commands:")
    for item in CLIENT_LOCAL_CHAT_COMMANDS:
        lines.append(f"  {item['command']:<24} {item['description']}")
    return "\n".join(lines)


def _normalize_agent_invite_target(value: object) -> str:
    text = str(value or "").strip().strip("\"'")
    if text.startswith("@"):
        text = text[1:].strip()
    return normalize_login_name(text)


def _normalize_private_message_target(value: object) -> str:
    text = str(value or "").strip().strip("\"'")
    if text.startswith("@"):
        text = text[1:].strip()
    return normalize_login_name(text)


def _response_request_is_private_agent_command(request: AgentResponseRequest) -> bool:
    host_payload = request.host_payload_json if isinstance(request.host_payload_json, dict) else {}
    return str(host_payload.get("kind") or "").strip() == "private_agent_command"


def _response_request_is_conversation_summary(request: AgentResponseRequest) -> bool:
    return bool(_conversation_summary_host_payload(request))


def _conversation_summary_host_payload(request: AgentResponseRequest) -> dict[str, object]:
    host_payload = request.host_payload_json if isinstance(request.host_payload_json, dict) else {}
    if str(host_payload.get("kind") or "").strip() != "conversation_summary":
        return {}
    return dict(host_payload)


def _private_chat_message_payload(
    *,
    conversation_id: int,
    role: str,
    text: str,
    participant_user: User,
    target_user: User | None,
    direction: str,
    request_id: str,
) -> dict[str, object]:
    timestamp = utc_now()
    target_label = target_user.display_name if target_user is not None else ""
    if not target_label and target_user is not None:
        target_label = target_user.login_name
    participant_label = participant_user.display_name or participant_user.login_name
    kind = "private_agent_response" if direction == "response" else "private_chat_message"
    structured: dict[str, object] = {
        "kind": kind,
        "private": True,
        "private_direction": direction,
        "participant_kind": "agent" if role == "agent" else "human",
        "participant_role": role,
        "participant_name": participant_label,
        "response_request_id": request_id if direction == "response" else None,
    }
    if target_user is not None:
        structured.update(
            {
                "target_user_id": target_user.id,
                "target_login_name": target_user.login_name,
                "target_display_name": target_label,
            }
        )
    return {
        "id": _synthetic_private_message_id(f"{direction}:{request_id}"),
        "conversation_id": int(conversation_id),
        "role": role,
        "content_markdown": text,
        "user_id": participant_user.id,
        "agent_instance_id": None,
        "agent_name_snapshot": participant_label if role == "agent" else None,
        "content_structured_json": structured,
        "status": "complete",
        "created_at": timestamp,
        "updated_at": timestamp,
        "private": True,
    }


def _synthetic_private_message_id(seed: str) -> int:
    digest = hashlib.sha1(seed.encode("utf-8")).hexdigest()
    return -int(digest[:12], 16)


def _resolve_upload_destination(*, path: str | None, filename: str | None) -> str:
    explicit_path = str(path or "").strip()
    if explicit_path:
        return explicit_path
    name = Path(str(filename or "").strip()).name
    if name:
        return name
    raise ValueError("conversation.upload_file requires either path or filename.")


def _require_non_negative_int(params: dict[str, object], name: str) -> int:
    value = params.get(name)
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer.")
    parsed = _require_int(params, name)
    if parsed < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return parsed


def _optional_non_negative_int(value: object, *, name: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a non-negative integer.")
    parsed = int(value)
    if parsed < 0:
        raise ValueError(f"{name} must be a non-negative integer.")
    return parsed


def _interface_upload_requested_chunk_size(value: object) -> int:
    requested = _optional_positive_int(value, name="requested_chunk_size")
    if requested is None:
        return DEFAULT_INTERFACE_UPLOAD_CHUNK_BYTES
    return min(requested, MAX_INTERFACE_UPLOAD_CHUNK_BYTES)


def _interface_upload_begin_params(params: dict[str, object]) -> dict[str, object]:
    size_bytes = _require_non_negative_int(params, "size_bytes")
    if size_bytes > MAX_INTERFACE_UPLOAD_BYTES:
        raise ValueError(
            f"Interface upload exceeds backend limit of {MAX_INTERFACE_UPLOAD_BYTES} bytes."
        )
    result: dict[str, object] = {
        "field_id": _require_str(params, "field_id"),
        "filename": _require_str(params, "filename"),
        "size_bytes": size_bytes,
        "requested_chunk_size": _interface_upload_requested_chunk_size(
            params.get("requested_chunk_size")
        ),
    }
    content_type = _optional_str(params.get("content_type"))
    if content_type:
        result["content_type"] = content_type
    base_state_token = _optional_str(params.get("base_state_token"))
    if base_state_token:
        result["base_state_token"] = base_state_token
    client_upload_id = _optional_str(params.get("client_upload_id"))
    if client_upload_id:
        result["client_upload_id"] = client_upload_id
    last_modified_ms = _optional_non_negative_int(
        params.get("last_modified_ms"),
        name="last_modified_ms",
    )
    if last_modified_ms is not None:
        result["last_modified_ms"] = last_modified_ms
    return result


def _interface_upload_chunk_params(params: dict[str, object]) -> dict[str, object]:
    data_base64 = _require_str(params, "data_base64")
    try:
        decoded = base64.b64decode(data_base64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error) as exc:
        raise ValueError("workspace.upload_interface_file_chunk requires valid base64 data.") from exc
    decoded_length = len(decoded)
    if decoded_length <= 0:
        raise ValueError("workspace.upload_interface_file_chunk requires a non-empty chunk.")
    if decoded_length > MAX_INTERFACE_UPLOAD_CHUNK_BYTES:
        raise ValueError(
            f"Interface upload chunks must be at most {MAX_INTERFACE_UPLOAD_CHUNK_BYTES} bytes."
        )
    declared_length = _optional_non_negative_int(
        params.get("chunk_byte_length"),
        name="chunk_byte_length",
    )
    if declared_length is not None and declared_length != decoded_length:
        raise ValueError("chunk_byte_length does not match decoded base64 data length.")
    return {
        "field_id": _require_str(params, "field_id"),
        "upload_id": _require_str(params, "upload_id"),
        "offset": _require_non_negative_int(params, "offset"),
        "sequence": _require_non_negative_int(params, "sequence"),
        "data_base64": data_base64,
        "chunk_byte_length": decoded_length,
    }


def _interface_upload_finish_params(params: dict[str, object]) -> dict[str, object]:
    total_bytes = _require_non_negative_int(params, "total_bytes")
    if total_bytes > MAX_INTERFACE_UPLOAD_BYTES:
        raise ValueError(
            f"Interface upload exceeds backend limit of {MAX_INTERFACE_UPLOAD_BYTES} bytes."
        )
    result: dict[str, object] = {
        "field_id": _require_str(params, "field_id"),
        "upload_id": _require_str(params, "upload_id"),
        "total_bytes": total_bytes,
    }
    base_state_token = _optional_str(params.get("base_state_token"))
    if base_state_token:
        result["base_state_token"] = base_state_token
    return result


def _interface_upload_cancel_params(params: dict[str, object]) -> dict[str, object]:
    result: dict[str, object] = {
        "field_id": _require_str(params, "field_id"),
        "upload_id": _require_str(params, "upload_id"),
    }
    reason = _optional_str(params.get("reason"))
    if reason:
        result["reason"] = reason
    return result


def _optional_float(value: object) -> float | None:
    if value in {None, ""}:
        return None
    return float(value)


def _optional_score(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    if parsed != parsed:
        return None
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


def _normalize_squelch(value: object, *, default: float = DEFAULT_AGENT_SQUELCH) -> float:
    if value is None or value == "":
        parsed = float(default)
    else:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            parsed = float(default)
    if parsed != parsed:
        parsed = float(default)
    if parsed < 0.0:
        return 0.0
    if parsed > 1.0:
        return 1.0
    return parsed


def _agent_squelch_instruction(*, squelch: float) -> str:
    threshold = _normalize_squelch(squelch)
    return (
        f"Conversation squelch threshold: {threshold:.2f}. "
        "For unsolicited turns, estimate your response value from 0.0 to 1.0. "
        "If you want to speak, call agent.raise_hand with that score even when the score is below the threshold. "
        "Scores below the threshold raise a moderated hand; scores greater than or equal to the threshold may auto-start "
        "the response when you already have speaking permission. "
        "If you receive an explicit agent.response_requested event, respond normally."
    )


def _host_payload_param(params: dict[str, object]) -> dict[str, object]:
    value = params.get("host_payload_json")
    if value is None:
        value = params.get("host_payload")
    if value is None:
        value = params.get("agent_host_payload")
    return dict(value) if isinstance(value, dict) else {}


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


def _credential_names_from_request(value: object) -> list[str]:
    if value is None:
        return []
    raw_items = value
    if isinstance(value, str):
        raw_items = [item for item in re.split(r"[,/+\s]+", value) if item.strip()]
    if not isinstance(raw_items, list):
        raise ValueError("Expected a list of credential names.")
    result: list[str] = []
    for item in raw_items:
        if isinstance(item, dict):
            text = str(item.get("name") or item.get("grantor") or item.get("issuer") or "").strip()
        else:
            text = str(item or "").strip()
        if text:
            result.append(text)
    return result


def _list_of_dict(value: object) -> list[dict[str, object]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError("Expected a list of objects.")
    result: list[dict[str, object]] = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("Expected a list of objects.")
        result.append(dict(item))
    return result


def _list_of_mapping(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    return [dict(item) for item in value if isinstance(item, dict)]


def _identity_exposures(metadata_json: object, *, include_private: bool) -> list[dict[str, object]]:
    metadata = dict(metadata_json) if isinstance(metadata_json, dict) else {}
    raw_exposures = metadata.get("exposures")
    if not isinstance(raw_exposures, list):
        return []
    exposures: list[dict[str, object]] = []
    for raw in raw_exposures:
        if not isinstance(raw, dict):
            continue
        exposure = dict(raw)
        if not include_private:
            exposure = {
                key: value
                for key, value in exposure.items()
                if key
                in {
                    "handle",
                    "key",
                    "disclosure_mode",
                    "verification_state",
                    "audience_kind",
                    "audience_id",
                    "expires_at",
                }
            }
        exposures.append(exposure)
    return exposures


def _identity_credentials(metadata_json: object, *, include_private: bool) -> list[dict[str, object]]:
    if not include_private:
        return []
    metadata = dict(metadata_json) if isinstance(metadata_json, dict) else {}
    raw_credentials = metadata.get("credentials")
    if not isinstance(raw_credentials, list):
        return []
    credentials: list[dict[str, object]] = []
    for raw in raw_credentials:
        if isinstance(raw, dict):
            credentials.append(dict(raw))
    return credentials


def _address_all_timeout_seconds(value: object) -> float:
    parsed = _optional_float(value)
    if parsed is None:
        return ADDRESS_ALL_RESPONSE_TIMEOUT_SECONDS
    if parsed != parsed:
        return ADDRESS_ALL_RESPONSE_TIMEOUT_SECONDS
    return max(0.0, min(300.0, parsed))


def _connector_id_from_login(value: object) -> str:
    return connector_id_from_login(value)


def _workspace_connector_has_mount_parent_param(params: dict[str, object]) -> bool:
    return "mount_path" in params or any(key in params for key in CONNECTOR_MOUNT_PARENT_PARAM_KEYS)


def _workspace_connector_parent_ref(params: dict[str, object]) -> object | None:
    for key in CONNECTOR_MOUNT_PARENT_PARAM_KEYS:
        if key in params:
            return params.get(key)
    return None


def _split_connector_mount_path(value: object) -> tuple[object, str]:
    segments = _connector_mount_path_segments(value)
    if not segments:
        return "0", ""
    parent_ref = "/".join(segments[:-1]) if len(segments) > 1 else "0"
    return parent_ref, segments[-1]


def _strip_connector_mount_root_prefix(value: object) -> str:
    return "/".join(_connector_mount_path_segments(value))


def _connector_mount_path_segments(value: object) -> list[str]:
    text = str(value or "").strip()
    segments = [segment.strip() for segment in re.split(r"[/\\]+", text) if segment.strip()]
    if segments and segments[0].casefold() == "top":
        segments = segments[1:]
    return segments


def _is_connector_root_mount_ref(value: object) -> bool:
    text = str(value or "").strip().strip("/").casefold()
    if text in {"", "0", "root", "top", "workspace root"}:
        return True
    try:
        return int(text) == 0
    except ValueError:
        return False


def _connector_mount_node_id(connector_id: str) -> str:
    return f"{CONNECTOR_NODE_PREFIX}{connector_id}"


def _connector_node_id(connector_id: str, local_node_id: object) -> str:
    local_text = str(local_node_id or "").strip().strip("/")
    mount_id = _connector_mount_node_id(connector_id)
    if not local_text:
        return mount_id
    if local_text == mount_id or local_text.startswith(f"{mount_id}/"):
        return local_text
    return f"{mount_id}/{local_text}"


def _parse_connector_node_id(value: object) -> tuple[str, str] | None:
    text = str(value or "").strip()
    if not text.startswith(CONNECTOR_NODE_PREFIX) and "/" in text:
        _authority, local_text = text.split("/", 1)
        text = local_text.strip()
    if not text.startswith(CONNECTOR_NODE_PREFIX):
        return None
    suffix = text[len(CONNECTOR_NODE_PREFIX):].strip("/")
    if not suffix:
        return None
    connector_id, separator, local_node_id = suffix.partition("/")
    if not connector_id:
        return None
    return connector_id, local_node_id if separator else ""


def _looks_like_remote_node_ref(value: object, local_authority: str) -> bool:
    text = str(value or "").strip()
    if not text or text.startswith(CONNECTOR_NODE_PREFIX) or "/" not in text:
        return False
    try:
        ref = parse_node_ref(text)
    except ValueError:
        return False
    return bool(ref.authority and ref.authority != local_authority)


def _qualify_connector_payload(
    payload: dict[str, object],
    *,
    connector_id: str,
    node_authority: str | None = None,
) -> dict[str, object]:
    normalized = dict(payload or {})
    if normalized.get("node_id") is not None:
        normalized["node_id"] = _connector_node_id(connector_id, normalized.get("node_id"))
        normalized["node_id"] = qualify_node_id(normalized["node_id"], authority=node_authority)
    if normalized.get("current_node_id") is not None:
        normalized["current_node_id"] = _connector_node_id(connector_id, normalized.get("current_node_id"))
        normalized["current_node_id"] = qualify_node_id(normalized["current_node_id"], authority=node_authority)
    if normalized.get("deleted_node_id") is not None:
        normalized["deleted_node_id"] = _connector_node_id(connector_id, normalized.get("deleted_node_id"))
        normalized["deleted_node_id"] = qualify_node_id(normalized["deleted_node_id"], authority=node_authority)
    if isinstance(normalized.get("node"), dict):
        normalized["node"] = _qualify_connector_node_payload(
            dict(normalized["node"]),
            connector_id=connector_id,
            node_authority=node_authority,
        )
    return normalized


def _qualify_connector_node_payload(
    payload: dict[str, object],
    *,
    connector_id: str,
    node_authority: str | None,
) -> dict[str, object]:
    if payload.get("id") is not None:
        payload["id"] = _connector_node_id(connector_id, payload.get("id"))
        payload["id"] = qualify_node_id(payload["id"], authority=node_authority)
    if payload.get("parent_id") is not None:
        payload["parent_id"] = _connector_node_id(connector_id, payload.get("parent_id"))
        payload["parent_id"] = qualify_optional_node_id(payload["parent_id"], authority=node_authority)
    elif payload.get("id") is not None:
        payload["parent_id"] = qualify_node_id(_connector_mount_node_id(connector_id), authority=node_authority)
    return payload


def _coerce_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"true", "1", "yes", "on"}:
        return True
    if normalized in {"false", "0", "no", "off"}:
        return False
    raise ValueError(f"Expected a boolean-compatible value, got {value!r}")


def _normalize_agent_response_progress_phase(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if not normalized:
        return "thinking"
    if normalized == "tool":
        normalized = "running_tools"
    if normalized == "tools":
        normalized = "running_tools"
    if normalized == "web":
        normalized = "searching_web"
    if normalized == "agent":
        normalized = "consulting_agent"
    if normalized in AGENT_RESPONSE_PROGRESS_PHASES:
        return normalized
    return "thinking"


def _normalize_agent_response_tool_event_type(value: object) -> str:
    normalized = str(value or "").strip().lower().replace("-", "_")
    if normalized in {"tool_call", "tool_result"}:
        return normalized
    return "tool_result"


def _format_agent_response_tool_trace_content(
    *,
    event_type: str,
    tool_name: str,
    arguments: dict[str, object],
    result: str,
) -> str:
    name = str(tool_name or "tool").strip() or "tool"
    if event_type == "tool_call":
        arguments_text = json.dumps(arguments or {}, ensure_ascii=False, indent=2, sort_keys=True)
        return f"**Tool call: `{name}`**\n\n```json\n{arguments_text}\n```"
    result_text = str(result or "").strip() or "(empty result)"
    return f"**Tool result: `{name}`**\n\n```text\n{result_text}\n```"


if __name__ == "__main__":
    raise SystemExit(main())
