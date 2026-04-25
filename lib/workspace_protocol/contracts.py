from __future__ import annotations

from dataclasses import dataclass, field

from .entities import (
    Agent,
    AgentInstance,
    AgentRegistration,
    AgentResponseRequest,
    CategorySettings,
    Conversation,
    ConversationSummary,
    ExecutorRegistration,
    LocalAlias,
    Message,
    NodeId,
    Project,
    RemoteAlias,
    TreeNode,
)


@dataclass(slots=True)
class BackendGlobalSettings:
    api_key: str
    resolved_api_key: str
    admin_api_key: str
    resolved_admin_api_key: str
    authenticated_user_id: int | None
    login_name: str
    user_display_name: str
    user_role: str
    can_manage_global_settings: bool
    agent_instructions: str
    default_model: str
    default_response_profile: str | None
    default_reasoning_effort: str | None
    default_instruction_text: str
    default_temperature: float | None
    new_conversation_inherits_project_settings: bool
    auto_generate_titles: bool


@dataclass(slots=True)
class EffectiveConversationConfig:
    model: str
    response_profile: str | None
    reasoning_effort: str | None
    reasoning_requested: bool
    instruction_text: str
    temperature: float | None
    inherits_project_defaults: bool
    allow_remote_file_tools: bool
    source_label: str
    reasoning_supported: bool
    applied_category_titles: tuple[str, ...]
    active_agent_id: int | None = None
    active_agent_name: str = ""
    active_agent_instance_id: int | None = None
    context_window: int | None = None


@dataclass(slots=True)
class AgentTokenUsageSummary:
    agent_id: int
    agent_instance_id: int
    agent_name: str
    is_active: bool
    input_tokens_used: int = 0
    output_tokens_used: int = 0
    total_tokens_used: int = 0
    estimated_context_tokens: int = 0
    estimated_instruction_tokens: int = 0
    estimated_message_tokens: int = 0


@dataclass(slots=True)
class ConversationTokenUsageSummary:
    active_agent_instance_id: int | None = None
    input_tokens_used: int = 0
    output_tokens_used: int = 0
    total_tokens_used: int = 0
    estimated_context_tokens: int = 0
    estimated_instruction_tokens: int = 0
    estimated_message_tokens: int = 0
    estimation_method: str = "heuristic_chars_div_4"
    per_agent: list[AgentTokenUsageSummary] = field(default_factory=list)


@dataclass(slots=True)
class ConversationSnapshot:
    conversation: Conversation
    project: Project
    tree_node: TreeNode
    path: list[TreeNode]
    messages: list[Message]
    effective_config: EffectiveConversationConfig
    summary: ConversationSummary | None = None
    token_usage: ConversationTokenUsageSummary = field(default_factory=ConversationTokenUsageSummary)
    agents: list[Agent] = field(default_factory=list)
    agent_instances: list[AgentInstance] = field(default_factory=list)
    agent_registrations: list[AgentRegistration] = field(default_factory=list)
    agent_response_requests: list[AgentResponseRequest] = field(default_factory=list)
    executors: list[ExecutorRegistration] = field(default_factory=list)
    can_moderate: bool = False
    state_token: str = ""
    global_state_token: str = ""


@dataclass(slots=True)
class WorkspaceSnapshot:
    projects: list[Project]
    tree_nodes: list[TreeNode]
    conversations_by_tree_node: dict[NodeId, Conversation]


@dataclass(slots=True)
class ProjectSummary:
    project: Project
    root_node: TreeNode
    category_count: int
    conversation_count: int
    instruction_preview: str


@dataclass(slots=True)
class CategorySummary:
    node: TreeNode
    settings: CategorySettings
    child_category_count: int
    child_conversation_count: int
    instruction_preview: str


@dataclass(slots=True)
class MoveTarget:
    node_id: NodeId
    node_type: str
    path_label: str


@dataclass(slots=True)
class WorkspaceBrowseEntry:
    node_id: NodeId
    project_id: int
    node_type: str
    title: str
    path: str
    is_container: bool
    child_count: int = 0
    conversation_id: int | None = None
    remote_alias: RemoteAlias | None = None
    local_alias: LocalAlias | None = None
    metadata_json: dict[str, object] = field(default_factory=dict)


@dataclass(slots=True)
class CategoryDropOptions:
    source_node_id: NodeId
    target_parent_id: NodeId
    can_move: bool
    can_alias: bool


@dataclass(slots=True)
class WorkspaceBrowseResult:
    requested_path: str
    resolved_path: str
    current_node_id: NodeId | None
    current_node_type: str
    entries: list[WorkspaceBrowseEntry] = field(default_factory=list)


@dataclass(slots=True)
class AgentConsultResult:
    conversation_id: int
    caller_agent_id: int
    caller_agent_instance_id: int
    caller_agent_name: str
    target_agent_id: int
    target_agent_name: str
    context_mode: str
    model: str
    text: str
    response_id: str | None = None
    usage: dict[str, int] | None = None
    status: str = "completed"


@dataclass(slots=True)
class AgentAddressResult:
    source_conversation_id: int
    source_path_label: str
    caller_agent_id: int
    caller_agent_instance_id: int
    caller_agent_name: str
    target_conversation_id: int
    target_conversation_title: str
    target_path_label: str
    target_agent_id: int
    target_agent_instance_id: int
    target_agent_name: str
    target_agent_is_active: bool
    message_id: int
    text: str
    status: str = "delivered"


__all__ = [
    "AgentAddressResult",
    "AgentConsultResult",
    "AgentRegistration",
    "AgentResponseRequest",
    "AgentTokenUsageSummary",
    "BackendGlobalSettings",
    "CategorySummary",
    "CategoryDropOptions",
    "ConversationSnapshot",
    "ConversationSummary",
    "ConversationTokenUsageSummary",
    "EffectiveConversationConfig",
    "MoveTarget",
    "ProjectSummary",
    "WorkspaceBrowseEntry",
    "WorkspaceBrowseResult",
    "WorkspaceSnapshot",
]
