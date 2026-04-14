from __future__ import annotations

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from .indexer import TreeSitterRepoIndexer
from .memory import RepoMemoryStore
from .search import RepoSearchService
from .types import Edge, FileRecord, MemoryNote, SymbolRecord


@dataclass(slots=True, frozen=True)
class RepoMemoryToolDefinition:
    name: str
    description: str
    parameters_json_schema: dict[str, Any]


REPO_MEMORY_TOOL_DEFINITIONS = (
    RepoMemoryToolDefinition(
        name="repo_map",
        description="Return compact repository file and symbol matches from the in-memory index.",
        parameters_json_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Repository map query."},
                "limit": {"type": "integer", "description": "Maximum number of file and symbol hits to return."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="symbol_lookup",
        description="Look up indexed repository symbols by exact or partial name.",
        parameters_json_schema={
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "description": "Symbol name to look up."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="search_code_lexical",
        description="Search repository text quickly with ripgrep and return compact path/line hits.",
        parameters_json_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Lexical text query for ripgrep."},
                "limit": {"type": "integer", "description": "Maximum number of matches to return."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="expand_neighbors",
        description="Expand indexed symbol neighbors through import/call edges.",
        parameters_json_schema={
            "type": "object",
            "required": ["symbol_name"],
            "properties": {
                "symbol_name": {"type": "string", "description": "Seed symbol name to expand from."},
                "hops": {"type": "integer", "description": "Graph hop count to traverse."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="memory_lookup",
        description="Search stored repository memory notes before rereading source files.",
        parameters_json_schema={
            "type": "object",
            "required": ["query"],
            "properties": {
                "query": {"type": "string", "description": "Memory note search query."},
                "limit": {"type": "integer", "description": "Maximum number of notes to return."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="read_span",
        description="Read an exact line span from a source file and return the current file hash.",
        parameters_json_schema={
            "type": "object",
            "required": ["path", "start_line", "end_line"],
            "properties": {
                "path": {"type": "string", "description": "File path to read from."},
                "start_line": {"type": "integer", "description": "1-based starting line number."},
                "end_line": {"type": "integer", "description": "1-based ending line number."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="read_file",
        description="Read a full source file as a fallback and return the current file hash.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "File path to read."},
            },
        },
    ),
    RepoMemoryToolDefinition(
        name="write_memory_note",
        description="Write or update a structured repository memory note.",
        parameters_json_schema={
            "type": "object",
            "required": ["note"],
            "properties": {
                "note": {
                    "type": "object",
                    "description": "Structured MemoryNote payload.",
                    "required": ["path", "file_sha256"],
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
        description="Return the current sha256 hash for a repository file.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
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


class RepositoryMemoryToolbox:
    def __init__(
        self,
        *,
        roots: list[Path],
        resolve_path: Callable[[object], Path],
    ) -> None:
        self._roots = [root.expanduser().resolve(strict=False) for root in roots]
        self._resolve_path = resolve_path
        self._store = RepoMemoryStore()
        self._indexer = TreeSitterRepoIndexer(self._store)
        self._search = RepoSearchService(self._store, self._indexer, default_roots=self._roots)
        for root in self._roots:
            if root.exists() and root.is_dir():
                self._indexer.watch_root(root)

    def close(self) -> None:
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
            result = self._search.symbol_lookup(str(arguments.get("name") or ""))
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
            notes = self._store.memory_lookup(
                str(arguments.get("query") or ""),
                int(arguments.get("limit", 10) or 10),
            )
            return {"query": str(arguments.get("query") or ""), "notes": [asdict(note) for note in notes]}
        if tool_name == "read_span":
            return self._search.read_span(
                self._resolve_path(arguments.get("path")),
                int(arguments.get("start_line") or 0),
                int(arguments.get("end_line") or 0),
            )
        if tool_name == "read_file":
            return self._search.read_file(self._resolve_path(arguments.get("path")))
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
            return {"note": asdict(note)}
        if tool_name == "get_file_hash":
            return self._search.get_file_hash(self._resolve_path(arguments.get("path")))
        if tool_name == "reindex_file":
            return self._indexer.reindex_file(self._resolve_path(arguments.get("path")))
        if tool_name == "reindex_repo":
            return self._indexer.reindex_repo(self._resolve_path(arguments.get("root")))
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


__all__ = [
    "REPO_MEMORY_TOOL_DEFINITIONS",
    "REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME",
    "REPO_MEMORY_TOOL_NAMES",
    "RepoMemoryToolDefinition",
    "RepositoryMemoryToolbox",
]
