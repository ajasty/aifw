from __future__ import annotations

from lib.conversation_locator import resolve_conversation
from backend.models.agent import Agent
from backend.models.agent_instance import AgentInstance
from backend.services.agent_service import AgentService
from backend.services.conversation_service import ConversationService
from backend.services.workspace_service import WorkspaceService
from lib.workspace_protocol.codec import serialize_workspace_snapshot
from lib.workspace_protocol.contracts import AgentAddressResult


ADDRESS_ALL_TARGET = "@all"


class AgentAddressService:
    def __init__(
        self,
        agent_service: AgentService,
        conversation_service: ConversationService,
        workspace_service: WorkspaceService,
        settings_service,
        message_repository,
        conversation_repository,
    ) -> None:
        self._agent_service = agent_service
        self._conversation_service = conversation_service
        self._workspace_service = workspace_service
        self._settings_service = settings_service
        self._message_repository = message_repository
        self._conversation_repository = conversation_repository

    def address(
        self,
        *,
        source_conversation_id: int,
        target_conversation_id: int | None = None,
        target_conversation_ref: str | None = None,
        target_agent_ref: str,
        task_text: str,
        caller_agent_instance_id: int | None = None,
        caller_agent_name: str | None = None,
        caller_agent_id: int = 0,
        caller_user_id: int | None = None,
    ) -> AgentAddressResult:
        prompt = task_text.strip()
        if not prompt:
            raise ValueError("task_text is required")
        requested_target = str(target_agent_ref or "").strip()
        if not requested_target:
            raise ValueError("target_agent_ref is required")

        source_snapshot = self._conversation_service.get_snapshot(source_conversation_id)
        caller_name = str(caller_agent_name or "").strip()
        if caller_name:
            resolved_caller_agent_id = int(caller_agent_id or 0)
            resolved_caller_instance_id = 0
        else:
            caller_instance = self._resolve_caller_agent_instance(
                conversation_id=source_conversation_id,
                agent_instances=source_snapshot.agent_instances,
                caller_agent_instance_id=caller_agent_instance_id,
            )
            caller_agent = self._agent_service.get_agent(caller_instance.agent_id)
            if caller_agent is None:
                raise LookupError(f"Agent {caller_instance.agent_id} was not found")
            caller_name = caller_agent.name
            resolved_caller_agent_id = caller_agent.id
            resolved_caller_instance_id = caller_instance.id

        target_conversation = self._resolve_target_conversation(
            conversation_id=target_conversation_id,
            conversation_ref=target_conversation_ref,
        )
        target_snapshot = self._conversation_service.get_snapshot(target_conversation.conversation_id)
        source_path_label = " / ".join(node.title for node in source_snapshot.path)
        target_path_label = " / ".join(node.title for node in target_snapshot.path)
        human_name = self._settings_service.get_user_display_name()
        if self._is_all_target(requested_target):
            content = self._compose_addressed_message(
                source_conversation_title=source_snapshot.conversation.title,
                source_path_label=source_path_label,
                caller_agent_name=caller_name,
                target_agent_name=ADDRESS_ALL_TARGET,
                human_name=human_name,
                task_text=prompt,
                reply_instruction=(
                    "Attending agents: reply once in this thinking room with your focused contribution. "
                    "The originating agent will synthesize the first replies back in the source conversation."
                ),
            )
            message = self._message_repository.create(
                conversation_id=target_snapshot.conversation.id,
                role="agent",
                content_markdown=content,
                status="complete",
                user_id=caller_user_id,
                agent_instance_id=resolved_caller_instance_id or None,
                agent_name_snapshot=caller_name,
                content_structured_json={
                    "participant_kind": "agent",
                    "participant_role": "agent",
                    "participant_name": caller_name,
                    "kind": "agent_address_all",
                    "source_conversation_id": source_snapshot.conversation.id,
                    "source_conversation_title": source_snapshot.conversation.title,
                    "source_path_label": source_path_label,
                    "caller_agent_id": resolved_caller_agent_id,
                    "caller_agent_instance_id": resolved_caller_instance_id,
                    "caller_agent_name": caller_name,
                    "caller_user_id": caller_user_id,
                    "target_selector": ADDRESS_ALL_TARGET,
                    "target_path_label": target_path_label,
                    "human_name": human_name,
                },
            )
            self._conversation_repository.touch(target_snapshot.conversation.id)
            return AgentAddressResult(
                source_conversation_id=source_snapshot.conversation.id,
                source_path_label=source_path_label,
                caller_agent_id=resolved_caller_agent_id,
                caller_agent_instance_id=resolved_caller_instance_id,
                caller_agent_name=caller_name,
                target_conversation_id=target_snapshot.conversation.id,
                target_conversation_title=target_snapshot.conversation.title,
                target_path_label=target_path_label,
                target_agent_id=0,
                target_agent_instance_id=0,
                target_agent_name=ADDRESS_ALL_TARGET,
                target_agent_is_active=False,
                message_id=message.id,
                text=prompt,
            )

        target_agent_instance, target_agent = self._resolve_target_agent(
            conversation_id=target_snapshot.conversation.id,
            target_agent_ref=requested_target,
            agent_instances=target_snapshot.agent_instances,
            agents=target_snapshot.agents,
        )

        content = self._compose_addressed_message(
            source_conversation_title=source_snapshot.conversation.title,
            source_path_label=source_path_label,
            caller_agent_name=caller_name,
            target_agent_name=target_agent.name,
            human_name=human_name,
            task_text=prompt,
        )
        message = self._message_repository.create(
            conversation_id=target_snapshot.conversation.id,
            role="agent",
            content_markdown=content,
            status="complete",
            user_id=caller_user_id,
            agent_instance_id=resolved_caller_instance_id or None,
            agent_name_snapshot=caller_name,
            content_structured_json={
                "participant_kind": "agent",
                "participant_role": "agent",
                "participant_name": caller_name,
                "kind": "agent_address",
                "source_conversation_id": source_snapshot.conversation.id,
                "source_conversation_title": source_snapshot.conversation.title,
                "source_path_label": source_path_label,
                "caller_agent_id": resolved_caller_agent_id,
                "caller_agent_instance_id": resolved_caller_instance_id,
                "caller_agent_name": caller_name,
                "caller_user_id": caller_user_id,
                "target_agent_id": target_agent.id,
                "target_agent_instance_id": target_agent_instance.id,
                "target_agent_name": target_agent.name,
                "target_path_label": target_path_label,
                "human_name": human_name,
            },
        )
        self._conversation_repository.touch(target_snapshot.conversation.id)
        return AgentAddressResult(
            source_conversation_id=source_snapshot.conversation.id,
            source_path_label=source_path_label,
            caller_agent_id=resolved_caller_agent_id,
            caller_agent_instance_id=resolved_caller_instance_id,
            caller_agent_name=caller_name,
            target_conversation_id=target_snapshot.conversation.id,
            target_conversation_title=target_snapshot.conversation.title,
            target_path_label=target_path_label,
            target_agent_id=target_agent.id,
            target_agent_instance_id=target_agent_instance.id,
            target_agent_name=target_agent.name,
            target_agent_is_active=bool(target_agent_instance.is_active),
            message_id=message.id,
            text=prompt,
        )

    @staticmethod
    def _is_all_target(target_agent_ref: str) -> bool:
        return target_agent_ref.strip().casefold() == ADDRESS_ALL_TARGET

    def _resolve_target_conversation(
        self,
        *,
        conversation_id: int | None,
        conversation_ref: str | None,
    ):
        workspace_payload = serialize_workspace_snapshot(self._workspace_service.load_workspace())
        return resolve_conversation(
            workspace_payload,
            conversation_id=conversation_id,
            conversation_ref=conversation_ref,
        )

    def _resolve_target_agent(
        self,
        *,
        conversation_id: int,
        target_agent_ref: str,
        agent_instances: list[AgentInstance],
        agents: list[Agent],
    ) -> tuple[AgentInstance, Agent]:
        requested = target_agent_ref.strip()
        agents_by_id = {agent.id: agent for agent in agents}
        labeled_candidates: list[tuple[str, AgentInstance, Agent]] = []
        name_matches: list[tuple[AgentInstance, Agent]] = []
        for agent_instance in agent_instances:
            agent = agents_by_id.get(agent_instance.agent_id)
            if agent is None or agent.archived:
                continue
            label = self._target_agent_label(agent.name, agent_instance.id)
            labeled_candidates.append((label, agent_instance, agent))
            if agent.name.strip().casefold() == requested.casefold():
                name_matches.append((agent_instance, agent))
        for label, agent_instance, agent in labeled_candidates:
            if label == requested:
                return agent_instance, agent
        if len(name_matches) == 1:
            return name_matches[0]
        if len(name_matches) > 1:
            available = ", ".join(label for label, _, _ in labeled_candidates) or "none"
            raise LookupError(
                f"Agent name '{requested}' is ambiguous in conversation {conversation_id}. "
                f"Use one of: {available}."
            )
        available = ", ".join(label for label, _, _ in labeled_candidates) or "none"
        raise LookupError(
            f"Unknown agent target '{requested}' in conversation {conversation_id}. "
            f"Available targets: {available}."
        )

    @staticmethod
    def _resolve_caller_agent_instance(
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
        if agent_instances:
            return agent_instances[0]
        raise LookupError(f"Conversation {conversation_id} has no available agent instance.")

    @staticmethod
    def _target_agent_label(agent_name: str, agent_instance_id: int) -> str:
        return f"{agent_name.strip() or 'Agent'} [instance:{agent_instance_id}]"

    @staticmethod
    def _compose_addressed_message(
        *,
        source_conversation_title: str,
        source_path_label: str,
        caller_agent_name: str,
        target_agent_name: str,
        human_name: str,
        task_text: str,
        reply_instruction: str = "",
    ) -> str:
        if target_agent_name == ADDRESS_ALL_TARGET:
            addressed = "everyone here"
            opening = (
                f"@all, I need focused input for a question from {human_name or 'the user'} "
                f"in {source_conversation_title}."
            )
        else:
            addressed = target_agent_name
            opening = (
                f"{target_agent_name}, I need your help with a question from {human_name or 'the user'} "
                f"in {source_conversation_title}."
            )
        lines = [
            opening,
            "",
            f"Source room: {source_path_label}",
            f"Asked by: {caller_agent_name}",
            f"Addressed to: {addressed}",
        ]
        if reply_instruction.strip():
            lines.extend(["", reply_instruction.strip()])
        lines.extend(["", task_text.strip()])
        return "\n".join(lines).strip()


__all__ = ["ADDRESS_ALL_TARGET", "AgentAddressService"]
