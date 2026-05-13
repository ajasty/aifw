from __future__ import annotations

from typing import Any

from lib.workspace_protocol.entities import Message
from ui.render.markdown import render_markdown
from ui.render.tool_message import tool_message_markdown


def build_message_payload(message: Message) -> dict[str, object]:
    markdown = message_markdown_for_payload(message)
    return {
        "id": message.id,
        "role": message.role,
        "visual_role": message_visual_role(message),
        "display_role": message_display_role(message),
        "status": message.status,
        "created_at": message.created_at,
        "updated_at": message.updated_at,
        "meta_text": build_message_meta_text(message),
        "copy_text": markdown,
        "html": render_markdown(markdown),
    }


def message_markdown_for_payload(message: Message) -> str:
    if str(message.role or "").strip() != "tool":
        return message.content_markdown
    return tool_message_markdown(message.content_markdown, message.content_structured_json)


def build_message_meta_text(message: Message) -> str:
    parts: list[str] = []
    structured = dict(message.content_structured_json or {})
    participant_kind = str(structured.get("participant_kind") or "").strip().lower()
    participant_name = str(structured.get("participant_name") or "").strip()
    if participant_kind == "human":
        parts.append(f"human {participant_name or 'User'}")
    elif participant_kind == "agent":
        parts.append(f"agent {participant_name or message.agent_name_snapshot or 'Assistant'}")
    elif message.role == "assistant" and message.agent_name_snapshot:
        parts.append(f"agent {message.agent_name_snapshot}")
    timing = structured.get("timing")
    if not isinstance(timing, dict):
        return " · ".join(parts)
    thought = _format_duration_seconds(timing.get("thinking_seconds"))
    response = _format_duration_seconds(timing.get("response_seconds"))
    total = _format_duration_seconds(timing.get("total_seconds"))
    if thought:
        parts.append(f"thought {thought}")
    if response:
        parts.append(f"response {response}")
    if total:
        parts.append(f"total {total}")
    return " · ".join(parts)


def message_visual_role(message: Message) -> str:
    structured = dict(message.content_structured_json or {})
    participant_kind = str(structured.get("participant_kind") or "").strip().lower()
    if participant_kind == "human":
        return "user"
    if participant_kind == "agent":
        return "assistant"
    if message.role == "agent":
        return "assistant"
    return message.role


def message_display_role(message: Message) -> str:
    participant_kind, _ = _participant_identity(message)
    if participant_kind == "human":
        return "Human"
    if participant_kind == "agent":
        return "Agent"
    if message.role == "agent":
        return "Agent"
    return str(message.role or "message").capitalize()


def _format_duration_seconds(value: object) -> str:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return ""
    if seconds < 0.05:
        return ""
    rounded = int(round(seconds))
    minutes, remaining_seconds = divmod(rounded, 60)
    if minutes:
        return f"{minutes}:{remaining_seconds:02d}"
    return f"{remaining_seconds}s"


def _participant_identity(message: Message) -> tuple[str, str]:
    structured: dict[str, Any] = dict(message.content_structured_json or {})
    participant_kind = str(structured.get("participant_kind") or "").strip().lower()
    participant_name = str(structured.get("participant_name") or "").strip()
    if participant_kind in {"human", "agent"}:
        return participant_kind, participant_name
    if message.role == "agent":
        return "agent", participant_name or message.agent_name_snapshot or "Agent"
    return "", ""


__all__ = [
    "build_message_meta_text",
    "build_message_payload",
    "message_display_role",
    "message_markdown_for_payload",
    "message_visual_role",
]
