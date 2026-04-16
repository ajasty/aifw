from __future__ import annotations

import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


REPO_MEMORY_PROMPT_BLOCK = """You have repository memory tools.
Use the cheapest tool that can answer the question.
Preferred order for code exploration: memory_lookup -> repo_map or symbol_lookup or search_code_lexical -> read_span -> read_file.
Use small limits for search/orientation tools unless broad exploration is truly necessary.
Prefer symbol_lookup for known identifiers and search_code_lexical for distinctive literals.
Prefer read_span before read_file, and keep spans tight when possible.
Use read_file only when the whole file structure matters or the file is small.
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
        self._scope_read_fingerprints: dict[str, dict[str, str]] = {}
        self._scope_blocked_reads: dict[str, dict[str, str]] = {}
        self._scope_last_seen: dict[str, float] = {}

    def before_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        current_file_hash: str | None = None,
        scope_id: str | None = None,
    ) -> None:
        now = time.monotonic()
        self._prune(now)
        if scope_id:
            self._scope_last_seen[scope_id] = now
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
        if scope_id:
            scope_fingerprints = self._scope_read_fingerprints.get(scope_id, {})
            if scope_fingerprints.get(fingerprint) == current_file_hash:
                raise RuntimeError(
                    self._same_response_read_message(
                        tool_name=tool_name,
                        normalized_path=normalized_path,
                    )
                )
            blocked_reads = self._scope_blocked_reads.get(scope_id, {})
            if blocked_reads.get(normalized_path) == current_file_hash:
                raise RuntimeError(
                    self._same_response_dead_end_message(
                        tool_name=tool_name,
                        normalized_path=normalized_path,
                    )
                )
        read_state = self._reads_by_path.get(normalized_path)
        if read_state is None:
            return
        if read_state.sha256 == current_file_hash and read_state.count >= self._max_unchanged_rereads:
            if scope_id:
                self._scope_blocked_reads.setdefault(scope_id, {})[normalized_path] = current_file_hash
            if tool_name == "read_file":
                recovery_hint = (
                    "Reuse the prior full-file read, or switch to read_span with start_line and end_line "
                    "for the exact region you still need."
                )
            else:
                recovery_hint = (
                    "Search or consult memory first, then retry with only the exact lines you still need."
                )
            raise RuntimeError(
                f"Rejected reread of unchanged file {normalized_path} because the repeated-read cap has been reached. "
                f"{recovery_hint} Use memory_lookup, symbol_lookup, or search_code_lexical first when possible."
            )

    def record_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        *,
        scope_id: str | None = None,
    ) -> None:
        now = time.monotonic()
        self._recent_calls[self._fingerprint(tool_name, arguments)] = now
        if tool_name not in {"read_file", "read_span"}:
            return
        path = str(result.get("path") or arguments.get("path") or "").strip()
        sha256 = str(result.get("sha256") or "").strip()
        if not path or not sha256:
            return
        if scope_id:
            self._scope_last_seen[scope_id] = now
            fingerprint = self._fingerprint(tool_name, arguments)
            self._scope_read_fingerprints.setdefault(scope_id, {})[fingerprint] = sha256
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
        stale_scopes = [
            scope_id
            for scope_id, last_seen in self._scope_last_seen.items()
            if now - last_seen > max(self._repeat_window_seconds, 3600.0)
        ]
        for scope_id in stale_scopes:
            self._scope_last_seen.pop(scope_id, None)
            self._scope_read_fingerprints.pop(scope_id, None)
            self._scope_blocked_reads.pop(scope_id, None)

    @staticmethod
    def _same_response_read_message(*, tool_name: str, normalized_path: str) -> str:
        if tool_name == "read_file":
            recovery_hint = (
                "Reuse the prior full-file read, or switch to read_span with start_line and end_line "
                "for the exact region you still need."
            )
        else:
            recovery_hint = (
                "Reuse the prior span result, or search/consult memory first before requesting a different narrow span."
            )
        return (
            f"Rejected repeated {tool_name} call for unchanged file {normalized_path} earlier in this response. "
            f"{recovery_hint} Use memory_lookup, symbol_lookup, or search_code_lexical first when possible."
        )

    @staticmethod
    def _same_response_dead_end_message(*, tool_name: str, normalized_path: str) -> str:
        if tool_name == "read_file":
            recovery_hint = (
                "Reuse the prior full-file read, or switch to read_span with start_line and end_line "
                "for the exact region you still need."
            )
        else:
            recovery_hint = (
                "Search or consult memory first, then retry with only the exact lines you still need."
            )
        return (
            f"Rejected reread of unchanged file {normalized_path} because this dead end was already reached earlier in this response. "
            f"{recovery_hint} Use memory_lookup, symbol_lookup, or search_code_lexical first when possible."
        )
