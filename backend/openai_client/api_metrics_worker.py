from __future__ import annotations

from PyQt6.QtCore import QObject, pyqtSignal, pyqtSlot

from backend.openai_client.api_metrics_client import APIMetricsClientError, APIMetricsRequest, OpenAIAPIMetricsClient


class APIMetricsWorker(QObject):
    completed = pyqtSignal(object)
    failed = pyqtSignal(str)
    finished = pyqtSignal()

    def __init__(self, *, request: APIMetricsRequest) -> None:
        super().__init__()
        self._request = request
        self._client = OpenAIAPIMetricsClient()

    @pyqtSlot()
    def run(self) -> None:
        try:
            result = self._client.fetch_metrics(self._request)
            self.completed.emit(result)
        except APIMetricsClientError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # pragma: no cover - network path
            self.failed.emit(str(exc) or "Unexpected usage API error.")
        finally:
            self.finished.emit()
