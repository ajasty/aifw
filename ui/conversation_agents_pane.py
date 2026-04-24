from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt6.QtWidgets import (
    QDoubleSpinBox,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

if TYPE_CHECKING:
    from backend.models.tool_request import ExecutorRegistration
    from lib.workspace_protocol.entities import AgentRegistration, AgentResponseRequest


class ConversationAgentsPane(QWidget):
    disable_executor_requested = pyqtSignal(str)
    enable_executor_requested = pyqtSignal(str)
    allow_speaking_requested = pyqtSignal(str)
    set_agent_speaking_permission_requested = pyqtSignal(int, bool, float)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._busy = False
        self._loading_state = False
        self._selected_kind: str | None = None
        self._selected_executor_client_id: str | None = None
        self._selected_agent_client_id: str | None = None
        self._can_manage_speaking = False

        self.setObjectName("conversation_agents_pane")
        self.setMinimumWidth(260)
        self.setMaximumWidth(320)

        self._title_label = QLabel("Participants")
        self._title_label.setStyleSheet("font-size: 15px; font-weight: 700;")

        self._subtitle_label = QLabel("Manage connected executors and connector bots for this conversation.")
        self._subtitle_label.setWordWrap(True)
        self._subtitle_label.setStyleSheet("color: palette(mid);")

        self._participant_list = QListWidget()
        self._participant_list.currentItemChanged.connect(self._on_selection_changed)

        self._executor_button = QPushButton("Disable Selected")
        self._executor_button.clicked.connect(self._emit_executor_toggle_selected)

        self._speaking_button = QPushButton("Allow Speaking")
        self._speaking_button.setToolTip("Allow the selected bot to speak in this conversation.")
        self._speaking_button.clicked.connect(self._emit_speaking_selected)

        actions_row = QHBoxLayout()
        actions_row.setContentsMargins(0, 0, 0, 0)
        actions_row.setSpacing(8)
        actions_row.addWidget(self._executor_button)
        actions_row.addWidget(self._speaking_button)

        self._squelch_label = QLabel("Squelch")
        self._squelch_label.setStyleSheet("font-size: 11px; color: palette(mid);")
        self._squelch_spin = QDoubleSpinBox()
        self._squelch_spin.setRange(0.0, 1.0)
        self._squelch_spin.setDecimals(2)
        self._squelch_spin.setSingleStep(0.05)
        self._squelch_spin.setToolTip("Threshold for unsolicited bot replies.")
        self._squelch_spin.editingFinished.connect(self._emit_squelch_changed)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(10)
        layout.addWidget(self._title_label)
        layout.addWidget(self._subtitle_label)
        layout.addWidget(self._participant_list, 1)
        layout.addLayout(actions_row)
        layout.addWidget(self._squelch_label)
        layout.addWidget(self._squelch_spin)

        self._sync_controls()

    def set_state(
        self,
        *,
        user_display_name: str,
        executors: list["ExecutorRegistration"],
        agent_registrations: list["AgentRegistration"],
        agent_response_requests: list["AgentResponseRequest"],
        can_manage_speaking: bool,
        busy: bool,
    ) -> None:
        self._busy = busy
        self._can_manage_speaking = can_manage_speaking
        self._loading_state = True
        self._capture_selection_state()

        pending_raise_hands = {
            request.target_user_id: request
            for request in agent_response_requests
            if request.request_kind == "raise_hand"
            and request.status == "pending"
            and request.target_user_id is not None
        }
        with QSignalBlocker(self._participant_list):
            self._participant_list.clear()
            self._participant_list.addItem(self._build_user_item(user_display_name))
            for executor in executors:
                self._participant_list.addItem(self._build_executor_item(executor))
            for registration in agent_registrations:
                self._participant_list.addItem(
                    self._build_agent_connector_item(
                        registration,
                        pending_request=pending_raise_hands.get(registration.user_id),
                    )
                )

        if not self._restore_selection() and self._participant_list.count():
            self._participant_list.setCurrentRow(0)

        self._subtitle_label.setText(
            "Connector moderation is disabled while a response is in progress."
            if busy
            else "Manage connected executors and connector bots for this conversation."
        )
        self._capture_selection_state()
        self._loading_state = False
        self._sync_controls()

    def _emit_executor_toggle_selected(self) -> None:
        item = self._participant_list.currentItem()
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

    def _emit_speaking_selected(self) -> None:
        item = self._participant_list.currentItem()
        if item is None:
            return
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict) or value.get("kind") != "agent_connector":
            return
        pending_request_id = str(value.get("pending_request_id") or "").strip()
        if pending_request_id:
            self.allow_speaking_requested.emit(pending_request_id)
            return
        user_id = value.get("user_id")
        if user_id is None:
            return
        self.set_agent_speaking_permission_requested.emit(
            int(user_id),
            not bool(value.get("can_speak", False)),
            self._squelch_value(),
        )

    def _emit_squelch_changed(self) -> None:
        if self._loading_state:
            return
        item = self._participant_list.currentItem()
        if item is None:
            return
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict) or value.get("kind") != "agent_connector":
            return
        if not bool(value.get("can_speak", False)):
            return
        user_id = value.get("user_id")
        if user_id is None:
            return
        self.set_agent_speaking_permission_requested.emit(int(user_id), True, self._squelch_value())

    def _select_executor(self, client_id: str) -> bool:
        for row in range(self._participant_list.count()):
            item = self._participant_list.item(row)
            value = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(value, dict) or value.get("kind") != "executor":
                continue
            if str(value.get("client_id") or "") == client_id:
                self._participant_list.setCurrentRow(row)
                return True
        return False

    def _select_agent_connector(self, client_id: str) -> bool:
        for row in range(self._participant_list.count()):
            item = self._participant_list.item(row)
            value = item.data(Qt.ItemDataRole.UserRole)
            if not isinstance(value, dict) or value.get("kind") != "agent_connector":
                continue
            if str(value.get("client_id") or "") == client_id:
                self._participant_list.setCurrentRow(row)
                return True
        return False

    def _select_user(self) -> bool:
        for row in range(self._participant_list.count()):
            item = self._participant_list.item(row)
            value = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(value, dict) and value.get("kind") == "user":
                self._participant_list.setCurrentRow(row)
                return True
        return False

    def _on_selection_changed(self, *_args) -> None:
        self._capture_selection_state()
        self._sync_controls()

    def _capture_selection_state(self) -> None:
        item = self._participant_list.currentItem()
        if item is None:
            self._selected_kind = None
            self._selected_executor_client_id = None
            self._selected_agent_client_id = None
            return
        value = item.data(Qt.ItemDataRole.UserRole)
        if not isinstance(value, dict):
            self._selected_kind = None
            self._selected_executor_client_id = None
            self._selected_agent_client_id = None
            return
        kind = str(value.get("kind") or "").strip().lower()
        if kind == "executor":
            self._selected_kind = "executor"
            self._selected_executor_client_id = str(value.get("client_id") or "").strip() or None
            self._selected_agent_client_id = None
            return
        if kind == "agent_connector":
            self._selected_kind = "agent_connector"
            self._selected_executor_client_id = None
            self._selected_agent_client_id = str(value.get("client_id") or "").strip() or None
            return
        if kind == "user":
            self._selected_kind = "user"
            self._selected_executor_client_id = None
            self._selected_agent_client_id = None
            return
        self._selected_kind = None
        self._selected_executor_client_id = None
        self._selected_agent_client_id = None

    def _restore_selection(self) -> bool:
        if self._selected_kind == "executor" and self._selected_executor_client_id:
            return self._select_executor(self._selected_executor_client_id)
        if self._selected_kind == "agent_connector" and self._selected_agent_client_id:
            return self._select_agent_connector(self._selected_agent_client_id)
        if self._selected_kind == "user":
            return self._select_user()
        return False

    def _sync_controls(self) -> None:
        executor_button_text = "Disable Selected"
        executor_button_enabled = False
        executor_button_visible = False
        speaking_text = "Allow Speaking"
        speaking_enabled = False
        speaking_visible = False
        squelch_visible = False
        squelch_enabled = False
        squelch_value = 0.5

        item = self._participant_list.currentItem()
        if item is not None:
            value = item.data(Qt.ItemDataRole.UserRole)
            if isinstance(value, dict) and value.get("kind") == "executor":
                executor_button_visible = True
                executor_button_enabled = not self._busy and bool(str(value.get("executor_key") or "").strip())
                executor_button_text = "Disable Selected" if bool(value.get("enabled", True)) else "Enable Selected"
            elif isinstance(value, dict) and value.get("kind") == "agent_connector":
                has_user_id = value.get("user_id") is not None
                speaking_visible = self._can_manage_speaking and has_user_id
                speaking_enabled = speaking_visible and not self._busy
                squelch_visible = self._can_manage_speaking and has_user_id
                squelch_enabled = speaking_enabled and not str(value.get("pending_request_id") or "").strip()
                squelch_value = self._coerce_squelch(value.get("squelch"))
                if str(value.get("pending_request_id") or "").strip():
                    speaking_text = "Allow Speaking"
                elif bool(value.get("can_speak", False)):
                    speaking_text = "Revoke Auto"
                else:
                    speaking_text = "Auto-Speak"

        self._executor_button.setText(executor_button_text)
        self._executor_button.setVisible(executor_button_visible)
        self._executor_button.setEnabled(executor_button_enabled)
        self._speaking_button.setText(speaking_text)
        self._speaking_button.setVisible(speaking_visible)
        self._speaking_button.setEnabled(speaking_enabled)
        with QSignalBlocker(self._squelch_spin):
            self._squelch_spin.setValue(squelch_value)
        self._squelch_label.setVisible(squelch_visible)
        self._squelch_spin.setVisible(squelch_visible)
        self._squelch_spin.setEnabled(squelch_enabled)

    def _squelch_value(self) -> float:
        return self._coerce_squelch(self._squelch_spin.value())

    @staticmethod
    def _coerce_squelch(value: object) -> float:
        try:
            parsed = float(value)
        except (TypeError, ValueError):
            parsed = 0.5
        if parsed != parsed:
            parsed = 0.5
        return max(0.0, min(1.0, parsed))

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
    def _build_agent_connector_item(
        registration: "AgentRegistration",
        *,
        pending_request: "AgentResponseRequest | None",
    ) -> QListWidgetItem:
        label = registration.display_name.strip() or registration.login_name or registration.client_id
        extras: list[str] = []
        if pending_request is not None:
            extras.append("raising hand")
        if registration.can_speak:
            extras.append("auto-speak")
        suffix = f" [{', '.join(extras)}]" if extras else ""
        item = QListWidgetItem(f"Bot ({label}){suffix}")
        item.setData(
            Qt.ItemDataRole.UserRole,
            {
                "kind": "agent_connector",
                "client_id": registration.client_id,
                "user_id": registration.user_id,
                "login_name": registration.login_name,
                "can_speak": registration.can_speak,
                "squelch": registration.squelch,
                "pending_request_id": pending_request.id if pending_request is not None else "",
            },
        )
        modes = ", ".join(registration.supported_response_modes) if registration.supported_response_modes else "text"
        pending_text = ""
        if pending_request is not None:
            reason = pending_request.reason.strip()
            pending_text = f"\nRaise hand: {reason or pending_request.id}"
        item.setToolTip(
            f"Connected role=agent account\nLogin: {registration.login_name or 'unknown'}\n"
            f"Modes: {modes}\nAuto-speak: {'yes' if registration.can_speak else 'no'}\n"
            f"Squelch: {ConversationAgentsPane._coerce_squelch(registration.squelch):.2f}{pending_text}"
        )
        return item
