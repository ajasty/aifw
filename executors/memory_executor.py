from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import UTC, datetime
import hashlib
import json
from pathlib import Path
import re
import sys
from typing import Any

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from executors.executor import BaseExecutorApp, BaseExecutorToolRunner
from executors.tool_support import GPT_EXECUTOR_TOOL_ALIASES, MEMORY_TOOL_DEFINITIONS, canonical_executor_tool_name


MEMORY_TOOL_NAMES = [tool.name for tool in MEMORY_TOOL_DEFINITIONS]


@dataclass(slots=True)
class _CategoryContext:
    node_id: int
    title: str
    path: Path
    can_read_parent_memories: bool


@dataclass(slots=True)
class _WorkspaceTreeContext:
    project_id: int
    project_title: str
    project_path: Path
    conversation_id: int
    conversation_title: str
    conversation_path: Path
    categories: list[_CategoryContext]


class MemoryExecutorToolRunner(BaseExecutorToolRunner):
    def __init__(
        self,
        *,
        roots: list[str],
        unsafe_full_access: bool,
        default_root: Path | None,
    ) -> None:
        super().__init__(roots=roots, unsafe_full_access=unsafe_full_access, default_root=default_root)
        allowed_roots = self.allowed_roots()
        self._memory_root = allowed_roots[0] if allowed_roots else self.default_root()

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del request_context
        tool_name = canonical_executor_tool_name(tool_name)
        if tool_name == "memory.lookup":
            return self._memory_lookup(arguments)
        if tool_name == "memory.write":
            return self._memory_write(arguments)
        raise RuntimeError(f"Unsupported tool: {tool_name}")

    def supported_tools(self) -> list[str]:
        return [GPT_EXECUTOR_TOOL_ALIASES[name] for name in MEMORY_TOOL_NAMES]

    def _memory_lookup(self, arguments: dict[str, Any]) -> dict[str, Any]:
        tree = self._workspace_tree_from_arguments(arguments)
        query = str(arguments.get("query") or "").strip()
        limit = _clamp_int(arguments.get("limit"), default=10, minimum=1, maximum=100)
        available_categories = self._readable_categories(tree)
        notes: list[dict[str, Any]] = []
        for category in available_categories:
            memory_dir = category.path / "memories"
            if not memory_dir.is_dir():
                continue
            for candidate in sorted(memory_dir.glob("*.json"), reverse=True):
                note = _load_json_file(candidate)
                if not isinstance(note, dict):
                    continue
                notes.append(
                    {
                        "memory_id": str(note.get("memory_id") or candidate.stem),
                        "summary": str(note.get("summary") or "").strip(),
                        "facts": [str(item) for item in note.get("facts", []) if str(item).strip()],
                        "confidence": _coerce_float(note.get("confidence")),
                        "created_at": str(note.get("created_at") or ""),
                        "scope": str(note.get("scope") or "current_category"),
                        "path": str(candidate),
                        "category_id": category.node_id,
                        "category_title": category.title,
                    }
                )
        ranked = _rank_memories(notes, query=query)
        return {
            "query": query,
            "searched_categories": [
                {
                    "category_id": category.node_id,
                    "category_title": category.title,
                    "path": str(category.path),
                    "can_read_parent_memories": category.can_read_parent_memories,
                }
                for category in available_categories
            ],
            "memories": ranked[:limit],
        }

    def _memory_write(self, arguments: dict[str, Any]) -> dict[str, Any]:
        tree = self._workspace_tree_from_arguments(arguments)
        if not tree.categories:
            raise RuntimeError("write_memory requires the chat to live inside at least one category.")
        summary = str(arguments.get("summary") or "").strip()
        facts = [str(item).strip() for item in arguments.get("facts", []) if str(item).strip()]
        if not summary and not facts:
            raise RuntimeError("write_memory requires a summary or at least one fact.")
        scope = str(arguments.get("scope") or "current_category").strip().lower() or "current_category"
        target_category = self._target_category(tree, scope=scope)
        confidence = _coerce_float(arguments.get("confidence"))
        created_at = _utc_now()
        memory_payload = {
            "memory_id": _memory_id(created_at=created_at, summary=summary, facts=facts),
            "created_at": created_at,
            "summary": summary,
            "facts": facts,
            "confidence": confidence,
            "scope": scope,
            "conversation_id": tree.conversation_id,
            "conversation_title": tree.conversation_title,
            "category_id": target_category.node_id,
            "category_title": target_category.title,
        }
        memories_dir = target_category.path / "memories"
        memories_dir.mkdir(parents=True, exist_ok=True)
        file_name = f"{created_at.replace(':', '-').replace('+00:00', 'Z')}-{memory_payload['memory_id']}.json"
        memory_path = memories_dir / file_name
        memory_path.write_text(json.dumps(memory_payload, indent=2, sort_keys=True), encoding="utf-8")
        return {
            "written": True,
            "memory": memory_payload,
            "path": str(memory_path),
            "category": {
                "category_id": target_category.node_id,
                "category_title": target_category.title,
                "path": str(target_category.path),
            },
        }

    def _target_category(self, tree: _WorkspaceTreeContext, *, scope: str) -> _CategoryContext:
        current = tree.categories[-1]
        if scope in {"current", "current_category", "category"}:
            return current
        if scope in {"parent", "parent_category"}:
            if len(tree.categories) >= 2:
                return tree.categories[-2]
            return current
        raise RuntimeError("write_memory scope must be 'current_category' or 'parent_category'.")

    def _readable_categories(self, tree: _WorkspaceTreeContext) -> list[_CategoryContext]:
        if not tree.categories:
            return []
        readable: list[_CategoryContext] = []
        for index in range(len(tree.categories) - 1, -1, -1):
            category = tree.categories[index]
            readable.append(category)
            if not category.can_read_parent_memories:
                break
        return readable

    def _workspace_tree_from_arguments(self, arguments: dict[str, Any]) -> _WorkspaceTreeContext:
        chat_context = arguments.get("chat_context")
        if not isinstance(chat_context, dict):
            raise RuntimeError("This tool requires backend-provided chat_context.")
        conversation_id = _required_int(chat_context.get("conversation_id"), name="conversation_id")
        conversation_title = _required_text(chat_context.get("conversation_title"), name="conversation_title")
        project_id = _required_int(chat_context.get("project_id"), name="project_id")
        project_title = _required_text(chat_context.get("project_title"), name="project_title")
        path_nodes = chat_context.get("path")
        if not isinstance(path_nodes, list) or not path_nodes:
            raise RuntimeError("chat_context.path is required.")

        current_path = self._memory_root
        project_path = self._memory_root / _workspace_slug("project", project_id, project_title)
        project_path.mkdir(parents=True, exist_ok=True)
        _write_json_file(
            project_path / "_project.json",
            {
                "project_id": project_id,
                "project_title": project_title,
            },
        )
        current_path = project_path

        categories: list[_CategoryContext] = []
        conversation_path = current_path / _workspace_slug("conversation", conversation_id, conversation_title)
        for node in path_nodes:
            if not isinstance(node, dict):
                continue
            node_type = str(node.get("node_type") or "").strip().lower()
            node_id = _required_int(node.get("id"), name="path node id")
            title = _required_text(node.get("title"), name=f"{node_type or 'node'} title")
            if node_type == "project":
                current_path = project_path
                continue
            if node_type == "category":
                current_path = current_path / _workspace_slug("category", node_id, title)
                current_path.mkdir(parents=True, exist_ok=True)
                can_read_parent_memories = bool(node.get("can_read_parent_memories", True))
                _write_json_file(
                    current_path / "_category.json",
                    {
                        "category_id": node_id,
                        "category_title": title,
                        "can_read_parent_memories": can_read_parent_memories,
                    },
                )
                categories.append(
                    _CategoryContext(
                        node_id=node_id,
                        title=title,
                        path=current_path,
                        can_read_parent_memories=can_read_parent_memories,
                    )
                )
                continue
            if node_type == "conversation":
                conversation_path = current_path / _workspace_slug("conversation", node_id, title)
                conversation_path.mkdir(parents=True, exist_ok=True)
                _write_json_file(
                    conversation_path / "_conversation.json",
                    {
                        "conversation_id": node_id,
                        "conversation_title": title,
                    },
                )
        return _WorkspaceTreeContext(
            project_id=project_id,
            project_title=project_title,
            project_path=project_path,
            conversation_id=conversation_id,
            conversation_title=conversation_title,
            conversation_path=conversation_path,
            categories=categories,
        )


class MemoryExecutorApp(BaseExecutorApp):
    description = "Headless memory executor for category-scoped file-backed memories"

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> MemoryExecutorToolRunner:
        return MemoryExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
        )

    def build_registration_payload(
        self,
        *,
        args: argparse.Namespace,
        runner: BaseExecutorToolRunner,
        roots: list[str],
        resolved,
    ) -> dict[str, object]:
        payload = super().build_registration_payload(
            args=args,
            runner=runner,
            roots=roots,
            resolved=resolved,
        )
        payload["name"] = str(args.name or "").strip() or "Memory"
        payload["executor_key"] = "memory"
        payload["description"] = (
            "Category-scoped file-backed memories that can optionally read parent-category memories."
        )
        return payload

    def registration_label(
        self,
        *,
        registration: dict[str, object],
        resolved,
    ) -> str:
        return super().registration_label(registration=registration, resolved=resolved)


def _workspace_slug(kind: str, node_id: int, title: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.strip().lower()).strip("-")
    slug = slug or "untitled"
    return f"{kind}-{node_id}-{slug[:48]}"


def _write_json_file(path: Path, payload: dict[str, Any]) -> None:
    path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")


def _load_json_file(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _rank_memories(memories: list[dict[str, Any]], *, query: str) -> list[dict[str, Any]]:
    if not query:
        return sorted(memories, key=lambda item: str(item.get("created_at") or ""), reverse=True)
    lowered = query.lower()
    tokens = [token for token in re.split(r"[^a-z0-9]+", lowered) if token]
    scored: list[tuple[float, dict[str, Any]]] = []
    for memory in memories:
        haystacks = [
            str(memory.get("summary") or "").lower(),
            str(memory.get("category_title") or "").lower(),
            " ".join(str(item).lower() for item in memory.get("facts", [])),
        ]
        score = 0.0
        for haystack in haystacks:
            if not haystack:
                continue
            if lowered and lowered in haystack:
                score += 8.0
            for token in tokens:
                if token in haystack:
                    score += 2.0
        if score <= 0:
            continue
        scored.append((score, memory))
    scored.sort(key=lambda item: (item[0], str(item[1].get("created_at") or "")), reverse=True)
    return [memory for _, memory in scored]


def _memory_id(*, created_at: str, summary: str, facts: list[str]) -> str:
    digest = hashlib.sha256(
        json.dumps(
            {
                "created_at": created_at,
                "summary": summary,
                "facts": facts,
            },
            sort_keys=True,
        ).encode("utf-8")
    ).hexdigest()
    return digest[:12]


def _required_text(value: object, *, name: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise RuntimeError(f"{name} is required.")
    return text


def _required_int(value: object, *, name: str) -> int:
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"{name} must be an integer.") from exc


def _coerce_float(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _clamp_int(value: object, *, default: int, minimum: int, maximum: int) -> int:
    try:
        resolved = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, resolved))


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat(timespec="seconds")


def main(argv: list[str] | None = None) -> int:
    return MemoryExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
