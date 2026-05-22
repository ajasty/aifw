from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from executors.repo_memory.indexer import TreeSitterRepoIndexer
from executors.repo_memory.memory import RepoMemoryStore
from executors.repo_memory.controller_policy import RepoMemoryControllerPolicy
from executors.repo_memory.search import RG_SEARCH_TIMEOUT_SECONDS, RepoSearchService
from executors.repo_memory.tools import REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME, RepositoryMemoryToolbox
from executors.repo_memory.types import Edge, FileRecord, SymbolRecord
from executors.file_executor import FileExecutorToolRunner


class _FakeParser:
    def parse(self, source: bytes) -> SimpleNamespace:
        return SimpleNamespace(root_node=None)


def _fake_extract_symbols_and_edges(
    self: TreeSitterRepoIndexer,
    *,
    path: Path,
    language: str,
    source: bytes,
    root: object,
    file_sha256: str,
) -> tuple[list[SymbolRecord], list[Edge]]:
    symbol = SymbolRecord(
        id=self._store.allocate_symbol_id(),
        name=path.stem,
        kind="function",
        path=str(path),
        start_line=1,
        end_line=1,
        signature=f"{path.stem}()",
        parent="",
        file_sha256=file_sha256,
    )
    return [symbol], [Edge(src_symbol_id=symbol.id, dst_name=f"{path.stem}_dep", edge_type="call")]


class RepoMemoryCacheTests(unittest.TestCase):
    def test_import_root_state_remaps_symbol_ids(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            path = root / "alpha.py"
            path.write_text("def alpha():\n    return 1\n", encoding="utf-8")
            store = RepoMemoryStore()
            file_record = FileRecord(
                path=str(path),
                language="python",
                sha256="abc123",
                mtime=1.0,
                summary="alpha()",
            )
            symbol = SymbolRecord(
                id=99,
                name="alpha",
                kind="function",
                path=str(path),
                start_line=1,
                end_line=2,
                signature="alpha()",
                parent="",
                file_sha256="abc123",
            )
            store.remember_root(str(root))
            store.replace_file_index(
                file_record=file_record,
                symbols=[symbol],
                edges=[Edge(src_symbol_id=99, dst_name="beta", edge_type="call")],
            )
            store.write_note(
                {
                    "path": str(path),
                    "file_sha256": "abc123",
                    "summary": "Alpha note",
                }
            )

            payload = store.export_root_state(str(root))

            imported = RepoMemoryStore()
            imported.import_root_state(payload)
            imported_symbols = imported.get_symbols_for_path(str(path))

            self.assertEqual(len(imported_symbols), 1)
            self.assertNotEqual(imported_symbols[0].id, 99)
            self.assertEqual(imported.get_edges_for_symbol(imported_symbols[0].id)[0].src_symbol_id, imported_symbols[0].id)
            self.assertEqual(imported.notes_for_path(str(path))[0].summary, "Alpha note")

    def test_reindex_repo_uses_cached_mtime_for_unchanged_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            alpha_path = root / "alpha.py"
            beta_path = root / "beta.py"
            alpha_path.write_text("def alpha():\n    return 1\n", encoding="utf-8")
            beta_path.write_text("def beta():\n    return 2\n", encoding="utf-8")
            store = RepoMemoryStore()
            indexer = TreeSitterRepoIndexer(store)
            with (
                mock.patch.object(TreeSitterRepoIndexer, "watch_root", autospec=True),
                mock.patch.object(TreeSitterRepoIndexer, "_parser_for_language", autospec=True, return_value=_FakeParser()),
                mock.patch.object(
                    TreeSitterRepoIndexer,
                    "_extract_symbols_and_edges",
                    autospec=True,
                    side_effect=_fake_extract_symbols_and_edges,
                ),
            ):
                first_result = indexer.reindex_repo(root)
                second_result = indexer.reindex_repo(root)
                old_mtime = alpha_path.stat().st_mtime
                alpha_path.write_text("def alpha():\n    return 3\n", encoding="utf-8")
                os.utime(alpha_path, (old_mtime + 5.0, old_mtime + 5.0))
                third_result = indexer.reindex_repo(root)
            indexer.close()

            self.assertEqual(first_result["updated_file_count"], 2)
            self.assertEqual(first_result["cached_file_count"], 0)
            self.assertEqual(second_result["updated_file_count"], 0)
            self.assertEqual(second_result["cached_file_count"], 2)
            self.assertEqual(third_result["updated_file_count"], 1)
            self.assertEqual(third_result["cached_file_count"], 1)
            self.assertEqual(third_result["file_count"], 2)

    def test_toolbox_persists_repo_map_and_reuses_cache(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            alpha_path = root / "alpha.py"
            alpha_path.write_text("def alpha():\n    return 1\n", encoding="utf-8")
            with (
                mock.patch.object(TreeSitterRepoIndexer, "watch_root", autospec=True),
                mock.patch.object(TreeSitterRepoIndexer, "_parser_for_language", autospec=True, return_value=_FakeParser()),
                mock.patch.object(
                    TreeSitterRepoIndexer,
                    "_extract_symbols_and_edges",
                    autospec=True,
                    side_effect=_fake_extract_symbols_and_edges,
                ),
            ):
                toolbox = RepositoryMemoryToolbox(roots=[root], resolve_path=lambda value: Path(value).resolve(strict=False))
                try:
                    first_result = toolbox.execute("reindex_repo", {"root": str(root)})
                    file_hash = toolbox.execute("get_file_hash", {"path": str(alpha_path)})["sha256"]
                    toolbox.execute(
                        "write_memory_note",
                        {
                            "note": {
                                "path": str(alpha_path),
                                "file_sha256": file_hash,
                                "summary": "Alpha note",
                            }
                        },
                    )
                finally:
                    toolbox.close()

                cache_path = root / ".repo_map"
                cache_payload = json.loads(cache_path.read_text(encoding="utf-8"))

                toolbox2 = RepositoryMemoryToolbox(roots=[root], resolve_path=lambda value: Path(value).resolve(strict=False))
                try:
                    second_result = toolbox2.execute("reindex_repo", {"root": str(root)})
                    memory_lookup = toolbox2.execute("memory_lookup", {"query": "Alpha note"})
                finally:
                    toolbox2.close()

            self.assertTrue(cache_path.exists())
            self.assertEqual(first_result["updated_file_count"], 1)
            self.assertEqual(cache_payload["root"], str(root.resolve(strict=False)))
            self.assertEqual(second_result["updated_file_count"], 0)
            self.assertEqual(second_result["cached_file_count"], 1)
            self.assertEqual(len(memory_lookup["notes"]), 1)
            self.assertEqual(memory_lookup["notes"][0]["summary"], "Alpha note")

    def test_read_file_accepts_line_range_arguments(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            alpha_path = root / "alpha.py"
            alpha_path.write_text("def alpha():\n    return 1\n\nprint(alpha())\n", encoding="utf-8")

            toolbox = RepositoryMemoryToolbox(roots=[root], resolve_path=lambda value: Path(value).resolve(strict=False))
            try:
                result = toolbox.execute(
                    "read_file",
                    {
                        "path": str(alpha_path),
                        "line_start": 1,
                        "line_end": 2,
                    },
                )
            finally:
                toolbox.close()

            self.assertEqual(result["content"], "def alpha():\n    return 1\n")
            self.assertEqual(result["line_start"], 1)
            self.assertEqual(result["line_end"], 2)

    def test_read_span_accepts_line_range_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            alpha_path = root / "alpha.py"
            alpha_path.write_text("def alpha():\n    return 1\n\nprint(alpha())\n", encoding="utf-8")

            toolbox = RepositoryMemoryToolbox(roots=[root], resolve_path=lambda value: Path(value).resolve(strict=False))
            try:
                result = toolbox.execute(
                    "read_span",
                    {
                        "path": str(alpha_path),
                        "line_start": 2,
                        "line_end": 4,
                    },
                )
            finally:
                toolbox.close()

            self.assertEqual(result["content"], "    return 1\n\nprint(alpha())\n")
            self.assertEqual(result["start_line"], 2)
            self.assertEqual(result["end_line"], 4)

    def test_read_file_falls_back_when_tree_sitter_parser_is_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            alpha_path = root / "alpha.py"
            alpha_path.write_text("def alpha():\n    return 1\n", encoding="utf-8")

            with (
                mock.patch.object(TreeSitterRepoIndexer, "watch_root", autospec=True),
                mock.patch.object(TreeSitterRepoIndexer, "_parser_for_language", autospec=True, return_value=None),
            ):
                toolbox = RepositoryMemoryToolbox(roots=[root], resolve_path=lambda value: Path(value).resolve(strict=False))
                try:
                    result = toolbox.execute("read_file", {"path": str(alpha_path)})
                    reindexed = toolbox.execute("reindex_file", {"path": str(alpha_path)})
                finally:
                    toolbox.close()

            self.assertEqual(result["content"], "def alpha():\n    return 1\n")
            self.assertEqual(result["path"], str(alpha_path.resolve(strict=False)))
            self.assertEqual(reindexed["indexed"], True)
            self.assertEqual(reindexed["parser_available"], False)
            self.assertEqual(reindexed["symbol_count"], 0)

    def test_read_file_falls_back_when_tree_sitter_parser_has_no_parse_method(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            alpha_path = root / "alpha.py"
            alpha_path.write_text("def alpha():\n    return 1\n", encoding="utf-8")

            with (
                mock.patch.object(TreeSitterRepoIndexer, "watch_root", autospec=True),
                mock.patch.object(TreeSitterRepoIndexer, "_parser_for_language", autospec=True, return_value=object()),
            ):
                toolbox = RepositoryMemoryToolbox(roots=[root], resolve_path=lambda value: Path(value).resolve(strict=False))
                try:
                    result = toolbox.execute("read_file", {"path": str(alpha_path)})
                    reindexed = toolbox.execute("reindex_file", {"path": str(alpha_path)})
                finally:
                    toolbox.close()

            self.assertEqual(result["content"], "def alpha():\n    return 1\n")
            self.assertEqual(reindexed["indexed"], True)
            self.assertEqual(reindexed["parser_available"], False)
            self.assertEqual(reindexed["reason"], "parser_missing_parse")
            self.assertEqual(reindexed["symbol_count"], 0)

    def test_repo_memory_read_file_suggests_repo_rooted_path(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            temp_root = Path(temp_dir)
            repo_parent = temp_root / "jsondb"
            repo_root = repo_parent / "jsondb"
            include_dir = repo_root / "include"
            include_dir.mkdir(parents=True)
            target_path = include_dir / "Index.hpp"
            target_path.write_text("int answer();\n", encoding="utf-8")
            runner = FileExecutorToolRunner(
                roots=[str(repo_root)],
                unsafe_full_access=False,
                default_root=repo_root,
            )
            self.addCleanup(runner.close)

            wrong_path = repo_parent / "include" / "Index.hpp"
            with self.assertRaises(RuntimeError) as exc_info:
                runner.execute("read_file", {"path": str(wrong_path)})

            self.assertIn(f"Did you mean: {target_path}", str(exc_info.exception))

    def test_repeated_read_cap_is_disabled_for_now(self) -> None:
        policy = RepoMemoryControllerPolicy(repeat_window_seconds=0.0, max_unchanged_rereads=1)
        path = Path("/tmp/demo.py").resolve(strict=False)
        arguments = {"path": str(path)}
        policy.record_result("read_file", arguments, {"path": str(path), "sha256": "abc123"})

        for _ in range(3):
            policy.before_call("read_file", arguments, current_file_hash="abc123")

    def test_same_response_exact_reread_is_allowed_while_guard_is_disabled(self) -> None:
        policy = RepoMemoryControllerPolicy(repeat_window_seconds=0.0, max_unchanged_rereads=5)
        path = Path("/tmp/demo.py").resolve(strict=False)
        arguments = {"path": str(path)}
        policy.record_result(
            "read_file",
            arguments,
            {"path": str(path), "sha256": "abc123"},
            scope_id="assistant:42",
        )

        policy.before_call(
            "read_file",
            arguments,
            current_file_hash="abc123",
            scope_id="assistant:42",
        )

    def test_same_response_reread_block_does_not_leak_to_new_scope(self) -> None:
        policy = RepoMemoryControllerPolicy(repeat_window_seconds=0.0, max_unchanged_rereads=5)
        path = Path("/tmp/demo.py").resolve(strict=False)
        arguments = {"path": str(path)}
        policy.record_result(
            "read_file",
            arguments,
            {"path": str(path), "sha256": "abc123"},
            scope_id="assistant:42",
        )

        policy.before_call(
            "read_file",
            arguments,
            current_file_hash="abc123",
            scope_id="assistant:43",
        )

    def test_same_response_exact_reread_is_allowed_after_hash_change(self) -> None:
        policy = RepoMemoryControllerPolicy(repeat_window_seconds=0.0, max_unchanged_rereads=5)
        path = Path("/tmp/demo.py").resolve(strict=False)
        arguments = {"path": str(path)}
        policy.record_result(
            "read_file",
            arguments,
            {"path": str(path), "sha256": "abc123"},
            scope_id="assistant:42",
        )

        policy.before_call(
            "read_file",
            arguments,
            current_file_hash="def456",
            scope_id="assistant:42",
        )

    def test_symbol_lookup_applies_limit(self) -> None:
        store = RepoMemoryStore()
        service = RepoSearchService(store, TreeSitterRepoIndexer(store))
        self.addCleanup(service._indexer.close)

        for index in range(3):
            path = Path(f"/tmp/demo_{index}.py")
            store.replace_file_index(
                file_record=FileRecord(
                    path=str(path),
                    language="python",
                    sha256=f"sha-{index}",
                    mtime=float(index),
                    summary="demo",
                ),
                symbols=[
                    SymbolRecord(
                        id=store.allocate_symbol_id(),
                        name="Demo",
                        kind="function",
                        path=str(path),
                        start_line=index + 1,
                        end_line=index + 1,
                        signature=f"Demo({index})",
                        parent="",
                        file_sha256=f"sha-{index}",
                    )
                ],
                edges=[],
            )

        result = service.symbol_lookup("Demo", limit=2)

        self.assertEqual(result["limit"], 2)
        self.assertEqual(len(result["symbols"]), 2)

    def test_search_code_lexical_timeout_reports_narrowing_hint(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            (root / "demo.py").write_text("needle\n", encoding="utf-8")
            store = RepoMemoryStore()
            service = RepoSearchService(
                store,
                TreeSitterRepoIndexer(store),
                default_roots=[root],
            )
            self.addCleanup(service._indexer.close)

            with mock.patch(
                "executors.repo_memory.search.subprocess.run",
                side_effect=subprocess.TimeoutExpired(cmd=["rg"], timeout=RG_SEARCH_TIMEOUT_SECONDS),
            ) as run_mock:
                with self.assertRaisesRegex(RuntimeError, "narrower root"):
                    service.search_code_lexical("needle")

            self.assertEqual(run_mock.call_args.kwargs["timeout"], RG_SEARCH_TIMEOUT_SECONDS)

    def test_repo_memory_tool_schemas_encourage_narrow_reads(self) -> None:
        read_file = REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME["read_file"]
        read_span = REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME["read_span"]
        symbol_lookup = REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME["symbol_lookup"]
        search_code = REPO_MEMORY_TOOL_DEFINITIONS_BY_NAME["search_code_lexical"]

        self.assertTrue(read_file.parameters_json_schema.get("additionalProperties") is False)
        self.assertIn("line_start=1 and line_end=200", read_file.description)
        self.assertIn("line_start", read_file.parameters_json_schema.get("properties", {}))
        self.assertIn("line_end", read_file.parameters_json_schema.get("properties", {}))
        self.assertIn("Preferred source read tool", read_span.description)
        self.assertIn({"required": ["line_start", "line_end"]}, read_span.parameters_json_schema.get("anyOf", []))
        self.assertIn("line_start", read_span.parameters_json_schema.get("properties", {}))
        self.assertIn("line_end", read_span.parameters_json_schema.get("properties", {}))
        self.assertIn("limit", symbol_lookup.parameters_json_schema.get("properties", {}))
        self.assertIn("Cheap lexical search", search_code.description)


if __name__ == "__main__":
    unittest.main()
