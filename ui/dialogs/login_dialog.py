from __future__ import annotations

from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
)


class LoginDialog(QDialog):
    def __init__(
        self,
        *,
        login_name: str = "",
        password: str = "",
        save_credentials: bool = False,
        password_optional: bool = False,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Sign In")
        self.resize(420, 220)

        self._login_edit = QLineEdit(login_name)
        self._login_edit.setPlaceholderText("Login name")

        self._password_edit = QLineEdit(password)
        self._password_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self._password_edit.setPlaceholderText("Optional" if password_optional else "Password")

        self._save_credentials_checkbox = QCheckBox("Save credentials in backend-config.yaml")
        self._save_credentials_checkbox.setChecked(save_credentials)

        note = QLabel(
            "Enter a backend account to continue."
            if not password_optional
            else "Enter a backend account. Password may be optional on this server."
        )
        note.setWordWrap(True)

        form = QFormLayout()
        form.addRow("Login", self._login_edit)
        form.addRow("Password", self._password_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(note)
        layout.addLayout(form)
        layout.addWidget(self._save_credentials_checkbox)
        layout.addWidget(buttons)

    def login_name(self) -> str:
        return self._login_edit.text().strip()

    def password(self) -> str:
        return self._password_edit.text()

    def save_credentials(self) -> bool:
        return self._save_credentials_checkbox.isChecked()
