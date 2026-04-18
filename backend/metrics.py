from __future__ import annotations

from datetime import UTC, datetime, time

from backend.data.repositories.message_repository import MessageRepository
from backend.llm_backends.base import ProviderCapabilities
from backend.openai_client.api_metrics_client import APIMetricsRequest, OpenAIAPIMetricsClient

from .shared_settings import BackendSettingsService


def build_api_metrics_snapshot(
    settings_service: BackendSettingsService,
    message_repository: MessageRepository,
    provider_capabilities: ProviderCapabilities,
) -> dict[str, object]:
    if not provider_capabilities.supports_usage_metrics:
        return _build_local_snapshot(
            message_repository,
            reason=f"The active {provider_capabilities.provider_name} backend does not expose organization usage metrics.",
        )
    api_key = settings_service.get_resolved_admin_api_key()
    if not api_key:
        return _build_local_snapshot(
            message_repository,
            reason="No organization usage key is configured. Showing local app activity instead.",
        )

    try:
        request = _build_request(api_key)
        result = OpenAIAPIMetricsClient().fetch_metrics(request)
        return {
            "state": "ready",
            "title_text": " · ".join(
                [
                    f"API today {_format_currency(result.cost_amount, result.currency)}",
                    f"{result.request_count} req",
                    f"{_format_compact_int(result.total_tokens)} tok used" if result.total_tokens else "",
                ]
            ).replace(" ·  · ", " · ").rstrip(" ·"),
            "detail_text": " | ".join(
                [
                    f"Spend today: {_format_currency(result.cost_amount, result.currency)}",
                    f"Requests: {result.request_count}",
                    f"Tokens: {result.total_tokens}",
                ]
            ),
            "cost_amount": result.cost_amount,
            "currency": result.currency,
            "request_count": result.request_count,
            "total_tokens": result.total_tokens,
            "error_text": None,
        }
    except Exception as exc:
        return _build_local_snapshot(message_repository, reason=str(exc).strip() or "Unable to load API usage metrics.")


def _build_request(api_key: str) -> APIMetricsRequest:
    now = datetime.now().astimezone()
    day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    return APIMetricsRequest(
        api_key=api_key,
        start_time=int(day_start.timestamp()),
        end_time=int(now.timestamp()),
    )


def _build_local_snapshot(message_repository: MessageRepository, *, reason: str) -> dict[str, object]:
    started_at = _local_day_start_utc().isoformat(timespec="milliseconds")
    messages = message_repository.list_assistant_messages_since(started_at)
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
        parts.append(f"{_format_compact_int(total_tokens)} tok used")

    detail_parts = [
        "Local app activity today",
        f"Requests: {request_count}",
    ]
    if total_tokens:
        detail_parts.append(f"Tokens: {total_tokens}")
    detail_parts.append(f"Org metric unavailable: {reason}")
    return {
        "state": "local",
        "title_text": " · ".join(parts),
        "detail_text": " | ".join(detail_parts),
        "cost_amount": None,
        "currency": "usd",
        "request_count": request_count,
        "total_tokens": total_tokens,
        "error_text": reason,
    }


def _local_day_start_utc() -> datetime:
    now = datetime.now().astimezone()
    day_start = datetime.combine(now.date(), time.min, tzinfo=now.tzinfo)
    return day_start.astimezone(UTC)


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


def _format_currency(amount: float, currency: str) -> str:
    normalized = (currency or "usd").strip().lower()
    if normalized == "usd":
        return f"${amount:,.2f}"
    return f"{amount:,.2f} {normalized.upper()}"


def _format_compact_int(value: int) -> str:
    if value >= 1_000_000:
        return f"{value / 1_000_000:.1f}M"
    if value >= 1_000:
        return f"{value / 1_000:.1f}k"
    return str(value)


def _safe_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
