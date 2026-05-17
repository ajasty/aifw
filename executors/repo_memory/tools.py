from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any, Callable

from executors.tool_support import (
    FILE_READ_DEFAULT_LINE_END,
    FILE_READ_DEFAULT_LINE_START,
    ProviderFunctionTool,
    coerce_file_read_line_range,
)

from .indexer import TreeSitterRepoIndexer
from .memory import RepoMemoryStore
from .search import RepoSearchService
from .types import Edge, FileRecord, MemoryNote, SymbolRecord


RepoMemoryToolDefinition = ProviderFunctionTool


REPO_MEMORY_TOOL_DEFINITIONS = (
    RepoMemoryToolDefinition(
        name="repo_map",
        description=(
            "Cheap repository orientation tool. Use first for fuzzy exploration when you have a concept, path fragment, "
            "or identifier and want a short list of likely files and symbols before reading source."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["query"],
            "additionalProperties": False,
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Concept, identifier, path fragment, or short phrase to map into candidate files and symbols.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of file and symbol hits to return. Keep small; 5-10 is typical.",
                    "minimum": 1,
                    "maximum": 25,
                    "default": 8,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="symbol_lookup",
        description=(
            "Cheap indexed symbol lookup. Prefer this when you know an identifier name and want declarations/definitions "
            "before reading files."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["name"],
            "additionalProperties": False,
            "properties": {
                "name": {
                    "type": "string",
                    "description": "Function, class, method, type, constant, or variable name to look up.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of symbol matches to return. Keep small unless disambiguation needs more.",
                    "minimum": 1,
                    "maximum": 25,
                    "default": 8,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="search_code_lexical",
        description=(
            "Cheap lexical search using ripgrep. Prefer this before read_span when you know a distinctive literal, "
            "identifier, error text, or include/import string."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["query"],
            "additionalProperties": False,
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Distinctive literal text for ripgrep. Prefer specific identifiers or strings over broad terms.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of matches to return. Keep small; 5-10 is typical.",
                    "minimum": 1,
                    "maximum": 50,
                    "default": 8,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="expand_neighbors",
        description=(
            "Expand the local symbol graph after symbol_lookup to discover nearby callees, callers, or imports without "
            "reading many files."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["symbol_name"],
            "additionalProperties": False,
            "properties": {
                "symbol_name": {
                    "type": "string",
                    "description": "Seed symbol name to expand from, usually after a symbol_lookup result.",
                },
                "hops": {
                    "type": "integer",
                    "description": "Graph hop count to traverse. Usually 1; use 2 only when the immediate neighbors are not enough.",
                    "minimum": 1,
                    "maximum": 3,
                    "default": 1,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="memory_lookup",
        description="Search stored repository memory notes for previously learned facts.",
        parameters_json_schema={
            "type": "object",
            "required": ["query"],
            "additionalProperties": False,
            "properties": {
                "query": {"type": "string", "description": "Memory note query for previously learned repository facts."},
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of notes to return. Keep small unless broad recall is needed.",
                    "minimum": 1,
                    "maximum": 20,
                    "default": 5,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="read_span",
        description=(
            "Preferred source read tool. Read a tight line range from a known file after search_code_lexical, repo_map, "
            "or symbol_lookup. Use this instead of read_file whenever a bounded span is enough."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "anyOf": [
                {"required": ["start_line", "end_line"]},
                {"required": ["line_start", "line_end"]},
            ],
            "additionalProperties": False,
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Exact repository file path to read from, ideally taken from repo_map, symbol_lookup, or search_code_lexical results.",
                },
                "start_line": {
                    "type": "integer",
                    "description": "1-based starting line number. Keep the requested span focused on the code you actually need.",
                    "minimum": 1,
                },
                "end_line": {
                    "type": "integer",
                    "description": "1-based ending line number. Prefer narrow spans; usually under about 120 lines total.",
                    "minimum": 1,
                },
                "line_start": {
                    "type": "integer",
                    "description": "Alias for start_line.",
                    "minimum": 1,
                },
                "line_end": {
                    "type": "integer",
                    "description": "Alias for end_line.",
                    "minimum": 1,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="read_file",
        description=(
            "Read a known repository file. For initial inspection, pass line_start=1 and line_end=200; "
            "expand the range only when needed. Prefer read_span when you already know a tight symbol range."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "additionalProperties": False,
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Exact repository file path to read. Prefer a path discovered from repo_map, symbol_lookup, or search_code_lexical first.",
                },
                "line_start": {
                    "type": "integer",
                    "description": "1-based first line to read. Defaults to 1 when line_end is provided.",
                    "minimum": 1,
                    "default": FILE_READ_DEFAULT_LINE_START,
                },
                "line_end": {
                    "type": "integer",
                    "description": "1-based last line to read. Defaults to 200 when line_start is provided.",
                    "minimum": 1,
                    "default": FILE_READ_DEFAULT_LINE_END,
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="write_memory_note",
        description="Write or update a structured repository memory note after a meaningful read or verified conclusion.",
        parameters_json_schema={
            "type": "object",
            "required": ["note"],
            "additionalProperties": False,
            "properties": {
                "note": {
                    "type": "object",
                    "description": "Structured MemoryNote payload.",
                    "required": ["path", "file_sha256"],
                    "additionalProperties": False,
                    "properties": {
                        "key": {"type": "string"},
                        "path": {"type": "string"},
                        "symbol": {"type": "string"},
                        "file_sha256": {"type": "string"},
                        "summary": {"type": "string"},
                        "facts": {"type": "array", "items": {"type": "string"}},
                        "open_questions": {"type": "array", "items": {"type": "string"}},
                        "confidence": {"type": "number"},
                        "created_at": {"type": "string"},
                        "stale": {"type": "boolean"},
                    },
                },
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="get_file_hash",
        description="Cheap staleness check for a repository file. Use this when you only need to know whether a file changed.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "File path to hash."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="reindex_file",
        description="Reindex a single repository file and refresh its in-memory symbols and notes.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "File path to reindex."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="reindex_repo",
        description="Reindex a repository root and refresh the in-memory symbol graph.",
        parameters_json_schema={
            "type": "object",
            "required": ["root"],
            "additionalProperties": False,
            "properties": {
                "root": {"type": "string", "description": "Repository root directory to index."},
            },
        },
    ),
)

REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME = {
    tool.name: tool for tool in REPO_MEMORY_TOOL_DEFINITIONS
}
REPO_MEMORY_TOOL_NAMES = tuple(tool.name for tool in REPO_MEMORY_TOOL_DEFINITIONS)
_REPO_MAP_CACHE_NAME = ".repo_map"


class RepositoryMemoryToolbox:
    def __init__(
        self,
        *,
        roots: list[Path],
        resolve_path: Callable[[object], Path],
    ) -> None:
        self._roots = [root.expanduser().resolve(strict=False) for root in roots]
        self._resolve_path = resolve_path
        self._attempted_cache_load_roots: set[str] = set()
        self._refreshed_roots: set[str] = set()
        self._store = RepoMemoryStore()
        self._indexer = TreeSitterRepoIndexer(self._store)
        self._search = RepoSearchService(
            self._store,
            self._indexer,
            default_roots=self._roots,
            ensure_root_indexed=self._ensure_root_indexed,
        )
        for root in self._roots:
            if root.exists() and root.is_dir():
                self._indexer.watch_root(root)

    def close(self) -> None:
        for root_text in self._store.indexed_roots():
            root = Path(root_text)
            if root.exists() and root.is_dir():
                self._save_root_cache(root)
        self._indexer.close()

    def supported_tools(self) -> list[str]:
        return list(REPO_MEMORY_TOOL_NAMES)

    def peek_file_hash(self, path: Path) -> str | None:
        return self._search.peek_file_hash(path)

    def execute(self, tool_name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        if tool_name == "repo_map":
            result = self._search.repo_map(
                str(arguments.get("query") or ""),
                int(arguments.get("limit", 20) or 20),
            )
            return self._serialize_payload(result)
        if tool_name == "symbol_lookup":
            result = self._search.symbol_lookup(
                str(arguments.get("name") or ""),
                int(arguments.get("limit", 20) or 20),
            )
            return self._serialize_payload(result)
        if tool_name == "search_code_lexical":
            return self._search.search_code_lexical(
                str(arguments.get("query") or ""),
                int(arguments.get("limit", 20) or 20),
            )
        if tool_name == "expand_neighbors":
            result = self._search.expand_neighbors(
                str(arguments.get("symbol_name") or ""),
                int(arguments.get("hops", 1) or 1),
            )
            return self._serialize_payload(result)
        if tool_name == "memory_lookup":
            self._search.ensure_default_indexed()
            notes = self._store.memory_lookup(
                str(arguments.get("query") or ""),
                int(arguments.get("limit", 10) or 10),
            )
            return {"query": str(arguments.get("query") or ""), "notes": [asdict(note) for note in notes]}
        if tool_name == "read_span":
            start_line, end_line = _coerce_read_span_line_range(arguments)
            return self._search.read_span(
                self._resolve_path(arguments.get("path")),
                start_line,
                end_line,
            )
        if tool_name == "read_file":
            line_range = coerce_file_read_line_range(arguments)
            return self._search.read_file(
                self._resolve_path(arguments.get("path")),
                line_start=line_range[0] if line_range is not None else None,
                line_end=line_range[1] if line_range is not None else None,
            )
        if tool_name == "write_memory_note":
            payload = arguments.get("note")
            if payload is None:
                raise RuntimeError("write_memory_note requires a note object.")
            if not isinstance(payload, (dict, MemoryNote)):
                raise RuntimeError("write_memory_note requires note to be a dict or MemoryNote.")
            if isinstance(payload, dict) and payload.get("path"):
                payload = dict(payload)
                payload["path"] = str(self._resolve_path(payload.get("path")))
            note = self._store.write_note(payload)
            root = self._root_for_path(Path(note.path))
            if root is not None:
                self._save_root_cache(root)
            return {"note": asdict(note)}
        if tool_name == "get_file_hash":
            return self._search.get_file_hash(self._resolve_path(arguments.get("path")))
        if tool_name == "reindex_file":
            path = self._resolve_path(arguments.get("path"))
            root = self._root_for_path(path)
            if root is not None:
                self._load_root_cache(root)
            result = self._indexer.reindex_file(path)
            if root is not None:
                self._save_root_cache(root)
            return result
        if tool_name == "reindex_repo":
            return self._reindex_root(self._resolve_path(arguments.get("root")))
        raise RuntimeError(f"Unsupported repo memory tool: {tool_name}")

    def _serialize_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        serialized: dict[str, Any] = {}
        for key, value in payload.items():
            if isinstance(value, (FileRecord, SymbolRecord, Edge, MemoryNote)):
                serialized[key] = asdict(value)
            elif isinstance(value, list):
                serialized[key] = [
                    asdict(item) if isinstance(item, (FileRecord, SymbolRecord, Edge, MemoryNote)) else item
                    for item in value
                ]
            else:
                serialized[key] = value
        return serialized

    def _ensure_root_indexed(self, root: Path) -> None:
        resolved_root = root.expanduser().resolve(strict=False)
        root_key = str(resolved_root)
        if root_key in self._refreshed_roots:
            return
        self._load_root_cache(resolved_root)
        self._indexer.reindex_repo(resolved_root)
        self._save_root_cache(resolved_root)
        self._refreshed_roots.add(root_key)

    def _reindex_root(self, root: Path) -> dict[str, Any]:
        resolved_root = root.expanduser().resolve(strict=False)
        self._load_root_cache(resolved_root)
        result = self._indexer.reindex_repo(resolved_root)
        self._save_root_cache(resolved_root)
        self._refreshed_roots.add(str(resolved_root))
        return result

    def _load_root_cache(self, root: Path) -> bool:
        resolved_root = root.expanduser().resolve(strict=False)
        root_key = str(resolved_root)
        if root_key in self._attempted_cache_load_roots:
            return False
        self._attempted_cache_load_roots.add(root_key)
        cache_path = self._cache_path_for_root(resolved_root)
        if not cache_path.exists() or not cache_path.is_file():
            return False
        try:
            payload = json.loads(cache_path.read_text(encoding="utf-8"))
            self._store.import_root_state(payload, root=root_key)
        except Exception:
            return False
        return True

    def _save_root_cache(self, root: Path) -> None:
        resolved_root = root.expanduser().resolve(strict=False)
        if not resolved_root.exists() or not resolved_root.is_dir():
            return
        cache_path = self._cache_path_for_root(resolved_root)
        payload = self._store.export_root_state(str(resolved_root))
        temp_path = cache_path.with_name(f"{cache_path.name}.tmp")
        temp_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        temp_path.replace(cache_path)
        self._attempted_cache_load_roots.add(str(resolved_root))

    def _cache_path_for_root(self, root: Path) -> Path:
        return root.expanduser().resolve(strict=False) / _REPO_MAP_CACHE_NAME

    def _root_for_path(self, path: Path) -> Path | None:
        resolved_path = path.expanduser().resolve(strict=False)
        for root in sorted(self._roots, key=lambda item: len(str(item)), reverse=True):
            try:
                resolved_path.relative_to(root)
            except ValueError:
                continue
            return root
        return None


def _coerce_read_span_line_range(arguments: dict[str, Any]) -> tuple[int, int]:
    start_line = _coerce_required_positive_int(
        _first_present_argument(arguments, ("start_line", "line_start")),
        label="start_line",
    )
    end_line = _coerce_required_positive_int(
        _first_present_argument(arguments, ("end_line", "line_end")),
        label="end_line",
    )
    if end_line < start_line:
        raise RuntimeError("read_span requires positive line numbers with end_line >= start_line.")
    return start_line, end_line


def _first_present_argument(arguments: dict[str, Any], keys: tuple[str, ...]) -> Any:
    for key in keys:
        if key in arguments:
            return arguments.get(key)
    return None


def _coerce_required_positive_int(value: Any, *, label: str) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"read_span requires {label}.") from exc
    if number <= 0:
        raise RuntimeError("read_span requires positive line numbers with end_line >= start_line.")
    return number


__all__ = [
    "REPO_MEMORY_TOOL_DEFINITIONS",
    "REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME",
    "REPO_MEMORY_TOOL_NAMES",
    "RepoMemoryToolDefinition",
    "RepositoryMemoryToolbox",
]
