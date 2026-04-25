from __future__ import annotations

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)


class ConversationSettingsDialog(QDialog):
    def __init__(
        self,
        *,
        title: str,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Conversation")
        self.resize(420, 140)

        self._title_edit = QLineEdit(title)

        form = QFormLayout()
        form.addRow("Title", self._title_edit)

        note = QLabel("Conversation model, thinking, response profile, and instruction settings are managed by agents.")
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def title_value(self) -> str:
        return self._title_edit.text().strip()
