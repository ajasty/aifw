from __future__ import annotations

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot


class ChatBridge(QObject):
    page_ready = pyqtSignal()
    copy_code_requested = pyqtSignal(str)
    copy_text_requested = pyqtSignal(str)
    open_link_requested = pyqtSignal(str)
    log_message = pyqtSignal(str)

    @pyqtSlot()
    def pageReady(self) -> None:
        self.page_ready.emit()

    @pyqtSlot(str)
    def copyCode(self, code: str) -> None:
        self.copy_code_requested.emit(code)

    @pyqtSlot(str)
    def copyText(self, text: str) -> None:
        self.copy_text_requested.emit(text)

    @pyqtSlot(str)
    def openExternalLink(self, url: str) -> None:
        self.open_link_requested.emit(url)

    @pyqtSlot(str)
    def log(self, message: str) -> None:
        self.log_message.emit(message)
