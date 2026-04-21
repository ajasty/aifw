from __future__ import annotations

from ui.app.config import REASONING_EFFORT_OPTIONS, RESPONSE_PROFILE_OPTIONS
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLineEdit,
    QLabel,
    QPlainTextEdit,
    QVBoxLayout,
)


class SettingsDialog(QDialog):
    def __init__(
        self,
        *,
        api_key: str,
        admin_api_key: str,
        login_name: str,
        user_display_name: str,
        user_role: str,
        can_manage_global_settings: bool,
        agent_instructions: str,
        model: str,
        default_response_profile: str | None,
        default_reasoning_effort: str | None,
        default_instruction_text: str,
        default_temperature: float | None,
        theme: str,
        restore_open_windows: bool,
        new_conversation_inherits_project_settings: bool,
        auto_generate_titles: bool,
        recent_models: list[str],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Workspace Defaults")
        self.resize(640, 680)

        self._api_key_edit = QLineEdit(api_key)
        self._api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._api_key_edit.setPlaceholderText("sk-...")

        self._admin_api_key_edit = QLineEdit(admin_api_key)
        self._admin_api_key_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._admin_api_key_edit.setPlaceholderText("Optional admin key for usage/cost metrics")

        account_label = user_display_name.strip() or login_name.strip() or "Guest"
        role_label = user_role.strip() or "user"
        self._account_label = QLabel(f"{account_label} ({role_label})")
        self._account_label.setToolTip(login_name.strip() or account_label)

        self._agent_instructions_edit = QPlainTextEdit(agent_instructions)
        self._agent_instructions_edit.setPlaceholderText("Optional workspace instructions prepended to agent responses in opted-in conversations")

        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.addItems(recent_models)
        if model not in recent_models:
            self._model_combo.addItem(model)
        self._model_combo.setCurrentText(model)

        self._response_profile_combo = QComboBox()
        self._response_profile_combo.addItem("")
        self._response_profile_combo.addItems(RESPONSE_PROFILE_OPTIONS)
        self._response_profile_combo.setCurrentText(default_response_profile or "")

        self._reasoning_effort_combo = QComboBox()
        self._reasoning_effort_combo.addItem("")
        self._reasoning_effort_combo.addItems(REASONING_EFFORT_OPTIONS)
        self._reasoning_effort_combo.setCurrentText(default_reasoning_effort or "")

        self._instruction_edit = QPlainTextEdit(default_instruction_text)
        self._instruction_edit.setPlaceholderText("Default instruction text for conversations without category or conversation overrides")

        self._temperature_edit = QLineEdit("" if default_temperature is None else f"{default_temperature:g}")
        self._temperature_edit.setPlaceholderText("Optional, e.g. 0.7")

        self._theme_combo = QComboBox()
        self._theme_combo.addItems(["dark", "light"])
        self._theme_combo.setCurrentText(theme if theme in {"dark", "light"} else "dark")

        self._restore_checkbox = QCheckBox("Restore previously open chat windows on launch")
        self._restore_checkbox.setChecked(restore_open_windows)

        self._inherit_checkbox = QCheckBox("New conversations inherit workspace and category defaults by default")
        self._inherit_checkbox.setChecked(new_conversation_inherits_project_settings)

        self._auto_title_checkbox = QCheckBox("Auto-generate conversation titles from the first user message")
        self._auto_title_checkbox.setChecked(auto_generate_titles)

        note = QLabel(
            "The API key can also come from the OPENAI_API_KEY environment variable. "
            "For the titlebar API usage metric, the app first tries the optional admin key here, "
            "then OPENAI_ADMIN_API_KEY, then your regular API key. OpenAI's org usage endpoints "
            "typically require an admin key. If those endpoints are unavailable, the titlebar falls "
            "back to local app activity instead. Leave category or conversation model/temperature fields "
            "blank when you want them to fall back here."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")

        if not can_manage_global_settings:
            note.setText(
                "You are signed in without admin privileges. Account identity is managed by the backend, "
                "and only admin accounts can change workspace-wide API keys and defaults here."
            )

        form = QFormLayout()
        form.addRow("Signed In As", self._account_label)
        form.addRow("OpenAI API Key", self._api_key_edit)
        form.addRow("Usage / Admin API Key", self._admin_api_key_edit)
        form.addRow("Agent Instructions", self._agent_instructions_edit)
        form.addRow("Default Model", self._model_combo)
        form.addRow("Response Profile", self._response_profile_combo)
        form.addRow("Thinking Level", self._reasoning_effort_combo)
        form.addRow("Default Instruction Text", self._instruction_edit)
        form.addRow("Default Temperature", self._temperature_edit)
        form.addRow("Theme", self._theme_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._restore_checkbox)
        layout.addWidget(self._inherit_checkbox)
        layout.addWidget(self._auto_title_checkbox)
        layout.addWidget(note)
        layout.addWidget(buttons)

        if not can_manage_global_settings:
            for widget in (
                self._api_key_edit,
                self._admin_api_key_edit,
                self._agent_instructions_edit,
                self._model_combo,
                self._response_profile_combo,
                self._reasoning_effort_combo,
                self._instruction_edit,
                self._temperature_edit,
                self._inherit_checkbox,
                self._auto_title_checkbox,
            ):
                widget.setEnabled(False)

    def api_key(self) -> str:
        return self._api_key_edit.text().strip()

    def admin_api_key(self) -> str:
        return self._admin_api_key_edit.text().strip()

    def agent_instructions(self) -> str:
        return self._agent_instructions_edit.toPlainText().strip()

    def model(self) -> str:
        return self._model_combo.currentText().strip()

    def default_response_profile(self) -> str | None:
        value = self._response_profile_combo.currentText().strip().lower()
        return value or None

    def default_reasoning_effort(self) -> str | None:
        value = self._reasoning_effort_combo.currentText().strip().lower()
        return value or None

    def default_instruction_text(self) -> str:
        return self._instruction_edit.toPlainText().strip()

    def default_temperature(self) -> float | None:
        text = self._temperature_edit.text().strip()
        if not text:
            return None
        return float(text)

    def theme(self) -> str:
        return self._theme_combo.currentText()

    def restore_open_windows(self) -> bool:
        return self._restore_checkbox.isChecked()

    def new_conversation_inherits_project_settings(self) -> bool:
        return self._inherit_checkbox.isChecked()

    def auto_generate_titles(self) -> bool:
        return self._auto_title_checkbox.isChecked()
