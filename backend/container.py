from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from app.config import get_app_paths
from data.db import Database, DatabaseConfig
from data.repositories.agent_instance_repository import AgentInstanceRepository
from data.repositories.agent_repository import AgentRepository
from data.repositories.app_settings_repository import AppSettingsRepository
from data.repositories.change_event_repository import ChangeEventRepository
from data.repositories.conversation_repository import ConversationRepository
from data.repositories.message_repository import MessageRepository
from data.repositories.project_repository import ProjectRepository
from data.repositories.tool_request_repository import ToolRequestRepository
from data.repositories.tree_repository import TreeRepository
from services.agent_address_service import AgentAddressService
from services.agent_consult_service import AgentConsultService
from services.agent_service import AgentService
from services.chat_session_service import ChatSessionService
from services.conversation_service import ConversationService
from services.tool_request_service import ToolRequestService
from services.workspace_service import WorkspaceService
from llm_backends.base import LLMProvider
from llm_backends.factory import ProviderConfig, build_provider

from .shared_settings import BackendSettingsService


@dataclass(slots=True)
class BackendServices:
    database: Database
    llm_provider: LLMProvider
    settings_repository: AppSettingsRepository
    change_event_repository: ChangeEventRepository
    settings_service: BackendSettingsService
    agent_repository: AgentRepository
    agent_instance_repository: AgentInstanceRepository
    agent_service: AgentService
    agent_address_service: AgentAddressService
    agent_consult_service: AgentConsultService
    project_repository: ProjectRepository
    tree_repository: TreeRepository
    conversation_repository: ConversationRepository
    message_repository: MessageRepository
    tool_request_repository: ToolRequestRepository
    workspace_service: WorkspaceService
    conversation_service: ConversationService
    chat_session_service: ChatSessionService
    tool_request_service: ToolRequestService


def build_backend_services(
    database_path: Path | None = None,
    database_config: DatabaseConfig | None = None,
    provider_config: ProviderConfig | None = None,
) -> BackendServices:
    config = database_config
    if config is None:
        config = DatabaseConfig.sqlite(database_path or get_app_paths().database_path)
    database = Database(config)
    database.initialize()
    llm_provider = build_provider(provider_config)

    settings_repository = AppSettingsRepository(database)
    change_event_repository = ChangeEventRepository(database)
    settings_service = BackendSettingsService(settings_repository)
    agent_repository = AgentRepository(database)
    agent_instance_repository = AgentInstanceRepository(database)
    agent_service = AgentService(agent_repository)
    project_repository = ProjectRepository(database)
    tree_repository = TreeRepository(database)
    conversation_repository = ConversationRepository(database)
    message_repository = MessageRepository(database)
    tool_request_repository = ToolRequestRepository(database)

    workspace_service = WorkspaceService(
        agent_repository,
        agent_instance_repository,
        settings_repository,
        project_repository,
        tree_repository,
        conversation_repository,
        message_repository,
        settings_service,
    )
    conversation_service = ConversationService(
        agent_repository,
        agent_instance_repository,
        conversation_repository,
        message_repository,
        tree_repository,
        project_repository,
        settings_service,
        llm_provider=llm_provider,
    )
    agent_address_service = AgentAddressService(
        agent_service,
        conversation_service,
        workspace_service,
        settings_service,
        message_repository,
        conversation_repository,
    )
    agent_consult_service = AgentConsultService(
        agent_service,
        conversation_service,
        settings_service,
        llm_provider,
    )
    chat_session_service = ChatSessionService(
        conversation_repository,
        message_repository,
        conversation_service,
        settings_service,
        llm_provider,
    )
    tool_request_service = ToolRequestService(
        tool_request_repository,
        conversation_repository,
        tree_repository,
    )

    return BackendServices(
        database=database,
        llm_provider=llm_provider,
        settings_repository=settings_repository,
        change_event_repository=change_event_repository,
        settings_service=settings_service,
        agent_repository=agent_repository,
        agent_instance_repository=agent_instance_repository,
        agent_service=agent_service,
        agent_address_service=agent_address_service,
        agent_consult_service=agent_consult_service,
        project_repository=project_repository,
        tree_repository=tree_repository,
        conversation_repository=conversation_repository,
        message_repository=message_repository,
        tool_request_repository=tool_request_repository,
        workspace_service=workspace_service,
        conversation_service=conversation_service,
        chat_session_service=chat_session_service,
        tool_request_service=tool_request_service,
    )
