from __future__ import annotations

import hashlib
from pathlib import Path
import tempfile
import unittest

from backend.json_server import WorkspaceJSONServer
from backend.models.tool_request import ExecutorRegistration
from executors.image_cache_executor import ImageCacheExecutorToolRunner


PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRdemo"


class _FakeImageResponse:
    def __init__(self, data: bytes, *, content_type: str = "image/png") -> None:
        self._data = data
        self.headers = {
            "content-type": content_type,
            "content-length": str(len(data)),
        }

    def __enter__(self) -> "_FakeImageResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self, _size: int = -1) -> bytes:
        return self._data


class ImageCacheExecutorTests(unittest.TestCase):
    def test_cache_image_downloads_and_returns_file_payload(self) -> None:
        requests: list[str] = []

        def fake_urlopen(request, timeout: float):  # type: ignore[no-untyped-def]
            requests.append(request.full_url)
            return _FakeImageResponse(PNG_BYTES)

        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            runner = ImageCacheExecutorToolRunner(
                roots=[str(root)],
                unsafe_full_access=False,
                default_root=root,
                urlopen=fake_urlopen,
            )

            result = runner.execute(
                "cache_image",
                {"url": "https://uploads.example.test/same-picture.png"},
            )
            cached_bytes = Path(result["cache_file_path"]).read_bytes()

        self.assertEqual(requests, ["https://uploads.example.test/same-picture.png"])
        self.assertEqual(result["extension"], ".png")
        self.assertEqual(result["mime_type"], "image/png")
        self.assertEqual(result["sha256"], hashlib.sha256(PNG_BYTES).hexdigest())
        self.assertNotIn("content_base64", result)
        self.assertEqual(cached_bytes, PNG_BYTES)

    def test_backend_stores_cache_image_file_result_and_returns_local_url(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            executor_root = Path(temp_dir) / "executor"
            executor_root.mkdir()
            staged_path = executor_root / "staged.png"
            staged_path.write_bytes(PNG_BYTES)
            server = WorkspaceJSONServer.__new__(WorkspaceJSONServer)
            server.server_address = ("127.0.0.1", 8765)
            server._image_cache_dir = Path(temp_dir) / "backend-cache"
            digest = hashlib.sha256(PNG_BYTES).hexdigest()
            registration = ExecutorRegistration(
                client_id="image-cache-client",
                name="Image Cache",
                allowed_roots=[str(executor_root)],
                unsafe_full_access=False,
                supported_tools=["cache_image"],
            )

            result = server._store_cached_image_result(
                {
                    "source_url": "https://uploads.example.test/same-picture.png",
                    "mime_type": "image/png",
                    "extension": ".png",
                    "sha256": digest,
                    "size_bytes": len(PNG_BYTES),
                    "cache_file_path": str(staged_path),
                },
                registration=registration,
            )

            cache_key = f"{digest}.png"
            self.assertEqual(result["cache_key"], cache_key)
            self.assertEqual(result["cached_url"], f"http://127.0.0.1:8765/image-cache/{cache_key}")
            self.assertNotIn("content_base64", result)
            self.assertNotIn("cache_file_path", result)
            self.assertEqual((server._image_cache_dir / cache_key).read_bytes(), PNG_BYTES)


if __name__ == "__main__":
    unittest.main()
