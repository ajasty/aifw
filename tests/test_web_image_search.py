from __future__ import annotations

import json
import unittest
from urllib.parse import urlparse

from backend.web_image_search import WebImageSearchClient, WebImageSearchConfig, format_web_image_search_result


class _FakeResponse:
    def __init__(self, body: str) -> None:
        self._body = body.encode("utf-8")

    def __enter__(self) -> "_FakeResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body


class WebImageSearchTests(unittest.TestCase):
    def test_duckduckgo_image_search_returns_direct_media_candidates(self) -> None:
        requests: list[str] = []

        def fake_urlopen(request, timeout: float):  # type: ignore[no-untyped-def]
            requests.append(request.full_url)
            parsed = urlparse(request.full_url)
            if parsed.path == "/":
                return _FakeResponse("some page vqd='token-123' more page")
            if parsed.path == "/i.js":
                return _FakeResponse(
                    json.dumps(
                        {
                            "results": [
                                {
                                    "title": "They're The Same Picture",
                                    "image": "https://i.kym-cdn.com/photos/images/newsfeed/001/480/271/851.png",
                                    "url": "https://knowyourmeme.com/photos/1480271-theyre-the-same-picture",
                                    "width": 875,
                                    "height": 490,
                                },
                                {
                                    "title": "Generator page",
                                    "image": "https://icons8.com/make/same-picture-meme-generator",
                                    "url": "https://icons8.com/make/same-picture-meme-generator",
                                },
                            ]
                        }
                    )
                )
            raise AssertionError(f"Unexpected request: {request.full_url}")

        client = WebImageSearchClient(
            WebImageSearchConfig(duckduckgo_base_url="https://duckduckgo.com"),
            urlopen=fake_urlopen,
        )

        result = client.search("they're the same picture", max_results=1)

        self.assertEqual(result["best_url"], "https://i.kym-cdn.com/photos/images/newsfeed/001/480/271/851.png")
        self.assertEqual(len(result["results"]), 1)
        self.assertEqual(result["results"][0]["source"], "duckduckgo_images")  # type: ignore[index]
        self.assertTrue(any("/i.js" in item for item in requests))

    def test_format_web_image_search_result_is_json(self) -> None:
        text = format_web_image_search_result(
            {
                "query": "leo pointing",
                "best_url": "https://media.example.test/leo.gif",
                "results": [{"url": "https://media.example.test/leo.gif"}],
            }
        )

        self.assertEqual(json.loads(text)["best_url"], "https://media.example.test/leo.gif")


if __name__ == "__main__":
    unittest.main()
