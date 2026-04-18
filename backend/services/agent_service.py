from __future__ import annotations

from backend.data.repositories.agent_repository import AgentRepository
from backend.models.agent import Agent


class AgentService:
    def __init__(self, agent_repository: AgentRepository) -> None:
        self._agent_repository = agent_repository

    def list_agents(self, *, include_archived: bool = False) -> list[Agent]:
        return self._agent_repository.list_all(include_archived=include_archived)

    def get_agent(self, agent_id: int) -> Agent | None:
        return self._agent_repository.get(agent_id)

    def get_agent_by_name(self, name: str, *, include_archived: bool = False) -> Agent | None:
        return self._agent_repository.get_by_name(name, include_archived=include_archived)

    def ensure_default_agent(self) -> Agent:
        return self._agent_repository.ensure_default_agent()

    def create_agent(
        self,
        *,
        name: str,
        description: str = "",
        model: str | None = None,
        response_profile: str | None = None,
        reasoning_effort: str | None = None,
        instruction_text: str = "",
        instruction_mode: str = "append",
        temperature: float | None = None,
        context_window: int | None = None,
    ) -> Agent:
        return self._agent_repository.create(
            name=name,
            description=description,
            model=model,
            response_profile=response_profile,
            reasoning_effort=reasoning_effort,
            instruction_text=instruction_text,
            instruction_mode=instruction_mode,
            temperature=temperature,
            context_window=context_window,
        )

    def update_agent(
        self,
        agent_id: int,
        *,
        name: str,
        description: str,
        model: str | None,
        response_profile: str | None,
        reasoning_effort: str | None,
        instruction_text: str,
        instruction_mode: str,
        temperature: float | None,
        context_window: int | None,
        archived: bool,
    ) -> Agent:
        current = self._agent_repository.get(agent_id)
        if current is None:
            raise LookupError(f"Agent {agent_id} was not found")
        if current.builtin_key:
            archived = False
        return self._agent_repository.update(
            agent_id,
            name=name,
            description=description,
            model=model,
            response_profile=response_profile,
            reasoning_effort=reasoning_effort,
            instruction_text=instruction_text,
            instruction_mode=instruction_mode,
            temperature=temperature,
            context_window=context_window,
            archived=archived,
        )

    def archive_agent(self, agent_id: int, *, archived: bool = True) -> Agent:
        current = self._agent_repository.get(agent_id)
        if current is None:
            raise LookupError(f"Agent {agent_id} was not found")
        if current.builtin_key:
            raise ValueError("Built-in agents cannot be archived.")
        return self._agent_repository.archive(agent_id, archived=archived)
