from __future__ import annotations

import argparse
from dataclasses import dataclass
import hashlib
import mimetypes
from pathlib import Path
import sys
from typing import Any, Callable
from urllib.parse import urlparse
import urllib.error
import urllib.request

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from executors.executor import BaseExecutorApp, BaseExecutorToolRunner


DEFAULT_MAX_IMAGE_BYTES = 8 * 1024 * 1024
DEFAULT_USER_AGENT = "OpenAIWorkspaceImageCache/1.0 (+https://local)"
SUPPORTED_IMAGE_MIME_TYPES = {
    "image/gif": ".gif",
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/avif": ".avif",
}
SUPPORTED_IMAGE_EXTENSIONS = {".gif", ".jpg", ".jpeg", ".png", ".webp", ".avif"}


@dataclass(slots=True)
class CachedImagePayload:
    source_url: str
    mime_type: str
    extension: str
    sha256: str
    size_bytes: int
    cache_file_path: str

    def to_result(self) -> dict[str, Any]:
        return {
            "source_url": self.source_url,
            "mime_type": self.mime_type,
            "extension": self.extension,
            "sha256": self.sha256,
            "size_bytes": self.size_bytes,
            "cache_file_path": self.cache_file_path,
        }


class ImageCacheExecutorToolRunner(BaseExecutorToolRunner):
    def __init__(
        self,
        *,
        roots: list[str],
        unsafe_full_access: bool,
        default_root: Path | None,
        max_image_bytes: int = DEFAULT_MAX_IMAGE_BYTES,
        cache_dir: Path | None = None,
        urlopen: Callable[..., Any] | None = None,
    ) -> None:
        super().__init__(
            roots=roots,
            unsafe_full_access=unsafe_full_access,
            default_root=default_root,
        )
        self._max_image_bytes = max(1, int(max_image_bytes))
        self._cache_dir = self._resolve_cache_dir(cache_dir)
        self._urlopen = urlopen or urllib.request.urlopen

    def supported_tools(self) -> list[str]:
        return ["cache_image"]

    def execute(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        request_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        del request_context
        if str(tool_name or "").strip() != "cache_image":
            raise RuntimeError(f"Unsupported tool: {tool_name}")
        return self._cache_image(arguments).to_result()

    def _cache_image(self, arguments: dict[str, Any]) -> CachedImagePayload:
        url = str(arguments.get("url") or "").strip()
        if not url:
            raise RuntimeError("cache_image requires a non-empty url.")
        parsed = urlparse(url)
        if parsed.scheme.lower() not in {"http", "https"}:
            raise RuntimeError("cache_image url must start with http:// or https://.")
        max_bytes = _clamp_max_bytes(arguments.get("max_bytes"), default=self._max_image_bytes)
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": DEFAULT_USER_AGENT,
                "Accept": "image/avif,image/webp,image/png,image/jpeg,image/gif,*/*;q=0.8",
            },
            method="GET",
        )
        try:
            with self._urlopen(request, timeout=30.0) as response:
                content_type = str(response.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                length_header = str(response.headers.get("content-length") or "").strip()
                content_length = _optional_int(length_header)
                if content_length is not None and content_length > max_bytes:
                    raise RuntimeError(f"Image is too large: {length_header} bytes exceeds limit {max_bytes}.")
                data = response.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Image fetch failed with HTTP {exc.code}.") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(str(exc.reason) or "Image fetch failed.") from exc
        except OSError as exc:
            raise RuntimeError(str(exc) or "Image fetch failed.") from exc
        if len(data) > max_bytes:
            raise RuntimeError(f"Image is too large: exceeds limit {max_bytes} bytes.")
        if not data:
            raise RuntimeError("Image fetch returned no bytes.")
        extension = _extension_for_image(url, content_type, data)
        mime_type = content_type if content_type in SUPPORTED_IMAGE_MIME_TYPES else mimetypes.types_map.get(extension, "")
        if not mime_type:
            mime_type = _mime_type_for_extension(extension)
        digest = hashlib.sha256(data).hexdigest()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        cache_path = self._cache_dir / f"{digest}{extension}"
        if not cache_path.exists():
            cache_path.write_bytes(data)
        return CachedImagePayload(
            source_url=url,
            mime_type=mime_type,
            extension=extension,
            sha256=digest,
            size_bytes=len(data),
            cache_file_path=str(cache_path),
        )

    def _resolve_cache_dir(self, cache_dir: Path | None) -> Path:
        if cache_dir is not None:
            return self._resolve_path(str(cache_dir))
        roots = self.allowed_roots()
        root = roots[0] if roots else self.default_root()
        return (root / ".aifw-image-cache").resolve(strict=False)


class ImageCacheExecutorApp(BaseExecutorApp):
    description = "Headless image-cache executor for caching remote images through the backend"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--max-image-bytes",
            type=int,
            default=DEFAULT_MAX_IMAGE_BYTES,
            help=f"Maximum image size to fetch, default {DEFAULT_MAX_IMAGE_BYTES}",
        )
        parser.add_argument(
            "--cache-dir",
            type=Path,
            default=None,
            help="Directory where downloaded images are staged before backend ingestion. Defaults to .aifw-image-cache under the executor root.",
        )

    def create_runner(
        self,
        *,
        args: argparse.Namespace,
        roots: list[str],
        default_root: Path,
    ) -> BaseExecutorToolRunner:
        return ImageCacheExecutorToolRunner(
            roots=roots,
            unsafe_full_access=bool(args.unsafe_full_access),
            default_root=default_root,
            max_image_bytes=int(args.max_image_bytes),
            cache_dir=args.cache_dir,
        )


def _clamp_max_bytes(value: object, *, default: int) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(parsed, default))


def _optional_int(value: object) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _extension_for_image(url: str, content_type: str, data: bytes) -> str:
    if content_type in SUPPORTED_IMAGE_MIME_TYPES:
        return SUPPORTED_IMAGE_MIME_TYPES[content_type]
    suffix = Path(urlparse(url).path).suffix.lower()
    if suffix == ".jpeg":
        return ".jpg"
    if suffix in SUPPORTED_IMAGE_EXTENSIONS:
        return suffix
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"GIF87a") or data.startswith(b"GIF89a"):
        return ".gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return ".webp"
    if b"ftypavif" in data[:32]:
        return ".avif"
    raise RuntimeError("Fetched URL did not look like a supported image.")


def _mime_type_for_extension(extension: str) -> str:
    if extension == ".jpg":
        return "image/jpeg"
    if extension == ".png":
        return "image/png"
    if extension == ".gif":
        return "image/gif"
    if extension == ".webp":
        return "image/webp"
    if extension == ".avif":
        return "image/avif"
    return "application/octet-stream"


def main(argv: list[str] | None = None) -> int:
    return ImageCacheExecutorApp().run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
