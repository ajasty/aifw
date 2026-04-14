from __future__ import annotations

from dataclasses import dataclass, field


@dataclass(slots=True, frozen=True)
class FileRecord:
    path: str
    language: str
    sha256: str
    mtime: float
    summary: str


@dataclass(slots=True, frozen=True)
class SymbolRecord:
    id: int
    name: str
    kind: str
    path: str
    start_line: int
    end_line: int
    signature: str
    parent: str
    file_sha256: str


@dataclass(slots=True, frozen=True)
class Edge:
    src_symbol_id: int
    dst_name: str
    edge_type: str


@dataclass(slots=True)
class MemoryNote:
    key: str
    path: str
    symbol: str
    file_sha256: str
    summary: str
    facts: list[str] = field(default_factory=list)
    open_questions: list[str] = field(default_factory=list)
    confidence: float = 0.0
    created_at: str = ""
    stale: bool = False
