from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QSize, QTimer, QUrl, Qt, pyqtSignal
from PyQt6.QtGui import QDesktopServices, QFontMetrics, QKeySequence
from PyQt6.QtWebEngineCore import QWebEngineSettings
from PyQt6.QtWebChannel import QWebChannel
from PyQt6.QtWebEngineWidgets import QWebEngineView
from PyQt6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QTextEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from ui.app.config import FAST_FLUSH_INTERVAL_MS, IDLE_REFRESH_INTERVAL_MS, apply_theme
from client.model_codec import message_from_dict
from backend.models.agent import Agent
from ui.render.bridge import ChatBridge
from ui.conversation_agents_pane import ConversationAgentsPane
from ui.dialogs.conversation_settings_dialog import ConversationSettingsDialog

if TYPE_CHECKING:
    from ui.app.bootstrap import AppServices
    from lib.workspace_protocol.contracts import ConversationSnapshot
    from services.api_metrics_service import APIMetricsSnapshot


class ComposerTextEdit(QTextEdit):
    submit_requested = pyqtSignal()

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptRichText(False)
        self.setPlaceholderText("Type a message. Press Enter to request, Shift+Enter for a newline.")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Minimum)
        self.textChanged.connect(self._adjust_height)
        self._adjust_height()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        if event.matches(QKeySequence.StandardKey.InsertParagraphSeparator):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                super().keyPressEvent(event)
                return
            self.submit_requested.emit()
            return
        super().keyPressEvent(event)

    def _adjust_height(self) -> None:
        doc_height = self.document().size().height()
        target = max(60, min(180, int(doc_height + 18)))
        self.setFixedHeight(target)


class CopyableTitleLabel(QLabel):
    copied = pyqtSignal()

    def __init__(self, text: str = "", parent=None) -> None:
        super().__init__(text, parent)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._show_context_menu)
        self.setToolTip("Right-click to copy conversation title")

    def _show_context_menu(self, position) -> None:
        if not self.text().strip():
            return
        menu = QMenu(self)
        copy_action = menu.addAction("Copy Title")
        chosen = menu.exec(self.mapToGlobal(position))
        if chosen is copy_action:
            self._copy_current_text()

    def _copy_current_text(self) -> None:
        text = self.text().strip()
        if not text:
            return
        QApplication.clipboard().setText(text)
        self.copied.emit()


class ChatWindow(QMainWindow):
    closed_for_conversation = pyqtSignal(int)
    _HEADER_CHIP_HEIGHT = 24
    _HEADER_BUTTON_HEIGHT = 24

    def __init__(self, *, conversation_id: int, services: "AppServices", parent=None) -> None:
        super().__init__(parent)
        self._conversation_id = conversation_id
        self._services = services
        self._page_ready = False
        self._active_stream_id: str | None = None
        self._stream_phase: str | None = None
        self._finished_stream_ids: set[str] = set()
        self._finished_stream_id_order: list[str] = []
        self._known_message_versions: dict[int, str] = {}
        self._pending_messages: dict[int, dict[str, object]] = {}
        self._conversation_title = "Conversation"
        self._show_tool_messages = False
        self._summary_job_id: str | None = None
        self._summary_running = False
        self._last_auto_compress_trigger_key: str | None = None
        self._global_agents: list[Agent] = []
        self._latest_snapshot: "ConversationSnapshot | None" = None
        self._last_conversation_state_token = ""
        self._last_global_state_token = ""
        self._api_metrics_snapshot = self._services.api_metrics_service.current_snapshot()
        self._geometry_save_timer = QTimer(self)
        self._geometry_save_timer.setSingleShot(True)
        self._geometry_save_timer.setInterval(250)
        self._geometry_save_timer.timeout.connect(self._save_window_geometry)

        self._bridge = ChatBridge()
        self._bridge.page_ready.connect(self._on_page_ready)
        self._bridge.copy_code_requested.connect(self._copy_code)
        self._bridge.open_link_requested.connect(self._open_link)

        self._channel = QWebChannel(self)
        self._channel.registerObject("bridge", self._bridge)

        self.resize(980, 760)

        self._title_label = CopyableTitleLabel("")
        self._title_label.setStyleSheet("font-size: 18px; font-weight: 700;")
        self._title_label.copied.connect(lambda: self._set_status("Title copied"))

        self._breadcrumb_label = QLabel("")
        self._breadcrumb_label.setWordWrap(True)
        self._breadcrumb_label.setStyleSheet("color: palette(mid);")

        self._context_preview_label = QLabel("")
        self._context_preview_label.hide()

        self._model_label = QLabel("")
        self._model_label.setStyleSheet(self._badge_style("#3f79ff"))
        self._model_label.setFixedHeight(self._HEADER_CHIP_HEIGHT)
        self._config_mode_label = QLabel("")
        self._config_mode_label.setStyleSheet(self._badge_style("#2c9f6f"))
        self._config_mode_label.setFixedHeight(self._HEADER_CHIP_HEIGHT)
        self._config_mode_label.hide()
        self._thinking_label = QLabel("")
        self._thinking_label.setStyleSheet(self._badge_style("#b26b00"))
        self._thinking_label.setFixedHeight(self._HEADER_CHIP_HEIGHT)
        self._thinking_label.hide()
        self._status_label = QLabel("Idle")
        self._status_label.setStyleSheet(self._status_style("idle"))
        self._status_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_label.setFixedHeight(self._HEADER_CHIP_HEIGHT)
        self._status_label.setFixedWidth(self._status_label_width())

        self._context_button = self._create_icon_button(
            icon=self.style().standardIcon(QStyle.StandardPixmap.SP_FileIcon),
            fallback_text="Doc",
            tooltip="Show effective context",
        )
        self._context_button.clicked.connect(self._show_context_dialog)

        self._agents_button = self._create_icon_button(text="👤", tooltip="Show conversation participants")
        self._agents_button.setCheckable(True)
        self._agents_button.toggled.connect(self._toggle_agents_pane)

        self._tool_output_button = self._create_icon_button(text="⚒", tooltip="Show latest tool and thinking output")
        self._tool_output_button.setCheckable(True)
        self._tool_output_button.toggled.connect(self._toggle_tool_messages)

        self._summary_button = QPushButton("0/0")
        self._summary_button.setToolTip("Generate and store a hidden chat summary with the configured summary agent")
        self._summary_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self._summary_button.setFixedHeight(self._HEADER_BUTTON_HEIGHT)
        self._summary_button.setStyleSheet(self._summary_button_style(False))
        self._summary_button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._summary_button.clicked.connect(self._generate_conversation_summary)
        self._summary_button.customContextMenuRequested.connect(lambda _position: self._show_conversation_summary())

        self._export_button = self._create_icon_button(
            icon=self.style().standardIcon(QStyle.StandardPixmap.SP_DialogSaveButton),
            fallback_text="Save",
            tooltip="Export transcript",
        )
        self._export_button.clicked.connect(self._export_transcript)

        self._settings_button = self._create_icon_button(text="⚙", tooltip="Conversation settings")
        self._settings_button.clicked.connect(self._open_conversation_settings)
        self._update_tool_output_button()

        header_left = QVBoxLayout()
        header_left.setContentsMargins(0, 0, 0, 0)
        header_left.setSpacing(4)
        header_left.addWidget(self._title_label)
        header_left.addWidget(self._breadcrumb_label)
        header_left.addWidget(self._context_preview_label)

        header_right = QHBoxLayout()
        header_right.setContentsMargins(0, 0, 0, 0)
        header_right.setSpacing(8)
        header_right.addWidget(self._model_label)
        header_right.addWidget(self._config_mode_label)
        header_right.addWidget(self._thinking_label)
        header_right.addWidget(self._context_button)
        header_right.addWidget(self._agents_button)
        header_right.addWidget(self._tool_output_button)
        header_right.addWidget(self._summary_button)
        header_right.addWidget(self._export_button)
        header_right.addWidget(self._settings_button)
        header_right.addWidget(self._status_label)

        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(16, 14, 16, 10)
        header_layout.addLayout(header_left, 1)
        header_layout.addLayout(header_right)

        header_widget = QWidget()
        header_widget.setLayout(header_layout)

        self._transcript_view = QWebEngineView()
        self._transcript_view.settings().setAttribute(
            QWebEngineSettings.WebAttribute.LocalContentCanAccessRemoteUrls,
            True,
        )
        self._transcript_view.page().setWebChannel(self._channel)

        self._composer = ComposerTextEdit()
        self._composer.submit_requested.connect(self._submit_current_input)
        self._composer.textChanged.connect(self._update_composer_actions)
        self._send_button = QPushButton("Send")
        self._send_button.clicked.connect(self._send_only_message)
        self._request_button = QPushButton("Request")
        self._request_button.clicked.connect(self._request_response)
        self._stop_button = QPushButton("Stop")
        self._stop_button.clicked.connect(self.stop_stream)
        self._stop_button.setEnabled(False)
        self._attach_button = QPushButton("Attach")
        self._attach_button.setEnabled(False)

        composer_layout = QHBoxLayout()
        composer_layout.setContentsMargins(16, 10, 16, 16)
        composer_layout.setSpacing(10)
        composer_layout.addWidget(self._composer, 1)
        composer_layout.addWidget(self._send_button)
        composer_layout.addWidget(self._request_button)
        composer_layout.addWidget(self._stop_button)
        composer_layout.addWidget(self._attach_button)

        composer_widget = QWidget()
        composer_widget.setLayout(composer_layout)

        self._agents_pane = ConversationAgentsPane(self)
        self._agents_pane.hide()
        self._agents_pane.add_agent_requested.connect(self._add_agent_to_conversation)
        self._agents_pane.remove_agent_requested.connect(self._remove_agent_from_conversation)
        self._agents_pane.activate_agent_requested.connect(self._activate_agent_for_conversation)
        self._agents_pane.respond_as_agent_requested.connect(self._respond_as_agent_in_conversation)
        self._agents_pane.summarize_agent_requested.connect(self._summarize_agent_work_in_conversation)
        self._agents_pane.summary_settings_changed.connect(self._update_summary_settings)
        self._agents_pane.disable_executor_requested.connect(self._disable_executor_for_conversation)
        self._agents_pane.enable_executor_requested.connect(self._enable_executor_for_conversation)

        chat_body = QWidget()
        chat_body_layout = QVBoxLayout(chat_body)
        chat_body_layout.setContentsMargins(0, 0, 0, 0)
        chat_body_layout.setSpacing(0)
        chat_body_layout.addWidget(self._transcript_view, 1)
        chat_body_layout.addWidget(composer_widget)

        content_widget = QWidget()
        content_layout = QHBoxLayout(content_widget)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(0)
        content_layout.addWidget(chat_body, 1)
        content_layout.addWidget(self._agents_pane)

        container = QWidget()
        layout = QVBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(header_widget)
        layout.addWidget(content_widget, 1)
        self.setCentralWidget(container)

        self.menuBar().hide()
        self._load_transcript_shell()
        self._services.window_state_service.restore_chat_window(self._conversation_id, self)
        self._services.api_metrics_service.snapshot_changed.connect(self.set_api_metrics_snapshot)
        self._services.backend_connection.event_received.connect(self._on_backend_event)
        self.set_api_metrics_snapshot(self._api_metrics_snapshot)

        self._flush_timer = QTimer(self)
        self._flush_timer.setInterval(FAST_FLUSH_INTERVAL_MS)
        self._flush_timer.timeout.connect(self._flush_pending_messages)
        self._flush_timer.start()

        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(IDLE_REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self._refresh_from_timer)
        self._refresh_timer.start()

        self.refresh_from_database(force_full=True)
        self._update_composer_actions()

    def conversation_id(self) -> int:
        return self._conversation_id

    def set_api_metrics_snapshot(self, snapshot: "APIMetricsSnapshot") -> None:
        self._api_metrics_snapshot = snapshot
        self._update_window_title()

    def apply_theme(self, theme: str) -> None:
        app = QApplication.instance()
        if app is not None:
            apply_theme(app, theme)
        self._run_js("window.chatTranscript.setTheme", theme)

    def _submit_current_input(self) -> None:
        if self._should_default_submit_to_request():
            self._request_response()
            return
        self._send_only_message()

    def _send_only_message(self) -> None:
        text = self._composer.toPlainText().strip()
        if not text:
            return
        try:
            user_message = self._services.chat_session_service.append_message(self._conversation_id, text)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Send", str(exc))
            return

        self._composer.clear()
        self.refresh_from_database(force_full=False)
        self._queue_message_payload(self._services.conversation_service.build_message_payload(user_message))
        self._update_composer_actions()

    def _request_response(self) -> None:
        if self._active_stream_id is not None:
            return
        text = self._composer.toPlainText().strip()
        if text:
            self._request_with_text(text)
            return
        self._request_active_agent_response()

    def _request_with_text(self, text: str) -> None:
        try:
            prepared = self._services.chat_session_service.send_message(self._conversation_id, text)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Request Reply", str(exc))
            return

        self._composer.clear()
        self._active_stream_id = prepared.stream_id
        self.refresh_from_database(force_full=False)
        self._queue_message_payload(self._services.conversation_service.build_message_payload(prepared.user_message))
        self._queue_message_payload(self._services.conversation_service.build_message_payload(prepared.assistant_message))
        self._set_stream_phase("starting", elapsed_seconds=0.0, thinking_seconds=0.0, response_seconds=0.0)
        self._update_composer_actions()

    def _request_active_agent_response(self) -> None:
        active_agent_id = self._active_agent_id_for_request()
        if active_agent_id is None:
            QMessageBox.information(self, "Agent Required", "This conversation does not have an active agent to request.")
            return
        try:
            prepared = self._services.chat_session_service.respond_as_agent(
                self._conversation_id,
                agent_id=active_agent_id,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Trigger Reply", str(exc))
            return

        self._active_stream_id = prepared.stream_id
        self.refresh_from_database(force_full=False)
        self._queue_message_payload(self._services.conversation_service.build_message_payload(prepared.assistant_message))
        self._set_stream_phase("starting", elapsed_seconds=0.0, thinking_seconds=0.0, response_seconds=0.0)
        self._update_composer_actions()

    def stop_stream(self) -> None:
        if self._active_stream_id is None:
            return
        self._stream_phase = "stopping"
        self._set_status("Stopping")
        try:
            self._services.chat_session_service.stop_stream(stream_id=self._active_stream_id, conversation_id=self._conversation_id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Stop", str(exc))
            self._set_status("Error")

    def refresh_from_database(
        self,
        force_full: bool = False,
        *,
        conversation_state_token: str | None = None,
        global_state_token: str | None = None,
    ) -> None:
        try:
            snapshot = self._services.conversation_service.get_snapshot(self._conversation_id)
        except Exception as exc:
            self._set_status(str(exc))
            return

        self._latest_snapshot = snapshot
        self._last_conversation_state_token = (
            snapshot.state_token
            or conversation_state_token
            or self._last_conversation_state_token
        )
        self._last_global_state_token = (
            snapshot.global_state_token
            or global_state_token
            or self._last_global_state_token
        )
        self._apply_snapshot_header(snapshot)
        self._apply_agents_pane(snapshot)
        self._sync_stream_state_from_snapshot(snapshot)
        self._maybe_auto_compress(snapshot)
        visible_tool_message_ids = (
            self._services.conversation_service.latest_iteration_tool_message_ids(snapshot.messages)
            if self._show_tool_messages
            else set()
        )
        payloads = [
            self._services.conversation_service.build_message_payload(message)
            for message in snapshot.messages
            if self._should_display_message(message, visible_tool_message_ids=visible_tool_message_ids)
        ]
        visible_message_ids = {int(item["id"]) for item in payloads}
        removed_message_ids = set(self._known_message_versions) - visible_message_ids
        if self._page_ready and (force_full or removed_message_ids):
            self._known_message_versions = {int(item["id"]): str(item["updated_at"]) for item in payloads}
            self._pending_messages.clear()
            self._run_js("window.chatTranscript.setInitialTranscript", payloads)
            return

        for payload in payloads:
            message_id = int(payload["id"])
            version = str(payload["updated_at"])
            if self._known_message_versions.get(message_id) != version:
                self._pending_messages[message_id] = payload

    def closeEvent(self, event) -> None:  # noqa: N802
        self._geometry_save_timer.stop()
        self._flush_timer.stop()
        self._refresh_timer.stop()
        self._save_window_geometry()
        self.closed_for_conversation.emit(self._conversation_id)
        super().closeEvent(event)

    def moveEvent(self, event) -> None:  # noqa: N802
        super().moveEvent(event)
        self._schedule_geometry_save()

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._schedule_geometry_save()

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._schedule_geometry_save()

    def _load_transcript_shell(self) -> None:
        render_dir = Path(__file__).resolve().parent / "render"
        template_path = render_dir / "chat_template.html"
        if not template_path.exists():
            self._transcript_view.setHtml("<html><body><h2>Transcript assets are missing.</h2></body></html>")
            self._set_status("Transcript assets missing")
            return
        html = template_path.read_text(encoding="utf-8")
        self._transcript_view.setHtml(html, QUrl.fromLocalFile(str(render_dir) + "/"))

    def _run_js(self, function_name: str, argument) -> None:
        if not self._page_ready:
            return
        payload = json.dumps(argument, ensure_ascii=False)
        self._transcript_view.page().runJavaScript(f"{function_name}({payload});")

    def _run_js_update(self, function_name: str, message_id: int, payload: dict[str, object]) -> None:
        if not self._page_ready:
            return
        message_json = json.dumps(payload, ensure_ascii=False)
        self._transcript_view.page().runJavaScript(f"{function_name}({message_id}, {message_json});")

    def _apply_snapshot_header(self, snapshot) -> None:
        effective = snapshot.effective_config
        self._conversation_title = snapshot.conversation.title
        self._update_window_title()
        self._title_label.setText(snapshot.conversation.title)
        self._breadcrumb_label.setText(" / ".join(node.title for node in snapshot.path))
        profile_label = self._services.conversation_service.get_profile_label(effective.response_profile)
        thinking_label = self._services.conversation_service.get_reasoning_label(effective)
        category_hint = ""
        if effective.applied_category_titles:
            category_hint = f" | Categories: {' / '.join(effective.applied_category_titles)}"
        self._context_preview_label.setText(
            f"Agent: {effective.active_agent_name or 'None'} | "
            f"Profile: {profile_label} | "
            f"Instructions: {self._services.conversation_service.get_instruction_preview(effective.instruction_text, limit=96)}"
            f"{category_hint}"
        )
        self._model_label.setText(effective.model)
        self._model_label.setToolTip(f"Model: {effective.model}")
        self._config_mode_label.setText(effective.source_label)
        if effective.applied_category_titles:
            self._config_mode_label.setToolTip(
                f"Category defaults in effect: {' / '.join(effective.applied_category_titles)}"
            )
        else:
            self._config_mode_label.setToolTip("")
        self._thinking_label.setText(f"Think: {thinking_label}")
        self._update_summary_button(snapshot)
        if self._active_stream_id is None:
            self._set_status("Idle")
        self._update_composer_actions()

    def _queue_message_payload(self, payload: dict[str, object]) -> None:
        if not self._show_tool_messages and str(payload.get("role") or "").strip() == "tool":
            return
        self._pending_messages[int(payload["id"])] = payload

    def _flush_pending_messages(self) -> None:
        if not self._page_ready or not self._pending_messages:
            return
        for message_id in sorted(self._pending_messages):
            payload = self._pending_messages[message_id]
            if message_id in self._known_message_versions:
                self._run_js_update("window.chatTranscript.updateMessage", message_id, payload)
            else:
                self._run_js("window.chatTranscript.appendMessage", payload)
            self._known_message_versions[message_id] = str(payload["updated_at"])
        self._pending_messages.clear()

    def _copy_code(self, code: str) -> None:
        clipboard = QApplication.clipboard()
        clipboard.setText(code)
        self._set_status("Code copied")

    def _open_link(self, url: str) -> None:
        QDesktopServices.openUrl(QUrl(url))

    def _on_page_ready(self) -> None:
        self._page_ready = True
        self.apply_theme(self._services.settings_service.get_theme())
        self._run_js("window.chatTranscript.setToolMessagesVisible", self._show_tool_messages)
        self.refresh_from_database(force_full=True)

    def _set_status(self, text: str) -> None:
        full_text = text.strip()
        metrics = QFontMetrics(self._status_label.font())
        available_width = max(32, self._status_label.width() - 12)
        elided = metrics.elidedText(full_text, Qt.TextElideMode.ElideRight, available_width)
        self._status_label.setText(elided)
        self._status_label.setToolTip(full_text)
        self._status_label.setStyleSheet(self._status_style(self._stream_phase))

    def _set_stream_phase(
        self,
        phase: str,
        *,
        elapsed_seconds: float | None = None,
        idle_seconds: float | None = None,
        thinking_seconds: float | None = None,
        response_seconds: float | None = None,
    ) -> None:
        self._stream_phase = phase
        status = _format_stream_status(
            phase,
            elapsed_seconds=elapsed_seconds,
            idle_seconds=idle_seconds,
            thinking_seconds=thinking_seconds,
            response_seconds=response_seconds,
        )
        self._set_status(status)

    def _show_context_dialog(self) -> None:
        dialog = QMessageBox(self)
        dialog.setWindowTitle("Effective Context")
        dialog.setTextFormat(Qt.TextFormat.RichText)
        dialog.setText(self._services.conversation_service.format_effective_config_html(self._conversation_id))
        dialog.exec()

    def _open_conversation_settings(self) -> None:
        try:
            snapshot = self._services.conversation_service.get_snapshot(self._conversation_id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Load Conversation", str(exc))
            return
        global_settings = self._services.settings_service.get_global_settings()
        inherited_config = self._services.conversation_service.get_inherited_defaults_config(
            self._conversation_id,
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
            self._services.conversation_service.update_conversation_settings(
                self._conversation_id,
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
        self.refresh_from_database(force_full=False)

    def _refresh_from_timer(self) -> None:
        try:
            conversation_state_token = self._services.conversation_service.get_state_token(self._conversation_id)
            global_state_token = self._services.workspace_service.get_state_token()
        except Exception as exc:
            self._set_status(str(exc))
            return
        if (
            conversation_state_token == self._last_conversation_state_token
            and global_state_token == self._last_global_state_token
        ):
            return
        self.refresh_from_database(
            force_full=False,
            conversation_state_token=conversation_state_token,
            global_state_token=global_state_token,
        )

    def _export_transcript(self) -> None:
        default_name = f"conversation-{self._conversation_id}.md"
        filename, _ = QFileDialog.getSaveFileName(self, "Export Transcript", default_name, "Markdown Files (*.md)")
        if not filename:
            return
        content = self._services.conversation_service.export_transcript_markdown(self._conversation_id)
        Path(filename).write_text(content, encoding="utf-8")
        self._set_status("Transcript exported")

    def _toggle_tool_messages(self, checked: bool) -> None:
        self._show_tool_messages = bool(checked)
        self._update_tool_output_button()
        self._run_js("window.chatTranscript.setToolMessagesVisible", self._show_tool_messages)
        self._pending_messages.clear()
        self.refresh_from_database(force_full=True)

    def _toggle_agents_pane(self, checked: bool) -> None:
        self._agents_pane.setVisible(checked)
        tooltip = "Hide conversation participants" if checked else "Show conversation participants"
        self._agents_button.setToolTip(tooltip)
        self._agents_button.setAccessibleName(tooltip)
        if checked:
            self._refresh_global_agents()
            if self._latest_snapshot is not None:
                self._apply_agents_pane(self._latest_snapshot)

    def _apply_agents_pane(self, snapshot: "ConversationSnapshot") -> None:
        if not self._agents_pane.isVisible():
            return
        self._agents_pane.set_state(
            user_display_name=self._services.settings_service.get_user_display_name(),
            executors=snapshot.executors,
            current_agents=snapshot.agents,
            agent_instances=snapshot.agent_instances,
            all_agents=self._all_agents_for_picker(snapshot),
            active_agent_id=snapshot.effective_config.active_agent_id,
            auto_compress_enabled=snapshot.conversation.auto_compress_enabled,
            auto_compress_threshold_chars=snapshot.conversation.auto_compress_threshold_chars,
            summary_agent_id=snapshot.conversation.summary_agent_id,
            busy=self._active_stream_id is not None,
        )

    def _all_agents_for_picker(self, snapshot: "ConversationSnapshot") -> list[Agent]:
        ordered: list[Agent] = []
        for agent in [*self._global_agents, *snapshot.agents]:
            if any(existing.id == agent.id for existing in ordered):
                continue
            ordered.append(agent)
        return ordered

    def _refresh_global_agents(self) -> None:
        try:
            self._global_agents = self._services.agent_service.list_agents(include_archived=False)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Load Agents", str(exc))
            self._global_agents = []

    def _add_agent_to_conversation(self, agent_id: int) -> None:
        snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return
        if self._active_stream_id is not None:
            QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return
        ordered_agent_ids = [item.agent_id for item in snapshot.agent_instances]
        if agent_id in ordered_agent_ids:
            return
        active_agent_id = snapshot.effective_config.active_agent_id or ordered_agent_ids[0]
        ordered_agent_ids.append(agent_id)
        self._apply_agent_roster_change(ordered_agent_ids, active_agent_id=active_agent_id)

    def _remove_agent_from_conversation(self, agent_id: int) -> None:
        snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return
        if self._active_stream_id is not None:
            QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return
        ordered_agent_ids = [item.agent_id for item in snapshot.agent_instances]
        if agent_id not in ordered_agent_ids:
            return
        if len(ordered_agent_ids) <= 1:
            QMessageBox.information(self, "Agent Required", "A conversation must keep at least one agent.")
            return
        updated_agent_ids = [item for item in ordered_agent_ids if item != agent_id]
        active_agent_id = snapshot.effective_config.active_agent_id
        if active_agent_id == agent_id or active_agent_id is None:
            active_agent_id = updated_agent_ids[0]
        self._apply_agent_roster_change(updated_agent_ids, active_agent_id=active_agent_id)

    def _activate_agent_for_conversation(self, agent_id: int) -> None:
        snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return
        if self._active_stream_id is not None:
            QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return
        ordered_agent_ids = [item.agent_id for item in snapshot.agent_instances]
        if agent_id not in ordered_agent_ids:
            return
        self._apply_agent_roster_change(ordered_agent_ids, active_agent_id=agent_id)

    def _respond_as_agent_in_conversation(self, agent_id: int) -> None:
        snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return
        if self._active_stream_id is not None:
            QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return
        ordered_agent_ids = [item.agent_id for item in snapshot.agent_instances]
        if agent_id not in ordered_agent_ids:
            return
        try:
            prepared = self._services.chat_session_service.respond_as_agent(
                self._conversation_id,
                agent_id=agent_id,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Trigger Reply", str(exc))
            return

        self._active_stream_id = prepared.stream_id
        self.refresh_from_database(force_full=False)
        self._queue_message_payload(self._services.conversation_service.build_message_payload(prepared.assistant_message))
        self._set_stream_phase("starting", elapsed_seconds=0.0, thinking_seconds=0.0, response_seconds=0.0)
        self._update_composer_actions()

    def _summarize_agent_work_in_conversation(self, agent_id: int) -> None:
        snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return
        if self._active_stream_id is not None:
            QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return
        ordered_agent_ids = [item.agent_id for item in snapshot.agent_instances]
        if agent_id not in ordered_agent_ids:
            return
        try:
            prepared = self._services.chat_session_service.summarize_agent(
                self._conversation_id,
                agent_id=agent_id,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Summarize Agent Work", str(exc))
            return

        self._active_stream_id = prepared.stream_id
        self.refresh_from_database(force_full=False)
        self._queue_message_payload(self._services.conversation_service.build_message_payload(prepared.assistant_message))
        self._set_stream_phase("starting", elapsed_seconds=0.0, thinking_seconds=0.0, response_seconds=0.0)
        self._update_composer_actions()

    def _apply_agent_roster_change(self, agent_ids: list[int], *, active_agent_id: int) -> None:
        try:
            self._services.conversation_service.set_agent_roster(
                self._conversation_id,
                agent_ids=agent_ids,
                active_agent_id=active_agent_id,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Update Participants", str(exc))
            return
        self.refresh_from_database(force_full=False)

    def _disable_executor_for_conversation(self, executor_key: str) -> None:
        self._set_executor_enabled(executor_key, enabled=False)

    def _enable_executor_for_conversation(self, executor_key: str) -> None:
        self._set_executor_enabled(executor_key, enabled=True)

    def _set_executor_enabled(self, executor_key: str, *, enabled: bool) -> None:
        snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return
        if self._active_stream_id is not None:
            QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return
        key = str(executor_key or "").strip()
        if not key:
            return
        disabled = {str(item or "").strip() for item in snapshot.conversation.disabled_executor_keys}
        if enabled:
            disabled.discard(key)
        else:
            disabled.add(key)
        try:
            self._services.conversation_service.set_disabled_executors(
                self._conversation_id,
                disabled_executor_keys=sorted(item for item in disabled if item),
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Update Participants", str(exc))
            return
        self.refresh_from_database(force_full=False)

    def _require_snapshot_for_agents(self) -> "ConversationSnapshot | None":
        if self._latest_snapshot is not None:
            return self._latest_snapshot
        try:
            snapshot = self._services.conversation_service.get_snapshot(self._conversation_id)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Load Conversation", str(exc))
            return None
        self._latest_snapshot = snapshot
        return snapshot

    def _update_tool_output_button(self) -> None:
        self._tool_output_button.blockSignals(True)
        self._tool_output_button.setChecked(self._show_tool_messages)
        self._tool_output_button.blockSignals(False)
        tooltip = "Hide latest tool and thinking output" if self._show_tool_messages else "Show latest tool and thinking output"
        self._tool_output_button.setToolTip(tooltip)
        self._tool_output_button.setAccessibleName(tooltip)

    def _update_summary_settings(
        self,
        auto_compress_enabled: bool,
        auto_compress_threshold_chars: int,
        summary_agent_id: object,
    ) -> None:
        try:
            normalized_agent_id = int(summary_agent_id) if summary_agent_id is not None else None
        except (TypeError, ValueError):
            normalized_agent_id = None
        self._last_auto_compress_trigger_key = None
        try:
            self._services.conversation_service.update_summary_settings(
                self._conversation_id,
                auto_compress_enabled=auto_compress_enabled,
                auto_compress_threshold_chars=auto_compress_threshold_chars,
                summary_agent_id=normalized_agent_id,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Summary Settings", str(exc))
            self.refresh_from_database(force_full=False)
            return
        self.refresh_from_database(force_full=False)

    def _generate_conversation_summary(self) -> None:
        agent_id = None
        if self._latest_snapshot is not None:
            agent_id = self._latest_snapshot.conversation.summary_agent_id
        self._start_conversation_summary(agent_id=agent_id, automatic=False)

    def _start_conversation_summary(self, *, agent_id: int | None, automatic: bool) -> bool:
        if self._summary_running:
            return False
        if self._active_stream_id is not None:
            if not automatic:
                QMessageBox.information(self, "Conversation Busy", "Wait for the current response to finish or stop it first.")
            return False
        try:
            result = self._services.chat_session_service.generate_summary(self._conversation_id, agent_id=agent_id)
        except Exception as exc:
            if automatic:
                self._set_status(f"Auto-compress failed: {exc}")
            else:
                QMessageBox.warning(self, "Unable to Summarize Chat", str(exc))
            return False

        self._summary_job_id = str(result.get("summary_job_id") or "") or None
        self._summary_running = True
        self._set_status("Auto-compressing" if automatic else "Summarizing")
        self._update_summary_button(self._latest_snapshot)
        return True

    def _maybe_auto_compress(self, snapshot: "ConversationSnapshot") -> None:
        conversation = snapshot.conversation
        if not conversation.auto_compress_enabled:
            return
        if self._summary_running or self._active_stream_id is not None:
            return
        threshold = max(1, int(conversation.auto_compress_threshold_chars or 65536))
        unsummarized_chars = self._unsummarized_tail_chars(snapshot)
        if unsummarized_chars < threshold:
            return
        latest_visible_id = self._latest_visible_message_id(snapshot)
        summary = getattr(snapshot, "summary", None)
        summary_id = int(getattr(summary, "id", 0) or 0) if summary is not None else 0
        through_message_id = int(getattr(summary, "through_message_id", 0) or 0) if summary is not None else 0
        agent_id = conversation.summary_agent_id
        trigger_key = f"{latest_visible_id}:{summary_id}:{through_message_id}:{threshold}:{agent_id or 0}"
        if trigger_key == self._last_auto_compress_trigger_key:
            return
        self._last_auto_compress_trigger_key = trigger_key
        self._start_conversation_summary(agent_id=agent_id, automatic=True)

    @classmethod
    def _unsummarized_tail_chars(cls, snapshot: "ConversationSnapshot") -> int:
        summary = getattr(snapshot, "summary", None)
        through_message_id = 0
        if summary is not None:
            summary_text = cls._effective_summary_text(
                str(getattr(summary, "summary_markdown", "") or ""),
                str(getattr(summary, "manual_append_markdown", "") or ""),
            )
            if summary_text.strip():
                through_message_id = int(getattr(summary, "through_message_id", 0) or 0)
        parts = [
            cls._message_context_text(message)
            for message in list(getattr(snapshot, "messages", []) or [])
            if cls._message_counts_for_summary(message)
            and int(getattr(message, "id", 0) or 0) > through_message_id
        ]
        return cls._joined_context_chars(parts)

    @classmethod
    def _latest_visible_message_id(cls, snapshot: "ConversationSnapshot") -> int:
        latest_id = 0
        for message in list(getattr(snapshot, "messages", []) or []):
            if cls._message_counts_for_summary(message):
                latest_id = max(latest_id, int(getattr(message, "id", 0) or 0))
        return latest_id

    def _show_conversation_summary(self) -> None:
        summary = self._current_conversation_summary()
        summary_text = str(getattr(summary, "summary_markdown", "") or "").strip() if summary is not None else ""
        manual_append_text = (
            str(getattr(summary, "manual_append_markdown", "") or "").strip() if summary is not None else ""
        )
        if not summary_text and not manual_append_text:
            QMessageBox.information(self, "No Summary", "This conversation does not have a stored hidden summary yet.")
            return

        through_message_id = int(getattr(summary, "through_message_id", 0) or 0)
        agent_name = str(getattr(summary, "created_by_agent_name", "") or "unknown").strip() or "unknown"
        status = str(getattr(summary, "status", "") or "unknown").strip() or "unknown"
        updated_at = str(getattr(summary, "updated_at", "") or "").strip()
        summarized_count, total_count = self._summary_coverage(self._latest_snapshot, summary)
        metadata_parts = [
            f"Coverage {summarized_count}/{total_count}",
            f"through message {through_message_id}",
            f"by {agent_name}",
            f"status {status}",
        ]
        if updated_at:
            metadata_parts.append(f"updated {updated_at}")

        dialog = QDialog(self)
        summary_id = int(getattr(summary, "id", 0) or 0)
        dialog.setWindowTitle("Append Hidden Conversation Summary")
        dialog.resize(640, 520)

        layout = QVBoxLayout(dialog)
        header = QLabel(" | ".join(metadata_parts), dialog)
        header.setWordWrap(True)
        header.setStyleSheet("color: palette(mid);")
        layout.addWidget(header)

        summary_label = QLabel("Current summary", dialog)
        summary_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(summary_label)

        summary_view = QTextEdit(dialog)
        summary_view.setReadOnly(True)
        summary_view.setAcceptRichText(False)
        summary_view.setPlainText(summary_text)
        summary_view.setMinimumSize(560, 220)

        context_size = QLabel(
            self._summary_context_size_text(
                summary,
                summary_text_override=self._effective_summary_text(summary_text, manual_append_text),
            ),
            dialog,
        )
        context_size.setWordWrap(True)
        context_size.setStyleSheet("color: palette(mid);")
        layout.addWidget(context_size)
        layout.addWidget(summary_view, 1)

        append_label = QLabel("Manual appended summary", dialog)
        append_label.setStyleSheet("font-weight: 600;")
        layout.addWidget(append_label)

        append_view = QTextEdit(dialog)
        append_view.setAcceptRichText(False)
        append_view.setPlainText(manual_append_text)
        append_view.setPlaceholderText("Add durable corrections, decisions, or state to append to the hidden summary.")
        append_view.setMinimumSize(560, 110)
        append_view.textChanged.connect(
            lambda: context_size.setText(
                self._summary_context_size_text(
                    summary,
                    summary_text_override=self._effective_summary_text(summary_text, append_view.toPlainText()),
                )
            )
        )
        layout.addWidget(append_view)

        buttons = QHBoxLayout()
        copy_button = QPushButton("Copy", dialog)
        save_button = QPushButton("Save Appendix", dialog)
        cancel_button = QPushButton("Cancel", dialog)
        copy_button.clicked.connect(
            lambda: self._copy_summary_text(self._effective_summary_text(summary_text, append_view.toPlainText()))
        )
        save_button.clicked.connect(
            lambda: self._save_conversation_summary_append_from_dialog(
                dialog,
                summary_id=summary_id,
                original_append_text=manual_append_text,
                manual_append_text=append_view.toPlainText(),
            )
        )
        cancel_button.clicked.connect(dialog.reject)
        buttons.addStretch(1)
        buttons.addWidget(copy_button)
        buttons.addWidget(save_button)
        buttons.addWidget(cancel_button)
        layout.addLayout(buttons)

        dialog.exec()

    def _copy_summary_text(self, summary_text: str) -> None:
        QApplication.clipboard().setText(summary_text)
        self._set_status("Summary copied")

    def _save_conversation_summary_append_from_dialog(
        self,
        dialog: QDialog,
        *,
        summary_id: int,
        original_append_text: str,
        manual_append_text: str,
    ) -> None:
        normalized_append = manual_append_text.strip()
        if normalized_append == original_append_text.strip():
            dialog.accept()
            return
        try:
            self._services.chat_session_service.update_conversation_summary_append(
                self._conversation_id,
                summary_id=summary_id,
                manual_append_markdown=normalized_append,
            )
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Save Summary Appendix", str(exc))
            return
        self._set_status("Summary appendix saved")
        self.refresh_from_database(force_full=False)
        dialog.accept()

    @staticmethod
    def _effective_summary_text(summary_text: str, appendix_text: str) -> str:
        base = summary_text.strip()
        appendix = appendix_text.strip()
        if not appendix:
            return base
        if not base:
            return appendix
        return f"{base}\n\n[Manual appended summary]\n{appendix}"

    def _current_conversation_summary(self):
        if self._latest_snapshot is None:
            try:
                self._latest_snapshot = self._services.conversation_service.get_snapshot(self._conversation_id)
            except Exception as exc:
                QMessageBox.warning(self, "Unable to Load Summary", str(exc))
                return None
        return getattr(self._latest_snapshot, "summary", None)

    def _summary_context_size_text(self, summary, *, summary_text_override: str | None = None) -> str:
        snapshot = self._latest_snapshot
        if snapshot is None:
            return "Current context: unavailable"
        stats = self._summary_context_size(snapshot, summary, summary_text_override=summary_text_override)
        limit = int(getattr(snapshot.effective_config, "context_window", 0) or 0)
        limit_text = f" / {limit:,}" if limit > 0 else ""
        delta_tokens = max(0, stats["unsummarized_tokens"] - stats["summarized_tokens"])
        if stats["unsummarized_tokens"] > 0:
            saved_percent = round((delta_tokens / stats["unsummarized_tokens"]) * 100)
            delta_text = f"; saves ~{delta_tokens:,} tokens ({saved_percent}%)"
        else:
            delta_text = ""
        return (
            "Current context: "
            f"summarized ~{stats['summarized_tokens']:,}{limit_text} tokens; "
            f"unsummarized ~{stats['unsummarized_tokens']:,}{limit_text} tokens"
            f"{delta_text}. "
            f"Message payload: {stats['summarized_chars']:,} summarized chars vs "
            f"{stats['unsummarized_chars']:,} unsummarized chars."
        )

    @classmethod
    def _summary_context_size(
        cls,
        snapshot: "ConversationSnapshot",
        summary,
        *,
        summary_text_override: str | None = None,
    ) -> dict[str, int]:
        instruction_tokens = int(getattr(snapshot.token_usage, "estimated_instruction_tokens", 0) or 0)
        messages = list(getattr(snapshot, "messages", []) or [])
        visible_messages = [message for message in messages if cls._message_counts_for_summary(message)]
        through_message_id = int(getattr(summary, "through_message_id", 0) or 0) if summary is not None else 0

        unsummarized_parts = [cls._message_context_text(message) for message in visible_messages]
        summarized_parts = []
        if summary_text_override is not None:
            summary_text = summary_text_override.strip()
        else:
            generated_summary = (
                str(getattr(summary, "summary_markdown", "") or "").strip() if summary is not None else ""
            )
            manual_append = (
                str(getattr(summary, "manual_append_markdown", "") or "").strip() if summary is not None else ""
            )
            summary_text = cls._effective_summary_text(generated_summary, manual_append)
        if summary_text and through_message_id > 0:
            summarized_parts.append(f"[Conversation summary through message {through_message_id}]\n{summary_text}")
        summarized_parts.extend(
            cls._message_context_text(message)
            for message in visible_messages
            if int(getattr(message, "id", 0) or 0) > through_message_id
        )

        unsummarized_chars = cls._joined_context_chars(unsummarized_parts)
        summarized_chars = cls._joined_context_chars(summarized_parts)
        return {
            "summarized_tokens": instruction_tokens + cls._estimate_tokens_from_chars(summarized_chars),
            "unsummarized_tokens": instruction_tokens + cls._estimate_tokens_from_chars(unsummarized_chars),
            "summarized_chars": summarized_chars,
            "unsummarized_chars": unsummarized_chars,
        }

    @staticmethod
    def _joined_context_chars(parts: list[str]) -> int:
        return len("\n\n".join(part.strip() for part in parts if part.strip()))

    @classmethod
    def _message_context_text(cls, message) -> str:
        content = str(getattr(message, "content_markdown", "") or "").strip()
        if not content:
            return ""
        participant_kind, participant_name = cls._message_participant_identity(message)
        if participant_kind == "human":
            return f"[Human participant: {participant_name or 'User'}]\n{content}"
        if participant_kind == "agent":
            return f"[Agent participant: {participant_name or 'Assistant'}]\n{content}"
        return content

    @staticmethod
    def _message_participant_identity(message) -> tuple[str, str]:
        structured = getattr(message, "content_structured_json", None)
        if not isinstance(structured, dict):
            structured = {}
        participant_kind = str(structured.get("participant_kind") or "").strip().lower()
        participant_name = str(structured.get("participant_name") or "").strip()
        if not participant_kind and str(getattr(message, "role", "") or "").strip() == "assistant":
            participant_kind = "agent"
            participant_name = str(getattr(message, "agent_name_snapshot", "") or "").strip()
        return participant_kind, participant_name

    @staticmethod
    def _estimate_tokens_from_chars(char_count: int) -> int:
        if char_count <= 0:
            return 0
        return max(1, (char_count + 3) // 4)

    def _update_summary_button(self, snapshot: "ConversationSnapshot | None") -> None:
        summary = getattr(snapshot, "summary", None) if snapshot is not None else None
        has_summary = summary is not None and bool(
            self._effective_summary_text(
                str(getattr(summary, "summary_markdown", "") or ""),
                str(getattr(summary, "manual_append_markdown", "") or ""),
            ).strip()
        )
        summarized_count, total_count = self._summary_coverage(snapshot, summary)
        self._summary_button.setText(f"{summarized_count}/{total_count}")
        self._summary_button.setStyleSheet(self._summary_button_style(has_summary))
        self._summary_button.setEnabled(True)
        if self._summary_running:
            tooltip = (
                "Generating a hidden chat summary with the configured summary agent. "
                f"Current saved coverage: {summarized_count}/{total_count} model-visible messages. "
                "Right-click to view or append to the saved output."
            )
        elif has_summary:
            through_message_id = int(getattr(summary, "through_message_id", 0) or 0)
            tooltip = (
                f"Hidden chat summary covers {summarized_count}/{total_count} model-visible messages "
                f"through message {through_message_id}. Click to refresh it; right-click to view or append to it."
            )
        else:
            tooltip = (
                "Generate and store a hidden chat summary with the configured summary agent. "
                f"No saved coverage yet: {summarized_count}/{total_count} model-visible messages."
            )
        self._summary_button.setToolTip(tooltip)
        self._summary_button.setAccessibleName(tooltip)

    @classmethod
    def _summary_coverage(cls, snapshot: "ConversationSnapshot | None", summary) -> tuple[int, int]:
        if snapshot is None:
            return 0, 0
        messages = list(getattr(snapshot, "messages", []) or [])
        visible_messages = [message for message in messages if cls._message_counts_for_summary(message)]
        total_count = len(visible_messages)
        if summary is None:
            return 0, total_count
        through_message_id = int(getattr(summary, "through_message_id", 0) or 0)
        summarized_count = sum(
            1 for message in visible_messages if int(getattr(message, "id", 0) or 0) <= through_message_id
        )
        return summarized_count, total_count

    @staticmethod
    def _message_counts_for_summary(message) -> bool:
        role = str(getattr(message, "role", "") or "").strip()
        if role in {"system", "tool"}:
            return False
        if str(getattr(message, "status", "") or "").strip() == "error":
            return False
        return bool(str(getattr(message, "content_markdown", "") or "").strip())

    def _should_display_message(self, message, *, visible_tool_message_ids: set[int] | None = None) -> bool:
        if str(getattr(message, "role", "") or "").strip() != "tool":
            return True
        if not self._show_tool_messages:
            return False
        visible_ids = visible_tool_message_ids or set()
        return int(getattr(message, "id", 0) or 0) in visible_ids

    def _create_icon_button(
        self,
        *,
        tooltip: str,
        text: str = "",
        fallback_text: str = "",
        icon=None,
    ) -> QToolButton:
        button = QToolButton(self)
        button.setToolTip(tooltip)
        button.setAccessibleName(tooltip)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setStyleSheet(self._icon_button_style())
        button.setFixedSize(28, self._HEADER_BUTTON_HEIGHT)
        if icon is not None and not icon.isNull():
            button.setIcon(icon)
            button.setIconSize(QSize(14, 14))
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        else:
            button.setText(text or fallback_text)
            button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        return button

    @staticmethod
    def _badge_style(accent: str) -> str:
        return (
            "padding: 1px 8px; min-height: 18px; border-radius: 999px; font-size: 11px; "
            f"background: {accent}22; border: 1px solid {accent}55; color: {accent};"
        )

    @staticmethod
    def _toolbar_button_style() -> str:
        return (
            "QPushButton {"
            "padding: 1px 8px;"
            "min-height: 18px;"
            "border-radius: 999px;"
            "font-size: 11px;"
            "}"
        )

    @staticmethod
    def _summary_button_style(has_summary: bool) -> str:
        background = "#dcfce7" if has_summary else "#ffffff"
        border = "#86efac" if has_summary else "#d1d5db"
        color = "#166534" if has_summary else "#374151"
        return (
            "QPushButton {"
            "padding: 1px 10px;"
            "min-height: 18px;"
            "border-radius: 999px;"
            "font-size: 11px;"
            f"background: {background};"
            f"border: 1px solid {border};"
            f"color: {color};"
            "}"
            "QPushButton:disabled {"
            "background: #f3f4f6;"
            "border: 1px solid #e5e7eb;"
            "color: #9ca3af;"
            "}"
        )

    @staticmethod
    def _icon_button_style() -> str:
        return (
            "QToolButton {"
            "padding: 0px;"
            "border-radius: 999px;"
            "font-size: 12px;"
            "min-width: 24px;"
            "max-width: 28px;"
            "}"
            "QToolButton:checked { background: rgba(90, 141, 255, 0.18); border: 1px solid rgba(90, 141, 255, 0.42); }"
        )

    @staticmethod
    def _status_style(phase: str | None = None) -> str:
        normalized = str(phase or "idle").strip().lower() or "idle"
        background = "transparent"
        border = "palette(mid)"
        color = "palette(text)"
        if normalized in {"starting", "thinking"}:
            background = "#dbeafe"
            border = "#93c5fd"
            color = "#1d4ed8"
        elif normalized == "searching_web":
            background = "#fef3c7"
            border = "#fbbf24"
            color = "#92400e"
        elif normalized == "running_tools":
            background = "#dcfce7"
            border = "#86efac"
            color = "#166534"
        elif normalized == "consulting_agent":
            background = "#ede9fe"
            border = "#c4b5fd"
            color = "#6d28d9"
        elif normalized == "streaming":
            background = "#e0f2fe"
            border = "#7dd3fc"
            color = "#0f766e"
        elif normalized == "finalizing":
            background = "#fef3c7"
            border = "#fcd34d"
            color = "#92400e"
        elif normalized in {"stopping", "stopped"}:
            background = "#f3f4f6"
            border = "#d1d5db"
            color = "#4b5563"
        elif normalized == "error":
            background = "#fee2e2"
            border = "#fca5a5"
            color = "#b91c1c"
        return (
            "padding: 1px 8px; min-height: 18px; font-size: 11px; "
            f"background: {background}; border: 1px solid {border}; color: {color}; "
            "border-radius: 999px;"
        )

    def _status_label_width(self) -> int:
        metrics = QFontMetrics(self._status_label.font())
        samples = [
            "Idle",
            "Stopping",
            "Thinking (99:59)",
            "Searching Web (99:59)...",
            "Using Tools (99:59)...",
            "Consulting Agent (99:59)...",
            "Finalizing (99:59 · thought 99:59 · response 99:59)...",
            "Streaming (99:59 · thought 99:59 · response 99:59)",
        ]
        widest = max(metrics.horizontalAdvance(sample) for sample in samples)
        return max(80, int((widest + 20) * 0.7))

    def _update_window_title(self) -> None:
        metric = self._api_metrics_snapshot.title_text.strip()
        self.setWindowTitle(self._conversation_title if not metric else f"{self._conversation_title} · {metric}")

    def _schedule_geometry_save(self) -> None:
        if not self.isVisible():
            return
        self._geometry_save_timer.start()

    def _save_window_geometry(self) -> None:
        self._services.window_state_service.save_chat_window(self._conversation_id, self)

    def _on_backend_event(self, event_name: str, data: object) -> None:
        if event_name == "settings.changed":
            self.refresh_from_database(force_full=False)
            return
        if not isinstance(data, dict):
            return
        conversation_id = int(data.get("conversation_id") or 0) if data.get("conversation_id") is not None else None
        if conversation_id != self._conversation_id and event_name not in {
            "workspace.changed",
            "workspace.visibility_changed",
            "conversation.changed",
        }:
            return

        if event_name == "chat.delta":
            if self._is_finished_stream_event(data):
                return
            self._handle_remote_message_update(data, status_text="Streaming", phase="streaming")
            return
        if event_name == "chat.started":
            self._handle_chat_started(data)
            return
        if event_name == "chat.progress":
            if self._is_finished_stream_event(data):
                return
            self._handle_chat_progress(data)
            return
        if event_name == "chat.completed":
            self._remember_finished_stream(data)
            self._handle_remote_message_update(data, status_text="Idle", finished=True, phase="idle")
            self._services.api_metrics_service.refresh_now()
            return
        if event_name == "chat.failed":
            self._remember_finished_stream(data)
            self._handle_remote_message_update(data, status_text="Error", finished=True, phase="error")
            self._services.api_metrics_service.refresh_now()
            return
        if event_name == "chat.cancelled":
            self._remember_finished_stream(data)
            self._handle_remote_message_update(data, status_text="Stopped", finished=True, phase="stopped")
            self._services.api_metrics_service.refresh_now()
            return
        if event_name == "workspace.visibility_changed":
            self.refresh_from_database(force_full=False)
            return
        if event_name == "workspace.changed":
            reason = str(data.get("reason") or "")
            if reason in {"agent_created", "agent_updated"} and self._agents_pane.isVisible():
                self._refresh_global_agents()
            if reason in {"executor_registered", "executor_unregistered"}:
                if self._executor_event_affects_current_conversation(data):
                    self.refresh_from_database(force_full=False)
                return
            if reason in {"agent_created", "agent_updated"}:
                self.refresh_from_database(force_full=False)
                return
            if conversation_id == self._conversation_id and reason in {
                "conversation_updated",
                "chat_prepared",
                "chat_completed",
                "chat_failed",
                "chat_cancelled",
            }:
                self.refresh_from_database(force_full=False)
                if reason == "chat_prepared" and conversation_id == self._conversation_id and self._active_stream_id is None:
                    self._set_stream_phase("thinking")
            return
        if event_name == "conversation.changed" and conversation_id == self._conversation_id:
            reason = str(data.get("reason") or "")
            if reason == "summary_started":
                self._summary_job_id = str(data.get("summary_job_id") or "") or self._summary_job_id
                self._summary_running = True
                self._set_status("Summarizing")
            elif reason == "summary_updated":
                self._summary_running = False
                self._summary_job_id = None
                self._set_status("Summary saved")
            elif reason == "summary_failed":
                self._summary_running = False
                self._summary_job_id = None
                self._set_status("Summary failed")
            self.refresh_from_database(force_full=False)

    def _executor_event_affects_current_conversation(self, data: dict[str, object]) -> bool:
        scope = str(data.get("scope") or "").strip().lower()
        if not scope:
            affected_conversation_ids = {
                int(value)
                for value in list(data.get("conversation_ids") or [])
                if value is not None
            }
            return not affected_conversation_ids or self._conversation_id in affected_conversation_ids
        if scope == "global":
            return True
        target_node_id = int(data.get("target_node_id") or 0) if data.get("target_node_id") is not None else None
        if target_node_id is None:
            return True
        snapshot = self._latest_snapshot
        if snapshot is None:
            return True
        if scope == "conversation":
            return snapshot.tree_node.id == target_node_id
        if scope in {"category", "project"}:
            return any(node.id == target_node_id for node in snapshot.path)
        return True

    def _handle_chat_started(self, data: dict[str, object]) -> None:
        stream_id = str(data.get("stream_id") or "")
        if stream_id:
            self._forget_finished_stream(stream_id)
            self._active_stream_id = stream_id
        self._update_composer_actions()
        self._set_stream_phase(
            str(data.get("phase") or "thinking"),
            elapsed_seconds=0.0,
            thinking_seconds=0.0,
            response_seconds=0.0,
        )

    def _handle_chat_progress(self, data: dict[str, object]) -> None:
        stream_id = str(data.get("stream_id") or "")
        if self._active_stream_id is None and stream_id:
            self._active_stream_id = stream_id
        phase = str(data.get("phase") or "").strip().lower() or "thinking"
        elapsed_seconds = _coerce_float(data.get("elapsed_seconds"))
        idle_seconds = _coerce_float(data.get("idle_seconds"))
        thinking_seconds = _coerce_float(data.get("thinking_seconds"))
        response_seconds = _coerce_float(data.get("response_seconds"))
        self._update_composer_actions()
        self._set_stream_phase(
            phase,
            elapsed_seconds=elapsed_seconds,
            idle_seconds=idle_seconds,
            thinking_seconds=thinking_seconds,
            response_seconds=response_seconds,
        )

    def _is_finished_stream_event(self, data: dict[str, object]) -> bool:
        stream_id = str(data.get("stream_id") or "")
        return bool(stream_id and stream_id in self._finished_stream_ids)

    def _remember_finished_stream(self, data: dict[str, object]) -> None:
        stream_id = str(data.get("stream_id") or "")
        if not stream_id:
            return
        if stream_id in self._finished_stream_ids:
            return
        self._finished_stream_ids.add(stream_id)
        self._finished_stream_id_order.append(stream_id)
        while len(self._finished_stream_id_order) > 64:
            old_stream_id = self._finished_stream_id_order.pop(0)
            self._finished_stream_ids.discard(old_stream_id)

    def _forget_finished_stream(self, stream_id: str) -> None:
        self._finished_stream_ids.discard(stream_id)
        if stream_id in self._finished_stream_id_order:
            self._finished_stream_id_order.remove(stream_id)

    def _handle_remote_message_update(
        self,
        data: dict[str, object],
        *,
        status_text: str,
        finished: bool = False,
        phase: str | None = None,
    ) -> None:
        message_data = data.get("message")
        stream_id = str(data.get("stream_id") or "")
        if isinstance(message_data, dict):
            message = message_from_dict(message_data)
            self._queue_message_payload(self._services.conversation_service.build_message_payload(message))
        if phase is not None:
            self._stream_phase = phase
        self._set_status(status_text)
        if finished:
            if stream_id and stream_id == self._active_stream_id:
                self._active_stream_id = None
            self._stream_phase = None
            self._update_composer_actions()
            self.refresh_from_database(force_full=False)
            return
        if stream_id and self._active_stream_id is None:
            self._active_stream_id = stream_id
            self._update_composer_actions()

    def _sync_stream_state_from_snapshot(self, snapshot) -> None:
        streaming_messages = [message for message in snapshot.messages if message.status == "streaming"]
        if streaming_messages:
            if self._stream_phase is None:
                self._set_stream_phase("thinking")
            else:
                self._set_stream_phase(self._stream_phase)
            self._update_composer_actions()
            return

        if self._active_stream_id is None:
            return

        self._active_stream_id = None
        self._stream_phase = None
        self._update_composer_actions()

        latest_message = snapshot.messages[-1] if snapshot.messages else None
        if latest_message is None:
            self._stream_phase = "idle"
            self._set_status("Idle")
            return

        structured = latest_message.content_structured_json or {}
        if latest_message.status == "error":
            self._stream_phase = "error"
            self._set_status("Error")
        elif structured.get("stopped"):
            self._stream_phase = "stopped"
            self._set_status("Stopped")
        else:
            self._stream_phase = "idle"
            self._set_status("Idle")

    def _active_agent_id_for_request(self, *, load_if_missing: bool = True) -> int | None:
        snapshot = self._latest_snapshot
        if snapshot is None and load_if_missing:
            snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return None
        active_agent_id = snapshot.effective_config.active_agent_id
        if active_agent_id is not None:
            return active_agent_id
        if snapshot.agent_instances:
            return snapshot.agent_instances[0].agent_id
        return None

    def _should_default_submit_to_request(self) -> bool:
        if self._active_stream_id is not None:
            return False
        snapshot = self._latest_snapshot
        if snapshot is None:
            snapshot = self._require_snapshot_for_agents()
        if snapshot is None:
            return False
        return not self._services.conversation_service.has_other_human_participants(
            snapshot.messages,
            current_user_id=self._services.settings_service.get_authenticated_user_id(),
            current_user_display_name=self._services.settings_service.get_user_display_name(),
        )

    def _update_composer_actions(self) -> None:
        has_text = bool(self._composer.toPlainText().strip())
        can_request_without_text = (
            self._active_agent_id_for_request(load_if_missing=False) is not None
            if self._active_stream_id is None
            else False
        )
        self._send_button.setEnabled(has_text)
        self._request_button.setEnabled(self._active_stream_id is None and (has_text or can_request_without_text))
        self._stop_button.setEnabled(self._active_stream_id is not None)
        self._update_summary_button(self._latest_snapshot)


def _coerce_float(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _format_stream_status(
    phase: str,
    *,
    elapsed_seconds: float | None,
    idle_seconds: float | None,
    thinking_seconds: float | None,
    response_seconds: float | None,
) -> str:
    normalized = phase.strip().lower()
    if normalized == "starting":
        base = "Starting"
    elif normalized == "idle":
        base = "Idle"
    elif normalized == "thinking":
        base = "Thinking"
    elif normalized == "searching_web":
        base = "Searching Web"
    elif normalized == "running_tools":
        base = "Using Tools"
    elif normalized == "consulting_agent":
        base = "Consulting Agent"
    elif normalized == "streaming":
        base = "Streaming"
    elif normalized == "finalizing":
        base = "Finalizing"
    elif normalized == "stopping":
        base = "Stopping"
    else:
        base = normalized.replace("_", " ").title() or "Streaming"

    detail_parts: list[str] = []
    elapsed_label = _format_duration_label(elapsed_seconds)
    if elapsed_label:
        detail_parts.append(elapsed_label)
    thought_label = _format_duration_label(thinking_seconds)
    response_label = _format_duration_label(response_seconds)
    if normalized in {"streaming", "finalizing"}:
        if thought_label:
            detail_parts.append(f"thought {thought_label}")
        if response_label:
            detail_parts.append(f"response {response_label}")
    if detail_parts:
        base = f"{base} ({' · '.join(detail_parts)})"
    if idle_seconds is not None and idle_seconds >= 6.0 and normalized in {"thinking", "searching_web", "finalizing"}:
        base = f"{base}..."
    return base


def _format_duration_label(value: float | None) -> str:
    if value is None or value < 1.0:
        return ""
    seconds = int(round(value))
    minutes, remaining_seconds = divmod(seconds, 60)
    if minutes:
        return f"({minutes}:{remaining_seconds:02d})"
    return f"({remaining_seconds}s)"
