from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from backend.config import (
    EnabledProviderSettings,
    WorkspaceBackendConfig,
    load_workspace_backend_config,
    workspace_backend_config_to_yaml,
)
from llm_backends.base import ProviderStreamRequest
from llm_backends.factory import ProviderConfig, build_provider
from llm_backends.llm_run_provider import LLMRunPoolProvider, LLMRunProvider, LLMRunProviderConfig
from executors.tool_support import ProviderFunctionTool


class _FakeHTTPResponse:
    def __init__(self, *, body: str | None = None, lines: list[str] | None = None) -> None:
        self._body = (body or "").encode("utf-8")
        self._buffer = io.BytesIO("".join(lines or []).encode("utf-8"))

    def read(self) -> bytes:
        return self._body

    def readline(self) -> bytes:
        return self._buffer.readline()

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class LLMRunProviderTests(unittest.TestCase):
    def test_stream_response_uses_llm_run_response_protocol(self) -> None:
        provider = LLMRunProvider(LLMRunProviderConfig(base_url="http://llm-run.test"))
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Say hi"}],
            latest_user_text="Say hi",
            reasoning_visibility="summary",
            gpu_affinity="cuda:1",
        )
        captured_urls: list[str] = []
        request_bodies: list[dict[str, object]] = []

        def fake_urlopen(request_object, timeout=None):
            del timeout
            captured_urls.append(str(request_object.full_url))
            if str(request_object.full_url).endswith("/v1/capabilities"):
                return _FakeHTTPResponse(
                    body=json.dumps(
                        {
                            "supports_streaming": True,
                            "supports_tools": False,
                            "supports_remote_threads": True,
                            "supports_response_retrieval": True,
                            "supports_usage_metrics": True,
                            "supports_reasoning_effort": True,
                            "supports_web_search": False,
                        }
                    )
                )
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return _FakeHTTPResponse(
                lines=[
                    '{"type":"response.started","response_id":"resp_1"}\n',
                    '{"type":"response.delta","response_id":"resp_1","delta":"Hello"}\n',
                    (
                        '{"type":"response.completed","response_id":"resp_1","text":"Hello",'
                        '"reasoning":"I should answer briefly.",'
                        '"usage":{"input_tokens":2,"output_tokens":1,"total_tokens":3}}\n'
                    ),
                ]
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(captured_urls, ["http://llm-run.test/v1/capabilities", "http://llm-run.test/v1/responses/stream"])
        self.assertEqual(events[0].type, "response.created")
        self.assertEqual(events[1].type, "response.output_text.delta")
        thinking_events = [event for event in events if event.type == "response.thinking.done"]
        self.assertEqual(thinking_events[0].text, "I should answer briefly.")
        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].usage, {"input_tokens": 2, "output_tokens": 1, "total_tokens": 3})
        self.assertEqual(request_bodies[0]["latest_user_text"], "Say hi")
        self.assertEqual(request_bodies[0]["reasoning_visibility"], "summary")
        self.assertEqual(request_bodies[0]["gpu_affinity"], "cuda:1")
        self.assertNotIn("tool_format", request_bodies[0])

    def test_tool_loop_uses_previous_response_id_and_tool_outputs(self) -> None:
        provider = LLMRunProvider(LLMRunProviderConfig(base_url="http://llm-run.test"))
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a file.",
            parameters_json_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        )
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Read README.md"}],
            latest_user_text="Read README.md",
            backend_tools=[tool],
            backend_tool_callback=lambda _name, arguments, _stop=None: f"contents:{arguments['path']}",
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                body=json.dumps(
                    {
                        "supports_streaming": True,
                        "supports_tools": True,
                        "supports_remote_threads": True,
                        "supports_response_retrieval": True,
                    }
                )
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"type":"response.started","response_id":"resp_1"}\n',
                    (
                        '{"type":"response.requires_tool_outputs","response_id":"resp_1",'
                        '"reasoning":"Need the file first.",'
                        '"tool_calls":[{"id":"call_1","name":"file.read","arguments":{"path":"README.md"}}]}\n'
                    ),
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"type":"response.started","response_id":"resp_2"}\n',
                    '{"type":"response.completed","response_id":"resp_2","text":"Read it."}\n',
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            del timeout
            if request_object.data:
                request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        thinking_events = [event for event in events if event.type == "response.thinking.done"]
        self.assertEqual(thinking_events[0].text, "Need the file first.")
        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Read it.")
        self.assertEqual(request_bodies[0]["tools"][0]["name"], "file.read")
        self.assertNotIn("harmony_name", request_bodies[0]["tools"][0])
        self.assertNotIn("tool_format", request_bodies[0])
        self.assertEqual(request_bodies[1]["previous_response_id"], "resp_1")
        self.assertEqual(request_bodies[1]["tool_outputs"][0]["tool_call_id"], "call_1")
        self.assertEqual(request_bodies[1]["tool_outputs"][0]["output"], "contents:README.md")

    def test_model_inventory_endpoints_are_exposed(self) -> None:
        provider = LLMRunProvider(LLMRunProviderConfig(base_url="http://llm-run.test"))
        captured_urls: list[str] = []

        def fake_urlopen(request_object, timeout=None):
            del timeout
            captured_urls.append(str(request_object.full_url))
            if str(request_object.full_url).endswith("/v1/models/available"):
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "cold"}, {"id": "warm"}]}))
            if str(request_object.full_url).endswith("/v1/models/loaded"):
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "warm", "loaded": True}], "count": 1}))
            if str(request_object.full_url).endswith("/v1/models/warm/unload"):
                return _FakeHTTPResponse(body=json.dumps({"model": "warm", "status": "unloaded", "unloaded": True}))
            raise AssertionError(f"Unexpected URL: {request_object.full_url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            available = provider.available_models()
            loaded = provider.loaded_models()
            unloaded = provider.unload_model("warm")

        self.assertEqual(available, ["cold", "warm"])
        self.assertEqual(loaded, ["warm"])
        self.assertEqual(unloaded["status"], "unloaded")
        self.assertEqual(
            captured_urls,
            [
                "http://llm-run.test/v1/models/available",
                "http://llm-run.test/v1/models/loaded",
                "http://llm-run.test/v1/models/warm/unload",
            ],
        )

    def test_pool_routes_to_loaded_model_before_available_model(self) -> None:
        provider = LLMRunPoolProvider(
            (
                LLMRunProviderConfig(base_url="http://cold.test", name="cold"),
                LLMRunProviderConfig(base_url="http://hot.test", name="hot"),
            )
        )
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Say hi"}],
            latest_user_text="Say hi",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request_object, timeout=None):
            del timeout
            url = str(request_object.full_url)
            captured_urls.append(url)
            if url == "http://cold.test/v1/models/loaded":
                return _FakeHTTPResponse(body=json.dumps({"models": []}))
            if url == "http://hot.test/v1/models/loaded":
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "loaded": True}]}))
            if url == "http://hot.test/v1/capabilities":
                return _FakeHTTPResponse(body=json.dumps({"supports_streaming": True, "supports_tools": False}))
            if url == "http://hot.test/v1/responses/stream":
                return _FakeHTTPResponse(
                    lines=[
                        '{"type":"response.started","response_id":"resp_hot"}\n',
                        '{"type":"response.completed","response_id":"resp_hot","text":"Hot."}\n',
                    ]
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].text, "Hot.")
        self.assertIn("http://cold.test/v1/models/loaded", captured_urls)
        self.assertIn("http://hot.test/v1/models/loaded", captured_urls)
        self.assertNotIn("http://cold.test/v1/models/available", captured_urls)
        self.assertIn("http://hot.test/v1/responses/stream", captured_urls)

    def test_pool_routes_to_available_model_for_lazy_load(self) -> None:
        provider = LLMRunPoolProvider(
            (
                LLMRunProviderConfig(base_url="http://first.test", name="first"),
                LLMRunProviderConfig(base_url="http://second.test", name="second"),
            )
        )
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Say hi"}],
            latest_user_text="Say hi",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request_object, timeout=None):
            del timeout
            url = str(request_object.full_url)
            captured_urls.append(url)
            if url.endswith("/v1/models/loaded"):
                return _FakeHTTPResponse(body=json.dumps({"models": []}))
            if url == "http://first.test/v1/models/available":
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "loaded": False}]}))
            if url == "http://first.test/v1/capabilities":
                return _FakeHTTPResponse(body=json.dumps({"supports_streaming": True, "supports_tools": False}))
            if url == "http://first.test/v1/responses/stream":
                return _FakeHTTPResponse(
                    lines=[
                        '{"type":"response.started","response_id":"resp_first"}\n',
                        '{"type":"response.completed","response_id":"resp_first","text":"Loaded lazily."}\n',
                    ]
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].text, "Loaded lazily.")
        self.assertIn("http://first.test/v1/models/available", captured_urls)
        self.assertIn("http://first.test/v1/responses/stream", captured_urls)

    def test_pool_routes_loaded_model_by_gpu_affinity(self) -> None:
        provider = LLMRunPoolProvider(
            (
                LLMRunProviderConfig(base_url="http://gpu0.test", name="gpu0"),
                LLMRunProviderConfig(base_url="http://gpu1.test", name="gpu1"),
            )
        )
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Say hi"}],
            latest_user_text="Say hi",
            gpu_affinity="cuda:1",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request_object, timeout=None):
            del timeout
            url = str(request_object.full_url)
            captured_urls.append(url)
            if url == "http://gpu0.test/v1/models/loaded":
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "device": "cuda:0"}]}))
            if url == "http://gpu1.test/v1/models/loaded":
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "device": "cuda:1"}]}))
            if url == "http://gpu1.test/v1/capabilities":
                return _FakeHTTPResponse(body=json.dumps({"supports_streaming": True, "supports_tools": False}))
            if url == "http://gpu1.test/v1/responses/stream":
                body = json.loads(request_object.data.decode("utf-8"))
                self.assertEqual(body["gpu_affinity"], "cuda:1")
                return _FakeHTTPResponse(
                    lines=[
                        '{"type":"response.started","response_id":"resp_gpu1"}\n',
                        '{"type":"response.completed","response_id":"resp_gpu1","text":"GPU one."}\n',
                    ]
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].text, "GPU one.")
        self.assertIn("http://gpu0.test/v1/models/loaded", captured_urls)
        self.assertIn("http://gpu1.test/v1/models/loaded", captured_urls)
        self.assertNotIn("http://gpu0.test/v1/responses/stream", captured_urls)
        self.assertNotIn("http://gpu0.test/v1/models/available", captured_urls)

    def test_pool_ignores_allocator_devices_for_gpu_affinity(self) -> None:
        provider = LLMRunPoolProvider(
            (
                LLMRunProviderConfig(base_url="http://gpu1.test", name="gpu1"),
                LLMRunProviderConfig(base_url="http://gpu0.test", name="gpu0"),
            )
        )
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Say hi"}],
            latest_user_text="Say hi",
            gpu_affinity="cuda:0",
        )
        captured_urls: list[str] = []
        loaded_on_gpu1 = {
            "id": "example",
            "device": "cuda:1",
            "memory": {
                "by_device": {"cuda:1": {"bytes": 123}},
                "cuda": {
                    "devices": {
                        "cuda:0": {"allocated_bytes": 0},
                        "cuda:1": {"allocated_bytes": 123},
                    }
                },
            },
        }

        def fake_urlopen(request_object, timeout=None):
            del timeout
            url = str(request_object.full_url)
            captured_urls.append(url)
            if url == "http://gpu1.test/v1/models/loaded":
                return _FakeHTTPResponse(body=json.dumps({"models": [loaded_on_gpu1]}))
            if url == "http://gpu0.test/v1/models/loaded":
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "device": "cuda:0"}]}))
            if url == "http://gpu0.test/v1/capabilities":
                return _FakeHTTPResponse(body=json.dumps({"supports_streaming": True, "supports_tools": False}))
            if url == "http://gpu0.test/v1/responses/stream":
                return _FakeHTTPResponse(
                    lines=[
                        '{"type":"response.started","response_id":"resp_gpu0"}\n',
                        '{"type":"response.completed","response_id":"resp_gpu0","text":"GPU zero."}\n',
                    ]
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].text, "GPU zero.")
        self.assertIn("http://gpu1.test/v1/models/loaded", captured_urls)
        self.assertIn("http://gpu0.test/v1/models/loaded", captured_urls)
        self.assertIn("http://gpu0.test/v1/responses/stream", captured_urls)
        self.assertNotIn("http://gpu1.test/v1/responses/stream", captured_urls)

    def test_pool_skips_available_item_loaded_on_wrong_gpu(self) -> None:
        provider = LLMRunPoolProvider(
            (
                LLMRunProviderConfig(base_url="http://gpu0.test", name="gpu0"),
                LLMRunProviderConfig(base_url="http://gpu1.test", name="gpu1"),
            )
        )
        request = ProviderStreamRequest(
            model="example",
            messages=[{"role": "user", "content": "Say hi"}],
            latest_user_text="Say hi",
            gpu_affinity="cuda:1",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request_object, timeout=None):
            del timeout
            url = str(request_object.full_url)
            captured_urls.append(url)
            if url.endswith("/v1/models/loaded"):
                return _FakeHTTPResponse(body=json.dumps({"models": []}))
            if url == "http://gpu0.test/v1/models/available":
                return _FakeHTTPResponse(
                    body=json.dumps(
                        {"models": [{"id": "example", "loaded": True, "device": "cuda:0", "configured_device": "auto"}]}
                    )
                )
            if url == "http://gpu1.test/v1/models/available":
                return _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "configured_device": "auto"}]}))
            if url == "http://gpu1.test/v1/capabilities":
                return _FakeHTTPResponse(body=json.dumps({"supports_streaming": True, "supports_tools": False}))
            if url == "http://gpu1.test/v1/responses/stream":
                return _FakeHTTPResponse(
                    lines=[
                        '{"type":"response.started","response_id":"resp_gpu1"}\n',
                        '{"type":"response.completed","response_id":"resp_gpu1","text":"Loaded on GPU one."}\n',
                    ]
                )
            raise AssertionError(f"Unexpected URL: {url}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].text, "Loaded on GPU one.")
        self.assertIn("http://gpu0.test/v1/models/available", captured_urls)
        self.assertIn("http://gpu1.test/v1/models/available", captured_urls)
        self.assertNotIn("http://gpu0.test/v1/responses/stream", captured_urls)

    def test_config_roundtrip_and_factory_support_llm_run(self) -> None:
        config = WorkspaceBackendConfig()
        config.provider.kind = "llm_run"
        config.provider.enabled = EnabledProviderSettings(openai=False, llm_run=True)
        config.provider.llm_run.base_url = "http://127.0.0.1:9596"
        config.provider.llm_run.max_tool_rounds = 17

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "backend-config.yaml"
            path.write_text(workspace_backend_config_to_yaml(config), encoding="utf-8")
            loaded = load_workspace_backend_config(path)

        self.assertEqual(loaded.provider.kind, "llm_run")
        self.assertTrue(loaded.provider.enabled.llm_run)
        self.assertEqual(loaded.provider.llm_run.base_url, "http://127.0.0.1:9596")
        self.assertEqual(loaded.provider.llm_run.max_tool_rounds, 17)

        provider = build_provider(
            ProviderConfig(
                provider="llm-run",
                enabled_providers=("llm-run",),
                llm_run_base_url="http://127.0.0.1:9596",
                llm_run_max_tool_rounds=17,
            )
        )

        self.assertIsInstance(provider, LLMRunProvider)
        self.assertEqual(provider._llm_run_config.base_url, "http://127.0.0.1:9596")
        self.assertEqual(provider._llm_run_config.max_tool_rounds, 17)

    def test_factory_supports_multiple_llm_run_backends(self) -> None:
        provider = build_provider(
            ProviderConfig(
                provider="llm-run",
                enabled_providers=("llm-run",),
                llm_run_backends=(
                    LLMRunProviderConfig(base_url="http://first.test", name="first"),
                    LLMRunProviderConfig(base_url="http://second.test", name="second"),
                ),
            )
        )

        self.assertIsInstance(provider, LLMRunPoolProvider)


if __name__ == "__main__":
    unittest.main()
