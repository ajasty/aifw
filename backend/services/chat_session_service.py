from __future__ import annotations

from dataclasses import dataclass
import html

from lib.workspace_defaults import ollama_reasoning_requests_thinking
from backend.shared_settings import BackendSettingsService
from backend.data.repositories.conversation_summary_repository import ConversationSummaryRepository
from backend.data.repositories.conversation_repository import ConversationRepository
from backend.data.repositories.message_repository import MessageRepository
from llm_backends.base import LLMProvider
from llm_backends.routing_provider import resolve_provider_for_model
from backend.models.agent import Agent
from backend.models.agent_instance import AgentInstance
from backend.models.conversation import Conversation
from backend.models.conversation_summary import ConversationSummary
from backend.models.message import Message
from backend.services.conversation_service import ConversationService, EffectiveConversationConfig


_PRESERVED_SUMMARY_TAIL_MESSAGE_COUNT = 4
_REMOTE_THREAD_PROVIDER_NAMES = {"openai", "llm_run"}


@dataclass(slots=True)
class PreparedChatSession:
    conversation: Conversation
    active_agent: Agent
    active_agent_instance: AgentInstance
    user_message: Message
    assistant_message: Message
    request_messages: list[dict[str, str]]
    tool_loop_context_messages: list[dict[str, str]]
    latest_user_text: str
    instructions: str
    temperature: float | None
    reasoning_effort: str | None
    previous_response_id: str | None
    effective_config: EffectiveConversationConfig
    provider_name: str


@dataclass(slots=True)
class PreparedAgentResponseSession:
    conversation: Conversation
    target_agent: Agent
    target_agent_instance: AgentInstance
    assistant_message: Message
    request_messages: list[dict[str, str]]
    tool_loop_context_messages: list[dict[str, str]]
    latest_user_text: str
    instructions: str
    temperature: float | None
    reasoning_effort: str | None
    previous_response_id: str | None
    effective_config: EffectiveConversationConfig
    provider_name: str


@dataclass(slots=True)
class PreparedConversationSummarySession:
    conversation: Conversation
    summarizer_agent: Agent
    request_messages: list[dict[str, str]]
    latest_user_text: str
    instructions: str
    temperature: float | None
    reasoning_effort: str | None
    effective_config: EffectiveConversationConfig
    provider_name: str
    through_message_id: int


@dataclass(slots=True)
class PreparedRoleAgentConversationSummarySession:
    conversation: Conversation
    summarizer_login_name: str
    summarizer_display_name: str
    request_messages: list[dict[str, str]]
    latest_user_text: str
    instructions: str
    through_message_id: int


class ChatSessionService:
    def __init__(
        self,
        conversation_repository: ConversationRepository,
        conversation_summary_repository: ConversationSummaryRepository,
        message_repository: MessageRepository,
        conversation_service: ConversationService,
        settings_service: BackendSettingsService,
        llm_provider: LLMProvider,
    ) -> None:
        self._conversation_repository = conversation_repository
        self._conversation_summary_repository = conversation_summary_repository
        self._message_repository = message_repository
        self._conversation_service = conversation_service
        self._settings_service = settings_service
        self._llm_provider = llm_provider

    def prepare_send(self, conversation_id: int, user_text: str) -> PreparedChatSession:
        prompt = user_text.strip()
        if not prompt:
            raise ValueError("Cannot send an empty message")

        conversation = self._conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")

        effective_config = self._conversation_service.get_effective_conversation_config(conversation_id, conversation=conversation)
        active_agent_instance = self._conversation_service.get_active_agent_instance(conversation_id)
        active_agent = self._conversation_service.get_active_agent(conversation_id)
        if active_agent_instance is None or active_agent is None:
            raise LookupError(f"Conversation {conversation_id} has no active agent instance")
        resolved_provider = resolve_provider_for_model(self._llm_provider, effective_config.model)
        if (
            resolved_provider.provider_name == "ollama"
            and ollama_reasoning_requests_thinking(resolved_provider.model, effective_config.reasoning_effort)
            and not self._conversation_service.model_supports_reasoning_effort(effective_config.model)
        ):
            raise ValueError(
                f"Model '{effective_config.model}' does not advertise Ollama thinking support. "
                "Use the instant/fast profile or switch to a thinking-capable model."
            )
        self._conversation_repository.update_effective_config_cache(
            conversation_id,
            model=effective_config.model,
            instruction_text=effective_config.instruction_text,
        )
        human_name = self._settings_service.get_user_display_name()
        user_message = self.append_user_message(conversation_id, prompt, human_name=human_name)

        history = self._message_repository.list_by_conversation(conversation_id)
        request_messages, used_conversation_summary = self._build_response_input_for_conversation(
            conversation_id,
            history,
        )
        tool_loop_context_messages: list[dict[str, str]] = []
        stored_response_id = active_agent_instance.openai_response_id
        previous_response_id = _stored_remote_response_id_for_provider(
            stored_response_id,
            provider_name=resolved_provider.provider_name,
        )
        if used_conversation_summary:
            previous_response_id = None
            if stored_response_id:
                self._conversation_service.clear_agent_instance_openai_response_id(active_agent_instance.id)
        elif not resolved_provider.capabilities.supports_remote_threads:
            previous_response_id = None
        elif previous_response_id and not self._can_continue_remote_response(
            history,
            agent_instance_id=active_agent_instance.id,
        ):
            previous_response_id = None
            self._conversation_service.clear_agent_instance_openai_response_id(active_agent_instance.id)

        assistant_message = self._message_repository.create(
            conversation_id=conversation_id,
            role="assistant",
            content_markdown="",
            status="streaming",
            agent_instance_id=active_agent_instance.id,
            agent_name_snapshot=active_agent.name,
            content_structured_json=self._participant_metadata(kind="agent", name=active_agent.name),
        )
        self._conversation_repository.touch(conversation_id)
        refreshed = self._conversation_repository.get(conversation_id)
        if refreshed is None:
            raise LookupError(f"Conversation {conversation_id} disappeared during send setup")
        return PreparedChatSession(
            conversation=refreshed,
            active_agent=active_agent,
            active_agent_instance=active_agent_instance,
            user_message=user_message,
            assistant_message=assistant_message,
            request_messages=request_messages,
            tool_loop_context_messages=tool_loop_context_messages,
            latest_user_text=self._format_message_for_model(user_message),
            instructions=self._compose_model_instructions(
                base_instructions=effective_config.instruction_text,
                human_name=human_name,
                active_agent_name=active_agent.name,
            ),
            temperature=effective_config.temperature,
            reasoning_effort=effective_config.reasoning_effort,
            previous_response_id=previous_response_id,
            effective_config=effective_config,
            provider_name=resolved_provider.provider_name,
        )

    def append_user_message(
        self,
        conversation_id: int,
        user_text: str,
        *,
        human_name: str | None = None,
        identity_id: int | None = None,
    ) -> Message:
        prompt = user_text.strip()
        if not prompt:
            raise ValueError("Cannot send an empty message")
        conversation = self._conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        resolved_human_name = human_name or self._settings_service.get_user_display_name()
        user_message = self._message_repository.create(
            conversation_id=conversation_id,
            role="user",
            content_markdown=prompt,
            status="complete",
            user_id=self._settings_service.get_current_user_id(),
            identity_id=identity_id,
            content_structured_json=self._participant_metadata(kind="human", name=resolved_human_name),
        )
        self._conversation_repository.touch(conversation_id)
        return user_message

    def update_conversation_summary_append(
        self,
        conversation_id: int,
        *,
        summary_id: int,
        manual_append_markdown: str,
    ) -> ConversationSummary:
        conversation = self._conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        summary = self._conversation_summary_repository.update_manual_append(
            summary_id=summary_id,
            conversation_id=conversation_id,
            manual_append_markdown=manual_append_markdown,
        )
        self._conversation_repository.touch(conversation_id)
        return summary

    def update_conversation_summary(
        self,
        conversation_id: int,
        *,
        summary_id: int,
        summary_markdown: str,
        manual_append_markdown: str,
    ) -> ConversationSummary:
        conversation = self._conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        summary = self._conversation_summary_repository.update_texts(
            summary_id=summary_id,
            conversation_id=conversation_id,
            summary_markdown=summary_markdown,
            manual_append_markdown=manual_append_markdown,
        )
        self._conversation_repository.touch(conversation_id)
        return summary

    def prepare_manual_agent_response(
        self,
        conversation_id: int,
        *,
        agent_id: int,
        response_mode: str = "manual",
    ) -> PreparedAgentResponseSession:
        normalized_response_mode = str(response_mode or "manual").strip().lower()
        if normalized_response_mode not in {"manual", "summary"}:
            raise ValueError(f"Unsupported manual agent response mode: {response_mode}")
        snapshot = self._conversation_service.get_snapshot(conversation_id)
        conversation = snapshot.conversation
        target_agent_instance = next(
            (item for item in snapshot.agent_instances if item.agent_id == agent_id),
            None,
        )
        if target_agent_instance is None:
            raise LookupError(f"Agent {agent_id} is not part of conversation {conversation_id}")
        target_agent = next((item for item in snapshot.agents if item.id == agent_id), None)
        if target_agent is None:
            raise LookupError(f"Agent {agent_id} was not found")
        if target_agent.archived:
            raise ValueError(f"Agent '{target_agent.name}' is archived and cannot respond.")

        effective_config = self._conversation_service.get_effective_config_for_agent(
            conversation_id,
            agent_id=target_agent.id,
            conversation=snapshot.conversation,
            project=snapshot.project,
            path=snapshot.path,
            agent_instances=snapshot.agent_instances,
            agents=snapshot.agents,
        )
        resolved_provider = resolve_provider_for_model(self._llm_provider, effective_config.model)
        if (
            resolved_provider.provider_name == "ollama"
            and ollama_reasoning_requests_thinking(resolved_provider.model, effective_config.reasoning_effort)
            and not self._conversation_service.model_supports_reasoning_effort(effective_config.model)
        ):
            raise ValueError(
                f"Model '{effective_config.model}' does not advertise Ollama thinking support. "
                "Use the instant/fast profile or switch to a thinking-capable model."
            )
        human_name = self._settings_service.get_user_display_name()
        request_messages, _used_conversation_summary = self._build_response_input_for_conversation(
            conversation_id,
            snapshot.messages,
        )
        tool_loop_context_messages: list[dict[str, str]] = []
        manual_prompt = (
            self._agent_summary_prompt(agent_name=target_agent.name)
            if normalized_response_mode == "summary"
            else self._manual_response_prompt(agent_name=target_agent.name)
        )
        request_messages.append({"role": "user", "content": manual_prompt})

        structured = self._participant_metadata(kind="agent", name=target_agent.name)
        if normalized_response_mode == "summary":
            structured["response_mode"] = "agent_work_summary"
        assistant_message = self._message_repository.create(
            conversation_id=conversation_id,
            role="assistant",
            content_markdown="",
            status="streaming",
            agent_instance_id=target_agent_instance.id,
            agent_name_snapshot=target_agent.name,
            content_structured_json=structured,
        )
        self._conversation_repository.touch(conversation_id)
        refreshed = self._conversation_repository.get(conversation_id)
        if refreshed is None:
            raise LookupError(f"Conversation {conversation_id} disappeared during response setup")
        return PreparedAgentResponseSession(
            conversation=refreshed,
            target_agent=target_agent,
            target_agent_instance=target_agent_instance,
            assistant_message=assistant_message,
            request_messages=request_messages,
            tool_loop_context_messages=tool_loop_context_messages,
            latest_user_text=manual_prompt,
            instructions=(
                self._compose_agent_summary_instructions(
                    base_instructions=effective_config.instruction_text,
                    human_name=human_name,
                    active_agent_name=target_agent.name,
                )
                if normalized_response_mode == "summary"
                else self._compose_manual_response_instructions(
                    base_instructions=effective_config.instruction_text,
                    human_name=human_name,
                    active_agent_name=target_agent.name,
                )
            ),
            temperature=effective_config.temperature,
            reasoning_effort=effective_config.reasoning_effort,
            previous_response_id=None,
            effective_config=effective_config,
            provider_name=resolved_provider.provider_name,
        )

    def prepare_conversation_summary(
        self,
        conversation_id: int,
        *,
        summarizer_agent: Agent,
    ) -> PreparedConversationSummarySession:
        if summarizer_agent.archived:
            raise ValueError(f"Agent '{summarizer_agent.name}' is archived and cannot summarize.")

        snapshot = self._conversation_service.get_snapshot(conversation_id)
        conversation = snapshot.conversation
        effective_config = self._conversation_service.get_effective_config_for_standalone_agent(
            conversation_id,
            agent=summarizer_agent,
            conversation=snapshot.conversation,
            project=snapshot.project,
            path=snapshot.path,
        )
        resolved_provider = resolve_provider_for_model(self._llm_provider, effective_config.model)
        if (
            resolved_provider.provider_name == "ollama"
            and ollama_reasoning_requests_thinking(resolved_provider.model, effective_config.reasoning_effort)
            and not self._conversation_service.model_supports_reasoning_effort(effective_config.model)
        ):
            raise ValueError(
                f"Model '{effective_config.model}' does not advertise Ollama thinking support. "
                "Use the instant/fast profile or switch to a thinking-capable model."
            )

        request_messages, through_message_id = self._build_conversation_summary_input(
            snapshot.messages,
            existing_summary=snapshot.summary,
        )
        if through_message_id <= 0:
            raise ValueError(
                "At least five model-visible messages are required before a conversation can be summarized "
                "while preserving the latest four messages."
            )
        has_existing_summary_context = any(
            item.get("role") == "system"
            and str(item.get("content") or "").startswith("[Conversation summary through message ")
            for item in request_messages
        )
        summary_prompt = self._conversation_summary_prompt(
            agent_name=summarizer_agent.name,
            has_existing_summary=has_existing_summary_context,
        )
        request_messages.append({"role": "user", "content": summary_prompt})
        human_name = self._settings_service.get_user_display_name()
        return PreparedConversationSummarySession(
            conversation=conversation,
            summarizer_agent=summarizer_agent,
            request_messages=request_messages,
            latest_user_text=summary_prompt,
            instructions=self._compose_conversation_summary_instructions(
                base_instructions=effective_config.instruction_text,
                human_name=human_name,
                active_agent_name=summarizer_agent.name,
            ),
            temperature=effective_config.temperature,
            reasoning_effort=effective_config.reasoning_effort,
            effective_config=effective_config,
            provider_name=resolved_provider.provider_name,
            through_message_id=through_message_id,
        )

    def prepare_role_agent_conversation_summary(
        self,
        conversation_id: int,
        *,
        summarizer_login_name: str,
        summarizer_display_name: str,
        base_instructions: str = "",
    ) -> PreparedRoleAgentConversationSummarySession:
        snapshot = self._conversation_service.get_snapshot(conversation_id)
        conversation = snapshot.conversation
        display_name = summarizer_display_name.strip() or summarizer_login_name.strip() or "summarizer"
        request_messages, through_message_id = self._build_conversation_summary_input(
            snapshot.messages,
            existing_summary=snapshot.summary,
        )
        if through_message_id <= 0:
            raise ValueError(
                "At least five model-visible messages are required before a conversation can be summarized "
                "while preserving the latest four messages."
            )
        has_existing_summary_context = any(
            item.get("role") == "system"
            and str(item.get("content") or "").startswith("[Conversation summary through message ")
            for item in request_messages
        )
        summary_prompt = self._conversation_summary_prompt(
            agent_name=display_name,
            has_existing_summary=has_existing_summary_context,
        )
        request_messages.append({"role": "user", "content": summary_prompt})
        human_name = self._settings_service.get_user_display_name()
        return PreparedRoleAgentConversationSummarySession(
            conversation=conversation,
            summarizer_login_name=summarizer_login_name.strip(),
            summarizer_display_name=display_name,
            request_messages=request_messages,
            latest_user_text=summary_prompt,
            instructions=self._compose_conversation_summary_instructions(
                base_instructions=base_instructions,
                human_name=human_name,
                active_agent_name=display_name,
            ),
            through_message_id=through_message_id,
        )

    def append_assistant_delta(self, conversation_id: int, message_id: int, delta: str) -> Message:
        self._require_accessible_conversation(conversation_id)
        message = self._message_repository.append_content(message_id, delta, status="streaming")
        if message.conversation_id != conversation_id:
            raise LookupError(f"Message {message_id} was not found in conversation {conversation_id}")
        self._conversation_repository.touch(conversation_id)
        return message

    def complete_assistant_message(
        self,
        conversation_id: int,
        agent_instance_id: int,
        message_id: int,
        final_text: str,
        remote_response_id: str | None,
        provider_name: str,
        usage_payload: dict[str, int] | None = None,
        timing_payload: dict[str, float] | None = None,
    ) -> Message:
        self._require_accessible_conversation(conversation_id)
        message = self._message_repository.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} was not found")
        if message.conversation_id != conversation_id:
            raise LookupError(f"Message {message_id} was not found in conversation {conversation_id}")
        content = _decode_basic_html_entities(final_text if final_text else message.content_markdown)
        updated = self._message_repository.update_content(message_id, content, status="complete")
        structured = dict(message.content_structured_json or {})
        if usage_payload:
            structured["usage"] = usage_payload
        if timing_payload:
            structured["timing"] = timing_payload
        if structured:
            updated = self._message_repository.update_structured_json(message_id, structured)
        self._conversation_repository.touch(conversation_id)
        if remote_response_id and provider_name in _REMOTE_THREAD_PROVIDER_NAMES:
            self._conversation_service.update_agent_instance_openai_response_id(
                agent_instance_id,
                _stored_remote_response_id(provider_name=provider_name, response_id=remote_response_id),
            )
        return updated

    def mark_assistant_error(
        self,
        conversation_id: int,
        agent_instance_id: int,
        message_id: int,
        error_text: str,
        provider_name: str,
        remote_response_id: str | None = None,
        timing_payload: dict[str, float] | None = None,
    ) -> Message:
        self._require_accessible_conversation(conversation_id)
        message = self._message_repository.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} was not found")
        if message.conversation_id != conversation_id:
            raise LookupError(f"Message {message_id} was not found in conversation {conversation_id}")
        note = self._build_error_note(error_text)
        content = message.content_markdown
        if note not in content:
            content = f"{content}\n\n{note}".strip()
        updated = self._message_repository.update_content(message_id, content, status="error")
        structured = dict(message.content_structured_json or {})
        structured["error"] = error_text.strip() or "Unknown error"
        if timing_payload:
            structured["timing"] = timing_payload
        updated = self._message_repository.update_structured_json(message_id, structured)
        self._conversation_repository.touch(conversation_id)
        if provider_name in _REMOTE_THREAD_PROVIDER_NAMES:
            self._conversation_service.clear_agent_instance_openai_response_id(agent_instance_id)
        return updated

    def cancel_assistant_message(
        self,
        conversation_id: int,
        agent_instance_id: int,
        message_id: int,
        partial_text: str,
        provider_name: str,
        usage_payload: dict[str, int] | None = None,
        timing_payload: dict[str, float] | None = None,
    ) -> Message:
        self._require_accessible_conversation(conversation_id)
        message = self._message_repository.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} was not found")
        if message.conversation_id != conversation_id:
            raise LookupError(f"Message {message_id} was not found in conversation {conversation_id}")

        content = _decode_basic_html_entities(partial_text if partial_text else message.content_markdown)
        updated = self._message_repository.update_content(message_id, content, status="complete")

        structured = dict(message.content_structured_json or {})
        structured["stopped"] = True
        if usage_payload:
            structured["usage"] = usage_payload
        if timing_payload:
            structured["timing"] = timing_payload
        updated = self._message_repository.update_structured_json(message_id, structured)

        self._conversation_repository.touch(conversation_id)
        if provider_name in _REMOTE_THREAD_PROVIDER_NAMES:
            self._conversation_service.clear_agent_instance_openai_response_id(agent_instance_id)
        return updated

    def _require_accessible_conversation(self, conversation_id: int) -> Conversation:
        conversation = self._conversation_service.get_conversation(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        return conversation

    def _build_response_input_for_conversation(
        self,
        conversation_id: int,
        messages: list[Message],
    ) -> tuple[list[dict[str, str]], bool]:
        summary = self._conversation_summary_repository.get_latest(conversation_id)
        if summary is None or not self._summary_context_text(summary).strip() or summary.through_message_id <= 0:
            return self._build_response_input(messages), False
        preserved_tail_ids = self._preserved_summary_tail_message_ids(messages)
        newer_messages = [
            message
            for message in messages
            if int(message.id) > summary.through_message_id or int(message.id) in preserved_tail_ids
        ]
        return [
            self._summary_context_message(summary),
            *self._build_response_input(newer_messages),
        ], True

    @classmethod
    def _build_conversation_summary_input(
        cls,
        messages: list[Message],
        *,
        existing_summary: ConversationSummary | None,
    ) -> tuple[list[dict[str, str]], int]:
        through_message_id = cls._summary_compressible_through_message_id(messages)
        compressible_messages = [
            message for message in messages if through_message_id > 0 and int(message.id) <= through_message_id
        ]
        if (
            existing_summary is None
            or not existing_summary.summary_markdown.strip()
            or existing_summary.through_message_id <= 0
            or existing_summary.through_message_id > through_message_id
        ):
            return cls._build_response_input(compressible_messages), through_message_id
        newer_messages = [
            message
            for message in compressible_messages
            if int(message.id) > existing_summary.through_message_id
        ]
        return [
            cls._summary_context_message(existing_summary, include_manual_append=False),
            *cls._build_response_input(newer_messages),
        ], through_message_id

    @classmethod
    def _summary_context_message(
        cls,
        summary: ConversationSummary,
        *,
        include_manual_append: bool = True,
    ) -> dict[str, str]:
        return {
            "role": "system",
            "content": "\n".join(
                [
                    f"[Conversation summary through message {summary.through_message_id}]",
                    cls._summary_context_text(summary, include_manual_append=include_manual_append),
                ]
            ).strip(),
        }

    @staticmethod
    def _summary_context_text(summary: ConversationSummary, *, include_manual_append: bool = True) -> str:
        parts = [summary.summary_markdown.strip()]
        manual_append = summary.manual_append_markdown.strip() if include_manual_append else ""
        if manual_append:
            parts.append(f"[Manual appended summary]\n{manual_append}")
        return "\n\n".join(part for part in parts if part).strip()

    @classmethod
    def _summary_compressible_through_message_id(cls, messages: list[Message]) -> int:
        visible_messages = [message for message in messages if cls._message_is_model_visible(message)]
        if len(visible_messages) <= _PRESERVED_SUMMARY_TAIL_MESSAGE_COUNT:
            return 0
        return int(visible_messages[-(_PRESERVED_SUMMARY_TAIL_MESSAGE_COUNT + 1)].id)

    @classmethod
    def _preserved_summary_tail_message_ids(cls, messages: list[Message]) -> set[int]:
        visible_messages = [message for message in messages if cls._message_is_model_visible(message)]
        if not visible_messages:
            return set()
        return {
            int(message.id)
            for message in visible_messages[-_PRESERVED_SUMMARY_TAIL_MESSAGE_COUNT:]
        }

    @classmethod
    def _build_response_input(cls, messages: list[Message]) -> list[dict[str, str]]:
        request_items: list[dict[str, str]] = []
        for message in messages:
            if not cls._message_is_model_visible(message):
                continue
            content = message.content_markdown.strip()
            if not content:
                continue
            request_items.append(
                {
                    "role": cls._provider_role_for_message(message),
                    "content": cls._format_message_for_model(message),
                }
            )
        return request_items

    @staticmethod
    def _message_is_model_visible(message: Message) -> bool:
        if message.role == "system" or message.role == "tool":
            return False
        if message.status == "error":
            return False
        return bool(message.content_markdown.strip())

    @staticmethod
    def _participant_metadata(*, kind: str, name: str) -> dict[str, str]:
        normalized_kind = kind.strip().lower() or "unknown"
        fallback_name = "User" if normalized_kind == "human" else "Agent"
        return {
            "participant_kind": normalized_kind,
            "participant_name": name.strip() or fallback_name,
        }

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
                "- Write only as the current agent. Do not emit transcript speaker labels or write a message as another participant.",
                "- Creating, updating, listing, or verifying connector agents requires a real connector management action. If no tool result or connector receipt is present, say that no agent was created or changed.",
                "- Do not invent connector-local agent records, backend user ids, credentials, database readback receipts, or messages from admin agents.",
                "- If the agent instructions specify an exact output format, that format is mandatory even when it is not conversational.",
                "- If the agent instructions require a media-only URL or image response, search-result pages, meme-generator pages, galleries, and article pages are not media; use a direct image URL ending in .gif, .jpg, .jpeg, .png, .webp, or .avif.",
            ]
        ).strip()
        base = base_instructions.strip()
        if not base:
            return identity_note
        return f"{base}\n\n{identity_note}"

    @classmethod
    def _compose_manual_response_instructions(
        cls,
        *,
        base_instructions: str,
        human_name: str,
        active_agent_name: str,
    ) -> str:
        identity_note = cls._compose_model_instructions(
            base_instructions=base_instructions,
            human_name=human_name,
            active_agent_name=active_agent_name,
        )
        manual_note = "\n".join(
            [
                "Manual response mode:",
                "- You were explicitly asked to contribute the next reply using the current conversation state.",
                "- Do not imply that a new human message arrived unless one is present in the transcript.",
                "- Write the next assistant turn as this agent while obeying any stricter output format in the agent instructions.",
                "- If those instructions require a media-only URL or image response, return only that media item with no explanatory text.",
            ]
        ).strip()
        return f"{identity_note}\n\n{manual_note}"

    @classmethod
    def _compose_agent_summary_instructions(
        cls,
        *,
        base_instructions: str,
        human_name: str,
        active_agent_name: str,
    ) -> str:
        identity_note = cls._compose_model_instructions(
            base_instructions=base_instructions,
            human_name=human_name,
            active_agent_name=active_agent_name,
        )
        summary_note = "\n".join(
            [
                "Agent work summary mode:",
                "- You were explicitly asked to summarize your own work in this conversation.",
                "- Do not continue the main task or ask for tools; produce only a concise durable summary.",
                "- Focus on concrete facts, decisions, files or paths, completed actions, current state, open tasks, blockers, and cautions.",
                "- If you have not contributed meaningful prior work in this conversation, say that briefly.",
            ]
        ).strip()
        return f"{identity_note}\n\n{summary_note}"

    @classmethod
    def _compose_conversation_summary_instructions(
        cls,
        *,
        base_instructions: str,
        human_name: str,
        active_agent_name: str,
    ) -> str:
        identity_note = cls._compose_model_instructions(
            base_instructions=base_instructions,
            human_name=human_name,
            active_agent_name=active_agent_name,
        )
        summary_note = "\n".join(
            [
                "Conversation summary mode:",
                "- Produce only a concise durable summary for future context.",
                "- Do not continue the main task, ask follow-up questions, or call tools.",
                "- Preserve concrete facts, decisions, constraints, files or paths, completed actions, current state, open tasks, blockers, and cautions.",
                "- Treat agent claims about completed file/code changes as unverified unless supported by a tool result, a backend receipt, or later human confirmation; preserve contradictions as open issues.",
                "- The latest four model-visible messages are preserved outside this summary as raw transcript; do not infer or recreate omitted tail turns.",
                "- If an existing summary is present, replace it with an updated summary that incorporates the newer transcript.",
            ]
        ).strip()
        return f"{identity_note}\n\n{summary_note}"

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

    @classmethod
    def _provider_role_for_message(cls, message: Message) -> str:
        participant_kind, _participant_name = cls._participant_identity(message)
        if participant_kind == "agent" or message.role == "agent":
            return "assistant"
        if message.role in {"system", "user", "assistant", "tool"}:
            return message.role
        return "user"

    @staticmethod
    def _build_error_note(error_text: str) -> str:
        detail = error_text.strip() or "Unknown error"
        return f"> Error: {detail}"

    @staticmethod
    def _manual_response_prompt(*, agent_name: str) -> str:
        return "\n".join(
            [
                "[Manual agent response trigger]",
                f"Respond now as the agent '{agent_name}' using the current conversation transcript.",
                "Do not assume there was a new human message unless one already appears in the transcript.",
                "Write the next assistant turn for this conversation.",
            ]
        ).strip()

    @staticmethod
    def _agent_summary_prompt(*, agent_name: str) -> str:
        return "\n".join(
            [
                "[Agent work summary trigger]",
                f"Summarize the work, findings, decisions, and open tasks for agent '{agent_name}' in this conversation.",
                "Use the current transcript only. Keep it concise and useful as future context.",
                "Do not perform new task work.",
            ]
        ).strip()

    @staticmethod
    def _conversation_summary_prompt(*, agent_name: str, has_existing_summary: bool) -> str:
        update_line = (
            "Update the existing conversation summary using the newer messages above."
            if has_existing_summary
            else "Summarize the conversation transcript above."
        )
        return "\n".join(
            [
                "[Conversation summary trigger]",
                f"Respond as the summarizer agent '{agent_name}'.",
                update_line,
                "Return only the summary text that should be saved for this chat.",
            ]
        ).strip()

    @staticmethod
    def _can_continue_remote_response(history: list[Message], *, agent_instance_id: int) -> bool:
        for message in reversed(history):
            if message.role != "assistant":
                continue
            if message.agent_instance_id != agent_instance_id:
                return False
            structured = dict(message.content_structured_json or {})
            if message.status != "complete":
                return False
            if structured.get("stopped"):
                return False
            return bool(message.content_markdown.strip())
        return False


def _decode_basic_html_entities(text: str) -> str:
    previous = str(text)
    for _ in range(3):
        current = html.unescape(previous)
        if current == previous:
            return current
        previous = current
    return previous


def _stored_remote_response_id(*, provider_name: str, response_id: str) -> str:
    normalized_provider = str(provider_name or "").strip().lower().replace("-", "_")
    normalized_response_id = str(response_id or "").strip()
    if normalized_provider == "openai":
        return normalized_response_id
    return f"{normalized_provider}:{normalized_response_id}"


def _stored_remote_response_id_for_provider(value: str | None, *, provider_name: str) -> str | None:
    normalized_value = str(value or "").strip()
    if not normalized_value:
        return None
    normalized_provider = str(provider_name or "").strip().lower().replace("-", "_")
    prefix, separator, response_id = normalized_value.partition(":")
    if not separator:
        return normalized_value if normalized_provider == "openai" else None
    stored_provider = prefix.strip().lower().replace("-", "_")
    if stored_provider != normalized_provider:
        return None
    return response_id.strip() or None
