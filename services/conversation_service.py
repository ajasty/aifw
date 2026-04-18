from __future__ import annotations

from html import escape
from typing import Any

try:
    import tiktoken
except Exception:  # pragma: no cover - optional dependency
    tiktoken = None

from app.config import PROFILE_TO_REASONING_EFFORT, ollama_model_supports_thinking
from data.repositories.agent_instance_repository import AgentInstanceRepository
from data.repositories.agent_repository import AgentRepository
from data.repositories.conversation_summary_repository import ConversationSummaryRepository
from data.repositories.conversation_repository import ConversationRepository
from data.repositories.message_repository import MessageRepository
from data.repositories.project_repository import ProjectRepository
from data.repositories.tree_repository import TreeRepository
from llm_backends.base import LLMProvider
from llm_backends.routing_provider import resolve_provider_for_model, split_model_reference
from models.agent import Agent
from models.agent_instance import AgentInstance
from models.category_settings import CategorySettings
from models.conversation import Conversation
from models.message import Message
from models.project import Project
from models.tool_request import ExecutorRegistration
from models.tree_node import TreeNode
from render.markdown import render_markdown
from render.tool_message import tool_message_markdown
from services.settings_service import SettingsService
from workspace_protocol.contracts import (
    AgentTokenUsageSummary,
    ConversationSnapshot,
    ConversationTokenUsageSummary,
    EffectiveConversationConfig,
)


class ConversationService:
    def __init__(
        self,
        agent_repository: AgentRepository,
        agent_instance_repository: AgentInstanceRepository,
        conversation_repository: ConversationRepository,
        conversation_summary_repository: ConversationSummaryRepository,
        message_repository: MessageRepository,
        tree_repository: TreeRepository,
        project_repository: ProjectRepository,
        settings_service: SettingsService,
        llm_provider: LLMProvider,
    ) -> None:
        self._agent_repository = agent_repository
        self._agent_instance_repository = agent_instance_repository
        self._conversation_repository = conversation_repository
        self._conversation_summary_repository = conversation_summary_repository
        self._message_repository = message_repository
        self._tree_repository = tree_repository
        self._project_repository = project_repository
        self._settings_service = settings_service
        self._llm_provider = llm_provider

    def get_conversation(self, conversation_id: int) -> Conversation | None:
        return self._conversation_repository.get(conversation_id)

    def get_snapshot(self, conversation_id: int) -> ConversationSnapshot:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        project = self._project_repository.get(conversation.project_id)
        tree_node = self._tree_repository.get(conversation.tree_node_id)
        if project is None or tree_node is None:
            raise LookupError(f"Conversation {conversation_id} is missing project or tree node state")
        path = self._build_path(tree_node.id)
        messages = self._message_repository.list_by_conversation(conversation_id)
        summary = self._conversation_summary_repository.get_latest(conversation_id)
        agent_instances, agents = self._load_agent_state(conversation_id)
        effective_config = self.get_effective_conversation_config(
            conversation_id,
            conversation=conversation,
            project=project,
            path=path,
            agent_instances=agent_instances,
            agents=agents,
        )
        return ConversationSnapshot(
            conversation=conversation,
            project=project,
            tree_node=tree_node,
            path=path,
            messages=messages,
            summary=summary,
            effective_config=effective_config,
            token_usage=self._build_token_usage_summary(
                conversation=conversation,
                project=project,
                path=path,
                messages=messages,
                effective_config=effective_config,
                agent_instances=agent_instances,
                agents=agents,
            ),
            agents=agents,
            agent_instances=agent_instances,
            state_token=self.get_state_token(conversation_id),
        )

    def get_state_token(self, conversation_id: int) -> str:
        conversation_updated_at = self._conversation_repository.get_state_updated_at(conversation_id)
        message_count, message_updated_at, max_message_id = self._message_repository.get_conversation_state_summary(conversation_id)
        summary_count, summary_updated_at, max_summary_id, max_through_message_id = (
            self._conversation_summary_repository.get_state_summary(conversation_id)
        )
        (
            agent_instance_count,
            agent_instance_updated_at,
            max_agent_instance_id,
            active_agent_id,
        ) = self._agent_instance_repository.get_conversation_state_summary(conversation_id)
        return "|".join(
            [
                f"conversation:{conversation_updated_at}",
                f"messages:{message_count}:{max_message_id}:{message_updated_at}",
                f"summaries:{summary_count}:{max_summary_id}:{max_through_message_id}:{summary_updated_at}",
                f"agent_instances:{agent_instance_count}:{max_agent_instance_id}:{active_agent_id}:{agent_instance_updated_at}",
            ]
        )

    def get_effective_conversation_config(
        self,
        conversation_id: int,
        *,
        conversation: Conversation | None = None,
        project: Project | None = None,
        path: list[TreeNode] | None = None,
        agent_instances: list[AgentInstance] | None = None,
        agents: list[Agent] | None = None,
    ) -> EffectiveConversationConfig:
        conversation = conversation or self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        base_config = self._get_base_conversation_config(
            conversation_id,
            conversation=conversation,
            project=project,
            path=path,
        )
        agent_instances = agent_instances if agent_instances is not None else self._agent_instance_repository.list_by_conversation(conversation_id)
        agents = agents if agents is not None else self._agents_for_instances(agent_instances)
        active_instance, active_agent = self._resolve_active_agent(agent_instances, agents)
        effective_config = self._apply_agent_overlay(base_config, active_instance=active_instance, active_agent=active_agent)
        return self._apply_global_agent_instructions(effective_config, conversation=conversation)

    def get_effective_config_for_standalone_agent(
        self,
        conversation_id: int,
        *,
        agent: Agent,
        conversation: Conversation | None = None,
        project: Project | None = None,
        path: list[TreeNode] | None = None,
    ) -> EffectiveConversationConfig:
        conversation = conversation or self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        base_config = self._get_base_conversation_config(
            conversation_id,
            conversation=conversation,
            project=project,
            path=path,
        )
        effective_config = self._apply_agent_overlay(
            base_config,
            active_instance=None,
            active_agent=agent,
        )
        return self._apply_global_agent_instructions(effective_config, conversation=conversation)

    def get_effective_config_for_agent(
        self,
        conversation_id: int,
        *,
        agent_id: int,
        conversation: Conversation | None = None,
        project: Project | None = None,
        path: list[TreeNode] | None = None,
        agent_instances: list[AgentInstance] | None = None,
        agents: list[Agent] | None = None,
    ) -> EffectiveConversationConfig:
        conversation = conversation or self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        base_config = self._get_base_conversation_config(
            conversation_id,
            conversation=conversation,
            project=project,
            path=path,
        )
        agent_instances = (
            agent_instances
            if agent_instances is not None
            else self._agent_instance_repository.list_by_conversation(conversation_id)
        )
        agents = agents if agents is not None else self._agents_for_instances(agent_instances)
        target_agent = next((agent for agent in agents if agent.id == agent_id), None)
        if target_agent is None:
            target_agent = self._agent_repository.get(agent_id)
        if target_agent is None:
            raise LookupError(f"Agent {agent_id} was not found")
        target_instance = next((item for item in agent_instances if item.agent_id == agent_id), None)
        effective_config = self._apply_agent_overlay(
            base_config,
            active_instance=target_instance,
            active_agent=target_agent,
        )
        return self._apply_global_agent_instructions(effective_config, conversation=conversation)

    def get_inherited_defaults_config(
        self,
        conversation_id: int,
        *,
        conversation: Conversation | None = None,
        project: Project | None = None,
        path: list[TreeNode] | None = None,
    ) -> EffectiveConversationConfig:
        conversation = conversation or self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        project = project or self._project_repository.get(conversation.project_id)
        if project is None:
            raise LookupError(f"Project {conversation.project_id} was not found")
        path = path or self._build_path(conversation.tree_node_id)

        global_settings = self._settings_service.get_global_settings()
        model = project.default_model or global_settings.default_model
        response_profile = project.default_response_profile or global_settings.default_response_profile
        explicit_reasoning_effort = project.default_reasoning_effort or global_settings.default_reasoning_effort
        instruction_text = project.instruction_text or global_settings.default_instruction_text
        temperature = (
            project.default_temperature
            if project.default_temperature is not None
            else global_settings.default_temperature
        )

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
            if settings.instruction_text.strip():
                instruction_text = self._merge_instruction_text(
                    instruction_text,
                    settings.instruction_text,
                    settings.instruction_mode,
                )
                applied = True
            if applied:
                applied_category_titles.append(node.title)

        reasoning_supported = self.model_supports_reasoning_effort(model)
        resolved_reasoning_effort = explicit_reasoning_effort or self.profile_to_reasoning_effort(response_profile)
        reasoning_requested = bool(explicit_reasoning_effort or response_profile)
        if not reasoning_supported:
            resolved_reasoning_effort = None

        source_label = "Project defaults" if not applied_category_titles else "Project + category defaults"
        return EffectiveConversationConfig(
            model=model,
            response_profile=response_profile,
            reasoning_effort=resolved_reasoning_effort,
            reasoning_requested=reasoning_requested,
            instruction_text=instruction_text,
            temperature=temperature,
            inherits_project_defaults=True,
            allow_remote_file_tools=conversation.allow_remote_file_tools,
            source_label=source_label,
            reasoning_supported=reasoning_supported,
            applied_category_titles=tuple(applied_category_titles),
            context_window=None,
        )

    def get_agent_instances(self, conversation_id: int) -> list[AgentInstance]:
        return self._agent_instance_repository.list_by_conversation(conversation_id)

    def get_active_agent_instance(self, conversation_id: int) -> AgentInstance | None:
        return self._agent_instance_repository.get_active(conversation_id)

    def get_active_agent(self, conversation_id: int) -> Agent | None:
        agent_instance = self.get_active_agent_instance(conversation_id)
        if agent_instance is None:
            return None
        return self._agent_repository.get(agent_instance.agent_id)

    def update_agent_instance_openai_response_id(self, agent_instance_id: int, openai_response_id: str | None) -> AgentInstance:
        return self._agent_instance_repository.update_openai_response_id(agent_instance_id, openai_response_id)

    def clear_agent_instance_openai_response_id(self, agent_instance_id: int) -> AgentInstance:
        return self._agent_instance_repository.clear_openai_response_id(agent_instance_id)

    def replace_agent_roster(
        self,
        conversation_id: int,
        *,
        ordered_agent_ids: list[int],
        active_agent_id: int,
    ) -> list[AgentInstance]:
        for agent_id in ordered_agent_ids:
            if self._agent_repository.get(agent_id) is None:
                raise LookupError(f"Agent {agent_id} was not found")
        return self._agent_instance_repository.replace_for_conversation(
            conversation_id,
            ordered_agent_ids=ordered_agent_ids,
            active_agent_id=active_agent_id,
        )

    def list_messages(self, conversation_id: int) -> list[Message]:
        return self._message_repository.list_by_conversation(conversation_id)

    def build_message_payload(self, message: Message) -> dict[str, object]:
        return {
            "id": message.id,
            "role": message.role,
            "visual_role": self._message_visual_role(message),
            "display_role": self._message_display_role(message),
            "status": message.status,
            "created_at": message.created_at,
            "updated_at": message.updated_at,
            "meta_text": self._build_message_meta_text(message),
            "html": render_markdown(self._message_markdown_for_payload(message)),
        }

    def build_transcript_payload(self, conversation_id: int) -> list[dict[str, object]]:
        return [self.build_message_payload(message) for message in self.list_messages(conversation_id)]

    @staticmethod
    def _message_markdown_for_payload(message: Message) -> str:
        if str(message.role or "").strip() != "tool":
            return message.content_markdown
        return tool_message_markdown(message.content_markdown, message.content_structured_json)

    @staticmethod
    def latest_iteration_tool_message_ids(messages: list[Message]) -> set[int]:
        latest_assistant_id: int | None = None
        for message in reversed(messages):
            if str(message.role or "").strip() == "assistant":
                latest_assistant_id = int(message.id)
                break
        if latest_assistant_id is None:
            return set()

        visible_ids: set[int] = set()
        for message in messages:
            if str(message.role or "").strip() != "tool":
                continue
            structured = dict(message.content_structured_json or {})
            assistant_message_id = ConversationService._safe_int(structured.get("assistant_message_id"))
            if assistant_message_id == latest_assistant_id or int(message.id) > latest_assistant_id:
                visible_ids.add(int(message.id))
        return visible_ids

    def update_conversation_settings(
        self,
        conversation_id: int,
        *,
        title: str,
        inherits_project_defaults: bool,
        model_override: str | None,
        response_profile_override: str | None,
        reasoning_effort_override: str | None,
        instruction_override: str | None,
        temperature_override: float | None,
        apply_global_agent_instructions: bool,
        allow_remote_file_tools: bool | None = None,
        disabled_executor_keys: list[str] | None = None,
    ) -> Conversation:
        current = self._require_conversation(conversation_id)
        updated = self._conversation_repository.update_settings(
            conversation_id,
            title=title,
            model_override=model_override,
            response_profile_override=response_profile_override,
            reasoning_effort_override=reasoning_effort_override,
            instruction_override=instruction_override,
            temperature_override=temperature_override,
            inherits_project_defaults=inherits_project_defaults,
            allow_remote_file_tools=(
                current.allow_remote_file_tools
                if allow_remote_file_tools is None
                else allow_remote_file_tools
            ),
            apply_global_agent_instructions=apply_global_agent_instructions,
            disabled_executor_keys=(
                current.disabled_executor_keys
                if disabled_executor_keys is None
                else disabled_executor_keys
            ),
        )
        if updated.title != current.title:
            self._tree_repository.update_title(updated.tree_node_id, updated.title)
        effective = self.get_effective_conversation_config(conversation_id, conversation=updated)
        self._conversation_repository.update_effective_config_cache(
            conversation_id,
            model=effective.model,
            instruction_text=effective.instruction_text,
        )
        return self._conversation_repository.get(conversation_id) or updated

    def update_disabled_executor_keys(
        self,
        conversation_id: int,
        disabled_executor_keys: list[str],
    ) -> Conversation:
        current = self._require_conversation(conversation_id)
        updated = self._conversation_repository.update_disabled_executor_keys(
            conversation_id,
            disabled_executor_keys,
        )
        effective = self.get_effective_conversation_config(conversation_id, conversation=updated)
        self._conversation_repository.update_effective_config_cache(
            conversation_id,
            model=effective.model,
            instruction_text=effective.instruction_text,
        )
        return self._conversation_repository.get(conversation_id) or updated

    def update_summary_settings(
        self,
        conversation_id: int,
        *,
        auto_compress_enabled: bool,
        auto_compress_threshold_chars: int,
        summary_agent_id: int | None,
    ) -> Conversation:
        self._require_conversation(conversation_id)
        threshold = int(auto_compress_threshold_chars or 0)
        if threshold <= 0:
            raise ValueError("Auto-compress threshold must be a positive character count.")
        if summary_agent_id is not None:
            agent = self._agent_repository.get(summary_agent_id)
            if agent is None:
                raise LookupError(f"Summary agent {summary_agent_id} was not found")
            if agent.archived:
                raise ValueError(f"Summary agent '{agent.name}' is archived.")
        return self._conversation_repository.update_summary_settings(
            conversation_id,
            auto_compress_enabled=auto_compress_enabled,
            auto_compress_threshold_chars=threshold,
            summary_agent_id=summary_agent_id,
        )

    def get_path(self, conversation_id: int) -> list[TreeNode]:
        conversation = self._require_conversation(conversation_id)
        return self._build_path(conversation.tree_node_id)

    def update_model(self, conversation_id: int, model: str) -> Conversation:
        current = self._require_conversation(conversation_id)
        return self.update_conversation_settings(
            conversation_id,
            title=current.title,
            inherits_project_defaults=False,
            model_override=model,
            response_profile_override=current.response_profile_override,
            reasoning_effort_override=current.reasoning_effort_override,
            instruction_override=current.instruction_override,
            temperature_override=current.temperature_override,
            apply_global_agent_instructions=current.apply_global_agent_instructions,
        )

    def update_system_prompt(self, conversation_id: int, system_prompt: str) -> Conversation:
        current = self._require_conversation(conversation_id)
        return self.update_conversation_settings(
            conversation_id,
            title=current.title,
            inherits_project_defaults=False,
            model_override=current.model_override,
            response_profile_override=current.response_profile_override,
            reasoning_effort_override=current.reasoning_effort_override,
            instruction_override=system_prompt,
            temperature_override=current.temperature_override,
            apply_global_agent_instructions=current.apply_global_agent_instructions,
        )

    def set_remote_conversation_id(self, conversation_id: int, remote_conversation_id: str | None) -> Conversation:
        return self._conversation_repository.update_remote_conversation_id(conversation_id, remote_conversation_id)

    def auto_title_from_first_user_message(self, conversation_id: int, user_text: str) -> Conversation:
        conversation = self._require_conversation(conversation_id)
        if not self._settings_service.should_auto_generate_titles():
            return conversation
        normalized = self._suggest_title(user_text)
        if not normalized:
            return conversation
        if conversation.title and conversation.title not in {"New Conversation", "New Chat"}:
            return conversation
        updated = self._conversation_repository.update_title(conversation_id, normalized)
        self._tree_repository.update_title(updated.tree_node_id, normalized)
        return updated

    def export_transcript_markdown(self, conversation_id: int) -> str:
        snapshot = self.get_snapshot(conversation_id)
        effective = snapshot.effective_config
        lines = [
            f"# {snapshot.conversation.title}",
            "",
            f"Project: {snapshot.project.name}",
            f"Path: {' / '.join(node.title for node in snapshot.path)}",
            f"Active agent: {effective.active_agent_name or 'None'}",
            f"Model: {effective.model}",
            f"Config source: {effective.source_label}",
        ]
        if effective.response_profile:
            lines.append(f"Response profile: {effective.response_profile}")
        if effective.reasoning_supported and effective.reasoning_effort:
            lines.append(f"Thinking level: {effective.reasoning_effort}")
        elif effective.reasoning_requested:
            lines.append("Thinking level: not supported by this model")
        if effective.temperature is not None:
            lines.append(f"Temperature: {effective.temperature:g}")
        if effective.context_window is not None:
            lines.append(f"Context size override: {effective.context_window}")
        connected_tools = self._connected_executor_tools(snapshot.executors)
        if connected_tools:
            lines.append(f"Connected executor tools: {', '.join(connected_tools)}")
        if effective.applied_category_titles:
            lines.append(f"Category defaults: {' / '.join(effective.applied_category_titles)}")
        if effective.instruction_text.strip():
            lines.extend(["", "## Instructions", "", effective.instruction_text.strip()])
        lines.append("")
        for message in snapshot.messages:
            speaker = message.role.title()
            structured = dict(message.content_structured_json or {})
            participant_kind = str(structured.get("participant_kind") or "").strip().lower()
            participant_name = str(structured.get("participant_name") or "").strip()
            if participant_kind == "human":
                speaker = f"Human ({participant_name or 'User'})"
            elif participant_kind == "agent":
                speaker = f"Agent ({participant_name or message.agent_name_snapshot or 'Assistant'})"
            elif message.role == "assistant" and message.agent_name_snapshot:
                speaker = f"{speaker} ({message.agent_name_snapshot})"
            lines.extend(
                [
                    f"## {speaker}",
                    "",
                    message.content_markdown,
                    "",
                ]
            )
        return "\n".join(lines).strip() + "\n"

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
        preview = self.get_instruction_preview(effective.instruction_text, limit=260)
        temperature = f"{effective.temperature:g}" if effective.temperature is not None else "Default"
        context_window = str(effective.context_window) if effective.context_window is not None else "Model default"
        profile = effective.response_profile or "Default"
        thinking = (
            effective.reasoning_effort
            if effective.reasoning_supported and effective.reasoning_effort
            else "Not supported by this model"
            if effective.reasoning_requested
            else "Model default"
        )
        category_line = ""
        if effective.applied_category_titles:
            category_line = (
                f"<p><strong>Category defaults:</strong> "
                f"{escape(' / '.join(effective.applied_category_titles))}</p>"
            )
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
            f"<p><strong>Source:</strong> {escape(effective.source_label)}</p>"
            f"{category_line}"
            f"{executor_line}"
            f"<p><strong>Model:</strong> {escape(effective.model)}</p>"
            f"<p><strong>Response profile:</strong> {escape(profile)}</p>"
            f"<p><strong>Thinking level:</strong> {escape(thinking)}</p>"
            f"<p><strong>Temperature:</strong> {escape(temperature)}</p>"
            f"<p><strong>Context size:</strong> {escape(context_window)}</p>"
            f"<p><strong>Instructions:</strong><br>{escape(preview)}</p>"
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

    def _build_token_usage_summary(
        self,
        *,
        conversation: Conversation,
        project: Project,
        path: list[TreeNode],
        messages: list[Message],
        effective_config: EffectiveConversationConfig,
        agent_instances: list[AgentInstance],
        agents: list[Agent],
    ) -> ConversationTokenUsageSummary:
        agent_totals = self._collect_agent_usage_totals(messages)
        base_config = self._get_base_conversation_config(
            conversation.id,
            conversation=conversation,
            project=project,
            path=path,
        )
        human_name = self._settings_service.get_user_display_name()
        agents_by_id = {agent.id: agent for agent in agents}

        conversation_totals = self._collect_conversation_usage_totals(messages)

        per_agent: list[AgentTokenUsageSummary] = []
        estimation_method = "heuristic_chars_div_4"
        for agent_instance in agent_instances:
            agent = agents_by_id.get(agent_instance.agent_id)
            if agent is None:
                continue
            agent_config = self._build_effective_config_for_agent(
                base_config=base_config,
                conversation=conversation,
                agent_instance=agent_instance,
                agent=agent,
            )
            instruction_text = self._compose_model_instructions(
                base_instructions=agent_config.instruction_text,
                human_name=human_name,
                active_agent_name=agent.name,
            )
            estimated_instruction_tokens, instruction_method = self._estimate_text_tokens(
                instruction_text,
                model=agent_config.model,
            )
            estimated_message_tokens, message_method = self._estimate_message_tokens(
                messages,
                model=agent_config.model,
            )
            estimation_method = self._prefer_estimation_method(
                estimation_method,
                instruction_method,
                message_method,
            )
            usage = agent_totals.get(agent_instance.id) or {
                "input_tokens_used": 0,
                "output_tokens_used": 0,
                "total_tokens_used": 0,
            }
            per_agent.append(
                AgentTokenUsageSummary(
                    agent_id=agent.id,
                    agent_instance_id=agent_instance.id,
                    agent_name=agent.name,
                    is_active=agent_instance.is_active,
                    input_tokens_used=usage["input_tokens_used"],
                    output_tokens_used=usage["output_tokens_used"],
                    total_tokens_used=usage["total_tokens_used"],
                    estimated_instruction_tokens=estimated_instruction_tokens,
                    estimated_message_tokens=estimated_message_tokens,
                    estimated_context_tokens=estimated_instruction_tokens + estimated_message_tokens,
                )
            )

        active_summary = next(
            (summary for summary in per_agent if summary.agent_instance_id == effective_config.active_agent_instance_id),
            per_agent[0] if per_agent else None,
        )
        return ConversationTokenUsageSummary(
            active_agent_instance_id=effective_config.active_agent_instance_id,
            input_tokens_used=conversation_totals["input_tokens_used"],
            output_tokens_used=conversation_totals["output_tokens_used"],
            total_tokens_used=conversation_totals["total_tokens_used"],
            estimated_context_tokens=active_summary.estimated_context_tokens if active_summary else 0,
            estimated_instruction_tokens=active_summary.estimated_instruction_tokens if active_summary else 0,
            estimated_message_tokens=active_summary.estimated_message_tokens if active_summary else 0,
            estimation_method=estimation_method,
            per_agent=per_agent,
        )

    def _build_message_meta_text(self, message: Message) -> str:
        parts: list[str] = []
        structured = dict(message.content_structured_json or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        participant_name = str(structured.get("participant_name") or "").strip()
        if participant_kind == "human":
            parts.append(f"human {participant_name or 'User'}")
        elif participant_kind == "agent":
            parts.append(f"agent {participant_name or message.agent_name_snapshot or 'Assistant'}")
        elif message.role == "assistant" and message.agent_name_snapshot:
            parts.append(f"agent {message.agent_name_snapshot}")
        timing = structured.get("timing")
        if not isinstance(timing, dict):
            return " · ".join(parts)
        thought = self._format_duration_seconds(timing.get("thinking_seconds"))
        response = self._format_duration_seconds(timing.get("response_seconds"))
        total = self._format_duration_seconds(timing.get("total_seconds"))
        if thought:
            parts.append(f"thought {thought}")
        if response:
            parts.append(f"response {response}")
        if total:
            parts.append(f"total {total}")
        return " · ".join(parts)

    @staticmethod
    def _message_visual_role(message: Message) -> str:
        structured = dict(message.content_structured_json or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        if participant_kind == "human":
            return "user"
        if participant_kind == "agent":
            return "assistant"
        return message.role

    @classmethod
    def _message_display_role(cls, message: Message) -> str:
        participant_kind, _ = cls._participant_identity(message)
        if participant_kind == "human":
            return "Human"
        if participant_kind == "agent":
            return "Agent"
        return str(message.role or "message").capitalize()

    @staticmethod
    def _connected_executor_tools(executors: list[ExecutorRegistration]) -> list[str]:
        ordered: list[str] = []
        seen: set[str] = set()
        for executor in executors:
            if not executor.enabled_for_conversation:
                continue
            for item in executor.supported_tools:
                tool_name = str(item or "").strip()
                if not tool_name or tool_name in seen:
                    continue
                if tool_name in {"shell.exec", "exec_command"}:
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
        resolved = resolve_provider_for_model(self._llm_provider, model)
        if resolved.provider_name == "ollama":
            return ollama_model_supports_thinking(resolved.model)
        if resolved.provider_name != "openai":
            return resolved.capabilities.supports_reasoning_effort
        normalized = resolved.model.strip().lower()
        return normalized.startswith("gpt-5") or normalized.startswith("o")

    @staticmethod
    def _format_duration_seconds(value: object) -> str:
        try:
            seconds = float(value)
        except (TypeError, ValueError):
            return ""
        if seconds < 0.05:
            return ""
        rounded = int(round(seconds))
        minutes, remaining_seconds = divmod(rounded, 60)
        if minutes:
            return f"{minutes}:{remaining_seconds:02d}"
        return f"{remaining_seconds}s"

    def _build_path(self, node_id: int) -> list[TreeNode]:
        path: list[TreeNode] = []
        current = self._tree_repository.get(node_id)
        while current is not None:
            path.append(current)
            if current.parent_id is None:
                break
            current = self._tree_repository.get(current.parent_id)
        return list(reversed(path))

    def _require_conversation(self, conversation_id: int) -> Conversation:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        return conversation

    def _get_base_conversation_config(
        self,
        conversation_id: int,
        *,
        conversation: Conversation | None = None,
        project: Project | None = None,
        path: list[TreeNode] | None = None,
    ) -> EffectiveConversationConfig:
        conversation = conversation or self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        project = project or self._project_repository.get(conversation.project_id)
        if project is None:
            raise LookupError(f"Project {conversation.project_id} was not found")
        path = path or self._build_path(conversation.tree_node_id)
        if conversation.inherits_project_defaults:
            return self.get_inherited_defaults_config(
                conversation_id,
                conversation=conversation,
                project=project,
                path=path,
            )

        global_settings = self._settings_service.get_global_settings()
        model = conversation.model_override or global_settings.default_model
        response_profile = conversation.response_profile_override or global_settings.default_response_profile
        explicit_reasoning_effort = conversation.reasoning_effort_override or global_settings.default_reasoning_effort
        instruction_text = conversation.instruction_override or global_settings.default_instruction_text
        temperature = (
            conversation.temperature_override
            if conversation.temperature_override is not None
            else global_settings.default_temperature
        )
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
            source_label="Overrides",
            reasoning_supported=reasoning_supported,
            applied_category_titles=(),
            context_window=None,
        )

    def _load_agent_state(self, conversation_id: int) -> tuple[list[AgentInstance], list[Agent]]:
        agent_instances = self._agent_instance_repository.list_by_conversation(conversation_id)
        return agent_instances, self._agents_for_instances(agent_instances)

    def _agents_for_instances(self, agent_instances: list[AgentInstance]) -> list[Agent]:
        agents: list[Agent] = []
        seen_ids: set[int] = set()
        for agent_instance in agent_instances:
            if agent_instance.agent_id in seen_ids:
                continue
            agent = self._agent_repository.get(agent_instance.agent_id)
            if agent is None:
                raise LookupError(f"Agent {agent_instance.agent_id} was not found")
            seen_ids.add(agent.id)
            agents.append(agent)
        return agents

    @staticmethod
    def _resolve_active_agent(
        agent_instances: list[AgentInstance],
        agents: list[Agent],
    ) -> tuple[AgentInstance | None, Agent | None]:
        active_instance = next((item for item in agent_instances if item.is_active), None)
        if active_instance is None and agent_instances:
            active_instance = agent_instances[0]
        if active_instance is None:
            return None, None
        agents_by_id = {agent.id: agent for agent in agents}
        return active_instance, agents_by_id.get(active_instance.agent_id)

    def _apply_agent_overlay(
        self,
        base_config: EffectiveConversationConfig,
        *,
        active_instance: AgentInstance | None,
        active_agent: Agent | None,
    ) -> EffectiveConversationConfig:
        if active_agent is None:
            return base_config

        model = active_agent.model or base_config.model
        response_profile = active_agent.response_profile or base_config.response_profile
        reasoning_effort = base_config.reasoning_effort
        reasoning_requested = base_config.reasoning_requested
        if active_agent.reasoning_effort:
            reasoning_effort = active_agent.reasoning_effort
            reasoning_requested = True
        elif active_agent.response_profile:
            reasoning_effort = self.profile_to_reasoning_effort(response_profile)
            reasoning_requested = True

        instruction_text = base_config.instruction_text
        if active_agent.instruction_text.strip():
            instruction_text = self._merge_instruction_text(
                instruction_text,
                active_agent.instruction_text,
                active_agent.instruction_mode,
            )
        temperature = active_agent.temperature if active_agent.temperature is not None else base_config.temperature
        context_window = active_agent.context_window if active_agent.context_window is not None else base_config.context_window

        reasoning_supported = self.model_supports_reasoning_effort(model)
        if not reasoning_supported:
            reasoning_effort = None

        source_label = base_config.source_label
        if self._agent_changes_config(active_agent):
            source_label = f"{base_config.source_label} + agent {active_agent.name}"

        return EffectiveConversationConfig(
            model=model,
            response_profile=response_profile,
            reasoning_effort=reasoning_effort,
            reasoning_requested=reasoning_requested,
            instruction_text=instruction_text,
            temperature=temperature,
            inherits_project_defaults=base_config.inherits_project_defaults,
            allow_remote_file_tools=base_config.allow_remote_file_tools,
            source_label=source_label,
            reasoning_supported=reasoning_supported,
            applied_category_titles=base_config.applied_category_titles,
            active_agent_id=active_agent.id,
            active_agent_name=active_agent.name,
            active_agent_instance_id=active_instance.id if active_instance is not None else None,
            context_window=context_window,
        )

    def _apply_global_agent_instructions(
        self,
        config: EffectiveConversationConfig,
        *,
        conversation: Conversation,
    ) -> EffectiveConversationConfig:
        global_settings = self._settings_service.get_global_settings()
        agent_instructions = (getattr(global_settings, "agent_instructions", "") or "").strip()
        if not conversation.apply_global_agent_instructions or not agent_instructions:
            return config

        combined_instructions = (
            f"{agent_instructions}\n\n{config.instruction_text.strip()}"
            if config.instruction_text.strip()
            else agent_instructions
        )
        return EffectiveConversationConfig(
            model=config.model,
            response_profile=config.response_profile,
            reasoning_effort=config.reasoning_effort,
            reasoning_requested=config.reasoning_requested,
            instruction_text=combined_instructions,
            temperature=config.temperature,
            inherits_project_defaults=config.inherits_project_defaults,
            allow_remote_file_tools=config.allow_remote_file_tools,
            source_label=f"{config.source_label} + global agent instructions",
            reasoning_supported=config.reasoning_supported,
            applied_category_titles=config.applied_category_titles,
            active_agent_id=config.active_agent_id,
            active_agent_name=config.active_agent_name,
            active_agent_instance_id=config.active_agent_instance_id,
            context_window=config.context_window,
        )

    @staticmethod
    def _agent_changes_config(agent: Agent) -> bool:
        return bool(
            agent.model
            or agent.response_profile
            or agent.reasoning_effort
            or agent.instruction_text.strip()
            or agent.temperature is not None
            or agent.context_window is not None
        )

    @staticmethod
    def _merge_instruction_text(base_text: str, extra_text: str, mode: str) -> str:
        extra = extra_text.strip()
        if not extra:
            return base_text
        if mode.strip().lower() == "append":
            base = base_text.strip()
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

    def _build_effective_config_for_agent(
        self,
        *,
        base_config: EffectiveConversationConfig,
        conversation: Conversation,
        agent_instance: AgentInstance,
        agent: Agent,
    ) -> EffectiveConversationConfig:
        configured = self._apply_agent_overlay(
            base_config,
            active_instance=agent_instance,
            active_agent=agent,
        )
        return self._apply_global_agent_instructions(configured, conversation=conversation)

    @classmethod
    def _estimate_message_tokens(
        cls,
        messages: list[Message],
        *,
        model: str,
    ) -> tuple[int, str]:
        total_tokens = 0
        estimation_method = "heuristic_chars_div_4"
        for message in messages:
            if message.role == "system" or message.role == "tool":
                continue
            if message.status == "error":
                continue
            formatted = cls._format_message_for_model(message)
            if not formatted:
                continue
            token_count, method = cls._estimate_text_tokens(formatted, model=model)
            total_tokens += token_count
            estimation_method = cls._prefer_estimation_method(estimation_method, method)
        return total_tokens, estimation_method

    @classmethod
    def _estimate_text_tokens(cls, text: str, *, model: str) -> tuple[int, str]:
        stripped = text.strip()
        if not stripped:
            return 0, "heuristic_chars_div_4"
        _, normalized_model = split_model_reference(model)
        if tiktoken is not None:
            try:
                encoding = tiktoken.encoding_for_model(normalized_model or model)
            except Exception:
                try:
                    encoding = tiktoken.get_encoding("o200k_base")
                except Exception:
                    encoding = None
            if encoding is not None:
                return len(encoding.encode(stripped)), "tiktoken"
        return max(1, (len(stripped) + 3) // 4), "heuristic_chars_div_4"

    @staticmethod
    def _prefer_estimation_method(current: str, *methods: str) -> str:
        candidates = {current, *methods}
        if "tiktoken" in candidates:
            return "tiktoken"
        return "heuristic_chars_div_4"

    @classmethod
    def _collect_agent_usage_totals(cls, messages: list[Message]) -> dict[int, dict[str, int]]:
        totals: dict[int, dict[str, int]] = {}
        for message in messages:
            if message.role != "assistant" or message.agent_instance_id is None:
                continue
            usage = cls._extract_usage_payload(message.content_structured_json)
            if usage is None:
                continue
            bucket = totals.setdefault(
                message.agent_instance_id,
                {
                    "input_tokens_used": 0,
                    "output_tokens_used": 0,
                    "total_tokens_used": 0,
                },
            )
            bucket["input_tokens_used"] += cls._safe_int(usage.get("input_tokens")) or 0
            bucket["output_tokens_used"] += cls._safe_int(usage.get("output_tokens")) or 0
            bucket["total_tokens_used"] += cls._extract_usage_total_tokens(usage)
        return totals

    @classmethod
    def _collect_conversation_usage_totals(cls, messages: list[Message]) -> dict[str, int]:
        totals = {
            "input_tokens_used": 0,
            "output_tokens_used": 0,
            "total_tokens_used": 0,
        }
        for message in messages:
            if message.role != "assistant":
                continue
            usage = cls._extract_usage_payload(message.content_structured_json)
            if usage is None:
                continue
            totals["input_tokens_used"] += cls._safe_int(usage.get("input_tokens")) or 0
            totals["output_tokens_used"] += cls._safe_int(usage.get("output_tokens")) or 0
            totals["total_tokens_used"] += cls._extract_usage_total_tokens(usage)
        return totals

    @staticmethod
    def _extract_usage_payload(content_structured_json: dict[str, Any] | None) -> dict[str, object] | None:
        if not isinstance(content_structured_json, dict):
            return None
        usage = content_structured_json.get("usage")
        if not isinstance(usage, dict):
            return None
        return usage

    @staticmethod
    def _extract_usage_total_tokens(usage: dict[str, object]) -> int:
        total = ConversationService._safe_int(usage.get("total_tokens"))
        if total is not None:
            return total
        counted = 0
        for key, value in usage.items():
            if not str(key).endswith("_tokens"):
                continue
            counted += ConversationService._safe_int(value) or 0
        return counted

    @staticmethod
    def _safe_int(value: object) -> int | None:
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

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

    @staticmethod
    def _participant_identity(message: Message) -> tuple[str, str]:
        structured = dict(message.content_structured_json or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        participant_name = str(structured.get("participant_name") or "").strip()
        if participant_kind == "human":
            return "human", participant_name or "User"
        if participant_kind == "agent":
            return "agent", participant_name or (message.agent_name_snapshot or "Assistant")
        if message.role == "assistant":
            return "agent", message.agent_name_snapshot or "Assistant"
        if message.role == "user":
            return "human", "User"
        return "", participant_name

    @classmethod
    def _format_message_for_model(cls, message: Message) -> str:
        content = message.content_markdown.strip()
        if not content:
            return ""
        participant_kind, participant_name = cls._participant_identity(message)
        if participant_kind == "human":
            return f"[Human participant: {participant_name or 'User'}]\n{content}"
        if participant_kind == "agent":
            return f"[Agent participant: {participant_name or 'Assistant'}]\n{content}"
        return content

    @staticmethod
    def _compose_model_instructions(
        *,
        base_instructions: str,
        human_name: str,
        active_agent_name: str,
    ) -> str:
        identity_note = "\n".join(
            [
                "Conversation participant identities:",
                f"- Human participant: {human_name or 'User'}",
                "- Messages can identify either human or agent participants; use those participant labels instead of assuming all user turns are human.",
                f"- You are currently responding as the agent '{active_agent_name}'.",
                "- Use these participant labels to distinguish human input from prior agent-authored turns.",
            ]
        ).strip()
        base = base_instructions.strip()
        if not base:
            return identity_note
        return f"{base}\n\n{identity_note}"
