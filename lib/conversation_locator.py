from __future__ import annotations

from dataclasses import dataclass

from lib.node_refs import local_sql_node_id


_ATTACHABLE_NODE_TYPES = {"project", "category", "conversation"}


@dataclass(slots=True)
class ResolvedConversation:
    conversation_id: int
    title: str
    path_label: str


@dataclass(slots=True)
class ResolvedWorkspaceTarget:
    node_id: object | None
    node_type: str
    title: str
    path_label: str
    conversation_id: int | None = None


def resolve_conversation(
    workspace_payload: dict[str, object],
    *,
    conversation_id: int | None,
    conversation_ref: str | None,
) -> ResolvedConversation:
    nodes_by_id = {
        local_sql_node_id(node["id"]): dict(node)
        for node in workspace_payload.get("tree_nodes", [])
        if isinstance(node, dict) and "id" in node
    }
    conversations_by_tree_node = workspace_payload.get("conversations_by_tree_node", {})
    candidates: list[ResolvedConversation] = []
    for raw_node_id, raw_conversation in dict(conversations_by_tree_node).items():
        if not isinstance(raw_conversation, dict):
            continue
        tree_node_id = local_sql_node_id(raw_node_id)
        conv_id = int(raw_conversation.get("id"))
        title = str(raw_conversation.get("title") or "")
        path_label = build_node_path(tree_node_id, nodes_by_id)
        candidates.append(ResolvedConversation(conversation_id=conv_id, title=title, path_label=path_label))

    if conversation_id is not None:
        for candidate in candidates:
            if candidate.conversation_id == conversation_id:
                return candidate
        raise RuntimeError(f"Conversation {conversation_id} was not found.")

    ref = str(conversation_ref or "").strip()
    if not ref:
        raise RuntimeError("A conversation name or path is required.")

    if ref.isdigit():
        numeric = int(ref)
        for candidate in candidates:
            if candidate.conversation_id == numeric:
                return candidate

    normalized_ref_path = normalize_conversation_path(ref)
    exact_path = [
        candidate
        for candidate in candidates
        if normalize_conversation_path(candidate.path_label) == normalized_ref_path
    ]
    if len(exact_path) == 1:
        return exact_path[0]
    if len(exact_path) > 1:
        raise RuntimeError(format_ambiguous_conversations("path", exact_path))

    exact_title = [candidate for candidate in candidates if candidate.title.lower() == ref.lower()]
    if len(exact_title) == 1:
        return exact_title[0]
    if len(exact_title) > 1:
        raise RuntimeError(format_ambiguous_conversations("title", exact_title))

    raise RuntimeError(f"Conversation '{ref}' was not found.")


def build_node_path(node_id: int, nodes_by_id: dict[int, dict[str, object]]) -> str:
    parts: list[str] = []
    current = nodes_by_id.get(node_id)
    while current is not None:
        title = str(current.get("title") or "").strip()
        if title:
            parts.append(title)
        parent_id = current.get("parent_id")
        if parent_id is None:
            break
        current = nodes_by_id.get(local_sql_node_id(parent_id))
    parts.reverse()
    return " / ".join(parts)


def normalize_conversation_path(value: str) -> str:
    parts = [part.strip() for part in value.split("/")]
    meaningful_parts = [part.casefold() for part in parts if part]
    return "/".join(meaningful_parts)


def format_ambiguous_conversations(kind: str, candidates: list[ResolvedConversation]) -> str:
    lines = [f"Conversation {kind} is ambiguous. Use --conversation-id instead:"]
    for candidate in sorted(candidates, key=lambda item: item.conversation_id):
        lines.append(f"- {candidate.conversation_id}: {candidate.path_label}")
    return "\n".join(lines)


def resolve_workspace_target(
    workspace_payload: dict[str, object],
    *,
    node_id: object | None,
    conversation_id: int | None,
    target_ref: str | None,
    global_target: bool,
) -> ResolvedWorkspaceTarget:
    if global_target:
        return ResolvedWorkspaceTarget(
            node_id=None,
            node_type="global",
            title="Global",
            path_label="Global",
            conversation_id=None,
        )

    nodes_by_id = {
        local_sql_node_id(node["id"]): dict(node)
        for node in workspace_payload.get("tree_nodes", [])
        if isinstance(node, dict) and "id" in node
    }
    conversations_by_tree_node = {
        local_sql_node_id(raw_node_id): dict(raw_conversation)
        for raw_node_id, raw_conversation in dict(workspace_payload.get("conversations_by_tree_node", {})).items()
        if isinstance(raw_conversation, dict)
    }
    candidates = _build_workspace_target_candidates(
        nodes_by_id=nodes_by_id,
        conversations_by_tree_node=conversations_by_tree_node,
    )

    if conversation_id is not None:
        resolved_conversation = resolve_conversation(
            workspace_payload,
            conversation_id=conversation_id,
            conversation_ref=None,
        )
        target = next(
            (item for item in candidates if item.conversation_id == resolved_conversation.conversation_id),
            None,
        )
        if target is None:
            raise RuntimeError(f"Conversation {conversation_id} was not found.")
        return target

    if node_id is not None:
        requested_node_id = local_sql_node_id(node_id)
        target = next(
            (
                item
                for item in candidates
                if item.node_id is not None and local_sql_node_id(item.node_id) == requested_node_id
            ),
            None,
        )
        if target is None:
            raise RuntimeError(f"Workspace target node {node_id} was not found.")
        return target

    ref = str(target_ref or "").strip()
    if not ref:
        raise RuntimeError("A conversation, category, or project target is required.")

    if ref.isdigit():
        numeric = int(ref)
        conversation_target = next((item for item in candidates if item.conversation_id == numeric), None)
        if conversation_target is not None:
            return conversation_target
        node_target = next(
            (
                item
                for item in candidates
                if item.node_id is not None and local_sql_node_id(item.node_id) == numeric
            ),
            None,
        )
        if node_target is not None:
            return node_target

    normalized_ref_path = normalize_conversation_path(ref)
    exact_path = [
        candidate
        for candidate in candidates
        if normalize_conversation_path(candidate.path_label) == normalized_ref_path
    ]
    if len(exact_path) == 1:
        return exact_path[0]
    if len(exact_path) > 1:
        raise RuntimeError(format_ambiguous_workspace_targets("path", exact_path))

    exact_title = [candidate for candidate in candidates if candidate.title.lower() == ref.lower()]
    if len(exact_title) == 1:
        return exact_title[0]
    if len(exact_title) > 1:
        raise RuntimeError(format_ambiguous_workspace_targets("title", exact_title))

    raise RuntimeError(f"Workspace target '{ref}' was not found.")


def format_ambiguous_workspace_targets(kind: str, candidates: list[ResolvedWorkspaceTarget]) -> str:
    lines = [f"Workspace target {kind} is ambiguous. Use --node-id or --conversation-id instead:"]
    for candidate in sorted(
        candidates,
        key=lambda item: (
            -1 if item.node_id is None else local_sql_node_id(item.node_id),
            item.path_label.casefold(),
        ),
    ):
        scope = candidate.node_type
        identifier = (
            f"conversation {candidate.conversation_id}"
            if candidate.node_type == "conversation" and candidate.conversation_id is not None
            else f"node {candidate.node_id}"
        )
        lines.append(f"- {identifier} [{scope}]: {candidate.path_label}")
    return "\n".join(lines)


def _build_workspace_target_candidates(
    *,
    nodes_by_id: dict[int, dict[str, object]],
    conversations_by_tree_node: dict[int, dict[str, object]],
) -> list[ResolvedWorkspaceTarget]:
    candidates: list[ResolvedWorkspaceTarget] = []
    for target_node_id, node in nodes_by_id.items():
        node_type = str(node.get("node_type") or "").strip().lower()
        if node_type not in _ATTACHABLE_NODE_TYPES:
            continue
        conversation = conversations_by_tree_node.get(target_node_id)
        candidates.append(
            ResolvedWorkspaceTarget(
                node_id=node.get("id") or target_node_id,
                node_type=node_type,
                title=str(node.get("title") or "").strip(),
                path_label=build_node_path(target_node_id, nodes_by_id),
                conversation_id=int(conversation.get("id")) if conversation and conversation.get("id") is not None else None,
            )
        )
    return candidates
