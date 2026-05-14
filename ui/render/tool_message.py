from __future__ import annotations

import json
from typing import Any


def tool_message_markdown(content_markdown: str, structured_json: dict[str, Any] | None) -> str:
    structured = dict(structured_json or {})
    kind = str(structured.get("kind") or "").strip()
    if kind == "thinking_feedback":
        response = str(content_markdown or "").strip() or "(empty thinking feedback)"
        return "\n\n".join(["**Thinking feedback**", response])
    if kind == "agent_response_tool_trace":
        response = str(content_markdown or "").strip() or "(empty tool trace)"
        return "\n\n".join(["**Tool trace**", response])

    tool_name = str(structured.get("tool_name") or "").strip()
    arguments = structured.get("arguments")
    if not tool_name and arguments is None:
        return content_markdown

    request_payload: dict[str, Any] = {}
    if tool_name:
        request_payload["tool"] = tool_name
    if arguments is not None:
        request_payload["arguments"] = arguments

    request_json = json.dumps(request_payload, ensure_ascii=False, indent=2, sort_keys=True)
    response = str(content_markdown or "").strip() or "(empty response)"
    return "\n\n".join(
        [
            "**Tool request**",
            f"```json\n{request_json}\n```",
            "**Tool response**",
            response,
        ]
    )
