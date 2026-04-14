from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterable, Literal


PatchKind = Literal["add", "delete", "update"]


@dataclass(slots=True)
class PatchHunk:
    header: str
    lines: list[str] = field(default_factory=list)


@dataclass(slots=True)
class PatchOperation:
    kind: PatchKind
    path: str
    move_to: str | None = None
    hunks: list[PatchHunk] = field(default_factory=list)


def is_apply_patch_format(patch_text: str) -> bool:
    return patch_text.lstrip().startswith("*** Begin Patch")


def extract_patch_paths(patch_text: str) -> list[str]:
    stripped = patch_text.strip()
    if not stripped:
        return []
    if is_apply_patch_format(stripped):
        return _extract_apply_patch_paths(stripped)
    return _extract_unified_diff_paths(stripped)


def parse_apply_patch(patch_text: str) -> list[PatchOperation]:
    lines = patch_text.splitlines()
    if not lines or lines[0].strip() != "*** Begin Patch":
        raise ValueError("Patch must start with '*** Begin Patch'.")

    operations: list[PatchOperation] = []
    index = 1
    while index < len(lines):
        line = lines[index]
        if line == "*** End Patch":
            return operations
        if line.startswith("*** Add File: "):
            path = _clean_patch_path(line[len("*** Add File: "):])
            index += 1
            added_lines: list[str] = []
            while index < len(lines) and not lines[index].startswith("*** "):
                payload = lines[index]
                if not payload.startswith("+"):
                    raise ValueError(f"Add-file patch lines must start with '+': {payload!r}")
                added_lines.append(payload[1:])
                index += 1
            operations.append(
                PatchOperation(
                    kind="add",
                    path=path,
                    hunks=[PatchHunk(header="add", lines=[f"+{line}" for line in added_lines])],
                )
            )
            continue
        if line.startswith("*** Delete File: "):
            operations.append(PatchOperation(kind="delete", path=_clean_patch_path(line[len("*** Delete File: "):])))
            index += 1
            continue
        if line.startswith("*** Update File: "):
            path = _clean_patch_path(line[len("*** Update File: "):])
            index += 1
            move_to: str | None = None
            if index < len(lines) and lines[index].startswith("*** Move to: "):
                move_to = _clean_patch_path(lines[index][len("*** Move to: "):])
                index += 1
            hunks: list[PatchHunk] = []
            current_hunk: PatchHunk | None = None
            while index < len(lines):
                payload = lines[index]
                if payload == "*** End Patch" or payload.startswith("*** Add File: ") or payload.startswith("*** Delete File: ") or payload.startswith("*** Update File: "):
                    break
                if payload.startswith("@@"):
                    current_hunk = PatchHunk(header=payload)
                    hunks.append(current_hunk)
                    index += 1
                    continue
                if current_hunk is None:
                    raise ValueError(f"Unexpected patch content outside a hunk: {payload!r}")
                if payload == "*** End of File":
                    current_hunk.lines.append(payload)
                    index += 1
                    continue
                if not payload or payload[0] not in {" ", "+", "-"}:
                    raise ValueError(f"Unexpected patch line: {payload!r}")
                current_hunk.lines.append(payload)
                index += 1
            operations.append(PatchOperation(kind="update", path=path, move_to=move_to, hunks=hunks))
            continue
        raise ValueError(f"Unsupported patch operation: {line!r}")

    raise ValueError("Patch is missing '*** End Patch'.")


def apply_apply_patch(
    patch_text: str,
    *,
    resolve_path: Callable[[object], Path],
) -> list[Path]:
    operations = parse_apply_patch(patch_text)
    changed_paths: list[Path] = []
    for operation in operations:
        if operation.kind == "add":
            path = resolve_path(operation.path)
            if path.exists():
                raise RuntimeError(f"Cannot add file that already exists: {path}")
            contents = _render_added_file(operation.hunks)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(contents, encoding="utf-8")
            changed_paths.append(path)
            continue
        if operation.kind == "delete":
            path = resolve_path(operation.path)
            if not path.exists():
                raise RuntimeError(f"Cannot delete missing file: {path}")
            path.unlink()
            changed_paths.append(path)
            continue

        source_path = resolve_path(operation.path)
        if not source_path.exists():
            raise RuntimeError(f"Cannot patch missing file: {source_path}")
        original_text = source_path.read_text(encoding="utf-8", errors="replace")
        updated_text = _apply_update_hunks(original_text, operation.hunks)
        target_path = resolve_path(operation.move_to or operation.path)
        if target_path != source_path and target_path.exists():
            raise RuntimeError(f"Cannot move onto existing file: {target_path}")
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(updated_text, encoding="utf-8")
        if target_path != source_path:
            source_path.unlink()
            changed_paths.append(source_path)
        changed_paths.append(target_path)
    return _dedupe_paths(changed_paths)


def _extract_apply_patch_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    for line in patch_text.splitlines():
        if line.startswith("*** Add File: "):
            paths.append(_clean_patch_path(line[len("*** Add File: "):]))
        elif line.startswith("*** Delete File: "):
            paths.append(_clean_patch_path(line[len("*** Delete File: "):]))
        elif line.startswith("*** Update File: "):
            paths.append(_clean_patch_path(line[len("*** Update File: "):]))
        elif line.startswith("*** Move to: "):
            paths.append(_clean_patch_path(line[len("*** Move to: "):]))
    return _dedupe_strings(paths)


def _extract_unified_diff_paths(patch_text: str) -> list[str]:
    paths: list[str] = []
    for line in patch_text.splitlines():
        if not (line.startswith("--- ") or line.startswith("+++ ")):
            continue
        candidate = line[4:].strip()
        if not candidate:
            continue
        candidate = candidate.split("\t", 1)[0].strip()
        candidate = candidate.split(" ", 1)[0].strip()
        if candidate == "/dev/null":
            continue
        if candidate.startswith("a/") or candidate.startswith("b/"):
            candidate = candidate[2:]
        clean = _clean_patch_path(candidate)
        if clean:
            paths.append(clean)
    return _dedupe_strings(paths)


def _render_added_file(hunks: Iterable[PatchHunk]) -> str:
    added_lines: list[str] = []
    for hunk in hunks:
        for line in hunk.lines:
            if not line.startswith("+"):
                continue
            added_lines.append(line[1:])
    if not added_lines:
        return ""
    return "\n".join(added_lines) + "\n"


def _apply_update_hunks(original_text: str, hunks: list[PatchHunk]) -> str:
    original_lines = original_text.splitlines()
    had_trailing_newline = original_text.endswith("\n")
    cursor = 0
    result_lines: list[str] = []

    for hunk in hunks:
        relevant_lines = [line for line in hunk.lines if line != "*** End of File"]
        pattern = [line[1:] for line in relevant_lines if line.startswith((" ", "-"))]
        replacement = [line[1:] for line in relevant_lines if line.startswith((" ", "+"))]
        if pattern:
            match_index = _find_subsequence(original_lines, pattern, cursor)
            if match_index < 0:
                raise RuntimeError(f"Unable to match patch hunk '{hunk.header}' in target file.")
            result_lines.extend(original_lines[cursor:match_index])
            result_lines.extend(replacement)
            cursor = match_index + len(pattern)
            continue
        result_lines.extend(replacement)

    result_lines.extend(original_lines[cursor:])
    if not result_lines:
        return ""
    rendered = "\n".join(result_lines)
    if had_trailing_newline:
        return rendered + "\n"
    return rendered


def _find_subsequence(lines: list[str], pattern: list[str], start: int) -> int:
    if not pattern:
        return start
    limit = len(lines) - len(pattern) + 1
    for index in range(max(0, start), max(0, limit)):
        if lines[index:index + len(pattern)] == pattern:
            return index
    return -1


def _clean_patch_path(value: str) -> str:
    return str(value or "").strip()


def _dedupe_strings(values: list[str]) -> list[str]:
    seen: set[str] = set()
    ordered: list[str] = []
    for value in values:
        if not value or value in seen:
            continue
        seen.add(value)
        ordered.append(value)
    return ordered


def _dedupe_paths(values: list[Path]) -> list[Path]:
    seen: set[str] = set()
    ordered: list[Path] = []
    for value in values:
        resolved = str(value)
        if resolved in seen:
            continue
        seen.add(resolved)
        ordered.append(value)
    return ordered
