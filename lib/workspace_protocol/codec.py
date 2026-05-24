from __future__ import annotations

from dataclasses import asdict, is_dataclass
from typing import Any

from lib.node_refs import qualify_node_id, qualify_optional_node_id

from .contracts import (
    AgentAddressResult,
    AgentConsultResult,
    AgentTokenUsageSummary,
    CategorySummary,
    ConversationSnapshot,
    ConversationTokenUsageSummary,
    EffectiveConversationConfig,
    MoveTarget,
    ProjectSummary,
    WorkspaceBrowseEntry,
    WorkspaceBrowseResult,
    WorkspaceSnapshot,
)
from .entities import (
    Agent,
    AgentInstance,
    AgentRegistration,
    AgentResponseRequest,
    CategorySettings,
    Conversation,
    ConversationContext,
    ConversationSubscription,
    ConversationSummary,
    ExecutorRegistration,
    Identity,
    LocalAlias,
    Message,
    Project,
    RemoteAlias,
    ToolRequest,
    TreeNode,
)


def serialize_dataclass(value: object) -> Any:
    if is_dataclass(value):
        return asdict(value)
    return value


def serialize_tree_node(node: TreeNode, *, node_authority: str | None = None) -> dict[str, object]:
    payload = serialize_dataclass(node)
    payload["hidden"] = _metadata_bool(payload.get("metadata_json"), "hidden") or bool(payload.get("hidden"))
    if node_authority is None:
        return payload
    payload["id"] = qualify_node_id(payload.get("id"), authority=node_authority)
    payload["parent_id"] = qualify_optional_node_id(payload.get("parent_id"), authority=node_authority)
    payload["remote_alias"] = _qualify_remote_alias_payload(payload.get("remote_alias"), node_authority=node_authority)
    payload["local_alias"] = _qualify_local_alias_payload(payload.get("local_alias"), node_authority=node_authority)
    payload["subscription"] = _qualify_subscription_payload(payload.get("subscription"), node_authority=node_authority)
    return payload


def serialize_conversation(conversation: Conversation, *, node_authority: str | None = None) -> dict[str, object]:
    payload = serialize_dataclass(conversation)
    if node_authority is not None:
        payload["tree_node_id"] = qualify_node_id(payload.get("tree_node_id"), authority=node_authority)
    return payload


def serialize_conversation_context(context: ConversationContext) -> dict[str, object]:
    return serialize_dataclass(context)


def serialize_workspace_snapshot(
    snapshot: WorkspaceSnapshot,
    *,
    node_authority: str | None = None,
) -> dict[str, object]:
    return {
        "projects": [serialize_dataclass(project) for project in snapshot.projects],
        "tree_nodes": [serialize_tree_node(node, node_authority=node_authority) for node in snapshot.tree_nodes],
        "conversations_by_tree_node": {
            str(qualify_node_id(node_id, authority=node_authority)): serialize_conversation(
                conversation,
                node_authority=node_authority,
            )
            for node_id, conversation in snapshot.conversations_by_tree_node.items()
        },
    }


def serialize_workspace_browse_result(
    result: WorkspaceBrowseResult,
    *,
    node_authority: str | None = None,
) -> dict[str, object]:
    return {
        "requested_path": result.requested_path,
        "resolved_path": result.resolved_path,
        "current_node_id": qualify_optional_node_id(result.current_node_id, authority=node_authority),
        "current_node_type": result.current_node_type,
        "entries": [
            serialize_workspace_browse_entry(entry, node_authority=node_authority)
            for entry in result.entries
        ],
    }


def serialize_workspace_browse_entry(
    entry: WorkspaceBrowseEntry,
    *,
    node_authority: str | None = None,
) -> dict[str, object]:
    payload = serialize_dataclass(entry)
    if node_authority is not None:
        payload["node_id"] = qualify_node_id(payload.get("node_id"), authority=node_authority)
        payload["remote_alias"] = _qualify_remote_alias_payload(payload.get("remote_alias"), node_authority=node_authority)
        payload["local_alias"] = _qualify_local_alias_payload(payload.get("local_alias"), node_authority=node_authority)
    return payload


def serialize_conversation_snapshot(
    snapshot: ConversationSnapshot,
    *,
    node_authority: str | None = None,
) -> dict[str, object]:
    return {
        "conversation": serialize_conversation(snapshot.conversation, node_authority=node_authority),
        "project": serialize_dataclass(snapshot.project),
        "tree_node": serialize_tree_node(snapshot.tree_node, node_authority=node_authority),
        "path": [serialize_tree_node(node, node_authority=node_authority) for node in snapshot.path],
        "messages": [serialize_message(message) for message in snapshot.messages],
        "summary": serialize_dataclass(snapshot.summary) if snapshot.summary is not None else None,
        "agents": [serialize_agent(agent) for agent in snapshot.agents],
        "agent_instances": [serialize_agent_instance(agent_instance) for agent_instance in snapshot.agent_instances],
        "agent_registrations": [
            serialize_agent_registration(registration)
            for registration in snapshot.agent_registrations
        ],
        "agent_response_requests": [
            serialize_agent_response_request(response_request)
            for response_request in snapshot.agent_response_requests
        ],
        "executors": [serialize_executor_registration(executor) for executor in snapshot.executors],
        "can_moderate": snapshot.can_moderate,
        "effective_config": serialize_effective_config(snapshot.effective_config),
        "token_usage": serialize_token_usage(snapshot.token_usage),
        "state_token": snapshot.state_token,
        "global_state_token": snapshot.global_state_token,
    }


def serialize_effective_config(config: EffectiveConversationConfig) -> dict[str, object]:
    payload = asdict(config)
    payload["applied_category_titles"] = list(config.applied_category_titles)
    return payload


def serialize_token_usage(summary: ConversationTokenUsageSummary) -> dict[str, object]:
    return asdict(summary)


def serialize_project_summary(summary: ProjectSummary, *, node_authority: str | None = None) -> dict[str, object]:
    return {
        "project": serialize_dataclass(summary.project),
        "root_node": serialize_tree_node(summary.root_node, node_authority=node_authority),
        "category_count": summary.category_count,
        "conversation_count": summary.conversation_count,
        "instruction_preview": summary.instruction_preview,
    }


def serialize_category_summary(summary: CategorySummary, *, node_authority: str | None = None) -> dict[str, object]:
    return {
        "node": serialize_tree_node(summary.node, node_authority=node_authority),
        "settings": serialize_category_settings(summary.settings),
        "child_category_count": summary.child_category_count,
        "child_conversation_count": summary.child_conversation_count,
        "instruction_preview": summary.instruction_preview,
    }


def serialize_category_settings(settings: CategorySettings) -> dict[str, object]:
    return asdict(settings)


def serialize_agent(agent: Agent) -> dict[str, object]:
    return serialize_dataclass(agent)


def serialize_agent_instance(agent_instance: AgentInstance) -> dict[str, object]:
    return serialize_dataclass(agent_instance)


def serialize_agent_registration(registration: AgentRegistration) -> dict[str, object]:
    return serialize_dataclass(registration)


def serialize_agent_response_request(
    response_request: AgentResponseRequest,
    *,
    include_host_payload: bool = False,
) -> dict[str, object]:
    payload = serialize_dataclass(response_request)
    if not include_host_payload:
        payload.pop("host_payload_json", None)
    return payload


def serialize_move_targets(
    targets: list[MoveTarget],
    *,
    node_authority: str | None = None,
) -> list[dict[str, object]]:
    payloads = [serialize_dataclass(target) for target in targets]
    if node_authority is not None:
        for payload in payloads:
            payload["node_id"] = qualify_node_id(payload.get("node_id"), authority=node_authority)
    return payloads


def serialize_tool_request(tool_request: ToolRequest) -> dict[str, object]:
    return serialize_dataclass(tool_request)


def serialize_identity(identity: Identity) -> dict[str, object]:
    return serialize_dataclass(identity)


def serialize_message(message: Message) -> dict[str, object]:
    payload = serialize_dataclass(message)
    payload.pop("hidden", None)
    identity_payload = payload.get("identity")
    link_disclosed = bool(payload.get("identity_link_disclosed"))
    if payload.get("identity_id") is not None and not link_disclosed:
        payload["user_id"] = None
        if isinstance(identity_payload, dict):
            identity_payload["disclosed_owner_user_id"] = None
    return payload


def serialize_executor_registration(
    registration: ExecutorRegistration,
    *,
    node_authority: str | None = None,
) -> dict[str, object]:
    payload = serialize_dataclass(registration)
    if node_authority is not None:
        payload["target_node_id"] = qualify_optional_node_id(payload.get("target_node_id"), authority=node_authority)
    return payload


def _qualify_remote_alias_payload(value: object, *, node_authority: str) -> object:
    if not isinstance(value, dict):
        return value
    payload = dict(value)
    payload["mount_node_id"] = qualify_optional_node_id(payload.get("mount_node_id"), authority=node_authority)
    return payload


def _qualify_local_alias_payload(value: object, *, node_authority: str) -> object:
    if not isinstance(value, dict):
        return value
    payload = dict(value)
    payload["target_node_id"] = qualify_node_id(payload.get("target_node_id"), authority=node_authority)
    payload["mount_node_id"] = qualify_optional_node_id(payload.get("mount_node_id"), authority=node_authority)
    return payload


def _qualify_subscription_payload(value: object, *, node_authority: str) -> object:
    if not isinstance(value, dict):
        return value
    payload = dict(value)
    payload["node_id"] = qualify_node_id(payload.get("node_id"), authority=node_authority)
    return payload


def project_from_dict(data: dict[str, object]) -> Project:
    payload = dict(data)
    payload.setdefault("created_by_user_id", None)
    payload.setdefault("access_group_id", None)
    payload.setdefault("instruction_mode", "inherit")
    return Project(**payload)


def agent_from_dict(data: dict[str, object]) -> Agent:
    payload = dict(data)
    payload.setdefault("context_window", None)
    return Agent(**payload)


def agent_instance_from_dict(data: dict[str, object]) -> AgentInstance:
    return AgentInstance(**data)


def agent_registration_from_dict(data: dict[str, object]) -> AgentRegistration:
    payload = dict(data)
    payload.setdefault("user_id", None)
    payload.setdefault("login_name", "")
    payload.setdefault("display_name", "")
    payload.setdefault("can_speak", False)
    payload.setdefault("squelch", 0.5)
    payload.setdefault("supported_response_modes", [])
    payload.setdefault("registered_at", "")
    payload.setdefault("last_heartbeat_at", "")
    return AgentRegistration(**payload)


def agent_response_request_from_dict(data: dict[str, object]) -> AgentResponseRequest:
    payload = dict(data)
    payload.setdefault("target_user_id", None)
    payload.setdefault("target_login_name", "")
    payload.setdefault("target_display_name", "")
    payload.setdefault("request_kind", "direct")
    payload.setdefault("status", "pending")
    payload.setdefault("cause_request_id", None)
    payload.setdefault("cause_message_id", None)
    payload.setdefault("requested_by_user_id", None)
    payload.setdefault("requesting_user_id", None)
    payload.setdefault("cause_user_id", None)
    payload.setdefault("requested_by_client_id", None)
    payload.setdefault("response_message_id", None)
    payload.setdefault("reason", "")
    payload.setdefault("host_payload_json", {})
    payload.setdefault("created_at", "")
    payload.setdefault("updated_at", "")
    return AgentResponseRequest(**payload)


def tree_node_from_dict(data: dict[str, object]) -> TreeNode:
    payload = dict(data)
    payload.setdefault("stable_id", "")
    payload.setdefault("access_group_id", None)
    node_type = str(payload.get("node_type") or "")
    payload.setdefault("hidden", _metadata_bool(payload.get("metadata_json"), "hidden"))
    payload.setdefault("can_have_children", node_type in {"project", "category", "conversation", "remote_alias"})
    payload.setdefault("can_have_messages", node_type == "conversation")
    payload.setdefault("is_conversation", node_type == "conversation")
    payload["remote_alias"] = remote_alias_from_dict(payload.get("remote_alias"))
    payload["local_alias"] = local_alias_from_dict(payload.get("local_alias"))
    payload["subscription"] = conversation_subscription_from_dict(payload.get("subscription"))
    return TreeNode(**payload)


def _metadata_bool(metadata: object, key: str) -> bool:
    if not isinstance(metadata, dict):
        return False
    value = metadata.get(key)
    if isinstance(value, bool):
        return value
    if value is None:
        return False
    normalized = str(value).strip().lower()
    return normalized in {"1", "true", "yes", "on"}


def conversation_subscription_from_dict(data: object) -> ConversationSubscription | None:
    if not isinstance(data, dict):
        return None
    payload = dict(data)
    payload.setdefault("subscribed", True)
    payload.setdefault("identity_id", None)
    payload.setdefault("identity", None)
    payload.setdefault("last_event_id", 0)
    payload.setdefault("last_seen_event_id", 0)
    payload.setdefault(
        "has_updates",
        int(payload.get("last_event_id") or 0) > int(payload.get("last_seen_event_id") or 0),
    )
    payload.setdefault("created_at", "")
    payload.setdefault("updated_at", "")
    return ConversationSubscription(**payload)


def conversation_from_dict(data: dict[str, object]) -> Conversation:
    payload = dict(data)
    payload.setdefault("created_by_user_id", None)
    payload.setdefault("auto_compress_enabled", False)
    payload.setdefault("auto_compress_threshold_chars", 65536)
    payload.setdefault("summary_agent_id", None)
    return Conversation(**payload)


def conversation_summary_from_dict(data: dict[str, object]) -> ConversationSummary:
    payload = dict(data)
    payload.setdefault("created_by_agent_id", None)
    payload.setdefault("created_by_agent_name", "")
    payload.setdefault("error_text", None)
    payload.setdefault("manual_append_markdown", "")
    return ConversationSummary(**payload)


def message_from_dict(data: dict[str, object]) -> Message:
    payload = dict(data)
    payload.setdefault("user_id", None)
    payload.setdefault("node_id", None)
    payload.setdefault("hidden", False)
    payload.setdefault("identity_id", None)
    payload.setdefault("identity", None)
    payload.setdefault("identity_display_name_snapshot", "")
    payload.setdefault("identity_public_id_snapshot", "")
    payload.setdefault("identity_kind_snapshot", "")
    payload.setdefault("identity_link_disclosed", False)
    return Message(**payload)


def identity_from_dict(data: dict[str, object]) -> Identity:
    payload = dict(data)
    payload.setdefault("description", "")
    payload.setdefault("link_policy", "private")
    payload.setdefault("disclosed_owner_user_id", None)
    payload.setdefault("disabled", False)
    payload.setdefault("created_at", "")
    payload.setdefault("updated_at", "")
    payload.setdefault("browser_storage_key", None)
    payload.setdefault("exposures", [])
    payload.setdefault("credentials", [])
    return Identity(**payload)


def executor_registration_from_dict(data: dict[str, object]) -> ExecutorRegistration:
    return ExecutorRegistration(**data)


def category_settings_from_dict(data: dict[str, object]) -> CategorySettings:
    return CategorySettings(**data)


def effective_config_from_dict(data: dict[str, object]) -> EffectiveConversationConfig:
    payload = dict(data)
    payload["applied_category_titles"] = tuple(payload.get("applied_category_titles") or [])
    payload.setdefault("context_window", None)
    return EffectiveConversationConfig(**payload)


def agent_token_usage_summary_from_dict(data: dict[str, object]) -> AgentTokenUsageSummary:
    return AgentTokenUsageSummary(**data)


def conversation_token_usage_summary_from_dict(data: dict[str, object]) -> ConversationTokenUsageSummary:
    payload = dict(data)
    payload["per_agent"] = [
        agent_token_usage_summary_from_dict(item)
        for item in payload.get("per_agent", [])
    ]
    return ConversationTokenUsageSummary(**payload)


def workspace_snapshot_from_dict(data: dict[str, object]) -> WorkspaceSnapshot:
    return WorkspaceSnapshot(
        projects=[project_from_dict(item) for item in data.get("projects", [])],
        tree_nodes=[tree_node_from_dict(item) for item in data.get("tree_nodes", [])],
        conversations_by_tree_node={
            str(node_id): conversation_from_dict(value)
            for node_id, value in dict(data.get("conversations_by_tree_node", {})).items()
        },
    )


def workspace_browse_entry_from_dict(data: dict[str, object]) -> WorkspaceBrowseEntry:
    payload = dict(data)
    payload["remote_alias"] = remote_alias_from_dict(payload.get("remote_alias"))
    payload["local_alias"] = local_alias_from_dict(payload.get("local_alias"))
    metadata_json = payload.get("metadata_json")
    payload["metadata_json"] = dict(metadata_json) if isinstance(metadata_json, dict) else {}
    return WorkspaceBrowseEntry(**payload)


def remote_alias_from_dict(data: object) -> RemoteAlias | None:
    if not isinstance(data, dict):
        return None
    return RemoteAlias(
        host=str(data.get("host") or ""),
        port=int(data.get("port") or 0),
        path=str(data.get("path") or "/"),
        label=str(data.get("label") or ""),
        mount_node_id=data.get("mount_node_id") if data.get("mount_node_id") is not None else None,
        mount_stable_id=str(data.get("mount_stable_id") or ""),
    )


def local_alias_from_dict(data: object) -> LocalAlias | None:
    if not isinstance(data, dict):
        return None
    return LocalAlias(
        target_node_id=data.get("target_node_id") or 0,
        target_stable_id=str(data.get("target_stable_id") or ""),
        label=str(data.get("label") or ""),
        mount_node_id=data.get("mount_node_id") if data.get("mount_node_id") is not None else None,
        mount_stable_id=str(data.get("mount_stable_id") or ""),
    )


def workspace_browse_result_from_dict(data: dict[str, object]) -> WorkspaceBrowseResult:
    return WorkspaceBrowseResult(
        requested_path=str(data.get("requested_path") or ""),
        resolved_path=str(data.get("resolved_path") or ""),
        current_node_id=data.get("current_node_id") if data.get("current_node_id") is not None else None,
        current_node_type=str(data.get("current_node_type") or ""),
        entries=[workspace_browse_entry_from_dict(item) for item in data.get("entries", [])],
    )


def project_summary_from_dict(data: dict[str, object]) -> ProjectSummary:
    return ProjectSummary(
        project=project_from_dict(dict(data["project"])),
        root_node=tree_node_from_dict(dict(data["root_node"])),
        category_count=int(data["category_count"]),
        conversation_count=int(data["conversation_count"]),
        instruction_preview=str(data["instruction_preview"]),
    )


def category_summary_from_dict(data: dict[str, object]) -> CategorySummary:
    return CategorySummary(
        node=tree_node_from_dict(dict(data["node"])),
        settings=category_settings_from_dict(dict(data["settings"])),
        child_category_count=int(data["child_category_count"]),
        child_conversation_count=int(data["child_conversation_count"]),
        instruction_preview=str(data["instruction_preview"]),
    )


def conversation_snapshot_from_dict(data: dict[str, object]) -> ConversationSnapshot:
    return ConversationSnapshot(
        conversation=conversation_from_dict(dict(data["conversation"])),
        project=project_from_dict(dict(data["project"])),
        tree_node=tree_node_from_dict(dict(data["tree_node"])),
        path=[tree_node_from_dict(item) for item in data.get("path", [])],
        messages=[message_from_dict(item) for item in data.get("messages", [])],
        summary=(
            conversation_summary_from_dict(dict(data["summary"]))
            if isinstance(data.get("summary"), dict)
            else None
        ),
        effective_config=effective_config_from_dict(dict(data["effective_config"])),
        token_usage=conversation_token_usage_summary_from_dict(dict(data.get("token_usage", {}))),
        agents=[agent_from_dict(item) for item in data.get("agents", [])],
        agent_instances=[agent_instance_from_dict(item) for item in data.get("agent_instances", [])],
        agent_registrations=[agent_registration_from_dict(item) for item in data.get("agent_registrations", [])],
        agent_response_requests=[
            agent_response_request_from_dict(item)
            for item in data.get("agent_response_requests", [])
        ],
        executors=[executor_registration_from_dict(item) for item in data.get("executors", [])],
        can_moderate=bool(data.get("can_moderate", False)),
        state_token=str(data.get("state_token") or ""),
        global_state_token=str(data.get("global_state_token") or ""),
    )


def move_targets_from_dict(data: list[dict[str, object]]) -> list[MoveTarget]:
    return [MoveTarget(**item) for item in data]


def agent_consult_result_from_dict(data: dict[str, object]) -> AgentConsultResult:
    return AgentConsultResult(**data)


def agent_address_result_from_dict(data: dict[str, object]) -> AgentAddressResult:
    return AgentAddressResult(**data)


__all__ = [
    "agent_address_result_from_dict",
    "agent_consult_result_from_dict",
    "agent_from_dict",
    "agent_instance_from_dict",
    "agent_registration_from_dict",
    "agent_response_request_from_dict",
    "agent_token_usage_summary_from_dict",
    "category_settings_from_dict",
    "category_summary_from_dict",
    "conversation_from_dict",
    "conversation_subscription_from_dict",
    "conversation_snapshot_from_dict",
    "conversation_summary_from_dict",
    "conversation_token_usage_summary_from_dict",
    "effective_config_from_dict",
    "executor_registration_from_dict",
    "message_from_dict",
    "move_targets_from_dict",
    "local_alias_from_dict",
    "project_from_dict",
    "project_summary_from_dict",
    "remote_alias_from_dict",
    "serialize_agent",
    "serialize_agent_instance",
    "serialize_agent_registration",
    "serialize_agent_response_request",
    "serialize_category_settings",
    "serialize_category_summary",
    "serialize_conversation",
    "serialize_conversation_context",
    "serialize_conversation_snapshot",
    "serialize_dataclass",
    "serialize_effective_config",
    "serialize_executor_registration",
    "serialize_identity",
    "serialize_message",
    "serialize_move_targets",
    "serialize_project_summary",
    "serialize_token_usage",
    "serialize_tool_request",
    "serialize_tree_node",
    "serialize_workspace_snapshot",
    "tree_node_from_dict",
    "identity_from_dict",
    "workspace_snapshot_from_dict",
    "workspace_browse_entry_from_dict",
    "workspace_browse_result_from_dict",
    "serialize_workspace_browse_entry",
    "serialize_workspace_browse_result",
]
