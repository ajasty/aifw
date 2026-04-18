from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtGui import QIntValidator
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from backend.models.agent import Agent

if TYPE_CHECKING:
    from backend.models.agent_instance import AgentInstance
    from backend.models.tool_request import ExecutorRegistration


class ConversationAgentsPane(QWidget):
    add_agent_requested = pyqtSignal(int)
    remove_agent_requested = pyqtSignal(int)
    activate_agent_requested = pyqtSignal(int)
    respond_as_agent_requested = pyqtSignal(int)
    summarize_agent_requested = pyqtSignal(int)
    summary_settings_changed = pyqtSignal(bool, int, object)
    disable_executor_requested = pyqtSignal(str)
    enable_executor_requested = pyqtSignal(str)

    _THRESHOLD_OPTIONS = (16384, 32768, 65536, 131072, 262144, 524288)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._busy = False
        self._loading_state = False
        self._selected_kind: str | None = None
        self._selected_agent_id: int | None = None
        self._selected_executor_client_id: str | None = None

        self.setObjectName("conversation_agents_pane")
        self.setMinimumWidth(260)
        self.setMaximumWidth(320)

        self._title_label = QLabel("Participants")
        self._title_label.setStyleSheet("font-size: 15px; font-weight: 700;")

        self._subtitle_label = QLabel("Double-click an agent participant to make it active.")
        self._subtitle_label.setWordWrap(True)
        self._subtitle_label.setStyleSheet("color: palette(mid);")

        self._auto_compress_checkbox = QCheckBox("Auto-compress")
        self._auto_compress_checkbox.setToolTip("Automatically refresh the hidden conversation summary when the unsummarized tail grows past the selected character count.")
        self._auto_compress_checkbox.toggled.connect(self._emit_summary_settings_changed)

        self._threshold_combo = QComboBox()
        self._threshold_combo.setToolTip("Unsummarized character threshold before auto-compress runs.")
        self._threshold_combo.setEditable(True)
        self._threshold_combo.setInsertPolicy(QComboBox.InsertPolicy.NoInsert)
        self._threshold_combo.setValidator(QIntValidator(1, 1_000_000_000, self._threshold_combo))
        self._threshold_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._threshold_combo.currentIndexChanged.connect(self._emit_summary_settings_changed)
        self._threshold_combo.lineEdit().editingFinished.connect(self._emit_summary_settings_changed)

        auto_row = QHBoxLayout()
        auto_row.setContentsMargins(0, 0, 0, 0)
        auto_row.setSpacing(8)
        auto_row.addWidget(self._auto_compress_checkbox)
        auto_row.addWidget(self._threshold_combo, 1)

        self._summary_agent_label = QLabel("Summary agent")
        self._summary_agent_label.setStyleSheet("font-size: 11px; color: palette(mid);")
        self._summary_agent_combo = QComboBox()
        self._summary_agent_combo.setToolTip("Agent used for conversation-level hidden summaries.")
        self._summary_agent_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self._summary_agent_combo.currentIndexChanged.connect(self._emit_summary_settings_changed)

        self._agent_list = QListWidget()
        self._agent_list.currentItemChanged.connect(self._on_selection_changed)
        self._agent_list.itemDoubleClicked.connect(self._activate_selected_agent)

        self._respond_button = QPushButton("Reply as Selected")
        self._respond_button.setToolTip("Trigger a manual reply from the selected agent using the current conversation state.")
        self._respond_button.clicked.connect(self._emit_respond_selected)

        self._summarize_button = QPushButton("Summarize Work")
        self._summarize_button.setToolTip("Ask the selected agent to summarize its own work in this conversation.")
        self._summarize_button.clicked.connect(self._emit_summarize_selected)

        self._remove_button = QPushButton("Remove Selected")
        self._remove_button.clicked.connect(self._emit_remove_selected)

        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(8)
        actions_row.addWidget(self._respond_button)
        actions_row.addWidget(self._summarize_button)
        actions_row.addWidget(self._remove_button)

        self._add_combo = QComboBox()
        self._add_combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)

        self._add_button = QPushButton("Add")
        self._add_button.clicked.connect(self._emit_add_selected)

        add_row = QHBoxLayout()
        add_row.setContentsMargins(0, 0, 0, 0)
        add_row.setSpacing(8)
        add_row.addWidget(self._add_combo, 1)
        add_row.addWidget(self._add_button)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        layout.addWidget(self._title_label)
        layout.addWidget(self._subtitle_label)
        layout.addLayout(auto_row)
        layout.addWidget(self._summary_agent_label)
        layout.addWidget(self._summary_agent_combo)
        layout.addWidget(self._agent_list, 1)
        layout.addLayout(actions_row)
        layout.addLayout(add_row)

        self._sync_controls()

    def set_state(
        self,
        *,
        user_display_name: str,
        executors: list["ExecutorRegistration"],
        current_agents: list[Agent],
        agent_instances: list["AgentInstance"],
        all_agents: list[Agent],
        active_agent_id: int | None,
        auto_compress_enabled: bool,
        auto_compress_threshold_chars: int,
        summary_agent_id: int | None,
        busy: bool,
    ) -> None:
        self._busy = busy
        self._loading_state = True
        self._capture_selection_state()

        agent_by_id = {agent.id: agent for agent in current_agents}
        with QSignalBlocker(self._agent_list):
            self._agent_list.clear()
            self._agent_list.addItem(self._build_user_item(user_display_name))
            for executor in executors:
                self._agent_list.addItem(self._build_executor_item(executor))
            for agent_instance in agent_instances:
                agent = agent_by_id.get(agent_instance.agent_id)
                if agent is None:
                    continue
                item = QListWidgetItem(self._participant_label(agent, is_active=agent.id == active_agent_id))
                item.setData(
                    Qt.ItemDataRole.UserRole,
                    {
                        "kind": "agent",
                        "agent_id": agent.id,
                    },
                )
                tooltip = agent.description or agent.name
                if agent.id == active_agent_id:
                    tooltip = f"Active participant\n\n{tooltip}"
                item.setToolTip(tooltip)
                self._agent_list.addItem(item)

        restored_selection = self._restore_selection()
        if not restored_selection and active_agent_id is not None:
            restored_selection = self._select_agent(active_agent_id)
        if not restored_selection and self._agent_list.count():
            self._agent_list.setCurrentRow(0)

        current_agent_ids = {agent_instance.agent_id for agent_instance in agent_instances}
        self._add_combo.clear()
        available_agents = [
            agent
            for agent in all_agents
            if not agent.archived and agent.id not in current_agent_ids
        ]
        for agent in available_agents:
            self._add_combo.addItem(agent.name, agent.id)
        if not available_agents:
            self._add_combo.addItem("No more agents available", None)

        self._set_summary_controls(
            all_agents=all_agents,
            auto_compress_enabled=auto_compress_enabled,
            auto_compress_threshold_chars=auto_compress_threshold_chars,
            summary_agent_id=summary_agent_id,
        )

        self._subtitle_label.setText(
            "Agent changes and manual replies are disabled while a response is in progress."
            if busy
            else (
                "Double-click an agent participant to make it active. "
                "When multiple agents are present, Reply as Selected triggers a manual turn."
                if len(agent_instances) > 1
                else "Double-click an agent participant to make it active."
            )
        )
        self._capture_selection_state()
        self._loading_state = False
        self._sync_controls()

    def selected_agent_id(self) -> int | None:
        item = self._agent_list.currentItem()
        if item is None:
            return None
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict) or value.get("kind") != "agent":
            return None
        agent_id = value.get("agent_id")
        return int(agent_id) if agent_id is not None else None

    def _emit_add_selected(self) -> None:
        agent_id = self._add_combo.currentData()
        if agent_id is None:
            return
        self.add_agent_requested.emit(int(agent_id))

    def _emit_remove_selected(self) -> None:
        agent_id = self.selected_agent_id()
        if agent_id is not None:
            self.remove_agent_requested.emit(agent_id)
            return
        item = self._agent_list.currentItem()
        if item is None:
            return
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict) or value.get("kind") != "executor":
            return
        executor_key = str(value.get("executor_key") or "").strip()
        if not executor_key:
            return
        if bool(value.get("enabled", True)):
            self.disable_executor_requested.emit(executor_key)
            return
        self.enable_executor_requested.emit(executor_key)

    def _emit_respond_selected(self) -> None:
        agent_id = self.selected_agent_id()
        if agent_id is None:
            return
        self.respond_as_agent_requested.emit(agent_id)

    def _emit_summarize_selected(self) -> None:
        agent_id = self.selected_agent_id()
        if agent_id is None:
            return
        self.summarize_agent_requested.emit(agent_id)

    def _emit_summary_settings_changed(self, *_args) -> None:
        if self._loading_state:
            return
        self.summary_settings_changed.emit(
            self._auto_compress_checkbox.isChecked(),
            self._threshold_value(),
            self._summary_agent_combo.currentData(),
        )

    def _activate_selected_agent(self, item: QListWidgetItem) -> None:
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict) or value.get("kind") != "agent":
            return
        agent_id = value.get("agent_id")
        if agent_id is None:
            return
        self.activate_agent_requested.emit(int(agent_id))

    def _select_agent(self, agent_id: int) -> bool:
        for row in range(self._agent_list.count()):
            item = self._agent_list.item(row)
            value = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(value, dict) or value.get("kind") != "agent":
                continue
            if int(value.get("agent_id")) == agent_id:
                self._agent_list.setCurrentRow(row)
                return True
        return False

    def _select_executor(self, client_id: str) -> bool:
        for row in range(self._agent_list.count()):
            item = self._agent_list.item(row)
            value = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(value, dict) or value.get("kind") != "executor":
                continue
            if str(value.get("client_id") or "") == client_id:
                self._agent_list.setCurrentRow(row)
                return True
        return False

    def _select_user(self) -> bool:
        for row in range(self._agent_list.count()):
            item = self._agent_list.item(row)
            value = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(value, dict) and value.get("kind") == "user":
                self._agent_list.setCurrentRow(row)
                return True
        return False

    def _on_selection_changed(self, *_args) -> None:
        self._capture_selection_state()
        self._sync_controls()

    def _capture_selection_state(self) -> None:
        item = self._agent_list.currentItem()
        if item is None:
            return
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict):
            return
        kind = str(value.get("kind") or "").strip().lower()
        if kind == "agent":
            agent_id = value.get("agent_id")
            self._selected_kind = "agent"
            self._selected_agent_id = int(agent_id) if agent_id is not None else None
            self._selected_executor_client_id = None
            return
        if kind == "executor":
            self._selected_kind = "executor"
            self._selected_agent_id = None
            self._selected_executor_client_id = str(value.get("client_id") or "").strip() or None
            return
        if kind == "user":
            self._selected_kind = "user"
            self._selected_agent_id = None
            self._selected_executor_client_id = None
            return
        self._selected_kind = None
        self._selected_agent_id = None
        self._selected_executor_client_id = None

    def _restore_selection(self) -> bool:
        if self._selected_kind == "agent" and self._selected_agent_id is not None:
            return self._select_agent(self._selected_agent_id)
        if self._selected_kind == "executor" and self._selected_executor_client_id:
            return self._select_executor(self._selected_executor_client_id)
        if self._selected_kind == "user":
            return self._select_user()
        return False

    def _sync_controls(self) -> None:
        selected_agent_id = self.selected_agent_id()
        can_respond = self._agent_count() > 1 and selected_agent_id is not None and not self._busy
        can_summarize = selected_agent_id is not None and not self._busy
        removable = self._agent_count() > 1 and selected_agent_id is not None and not self._busy
        button_text = "Remove Selected"
        item = self._agent_list.currentItem()
        if item is not None:
            value = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(value, dict) and value.get("kind") == "executor":
                removable = not self._busy and bool(str(value.get("executor_key") or "").strip())
                button_text = "Disable Selected" if bool(value.get("enabled", True)) else "Enable Selected"
                can_respond = False
                can_summarize = False
        addable = self._add_combo.currentData() is not None and not self._busy
        self._respond_button.setVisible(self._agent_count() > 1)
        self._respond_button.setEnabled(can_respond)
        self._summarize_button.setEnabled(can_summarize)
        self._remove_button.setText(button_text)
        self._remove_button.setEnabled(removable)
        self._add_combo.setEnabled(addable)
        self._add_button.setEnabled(addable)

    def _set_summary_controls(
        self,
        *,
        all_agents: list[Agent],
        auto_compress_enabled: bool,
        auto_compress_threshold_chars: int,
        summary_agent_id: int | None,
    ) -> None:
        with (
            QSignalBlocker(self._auto_compress_checkbox),
            QSignalBlocker(self._threshold_combo),
            QSignalBlocker(self._summary_agent_combo),
        ):
            self._auto_compress_checkbox.setChecked(auto_compress_enabled)
            self._threshold_combo.clear()
            threshold = int(auto_compress_threshold_chars or 65536)
            options = list(self._THRESHOLD_OPTIONS)
            if threshold not in options:
                options.append(threshold)
                options.sort()
            for option in options:
                self._threshold_combo.addItem(str(option), option)
            threshold_index = self._threshold_combo.findData(threshold)
            self._threshold_combo.setCurrentIndex(max(0, threshold_index))

            self._summary_agent_combo.clear()
            self._summary_agent_combo.addItem("Default: summarizer", None)
            for agent in all_agents:
                if agent.archived:
                    continue
                self._summary_agent_combo.addItem(agent.name, agent.id)
            if summary_agent_id is not None and self._summary_agent_combo.findData(summary_agent_id) < 0:
                self._summary_agent_combo.addItem(f"Missing agent #{summary_agent_id}", summary_agent_id)
            agent_index = self._summary_agent_combo.findData(summary_agent_id)
            self._summary_agent_combo.setCurrentIndex(max(0, agent_index))

    def _threshold_value(self) -> int:
        text = self._threshold_combo.currentText().replace(",", "").replace("chars", "").strip()
        try:
            parsed = int(text)
        except ValueError:
            value = self._threshold_combo.currentData()
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                parsed = 65536
        return max(1, parsed)

    def _agent_count(self) -> int:
        count = 0
        for row in range(self._agent_list.count()):
            value = self._agent_list.item(row).data(Qt.ItemDataRole.UserRole)
            if isinstance(value, dict) and value.get("kind") == "agent":
                count += 1
        return count

    @staticmethod
    def _build_user_item(user_display_name: str) -> QListWidgetItem:
        label = user_display_name.strip() or "User"
        item = QListWidgetItem(f"User ({label})")
        item.setData(Qt.ItemDataRole.UserRole, {"kind": "user"})
        item.setToolTip("Human participant")
        return item

    @staticmethod
    def _build_executor_item(executor: "ExecutorRegistration") -> QListWidgetItem:
        label = executor.name.strip() or executor.client_id
        suffix = " [unsafe]" if executor.unsafe_full_access else ""
        status_suffix = ""
        if not executor.enabled_for_conversation:
            status_suffix = " [disabled]"
        item = QListWidgetItem(f"Executor ({label}){suffix}{status_suffix}")
        item.setData(
            Qt.ItemDataRole.UserRole,
            {
                "kind": "executor",
                "client_id": executor.client_id,
                "executor_key": executor.executor_key or executor.name or executor.client_id,
                "scope": executor.scope,
                "enabled": executor.enabled_for_conversation,
            },
        )
        tool_text = ", ".join(executor.supported_tools) if executor.supported_tools else "no tools advertised"
        roots_text = (
            ", ".join(executor.allowed_roots)
            if executor.allowed_roots
            else "unrestricted"
            if executor.unsafe_full_access
            else "none declared"
        )
        description_text = executor.description.strip() or "Connected executor"
        attached_text = executor.target_path_label.strip() or executor.scope
        item.setToolTip(
            f"{description_text}\n\nTools: {tool_text}\nRoots: {roots_text}\nScope: {executor.scope}\nAttached at: {attached_text}"
        )
        return item

    @staticmethod
    def _participant_label(agent: Agent, *, is_active: bool) -> str:
        extras: list[str] = []
        if is_active:
            extras.append("active")
        if agent.builtin_key:
            extras.append("built-in")
        if agent.archived:
            extras.append("archived")
        if not extras:
            return agent.name
        return f"{agent.name} [{', '.join(extras)}]"
