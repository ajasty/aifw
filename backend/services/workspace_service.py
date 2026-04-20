from __future__ import annotations

from typing import Any

from backend.data.repositories.agent_instance_repository import AgentInstanceRepository
from backend.data.repositories.agent_repository import AgentRepository
from backend.data.repositories.app_settings_repository import AppSettingsRepository
from backend.data.repositories.conversation_repository import ConversationRepository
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
    is_personal_project_name,
    user_owns_personal_project,
)
from lib.workspace_protocol.contracts import (
    CategorySummary,
    MoveTarget,
    ProjectSummary,
    WorkspaceBrowseEntry,
    WorkspaceBrowseResult,
    WorkspaceSnapshot,
)


class WorkspaceService:
    def __init__(
        self,
        agent_repository: AgentRepository,
        agent_instance_repository: AgentInstanceRepository,
        app_settings_repository: AppSettingsRepository,
        project_repository: ProjectRepository,
        tree_repository: TreeRepository,
        conversation_repository: ConversationRepository,
        message_repository: MessageRepository,
        settings_service: BackendSettingsService,
    ) -> None:
        self._agent_repository = agent_repository
        self._agent_instance_repository = agent_instance_repository
        self._app_settings_repository = app_settings_repository
        self._project_repository = project_repository
        self._tree_repository = tree_repository
        self._conversation_repository = conversation_repository
        self._message_repository = message_repository
        self._settings_service = settings_service

    def load_workspace(self) -> WorkspaceSnapshot:
        projects = self._visible_projects(ensure_personal_project=True)
        active_project_ids = {project.id for project in projects}
        tree_nodes = [
            node
            for node in self._tree_repository.list_all(include_archived_conversations=False)
            if node.project_id in active_project_ids
        ]
        conversations = [
            conversation
            for conversation in self._conversation_repository.list_all(include_archived=False)
            if conversation.project_id in active_project_ids
        ]
        conversations_by_tree_node = {conversation.tree_node_id: conversation for conversation in conversations}
        return WorkspaceSnapshot(projects=projects, tree_nodes=tree_nodes, conversations_by_tree_node=conversations_by_tree_node)

    def get_state_token(self) -> str:
        settings_count, settings_updated_at = self._app_settings_repository.get_state_summary()
        projects = self._visible_projects(ensure_personal_project=True)
        active_project_ids = {project.id for project in projects}
        tree_nodes = [
            node
            for node in self._tree_repository.list_all(include_archived_conversations=False)
            if node.project_id in active_project_ids
        ]
        project_count = len(projects)
        project_updated_at = max((project.updated_at for project in projects), default="")
        tree_count = len(tree_nodes)
        tree_updated_at = max((node.updated_at for node in tree_nodes), default="")
        agent_count, agent_updated_at = self._agent_repository.get_state_summary()
        current_user_id = self._settings_service.get_current_user_id()
        return "|".join(
            [
                f"user:{current_user_id or ''}",
                f"settings:{settings_count}:{settings_updated_at}",
                f"projects:{project_count}:{project_updated_at}",
                f"tree:{tree_count}:{tree_updated_at}",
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
        default_temperature: float | None = None,
        inherit_by_default: bool | None = None,
        archived: bool = False,
    ) -> tuple[Project, TreeNode]:
        del description
        del default_model
        del default_response_profile
        del default_reasoning_effort
        del instruction_text
        del default_temperature
        del inherit_by_default
        del archived
        if not is_personal_project_name(name):
            raise PermissionError("Project creation is limited to your personal Project 'Me'.")
        if self._find_personal_project(include_archived=True) is not None:
            raise PermissionError("Your personal Project 'Me' already exists.")
        personal_project = self._ensure_personal_project()
        if personal_project is None:
            raise PermissionError("Authentication is required to create a personal project.")
        return personal_project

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
            instruction_text=instruction_text if instruction_text is not None else global_settings.default_instruction_text,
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
        default_temperature: float | None,
        inherit_by_default: bool,
        archived: bool,
    ) -> tuple[Project, TreeNode]:
        self._require_personal_project(project_id)
        if not is_personal_project_name(name):
            raise PermissionError("The personal project must remain named 'Me'.")
        if archived:
            raise PermissionError("The personal project cannot be archived.")
        project = self._project_repository.update(
            project_id,
            name=PERSONAL_PROJECT_NAME,
            description=description.strip(),
            default_model=default_model,
            default_response_profile=default_response_profile,
            default_reasoning_effort=default_reasoning_effort,
            instruction_text=instruction_text,
            default_temperature=default_temperature,
            inherit_by_default=inherit_by_default,
            archived=archived,
        )
        root_node = self._tree_repository.get_project_root(project_id)
        if root_node is None:
            raise LookupError(f"Project {project_id} has no tree root")
        root_node = self._tree_repository.update_title(root_node.id, project.name)
        root_node = self._tree_repository.update_metadata(root_node.id, {"description": project.description})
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
        instruction_mode: str = "override",
        default_temperature: float | None = None,
        can_read_parent_memories: bool = True,
        additional_metadata: dict[str, Any] | None = None,
    ) -> TreeNode:
        parent_node = self._require_container_node(selected_node_id)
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

        global_settings = self._settings_service.get_global_settings()
        inherits_project_defaults = project.inherit_by_default
        model_override: str | None = None
        response_profile_override: str | None = None
        reasoning_effort_override: str | None = None
        instruction_override: str | None = None
        temperature_override: float | None = None
        if not inherits_project_defaults:
            model_override = project.default_model or global_settings.default_model
            response_profile_override = project.default_response_profile or global_settings.default_response_profile
            reasoning_effort_override = project.default_reasoning_effort or global_settings.default_reasoning_effort
            instruction_override = project.instruction_text or global_settings.default_instruction_text
            temperature_override = (
                project.default_temperature
                if project.default_temperature is not None
                else global_settings.default_temperature
            )

        return self._create_conversation_record(
            parent_node=parent_node,
            title=title,
            model_override=model_override,
            response_profile_override=response_profile_override,
            reasoning_effort_override=reasoning_effort_override,
            instruction_override=instruction_override,
            temperature_override=temperature_override,
            inherits_project_defaults=inherits_project_defaults,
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
        parent_node = self._require_container_node(selected_node_id)
        return self._create_conversation_record(
            parent_node=parent_node,
            title=title,
            model_override=model,
            response_profile_override=response_profile,
            reasoning_effort_override=reasoning_effort,
            instruction_override=system_prompt,
            temperature_override=temperature,
            inherits_project_defaults=False,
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
        node = self._require_personal_node(node_id)
        if node is None or node.node_type != "category":
            raise LookupError(f"Category node {node_id} was not found")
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
        self._require_personal_conversation(conversation_id)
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
        if node.node_type == "category" and self._is_descendant(candidate_id=new_parent.id, ancestor_id=node.id):
            raise ValueError("A category cannot be moved into itself or one of its descendants.")
        return self._tree_repository.update_parent(node.id, new_parent.id)

    def list_move_targets(self, node_id: int) -> list[MoveTarget]:
        node = self._require_movable_node(node_id)
        tree_nodes = [
            item
            for item in self._tree_repository.list_all(include_archived_conversations=False)
            if item.project_id == node.project_id
        ]
        invalid_ids = {node.id}
        if node.node_type == "category":
            invalid_ids.update(self._collect_descendant_ids(node.id, tree_nodes))

        targets: list[MoveTarget] = []
        for candidate in tree_nodes:
            if candidate.node_type not in {"project", "category"}:
                continue
            if candidate.id in invalid_ids or candidate.id == node.parent_id:
                continue
            label = " / ".join(item.title for item in self.get_node_path(candidate.id))
            if candidate.node_type == "project":
                label = f"{label} (project root)"
            targets.append(MoveTarget(node_id=candidate.id, node_type=candidate.node_type, path_label=label))
        return sorted(targets, key=lambda item: item.path_label.lower())

    def delete_or_archive_node(self, node_id: int) -> None:
        node = self._tree_repository.get(node_id)
        if node is None:
            return
        self._require_personal_project(node.project_id)
        if node.node_type == "conversation":
            conversation = self._conversation_repository.get_by_tree_node_id(node_id)
            if conversation is not None:
                self._conversation_repository.archive(conversation.id, True)
            return
        if node.node_type == "project":
            raise PermissionError("The personal project cannot be archived.")
        self._tree_repository.delete_subtree(node_id)

    def get_node(self, node_id: int) -> TreeNode | None:
        node = self._tree_repository.get(node_id)
        if node is None or not self._project_is_personal(node.project_id):
            return None
        return node

    def get_project(self, project_id: int) -> Project | None:
        project = self._project_repository.get(project_id)
        if project is None or not user_owns_personal_project(project, self._settings_service.get_current_user_id()):
            return None
        return project

    def get_conversation_for_node(self, node_id: int) -> Conversation | None:
        node = self.get_node(node_id)
        if node is None:
            return None
        return self._conversation_repository.get_by_tree_node_id(node_id)

    def get_node_path(self, node_id: int) -> list[TreeNode]:
        path: list[TreeNode] = []
        current = self.get_node(node_id)
        while current is not None:
            path.append(current)
            if current.parent_id is None:
                break
            current = self._tree_repository.get(current.parent_id)
        return list(reversed(path))

    def list_channels(self, path: str | None = None) -> WorkspaceBrowseResult:
        requested_path = str(path or "/").strip() or "/"
        projects = self._visible_projects(ensure_personal_project=True)
        active_project_ids = {project.id for project in projects}
        tree_nodes = [
            node
            for node in self._tree_repository.list_all(include_archived_conversations=False)
            if node.project_id in active_project_ids
        ]
        conversations = [
            conversation
            for conversation in self._conversation_repository.list_all(include_archived=False)
            if conversation.project_id in active_project_ids
        ]
        conversations_by_tree_node = {conversation.tree_node_id: conversation for conversation in conversations}
        children_by_parent: dict[int, list[TreeNode]] = {}
        for node in tree_nodes:
            if node.parent_id is None:
                continue
            children_by_parent.setdefault(node.parent_id, []).append(node)
        for children in children_by_parent.values():
            children.sort(key=self._browse_sort_key)

        root_nodes = sorted(
            [node for node in tree_nodes if node.node_type == "project" and node.parent_id is None],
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
            if current.node_type not in {"project", "category"}:
                raise LookupError(f"Path '{requested_path}' cannot descend into conversation '{current.title}'.")
            container_path = self._format_tree_path(self.get_node_path(current.id))
            current = self._resolve_named_child(
                segment,
                children_by_parent.get(current.id, []),
                full_path=requested_path,
                container_label=container_path,
            )

        entries: list[WorkspaceBrowseEntry] = []
        if current.node_type in {"project", "category"}:
            entries = [
                self._make_browse_entry(
                    node,
                    child_count=len(children_by_parent.get(node.id, [])),
                    conversation=conversations_by_tree_node.get(node.id),
                )
                for node in children_by_parent.get(current.id, [])
            ]

        return WorkspaceBrowseResult(
            requested_path=requested_path,
            resolved_path=self._format_tree_path(self.get_node_path(current.id)),
            current_node_id=current.id,
            current_node_type=current.node_type,
            entries=entries,
        )

    def get_project_summary(self, project_id: int) -> ProjectSummary:
        project = self.get_project(project_id)
        if project is None:
            raise LookupError(f"Project {project_id} was not found")
        root_node = self._tree_repository.get_project_root(project_id)
        if root_node is None:
            raise LookupError(f"Project {project_id} has no tree root")
        tree_nodes = [node for node in self._tree_repository.list_all(include_archived_conversations=False) if node.project_id == project_id]
        category_count = sum(1 for node in tree_nodes if node.node_type == "category")
        conversation_count = sum(1 for node in tree_nodes if node.node_type == "conversation")
        return ProjectSummary(
            project=project,
            root_node=root_node,
            category_count=category_count,
            conversation_count=conversation_count,
            instruction_preview=self._preview_text(project.instruction_text),
        )

    def get_category_settings(self, node_id: int) -> CategorySettings:
        node = self.get_node(node_id)
        if node is None or node.node_type != "category":
            raise LookupError(f"Category node {node_id} was not found")
        return CategorySettings.from_metadata_json(node.metadata_json)

    def get_category_summary(self, node_id: int) -> CategorySummary:
        node = self.get_node(node_id)
        if node is None or node.node_type != "category":
            raise LookupError(f"Category node {node_id} was not found")
        settings = CategorySettings.from_metadata_json(node.metadata_json)
        tree_nodes = [
            item
            for item in self._tree_repository.list_all(include_archived_conversations=False)
            if item.project_id == node.project_id
        ]
        descendants = self._collect_descendant_ids(node.id, tree_nodes)
        child_category_count = 0
        child_conversation_count = 0
        for item in tree_nodes:
            if item.id not in descendants:
                continue
            if item.node_type == "category":
                child_category_count += 1
            elif item.node_type == "conversation":
                child_conversation_count += 1
        return CategorySummary(
            node=node,
            settings=settings,
            child_category_count=child_category_count,
            child_conversation_count=child_conversation_count,
            instruction_preview=self._preview_text(settings.instruction_text),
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
        if node.node_type == "conversation":
            conversation = self._conversation_repository.get_by_tree_node_id(node.id)
            messages = self._message_repository.list_by_conversation(conversation.id) if conversation else []
            summary["conversation"] = conversation
            summary["message_count"] = len(messages)
            summary["last_message"] = messages[-1] if messages else None
        return summary

    def _visible_projects(self, *, ensure_personal_project: bool) -> list[Project]:
        if ensure_personal_project:
            personal_project = self._ensure_personal_project()
            return [personal_project[0]] if personal_project is not None else []
        personal_project = self._find_personal_project()
        return [personal_project] if personal_project is not None and not personal_project.archived else []

    def _ensure_personal_project(self) -> tuple[Project, TreeNode] | None:
        user_id = self._settings_service.get_current_user_id()
        if user_id is None:
            return None
        project = self._find_personal_project(include_archived=True)
        if project is None:
            return self._create_project_record(
                name=PERSONAL_PROJECT_NAME,
                description="",
                created_by_user_id=user_id,
            )
        if project.archived or project.name != PERSONAL_PROJECT_NAME:
            project = self._project_repository.update(
                project.id,
                name=PERSONAL_PROJECT_NAME,
                description=project.description,
                default_model=project.default_model,
                default_response_profile=project.default_response_profile,
                default_reasoning_effort=project.default_reasoning_effort,
                instruction_text=project.instruction_text,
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
                metadata_json={"description": project.description},
            )
        elif root_node.title != project.name:
            root_node = self._tree_repository.update_title(root_node.id, project.name)
        if root_node.metadata_json.get("description") != project.description:
            root_node = self._tree_repository.update_metadata(root_node.id, {"description": project.description})
        return project, root_node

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
        return user_owns_personal_project(project, self._settings_service.get_current_user_id())

    def _require_personal_project(self, project_id: int) -> Project:
        project = self._project_repository.get(project_id)
        if project is None:
            raise LookupError(f"Project {project_id} was not found")
        if not user_owns_personal_project(project, self._settings_service.get_current_user_id()):
            raise PermissionError("You do not have access to this project.")
        return project

    def _require_personal_node(self, node_id: int) -> TreeNode:
        node = self._tree_repository.get(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        self._require_personal_project(node.project_id)
        return node

    def _require_personal_conversation(self, conversation_id: int) -> Conversation:
        conversation = self._conversation_repository.get(conversation_id)
        if conversation is None:
            raise LookupError(f"Conversation {conversation_id} was not found")
        self._require_personal_project(conversation.project_id)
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
        default_agent = self._agent_repository.ensure_default_agent()
        self._agent_instance_repository.create(
            conversation_id=conversation.id,
            agent_id=default_agent.id,
            is_active=True,
        )
        return tree_node, conversation

    def _require_container_node(self, selected_node_id: int) -> TreeNode:
        selected = self.get_node(selected_node_id)
        if selected is None:
            raise LookupError(f"Tree node {selected_node_id} was not found")
        if selected.node_type == "conversation":
            if selected.parent_id is None:
                raise ValueError("Conversation nodes must have a parent container")
            parent = self.get_node(selected.parent_id)
            if parent is None:
                raise LookupError(f"Parent node {selected.parent_id} was not found")
            return parent
        return selected

    def _require_movable_node(self, node_id: int) -> TreeNode:
        node = self.get_node(node_id)
        if node is None:
            raise LookupError(f"Tree node {node_id} was not found")
        if node.node_type == "project":
            raise ValueError("Project roots cannot be moved.")
        return node

    def _require_move_destination(self, node_id: int) -> TreeNode:
        node = self.get_node(node_id)
        if node is None:
            raise LookupError(f"Destination node {node_id} was not found")
        if node.node_type not in {"project", "category"}:
            raise ValueError("Nodes can only be moved under a project root or category.")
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
            return "No project instructions"
        if len(normalized) <= limit:
            return normalized
        return normalized[: limit - 3].rstrip() + "..."

    def _make_browse_entry(
        self,
        node: TreeNode,
        *,
        child_count: int,
        conversation: Conversation | None,
    ) -> WorkspaceBrowseEntry:
        return WorkspaceBrowseEntry(
            node_id=node.id,
            project_id=node.project_id,
            node_type=node.node_type,
            title=node.title,
            path=self._format_tree_path(self.get_node_path(node.id)),
            is_container=node.node_type in {"project", "category"},
            child_count=child_count if node.node_type in {"project", "category"} else 0,
            conversation_id=conversation.id if conversation is not None else None,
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
    def _browse_sort_key(node: TreeNode) -> tuple[int, int, str]:
        return (int(node.sort_order), int(node.id), node.title.casefold())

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
