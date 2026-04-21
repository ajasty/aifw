from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote
import uuid

from aiohttp import WSMsgType, web

from lib.node_refs import backend_authority, parse_node_ref
from lib.workspace_protocol.entities import Project, TreeNode
from lib.workspace_protocol.version import (
    PROTOCOL_VERSION_FIELD,
    PROTOCOL_VERSION_HEADER,
    WORKSPACE_PROTOCOL_VERSION,
    protocol_version_payload,
)
from lib.workspace_protocol.codec import serialize_tree_node


class DirectoryConnector:
    def __init__(self, *, root: Path, host: str, port: int, max_nodes: int = 2000) -> None:
        self.root = root.resolve()
        self.host = host
        self.port = int(port)
        self.max_nodes = int(max_nodes)
        self.project = Project(
            id=1,
            name=f"directory:{self.root.name or self.root}",
            description=str(self.root),
            default_model=None,
            default_response_profile=None,
            default_reasoning_effort=None,
            instruction_text="",
            instruction_mode="inherit",
            default_temperature=None,
            inherit_by_default=True,
            archived=False,
            created_at=self._timestamp(self.root),
            updated_at=self._timestamp(self.root),
        )

    @property
    def node_authority(self) -> str:
        return backend_authority(self.host, self.port)

    def health_payload(self) -> dict[str, object]:
        return {
            "ok": True,
            **protocol_version_payload(),
            "server": "aifw_directory_connector",
            "transport": "http_poll",
            "transports": ["http_poll", "websocket"],
            "websocket_path": "/ws",
            "auth_required": False,
            "no_auth": True,
            "root": str(self.root),
        }

    def dispatch(self, method: str, params: dict[str, object]) -> dict[str, object]:
        if method == "ping":
            return {"ok": True, **protocol_version_payload()}
        if method == "auth.status":
            return self._auth_status()
        if method == "workspace.load":
            return self._workspace_load()
        if method == "workspace.list":
            return self._workspace_list(params)
        if method == "workspace.get_node":
            return {"node": self._serialize_node(self._node_for_id(params.get("node_id")))}
        if method == "workspace.get_node_path":
            return {"path": [self._serialize_node(node) for node in self._node_path(params.get("node_id"))]}
        if method == "workspace.get_state_token":
            return {"token": self._state_token()}
        if method == "workspace.read_file":
            return self._read_file(params)
        if method.startswith("workspace.create") or method.startswith("workspace.update") or method.startswith("chat."):
            raise PermissionError("Directory connector is read-only.")
        raise ValueError(f"Unknown method: {method}")

    def _auth_status(self) -> dict[str, object]:
        return {
            "authenticated": True,
            "guest": True,
            "auth_required": False,
            "no_auth": True,
            "sqlite_allow_all_logins": False,
            "user_id": None,
            "login_name": "directory",
            "display_name": "Directory Connector",
            "user_role": "guest",
            **protocol_version_payload(),
        }

    def _workspace_load(self) -> dict[str, object]:
        nodes: list[TreeNode] = []
        stack = [self.root]
        while stack and len(nodes) < self.max_nodes:
            directory = stack.pop()
            children = self._safe_iterdir(directory)
            for index, child in enumerate(children):
                if len(nodes) >= self.max_nodes:
                    break
                node = self._node_for_path(child, sort_order=index)
                nodes.append(node)
                if child.is_dir():
                    stack.append(child)
        return {
            "projects": [asdict(self.project)],
            "tree_nodes": [self._serialize_node(node) for node in nodes],
            "conversations_by_tree_node": {},
        }

    def _workspace_list(self, params: dict[str, object]) -> dict[str, object]:
        requested_path = str(params.get("path") or params.get("node_id") or "/")
        directory = (
            self._node_path_from_value(params.get("node_id"))
            if params.get("node_id") is not None
            else self._path_for_display_path(requested_path)
        )
        if not directory.exists():
            raise LookupError(f"Path '{requested_path}' was not found.")
        if directory.is_file():
            return {
                "requested_path": requested_path,
                "resolved_path": requested_path,
                "current_node_id": self._qualify_id(self._id_for_path(directory)),
                "current_node_type": "file",
                "entries": [],
            }
        entries = []
        for index, child in enumerate(self._safe_iterdir(directory)):
            node = self._node_for_path(child, sort_order=index)
            entries.append(
                {
                    "node_id": self._qualify_id(node.id),
                    "project_id": 1,
                    "node_type": node.node_type,
                    "title": node.title,
                    "path": self._display_path(child),
                    "is_container": child.is_dir(),
                    "child_count": len(self._safe_iterdir(child)) if child.is_dir() else 0,
                    "conversation_id": None,
                    "remote_alias": None,
                    "local_alias": None,
                }
            )
        return {
            "requested_path": requested_path,
            "resolved_path": "/" if directory == self.root else self._display_path(directory),
            "current_node_id": None if directory == self.root else self._qualify_id(self._id_for_path(directory)),
            "current_node_type": "root" if directory == self.root else "category",
            "entries": entries,
        }

    def _read_file(self, params: dict[str, object]) -> dict[str, object]:
        max_bytes = int(params.get("max_bytes") or 65536)
        path = self._node_path_from_value(params.get("node_id") or params.get("path"))
        if not path.is_file():
            raise ValueError("workspace.read_file can only read file nodes.")
        data = path.read_bytes()[:max(0, max_bytes)]
        text = data.decode("utf-8", errors="replace")
        return {
            "node_id": self._qualify_id(self._id_for_path(path)),
            "path": self._display_path(path),
            "content": text,
            "truncated": path.stat().st_size > len(data),
            "read_only": True,
        }

    def _node_for_id(self, node_id: object) -> TreeNode:
        return self._node_for_path(self._node_path_from_value(node_id))

    def _node_path(self, node_id: object) -> list[TreeNode]:
        path = self._node_path_from_value(node_id)
        nodes: list[TreeNode] = []
        current = path
        while current != self.root:
            nodes.append(self._node_for_path(current))
            current = current.parent
        return list(reversed(nodes))

    def _node_path_from_value(self, value: object) -> Path:
        text = str(value or ".").strip() or "."
        if text == "/":
            text = "."
        try:
            ref = parse_node_ref(text, default_authority=self.node_authority)
        except ValueError:
            ref = None
        if ref is not None:
            if ref.authority and ref.authority != self.node_authority:
                raise ValueError(f"NodeRef belongs to backend '{ref.authority}', not '{self.node_authority}'.")
            text = ref.node_id
        rel = "." if text in {"", ".", "/"} else unquote(text).lstrip("/")
        path = (self.root / rel).resolve()
        self._ensure_under_root(path)
        return path

    def _path_for_display_path(self, value: str) -> Path:
        if not value or value.strip() == "/":
            return self.root
        current = self.root
        for segment in [part.strip() for part in value.split("/") if part.strip()]:
            matches = [child for child in self._safe_iterdir(current) if child.name.casefold() == segment.casefold()]
            if len(matches) != 1:
                raise LookupError(f"Path '{value}' was not found.")
            current = matches[0]
        return current

    def _node_for_path(self, path: Path, *, sort_order: int = 0) -> TreeNode:
        path = path.resolve()
        self._ensure_under_root(path)
        is_dir = path.is_dir()
        parent_id = None if path.parent == self.root else self._id_for_path(path.parent)
        return TreeNode(
            id=self._id_for_path(path),
            stable_id=f"node_dir_{hashlib.sha256(str(path).encode('utf-8')).hexdigest()[:24]}",
            project_id=1,
            parent_id=parent_id,
            node_type="category" if is_dir else "file",
            title=path.name or str(path),
            sort_order=sort_order,
            metadata_json={
                "connector": "directory",
                "read_only": True,
                "path": str(path),
                "remote_child_count": len(self._safe_iterdir(path)) if is_dir else 0,
                "size": path.stat().st_size if path.is_file() else None,
            },
            created_at=self._timestamp(path),
            updated_at=self._timestamp(path),
        )

    def _serialize_node(self, node: TreeNode) -> dict[str, object]:
        return serialize_tree_node(node, node_authority=self.node_authority)

    def _qualify_id(self, node_id: object) -> object:
        return serialize_tree_node(
            TreeNode(
                id=node_id,
                stable_id="",
                project_id=1,
                parent_id=None,
                node_type="file",
                title="",
                sort_order=0,
            ),
            node_authority=self.node_authority,
        )["id"]

    def _id_for_path(self, path: Path) -> str:
        if path.resolve() == self.root:
            return "."
        rel = path.resolve().relative_to(self.root).as_posix()
        return quote(rel, safe="/._-")

    def _display_path(self, path: Path) -> str:
        if path.resolve() == self.root:
            return "/"
        return " / ".join(path.resolve().relative_to(self.root).parts)

    def _safe_iterdir(self, path: Path) -> list[Path]:
        try:
            return sorted(path.iterdir(), key=lambda item: (not item.is_dir(), item.name.casefold()))
        except OSError:
            return []

    def _ensure_under_root(self, path: Path) -> None:
        try:
            path.relative_to(self.root)
        except ValueError as exc:
            raise PermissionError("Path escapes the connector root.") from exc

    def _state_token(self) -> str:
        try:
            latest = max((item.stat().st_mtime for item in self.root.rglob("*")), default=self.root.stat().st_mtime)
        except OSError:
            latest = 0.0
        return f"directory:{self.root}:{latest:.3f}"

    @staticmethod
    def _timestamp(path: Path) -> str:
        try:
            mtime = path.stat().st_mtime
        except OSError:
            mtime = 0.0
        return datetime.fromtimestamp(mtime, tz=UTC).isoformat(timespec="milliseconds")


class DirectoryConnectorServer:
    def __init__(self, connector: DirectoryConnector) -> None:
        self.connector = connector
        self._app = web.Application()
        self._app.router.add_get("/healthz", self._handle_health)
        self._app.router.add_post("/session/open", self._handle_session_open)
        self._app.router.add_post("/session/close", self._handle_session_close)
        self._app.router.add_post("/rpc", self._handle_rpc)
        self._app.router.add_get("/events", self._handle_events)
        self._app.router.add_get("/ws", self._handle_websocket)

    def run(self) -> None:
        web.run_app(self._app, host=self.connector.host, port=self.connector.port)

    async def _handle_health(self, request: web.Request) -> web.Response:
        del request
        return self._json(self.connector.health_payload())

    async def _handle_session_open(self, request: web.Request) -> web.Response:
        payload = await self._payload(request)
        self._require_protocol(payload.get(PROTOCOL_VERSION_FIELD))
        return self._json({"ok": True, "result": {"client_id": uuid.uuid4().hex, **protocol_version_payload()}})

    async def _handle_session_close(self, request: web.Request) -> web.Response:
        del request
        return self._json({"ok": True, "result": {}})

    async def _handle_events(self, request: web.Request) -> web.Response:
        del request
        return self._json({"ok": True, "events": []})

    async def _handle_rpc(self, request: web.Request) -> web.Response:
        request_id = None
        try:
            payload = await self._payload(request)
            request_id = payload.get("id")
            result = self.connector.dispatch(str(payload.get("method") or ""), dict(payload.get("params") or {}))
            return self._json({"type": "response", "id": request_id, "ok": True, "result": result})
        except Exception as exc:
            return self._json(
                {"type": "response", "id": request_id, "ok": False, "error": {"message": str(exc)}},
                status=400,
            )

    async def _handle_websocket(self, request: web.Request) -> web.StreamResponse:
        self._require_protocol(request.query.get(PROTOCOL_VERSION_FIELD) or request.headers.get(PROTOCOL_VERSION_HEADER))
        ws = web.WebSocketResponse(heartbeat=30.0)
        await ws.prepare(request)
        client_id = uuid.uuid4().hex
        await ws.send_str(json.dumps({"type": "event", "event": "server.ready", "data": {"client_id": client_id, **self.connector._auth_status()}}))
        async for message in ws:
            if message.type != WSMsgType.TEXT:
                continue
            request_id = None
            try:
                payload = json.loads(str(message.data or "{}"))
                request_id = payload.get("id")
                result = self.connector.dispatch(str(payload.get("method") or ""), dict(payload.get("params") or {}))
                response = {"type": "response", "id": request_id, "ok": True, "result": result}
            except Exception as exc:
                response = {"type": "response", "id": request_id, "ok": False, "error": {"message": str(exc)}}
            await ws.send_str(json.dumps(response))
        return ws

    async def _payload(self, request: web.Request) -> dict[str, object]:
        try:
            value = await request.json()
        except Exception as exc:
            raise ValueError("Request body must be JSON.") from exc
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    def _require_protocol(self, value: object) -> None:
        if int(value or 0) != WORKSPACE_PROTOCOL_VERSION:
            raise ValueError(f"Protocol version {WORKSPACE_PROTOCOL_VERSION} is required.")

    @staticmethod
    def _json(payload: dict[str, object], *, status: int = 200) -> web.Response:
        return web.json_response(payload, status=status)


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve a read-only directory as an AIFW connector backend.")
    parser.add_argument("root", type=Path, help="Directory to expose.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--max-nodes", type=int, default=2000)
    args = parser.parse_args()

    connector = DirectoryConnector(root=args.root, host=args.host, port=args.port, max_nodes=args.max_nodes)
    DirectoryConnectorServer(connector).run()


if __name__ == "__main__":
    main()
