from __future__ import annotations

from dataclasses import replace
from typing import Any

from backend.auth import get_current_user
from backend.data.db import Database
from backend.data.repositories.agent_instance_repository import AgentInstanceRepository
from backend.data.repositories.agent_repository import AgentRepository
from backend.data.repositories.app_settings_repository import AppSettingsRepository
from backend.data.repositories.conversation_repository import ConversationRepository
from backend.data.repositories.conversation_subscription_repository import ConversationSubscriptionRepository
from backend.data.repositories.message_repository import MessageRepository
from backend.data.repositories.project_repository import ProjectRepository
from backend.data.repositories.tree_repository import TreeRepository
from backend.models.category_settings import CategorySettings
from backend.models.conversation import Conversation
from backend.models.project import Project
from backend.models.tree_node import TreeNode
from backend.shared_settings import BackendSettingsService
from backend.services.workspace_access import (
    PERSONAL_PROJECT_NAME,
    TOP_PROJECT_NAME,
    WorkspaceAccessPolicy,
    is_personal_project_name,
    is_top_project_name,
    user_owns_personal_project,
)
from lib.local_aliases import LOCAL_ALIAS_METADATA_KEY, local_alias_metadata
from lib.node_refs import (
    NodeRef,
    backend_authority,
    format_node_ref,
    parse_node_ref,
    qualify_node_id,
)
from lib.remote_aliases import REMOTE_ALIAS_METADATA_KEY, remote_alias_metadata
from lib.runtime_config import BACKEND_CONNECT_TIMEOUT_SECONDS
from lib.workspace_protocol.codec import workspace_browse_result_from_dict
from lib.workspace_protocol.contracts import (
    CategoryDropOptions,
    CategorySummary,
    MoveTarget,
    ProjectSummary,
    WorkspaceBrowseEntry,
    WorkspaceBrowseResult,
    WorkspaceSnapshot,
)
from lib.workspace_protocol.entities import RemoteAlias
from lib.workspace_transport.http_common import HTTPWorkspaceClientCore


REMOTE_ALIAS_LOAD_TIMEOUT_SECONDS = max(3.0, BACKEND_CONNECT_TIMEOUT_SECONDS * 2)


class WorkspaceService:
    def __init__(
        self,
        database: Database,
        agent_repository: AgentRepository,
        agent_instance_repository: AgentInstanceRepository,
        app_settings_repository: AppSettingsRepository,
        project_repository: ProjectRepository,
        tree_repository: TreeRepository,
        conversation_repository: ConversationRepository,
        conversation_subscription_repository: ConversationSubscriptionRepository,
        message_repository: MessageRepository,
        settings_service: BackendSettingsService,
    ) -> None:
        self._database = database
        self._agent_repository = agent_repository
        self._agent_instance_repository = agent_instance_repository
        self._app_settings_repository = app_settings_repository
        self._project_repository = project_repository
        self._tree_repository = tree_repository
        self._conversation_repository = conversation_repository
        self._conversation_subscription_repository = conversation_subscription_repository
        self._message_repository = message_repository
        self._settings_service = settings_service

    def load_workspace(self) -> WorkspaceSnapshot:
        projects, tree_nodes = self._visible_workspace(ensure_personal_project=True)
        tree_nodes = self._tree_nodes_with_remote_alias_mounts(tree_nodes)
        tree_nodes = self._tree_nodes_with_subscriptions(tree_nodes)
        active_tree_node_ids = {node.id for node in tree_nodes}
        conversations = [
            conversation
            for conversation in self._conversation_repository.list_all(include_archived=False)
            if conversation.tree_node_id in active_tree_node_ids
        ]
        conversations_by_tree_node = {conversation.tree_node_id: conversation for conversation in conversations}
        return WorkspaceSnapshot(projects=projects, tree_nodes=tree_nodes, conversations_by_tree_node=conversations_by_tree_node)

    def get_state_token(self) -> str:
        settings_count, settings_updated_at = self._app_settings_repository.get_state_summary()
        projects, tree_nodes = self._visible_workspace(ensure_personal_project=True)
        project_count = len(projects)
        project_updated_at = max((project.updated_at for project in projects), default="")
        tree_count = len(tree_nodes)
        tree_updated_at = max((node.updated_at for node in tree_nodes), default="")
        current_user_id = self._settings_service.get_current_user_id()
        subscription_count = 0
        subscription_updated_at = ""
        if current_user_id is not None:
            subscription_by_node = self._conversation_subscription_repository.list_for_user(current_user_id)
            subscription_count = len(subscription_by_node)
            subscription_updated_at = max((item.updated_at for item in subscription_by_node.values()), default="")
        agent_count, agent_updated_at = self._agent_repository.get_state_summary()
        return "|".join(
            [
                f"user:{current_user_id or ''}",
                f"settings:{settings_count}:{settings_updated_at}",
                f"projects:{project_count}:{project_updated_at}",
                f"tree:{tree_count}:{tree_updated_at}",
                f"subscriptions:{subscription_count}:{subscription_updated_at}",
                f"agents:{agent_count}:{agent_updated_at}",
            ]
        )

    def create_project(
        self,
        name: str,
        description: str,
        *,
        default_model: str | None = None,
        default_response_profile: str | None = None,
        default_reasoning_effort: str | None = None,
        instruction_text: str | None = None,
        instruction_mode: str | None = None,
        default_temperature: float | None = None,
        inherit_by_default: bool | None = None,
        archived: bool = False,
    ) -> tuple[Project, TreeNode]:
        del archived
        top_project, top_root = self._ensure_top_project()
        metadata: dict[str, Any] = {
            "inherit_by_default": bool(inherit_by_default) if inherit_by_default is not None else True,
        }
        current_user_id = self._settings_service.get_current_user_id()
        if current_user_id is not None:
            metadata["created_by_user_id"] = current_user_id
        settings = CategorySettings(
            description=description.strip(),
            default_model=default_model,
            default_response_profile=default_response_profile,
            default_reasoning_effort=default_reasoning_effort,
            instruction_text=(instruction_text or "").strip(),
            instruction_mode=instruction_mode or "inherit",
            default_temperature=default_temperature,
            can_read_parent_memories=True,
            additional_metadata=metadata,
        )
        node = self._tree_repository.create(
            project_id=top_project.id,
            parent_id=top_root.id,
            node_type="category",
            title=name.strip() or "Untitled",
            metadata_json=settings.to_metadata_json(),
        )
        return top_project, node

    def _create_project_record(
        self,
        *,
        name: str,
        description: str,
        created_by_user_id: int | None,
        default_model: str | None = None,
        default_response_profile: str | None = None,
        default_reasoning_effort: str | None = None,
        instruction_text: str | None = None,
        instruction_mode: str | None = None,
        default_temperature: float | None = None,
        inherit_by_default: bool | None = None,
        archived: bool = False,
    ) -> tuple[Project, TreeNode]:
        global_settings = self._settings_service.get_global_settings()
        project = self._project_repository.create(
            name=name.strip() or "Untitled Project",
            description=description.strip(),
            created_by_user_id=created_by_user_id,
            default_model=default_model if default_model is not None else global_settings.default_model,
            default_response_profile=(
                default_response_profile
                if default_response_profile is not None
                else global_settings.default_response_profile
            ),
            default_reasoning_effort=(
                default_reasoning_effort
                if default_reasoning_effort is not None
                else global_settings.default_reasoning_effort
            ),
            instruction_text=instruction_text if instruction_text is not None else "",
            instruction_mode=instruction_mode or "inherit",
            default_temperature=default_temperature
            if default_temperature is not None
            else global_settings.default_temperature,
            inherit_by_default=(
                inherit_by_default
                if inherit_by_default is not None
                else global_settings.new_conversation_inherits_project_settings
            ),
            archived=archived,
        )
        root_node = self._tree_repository.create(
            project_id=project.id,
            parent_id=None,
            node_type="project",
            title=project.name,
            metadata_json={"description": project.description},
        )
        return project, root_node

    def update_project_settings(
        self,
        project_id: int,
        *,
        name: str,
        description: str,
        default_model: str | None,
        default_response_profile: str | None,
        default_reasoning_effort: str | None,
        instruction_text: str,
        instruction_mode: str,
        default_temperature: float | None,
        inherit_by_default: bool,
        archived: bool,
    ) -> tuple[Project, TreeNode]:
        current = self._project_repository.get(project_id)
        if current is None:
            raise LookupError(f"Project {project_id} was not found")
        is_top_project = is_top_project_name(current.name)
        if is_top_project:
            name = TOP_PROJECT_NAME
            archived = False
        else:
            self._require_personal_project(project_id)
            if not is_personal_project_name(name):
                raise PermissionError("The personal project must remain named 'Me'.")
            if archived:
                raise PermissionError("The personal project cannot be archived.")
            name = PERSONAL_PROJECT_NAME
        project = self._project_repository.update(
            project_id,
            name=name,
            description=description.strip(),
            default_model=default_model,
            default_response_profile=default_response_profile,
            default_reasoning_effort=default_reasoning_effort,
            instruction_text=instruction_text,
            instruction_mode=instruction_mode,
            default_temperature=default_temperature,
            inherit_by_default=inherit_by_default,
            archived=archived,
        )
        root_node = self._tree_repository.get_project_root(project_id)
        if root_node is None:
            raise LookupError(f"Project {project_id} has no tree root")
        root_node = self._tree_repository.update_title(root_node.id, project.name)
        root_metadata = dict(root_node.metadata_json)
        root_metadata["description"] = project.description
        if is_top_project:
            root_metadata["hidden"] = True
        root_node = self._tree_repository.update_metadata(root_node.id, root_metadata)
        return project, root_node

    def create_category(
        self,
        selected_node_id: int,
        *,
        title: str,
        description: str = "",
        default_model: str | None = None,
        default_response_profile: str | None = None,
        default_reasoning_effort: str | None = None,
        instruction_text: str = "",
        instruction_mode: str = "inherit",
        default_temperature: float | None = None,
        can_read_parent_memories: bool = True,
        additional_metadata: dict[str, Any] | None = None,
    ) -> TreeNode:
        parent_node = (
            self._require_root_category_parent()
            if self._is_root_parent_id(selected_node_id)
            else self._require_container_node(selected_node_id)
        )
        settings = CategorySettings(
            description=description.strip(),
            default_model=default_model,
            default_response_profile=default_response_profile,
            default_reasoning_effort=default_reasoning_effort,
            instruction_text=instruction_text.strip(),
            instruction_mode=instruction_mode,
            default_temperature=default_temperature,
            can_read_parent_memories=can_read_parent_memories,
            additional_metadata=additional_metadata or {},
        )
        return self._tree_repository.create(
            project_id=parent_node.project_id,
            parent_id=parent_node.id,
            node_type="category",
            title=title.strip() or "New Category",
            metadata_json=settings.to_metadata_json(),
        )

    def create_remote_alias(
        self,
        parent_node_id: int,
        *,
        title: str,
        host: str,
        port: int,
        remote_node_id: str = "/",
        label: str = "",
    ) -> TreeNode:
        parent_node = (
            self._require_root_category_parent()
            if self._is_root_parent_id(parent_node_id)
            else self._require_container_node(parent_node_id)
        )
        metadata = {
            REMOTE_ALIAS_METADATA_KEY: remote_alias_metadata(
                host,
                port,
                remote_node_id,
                label or title,
            ),
            "read_only": True,
        }
        return self._tree_repository.create(
            project_id=parent_node.project_id,
            parent_id=parent_node.id,
            node_type="remote_alias",
            title=title.strip() or label.strip() or f"{host}:{port}",
            metadata_json=metadata,
        )

    def create_local_alias(self, parent_node_id: int, target_node_id: int, *, title: str | None = None) -> TreeNode:
        parent_node = self._require_container_node(parent_node_id, resolve_alias=False)
        target_node = self.get_node(target_node_id)
        if target_node is None or not target_node.can_have_children:
            raise LookupError(f"Container node {target_node_id} was not found")
        if not self._node_has_effective_right(target_node, "browse"):
            raise PermissionError("You do not have access to this category.")
        alias_title = str(title or target_node.title or "Alias").strip() or "Alias"
        metadata = {
            LOCAL_ALIAS_METADATA_KEY: local_alias_metadata(
                target_node.id,
                target_node.stable_id,
                alias_title,
            )
        }
        return self._tree_repository.create(
            project_id=parent_node.project_id,
            parent_id=parent_node.id,
            node_type="category",
            title=alias_title,
            metadata_json=metadata,
        )

    def create_conversation_with_project_defaults(
        self,
        selected_node_id: int,
        *,
        title: str = "New Chat",
    ) -> tuple[TreeNode, Conversation]:
        parent_node = self._require_container_node(selected_node_id)
        project = self.get_project(parent_node.project_id)
        if project is None:
            raise LookupError(f"Project {parent_node.project_id} was not found")

        return self._create_conversation_record(
            parent_node=parent_node,
            title=title,
            model_override=None,
            response_profile_override=None,
            reasoning_effort_override=None,
            instruction_override=None,
            temperature_override=None,
            inherits_project_defaults=True,
            allow_remote_file_tools=False,
        )

    def create_conversation(
        self,
        selected_node_id: int,
        title: str,
        *,
        model: str,
        response_profile: str | None = None,
        reasoning_effort: str | None = None,
        system_prompt: str = "",
        temperature: float | None = None,
    ) -> tuple[TreeNode, Conversation]:
        del model, response_profile, reasoning_effort, system_prompt, temperature
        parent_node = self._require_container_node(selected_node_id)
        return self._create_conversation_record(
            parent_node=parent_node,
            title=title,
            model_override=None,
            response_profile_override=None,
            reasoning_effort_override=None,
            instruction_override=None,
            temperature_override=None,
            inherits_project_defaults=True,
            allow_remote_file_tools=False,
        )

    def rename_project(self, project_id: int, name: str, description: str) -> tuple[Project, TreeNode]:
        current = self._project_repository.get(project_id)
        if current is None:
            raise LookupError(f"Project {project_id} was not found")
        return self.update_project_settings(
            project_id,
            name=name,
            description=description,
            default_model=current.default_model,
            default_response_profile=current.default_response_profile,
            default_reasoning_effort=current.default_reasoning_effort,
            instruction_text=current.instruction_text,
            instruction_mode=current.instruction_mode,
            default_temperature=current.default_temperature,
            inherit_by_default=current.inherit_by_default,
            archived=current.archived,
        )

    def update_category_settings(
        self,
        node_id: int,
        *,
        title: str,
        description: str,
        default_model: str | None,
        default_response_profile: str | None,
        default_reasoning_effort: str | None,
        instruction_text: str,
        instruction_mode: str,
        default_temperature: float | None,
        can_read_parent_memories: bool,
    ) -> TreeNode:
        node = self._require_node_right(node_id, "write")
        if node is None or node.node_type != "category":
            raise LookupError(f"Category node {node_id} was not found")
        if node.local_alias is not None:
            raise ValueError("Aliases use the target category settings.")
        current_settings = CategorySettings.from_metadata_json(node.metadata_json)
        node = self._tree_repository.update_title(node_id, title.strip() or "New Category")
        updated_settings = CategorySettings(
            description=description.strip(),
            default_model=default_model,
            default_response_profile=default_response_profile,
            default_reasoning_effort=default_reasoning_effort,
            instruction_text=instruction_text.strip(),
            instruction_mode=instruction_mode,
            default_temperature=default_temperature,
            can_read_parent_memories=can_read_parent_memories,
            additional_metadata=current_settings.additional_metadata,
        )
        return self._tree_repository.update_metadata(node.id, updated_settings.to_metadata_json())

    def rename_conversation(self, conversation_id: int, title: str) -> Conversation:
        self._require_conversation_right(conversation_id, "write")
        conversation = self._conversation_repository.update_title(conversation_id, title)
        self._tree_repository.update_title(conversation.tree_node_id, conversation.title)
        return conversation

    def move_node(self, node_id: int, new_parent_id: int) -> TreeNode:
        node = self._require_movable_node(node_id)
        new_parent = self._require_move_destination(new_parent_id)
        if node.project_id != new_parent.project_id:
            raise ValueError("Nodes can only be moved within the same project.")
        if new_parent.id == node.parent_id:
            current = self._tree_repository.get(node.id)
            if current is None:
                raise LookupError(f"Tree node {node.id} was not found")
            return current
        if node.can_have_children and self._is_descendant(candidate_id=new_parent.id, ancestor_id=node.id):
            raise ValueError("A container node cannot be moved into itself or one of its descendants.")
        return self._tree_repository.update_parent(node.id, new_parent.id)

    def set_node_hidden(self, node_id: int, hidden: bool) -> TreeNode:
        node = self._require_node_right(node_id, "write")
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        if node.node_type == "project":
            raise ValueError("Workspace roots cannot be hidden.")
        metadata = dict(node.metadata_json or {})
        if hidden:
            metadata["hidden"] = True
        else:
            metadata.pop("hidden", None)
        return self._tree_repository.update_metadata(node.id, metadata)

    def get_category_drop_options(self, node_id: int, target_parent_id: int) -> CategoryDropOptions:
        node = self.get_node(node_id)
        target_parent = self.get_node(target_parent_id)
        move_parent = target_parent
        if target_parent is not None:
            try:
                move_parent = self._resolve_local_alias_target(target_parent)
            except LookupError:
                move_parent = None
        can_alias = False
        can_move = False
        if (
            node is not None
            and target_parent is not None
            and node.can_have_children
            and target_parent.can_have_children
            and node.id != target_parent.id
        ):
            can_alias = self._node_has_effective_right(node, "browse") and self._node_has_effective_right(
                target_parent,
                "write",
            )
            can_move = (
                move_parent is not None
                and node.project_id == move_parent.project_id
                and self._node_has_effective_right(node, "write")
                and self._node_has_effective_right(move_parent, "write")
                and not self._is_descendant(candidate_id=move_parent.id, ancestor_id=node.id)
            )
        return CategoryDropOptions(
            source_node_id=node_id,
            target_parent_id=target_parent_id,
            can_move=can_move,
            can_alias=can_alias,
        )

    def list_move_targets(self, node_id: int) -> list[MoveTarget]:
        node = self._require_movable_node(node_id)
        tree_nodes = [
            item
            for item in self._tree_repository.list_all(include_archived_conversations=False)
            if item.project_id == node.project_id
        ]
        invalid_ids = {node.id}
        if node.can_have_children:
            invalid_ids.update(self._collect_descendant_ids(node.id, tree_nodes))

        targets: list[MoveTarget] = []
        for candidate in tree_nodes:
            if not candidate.can_have_children:
                continue
            if candidate.id in invalid_ids or candidate.id == node.parent_id:
                continue
            if self._is_hidden_top_root(candidate):
                label = "Workspace root"
            else:
                label = " / ".join(item.title for item in self.get_node_path(candidate.id))
            if candidate.node_type == "project" and not self._is_hidden_top_root(candidate):
                label = f"{label} (workspace root)"
            targets.append(MoveTarget(node_id=candidate.id, node_type=candidate.node_type, path_label=label))
        return sorted(targets, key=lambda item: item.path_label.lower())

    def delete_or_archive_node(self, node_id: int) -> None:
        node = self._tree_repository.get(node_id)
        if node is None:
            return
        self._require_node_right(node.id, "write")
        if node.is_conversation:
            conversation = self._conversation_repository.get_by_tree_node_id(node_id)
            if conversation is not None:
                self._conversation_repository.archive(conversation.id, True)
            return
        if node.node_type == "project":
            raise PermissionError("The personal project cannot be archived.")
        self._tree_repository.delete_subtree(node_id)

    def get_node(self, node_id: int) -> TreeNode | None:
        node = self._tree_repository.get(node_id)
        if node is None:
            return None
        _, visible_nodes = self._visible_workspace(ensure_personal_project=False)
        if node.id not in {item.id for item in visible_nodes}:
            return None
        return node

    def get_project(self, project_id: int) -> Project | None:
        project = self._project_repository.get(project_id)
        if project is None:
            return None
        visible_projects, _ = self._visible_workspace(ensure_personal_project=False)
        if project.id not in {item.id for item in visible_projects}:
            return None
        return project

    def get_conversation_for_node(self, node_id: int) -> Conversation | None:
        node = self.get_node(node_id)
        if node is None:
            return None
        return self._conversation_repository.get_by_tree_node_id(node_id)

    def set_conversation_subscription(
        self,
        conversation_id: int,
        *,
        subscribed: bool,
        identity_id: int | None = None,
        current_event_id: int = 0,
    ):
        conversation = self._require_conversation_right(conversation_id, "browse")
        user_id = self._require_current_user_id()
        return self._conversation_subscription_repository.set_subscribed(
            node_id=int(conversation.tree_node_id),
            user_id=user_id,
            identity_id=identity_id,
            subscribed=bool(subscribed),
            current_event_id=current_event_id,
        )

    def mark_conversation_seen(self, conversation_id: int):
        conversation = self._require_conversation_right(conversation_id, "browse")
        user_id = self._settings_service.get_current_user_id()
        if user_id is None:
            return None
        return self._conversation_subscription_repository.mark_seen(
            node_id=int(conversation.tree_node_id),
            user_id=user_id,
        )

    def get_node_path(self, node_id: int) -> list[TreeNode]:
        path: list[TreeNode] = []
        current = self.get_node(node_id)
        while current is not None:
            if not self._is_hidden_top_root(current):
                path.append(current)
            if current.parent_id is None:
                break
            current = self._tree_repository.get(current.parent_id)
        return list(reversed(path))

    def list_channels(self, path: str | None = None) -> WorkspaceBrowseResult:
        requested_path = str(path or "/").strip() or "/"
        _, tree_nodes = self._visible_workspace(ensure_personal_project=True)
        tree_nodes = self._tree_nodes_with_remote_alias_mounts(tree_nodes)
        tree_nodes = self._tree_nodes_with_subscriptions(tree_nodes)
        active_tree_node_ids = {node.id for node in tree_nodes}
        conversations = [
            conversation
            for conversation in self._conversation_repository.list_all(include_archived=False)
            if conversation.tree_node_id in active_tree_node_ids
        ]
        conversations_by_tree_node = {conversation.tree_node_id: conversation for conversation in conversations}
        children_by_parent: dict[int, list[TreeNode]] = {}
        for node in tree_nodes:
            if node.parent_id is None:
                continue
            children_by_parent.setdefault(node.parent_id, []).append(node)
        for children in children_by_parent.values():
            children.sort(key=self._browse_sort_key)

        visible_node_ids = {node.id for node in tree_nodes}
        root_nodes = sorted(
            [
                node
                for node in tree_nodes
                if node.parent_id is None or node.parent_id not in visible_node_ids
            ],
            key=self._browse_sort_key,
        )
        segments = self._split_browse_path(requested_path)
        if not segments:
            return WorkspaceBrowseResult(
                requested_path=requested_path,
                resolved_path="/",
                current_node_id=None,
                current_node_type="root",
                entries=[
                    self._make_browse_entry(
                        node,
                        child_count=len(children_by_parent.get(node.id, [])),
                        conversation=None,
                    )
                    for node in root_nodes
                ],
            )

        current = self._resolve_named_child(
            segments[0],
            root_nodes,
            full_path=requested_path,
            container_label="/",
        )
        for segment in segments[1:]:
            if not current.can_have_children and current.remote_alias is None:
                raise LookupError(f"Path '{requested_path}' cannot descend into '{current.title}'.")
            container_path = self._format_tree_path(self.get_node_path(current.id))
            if not container_path:
                container_path = str(current.metadata_json.get("path") or current.title)
            children = children_by_parent.get(current.id, [])
            if self._should_fetch_remote_children_for_browse(current, children):
                children = self.list_node_children(current.id)
                children_by_parent[current.id] = children
            current = self._resolve_named_child(
                segment,
                children,
                full_path=requested_path,
                container_label=container_path,
            )

        entries: list[WorkspaceBrowseEntry] = []
        if current.can_have_children or current.remote_alias is not None:
            child_nodes = children_by_parent.get(current.id, [])
            if self._should_fetch_remote_children_for_browse(current, child_nodes):
                child_nodes = self.list_node_children(current.id)
                children_by_parent[current.id] = child_nodes
            entries = [
                self._make_browse_entry(
                    node,
                    child_count=len(children_by_parent.get(node.id, [])),
                    conversation=conversations_by_tree_node.get(node.id),
                )
                for node in child_nodes
            ]

        resolved_path = self._format_tree_path(self.get_node_path(current.id))
        if not resolved_path:
            resolved_path = str(current.metadata_json.get("path") or current.title)
        return WorkspaceBrowseResult(
            requested_path=requested_path,
            resolved_path=resolved_path,
            current_node_id=current.id,
            current_node_type=current.node_type,
            entries=entries,
        )

    @staticmethod
    def _should_fetch_remote_children_for_browse(node: TreeNode, children: list[TreeNode]) -> bool:
        if node.remote_alias is not None:
            return not children
        if not node.can_have_children:
            return False
        if not (node.metadata_json.get("connector") or node.metadata_json.get("remote_authority")):
            return False
        try:
            expected = int(node.metadata_json.get("remote_child_count") or 0)
        except (TypeError, ValueError):
            expected = 0
        return expected > len(children)

    def list_node_children(self, node_id: object) -> list[TreeNode]:
        local_node = self.get_node(node_id) if isinstance(node_id, int) else None
        if local_node is not None and local_node.remote_alias is not None:
            return self._list_remote_alias_children(local_node, local_node.remote_alias)
        if local_node is not None:
            _, tree_nodes = self._visible_workspace(ensure_personal_project=False)
            tree_nodes = self._tree_nodes_with_subscriptions(tree_nodes)
            children = [node for node in tree_nodes if node.parent_id == local_node.id]
            return sorted(children, key=self._browse_sort_key)
        ref = parse_node_ref(node_id)
        mount_node, alias = self._remote_alias_context_for_ref(ref)
        return self._list_remote_ref_children(mount_node, alias, ref)

    def read_file(self, node_id: object, *, max_bytes: int = 65536) -> dict[str, object]:
        if isinstance(node_id, int):
            node = self.get_node(node_id)
            if node is None:
                raise LookupError(f"Tree node {node_id} was not found")
            raise ValueError("Local file nodes do not have a file reader yet.")
        ref = parse_node_ref(node_id)
        _mount_node, alias = self._remote_alias_context_for_ref(ref)
        return self._remote_request(
            alias,
            "workspace.read_file",
            {"node_id": format_node_ref(ref.authority, ref.node_id), "max_bytes": int(max_bytes)},
        )

    def write_file(self, node_id: object, *, content: str, max_bytes: int = 65536) -> dict[str, object]:
        if isinstance(node_id, int):
            node = self.get_node(node_id)
            if node is None:
                raise LookupError(f"Tree node {node_id} was not found")
            raise ValueError("Local file nodes do not have a file writer yet.")
        ref = parse_node_ref(node_id)
        _mount_node, alias = self._require_remote_alias_write(ref)
        return self._remote_request(
            alias,
            "workspace.write_file",
            {
                "node_id": format_node_ref(ref.authority, ref.node_id),
                "content": content,
                "max_bytes": int(max_bytes),
            },
        )

    def create_remote_category(self, parent_node_id: object, *, title: str) -> dict[str, object]:
        ref = parse_node_ref(parent_node_id)
        _mount_node, alias = self._require_remote_alias_write(ref)
        return self._remote_request(
            alias,
            "workspace.create_category",
            {"selected_node_id": format_node_ref(ref.authority, ref.node_id), "title": title},
        )

    def update_remote_category_settings(self, node_id: object, *, title: str) -> dict[str, object]:
        ref = parse_node_ref(node_id)
        _mount_node, alias = self._require_remote_alias_write(ref)
        return self._remote_request(
            alias,
            "workspace.update_category_settings",
            {"node_id": format_node_ref(ref.authority, ref.node_id), "title": title},
        )

    def move_remote_node(self, node_id: object, new_parent_id: object) -> dict[str, object]:
        source_ref = parse_node_ref(node_id)
        target_ref = parse_node_ref(new_parent_id)
        if source_ref.authority != target_ref.authority:
            raise ValueError("Remote nodes can only be moved within the same remote backend.")
        _mount_node, alias = self._require_remote_alias_write(source_ref)
        self._require_remote_alias_write(target_ref)
        return self._remote_request(
            alias,
            "workspace.move_node",
            {
                "node_id": format_node_ref(source_ref.authority, source_ref.node_id),
                "new_parent_id": format_node_ref(target_ref.authority, target_ref.node_id),
            },
        )

    def delete_remote_node(self, node_id: object) -> dict[str, object]:
        ref = parse_node_ref(node_id)
        _mount_node, alias = self._require_remote_alias_write(ref)
        return self._remote_request(
            alias,
            "workspace.delete_node",
            {"node_id": format_node_ref(ref.authority, ref.node_id)},
        )

    def read_interface(self, node_id: object) -> dict[str, object]:
        return self._remote_interface_request(node_id, "workspace.read_interface", {})

    def read_interface_updates(
        self,
        node_id: object,
        *,
        since_state_token: str | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {}
        if since_state_token is not None and str(since_state_token).strip():
            params["since_state_token"] = str(since_state_token)
        if timeout_seconds is not None:
            params["timeout_seconds"] = max(0.0, float(timeout_seconds))
        return self._remote_interface_request(
            node_id,
            "workspace.read_interface_updates",
            params,
            timeout_seconds=timeout_seconds,
        )

    def update_interface(
        self,
        node_id: object,
        *,
        changes: list[dict[str, object]],
        base_state_token: str | None = None,
        client_mutation_id: str | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {"changes": [dict(item) for item in changes]}
        if base_state_token is not None and str(base_state_token).strip():
            params["base_state_token"] = str(base_state_token)
        if client_mutation_id is not None and str(client_mutation_id).strip():
            params["client_mutation_id"] = str(client_mutation_id)
        return self._remote_interface_request(node_id, "workspace.update_interface", params)

    def invoke_interface_action(
        self,
        node_id: object,
        *,
        action_id: str,
        arguments_json: dict[str, object] | None = None,
        base_state_token: str | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "action_id": str(action_id or "").strip(),
            "arguments_json": dict(arguments_json or {}),
        }
        if base_state_token is not None and str(base_state_token).strip():
            params["base_state_token"] = str(base_state_token)
        return self._remote_interface_request(node_id, "workspace.invoke_interface_action", params)

    def begin_interface_upload(
        self,
        node_id: object,
        *,
        field_id: str,
        filename: str,
        size_bytes: int,
        requested_chunk_size: int,
        content_type: str | None = None,
        base_state_token: str | None = None,
        client_upload_id: str | None = None,
        last_modified_ms: int | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "field_id": field_id,
            "filename": filename,
            "size_bytes": int(size_bytes),
            "requested_chunk_size": int(requested_chunk_size),
        }
        if content_type:
            params["content_type"] = content_type
        if base_state_token:
            params["base_state_token"] = base_state_token
        if client_upload_id:
            params["client_upload_id"] = client_upload_id
        if last_modified_ms is not None:
            params["last_modified_ms"] = int(last_modified_ms)
        return self._remote_interface_request(node_id, "workspace.begin_interface_upload", params)

    def upload_interface_file_chunk(
        self,
        node_id: object,
        *,
        field_id: str,
        upload_id: str,
        offset: int,
        sequence: int,
        data_base64: str,
        chunk_byte_length: int,
    ) -> dict[str, object]:
        return self._remote_interface_request(
            node_id,
            "workspace.upload_interface_file_chunk",
            {
                "field_id": field_id,
                "upload_id": upload_id,
                "offset": int(offset),
                "sequence": int(sequence),
                "data_base64": data_base64,
                "chunk_byte_length": int(chunk_byte_length),
            },
        )

    def finish_interface_upload(
        self,
        node_id: object,
        *,
        field_id: str,
        upload_id: str,
        total_bytes: int,
        base_state_token: str | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "field_id": field_id,
            "upload_id": upload_id,
            "total_bytes": int(total_bytes),
        }
        if base_state_token:
            params["base_state_token"] = base_state_token
        return self._remote_interface_request(node_id, "workspace.finish_interface_upload", params)

    def cancel_interface_upload(
        self,
        node_id: object,
        *,
        field_id: str,
        upload_id: str,
        reason: str | None = None,
    ) -> dict[str, object]:
        params: dict[str, object] = {
            "field_id": field_id,
            "upload_id": upload_id,
        }
        if reason:
            params["reason"] = reason
        return self._remote_interface_request(node_id, "workspace.cancel_interface_upload", params)

    def _tree_nodes_with_remote_alias_mounts(self, tree_nodes: list[TreeNode]) -> list[TreeNode]:
        nodes = list(tree_nodes)
        for alias_node in list(tree_nodes):
            if alias_node.remote_alias is None:
                continue
            try:
                nodes.extend(self._list_remote_alias_children(alias_node, alias_node.remote_alias))
            except Exception as exc:
                self._set_remote_alias_error(alias_node, str(exc))
                continue
            self._set_remote_alias_error(alias_node, "")
        return nodes

    def _tree_nodes_with_subscriptions(self, tree_nodes: list[TreeNode]) -> list[TreeNode]:
        user_id = self._settings_service.get_current_user_id()
        if user_id is None:
            return tree_nodes
        node_ids = {
            int(node.id)
            for node in tree_nodes
            if isinstance(node.id, int) and node.is_conversation
        }
        if not node_ids:
            return tree_nodes
        subscription_by_node = self._conversation_subscription_repository.list_for_user(user_id, node_ids=node_ids)
        return [
            replace(node, subscription=subscription_by_node.get(int(node.id)))
            if isinstance(node.id, int) and node.is_conversation
            else node
            for node in tree_nodes
        ]

    def _list_remote_alias_children(self, alias_node: TreeNode, alias: RemoteAlias) -> list[TreeNode]:
        remote_authority = backend_authority(alias.host, alias.port)
        params = (
            {"path": "/"}
            if alias.path in {"", "/"}
            else {"node_id": format_node_ref(remote_authority, alias.path), "path": alias.path}
        )
        payload = self._remote_request(alias, "workspace.list", params)
        result = workspace_browse_result_from_dict(payload)
        return self._remote_browse_entries_to_tree_nodes(
            alias_node=alias_node,
            alias=alias,
            parent_id=alias_node.id,
            entries=result.entries,
        )

    def _list_remote_ref_children(self, alias_node: TreeNode, alias: RemoteAlias, ref: NodeRef) -> list[TreeNode]:
        payload = self._remote_request(
            alias,
            "workspace.list",
            {"node_id": format_node_ref(ref.authority, ref.node_id), "path": ref.node_id},
        )
        result = workspace_browse_result_from_dict(payload)
        return self._remote_browse_entries_to_tree_nodes(
            alias_node=alias_node,
            alias=alias,
            parent_id=format_node_ref(ref.authority, ref.node_id),
            entries=result.entries,
        )

    def _remote_browse_entries_to_tree_nodes(
        self,
        *,
        alias_node: TreeNode,
        alias: RemoteAlias,
        parent_id: object,
        entries: list[WorkspaceBrowseEntry],
    ) -> list[TreeNode]:
        remote_authority = backend_authority(alias.host, alias.port)
        nodes: list[TreeNode] = []
        for index, entry in enumerate(entries):
            node_id = qualify_node_id(entry.node_id, authority=remote_authority)
            metadata = dict(entry.metadata_json or {})
            metadata.setdefault("read_only", True)
            metadata.update({
                "connector": alias.label or f"{alias.host}:{alias.port}",
                "path": entry.path,
                "remote_child_count": int(entry.child_count or 0),
                "remote_authority": remote_authority,
            })
            nodes.append(
                TreeNode(
                    id=node_id,
                    stable_id=f"remote_{remote_authority}_{entry.node_id}",
                    project_id=alias_node.project_id,
                    parent_id=parent_id,
                    node_type=entry.node_type,
                    title=entry.title,
                    sort_order=index,
                    access_group_id=None,
                    remote_alias=entry.remote_alias,
                    local_alias=entry.local_alias,
                    can_have_children=bool(entry.is_container),
                    can_have_messages=str(entry.node_type) == "conversation",
                    is_conversation=str(entry.node_type) == "conversation",
                    metadata_json=metadata,
                    created_at="",
                    updated_at="",
                )
            )
        return nodes

    def _remote_alias_context_for_ref(self, ref: NodeRef) -> tuple[TreeNode, RemoteAlias]:
        if not ref.authority:
            raise ValueError(f"NodeRef '{ref.node_id}' does not include a remote backend authority.")
        _, tree_nodes = self._visible_workspace(ensure_personal_project=False)
        for node in tree_nodes:
            alias = node.remote_alias
            if alias is None:
                continue
            if backend_authority(alias.host, alias.port) != ref.authority:
                continue
            if self._remote_ref_is_under_alias(ref, alias):
                return node, alias
        raise PermissionError(f"Remote node '{format_node_ref(ref.authority, ref.node_id)}' is not mounted here.")

    def _require_remote_alias_write(self, ref: NodeRef) -> tuple[TreeNode, RemoteAlias]:
        mount_node, alias = self._remote_alias_context_for_ref(ref)
        if not self._node_has_effective_right(mount_node, "write"):
            raise PermissionError("You do not have write access to this remote mount.")
        return mount_node, alias

    @staticmethod
    def _remote_ref_is_under_alias(ref: NodeRef, alias: RemoteAlias) -> bool:
        mount_path = str(alias.path or "/").strip().lstrip("/")
        if not mount_path:
            return True
        node_path = ref.node_id.strip().lstrip("/")
        return node_path == mount_path or node_path.startswith(f"{mount_path.rstrip('/')}/")

    def _remote_request(
        self,
        alias: RemoteAlias,
        method: str,
        params: dict[str, object],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        client = HTTPWorkspaceClientCore(host=alias.host, port=alias.port)
        try:
            timeout = REMOTE_ALIAS_LOAD_TIMEOUT_SECONDS
            if timeout_seconds is not None:
                timeout = max(timeout, float(timeout_seconds) + 2.0)
            return client.request(method, params, timeout=timeout)
        except RuntimeError as exc:
            message = str(exc)
            if "Unknown method: workspace.read_file" in message:
                raise RuntimeError(
                    "The connector does not support file previews yet. Restart the directory_connector process "
                    "so it picks up workspace.read_file."
                ) from exc
            if "Unknown method: workspace.write_file" in message:
                raise RuntimeError(
                    "The connector does not support file writes yet. Restart the directory_connector process "
                    "with --writable to enable workspace.write_file."
                ) from exc
            if "Unknown method: workspace.create_category" in message:
                raise RuntimeError(
                    "The connector does not support creating directories yet."
                ) from exc
            if "Unknown method: workspace.update_category_settings" in message:
                raise RuntimeError(
                    "The connector does not support renaming directories yet."
                ) from exc
            if "Unknown method: workspace.move_node" in message:
                raise RuntimeError(
                    "The connector does not support moving files or directories yet."
                ) from exc
            if "Unknown method: workspace.delete_node" in message:
                raise RuntimeError(
                    "The connector does not support deleting files or directories yet."
                ) from exc
            if "Unknown method: workspace.read_interface" in message:
                raise RuntimeError(
                    "The connector does not support interface descriptors yet."
                ) from exc
            if "Unknown method: workspace.read_interface_updates" in message:
                raise RuntimeError(
                    "The connector does not support interface state updates yet."
                ) from exc
            if "Unknown method: workspace.update_interface" in message:
                raise RuntimeError(
                    "The connector does not support interface field updates yet."
                ) from exc
            if "Unknown method: workspace.invoke_interface_action" in message:
                raise RuntimeError(
                    "The connector does not support interface actions yet."
                ) from exc
            if "Unknown method: workspace.begin_interface_upload" in message:
                raise RuntimeError(
                    "The connector does not support interface file uploads yet."
                ) from exc
            if "Unknown method: workspace.upload_interface_file_chunk" in message:
                raise RuntimeError(
                    "The connector does not support interface file upload chunks yet."
                ) from exc
            if "Unknown method: workspace.finish_interface_upload" in message:
                raise RuntimeError(
                    "The connector does not support finishing interface file uploads yet."
                ) from exc
            if "Unknown method: workspace.cancel_interface_upload" in message:
                raise RuntimeError(
                    "The connector does not support cancelling interface file uploads yet."
                ) from exc
            raise
        finally:
            client.close_session()

    def _remote_interface_request(
        self,
        node_id: object,
        method: str,
        params: dict[str, object],
        *,
        timeout_seconds: float | None = None,
    ) -> dict[str, object]:
        if isinstance(node_id, int):
            node = self.get_node(node_id)
            if node is None:
                raise LookupError(f"Tree node {node_id} was not found")
            raise ValueError("Local interface nodes are not supported yet.")
        ref = parse_node_ref(node_id)
        _mount_node, alias = self._remote_alias_context_for_ref(ref)
        payload = self._remote_request(
            alias,
            method,
            {"node_id": format_node_ref(ref.authority, ref.node_id), **params},
            timeout_seconds=timeout_seconds,
        )
        return self._qualify_interface_payload(payload, authority=ref.authority)

    @staticmethod
    def _qualify_interface_payload(payload: dict[str, object], *, authority: str) -> dict[str, object]:
        normalized = dict(payload or {})
        if normalized.get("node_id") is not None:
            normalized["node_id"] = qualify_node_id(normalized.get("node_id"), authority=authority)
        return normalized

    def _set_remote_alias_error(self, node: TreeNode, message: str) -> None:
        metadata = dict(node.metadata_json)
        normalized_message = str(message or "").strip()
        if normalized_message:
            if metadata.get("remote_alias_error") == normalized_message:
                return
            metadata["remote_alias_error"] = normalized_message
        else:
            if "remote_alias_error" not in metadata:
                return
            metadata.pop("remote_alias_error", None)
        updated = self._tree_repository.update_metadata(node.id, metadata)
        node.metadata_json = dict(updated.metadata_json)
        node.updated_at = updated.updated_at

    def get_project_summary(self, project_id: int) -> ProjectSummary:
        project = self.get_project(project_id)
        if project is None:
            raise LookupError(f"Project {project_id} was not found")
        root_node = self._tree_repository.get_project_root(project_id)
        if root_node is None:
            raise LookupError(f"Project {project_id} has no tree root")
        _, visible_nodes = self._visible_workspace(ensure_personal_project=False)
        tree_nodes = [node for node in visible_nodes if node.project_id == project_id]
        category_count = sum(1 for node in tree_nodes if node.node_type == "category" and not node.is_conversation)
        conversation_count = sum(1 for node in tree_nodes if node.is_conversation)
        global_settings = self._settings_service.get_global_settings()
        return ProjectSummary(
            project=project,
            root_node=root_node,
            category_count=category_count,
            conversation_count=conversation_count,
            instruction_preview=self._preview_text(
                self._merge_instruction_text(
                    global_settings.default_instruction_text,
                    project.instruction_text,
                    project.instruction_mode,
                )
            ),
        )

    def get_category_settings(self, node_id: int) -> CategorySettings:
        node = self.get_node(node_id)
        if node is None or node.node_type != "category":
            raise LookupError(f"Category node {node_id} was not found")
        return CategorySettings.from_metadata_json(node.metadata_json)

    def set_remote_alias(
        self,
        node_id: int,
        *,
        host: str,
        port: int,
        path: str = "/",
        label: str = "",
    ) -> TreeNode:
        node = self._require_personal_node(node_id)
        if not node.can_have_children:
            raise ValueError("Remote aliases can only be attached to container nodes.")
        metadata = dict(node.metadata_json)
        metadata[REMOTE_ALIAS_METADATA_KEY] = remote_alias_metadata(host, port, path, label)
        return self._tree_repository.update_metadata(node.id, metadata)

    def clear_remote_alias(self, node_id: int) -> TreeNode:
        node = self._require_personal_node(node_id)
        metadata = dict(node.metadata_json)
        metadata.pop(REMOTE_ALIAS_METADATA_KEY, None)
        return self._tree_repository.update_metadata(node.id, metadata)

    def resolve_remote_alias(self, node_id: int) -> RemoteAlias:
        node = self._require_node_right(node_id, "browse")
        if node.remote_alias is None:
            raise LookupError(f"Node {node_id} is not a remote alias.")
        return node.remote_alias

    def get_category_summary(self, node_id: int) -> CategorySummary:
        node = self.get_node(node_id)
        if node is None or node.node_type != "category":
            raise LookupError(f"Category node {node_id} was not found")
        settings = CategorySettings.from_metadata_json(node.metadata_json)
        _, visible_nodes = self._visible_workspace(ensure_personal_project=False)
        tree_nodes = [item for item in visible_nodes if item.project_id == node.project_id]
        descendants = self._collect_descendant_ids(node.id, tree_nodes)
        child_category_count = 0
        child_conversation_count = 0
        for item in tree_nodes:
            if item.id not in descendants:
                continue
            if item.node_type == "category" and not item.is_conversation:
                child_category_count += 1
            elif item.is_conversation:
                child_conversation_count += 1
        return CategorySummary(
            node=node,
            settings=settings,
            child_category_count=child_category_count,
            child_conversation_count=child_conversation_count,
            instruction_preview=self._preview_text(self._effective_instruction_text_for_category(node)),
        )

    def summarize_node(self, node_id: int) -> dict[str, Any]:
        node = self.get_node(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")

        path = " / ".join(item.title for item in self.get_node_path(node_id))
        summary: dict[str, Any] = {
            "id": node.id,
            "type": node.node_type,
            "title": node.title,
            "path": path,
            "metadata": node.metadata_json,
            "project": self._project_repository.get(node.project_id),
        }
        if node.node_type == "project":
            summary["project_summary"] = self.get_project_summary(node.project_id)
        if node.node_type == "category":
            summary["category_summary"] = self.get_category_summary(node.id)
        if node.is_conversation:
            conversation = self._conversation_repository.get_by_tree_node_id(node.id)
            messages = self._message_repository.list_by_conversation(conversation.id) if conversation else []
            summary["conversation"] = conversation
            summary["message_count"] = len(messages)
            summary["last_message"] = messages[-1] if messages else None
        return summary

    def _visible_workspace(self, *, ensure_personal_project: bool) -> tuple[list[Project], list[TreeNode]]:
        if ensure_personal_project:
            self._ensure_top_project()

        user = get_current_user()
        if user is not None and user.disabled:
            return [], []

        projects = self._project_repository.list_all(include_archived=False)
        tree_nodes = self._tree_repository.list_all(include_archived_conversations=False)
        project_by_id = {project.id: project for project in projects if not project.archived}
        root_by_project: dict[int, TreeNode] = {}
        for node in tree_nodes:
            if node.node_type == "project" and node.parent_id is None and node.project_id not in root_by_project:
                root_by_project[node.project_id] = node

        policy = WorkspaceAccessPolicy(self._database)
        visible_project_ids: set[int] = set()
        full_project_ids: set[int] = set()
        visible_node_ids: set[int] = set()
        children_by_parent = self._children_by_parent(tree_nodes)
        node_by_id = {node.id: node for node in tree_nodes}

        for project in projects:
            if project.archived:
                continue
            root_node = root_by_project.get(project.id)
            if policy.user_can_access_project(user, project, right="browse", root_node=root_node):
                visible_project_ids.add(project.id)
                full_project_ids.add(project.id)
                continue
            if policy.user_can_access_project(user, project, right="visibility", root_node=root_node):
                visible_project_ids.add(project.id)
                if root_node is not None:
                    visible_node_ids.add(root_node.id)

        for node in tree_nodes:
            project = project_by_id.get(node.project_id)
            if project is None or node.project_id in full_project_ids:
                continue
            if policy.user_can_access_node(user, node, right="browse"):
                visible_project_ids.add(node.project_id)
                self._add_node_and_descendants(node.id, children_by_parent, visible_node_ids)
                continue
            if policy.user_can_access_node(user, node, right="visibility"):
                visible_project_ids.add(node.project_id)
                visible_node_ids.add(node.id)

        for node_id in list(visible_node_ids):
            self._add_ancestors(node_id, node_by_id, visible_node_ids)

        visible_projects = [project for project in projects if project.id in visible_project_ids]
        visible_nodes = [
            node
            for node in tree_nodes
            if node.project_id in full_project_ids or node.id in visible_node_ids
        ]
        visible_nodes = [node for node in visible_nodes if not self._is_hidden_top_root(node)]
        return visible_projects, visible_nodes

    def _node_has_effective_right(self, node: TreeNode, right: str) -> bool:
        project = self._project_repository.get(node.project_id)
        if project is None:
            return False
        path = self._build_raw_path(node.id)
        return WorkspaceAccessPolicy(self._database).user_can_access_node_path(
            get_current_user(),
            project,
            path,
            right=right,
        )

    def _build_raw_path(self, node_id: int) -> list[TreeNode]:
        path: list[TreeNode] = []
        current = self._tree_repository.get(node_id)
        while current is not None:
            path.append(current)
            if current.parent_id is None:
                break
            current = self._tree_repository.get(current.parent_id)
        return list(reversed(path))

    @staticmethod
    def _is_hidden_top_root(node: TreeNode) -> bool:
        return (
            node.parent_id is None
            and node.node_type == "project"
            and str(node.title or "").strip().casefold() == TOP_PROJECT_NAME.casefold()
            and bool(node.metadata_json.get("hidden", False))
        )

    @staticmethod
    def _children_by_parent(tree_nodes: list[TreeNode]) -> dict[int, list[TreeNode]]:
        children_by_parent: dict[int, list[TreeNode]] = {}
        for node in tree_nodes:
            if node.parent_id is None:
                continue
            children_by_parent.setdefault(node.parent_id, []).append(node)
        return children_by_parent

    @staticmethod
    def _add_node_and_descendants(
        node_id: int,
        children_by_parent: dict[int, list[TreeNode]],
        visible_node_ids: set[int],
    ) -> None:
        stack = [node_id]
        while stack:
            current_id = stack.pop()
            if current_id in visible_node_ids:
                continue
            visible_node_ids.add(current_id)
            stack.extend(child.id for child in children_by_parent.get(current_id, []))

    @staticmethod
    def _add_ancestors(node_id: int, node_by_id: dict[int, TreeNode], visible_node_ids: set[int]) -> None:
        current = node_by_id.get(node_id)
        while current is not None and current.parent_id is not None:
            parent = node_by_id.get(current.parent_id)
            if parent is None:
                break
            visible_node_ids.add(parent.id)
            current = parent

    def _ensure_top_project(self) -> tuple[Project, TreeNode]:
        project = self._find_top_project(include_archived=True)
        if project is None:
            project, root_node = self._create_project_record(
                name=TOP_PROJECT_NAME,
                description="",
                created_by_user_id=None,
                default_model=None,
                default_response_profile=None,
                default_reasoning_effort=None,
                instruction_text="",
                instruction_mode="inherit",
                default_temperature=None,
                inherit_by_default=True,
            )
            root_node = self._tree_repository.update_metadata(root_node.id, {"hidden": True})
            return project, root_node
        if project.archived or project.name != TOP_PROJECT_NAME:
            project = self._project_repository.update(
                project.id,
                name=TOP_PROJECT_NAME,
                description=project.description,
                default_model=project.default_model,
                default_response_profile=project.default_response_profile,
                default_reasoning_effort=project.default_reasoning_effort,
                instruction_text=project.instruction_text,
                instruction_mode=project.instruction_mode,
                default_temperature=project.default_temperature,
                inherit_by_default=project.inherit_by_default,
                archived=False,
            )
        root_node = self._tree_repository.get_project_root(project.id)
        if root_node is None:
            root_node = self._tree_repository.create(
                project_id=project.id,
                parent_id=None,
                node_type="project",
                title=project.name,
                metadata_json={"hidden": True},
            )
        elif root_node.title != project.name:
            root_node = self._tree_repository.update_title(root_node.id, project.name)
        if not root_node.metadata_json.get("hidden"):
            metadata = dict(root_node.metadata_json)
            metadata["hidden"] = True
            root_node = self._tree_repository.update_metadata(root_node.id, metadata)
        return project, root_node

    def _ensure_personal_project(self) -> tuple[Project, TreeNode] | None:
        return self._ensure_top_project()

    def _find_top_project(self, *, include_archived: bool = False) -> Project | None:
        candidates = [
            project
            for project in self._project_repository.list_all(include_archived=include_archived)
            if is_top_project_name(project.name)
        ]
        return min(candidates, key=lambda project: project.id) if candidates else None

    def _find_personal_project(self, *, include_archived: bool = False) -> Project | None:
        user_id = self._settings_service.get_current_user_id()
        if user_id is None:
            return None
        candidates = [
            project
            for project in self._project_repository.list_all(include_archived=include_archived)
            if project.created_by_user_id == user_id and is_personal_project_name(project.name)
        ]
        return min(candidates, key=lambda project: project.id) if candidates else None

    def _project_is_personal(self, project_id: int) -> bool:
        project = self._project_repository.get(project_id)
        if project is None:
            return False
        if is_top_project_name(project.name):
            return True
        return user_owns_personal_project(project, self._settings_service.get_current_user_id())

    def _require_personal_project(self, project_id: int) -> Project:
        project = self._project_repository.get(project_id)
        if project is None:
            raise LookupError(f"Project {project_id} was not found")
        if is_top_project_name(project.name):
            return project
        if not user_owns_personal_project(project, self._settings_service.get_current_user_id()):
            raise PermissionError("You do not have access to this project.")
        return project

    def _require_node_right(self, node_id: int, right: str) -> TreeNode:
        node = self._tree_repository.get(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        if not self._node_has_effective_right(node, right):
            raise PermissionError("You do not have access to this node.")
        return node

    def _require_personal_node(self, node_id: int) -> TreeNode:
        node = self._tree_repository.get(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        self._require_node_right(node.id, "write")
        return node

    def _require_conversation_right(self, conversation_id: int, right: str) -> Conversation:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        node = self._tree_repository.get(conversation.tree_node_id)
        if node is None or not self._node_has_effective_right(node, right):
            raise PermissionError("You do not have access to this conversation.")
        return conversation

    def _create_conversation_record(
        self,
        *,
        parent_node: TreeNode,
        title: str,
        model_override: str | None,
        response_profile_override: str | None,
        reasoning_effort_override: str | None,
        instruction_override: str | None,
        temperature_override: float | None,
        inherits_project_defaults: bool,
        allow_remote_file_tools: bool,
    ) -> tuple[TreeNode, Conversation]:
        tree_node = self._tree_repository.create(
            project_id=parent_node.project_id,
            parent_id=parent_node.id,
            node_type="conversation",
            title=title.strip() or "New Chat",
            metadata_json={},
            can_have_children=True,
            can_have_messages=True,
            is_conversation=True,
        )
        conversation = self._conversation_repository.create(
            project_id=parent_node.project_id,
            tree_node_id=tree_node.id,
            title=tree_node.title,
            created_by_user_id=self._settings_service.get_current_user_id(),
            model_override=model_override,
            response_profile_override=response_profile_override,
            reasoning_effort_override=reasoning_effort_override,
            instruction_override=instruction_override,
            temperature_override=temperature_override,
            inherits_project_defaults=inherits_project_defaults,
            allow_remote_file_tools=allow_remote_file_tools,
            apply_global_agent_instructions=False,
            model_cache=model_override,
            instruction_cache=instruction_override,
        )
        current_user_id = self._settings_service.get_current_user_id()
        if current_user_id is not None:
            self._conversation_subscription_repository.set_subscribed(
                node_id=tree_node.id,
                user_id=current_user_id,
                subscribed=True,
                current_event_id=0,
            )
        return tree_node, conversation

    def _require_current_user_id(self) -> int:
        user_id = self._settings_service.get_current_user_id()
        if user_id is None:
            raise PermissionError("Authentication is required to subscribe to conversations.")
        return user_id

    def _require_container_node(self, selected_node_id: int, *, resolve_alias: bool = True) -> TreeNode:
        if self._is_root_parent_id(selected_node_id):
            return self._require_root_category_parent()
        selected = self.get_node(selected_node_id)
        if selected is None:
            raise LookupError(f"Tree node {selected_node_id} was not found")
        if resolve_alias:
            selected = self._resolve_local_alias_target(selected)
        if not selected.can_have_children:
            raise ValueError("Nodes can only be created under containers.")
        self._require_node_right(selected.id, "write")
        return selected

    def _require_root_category_parent(self) -> TreeNode:
        _project, top_root = self._ensure_top_project()
        self._require_node_right(top_root.id, "write")
        return top_root

    @staticmethod
    def _is_root_parent_id(value: object) -> bool:
        try:
            return int(str(value).strip()) == 0
        except (TypeError, ValueError):
            return False

    def _resolve_local_alias_target(self, node: TreeNode) -> TreeNode:
        if node.local_alias is None:
            return node
        target = self.get_node(node.local_alias.target_node_id)
        if target is None:
            raise LookupError(f"Alias target {node.local_alias.target_node_id} was not found")
        return target

    def _require_movable_node(self, node_id: int) -> TreeNode:
        node = self.get_node(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        if node.node_type == "project":
            raise ValueError("Workspace roots cannot be moved.")
        self._require_node_right(node.id, "write")
        return node

    def _require_move_destination(self, node_id: int) -> TreeNode:
        node = self.get_node(node_id)
        if node is None:
            hidden_root = self._tree_repository.get(node_id)
            if hidden_root is None or not self._is_hidden_top_root(hidden_root):
                raise LookupError(f"Destination node {node_id} was not found")
            self._require_node_right(hidden_root.id, "write")
            return hidden_root
        node = self._resolve_local_alias_target(node)
        if not node.can_have_children:
            raise ValueError("Nodes can only be moved under containers.")
        self._require_node_right(node.id, "write")
        return node

    def _is_descendant(self, *, candidate_id: int, ancestor_id: int) -> bool:
        current = self._tree_repository.get(candidate_id)
        while current is not None and current.parent_id is not None:
            if current.parent_id == ancestor_id:
                return True
            current = self._tree_repository.get(current.parent_id)
        return False

    @staticmethod
    def _collect_descendant_ids(node_id: int, tree_nodes: list[TreeNode]) -> set[int]:
        children_by_parent: dict[int, list[TreeNode]] = {}
        for node in tree_nodes:
            if node.parent_id is None:
                continue
            children_by_parent.setdefault(node.parent_id, []).append(node)

        collected: set[int] = set()
        stack = [node_id]
        while stack:
            current_id = stack.pop()
            for child in children_by_parent.get(current_id, []):
                if child.id in collected:
                    continue
                collected.add(child.id)
                stack.append(child.id)
        return collected

    @staticmethod
    def _preview_text(text: str, limit: int = 160) -> str:
        normalized = " ".join(text.strip().split())
        if not normalized:
            return "No instructions"
        if len(normalized) <= limit:
            return normalized
        return normalized[: limit - 3].rstrip() + "..."

    def _effective_instruction_text_for_category(self, node: TreeNode) -> str:
        project = self._project_repository.get(node.project_id)
        if project is None:
            return ""
        global_settings = self._settings_service.get_global_settings()
        instruction_text = self._merge_instruction_text(
            global_settings.default_instruction_text,
            project.instruction_text,
            project.instruction_mode,
        )
        for path_node in self._build_raw_path(node.id):
            if path_node.node_type != "category":
                continue
            settings = CategorySettings.from_metadata_json(path_node.metadata_json)
            if settings.instruction_mode == "inherit":
                continue
            instruction_text = self._merge_instruction_text(
                instruction_text,
                settings.instruction_text,
                settings.instruction_mode,
            )
        return instruction_text

    @staticmethod
    def _merge_instruction_text(base_text: str, extra_text: str, mode: str) -> str:
        normalized_mode = str(mode or "").strip().lower()
        if normalized_mode == "overwrite":
            normalized_mode = "override"
        if normalized_mode == "inherit":
            return base_text.strip()
        extra = extra_text.strip()
        if normalized_mode == "append":
            base = base_text.strip()
            if not extra:
                return base
            if not base or base == extra:
                return extra
            return f"{base}\n\n{extra}"
        return extra

    def _make_browse_entry(
        self,
        node: TreeNode,
        *,
        child_count: int,
        conversation: Conversation | None,
    ) -> WorkspaceBrowseEntry:
        path = self._format_tree_path(self.get_node_path(node.id))
        if not path:
            path = str(node.metadata_json.get("path") or node.title)
        effective_child_count = child_count
        try:
            effective_child_count = max(effective_child_count, int(node.metadata_json.get("remote_child_count") or 0))
        except (TypeError, ValueError):
            pass
        return WorkspaceBrowseEntry(
            node_id=node.id,
            project_id=node.project_id,
            node_type=node.node_type,
            title=node.title,
            path=path,
            is_container=node.can_have_children or node.remote_alias is not None,
            child_count=effective_child_count if node.can_have_children or node.remote_alias is not None else 0,
            conversation_id=conversation.id if conversation is not None else None,
            remote_alias=node.remote_alias,
            local_alias=node.local_alias,
            metadata_json=dict(node.metadata_json or {}),
        )

    @staticmethod
    def _split_browse_path(value: str) -> list[str]:
        if not value or value.strip() == "/":
            return []
        return [part.strip() for part in value.split("/") if part.strip()]

    @staticmethod
    def _format_tree_path(path: list[TreeNode]) -> str:
        return " / ".join(node.title for node in path)

    @staticmethod
    def _browse_sort_key(node: TreeNode) -> tuple[int, str, str]:
        return (int(node.sort_order), str(node.id), node.title.casefold())

    @staticmethod
    def _resolve_named_child(
        title: str,
        candidates: list[TreeNode],
        *,
        full_path: str,
        container_label: str,
    ) -> TreeNode:
        matches = [node for node in candidates if node.title.casefold() == title.casefold()]
        if not matches:
            raise LookupError(f"Path '{full_path}' was not found.")
        if len(matches) > 1:
            raise LookupError(
                f"Path segment '{title}' is ambiguous under '{container_label}'. Use a unique title in that level."
            )
        return matches[0]
