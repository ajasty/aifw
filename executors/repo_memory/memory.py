from __future__ import annotations

import hashlib
import re
import threading
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Iterable

from .types import Edge, FileRecord, MemoryNote, SymbolRecord


_TOKEN_RE = re.compile(r"[A-Za-z0-9_./:-]+")


def utc_now_text() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def _tokenize(text: str) -> list[str]:
    return [match.group(0).lower() for match in _TOKEN_RE.finditer(text or "")]


def _text_contains(text: str, token: str) -> bool:
    return token in (text or "").lower()


def _note_key_from_fields(
    *,
    path: str,
    symbol: str,
    file_sha256: str,
    summary: str,
    facts: list[str],
    open_questions: list[str],
) -> str:
    digest = hashlib.sha1(
        "\n".join(
            [
                path,
                symbol,
                file_sha256,
                summary,
                "\n".join(facts),
                "\n".join(open_questions),
            ]
        ).encode("utf-8")
    ).hexdigest()
    return f"{path}:{symbol or '_'}:{digest[:12]}"


def coerce_memory_note(note: MemoryNote | dict[str, Any]) -> MemoryNote:
    if isinstance(note, MemoryNote):
        normalized = note
    elif isinstance(note, dict):
        facts = [str(item).strip() for item in note.get("facts", []) if str(item).strip()]
        open_questions = [
            str(item).strip()
            for item in note.get("open_questions", [])
            if str(item).strip()
        ]
        path = str(note.get("path") or "").strip()
        symbol = str(note.get("symbol") or "").strip()
        file_sha256 = str(note.get("file_sha256") or "").strip()
        summary = str(note.get("summary") or "").strip()
        key = str(note.get("key") or "").strip()
        if not key:
            key = _note_key_from_fields(
                path=path,
                symbol=symbol,
                file_sha256=file_sha256,
                summary=summary,
                facts=facts,
                open_questions=open_questions,
            )
        normalized = MemoryNote(
            key=key,
            path=path,
            symbol=symbol,
            file_sha256=file_sha256,
            summary=summary,
            facts=facts,
            open_questions=open_questions,
            confidence=max(0.0, min(1.0, float(note.get("confidence", 0.0) or 0.0))),
            created_at=str(note.get("created_at") or "").strip() or utc_now_text(),
            stale=bool(note.get("stale", False)),
        )
    else:
        raise TypeError("note must be a MemoryNote or a dict")
    if not normalized.path:
        raise ValueError("MemoryNote.path is required")
    if not normalized.file_sha256:
        raise ValueError("MemoryNote.file_sha256 is required")
    if not normalized.summary and not normalized.facts:
        raise ValueError("MemoryNote.summary or facts are required")
    if not normalized.created_at:
        normalized.created_at = utc_now_text()
    return normalized


class RepoMemoryStore:
    def __init__(self) -> None:
        self.files_by_path: dict[str, FileRecord] = {}
        self.symbols_by_name: dict[str, list[SymbolRecord]] = {}
        self.symbols_by_path: dict[str, list[SymbolRecord]] = {}
        self.edges_by_symbol: dict[int, list[Edge]] = {}
        self.notes_by_key: dict[str, MemoryNote] = {}
        self.notes_by_path: dict[str, list[MemoryNote]] = {}
        self._symbols_by_id: dict[int, SymbolRecord] = {}
        self._indexed_roots: set[str] = set()
        self._next_symbol_id = 1
        self._lock = threading.RLock()

    def allocate_symbol_id(self) -> int:
        with self._lock:
            value = self._next_symbol_id
            self._next_symbol_id += 1
            return value

    def remember_root(self, root: str) -> None:
        with self._lock:
            self._indexed_roots.add(root)

    def indexed_roots(self) -> list[str]:
        with self._lock:
            return sorted(self._indexed_roots)

    def indexed_file_count(self) -> int:
        with self._lock:
            return len(self.files_by_path)

    def get_file_record(self, path: str) -> FileRecord | None:
        with self._lock:
            return self.files_by_path.get(path)

    def get_symbol(self, symbol_id: int) -> SymbolRecord | None:
        with self._lock:
            return self._symbols_by_id.get(symbol_id)

    def list_files(self) -> list[FileRecord]:
        with self._lock:
            return list(self.files_by_path.values())

    def list_symbols(self) -> list[SymbolRecord]:
        with self._lock:
            return list(self._symbols_by_id.values())

    def list_notes(self) -> list[MemoryNote]:
        with self._lock:
            return list(self.notes_by_key.values())

    def get_symbols_for_name(self, name: str) -> list[SymbolRecord]:
        normalized = str(name or "").strip()
        lowered = normalized.lower()
        with self._lock:
            exact = list(self.symbols_by_name.get(normalized, ()))
            if exact:
                return exact
            fuzzy: list[SymbolRecord] = []
            for symbol_name, records in self.symbols_by_name.items():
                if lowered and lowered in symbol_name.lower():
                    fuzzy.extend(records)
            return fuzzy

    def get_symbols_for_path(self, path: str) -> list[SymbolRecord]:
        with self._lock:
            return list(self.symbols_by_path.get(path, ()))

    def get_edges_for_symbol(self, symbol_id: int) -> list[Edge]:
        with self._lock:
            return list(self.edges_by_symbol.get(symbol_id, ()))

    def replace_file_index(
        self,
        *,
        file_record: FileRecord,
        symbols: Iterable[SymbolRecord],
        edges: Iterable[Edge],
    ) -> dict[str, int]:
        path = file_record.path
        new_symbols = list(symbols)
        new_edges = list(edges)
        with self._lock:
            self._remove_file_symbols_locked(path)
            self.files_by_path[path] = file_record
            self.symbols_by_path[path] = new_symbols
            for symbol in new_symbols:
                self._symbols_by_id[symbol.id] = symbol
                self.symbols_by_name.setdefault(symbol.name, []).append(symbol)
            for edge in new_edges:
                self.edges_by_symbol.setdefault(edge.src_symbol_id, []).append(edge)
            stale_count = self._mark_notes_stale_for_path_locked(path, file_record.sha256)
            return {
                "symbol_count": len(new_symbols),
                "edge_count": len(new_edges),
                "stale_note_count": stale_count,
            }

    def remove_file(self, path: str) -> dict[str, int]:
        with self._lock:
            removed_symbols = len(self.symbols_by_path.get(path, ()))
            self.files_by_path.pop(path, None)
            self._remove_file_symbols_locked(path)
            stale_count = self._mark_notes_stale_for_path_locked(path, "")
            return {"removed_symbol_count": removed_symbols, "stale_note_count": stale_count}

    def write_note(self, note: MemoryNote | dict[str, Any]) -> MemoryNote:
        normalized = coerce_memory_note(note)
        with self._lock:
            existing = self.notes_by_key.get(normalized.key)
            if existing is not None and existing.path != normalized.path:
                self.notes_by_path[existing.path] = [
                    item for item in self.notes_by_path.get(existing.path, ()) if item.key != existing.key
                ]
                if not self.notes_by_path[existing.path]:
                    self.notes_by_path.pop(existing.path, None)
            self.notes_by_key[normalized.key] = normalized
            path_notes = [item for item in self.notes_by_path.get(normalized.path, ()) if item.key != normalized.key]
            path_notes.append(normalized)
            path_notes.sort(key=lambda item: (item.stale, item.created_at, item.key))
            self.notes_by_path[normalized.path] = path_notes
            return normalized

    def memory_lookup(self, query: str, limit: int = 10) -> list[MemoryNote]:
        lowered = str(query or "").strip().lower()
        tokens = _tokenize(lowered)
        if not lowered:
            return []
        with self._lock:
            scored: list[tuple[float, MemoryNote]] = []
            for note in self.notes_by_key.values():
                score = self._score_note(note, lowered=lowered, tokens=tokens)
                if score <= 0:
                    continue
                scored.append((score, note))
        scored.sort(
            key=lambda item: (
                -item[0],
                item[1].stale,
                -item[1].confidence,
                item[1].created_at,
                item[1].key,
            )
        )
        return [note for _, note in scored[: max(1, int(limit))]]

    def notes_for_path(self, path: str) -> list[MemoryNote]:
        with self._lock:
            return list(self.notes_by_path.get(path, ()))

    def _score_note(self, note: MemoryNote, *, lowered: str, tokens: list[str]) -> float:
        score = 0.0
        if lowered == note.path.lower():
            score += 20.0
        if note.symbol and lowered == note.symbol.lower():
            score += 18.0
        if _text_contains(note.path, lowered):
            score += 8.0
        if note.symbol and _text_contains(note.symbol, lowered):
            score += 8.0
        if _text_contains(note.summary, lowered):
            score += 7.0
        for fact in note.facts:
            if _text_contains(fact, lowered):
                score += 6.0
        for token in tokens:
            if _text_contains(note.path, token):
                score += 2.5
            if note.symbol and _text_contains(note.symbol, token):
                score += 2.5
            if _text_contains(note.summary, token):
                score += 2.0
            for fact in note.facts:
                if _text_contains(fact, token):
                    score += 1.5
        score += max(0.0, min(1.0, note.confidence)) * 2.0
        if note.stale:
            score -= 4.0
        return score

    def _mark_notes_stale_for_path_locked(self, path: str, current_sha256: str) -> int:
        notes = self.notes_by_path.get(path)
        if not notes:
            return 0
        stale_count = 0
        updated: list[MemoryNote] = []
        for note in notes:
            should_stale = not current_sha256 or note.file_sha256 != current_sha256
            if should_stale and not note.stale:
                note = replace(note, stale=True)
                self.notes_by_key[note.key] = note
                stale_count += 1
            updated.append(note)
        self.notes_by_path[path] = updated
        return stale_count

    def _remove_file_symbols_locked(self, path: str) -> None:
        removed_symbols = self.symbols_by_path.pop(path, [])
        removed_ids = {symbol.id for symbol in removed_symbols}
        for symbol in removed_symbols:
            self._symbols_by_id.pop(symbol.id, None)
            existing = [item for item in self.symbols_by_name.get(symbol.name, ()) if item.id != symbol.id]
            if existing:
                self.symbols_by_name[symbol.name] = existing
            else:
                self.symbols_by_name.pop(symbol.name, None)
        for symbol_id in removed_ids:
            self.edges_by_symbol.pop(symbol_id, None)
