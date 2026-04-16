from __future__ import annotations

import hashlib
import json
from typing import Any


_MAX_REPLAY_TOOL_CHARS = 1000
_MAX_REPLAY_TOOL_CALLS = 50
_ELISION_PREFIX = "[tool output elided by orchestrator]"
_ARG_ELISION_PREFIX = "[tool argument elided by orchestrator]"


def compact_tool_loop_messages(
    messages: list[dict[str, Any]],
    *,
    base_message_count: int,
    max_raw_rounds: int = 1,
    max_replay_tool_calls: int = _MAX_REPLAY_TOOL_CALLS,
) -> list[dict[str, Any]]:
    if base_message_count < 0:
        base_message_count = 0
    if len(messages) <= base_message_count:
        return list(messages)

    prefix = list(messages[:base_message_count])
    suffix = list(messages[base_message_count:])
    rounds = _split_rounds(suffix)
    if not rounds:
        return list(messages)

    raw_round_count = max(0, int(max_raw_rounds))
    retained_raw_rounds = rounds[-raw_round_count:] if raw_round_count else []
    older_rounds = rounds[: len(rounds) - raw_round_count] if raw_round_count else rounds

    seen_signatures: set[str] = {_round_signature(round_messages) for round_messages in retained_raw_rounds}
    deduped_reversed: list[list[dict[str, Any]]] = []
    for round_messages in reversed(older_rounds):
        signature = _round_signature(round_messages)
        if signature in seen_signatures:
            continue
        seen_signatures.add(signature)
        deduped_reversed.append(_prepare_round_for_replay(round_messages, elide_tool_content=True))

    retained_rounds = list(reversed(deduped_reversed))
    retained_rounds.extend(
        _prepare_round_for_replay(round_messages, elide_tool_content=False)
        for round_messages in retained_raw_rounds
    )
    retained_rounds = _keep_newest_rounds_within_tool_call_limit(
        retained_rounds,
        max_replay_tool_calls=max_replay_tool_calls,
    )

    compacted = prefix
    for round_messages in retained_rounds:
        compacted.extend(round_messages)
    return compacted


def _keep_newest_rounds_within_tool_call_limit(
    rounds: list[list[dict[str, Any]]],
    *,
    max_replay_tool_calls: int,
) -> list[list[dict[str, Any]]]:
    if not rounds:
        return []
    max_calls = max(1, int(max_replay_tool_calls))
    retained_reversed: list[list[dict[str, Any]]] = []
    retained_call_count = 0
    for round_messages in reversed(rounds):
        call_count = _round_tool_call_count(round_messages)
        if retained_reversed and call_count > 0 and retained_call_count + call_count > max_calls:
            continue
        retained_reversed.append(round_messages)
        retained_call_count += call_count
    return list(reversed(retained_reversed))


def _split_rounds(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    rounds: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    for message in messages:
        if _starts_new_round(message):
            if current:
                rounds.append(current)
            current = [message]
            continue
        if not current:
            current = [message]
        else:
            current.append(message)
    if current:
        rounds.append(current)
    return rounds


def _starts_new_round(message: dict[str, Any]) -> bool:
    if str(message.get("role") or "").strip().lower() != "assistant":
        return False
    tool_calls = message.get("tool_calls")
    return isinstance(tool_calls, list) and len(tool_calls) > 0


def _round_tool_call_count(messages: list[dict[str, Any]]) -> int:
    count = 0
    for message in messages:
        if str(message.get("role") or "").strip().lower() != "assistant":
            continue
        tool_calls = message.get("tool_calls")
        if isinstance(tool_calls, list):
            count += len(tool_calls)
    return count


def _round_signature(messages: list[dict[str, Any]]) -> str:
    assistant_calls: list[dict[str, Any]] = []
    tool_results: list[dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role") or "").strip().lower()
        if role == "assistant":
            tool_calls = message.get("tool_calls")
            if isinstance(tool_calls, list):
                assistant_calls.extend(_canonical_tool_call(item) for item in tool_calls if isinstance(item, dict))
        elif role == "tool":
            tool_results.append(
                {
                    "tool_name": str(message.get("tool_name") or message.get("name") or "").strip(),
                    "content_sha256": hashlib.sha256(_signature_tool_content(message).encode("utf-8")).hexdigest(),
                }
            )
    payload = {
        "assistant_tool_calls": assistant_calls,
        "tool_results": tool_results,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _canonical_tool_call(item: dict[str, Any]) -> dict[str, Any]:
    function = item.get("function")
    if isinstance(function, dict):
        name = str(function.get("name") or "").strip()
        arguments = function.get("arguments")
    else:
        name = str(item.get("name") or "").strip()
        arguments = item.get("arguments")
    return {
        "name": name,
        "arguments": _canonical_value(arguments),
    }


def _canonical_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _canonical_value(val) for key, val in sorted(value.items(), key=lambda item: str(item[0]))}
    if isinstance(value, list):
        return [_canonical_value(item) for item in value]
    if isinstance(value, str):
        parsed = _maybe_parse_json_string(value)
        if parsed is not None:
            return _canonical_value(parsed)
        return value
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(value)


def _prepare_round_for_replay(messages: list[dict[str, Any]], *, elide_tool_content: bool) -> list[dict[str, Any]]:
    prepared: list[dict[str, Any]] = []
    for message in messages:
        copied = dict(message)
        role = str(copied.get("role") or "").strip().lower()
        if role == "assistant":
            tool_calls = copied.get("tool_calls")
            if isinstance(tool_calls, list):
                copied["tool_calls"] = [
                    _elide_tool_call_arguments(item) if isinstance(item, dict) else item
                    for item in tool_calls
                ]
        if role == "tool" and elide_tool_content:
            copied["content"] = _elide_tool_content(str(copied.get("content") or ""))
        prepared.append(copied)
    return prepared


def _signature_tool_content(message: dict[str, Any]) -> str:
    return _elide_tool_content(str(message.get("content") or ""))


def _maybe_parse_json_string(value: str) -> Any | None:
    text = value.strip()
    if not text or text[0] not in "{[":
        return None
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return None


def _elide_tool_content(content: str) -> str:
    if len(content) <= _MAX_REPLAY_TOOL_CHARS:
        return content
    header = f"{_ELISION_PREFIX} {len(content)} chars total\n"
    separator = "\n...\n"
    remaining = max(0, _MAX_REPLAY_TOOL_CHARS - len(header) - len(separator))
    if remaining <= 0:
        return header.rstrip()
    prefix_budget = min(700, max(0, remaining * 3 // 4))
    suffix_budget = max(0, remaining - prefix_budget)
    head = content[:prefix_budget].rstrip()
    tail = content[-suffix_budget:].lstrip() if suffix_budget else ""
    if head and tail:
        return f"{header}{head}{separator}{tail}"
    return f"{header}{content[:remaining].rstrip()}"


def _elide_tool_call_arguments(item: dict[str, Any]) -> dict[str, Any]:
    copied = dict(item)
    function = copied.get("function")
    if isinstance(function, dict):
        function_copy = dict(function)
        if "arguments" in function_copy:
            function_copy["arguments"] = _elide_tool_argument_value(function_copy.get("arguments"))
        copied["function"] = function_copy
        return copied
    if "arguments" in copied:
        copied["arguments"] = _elide_tool_argument_value(copied.get("arguments"))
    return copied


def _elide_tool_argument_value(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _elide_tool_argument_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_elide_tool_argument_value(item) for item in value]
    if isinstance(value, str):
        parsed = _maybe_parse_json_string(value)
        if parsed is not None:
            return json.dumps(_elide_tool_argument_value(parsed), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return _elide_tool_argument_text(value)
    return value


def _elide_tool_argument_text(content: str) -> str:
    if len(content) <= _MAX_REPLAY_TOOL_CHARS:
        return content
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
    header = f"{_ARG_ELISION_PREFIX} {len(content)} chars total sha256={digest}\n"
    separator = "\n...\n"
    remaining = max(0, _MAX_REPLAY_TOOL_CHARS - len(header) - len(separator))
    if remaining <= 0:
        return header.rstrip()
    prefix_budget = min(700, max(0, remaining * 3 // 4))
    suffix_budget = max(0, remaining - prefix_budget)
    head = content[:prefix_budget].rstrip()
    tail = content[-suffix_budget:].lstrip() if suffix_budget else ""
    if head and tail:
        return f"{header}{head}{separator}{tail}"
    return f"{header}{content[:remaining].rstrip()}"
