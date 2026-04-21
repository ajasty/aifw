from __future__ import annotations

import json
from dataclasses import dataclass
from urllib import error, parse, request as urllib_request

from lib.workspace_defaults import API_METRICS_REQUEST_TIMEOUT_SECONDS


class APIMetricsClientError(RuntimeError):
    pass


@dataclass(slots=True)
class APIMetricsRequest:
    api_key: str
    start_time: int
    end_time: int


@dataclass(slots=True)
class APIMetricsResult:
    start_time: int
    end_time: int
    cost_amount: float
    currency: str
    request_count: int
    total_tokens: int


class OpenAIAPIMetricsClient:
    _BASE_URL = "https://api.openai.com/v1/organization"

    def fetch_metrics(self, request: APIMetricsRequest) -> APIMetricsResult:
        if not request.api_key.strip():
            raise APIMetricsClientError("No OpenAI API key is configured.")

        costs_payload = self._get_json("/costs", request)
        usage_payload = self._get_json("/usage/completions", request)

        cost_amount = 0.0
        currency = "usd"
        for result in self._iter_results(costs_payload):
            amount = result.get("amount")
            if not isinstance(amount, dict):
                continue
            value = _as_float(amount.get("value"))
            if value is None:
                continue
            cost_amount += value
            currency = str(amount.get("currency") or currency).strip().lower() or currency

        request_count = 0
        total_tokens = 0
        for result in self._iter_results(usage_payload):
            request_count += _as_int(result.get("num_model_requests")) or 0
            total_tokens += self._extract_token_count(result)

        return APIMetricsResult(
            start_time=request.start_time,
            end_time=request.end_time,
            cost_amount=cost_amount,
            currency=currency,
            request_count=request_count,
            total_tokens=total_tokens,
        )

    def _get_json(self, path: str, metrics_request: APIMetricsRequest) -> dict[str, object]:
        query = parse.urlencode(
            {
                "start_time": metrics_request.start_time,
                "end_time": metrics_request.end_time,
                "bucket_width": "1d",
            }
        )
        url = f"{self._BASE_URL}{path}?{query}"
        http_request = urllib_request.Request(
            url,
            headers={
                "Authorization": f"Bearer {metrics_request.api_key.strip()}",
                "Accept": "application/json",
            },
            method="GET",
        )
        try:
            with urllib_request.urlopen(http_request, timeout=API_METRICS_REQUEST_TIMEOUT_SECONDS) as response:
                payload = response.read().decode("utf-8")
        except error.HTTPError as exc:
            detail = _extract_error_detail(exc)
            if exc.code in {401, 403}:
                raise APIMetricsClientError(
                    "Usage metrics require an OpenAI organization admin key. "
                    "Add one in Workspace Defaults or set OPENAI_ADMIN_API_KEY."
                ) from exc
            message = detail or f"OpenAI usage request failed with HTTP {exc.code}."
            raise APIMetricsClientError(message) from exc
        except error.URLError as exc:
            message = getattr(exc, "reason", "") or str(exc)
            raise APIMetricsClientError(f"Unable to reach the OpenAI usage API: {message}") from exc
        except Exception as exc:  # pragma: no cover - network path
            raise APIMetricsClientError(str(exc) or "Unexpected usage API error.") from exc

        try:
            decoded = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise APIMetricsClientError("OpenAI usage API returned malformed JSON.") from exc
        if not isinstance(decoded, dict):
            raise APIMetricsClientError("OpenAI usage API returned an unexpected response shape.")
        return decoded

    @staticmethod
    def _iter_results(payload: dict[str, object]) -> list[dict[str, object]]:
        collected: list[dict[str, object]] = []
        data = payload.get("data")
        if not isinstance(data, list):
            return collected
        for item in data:
            if not isinstance(item, dict):
                continue
            results = item.get("results")
            if isinstance(results, list):
                for result in results:
                    if isinstance(result, dict):
                        collected.append(result)
                continue
            collected.append(item)
        return collected

    @staticmethod
    def _extract_token_count(result: dict[str, object]) -> int:
        total = 0
        for key, value in result.items():
            if not key.endswith("_tokens"):
                continue
            total += _as_int(value) or 0
        return total


def _extract_error_detail(exc: error.HTTPError) -> str:
    try:
        payload = exc.read().decode("utf-8")
    except Exception:
        return ""
    try:
        decoded = json.loads(payload)
    except json.JSONDecodeError:
        return payload.strip()
    if not isinstance(decoded, dict):
        return payload.strip()
    error_obj = decoded.get("error")
    if isinstance(error_obj, dict):
        message = error_obj.get("message")
        if message:
            return str(message).strip()
    message = decoded.get("message")
    return str(message).strip() if message else payload.strip()


def _as_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _as_float(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
