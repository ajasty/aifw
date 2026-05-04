from __future__ import annotations

import html
import json
from typing import TYPE_CHECKING, Callable

from PyQt6.QtCore import QModelIndex, QItemSelectionModel, QPoint, QRegularExpression, QTimer, Qt, pyqtSignal
from PyQt6.QtGui import QAction, QActionGroup, QColor, QFont, QSyntaxHighlighter, QTextCharFormat
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QHBoxLayout,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QRadioButton,
    QScrollArea,
    QStackedWidget,
    QSplitter,
    QTextBrowser,
    QTextEdit,
    QPlainTextEdit,
    QToolBar,
    QTreeView,
    QVBoxLayout,
    QWidget,
)

try:
    from pygments.lexers import get_lexer_by_name, guess_lexer_for_filename
    from pygments.styles import get_style_by_name
    from pygments.token import Comment, Error, Generic, Keyword, Name, Number, Operator, String, Text
except ImportError:  # pragma: no cover - optional syntax highlighting enhancement
    get_lexer_by_name = None
    guess_lexer_for_filename = None
    get_style_by_name = None
    Comment = Error = Generic = Keyword = Name = Number = Operator = String = Text = None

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
        self._file_editor_windows: dict[str, _FileEditorWindow] = {}
        self._app_shutting_down = False
        self._shutdown_finalized = False
        self._preserved_open_chat_window_ids: list[int] = []
        self._tree_model = WorkspaceTreeModel()
        self._show_hidden_nodes = self._services.window_state_service.get_show_hidden_nodes()
        self._tree_sort_mode = WorkspaceTreeModel.normalize_sort_mode(
            self._services.window_state_service.get_tree_sort_mode()
        )
        self._api_metrics_snapshot = self._services.api_metrics_service.current_snapshot()
        self._interface_mutation_counter = 0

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
        self._tree_view.doubleClicked.connect(self._open_item_from_index)
        self._tree_view.customContextMenuRequested.connect(self._open_tree_context_menu)
        self._tree_view.selectionModel().selectionChanged.connect(lambda *_: self._on_selection_changed())
        self._tree_view.expanded.connect(self._on_tree_expanded)
        self._tree_view.collapsed.connect(lambda _: self._save_tree_state())
        self._tree_model.categoryDropped.connect(self._handle_category_drop)

        self._preview = QTextBrowser()
        self._preview.setOpenExternalLinks(True)
        self._preview.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._preview.customContextMenuRequested.connect(self._open_preview_context_menu)
        self._interface_preview = QScrollArea()
        self._interface_preview.setWidgetResizable(True)
        self._preview_stack = QStackedWidget()
        self._preview_stack.addWidget(self._preview)
        self._preview_stack.addWidget(self._interface_preview)
        self._set_preview_html(self._welcome_html())

        self._preview_new_root_category_button = QPushButton("New Root Category")
        self._preview_new_root_category_button.clicked.connect(self._create_project)
        self._preview_new_conversation_button = QPushButton("New Conversation")
        self._preview_new_conversation_button.clicked.connect(self._create_conversation)
        self._preview_project_settings_button = QPushButton("Workspace Settings")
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
        self._preview_open_chat_button.clicked.connect(self._open_selected_item)
        self._preview_conversation_settings_button = QPushButton("Rename")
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
        preview_layout.addWidget(self._preview_stack, 1)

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
        had_existing_tree = self._tree_model.rowCount() > 0
        expanded_item_keys = self._capture_expanded_item_keys()
        if not expanded_item_keys and not had_existing_tree:
            expanded_item_keys = self._services.window_state_service.get_tree_expanded_ids()
        saved_selected_node_id = self._services.window_state_service.get_selected_tree_node_id()
        selected_item_key: str | None = None
        if selected_node_id is None:
            selected_node_id = saved_selected_node_id
            selected_item_key = self._services.window_state_service.get_selected_tree_item_key()
        elif saved_selected_node_id is not None and str(selected_node_id) == str(saved_selected_node_id):
            selected_item_key = self._services.window_state_service.get_selected_tree_item_key()

        snapshot = self._services.workspace_service.load_workspace()
        self._tree_model.load(
            projects=snapshot.projects,
            tree_nodes=snapshot.tree_nodes,
            conversations_by_tree_node=snapshot.conversations_by_tree_node,
            show_hidden=self._show_hidden_nodes,
            sort_mode=self._tree_sort_mode,
        )
        if expanded_item_keys:
            for item_key in expanded_item_keys:
                index = self._tree_model.index_for_item_key(item_key)
                if index.isValid():
                    self._tree_view.expand(index)
        elif not had_existing_tree:
            self._tree_view.expandToDepth(0)

        if selected_node_id is not None:
            index = QModelIndex()
            if selected_item_key is not None:
                candidate = self._tree_model.index_for_item_key(selected_item_key)
                candidate_node = self._tree_model.node_from_index(candidate)
                if candidate_node is not None and str(candidate_node.id) == str(selected_node_id):
                    index = candidate
            if not index.isValid():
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
        self._set_preview_html(self._welcome_html())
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

        self._show_hidden_action = QAction("Show Hidden", self)
        self._show_hidden_action.setCheckable(True)
        self._show_hidden_action.setChecked(self._show_hidden_nodes)
        self._show_hidden_action.toggled.connect(self._set_show_hidden_nodes)

        self._sort_by_action = QAction("Sort By", self)
        self._sort_by_menu = QMenu("Sort By", self)
        self._sort_by_action.setMenu(self._sort_by_menu)
        self._sort_mode_group = QActionGroup(self)
        self._sort_mode_group.setExclusive(True)
        self._sort_mode_actions: dict[str, QAction] = {}
        for mode, label in WorkspaceTreeModel.SORT_MODE_LABELS.items():
            action = QAction(label, self)
            action.setCheckable(True)
            action.setData(mode)
            action.setChecked(mode == self._tree_sort_mode)
            self._sort_mode_group.addAction(action)
            self._sort_by_menu.addAction(action)
            self._sort_mode_actions[mode] = action
        self._sort_mode_group.triggered.connect(self._set_tree_sort_mode_from_action)

        self._toggle_hidden_action = QAction("Hide", self)
        self._toggle_hidden_action.triggered.connect(self._toggle_selected_hidden)

        self._new_conversation_action = QAction("New Conversation", self)
        self._new_conversation_action.triggered.connect(self._create_conversation)

        self._project_settings_action = QAction("Workspace Settings", self)
        self._project_settings_action.triggered.connect(self._open_project_settings)

        self._category_settings_action = QAction("Category Settings", self)
        self._category_settings_action.triggered.connect(self._open_category_settings)

        self._conversation_settings_action = QAction("Rename Conversation", self)
        self._conversation_settings_action.triggered.connect(self._open_conversation_settings)

        self._rename_action = QAction("Rename", self)
        self._rename_action.triggered.connect(self._rename_selected)

        self._move_action = QAction("Move To...", self)
        self._move_action.triggered.connect(self._move_selected)

        self._delete_action = QAction("Delete / Archive", self)
        self._delete_action.triggered.connect(self._delete_selected)

        self._open_action = QAction("Open", self)
        self._open_action.triggered.connect(self._open_selected_item)

        self._settings_action = QAction("Settings", self)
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
        self._workspace_toolbar.addAction(self._show_hidden_action)
        self._workspace_toolbar.addAction(self._sort_by_action)
        self._workspace_toolbar.addSeparator()
        self._workspace_toolbar.addAction(self._project_settings_action)
        self._workspace_toolbar.addAction(self._category_settings_action)
        self._workspace_toolbar.addAction(self._conversation_settings_action)
        self._workspace_toolbar.addSeparator()
        self._workspace_toolbar.addAction(self._rename_action)
        self._workspace_toolbar.addAction(self._toggle_hidden_action)
        self._workspace_toolbar.addAction(self._move_action)
        self._workspace_toolbar.addAction(self._delete_action)
        self._workspace_toolbar.addSeparator()
        self._workspace_toolbar.addAction(self._open_action)
        self._workspace_toolbar.addAction(self._settings_action)
        self.addToolBar(self._workspace_toolbar)

    def _current_node(self) -> TreeNode | None:
        return self._tree_model.node_from_index(self._tree_view.currentIndex())

    def _create_project(self) -> None:
        dialog = ProjectDialog(
            title="New Root Category",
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
            QMessageBox.information(self, "Select Workspace", "Select the workspace root to edit it.")
            return
        project = self._services.workspace_service.get_project(node.project_id)
        if project is None:
            return
        dialog = ProjectDialog(
            title="Workspace",
            name=project.name,
            description=project.description,
            archived=project.archived,
            show_archived=True,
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
                default_model=project.default_model,
                default_response_profile=project.default_response_profile,
                default_reasoning_effort=project.default_reasoning_effort,
                instruction_text=project.instruction_text,
                instruction_mode=project.instruction_mode,
                default_temperature=project.default_temperature,
                inherit_by_default=project.inherit_by_default,
                archived=dialog.archived(),
            )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Workspace", str(exc))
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
            can_read_parent_memories=settings.can_read_parent_memories,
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
                default_model=settings.default_model,
                default_response_profile=settings.default_response_profile,
                default_reasoning_effort=settings.default_reasoning_effort,
                instruction_text=settings.instruction_text,
                instruction_mode=settings.instruction_mode,
                default_temperature=settings.default_temperature,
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
        dialog = ConversationSettingsDialog(
            title=snapshot.conversation.title,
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
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Conversation", str(exc))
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
                "Use the interface controls in the preview panel.",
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

    def _open_selected_item(self) -> None:
        index = self._tree_view.currentIndex()
        self._open_item_from_index(index)

    def _open_item_from_index(self, index) -> None:
        node = self._tree_model.node_from_index(index)
        if node is not None and node.node_type == "file":
            self._open_file_editor_window(node)
            return
        if node is not None and node.node_type == "interface":
            self._show_preview(node.id, fallback_node=node)
            self._preview_stack.setFocus()
            return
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

    def _open_file_editor_window(self, node: "TreeNode") -> None:
        window_key = str(node.id)
        window = self._file_editor_windows.get(window_key)
        if window is not None:
            window.show()
            window.raise_()
            window.activateWindow()
            return

        window = _FileEditorWindow(node=node, owner=self)
        if not window.refresh_from_backend():
            window.deleteLater()
            return
        window.closed_for_file.connect(self._on_file_editor_window_closed)
        self._file_editor_windows[window_key] = window
        window.show()
        window.raise_()
        window.activateWindow()

    def _on_file_editor_window_closed(self, file_key: str) -> None:
        self._file_editor_windows.pop(file_key, None)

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
            model=global_settings.default_model,
            default_temperature=global_settings.default_temperature,
            theme=global_settings.theme,
            restore_open_windows=global_settings.restore_open_windows,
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
                self._services.settings_service.set_default_model(dialog.model())
                self._services.settings_service.set_default_temperature(dialog.default_temperature())
            self._services.settings_service.set_theme(dialog.theme())
            self._services.settings_service.set_restore_open_windows(dialog.restore_open_windows())
            if global_settings.can_manage_global_settings:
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

    def _set_show_hidden_nodes(self, enabled: bool) -> None:
        self._show_hidden_nodes = bool(enabled)
        self._services.window_state_service.set_show_hidden_nodes(self._show_hidden_nodes)
        self.refresh_workspace(selected_node_id=self._services.window_state_service.get_selected_tree_node_id())

    def _set_tree_sort_mode_from_action(self, action: QAction) -> None:
        self._set_tree_sort_mode(action.data())

    def _set_tree_sort_mode(self, sort_mode: object) -> None:
        normalized = WorkspaceTreeModel.normalize_sort_mode(sort_mode)
        if normalized == self._tree_sort_mode:
            self._sync_action_state()
            return
        self._tree_sort_mode = normalized
        self._services.window_state_service.set_tree_sort_mode(normalized)
        self.refresh_workspace(selected_node_id=self._services.window_state_service.get_selected_tree_node_id())

    def _toggle_selected_hidden(self) -> None:
        node = self._current_node()
        if node is None:
            return
        hidden = not self._node_hidden(node)
        try:
            updated = self._services.workspace_service.set_node_hidden(node.id, hidden)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Update Hidden State", str(exc))
            return
        selected_node_id = updated.id if self._show_hidden_nodes or not hidden else None
        self.refresh_workspace(selected_node_id=selected_node_id)

    def _on_selection_changed(self) -> None:
        current_index = self._tree_view.currentIndex()
        node = self._tree_model.node_from_index(current_index)
        self._services.window_state_service.set_selected_tree_node_id(node.id if node else None)
        self._services.window_state_service.set_selected_tree_item_key(
            self._tree_model.item_key_from_index(current_index) if node else None
        )
        if node is not None:
            self._show_preview(node.id, fallback_node=node)
        else:
            self._set_preview_html(self._welcome_html())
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
            self._set_preview_html(f"<p>{html.escape(str(exc))}</p>")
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
            self._set_preview_html(self._welcome_html())
            self._sync_action_state()
            return
        try:
            if node.node_type == "project":
                summary = self._services.workspace_service.get_project_summary(node.project_id)
                self._set_preview_html(self._project_summary_html(summary))
            elif node.is_conversation:
                conversation = self._services.workspace_service.get_conversation_for_node(node.id)
                if conversation is None:
                    raise LookupError(f"Conversation for node {node.id} was not found")
                snapshot = self._services.conversation_service.get_snapshot(conversation.id)
                self._set_preview_html(self._conversation_summary_html(snapshot))
            elif node.node_type == "remote_alias":
                self._set_preview_html(self._remote_alias_summary_html(node))
            elif node.node_type == "file":
                self._set_preview_widget(self._file_editor_widget(node))
            elif node.node_type == "interface":
                self._set_preview_widget(self._interface_summary_widget(node))
            elif node.node_type == "category" and self._is_remote_tree_node(node):
                self._set_preview_html(self._connector_category_summary_html(node))
            elif node.local_alias is not None:
                self._set_preview_html(self._local_alias_summary_html(node))
            else:
                summary = self._services.workspace_service.get_category_summary(node.id)
                self._set_preview_html(self._category_summary_html(summary))
        except Exception as exc:
            self._set_preview_html(f"<p>{html.escape(str(exc))}</p>")
        self._sync_action_state()

    def _set_preview_html(self, content: str) -> None:
        self._preview.setHtml(content)
        self._preview_stack.setCurrentWidget(self._preview)

    def _set_preview_widget(self, widget: QWidget) -> None:
        previous = self._interface_preview.takeWidget()
        if previous is not None:
            previous.deleteLater()
        self._interface_preview.setWidget(widget)
        self._preview_stack.setCurrentWidget(self._interface_preview)
        widget.setFocus()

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
        can_toggle_hidden = bool(node and node.node_type != "project" and not self._is_remote_tree_node(node))

        self._new_project_action.setEnabled(True)
        self._new_category_action.setEnabled(can_contain_children)
        self._new_remote_alias_action.setEnabled(can_create_remote_alias)
        self._refresh_folder_action.setEnabled(can_refresh_folder)
        self._show_hidden_action.setChecked(self._show_hidden_nodes)
        sort_label = WorkspaceTreeModel.SORT_MODE_LABELS.get(self._tree_sort_mode, "Manual")
        self._sort_by_action.setText(f"Sort: {sort_label}")
        for mode, action in self._sort_mode_actions.items():
            action.setChecked(mode == self._tree_sort_mode)
        self._new_conversation_action.setEnabled(can_spawn_conversation)
        self._project_settings_action.setEnabled(is_project)
        self._category_settings_action.setEnabled(is_category and not is_alias)
        self._conversation_settings_action.setEnabled(is_conversation)
        self._rename_action.setEnabled(has_node and not is_alias and not is_file and not is_interface and not is_read_only)
        self._toggle_hidden_action.setEnabled(can_toggle_hidden)
        self._toggle_hidden_action.setText("Unhide" if node is not None and self._node_hidden(node) else "Hide")
        self._move_action.setEnabled(can_move)
        self._delete_action.setEnabled(has_node and not is_project)
        if is_file:
            self._open_action.setText("Open Editor")
        elif is_interface:
            self._open_action.setText("Open Interface")
        else:
            self._open_action.setText("Open Conversation")
        self._open_action.setEnabled(is_conversation or is_interface or is_file)

        self._preview_new_root_category_button.setVisible(node is None)
        self._preview_new_conversation_button.setVisible(can_spawn_conversation)
        self._preview_project_settings_button.setVisible(is_project)
        self._preview_category_settings_button.setVisible(is_category and not is_alias)
        self._preview_new_category_button.setVisible(can_contain_children)
        self._preview_new_remote_alias_button.setVisible(can_create_remote_alias)
        self._preview_refresh_folder_button.setVisible(can_refresh_folder)
        self._preview_move_button.setVisible(can_move)
        if is_file:
            self._preview_open_chat_button.setText("Open Editor")
        elif is_interface:
            self._preview_open_chat_button.setText("Open Interface")
        else:
            self._preview_open_chat_button.setText("Open Chat")
        self._preview_open_chat_button.setVisible(is_conversation or is_interface or is_file)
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
            menu.addAction(self._show_hidden_action)
            self._add_tree_sort_menu(menu)
            menu.addAction(self._show_workspace_toolbar_action)
            menu.addAction(self._settings_action)
            menu.exec(self._tree_view.viewport().mapToGlobal(position))
            return
        is_conversation = bool(node.is_conversation)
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
        elif node.node_type == "file":
            menu.addAction(self._open_action)
        elif node.node_type == "interface":
            menu.addAction(self._open_action)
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
        menu.addAction(self._toggle_hidden_action)
        if node.node_type != "project":
            menu.addAction(self._delete_action)
        menu.addSeparator()
        menu.addAction(self._show_hidden_action)
        self._add_tree_sort_menu(menu)
        menu.addAction(self._show_workspace_toolbar_action)
        menu.exec(self._tree_view.viewport().mapToGlobal(position))

    def _open_preview_context_menu(self, position: QPoint) -> None:
        menu = QMenu(self)
        menu.addAction(self._new_project_action)
        menu.addAction(self._new_remote_alias_action)
        if self._refresh_folder_action.isEnabled():
            menu.addAction(self._refresh_folder_action)
        menu.addSeparator()
        menu.addAction(self._show_hidden_action)
        self._add_tree_sort_menu(menu)
        menu.addAction(self._show_workspace_toolbar_action)
        menu.addAction(self._settings_action)
        menu.exec(self._preview.mapToGlobal(position))

    def _add_tree_sort_menu(self, menu: QMenu) -> None:
        sort_menu = menu.addMenu("Sort By")
        for action in self._sort_mode_actions.values():
            sort_menu.addAction(action)

    def _capture_expanded_item_keys(self) -> list[str]:
        item_keys: list[str] = []

        def visit(parent: QModelIndex) -> None:
            for row in range(self._tree_model.rowCount(parent)):
                index = self._tree_model.index(row, 0, parent)
                if not self._tree_view.isExpanded(index):
                    continue
                item_key = self._tree_model.item_key_from_index(index)
                if item_key is not None:
                    item_keys.append(item_key)
                visit(index)

        visit(QModelIndex())
        return item_keys

    def _save_tree_state(self) -> None:
        self._services.window_state_service.set_tree_expanded_ids(self._capture_expanded_item_keys())

    def _refresh_open_chat_windows(self) -> None:
        for window in self._chat_windows.values():
            window.refresh_from_database(force_full=False)

    def _refresh_selected_preview(self) -> None:
        node = self._current_node()
        if node is None:
            self._set_preview_html(self._welcome_html())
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
        description = html.escape(project.description) if project.description else "No description"
        return (
            f"<h2>{html.escape(project.name)}</h2>"
            f"<p>{self._badge_html('Workspace')}</p>"
            f"<p><strong>Description:</strong> {description}</p>"
            f"<p><strong>Categories:</strong> {summary.category_count} &nbsp; "
            f"<strong>Conversations:</strong> {summary.conversation_count}</p>"
            f"<p style='color:#6b7280;'>Model tuning and instructions are managed on agents.</p>"
        )

    def _conversation_summary_html(self, snapshot) -> str:
        effective = snapshot.effective_config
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
            f"<p>{self._badge_html('Conversation')}</p>"
            f"<p><strong>Path:</strong> {html.escape(' / '.join(node.title for node in snapshot.path))}</p>"
            f"<p><strong>Active agent:</strong> {html.escape(effective.active_agent_name or 'None')}</p>"
            f"<p><strong>Messages:</strong> {len(snapshot.messages)}</p>"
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
        description = html.escape(settings.description) if settings.description else "No description"
        path = " / ".join(item.title for item in self._services.workspace_service.get_node_path(summary.node.id))
        memory_label = "Enabled" if settings.can_read_parent_memories else "Disabled"
        return (
            f"<h2>{html.escape(summary.node.title)}</h2>"
            f"<p>{self._badge_html('Category', accent='#8b5cf6')}</p>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
            f"<p><strong>Description:</strong> {description}</p>"
            f"<p><strong>Read parent memories:</strong> {html.escape(memory_label)}</p>"
            f"<p><strong>Descendant categories:</strong> {summary.child_category_count} &nbsp; "
            f"<strong>Descendant conversations:</strong> {summary.child_conversation_count}</p>"
            f"<p style='color:#6b7280;'>Model tuning and instructions are managed on agents.</p>"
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
        metadata = dict(node.metadata_json or {})
        description = str(node.metadata_json.get("description") or "Read-only file node").strip()
        content_html = ""
        try:
            preview = self._services.workspace_service.read_file(node.id, max_bytes=1024 * 1024)
            preview_metadata = preview.get("metadata_json")
            if isinstance(preview_metadata, dict):
                metadata.update(preview_metadata)
            for key in ("context_type", "language", "mime_type"):
                if preview.get(key):
                    metadata[key] = preview.get(key)
            content = str(preview.get("content") or "")
            truncated = bool(preview.get("truncated"))
            truncated_html = "<p><strong>Preview:</strong> truncated</p>" if truncated else "<p><strong>Preview:</strong></p>"
            context_type = str(preview.get("context_type") or metadata.get("context_type") or "").strip()
            white_space = "pre" if self._is_code_context(context_type) else "pre-wrap"
            content_html = (
                f"{truncated_html}"
                f"<pre style='white-space: {white_space}; font-family: monospace; "
                "font-size: 12px; line-height: 1.45;'>"
                f"{html.escape(content)}</pre>"
            )
        except Exception as exc:
            content_html = f"<p><strong>Preview error:</strong> {html.escape(str(exc))}</p>"
        context_label = self._context_display_label(
            str(metadata.get("context_type") or ""),
            str(metadata.get("language") or ""),
            str(metadata.get("mime_type") or ""),
        )
        context_badge = f" {self._badge_html(context_label, accent='#475569')}" if context_label else ""
        return (
            f"<h2>{html.escape(node.title)}</h2>"
            f"<p>{self._badge_html('File', accent='#64748b')} "
            f"{self._badge_html('Read-only', accent='#6b7280')}{context_badge}</p>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
            f"<p><strong>Status:</strong> {html.escape(description)}</p>"
            f"{content_html}"
        )

    def _file_editor_widget(
        self,
        node: "TreeNode",
        *,
        reload_callback: Callable[[], object] | None = None,
    ) -> QWidget:
        root = QWidget()
        layout = QVBoxLayout(root)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)

        metadata = dict(node.metadata_json or {})
        path = str(metadata.get("path") or node.title)
        payload = self._services.workspace_service.read_file(node.id, max_bytes=1024 * 1024)
        preview_metadata = payload.get("metadata_json")
        if isinstance(preview_metadata, dict):
            metadata.update(preview_metadata)
        for key in ("context_type", "language", "mime_type", "is_text"):
            if key in payload:
                metadata[key] = payload.get(key)

        content = str(payload.get("content") if payload.get("content") is not None else "")
        context_type = str(payload.get("context_type") or metadata.get("context_type") or "").strip()
        language = str(payload.get("language") or metadata.get("language") or "").strip()
        mime_type = str(payload.get("mime_type") or metadata.get("mime_type") or "").strip()
        context_label = self._context_display_label(context_type, language, mime_type)
        read_only = _coerce_bool_value(
            payload.get("read_only"),
            default=_coerce_bool_value(metadata.get("read_only"), default=True),
        )
        truncated = bool(payload.get("truncated"))
        is_text = _coerce_bool_value(metadata.get("is_text"), default=context_type != "binary")
        editable = bool(is_text and not read_only and not truncated)

        title = QLabel(
            f"<h2>{html.escape(node.title)}</h2>"
            f"<p><strong>Path:</strong> {html.escape(path)}</p>"
        )
        title.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(title)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)
        badges = ["Writable file" if not read_only else "Read-only file"]
        if context_label:
            badges.append(context_label)
        if truncated:
            badges.append("Truncated")
        if not is_text:
            badges.append("Binary")
        badge_label = QLabel("  ".join(badges))
        badge_label.setStyleSheet("color: #6b7280;")
        controls.addWidget(badge_label)
        controls.addStretch(1)
        status_label = QLabel("")
        status_label.setStyleSheet("color: #6b7280;")
        controls.addWidget(status_label)
        reload_button = QPushButton("Reload")
        save_button = QPushButton("Save")
        save_button.setEnabled(False)
        controls.addWidget(reload_button)
        controls.addWidget(save_button)
        layout.addLayout(controls)

        editor = QPlainTextEdit()
        editor.setPlainText(content)
        editor.setReadOnly(not editable)
        editor.setFont(_monospace_font())
        editor.setLineWrapMode(
            QPlainTextEdit.LineWrapMode.NoWrap
            if self._is_code_context(context_type)
            else QPlainTextEdit.LineWrapMode.WidgetWidth
        )
        if self._is_code_context(context_type):
            editor._aifw_highlighter = _SourcePreviewHighlighter(  # type: ignore[attr-defined]
                editor.document(),
                path=path,
                language=language,
                context_type=context_type,
            )
        layout.addWidget(editor, 1)

        if read_only:
            status_label.setText("Preview only")
        elif truncated:
            status_label.setText("Preview truncated")
        elif not is_text:
            status_label.setText("Not a text file")

        original_content = content

        def refresh_dirty_state() -> None:
            dirty = editor.toPlainText() != original_content
            save_button.setEnabled(editable and dirty)
            if dirty:
                status_label.setText("Unsaved changes")
            elif editable:
                status_label.setText("")

        def reload_file() -> None:
            if reload_callback is not None:
                reload_callback()
            else:
                self._show_preview(node.id, fallback_node=node)

        def save_file() -> None:
            nonlocal original_content
            if not editable:
                return
            try:
                saved = self._services.workspace_service.write_file(
                    node.id,
                    content=editor.toPlainText(),
                    max_bytes=1024 * 1024,
                )
            except Exception as exc:
                QMessageBox.warning(self, "Unable to Save File", str(exc))
                return
            saved_content = str(saved.get("content") if saved.get("content") is not None else editor.toPlainText())
            original_content = saved_content
            if editor.toPlainText() != saved_content:
                editor.blockSignals(True)
                editor.setPlainText(saved_content)
                editor.blockSignals(False)
            status_label.setText("Saved")
            save_button.setEnabled(False)

        editor.textChanged.connect(refresh_dirty_state)
        reload_button.clicked.connect(reload_file)
        save_button.clicked.connect(save_file)
        root.setFocusProxy(editor)
        return root

    @staticmethod
    def _context_display_label(context_type: str, language: str, mime_type: str) -> str:
        raw = (language or context_type.rsplit(".", 1)[-1] or mime_type.rsplit("/", 1)[-1]).strip()
        if not raw or raw == "plain":
            return "Plain text" if context_type == "text.plain" else ""
        return raw.removeprefix("x-").replace("-", " ").replace("_", " ").title()

    @staticmethod
    def _is_code_context(context_type: str) -> bool:
        return context_type.startswith("source.") or context_type.startswith("data.")

    def _interface_summary_widget(self, node: "TreeNode") -> QWidget:
        root = QWidget()
        root_layout = QVBoxLayout(root)
        root_layout.setContentsMargins(16, 16, 16, 16)
        root_layout.setSpacing(12)
        path = str(node.metadata_json.get("path") or node.title)
        connector = str(node.metadata_json.get("connector") or "remote").strip() or "remote"

        try:
            payload = self._services.workspace_service.read_interface(node.id)
        except Exception as exc:
            root_layout.addWidget(QLabel(f"<h2>{html.escape(node.title)}</h2>"))
            root_layout.addWidget(QLabel(f"<p><strong>Path:</strong> {html.escape(path)}</p>"))
            root_layout.addWidget(QLabel(f"<p><strong>Connector:</strong> {html.escape(connector)}</p>"))
            root_layout.addWidget(QLabel(f"<p><strong>Load error:</strong> {html.escape(str(exc))}</p>"))
            root_layout.addStretch(1)
            return root

        descriptor = _interface_mapping(payload.get("descriptor_json"))
        state = _interface_mapping(payload.get("state_json"))
        state_token = str(payload.get("state_token") or "")
        title = str(payload.get("title") or descriptor.get("title") or node.title)
        description = str(descriptor.get("description") or "").strip()
        read_only = bool(payload.get("read_only"))

        header = QLabel(
            f"<h2>{html.escape(title)}</h2>"
            f"<p><strong>Path:</strong> {html.escape(path)}<br>"
            f"<strong>Connector:</strong> {html.escape(connector)}"
            f"{'<br><strong>State token:</strong> ' + html.escape(state_token) if state_token else ''}</p>"
        )
        header.setWordWrap(True)
        root_layout.addWidget(header)
        if description:
            desc_label = QLabel(html.escape(description))
            desc_label.setWordWrap(True)
            root_layout.addWidget(desc_label)
        if read_only:
            root_layout.addWidget(QLabel("<strong>Read-only interface</strong>"))

        status_label = QLabel("")
        status_label.setWordWrap(True)
        form = QFormLayout()
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        visible_fields = 0
        for field in _interface_fields(descriptor):
            runtime = _interface_runtime(state, str(field.get("id") or ""))
            if bool(field.get("hidden")) or runtime.get("visible") is False:
                continue
            control = self._interface_field_control(
                node=node,
                field=field,
                state=state,
                state_token=state_token,
                read_only=read_only,
                status_label=status_label,
            )
            if control is None:
                continue
            label = str(field.get("label") or field.get("id") or "")
            description_text = str(runtime.get("description") or field.get("description") or "").strip()
            form.addRow(QLabel(html.escape(label)), self._with_interface_help(control, description_text))
            visible_fields += 1
        if visible_fields:
            root_layout.addLayout(form)
        else:
            root_layout.addWidget(QLabel("This interface descriptor does not expose any visible fields."))

        actions = _interface_actions(descriptor)
        if actions:
            action_row = QHBoxLayout()
            action_row.setContentsMargins(0, 0, 0, 0)
            action_row.setSpacing(8)
            for action in actions:
                button = QPushButton(str(action.get("label") or action.get("id") or "Action"))
                button.setEnabled(not read_only)
                button.setToolTip(str(action.get("description") or ""))
                button.clicked.connect(
                    lambda _checked=False, action=action: self._invoke_interface_action(
                        node,
                        action,
                        state_token=state_token,
                        status_label=status_label,
                    )
                )
                action_row.addWidget(button)
            action_row.addStretch(1)
            root_layout.addLayout(action_row)

        root_layout.addWidget(status_label)
        root_layout.addStretch(1)
        return root

    def _interface_field_control(
        self,
        *,
        node: "TreeNode",
        field: dict[str, object],
        state: dict[str, object],
        state_token: str,
        read_only: bool,
        status_label: QLabel,
    ) -> QWidget | None:
        field_id = str(field.get("id") or "").strip()
        if not field_id:
            return None
        widget_kind = _interface_widget_kind(field)
        value = _interface_field_value(state, field)
        disabled = read_only or bool(field.get("read_only"))
        if widget_kind == "checkbox":
            checkbox = QCheckBox()
            checkbox.setChecked(bool(value))
            checkbox.setEnabled(not disabled)
            checkbox.toggled.connect(
                lambda checked, field=field: self._submit_interface_field_change(
                    node,
                    field,
                    bool(checked),
                    state_token=state_token,
                    status_label=status_label,
                )
            )
            return checkbox
        if widget_kind == "select":
            combo = QComboBox()
            combo.setEnabled(not disabled)
            combo.addItem("Select...", None)
            selected_index = 0
            for option in _interface_options(field.get("options")):
                combo.addItem(str(option.get("label") or option.get("value") or ""), option.get("value"))
                if _interface_values_match(option.get("value"), value):
                    selected_index = combo.count() - 1
            combo.setCurrentIndex(selected_index)
            combo.currentIndexChanged.connect(
                lambda _index, combo=combo, field=field: self._submit_interface_field_change(
                    node,
                    field,
                    combo.currentData(),
                    state_token=state_token,
                    status_label=status_label,
                )
            )
            return combo
        if widget_kind == "radio":
            container = QWidget()
            layout = QVBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            group = QButtonGroup(container)
            for index, option in enumerate(_interface_options(field.get("options"))):
                button = QRadioButton(str(option.get("label") or option.get("value") or ""))
                button.setEnabled(not disabled)
                group.addButton(button, index)
                layout.addWidget(button)
                if _interface_values_match(option.get("value"), value):
                    button.setChecked(True)
            options = _interface_options(field.get("options"))
            group.idClicked.connect(
                lambda selected_id, field=field, options=options: self._submit_interface_field_change(
                    node,
                    field,
                    options[selected_id].get("value") if 0 <= selected_id < len(options) else None,
                    state_token=state_token,
                    status_label=status_label,
                )
            )
            return container
        if widget_kind == "textarea":
            container = QWidget()
            layout = QVBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            editor = QTextEdit()
            editor.setPlainText(_decode_basic_html_entities("" if value is None else str(value)))
            editor.setReadOnly(disabled)
            apply_button = QPushButton("Apply")
            apply_button.setEnabled(not disabled)
            apply_button.clicked.connect(
                lambda _checked=False, editor=editor, field=field, value=value: self._submit_interface_field_change(
                    node,
                    field,
                    _coerce_interface_text_value(editor.toPlainText(), value),
                    state_token=state_token,
                    status_label=status_label,
                )
            )
            layout.addWidget(editor)
            layout.addWidget(apply_button)
            return container
        line = QLineEdit()
        line.setText(_decode_basic_html_entities("" if value is None else str(value)))
        line.setPlaceholderText(str(field.get("placeholder") or ""))
        line.setReadOnly(disabled)
        line.editingFinished.connect(
            lambda line=line, field=field, value=value: self._submit_interface_field_change(
                node,
                field,
                _coerce_interface_text_value(line.text(), value),
                state_token=state_token,
                status_label=status_label,
            )
        )
        return line

    @staticmethod
    def _with_interface_help(control: QWidget, description: str) -> QWidget:
        if not description:
            return control
        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        layout.addWidget(control)
        help_label = QLabel(html.escape(description))
        help_label.setWordWrap(True)
        layout.addWidget(help_label)
        return container

    def _submit_interface_field_change(
        self,
        node: "TreeNode",
        field: dict[str, object],
        value: object,
        *,
        state_token: str,
        status_label: QLabel,
    ) -> None:
        field_id = str(field.get("id") or "").strip()
        if not field_id:
            return
        self._interface_mutation_counter += 1
        status_label.setText("Saving...")
        try:
            payload = self._services.workspace_service.update_interface(
                node.id,
                changes=[{"field_id": field_id, "value": value}],
                base_state_token=state_token,
                client_mutation_id=f"desktop-interface-{self._interface_mutation_counter}",
            )
        except Exception as exc:
            status_label.setText(f"Save failed: {html.escape(str(exc))}")
            return
        status_label.setText("Saved")
        if _interface_payload_has_update(payload):
            QTimer.singleShot(0, lambda node=node: self._show_preview(node.id, fallback_node=node))

    def _invoke_interface_action(
        self,
        node: "TreeNode",
        action: dict[str, object],
        *,
        state_token: str,
        status_label: QLabel,
    ) -> None:
        action_id = str(action.get("id") or "").strip()
        if not action_id:
            return
        confirm_text = str(action.get("confirm_text") or "").strip()
        if confirm_text and QMessageBox.question(self, "Confirm Action", confirm_text) != QMessageBox.StandardButton.Yes:
            return
        status_label.setText(f"Running {html.escape(str(action.get('label') or action_id))}...")
        try:
            payload = self._services.workspace_service.invoke_interface_action(
                node.id,
                action_id=action_id,
                arguments_json={},
                base_state_token=state_token,
            )
        except Exception as exc:
            status_label.setText(f"Action failed: {html.escape(str(exc))}")
            return
        status_label.setText("Action completed")
        if _interface_payload_has_update(payload):
            QTimer.singleShot(0, lambda node=node: self._show_preview(node.id, fallback_node=node))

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
    def _node_hidden(node: "TreeNode") -> bool:
        if bool(getattr(node, "hidden", False)):
            return True
        value = node.metadata_json.get("hidden")
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        return str(value).strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _is_remote_tree_node(node: "TreeNode") -> bool:
        return bool(node.metadata_json.get("connector") or node.metadata_json.get("remote_authority"))


class _FileEditorWindow(QMainWindow):
    closed_for_file = pyqtSignal(str)

    def __init__(self, *, node: "TreeNode", owner: MainWindow) -> None:
        super().__init__(owner)
        self._owner = owner
        self._node_id = node.id
        self._fallback_node = node
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        self.resize(980, 720)

    def refresh_from_backend(self) -> bool:
        node = self._owner._services.workspace_service.get_node(self._node_id)
        if node is None:
            node = self._fallback_node
        try:
            editor = self._owner._file_editor_widget(node, reload_callback=self.refresh_from_backend)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Open File", str(exc))
            return False
        self._fallback_node = node
        self.setWindowTitle(f"{node.title} · Editor")
        self.setCentralWidget(editor)
        return True

    def closeEvent(self, event) -> None:  # noqa: N802
        self.closed_for_file.emit(str(self._node_id))
        super().closeEvent(event)


class _SourcePreviewHighlighter(QSyntaxHighlighter):
    def __init__(self, document, *, path: str, language: str, context_type: str) -> None:
        super().__init__(document)
        key = _language_key(language, context_type)
        self._pygments_lexer = _pygments_lexer_for(path=path, language=language, context_type=context_type)
        self._pygments_style = _pygments_style() if self._pygments_lexer is not None else None
        self._pygments_formats: dict[object, QTextCharFormat | None] = {}
        self._pygments_cache_revision: int | None = None
        self._pygments_cache: dict[int, list[tuple[int, int, QTextCharFormat]]] = {}
        self._rules: list[tuple[QRegularExpression, QTextCharFormat, int]] = []
        if self._pygments_lexer is None:
            self._add_keyword_rules(key)
            self._add_literal_rules(key)
            self._add_structure_rules(key)
            self._add_comment_rules(key)
            self._add_string_rules(key)

    def highlightBlock(self, text: str) -> None:  # noqa: N802
        if self._pygments_lexer is not None:
            self._highlight_with_pygments()
            return
        for pattern, text_format, capture_index in self._rules:
            matches = pattern.globalMatch(text)
            while matches.hasNext():
                match = matches.next()
                start = match.capturedStart(capture_index)
                length = match.capturedLength(capture_index)
                if start >= 0 and length > 0:
                    self.setFormat(start, length, text_format)

    def _highlight_with_pygments(self) -> None:
        self._ensure_pygments_cache()
        block_number = self.currentBlock().blockNumber()
        for start, length, text_format in self._pygments_cache.get(block_number, []):
            self.setFormat(start, length, text_format)

    def _ensure_pygments_cache(self) -> None:
        document = self.document()
        revision = document.revision()
        if self._pygments_cache_revision == revision:
            return
        self._pygments_cache_revision = revision
        self._pygments_cache = {}
        if self._pygments_lexer is None:
            return
        blocks: list[tuple[int, int, int]] = []
        block = document.firstBlock()
        while block.isValid():
            start = block.position()
            blocks.append((block.blockNumber(), start, start + len(block.text())))
            block = block.next()
        if not blocks:
            return
        block_index = 0
        text = document.toPlainText()
        for absolute_start, token_type, value in self._pygments_lexer.get_tokens_unprocessed(text):
            length = len(value)
            if length <= 0 or _pygments_token_matches(token_type, Text):
                continue
            text_format = self._pygments_format(token_type)
            if text_format is None:
                continue
            absolute_end = absolute_start + length
            while block_index + 1 < len(blocks) and blocks[block_index][2] < absolute_start:
                block_index += 1
            index = block_index
            while index < len(blocks) and blocks[index][1] < absolute_end:
                block_number, block_start, block_end = blocks[index]
                start = max(absolute_start, block_start) - block_start
                end = min(absolute_end, block_end) - block_start
                if end > start:
                    self._pygments_cache.setdefault(block_number, []).append((start, end - start, text_format))
                if block_end >= absolute_end:
                    break
                index += 1

    def _pygments_format(self, token_type: object) -> QTextCharFormat | None:
        if token_type in self._pygments_formats:
            return self._pygments_formats[token_type]
        text_format = None
        if self._pygments_style is not None:
            text_format = _text_format_from_pygments_style(self._pygments_style.style_for_token(token_type))
        if text_format is None:
            text_format = _fallback_pygments_format(token_type)
        self._pygments_formats[token_type] = text_format
        return text_format

    def _add_string_rules(self, key: str) -> None:
        string_format = _text_format("#0f766e")
        self._rules.append((QRegularExpression(r'"(?:\\.|[^"\\])*"'), string_format, 0))
        self._rules.append((QRegularExpression(r"'(?:\\.|[^'\\])*'"), string_format, 0))
        if key in {"javascript", "typescript", "jsx", "tsx", "shell", "bash", "zsh"}:
            self._rules.append((QRegularExpression(r"`(?:\\.|[^`\\])*`"), string_format, 0))

    def _add_comment_rules(self, key: str) -> None:
        comment_format = _text_format("#64748b", italic=True)
        if key in {"python", "ruby", "perl", "r", "shell", "bash", "zsh", "fish", "makefile", "gitignore"}:
            self._rules.append((QRegularExpression(r"#.*$"), comment_format, 0))
        elif key in {"sql"}:
            self._rules.append((QRegularExpression(r"--.*$"), comment_format, 0))
        elif key in {"html", "xml", "svg"}:
            self._rules.append((QRegularExpression(r"<!--.*-->"), comment_format, 0))
        elif key not in {"json", "jsonl"}:
            self._rules.append((QRegularExpression(r"//.*$"), comment_format, 0))

    def _add_keyword_rules(self, key: str) -> None:
        keywords = _keywords_for_language(key)
        if not keywords:
            return
        keyword_format = _text_format("#2563eb", bold=True)
        escaped = "|".join(QRegularExpression.escape(keyword) for keyword in sorted(keywords, key=len, reverse=True))
        self._rules.append((QRegularExpression(rf"\b(?:{escaped})\b"), keyword_format, 0))

    def _add_literal_rules(self, key: str) -> None:
        number_format = _text_format("#a16207")
        if key not in {"text", "plain"}:
            self._rules.append((QRegularExpression(r"\b(?:0x[0-9a-fA-F]+|\d+(?:\.\d+)?)\b"), number_format, 0))
        if key in {"json", "jsonl", "yaml", "toml"}:
            key_format = _text_format("#9333ea")
            self._rules.append((QRegularExpression(r'"(?:\\.|[^"\\])*"(?=\s*:)'), key_format, 0))

    def _add_structure_rules(self, key: str) -> None:
        symbol_format = _text_format("#7c3aed", bold=True)
        type_format = _text_format("#b45309", bold=True)
        decorator_format = _text_format("#be123c")
        if key == "python":
            self._rules.append((QRegularExpression(r"\bdef\s+([A-Za-z_]\w*)"), symbol_format, 1))
            self._rules.append((QRegularExpression(r"\bclass\s+([A-Za-z_]\w*)"), type_format, 1))
            self._rules.append((QRegularExpression(r"@[A-Za-z_][\w.]*"), decorator_format, 0))
        elif key in {"javascript", "typescript", "jsx", "tsx"}:
            self._rules.append((QRegularExpression(r"\bfunction\s+([A-Za-z_$][\w$]*)"), symbol_format, 1))
            self._rules.append((QRegularExpression(r"\b(?:class|interface|type)\s+([A-Za-z_$][\w$]*)"), type_format, 1))
        elif key in {"rust", "go", "cpp", "c", "java", "csharp", "kotlin", "swift"}:
            self._rules.append(
                (
                    QRegularExpression(r"\b(?:fn|func|class|interface|struct|enum|trait)\s+([A-Za-z_]\w*)"),
                    type_format,
                    1,
                )
            )
        elif key in {"html", "xml", "svg"}:
            self._rules.append((QRegularExpression(r"</?\s*([A-Za-z][\w:-]*)"), type_format, 1))


def _pygments_lexer_for(*, path: str, language: str, context_type: str):
    if get_lexer_by_name is None:
        return None
    for alias in _pygments_alias_candidates(language, context_type):
        try:
            return get_lexer_by_name(alias, stripnl=False, ensurenl=False)
        except Exception:
            continue
    if path and guess_lexer_for_filename is not None:
        try:
            lexer = guess_lexer_for_filename(path, "", stripnl=False, ensurenl=False)
        except Exception:
            return None
        if not _is_plain_text_lexer(lexer):
            return lexer
    return None


def _pygments_alias_candidates(language: str, context_type: str) -> list[str]:
    candidates: list[str] = []
    for value in (language, _language_key(language, context_type)):
        key = str(value or "").strip().lower().removeprefix("x-")
        for candidate in _language_candidate_variants(key):
            if candidate and candidate not in {"plain", "text", "text.plain", "binary"} and candidate not in candidates:
                candidates.append(candidate)
    if "." in context_type:
        suffix = context_type.rsplit(".", 1)[-1].strip().lower()
        if suffix and suffix not in candidates:
            candidates.append(suffix)
    aliases = {
        "c++": "cpp",
        "c#": "csharp",
        "cs": "csharp",
        "js": "javascript",
        "mjs": "javascript",
        "cjs": "javascript",
        "py": "python",
        "rb": "ruby",
        "rs": "rust",
        "sh": "bash",
        "shell": "bash",
        "ts": "typescript",
        "yml": "yaml",
    }
    expanded: list[str] = []
    for candidate in candidates:
        for alias in (candidate, aliases.get(candidate, "")):
            if alias and alias not in expanded:
                expanded.append(alias)
    return expanded


def _language_candidate_variants(value: str) -> list[str]:
    value = value.strip().lower()
    if not value:
        return []
    variants = [value]
    for separator in ("/", "."):
        if separator in value:
            variants.append(value.rsplit(separator, 1)[-1].removeprefix("x-"))
    return list(dict.fromkeys(variants))


def _pygments_style():
    if get_style_by_name is None:
        return None
    try:
        return get_style_by_name("default")
    except Exception:
        return None


def _is_plain_text_lexer(lexer: object) -> bool:
    name = str(getattr(lexer, "name", "") or "").strip().lower()
    aliases = {str(alias).lower() for alias in getattr(lexer, "aliases", [])}
    return name in {"text only", "text"} or "text" in aliases


def _pygments_token_matches(token_type: object, token_group: object | None) -> bool:
    if token_group is None:
        return False
    try:
        return token_type in token_group
    except TypeError:
        return False


def _text_format_from_pygments_style(style: dict[str, object]) -> QTextCharFormat | None:
    color = str(style.get("color") or "").strip()
    background = str(style.get("bgcolor") or "").strip()
    bold = bool(style.get("bold"))
    italic = bool(style.get("italic"))
    underline = bool(style.get("underline"))
    if not color and not background and not bold and not italic and not underline:
        return None
    text_format = QTextCharFormat()
    if color:
        text_format.setForeground(QColor(f"#{color}"))
    if background:
        text_format.setBackground(QColor(f"#{background}"))
    if bold:
        text_format.setFontWeight(QFont.Weight.Bold)
    if italic:
        text_format.setFontItalic(True)
    if underline:
        text_format.setFontUnderline(True)
    return text_format


def _fallback_pygments_format(token_type: object) -> QTextCharFormat | None:
    if _pygments_token_matches(token_type, Comment):
        return _text_format("#64748b", italic=True)
    if _pygments_token_matches(token_type, Keyword):
        return _text_format("#2563eb", bold=True)
    if Name is not None and (
        _pygments_token_matches(token_type, Name.Function)
        or _pygments_token_matches(token_type, Name.Method)
        or _pygments_token_matches(token_type, Name.Builtin)
    ):
        return _text_format("#7c3aed")
    if Name is not None and (
        _pygments_token_matches(token_type, Name.Class)
        or _pygments_token_matches(token_type, Name.Namespace)
        or _pygments_token_matches(token_type, Name.Decorator)
    ):
        return _text_format("#b45309", bold=True)
    if _pygments_token_matches(token_type, String):
        return _text_format("#0f766e")
    if _pygments_token_matches(token_type, Number):
        return _text_format("#a16207")
    if _pygments_token_matches(token_type, Operator):
        return _text_format("#475569")
    if _pygments_token_matches(token_type, Error):
        text_format = _text_format("#b91c1c", bold=True)
        text_format.setBackground(QColor("#fee2e2"))
        return text_format
    if Generic is not None and _pygments_token_matches(token_type, Generic.Heading):
        return _text_format("#334155", bold=True)
    return None


def _text_format(color: str, *, bold: bool = False, italic: bool = False) -> QTextCharFormat:
    text_format = QTextCharFormat()
    text_format.setForeground(QColor(color))
    if bold:
        text_format.setFontWeight(QFont.Weight.Bold)
    if italic:
        text_format.setFontItalic(True)
    return text_format


def _language_key(language: str, context_type: str) -> str:
    key = str(language or "").strip().lower()
    if not key and "." in context_type:
        key = context_type.rsplit(".", 1)[-1].strip().lower()
    aliases = {
        "py": "python",
        "js": "javascript",
        "ts": "typescript",
        "sh": "shell",
        "yml": "yaml",
        "c++": "cpp",
    }
    return aliases.get(key, key)


def _keywords_for_language(language: str) -> set[str]:
    common = {"false", "null", "true"}
    keyword_sets = {
        "python": {
            "and", "as", "assert", "async", "await", "break", "class", "continue", "def", "del", "elif",
            "else", "except", "finally", "for", "from", "global", "if", "import", "in", "is", "lambda",
            "nonlocal", "not", "or", "pass", "raise", "return", "try", "while", "with", "yield",
        },
        "javascript": {
            "async", "await", "break", "case", "catch", "class", "const", "continue", "default", "delete",
            "do", "else", "export", "extends", "finally", "for", "from", "function", "if", "import", "in",
            "instanceof", "let", "new", "of", "return", "switch", "throw", "try", "typeof", "var", "while",
        },
        "typescript": {
            "abstract", "as", "async", "await", "break", "case", "catch", "class", "const", "continue",
            "default", "delete", "do", "else", "enum", "export", "extends", "finally", "for", "from",
            "function", "if", "implements", "import", "in", "instanceof", "interface", "let", "new", "of",
            "private", "protected", "public", "readonly", "return", "switch", "throw", "try", "type",
            "typeof", "var", "while",
        },
        "rust": {
            "as", "async", "await", "break", "const", "continue", "crate", "else", "enum", "extern", "fn",
            "for", "if", "impl", "in", "let", "loop", "match", "mod", "move", "mut", "pub", "ref", "return",
            "self", "static", "struct", "trait", "type", "unsafe", "use", "where", "while",
        },
        "go": {
            "break", "case", "chan", "const", "continue", "default", "defer", "else", "fallthrough", "for",
            "func", "go", "goto", "if", "import", "interface", "map", "package", "range", "return", "select",
            "struct", "switch", "type", "var",
        },
        "shell": {"case", "do", "done", "elif", "else", "esac", "fi", "for", "function", "if", "in", "then", "while"},
        "sql": {
            "alter", "and", "as", "by", "case", "create", "delete", "drop", "else", "end", "from", "group",
            "having", "insert", "into", "join", "left", "limit", "not", "null", "on", "or", "order", "right",
            "select", "set", "table", "then", "update", "values", "when", "where",
        },
    }
    if language in {"jsx"}:
        language = "javascript"
    if language in {"tsx"}:
        language = "typescript"
    if language in {"bash", "zsh", "fish"}:
        language = "shell"
    keywords = set(keyword_sets.get(language, set()))
    if language in {"javascript", "typescript", "json", "jsonl"}:
        keywords |= common
    return keywords


def _monospace_font() -> QFont:
    font = QFont("monospace")
    font.setStyleHint(QFont.StyleHint.Monospace)
    font.setPointSize(10)
    return font


def _coerce_bool_value(value: object, *, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def _interface_mapping(value: object) -> dict[str, object]:
    return dict(value) if isinstance(value, dict) else {}


def _interface_fields(descriptor: dict[str, object]) -> list[dict[str, object]]:
    fields = descriptor.get("fields")
    if not isinstance(fields, list):
        return []
    return [dict(field) for field in fields if isinstance(field, dict) and str(field.get("id") or "").strip()]


def _interface_actions(descriptor: dict[str, object]) -> list[dict[str, object]]:
    actions = descriptor.get("actions")
    if not isinstance(actions, list):
        return []
    return [dict(action) for action in actions if isinstance(action, dict) and str(action.get("id") or "").strip()]


def _interface_runtime(state: dict[str, object], field_id: str) -> dict[str, object]:
    runtime = state.get("runtime")
    if not isinstance(runtime, dict):
        return {}
    value = runtime.get(field_id)
    return dict(value) if isinstance(value, dict) else {}


def _interface_values_root(state: dict[str, object]) -> dict[str, object]:
    values = state.get("values")
    return values if isinstance(values, dict) else state


def _interface_field_value(state: dict[str, object], field: dict[str, object]) -> object:
    bind = str(field.get("bind") or field.get("id") or "").strip()
    return _interface_get_path(_interface_values_root(state), bind)


def _interface_get_path(root: dict[str, object], path: str) -> object:
    current: object = root
    for part in path.split("."):
        part = part.strip()
        if not part:
            continue
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _interface_widget_kind(field: dict[str, object]) -> str:
    raw = str(field.get("widget") or field.get("type") or "").strip().lower()
    if raw in {"checkbox", "select", "radio", "textarea", "password"}:
        return raw
    if raw == "multiline" or bool(field.get("multiline")):
        return "textarea"
    return "text"


def _interface_options(value: object) -> list[dict[str, object]]:
    if not isinstance(value, list):
        return []
    options: list[dict[str, object]] = []
    for item in value:
        if isinstance(item, dict):
            option_value = item.get("value")
            label = str(item.get("label") or option_value or "")
            options.append({"value": option_value, "label": label})
        else:
            options.append({"value": item, "label": str(item)})
    return options


def _interface_values_match(left: object, right: object) -> bool:
    return left == right or str(left) == str(right)


def _coerce_interface_text_value(text: str, current_value: object) -> object:
    if isinstance(current_value, bool):
        return text.strip().lower() in {"1", "true", "yes", "on"}
    if isinstance(current_value, int) and not isinstance(current_value, bool):
        try:
            return int(text.strip())
        except ValueError:
            return text
    if isinstance(current_value, float):
        try:
            return float(text.strip())
        except ValueError:
            return text
    return text


def _decode_basic_html_entities(text: str) -> str:
    previous = str(text)
    for _ in range(3):
        current = html.unescape(previous)
        if current == previous:
            return current
        previous = current
    return previous


def _interface_payload_has_update(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    return any(
        key in payload and payload.get(key) not in (None, "", [])
        for key in ("descriptor_json", "state_json", "state_token", "changes", "action_result_json")
    )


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
