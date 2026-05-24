from __future__ import annotations

from dataclasses import dataclass
from html import escape

from lib.workspace_defaults import PROFILE_TO_REASONING_EFFORT, ollama_model_supports_thinking
from llm_backends.routing_provider import split_model_reference
from backend.models.agent import Agent
from backend.models.agent_instance import AgentInstance
from backend.models.category_settings import CategorySettings
from backend.models.conversation import Conversation
from backend.models.conversation_summary import ConversationSummary
from backend.models.message import Message
from backend.models.project import Project
from backend.models.tree_node import TreeNode
from lib.workspace_protocol.entities import AgentResponseRequest, ConversationSubscription, RemoteAlias
from ui.services.message_payloads import build_message_payload as build_rendered_message_payload
from lib.workspace_protocol.contracts import (
    AgentAddressResult,
    AgentConsultResult,
    CategoryDropOptions,
    CategorySummary,
    ConversationSnapshot,
    EffectiveConversationConfig,
    MoveTarget,
    ProjectSummary,
    WorkspaceBrowseResult,
    WorkspaceSnapshot,
)

from lib.workspace_client.connection import JSONServerConnection
from .model_codec import (
    agent_address_result_from_dict,
    agent_from_dict,
    agent_instance_from_dict,
    category_settings_from_dict,
    category_summary_from_dict,
    conversation_from_dict,
    conversation_subscription_from_dict,
    conversation_summary_from_dict,
    conversation_snapshot_from_dict,
    effective_config_from_dict,
    message_from_dict,
    agent_response_request_from_dict,
    executor_registration_from_dict,
    move_targets_from_dict,
    project_from_dict,
    project_summary_from_dict,
    remote_alias_from_dict,
    tree_node_from_dict,
    workspace_browse_result_from_dict,
    workspace_snapshot_from_dict,
)


class RemoteBackendSettingsService:
    def __init__(self, connection: JSONServerConnection) -> None:
        self._connection = connection
        self._snapshot = self._connection.request("settings.get")
        self._connection.event_received.connect(self._on_event)

    def refresh(self) -> None:
        self._snapshot = self._connection.request("settings.get")

    def get_api_key(self) -> str:
        return str(self._snapshot.get("api_key") or "")

    def get_resolved_api_key(self) -> str:
        return str(self._snapshot.get("resolved_api_key") or "")

    def set_api_key(self, api_key: str) -> None:
        self._update(api_key=api_key)

    def get_admin_api_key(self) -> str:
        return str(self._snapshot.get("admin_api_key") or "")

    def get_resolved_admin_api_key(self) -> str:
        return str(self._snapshot.get("resolved_admin_api_key") or "")

    def set_admin_api_key(self, api_key: str) -> None:
        self._update(admin_api_key=api_key)

    def get_user_display_name(self) -> str:
        value = str(self._snapshot.get("user_display_name") or "").strip()
        return value or "User"

    def get_authenticated_user_id(self) -> int | None:
        value = self._snapshot.get("authenticated_user_id")
        if value is None:
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    def set_user_display_name(self, user_display_name: str) -> None:
        raise RuntimeError("Backend-managed identities cannot be renamed from the client.")

    def get_login_name(self) -> str:
        return str(self._snapshot.get("login_name") or "")

    def get_user_role(self) -> str:
        return str(self._snapshot.get("user_role") or "user")

    def can_manage_global_settings(self) -> bool:
        return bool(self._snapshot.get("can_manage_global_settings", False))

    def get_agent_instructions(self) -> str:
        return str(self._snapshot.get("agent_instructions") or "")

    def set_agent_instructions(self, agent_instructions: str) -> None:
        self._update(agent_instructions=agent_instructions)

    def get_default_model(self) -> str:
        return str(self._snapshot.get("default_model") or "")

    def set_default_model(self, model: str) -> None:
        self._update(default_model=model)

    def get_default_response_profile(self) -> str | None:
        value = str(self._snapshot.get("default_response_profile") or "").strip()
        return value or None

    def set_default_response_profile(self, response_profile: str | None) -> None:
        self._update(default_response_profile=response_profile)

    def get_default_reasoning_effort(self) -> str | None:
        value = str(self._snapshot.get("default_reasoning_effort") or "").strip()
        return value or None

    def set_default_reasoning_effort(self, reasoning_effort: str | None) -> None:
        self._update(default_reasoning_effort=reasoning_effort)

    def get_default_instruction_text(self) -> str:
        return str(self._snapshot.get("default_instruction_text") or "")

    def set_default_instruction_text(self, instruction_text: str) -> None:
        self._update(default_instruction_text=instruction_text)

    def get_default_temperature(self) -> float | None:
        value = self._snapshot.get("default_temperature")
        return float(value) if value is not None else None

    def set_default_temperature(self, temperature: float | None) -> None:
        self._update(default_temperature=temperature)

    def should_new_conversations_inherit_project_settings(self) -> bool:
        return bool(self._snapshot.get("new_conversation_inherits_project_settings", True))

    def set_new_conversations_inherit_project_settings(self, enabled: bool) -> None:
        self._update(new_conversation_inherits_project_settings=enabled)

    def should_auto_generate_titles(self) -> bool:
        return bool(self._snapshot.get("auto_generate_titles", True))

    def set_auto_generate_titles(self, enabled: bool) -> None:
        self._update(auto_generate_titles=enabled)

    def get_available_models(self) -> list[str]:
        models = self._snapshot.get("available_models")
        if not isinstance(models, list):
            return []
        ordered: list[str] = []
        for item in models:
            name = str(item).strip()
            if name and name not in ordered:
                ordered.append(name)
        return ordered

    def get_llm_provider(self) -> str:
        value = str(self._snapshot.get("llm_provider") or "").strip().lower()
        return value or "openai"

    def get_enabled_llm_providers(self) -> list[str]:
        providers = self._snapshot.get("enabled_llm_providers")
        if not isinstance(providers, list):
            default_provider = self.get_llm_provider()
            return [default_provider] if default_provider else []
        ordered: list[str] = []
        for item in providers:
            normalized = str(item or "").strip().lower()
            if normalized and normalized not in ordered:
                ordered.append(normalized)
        if not ordered:
            default_provider = self.get_llm_provider()
            if default_provider:
                ordered.append(default_provider)
        return ordered

    def get_provider_capabilities(self, provider_name: str | None = None) -> dict[str, object]:
        if provider_name:
            capabilities_by_name = self._snapshot.get("provider_capabilities_by_name")
            if isinstance(capabilities_by_name, dict):
                payload = capabilities_by_name.get(provider_name)
                if isinstance(payload, dict):
                    return dict(payload)
        payload = self._snapshot.get("provider_capabilities")
        return dict(payload) if isinstance(payload, dict) else {}

    def get_global_settings(self):
        class _BackendGlobalSettings:
            pass

        settings = _BackendGlobalSettings()
        for key, value in self._snapshot.items():
            setattr(settings, key, value)
        return settings

    def export_for_json(self) -> dict[str, object]:
        return dict(self._snapshot)

    def _update(self, **fields: object) -> None:
        self._snapshot = self._connection.request("settings.update", fields)

    def _on_event(self, event_name: str, data: object) -> None:
        if event_name != "settings.changed" or not isinstance(data, dict):
            return
        settings = data.get("settings")
        if isinstance(settings, dict):
            self._snapshot = dict(settings)


class RemoteWorkspaceService:
    def __init__(self, connection: JSONServerConnection) -> None:
        self._connection = connection

    def load_workspace(self) -> WorkspaceSnapshot:
        return workspace_snapshot_from_dict(self._connection.request("workspace.load"))

    def list_channels(self, path: str = "/") -> WorkspaceBrowseResult:
        payload = self._connection.request("workspace.list", {"path": path})
        return workspace_browse_result_from_dict(payload)

    def list_node_children(self, node_id: object) -> list[TreeNode]:
        payload = self._connection.request("workspace.list_node_children", {"node_id": node_id})
        return [tree_node_from_dict(item) for item in payload.get("tree_nodes", [])]

    def read_file(self, node_id: object, *, max_bytes: int = 65536) -> dict[str, object]:
        return self._connection.request("workspace.read_file", {"node_id": node_id, "max_bytes": max_bytes})

    def read_interface(self, node_id: object) -> dict[str, object]:
        return self._connection.request("workspace.read_interface", {"node_id": node_id})

    def read_interface_updates(
        self,
        node_id: object,
        *,
        since_state_token: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {"node_id": node_id}
        if since_state_token is not None:
            payload["since_state_token"] = since_state_token
        if timeout_seconds is not None:
            payload["timeout_seconds"] = timeout_seconds
        return self._connection.request("workspace.read_interface_updates", payload)

    def update_interface(
        self,
        node_id: object,
        *,
        changes: list[dict[str, object]],
        base_state_token: str | None = None,
        client_mutation_id: str | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {"node_id": node_id, "changes": [dict(item) for item in changes]}
        if base_state_token is not None:
            payload["base_state_token"] = base_state_token
        if client_mutation_id is not None:
            payload["client_mutation_id"] = client_mutation_id
        return self._connection.request("workspace.update_interface", payload)

    def invoke_interface_action(
        self,
        node_id: object,
        *,
        action_id: str,
        arguments_json: dict[str, object] | None = None,
        base_state_token: str | None = None,
    ) -> dict[str, object]:
        payload: dict[str, object] = {
            "node_id": node_id,
            "action_id": action_id,
            "arguments_json": dict(arguments_json or {}),
        }
        if base_state_token is not None:
            payload["base_state_token"] = base_state_token
        return self._connection.request("workspace.invoke_interface_action", payload)

    def get_state_token(self) -> str:
        payload = self._connection.request("workspace.get_state_token")
        return str(payload.get("token") or "")

    def resolve_remote_alias(self, node_id: object) -> RemoteAlias:
        payload = self._connection.request("workspace.resolve_remote_alias", {"node_id": node_id})
        remote_alias = remote_alias_from_dict(payload.get("remote_alias"))
        if remote_alias is None:
            raise LookupError(f"Node {node_id} is not a remote alias")
        return remote_alias

    def create_project(self, name: str, description: str, **kwargs: object) -> tuple[Project, TreeNode]:
        payload = self._connection.request(
            "workspace.create_project",
            {"name": name, "description": description, **kwargs},
        )
        return project_from_dict(dict(payload["project"])), tree_node_from_dict(dict(payload["root_node"]))

    def update_project_settings(self, project_id: int, **kwargs: object) -> tuple[Project, TreeNode]:
        payload = self._connection.request(
            "workspace.update_project_settings",
            {"project_id": project_id, **kwargs},
        )
        return project_from_dict(dict(payload["project"])), tree_node_from_dict(dict(payload["root_node"]))

    def create_category(self, selected_node_id: object, **kwargs: object) -> TreeNode:
        payload = self._connection.request(
            "workspace.create_category",
            {"selected_node_id": selected_node_id, **kwargs},
        )
        return tree_node_from_dict(dict(payload["node"]))

    def create_remote_alias(
        self,
        parent_node_id: object,
        *,
        title: str,
        host: str,
        port: int,
        remote_node_id: str = "/",
        label: str = "",
    ) -> TreeNode:
        payload = self._connection.request(
            "workspace.create_remote_alias",
            {
                "parent_node_id": parent_node_id,
                "title": title,
                "host": host,
                "port": port,
                "remote_node_id": remote_node_id,
                "label": label,
            },
        )
        return tree_node_from_dict(dict(payload["node"]))

    def create_local_alias(self, parent_node_id: object, target_node_id: object, *, title: str | None = None) -> TreeNode:
        payload = self._connection.request(
            "workspace.create_local_alias",
            {"parent_node_id": parent_node_id, "target_node_id": target_node_id, "title": title},
        )
        return tree_node_from_dict(dict(payload["node"]))

    def update_category_settings(self, node_id: object, **kwargs: object) -> TreeNode:
        payload = self._connection.request(
            "workspace.update_category_settings",
            {"node_id": node_id, **kwargs},
        )
        return tree_node_from_dict(dict(payload["node"]))

    def set_node_hidden(self, node_id: object, hidden: bool) -> TreeNode:
        payload = self._connection.request(
            "workspace.set_node_hidden",
            {"node_id": node_id, "hidden": bool(hidden)},
        )
        return tree_node_from_dict(dict(payload["node"]))

    def create_conversation_with_project_defaults(self, selected_node_id: object, *, title: str = "New Chat") -> tuple[TreeNode, Conversation]:
        payload = self._connection.request(
            "workspace.create_conversation",
            {"selected_node_id": selected_node_id, "title": title},
        )
        return tree_node_from_dict(dict(payload["tree_node"])), conversation_from_dict(dict(payload["conversation"]))

    def move_node(self, node_id: object, new_parent_id: object) -> TreeNode:
        payload = self._connection.request(
            "workspace.move_node",
            {"node_id": node_id, "new_parent_id": new_parent_id},
        )
        return tree_node_from_dict(dict(payload["node"]))

    def list_move_targets(self, node_id: object) -> list[MoveTarget]:
        payload = self._connection.request("workspace.list_move_targets", {"node_id": node_id})
        return move_targets_from_dict(list(payload.get("targets", [])))

    def get_category_drop_options(self, node_id: object, target_parent_id: object) -> CategoryDropOptions:
        payload = self._connection.request(
            "workspace.get_category_drop_options",
            {"node_id": node_id, "target_parent_id": target_parent_id},
        )
        data = dict(payload.get("options") or {})
        return CategoryDropOptions(
            source_node_id=data.get("source_node_id") or node_id,
            target_parent_id=data.get("target_parent_id") or target_parent_id,
            can_move=bool(data.get("can_move", False)),
            can_alias=bool(data.get("can_alias", False)),
        )

    def delete_or_archive_node(self, node_id: object) -> None:
        self._connection.request("workspace.delete_node", {"node_id": node_id})

    def get_node(self, node_id: object) -> TreeNode | None:
        try:
            return tree_node_from_dict(self._connection.request("workspace.get_node", {"node_id": node_id}))
        except Exception:
            return None

    def get_node_path(self, node_id: object) -> list[TreeNode]:
        payload = self._connection.request("workspace.get_node_path", {"node_id": node_id})
        return [tree_node_from_dict(item) for item in payload.get("path", [])]

    def get_project(self, project_id: int) -> Project | None:
        try:
            return project_from_dict(self._connection.request("workspace.get_project", {"project_id": project_id}))
        except Exception:
            return None

    def get_project_summary(self, project_id: int) -> ProjectSummary:
        return project_summary_from_dict(self._connection.request("workspace.get_project_summary", {"project_id": project_id}))

    def get_category_settings(self, node_id: object) -> CategorySettings:
        return category_settings_from_dict(self._connection.request("workspace.get_category_settings", {"node_id": node_id}))

    def get_category_summary(self, node_id: object) -> CategorySummary:
        return category_summary_from_dict(self._connection.request("workspace.get_category_summary", {"node_id": node_id}))

    def get_conversation_for_node(self, node_id: object) -> Conversation | None:
        try:
            return conversation_from_dict(self._connection.request("workspace.get_conversation_for_node", {"node_id": node_id}))
        except Exception:
            return None

    def list_global_executors(self) -> list[object]:
        payload = self._connection.request("executor.list_global")
        return [executor_registration_from_dict(item) for item in payload.get("executors", [])]


class RemoteAgentService:
    def __init__(self, connection: JSONServerConnection) -> None:
        self._connection = connection

    def list_agents(self, *, include_archived: bool = False) -> list[Agent]:
        payload = self._connection.request("agents.list", {"include_archived": include_archived})
        return [agent_from_dict(item) for item in payload.get("agents", [])]

    def get_agent(self, agent_id: int) -> Agent | None:
        try:
            payload = self._connection.request("agents.get", {"agent_id": agent_id})
        except Exception:
            return None
        return agent_from_dict(dict(payload["agent"]))

    def create_agent(self, **kwargs: object) -> Agent:
        payload = self._connection.request("agents.create", kwargs)
        return agent_from_dict(dict(payload["agent"]))

    def update_agent(self, agent_id: int, **kwargs: object) -> Agent:
        payload = self._connection.request("agents.update", {"agent_id": agent_id, **kwargs})
        return agent_from_dict(dict(payload["agent"]))

    def archive_agent(self, agent_id: int, *, archived: bool = True) -> Agent:
        payload = self._connection.request("agents.archive", {"agent_id": agent_id, "archived": archived})
        return agent_from_dict(dict(payload["agent"]))

    def consult(
        self,
        *,
        conversation_id: int,
        target_agent_id: int,
        task_text: str,
        caller_agent_instance_id: int | None = None,
        context_mode: str = "isolated",
    ) -> AgentConsultResult:
        payload = self._connection.request(
            "agents.consult",
            {
                "conversation_id": conversation_id,
                "target_agent_id": target_agent_id,
                "task_text": task_text,
                "caller_agent_instance_id": caller_agent_instance_id,
                "context_mode": context_mode,
            },
        )
        return AgentConsultResult(**dict(payload["consultation"]))

    def address(
        self,
        *,
        source_conversation_id: int,
        target_agent_ref: str,
        task_text: str,
        target_conversation_id: int | None = None,
        target_conversation_ref: str | None = None,
        caller_agent_instance_id: int | None = None,
    ) -> AgentAddressResult:
        payload = self._connection.request(
            "agents.address",
            {
                "source_conversation_id": source_conversation_id,
                "target_conversation_id": target_conversation_id,
                "target_conversation_ref": target_conversation_ref,
                "target_agent_ref": target_agent_ref,
                "task_text": task_text,
                "caller_agent_instance_id": caller_agent_instance_id,
            },
        )
        return agent_address_result_from_dict(dict(payload["delivery"]))


@dataclass(slots=True)
class RemotePreparedChatSession:
    conversation_id: int
    stream_id: str
    user_message: Message
    assistant_message: Message
    effective_config: EffectiveConversationConfig


@dataclass(slots=True)
class RemotePreparedAgentResponse:
    conversation_id: int
    stream_id: str
    assistant_message: Message
    effective_config: EffectiveConversationConfig


@dataclass(slots=True)
class RemoteCommandResult:
    command: str
    message: str
    payload: dict[str, object]


class RemoteChatSessionService:
    def __init__(self, connection: JSONServerConnection) -> None:
        self._connection = connection

    def append_message(self, conversation_id: int, text: str) -> Message | RemoteCommandResult:
        payload = self._connection.request("chat.append_message", {"conversation_id": conversation_id, "text": text})
        command = _remote_command_result(payload)
        if command is not None:
            return command
        return message_from_dict(dict(payload["user_message"]))

    def send_message(self, conversation_id: int, text: str) -> RemotePreparedChatSession | Message | RemoteCommandResult:
        payload = self._connection.request("chat.send", {"conversation_id": conversation_id, "text": text})
        command = _remote_command_result(payload)
        if command is not None:
            return command
        if "stream_id" not in payload:
            return message_from_dict(dict(payload["user_message"]))
        return RemotePreparedChatSession(
            conversation_id=int(payload["conversation_id"]),
            stream_id=str(payload["stream_id"]),
            user_message=message_from_dict(dict(payload["user_message"])),
            assistant_message=message_from_dict(dict(payload["assistant_message"])),
            effective_config=effective_config_from_dict(dict(payload["effective_config"])),
        )

    def respond_as_agent(self, conversation_id: int, *, agent_id: int) -> RemotePreparedAgentResponse:
        payload = self._connection.request(
            "chat.respond_as_agent",
            {"conversation_id": conversation_id, "agent_id": agent_id},
        )
        return RemotePreparedAgentResponse(
            conversation_id=int(payload["conversation_id"]),
            stream_id=str(payload["stream_id"]),
            assistant_message=message_from_dict(dict(payload["assistant_message"])),
            effective_config=effective_config_from_dict(dict(payload["effective_config"])),
        )

    def summarize_agent(self, conversation_id: int, *, agent_id: int) -> RemotePreparedAgentResponse:
        payload = self._connection.request(
            "chat.summarize_agent",
            {"conversation_id": conversation_id, "agent_id": agent_id},
        )
        return RemotePreparedAgentResponse(
            conversation_id=int(payload["conversation_id"]),
            stream_id=str(payload["stream_id"]),
            assistant_message=message_from_dict(dict(payload["assistant_message"])),
            effective_config=effective_config_from_dict(dict(payload["effective_config"])),
        )

    def generate_summary(self, conversation_id: int, *, agent_id: int | None = None) -> dict[str, object]:
        payload: dict[str, object] = {"conversation_id": conversation_id}
        if agent_id is not None:
            payload["agent_id"] = agent_id
        return dict(self._connection.request("chat.generate_summary", payload))

    def clear_history(self, conversation_id: int) -> dict[str, object]:
        return dict(
            self._connection.request(
                "chat.clear_history",
                {"conversation_id": conversation_id},
            )
        )

    def update_conversation_summary_append(
        self,
        conversation_id: int,
        *,
        summary_id: int,
        manual_append_markdown: str,
    ) -> ConversationSummary:
        payload = self._connection.request(
            "chat.update_summary_append",
            {
                "conversation_id": conversation_id,
                "summary_id": summary_id,
                "manual_append_markdown": manual_append_markdown,
            },
        )
        return conversation_summary_from_dict(dict(payload["summary"]))

    def update_conversation_summary(
        self,
        conversation_id: int,
        *,
        summary_id: int,
        summary_markdown: str,
        manual_append_markdown: str,
    ) -> ConversationSummary:
        payload = self._connection.request(
            "chat.update_summary",
            {
                "conversation_id": conversation_id,
                "summary_id": summary_id,
                "summary_markdown": summary_markdown,
                "manual_append_markdown": manual_append_markdown,
            },
        )
        return conversation_summary_from_dict(dict(payload["summary"]))

    def stop_stream(self, *, stream_id: str | None = None, conversation_id: int | None = None) -> list[str]:
        payload = self._connection.request(
            "chat.stop",
            {"stream_id": stream_id, "conversation_id": conversation_id},
        )
        return [str(item) for item in payload.get("stopped_stream_ids", [])]


def _remote_command_result(payload: dict[str, object]) -> RemoteCommandResult | None:
    command = str(payload.get("command") or "").strip()
    if not command:
        return None
    return RemoteCommandResult(
        command=command,
        message=str(payload.get("message") or "Command completed."),
        payload=dict(payload),
    )


class RemoteConversationService:
    def __init__(self, connection: JSONServerConnection, settings_service) -> None:
        self._connection = connection
        self._settings_service = settings_service

    def get_conversation(self, conversation_id: int) -> Conversation | None:
        try:
            return conversation_from_dict(self._connection.request("conversation.get", {"conversation_id": conversation_id}))
        except Exception:
            return None

    def get_snapshot(self, conversation_id: int) -> ConversationSnapshot:
        return conversation_snapshot_from_dict(self._connection.request("conversation.get_snapshot", {"conversation_id": conversation_id}))

    def get_state_token(self, conversation_id: int) -> str:
        payload = self._connection.request("conversation.get_state_token", {"conversation_id": conversation_id})
        return str(payload.get("token") or "")

    def set_subscription(self, conversation_id: int, *, subscribed: bool) -> ConversationSubscription | None:
        payload = self._connection.request(
            "conversation.subscription.set",
            {"conversation_id": conversation_id, "subscribed": subscribed},
        )
        return conversation_subscription_from_dict(payload.get("subscription"))

    def mark_subscription_read(self, conversation_id: int) -> ConversationSubscription | None:
        payload = self._connection.request(
            "conversation.subscription.mark_read",
            {"conversation_id": conversation_id},
        )
        return conversation_subscription_from_dict(payload.get("subscription"))

    def get_effective_conversation_config(self, conversation_id: int, **_: object) -> EffectiveConversationConfig:
        return self.get_snapshot(conversation_id).effective_config

    def get_inherited_defaults_config(self, conversation_id: int, **kwargs: object) -> EffectiveConversationConfig:
        snapshot = kwargs.get("snapshot")
        if isinstance(snapshot, ConversationSnapshot):
            data = snapshot
        else:
            data = self.get_snapshot(conversation_id)
        conversation = data.conversation
        project = data.project
        path = data.path
        global_settings = self._settings_service.get_global_settings()

        model = project.default_model or global_settings.default_model
        response_profile = project.default_response_profile or global_settings.default_response_profile
        explicit_reasoning_effort = project.default_reasoning_effort or global_settings.default_reasoning_effort
        instruction_text = self._merge_instruction_text(
            global_settings.default_instruction_text,
            project.instruction_text,
            project.instruction_mode,
        )
        temperature = project.default_temperature if project.default_temperature is not None else global_settings.default_temperature

        applied_category_titles: list[str] = []
        for node in path[1:-1]:
            if node.node_type != "category":
                continue
            settings = CategorySettings.from_metadata_json(node.metadata_json)
            applied = False
            if settings.default_model:
                model = settings.default_model
                applied = True
            if settings.default_response_profile:
                response_profile = settings.default_response_profile
                applied = True
            if settings.default_reasoning_effort:
                explicit_reasoning_effort = settings.default_reasoning_effort
                applied = True
            if settings.default_temperature is not None:
                temperature = settings.default_temperature
                applied = True
            if settings.instruction_mode != "inherit":
                instruction_text = self._merge_instruction_text(instruction_text, settings.instruction_text, settings.instruction_mode)
                applied = True
            if applied:
                applied_category_titles.append(node.title)

        reasoning_supported = self.model_supports_reasoning_effort(model)
        resolved_reasoning_effort = explicit_reasoning_effort or self.profile_to_reasoning_effort(response_profile)
        reasoning_requested = bool(explicit_reasoning_effort or response_profile)
        if not reasoning_supported:
            resolved_reasoning_effort = None
        return EffectiveConversationConfig(
            model=model,
            response_profile=response_profile,
            reasoning_effort=resolved_reasoning_effort,
            reasoning_requested=reasoning_requested,
            instruction_text=instruction_text,
            temperature=temperature,
            inherits_project_defaults=conversation.inherits_project_defaults,
            allow_remote_file_tools=conversation.allow_remote_file_tools,
            source_label="Project defaults" if not applied_category_titles else "Project + category defaults",
            reasoning_supported=reasoning_supported,
            applied_category_titles=tuple(applied_category_titles),
        )

    def list_messages(self, conversation_id: int) -> list[Message]:
        return self.get_snapshot(conversation_id).messages

    def build_message_payload(self, message: Message) -> dict[str, object]:
        return build_rendered_message_payload(message)

    def build_transcript_payload(self, conversation_id: int) -> list[dict[str, object]]:
        return [self.build_message_payload(message) for message in self.list_messages(conversation_id)]

    @staticmethod
    def latest_iteration_tool_message_ids(messages: list[Message]) -> set[int]:
        latest_response_id: int | None = None
        latest_response_request_id = ""
        for message in reversed(messages):
            role = str(message.role or "").strip()
            if role in {"assistant", "agent"}:
                latest_response_id = int(message.id)
                structured = dict(message.content_structured_json or {})
                latest_response_request_id = str(structured.get("response_request_id") or "").strip()
                break
        if latest_response_id is None:
            return set()

        visible_ids: set[int] = set()
        for message in messages:
            if str(message.role or "").strip() != "tool":
                continue
            structured = dict(message.content_structured_json or {})
            assistant_message_id = RemoteConversationService._safe_int(structured.get("assistant_message_id"))
            response_request_id = str(structured.get("response_request_id") or "").strip()
            if (
                assistant_message_id == latest_response_id
                or bool(latest_response_request_id and response_request_id == latest_response_request_id)
                or int(message.id) > latest_response_id
            ):
                visible_ids.add(int(message.id))
        return visible_ids

    @classmethod
    def has_other_human_participants(
        cls,
        messages: list[Message],
        *,
        current_user_id: int | None,
        current_user_display_name: str = "",
    ) -> bool:
        normalized_current_name = current_user_display_name.strip().casefold()
        for message in messages:
            participant_kind, participant_name = cls._participant_identity(message)
            if participant_kind != "human":
                continue
            if message.user_id is not None:
                if current_user_id is not None and message.user_id == current_user_id:
                    continue
                return True
            normalized_participant_name = participant_name.strip().casefold()
            if normalized_current_name and normalized_participant_name and normalized_participant_name != normalized_current_name:
                return True
        return False

    def update_conversation_settings(self, conversation_id: int, **kwargs: object) -> Conversation:
        payload = self._connection.request(
            "conversation.update_settings",
            {"conversation_id": conversation_id, **kwargs},
        )
        return conversation_from_dict(dict(payload["conversation"]))

    def update_summary_settings(
        self,
        conversation_id: int,
        *,
        auto_compress_enabled: bool,
        auto_compress_threshold_chars: int,
        summary_agent_id: int | None,
    ) -> Conversation:
        payload = self._connection.request(
            "conversation.update_summary_settings",
            {
                "conversation_id": conversation_id,
                "auto_compress_enabled": auto_compress_enabled,
                "auto_compress_threshold_chars": auto_compress_threshold_chars,
                "summary_agent_id": summary_agent_id,
            },
        )
        return conversation_from_dict(dict(payload["conversation"]))

    def set_agent_roster(self, conversation_id: int, *, agent_ids: list[int], active_agent_id: int) -> list[AgentInstance]:
        payload = self._connection.request(
            "conversation.set_agent_roster",
            {"conversation_id": conversation_id, "agent_ids": list(agent_ids), "active_agent_id": active_agent_id},
        )
        return [agent_instance_from_dict(item) for item in payload.get("agent_instances", [])]

    def set_disabled_executors(self, conversation_id: int, *, disabled_executor_keys: list[str]) -> Conversation:
        payload = self._connection.request(
            "conversation.set_disabled_executors",
            {
                "conversation_id": conversation_id,
                "disabled_executor_keys": list(disabled_executor_keys),
            },
        )
        return conversation_from_dict(dict(payload["conversation"]))

    def set_disabled_global_executors(self, conversation_id: int, *, disabled_executor_keys: list[str]) -> Conversation:
        return self.set_disabled_executors(
            conversation_id,
            disabled_executor_keys=disabled_executor_keys,
        )

    def accept_agent_response_request(self, response_request_id: str) -> AgentResponseRequest:
        payload = self._connection.request(
            "agent.response_request.accept",
            {"response_request_id": response_request_id},
        )
        return agent_response_request_from_dict(dict(payload["response_request"]))

    def create_agent_response_request(
        self,
        conversation_id: int,
        *,
        target_user_id: int | None = None,
        target_login_name: str = "",
        reason: str = "",
        host_payload: dict[str, object] | None = None,
        cause_request_id: str | None = None,
        cause_message_id: int | None = None,
    ) -> AgentResponseRequest:
        params: dict[str, object] = {
            "conversation_id": int(conversation_id),
            "reason": reason,
        }
        if target_user_id is not None:
            params["target_user_id"] = int(target_user_id)
        if target_login_name:
            params["target_login_name"] = target_login_name
        if host_payload:
            params["host_payload"] = dict(host_payload)
        if cause_request_id:
            params["cause_request_id"] = cause_request_id
        if cause_message_id is not None:
            params["cause_message_id"] = int(cause_message_id)
        payload = self._connection.request("agent.response_request.create", params)
        return agent_response_request_from_dict(dict(payload["response_request"]))

    def decline_agent_response_request(self, response_request_id: str) -> AgentResponseRequest:
        payload = self._connection.request(
            "agent.response_request.decline",
            {"response_request_id": response_request_id},
        )
        return agent_response_request_from_dict(dict(payload["response_request"]))

    def set_agent_speaking_permission(
        self,
        conversation_id: int,
        *,
        target_user_id: int,
        can_speak: bool,
        squelch: float = 0.5,
    ) -> dict[str, object]:
        return dict(
            self._connection.request(
                "agent.speaking_permission.set",
                {
                    "conversation_id": conversation_id,
                    "target_user_id": target_user_id,
                    "can_speak": can_speak,
                    "squelch": squelch,
                },
            )
        )

    def set_agent_conversation_membership(
        self,
        conversation_id: int,
        *,
        target_user_id: int,
        can_hear: bool = True,
        can_speak: bool = False,
        squelch: float = 0.5,
        room_instructions: str = "",
        source: str = "manual",
    ) -> dict[str, object]:
        return dict(
            self._connection.request(
                "agent.conversation_membership.set",
                {
                    "conversation_id": conversation_id,
                    "target_user_id": target_user_id,
                    "can_hear": can_hear,
                    "can_speak": can_speak,
                    "squelch": squelch,
                    "room_instructions": room_instructions,
                    "source": source,
                },
            )
        )

    def auto_title_from_first_user_message(self, conversation_id: int, user_text: str) -> Conversation:
        snapshot = self.get_snapshot(conversation_id)
        if not self._settings_service.should_auto_generate_titles():
            return snapshot.conversation
        normalized = self._suggest_title(user_text)
        if not normalized:
            return snapshot.conversation
        if snapshot.conversation.title and snapshot.conversation.title not in {"New Conversation", "New Chat"}:
            return snapshot.conversation
        return self.update_conversation_settings(
            conversation_id,
            title=normalized,
        )

    def export_transcript_markdown(self, conversation_id: int) -> str:
        payload = self._connection.request("conversation.export_markdown", {"conversation_id": conversation_id})
        return str(payload.get("markdown") or "")

    def upload_file(
        self,
        conversation_id: int,
        *,
        path: str | None = None,
        filename: str | None = None,
        content: str,
        encoding: str = "base64",
    ) -> dict[str, object]:
        return dict(
            self._connection.request(
                "conversation.upload_file",
                {
                    "conversation_id": conversation_id,
                    "path": path,
                    "filename": filename,
                    "content": content,
                    "encoding": encoding,
                },
            )
        )

    def get_breadcrumb_text(self, conversation_id: int) -> str:
        snapshot = self.get_snapshot(conversation_id)
        return " / ".join(node.title for node in snapshot.path)

    def get_instruction_preview(self, text: str, *, limit: int = 180) -> str:
        normalized = " ".join(text.strip().split())
        if not normalized:
            return "No instructions configured"
        if len(normalized) <= limit:
            return normalized
        return normalized[: limit - 3].rstrip() + "..."

    def format_effective_config_html(self, conversation_id: int) -> str:
        snapshot = self.get_snapshot(conversation_id)
        effective = snapshot.effective_config
        executor_tools = self._connected_executor_tools(snapshot.executors)
        executor_line = ""
        if executor_tools:
            executor_line = (
                f"<p><strong>Connected executor tools:</strong> "
                f"{escape(', '.join(executor_tools))}</p>"
            )
        return (
            "<div style='font-family:sans-serif;'>"
            f"<p><strong>Active agent:</strong> {escape(effective.active_agent_name or 'None')}</p>"
            f"{executor_line}"
            "</div>"
        )

    def get_profile_label(self, response_profile: str | None) -> str:
        return response_profile.title() if response_profile else "Default"

    def get_reasoning_label(self, effective_config: EffectiveConversationConfig) -> str:
        if effective_config.reasoning_effort:
            return effective_config.reasoning_effort
        if effective_config.reasoning_requested and not effective_config.reasoning_supported:
            return "not supported"
        return "model default"

    @staticmethod
    def _connected_executor_tools(executors: list[object]) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()
        for executor in executors:
            if not bool(getattr(executor, "enabled_for_conversation", True)):
                continue
            supported_tools = getattr(executor, "supported_tools", [])
            if not isinstance(supported_tools, list):
                continue
            for item in supported_tools:
                tool_name = str(item or "").strip()
                if not tool_name or tool_name in seen:
                    continue
                if tool_name == "shell.exec":
                    continue
                seen.add(tool_name)
                ordered.append(tool_name)
        return ordered

    @staticmethod
    def profile_to_reasoning_effort(response_profile: str | None) -> str | None:
        if response_profile is None:
            return None
        return PROFILE_TO_REASONING_EFFORT.get(response_profile.strip().lower())

    def model_supports_reasoning_effort(self, model: str) -> bool:
        requested_provider_name, normalized_model = split_model_reference(model)
        getter = getattr(self._settings_service, "get_llm_provider", None)
        provider_name = requested_provider_name or (getter() if callable(getter) else "openai")
        if provider_name == "ollama":
            return ollama_model_supports_thinking(normalized_model or model)
        if provider_name != "openai":
            capability_getter = getattr(self._settings_service, "get_provider_capabilities", None)
            if callable(capability_getter):
                capabilities = capability_getter(provider_name)
                return bool(capabilities.get("supports_reasoning_effort", False))
            return False
        normalized = (normalized_model or model).strip().lower()
        return normalized.startswith("gpt-5") or normalized.startswith("o")

    @staticmethod
    def _merge_instruction_text(base_text: str, extra_text: str, mode: str) -> str:
        normalized_mode = mode.strip().lower()
        if normalized_mode == "overwrite":
            normalized_mode = "override"
        if normalized_mode == "inherit":
            return base_text.strip()
        extra = extra_text.strip()
        if normalized_mode == "append":
            base = base_text.strip()
            if not extra:
                return base
            if base == extra:
                return base
            if not base:
                return extra
            return f"{base}\n\n{extra}"
        return extra

    @staticmethod
    def _suggest_title(user_text: str) -> str:
        stripped = " ".join(user_text.strip().split())
        if not stripped:
            return ""
        title = stripped[:72].strip()
        if len(stripped) > 72:
            title = title.rstrip(".,:;!?") + "..."
        return title

    @staticmethod
    def _safe_int(value: object) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _participant_identity(message: Message) -> tuple[str, str]:
        structured = dict(message.content_structured_json or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        participant_name = str(structured.get("participant_name") or "").strip()
        if participant_kind == "human":
            return "human", participant_name or "User"
        if participant_kind == "agent":
            return "agent", participant_name or (message.agent_name_snapshot or "Assistant")
        if message.role == "agent":
            return "agent", participant_name or (message.agent_name_snapshot or "Agent")
        if message.role == "assistant":
            return "agent", message.agent_name_snapshot or "Assistant"
        if message.role == "user":
            return "human", "User"
        return "", participant_name
