from __future__ import annotations

import json
from typing import Any


_READ_LIST_TOOL_NAMES = frozenset(
    {
        "browser.get_url",
        "document.read",
        "file.list",
        "file.read",
        "list_files",
        "read_document",
        "read_file",
        "read_span",
    }
)


def compact_tool_loop_messages(
    messages: list[dict[str, Any]],
    *,
    base_message_count: int,
    max_raw_rounds: int = 1,
    max_replay_tool_calls: int = 50,
) -> list[dict[str, Any]]:
    """Drop older read/list tool call pairs, keeping the newest one.

    This intentionally avoids broader summarization or output elision. It only
    removes read/list calls before the latest read/list call in the active tool
    loop so stale bulky file context does not replay forever.
    """

    _ = (max_raw_rounds, max_replay_tool_calls)
    base_count = max(0, int(base_message_count))
    prefix = list(messages[:base_count])
    suffix = list(messages[base_count:])
    if not suffix:
        return prefix

    latest_by_target = _latest_read_list_call_refs_by_target(suffix)
    if not latest_by_target:
        return list(messages)

    compacted_suffix = _filter_suffix_to_latest_read_list(suffix, latest_by_target)
    return [*prefix, *compacted_suffix]


def _latest_read_list_call_refs_by_target(messages: list[dict[str, Any]]) -> dict[str, tuple[int, int]]:
    latest: dict[str, tuple[int, int]] = {}
    for message_index, message in enumerate(messages):
        if str(message.get("role") or "").strip().lower() != "assistant":
            continue
        tool_calls = message.get("tool_calls")
        if not isinstance(tool_calls, list):
            continue
        for call_index, call in enumerate(tool_calls):
            if not isinstance(call, dict) or not _is_read_list_tool_call(call):
                continue
            target_key = _read_list_target_key(call)
            if target_key:
                latest[target_key] = (message_index, call_index)
    return latest


def _filter_suffix_to_latest_read_list(
    messages: list[dict[str, Any]],
    latest_by_target: dict[str, tuple[int, int]],
) -> list[dict[str, Any]]:
    kept_messages: list[dict[str, Any]] = []
    removed_call_ids: set[str] = set()
    pending_removed_call_indexes: set[int] = set()
    pending_kept_call_indexes: set[int] = set()
    pending_tool_index = 0

    for message_index, message in enumerate(messages):
        role = str(message.get("role") or "").strip().lower()
        if role == "assistant":
            pending_removed_call_indexes = set()
            pending_kept_call_indexes = set()
            pending_tool_index = 0
            tool_calls = message.get("tool_calls")
            if not isinstance(tool_calls, list):
                kept_messages.append(message)
                continue

            kept_calls: list[Any] = []
            for call_index, call in enumerate(tool_calls):
                target_key = _read_list_target_key(call) if isinstance(call, dict) else ""
                remove_call = (
                    isinstance(call, dict)
                    and _is_read_list_tool_call(call)
                    and bool(target_key)
                    and latest_by_target.get(target_key) != (message_index, call_index)
                )
                call_id = _tool_call_id(call) if isinstance(call, dict) else ""
                if remove_call:
                    pending_removed_call_indexes.add(call_index)
                    if call_id:
                        removed_call_ids.add(call_id)
                    continue
                pending_kept_call_indexes.add(call_index)
                kept_calls.append(call)

            if kept_calls:
                updated = dict(message)
                updated["tool_calls"] = kept_calls
                kept_messages.append(updated)
            continue

        if role == "tool":
            call_id = str(message.get("tool_call_id") or "").strip()
            if call_id:
                if call_id in removed_call_ids:
                    continue
                kept_messages.append(message)
                continue

            tool_index = pending_tool_index
            pending_tool_index += 1
            if tool_index in pending_removed_call_indexes:
                continue
            if pending_kept_call_indexes and tool_index not in pending_kept_call_indexes:
                continue
            kept_messages.append(message)
            continue

        kept_messages.append(message)
    return kept_messages


def _is_read_list_tool_call(call: dict[str, Any]) -> bool:
    return _tool_call_name(call) in _READ_LIST_TOOL_NAMES


def _read_list_target_key(call: dict[str, Any]) -> str:
    tool_name = _tool_call_name(call)
    arguments = _tool_call_arguments(call)
    bucket = _read_list_bucket(tool_name)
    target_parts: list[tuple[str, Any]] = []
    for key in ("path", "root", "url"):
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            target_parts.append((key, value.strip()))
            break
    if not target_parts:
        return ""
    if tool_name == "read_span":
        for key in ("start_line", "end_line", "line_start", "line_end"):
            if key in arguments:
                target_parts.append((key, arguments.get(key)))
    if tool_name in {"file.read", "read_file"}:
        for key in ("line_start", "line_end", "start_line", "end_line"):
            if key in arguments:
                target_parts.append((key, arguments.get(key)))
    payload = {
        "bucket": bucket,
        "target": target_parts,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _read_list_bucket(tool_name: str) -> str:
    if tool_name in {"file.read", "read_file"}:
        return "read_file"
    if tool_name in {"file.list", "list_files"}:
        return "list_files"
    return tool_name


def _tool_call_arguments(call: dict[str, Any]) -> dict[str, Any]:
    function = call.get("function")
    raw_arguments = function.get("arguments") if isinstance(function, dict) else call.get("arguments")
    if isinstance(raw_arguments, dict):
        return dict(raw_arguments)
    if isinstance(raw_arguments, str):
        text = raw_arguments.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return {}
            if isinstance(parsed, dict):
                return dict(parsed)
    return {}


def _tool_call_name(call: dict[str, Any]) -> str:
    function = call.get("function")
    if isinstance(function, dict):
        return str(function.get("name") or "").strip()
    return str(call.get("name") or "").strip()


def _tool_call_id(call: dict[str, Any]) -> str:
    return str(call.get("id") or call.get("tool_call_id") or "").strip()
