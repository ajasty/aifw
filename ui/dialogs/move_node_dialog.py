from __future__ import annotations

from PyQt6.QtWidgets import (
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QVBoxLayout,
)

from backend.services.workspace_service import MoveTarget


class MoveNodeDialog(QDialog):
    def __init__(
        self,
        *,
        node_title: str,
        node_type: str,
        current_parent_label: str,
        targets: list[MoveTarget],
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Move {node_type.title()}")
        self.resize(520, 220)

        self._target_combo = QComboBox()
        for target in targets:
            self._target_combo.addItem(target.path_label, target.node_id)

        current_label = QLabel(current_parent_label)
        current_label.setWordWrap(True)
        current_label.setStyleSheet("color: palette(mid);")

        note = QLabel(
            "Moves stay within the current workspace. Categories can move under the workspace root or another category. "
            "Conversations can move under the workspace root or another category."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Item", QLabel(node_title))
        form.addRow("Current Parent", current_label)
        form.addRow("Move To", self._target_combo)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        ok_button = buttons.button(QDialogButtonBox.StandardButton.Ok)
        if ok_button is not None:
            ok_button.setText("Move")
            ok_button.setEnabled(bool(targets))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        empty_label = None
        if not targets:
            empty_label = QLabel("No other valid destinations are available yet.")
            empty_label.setWordWrap(True)
            empty_label.setStyleSheet("color: palette(mid);")

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        if empty_label is not None:
            layout.addWidget(empty_label)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def target_node_id(self) -> object | None:
        data = self._target_combo.currentData()
        return data if data is not None else None
