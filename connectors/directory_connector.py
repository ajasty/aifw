from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import UTC, datetime
import hashlib
import json
import mimetypes
from pathlib import Path
import shutil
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


_CONTEXT_BY_EXTENSION = {
    ".bash": ("source.shell", "bash"),
    ".c": ("source.c", "c"),
    ".cc": ("source.cpp", "cpp"),
    ".cfg": ("text.config", "ini"),
    ".clj": ("source.clojure", "clojure"),
    ".cljs": ("source.clojure", "clojure"),
    ".cpp": ("source.cpp", "cpp"),
    ".cs": ("source.csharp", "csharp"),
    ".css": ("source.css", "css"),
    ".csv": ("data.csv", "csv"),
    ".cxx": ("source.cpp", "cpp"),
    ".dart": ("source.dart", "dart"),
    ".dockerfile": ("source.dockerfile", "dockerfile"),
    ".erl": ("source.erlang", "erlang"),
    ".ex": ("source.elixir", "elixir"),
    ".exs": ("source.elixir", "elixir"),
    ".fish": ("source.shell", "fish"),
    ".fs": ("source.fsharp", "fsharp"),
    ".fsx": ("source.fsharp", "fsharp"),
    ".go": ("source.go", "go"),
    ".h": ("source.c", "c"),
    ".hpp": ("source.cpp", "cpp"),
    ".hrl": ("source.erlang", "erlang"),
    ".htm": ("source.html", "html"),
    ".html": ("source.html", "html"),
    ".ini": ("text.config", "ini"),
    ".java": ("source.java", "java"),
    ".js": ("source.javascript", "javascript"),
    ".json": ("data.json", "json"),
    ".jsonl": ("data.jsonl", "jsonl"),
    ".jsx": ("source.jsx", "jsx"),
    ".kt": ("source.kotlin", "kotlin"),
    ".kts": ("source.kotlin", "kotlin"),
    ".less": ("source.less", "less"),
    ".lua": ("source.lua", "lua"),
    ".m": ("source.objective-c", "objective-c"),
    ".markdown": ("text.markdown", "markdown"),
    ".md": ("text.markdown", "markdown"),
    ".mm": ("source.objective-cpp", "objective-cpp"),
    ".php": ("source.php", "php"),
    ".pl": ("source.perl", "perl"),
    ".py": ("source.python", "python"),
    ".pyw": ("source.python", "python"),
    ".r": ("source.r", "r"),
    ".rb": ("source.ruby", "ruby"),
    ".rs": ("source.rust", "rust"),
    ".sass": ("source.sass", "sass"),
    ".scala": ("source.scala", "scala"),
    ".scss": ("source.scss", "scss"),
    ".sh": ("source.shell", "bash"),
    ".sql": ("source.sql", "sql"),
    ".svg": ("source.svg", "svg"),
    ".swift": ("source.swift", "swift"),
    ".toml": ("data.toml", "toml"),
    ".ts": ("source.typescript", "typescript"),
    ".tsx": ("source.tsx", "tsx"),
    ".txt": ("text.plain", "text"),
    ".xml": ("source.xml", "xml"),
    ".yaml": ("data.yaml", "yaml"),
    ".yml": ("data.yaml", "yaml"),
    ".zsh": ("source.shell", "zsh"),
}
_CONTEXT_BY_FILENAME = {
    ".gitignore": ("text.config", "gitignore"),
    "Dockerfile": ("source.dockerfile", "dockerfile"),
    "Makefile": ("source.makefile", "makefile"),
    "Rakefile": ("source.ruby", "ruby"),
    "go.mod": ("source.go", "go"),
    "go.sum": ("text.plain", "text"),
}
_TEXT_MIME_TYPES = {
    "application/javascript",
    "application/json",
    "application/ld+json",
    "application/toml",
    "application/typescript",
    "application/x-sh",
    "application/x-yaml",
    "application/xml",
    "image/svg+xml",
}


class DirectoryConnector:
    def __init__(
        self,
        *,
        root: Path,
        host: str,
        port: int,
        max_nodes: int = 2000,
        read_only: bool = True,
        max_write_bytes: int = 8 * 1024 * 1024,
    ) -> None:
        self.root = root.resolve()
        self.host = host
        self.port = int(port)
        self.max_nodes = int(max_nodes)
        self.read_only = bool(read_only)
        self.max_write_bytes = max(0, int(max_write_bytes))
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
            "read_only": self.read_only,
            "writable": not self.read_only,
            "supported_methods": self._supported_methods(),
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
        if method == "workspace.write_file":
            return self._write_file(params)
        if method == "workspace.create_category":
            return self._create_category(params)
        if method == "workspace.update_category_settings":
            return self._update_category_settings(params)
        if method == "workspace.move_node":
            return self._move_node(params)
        if method == "workspace.delete_node":
            return self._delete_node(params)
        if method.startswith("workspace.create") or method.startswith("workspace.update") or method.startswith("chat."):
            raise PermissionError("Directory connector does not support this workspace method.")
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
            "read_only": self.read_only,
            "writable": not self.read_only,
            **protocol_version_payload(),
        }

    def _supported_methods(self) -> list[str]:
        methods = [
            "auth.status",
            "workspace.load",
            "workspace.list",
            "workspace.get_node",
            "workspace.get_node_path",
            "workspace.get_state_token",
            "workspace.read_file",
        ]
        if not self.read_only:
            methods.extend(
                [
                    "workspace.write_file",
                    "workspace.create_category",
                    "workspace.update_category_settings",
                    "workspace.move_node",
                    "workspace.delete_node",
                ]
            )
        return methods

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
                    "metadata_json": dict(node.metadata_json),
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
        context_metadata = _file_context_metadata(path, sample=data)
        return {
            "node_id": self._qualify_id(self._id_for_path(path)),
            "path": self._display_path(path),
            "content": text,
            "truncated": path.stat().st_size > len(data),
            "read_only": self.read_only,
            "context_type": context_metadata["context_type"],
            "mime_type": context_metadata["mime_type"],
            "language": context_metadata.get("language", ""),
            "metadata_json": context_metadata,
        }

    def _write_file(self, params: dict[str, object]) -> dict[str, object]:
        self._require_writable()
        content = _require_str(params, "content")
        encoded = content.encode("utf-8")
        if len(encoded) > self.max_write_bytes:
            raise ValueError(f"File content exceeds max_write_bytes ({self.max_write_bytes}).")
        path = self._write_file_path(params)
        if path.exists() and path.is_dir():
            raise ValueError("workspace.write_file cannot replace a directory.")
        if not path.parent.exists():
            if bool(params.get("create_parent_directories")):
                path.parent.mkdir(parents=True, exist_ok=True)
                self._ensure_under_root(path.parent)
            else:
                raise LookupError(f"Parent directory '{self._display_path(path.parent)}' was not found.")
        if not path.parent.is_dir():
            raise ValueError("File parent must be a directory.")
        path.write_text(content, encoding="utf-8")
        result = self._read_file(
            {
                "node_id": self._id_for_path(path),
                "max_bytes": int(params.get("max_bytes") or 65536),
            }
        )
        result["written"] = True
        result["node"] = self._serialize_node(self._node_for_path(path))
        return result

    def _create_category(self, params: dict[str, object]) -> dict[str, object]:
        self._require_writable()
        parent = self._parent_directory_from_params(params)
        name = _safe_child_name(params.get("title") or params.get("name"), label="Category title")
        path = (parent / name).resolve()
        self._ensure_under_root(path)
        if path.exists():
            raise FileExistsError(f"Path '{self._display_path(path)}' already exists.")
        path.mkdir()
        return {"node": self._serialize_node(self._node_for_path(path))}

    def _update_category_settings(self, params: dict[str, object]) -> dict[str, object]:
        self._require_writable()
        path = self._node_path_from_value(params.get("node_id"))
        if path == self.root:
            raise ValueError("The connector root cannot be renamed.")
        if not path.is_dir():
            raise ValueError("workspace.update_category_settings can only rename directory nodes.")
        name = _safe_child_name(params.get("title") or params.get("name"), label="Category title")
        target = (path.parent / name).resolve()
        self._ensure_under_root(target)
        if target != path and target.exists():
            raise FileExistsError(f"Path '{self._display_path(target)}' already exists.")
        if target != path:
            path.rename(target)
        return {"node": self._serialize_node(self._node_for_path(target))}

    def _move_node(self, params: dict[str, object]) -> dict[str, object]:
        self._require_writable()
        source = self._node_path_from_value(params.get("node_id"))
        if source == self.root:
            raise ValueError("The connector root cannot be moved.")
        parent = self._parent_directory_from_value(params.get("new_parent_id"))
        target = (parent / source.name).resolve()
        self._ensure_under_root(target)
        if target.exists():
            raise FileExistsError(f"Path '{self._display_path(target)}' already exists.")
        shutil.move(str(source), str(target))
        return {"node": self._serialize_node(self._node_for_path(target))}

    def _delete_node(self, params: dict[str, object]) -> dict[str, object]:
        self._require_writable()
        path = self._node_path_from_value(params.get("node_id"))
        if path == self.root:
            raise ValueError("The connector root cannot be deleted.")
        deleted_node_id = self._qualify_id(self._id_for_path(path))
        if path.is_dir():
            shutil.rmtree(path)
        elif path.is_file():
            path.unlink()
        else:
            raise LookupError(f"Path '{self._display_path(path)}' was not found.")
        return {"deleted_node_id": deleted_node_id}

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

    def _write_file_path(self, params: dict[str, object]) -> Path:
        if params.get("node_id") is not None or params.get("path") is not None:
            value = params.get("node_id") if params.get("node_id") is not None else params.get("path")
            path = self._node_path_from_value(value)
            self._ensure_under_root(path)
            return path
        parent = self._parent_directory_from_params(params)
        name = _safe_child_name(params.get("title") or params.get("filename") or params.get("name"), label="File title")
        path = (parent / name).resolve()
        self._ensure_under_root(path)
        return path

    def _parent_directory_from_params(self, params: dict[str, object]) -> Path:
        for key in ("parent_node_id", "selected_node_id", "parent", "node_id"):
            if key in params:
                return self._parent_directory_from_value(params.get(key))
        return self.root

    def _parent_directory_from_value(self, value: object) -> Path:
        if _is_root_parent_ref(value):
            return self.root
        path = self._node_path_from_value(value)
        if not path.exists():
            raise LookupError(f"Path '{self._display_path(path)}' was not found.")
        if not path.is_dir():
            raise ValueError("Parent must be a directory node.")
        return path

    def _require_writable(self) -> None:
        if self.read_only:
            raise PermissionError("Directory connector is read-only. Start it with --writable to enable writes.")

    def _node_for_path(self, path: Path, *, sort_order: int = 0) -> TreeNode:
        path = path.resolve()
        self._ensure_under_root(path)
        is_dir = path.is_dir()
        parent_id = None if path.parent == self.root else self._id_for_path(path.parent)
        metadata_json = {
            "connector": "directory",
            "read_only": self.read_only,
            "path": str(path),
            "remote_child_count": len(self._safe_iterdir(path)) if is_dir else 0,
            "size": path.stat().st_size if path.is_file() else None,
        }
        if path.is_file():
            metadata_json.update(_file_context_metadata(path))
        return TreeNode(
            id=self._id_for_path(path),
            stable_id=f"node_dir_{hashlib.sha256(str(path).encode('utf-8')).hexdigest()[:24]}",
            project_id=1,
            parent_id=parent_id,
            node_type="category" if is_dir else "file",
            title=path.name or str(path),
            sort_order=sort_order,
            metadata_json=metadata_json,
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


def _file_context_metadata(path: Path, *, sample: bytes | None = None) -> dict[str, object]:
    mime_type, mime_encoding = mimetypes.guess_type(path.name)
    mime_type = mime_type or "application/octet-stream"
    context_type, language = _context_for_path(path)
    is_known_text = _is_text_context(context_type) or _is_text_mime_type(mime_type)
    if not is_known_text and sample is not None and _looks_like_text(sample):
        context_type = "text.plain"
        language = "text"
        is_known_text = True
        if mime_type == "application/octet-stream":
            mime_type = "text/plain"
    if not is_known_text:
        context_type = "binary"
        language = ""
    metadata: dict[str, object] = {
        "context_type": context_type,
        "mime_type": mime_type,
        "is_text": is_known_text,
    }
    if language:
        metadata["language"] = language
    if mime_encoding:
        metadata["mime_encoding"] = mime_encoding
    if is_known_text:
        metadata["text_encoding"] = "utf-8"
    return metadata


def _context_for_path(path: Path) -> tuple[str, str]:
    filename_context = _CONTEXT_BY_FILENAME.get(path.name)
    if filename_context is not None:
        return filename_context
    suffix_context = _CONTEXT_BY_EXTENSION.get(path.suffix.lower())
    if suffix_context is not None:
        return suffix_context
    return "text.plain" if _is_text_mime_type(mimetypes.guess_type(path.name)[0] or "") else "binary", ""


def _is_text_context(context_type: str) -> bool:
    return context_type.startswith(("data.", "source.", "text."))


def _is_text_mime_type(mime_type: str) -> bool:
    return mime_type.startswith("text/") or mime_type in _TEXT_MIME_TYPES


def _looks_like_text(sample: bytes) -> bool:
    if not sample:
        return True
    if b"\x00" in sample:
        return False
    try:
        sample.decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def _require_str(params: dict[str, object], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str):
        raise ValueError(f"{key} is required.")
    return value


def _safe_child_name(value: object, *, label: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError(f"{label} is required.")
    if name in {".", ".."} or "/" in name or "\\" in name:
        raise ValueError(f"{label} must be a single filesystem name.")
    return name


def _is_root_parent_ref(value: object) -> bool:
    if value is None:
        return True
    text = str(value).strip()
    if text in {"", ".", "/", "0"}:
        return True
    try:
        ref = parse_node_ref(text)
    except ValueError:
        return False
    return ref.node_id.strip() in {"", ".", "/"}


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
    parser = argparse.ArgumentParser(description="Serve a directory as an AIFW connector backend.")
    parser.add_argument("root", type=Path, help="Directory to expose.")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=9100)
    parser.add_argument("--max-nodes", type=int, default=2000)
    parser.add_argument("--writable", action="store_true", help="Allow file writes, directory creation, moves, and deletes.")
    parser.add_argument("--max-write-bytes", type=int, default=8 * 1024 * 1024)
    args = parser.parse_args()

    connector = DirectoryConnector(
        root=args.root,
        host=args.host,
        port=args.port,
        max_nodes=args.max_nodes,
        read_only=not args.writable,
        max_write_bytes=args.max_write_bytes,
    )
    DirectoryConnectorServer(connector).run()


if __name__ == "__main__":
    main()
