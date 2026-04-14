from __future__ import annotations

from dataclasses import dataclass


@dataclass(slots=True)
class ResolvedConversation:
    conversation_id: int
    title: str
    path_label: str


def resolve_conversation(
    workspace_payload: dict[str, object],
    *,
    conversation_id: int | None,
    conversation_ref: str | None,
) -> ResolvedConversation:
    nodes_by_id = {
        int(node["id"]): dict(node)
        for node in workspace_payload.get("tree_nodes", [])
        if isinstance(node, dict) and "id" in node
    }
    conversations_by_tree_node = workspace_payload.get("conversations_by_tree_node", {})
    candidates: list[ResolvedConversation] = []
    for raw_node_id, raw_conversation in dict(conversations_by_tree_node).items():
        if not isinstance(raw_conversation, dict):
            continue
        tree_node_id = int(raw_node_id)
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
        current = nodes_by_id.get(int(parent_id))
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
