from __future__ import annotations

import html
import json
from typing import TYPE_CHECKING

from PyQt6.QtCore import QItemSelectionModel, QPoint, QTimer, Qt
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextBrowser,
    QToolBar,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

from ui.app.config import APP_NAME, apply_theme
from ui.render.markdown import render_markdown
from ui.chat_window import ChatWindow
from ui.dialogs.category_settings_dialog import CategorySettingsDialog
from ui.dialogs.conversation_settings_dialog import ConversationSettingsDialog
from ui.dialogs.move_node_dialog import MoveNodeDialog
from ui.dialogs.project_dialog import ProjectDialog
from ui.dialogs.remote_alias_dialog import RemoteAliasDialog
from ui.dialogs.settings_dialog import SettingsDialog
from ui.tree_model import WorkspaceTreeModel

if TYPE_CHECKING:
    from ui.app.bootstrap import AppServices
    from backend.models.tree_node import TreeNode
    from services.api_metrics_service import APIMetricsSnapshot


class MainWindow(QMainWindow):
    _CONVERSATION_PREVIEW_MESSAGE_LIMIT = 10

    def __init__(self, *, services: "AppServices") -> None:
        super().__init__()
        self._services = services
        self._chat_windows: dict[int, ChatWindow] = {}
        self._app_shutting_down = False
        self._shutdown_finalized = False
        self._preserved_open_chat_window_ids: list[int] = []
        self._tree_model = WorkspaceTreeModel()
        self._api_metrics_snapshot = self._services.api_metrics_service.current_snapshot()

        self.resize(1280, 780)

        self._tree_view = QTreeView()
        self._tree_view.setModel(self._tree_model)
        self._tree_view.setHeaderHidden(False)
        self._tree_view.setUniformRowHeights(True)
        self._tree_view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._tree_view.setDragEnabled(True)
        self._tree_view.setAcceptDrops(True)
        self._tree_view.setDropIndicatorShown(True)
        self._tree_view.setDragDropMode(QAbstractItemView.DragDropMode.DragDrop)
        self._tree_view.setDefaultDropAction(Qt.DropAction.MoveAction)
        self._tree_view.doubleClicked.connect(self._open_conversation_from_index)
        self._tree_view.customContextMenuRequested.connect(self._open_tree_context_menu)
        self._tree_view.selectionModel().selectionChanged.connect(lambda *_: self._on_selection_changed())
        self._tree_view.expanded.connect(self._on_tree_expanded)
        self._tree_view.collapsed.connect(lambda _: self._save_tree_state())
        self._tree_model.categoryDropped.connect(self._handle_category_drop)

        self._preview = QTextBrowser()
        self._preview.setOpenExternalLinks(True)
        self._preview.setHtml(self._welcome_html())
        self._preview.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._preview.customContextMenuRequested.connect(self._open_preview_context_menu)

        self._preview_new_root_category_button = QPushButton("New Root Category")
        self._preview_new_root_category_button.clicked.connect(self._create_project)
        self._preview_new_conversation_button = QPushButton("New Conversation")
        self._preview_new_conversation_button.clicked.connect(self._create_conversation)
        self._preview_project_settings_button = QPushButton("Workspace Defaults")
        self._preview_project_settings_button.clicked.connect(self._open_project_settings)
        self._preview_category_settings_button = QPushButton("Category Settings")
        self._preview_category_settings_button.clicked.connect(self._open_category_settings)
        self._preview_new_category_button = QPushButton("New Category")
        self._preview_new_category_button.clicked.connect(self._create_category)
        self._preview_new_remote_alias_button = QPushButton("New Remote Alias")
        self._preview_new_remote_alias_button.clicked.connect(self._create_remote_alias)
        self._preview_refresh_folder_button = QPushButton("Refresh Folder")
        self._preview_refresh_folder_button.clicked.connect(self._refresh_selected_remote_folder)
        self._preview_move_button = QPushButton("Move")
        self._preview_move_button.clicked.connect(self._move_selected)
        self._preview_open_chat_button = QPushButton("Open Chat")
        self._preview_open_chat_button.clicked.connect(self._open_selected_conversation)
        self._preview_conversation_settings_button = QPushButton("Conversation Settings")
        self._preview_conversation_settings_button.clicked.connect(self._open_conversation_settings)

        action_row = QHBoxLayout()
        action_row.setContentsMargins(0, 0, 0, 0)
        action_row.setSpacing(8)
        action_row.addWidget(self._preview_new_root_category_button)
        action_row.addWidget(self._preview_new_conversation_button)
        action_row.addWidget(self._preview_project_settings_button)
        action_row.addWidget(self._preview_category_settings_button)
        action_row.addWidget(self._preview_new_category_button)
        action_row.addWidget(self._preview_new_remote_alias_button)
        action_row.addWidget(self._preview_refresh_folder_button)
        action_row.addWidget(self._preview_move_button)
        action_row.addWidget(self._preview_open_chat_button)
        action_row.addWidget(self._preview_conversation_settings_button)
        action_row.addStretch(1)

        preview_container = QWidget()
        preview_layout = QVBoxLayout(preview_container)
        preview_layout.setContentsMargins(12, 12, 12, 12)
        preview_layout.setSpacing(10)
        preview_layout.addLayout(action_row)
        preview_layout.addWidget(self._preview, 1)

        self._splitter = QSplitter()
        self._splitter.addWidget(self._tree_view)
        self._splitter.addWidget(preview_container)
        self._splitter.setStretchFactor(0, 0)
        self._splitter.setStretchFactor(1, 1)

        self.setCentralWidget(self._splitter)

        self._create_actions()
        self._create_toolbar()

        self._services.window_state_service.restore_main_window(self)
        self._services.window_state_service.restore_main_splitter(self._splitter)
        self._services.api_metrics_service.snapshot_changed.connect(self._apply_api_metrics_snapshot)
        self._services.backend_connection.event_received.connect(self._on_backend_event)
        self._apply_api_metrics_snapshot(self._api_metrics_snapshot)
        self._preview_refresh_timer = QTimer(self)
        self._preview_refresh_timer.setSingleShot(True)
        self._preview_refresh_timer.setInterval(180)
        self._preview_refresh_timer.timeout.connect(self._refresh_selected_preview)
        self.refresh_workspace()
        self._services.api_metrics_service.start()

        if self._services.settings_service.should_restore_open_windows():
            QTimer.singleShot(0, self._restore_open_windows)

    def closeEvent(self, event) -> None:  # noqa: N802
        if self._app_shutting_down:
            event.accept()
            return
        self._app_shutting_down = True
        self._preserved_open_chat_window_ids = sorted(self._chat_windows)
        self._services.window_state_service.save_main_window(self)
        self._services.window_state_service.save_main_splitter(self._splitter)
        self._save_tree_state()
        self._services.window_state_service.set_open_chat_windows(self._preserved_open_chat_window_ids)
        self.hide()
        event.accept()
        app = QApplication.instance()
        if app is not None:
            QTimer.singleShot(0, app.quit)

    def _finalize_app_shutdown(self) -> None:
        if self._shutdown_finalized:
            return
        self._shutdown_finalized = True
        self._services.api_metrics_service.stop()
        try:
            self._services.api_metrics_service.snapshot_changed.disconnect(self._apply_api_metrics_snapshot)
        except TypeError:
            pass
        try:
            self._services.backend_connection.event_received.disconnect(self._on_backend_event)
        except TypeError:
            pass
        for window in list(self._chat_windows.values()):
            window.hide()
        self._services.backend_connection.close()
        self._services.backend_process_manager.shutdown()
        app = QApplication.instance()
        if app is not None:
            app.quit()

    def refresh_workspace(self, selected_node_id: object | None = None) -> None:
        expanded_ids = self._capture_expanded_ids() or self._services.window_state_service.get_tree_expanded_ids()
        if selected_node_id is None:
            selected_node_id = self._services.window_state_service.get_selected_tree_node_id()

        snapshot = self._services.workspace_service.load_workspace()
        self._tree_model.load(
            projects=snapshot.projects,
            tree_nodes=snapshot.tree_nodes,
            conversations_by_tree_node=snapshot.conversations_by_tree_node,
        )
        self._tree_view.expandToDepth(0)
        for node_id in expanded_ids:
            index = self._tree_model.index_for_node_id(node_id)
            if index.isValid():
                self._tree_view.expand(index)

        if selected_node_id is not None:
            index = self._tree_model.index_for_node_id(selected_node_id)
            if index.isValid():
                self._tree_view.selectionModel().select(
                    index,
                    QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
                )
                self._tree_view.setCurrentIndex(index)
                self._tree_view.scrollTo(index)
                self._show_preview(selected_node_id, fallback_node=self._tree_model.node_from_index(index))
                self._sync_action_state()
                return
        self._preview.setHtml(self._welcome_html())
        self._sync_action_state()

    def _create_actions(self) -> None:
        self._new_project_action = QAction("New Root Category", self)
        self._new_project_action.triggered.connect(self._create_project)

        self._new_category_action = QAction("New Category", self)
        self._new_category_action.triggered.connect(self._create_category)

        self._new_remote_alias_action = QAction("New Remote Alias", self)
        self._new_remote_alias_action.triggered.connect(self._create_remote_alias)

        self._refresh_folder_action = QAction("Refresh Folder", self)
        self._refresh_folder_action.triggered.connect(self._refresh_selected_remote_folder)

        self._new_conversation_action = QAction("New Conversation", self)
        self._new_conversation_action.triggered.connect(self._create_conversation)

        self._project_settings_action = QAction("Workspace Defaults", self)
        self._project_settings_action.triggered.connect(self._open_project_settings)

        self._category_settings_action = QAction("Category Settings", self)
        self._category_settings_action.triggered.connect(self._open_category_settings)

        self._conversation_settings_action = QAction("Conversation Settings", self)
        self._conversation_settings_action.triggered.connect(self._open_conversation_settings)

        self._rename_action = QAction("Rename", self)
        self._rename_action.triggered.connect(self._rename_selected)

        self._move_action = QAction("Move To...", self)
        self._move_action.triggered.connect(self._move_selected)

        self._delete_action = QAction("Delete / Archive", self)
        self._delete_action.triggered.connect(self._delete_selected)

        self._open_action = QAction("Open Conversation", self)
        self._open_action.triggered.connect(self._open_selected_conversation)

        self._settings_action = QAction("Workspace Defaults", self)
        self._settings_action.triggered.connect(self._open_settings)

        self._show_workspace_toolbar_action = QAction("Show Workspace Toolbar", self)
        self._show_workspace_toolbar_action.setShortcut("Ctrl+Shift+T")
        self._show_workspace_toolbar_action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._show_workspace_toolbar_action.triggered.connect(self._show_workspace_toolbar)
        self.addAction(self._show_workspace_toolbar_action)

        self.menuBar().hide()

    def _create_toolbar(self) -> None:
        self._workspace_toolbar = QToolBar("Workspace", self)
        self._workspace_toolbar.setObjectName("workspace_toolbar")
        self._workspace_toolbar.addAction(self._new_project_action)
        self._workspace_toolbar.addAction(self._new_category_action)
        self._workspace_toolbar.addAction(self._new_remote_alias_action)
        self._workspace_toolbar.addAction(self._new_conversation_action)
        self._workspace_toolbar.addAction(self._refresh_folder_action)
        self._workspace_toolbar.addSeparator()
        self._workspace_toolbar.addAction(self._project_settings_action)
        self._workspace_toolbar.addAction(self._category_settings_action)
        self._workspace_toolbar.addAction(self._conversation_settings_action)
        self._workspace_toolbar.addSeparator()
        self._workspace_toolbar.addAction(self._rename_action)
        self._workspace_toolbar.addAction(self._move_action)
        self._workspace_toolbar.addAction(self._delete_action)
        self._workspace_toolbar.addSeparator()
        self._workspace_toolbar.addAction(self._open_action)
        self._workspace_toolbar.addAction(self._settings_action)
        self.addToolBar(self._workspace_toolbar)

    def _current_node(self) -> TreeNode | None:
        return self._tree_model.node_from_index(self._tree_view.currentIndex())

    def _create_project(self) -> None:
        global_settings = self._services.settings_service.get_global_settings()
        dialog = ProjectDialog(
            title="New Root Category",
            default_model=None,
            default_response_profile=None,
            default_reasoning_effort=None,
            instruction_text="",
            instruction_mode="inherit",
            default_temperature=None,
            inherit_by_default=global_settings.new_conversation_inherits_project_settings,
            recent_models=self._services.settings_service.get_recent_models(),
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if not dialog.name():
            QMessageBox.warning(self, "Root Category Name Required", "Enter a root category name.")
            return
        try:
            root_node = self._services.workspace_service.create_category(
                0,
                title=dialog.name(),
                description=dialog.description(),
                default_model=dialog.default_model(),
                default_response_profile=dialog.default_response_profile(),
                default_reasoning_effort=dialog.default_reasoning_effort(),
                instruction_text=dialog.instruction_text(),
                instruction_mode=dialog.instruction_mode(),
                default_temperature=dialog.default_temperature(),
                inherit_by_default=dialog.inherit_by_default(),
            )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Create Root Category", str(exc))
            return
        self.refresh_workspace(selected_node_id=root_node.id)

    def _create_category(self) -> None:
        node = self._current_node()
        if node is None:
            QMessageBox.information(self, "Select a Parent", "Select a category first.")
            return
        dialog = CategorySettingsDialog(
            title="New Category",
            recent_models=self._services.settings_service.get_recent_models(),
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if not dialog.category_title():
            QMessageBox.warning(self, "Category Title Required", "Enter a category title.")
            return
        try:
            category = self._services.workspace_service.create_category(
                node.id,
                title=dialog.category_title(),
                description=dialog.description(),
                default_model=dialog.default_model(),
                default_response_profile=dialog.default_response_profile(),
                default_reasoning_effort=dialog.default_reasoning_effort(),
                instruction_text=dialog.instruction_text(),
                instruction_mode=dialog.instruction_mode(),
                default_temperature=dialog.default_temperature(),
                can_read_parent_memories=dialog.can_read_parent_memories(),
            )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Create Category", str(exc))
            return
        self.refresh_workspace(selected_node_id=category.id)

    def _create_remote_alias(self) -> None:
        node = self._current_node()
        parent_node_id = 0 if node is None else node.id
        dialog = RemoteAliasDialog(parent=self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if not dialog.alias_title():
            QMessageBox.warning(self, "Remote Alias Title Required", "Enter a title for the remote alias.")
            return
        if not dialog.host():
            QMessageBox.warning(self, "Remote Host Required", "Enter the remote backend host.")
            return
        try:
            alias = self._services.workspace_service.create_remote_alias(
                parent_node_id,
                title=dialog.alias_title(),
                host=dialog.host(),
                port=dialog.port(),
                remote_node_id=dialog.remote_node_id(),
                label=dialog.label(),
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Create Remote Alias", str(exc))
            return
        self.refresh_workspace(selected_node_id=alias.id)

    def _create_conversation(self) -> None:
        node = self._current_node()
        if node is None:
            QMessageBox.information(self, "Select a Parent", "Select a category first.")
            return
        try:
            tree_node, conversation = self._services.workspace_service.create_conversation_with_project_defaults(
                node.id,
                title="New Chat",
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Create Conversation", str(exc))
            return
        self.refresh_workspace(selected_node_id=tree_node.id)
        self._open_conversation_window(conversation.id)

    def _open_project_settings(self) -> None:
        node = self._current_node()
        if node is None or node.node_type != "project":
            QMessageBox.information(self, "Select Workspace Defaults", "Select the workspace root to edit its defaults.")
            return
        project = self._services.workspace_service.get_project(node.project_id)
        if project is None:
            return
        dialog = ProjectDialog(
            title="Workspace Defaults",
            name=project.name,
            description=project.description,
            default_model=project.default_model,
            default_response_profile=project.default_response_profile,
            default_reasoning_effort=project.default_reasoning_effort,
            instruction_text=project.instruction_text,
            instruction_mode=project.instruction_mode,
            default_temperature=project.default_temperature,
            inherit_by_default=project.inherit_by_default,
            archived=project.archived,
            show_archived=True,
            recent_models=self._services.settings_service.get_recent_models(),
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if not dialog.name():
            QMessageBox.warning(self, "Workspace Name Required", "Enter a workspace name.")
            return
        try:
            updated_project, root_node = self._services.workspace_service.update_project_settings(
                project.id,
                name=dialog.name(),
                description=dialog.description(),
                default_model=dialog.default_model(),
                default_response_profile=dialog.default_response_profile(),
                default_reasoning_effort=dialog.default_reasoning_effort(),
                instruction_text=dialog.instruction_text(),
                instruction_mode=dialog.instruction_mode(),
                default_temperature=dialog.default_temperature(),
                inherit_by_default=dialog.inherit_by_default(),
                archived=dialog.archived(),
            )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Workspace Defaults", str(exc))
            return

        if updated_project.archived:
            self._close_chat_windows_for_project(updated_project.id)
            self.refresh_workspace(selected_node_id=None)
            return

        self.refresh_workspace(selected_node_id=root_node.id)
        self._refresh_open_chat_windows()

    def _open_category_settings(self) -> None:
        node = self._current_node()
        if node is None or node.node_type != "category":
            QMessageBox.information(self, "Select a Category", "Select a category to edit its settings.")
            return
        if node.local_alias is not None:
            QMessageBox.information(self, "Alias Selected", "Aliases use the target category settings.")
            return
        self._edit_category_settings(node.id)

    def _edit_category_settings(self, node_id: object) -> None:
        node = self._services.workspace_service.get_node(node_id)
        if node is None or node.node_type != "category":
            QMessageBox.warning(self, "Category Not Found", "The selected category is no longer available.")
            return
        try:
            settings = self._services.workspace_service.get_category_settings(node.id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Load Category", str(exc))
            return
        dialog = CategorySettingsDialog(
            title="Category Settings",
            category_title=node.title,
            description=settings.description,
            default_model=settings.default_model,
            default_response_profile=settings.default_response_profile,
            default_reasoning_effort=settings.default_reasoning_effort,
            instruction_text=settings.instruction_text,
            instruction_mode=settings.instruction_mode,
            default_temperature=settings.default_temperature,
            can_read_parent_memories=settings.can_read_parent_memories,
            recent_models=self._services.settings_service.get_recent_models(),
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if not dialog.category_title():
            QMessageBox.warning(self, "Category Title Required", "Enter a category title.")
            return
        try:
            updated = self._services.workspace_service.update_category_settings(
                node.id,
                title=dialog.category_title(),
                description=dialog.description(),
                default_model=dialog.default_model(),
                default_response_profile=dialog.default_response_profile(),
                default_reasoning_effort=dialog.default_reasoning_effort(),
                instruction_text=dialog.instruction_text(),
                instruction_mode=dialog.instruction_mode(),
                default_temperature=dialog.default_temperature(),
                can_read_parent_memories=dialog.can_read_parent_memories(),
            )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Category Settings", str(exc))
            return
        self.refresh_workspace(selected_node_id=updated.id)
        self._refresh_open_chat_windows()

    def _open_conversation_settings(self) -> None:
        node = self._current_node()
        if node is None or node.node_type != "conversation":
            QMessageBox.information(self, "Select a Conversation", "Select a conversation to edit its settings.")
            return
        conversation = self._services.workspace_service.get_conversation_for_node(node.id)
        if conversation is None:
            return
        self._edit_conversation_settings(conversation.id, selected_node_id=node.id)

    def _edit_conversation_settings(self, conversation_id: int, *, selected_node_id: object | None = None) -> None:
        try:
            snapshot = self._services.conversation_service.get_snapshot(conversation_id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Load Conversation", str(exc))
            return
        global_settings = self._services.settings_service.get_global_settings()
        inherited_config = self._services.conversation_service.get_inherited_defaults_config(
            conversation_id,
            conversation=snapshot.conversation,
            project=snapshot.project,
            path=snapshot.path,
        )
        dialog = ConversationSettingsDialog(
            title=snapshot.conversation.title,
            inherits_project_defaults=snapshot.conversation.inherits_project_defaults,
            model_override=snapshot.conversation.model_override,
            response_profile_override=snapshot.conversation.response_profile_override,
            reasoning_effort_override=snapshot.conversation.reasoning_effort_override,
            instruction_override=snapshot.conversation.instruction_override,
            temperature_override=snapshot.conversation.temperature_override,
            apply_global_agent_instructions=snapshot.conversation.apply_global_agent_instructions,
            inherited_model=inherited_config.model,
            inherited_response_profile=inherited_config.response_profile,
            inherited_reasoning_effort=inherited_config.reasoning_effort,
            inherited_instruction_text=inherited_config.instruction_text,
            inherited_temperature=inherited_config.temperature,
            inherited_source_label=inherited_config.source_label,
            inherited_category_titles=inherited_config.applied_category_titles,
            global_model=global_settings.default_model,
            global_response_profile=global_settings.default_response_profile,
            global_reasoning_effort=global_settings.default_reasoning_effort,
            global_instruction_text=global_settings.default_instruction_text,
            global_agent_instructions=global_settings.agent_instructions,
            global_temperature=global_settings.default_temperature,
            recent_models=self._services.settings_service.get_recent_models(),
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        if not dialog.title_value():
            QMessageBox.warning(self, "Conversation Title Required", "Enter a conversation title.")
            return
        try:
            updated = self._services.conversation_service.update_conversation_settings(
                conversation_id,
                title=dialog.title_value(),
                inherits_project_defaults=dialog.inherits_project_defaults(),
                model_override=dialog.model_override(),
                response_profile_override=dialog.response_profile_override(),
                reasoning_effort_override=dialog.reasoning_effort_override(),
                instruction_override=dialog.instruction_override(),
                temperature_override=dialog.temperature_override(),
                apply_global_agent_instructions=dialog.apply_global_agent_instructions(),
            )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Conversation Settings", str(exc))
            return

        target_node_id = selected_node_id or updated.tree_node_id
        self.refresh_workspace(selected_node_id=target_node_id)
        window = self._chat_windows.get(updated.id)
        if window is not None:
            window.refresh_from_database(force_full=False)

    def _rename_selected(self) -> None:
        node = self._current_node()
        if node is None:
            return
        if node.node_type == "project":
            self._open_project_settings()
            return
        if node.is_conversation:
            self._open_conversation_settings()
            return
        if node.node_type == "remote_alias":
            QMessageBox.information(self, "Remote Alias Selected", "Remote alias editing is not available yet.")
            return
        if node.node_type == "file":
            QMessageBox.information(self, "File Selected", "File nodes are read-only.")
            return
        if node.node_type == "interface":
            QMessageBox.information(
                self,
                "Interface Selected",
                "Interactive interface editing is available in the web client. The desktop preview is read-only for now.",
            )
            return
        if node.local_alias is not None:
            QMessageBox.information(self, "Alias Selected", "Aliases use the target category settings.")
            return
        self._open_category_settings()

    def _handle_category_drop(self, source_node_id: object, target_parent_id: object) -> None:
        source = self._services.workspace_service.get_node(source_node_id)
        target = self._services.workspace_service.get_node(target_parent_id)
        if source is None or target is None:
            QMessageBox.warning(self, "Unable to Drop Category", "The category or destination is no longer available.")
            return
        try:
            options = self._services.workspace_service.get_category_drop_options(source_node_id, target_parent_id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Drop Category", str(exc))
            return

        action = self._choose_category_drop_action(source.title, target.title, options.can_move, options.can_alias)
        if action is None:
            return
        try:
            if action == "move":
                moved = self._services.workspace_service.move_node(source_node_id, target_parent_id)
                self.refresh_workspace(selected_node_id=moved.id)
                self._refresh_open_chat_windows()
                return
            alias = self._services.workspace_service.create_local_alias(
                target_parent_id,
                source_node_id,
                title=source.title,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Drop Category", str(exc))
            return
        self.refresh_workspace(selected_node_id=alias.id)

    def _choose_category_drop_action(
        self,
        source_title: str,
        target_title: str,
        can_move: bool,
        can_alias: bool,
    ) -> str | None:
        if can_move and can_alias:
            box = QMessageBox(self)
            box.setIcon(QMessageBox.Icon.Question)
            box.setWindowTitle("Move or Create Alias")
            box.setText(f"Drop '{source_title}' into '{target_title}'?")
            box.setInformativeText("Move/Rename changes the category location. Create Alias adds a shortcut here.")
            move_button = box.addButton("Move/Rename", QMessageBox.ButtonRole.AcceptRole)
            alias_button = box.addButton("Create Alias", QMessageBox.ButtonRole.ActionRole)
            box.addButton(QMessageBox.StandardButton.Cancel)
            box.exec()
            clicked = box.clickedButton()
            if clicked == move_button:
                return "move"
            if clicked == alias_button:
                return "alias"
            return None
        if can_alias:
            result = QMessageBox.question(
                self,
                "Create Alias",
                f"Create an alias to '{source_title}' in '{target_title}'?",
            )
            return "alias" if result == QMessageBox.StandardButton.Yes else None
        if can_move:
            result = QMessageBox.question(
                self,
                "Move Category",
                f"Move '{source_title}' into '{target_title}'?",
            )
            return "move" if result == QMessageBox.StandardButton.Yes else None
        QMessageBox.information(
            self,
            "Drop Not Available",
            "You can create an alias only where you have write access, and move only where you can write both categories.",
        )
        return None

    def _move_selected(self) -> None:
        node = self._current_node()
        if node is None or node.node_type == "project":
            QMessageBox.information(self, "Select a Category or Conversation", "Select a category or conversation to move.")
            return
        try:
            current_parent_path = self._current_parent_path_label(node)
            targets = self._services.workspace_service.list_move_targets(node.id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Prepare Move", str(exc))
            return

        dialog = MoveNodeDialog(
            node_title=node.title,
            node_type=node.node_type,
            current_parent_label=current_parent_path,
            targets=targets,
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        target_node_id = dialog.target_node_id()
        if target_node_id is None:
            return
        try:
            moved = self._services.workspace_service.move_node(node.id, target_node_id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Move Node", str(exc))
            return
        self.refresh_workspace(selected_node_id=moved.id)
        self._refresh_open_chat_windows()

    def _delete_selected(self) -> None:
        node = self._current_node()
        if node is None:
            return
        action = "archive" if node.is_conversation or node.node_type == "project" else "delete"
        title = f"Confirm {action.title()}"
        message = f"Do you want to {action} '{node.title}'?"
        if QMessageBox.question(self, title, message) != QMessageBox.StandardButton.Yes:
            return
        conversation = self._services.workspace_service.get_conversation_for_node(node.id)
        project_id = node.project_id if node.node_type == "project" else None
        self._services.workspace_service.delete_or_archive_node(node.id)
        if conversation is not None and conversation.id in self._chat_windows:
            self._chat_windows[conversation.id].close()
        if project_id is not None:
            self._close_chat_windows_for_project(project_id)
        self.refresh_workspace()

    def _open_selected_conversation(self) -> None:
        index = self._tree_view.currentIndex()
        self._open_conversation_from_index(index)

    def _open_conversation_from_index(self, index) -> None:
        conversation = self._tree_model.conversation_from_index(index)
        if conversation is None:
            return
        self._open_conversation_window(conversation.id)

    def _open_conversation_window(self, conversation_id: int) -> None:
        window = self._chat_windows.get(conversation_id)
        if window is not None:
            window.show()
            window.raise_()
            window.activateWindow()
            return
        try:
            window = ChatWindow(conversation_id=conversation_id, services=self._services, parent=self)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Open Conversation", str(exc))
            return
        window.closed_for_conversation.connect(self._on_chat_window_closed)
        self._chat_windows[conversation_id] = window
        window.show()
        self._services.window_state_service.set_open_chat_windows(sorted(self._chat_windows))

    def _on_chat_window_closed(self, conversation_id: int) -> None:
        self._chat_windows.pop(conversation_id, None)
        if self._app_shutting_down:
            return
        self._services.window_state_service.set_open_chat_windows(sorted(self._chat_windows))

    def _restore_open_windows(self) -> None:
        for conversation_id in self._services.window_state_service.get_open_chat_windows():
            conversation = self._services.conversation_service.get_conversation(conversation_id)
            if conversation is None or conversation.archived:
                continue
            project = self._services.workspace_service.get_project(conversation.project_id)
            if project is None or project.archived:
                continue
            self._open_conversation_window(conversation_id)

    def _open_settings(self) -> None:
        global_settings = self._services.settings_service.get_global_settings()
        dialog = SettingsDialog(
            api_key=global_settings.api_key,
            admin_api_key=global_settings.admin_api_key,
            login_name=global_settings.login_name,
            user_display_name=global_settings.user_display_name,
            user_role=global_settings.user_role,
            can_manage_global_settings=global_settings.can_manage_global_settings,
            agent_instructions=global_settings.agent_instructions,
            model=global_settings.default_model,
            default_response_profile=global_settings.default_response_profile,
            default_reasoning_effort=global_settings.default_reasoning_effort,
            default_instruction_text=global_settings.default_instruction_text,
            default_temperature=global_settings.default_temperature,
            theme=global_settings.theme,
            restore_open_windows=global_settings.restore_open_windows,
            new_conversation_inherits_project_settings=global_settings.new_conversation_inherits_project_settings,
            auto_generate_titles=global_settings.auto_generate_titles,
            recent_models=self._services.settings_service.get_recent_models(),
            parent=self,
        )
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        try:
            if global_settings.can_manage_global_settings:
                self._services.settings_service.set_api_key(dialog.api_key())
                self._services.settings_service.set_admin_api_key(dialog.admin_api_key())
                self._services.settings_service.set_agent_instructions(dialog.agent_instructions())
                self._services.settings_service.set_default_model(dialog.model())
                self._services.settings_service.set_default_response_profile(dialog.default_response_profile())
                self._services.settings_service.set_default_reasoning_effort(dialog.default_reasoning_effort())
                self._services.settings_service.set_default_instruction_text(dialog.default_instruction_text())
                self._services.settings_service.set_default_temperature(dialog.default_temperature())
            self._services.settings_service.set_theme(dialog.theme())
            self._services.settings_service.set_restore_open_windows(dialog.restore_open_windows())
            if global_settings.can_manage_global_settings:
                self._services.settings_service.set_new_conversations_inherit_project_settings(
                    dialog.new_conversation_inherits_project_settings()
                )
                self._services.settings_service.set_auto_generate_titles(dialog.auto_generate_titles())
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, dialog.theme())
        for window in self._chat_windows.values():
            window.apply_theme(dialog.theme())
            window.refresh_from_database(force_full=False)
        self._services.api_metrics_service.refresh_now(force=True)
        self.refresh_workspace(selected_node_id=self._services.window_state_service.get_selected_tree_node_id())

    def _on_selection_changed(self) -> None:
        node = self._current_node()
        self._services.window_state_service.set_selected_tree_node_id(node.id if node else None)
        if node is not None:
            self._show_preview(node.id, fallback_node=node)
        else:
            self._preview.setHtml(self._welcome_html())
        self._sync_action_state()

    def _on_tree_expanded(self, index) -> None:
        self._save_tree_state()
        if not index.isValid() or not self._tree_model.should_fetch_children(index):
            return
        node = self._tree_model.node_from_index(index)
        if node is None:
            return
        self._refresh_remote_folder(node, expand=True)

    def _refresh_selected_remote_folder(self) -> None:
        node = self._current_node()
        if node is None:
            return
        self._refresh_remote_folder(node, expand=True)

    def _refresh_remote_folder(self, node: "TreeNode", *, expand: bool) -> None:
        try:
            children = self._services.workspace_service.list_node_children(node.id)
        except Exception as exc:
            self._preview.setHtml(f"<p>{html.escape(str(exc))}</p>")
            return
        self._tree_model.replace_children(node.id, children)
        index = self._tree_model.index_for_node_id(node.id)
        if expand and index.isValid():
            self._tree_view.expand(index)
        if self._current_node() is not None and self._current_node().id == node.id:
            self._show_preview(node.id, fallback_node=self._tree_model.node_from_index(index))
        self._save_tree_state()

    def _show_preview(self, node_id: object, *, fallback_node: "TreeNode | None" = None) -> None:
        node = self._services.workspace_service.get_node(node_id)
        if node is None and fallback_node is not None and str(fallback_node.id) == str(node_id):
            node = fallback_node
        if node is None:
            self._preview.setHtml(self._welcome_html())
            self._sync_action_state()
            return
        try:
            if node.node_type == "project":
                summary = self._services.workspace_service.get_project_summary(node.project_id)
                self._preview.setHtml(self._project_summary_html(summary))
            elif node.is_conversation:
                conversation = self._services.workspace_service.get_conversation_for_node(node.id)
                if conversation is None:
                    raise LookupError(f"Conversation for node {node.id} was not found")
                snapshot = self._services.conversation_service.get_snapshot(conversation.id)
                self._preview.setHtml(self._conversation_summary_html(snapshot))
            elif node.node_type == "remote_alias":
                self._preview.setHtml(self._remote_alias_summary_html(node))
            elif node.node_type == "file":
                self._preview.setHtml(self._file_summary_html(node))
            elif node.node_type == "interface":
                self._preview.setHtml(self._interface_summary_html(node))
            elif node.node_type == "category" and self._is_remote_tree_node(node):
                self._preview.setHtml(self._connector_category_summary_html(node))
            elif node.local_alias is not None:
                self._preview.setHtml(self._local_alias_summary_html(node))
            else:
                summary = self._services.workspace_service.get_category_summary(node.id)
                self._preview.setHtml(self._category_summary_html(summary))
        except Exception as exc:
            self._preview.setHtml(f"<p>{html.escape(str(exc))}</p>")
        self._sync_action_state()

    def _sync_action_state(self) -> None:
        node = self._current_node()
        has_node = node is not None
        is_project = bool(node and node.node_type == "project")
        is_category = bool(node and node.node_type == "category")
        is_conversation = bool(node and node.is_conversation)
        is_file = bool(node and node.node_type == "file")
        is_interface = bool(node and node.node_type == "interface")
        is_alias = bool(node and node.local_alias is not None)
        is_read_only = bool(node and (self._is_remote_tree_node(node) or node.metadata_json.get("read_only")))
        can_refresh_folder = bool(
            node
            and (
                node.node_type == "remote_alias"
                or (node.node_type == "category" and self._is_remote_tree_node(node))
            )
        )
        can_contain_children = bool(node and node.can_have_children and not is_read_only)
        can_spawn_conversation = bool(node and node.can_have_children and not is_read_only)
        can_create_remote_alias = node is None or bool(
            node and node.can_have_children and not is_read_only
        )
        can_move = bool(node and node.node_type != "project" and not self._is_remote_tree_node(node))

        self._new_project_action.setEnabled(True)
        self._new_category_action.setEnabled(can_contain_children)
        self._new_remote_alias_action.setEnabled(can_create_remote_alias)
        self._refresh_folder_action.setEnabled(can_refresh_folder)
        self._new_conversation_action.setEnabled(can_spawn_conversation)
        self._project_settings_action.setEnabled(is_project)
        self._category_settings_action.setEnabled(is_category and not is_alias)
        self._conversation_settings_action.setEnabled(is_conversation)
        self._rename_action.setEnabled(has_node and not is_alias and not is_file and not is_interface and not is_read_only)
        self._move_action.setEnabled(can_move)
        self._delete_action.setEnabled(has_node and not is_project)
        self._open_action.setEnabled(is_conversation)

        self._preview_new_root_category_button.setVisible(node is None)
        self._preview_new_conversation_button.setVisible(can_spawn_conversation)
        self._preview_project_settings_button.setVisible(is_project)
        self._preview_category_settings_button.setVisible(is_category and not is_alias)
        self._preview_new_category_button.setVisible(can_contain_children)
        self._preview_new_remote_alias_button.setVisible(can_create_remote_alias)
        self._preview_refresh_folder_button.setVisible(can_refresh_folder)
        self._preview_move_button.setVisible(can_move)
        self._preview_open_chat_button.setVisible(is_conversation)
        self._preview_conversation_settings_button.setVisible(is_conversation)

    def _open_tree_context_menu(self, position: QPoint) -> None:
        index = self._tree_view.indexAt(position)
        if index.isValid():
            self._tree_view.setCurrentIndex(index)
        node = self._current_node()
        menu = QMenu(self)
        if node is None:
            menu.addAction(self._new_project_action)
            menu.addAction(self._new_remote_alias_action)
            menu.addSeparator()
            menu.addAction(self._show_workspace_toolbar_action)
            menu.addAction(self._agent_editor_action)
            menu.addAction(self._settings_action)
            menu.exec(self._tree_view.viewport().mapToGlobal(position))
            return
        if node.can_have_children and not is_conversation:
            menu.addAction(self._new_category_action)
            menu.addAction(self._new_remote_alias_action)
            menu.addAction(self._new_conversation_action)
            if self._refresh_folder_action.isEnabled():
                menu.addAction(self._refresh_folder_action)
        elif is_conversation:
            menu.addAction(self._open_action)
            menu.addAction(self._conversation_settings_action)
            menu.addAction(self._new_category_action)
            menu.addAction(self._new_remote_alias_action)
            menu.addAction(self._new_conversation_action)
        elif self._refresh_folder_action.isEnabled():
            menu.addAction(self._refresh_folder_action)
        if node.node_type == "project":
            menu.addAction(self._project_settings_action)
        if node.node_type == "category" and node.local_alias is None:
            menu.addAction(self._category_settings_action)
        if node.node_type != "project":
            menu.addAction(self._move_action)
        menu.addSeparator()
        menu.addAction(self._rename_action)
        if node.node_type != "project":
            menu.addAction(self._delete_action)
        menu.addSeparator()
        menu.addAction(self._show_workspace_toolbar_action)
        menu.addAction(self._agent_editor_action)
        menu.exec(self._tree_view.viewport().mapToGlobal(position))

    def _open_preview_context_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction(self._new_project_action)
        menu.addAction(self._new_remote_alias_action)
        if self._refresh_folder_action.isEnabled():
            menu.addAction(self._refresh_folder_action)
        menu.addSeparator()
        menu.addAction(self._show_workspace_toolbar_action)
        menu.addAction(self._agent_editor_action)
        menu.addAction(self._settings_action)
        menu.exec(self._preview.mapToGlobal(position))

    def _capture_expanded_ids(self) -> list[object]:
        node_ids: list[object] = []
        for node_id in self._tree_model.all_node_ids():
            index = self._tree_model.index_for_node_id(node_id)
            if index.isValid() and self._tree_view.isExpanded(index):
                node_ids.append(node_id)
        return node_ids

    def _save_tree_state(self) -> None:
        self._services.window_state_service.set_tree_expanded_ids(self._capture_expanded_ids())

    def _refresh_open_chat_windows(self) -> None:
        for window in self._chat_windows.values():
            window.refresh_from_database(force_full=False)

    def _refresh_selected_preview(self) -> None:
        node = self._current_node()
        if node is None:
            self._preview.setHtml(self._welcome_html())
            self._sync_action_state()
            return
        self._show_preview(node.id)

    def _schedule_selected_preview_refresh(
        self,
        *,
        conversation_id: int | None = None,
        node_id: object | None = None,
    ) -> None:
        node = self._current_node()
        if node is None or node.node_type != "conversation":
            return
        selected_conversation = self._tree_model.conversation_from_index(self._tree_view.currentIndex())
        selected_conversation_id = selected_conversation.id if selected_conversation is not None else None
        if conversation_id is not None and selected_conversation_id != conversation_id:
            return
        if node_id is not None and node.id != node_id:
            return
        self._preview_refresh_timer.start()

    def _show_workspace_toolbar(self) -> None:
        self._workspace_toolbar.show()
        self._workspace_toolbar.raise_()

    def _apply_api_metrics_snapshot(self, snapshot: "APIMetricsSnapshot") -> None:
        self._api_metrics_snapshot = snapshot
        self._update_window_title()

    def _on_backend_event(self, event_name: str, data: object) -> None:
        if not isinstance(data, dict):
            return
        reason = str(data.get("reason") or "")
        conversation_id = int(data.get("conversation_id") or 0) if data.get("conversation_id") is not None else None
        node_id = data.get("node_id") if data.get("node_id") is not None else None

        if event_name == "conversation.changed":
            self._schedule_selected_preview_refresh(conversation_id=conversation_id, node_id=node_id)
            return

        if event_name == "workspace.visibility_changed":
            selected_node_id = self._services.window_state_service.get_selected_tree_node_id()
            QTimer.singleShot(0, lambda: self.refresh_workspace(selected_node_id=selected_node_id))
            return

        if event_name != "workspace.changed":
            return

        if reason in {"agent_created", "agent_updated"}:
            self._schedule_selected_preview_refresh()
            return
        if reason in {"executor_registered", "executor_unregistered"}:
            return
        if reason == "conversation_updated":
            scope = str(data.get("scope") or "").strip().lower()
            if scope and scope != "metadata":
                self._schedule_selected_preview_refresh(conversation_id=conversation_id, node_id=node_id)
                return
        if reason in {"chat_prepared", "chat_completed", "chat_cancelled", "chat_failed"}:
            self._schedule_selected_preview_refresh(conversation_id=conversation_id, node_id=node_id)
            return

        selected_node_id = self._services.window_state_service.get_selected_tree_node_id()
        QTimer.singleShot(0, lambda: self.refresh_workspace(selected_node_id=selected_node_id))

    def _close_chat_windows_for_project(self, project_id: int) -> None:
        for conversation_id, window in list(self._chat_windows.items()):
            conversation = self._services.conversation_service.get_conversation(conversation_id)
            if conversation is not None and conversation.project_id == project_id:
                window.close()

    def _current_parent_path_label(self, node: TreeNode) -> str:
        if node.parent_id is None:
            return "Workspace root"
        parent = self._services.workspace_service.get_node(node.parent_id)
        if parent is None:
            return "Workspace root"
        path = " / ".join(item.title for item in self._services.workspace_service.get_node_path(parent.id))
        if parent.node_type == "project":
            return f"{path} (workspace root)" if path else "Workspace root"
        return path

    def _update_window_title(self) -> None:
        metric = self._api_metrics_snapshot.title_text.strip()
        self.setWindowTitle(APP_NAME if not metric else f"{APP_NAME} · {metric}")

    @staticmethod
    def _welcome_html() -> str:
        return (
            "<h2>Workspace</h2>"
            "<p>Select a root category, category, or conversation to see details and actions.</p>"
        )

    @staticmethod
    def _badge_html(text: str, *, accent: str = "#3f79ff") -> str:
        return (
            f"<span style='display:inline-block;padding:3px 8px;border-radius:999px;"
            f"background:{accent}22;border:1px solid {accent}55;color:{accent};font-size:12px;'>"
            f"{html.escape(text)}</span>"
        )

    @staticmethod
    def _instruction_mode_label(mode: str, *, inherit_label: str) -> str:
        normalized = str(mode or "").strip().lower()
        if normalized == "append":
            return "Append to inherited instructions"
        if normalized in {"override", "overwrite"}:
            return "Overwrite inherited instructions"
        return inherit_label

    def _project_summary_html(self, summary) -> str:
        project = summary.project
        global_settings = self._services.settings_service.get_global_settings()
        model = project.default_model or global_settings.default_model
        response_profile = self._services.conversation_service.get_profile_label(
            project.default_response_profile or global_settings.default_response_profile
        )
        effective_reasoning = (
            project.default_reasoning_effort
            or global_settings.default_reasoning_effort
            or self._services.conversation_service.profile_to_reasoning_effort(
                project.default_response_profile or global_settings.default_response_profile
            )
        )
        if not self._services.conversation_service.model_supports_reasoning_effort(model):
            effective_reasoning = "not supported" if effective_reasoning or project.default_response_profile else "model default"
        inherit_label = "New chats inherit workspace defaults" if project.inherit_by_default else "New chats start with standalone overrides"
        instruction_mode_label = self._instruction_mode_label(
            project.instruction_mode,
            inherit_label="Inherit workspace instructions",
        )
        instruction_preview = html.escape(summary.instruction_preview)
        description = html.escape(project.description) if project.description else "No description"
        return (
            f"<h2>{html.escape(project.name)}</h2>"
            f"<p>{self._badge_html('Workspace Defaults')}</p>"
            f"<p><strong>Description:</strong> {description}</p>"
            f"<p><strong>Default model:</strong> {html.escape(model)}</p>"
            f"<p><strong>Response profile:</strong> {html.escape(response_profile)}</p>"
            f"<p><strong>Thinking level:</strong> {html.escape(effective_reasoning or 'Model default')}</p>"
            f"<p><strong>Conversation behavior:</strong> {html.escape(inherit_label)}</p>"
            f"<p><strong>Instruction mode:</strong> {html.escape(instruction_mode_label)}</p>"
            f"<p><strong>Categories:</strong> {summary.category_count} &nbsp; "
            f"<strong>Conversations:</strong> {summary.conversation_count}</p>"
            f"<p><strong>Instruction preview:</strong><br>{instruction_preview}</p>"
        )

    def _conversation_summary_html(self, snapshot) -> str:
        effective = snapshot.effective_config
        instruction_preview = html.escape(
            self._services.conversation_service.get_instruction_preview(effective.instruction_text, limit=220)
        )
        status_badge = "Inherits workspace/category defaults" if effective.inherits_project_defaults else "Custom overrides"
        temperature = f"{effective.temperature:g}" if effective.temperature is not None else "Default"
        response_profile = self._services.conversation_service.get_profile_label(effective.response_profile)
        thinking = self._services.conversation_service.get_reasoning_label(effective)
        category_line = ""
        if effective.applied_category_titles:
            category_line = (
                f"<p><strong>Category defaults:</strong> "
                f"{html.escape(' / '.join(effective.applied_category_titles))}</p>"
            )
        all_previewable_messages = self._previewable_conversation_messages(snapshot.messages, limit=None)
        preview_messages = self._previewable_conversation_messages(snapshot.messages)
        transcript_note = ""
        if not preview_messages:
            transcript_html = (
                "<div style='margin-top:16px;padding:14px 16px;border-radius:12px;"
                "border:1px solid #d0d7e2;background:#f8fafc;color:#526071;'>"
                "No conversation messages yet."
                "</div>"
            )
        else:
            hidden_count = len(all_previewable_messages) - len(preview_messages)
            if hidden_count > 0:
                transcript_note = (
                    f"<p style='color:#6b7280;margin:10px 0 0;'>"
                    f"Showing the most recent {len(preview_messages)} messages."
                    f"</p>"
                )
            transcript_html = "".join(self._conversation_preview_message_html(message) for message in preview_messages)
        return (
            f"<h2>{html.escape(snapshot.conversation.title)}</h2>"
            f"<p>{self._badge_html('Conversation')} {self._badge_html(status_badge, accent='#2c9f6f')}</p>"
            f"<p><strong>Path:</strong> {html.escape(' / '.join(node.title for node in snapshot.path))}</p>"
            f"<p><strong>Active agent:</strong> {html.escape(effective.active_agent_name or 'None')}</p>"
            f"<p><strong>Effective model:</strong> {html.escape(effective.model)}</p>"
            f"<p><strong>Response profile:</strong> {html.escape(response_profile)}</p>"
            f"<p><strong>Thinking level:</strong> {html.escape(thinking)}</p>"
            f"<p><strong>Config source:</strong> {html.escape(effective.source_label)}</p>"
            f"{category_line}"
            f"<p><strong>Temperature:</strong> {html.escape(temperature)}</p>"
            f"<p><strong>Messages:</strong> {len(snapshot.messages)}</p>"
            f"<p><strong>Instruction preview:</strong><br>{instruction_preview}</p>"
            f"{transcript_note}"
            f"<div style='margin-top:16px;display:flex;flex-direction:column;gap:12px;'>{transcript_html}</div>"
        )

    def _previewable_conversation_messages(self, messages, *, limit: int | None = _CONVERSATION_PREVIEW_MESSAGE_LIMIT):
        previewable = [
            message
            for message in messages
            if str(getattr(message, "role", "") or "").strip() not in {"system", "tool"}
            and str(getattr(message, "content_markdown", "") or "").strip()
        ]
        if limit is None or len(previewable) <= limit:
            return previewable
        return previewable[-limit:]

    def _conversation_preview_message_html(self, message) -> str:
        role = self._conversation_preview_visual_role(message)
        speaker = self._conversation_preview_speaker_label(message)
        accent = "#2f7a4d" if role == "user" else "#3f79ff"
        status = str(message.status or "complete").strip().lower()
        status_badge = ""
        if status != "complete":
            status_badge = (
                f" <span style='display:inline-block;padding:2px 7px;border-radius:999px;"
                f"background:{accent}22;border:1px solid {accent}55;color:{accent};font-size:11px;"
                f"text-transform:uppercase;letter-spacing:0.04em;'>{html.escape(status)}</span>"
            )
        meta = self._conversation_preview_meta_text(message)
        meta_html = (
            f"<div style='font-size:12px;color:#6b7280;margin-top:6px;'>{html.escape(meta)}</div>"
            if meta
            else ""
        )
        body_html = render_markdown(message.content_markdown)
        return (
            "<article style='border:1px solid #d8e0ea;border-left:4px solid "
            f"{accent};border-radius:12px;background:#ffffff;overflow:hidden;'>"
            "<header style='display:flex;align-items:center;justify-content:space-between;gap:12px;"
            "padding:10px 14px;background:#f8fafc;border-bottom:1px solid #e5ebf3;'>"
            f"<strong style='color:#1f2937;'>{html.escape(speaker)}</strong>"
            f"{status_badge}"
            "</header>"
            f"<div style='padding:14px 16px;color:#1f2937;line-height:1.55;'>{body_html}{meta_html}</div>"
            "</article>"
        )

    @staticmethod
    def _conversation_preview_speaker_label(message) -> str:
        structured = dict(getattr(message, "content_structured_json", None) or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        participant_name = str(structured.get("participant_name") or "").strip()
        if participant_kind == "human":
            return participant_name or "User"
        if participant_kind == "agent":
            return participant_name or getattr(message, "agent_name_snapshot", "") or "Assistant"
        if str(getattr(message, "role", "") or "").strip().lower() == "user":
            return "User"
        return str(getattr(message, "agent_name_snapshot", "") or "").strip() or "Assistant"

    @staticmethod
    def _conversation_preview_visual_role(message) -> str:
        structured = dict(getattr(message, "content_structured_json", None) or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        if participant_kind == "human":
            return "user"
        if participant_kind == "agent":
            return "assistant"
        return str(getattr(message, "role", "") or "").strip().lower()

    @staticmethod
    def _conversation_preview_meta_text(message) -> str:
        parts: list[str] = []
        structured = dict(getattr(message, "content_structured_json", None) or {})
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        participant_name = str(structured.get("participant_name") or "").strip()
        if participant_kind == "human":
            parts.append(f"human {participant_name or 'User'}")
        elif participant_kind == "agent":
            parts.append(f"agent {participant_name or getattr(message, 'agent_name_snapshot', '') or 'Assistant'}")
        elif str(getattr(message, "role", "") or "").strip().lower() == "assistant":
            agent_name = str(getattr(message, "agent_name_snapshot", "") or "").strip()
            if agent_name:
                parts.append(f"agent {agent_name}")
        timing = structured.get("timing")
        if not isinstance(timing, dict):
            return " · ".join(parts)
        for label, key in (("thought", "thinking_seconds"), ("response", "response_seconds"), ("total", "total_seconds")):
            duration = _format_preview_duration(timing.get(key))
            if duration:
                parts.append(f"{label} {duration}")
        return " · ".join(parts)

    def _category_summary_html(self, summary) -> str:
        settings = summary.settings
        model = settings.default_model or "Inherit from parent"
        response_profile = self._services.conversation_service.get_profile_label(settings.default_response_profile)
        effective_reasoning = (
            settings.default_reasoning_effort
            or self._services.conversation_service.profile_to_reasoning_effort(settings.default_response_profile)
        )
        if settings.default_model and not self._services.conversation_service.model_supports_reasoning_effort(settings.default_model):
            effective_reasoning = "not supported" if effective_reasoning or settings.default_response_profile else "model default"
        instruction_preview = html.escape(summary.instruction_preview)
        description = html.escape(settings.description) if settings.description else "No description"
        path = " / ".join(item.title for item in self._services.workspace_service.get_node_path(summary.node.id))
        temperature = (
            f"{settings.default_temperature:g}"
            if settings.default_temperature is not None
                else "Inherit from parent"
        )
        response_profile_label = response_profile if settings.default_response_profile else "Inherit from parent"
        thinking_label = (
            effective_reasoning
            if effective_reasoning
            else ("Inherit from parent" if not settings.default_reasoning_effort else "Model default")
        )
        mode_label = self._instruction_mode_label(
            settings.instruction_mode,
            inherit_label="Inherit from parent category or workspace",
        )
        memory_label = "Enabled" if settings.can_read_parent_memories else "Disabled"
        return (
            f"<h2>{html.escape(summary.node.title)}</h2>"
            f"<p>{self._badge_html('Category', accent='#8b5cf6')}</p>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
            f"<p><strong>Description:</strong> {description}</p>"
            f"<p><strong>Default model:</strong> {html.escape(model)}</p>"
            f"<p><strong>Response profile:</strong> {html.escape(response_profile_label)}</p>"
            f"<p><strong>Thinking level:</strong> {html.escape(thinking_label)}</p>"
            f"<p><strong>Instruction mode:</strong> {html.escape(mode_label)}</p>"
            f"<p><strong>Read parent memories:</strong> {html.escape(memory_label)}</p>"
            f"<p><strong>Default temperature:</strong> {html.escape(temperature)}</p>"
            f"<p><strong>Descendant categories:</strong> {summary.child_category_count} &nbsp; "
            f"<strong>Descendant conversations:</strong> {summary.child_conversation_count}</p>"
            f"<p><strong>Instruction preview:</strong><br>{instruction_preview}</p>"
        )

    def _remote_alias_summary_html(self, node: "TreeNode") -> str:
        path = " / ".join(item.title for item in self._services.workspace_service.get_node_path(node.id))
        alias = node.remote_alias
        if alias is None:
            return (
                f"<h2>{html.escape(node.title)}</h2>"
                f"<p>{self._badge_html('Remote Alias', accent='#0f766e')}</p>"
                "<p><strong>Status:</strong> Missing remote alias metadata.</p>"
            )
        target = f"{alias.host}:{alias.port}{alias.path}"
        label = alias.label or "Remote backend"
        error_detail = (
            node.metadata_json.get("remote_alias_error")
            or node.metadata_json.get("last_error")
            or node.metadata_json.get("error")
            or ""
        )
        error_html = ""
        if str(error_detail).strip():
            error_html = f"<p><strong>Remote error:</strong> {html.escape(str(error_detail).strip())}</p>"
        return (
            f"<h2>{html.escape(node.title)}</h2>"
            f"<p>{self._badge_html('Remote Alias', accent='#0f766e')} "
            f"{self._badge_html('Read-only', accent='#6b7280')}</p>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
            f"<p><strong>Remote:</strong> {html.escape(target)}</p>"
            f"<p><strong>Label:</strong> {html.escape(label)}</p>"
            f"{error_html}"
            "<p><strong>Permissions:</strong> Local permissions control this graft point. "
            "The remote backend controls access below it.</p>"
        )

    def _file_summary_html(self, node: "TreeNode") -> str:
        if self._is_remote_tree_node(node):
            path = str(node.metadata_json.get("path") or node.title)
        else:
            path = " / ".join(item.title for item in self._services.workspace_service.get_node_path(node.id))
            if not path:
                path = str(node.metadata_json.get("path") or node.title)
        description = str(node.metadata_json.get("description") or "Read-only file node").strip()
        content_html = ""
        try:
            preview = self._services.workspace_service.read_file(node.id, max_bytes=1024 * 1024)
            content = str(preview.get("content") or "")
            truncated = bool(preview.get("truncated"))
            truncated_html = "<p><strong>Preview:</strong> truncated</p>" if truncated else "<p><strong>Preview:</strong></p>"
            content_html = (
                f"{truncated_html}"
                "<pre style='white-space: pre-wrap; font-family: monospace; "
                "font-size: 12px; line-height: 1.45;'>"
                f"{html.escape(content)}</pre>"
            )
        except Exception as exc:
            content_html = f"<p><strong>Preview error:</strong> {html.escape(str(exc))}</p>"
        return (
            f"<h2>{html.escape(node.title)}</h2>"
            f"<p>{self._badge_html('File', accent='#64748b')} "
            f"{self._badge_html('Read-only', accent='#6b7280')}</p>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
            f"<p><strong>Status:</strong> {html.escape(description)}</p>"
            f"{content_html}"
        )

    def _interface_summary_html(self, node: "TreeNode") -> str:
        path = str(node.metadata_json.get("path") or node.title)
        connector = str(node.metadata_json.get("connector") or "remote").strip() or "remote"
        try:
            payload = self._services.workspace_service.read_interface(node.id)
            descriptor = payload.get("descriptor_json")
            state = payload.get("state_json")
            state_token = str(payload.get("state_token") or "")
            descriptor_html = (
                "<pre style='white-space: pre-wrap; font-family: monospace; font-size: 12px; line-height: 1.45;'>"
                f"{html.escape(json.dumps(descriptor, indent=2, sort_keys=True))}</pre>"
                if descriptor is not None
                else "<p>No descriptor returned.</p>"
            )
            state_html = (
                "<pre style='white-space: pre-wrap; font-family: monospace; font-size: 12px; line-height: 1.45;'>"
                f"{html.escape(json.dumps(state, indent=2, sort_keys=True))}</pre>"
                if state is not None
                else "<p>No state returned.</p>"
            )
            token_html = f"<p><strong>State token:</strong> {html.escape(state_token)}</p>" if state_token else ""
            return (
                f"<h2>{html.escape(node.title)}</h2>"
                f"<p>{self._badge_html('Interface', accent='#2563eb')} "
                f"{self._badge_html('Connector-backed', accent='#6b7280')}</p>"
                f"<p><strong>Path:</strong> {html.escape(path)}</p>"
                f"<p><strong>Connector:</strong> {html.escape(connector)}</p>"
                f"{token_html}"
                "<p><strong>Descriptor:</strong></p>"
                f"{descriptor_html}"
                "<p><strong>State:</strong></p>"
                f"{state_html}"
            )
        except Exception as exc:
            return (
                f"<h2>{html.escape(node.title)}</h2>"
                f"<p>{self._badge_html('Interface', accent='#2563eb')}</p>"
                f"<p><strong>Path:</strong> {html.escape(path)}</p>"
                f"<p><strong>Connector:</strong> {html.escape(connector)}</p>"
                f"<p><strong>Load error:</strong> {html.escape(str(exc))}</p>"
            )

    def _connector_category_summary_html(self, node: "TreeNode") -> str:
        path = str(node.metadata_json.get("path") or node.title)
        connector = str(node.metadata_json.get("connector") or "remote").strip() or "remote"
        return (
            f"<h2>{html.escape(node.title)}</h2>"
            f"<p>{self._badge_html('Category', accent='#0f766e')} "
            f"{self._badge_html('Read-only', accent='#6b7280')}</p>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
            f"<p><strong>Connector:</strong> {html.escape(connector)}</p>"
        )

    def _local_alias_summary_html(self, node: "TreeNode") -> str:
        alias = node.local_alias
        if alias is None:
            return f"<h2>{html.escape(node.title)}</h2><p>{self._badge_html('Category', accent='#8b5cf6')}</p>"
        alias_path = " / ".join(item.title for item in self._services.workspace_service.get_node_path(node.id))
        target = self._services.workspace_service.get_node(alias.target_node_id)
        if target is None:
            target_label = f"Node {alias.target_node_id}"
            copied_from = "Target is no longer visible"
        else:
            target_label = target.title
            copied_from = " / ".join(item.title for item in self._services.workspace_service.get_node_path(target.id))
        return (
            f"<h2>{html.escape(node.title)}</h2>"
            f"<p>{self._badge_html('Alias', accent='#0f766e')}</p>"
            f"<p><strong>This category is an alias.</strong></p>"
            f"<p><strong>Target:</strong> {html.escape(target_label)}</p>"
            f"<p><strong>Copied from:</strong> {html.escape(copied_from)}</p>"
            f"<p><strong>Alias location:</strong> {html.escape(alias_path)}</p>"
        )

    @staticmethod
    def _is_remote_tree_node(node: "TreeNode") -> bool:
        return bool(node.metadata_json.get("connector") or node.metadata_json.get("remote_authority"))


def _format_preview_duration(value: object) -> str:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return ""
    if seconds < 1.0:
        return ""
    rounded = int(round(seconds))
    if rounded < 60:
        return f"{rounded}s"
    minutes, remaining = divmod(rounded, 60)
    if remaining:
        return f"{minutes}m {remaining}s"
    return f"{minutes}m"
