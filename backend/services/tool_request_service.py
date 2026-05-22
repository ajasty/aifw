from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from backend.data.db import utc_now
from backend.data.repositories.conversation_repository import ConversationRepository
from backend.data.repositories.tree_repository import TreeRepository
from backend.data.repositories.tool_request_repository import ToolRequestRepository
from executors.tool_support import (
    EMAIL_TOOL_NAMES,
    GPT_EXECUTOR_TOOL_ALIASES,
    canonical_executor_tool_name,
    executor_tool_equivalent_names,
)
from executors.memory_executor import MEMORY_TOOL_NAMES
from executors.repo_memory.tools import REPO_MEMORY_TOOL_NAMES
from backend.models.conversation import Conversation
from backend.models.tool_request import ExecutorRegistration, ToolRequest
from executors.patch_tools import extract_patch_paths


FILE_TOOL_NAMES = {
    "file.read",
    "file.write",
    "file.mkdir",
    "file.move",
    "file.patch",
    "file.list",
    "file.find",
    "file.classify",
    "file.stat",
    "file.search_text",
}

COMMAND_SAFE_TOOL_NAMES = {
    "git.exec",
    "build.exec",
}

DOCUMENT_SAFE_TOOL_NAMES = {
    "document.read",
}

PYTHON_SAFE_TOOL_NAMES = {
    "python.load_module",
    "python.list_packages",
    "python.package_add",
    "python.call",
    "python.restart_worker",
    "python.retire_worker",
}

REPO_MEMORY_SAFE_TOOL_NAMES = set(REPO_MEMORY_TOOL_NAMES)
GLOBAL_MEMORY_TOOL_NAMES = set(MEMORY_TOOL_NAMES)

ROOTLESS_SAFE_TOOL_NAMES = {
    "browser.get_url",
    "browser.set_url",
    "cache_image",
    "python.call",
    "python.list_packages",
    "python.package_add",
    "python.restart_worker",
    "python.retire_worker",
} | set(EMAIL_TOOL_NAMES) | GLOBAL_MEMORY_TOOL_NAMES

SAFE_TOOL_NAMES = (
    FILE_TOOL_NAMES
    | COMMAND_SAFE_TOOL_NAMES
    | DOCUMENT_SAFE_TOOL_NAMES
    | PYTHON_SAFE_TOOL_NAMES
    | REPO_MEMORY_SAFE_TOOL_NAMES
    | GLOBAL_MEMORY_TOOL_NAMES
    | ROOTLESS_SAFE_TOOL_NAMES
)

ROOT_DEFAULT_TOOL_NAMES = {
    "file.list",
    "file.find",
    "file.stat",
    "file.search_text",
    "git.exec",
    "build.exec",
    "repo_map",
    "symbol_lookup",
    "search_code_lexical",
    "expand_neighbors",
    "memory_lookup",
}

PATH_ARGUMENT_KEYS = {
    "path",
    "paths",
    "directory",
    "root",
    "cwd",
    "old_path",
    "new_path",
    "from_path",
    "to_path",
    "base_path",
    "module_path",
}


class ToolRequestService:
    def __init__(
        self,
        tool_request_repository: ToolRequestRepository,
        conversation_repository: ConversationRepository,
        tree_repository: TreeRepository,
    ) -> None:
        self._tool_request_repository = tool_request_repository
        self._conversation_repository = conversation_repository
        self._tree_repository = tree_repository

    def create_request(
        self,
        *,
        conversation_id: int,
        tool_name: str,
        arguments_json: dict[str, Any],
        requested_by_user_id: int | None = None,
        requested_by_client_id: str | None = None,
        request_message_id: int | None = None,
        assistant_message_id: int | None = None,
    ) -> ToolRequest:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        resolved_tool_name = str(tool_name or "").strip()
        if not resolved_tool_name:
            raise ValueError("tool_name is required")
        if not isinstance(arguments_json, dict):
            raise ValueError("arguments must be an object")
        return self._tool_request_repository.create(
            conversation_id=conversation_id,
            tool_name=resolved_tool_name,
            arguments_json=arguments_json,
            requested_by_user_id=requested_by_user_id,
            requested_by_client_id=requested_by_client_id,
            request_message_id=request_message_id,
            assistant_message_id=assistant_message_id,
        )

    def get_request(self, tool_request_id: int) -> ToolRequest | None:
        return self._tool_request_repository.get(tool_request_id)

    def list_requests(
        self,
        *,
        conversation_id: int | None = None,
        statuses: list[str] | None = None,
        claimed_by_client_id: str | None = None,
        limit: int = 200,
    ) -> list[ToolRequest]:
        return self._tool_request_repository.list_requests(
            conversation_id=conversation_id,
            statuses=statuses,
            claimed_by_client_id=claimed_by_client_id,
            limit=limit,
        )

    def list_matching_requests_for_executor(self, registration: ExecutorRegistration) -> list[ToolRequest]:
        open_requests = self._tool_request_repository.list_requests(statuses=("pending", "timed_out"), limit=500)
        return [
            request
            for request in open_requests
            if self.executor_matches_conversation(registration, request.conversation_id)
            and self.executor_supports_tool(registration, request.tool_name)
            and self.executor_request_mismatch_reason(registration, request.tool_name, request.arguments_json) is None
        ]

    def claim_request(
        self,
        *,
        tool_request_id: int,
        registration: ExecutorRegistration,
        lease_seconds: int,
    ) -> ToolRequest:
        current = self._tool_request_repository.get(tool_request_id)
        if current is None:
            raise LookupError(f"Tool request {tool_request_id} was not found")
        if not self.executor_matches_conversation(registration, current.conversation_id):
            raise PermissionError(
                f"Executor '{registration.name}' is not registered for conversation {current.conversation_id}."
            )
        self._validate_executor_may_handle(registration, current.tool_name, current.arguments_json)
        lease_expires_at = self._lease_timestamp(lease_seconds)
        claimed = self._tool_request_repository.claim(
            tool_request_id=tool_request_id,
            claimed_by_client_id=registration.client_id,
            claimed_by_name=registration.name,
            claimed_by_unsafe=registration.unsafe_full_access,
            lease_expires_at=lease_expires_at,
        )
        if claimed is None:
            refreshed = self._tool_request_repository.get(tool_request_id)
            raise RuntimeError(
                self._claim_failure_message(
                    tool_request_id=tool_request_id,
                    current=refreshed,
                    client_id=registration.client_id,
                )
            )
        return claimed

    def renew_claims(self, *, registration: ExecutorRegistration, lease_seconds: int) -> list[ToolRequest]:
        return self._tool_request_repository.renew_claims(
            claimed_by_client_id=registration.client_id,
            lease_expires_at=self._lease_timestamp(lease_seconds),
        )

    def submit_result(self, *, tool_request_id: int, client_id: str, result_json: dict[str, Any]) -> ToolRequest:
        if not isinstance(result_json, dict):
            raise ValueError("result must be an object")
        completed = self._tool_request_repository.complete(
            tool_request_id=tool_request_id,
            claimed_by_client_id=client_id,
            result_json=result_json,
        )
        if completed is None:
            refreshed = self._tool_request_repository.get(tool_request_id)
            raise RuntimeError(
                self._submit_failure_message(
                    tool_request_id=tool_request_id,
                    current=refreshed,
                    client_id=client_id,
                    action="submit a result",
                )
            )
        return completed

    def submit_error(self, *, tool_request_id: int, client_id: str, error_text: str) -> ToolRequest:
        failure = self._tool_request_repository.fail(
            tool_request_id=tool_request_id,
            claimed_by_client_id=client_id,
            error_text=str(error_text or "").strip() or "Unknown executor error",
        )
        if failure is None:
            refreshed = self._tool_request_repository.get(tool_request_id)
            raise RuntimeError(
                self._submit_failure_message(
                    tool_request_id=tool_request_id,
                    current=refreshed,
                    client_id=client_id,
                    action="submit an error",
                )
            )
        return failure

    def release_claims_for_client(self, *, client_id: str) -> list[ToolRequest]:
        return self._tool_request_repository.release_claims_for_client(claimed_by_client_id=client_id, next_status="timed_out")

    def expire_stale_claims(self) -> list[ToolRequest]:
        return self._tool_request_repository.expire_claims(cutoff_timestamp=utc_now())

    def mark_timed_out(self, *, tool_request_id: int, error_text: str) -> ToolRequest | None:
        return self._tool_request_repository.system_update_status(
            tool_request_id=tool_request_id,
            status="timed_out",
            error_text=str(error_text or "").strip() or "Executor request timed out.",
        )

    def cancel_request(self, *, tool_request_id: int, error_text: str) -> ToolRequest | None:
        return self._tool_request_repository.system_update_status(
            tool_request_id=tool_request_id,
            status="cancelled",
            error_text=str(error_text or "").strip() or "Tool request cancelled.",
        )

    def mark_error(self, *, tool_request_id: int, error_text: str) -> ToolRequest | None:
        return self._tool_request_repository.system_update_status(
            tool_request_id=tool_request_id,
            status="error",
            error_text=str(error_text or "").strip() or "Tool request failed.",
        )

    def executor_matches_conversation(self, registration: ExecutorRegistration, conversation_id: int) -> bool:
        return (
            self.executor_targets_conversation(registration, conversation_id)
            and self.executor_is_enabled_for_conversation(registration, conversation_id)
        )

    def executor_targets_conversation(self, registration: ExecutorRegistration, conversation_id: int) -> bool:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            return False
        if registration.scope == "global":
            return True
        target_node_id = registration.target_node_id
        if target_node_id is None:
            return False
        if registration.scope == "conversation":
            return target_node_id == conversation.tree_node_id
        if registration.scope not in {"project", "category"}:
            return False
        return target_node_id in self._conversation_path_node_ids(conversation)

    def executor_is_enabled_for_conversation(self, registration: ExecutorRegistration, conversation_id: int) -> bool:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            return False
        disabled = {str(item or "").strip() for item in conversation.disabled_executor_keys}
        identity = _registration_identity_key(registration)
        return identity not in disabled

    def sanitize_registration(
        self,
        *,
        client_id: str,
        name: str,
        conversation_ids: list[int],
        target_node_id: int | None,
        allowed_roots: list[str],
        unsafe_full_access: bool,
        supported_tools: list[str],
        scope: str = "conversation",
        executor_key: str | None = None,
        description: str = "",
    ) -> ExecutorRegistration:
        resolved_name = str(name or "").strip() or f"executor-{client_id[:8]}"
        resolved_scope = _normalize_executor_scope(scope)
        resolved_target_node_id = self._resolve_target_node_id(
            scope=resolved_scope,
            target_node_id=target_node_id,
            conversation_ids=conversation_ids,
        )
        if resolved_target_node_id is not None:
            target_node = self._tree_repository.get(resolved_target_node_id)
            if target_node is None:
                raise LookupError(f"Workspace target node {resolved_target_node_id} was not found")
            resolved_scope = str(target_node.node_type)
        normalized_roots = self._normalize_roots(allowed_roots)
        deduped_tools = sorted({str(value).strip() for value in supported_tools if str(value).strip()})
        if not deduped_tools:
            canonical_defaults = (
                FILE_TOOL_NAMES
                | DOCUMENT_SAFE_TOOL_NAMES
                | REPO_MEMORY_SAFE_TOOL_NAMES
                | ({"shell.exec"} if unsafe_full_access else set())
            )
            deduped_tools = sorted(GPT_EXECUTOR_TOOL_ALIASES.get(name, name) for name in canonical_defaults)
        canonical_deduped_tools = {canonical_executor_tool_name(tool_name) for tool_name in deduped_tools}
        if not unsafe_full_access and not normalized_roots:
            if not deduped_tools or any(
                tool_name not in ROOTLESS_SAFE_TOOL_NAMES for tool_name in canonical_deduped_tools
            ):
                raise ValueError(
                    "Safe executors must declare at least one allowed root unless they only advertise "
                    "rootless safe tools."
                )
        timestamp = utc_now()
        return ExecutorRegistration(
            client_id=client_id,
            name=resolved_name,
            allowed_roots=normalized_roots,
            scope=resolved_scope,
            target_node_id=resolved_target_node_id,
            target_path_label=self._registration_target_path_label(
                scope=resolved_scope,
                target_node_id=resolved_target_node_id,
            ),
            executor_key=_clean_optional_text(executor_key),
            description=str(description or "").strip(),
            unsafe_full_access=bool(unsafe_full_access),
            supported_tools=deduped_tools,
            registered_at=timestamp,
            last_heartbeat_at=timestamp,
        )

    def touch_registration(self, registration: ExecutorRegistration) -> ExecutorRegistration:
        return replace(registration, last_heartbeat_at=utc_now())

    @staticmethod
    def executor_supports_tool(registration: ExecutorRegistration, tool_name: str) -> bool:
        normalized = str(tool_name or "").strip()
        if not normalized:
            return False
        equivalent_names = executor_tool_equivalent_names(normalized)
        if registration.supported_tools:
            advertised = {str(item or "").strip() for item in registration.supported_tools}
            return any(name in advertised for name in equivalent_names)
        fallback_tools = set(FILE_TOOL_NAMES)
        fallback_tools.update(DOCUMENT_SAFE_TOOL_NAMES)
        if registration.unsafe_full_access:
            fallback_tools.add("shell.exec")
        return any(name in fallback_tools for name in equivalent_names)

    def executor_request_mismatch_reason(
        self,
        registration: ExecutorRegistration,
        tool_name: str,
        arguments_json: dict[str, Any],
    ) -> str | None:
        try:
            self._validate_executor_may_handle(registration, tool_name, arguments_json)
        except Exception as exc:
            return str(exc)
        return None

    def _validate_executor_may_handle(
        self,
        registration: ExecutorRegistration,
        tool_name: str,
        arguments_json: dict[str, Any],
    ) -> None:
        if not self.executor_supports_tool(registration, tool_name):
            raise PermissionError(
                f"Executor '{registration.name}' does not advertise support for tool '{tool_name}'."
            )
        canonical_tool_name = canonical_executor_tool_name(tool_name)
        if registration.unsafe_full_access:
            return
        if canonical_tool_name not in SAFE_TOOL_NAMES:
            raise PermissionError(
                f"Safe executor '{registration.name}' cannot claim unsupported tool '{tool_name}'. "
                "Start the executor in unsafe mode to allow unrestricted tools."
            )
        if canonical_tool_name in ROOTLESS_SAFE_TOOL_NAMES:
            return
        paths = list(_extract_candidate_paths(arguments_json))
        if canonical_tool_name == "file.patch":
            patch_text = str(arguments_json.get("patch") or "")
            paths.extend(extract_patch_paths(patch_text))
            paths = list(dict.fromkeys(path for path in paths if path))
        if not paths:
            if canonical_tool_name in ROOT_DEFAULT_TOOL_NAMES and registration.allowed_roots:
                return
            raise PermissionError(
                f"Safe executor '{registration.name}' cannot validate paths for tool '{tool_name}'."
            )
        for raw_path in paths:
            if not _path_is_within_roots(raw_path, registration.allowed_roots):
                raise PermissionError(
                    f"Path '{raw_path}' is outside the allowed roots for executor '{registration.name}'. "
                    f"Allowed roots: {_allowed_roots_label(registration.allowed_roots)}."
                )

    @staticmethod
    def _claim_failure_message(*, tool_request_id: int, current: ToolRequest | None, client_id: str) -> str:
        if current is None:
            return f"Tool request {tool_request_id} was not found."
        if current.status == "claimed":
            owner = _tool_request_owner_label(current)
            if current.claimed_by_client_id == client_id:
                return f"Tool request {tool_request_id} is already claimed by this executor."
            return f"Tool request {tool_request_id} is already claimed by executor '{owner}'."
        if current.status in {"complete", "error", "timed_out", "cancelled"}:
            return (
                f"Tool request {tool_request_id} is already {current.status}. "
                f"{_tool_request_state_detail(current)}"
            ).strip()
        return (
            f"Tool request {tool_request_id} could not be claimed. "
            f"{_tool_request_state_detail(current)}"
        ).strip()

    @staticmethod
    def _submit_failure_message(
        *,
        tool_request_id: int,
        current: ToolRequest | None,
        client_id: str,
        action: str,
    ) -> str:
        if current is None:
            return f"Tool request {tool_request_id} was not found while trying to {action}."
        if current.status != "claimed":
            return (
                f"Tool request {tool_request_id} is {current.status} and cannot {action}. "
                f"{_tool_request_state_detail(current)}"
            ).strip()
        owner = _tool_request_owner_label(current)
        if current.claimed_by_client_id != client_id:
            return (
                f"Tool request {tool_request_id} is claimed by executor '{owner}', not this executor. "
                f"{_tool_request_state_detail(current)}"
            ).strip()
        return (
            f"Tool request {tool_request_id} could not {action} because it changed concurrently. "
            f"{_tool_request_state_detail(current)}"
        ).strip()

    @staticmethod
    def _normalize_roots(roots: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for root in roots:
            raw = str(root or "").strip()
            if not raw:
                continue
            resolved = str(Path(raw).expanduser().resolve(strict=False))
            if resolved in seen:
                continue
            seen.add(resolved)
            normalized.append(resolved)
        return normalized

    @staticmethod
    def _lease_timestamp(lease_seconds: int) -> str:
        bounded = max(5, min(int(lease_seconds), 3600))
        deadline = datetime.now(tz=UTC) + timedelta(seconds=bounded)
        return deadline.isoformat(timespec="milliseconds")

    def _resolve_target_node_id(
        self,
        *,
        scope: str,
        target_node_id: int | None,
        conversation_ids: list[int],
    ) -> int | None:
        if scope == "global":
            if target_node_id is not None:
                raise ValueError("Global executor registrations cannot also specify a target node.")
            if conversation_ids:
                raise ValueError("Global executor registrations cannot also specify conversation IDs.")
            return None

        if target_node_id is not None and conversation_ids:
            raise ValueError("Provide either target_node_id or conversation_ids, not both.")

        if target_node_id is not None:
            node = self._tree_repository.get(int(target_node_id))
            if node is None:
                raise LookupError(f"Workspace target node {target_node_id} was not found")
            if not node.can_have_children and not node.is_conversation:
                raise ValueError(f"Executors cannot attach to node type '{node.node_type}'.")
            if node.is_conversation:
                conversation = self._conversation_repository.get_by_tree_node_id(node.id)
                if conversation is None:
                    raise LookupError(f"Conversation target node {node.id} was not found")
            return node.id

        deduped_conversations = sorted({int(value) for value in conversation_ids})
        if not deduped_conversations:
            raise ValueError("Executor registration requires a target node, --conversation-id, or --global.")
        if len(deduped_conversations) > 1:
            raise ValueError("Executor registration currently supports a single attached target.")
        conversation = self._conversation_repository.get(deduped_conversations[0])
        if conversation is None:
            raise LookupError(f"Conversation {deduped_conversations[0]} was not found")
        return conversation.tree_node_id

    def _registration_target_path_label(
        self,
        *,
        scope: str,
        target_node_id: int | None,
    ) -> str:
        if scope == "global":
            return "Global"
        if target_node_id is None:
            return ""
        parts: list[str] = []
        current = self._tree_repository.get(target_node_id)
        while current is not None:
            title = str(current.title or "").strip()
            if title:
                parts.append(title)
            if current.parent_id is None:
                break
            current = self._tree_repository.get(current.parent_id)
        parts.reverse()
        return " / ".join(parts)

    def _conversation_path_node_ids(self, conversation: Conversation) -> set[int]:
        path_ids: set[int] = {conversation.tree_node_id}
        current = self._tree_repository.get(conversation.tree_node_id)
        while current is not None and current.parent_id is not None:
            path_ids.add(current.parent_id)
            current = self._tree_repository.get(current.parent_id)
        return path_ids


def _extract_candidate_paths(arguments_json: dict[str, Any]) -> list[str]:
    results: list[str] = []
    for key, value in arguments_json.items():
        if key in PATH_ARGUMENT_KEYS:
            results.extend(_flatten_string_values(value))
            continue
        if isinstance(value, dict):
            results.extend(_extract_candidate_paths(value))
    return results


def _flatten_string_values(value: Any) -> list[str]:
    if isinstance(value, str):
        text = value.strip()
        return [text] if text else []
    if isinstance(value, list):
        items: list[str] = []
        for entry in value:
            items.extend(_flatten_string_values(entry))
        return items
    if isinstance(value, dict):
        items: list[str] = []
        for nested in value.values():
            items.extend(_flatten_string_values(nested))
        return items
    return []


def _tool_request_owner_label(tool_request: ToolRequest) -> str:
    owner = str(tool_request.claimed_by_name or "").strip()
    if owner:
        return owner
    client_id = str(tool_request.claimed_by_client_id or "").strip()
    return client_id or "unknown"


def _tool_request_state_detail(tool_request: ToolRequest) -> str:
    details: list[str] = [f"status={tool_request.status}"]
    owner = str(tool_request.claimed_by_name or tool_request.claimed_by_client_id or "").strip()
    if owner:
        details.append(f"claimed_by={owner}")
    if tool_request.error_text:
        details.append(f"error={tool_request.error_text}")
    return "Current state: " + ", ".join(details) + "."


def _path_is_within_roots(raw_path: str, roots: list[str]) -> bool:
    normalized = str(raw_path or "").strip()
    if not normalized:
        return False
    if normalized == "/" and roots:
        return True
    candidate = Path(normalized).expanduser()
    for root_text in roots:
        root = Path(root_text)
        resolved_root = root.resolve(strict=False)
        resolved_candidate = (resolved_root / candidate).resolve(strict=False) if not candidate.is_absolute() else candidate.resolve(strict=False)
        if resolved_candidate == resolved_root:
            return True
        try:
            resolved_candidate.relative_to(resolved_root)
            return True
        except ValueError:
            continue
    return False


def _allowed_roots_label(roots: list[str]) -> str:
    cleaned = [str(root or "").strip() for root in roots if str(root or "").strip()]
    if not cleaned:
        return "none"
    return ", ".join(cleaned)


def _normalize_executor_scope(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized in {"global", "project", "category", "conversation"}:
        return normalized
    return "conversation"


def _clean_optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _registration_identity_key(registration: ExecutorRegistration) -> str:
    return (
        _clean_optional_text(registration.executor_key)
        or _clean_optional_text(registration.name)
        or registration.client_id
    )
