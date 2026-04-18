from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QSignalBlocker, Qt
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDockWidget,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from ui.app.config import CATEGORY_INSTRUCTION_MODE_OPTIONS, REASONING_EFFORT_OPTIONS, RESPONSE_PROFILE_OPTIONS
from backend.models.agent import Agent
from backend.models.tool_request import ExecutorRegistration

if TYPE_CHECKING:
    from ui.app.bootstrap import AppServices


class AgentEditorDock(QDockWidget):
    def __init__(self, *, services: "AppServices", parent=None) -> None:
        super().__init__("Agent Editor", parent)
        self._services = services
        self._agents: list[Agent] = []
        self._selected_agent_id: int | None = None
        self._draft_mode = False

        self.setObjectName("agent_editor_dock")
        self.setAllowedAreas(
            Qt.DockWidgetArea.LeftDockWidgetArea | Qt.DockWidgetArea.RightDockWidgetArea,
        )
        self.setFeatures(
            QDockWidget.DockWidgetFeature.DockWidgetClosable
            | QDockWidget.DockWidgetFeature.DockWidgetMovable
            | QDockWidget.DockWidgetFeature.DockWidgetFloatable
        )

        self._new_button = QPushButton("New Agent")
        self._new_button.clicked.connect(self._start_new_agent)

        self._show_archived_checkbox = QCheckBox("Show archived")
        self._show_archived_checkbox.toggled.connect(self._on_show_archived_toggled)

        top_bar = QHBoxLayout()
        top_bar.setContentsMargins(0, 0, 0, 0)
        top_bar.setSpacing(8)
        top_bar.addWidget(self._new_button)
        top_bar.addStretch(1)
        top_bar.addWidget(self._show_archived_checkbox)

        self._agent_list = QListWidget()
        self._agent_list.currentItemChanged.connect(self._on_agent_selection_changed)

        self._global_executor_label = QLabel("Connected Global Executors")
        self._global_executor_label.setStyleSheet("font-weight: 600;")

        self._global_executor_list = QListWidget()
        self._global_executor_list.setSelectionMode(QListWidget.SelectionMode.NoSelection)
        self._global_executor_list.setMaximumHeight(120)

        list_panel = QWidget()
        list_layout = QVBoxLayout(list_panel)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(8)
        list_layout.addLayout(top_bar)
        list_layout.addWidget(self._agent_list, 1)
        list_layout.addWidget(self._global_executor_label)
        list_layout.addWidget(self._global_executor_list)

        self._name_edit = QLineEdit()

        self._description_edit = QPlainTextEdit()
        self._description_edit.setPlaceholderText("Optional summary of what this agent is for")
        self._description_edit.setMinimumHeight(70)

        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._refresh_models_button = QPushButton("Refresh")
        self._refresh_models_button.setToolTip("Reload available models from the backend")
        self._refresh_models_button.clicked.connect(self._refresh_available_models)

        model_row = QWidget()
        model_row_layout = QHBoxLayout(model_row)
        model_row_layout.setContentsMargins(0, 0, 0, 0)
        model_row_layout.setSpacing(8)
        model_row_layout.addWidget(self._model_combo, 1)
        model_row_layout.addWidget(self._refresh_models_button)

        self._response_profile_combo = QComboBox()
        self._response_profile_combo.addItem("")
        self._response_profile_combo.addItems(RESPONSE_PROFILE_OPTIONS)

        self._reasoning_effort_combo = QComboBox()
        self._reasoning_effort_combo.addItem("")
        self._reasoning_effort_combo.addItems(REASONING_EFFORT_OPTIONS)

        self._instruction_mode_combo = QComboBox()
        self._instruction_mode_combo.addItem("Append to base instructions", "append")
        self._instruction_mode_combo.addItem("Override base instructions", "override")

        self._instruction_edit = QPlainTextEdit()
        self._instruction_edit.setPlaceholderText("Optional agent instructions applied on top of the conversation base")
        self._instruction_edit.setMinimumHeight(150)

        self._temperature_edit = QLineEdit()
        self._temperature_edit.setPlaceholderText("Optional, e.g. 0.7")

        self._context_window_checkbox = QCheckBox("Override")
        self._context_window_checkbox.setToolTip(
            "When enabled for Ollama-backed models, sends options.num_ctx for this agent."
        )
        self._context_window_spin = QSpinBox()
        self._context_window_spin.setRange(256, 1_000_000)
        self._context_window_spin.setSingleStep(1024)
        self._context_window_spin.setValue(8192)
        self._context_window_spin.setSuffix(" tokens")
        self._context_window_spin.setEnabled(False)
        self._context_window_checkbox.toggled.connect(self._context_window_spin.setEnabled)

        context_window_row = QWidget()
        context_window_layout = QHBoxLayout(context_window_row)
        context_window_layout.setContentsMargins(0, 0, 0, 0)
        context_window_layout.setSpacing(8)
        context_window_layout.addWidget(self._context_window_checkbox)
        context_window_layout.addWidget(self._context_window_spin)
        context_window_layout.addStretch(1)

        self._status_label = QLabel("")
        self._status_label.setWordWrap(True)
        self._status_label.setStyleSheet("color: palette(mid);")

        hint_label = QLabel(
            "Agents are global definitions. Blank model, profile, thinking, and temperature values inherit the active "
            "conversation base config when this agent is used."
        )
        hint_label.setWordWrap(True)
        hint_label.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Name", self._name_edit)
        form.addRow("Description", self._description_edit)
        form.addRow("Model", model_row)
        form.addRow("Response Profile", self._response_profile_combo)
        form.addRow("Thinking Level", self._reasoning_effort_combo)
        form.addRow("Instruction Mode", self._instruction_mode_combo)
        form.addRow("Instructions", self._instruction_edit)
        form.addRow("Temperature", self._temperature_edit)
        form.addRow("Context Size", context_window_row)

        self._revert_button = QPushButton("Revert")
        self._revert_button.clicked.connect(self._revert_form)

        self._save_button = QPushButton("Save Agent")
        self._save_button.clicked.connect(self._save_agent)

        self._archive_button = QPushButton("Archive")
        self._archive_button.clicked.connect(self._toggle_archive)

        button_row = QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addWidget(self._revert_button)
        button_row.addStretch(1)
        button_row.addWidget(self._archive_button)
        button_row.addWidget(self._save_button)

        form_container = QWidget()
        form_layout = QVBoxLayout(form_container)
        form_layout.setContentsMargins(12, 12, 12, 12)
        form_layout.setSpacing(10)
        form_layout.addLayout(form)
        form_layout.addWidget(self._status_label)
        form_layout.addWidget(hint_label)
        form_layout.addLayout(button_row)
        form_layout.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(form_container)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(list_panel)
        splitter.addWidget(scroll)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([180, 500])

        container = QWidget()
        container_layout = QVBoxLayout(container)
        container_layout.setContentsMargins(8, 8, 8, 8)
        container_layout.setSpacing(8)
        container_layout.addWidget(splitter, 1)
        self.setWidget(container)

        self.visibilityChanged.connect(self._on_visibility_changed)
        self.refresh_agents()

    def refresh_agents(self, *, selected_agent_id: int | None = None, preserve_draft: bool = True) -> None:
        include_archived = self._show_archived_checkbox.isChecked()
        try:
            agents = self._services.agent_service.list_agents(include_archived=include_archived)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Load Agents", str(exc))
            return

        previous_selected_id = self._selected_agent_id
        self._agents = agents
        self._rebuild_agent_list(agents)
        self._refresh_global_executors()

        target_id = selected_agent_id if selected_agent_id is not None else previous_selected_id
        if target_id is not None and any(agent.id == target_id for agent in agents):
            self._select_agent_in_list(target_id)
            return
        if preserve_draft and self._draft_mode:
            self._clear_list_selection()
            self._load_draft_form()
            return
        if agents:
            self._select_agent_in_list(agents[0].id)
            return
        self._start_new_agent()

    def _on_visibility_changed(self, visible: bool) -> None:
        if visible:
            self.refresh_agents(preserve_draft=True)

    def _on_show_archived_toggled(self, _: bool) -> None:
        self.refresh_agents(preserve_draft=self._draft_mode)

    def _on_agent_selection_changed(self, current: QListWidgetItem | None, _: QListWidgetItem | None) -> None:
        if current is None:
            if not self._draft_mode:
                self._selected_agent_id = None
                self._load_draft_form()
            return
        agent_id = current.data(Qt.ItemDataRole.UserRole)
        agent = self._agent_by_id(int(agent_id)) if agent_id is not None else None
        if agent is None:
            return
        self._selected_agent_id = agent.id
        self._draft_mode = False
        self._load_agent_form(agent)

    def _rebuild_agent_list(self, agents: list[Agent]) -> None:
        blocker = QSignalBlocker(self._agent_list)
        self._agent_list.clear()
        for agent in agents:
            item = QListWidgetItem(self._agent_label(agent))
            item.setData(Qt.ItemDataRole.UserRole, agent.id)
            item.setToolTip(agent.description or agent.name)
            self._agent_list.addItem(item)
        del blocker

    def _refresh_global_executors(self) -> None:
        blocker = QSignalBlocker(self._global_executor_list)
        self._global_executor_list.clear()
        try:
            executors = self._services.workspace_service.list_global_executors()
        except Exception:
            executors = []
        if not executors:
            item = QListWidgetItem("No connected global executors")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self._global_executor_list.addItem(item)
            del blocker
            return
        for executor in executors:
            if not isinstance(executor, ExecutorRegistration):
                continue
            label = executor.name.strip() or (executor.executor_key or executor.client_id)
            item = QListWidgetItem(label)
            tool_text = ", ".join(executor.supported_tools) if executor.supported_tools else "no tools advertised"
            description = executor.description.strip() or "Connected global executor"
            item.setToolTip(f"{description}\n\nTools: {tool_text}")
            item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            self._global_executor_list.addItem(item)
        del blocker

    def _select_agent_in_list(self, agent_id: int) -> None:
        for row in range(self._agent_list.count()):
            item = self._agent_list.item(row)
            if int(item.data(Qt.ItemDataRole.UserRole)) == agent_id:
                self._agent_list.setCurrentRow(row)
                return
        self._clear_list_selection()

    def _clear_list_selection(self) -> None:
        blocker = QSignalBlocker(self._agent_list)
        self._agent_list.clearSelection()
        self._agent_list.setCurrentItem(None)
        del blocker

    def _start_new_agent(self) -> None:
        self._selected_agent_id = None
        self._draft_mode = True
        self._clear_list_selection()
        self._load_draft_form()
        self._name_edit.setFocus()

    def _load_draft_form(self) -> None:
        self._refresh_model_choices(current_text="")
        self._name_edit.setText("")
        self._description_edit.setPlainText("")
        self._response_profile_combo.setCurrentText("")
        self._reasoning_effort_combo.setCurrentText("")
        self._instruction_mode_combo.setCurrentIndex(0)
        self._instruction_edit.setPlainText("")
        self._temperature_edit.setText("")
        self._context_window_checkbox.setChecked(False)
        self._context_window_spin.setValue(8192)
        self._save_button.setText("Create Agent")
        self._revert_button.setText("Discard Draft")
        self._archive_button.setEnabled(False)
        self._archive_button.setText("Archive")
        self._status_label.setText(
            "Creating a new reusable agent. Leave fields blank if this agent should inherit the base conversation settings."
        )

    def _load_agent_form(self, agent: Agent) -> None:
        self._refresh_model_choices(current_text=agent.model or "")
        self._name_edit.setText(agent.name)
        self._description_edit.setPlainText(agent.description)
        self._response_profile_combo.setCurrentText(agent.response_profile or "")
        self._reasoning_effort_combo.setCurrentText(agent.reasoning_effort or "")
        instruction_mode = agent.instruction_mode if agent.instruction_mode in CATEGORY_INSTRUCTION_MODE_OPTIONS else "append"
        self._instruction_mode_combo.setCurrentIndex(0 if instruction_mode == "append" else 1)
        self._instruction_edit.setPlainText(agent.instruction_text)
        self._temperature_edit.setText("" if agent.temperature is None else f"{agent.temperature:g}")
        self._context_window_checkbox.setChecked(agent.context_window is not None)
        self._context_window_spin.setValue(agent.context_window or 8192)
        self._save_button.setText("Save Agent")
        self._revert_button.setText("Revert")
        self._archive_button.setEnabled(not bool(agent.builtin_key))
        self._archive_button.setText("Restore" if agent.archived else "Archive")
        self._status_label.setText(self._agent_status_text(agent))

    def _refresh_model_choices(self, *, current_text: str) -> None:
        blocker = QSignalBlocker(self._model_combo)
        self._model_combo.clear()
        self._model_combo.addItem("")
        for model in self._services.settings_service.get_recent_models():
            if self._model_combo.findText(model) == -1:
                self._model_combo.addItem(model)
        if current_text and self._model_combo.findText(current_text) == -1:
            self._model_combo.addItem(current_text)
        self._model_combo.setCurrentText(current_text)
        del blocker

    def _refresh_available_models(self) -> None:
        current_text = self._model_combo.currentText()
        try:
            self._services.settings_service.refresh_available_models()
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Refresh Models", str(exc))
            return
        self._refresh_model_choices(current_text=current_text)

    def _revert_form(self) -> None:
        if self._draft_mode:
            if self._agents:
                self._select_agent_in_list(self._agents[0].id)
            else:
                self._load_draft_form()
            return
        agent = self._agent_by_id(self._selected_agent_id)
        if agent is not None:
            self._load_agent_form(agent)

    def _save_agent(self) -> None:
        payload = self._form_payload()
        if not payload["name"]:
            QMessageBox.warning(self, "Agent Name Required", "Enter an agent name.")
            return

        try:
            if self._selected_agent_id is None:
                agent = self._services.agent_service.create_agent(**payload)
            else:
                current = self._agent_by_id(self._selected_agent_id)
                if current is None:
                    raise LookupError(f"Agent {self._selected_agent_id} was not found")
                agent = self._services.agent_service.update_agent(
                    self._selected_agent_id,
                    archived=current.archived,
                    **payload,
                )
        except ValueError:
            QMessageBox.warning(self, "Invalid Temperature", "Enter a valid temperature such as 0.7 or leave it blank.")
            return
        except Exception as exc:
            title = "Unable to Create Agent" if self._selected_agent_id is None else "Unable to Save Agent"
            QMessageBox.warning(self, title, str(exc))
            return

        if agent.model:
            self._services.settings_service.remember_model(agent.model)
        self.refresh_agents(selected_agent_id=agent.id, preserve_draft=False)

    def _toggle_archive(self) -> None:
        agent = self._agent_by_id(self._selected_agent_id)
        if agent is None:
            return
        if agent.builtin_key:
            QMessageBox.information(self, "Built-in Agent", "Built-in agents cannot be archived.")
            return

        archive = not agent.archived
        action = "archive" if archive else "restore"
        message = f"Do you want to {action} '{agent.name}'?"
        if QMessageBox.question(self, f"Confirm {action.title()}", message) != QMessageBox.StandardButton.Yes:
            return

        try:
            updated = self._services.agent_service.archive_agent(agent.id, archived=archive)
        except Exception as exc:
            QMessageBox.warning(self, "Unable to Update Agent", str(exc))
            return

        next_selected_id = updated.id if self._show_archived_checkbox.isChecked() or not updated.archived else None
        self.refresh_agents(selected_agent_id=next_selected_id, preserve_draft=False)

    def _form_payload(self) -> dict[str, object]:
        temperature_text = self._temperature_edit.text().strip()
        temperature = None if not temperature_text else float(temperature_text)
        return {
            "name": self._name_edit.text().strip(),
            "description": self._description_edit.toPlainText().strip(),
            "model": self._clean_optional_text(self._model_combo.currentText()),
            "response_profile": self._clean_optional_text(self._response_profile_combo.currentText(), lower=True),
            "reasoning_effort": self._clean_optional_text(self._reasoning_effort_combo.currentText(), lower=True),
            "instruction_text": self._instruction_edit.toPlainText().strip(),
            "instruction_mode": self._instruction_mode(),
            "temperature": temperature,
            "context_window": self._context_window_spin.value() if self._context_window_checkbox.isChecked() else None,
        }

    def _instruction_mode(self) -> str:
        value = str(self._instruction_mode_combo.currentData() or "append").strip().lower()
        return value if value in CATEGORY_INSTRUCTION_MODE_OPTIONS else "append"

    def _agent_by_id(self, agent_id: int | None) -> Agent | None:
        if agent_id is None:
            return None
        for agent in self._agents:
            if agent.id == agent_id:
                return agent
        return None

    @staticmethod
    def _clean_optional_text(value: str, *, lower: bool = False) -> str | None:
        normalized = value.strip().lower() if lower else value.strip()
        return normalized or None

    @staticmethod
    def _agent_label(agent: Agent) -> str:
        parts = [agent.name]
        if agent.builtin_key:
            parts.append("built-in")
        if agent.archived:
            parts.append("archived")
        if len(parts) == 1:
            return parts[0]
        return f"{parts[0]} [{', '.join(parts[1:])}]"

    @staticmethod
    def _agent_status_text(agent: Agent) -> str:
        if agent.builtin_key == "default":
            return (
                "Built-in default agent. It starts conversations and mirrors the inherited conversation behavior unless "
                "you add agent-specific overrides here."
            )
        if agent.builtin_key:
            return "Built-in agent. It can be edited, but it cannot be archived."
        if agent.archived:
            return "Archived agent. It stays available for existing history and can be restored from this panel."
        return "Reusable global agent definition. Add it to conversations when you want its overlay behavior."
