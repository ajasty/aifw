from __future__ import annotations

from dataclasses import dataclass

from app.config import ollama_reasoning_requests_thinking
from backend.shared_settings import BackendSettingsService
from data.repositories.conversation_repository import ConversationRepository
from data.repositories.message_repository import MessageRepository
from llm_backends.base import LLMProvider
from llm_backends.routing_provider import resolve_provider_for_model
from models.agent import Agent
from models.agent_instance import AgentInstance
from models.conversation import Conversation
from models.message import Message
from services.conversation_service import ConversationService, EffectiveConversationConfig


@dataclass(slots=True)
class PreparedChatSession:
    conversation: Conversation
    active_agent: Agent
    active_agent_instance: AgentInstance
    user_message: Message
    assistant_message: Message
    request_messages: list[dict[str, str]]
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
    latest_user_text: str
    instructions: str
    temperature: float | None
    reasoning_effort: str | None
    previous_response_id: str | None
    effective_config: EffectiveConversationConfig
    provider_name: str


class ChatSessionService:
    def __init__(
        self,
        conversation_repository: ConversationRepository,
        message_repository: MessageRepository,
        conversation_service: ConversationService,
        settings_service: BackendSettingsService,
        llm_provider: LLMProvider,
    ) -> None:
        self._conversation_repository = conversation_repository
        self._message_repository = message_repository
        self._conversation_service = conversation_service
        self._settings_service = settings_service
        self._llm_provider = llm_provider

    def prepare_send(self, conversation_id: int, user_text: str) -> PreparedChatSession:
        prompt = user_text.strip()
        if not prompt:
            raise ValueError("Cannot send an empty message")

        conversation = self._conversation_repository.get(conversation_id)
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

        user_message = self._message_repository.create(
            conversation_id=conversation_id,
            role="user",
            content_markdown=prompt,
            status="complete",
            content_structured_json=self._participant_metadata(kind="human", name=human_name),
        )
        self._conversation_repository.touch(conversation_id)

        history = self._message_repository.list_by_conversation(conversation_id)
        request_messages = self._build_response_input(history)
        previous_response_id = active_agent_instance.openai_response_id
        if resolved_provider.provider_name != "openai" or not resolved_provider.capabilities.supports_remote_threads:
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

    def prepare_manual_agent_response(
        self,
        conversation_id: int,
        *,
        agent_id: int,
    ) -> PreparedAgentResponseSession:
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
        request_messages = self._build_response_input(snapshot.messages)
        manual_prompt = self._manual_response_prompt(agent_name=target_agent.name)
        request_messages.append({"role": "user", "content": manual_prompt})

        assistant_message = self._message_repository.create(
            conversation_id=conversation_id,
            role="assistant",
            content_markdown="",
            status="streaming",
            agent_instance_id=target_agent_instance.id,
            agent_name_snapshot=target_agent.name,
            content_structured_json=self._participant_metadata(kind="agent", name=target_agent.name),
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
            latest_user_text=manual_prompt,
            instructions=self._compose_manual_response_instructions(
                base_instructions=effective_config.instruction_text,
                human_name=human_name,
                active_agent_name=target_agent.name,
            ),
            temperature=effective_config.temperature,
            reasoning_effort=effective_config.reasoning_effort,
            previous_response_id=None,
            effective_config=effective_config,
            provider_name=resolved_provider.provider_name,
        )

    def append_assistant_delta(self, conversation_id: int, message_id: int, delta: str) -> Message:
        message = self._message_repository.append_content(message_id, delta, status="streaming")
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
        message = self._message_repository.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} was not found")
        content = final_text if final_text else message.content_markdown
        updated = self._message_repository.update_content(message_id, content, status="complete")
        structured = dict(message.content_structured_json or {})
        if usage_payload:
            structured["usage"] = usage_payload
        if timing_payload:
            structured["timing"] = timing_payload
        if structured:
            updated = self._message_repository.update_structured_json(message_id, structured)
        self._conversation_repository.touch(conversation_id)
        if remote_response_id and provider_name == "openai":
            self._conversation_service.update_agent_instance_openai_response_id(agent_instance_id, remote_response_id)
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
        message = self._message_repository.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} was not found")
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
        if provider_name == "openai":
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
        message = self._message_repository.get(message_id)
        if message is None:
            raise LookupError(f"Message {message_id} was not found")

        content = partial_text if partial_text else message.content_markdown
        updated = self._message_repository.update_content(message_id, content, status="complete")

        structured = dict(message.content_structured_json or {})
        structured["stopped"] = True
        if usage_payload:
            structured["usage"] = usage_payload
        if timing_payload:
            structured["timing"] = timing_payload
        updated = self._message_repository.update_structured_json(message_id, structured)

        self._conversation_repository.touch(conversation_id)
        if provider_name == "openai":
            self._conversation_service.clear_agent_instance_openai_response_id(agent_instance_id)
        return updated

    @classmethod
    def _build_response_input(cls, messages: list[Message]) -> list[dict[str, str]]:
        request_items: list[dict[str, str]] = []
        for message in messages:
            if message.role == "system" or message.role == "tool":
                continue
            if message.status == "error":
                continue
            content = message.content_markdown.strip()
            if not content:
                continue
            request_items.append({"role": message.role, "content": cls._format_message_for_model(message)})
        return request_items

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
                "- Continue the conversation naturally as this agent.",
            ]
        ).strip()
        return f"{identity_note}\n\n{manual_note}"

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
