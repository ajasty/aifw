from __future__ import annotations

from typing import Any


REPO_MEMORY_PROMPT_BLOCK = """You have repository memory tools.
Use the cheapest tool that can answer the question.
Preferred order for code exploration: memory_lookup -> repo_map or symbol_lookup or search_code_lexical -> read_span -> read_file.
Use small limits for search/orientation tools unless broad exploration is truly necessary.
Prefer symbol_lookup for known identifiers and search_code_lexical for distinctive literals.
Prefer read_span before read_file when you already know the exact symbol range.
For first-pass read_file calls, pass line_start=1 and line_end=200 and expand only when needed.
After a meaningful read, write a structured memory note.
Once enough evidence is available, stop using tools and answer."""


class RepoMemoryControllerPolicy:
    def __init__(
        self,
        *,
        repeat_window_seconds: float = 8.0,
        max_unchanged_rereads: int = 2,
    ) -> None:
        _ = (repeat_window_seconds, max_unchanged_rereads)

    def before_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        current_file_hash: str | None = None,
        scope_id: str | None = None,
    ) -> None:
        _ = (tool_name, arguments, current_file_hash, scope_id)

    def record_result(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result: dict[str, Any],
        *,
        scope_id: str | None = None,
    ) -> None:
        _ = (tool_name, arguments, result, scope_id)
