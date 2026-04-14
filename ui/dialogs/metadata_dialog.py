from __future__ import annotations

import json

from PyQt6.QtWidgets import QDialog, QDialogButtonBox, QFormLayout, QLineEdit, QMessageBox, QPlainTextEdit, QVBoxLayout


class MetadataDialog(QDialog):
    def __init__(self, *, title: str, node_title: str = "", metadata_json: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(460, 300)

        self._title_edit = QLineEdit(node_title)
        self._metadata_edit = QPlainTextEdit(metadata_json)
        self._metadata_edit.setPlaceholderText('Optional JSON metadata, for example {"owner": "ops"}')

        form = QFormLayout()
        form.addRow("Title", self._title_edit)
        form.addRow("Metadata JSON", self._metadata_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self._handle_accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(buttons)

    def title_value(self) -> str:
        return self._title_edit.text().strip()

    def metadata_value(self) -> dict[str, object]:
        raw = self._metadata_edit.toPlainText().strip()
        if not raw:
            return {}
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("Metadata JSON must be an object")
        return value

    def metadata_text(self) -> str:
        return self._metadata_edit.toPlainText().strip()

    def _handle_accept(self) -> None:
        try:
            self.metadata_value()
        except Exception as exc:
            QMessageBox.warning(self, "Invalid Metadata", str(exc))
            return
        self.accept()
