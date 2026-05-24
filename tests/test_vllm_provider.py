from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from executors.tool_support import OPENAI_HARMONY_TOOL_FORMAT, ProviderFunctionTool, XML_TOOL_FORMAT
from llm_backends.factory import ProviderConfig, build_provider
from llm_backends.vllm_provider import VLLMPoolProvider, VLLMProvider, VLLMProviderConfig
from llm_backends.base import LLMProviderError, ProviderStreamRequest
from backend.config import (
    EnabledProviderSettings,
    WorkspaceBackendConfig,
    load_workspace_backend_config,
    workspace_backend_config_to_yaml,
)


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


class VLLMProviderTests(unittest.TestCase):
    def test_list_models_uses_single_v1_prefix(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(base_url="http://127.0.0.1:8000/v1"))
        captured_urls: list[str] = []

        def fake_urlopen(request, timeout=None):
            captured_urls.append(str(request.full_url))
            return _FakeHTTPResponse(body=json.dumps({"data": [{"id": "model-a"}, {"id": "model-b"}]}))

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            models = provider.list_models()

        self.assertEqual(models, ["model-a", "model-b"])
        self.assertEqual(captured_urls, ["http://127.0.0.1:8000/v1/models"])

    def test_stream_response_emits_thinking_feedback_and_strips_think_block(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig())
        request = ProviderStreamRequest(
            model="qwen3.5:27b",
            messages=[{"role": "user", "content": "Hello"}],
            latest_user_text="Hello",
        )

        def fake_urlopen(request_object, timeout=None):
            return _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"<think>Check the ask.</think>Visible answer"},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":11,"completion_tokens":4,"total_tokens":15}}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        thinking_events = [event for event in events if event.type == "response.thinking.done"]
        self.assertEqual(len(thinking_events), 1)
        self.assertEqual(thinking_events[0].text, "Check the ask.")
        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Visible answer")

    def test_stream_response_runs_native_tool_loop(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(tool_format="native", extra_body={"top_k": 40}))
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        )
        request = ProviderStreamRequest(
            model="meta-llama/Llama-3.1-8B-Instruct",
            messages=[{"role": "user", "content": "Read the README."}],
            latest_user_text="Read the README.",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: f"contents:{arguments['path']}",
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"file.read","arguments":"{\\"path\\":\\"README.md\\"}"}}]},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}],"usage":{"prompt_tokens":11,"completion_tokens":4,"total_tokens":15}}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{"content":"Readme summary"},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],"usage":{"prompt_tokens":20,"completion_tokens":5,"total_tokens":25}}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Readme summary")
        self.assertEqual(events[-1].usage, {"input_tokens": 20, "output_tokens": 5, "total_tokens": 25})
        self.assertEqual(request_bodies[0]["top_k"], 40)
        self.assertIn("tools", request_bodies[0])
        self.assertEqual(request_bodies[0]["tools"][0]["function"]["name"], "file.read")
        self.assertEqual(request_bodies[1]["messages"][-1]["role"], "tool")
        self.assertEqual(request_bodies[1]["messages"][-1]["content"], "contents:README.md")

    def test_tool_loop_context_is_ignored_after_first_tool_call(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(tool_format="native"))
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        )
        request = ProviderStreamRequest(
            model="meta-llama/Llama-3.1-8B-Instruct",
            messages=[
                {"role": "user", "content": "Old full transcript detail."},
                {"role": "user", "content": "Inspect the file."},
            ],
            tool_loop_context_messages=[
                {"role": "system", "content": "Stored compact summary."},
                {"role": "user", "content": "Inspect the file."},
            ],
            latest_user_text="Inspect the file.",
            backend_tools=[tool],
            backend_tool_callback=lambda _name, _arguments, _stop=None: "contents",
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"file.read","arguments":"{\\"path\\":\\"A.py\\"}"}}]},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{"content":"Done."},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        first_payload = json.dumps(request_bodies[0]["messages"])
        second_payload = json.dumps(request_bodies[1]["messages"])
        self.assertIn("Old full transcript detail.", first_payload)
        self.assertNotIn("Stored compact summary.", first_payload)
        self.assertIn("Old full transcript detail.", second_payload)
        self.assertNotIn("Stored compact summary.", second_payload)

    def test_stream_response_replays_tool_rounds_without_compaction(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(tool_format="native"))
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        )
        request = ProviderStreamRequest(
            model="meta-llama/Llama-3.1-8B-Instruct",
            messages=[{"role": "user", "content": "Inspect the files."}],
            latest_user_text="Inspect the files.",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: f"result:{arguments['path']}:" + ("A" * 1400),
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"file.read","arguments":"{\\"path\\":\\"A.py\\"}"}}]},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_2","type":"function","function":{"name":"file.read","arguments":"{\\"path\\":\\"A.py\\"}"}}]},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-3","choices":[{"index":0,"delta":{"content":"Finished"},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-3","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Finished")
        third_messages = request_bodies[2]["messages"]
        tool_messages = [message for message in third_messages if message.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertNotIn("tool output elided by orchestrator", str(tool_messages[0].get("content") or ""))
        self.assertGreater(len(str(tool_messages[0].get("content") or "")), 1005)
        serialized = json.dumps(third_messages)
        self.assertNotIn("Tool loop summary from orchestrator", serialized)

    def test_rejected_tool_round_counts_against_tool_round_budget(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(tool_format="native", max_tool_rounds=1))
        tool = ProviderFunctionTool(
            name="read_file",
            description="Read a file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        )
        request = ProviderStreamRequest(
            model="meta-llama/Llama-3.1-8B-Instruct",
            messages=[{"role": "user", "content": "Inspect the file."}],
            latest_user_text="Inspect the file.",
            backend_tools=[tool],
            backend_tool_callback=lambda _name, _arguments, _stop=None: (_ for _ in ()).throw(
                RuntimeError("Rejected repeated read_file call within the short-window controller cooldown.")
            ),
        )
        responses = [
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_1","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":\\"A.py\\"}"}}]},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{"tool_calls":[{"index":0,"id":"call_2","type":"function","function":{"name":"read_file","arguments":"{\\"path\\":\\"A.py\\"}"}}]},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
        ]

        with patch("urllib.request.urlopen", side_effect=lambda request_object, timeout=None: responses.pop(0)):
            with self.assertRaisesRegex(LLMProviderError, "maximum number of tool rounds"):
                list(provider.stream_response(request))

    def test_stream_response_auto_selects_xml_for_nemotron(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(tool_format="auto"))
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        )
        request = ProviderStreamRequest(
            model="nemotron-mini",
            messages=[{"role": "user", "content": "Use a tool."}],
            latest_user_text="Use a tool.",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: f"xml:{arguments['path']}",
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"<tool_call>\\n<function=file.read>\\n<parameter=path>README.md</parameter>\\n</function>\\n</tool_call>"},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{"content":"XML tool worked"},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-2","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "XML tool worked")
        self.assertNotIn("tools", request_bodies[0])
        self.assertEqual(request_bodies[1]["messages"][-1]["role"], "tool")
        self.assertEqual(request_bodies[1]["messages"][-1]["content"], "xml:README.md")

    def test_auto_tool_format_prefers_harmony_for_gpt_oss(self) -> None:
        provider = VLLMProvider(VLLMProviderConfig(tool_format="auto"))

        self.assertEqual(provider._effective_tool_format("gpt-oss-20b"), OPENAI_HARMONY_TOOL_FORMAT)
        self.assertEqual(provider._effective_tool_format("gpt20"), OPENAI_HARMONY_TOOL_FORMAT)
        self.assertEqual(provider._effective_tool_format("nemotron-3"), XML_TOOL_FORMAT)
        self.assertEqual(provider._effective_tool_format("llama-3"), "native")

    def test_config_roundtrip_and_factory_support_vllm(self) -> None:
        config = WorkspaceBackendConfig()
        config.provider.kind = "vllm"
        config.provider.enabled = EnabledProviderSettings(openai=False, ollama=False, external=False, vllm=True)
        config.provider.vllm.base_url = "http://127.0.0.1:9000"
        config.provider.vllm.tool_format = "xml"
        config.provider.vllm.extra_body_json = '{"top_k": 12}'

        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "backend-config.yaml"
            path.write_text(workspace_backend_config_to_yaml(config), encoding="utf-8")
            loaded = load_workspace_backend_config(path)

        self.assertEqual(loaded.provider.kind, "vllm")
        self.assertTrue(loaded.provider.enabled.vllm)
        self.assertEqual(loaded.provider.vllm.base_url, "http://127.0.0.1:9000")
        self.assertEqual(loaded.provider.vllm.tool_format, "xml")
        self.assertEqual(loaded.provider.vllm.extra_body_json, '{"top_k": 12}')

        provider = build_provider(
            ProviderConfig(
                provider="vllm",
                enabled_providers=("vllm",),
                vllm_base_url="http://127.0.0.1:9000",
                vllm_tool_format="xml",
                vllm_extra_body_json='{"top_k": 12}',
            )
        )

        self.assertIsInstance(provider, VLLMProvider)
        self.assertEqual(provider._config.extra_body, {"top_k": 12})

    def test_factory_supports_multiple_vllm_backends(self) -> None:
        provider = build_provider(
            ProviderConfig(
                provider="vllm",
                enabled_providers=("vllm",),
                vllm_backends=(
                    VLLMProviderConfig(base_url="http://first.test", name="first"),
                    VLLMProviderConfig(base_url="http://second.test", name="second"),
                ),
            )
        )

        self.assertIsInstance(provider, VLLMPoolProvider)

    def test_vllm_pool_routes_to_backend_listing_requested_model(self) -> None:
        provider = VLLMPoolProvider(
            (
                VLLMProviderConfig(base_url="http://first.test", name="first"),
                VLLMProviderConfig(base_url="http://second.test", name="second"),
            )
        )
        request = ProviderStreamRequest(
            model="target-model",
            messages=[{"role": "user", "content": "Hello"}],
            latest_user_text="Hello",
        )
        captured_urls: list[str] = []

        def fake_urlopen(request_object, timeout=None):
            url = str(request_object.full_url)
            captured_urls.append(url)
            if url.endswith("/models"):
                model_id = "other-model" if url.startswith("http://first.test") else "target-model"
                return _FakeHTTPResponse(body=json.dumps({"data": [{"id": model_id}]}))
            return _FakeHTTPResponse(
                lines=[
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{"content":"From second"},"finish_reason":null}]}\n',
                    "\n",
                    'data: {"id":"chatcmpl-1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n',
                    "\n",
                    "data: [DONE]\n",
                    "\n",
                ]
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "From second")
        self.assertIn("http://first.test/v1/models", captured_urls)
        self.assertIn("http://second.test/v1/models", captured_urls)
        self.assertNotIn("http://first.test/v1/chat/completions", captured_urls)
        self.assertIn("http://second.test/v1/chat/completions", captured_urls)


if __name__ == "__main__":
    unittest.main()
