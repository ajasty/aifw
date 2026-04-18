from __future__ import annotations

from collections import deque
from dataclasses import dataclass
import json
import re
from typing import Any, Iterable


_PATH_ARGUMENT_KEYS = (
    "path",
    "root",
    "cwd",
    "old_path",
    "new_path",
    "src_path",
    "dst_path",
    "target_path",
    "from_path",
    "to_path",
)
_QUERY_ARGUMENT_KEYS = ("query", "symbol", "symbol_name")


@dataclass(slots=True, frozen=True)
class ToolLoopTrace:
    name: str
    arguments: dict[str, Any]
    result_text: str = ""


class ToolLoopWarningState:
    def __init__(self, *, window_size: int = 12, repeat_threshold: int = 5) -> None:
        self._recent: deque[ToolLoopTrace] = deque(maxlen=max(4, int(window_size)))
        self._repeat_threshold = max(3, int(repeat_threshold))
        self._warned_buckets: set[str] = set()

    def observe(self, traces: Iterable[ToolLoopTrace]) -> str | None:
        for trace in traces:
            if trace.name:
                self._recent.append(trace)
        return None


def traces_from_function_tool_calls(
    tool_calls: Iterable[dict[str, Any]],
    result_texts: Iterable[str],
) -> list[ToolLoopTrace]:
    results = list(result_texts)
    traces: list[ToolLoopTrace] = []
    for index, call in enumerate(tool_calls):
        function = call.get("function")
        if isinstance(function, dict):
            name = str(function.get("name") or "").strip()
            arguments = _coerce_arguments(function.get("arguments"))
        else:
            name = str(call.get("name") or "").strip()
            arguments = _coerce_arguments(call.get("arguments"))
        result_text = results[index] if index < len(results) else ""
        traces.append(ToolLoopTrace(name=name, arguments=arguments, result_text=result_text))
    return traces


def _coerce_arguments(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return dict(value)
    if isinstance(value, str):
        text = value.strip()
        if text.startswith("{"):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return {}
            if isinstance(parsed, dict):
                return dict(parsed)
    return {}


def _tool_subject(trace: ToolLoopTrace) -> str:
    path = _path_subject(trace.arguments)
    if path:
        return f"path:{path}"
    query = _query_subject(trace.arguments)
    if query:
        return f"{trace.name}:query:{query}"
    return ""


def _path_subject(arguments: dict[str, Any]) -> str:
    for key in _PATH_ARGUMENT_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    patch_text = arguments.get("patch")
    if isinstance(patch_text, str):
        match = re.search(r"^\*\*\* (?:Update|Add|Delete) File:\s*(?P<path>.+)$", patch_text, re.MULTILINE)
        if match:
            return match.group("path").strip()
        match = re.search(r"^\+\+\+\s+(?:b/)?(?P<path>[^\t\n ]+)", patch_text, re.MULTILINE)
        if match and match.group("path") != "/dev/null":
            return match.group("path").strip()
    return ""


def _query_subject(arguments: dict[str, Any]) -> str:
    for key in _QUERY_ARGUMENT_KEYS:
        value = arguments.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _looks_like_failed_tool_result(result_text: str) -> bool:
    normalized = str(result_text or "").strip().lower()
    if not normalized:
        return False
    return (
        normalized.startswith("tool ") and " failed:" in normalized
    ) or normalized.startswith("rejected ") or " rejected " in normalized


def _trace_summary(trace: ToolLoopTrace) -> str:
    subject = _tool_subject(trace) or "no-target"
    failed = " failed" if _looks_like_failed_tool_result(trace.result_text) else ""
    return f"{trace.name}({subject}){failed}"
