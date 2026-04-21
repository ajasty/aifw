from __future__ import annotations

import html

from ui.app.config import PROFILE_TO_REASONING_EFFORT, REASONING_EFFORT_OPTIONS, RESPONSE_PROFILE_OPTIONS
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QTextBrowser,
    QVBoxLayout,
)


class ConversationSettingsDialog(QDialog):
    def __init__(
        self,
        *,
        title: str,
        inherits_project_defaults: bool,
        model_override: str | None,
        response_profile_override: str | None,
        reasoning_effort_override: str | None,
        instruction_override: str | None,
        temperature_override: float | None,
        apply_global_agent_instructions: bool,
        inherited_model: str,
        inherited_response_profile: str | None,
        inherited_reasoning_effort: str | None,
        inherited_instruction_text: str,
        inherited_temperature: float | None,
        inherited_source_label: str,
        inherited_category_titles: tuple[str, ...] | list[str] = (),
        global_model: str,
        global_response_profile: str | None,
        global_reasoning_effort: str | None,
        global_instruction_text: str,
        global_agent_instructions: str,
        global_temperature: float | None,
        recent_models: list[str],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Conversation Settings")
        self.resize(620, 640)

        self._inherited_model = inherited_model
        self._inherited_response_profile = inherited_response_profile
        self._inherited_reasoning_effort = inherited_reasoning_effort
        self._inherited_instruction_text = inherited_instruction_text
        self._inherited_temperature = inherited_temperature
        self._inherited_source_label = inherited_source_label
        self._inherited_category_titles = tuple(inherited_category_titles)
        self._global_model = global_model
        self._global_response_profile = global_response_profile
        self._global_reasoning_effort = global_reasoning_effort
        self._global_instruction_text = global_instruction_text
        self._global_agent_instructions = global_agent_instructions
        self._global_temperature = global_temperature

        self._title_edit = QLineEdit(title)

        self._inherits_checkbox = QCheckBox("Inherit workspace/category defaults")
        self._inherits_checkbox.setChecked(inherits_project_defaults)
        self._inherits_checkbox.toggled.connect(self._populate_overrides_from_inherited)
        self._inherits_checkbox.toggled.connect(self._sync_override_state)
        self._inherits_checkbox.toggled.connect(self._refresh_preview)

        self._apply_global_agent_instructions_checkbox = QCheckBox("Apply workspace agent instructions in this conversation")
        self._apply_global_agent_instructions_checkbox.setChecked(apply_global_agent_instructions)
        self._apply_global_agent_instructions_checkbox.toggled.connect(self._refresh_preview)

        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.addItem("")
        for model in recent_models:
            if self._model_combo.findText(model) == -1:
                self._model_combo.addItem(model)
        if model_override and self._model_combo.findText(model_override) == -1:
            self._model_combo.addItem(model_override)
        self._model_combo.setCurrentText(model_override or "")
        self._model_combo.currentTextChanged.connect(self._refresh_preview)

        self._response_profile_combo = QComboBox()
        self._response_profile_combo.addItem("")
        self._response_profile_combo.addItems(RESPONSE_PROFILE_OPTIONS)
        self._response_profile_combo.setCurrentText(response_profile_override or "")
        self._response_profile_combo.currentTextChanged.connect(self._refresh_preview)

        self._reasoning_effort_combo = QComboBox()
        self._reasoning_effort_combo.addItem("")
        self._reasoning_effort_combo.addItems(REASONING_EFFORT_OPTIONS)
        self._reasoning_effort_combo.setCurrentText(reasoning_effort_override or "")
        self._reasoning_effort_combo.currentTextChanged.connect(self._refresh_preview)

        self._instruction_edit = QPlainTextEdit(instruction_override or "")
        self._instruction_edit.setPlaceholderText("Conversation-specific instructions used when inheritance is off")
        self._instruction_edit.textChanged.connect(self._refresh_preview)

        self._temperature_edit = QLineEdit("" if temperature_override is None else f"{temperature_override:g}")
        self._temperature_edit.setPlaceholderText("Optional, e.g. 0.7")
        self._temperature_edit.textChanged.connect(self._refresh_preview)

        self._effective_preview = QTextBrowser()
        self._effective_preview.setOpenExternalLinks(False)
        self._effective_preview.setMinimumHeight(160)

        note = QLabel("Override fields are inactive while the conversation is inheriting workspace and category defaults.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")
        executor_note = QLabel(
            "Executor tools such as file access or browser URL controls are added automatically when a matching client joins this conversation."
        )
        executor_note.setWordWrap(True)
        executor_note.setStyleSheet("color: palette(mid);")
        agent_note = QLabel(
            "When enabled, the workspace agent instructions from Settings are prepended before the resolved conversation and agent instructions."
        )
        agent_note.setWordWrap(True)
        agent_note.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Title", self._title_edit)
        form.addRow("", self._apply_global_agent_instructions_checkbox)
        form.addRow("Model Override", self._model_combo)
        form.addRow("Response Profile", self._response_profile_combo)
        form.addRow("Thinking Level", self._reasoning_effort_combo)
        form.addRow("Instruction Override", self._instruction_edit)
        form.addRow("Temperature Override", self._temperature_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(self._inherits_checkbox)
        layout.addLayout(form)
        layout.addWidget(QLabel("Effective Config Preview"))
        layout.addWidget(self._effective_preview)
        layout.addWidget(note)
        layout.addWidget(executor_note)
        layout.addWidget(agent_note)
        layout.addWidget(buttons)

        self._sync_override_state()
        self._refresh_preview()

    def title_value(self) -> str:
        return self._title_edit.text().strip()

    def inherits_project_defaults(self) -> bool:
        return self._inherits_checkbox.isChecked()

    def model_override(self) -> str | None:
        value = self._model_combo.currentText().strip()
        return value or None

    def response_profile_override(self) -> str | None:
        value = self._response_profile_combo.currentText().strip().lower()
        return value or None

    def reasoning_effort_override(self) -> str | None:
        value = self._reasoning_effort_combo.currentText().strip().lower()
        return value or None

    def instruction_override(self) -> str | None:
        value = self._instruction_edit.toPlainText().strip()
        return value or None

    def temperature_override(self) -> float | None:
        text = self._temperature_edit.text().strip()
        if not text:
            return None
        return float(text)

    def apply_global_agent_instructions(self) -> bool:
        return self._apply_global_agent_instructions_checkbox.isChecked()

    def _sync_override_state(self) -> None:
        enabled = not self._inherits_checkbox.isChecked()
        self._model_combo.setEnabled(enabled)
        self._response_profile_combo.setEnabled(enabled)
        self._reasoning_effort_combo.setEnabled(enabled)
        self._instruction_edit.setEnabled(enabled)
        self._temperature_edit.setEnabled(enabled)

    def _populate_overrides_from_inherited(self, inherits: bool) -> None:
        if inherits:
            return
        self._model_combo.setCurrentText(self._inherited_model or "")
        self._response_profile_combo.setCurrentText(self._inherited_response_profile or "")
        self._reasoning_effort_combo.setCurrentText(self._inherited_reasoning_effort or "")
        self._instruction_edit.setPlainText(self._inherited_instruction_text or "")
        self._temperature_edit.setText("" if self._inherited_temperature is None else f"{self._inherited_temperature:g}")

    def _refresh_preview(self) -> None:
        inherits = self._inherits_checkbox.isChecked()
        try:
            if inherits:
                model = self._inherited_model or self._global_model
                response_profile = self._inherited_response_profile or self._global_response_profile
                reasoning_effort = self._inherited_reasoning_effort or self._global_reasoning_effort
                instruction_text = self._inherited_instruction_text or self._global_instruction_text
                temperature = (
                    self._inherited_temperature
                    if self._inherited_temperature is not None
                    else self._global_temperature
                )
                source = self._inherited_source_label
            else:
                model = self.model_override() or self._global_model
                response_profile = self.response_profile_override() or self._global_response_profile
                reasoning_effort = self.reasoning_effort_override() or self._global_reasoning_effort
                instruction_text = self.instruction_override() or self._global_instruction_text
                temperature = self.temperature_override() if self._temperature_edit.text().strip() else self._global_temperature
                source = "Overrides"
            resolved_reasoning = reasoning_effort or PROFILE_TO_REASONING_EFFORT.get((response_profile or "").lower())
            if not self._model_supports_reasoning(model):
                resolved_reasoning = "Not supported by this model" if resolved_reasoning or response_profile else "Model default"
            if self.apply_global_agent_instructions() and self._global_agent_instructions.strip():
                instruction_text = (
                    f"{self._global_agent_instructions.strip()}\n\n{instruction_text.strip()}"
                    if instruction_text.strip()
                    else self._global_agent_instructions.strip()
                )
                source = f"{source} + workspace agent instructions"
            preview = self._preview_text(instruction_text)
            temperature_text = f"{temperature:g}" if temperature is not None else "Default"
            category_line = ""
            if inherits and self._inherited_category_titles:
                category_line = (
                    f"<p><strong>Category defaults:</strong> "
                    f"{html.escape(' / '.join(self._inherited_category_titles))}</p>"
                )
            self._effective_preview.setHtml(
                "<div style='font-family:sans-serif;'>"
                f"<p><strong>Source:</strong> {html.escape(source)}</p>"
                f"{category_line}"
                f"<p><strong>Model:</strong> {html.escape(model)}</p>"
                f"<p><strong>Response profile:</strong> {html.escape((response_profile or 'Default').title() if response_profile else 'Default')}</p>"
                f"<p><strong>Thinking level:</strong> {html.escape(resolved_reasoning or 'Model default')}</p>"
                f"<p><strong>Temperature:</strong> {html.escape(temperature_text)}</p>"
                f"<p><strong>Workspace agent instructions:</strong> {html.escape('Enabled' if self.apply_global_agent_instructions() else 'Disabled')}</p>"
                f"<p><strong>Instructions:</strong><br>{html.escape(preview)}</p>"
                "</div>"
            )
        except ValueError:
            self._effective_preview.setHtml(
                "<div style='font-family:sans-serif;'>"
                "<p><strong>Temperature:</strong> Enter a valid number such as 0.7 or leave it blank.</p>"
                "</div>"
            )

    @staticmethod
    def _preview_text(text: str, *, limit: int = 260) -> str:
        normalized = " ".join(text.strip().split())
        if not normalized:
            return "No instructions configured"
        if len(normalized) <= limit:
            return normalized
        return normalized[: limit - 3].rstrip() + "..."

    @staticmethod
    def _model_supports_reasoning(model: str) -> bool:
        normalized = model.strip().lower()
        return normalized.startswith("gpt-5") or normalized.startswith("o")
