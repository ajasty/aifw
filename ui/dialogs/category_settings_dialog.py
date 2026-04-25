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


class CategorySettingsDialog(QDialog):
    def __init__(
        self,
        *,
        title: str,
        category_title: str = "",
        description: str = "",
        can_read_parent_memories: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(520, 380)

        self._title_edit = QLineEdit(category_title)
        self._description_edit = QPlainTextEdit(description)
        self._description_edit.setPlaceholderText("Optional category description")

        self._can_read_parent_memories_checkbox = QCheckBox("Can read memories from higher categories")
        self._can_read_parent_memories_checkbox.setChecked(can_read_parent_memories)

        note = QLabel("Model tuning and instructions are managed on agents.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Category Name", self._title_edit)
        form.addRow("Description", self._description_edit)
        form.addRow("", self._can_read_parent_memories_checkbox)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def category_title(self) -> str:
        return self._title_edit.text().strip()

    def description(self) -> str:
        return self._description_edit.toPlainText().strip()

    def can_read_parent_memories(self) -> bool:
        return self._can_read_parent_memories_checkbox.isChecked()
