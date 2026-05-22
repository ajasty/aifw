from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable

from .indexer import TreeSitterRepoIndexer, compute_sha256
from .memory import RepoMemoryStore
from .types import Edge, FileRecord, SymbolRecord


RG_SEARCH_TIMEOUT_SECONDS = 45.0


class RepoSearchService:
    def __init__(
        self,
        store: RepoMemoryStore,
        indexer: TreeSitterRepoIndexer,
        *,
        default_roots: list[Path] | None = None,
        ensure_root_indexed: Callable[[Path], None] | None = None,
    ) -> None:
        self._store = store
        self._indexer = indexer
        self._default_roots = [root.resolve(strict=False) for root in (default_roots or [])]
        self._ensure_root_indexed = ensure_root_indexed

    def ensure_default_indexed(self) -> None:
        indexed_roots = set(self._store.indexed_roots())
        for root in self._default_roots:
            if root.exists() and root.is_dir():
                resolved_root = str(root.resolve(strict=False))
                if resolved_root in indexed_roots:
                    continue
                if self._ensure_root_indexed is not None:
                    self._ensure_root_indexed(root)
                else:
                    self._indexer.reindex_repo(root)
                indexed_roots = set(self._store.indexed_roots())

    def candidate_roots(self) -> list[Path]:
        indexed_roots = [Path(root) for root in self._store.indexed_roots()]
        if indexed_roots:
            return indexed_roots
        return [root for root in self._default_roots if root.exists()]

    def peek_file_hash(self, path: Path) -> str | None:
        resolved = path.expanduser().resolve(strict=False)
        if not resolved.exists() or not resolved.is_file():
            return None
        record = self._store.get_file_record(str(resolved))
        stat = resolved.stat()
        if record is not None and float(record.mtime) == float(stat.st_mtime):
            return record.sha256
        return compute_sha256(resolved)

    def repo_map(self, query: str, limit: int = 20) -> dict[str, Any]:
        lowered = str(query or "").strip().lower()
        if not lowered:
            raise RuntimeError("repo_map requires a non-empty query.")
        self.ensure_default_indexed()
        files = self._score_files(lowered, limit)
        symbols = self._score_symbols(lowered, limit)
        return {
            "query": query,
            "files": files,
            "symbols": symbols,
            "indexed_file_count": self._store.indexed_file_count(),
        }

    def symbol_lookup(self, name: str, limit: int = 20) -> dict[str, Any]:
        normalized = str(name or "").strip()
        if not normalized:
            raise RuntimeError("symbol_lookup requires a non-empty name.")
        self.ensure_default_indexed()
        normalized_limit = max(1, int(limit))
        symbols = sorted(
            self._store.get_symbols_for_name(normalized),
            key=lambda item: (item.name.lower() != normalized.lower(), item.path, item.start_line, item.name),
        )
        return {"name": normalized, "symbols": symbols[:normalized_limit], "limit": normalized_limit}

    def search_code_lexical(self, query: str, limit: int = 20) -> dict[str, Any]:
        normalized = str(query or "").strip()
        if not normalized:
            raise RuntimeError("search_code_lexical requires a non-empty query.")
        roots = self.candidate_roots()
        if not roots:
            self.ensure_default_indexed()
            roots = self.candidate_roots()
        if not roots:
            return {"query": normalized, "matches": []}
        command = [
            "rg",
            "--vimgrep",
            "--color",
            "never",
            "--smart-case",
            "--fixed-strings",
            "--",
            normalized,
            *[str(root) for root in roots],
        ]
        try:
            completed = subprocess.run(
                command,
                capture_output=True,
                text=True,
                check=False,
                timeout=RG_SEARCH_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            root_label = ", ".join(str(root) for root in roots[:3])
            if len(roots) > 3:
                root_label += f", and {len(roots) - 3} more"
            raise RuntimeError(
                "search_code_lexical timed out after "
                f"{RG_SEARCH_TIMEOUT_SECONDS:g}s while searching {len(roots)} root(s): {root_label}. "
                "Use a more specific query or attach the file executor to a narrower root."
            ) from exc
        if completed.returncode not in {0, 1}:
            message = (completed.stderr or completed.stdout or "").strip()
            raise RuntimeError(message or f"rg exited with status {completed.returncode}")
        matches: list[dict[str, Any]] = []
        for raw_line in completed.stdout.splitlines():
            try:
                path_text, line_text, _column_text, line_source = raw_line.split(":", 3)
            except ValueError:
                continue
            matches.append(
                {
                    "path": str(Path(path_text).resolve(strict=False)),
                    "line": int(line_text),
                    "text": line_source.rstrip("\n"),
                }
            )
            if len(matches) >= max(1, int(limit)):
                break
        return {"query": normalized, "matches": matches}

    def expand_neighbors(self, symbol_name: str, hops: int = 1) -> dict[str, Any]:
        normalized = str(symbol_name or "").strip()
        if not normalized:
            raise RuntimeError("expand_neighbors requires a non-empty symbol_name.")
        self.ensure_default_indexed()
        frontier = self._store.get_symbols_for_name(normalized)
        visited_symbol_ids = {symbol.id for symbol in frontier}
        collected_symbols = list(frontier)
        collected_edges: list[Edge] = []
        unresolved: set[str] = set()
        remaining_hops = max(1, int(hops))
        current_layer = list(frontier)
        while current_layer and remaining_hops > 0:
            next_layer: list[SymbolRecord] = []
            for symbol in current_layer:
                for edge in self._store.get_edges_for_symbol(symbol.id):
                    collected_edges.append(edge)
                    matched = self._store.get_symbols_for_name(edge.dst_name)
                    if not matched:
                        unresolved.add(edge.dst_name)
                        continue
                    for neighbor in matched:
                        if neighbor.id in visited_symbol_ids:
                            continue
                        visited_symbol_ids.add(neighbor.id)
                        collected_symbols.append(neighbor)
                        next_layer.append(neighbor)
            current_layer = next_layer
            remaining_hops -= 1
        collected_symbols.sort(key=lambda item: (item.path, item.start_line, item.name, item.kind))
        collected_edges = _unique_edges(collected_edges)
        return {
            "symbol_name": normalized,
            "hops": max(1, int(hops)),
            "roots": frontier,
            "symbols": collected_symbols,
            "edges": collected_edges,
            "unresolved": sorted(unresolved),
        }

    def read_span(self, path: Path, start_line: int, end_line: int) -> dict[str, Any]:
        resolved = path.expanduser().resolve(strict=False)
        if start_line <= 0 or end_line <= 0 or end_line < start_line:
            raise RuntimeError("read_span requires positive line numbers with end_line >= start_line.")
        self._indexer.ensure_current(resolved)
        sha256 = self.peek_file_hash(resolved)
        if sha256 is None:
            raise RuntimeError(f"Path does not exist: {resolved}")
        lines: list[str] = []
        with resolved.open("r", encoding="utf-8", errors="replace") as handle:
            for line_number, line_text in enumerate(handle, start=1):
                if line_number < start_line:
                    continue
                if line_number > end_line:
                    break
                lines.append(line_text)
        return {
            "path": str(resolved),
            "start_line": start_line,
            "end_line": end_line,
            "content": "".join(lines),
            "sha256": sha256,
        }

    def read_file(self, path: Path, *, line_start: int | None = None, line_end: int | None = None) -> dict[str, Any]:
        resolved = path.expanduser().resolve(strict=False)
        self._indexer.ensure_current(resolved)
        sha256 = self.peek_file_hash(resolved)
        if sha256 is None:
            raise RuntimeError(f"Path does not exist: {resolved}")
        if line_start is None and line_end is None:
            content = resolved.read_text(encoding="utf-8", errors="replace")
            return {
                "path": str(resolved),
                "content": content,
                "size": len(content),
                "sha256": sha256,
            }
        if line_start is None or line_end is None:
            raise RuntimeError("read_file requires both line_start and line_end when using a line range.")
        content = _read_text_line_range(resolved, line_start=line_start, line_end=line_end)
        return {
            "path": str(resolved),
            "content": content,
            "size": len(content),
            "sha256": sha256,
            "line_start": line_start,
            "line_end": line_end,
        }

    def get_file_hash(self, path: Path) -> dict[str, Any]:
        resolved = path.expanduser().resolve(strict=False)
        self._indexer.ensure_current(resolved)
        sha256 = self.peek_file_hash(resolved)
        if sha256 is None:
            raise RuntimeError(f"Path does not exist: {resolved}")
        return {"path": str(resolved), "sha256": sha256}

    def _score_files(self, lowered_query: str, limit: int) -> list[FileRecord]:
        scored: list[tuple[float, FileRecord]] = []
        query_tokens = _tokens(lowered_query)
        for record in self._store.list_files():
            score = 0.0
            path_lower = record.path.lower()
            summary_lower = record.summary.lower()
            if lowered_query == path_lower:
                score += 20.0
            if lowered_query in path_lower:
                score += 8.0
            if lowered_query in summary_lower:
                score += 5.0
            for token in query_tokens:
                if token in path_lower:
                    score += 2.0
                if token in summary_lower:
                    score += 1.0
            if score <= 0:
                continue
            scored.append((score, record))
        scored.sort(key=lambda item: (-item[0], item[1].path))
        return [record for _, record in scored[: max(1, int(limit))]]

    def _score_symbols(self, lowered_query: str, limit: int) -> list[SymbolRecord]:
        scored: list[tuple[float, SymbolRecord]] = []
        query_tokens = _tokens(lowered_query)
        for symbol in self._store.list_symbols():
            score = 0.0
            name_lower = symbol.name.lower()
            signature_lower = symbol.signature.lower()
            path_lower = symbol.path.lower()
            if lowered_query == name_lower:
                score += 20.0
            if lowered_query in name_lower:
                score += 8.0
            if lowered_query in signature_lower:
                score += 4.0
            if lowered_query in path_lower:
                score += 2.0
            for token in query_tokens:
                if token in name_lower:
                    score += 2.0
                if token in signature_lower:
                    score += 1.0
                if token in path_lower:
                    score += 0.5
            if score <= 0:
                continue
            scored.append((score, symbol))
        scored.sort(key=lambda item: (-item[0], item[1].path, item[1].start_line, item[1].name))
        return [symbol for _, symbol in scored[: max(1, int(limit))]]


def _tokens(text: str) -> list[str]:
    return [token for token in text.replace("/", " ").replace(":", " ").split() if token]


def _read_text_line_range(path: Path, *, line_start: int, line_end: int) -> str:
    lines: list[str] = []
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line_number, line_text in enumerate(handle, start=1):
            if line_number < line_start:
                continue
            if line_number > line_end:
                break
            lines.append(line_text)
    return "".join(lines)


def _unique_edges(edges: list[Edge]) -> list[Edge]:
    seen: set[tuple[int, str, str]] = set()
    ordered: list[Edge] = []
    for edge in edges:
        key = (edge.src_symbol_id, edge.dst_name, edge.edge_type)
        if key in seen:
            continue
        seen.add(key)
        ordered.append(edge)
    ordered.sort(key=lambda item: (item.src_symbol_id, item.edge_type, item.dst_name))
    return ordered
