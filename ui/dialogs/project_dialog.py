from __future__ import annotations

from PyQt6.QtWidgets import (
    QCheckBox,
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
        archived: bool = False,
        show_archived: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 360)

        self._name_edit = QLineEdit(name)
        self._description_edit = QPlainTextEdit(description)
        self._description_edit.setPlaceholderText("Optional root category description")

        self._archived_checkbox = QCheckBox("Archive this root category")
        self._archived_checkbox.setChecked(archived)
        self._archived_checkbox.setVisible(show_archived)

        note = QLabel("Model tuning and instructions are managed on agents.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Root Category Name", self._name_edit)
        form.addRow("Description", self._description_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(self._archived_checkbox)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def name(self) -> str:
        return self._name_edit.text().strip()

    def description(self) -> str:
        return self._description_edit.toPlainText().strip()

    def archived(self) -> bool:
        return self._archived_checkbox.isChecked()
