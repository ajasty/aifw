from __future__ import annotations

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QSpinBox,
    QVBoxLayout,
)


class RemoteAliasDialog(QDialog):
    def __init__(
        self,
        *,
        title: str = "New Remote Alias",
        alias_title: str = "",
        host: str = "127.0.0.1",
        port: int = 9100,
        remote_node_id: str = "/",
        label: str = "",
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.resize(480, 260)

        self._title_edit = QLineEdit(alias_title)
        self._title_edit.setPlaceholderText("Files")

        self._host_edit = QLineEdit(host)
        self._host_edit.setPlaceholderText("127.0.0.1")

        self._port_spin = QSpinBox()
        self._port_spin.setRange(1, 65535)
        self._port_spin.setValue(int(port) if 1 <= int(port) <= 65535 else 9100)

        self._remote_node_id_edit = QLineEdit(remote_node_id or "/")
        self._remote_node_id_edit.setPlaceholderText("/")

        self._label_edit = QLineEdit(label)
        self._label_edit.setPlaceholderText("Optional display label for the remote")

        note = QLabel(
            "Remote aliases are read-only graft points. Local permissions control who can see this node; "
            "the remote backend controls everything underneath it."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: palette(mid);")

        form = QFormLayout()
        form.addRow("Title", self._title_edit)
        form.addRow("Host", self._host_edit)
        form.addRow("Port", self._port_spin)
        form.addRow("Remote Node", self._remote_node_id_edit)
        form.addRow("Label", self._label_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addLayout(form)
        layout.addWidget(note)
        layout.addWidget(buttons)

    def alias_title(self) -> str:
        return self._title_edit.text().strip()

    def host(self) -> str:
        return self._host_edit.text().strip()

    def port(self) -> int:
        return int(self._port_spin.value())

    def remote_node_id(self) -> str:
        return self._remote_node_id_edit.text().strip() or "/"

    def label(self) -> str:
        return self._label_edit.text().strip()
