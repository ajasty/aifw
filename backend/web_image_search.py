from __future__ import annotations

from dataclasses import dataclass
import json
import re
from html.parser import HTMLParser
from typing import Callable, Any
from urllib.parse import quote_plus, urlencode, urljoin, urlparse
import urllib.error
import urllib.request

from backend.logging_utils import get_backend_logger, log_web_request
from backend.llm_backends.base import LLMProviderError
from backend.llm_backends.ollama_web_tools import (
    DEFAULT_FETCH_USER_AGENT,
    FallbackWebToolClient,
    FallbackWebToolConfig,
)


LOGGER = get_backend_logger("web.image_search")
DEFAULT_DUCKDUCKGO_BASE_URL = "https://duckduckgo.com"
DIRECT_MEDIA_PATH_RE = re.compile(r"\.(?:gif|jpe?g|png|webp|avif)$", re.IGNORECASE)
MEDIA_URL_RE = re.compile(
    r"https?://[^\s\"'<>]+\.(?:gif|jpe?g|png|webp|avif)(?:\?[^\s\"'<>]*)?",
    re.IGNORECASE,
)


@dataclass(slots=True, frozen=True)
class WebImageSearchConfig:
    duckduckgo_base_url: str = DEFAULT_DUCKDUCKGO_BASE_URL
    request_timeout_seconds: float = 20.0


class WebImageSearchClient:
    def __init__(
        self,
        config: WebImageSearchConfig | None = None,
        *,
        urlopen: Callable[..., Any] | None = None,
        fallback_search_client: FallbackWebToolClient | None = None,
    ) -> None:
        self._config = config or WebImageSearchConfig()
        self._urlopen = urlopen or urllib.request.urlopen
        self._fallback_search_client = fallback_search_client or FallbackWebToolClient(
            FallbackWebToolConfig(request_timeout_seconds=self._config.request_timeout_seconds)
        )

    def search(self, query: str, max_results: int | None = None) -> dict[str, object]:
        normalized_query = str(query or "").strip()
        if not normalized_query:
            raise LLMProviderError("web_image_search requires a non-empty query.")
        try:
            requested_limit = int(max_results or 5)
        except (TypeError, ValueError):
            requested_limit = 5
        limit = max(1, min(10, requested_limit))
        candidates: list[dict[str, object]] = []
        seen: set[str] = set()

        self._extend_candidates(
            candidates,
            seen,
            self._duckduckgo_image_search(normalized_query, limit=limit),
            limit=limit,
        )
        if len(candidates) < limit:
            self._extend_candidates(
                candidates,
                seen,
                self._metadata_fallback_search(normalized_query, limit=limit),
                limit=limit,
            )

        return {
            "query": normalized_query,
            "best_url": str(candidates[0]["url"]) if candidates else "",
            "results": candidates[:limit],
        }

    @staticmethod
    def _extend_candidates(
        target: list[dict[str, object]],
        seen: set[str],
        candidates: list[dict[str, object]],
        *,
        limit: int,
    ) -> None:
        for candidate in candidates:
            url = str(candidate.get("url") or "").strip()
            normalized_url = _normalize_direct_media_url(url)
            if not normalized_url or normalized_url in seen:
                continue
            seen.add(normalized_url)
            copied = dict(candidate)
            copied["url"] = normalized_url
            target.append(copied)
            if len(target) >= limit:
                return

    def _duckduckgo_image_search(self, query: str, *, limit: int) -> list[dict[str, object]]:
        base_url = self._config.duckduckgo_base_url.rstrip("/")
        search_url = f"{base_url}/?{urlencode({'q': query, 'iax': 'images', 'ia': 'images'})}"
        try:
            html = self._read_url(search_url, detail=f"tool=web_image_search phase=vqd query={query!r}")
            vqd = _extract_duckduckgo_vqd(html)
            if not vqd:
                return []
            params = {
                "l": "us-en",
                "o": "json",
                "q": query,
                "vqd": vqd,
                "f": ",,,,,",
                "p": "1",
            }
            image_url = f"{base_url}/i.js?{urlencode(params)}"
            payload = self._read_url(
                image_url,
                detail=f"tool=web_image_search phase=images query={query!r}",
                referer=search_url,
                accept="application/json",
            )
            parsed = json.loads(payload)
        except (json.JSONDecodeError, LLMProviderError):
            return []

        raw_results = parsed.get("results") if isinstance(parsed, dict) else None
        if not isinstance(raw_results, list):
            return []
        candidates: list[dict[str, object]] = []
        for item in raw_results:
            if not isinstance(item, dict):
                continue
            image_url = _normalize_direct_media_url(str(item.get("image") or ""))
            if not image_url:
                continue
            candidates.append(
                {
                    "url": image_url,
                    "title": str(item.get("title") or "").strip(),
                    "source_url": str(item.get("url") or "").strip(),
                    "thumbnail_url": str(item.get("thumbnail") or "").strip(),
                    "width": _optional_int(item.get("width")),
                    "height": _optional_int(item.get("height")),
                    "source": "duckduckgo_images",
                }
            )
            if len(candidates) >= limit:
                break
        return candidates

    def _metadata_fallback_search(self, query: str, *, limit: int) -> list[dict[str, object]]:
        candidates: list[dict[str, object]] = []
        seen_pages: set[str] = set()
        searches = [
            query,
            f"{query} meme",
            f"site:i.kym-cdn.com/photos/images/newsfeed {query}",
            f"site:i.imgflip.com {query}",
        ]
        for search_query in searches:
            if len(candidates) >= limit:
                break
            try:
                result = self._fallback_search_client.web_search(search_query, max_results=5)
            except Exception:
                continue
            results = result.get("results") if isinstance(result, dict) else None
            if not isinstance(results, list):
                continue
            for item in results:
                if len(candidates) >= limit:
                    break
                if not isinstance(item, dict):
                    continue
                title = str(item.get("title") or "").strip()
                url = str(item.get("url") or "").strip()
                direct_url = _normalize_direct_media_url(url)
                if direct_url:
                    candidates.append(
                        {
                            "url": direct_url,
                            "title": title,
                            "source_url": url,
                            "source": "web_search_direct",
                        }
                    )
                    continue
                if not url or url in seen_pages or _looks_like_broad_image_category(url, title):
                    continue
                seen_pages.add(url)
                candidates.extend(self._extract_page_image_candidates(url, title=title, limit=limit - len(candidates)))
        return candidates[:limit]

    def _extract_page_image_candidates(self, page_url: str, *, title: str, limit: int) -> list[dict[str, object]]:
        if limit <= 0:
            return []
        try:
            html = self._read_url(page_url, detail="tool=web_image_search phase=metadata", target_url=page_url)
        except LLMProviderError:
            return []
        parser = _ImageMetadataParser(page_url)
        parser.feed(html)
        candidates: list[dict[str, object]] = []
        for image_url in parser.image_urls:
            direct_url = _normalize_direct_media_url(image_url)
            if not direct_url:
                continue
            candidates.append(
                {
                    "url": direct_url,
                    "title": title,
                    "source_url": page_url,
                    "source": "page_metadata",
                }
            )
            if len(candidates) >= limit:
                break
        return candidates

    def _read_url(
        self,
        url: str,
        *,
        detail: str,
        target_url: str | None = None,
        referer: str | None = None,
        accept: str = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    ) -> str:
        log_web_request(LOGGER, method="GET", url=url, target_url=target_url, detail=detail)
        headers = {
            "User-Agent": DEFAULT_FETCH_USER_AGENT,
            "Accept": accept,
        }
        if referer:
            headers["Referer"] = referer
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._urlopen(request, timeout=self._config.request_timeout_seconds) as response:
                return response.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            detail_text = exc.read().decode("utf-8", errors="replace").strip()
            raise LLMProviderError(detail_text or f"web_image_search HTTP error {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise LLMProviderError(str(exc.reason) or "Unable to reach image search.") from exc
        except OSError as exc:
            raise LLMProviderError(str(exc) or "web_image_search request failed.") from exc


def format_web_image_search_result(result: dict[str, object]) -> str:
    return json.dumps(result, ensure_ascii=False, sort_keys=True)


def _extract_duckduckgo_vqd(html: str) -> str:
    patterns = [
        r"vqd=['\"](?P<vqd>[^'\"]+)['\"]",
        r"vqd=(?P<vqd>[^&\"']+)&",
        r'"vqd"\s*:\s*"(?P<vqd>[^"]+)"',
    ]
    for pattern in patterns:
        match = re.search(pattern, html)
        if match:
            return match.group("vqd").strip()
    return ""


def _normalize_direct_media_url(url: str) -> str:
    normalized = str(url or "").strip()
    if not normalized:
        return ""
    parsed = urlparse(normalized)
    if parsed.scheme.lower() not in {"http", "https"}:
        return ""
    if not DIRECT_MEDIA_PATH_RE.search(parsed.path):
        return ""
    return normalized


def _looks_like_broad_image_category(url: str, title: str) -> bool:
    combined = f"{url} {title}".lower()
    broad_markers = [
        "/memes/reaction-images/photos",
        "reaction images",
        "meme templates",
        "image macros",
        "/search",
        "/tag/",
    ]
    return any(marker in combined for marker in broad_markers)


def _optional_int(value: object) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


class _ImageMetadataParser(HTMLParser):
    def __init__(self, page_url: str) -> None:
        super().__init__(convert_charrefs=True)
        self._page_url = page_url
        self.image_urls: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attrs_by_name = {name.lower(): value or "" for name, value in attrs}
        lowered_tag = tag.lower()
        if lowered_tag == "meta":
            key = (attrs_by_name.get("property") or attrs_by_name.get("name") or "").lower()
            if key in {"og:image", "og:image:url", "twitter:image", "twitter:image:src"}:
                self._append_url(attrs_by_name.get("content") or "")
            return
        if lowered_tag == "link":
            rel = attrs_by_name.get("rel", "").lower()
            if "image_src" in rel:
                self._append_url(attrs_by_name.get("href") or "")
            return
        if lowered_tag == "img":
            for attr_name in ("src", "data-src", "data-original", "data-full-image"):
                self._append_url(attrs_by_name.get(attr_name) or "")
            return
        if lowered_tag == "a":
            self._append_url(attrs_by_name.get("href") or "")

    def handle_data(self, data: str) -> None:
        for match in MEDIA_URL_RE.finditer(data):
            self._append_url(match.group(0))

    def _append_url(self, value: str) -> None:
        if not value:
            return
        absolute = urljoin(self._page_url, value.strip())
        if absolute not in self.image_urls:
            self.image_urls.append(absolute)
