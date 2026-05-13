from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path
from typing import Any

from .memory import RepoMemoryStore
from .types import Edge, FileRecord, SymbolRecord

try:
    from tree_sitter import Language, Node, Parser
except Exception:  # pragma: no cover - dependency import
    Language = Any  # type: ignore[assignment]
    Node = Any  # type: ignore[assignment]
    Parser = None  # type: ignore[assignment]

try:
    from tree_sitter_language_pack import get_language, get_parser
except Exception:  # pragma: no cover - dependency import
    get_language = None
    get_parser = None

try:
    from watchdog.events import FileSystemEvent, FileSystemEventHandler, FileSystemMovedEvent
    from watchdog.observers import Observer
except Exception:  # pragma: no cover - dependency import
    FileSystemEvent = Any  # type: ignore[assignment]
    FileSystemEventHandler = object  # type: ignore[assignment]
    FileSystemMovedEvent = Any  # type: ignore[assignment]
    Observer = None


LANGUAGE_BY_SUFFIX = {
    ".py": "python",
    ".js": "javascript",
    ".jsx": "javascript",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".c": "c",
    ".h": "c",
    ".cc": "cpp",
    ".cpp": "cpp",
    ".cxx": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
}

IGNORED_DIRECTORY_NAMES = {
    ".git",
    ".hg",
    ".svn",
    ".venv",
    "venv",
    "__pycache__",
    "node_modules",
    "dist",
    "build",
    ".mypy_cache",
    ".pytest_cache",
    ".tox",
}

_SYMBOL_DEFINITION_TYPES = {
    "python": {"class_definition", "function_definition"},
    "javascript": {"function_declaration", "class_declaration", "method_definition"},
    "typescript": {"function_declaration", "class_declaration", "method_definition"},
    "c": {"function_definition", "struct_specifier"},
    "cpp": {"function_definition", "struct_specifier", "class_specifier"},
}

_CALL_NODE_TYPES = {
    "python": {"call"},
    "javascript": {"call_expression"},
    "typescript": {"call_expression"},
    "c": {"call_expression"},
    "cpp": {"call_expression"},
}


def detect_language(path: Path) -> str | None:
    return LANGUAGE_BY_SUFFIX.get(path.suffix.lower())


def compute_sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def iter_source_files(root: Path) -> list[Path]:
    results: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(
            [
                name
                for name in dirnames
                if name not in IGNORED_DIRECTORY_NAMES and not name.startswith(".ruff_cache")
            ]
        )
        for filename in sorted(filenames):
            path = Path(dirpath, filename)
            if detect_language(path) is None:
                continue
            results.append(path.resolve(strict=False))
    return results


class _WatchHandler(FileSystemEventHandler):
    def __init__(self, indexer: "TreeSitterRepoIndexer") -> None:
        self._indexer = indexer

    def on_created(self, event: FileSystemEvent) -> None:
        self._indexer.handle_fs_event(event)

    def on_modified(self, event: FileSystemEvent) -> None:
        self._indexer.handle_fs_event(event)

    def on_deleted(self, event: FileSystemEvent) -> None:
        self._indexer.handle_fs_event(event)

    def on_moved(self, event: FileSystemMovedEvent) -> None:
        self._indexer.handle_fs_event(event)


class TreeSitterRepoIndexer:
    def __init__(self, store: RepoMemoryStore) -> None:
        self._store = store
        self._lock = threading.RLock()
        self._parser_by_language: dict[str, object | None] = {}
        self._observer = Observer() if Observer is not None else None
        self._watch_handler = _WatchHandler(self)
        self._scheduled_roots: set[str] = set()
        self._recent_fs_events: dict[str, float] = {}
        self._observer_started = False

    def close(self) -> None:
        if self._observer is None or not self._observer_started:
            return
        self._observer.stop()
        self._observer.join(timeout=2.0)

    def watch_root(self, root: Path) -> None:
        if self._observer is None or not root.exists() or not root.is_dir():
            return
        resolved = str(root.resolve(strict=False))
        with self._lock:
            if resolved in self._scheduled_roots:
                return
            self._observer.schedule(self._watch_handler, resolved, recursive=True)
            self._scheduled_roots.add(resolved)
            if not self._observer_started:
                self._observer.start()
                self._observer_started = True

    def ensure_current(self, path: Path) -> None:
        resolved = path.resolve(strict=False)
        record = self._store.get_file_record(str(resolved))
        if not resolved.exists():
            self._store.remove_file(str(resolved))
            return
        stat = resolved.stat()
        if record is None or float(record.mtime) != float(stat.st_mtime):
            self.reindex_file(resolved)

    def reindex_repo(self, root: Path) -> dict[str, object]:
        resolved_root = root.expanduser().resolve(strict=False)
        if not resolved_root.exists():
            raise RuntimeError(f"Repository root does not exist: {resolved_root}")
        if not resolved_root.is_dir():
            raise RuntimeError(f"Repository root is not a directory: {resolved_root}")
        self._store.remember_root(str(resolved_root))
        self.watch_root(resolved_root)
        refreshed_files = 0
        cached_files = 0
        removed_files = 0
        stale_notes = 0
        seen_paths: set[str] = set()
        for path in iter_source_files(resolved_root):
            resolved_path = path.resolve(strict=False)
            path_text = str(resolved_path)
            seen_paths.add(path_text)
            record = self._store.get_file_record(path_text)
            stat = resolved_path.stat()
            if record is not None and float(record.mtime) == float(stat.st_mtime):
                cached_files += 1
                continue
            result = self.reindex_file(resolved_path)
            if not result.get("indexed", False):
                continue
            refreshed_files += 1
            stale_notes += int(result.get("stale_note_count", 0) or 0)
        for record in list(self._store.list_files()):
            record_path = Path(record.path)
            try:
                record_path.relative_to(resolved_root)
            except ValueError:
                continue
            if record.path in seen_paths:
                continue
            removed = self._store.remove_file(record.path)
            stale_notes += int(removed.get("stale_note_count", 0) or 0)
            removed_files += 1
        indexed_files = 0
        indexed_symbols = 0
        indexed_edges = 0
        for record in self._store.list_files():
            record_path = Path(record.path)
            try:
                record_path.relative_to(resolved_root)
            except ValueError:
                continue
            indexed_files += 1
            symbols = self._store.get_symbols_for_path(record.path)
            indexed_symbols += len(symbols)
            for symbol in symbols:
                indexed_edges += len(self._store.get_edges_for_symbol(symbol.id))
        return {
            "root": str(resolved_root),
            "indexed": True,
            "file_count": indexed_files,
            "symbol_count": indexed_symbols,
            "edge_count": indexed_edges,
            "stale_note_count": stale_notes,
            "updated_file_count": refreshed_files,
            "cached_file_count": cached_files,
            "removed_file_count": removed_files,
        }

    def reindex_file(self, path: Path) -> dict[str, object]:
        resolved = path.expanduser().resolve(strict=False)
        language = detect_language(resolved)
        if not resolved.exists():
            removed = self._store.remove_file(str(resolved))
            return {"path": str(resolved), "indexed": False, **removed}
        if not resolved.is_file():
            return {"path": str(resolved), "indexed": False, "reason": "not_a_file"}
        if language is None:
            removed = self._store.remove_file(str(resolved))
            return {"path": str(resolved), "indexed": False, "reason": "unsupported_language", **removed}
        source = resolved.read_bytes()
        sha256 = compute_sha256_bytes(source)
        parser = self._parser_for_language(language)
        if parser is None:
            return self._replace_file_without_symbols(
                resolved,
                language=language,
                sha256=sha256,
                reason="parser_unavailable",
            )
        parse = getattr(parser, "parse", None)
        if not callable(parse):
            return self._replace_file_without_symbols(
                resolved,
                language=language,
                sha256=sha256,
                reason="parser_missing_parse",
            )
        try:
            tree = parse(source)
        except Exception:
            return self._replace_file_without_symbols(
                resolved,
                language=language,
                sha256=sha256,
                reason="parser_failed",
            )
        symbols, edges = self._extract_symbols_and_edges(
            path=resolved,
            language=language,
            source=source,
            root=tree.root_node,
            file_sha256=sha256,
        )
        summary = _build_file_summary(language, symbols)
        file_record = FileRecord(
            path=str(resolved),
            language=language,
            sha256=sha256,
            mtime=float(resolved.stat().st_mtime),
            summary=summary,
        )
        replacement = self._store.replace_file_index(file_record=file_record, symbols=symbols, edges=edges)
        if not self._is_under_watched_root(resolved):
            self.watch_root(resolved.parent)
        return {
            "path": str(resolved),
            "indexed": True,
            "language": language,
            "sha256": sha256,
            **replacement,
        }

    def handle_fs_event(self, event: FileSystemEvent) -> None:
        if getattr(event, "is_directory", False):
            return
        src_path = Path(str(getattr(event, "src_path", ""))).expanduser().resolve(strict=False)
        now = time.monotonic()
        src_key = str(src_path)
        if now - self._recent_fs_events.get(src_key, 0.0) < 0.2:
            return
        self._recent_fs_events[src_key] = now
        event_type = str(getattr(event, "event_type", "") or "")
        if event_type == "deleted":
            self._store.remove_file(src_key)
            return
        if event_type == "moved":
            self._store.remove_file(src_key)
            dest_path = Path(str(getattr(event, "dest_path", ""))).expanduser().resolve(strict=False)
            if detect_language(dest_path) is not None and dest_path.exists():
                self.reindex_file(dest_path)
            return
        if detect_language(src_path) is None:
            return
        if src_path.exists():
            self.reindex_file(src_path)

    def _parser_for_language(self, language: str) -> object | None:
        parser = self._parser_by_language.get(language)
        if parser is not None or language in self._parser_by_language:
            return parser
        parser = None
        if get_parser is not None:
            try:
                parser = _coerce_tree_sitter_parser(get_parser(language))
            except Exception:
                parser = None
        if parser is None:
            parser = _parser_from_language_pack(language)
        if parser is None and language == "python":
            parser = _parser_from_tree_sitter_python()
        self._parser_by_language[language] = parser
        return parser

    def _replace_file_without_symbols(
        self,
        resolved: Path,
        *,
        language: str,
        sha256: str,
        reason: str,
    ) -> dict[str, object]:
        file_record = FileRecord(
            path=str(resolved),
            language=language,
            sha256=sha256,
            mtime=float(resolved.stat().st_mtime),
            summary=_build_file_summary(language, []),
        )
        replacement = self._store.replace_file_index(file_record=file_record, symbols=[], edges=[])
        if not self._is_under_watched_root(resolved):
            self.watch_root(resolved.parent)
        return {
            "path": str(resolved),
            "indexed": True,
            "language": language,
            "sha256": sha256,
            "parser_available": False,
            "reason": reason,
            **replacement,
        }

    def _is_under_watched_root(self, path: Path) -> bool:
        resolved = path.resolve(strict=False)
        for root_text in self._scheduled_roots:
            root = Path(root_text)
            try:
                resolved.relative_to(root)
                return True
            except ValueError:
                continue
        return False

    def _extract_symbols_and_edges(
        self,
        *,
        path: Path,
        language: str,
        source: bytes,
        root: Node,
        file_sha256: str,
    ) -> tuple[list[SymbolRecord], list[Edge]]:
        if language == "python":
            return self._extract_python(path=path, source=source, root=root, file_sha256=file_sha256)
        if language in {"javascript", "typescript"}:
            return self._extract_jsts(
                path=path,
                language=language,
                source=source,
                root=root,
                file_sha256=file_sha256,
            )
        if language in {"c", "cpp"}:
            return self._extract_c_family(
                path=path,
                language=language,
                source=source,
                root=root,
                file_sha256=file_sha256,
            )
        return [], []

    def _extract_python(
        self,
        *,
        path: Path,
        source: bytes,
        root: Node,
        file_sha256: str,
    ) -> tuple[list[SymbolRecord], list[Edge]]:
        symbols: list[SymbolRecord] = []
        edges: list[Edge] = []

        def walk(container: Node, parent: str = "") -> None:
            for child in container.named_children:
                node = _unwrap_python_definition(child)
                if node.type == "class_definition":
                    name = _field_text(node, "name", source)
                    if not name:
                        continue
                    symbol = self._build_symbol(
                        name=name,
                        kind="class",
                        path=path,
                        node=node,
                        parent=parent,
                        file_sha256=file_sha256,
                        source=source,
                    )
                    symbols.append(symbol)
                    body = node.child_by_field_name("body")
                    if body is not None:
                        walk(body, parent=name)
                elif node.type == "function_definition":
                    name = _field_text(node, "name", source)
                    if not name:
                        continue
                    kind = "method" if parent else "function"
                    symbol = self._build_symbol(
                        name=name,
                        kind=kind,
                        path=path,
                        node=node,
                        parent=parent,
                        file_sha256=file_sha256,
                        source=source,
                    )
                    symbols.append(symbol)
                    body = node.child_by_field_name("body") or node
                    edges.extend(_collect_reference_edges(symbol.id, body, source, "python"))
                elif not parent and node.type in {"import_statement", "import_from_statement"}:
                    for binding_name, imported_name in _python_import_items(node, source):
                        symbol = self._build_symbol(
                            name=binding_name,
                            kind="import",
                            path=path,
                            node=node,
                            parent="",
                            file_sha256=file_sha256,
                            source=source,
                        )
                        symbols.append(symbol)
                        edges.append(Edge(src_symbol_id=symbol.id, dst_name=imported_name, edge_type="imports"))
                elif not parent and node.type in {"assignment", "augmented_assignment"}:
                    target = node.child_by_field_name("left")
                    constant_name = _python_constant_name(target, source)
                    if not constant_name:
                        continue
                    symbols.append(
                        self._build_symbol(
                            name=constant_name,
                            kind="constant",
                            path=path,
                            node=node,
                            parent="",
                            file_sha256=file_sha256,
                            source=source,
                        )
                    )

        walk(root)
        return symbols, _dedupe_edges(edges)

    def _extract_jsts(
        self,
        *,
        path: Path,
        language: str,
        source: bytes,
        root: Node,
        file_sha256: str,
    ) -> tuple[list[SymbolRecord], list[Edge]]:
        symbols: list[SymbolRecord] = []
        edges: list[Edge] = []

        def process_node(node: Node, parent: str = "") -> None:
            if node.type in {"export_statement", "export_declaration"}:
                for child in node.named_children:
                    process_node(child, parent=parent)
                return
            if node.type == "import_statement":
                import_name = _strip_quotes(_field_text(node, "source", source))
                if import_name:
                    symbol = self._build_symbol(
                        name=import_name,
                        kind="import",
                        path=path,
                        node=node,
                        parent="",
                        file_sha256=file_sha256,
                        source=source,
                    )
                    symbols.append(symbol)
                    edges.append(Edge(src_symbol_id=symbol.id, dst_name=import_name, edge_type="imports"))
                return
            if node.type == "function_declaration":
                name = _field_text(node, "name", source)
                if not name:
                    return
                symbol = self._build_symbol(
                    name=name,
                    kind="method" if parent else "function",
                    path=path,
                    node=node,
                    parent=parent,
                    file_sha256=file_sha256,
                    source=source,
                )
                symbols.append(symbol)
                body = node.child_by_field_name("body") or node
                edges.extend(_collect_reference_edges(symbol.id, body, source, language))
                return
            if node.type == "class_declaration":
                class_name = _field_text(node, "name", source)
                if not class_name:
                    return
                symbol = self._build_symbol(
                    name=class_name,
                    kind="class",
                    path=path,
                    node=node,
                    parent=parent,
                    file_sha256=file_sha256,
                    source=source,
                )
                symbols.append(symbol)
                body = node.child_by_field_name("body")
                if body is None:
                    return
                for child in body.named_children:
                    if child.type != "method_definition":
                        continue
                    method_name = _field_text(child, "name", source)
                    if not method_name:
                        continue
                    method_symbol = self._build_symbol(
                        name=method_name,
                        kind="method",
                        path=path,
                        node=child,
                        parent=class_name,
                        file_sha256=file_sha256,
                        source=source,
                    )
                    symbols.append(method_symbol)
                    method_body = child.child_by_field_name("body") or child
                    edges.extend(_collect_reference_edges(method_symbol.id, method_body, source, language))
                return
            if not parent and node.type in {"lexical_declaration", "variable_declaration"}:
                declaration_text = _node_text(node, source)
                if not declaration_text.lstrip().startswith("const "):
                    return
                for child in node.named_children:
                    if child.type != "variable_declarator":
                        continue
                    constant_name = _field_text(child, "name", source) or _first_identifier_text(child, source)
                    if not constant_name:
                        continue
                    symbols.append(
                        self._build_symbol(
                            name=constant_name,
                            kind="constant",
                            path=path,
                            node=child,
                            parent="",
                            file_sha256=file_sha256,
                            source=source,
                        )
                    )

        for child in root.named_children:
            process_node(child)
        return symbols, _dedupe_edges(edges)

    def _extract_c_family(
        self,
        *,
        path: Path,
        language: str,
        source: bytes,
        root: Node,
        file_sha256: str,
    ) -> tuple[list[SymbolRecord], list[Edge]]:
        symbols: list[SymbolRecord] = []
        edges: list[Edge] = []

        def process_node(node: Node, parent: str = "") -> None:
            if node.type in {"namespace_definition", "template_declaration", "linkage_specification"}:
                for child in node.named_children:
                    process_node(child, parent=parent)
                return
            if node.type == "preproc_include":
                import_name = _strip_include_markers(_field_text(node, "path", source))
                if import_name:
                    symbol = self._build_symbol(
                        name=import_name,
                        kind="import",
                        path=path,
                        node=node,
                        parent="",
                        file_sha256=file_sha256,
                        source=source,
                    )
                    symbols.append(symbol)
                    edges.append(Edge(src_symbol_id=symbol.id, dst_name=import_name, edge_type="imports"))
                return
            if node.type == "function_definition":
                name = _extract_declarator_name(node.child_by_field_name("declarator"), source)
                if not name:
                    return
                symbol = self._build_symbol(
                    name=name,
                    kind="method" if parent else "function",
                    path=path,
                    node=node,
                    parent=parent,
                    file_sha256=file_sha256,
                    source=source,
                )
                symbols.append(symbol)
                body = node.child_by_field_name("body") or node
                edges.extend(_collect_reference_edges(symbol.id, body, source, language))
                return
            if node.type in {"struct_specifier", "class_specifier"}:
                class_name = _field_text(node, "name", source)
                if not class_name:
                    return
                symbol = self._build_symbol(
                    name=class_name,
                    kind="class",
                    path=path,
                    node=node,
                    parent=parent,
                    file_sha256=file_sha256,
                    source=source,
                )
                symbols.append(symbol)
                body = node.child_by_field_name("body")
                if body is None:
                    return
                for child in body.named_children:
                    if child.type == "function_definition":
                        process_node(child, parent=class_name)
                return
            if not parent and node.type == "declaration":
                if "const" not in _node_text(node, source) and not any(
                    _looks_constant_name(name) for name in _declaration_names(node, source)
                ):
                    return
                for constant_name in _declaration_names(node, source):
                    if not constant_name:
                        continue
                    symbols.append(
                        self._build_symbol(
                            name=constant_name,
                            kind="constant",
                            path=path,
                            node=node,
                            parent="",
                            file_sha256=file_sha256,
                            source=source,
                        )
                    )

        for child in root.named_children:
            process_node(child)
        return symbols, _dedupe_edges(edges)

    def _build_symbol(
        self,
        *,
        name: str,
        kind: str,
        path: Path,
        node: Node,
        parent: str,
        file_sha256: str,
        source: bytes,
    ) -> SymbolRecord:
        start_line = int(node.start_point[0]) + 1
        end_line = int(node.end_point[0]) + 1
        return SymbolRecord(
            id=self._store.allocate_symbol_id(),
            name=name,
            kind=kind,
            path=str(path),
            start_line=start_line,
            end_line=end_line,
            signature=_signature_for_node(node, source),
            parent=parent,
            file_sha256=file_sha256,
        )


def _unwrap_python_definition(node: Node) -> Node:
    if node.type != "decorated_definition":
        return node
    for child in reversed(node.named_children):
        if child.type in {"class_definition", "function_definition"}:
            return child
    return node


def _node_text(node: Node | None, source: bytes) -> str:
    if node is None:
        return ""
    return source[node.start_byte:node.end_byte].decode("utf-8", errors="replace")


def _field_text(node: Node, field_name: str, source: bytes) -> str:
    return _node_text(node.child_by_field_name(field_name), source).strip()


def _signature_for_node(node: Node, source: bytes) -> str:
    lines = [line.strip() for line in _node_text(node, source).splitlines() if line.strip()]
    if not lines:
        return ""
    return " ".join(lines[:2])[:240]


def _strip_quotes(text: str) -> str:
    if len(text) >= 2 and text[0] in {'"', "'"} and text[-1] == text[0]:
        return text[1:-1]
    return text


def _strip_include_markers(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("<") and cleaned.endswith(">"):
        return cleaned[1:-1]
    return _strip_quotes(cleaned)


def _looks_constant_name(name: str) -> bool:
    return name.isupper() and any(character.isalpha() for character in name)


def _python_constant_name(target: Node | None, source: bytes) -> str:
    if target is None:
        return ""
    name = _node_text(target, source).strip()
    return name if _looks_constant_name(name) else ""


def _python_import_items(node: Node, source: bytes) -> list[tuple[str, str]]:
    if node.type == "import_statement":
        results: list[tuple[str, str]] = []
        for child in node.named_children:
            imported = _node_text(child, source).strip()
            if not imported:
                continue
            binding_name = imported.split(" as ", 1)[-1].split(".")[-1].strip()
            imported_name = imported.split(" as ", 1)[0].strip()
            results.append((binding_name or imported_name, imported_name))
        return results
    module_name = _field_text(node, "module_name", source)
    results = []
    for child in node.named_children[1:]:
        imported = _node_text(child, source).strip()
        if not imported:
            continue
        binding_name = imported.split(" as ", 1)[-1].strip()
        original_name = imported.split(" as ", 1)[0].strip()
        imported_name = f"{module_name}.{original_name}".strip(".") if module_name else original_name
        results.append((binding_name or original_name, imported_name))
    return results


def _first_identifier_text(node: Node, source: bytes) -> str:
    if node.type in {"identifier", "property_identifier", "field_identifier", "type_identifier"}:
        return _node_text(node, source).strip()
    for child in node.named_children:
        result = _first_identifier_text(child, source)
        if result:
            return result
    return ""


def _extract_declarator_name(node: Node | None, source: bytes) -> str:
    if node is None:
        return ""
    if node.type in {"identifier", "field_identifier", "type_identifier"}:
        return _node_text(node, source).strip()
    declarator = node.child_by_field_name("declarator")
    if declarator is not None and declarator is not node:
        name = _extract_declarator_name(declarator, source)
        if name:
            return name
    for child in node.named_children:
        name = _extract_declarator_name(child, source)
        if name:
            return name
    return ""


def _declaration_names(node: Node, source: bytes) -> list[str]:
    results: list[str] = []
    for child in node.named_children:
        if child.type == "init_declarator":
            name = _extract_declarator_name(child, source)
        elif child.type in {"identifier", "field_identifier", "type_identifier"}:
            name = _node_text(child, source).strip()
        else:
            continue
        if name:
            results.append(name)
    return results


def _reference_name(node: Node | None, source: bytes) -> str:
    if node is None:
        return ""
    if node.type in {
        "identifier",
        "type_identifier",
        "field_identifier",
        "property_identifier",
        "qualified_identifier",
        "scoped_identifier",
        "attribute",
        "member_expression",
        "field_expression",
    }:
        return _node_text(node, source).strip()
    for field_name in ("attribute", "property", "name", "declarator", "function"):
        child = node.child_by_field_name(field_name)
        if child is None:
            continue
        name = _reference_name(child, source)
        if name:
            return name
    named_children = list(node.named_children)
    if named_children:
        return _reference_name(named_children[-1], source)
    return _node_text(node, source).strip()


def _collect_reference_edges(symbol_id: int, body: Node, source: bytes, language: str) -> list[Edge]:
    nested_definition_types = _SYMBOL_DEFINITION_TYPES.get(language, set())
    call_node_types = _CALL_NODE_TYPES.get(language, set())
    collected: list[Edge] = []
    stack: list[Node] = [body]
    while stack:
        node = stack.pop()
        if node is not body and node.type in nested_definition_types:
            continue
        if node.type in call_node_types:
            target = _reference_name(node.child_by_field_name("function"), source)
            if target:
                collected.append(Edge(src_symbol_id=symbol_id, dst_name=target, edge_type="calls"))
        for child in reversed(node.named_children):
            stack.append(child)
    return _dedupe_edges(collected)


def _dedupe_edges(edges: list[Edge]) -> list[Edge]:
    seen: set[tuple[int, str, str]] = set()
    deduped: list[Edge] = []
    for edge in edges:
        key = (edge.src_symbol_id, edge.dst_name, edge.edge_type)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(edge)
    return deduped


def _build_file_summary(language: str, symbols: list[SymbolRecord]) -> str:
    if not symbols:
        return f"{language} file with no indexed symbols"
    counts: dict[str, int] = {}
    for symbol in symbols:
        counts[symbol.kind] = counts.get(symbol.kind, 0) + 1
    parts = [f"{kind}={counts[kind]}" for kind in sorted(counts)]
    return f"{language} file with {len(symbols)} symbols ({', '.join(parts)})"


def _coerce_tree_sitter_parser(candidate: object) -> object | None:
    parse = getattr(candidate, "parse", None)
    return candidate if callable(parse) else None


def _parser_from_language_pack(language: str) -> object | None:
    if get_language is None:
        return None
    try:
        language_object = get_language(language)
    except Exception:
        return None
    return _parser_from_language_object(language_object)


def _parser_from_tree_sitter_python() -> object | None:
    try:
        import tree_sitter_python  # type: ignore[import-not-found]
    except Exception:
        return None
    try:
        raw_language = tree_sitter_python.language()
    except Exception:
        return None
    language_object = _coerce_tree_sitter_language(raw_language)
    return _parser_from_language_object(language_object)


def _coerce_tree_sitter_language(language_object: object) -> object:
    if Language is Any:
        return language_object
    try:
        return Language(language_object)  # type: ignore[call-arg]
    except Exception:
        return language_object


def _parser_from_language_object(language_object: object) -> object | None:
    if Parser is None:
        return None
    try:
        return _coerce_tree_sitter_parser(Parser(language_object))  # type: ignore[misc]
    except Exception:
        pass
    try:
        parser = Parser()  # type: ignore[operator]
        set_language = getattr(parser, "set_language", None)
        if callable(set_language):
            set_language(language_object)
        else:
            setattr(parser, "language", language_object)
        return _coerce_tree_sitter_parser(parser)
    except Exception:
        return None
