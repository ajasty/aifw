from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time
import threading

from PyQt6.QtCore import QObject, QThread, QTimer, pyqtSignal

from ui.app.config import API_METRICS_REFRESH_INTERVAL_MS
from backend.data.repositories.message_repository import MessageRepository
from backend.openai_client.api_metrics_client import APIMetricsRequest, APIMetricsResult
from backend.openai_client.api_metrics_worker import APIMetricsWorker
from ui.services.settings_service import SettingsService
from lib.workspace_transport.qt import JSONServerConnection


@dataclass(slots=True)
class APIMetricsSnapshot:
    state: str
    title_text: str
    detail_text: str
    cost_amount: float | None = None
    currency: str = "usd"
    request_count: int | None = None
    total_tokens: int | None = None
    error_text: str | None = None


class APIMetricsService(QObject):
    snapshot_changed = pyqtSignal(object)

    def __init__(
        self,
        settings_service: SettingsService,
        message_repository: MessageRepository,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings_service = settings_service
        self._message_repository = message_repository
        self._snapshot = self._build_local_snapshot(
            reason="Refreshing organization usage in the background."
        )
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(API_METRICS_REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self.refresh_now)
        self._worker_thread: QThread | None = None
        self._worker: APIMetricsWorker | None = None
        self._refresh_pending = False
        self._started = False

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.refresh_now(force=True)
        self._refresh_timer.start()

    def stop(self) -> None:
        self._started = False
        self._refresh_pending = False
        self._refresh_timer.stop()

    def current_snapshot(self) -> APIMetricsSnapshot:
        return self._snapshot

    def refresh_now(self, force: bool = False) -> None:
        if self._worker_thread is not None:
            self._refresh_pending = True
            return

        api_key = self._settings_service.get_resolved_admin_api_key()
        if not api_key:
            self._set_snapshot(
                self._build_local_snapshot(
                    reason=(
                        "No organization usage key is configured. Showing local app activity instead."
                    )
                )
            )
            return

        request = self._build_request(api_key)
        thread = QThread(self)
        worker = APIMetricsWorker(request=request)
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.completed.connect(self._on_worker_completed)
        worker.failed.connect(self._on_worker_failed)
        worker.finished.connect(thread.quit)
        worker.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.finished.connect(self._on_worker_finished)
        self._worker_thread = thread
        self._worker = worker
        thread.start()

    def _on_worker_completed(self, result: object) -> None:
        if not isinstance(result, APIMetricsResult):
            self._set_snapshot(
                APIMetricsSnapshot(
                    state="error",
                    title_text="API n/a",
                    detail_text="Usage metrics returned an unexpected result.",
                    error_text="Unexpected usage metrics result shape.",
                )
            )
            return
        self._set_snapshot(self._build_snapshot(result))

    def _on_worker_failed(self, error_text: str) -> None:
        detail = error_text.strip() or "Unable to load API usage metrics."
        self._set_snapshot(self._build_local_snapshot(reason=detail))

    def _on_worker_finished(self) -> None:
        self._worker_thread = None
        self._worker = None
        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_now()

    def _set_snapshot(self, snapshot: APIMetricsSnapshot) -> None:
        self._snapshot = snapshot
        self.snapshot_changed.emit(snapshot)

    @staticmethod
    def _build_request(api_key: str) -> APIMetricsRequest:
        now = datetime.now().astimezone()
        day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
        return APIMetricsRequest(
            api_key=api_key,
            start_time=int(day_start.timestamp()),
            end_time=int(now.timestamp()),
        )

    def _build_snapshot(self, result: APIMetricsResult) -> APIMetricsSnapshot:
        parts = [f"API today {self._format_currency(result.cost_amount, result.currency)}"]
        parts.append(f"{result.request_count} req")
        if result.total_tokens:
            parts.append(f"{self._format_compact_int(result.total_tokens)} tok used")

        detail_parts = [
            f"Spend today: {self._format_currency(result.cost_amount, result.currency)}",
            f"Requests: {result.request_count}",
            f"Tokens: {result.total_tokens}",
        ]
        return APIMetricsSnapshot(
            state="ready",
            title_text=" · ".join(parts),
            detail_text=" | ".join(detail_parts),
            cost_amount=result.cost_amount,
            currency=result.currency,
            request_count=result.request_count,
            total_tokens=result.total_tokens,
        )

    def _build_local_snapshot(self, *, reason: str) -> APIMetricsSnapshot:
        started_at = self._local_day_start_utc().isoformat(timespec="milliseconds")
        messages = self._message_repository.list_assistant_messages_since(started_at)
        request_count = sum(1 for message in messages if message.status in {"complete", "error"})
        total_tokens = 0
        for message in messages:
            structured = message.content_structured_json or {}
            usage = structured.get("usage") if isinstance(structured, dict) else None
            if not isinstance(usage, dict):
                continue
            total_tokens += _extract_usage_total_tokens(usage)

        parts = [f"API local today {request_count} req"]
        if total_tokens:
            parts.append(f"{self._format_compact_int(total_tokens)} tok used")

        detail_parts = [
            "Local app activity today",
            f"Requests: {request_count}",
        ]
        if total_tokens:
            detail_parts.append(f"Tokens: {total_tokens}")
        detail_parts.append(f"Org metric unavailable: {reason}")
        return APIMetricsSnapshot(
            state="local",
            title_text=" · ".join(parts),
            detail_text=" | ".join(detail_parts),
            request_count=request_count,
            total_tokens=total_tokens,
            error_text=reason,
        )

    @staticmethod
    def _format_currency(amount: float, currency: str) -> str:
        normalized = (currency or "usd").strip().lower()
        if normalized == "usd":
            return f"${amount:,.2f}"
        return f"{amount:,.2f} {normalized.upper()}"

    @staticmethod
    def _format_compact_int(value: int) -> str:
        if value >= 1_000_000:
            return f"{value / 1_000_000:.1f}M"
        if value >= 1_000:
            return f"{value / 1_000:.1f}k"
        return str(value)

    @staticmethod
    def _local_day_start_utc() -> datetime:
        now = datetime.now().astimezone()
        day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
        return day_start.astimezone(UTC)


class RemoteAPIMetricsService(QObject):
    snapshot_changed = pyqtSignal(object)

    def __init__(
        self,
        connection: JSONServerConnection,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._connection = connection
        self._snapshot = APIMetricsSnapshot(
            state="loading",
            title_text="API loading...",
            detail_text="Loading API usage metrics from the backend.",
        )
        self._refresh_timer = QTimer(self)
        self._refresh_timer.setInterval(API_METRICS_REFRESH_INTERVAL_MS)
        self._refresh_timer.timeout.connect(self.refresh_now)
        self._started = False
        self._request_thread: threading.Thread | None = None
        self._refresh_pending = False
        self._connection.event_received.connect(self._on_connection_event)

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        self.refresh_now(force=True)
        self._refresh_timer.start()

    def stop(self) -> None:
        self._started = False
        self._refresh_pending = False
        self._refresh_timer.stop()

    def current_snapshot(self) -> APIMetricsSnapshot:
        return self._snapshot

    def refresh_now(self, force: bool = False) -> None:
        if self._request_thread is not None and self._request_thread.is_alive():
            self._refresh_pending = True
            return
        self._request_thread = threading.Thread(target=self._fetch_snapshot, daemon=True, name="workspace-metrics-client")
        self._request_thread.start()

    def _fetch_snapshot(self) -> None:
        try:
            payload = self._connection.request("metrics.get_snapshot")
            snapshot = _snapshot_from_dict(payload)
        except Exception as exc:
            snapshot = APIMetricsSnapshot(
                state="error",
                title_text="API n/a",
                detail_text=str(exc),
                error_text=str(exc),
            )
        self._set_snapshot(snapshot)
        self._request_thread = None
        if self._refresh_pending:
            self._refresh_pending = False
            self.refresh_now()

    def _set_snapshot(self, snapshot: APIMetricsSnapshot) -> None:
        self._snapshot = snapshot
        self.snapshot_changed.emit(snapshot)

    def _on_connection_event(self, event_name: str, data: object) -> None:
        if event_name not in {"workspace.changed", "settings.changed"}:
            return
        if isinstance(data, dict) and str(data.get("reason") or "").startswith("chat_"):
            self.refresh_now()
            return
        if event_name == "settings.changed":
            self.refresh_now()


def _snapshot_from_dict(data: dict[str, object]) -> APIMetricsSnapshot:
    return APIMetricsSnapshot(
        state=str(data.get("state") or "unknown"),
        title_text=str(data.get("title_text") or ""),
        detail_text=str(data.get("detail_text") or ""),
        cost_amount=float(data["cost_amount"]) if data.get("cost_amount") is not None else None,
        currency=str(data.get("currency") or "usd"),
        request_count=int(data["request_count"]) if data.get("request_count") is not None else None,
        total_tokens=int(data["total_tokens"]) if data.get("total_tokens") is not None else None,
        error_text=str(data["error_text"]) if data.get("error_text") is not None else None,
    )


def _extract_usage_total_tokens(usage: dict[str, object]) -> int:
    total = _safe_int(usage.get("total_tokens"))
    if total is not None:
        return total
    counted = 0
    for key, value in usage.items():
        if not str(key).endswith("_tokens"):
            continue
        counted += _safe_int(value) or 0
    return counted


def _safe_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
