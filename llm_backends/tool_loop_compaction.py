from __future__ import annotations

from typing import Any


def compact_tool_loop_messages(
    messages: list[dict[str, Any]],
    *,
    base_message_count: int,
    max_raw_rounds: int = 1,
    max_replay_tool_calls: int = 50,
) -> list[dict[str, Any]]:
    """Return tool-loop messages unchanged.

    The compactor is intentionally disabled while model/tool behavior is being
    compared without orchestrator-side context shaping.
    """

    _ = (base_message_count, max_raw_rounds, max_replay_tool_calls)
    return list(messages)
