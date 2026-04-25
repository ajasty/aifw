from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import UTC, datetime
import hashlib
import json
import os
import time
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from lib.node_refs import backend_authority, parse_node_ref
from lib.workspace_protocol.codec import serialize_tree_node
from lib.workspace_protocol.entities import Project, TreeNode
from lib.workspace_protocol.version import protocol_version_payload


DISCORD_API_BASE_URL = "https://discord.com/api/v10"
TEXT_CHANNEL_TYPES = {0, 5, 10, 11, 12}


class DiscordRESTClient:
    def __init__(self, *, bot_token: str, api_base_url: str = DISCORD_API_BASE_URL, timeout: float = 15.0) -> None:
        normalized_token = str(bot_token or "").strip()
        if not normalized_token:
            raise ValueError("Discord bot token is required. Set DISCORD_BOT_TOKEN or pass --bot-token.")
        self.authorization = normalized_token if " " in normalized_token else f"Bot {normalized_token}"
        self.api_base_url = str(api_base_url or DISCORD_API_BASE_URL).rstrip("/")
        self.timeout = float(timeout)

    def get_bot_user(self) -> dict[str, object]:
        return self._get("/users/@me")

    def list_guilds(self) -> list[dict[str, object]]:
        return self._list("/users/@me/guilds", params={"limit": 200})

    def list_guild_channels(self, guild_id: str) -> list[dict[str, object]]:
        return self._list(f"/guilds/{quote(str(guild_id), safe='')}/channels")

    def list_channel_messages(self, channel_id: str, *, limit: int) -> list[dict[str, object]]:
        bounded_limit = max(1, min(int(limit), 100))
        return self._list(
            f"/channels/{quote(str(channel_id), safe='')}/messages",
            params={"limit": bounded_limit},
        )

    def _list(self, path: str, *, params: dict[str, object] | None = None) -> list[dict[str, object]]:
        payload = self._get(path, params=params)
        if not isinstance(payload, list):
            raise RuntimeError(f"Discord API returned {type(payload).__name__}, expected list.")
        return [dict(item) for item in payload if isinstance(item, dict)]

    def _get(self, path: str, *, params: dict[str, object] | None = None) -> Any:
        query = f"?{urlencode(params)}" if params else ""
        request = Request(
            f"{self.api_base_url}{path}{query}",
            headers={
                "Accept": "application/json",
                "Authorization": self.authorization,
                "User-Agent": "aifw-discord-connector/0.1",
            },
            method="GET",
        )
        try:
            with urlopen(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            detail = _discord_error_message(body) or body.strip() or exc.reason
            raise RuntimeError(f"Discord API error {exc.code}: {detail}") from exc
        except URLError as exc:
            raise RuntimeError(f"Discord API request failed: {exc.reason}") from exc
        if not body:
            return {}
        try:
            return json.loads(body)
        except json.JSONDecodeError as exc:
            raise RuntimeError("Discord API returned invalid JSON.") from exc


class DiscordConnector:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        bot_token: str = "",
        api_base_url: str = DISCORD_API_BASE_URL,
        max_nodes: int = 2000,
        message_limit: int = 50,
        guild_ids: list[str] | None = None,
        cache_ttl_seconds: float = 30.0,
        client: object | None = None,
    ) -> None:
        self.host = host
        self.port = int(port)
        self.max_nodes = int(max_nodes)
        self.message_limit = max(1, min(int(message_limit), 100))
        self.guild_ids = {str(value).strip() for value in (guild_ids or []) if str(value).strip()}
        self.cache_ttl_seconds = max(0.0, float(cache_ttl_seconds))
        self._guilds_cache_at = 0.0
        self._guilds_cache: list[dict[str, object]] = []
        self._channels_cache: dict[str, tuple[float, list[dict[str, object]]]] = {}
        self.client = client or DiscordRESTClient(bot_token=bot_token, api_base_url=api_base_url)
        now = datetime.now(tz=UTC).isoformat(timespec="milliseconds")
        self.project = Project(
            id=1,
            name="discord",
            description="Discord bot message browser",
            default_model=None,
            default_response_profile=None,
            default_reasoning_effort=None,
            instruction_text="",
            instruction_mode="inherit",
            default_temperature=None,
            inherit_by_default=True,
            archived=False,
            created_at=now,
            updated_at=now,
        )

    @property
    def node_authority(self) -> str:
        return backend_authority(self.host, self.port)

    def health_payload(self) -> dict[str, object]:
        return {
            "ok": True,
            **protocol_version_payload(),
            "server": "aifw_discord_connector",
            "transport": "http_poll",
            "transports": ["http_poll", "websocket"],
            "websocket_path": "/ws",
            "auth_required": False,
            "no_auth": True,
            "read_only": True,
            "message_limit": self.message_limit,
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
            raise PermissionError("Discord connector is read-only.")
        raise ValueError(f"Unknown method: {method}")

    def _auth_status(self) -> dict[str, object]:
        return {
            "authenticated": True,
            "guest": True,
            "auth_required": False,
            "no_auth": True,
            "sqlite_allow_all_logins": False,
            "user_id": None,
            "login_name": "discord",
            "display_name": "Discord Connector",
            "user_role": "guest",
            **protocol_version_payload(),
        }

    def _workspace_load(self) -> dict[str, object]:
        node_ids = ["contacts", "contacts/bot.md", "conversations", "conversations/guilds"]
        nodes = [self._node_for_id(node_id, sort_order=index) for index, node_id in enumerate(node_ids)]
        for guild in self._guilds():
            if len(nodes) >= self.max_nodes:
                break
            node_id = self._guild_node_id(guild)
            nodes.append(self._node_for_id(node_id, sort_order=len(nodes), guild=guild))
        return {
            "projects": [asdict(self.project)],
            "tree_nodes": [self._serialize_node(node) for node in nodes[: self.max_nodes]],
            "conversations_by_tree_node": {},
        }

    def _workspace_list(self, params: dict[str, object]) -> dict[str, object]:
        requested_path = str(params.get("path") or params.get("node_id") or "/")
        node_id = self._node_id_from_value(params.get("node_id") if params.get("node_id") is not None else requested_path)
        entries = [self._entry(child, index) for index, child in enumerate(self._child_ids(node_id))]
        return {
            "requested_path": requested_path,
            "resolved_path": self._display_path(node_id),
            "current_node_id": None if node_id == "/" else self._qualify_id(node_id),
            "current_node_type": "root" if node_id == "/" else self._node_for_id(node_id).node_type,
            "entries": entries,
        }

    def _read_file(self, params: dict[str, object]) -> dict[str, object]:
        max_bytes = int(params.get("max_bytes") or 65536)
        node_id = self._node_id_from_value(params.get("node_id") or params.get("path"))
        node = self._node_for_id(node_id)
        if node.node_type != "file":
            raise ValueError("workspace.read_file can only read file nodes.")
        if node_id == "contacts/bot.md":
            content = self._bot_markdown()
        elif self._is_channel_file_id(node_id):
            content = self._channel_markdown(node_id)
        else:
            raise LookupError(f"Discord file '{node_id}' was not found.")
        encoded = content.encode("utf-8")[: max(0, max_bytes)]
        truncated = len(encoded) < len(content.encode("utf-8"))
        context_metadata = {
            "context_type": "text.markdown",
            "mime_type": "text/markdown",
            "language": "markdown",
            "is_text": True,
            "text_encoding": "utf-8",
        }
        return {
            "node_id": self._qualify_id(node_id),
            "path": self._display_path(node_id),
            "content": encoded.decode("utf-8", errors="replace"),
            "truncated": truncated,
            "read_only": True,
            "context_type": context_metadata["context_type"],
            "mime_type": context_metadata["mime_type"],
            "language": context_metadata["language"],
            "metadata_json": context_metadata,
        }

    def _child_ids(self, node_id: str) -> list[str]:
        if node_id == "/":
            return ["contacts", "conversations"]
        if node_id == "contacts":
            return ["contacts/bot.md"]
        if node_id == "conversations":
            return ["conversations/guilds"]
        if node_id == "conversations/guilds":
            return [self._guild_node_id(guild) for guild in self._guilds()]
        if self._is_guild_node_id(node_id):
            guild_id = node_id.split("/")[-1]
            return [self._channel_node_id(guild_id, channel) for channel in self._text_channels(guild_id)]
        if self._is_channel_file_id(node_id) or node_id == "contacts/bot.md":
            return []
        raise LookupError(f"Discord node '{node_id}' was not found.")

    def _node_for_id(
        self,
        node_id: object,
        *,
        sort_order: int = 0,
        guild: dict[str, object] | None = None,
        channel: dict[str, object] | None = None,
    ) -> TreeNode:
        normalized = self._node_id_from_value(node_id)
        if normalized == "/":
            raise ValueError("The Discord connector root is not a TreeNode.")
        parent_id = self._parent_id(normalized)
        node_type = "file" if normalized.endswith(".md") else "category"
        title = self._title_for_id(normalized, guild=guild, channel=channel)
        child_count = 0 if node_type == "file" else len(self._safe_child_ids(normalized))
        metadata_json = {
            "connector": "discord",
            "read_only": True,
            "path": self._display_path(normalized),
            "remote_child_count": child_count,
            "discord_node_id": normalized,
        }
        if node_type == "file":
            metadata_json.update(
                {
                    "context_type": "text.markdown",
                    "mime_type": "text/markdown",
                    "language": "markdown",
                    "is_text": True,
                    "text_encoding": "utf-8",
                }
            )
        return TreeNode(
            id=normalized,
            stable_id=f"node_discord_{hashlib.sha256(normalized.encode('utf-8')).hexdigest()[:24]}",
            project_id=1,
            parent_id=parent_id,
            node_type=node_type,
            title=title,
            sort_order=sort_order,
            metadata_json=metadata_json,
            created_at="",
            updated_at="",
        )

    def _node_path(self, node_id: object) -> list[TreeNode]:
        normalized = self._node_id_from_value(node_id)
        if normalized == "/":
            return []
        nodes: list[TreeNode] = []
        current: str | None = normalized
        while current:
            nodes.append(self._node_for_id(current))
            current = self._parent_id(current)
        return list(reversed(nodes))

    def _entry(self, node_id: str, index: int) -> dict[str, object]:
        node = self._node_for_id(node_id, sort_order=index)
        return {
            "node_id": self._qualify_id(node.id),
            "project_id": 1,
            "node_type": node.node_type,
            "title": node.title,
            "path": node.metadata_json.get("path") or node.title,
            "is_container": node.node_type != "file",
            "child_count": int(node.metadata_json.get("remote_child_count") or 0),
            "conversation_id": None,
            "remote_alias": None,
            "local_alias": None,
            "metadata_json": dict(node.metadata_json),
        }

    def _guilds(self) -> list[dict[str, object]]:
        guilds = self._raw_guilds()
        if self.guild_ids:
            guilds = [guild for guild in guilds if str(guild.get("id") or "") in self.guild_ids]
        return sorted(guilds, key=lambda item: str(item.get("name") or item.get("id") or "").casefold())

    def _text_channels(self, guild_id: str) -> list[dict[str, object]]:
        channels = [
            channel
            for channel in self._raw_guild_channels(guild_id)
            if _optional_int(channel.get("type"), default=-1) in TEXT_CHANNEL_TYPES
        ]
        return sorted(
            channels,
            key=lambda item: (
                int(item.get("position") or 0),
                str(item.get("name") or item.get("id") or "").casefold(),
            ),
        )

    def _guild_for_id(self, guild_id: str) -> dict[str, object] | None:
        for guild in self._guilds():
            if str(guild.get("id") or "") == str(guild_id):
                return guild
        return None

    def _channel_for_id(self, guild_id: str, channel_id: str) -> dict[str, object] | None:
        for channel in self._text_channels(guild_id):
            if str(channel.get("id") or "") == str(channel_id):
                return channel
        return None

    def _raw_guilds(self) -> list[dict[str, object]]:
        now = time.monotonic()
        if self._guilds_cache and now - self._guilds_cache_at <= self.cache_ttl_seconds:
            return [dict(item) for item in self._guilds_cache]
        guilds = [dict(item) for item in self.client.list_guilds()]
        self._guilds_cache = guilds
        self._guilds_cache_at = now
        return [dict(item) for item in guilds]

    def _raw_guild_channels(self, guild_id: str) -> list[dict[str, object]]:
        cache_key = str(guild_id)
        now = time.monotonic()
        cached = self._channels_cache.get(cache_key)
        if cached is not None:
            cached_at, cached_channels = cached
            if now - cached_at <= self.cache_ttl_seconds:
                return [dict(item) for item in cached_channels]
        channels = [dict(item) for item in self.client.list_guild_channels(guild_id)]
        self._channels_cache[cache_key] = (now, channels)
        return [dict(item) for item in channels]

    def _bot_markdown(self) -> str:
        bot = self.client.get_bot_user()
        username = _user_display(bot)
        lines = [
            f"# {username}",
            "",
            f"- Discord user ID: `{bot.get('id') or ''}`",
            f"- Username: `{bot.get('username') or ''}`",
            f"- Bot account: `{bool(bot.get('bot', True))}`",
        ]
        global_name = str(bot.get("global_name") or "").strip()
        if global_name:
            lines.append(f"- Global name: {global_name}")
        return "\n".join(lines) + "\n"

    def _channel_markdown(self, node_id: str) -> str:
        guild_id, channel_id = self._guild_and_channel_ids(node_id)
        guild = self._guild_for_id(guild_id) or {"id": guild_id, "name": guild_id}
        channel = self._channel_for_id(guild_id, channel_id) or {"id": channel_id, "name": channel_id}
        messages = list(reversed(self.client.list_channel_messages(channel_id, limit=self.message_limit)))
        lines = [
            f"# #{channel.get('name') or channel_id}",
            "",
            f"- Guild: {guild.get('name') or guild_id} (`{guild_id}`)",
            f"- Channel ID: `{channel_id}`",
            f"- Messages fetched: `{len(messages)}` newest messages shown oldest to newest",
            "",
        ]
        for message in messages:
            lines.extend(self._message_markdown(message))
        if not messages:
            lines.append("_No messages returned._")
            lines.append("")
        return "\n".join(lines)

    def _message_markdown(self, message: dict[str, object]) -> list[str]:
        author = dict(message.get("author") or {}) if isinstance(message.get("author"), dict) else {}
        timestamp = str(message.get("timestamp") or "")
        content = str(message.get("content") or "").strip()
        lines = [
            f"## {timestamp or 'unknown time'} - {_user_display(author)}",
            "",
        ]
        if content:
            lines.append(content)
        else:
            lines.append("_No text content returned._")
        attachments = [item for item in message.get("attachments") or [] if isinstance(item, dict)]
        if attachments:
            lines.append("")
            lines.append("Attachments:")
            for item in attachments:
                filename = str(item.get("filename") or item.get("id") or "attachment")
                url = str(item.get("url") or "")
                lines.append(f"- {filename}: {url}" if url else f"- {filename}")
        embeds = [item for item in message.get("embeds") or [] if isinstance(item, dict)]
        if embeds:
            lines.append("")
            lines.append(f"Embeds: {len(embeds)}")
        lines.append("")
        return lines

    def _title_for_id(
        self,
        node_id: str,
        *,
        guild: dict[str, object] | None = None,
        channel: dict[str, object] | None = None,
    ) -> str:
        if node_id == "contacts":
            return "contacts"
        if node_id == "contacts/bot.md":
            return "bot.md"
        if node_id == "conversations":
            return "conversations"
        if node_id == "conversations/guilds":
            return "guilds"
        if self._is_guild_node_id(node_id):
            guild_id = node_id.split("/")[-1]
            resolved = guild or self._guild_for_id(guild_id)
            return str((resolved or {}).get("name") or guild_id)
        if self._is_channel_file_id(node_id):
            guild_id, channel_id = self._guild_and_channel_ids(node_id)
            resolved = channel or self._channel_for_id(guild_id, channel_id)
            return f"#{resolved.get('name')}" if resolved and resolved.get("name") else f"#{channel_id}"
        return node_id.rsplit("/", 1)[-1]

    def _display_path(self, node_id: str) -> str:
        if node_id == "/":
            return "/"
        if self._is_channel_file_id(node_id):
            guild_id, channel_id = self._guild_and_channel_ids(node_id)
            guild = self._guild_for_id(guild_id)
            channel = self._channel_for_id(guild_id, channel_id)
            return " / ".join(
                [
                    "conversations",
                    "guilds",
                    str((guild or {}).get("name") or guild_id),
                    f"#{(channel or {}).get('name') or channel_id}",
                ]
            )
        if self._is_guild_node_id(node_id):
            guild_id = node_id.split("/")[-1]
            guild = self._guild_for_id(guild_id)
            return " / ".join(["conversations", "guilds", str((guild or {}).get("name") or guild_id)])
        return " / ".join(part for part in node_id.split("/") if part)

    def _safe_child_ids(self, node_id: str) -> list[str]:
        try:
            return self._child_ids(node_id)
        except Exception:
            return []

    def _node_id_from_value(self, value: object) -> str:
        text = str(value or "/").strip() or "/"
        try:
            ref = parse_node_ref(text, default_authority=self.node_authority)
        except ValueError:
            ref = None
        if ref is not None:
            if ref.authority and ref.authority != self.node_authority:
                raise ValueError(f"NodeRef belongs to backend '{ref.authority}', not '{self.node_authority}'.")
            text = ref.node_id
        normalized = text.strip().strip("/")
        if not normalized or normalized == ".":
            return "/"
        normalized = normalized.replace(" / ", "/")
        return normalized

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

    def _state_token(self) -> str:
        return f"discord:{int(time.time() // 60)}:{self.message_limit}"

    @staticmethod
    def _parent_id(node_id: str) -> str | None:
        if node_id in {"contacts", "conversations"}:
            return None
        if node_id == "contacts/bot.md":
            return "contacts"
        if node_id == "conversations/guilds":
            return "conversations"
        if node_id.startswith("conversations/guilds/"):
            parts = node_id.split("/")
            if len(parts) == 3:
                return "conversations/guilds"
            if len(parts) == 5 and parts[3] == "channels":
                return "/".join(parts[:3])
        return None

    @staticmethod
    def _guild_node_id(guild: dict[str, object]) -> str:
        return f"conversations/guilds/{guild.get('id')}"

    @staticmethod
    def _channel_node_id(guild_id: str, channel: dict[str, object]) -> str:
        return f"conversations/guilds/{guild_id}/channels/{channel.get('id')}.md"

    @staticmethod
    def _is_guild_node_id(node_id: str) -> bool:
        parts = node_id.split("/")
        return len(parts) == 3 and parts[:2] == ["conversations", "guilds"]

    @staticmethod
    def _is_channel_file_id(node_id: str) -> bool:
        parts = node_id.split("/")
        return len(parts) == 5 and parts[:2] == ["conversations", "guilds"] and parts[3] == "channels" and parts[4].endswith(".md")

    @staticmethod
    def _guild_and_channel_ids(node_id: str) -> tuple[str, str]:
        parts = node_id.split("/")
        if len(parts) != 5 or parts[:2] != ["conversations", "guilds"] or parts[3] != "channels":
            raise ValueError(f"Discord channel node id expected, got '{node_id}'.")
        return parts[2], parts[4].removesuffix(".md")


def _discord_error_message(body: str) -> str:
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return ""
    if not isinstance(payload, dict):
        return ""
    message = str(payload.get("message") or "").strip()
    code = payload.get("code")
    return f"{message} (code {code})" if code is not None and message else message


def _optional_int(value: object, *, default: int) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _user_display(user: dict[str, object]) -> str:
    global_name = str(user.get("global_name") or "").strip()
    username = str(user.get("username") or "").strip()
    discriminator = str(user.get("discriminator") or "").strip()
    user_id = str(user.get("id") or "").strip()
    if global_name:
        return f"{global_name} (`{user_id}`)" if user_id else global_name
    if username and discriminator and discriminator != "0":
        return f"{username}#{discriminator} (`{user_id}`)" if user_id else f"{username}#{discriminator}"
    if username:
        return f"{username} (`{user_id}`)" if user_id else username
    return f"user `{user_id}`" if user_id else "unknown user"


def _env_list(name: str) -> list[str]:
    return [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve Discord bot messages as a read-only AIFW connector backend.")
    parser.add_argument("--host", default=os.environ.get("DISCORD_CONNECTOR_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("DISCORD_CONNECTOR_PORT", "9101")))
    parser.add_argument("--bot-token", default=os.environ.get("DISCORD_BOT_TOKEN", ""))
    parser.add_argument("--api-base-url", default=os.environ.get("DISCORD_API_BASE_URL", DISCORD_API_BASE_URL))
    parser.add_argument("--max-nodes", type=int, default=int(os.environ.get("DISCORD_MAX_NODES", "2000")))
    parser.add_argument("--message-limit", type=int, default=int(os.environ.get("DISCORD_MESSAGE_LIMIT", "50")))
    parser.add_argument("--guild-id", action="append", default=_env_list("DISCORD_GUILD_IDS"))
    args = parser.parse_args()

    connector = DiscordConnector(
        host=args.host,
        port=args.port,
        bot_token=args.bot_token,
        api_base_url=args.api_base_url,
        max_nodes=args.max_nodes,
        message_limit=args.message_limit,
        guild_ids=args.guild_id,
    )
    from connectors.directory_connector import DirectoryConnectorServer

    DirectoryConnectorServer(connector).run()


if __name__ == "__main__":
    main()
