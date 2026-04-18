from __future__ import annotations

from ui.app.config import REASONING_EFFORT_OPTIONS, RESPONSE_PROFILE_OPTIONS
from PyQt6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)


class ProjectDialog(QDialog):
    def __init__(
        self,
        *,
        title: str,
        name: str = "",
        description: str = "",
        default_model: str | None = None,
        default_response_profile: str | None = None,
        default_reasoning_effort: str | None = None,
        instruction_text: str = "",
        default_temperature: float | None = None,
        inherit_by_default: bool = True,
        archived: bool = False,
        show_archived: bool = False,
        recent_models: list[str] | None = None,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(560, 560)

        self._name_edit = QLineEdit(name)
        self._description_edit = QPlainTextEdit(description)
        self._description_edit.setPlaceholderText("Optional project description")

        self._model_combo = QComboBox()
        self._model_combo.setEditable(True)
        self._model_combo.addItem("")
        for model in recent_models or []:
            if self._model_combo.findText(model) == -1:
                self._model_combo.addItem(model)
        if default_model and self._model_combo.findText(default_model) == -1:
            self._model_combo.addItem(default_model)
        self._model_combo.setCurrentText(default_model or "")

        self._response_profile_combo = QComboBox()
        self._response_profile_combo.addItem("")
        self._response_profile_combo.addItems(RESPONSE_PROFILE_OPTIONS)
        self._response_profile_combo.setCurrentText(default_response_profile or "")

        self._reasoning_effort_combo = QComboBox()
        self._reasoning_effort_combo.addItem("")
        self._reasoning_effort_combo.addItems(REASONING_EFFORT_OPTIONS)
        self._reasoning_effort_combo.setCurrentText(default_reasoning_effort or "")

        self._instruction_edit = QPlainTextEdit(instruction_text)
        self._instruction_edit.setPlaceholderText("Project-level instructions applied to inheriting conversations")

        self._temperature_edit = QLineEdit("" if default_temperature is None else f"{default_temperature:g}")
        self._temperature_edit.setPlaceholderText("Optional, e.g. 0.7")

        self._inherit_checkbox = QCheckBox("New conversations inherit these project defaults")
        self._inherit_checkbox.setChecked(inherit_by_default)

        self._archived_checkbox = QCheckBox("Archive this project")
        self._archived_checkbox.setChecked(archived)
        self._archived_checkbox.setVisible(show_archived)

        model_note = QLabel("Leave the model or temperature blank to fall back to global defaults.")
        model_note.setWordWrap(True)
        model_note.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Project Name", self._name_edit)
        form.addRow("Description", self._description_edit)
        form.addRow("Default Model", self._model_combo)
        form.addRow("Response Profile", self._response_profile_combo)
        form.addRow("Thinking Level", self._reasoning_effort_combo)
        form.addRow("Instruction Text", self._instruction_edit)
        form.addRow("Default Temperature", self._temperature_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._inherit_checkbox)
        layout.addWidget(self._archived_checkbox)
        layout.addWidget(model_note)
        layout.addWidget(buttons)

    def name(self) -> str:
        return self._name_edit.text().strip()

    def description(self) -> str:
        return self._description_edit.toPlainText().strip()

    def default_model(self) -> str | None:
        value = self._model_combo.currentText().strip()
        return value or None

    def default_response_profile(self) -> str | None:
        value = self._response_profile_combo.currentText().strip().lower()
        return value or None

    def default_reasoning_effort(self) -> str | None:
        value = self._reasoning_effort_combo.currentText().strip().lower()
        return value or None

    def instruction_text(self) -> str:
        return self._instruction_edit.toPlainText().strip()

    def default_temperature(self) -> float | None:
        text = self._temperature_edit.text().strip()
        if not text:
            return None
        return float(text)

    def inherit_by_default(self) -> bool:
        return self._inherit_checkbox.isChecked()

    def archived(self) -> bool:
        return self._archived_checkbox.isChecked()
