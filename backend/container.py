from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from lib.workspace_paths import get_app_paths
from backend.data.db import Database, DatabaseConfig
from backend.data.repositories.agent_instance_repository import AgentInstanceRepository
from backend.data.repositories.agent_conversation_membership_repository import AgentConversationMembershipRepository
from backend.data.repositories.agent_repository import AgentRepository
from backend.data.repositories.agent_response_request_repository import AgentResponseRequestRepository
from backend.data.repositories.agent_speaking_permission_repository import AgentSpeakingPermissionRepository
from backend.data.repositories.app_settings_repository import AppSettingsRepository
from backend.data.repositories.change_event_repository import ChangeEventRepository
from backend.data.repositories.conversation_summary_repository import ConversationSummaryRepository
from backend.data.repositories.conversation_context_repository import ConversationContextRepository
from backend.data.repositories.conversation_repository import ConversationRepository
from backend.data.repositories.conversation_subscription_repository import ConversationSubscriptionRepository
from backend.data.repositories.identity_repository import IdentityRepository
from backend.data.repositories.message_repository import MessageRepository
from backend.data.repositories.project_repository import ProjectRepository
from backend.data.repositories.tool_request_repository import ToolRequestRepository
from backend.data.repositories.tree_repository import TreeRepository
from backend.data.repositories.user_repository import UserRepository
from backend.auth_service import AuthService
from backend.services.agent_address_service import AgentAddressService
from backend.services.agent_consult_service import AgentConsultService
from backend.services.agent_service import AgentService
from backend.services.chat_session_service import ChatSessionService
from backend.services.conversation_service import ConversationService
from backend.services.tool_request_service import ToolRequestService
from backend.services.workspace_service import WorkspaceService
from llm_backends.base import LLMProvider
from llm_backends.factory import ProviderConfig, build_provider

from .shared_settings import BackendSettingsService


@dataclass(slots=True)
class BackendServices:
    database: Database
    llm_provider: LLMProvider
    user_repository: UserRepository
    auth_service: AuthService
    settings_repository: AppSettingsRepository
    change_event_repository: ChangeEventRepository
    settings_service: BackendSettingsService
    agent_repository: AgentRepository
    agent_conversation_membership_repository: AgentConversationMembershipRepository
    agent_instance_repository: AgentInstanceRepository
    agent_response_request_repository: AgentResponseRequestRepository
    agent_speaking_permission_repository: AgentSpeakingPermissionRepository
    agent_service: AgentService
    agent_address_service: AgentAddressService
    agent_consult_service: AgentConsultService
    project_repository: ProjectRepository
    tree_repository: TreeRepository
    conversation_repository: ConversationRepository
    conversation_subscription_repository: ConversationSubscriptionRepository
    identity_repository: IdentityRepository
    conversation_context_repository: ConversationContextRepository
    conversation_summary_repository: ConversationSummaryRepository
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
    *,
    sqlite_allow_all_logins: bool = False,
    no_auth: bool = False,
) -> BackendServices:
    config = database_config
    if config is None:
        config = DatabaseConfig.sqlite(database_path or get_app_paths().database_path)
    database = Database(config)
    database.initialize()
    llm_provider = build_provider(provider_config)

    user_repository = UserRepository(database)
    auth_service = AuthService(
        user_repository,
        database_backend=database.backend,
        sqlite_allow_all_logins=sqlite_allow_all_logins,
    )
    auth_service.set_no_auth(no_auth)
    settings_repository = AppSettingsRepository(database)
    change_event_repository = ChangeEventRepository(database)
    agent_repository = AgentRepository(database)
    agent_conversation_membership_repository = AgentConversationMembershipRepository(database)
    agent_instance_repository = AgentInstanceRepository(database)
    agent_response_request_repository = AgentResponseRequestRepository(database)
    agent_speaking_permission_repository = AgentSpeakingPermissionRepository(database)
    agent_service = AgentService(agent_repository)
    project_repository = ProjectRepository(database)
    settings_service = BackendSettingsService(settings_repository, user_repository, project_repository)
    tree_repository = TreeRepository(database)
    conversation_repository = ConversationRepository(database)
    conversation_subscription_repository = ConversationSubscriptionRepository(database)
    identity_repository = IdentityRepository(database)
    conversation_context_repository = ConversationContextRepository(database)
    conversation_summary_repository = ConversationSummaryRepository(database)
    message_repository = MessageRepository(database)
    tool_request_repository = ToolRequestRepository(database)

    workspace_service = WorkspaceService(
        database,
        agent_repository,
        agent_instance_repository,
        settings_repository,
        project_repository,
        tree_repository,
        conversation_repository,
        conversation_subscription_repository,
        message_repository,
        settings_service,
    )
    conversation_service = ConversationService(
        database,
        agent_repository,
        agent_instance_repository,
        conversation_repository,
        conversation_summary_repository,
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
        conversation_summary_repository,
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
        user_repository=user_repository,
        auth_service=auth_service,
        settings_repository=settings_repository,
        change_event_repository=change_event_repository,
        settings_service=settings_service,
        agent_repository=agent_repository,
        agent_conversation_membership_repository=agent_conversation_membership_repository,
        agent_instance_repository=agent_instance_repository,
        agent_response_request_repository=agent_response_request_repository,
        agent_speaking_permission_repository=agent_speaking_permission_repository,
        agent_service=agent_service,
        agent_address_service=agent_address_service,
        agent_consult_service=agent_consult_service,
        project_repository=project_repository,
        tree_repository=tree_repository,
        conversation_repository=conversation_repository,
        conversation_subscription_repository=conversation_subscription_repository,
        identity_repository=identity_repository,
        conversation_context_repository=conversation_context_repository,
        conversation_summary_repository=conversation_summary_repository,
        message_repository=message_repository,
        tool_request_repository=tool_request_repository,
        workspace_service=workspace_service,
        conversation_service=conversation_service,
        chat_session_service=chat_session_service,
        tool_request_service=tool_request_service,
    )
