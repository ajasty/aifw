from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


REPO_MEMORY_PROMPT_BLOCK = """You have repository memory tools.
Use memory_lookup before reading source.
Prefer symbol_lookup and search_code_lexical before read_span.
Prefer read_span before read_file.
Do not reread unchanged files when a valid memory note already contains the needed facts.
Only reread when exact syntax is required, the note is stale/incomplete, or new dependencies are needed.
After a meaningful read, write a structured memory note.
Do not repeat equivalent searches or reads unless you can name the missing fact.
Once enough evidence is available, stop using tools and answer."""


@dataclass(slots=True)
class _ReadState:
    sha256: str
    count: int
    last_seen_monotonic: float


class RepoMemoryControllerPolicy:
    def __init__(
        self,
        *,
        repeat_window_seconds: float = 8.0,
        max_unchanged_rereads: int = 2,
    ) -> None:
        self._repeat_window_seconds = float(repeat_window_seconds)
        self._max_unchanged_rereads = max(1, int(max_unchanged_rereads))
        self._recent_calls: dict[str, float] = {}
        self._reads_by_path: dict[str, _ReadState] = {}

    def before_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        current_file_hash: str | None = None,
    ) -> None:
        now = time.monotonic()
        self._prune(now)
        fingerprint = self._fingerprint(tool_name, arguments)
        last_seen = self._recent_calls.get(fingerprint)
        if last_seen is not None and now - last_seen < self._repeat_window_seconds:
            raise RuntimeError(
                f"Rejected repeated {tool_name} call within the short-window controller cooldown."
            )
        if tool_name not in {"read_file", "read_span"}:
            return
        raw_path = str(arguments.get("path") or "").strip()
        if not raw_path or not current_file_hash:
            return
        normalized_path = str(Path(raw_path).expanduser().resolve(strict=False))
        read_state = self._reads_by_path.get(normalized_path)
        if read_state is None:
            return
        if read_state.sha256 == current_file_hash and read_state.count >= self._max_unchanged_rereads:
            raise RuntimeError(
                "Rejected reread of an unchanged file because the repeated-read cap has been reached. "
                "Use memory_lookup, symbol_lookup, search_code_lexical, or a narrower read_span first."
            )

    def record_result(self, tool_name: str, arguments: dict[str, Any], result: dict[str, Any]) -> None:
        now = time.monotonic()
        self._recent_calls[self._fingerprint(tool_name, arguments)] = now
        if tool_name not in {"read_file", "read_span"}:
            return
        path = str(result.get("path") or arguments.get("path") or "").strip()
        sha256 = str(result.get("sha256") or "").strip()
        if not path or not sha256:
            return
        normalized_path = str(Path(path).expanduser().resolve(strict=False))
        current = self._reads_by_path.get(normalized_path)
        if current is None or current.sha256 != sha256:
            self._reads_by_path[normalized_path] = _ReadState(
                sha256=sha256,
                count=1,
                last_seen_monotonic=now,
            )
            return
        current.count += 1
        current.last_seen_monotonic = now

    def _fingerprint(self, tool_name: str, arguments: dict[str, Any]) -> str:
        normalized = json.dumps(arguments, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return f"{tool_name}:{normalized}"

    def _prune(self, now: float) -> None:
        stale_calls = [
            key
            for key, last_seen in self._recent_calls.items()
            if now - last_seen > self._repeat_window_seconds
        ]
        for key in stale_calls:
            self._recent_calls.pop(key, None)
        stale_reads = [
            path
            for path, read_state in self._reads_by_path.items()
            if now - read_state.last_seen_monotonic > max(self._repeat_window_seconds, 30.0)
        ]
        for path in stale_reads:
            self._reads_by_path.pop(path, None)
