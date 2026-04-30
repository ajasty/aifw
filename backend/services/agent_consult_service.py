from __future__ import annotations

from lib.workspace_defaults import ollama_reasoning_requests_thinking
from backend.shared_settings import BackendSettingsService
from backend.llm_backends.base import LLMProvider, LLMProviderError, ProviderStreamRequest
from backend.llm_backends.routing_provider import resolve_provider_for_model
from backend.models.agent import Agent
from backend.models.agent_instance import AgentInstance
from backend.models.message import Message
from backend.services.agent_service import AgentService
from backend.services.conversation_service import ConversationService
from lib.workspace_protocol.contracts import AgentConsultResult


CONSULT_CONTEXT_MODES = {"isolated", "brief", "shared_transcript"}


class AgentConsultService:
    def __init__(
        self,
        agent_service: AgentService,
        conversation_service: ConversationService,
        settings_service: BackendSettingsService,
        llm_provider: LLMProvider,
    ) -> None:
        self._agent_service = agent_service
        self._conversation_service = conversation_service
        self._settings_service = settings_service
        self._llm_provider = llm_provider

    def consult(
        self,
        *,
        conversation_id: int,
        target_agent_id: int,
        task_text: str,
        caller_agent_instance_id: int | None = None,
        context_mode: str = "isolated",
    ) -> AgentConsultResult:
        prompt = task_text.strip()
        if not prompt:
            raise ValueError("task_text is required")
        normalized_context_mode = self._normalize_context_mode(context_mode)

        snapshot = self._conversation_service.get_snapshot(conversation_id)
        available_agent_instances = snapshot.agent_instances or self._conversation_service.get_agent_instances(conversation_id)
        caller_instance = self._resolve_caller_agent_instance(
            conversation_id=conversation_id,
            agent_instances=available_agent_instances,
            caller_agent_instance_id=caller_agent_instance_id,
        )
        caller_agent = self._agent_service.get_agent(caller_instance.agent_id)
        if caller_agent is None:
            raise LookupError(f"Agent {caller_instance.agent_id} was not found")

        target_agent = self._agent_service.get_agent(target_agent_id)
        if target_agent is None:
            raise LookupError(f"Agent {target_agent_id} was not found")
        if target_agent.archived:
            raise ValueError(f"Agent '{target_agent.name}' is archived and cannot be consulted.")

        effective_config = self._conversation_service.get_effective_config_for_agent(
            conversation_id,
            agent_id=target_agent.id,
            conversation=snapshot.conversation,
            project=snapshot.project,
            path=snapshot.path,
            agent_instances=available_agent_instances,
            agents=snapshot.agents or None,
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
        request_messages = self._build_request_messages(
            history=snapshot.messages,
            conversation_title=snapshot.conversation.title,
            path_label=" / ".join(node.title for node in snapshot.path),
            task_text=prompt,
            human_name=human_name,
            caller_agent_name=caller_agent.name,
            target_agent_name=target_agent.name,
            context_mode=normalized_context_mode,
        )
        request = ProviderStreamRequest(
            api_key=self._settings_service.get_resolved_api_key(),
            model=effective_config.model,
            messages=request_messages,
            latest_user_text=request_messages[-1]["content"],
            instructions=self._compose_consult_instructions(
                base_instructions=effective_config.instruction_text,
                conversation_title=snapshot.conversation.title,
                human_name=human_name,
                caller_agent_name=caller_agent.name,
                target_agent_name=target_agent.name,
                context_mode=normalized_context_mode,
            ),
            temperature=effective_config.temperature,
            context_window=effective_config.context_window,
            reasoning_effort=effective_config.reasoning_effort,
            previous_response_id=None,
            allow_remote_file_tools=False,
            remote_tool_callback=None,
        )
        text, response_id, usage = self._collect_provider_response(
            request,
            supports_response_retrieval=resolved_provider.capabilities.supports_response_retrieval,
        )
        return AgentConsultResult(
            conversation_id=conversation_id,
            caller_agent_id=caller_agent.id,
            caller_agent_instance_id=caller_instance.id,
            caller_agent_name=caller_agent.name,
            target_agent_id=target_agent.id,
            target_agent_name=target_agent.name,
            context_mode=normalized_context_mode,
            model=effective_config.model,
            text=text,
            response_id=response_id,
            usage=usage,
            status="completed",
        )

    @staticmethod
    def _normalize_context_mode(value: str) -> str:
        normalized = str(value or "").strip().lower() or "isolated"
        if normalized not in CONSULT_CONTEXT_MODES:
            allowed = ", ".join(sorted(CONSULT_CONTEXT_MODES))
            raise ValueError(f"context_mode must be one of: {allowed}")
        return normalized

    def _resolve_caller_agent_instance(
        self,
        *,
        conversation_id: int,
        agent_instances: list[AgentInstance],
        caller_agent_instance_id: int | None,
    ) -> AgentInstance:
        if caller_agent_instance_id is not None:
            explicit = next((item for item in agent_instances if item.id == caller_agent_instance_id), None)
            if explicit is None:
                raise LookupError(
                    f"Agent instance {caller_agent_instance_id} is not part of conversation {conversation_id}."
                )
            return explicit
        active = next((item for item in agent_instances if item.is_active), None)
        if active is not None:
            return active
        if active is None and agent_instances:
            return agent_instances[0]
        raise LookupError(f"Conversation {conversation_id} has no available agent instance.")

    def _build_request_messages(
        self,
        *,
        history: list[Message],
        conversation_title: str,
        path_label: str,
        task_text: str,
        human_name: str,
        caller_agent_name: str,
        target_agent_name: str,
        context_mode: str,
    ) -> list[dict[str, str]]:
        request_messages: list[dict[str, str]] = []
        history_slice = self._history_for_consult(history, context_mode=context_mode)
        for message in history_slice:
            formatted = self._format_message_for_model(message)
            if not formatted:
                continue
            request_messages.append(
                {
                    "role": self._provider_role_for_message(message),
                    "content": formatted,
                }
            )

        consult_lines = [
            "[Agent consultation request]",
            f"Conversation: {conversation_title}",
            f"Path: {path_label}",
            f"Human participant: {human_name or 'User'}",
            f"Requesting agent: {caller_agent_name}",
            f"Consulted agent: {target_agent_name}",
            f"Context mode: {context_mode}",
            "",
            "Task:",
            task_text.strip(),
        ]
        request_messages.append({"role": "user", "content": "\n".join(consult_lines).strip()})
        return request_messages

    @staticmethod
    def _history_for_consult(history: list[Message], *, context_mode: str) -> list[Message]:
        eligible = [message for message in history if AgentConsultService._include_in_history(message)]
        if context_mode == "shared_transcript":
            return eligible
        if context_mode == "brief":
            return eligible[-6:]
        return []

    @staticmethod
    def _include_in_history(message: Message) -> bool:
        if message.role == "system" or message.role == "tool":
            return False
        if message.status == "error":
            return False
        return bool(message.content_markdown.strip())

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
    def _compose_consult_instructions(
        *,
        base_instructions: str,
        conversation_title: str,
        human_name: str,
        caller_agent_name: str,
        target_agent_name: str,
        context_mode: str,
    ) -> str:
        consult_note = "\n".join(
            [
                "Agent consultation mode:",
                f"- Conversation title: {conversation_title}",
                f"- Human participant: {human_name or 'User'}",
                f"- Requesting agent: {caller_agent_name}",
                f"- You are the consulted agent: {target_agent_name}",
                f"- Context mode: {context_mode}",
                "- Respond to the requesting agent, not directly to the human.",
                "- Write only as the consulted agent. Do not emit transcript speaker labels or write a message as another participant.",
                "- Do not claim that connector agents were created, updated, listed, or verified unless a real connector management result is present in the request context.",
                "- Treat this as a private consultation unless the caller chooses to relay your answer.",
                "- Prefer concise, actionable answers that another agent can use immediately.",
            ]
        ).strip()
        base = base_instructions.strip()
        if not base:
            return consult_note
        return f"{base}\n\n{consult_note}"

    def _collect_provider_response(
        self,
        request: ProviderStreamRequest,
        *,
        supports_response_retrieval: bool,
    ) -> tuple[str, str | None, dict[str, int] | None]:
        full_text = ""
        response_id: str | None = None
        usage_payload: dict[str, int] | None = None
        response_completed = False
        incomplete_reason: str | None = None

        for event in self._llm_provider.stream_response(request):
            event_type = event.type
            if event_type == "response.created":
                response_id = event.response_id or response_id
            elif event_type == "response.output_text.delta":
                if event.delta:
                    full_text += event.delta
            elif event_type == "response.output_text.done":
                if event.text:
                    full_text = event.text
            elif event_type == "response.completed":
                response_completed = True
                response_id = event.response_id or response_id
                if event.text:
                    full_text = _prefer_longer_text(full_text, event.text)
                usage_payload = event.usage or usage_payload
            elif event_type == "response.incomplete":
                response_id = event.response_id or response_id
                if event.text:
                    full_text = _prefer_longer_text(full_text, event.text)
                usage_payload = event.usage or usage_payload
                incomplete_reason = str(event.incomplete_reason or "unknown_reason")
            elif event_type == "response.failed":
                raise LLMProviderError(str(event.error_message or "Response failed"))
            elif event_type == "error":
                raise LLMProviderError(str(event.error_message or "Unknown streaming error"))

        if incomplete_reason is not None:
            raise LLMProviderError(f"Response incomplete: {incomplete_reason}")
        if not response_completed:
            raise LLMProviderError("Response stream ended before a completed event was received.")

        if response_id and supports_response_retrieval:
            finalized = self._llm_provider.retrieve_response(request, response_id)
            if finalized.text:
                full_text = _prefer_longer_text(full_text, finalized.text)
            usage_payload = finalized.usage or usage_payload
            finalized_status = finalized.status.lower()
            if finalized_status == "failed":
                raise LLMProviderError(str(finalized.error_message or "Response failed"))
            if finalized_status == "incomplete":
                raise LLMProviderError(
                    f"Response incomplete: {finalized.incomplete_reason or 'unknown_reason'}"
                )

        return full_text, response_id, usage_payload


def _prefer_longer_text(current_text: str, candidate_text: str) -> str:
    current = current_text or ""
    candidate = candidate_text or ""
    return candidate if len(candidate) >= len(current) else current
