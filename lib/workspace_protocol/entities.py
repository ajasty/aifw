from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal


ToolRequestStatus = Literal["pending", "claimed", "complete", "error", "timed_out", "cancelled"]
AgentResponseRequestStatus = Literal["pending", "accepted", "declined", "completed", "expired", "cancelled"]
AgentResponseRequestKind = Literal["direct", "raise_hand", "default_invite", "system"]
MessageRole = Literal["system", "user", "agent", "assistant", "tool"]
MessageStatus = Literal["complete", "streaming", "error"]
NodeType = Literal["project", "category", "conversation", "remote_alias", "file", "interface"]
NodeId = int | str
UserRole = Literal["admin", "agent", "agent_connector", "connector", "executor", "guest", "user"]
ConversationSummaryStatus = Literal["complete", "error"]
IdentityKind = Literal["core", "facet", "agent"]
IdentityLinkPolicy = Literal["private", "disclosed"]


@dataclass(slots=True)
class RemoteAlias:
    host: str
    port: int
    path: str = "/"
    label: str = ""
    mount_node_id: NodeId | None = None
    mount_stable_id: str = ""


@dataclass(slots=True)
class LocalAlias:
    target_node_id: NodeId
    target_stable_id: str = ""
    label: str = ""
    mount_node_id: NodeId | None = None
    mount_stable_id: str = ""


@dataclass(slots=True)
class ConversationSubscription:
    node_id: NodeId
    user_id: int
    identity_id: int | None = None
    identity: dict[str, Any] | None = None
    subscribed: bool = True
    last_event_id: int = 0
    last_seen_event_id: int = 0
    has_updates: bool = False
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class User:
    id: int
    login_name: str
    display_name: str
    role: UserRole
    disabled: bool
    created_at: str
    updated_at: str
    is_agent: bool = False
    credentials: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class Identity:
    id: int
    stable_id: str
    kind: IdentityKind
    display_name: str
    description: str = ""
    link_policy: IdentityLinkPolicy = "private"
    disclosed_owner_user_id: int | None = None
    disabled: bool = False
    created_at: str = ""
    updated_at: str = ""
    browser_storage_key: str | None = None
    exposures: list[dict[str, Any]] = field(default_factory=list)
    credentials: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class ToolRequest:
    id: int
    conversation_id: int
    tool_name: str
    arguments_json: dict[str, Any] = field(default_factory=dict)
    status: ToolRequestStatus = "pending"
    requested_by_user_id: int | None = None
    requested_by_client_id: str | None = None
    request_message_id: int | None = None
    assistant_message_id: int | None = None
    claimed_by_client_id: str | None = None
    claimed_by_name: str | None = None
    claimed_by_unsafe: bool = False
    result_json: dict[str, Any] | None = None
    error_text: str | None = None
    lease_expires_at: str | None = None
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class ExecutorRegistration:
    client_id: str
    name: str
    allowed_roots: list[str]
    scope: str = "conversation"
    target_node_id: NodeId | None = None
    target_path_label: str = ""
    executor_key: str | None = None
    description: str = ""
    enabled_for_conversation: bool = True
    unsafe_full_access: bool = False
    supported_tools: list[str] = field(default_factory=list)
    registered_at: str = ""
    last_heartbeat_at: str = ""


@dataclass(slots=True)
class AgentRegistration:
    client_id: str
    user_id: int | None = None
    login_name: str = ""
    display_name: str = ""
    can_speak: bool = False
    squelch: float = 0.5
    supported_response_modes: list[str] = field(default_factory=list)
    registered_at: str = ""
    last_heartbeat_at: str = ""


@dataclass(slots=True)
class AgentConversationMembership:
    node_id: int
    user_id: int
    invited_by_user_id: int | None = None
    can_hear: bool = True
    can_speak: bool = False
    squelch: float = 0.5
    room_instructions: str = ""
    source: str = "manual"
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class AgentResponseRequest:
    id: str
    conversation_id: int
    target_user_id: int | None = None
    target_login_name: str = ""
    target_display_name: str = ""
    request_kind: AgentResponseRequestKind = "direct"
    status: AgentResponseRequestStatus = "pending"
    cause_request_id: str | None = None
    cause_message_id: int | None = None
    requested_by_user_id: int | None = None
    requesting_user_id: int | None = None
    cause_user_id: int | None = None
    requested_by_client_id: str | None = None
    response_message_id: int | None = None
    reason: str = ""
    host_payload_json: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class Agent:
    id: int
    name: str
    description: str
    model: str | None
    response_profile: str | None
    reasoning_effort: str | None
    instruction_text: str
    instruction_mode: str
    temperature: float | None
    builtin_key: str | None
    archived: bool
    created_at: str
    updated_at: str
    context_window: int | None = None


@dataclass(slots=True)
class AgentInstance:
    id: int
    conversation_id: int
    agent_id: int
    sort_order: int
    is_active: bool
    openai_response_id: str | None
    state_json: dict[str, object] | None
    created_at: str
    updated_at: str


@dataclass(slots=True)
class Conversation:
    id: int
    project_id: int
    tree_node_id: NodeId
    title: str
    model_override: str | None
    response_profile_override: str | None
    reasoning_effort_override: str | None
    instruction_override: str | None
    temperature_override: float | None
    inherits_project_defaults: bool
    allow_remote_file_tools: bool
    apply_global_agent_instructions: bool
    disabled_executor_keys: list[str]
    remote_conversation_id: str | None
    created_at: str
    updated_at: str
    archived: bool = False
    created_by_user_id: int | None = None
    auto_compress_enabled: bool = False
    auto_compress_threshold_chars: int = 65536
    summary_agent_id: int | None = None


@dataclass(slots=True)
class ConversationSummary:
    id: int
    conversation_id: int
    summary_markdown: str
    through_message_id: int
    created_by_agent_id: int | None
    created_by_agent_name: str
    status: ConversationSummaryStatus
    error_text: str | None
    created_at: str
    updated_at: str
    manual_append_markdown: str = ""


@dataclass(slots=True)
class ConversationContext:
    conversation_id: int
    key: str
    revision: int
    payload: dict[str, Any] = field(default_factory=dict)
    updated_by_message_id: int | None = None
    updated_by_tool_request_id: int | None = None


@dataclass(slots=True)
class Message:
    id: int
    conversation_id: int
    role: MessageRole
    content_markdown: str
    node_id: NodeId | None = None
    hidden: bool = False
    user_id: int | None = None
    identity_id: int | None = None
    identity: dict[str, Any] | None = None
    identity_display_name_snapshot: str = ""
    identity_public_id_snapshot: str = ""
    identity_kind_snapshot: str = ""
    identity_link_disclosed: bool = False
    agent_instance_id: int | None = None
    agent_name_snapshot: str | None = None
    content_structured_json: dict[str, Any] | None = field(default=None)
    status: MessageStatus = "complete"
    created_at: str = ""
    updated_at: str = ""


@dataclass(slots=True)
class Project:
    id: int
    name: str
    description: str
    default_model: str | None
    default_response_profile: str | None
    default_reasoning_effort: str | None
    instruction_text: str
    default_temperature: float | None
    inherit_by_default: bool
    archived: bool
    created_at: str
    updated_at: str
    created_by_user_id: int | None = None
    access_group_id: int | None = None
    instruction_mode: str = "inherit"


@dataclass(slots=True)
class TreeNode:
    id: NodeId
    project_id: int
    parent_id: NodeId | None
    node_type: NodeType
    title: str
    sort_order: int
    access_group_id: int | None = None
    stable_id: str = ""
    remote_alias: RemoteAlias | None = None
    local_alias: LocalAlias | None = None
    subscription: ConversationSubscription | None = None
    hidden: bool = False
    can_have_children: bool = True
    can_have_messages: bool = False
    is_conversation: bool = False
    metadata_json: dict[str, Any] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""


CATEGORY_SETTINGS_KEY = "category_settings"


@dataclass(slots=True)
class CategorySettings:
    description: str = ""
    default_model: str | None = None
    default_response_profile: str | None = None
    default_reasoning_effort: str | None = None
    instruction_text: str = ""
    instruction_mode: str = "inherit"
    default_temperature: float | None = None
    can_read_parent_memories: bool = True
    additional_metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_metadata_json(cls, metadata_json: dict[str, Any] | None) -> "CategorySettings":
        metadata = dict(metadata_json or {})
        raw_settings = metadata.pop(CATEGORY_SETTINGS_KEY, None)
        settings = raw_settings if isinstance(raw_settings, dict) else {}
        legacy_settings: dict[str, Any] = {}
        if not settings:
            for key in (
                "description",
                "default_model",
                "default_response_profile",
                "default_reasoning_effort",
                "instruction_text",
                "instruction_mode",
                "default_temperature",
            ):
                if key in metadata:
                    legacy_settings[key] = metadata.pop(key)

        description = _clean_optional_text(settings.get("description"))
        if description is None:
            description = _clean_optional_text(legacy_settings.get("description")) or ""

        default_temperature = _coerce_float(settings.get("default_temperature"))
        if default_temperature is None:
            default_temperature = _coerce_float(legacy_settings.get("default_temperature"))

        instruction_text = _clean_optional_text(settings.get("instruction_text") or legacy_settings.get("instruction_text")) or ""
        raw_instruction_mode = settings.get("instruction_mode") or legacy_settings.get("instruction_mode")
        if raw_instruction_mode is None:
            instruction_mode = "override" if instruction_text.strip() else "inherit"
        else:
            instruction_mode = _normalize_instruction_mode(raw_instruction_mode)

        return cls(
            description=description,
            default_model=_clean_optional_text(settings.get("default_model") or legacy_settings.get("default_model")),
            default_response_profile=_clean_optional_text(
                settings.get("default_response_profile") or legacy_settings.get("default_response_profile")
            ),
            default_reasoning_effort=_clean_optional_text(
                settings.get("default_reasoning_effort") or legacy_settings.get("default_reasoning_effort")
            ),
            instruction_text=instruction_text,
            instruction_mode=instruction_mode,
            default_temperature=default_temperature,
            can_read_parent_memories=_coerce_bool(settings.get("can_read_parent_memories"), default=True),
            additional_metadata=metadata,
        )

    def to_metadata_json(self) -> dict[str, Any]:
        metadata = dict(self.additional_metadata)
        metadata[CATEGORY_SETTINGS_KEY] = {
            "description": self.description.strip(),
            "default_model": _clean_optional_text(self.default_model),
            "default_response_profile": _clean_optional_text(self.default_response_profile),
            "default_reasoning_effort": _clean_optional_text(self.default_reasoning_effort),
            "instruction_text": self.instruction_text.strip(),
            "instruction_mode": _normalize_instruction_mode(self.instruction_mode),
            "default_temperature": self.default_temperature,
            "can_read_parent_memories": bool(self.can_read_parent_memories),
        }
        return metadata

    def has_overrides(self) -> bool:
        return any(
            [
                bool(self.default_model),
                bool(self.default_response_profile),
                bool(self.default_reasoning_effort),
                _normalize_instruction_mode(self.instruction_mode) != "inherit",
                self.default_temperature is not None,
            ]
        )


def _clean_optional_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _coerce_float(value: object) -> float | None:
    if value is None:
        return None


def _coerce_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_instruction_mode(value: object) -> str:
    normalized = str(value or "").strip().lower()
    if normalized == "overwrite":
        normalized = "override"
    return normalized if normalized in {"inherit", "override", "append"} else "inherit"


__all__ = [
    "Agent",
    "AgentConversationMembership",
    "AgentInstance",
    "AgentRegistration",
    "AgentResponseRequest",
    "AgentResponseRequestKind",
    "AgentResponseRequestStatus",
    "CATEGORY_SETTINGS_KEY",
    "CategorySettings",
    "Conversation",
    "ConversationContext",
    "ConversationSubscription",
    "ConversationSummary",
    "ConversationSummaryStatus",
    "ExecutorRegistration",
    "Identity",
    "IdentityKind",
    "IdentityLinkPolicy",
    "Message",
    "MessageRole",
    "MessageStatus",
    "NodeId",
    "NodeType",
    "LocalAlias",
    "Project",
    "RemoteAlias",
    "ToolRequest",
    "ToolRequestStatus",
    "TreeNode",
]
