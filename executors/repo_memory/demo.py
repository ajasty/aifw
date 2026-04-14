from __future__ import annotations

import sys
from os import path as ospath

if __package__ in {None, ""}:
    script_path = ospath.abspath(__file__)
    script_dir = ospath.dirname(script_path)
    package_root = ospath.dirname(ospath.dirname(script_dir))
    sys.path = [entry for entry in sys.path if entry not in {"", script_dir}]
    sys.path.insert(0, package_root)

import json
import tempfile
import time
from pathlib import Path

from executors.repo_memory.tools import RepositoryMemoryToolbox


def _resolve_within_root(root: Path):
    def resolver(raw_path: object) -> Path:
        text = str(raw_path or "").strip()
        if not text:
            return root
        candidate = Path(text).expanduser()
        resolved = (root / candidate).resolve(strict=False) if not candidate.is_absolute() else candidate.resolve(strict=False)
        if resolved == root:
            return resolved
        try:
            resolved.relative_to(root)
            return resolved
        except ValueError as exc:  # pragma: no cover - demo guard
            raise RuntimeError(f"Path is outside the demo root: {raw_path}") from exc

    return resolver


def _wait_for(predicate, *, timeout_seconds: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.1)
    return False


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="repo-memory-demo-") as temp_dir:
        root = Path(temp_dir).resolve(strict=False)
        source_path = root / "sample.py"
        source_path.write_text(
            "\n".join(
                [
                    "import math",
                    "",
                    "GREETING = 'hello'",
                    "",
                    "class Greeter:",
                    "    def greet(self, name: str) -> str:",
                    "        return f'{GREETING}, {name}'",
                    "",
                    "def helper(value: int) -> int:",
                    "    return math.floor(value)",
                    "",
                ]
            ),
            encoding="utf-8",
        )

        toolbox = RepositoryMemoryToolbox(roots=[root], resolve_path=_resolve_within_root(root))
        try:
            reindex_result = toolbox.execute("reindex_repo", {"root": str(root)})
            symbol_result = toolbox.execute("symbol_lookup", {"name": "greet"})
            lexical_result = toolbox.execute("search_code_lexical", {"query": "math.floor", "limit": 5})
            span_result = toolbox.execute(
                "read_span",
                {"path": str(source_path), "start_line": 5, "end_line": 7},
            )
            toolbox.execute(
                "write_memory_note",
                {
                    "note": {
                        "path": str(source_path),
                        "symbol": "greet",
                        "file_sha256": str(span_result["sha256"]),
                        "summary": "Greeter.greet formats a greeting string.",
                        "facts": [
                            "Greeter.greet returns an f-string using GREETING and name.",
                            "GREETING is defined as a top-level constant.",
                        ],
                        "open_questions": ["Should greeting punctuation be configurable?"],
                        "confidence": 0.82,
                    }
                },
            )
            memory_before = toolbox.execute("memory_lookup", {"query": "greeting", "limit": 5})

            time.sleep(0.2)
            source_path.write_text(
                "\n".join(
                    [
                        "import math",
                        "",
                        "GREETING = 'hello there'",
                        "",
                        "class Greeter:",
                        "    def greet(self, name: str) -> str:",
                        "        return f'{GREETING}, {name}!'",
                        "",
                        "def helper(value: int) -> int:",
                        "    return math.ceil(value)",
                        "",
                    ]
                ),
                encoding="utf-8",
            )

            stale_detected = _wait_for(
                lambda: any(
                    bool(note.get("stale"))
                    for note in toolbox.execute("memory_lookup", {"query": "greeting", "limit": 5}).get("notes", [])
                )
            )
            hash_after = toolbox.execute("get_file_hash", {"path": str(source_path)})
            memory_after = toolbox.execute("memory_lookup", {"query": "greeting", "limit": 5})

            payload = {
                "reindex_repo": reindex_result,
                "symbol_lookup": symbol_result,
                "search_code_lexical": lexical_result,
                "read_span": span_result,
                "memory_lookup_before_change": memory_before,
                "stale_detected": stale_detected,
                "get_file_hash_after_change": hash_after,
                "memory_lookup_after_change": memory_after,
            }
            print(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True))
            return 0 if stale_detected else 1
        finally:
            toolbox.close()


if __name__ == "__main__":
    raise SystemExit(main())
