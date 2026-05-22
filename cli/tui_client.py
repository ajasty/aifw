from __future__ import annotations

import argparse
import curses
import getpass
import sys
import textwrap
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit


PACKAGE_ROOT = Path(__file__).resolve().parents[1]
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

try:
    from lib.runtime_config import BACKEND_DEFAULT_HOST, BACKEND_DEFAULT_PORT
except ModuleNotFoundError:
    BACKEND_DEFAULT_HOST = "127.0.0.1"
    BACKEND_DEFAULT_PORT = 8765

from backend.config import load_workspace_backend_config
from lib.conversation_locator import (
    ResolvedConversation,
    format_ambiguous_conversations,
    normalize_conversation_path,
    resolve_conversation,
)
from lib.workspace_transport.headless import ExecutorJSONConnection


DEFAULT_HISTORY_LIMIT = 200
MAX_INPUT_HISTORY = 200
MAX_BUFFER_ITEMS = 2000


@dataclass(slots=True, frozen=True)
class ServerTarget:
    host: str
    port: int

    @property
    def label(self) -> str:
        return f"{self.host}:{self.port}"


@dataclass(slots=True)
class BufferItem:
    text: str
    key: str = ""


class InputHistory:
    def __init__(self, *, max_items: int = MAX_INPUT_HISTORY) -> None:
        self._max_items = max(1, int(max_items))
        self._items: list[str] = []
        self._index: int | None = None
        self._draft = ""

    def record(self, value: str) -> None:
        text = str(value or "").strip()
        if not text:
            return
        if not self._items or self._items[-1] != text:
            self._items.append(text)
            if len(self._items) > self._max_items:
                self._items = self._items[-self._max_items :]
        self.reset()

    def previous(self, current: str) -> str:
        if not self._items:
            return current
        if self._index is None:
            self._draft = current
            self._index = len(self._items) - 1
        else:
            self._index = max(0, self._index - 1)
        return self._items[self._index]

    def next(self, current: str) -> str:
        if self._index is None:
            return current
        if self._index >= len(self._items) - 1:
            draft = self._draft
            self.reset()
            return draft
        self._index += 1
        return self._items[self._index]

    def reset(self) -> None:
        self._index = None
        self._draft = ""


class WorkspaceTreeIndex:
    def __init__(self, workspace_payload: dict[str, object]) -> None:
        self._nodes = [
            dict(node)
            for node in workspace_payload.get("tree_nodes", [])
            if isinstance(node, dict) and node.get("id") is not None
        ]
        self._node_by_id = {_node_key(node.get("id")): node for node in self._nodes}
        self._children_by_parent: dict[str, list[dict[str, object]]] = {}
        for node in self._nodes:
            parent_key = _node_key(node.get("parent_id"))
            if parent_key:
                self._children_by_parent.setdefault(parent_key, []).append(node)
        self._conversation_by_node_id = {
            _node_key(node_id): dict(conversation)
            for node_id, conversation in dict(workspace_payload.get("conversations_by_tree_node", {})).items()
            if isinstance(conversation, dict)
        }
        self._overlay_children_by_target_id = self._build_alias_overlay_children()
        for children in self._children_by_parent.values():
            children.sort(key=_workspace_node_sort_key)

    def browse(self, path: str) -> dict[str, object]:
        requested_path = normalize_browse_path(path)
        segments = _split_workspace_path(requested_path)
        if not segments:
            return self._browse_payload(
                requested_path=requested_path,
                resolved_path="/",
                current_node=None,
                current_node_type="root",
                entries=self._root_nodes(),
            )

        current: dict[str, object] | None = None
        current_children = self._root_nodes()
        traversed: list[dict[str, object]] = []
        for segment in segments:
            current = self._resolve_child(segment, current_children, requested_path)
            traversed.append(current)
            seen_ids = {_node_key(node.get("id")) for node in traversed}
            current_children = self.projected_children(current, seen_node_ids=seen_ids)
        assert current is not None
        resolved_path = " / ".join(
            str(node.get("title") or "").strip()
            for node in traversed
            if str(node.get("title") or "").strip()
        )
        return self._browse_payload(
            requested_path=requested_path,
            resolved_path=resolved_path,
            current_node=current,
            current_node_type=str(current.get("node_type") or ""),
            entries=current_children if _node_is_container(current) else [],
        )

    def conversation_candidates(self) -> list[ResolvedConversation]:
        candidates: list[ResolvedConversation] = []
        for root in self._root_nodes():
            self._collect_conversation_candidates(
                root,
                path_parts=[],
                candidates=candidates,
                seen_node_ids=set(),
            )
        return candidates

    def projected_children(
        self,
        node: dict[str, object],
        *,
        seen_node_ids: set[str] | None = None,
    ) -> list[dict[str, object]]:
        node_id = _node_key(node.get("id"))
        seen = set(seen_node_ids or set())
        children = list(self._children_by_parent.get(node_id, []))
        target_id = _local_alias_target_id(node)
        if target_id and target_id not in seen:
            target = self._node_by_id.get(target_id)
            if target is not None:
                children.extend(self._source_children(target, seen_node_ids={*seen, node_id}))
        children.extend(self._overlay_children_by_target_id.get(node_id, []))
        return _dedupe_and_sort_nodes(children)

    def _source_children(
        self,
        node: dict[str, object],
        *,
        seen_node_ids: set[str],
    ) -> list[dict[str, object]]:
        node_id = _node_key(node.get("id"))
        if node_id in seen_node_ids:
            return []
        children = list(self._children_by_parent.get(node_id, []))
        children.extend(self._overlay_children_by_target_id.get(node_id, []))
        target_id = _local_alias_target_id(node)
        if target_id and target_id not in seen_node_ids:
            target = self._node_by_id.get(target_id)
            if target is not None:
                children.extend(self._source_children(target, seen_node_ids={*seen_node_ids, node_id}))
        return _dedupe_and_sort_nodes(children)

    def _root_nodes(self) -> list[dict[str, object]]:
        node_ids = set(self._node_by_id)
        roots = [
            node
            for node in self._nodes
            if not _node_key(node.get("parent_id")) or _node_key(node.get("parent_id")) not in node_ids
        ]
        return _dedupe_and_sort_nodes(roots)

    def _browse_payload(
        self,
        *,
        requested_path: str,
        resolved_path: str,
        current_node: dict[str, object] | None,
        current_node_type: str,
        entries: list[dict[str, object]],
    ) -> dict[str, object]:
        return {
            "requested_path": requested_path,
            "resolved_path": resolved_path,
            "current_node_id": current_node.get("id") if current_node is not None else None,
            "current_node_type": current_node_type,
            "entries": [self._browse_entry(node) for node in entries],
        }

    def _browse_entry(self, node: dict[str, object]) -> dict[str, object]:
        children = self.projected_children(node, seen_node_ids={_node_key(node.get("id"))})
        metadata = node.get("metadata_json")
        metadata_payload = metadata if isinstance(metadata, dict) else {}
        remote_child_count = _safe_int(metadata_payload.get("remote_child_count"), default=0) or 0
        conversation = self._conversation_by_node_id.get(_node_key(node.get("id")))
        return {
            "node_id": node.get("id"),
            "project_id": node.get("project_id"),
            "node_type": str(node.get("node_type") or ""),
            "title": str(node.get("title") or ""),
            "path": str(metadata_payload.get("path") or node.get("title") or ""),
            "is_container": _node_is_container(node),
            "child_count": max(len(children), remote_child_count),
            "conversation_id": _safe_int(conversation.get("id")) if conversation is not None else None,
            "remote_alias": node.get("remote_alias"),
            "local_alias": node.get("local_alias"),
            "metadata_json": metadata_payload,
        }

    def _collect_conversation_candidates(
        self,
        node: dict[str, object],
        *,
        path_parts: list[str],
        candidates: list[ResolvedConversation],
        seen_node_ids: set[str],
    ) -> None:
        node_id = _node_key(node.get("id"))
        title = str(node.get("title") or "").strip()
        next_path_parts = [*path_parts, title] if title else list(path_parts)
        conversation = self._conversation_by_node_id.get(node_id)
        if conversation is not None and conversation.get("id") is not None:
            candidates.append(
                ResolvedConversation(
                    conversation_id=int(conversation["id"]),
                    title=str(conversation.get("title") or title),
                    path_label=" / ".join(next_path_parts),
                )
            )
        if node_id in seen_node_ids:
            return
        for child in self.projected_children(node, seen_node_ids={*seen_node_ids, node_id}):
            self._collect_conversation_candidates(
                child,
                path_parts=next_path_parts,
                candidates=candidates,
                seen_node_ids={*seen_node_ids, node_id},
            )

    def _build_alias_overlay_children(self) -> dict[str, list[dict[str, object]]]:
        overlay: dict[str, list[dict[str, object]]] = {}
        for node in self._nodes:
            target_id = _local_alias_target_id(node)
            if not target_id:
                continue
            alias_children = list(self._children_by_parent.get(_node_key(node.get("id")), []))
            if alias_children:
                overlay.setdefault(target_id, []).extend(alias_children)
        return overlay

    @staticmethod
    def _resolve_child(
        title: str,
        candidates: list[dict[str, object]],
        requested_path: str,
    ) -> dict[str, object]:
        matches = [
            node
            for node in candidates
            if str(node.get("title") or "").strip().casefold() == title.strip().casefold()
        ]
        if not matches:
            raise LookupError(f"Path '{requested_path}' was not found.")
        match_ids = {_node_key(node.get("id")) for node in matches}
        if len(match_ids) > 1:
            raise LookupError(f"Path segment '{title}' is ambiguous.")
        return matches[0]


def parse_server_target(
    value: str,
    *,
    default_host: str = BACKEND_DEFAULT_HOST,
    default_port: int = BACKEND_DEFAULT_PORT,
) -> ServerTarget:
    text = str(value or "").strip()
    if not text:
        return ServerTarget(host=default_host, port=int(default_port))

    if "://" in text:
        parsed = urlsplit(text)
        if not parsed.hostname:
            raise ValueError(f"Invalid backend address: {value!r}")
        return ServerTarget(host=parsed.hostname, port=int(parsed.port or default_port))

    if text.startswith("[") and "]" in text:
        host, _, suffix = text[1:].partition("]")
        port_text = suffix[1:] if suffix.startswith(":") else ""
        return ServerTarget(host=host, port=int(port_text or default_port))

    if text.count(":") == 1:
        host, port_text = text.rsplit(":", 1)
        return ServerTarget(host=host or default_host, port=int(port_text or default_port))

    return ServerTarget(host=text, port=int(default_port))


def normalize_browse_path(value: str) -> str:
    text = str(value or "").strip()
    if not text or text == "/":
        return "/"
    return " / ".join(part.strip() for part in text.strip("/").split("/") if part.strip())


def alias_aware_browse_workspace(workspace_payload: dict[str, object], path: str) -> dict[str, object]:
    return WorkspaceTreeIndex(workspace_payload).browse(path)


def resolve_alias_aware_conversation(
    workspace_payload: dict[str, object],
    *,
    conversation_id: int | None,
    conversation_ref: str | None,
) -> ResolvedConversation:
    candidates = WorkspaceTreeIndex(workspace_payload).conversation_candidates()
    if conversation_id is not None:
        for candidate in candidates:
            if candidate.conversation_id == conversation_id:
                return candidate
        return resolve_conversation(
            workspace_payload,
            conversation_id=conversation_id,
            conversation_ref=None,
        )

    ref = str(conversation_ref or "").strip()
    if not ref:
        raise RuntimeError("A conversation name or path is required.")
    if ref.isdigit():
        return resolve_alias_aware_conversation(
            workspace_payload,
            conversation_id=int(ref),
            conversation_ref=None,
        )

    normalized_ref_path = normalize_conversation_path(ref)
    exact_path = [
        candidate
        for candidate in candidates
        if normalize_conversation_path(candidate.path_label) == normalized_ref_path
    ]
    if len(exact_path) == 1:
        return exact_path[0]
    if len(exact_path) > 1:
        raise RuntimeError(format_ambiguous_conversations("path", exact_path))

    exact_title_by_conversation_id: dict[int, ResolvedConversation] = {}
    for candidate in candidates:
        if candidate.title.casefold() == ref.casefold():
            exact_title_by_conversation_id.setdefault(candidate.conversation_id, candidate)
    exact_title = list(exact_title_by_conversation_id.values())
    if len(exact_title) == 1:
        return exact_title[0]
    if len(exact_title) > 1:
        raise RuntimeError(format_ambiguous_conversations("title", exact_title))

    title_matches = _unique_conversation_candidates(
        candidate
        for candidate in candidates
        if _search_text_matches(ref, candidate.title)
    )
    if len(title_matches) == 1:
        return title_matches[0]
    if len(title_matches) > 1:
        raise RuntimeError(format_ambiguous_conversations("search", title_matches))

    path_matches = _unique_conversation_candidates(
        candidate
        for candidate in candidates
        if _search_text_matches(ref, candidate.path_label)
    )
    if len(path_matches) == 1:
        return path_matches[0]
    if len(path_matches) > 1:
        raise RuntimeError(format_ambiguous_conversations("search", path_matches))

    return resolve_conversation(
        workspace_payload,
        conversation_id=None,
        conversation_ref=conversation_ref,
    )


def format_browse_listing(payload: dict[str, object]) -> list[str]:
    requested = str(payload.get("requested_path") or "/")
    resolved = str(payload.get("resolved_path") or requested or "/")
    node_type = str(payload.get("current_node_type") or "root")
    entries = [entry for entry in payload.get("entries", []) if isinstance(entry, dict)]
    lines = [f"Listing {resolved or '/'} [{node_type}]"]
    if not entries:
        lines.append("  (empty)")
        return lines
    for entry in entries:
        title = str(entry.get("title") or "(untitled)")
        entry_type = str(entry.get("node_type") or "node")
        is_container = bool(entry.get("is_container"))
        child_count = _safe_int(entry.get("child_count"), default=0)
        conversation_id = entry.get("conversation_id")
        suffix = "/" if is_container else ""
        detail_parts: list[str] = []
        if conversation_id is not None:
            detail_parts.append(f"conversation {conversation_id}")
        if is_container:
            detail_parts.append(f"{child_count} child{'ren' if child_count != 1 else ''}")
        detail = f" ({', '.join(detail_parts)})" if detail_parts else ""
        lines.append(f"  {entry_type:<13} {title}{suffix}{detail}")
    return lines


def message_display_name(message: dict[str, object]) -> str:
    structured = message.get("content_structured_json")
    structured_payload = structured if isinstance(structured, dict) else {}
    participant_kind = str(structured_payload.get("participant_kind") or "").strip().lower()
    participant_name = str(structured_payload.get("participant_name") or "").strip()
    role = str(message.get("role") or "message").strip().lower()
    if participant_kind == "human":
        return participant_name or "human"
    if participant_kind == "agent":
        return participant_name or str(message.get("agent_name_snapshot") or "").strip() or "agent"
    if role == "assistant":
        return str(message.get("agent_name_snapshot") or "").strip() or "assistant"
    if role == "agent":
        return str(message.get("agent_name_snapshot") or "").strip() or "agent"
    if role == "user":
        return str(message.get("identity_display_name_snapshot") or "").strip() or "human"
    return role or "message"


def format_message(message: dict[str, object], *, private: bool = False) -> str:
    timestamp = _format_message_time(message.get("created_at"))
    name = message_display_name(message)
    status = str(message.get("status") or "complete").strip().lower()
    marker = "private " if private else ""
    status_suffix = " ..." if status == "streaming" else ""
    prefix = f"{timestamp} <{marker}{name}>{status_suffix} "
    content = str(message.get("content_markdown") or "").rstrip()
    if not content:
        return prefix.rstrip()
    lines = content.splitlines()
    return "\n".join([f"{prefix}{lines[0]}", *[f"{' ' * len(prefix)}{line}" for line in lines[1:]]])


class WorkspaceTUI:
    def __init__(
        self,
        *,
        connection: ExecutorJSONConnection,
        target: ServerTarget,
        auth_status: dict[str, object],
        initial_channel: str = "",
        history_limit: int = DEFAULT_HISTORY_LIMIT,
    ) -> None:
        self._connection = connection
        self._target = target
        self._auth_status = dict(auth_status)
        self._history_limit = max(1, int(history_limit))
        self._items: list[BufferItem] = []
        self._message_indexes: dict[int, int] = {}
        self._current_conversation_id: int | None = None
        self._current_path_label = ""
        self._current_title = ""
        self._current_snapshot: dict[str, object] | None = None
        self._active_stream_id: str | None = None
        self._input = ""
        self._cursor = 0
        self._input_history = InputHistory()
        self._scroll_offset = 0
        self._running = True
        self._last_render_key: tuple[int, int, int, str, str] | None = None
        self._initial_channel = initial_channel.strip()

    def run(self, stdscr) -> None:
        try:
            curses.curs_set(1)
        except curses.error:
            pass
        try:
            curses.use_default_colors()
        except curses.error:
            pass
        stdscr.keypad(True)
        stdscr.nodelay(True)
        self._append_status(f"Connected to {self._target.label} as {self._display_login()}.")
        self._append_status("Use !list, !list <path>, !join <path-or-id>, !help, or type a room message.")
        if self._initial_channel:
            try:
                self._join(self._initial_channel)
            except Exception as exc:
                self._append_status(f"Error: {exc}")

        while self._running:
            self._drain_events()
            self._handle_keys(stdscr)
            self._render(stdscr)
            time.sleep(0.03)

    def _display_login(self) -> str:
        return (
            str(self._auth_status.get("display_name") or "").strip()
            or str(self._auth_status.get("login_name") or "").strip()
            or "guest"
        )

    def _handle_keys(self, stdscr) -> None:
        while True:
            try:
                key = stdscr.getch()
            except curses.error:
                return
            if key == -1:
                return
            if key in (3, 4):
                self._running = False
                return
            if key in (10, 13, curses.KEY_ENTER):
                submitted = self._input
                self._input = ""
                self._cursor = 0
                self._handle_submit(submitted)
                continue
            if key in (curses.KEY_BACKSPACE, 127, 8):
                if self._cursor > 0:
                    self._input = self._input[: self._cursor - 1] + self._input[self._cursor :]
                    self._cursor -= 1
                continue
            if key == curses.KEY_DC:
                if self._cursor < len(self._input):
                    self._input = self._input[: self._cursor] + self._input[self._cursor + 1 :]
                continue
            if key == curses.KEY_LEFT:
                self._cursor = max(0, self._cursor - 1)
                continue
            if key == curses.KEY_RIGHT:
                self._cursor = min(len(self._input), self._cursor + 1)
                continue
            if key == curses.KEY_HOME:
                self._cursor = 0
                continue
            if key == curses.KEY_END:
                self._cursor = len(self._input)
                continue
            if key == curses.KEY_UP:
                self._replace_input(self._input_history.previous(self._input))
                continue
            if key == curses.KEY_DOWN:
                self._replace_input(self._input_history.next(self._input))
                continue
            if key == curses.KEY_PPAGE:
                height, _ = stdscr.getmaxyx()
                self._scroll_offset += max(5, height - 4)
                continue
            if key == curses.KEY_NPAGE:
                height, _ = stdscr.getmaxyx()
                self._scroll_offset = max(0, self._scroll_offset - max(5, height - 4))
                continue
            if key == 21:
                self._input = ""
                self._cursor = 0
                continue
            if 0 <= key <= 255:
                char = chr(key)
                if char.isprintable():
                    self._input = self._input[: self._cursor] + char + self._input[self._cursor :]
                    self._cursor += 1

    def _handle_submit(self, text: str) -> None:
        value = text.strip()
        if not value:
            return
        self._input_history.record(value)
        if value.startswith("!"):
            self._handle_command(value)
            return
        try:
            self._send_room_message(value)
        except Exception as exc:
            self._append_status(f"Error: {exc}")

    def _handle_command(self, command_line: str) -> None:
        command, _, rest = command_line.partition(" ")
        command = command.lower()
        args = rest.strip()
        try:
            if command in {"!quit", "!exit"}:
                self._running = False
            elif command == "!help":
                self._append_help()
            elif command == "!list":
                self._list_path(args)
            elif command == "!join":
                self._join(args)
            elif command == "!where":
                self._append_status(self._current_path_label or "No conversation joined.")
            elif command == "!refresh":
                self._refresh_snapshot(reset=False)
            elif command == "!request":
                self._request_agent_response(args)
            elif command == "!stop":
                self._stop_stream()
            else:
                self._append_status(f"Unknown command: {command}. Try !help.")
        except Exception as exc:
            self._append_status(f"Error: {exc}")

    def _append_help(self) -> None:
        for line in [
            "Commands:",
            "  !list                 list root categories/conversations",
            "  !list <path>          list one category deeper, e.g. !list Me / Research",
            "  !join <path-or-id>    join a conversation by path, title, or conversation id",
            "  !request [message]    ask the active backend-managed agent to respond",
            "  !stop                 stop the active backend-managed response stream",
            "  !refresh              reload the current conversation",
            "  !where                show the current conversation path",
            "  !quit                 leave the client",
        ]:
            self._append_status(line)

    def _list_path(self, path_text: str) -> None:
        path = normalize_browse_path(path_text)
        workspace = self._connection.request("workspace.load", timeout=30.0)
        try:
            payload = alias_aware_browse_workspace(workspace, path)
        except LookupError as exc:
            if "ambiguous" in str(exc).casefold():
                raise
            payload = self._connection.request("workspace.list", {"path": path}, timeout=30.0)
        for line in format_browse_listing(payload):
            self._append_status(line)

    def _join(self, conversation_ref: str) -> None:
        ref = conversation_ref.strip()
        if not ref:
            self._append_status("Usage: !join <conversation path-or-id>")
            return
        workspace = self._connection.request("workspace.load", timeout=30.0)
        resolved = resolve_alias_aware_conversation(
            workspace,
            conversation_id=int(ref) if ref.isdigit() else None,
            conversation_ref=None if ref.isdigit() else ref,
        )
        self._current_conversation_id = resolved.conversation_id
        self._current_path_label = resolved.path_label
        self._current_title = resolved.title
        try:
            self._connection.request(
                "conversation.subscription.set",
                {"conversation_id": resolved.conversation_id, "subscribed": True},
                timeout=10.0,
            )
        except Exception:
            pass
        self._refresh_snapshot(reset=True)

    def _refresh_snapshot(self, *, reset: bool) -> None:
        if self._current_conversation_id is None:
            self._append_status("No conversation joined.")
            return
        snapshot = self._connection.request(
            "conversation.get_snapshot",
            {"conversation_id": self._current_conversation_id},
            timeout=30.0,
        )
        self._current_snapshot = snapshot
        conversation = snapshot.get("conversation")
        if isinstance(conversation, dict):
            self._current_title = str(conversation.get("title") or self._current_title)
        path = snapshot.get("path")
        if isinstance(path, list):
            labels = [str(node.get("title") or "").strip() for node in path if isinstance(node, dict)]
            self._current_path_label = " / ".join(label for label in labels if label) or self._current_path_label
        if reset:
            self._items.clear()
            self._message_indexes.clear()
            self._append_status(f"Joined {self._current_path_label or self._current_title}.")
        messages = [message for message in snapshot.get("messages", []) if isinstance(message, dict)]
        if reset and len(messages) > self._history_limit:
            skipped = len(messages) - self._history_limit
            self._append_status(f"Showing latest {self._history_limit} messages; {skipped} older omitted.")
            messages = messages[-self._history_limit :]
        loaded_message_ids = set(self._message_indexes)
        max_loaded_message_id = max(loaded_message_ids, default=0)
        for message in messages:
            message_id = _message_id(message)
            if reset or message_id is None or message_id in loaded_message_ids or message_id > max_loaded_message_id:
                self._append_or_update_message(message)

    def _send_room_message(self, text: str) -> None:
        if self._current_conversation_id is None:
            self._append_status("Join a conversation first with !join <path-or-id>.")
            return
        payload = self._connection.request(
            "chat.append_message",
            {"conversation_id": self._current_conversation_id, "text": text},
            timeout=30.0,
        )
        command = str(payload.get("command") or "").strip()
        if command:
            self._append_status(str(payload.get("message") or f"{command} completed."))
            return
        message = payload.get("user_message")
        if isinstance(message, dict):
            self._append_or_update_message(message)

    def _request_agent_response(self, text: str) -> None:
        if self._current_conversation_id is None:
            self._append_status("Join a conversation first with !join <path-or-id>.")
            return
        if text.strip():
            self._send_room_message(text.strip())
        if self._current_snapshot is None:
            self._refresh_snapshot(reset=False)
        snapshot = self._current_snapshot or {}
        agent_id = _active_agent_id(snapshot)
        if agent_id is None:
            self._append_status("This conversation does not have an active backend-managed agent.")
            return
        payload = self._connection.request(
            "chat.respond_as_agent",
            {"conversation_id": self._current_conversation_id, "agent_id": agent_id},
            timeout=120.0,
        )
        self._active_stream_id = str(payload.get("stream_id") or "") or self._active_stream_id
        message = payload.get("assistant_message")
        if isinstance(message, dict):
            self._append_or_update_message(message)
        self._append_status("Requested active agent response.")

    def _stop_stream(self) -> None:
        if self._current_conversation_id is None and not self._active_stream_id:
            self._append_status("No active stream.")
            return
        payload = self._connection.request(
            "chat.stop",
            {"conversation_id": self._current_conversation_id, "stream_id": self._active_stream_id},
            timeout=10.0,
        )
        stopped = payload.get("stopped_stream_ids")
        if isinstance(stopped, list) and stopped:
            self._append_status(f"Stopped {len(stopped)} stream(s).")
        else:
            self._append_status("No active stream stopped.")

    def _drain_events(self) -> None:
        while True:
            event = self._connection.next_event(timeout=0.0)
            if event is None:
                return
            if event.event == "connection.closed":
                self._append_status("Backend connection closed.")
                self._running = False
                return
            data = event.data if isinstance(event.data, dict) else {}
            if event.event == "server.ready":
                continue
            if event.event == "settings.changed":
                continue
            if event.event in {"chat.private_message", "chat.private_response"}:
                self._handle_private_event(data)
                continue
            if self._event_affects_current_conversation(event.event, data):
                try:
                    self._handle_conversation_event(event.event, data)
                except Exception as exc:
                    self._append_status(f"Event error: {exc}")

    def _event_affects_current_conversation(self, event_name: str, data: dict[str, object]) -> bool:
        del event_name
        if self._current_conversation_id is None:
            return False
        event_conversation_id = data.get("conversation_id")
        if event_conversation_id is None:
            return False
        try:
            return int(event_conversation_id) == self._current_conversation_id
        except (TypeError, ValueError):
            return False

    def _handle_conversation_event(self, event_name: str, data: dict[str, object]) -> None:
        if event_name == "chat.started":
            self._active_stream_id = str(data.get("stream_id") or "") or self._active_stream_id
            self._append_status("Agent response started.")
            return
        if event_name in {"chat.delta", "chat.completed", "chat.cancelled", "chat.failed"}:
            message = data.get("message")
            if isinstance(message, dict):
                self._append_or_update_message(message)
            if event_name in {"chat.completed", "chat.cancelled", "chat.failed"}:
                self._active_stream_id = None
            if event_name == "chat.failed":
                self._append_status(str(data.get("error") or "Agent response failed."))
            return
        if event_name == "chat.progress":
            phase = str(data.get("phase") or "").strip()
            if phase and phase not in {"streaming", "idle"}:
                self._append_status(f"Agent phase: {phase}")
            return
        if event_name == "conversation.changed":
            self._refresh_snapshot(reset=False)

    def _handle_private_event(self, data: dict[str, object]) -> None:
        message = data.get("message")
        if not isinstance(message, dict):
            return
        conversation_id = data.get("conversation_id")
        prefix = "private"
        if conversation_id is not None:
            try:
                event_conversation_id = int(conversation_id)
            except (TypeError, ValueError):
                event_conversation_id = None
            if event_conversation_id != self._current_conversation_id:
                prefix = f"private conversation {conversation_id}"
        self._append_item(f"* {prefix}: {format_message(message, private=True)}")

    def _append_or_update_message(self, message: dict[str, object]) -> None:
        try:
            message_id = int(message.get("id"))
        except (TypeError, ValueError):
            self._append_item(format_message(message))
            return
        item = BufferItem(text=format_message(message), key=f"message:{message_id}")
        index = self._message_indexes.get(message_id)
        if index is not None and 0 <= index < len(self._items):
            self._items[index] = item
        else:
            self._message_indexes[message_id] = len(self._items)
            self._items.append(item)
            self._trim_buffer()
        self._scroll_offset = 0

    def _append_status(self, text: str) -> None:
        self._append_item(f"* {text}")

    def _append_item(self, text: str) -> None:
        self._items.append(BufferItem(text=text))
        self._trim_buffer()
        self._scroll_offset = 0

    def _trim_buffer(self) -> None:
        if len(self._items) <= MAX_BUFFER_ITEMS:
            return
        overflow = len(self._items) - MAX_BUFFER_ITEMS
        self._items = self._items[overflow:]
        self._message_indexes = {}
        for index, item in enumerate(self._items):
            if item.key.startswith("message:"):
                try:
                    self._message_indexes[int(item.key.split(":", 1)[1])] = index
                except ValueError:
                    continue

    def _render(self, stdscr) -> None:
        height, width = stdscr.getmaxyx()
        if height < 3 or width < 20:
            return
        header = self._header_text(width)
        input_line = self._input_line(width)
        render_key = (height, width, len(self._items), header, input_line)
        if render_key != self._last_render_key:
            stdscr.erase()
            self._last_render_key = render_key
        self._draw_header(stdscr, header, width)
        self._draw_transcript(stdscr, height, width)
        self._draw_input(stdscr, height, width, input_line)
        stdscr.refresh()

    def _header_text(self, width: int) -> str:
        room = self._current_path_label or "no room"
        stream = " streaming" if self._active_stream_id else ""
        text = f" aifw-tui {self._display_login()}@{self._target.label} | {room}{stream}"
        return _truncate(text, max(1, width - 1))

    def _input_line(self, width: int) -> str:
        room = self._current_title or "command"
        prompt = f"[{room}]> "
        visible_input, _ = self._input_view(width, prompt)
        return f"{prompt}{visible_input}"

    def _draw_header(self, stdscr, text: str, width: int) -> None:
        try:
            stdscr.addnstr(0, 0, text.ljust(width - 1), width - 1, curses.A_REVERSE)
        except curses.error:
            pass

    def _draw_transcript(self, stdscr, height: int, width: int) -> None:
        top = 1
        bottom = height - 2
        pane_height = max(0, bottom - top + 1)
        lines = self._flatten_items(max(1, width - 1))
        max_offset = max(0, len(lines) - pane_height)
        self._scroll_offset = min(self._scroll_offset, max_offset)
        end = len(lines) - self._scroll_offset
        start = max(0, end - pane_height)
        visible = lines[start:end]
        for row in range(top, bottom + 1):
            try:
                stdscr.move(row, 0)
                stdscr.clrtoeol()
            except curses.error:
                pass
        for index, line in enumerate(visible):
            try:
                stdscr.addnstr(top + index, 0, line, width - 1)
            except curses.error:
                pass

    def _draw_input(self, stdscr, height: int, width: int, line: str) -> None:
        row = height - 1
        try:
            stdscr.move(row, 0)
            stdscr.clrtoeol()
            stdscr.addnstr(row, 0, line, width - 1)
        except curses.error:
            return
        prompt = f"[{self._current_title or 'command'}]> "
        _, start = self._input_view(width, prompt)
        cursor_x = min(width - 1, len(prompt) + self._cursor - start)
        try:
            stdscr.move(row, cursor_x)
        except curses.error:
            pass

    def _replace_input(self, value: str) -> None:
        self._input = value
        self._cursor = len(value)

    def _input_view(self, width: int, prompt: str) -> tuple[str, int]:
        available = max(1, width - len(prompt) - 1)
        start = max(0, self._cursor - available)
        end = start + available
        if self._cursor >= len(self._input):
            end = len(self._input)
            start = max(0, end - available)
        return self._input[start:end], start

    def _flatten_items(self, width: int) -> list[str]:
        lines: list[str] = []
        for item in self._items:
            raw_lines = item.text.splitlines() or [""]
            for raw_line in raw_lines:
                sanitized = _sanitize_for_curses(raw_line)
                wrapped = textwrap.wrap(
                    sanitized,
                    width=width,
                    replace_whitespace=False,
                    drop_whitespace=False,
                    break_long_words=True,
                    break_on_hyphens=False,
                )
                lines.extend(wrapped or [""])
        return lines


def authenticate_connection(
    connection: ExecutorJSONConnection,
    *,
    login_name: str,
    password: str | None,
    prompt_for_password: bool,
) -> dict[str, object]:
    status = connection.request("auth.status", timeout=10.0)
    if bool(status.get("authenticated")) or bool(status.get("guest")):
        return status
    if not bool(status.get("auth_required")):
        return status
    resolved_login = login_name.strip()
    if not resolved_login:
        resolved_login = input("Login: ").strip()
    if not resolved_login:
        raise RuntimeError("Login is required.")
    resolved_password = password
    password_optional = bool(status.get("sqlite_allow_all_logins"))
    if resolved_password is None:
        resolved_password = "" if password_optional or not prompt_for_password else getpass.getpass("Password: ")
    return connection.request(
        "auth.login",
        {"login_name": resolved_login, "password": resolved_password},
        timeout=10.0,
    )


class StdoutActivityPrinter:
    def __init__(self, conversation_id: int) -> None:
        self._conversation_id = int(conversation_id)
        self._seen_versions: dict[int, str] = {}
        self._printed_message_ids: set[int] = set()

    def seed_snapshot(self, snapshot: dict[str, object]) -> None:
        for message in _snapshot_messages(snapshot):
            message_id = _message_id(message)
            if message_id is None:
                continue
            self._seen_versions[message_id] = _message_version(message)
            if _message_complete(message):
                self._printed_message_ids.add(message_id)

    def emit_snapshot(self, snapshot: dict[str, object]) -> None:
        for message in _snapshot_messages(snapshot):
            self.emit_message(message)

    def emit_message(self, message: dict[str, object], *, private: bool = False) -> None:
        if not private and _safe_int(message.get("conversation_id")) != self._conversation_id:
            return
        message_id = _message_id(message)
        if message_id is None:
            _print_stdout_message(message, private=private)
            return
        self._seen_versions[message_id] = _message_version(message)
        if private or (_message_complete(message) and message_id not in self._printed_message_ids):
            _print_stdout_message(message, private=private)
            self._printed_message_ids.add(message_id)


def resolve_channel(connection: ExecutorJSONConnection, channel_ref: str) -> ResolvedConversation:
    ref = str(channel_ref or "").strip()
    if not ref:
        raise RuntimeError("--channel is required.")
    workspace = connection.request("workspace.load", timeout=30.0)
    return resolve_alias_aware_conversation(
        workspace,
        conversation_id=int(ref) if ref.isdigit() else None,
        conversation_ref=None if ref.isdigit() else ref,
    )


def subscribe_to_channel(connection: ExecutorJSONConnection, conversation_id: int) -> None:
    try:
        connection.request(
            "conversation.subscription.set",
            {"conversation_id": int(conversation_id), "subscribed": True},
            timeout=10.0,
        )
    except Exception:
        pass


def send_channel_message(
    connection: ExecutorJSONConnection,
    *,
    conversation_id: int,
    text: str,
) -> dict[str, object]:
    message_text = str(text or "").strip()
    if not message_text:
        raise RuntimeError("Cannot send an empty message.")
    return connection.request(
        "chat.append_message",
        {"conversation_id": int(conversation_id), "text": message_text},
        timeout=30.0,
    )


def run_headless_channel_mode(
    connection: ExecutorJSONConnection,
    *,
    channel_ref: str,
    send_message: str | None,
    follow: bool,
) -> int:
    resolved = resolve_channel(connection, channel_ref)
    subscribe_to_channel(connection, resolved.conversation_id)
    snapshot = connection.request(
        "conversation.get_snapshot",
        {"conversation_id": resolved.conversation_id},
        timeout=30.0,
    )
    printer = StdoutActivityPrinter(resolved.conversation_id)
    printer.seed_snapshot(snapshot)

    if send_message is not None:
        payload = send_channel_message(
            connection,
            conversation_id=resolved.conversation_id,
            text=send_message,
        )
        command = str(payload.get("command") or "").strip()
        if command:
            print(str(payload.get("message") or f"{command} completed."), file=sys.stderr, flush=True)
        message = payload.get("user_message")
        if isinstance(message, dict):
            printer.emit_message(message)

    if not follow:
        return 0

    print(f"Following {resolved.path_label}", file=sys.stderr, flush=True)
    while True:
        event = connection.next_event(timeout=1.0)
        if event is None:
            continue
        if event.event == "connection.closed":
            raise RuntimeError("Backend connection closed.")
        data = event.data if isinstance(event.data, dict) else {}
        if event.event in {"chat.private_message", "chat.private_response"}:
            message = data.get("message")
            if isinstance(message, dict):
                printer.emit_message(message, private=True)
            continue
        if not _event_matches_conversation(data, resolved.conversation_id):
            continue
        if event.event in {"chat.completed", "chat.cancelled", "chat.failed"}:
            message = data.get("message")
            if isinstance(message, dict):
                printer.emit_message(message)
            if event.event == "chat.failed":
                print(str(data.get("error") or "Agent response failed."), file=sys.stderr, flush=True)
            continue
        if event.event == "conversation.changed":
            snapshot = connection.request(
                "conversation.get_snapshot",
                {"conversation_id": resolved.conversation_id},
                timeout=30.0,
            )
            printer.emit_snapshot(snapshot)


def _resolve_send_message_arg(value: str | None) -> str | None:
    if value is None:
        return None
    if value == "-":
        return sys.stdin.read()
    return value


def main(argv: list[str] | None = None) -> int:
    argv_list = list(argv) if argv is not None else sys.argv[1:]
    pre_parser = argparse.ArgumentParser(add_help=False)
    pre_parser.add_argument("--config", type=Path, default=None)
    pre_args, _ = pre_parser.parse_known_args(argv_list)
    loaded_config = (
        load_workspace_backend_config(pre_args.config)
        if pre_args.config is not None
        else load_workspace_backend_config()
    )
    default_host = _connectable_host(loaded_config.server.host or BACKEND_DEFAULT_HOST)
    default_port = int(loaded_config.server.port or BACKEND_DEFAULT_PORT)

    parser = argparse.ArgumentParser(description="Open an IRC-style TUI client for the workspace backend.")
    parser.add_argument(
        "server",
        nargs="?",
        default=f"{default_host}:{default_port}",
        help=f"Backend server as host:port, default {default_host}:{default_port}",
    )
    parser.add_argument("login", nargs="?", default="", help="Backend login name")
    parser.add_argument("--config", type=Path, default=pre_args.config, help="Optional YAML backend config path")
    parser.add_argument("--password", default=None, help="Backend password; omit to prompt when needed")
    parser.add_argument(
        "--no-password-prompt",
        action="store_true",
        help="Use a blank password instead of prompting.",
    )
    parser.add_argument(
        "--history-limit",
        type=int,
        default=DEFAULT_HISTORY_LIMIT,
        help=f"Number of existing messages shown after !join, default {DEFAULT_HISTORY_LIMIT}",
    )
    parser.add_argument("--channel", default="", help="Conversation path, title, or id to join.")
    parser.add_argument(
        "--follow",
        action="store_true",
        help="Tail new channel activity to stdout instead of opening the TUI.",
    )
    parser.add_argument(
        "--send-message",
        default=None,
        help="Send a message to --channel, or use '-' to read stdin until EOF.",
    )
    parser.add_argument("--debug", action="store_true", help="Print backend transport debug records.")
    args = parser.parse_args(argv_list)

    if (args.follow or args.send_message is not None) and not str(args.channel or "").strip():
        parser.error("--channel is required with --follow or --send-message.")

    try:
        target = parse_server_target(args.server, default_host=default_host, default_port=default_port)
    except ValueError as exc:
        parser.error(str(exc))

    connection = ExecutorJSONConnection(host=target.host, port=target.port, debug=bool(args.debug))
    try:
        connection.connect()
        auth_status = authenticate_connection(
            connection,
            login_name=str(args.login or ""),
            password=args.password,
            prompt_for_password=not bool(args.no_password_prompt),
        )
        send_message = _resolve_send_message_arg(args.send_message)
        if args.follow or send_message is not None:
            return run_headless_channel_mode(
                connection,
                channel_ref=str(args.channel or ""),
                send_message=send_message,
                follow=bool(args.follow),
            )
        curses.wrapper(
            lambda stdscr: WorkspaceTUI(
                connection=connection,
                target=target,
                auth_status=auth_status,
                initial_channel=str(args.channel or ""),
                history_limit=int(args.history_limit),
            ).run(stdscr)
        )
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(str(exc), file=sys.stderr, flush=True)
        return 1
    finally:
        connection.close()
    return 0


def _active_agent_id(snapshot: dict[str, object]) -> int | None:
    effective_config = snapshot.get("effective_config")
    if isinstance(effective_config, dict) and effective_config.get("active_agent_id") is not None:
        agent_id = _safe_int(effective_config["active_agent_id"])
        if agent_id is not None:
            return agent_id
    agent_instances = snapshot.get("agent_instances")
    if isinstance(agent_instances, list):
        for item in agent_instances:
            if isinstance(item, dict) and bool(item.get("is_active")) and item.get("agent_id") is not None:
                agent_id = _safe_int(item["agent_id"])
                if agent_id is not None:
                    return agent_id
    return None


def _unique_conversation_candidates(candidates) -> list[ResolvedConversation]:
    unique: dict[int, ResolvedConversation] = {}
    for candidate in candidates:
        unique.setdefault(candidate.conversation_id, candidate)
    return list(unique.values())


def _search_text_matches(query: str, value: str) -> bool:
    normalized_query = " ".join(str(query or "").casefold().split())
    normalized_value = " ".join(str(value or "").casefold().split())
    if not normalized_query:
        return False
    if normalized_query in normalized_value:
        return True
    query_parts = normalized_query.split()
    return bool(query_parts) and all(part in normalized_value for part in query_parts)


def _snapshot_messages(snapshot: dict[str, object]) -> list[dict[str, object]]:
    return [message for message in snapshot.get("messages", []) if isinstance(message, dict)]


def _message_version(message: dict[str, object]) -> str:
    return "|".join(
        [
            str(message.get("status") or ""),
            str(message.get("updated_at") or ""),
            str(message.get("content_markdown") or ""),
        ]
    )


def _message_complete(message: dict[str, object]) -> bool:
    return str(message.get("status") or "complete").strip().lower() != "streaming"


def _print_stdout_message(message: dict[str, object], *, private: bool = False) -> None:
    print(format_message(message, private=private), flush=True)


def _event_matches_conversation(data: dict[str, object], conversation_id: int) -> bool:
    return _safe_int(data.get("conversation_id")) == int(conversation_id)


def _split_workspace_path(value: str) -> list[str]:
    if not value or value.strip() == "/":
        return []
    return [part.strip() for part in value.split("/") if part.strip()]


def _node_key(value: object) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _local_alias_target_id(node: dict[str, object]) -> str:
    local_alias = node.get("local_alias")
    if not isinstance(local_alias, dict):
        return ""
    return _node_key(local_alias.get("target_node_id"))


def _node_is_container(node: dict[str, object]) -> bool:
    if bool(node.get("can_have_children")):
        return True
    return str(node.get("node_type") or "").strip() in {"project", "category", "remote_alias"}


def _workspace_node_sort_key(node: dict[str, object]) -> tuple[int, str, str]:
    return (
        _safe_int(node.get("sort_order"), default=0) or 0,
        _node_key(node.get("id")),
        str(node.get("title") or "").casefold(),
    )


def _dedupe_and_sort_nodes(nodes: list[dict[str, object]]) -> list[dict[str, object]]:
    by_id: dict[str, dict[str, object]] = {}
    for node in nodes:
        key = _node_key(node.get("id"))
        if key and key not in by_id:
            by_id[key] = node
    return sorted(by_id.values(), key=_workspace_node_sort_key)


def _connectable_host(host: str) -> str:
    value = str(host or "").strip()
    if value in {"0.0.0.0", "::"}:
        return "127.0.0.1"
    return value or BACKEND_DEFAULT_HOST


def _message_id(message: dict[str, object]) -> int | None:
    return _safe_int(message.get("id"))


def _safe_int(value: object, *, default: int | None = None) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _format_message_time(value: object) -> str:
    text = str(value or "").strip()
    if not text:
        return time.strftime("%H:%M")
    try:
        normalized = text.replace("Z", "+00:00")
        parsed = datetime.fromisoformat(normalized)
        return parsed.strftime("%H:%M")
    except ValueError:
        if "T" in text:
            return text.split("T", 1)[1][:5]
        return text[:5]


def _sanitize_for_curses(value: str) -> str:
    return "".join(char if char == "\t" or char.isprintable() else "?" for char in value)


def _truncate(value: str, width: int) -> str:
    if len(value) <= width:
        return value
    if width <= 3:
        return value[:width]
    return value[: max(0, width - 3)] + "..."


if __name__ == "__main__":
    raise SystemExit(main())
