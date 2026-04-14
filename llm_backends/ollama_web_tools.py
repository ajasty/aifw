from __future__ import annotations

import json
import re
import ssl
import time
from html.parser import HTMLParser
from urllib.parse import parse_qsl, quote_plus, unquote, urlparse
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Protocol

from backend.logging_utils import get_backend_logger, log_web_request
from .base import LLMProviderError


DEFAULT_OLLAMA_WEB_BASE_URL = "https://ollama.com/api"
DEFAULT_FALLBACK_SEARCH_URL = "https://duckduckgo.com/html/"
DEFAULT_FETCH_USER_AGENT = "OpenAIWorkspaceClient/1.0 (+https://local)"
LOGGER = get_backend_logger("ollama.web_tools")


@dataclass(slots=True, frozen=True)
class OllamaWebToolConfig:
    api_key: str
    base_url: str = DEFAULT_OLLAMA_WEB_BASE_URL
    request_timeout_seconds: float = 30.0


class WebToolClient(Protocol):
    def web_search(self, query: str, max_results: int | None = None) -> dict[str, object]:
        ...

    def web_fetch(self, url: str) -> dict[str, object]:
        ...


class OllamaWebToolClient:
    def __init__(self, config: OllamaWebToolConfig) -> None:
        self._config = config

    def web_search(self, query: str, max_results: int | None = None) -> dict[str, object]:
        payload: dict[str, object] = {"query": query.strip()}
        if max_results is not None:
            payload["max_results"] = max(1, min(10, int(max_results)))
        return self._post_json("/web_search", payload)

    def web_fetch(self, url: str) -> dict[str, object]:
        return self._post_json("/web_fetch", {"url": url.strip()})

    def _post_json(self, path: str, payload: dict[str, object]) -> dict[str, object]:
        endpoint = self._config.base_url.rstrip("/") + path
        target_url = str(payload.get("url") or "").strip() or None
        detail = None
        if path == "/web_search":
            query = str(payload.get("query") or "").strip()
            detail = f"tool=web_search query={query!r}" if query else "tool=web_search"
        elif path == "/web_fetch":
            detail = "tool=web_fetch"
        log_web_request(LOGGER, method="POST", url=endpoint, target_url=target_url, detail=detail)
        data = json.dumps(payload).encode("utf-8")
        request = urllib.request.Request(
            endpoint,
            data=data,
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {self._config.api_key}",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self._config.request_timeout_seconds) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise LLMProviderError(detail or f"Ollama web tool HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach Ollama web tools.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "Ollama web tool request failed.") from exc


@dataclass(slots=True, frozen=True)
class FallbackWebToolConfig:
    search_url: str = DEFAULT_FALLBACK_SEARCH_URL
    request_timeout_seconds: float = 20.0


class FallbackWebToolClient:
    def __init__(self, config: FallbackWebToolConfig | None = None) -> None:
        self._config = config or FallbackWebToolConfig()

    def web_search(self, query: str, max_results: int | None = None) -> dict[str, object]:
        normalized_query = query.strip()
        if not normalized_query:
            raise LLMProviderError("web_search requires a non-empty query.")
        limit = max(1, min(10, int(max_results or 5)))
        endpoint = f"{self._config.search_url.rstrip('/')}?q={quote_plus(normalized_query)}"
        log_web_request(LOGGER, method="GET", url=endpoint, detail=f"tool=web_search query={normalized_query!r}")
        request = urllib.request.Request(
            endpoint,
            headers={"User-Agent": DEFAULT_FETCH_USER_AGENT},
            method="GET",
        )
        try:
            with _urlopen_with_retries(request, timeout=self._config.request_timeout_seconds) as response:
                html = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise LLMProviderError(detail or f"Fallback web_search HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach fallback web search.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "Fallback web_search request failed.") from exc

        parser = _DuckDuckGoHTMLResultsParser()
        parser.feed(html)
        results = []
        for item in parser.results[:limit]:
            title = item.get("title", "").strip()
            url = _normalize_result_url(item.get("url", "").strip())
            content = item.get("content", "").strip()
            if not url:
                continue
            results.append({"title": title, "url": url, "content": content})
        return {"results": results}

    def web_fetch(self, url: str) -> dict[str, object]:
        normalized_url = url.strip()
        if not normalized_url:
            raise LLMProviderError("web_fetch requires a non-empty URL.")
        log_web_request(LOGGER, method="GET", url=normalized_url, target_url=normalized_url, detail="tool=web_fetch")
        request = urllib.request.Request(
            normalized_url,
            headers={"User-Agent": DEFAULT_FETCH_USER_AGENT},
            method="GET",
        )
        try:
            with _urlopen_with_retries(request, timeout=self._config.request_timeout_seconds) as response:
                html = response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace").strip()
            raise LLMProviderError(detail or f"Fallback web_fetch HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to fetch URL.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "Fallback web_fetch request failed.") from exc

        parser = _ReadableHTMLParser()
        parser.feed(html)
        links = [_normalize_result_url(link) for link in parser.links if _normalize_result_url(link)]
        return {
            "title": parser.title.strip(),
            "content": _truncate_content(parser.text_content()),
            "links": links[:20],
        }


def format_web_search_result(result: dict[str, object]) -> str:
    results = result.get("results")
    if not isinstance(results, list):
        return json.dumps(result, ensure_ascii=False)
    lines: list[str] = []
    for index, item in enumerate(results[:10], start=1):
        if not isinstance(item, dict):
            continue
        title = str(item.get("title") or "").strip()
        url = str(item.get("url") or "").strip()
        content = str(item.get("content") or "").strip()
        block = [f"[{index}] {title}" if title else f"[{index}] Result", url]
        if content:
            block.append(content)
        lines.append("\n".join(part for part in block if part))
    return "\n\n".join(lines).strip() or json.dumps(result, ensure_ascii=False)


def format_web_fetch_result(result: dict[str, object]) -> str:
    title = str(result.get("title") or "").strip()
    content = str(result.get("content") or "").strip()
    links = result.get("links")
    lines: list[str] = []
    if title:
        lines.append(title)
    if content:
        lines.append(content)
    if isinstance(links, list) and links:
        normalized_links = [str(item).strip() for item in links if str(item).strip()]
        if normalized_links:
            lines.append("Links:\n" + "\n".join(normalized_links[:20]))
    return "\n\n".join(lines).strip() or json.dumps(result, ensure_ascii=False)


def _normalize_result_url(url: str) -> str:
    if not url:
        return ""
    parsed = urlparse(url)
    if "duckduckgo.com" in parsed.netloc:
        params = dict(parse_qsl(parsed.query, keep_blank_values=True))
        redirected = params.get("uddg") or params.get("u")
        if redirected:
            return unquote(redirected)
    return url


def _truncate_content(text: str, limit: int = 12000) -> str:
    normalized = re.sub(r"\s+", " ", text).strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3].rstrip() + "..."


def _urlopen_with_retries(request: urllib.request.Request, *, timeout: float):
    last_error: Exception | None = None
    insecure_context = None
    for attempt in range(3):
        try:
            if insecure_context is None:
                return urllib.request.urlopen(request, timeout=timeout)
            return urllib.request.urlopen(request, timeout=timeout, context=insecure_context)
        except urllib.error.HTTPError:
            raise
        except urllib.error.URLError as exc:
            reason = exc.reason
            if _is_ssl_eof_error(reason):
                LOGGER.warning("web_request_ssl_retry url=%s reason=%s attempt=%s", request.full_url, reason, attempt + 1)
                insecure_context = ssl._create_unverified_context()
                last_error = exc
            elif _is_retryable_network_error(reason):
                LOGGER.warning("web_request_retry url=%s reason=%s attempt=%s", request.full_url, reason, attempt + 1)
                last_error = exc
            else:
                raise
        except ssl.SSLError as exc:
            if not _is_ssl_eof_error(exc):
                raise
            LOGGER.warning("web_request_ssl_retry url=%s reason=%s attempt=%s", request.full_url, exc, attempt + 1)
            insecure_context = ssl._create_unverified_context()
            last_error = exc
        except OSError as exc:
            if not _is_retryable_network_error(exc):
                raise
            LOGGER.warning("web_request_retry url=%s reason=%s attempt=%s", request.full_url, exc, attempt + 1)
            last_error = exc
        if attempt < 2:
            time.sleep(0.25 * (attempt + 1))
    if last_error is not None:
        raise last_error
    raise RuntimeError("web request failed without an exception")


def _is_ssl_eof_error(error: object) -> bool:
    if isinstance(error, ssl.SSLEOFError):
        return True
    message = str(error or "").upper()
    return "UNEXPECTED_EOF_WHILE_READING" in message or "EOF OCCURRED IN VIOLATION OF PROTOCOL" in message


def _is_retryable_network_error(error: object) -> bool:
    if isinstance(error, ConnectionResetError):
        return True
    if isinstance(error, TimeoutError):
        return True
    if isinstance(error, OSError):
        errno = getattr(error, "errno", None)
        if errno in {104, 110, 111}:
            return True
    message = str(error or "").lower()
    return any(
        fragment in message
        for fragment in (
            "connection reset by peer",
            "connection aborted",
            "connection refused",
            "timed out",
            "temporary failure",
        )
    )


class _DuckDuckGoHTMLResultsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[dict[str, str]] = []
        self._current_href: str | None = None
        self._capture_title = False
        self._capture_snippet = False
        self._current_title_parts: list[str] = []
        self._current_snippet_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {key: value or "" for key, value in attrs}
        class_attr = attr_map.get("class", "")
        if tag == "a" and ("result__a" in class_attr or "result-link" in class_attr):
            self._current_href = attr_map.get("href", "")
            self._capture_title = True
            self._current_title_parts = []
        elif tag in {"a", "div", "span"} and (
            "result__snippet" in class_attr or "result-snippet" in class_attr
        ):
            self._capture_snippet = True
            self._current_snippet_parts = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._capture_title:
            title = " ".join(part.strip() for part in self._current_title_parts if part.strip()).strip()
            if title and self._current_href:
                self.results.append({"title": title, "url": self._current_href, "content": ""})
            self._capture_title = False
            self._current_title_parts = []
        if tag in {"a", "div", "span"} and self._capture_snippet:
            snippet = " ".join(part.strip() for part in self._current_snippet_parts if part.strip()).strip()
            if snippet and self.results:
                if not self.results[-1].get("content"):
                    self.results[-1]["content"] = snippet
            self._capture_snippet = False
            self._current_snippet_parts = []

    def handle_data(self, data: str) -> None:
        if self._capture_title:
            self._current_title_parts.append(data)
        if self._capture_snippet:
            self._current_snippet_parts.append(data)


class _ReadableHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title = ""
        self.links: list[str] = []
        self._text_parts: list[str] = []
        self._title_parts: list[str] = []
        self._in_title = False
        self._ignore_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"script", "style", "noscript"}:
            self._ignore_depth += 1
            return
        if tag == "title":
            self._in_title = True
        if tag == "a":
            for key, value in attrs:
                if key == "href" and value:
                    self.links.append(value)
                    break

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style", "noscript"} and self._ignore_depth:
            self._ignore_depth -= 1
            return
        if tag == "title":
            self._in_title = False
            self.title = " ".join(part.strip() for part in self._title_parts if part.strip()).strip()

    def handle_data(self, data: str) -> None:
        if self._ignore_depth:
            return
        if self._in_title:
            self._title_parts.append(data)
        text = data.strip()
        if text:
            self._text_parts.append(text)

    def text_content(self) -> str:
        return " ".join(self._text_parts)
