from __future__ import annotations

import io
import json
import threading
import unittest
from unittest.mock import patch

from executors.tool_support import ProviderFunctionTool
from backend.llm_backends.base import LLMProviderError, ProviderStreamRequest
from backend.llm_backends.ollama_provider import OllamaProvider, OllamaProviderConfig


class _FakeHTTPResponse:
    def __init__(self, *, lines: list[str]) -> None:
        self._buffer = io.BytesIO("".join(lines).encode("utf-8"))

    def readline(self) -> bytes:
        return self._buffer.readline()

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        return False


class _BlockingHTTPResponse:
    def __init__(self) -> None:
        self._closed = threading.Event()

    def readline(self) -> bytes:
        self._closed.wait(timeout=5.0)
        return b""

    def close(self) -> None:
        self._closed.set()

    def __enter__(self) -> "_BlockingHTTPResponse":
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self.close()
        return False


class OllamaProviderTests(unittest.TestCase):
    def test_stream_response_includes_num_ctx_when_context_window_is_set(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
        request = ProviderStreamRequest(
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "Hello"}],
            latest_user_text="Hello",
            context_window=32768,
        )
        request_bodies: list[dict[str, object]] = []

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Done"},"done":false}\n',
                    '{"done":true}\n',
                ]
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Done")
        self.assertEqual(request_bodies[0]["options"]["num_ctx"], 32768)

    def test_stream_response_emits_thinking_feedback_when_available(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
        request = ProviderStreamRequest(
            model="qwen3:8b",
            messages=[{"role": "user", "content": "Hello"}],
            latest_user_text="Hello",
            reasoning_effort="low",
        )

        def fake_urlopen(request_object, timeout=None):
            return _FakeHTTPResponse(
                lines=[
                    '{"message":{"thinking":"Inspecting options."},"done":false}\n',
                    '{"message":{"content":"Done"},"done":false}\n',
                    '{"done":true}\n',
                ]
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        thinking_events = [event for event in events if event.type == "response.thinking.done"]
        self.assertEqual(len(thinking_events), 1)
        self.assertEqual(thinking_events[0].text, "Inspecting options.")
        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Done")

    def test_stream_response_sends_full_tool_schemas(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
        tool = ProviderFunctionTool(
            name="read_file",
            description="Read the entire file and return its complete contents with metadata.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Repository-relative path of the file to read.",
                        "default": "README.md",
                    },
                },
            },
        )
        request = ProviderStreamRequest(
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "Inspect the file."}],
            latest_user_text="Inspect the file.",
            backend_tools=[tool],
            backend_tool_callback=lambda _name, _arguments, _stop=None: "contents",
            allow_web_tools=False,
        )
        request_bodies: list[dict[str, object]] = []

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Done"},"done":false}\n',
                    '{"done":true}\n',
                ]
            )

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        sent_tool = request_bodies[0]["tools"][0]["function"]
        self.assertEqual(
            sent_tool["description"],
            "Read the entire file and return its complete contents with metadata.",
        )
        self.assertEqual(
            sent_tool["parameters"]["properties"]["path"],
            {
                "type": "string",
                "description": "Repository-relative path of the file to read.",
                "default": "README.md",
            },
        )

    def test_gpt_oss_uses_harmony_safe_tool_names_but_executes_canonical_names(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
        tool = ProviderFunctionTool(
            name="file.read",
            description="Read a file.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        )
        callback_calls: list[tuple[str, dict[str, object]]] = []
        request = ProviderStreamRequest(
            model="gpt-oss:120b",
            messages=[{"role": "user", "content": "Inspect the file."}],
            latest_user_text="Inspect the file.",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: (
                callback_calls.append((name, dict(arguments))) or f"contents:{arguments['path']}"
            ),
            allow_web_tools=False,
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Reading.","tool_calls":[{"function":{"name":"file.read","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Done."},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        sent_tool = request_bodies[0]["tools"][0]["function"]
        self.assertEqual(sent_tool["name"], "file_read")
        self.assertEqual(callback_calls, [("file.read", {"path": "A.py"})])
        replay_messages = request_bodies[1]["messages"]
        assistant_tool_calls = [
            message["tool_calls"]
            for message in replay_messages
            if message.get("role") == "assistant" and isinstance(message.get("tool_calls"), list)
        ]
        self.assertEqual(assistant_tool_calls[-1][0]["function"]["name"], "file_read")
        tool_messages = [message for message in replay_messages if message.get("role") == "tool"]
        self.assertEqual(tool_messages[-1]["tool_name"], "file_read")

    def test_stream_response_executes_json_tool_call_emitted_as_content(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
        tool = ProviderFunctionTool(
            name="web_image_search",
            description="Search images.",
            parameters_json_schema={
                "type": "object",
                "required": ["query"],
                "properties": {"query": {"type": "string"}},
            },
        )
        callback_calls: list[tuple[str, dict[str, object]]] = []
        request = ProviderStreamRequest(
            model="qwen2.5",
            messages=[{"role": "user", "content": "same picture meme"}],
            latest_user_text="same picture meme",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: (
                callback_calls.append((name, dict(arguments)))
                or '{"best_url":"https://i.kym-cdn.com/photos/images/newsfeed/001/480/271/851.png"}'
            ),
            allow_web_tools=False,
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"{\\"name\\":\\"web_image_search\\",\\"arguments\\":{\\"query\\":\\"same picture meme\\"}}"},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"https://i.kym-cdn.com/photos/images/newsfeed/001/480/271/851.png"},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(callback_calls, [("web_image_search", {"query": "same picture meme"})])
        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "https://i.kym-cdn.com/photos/images/newsfeed/001/480/271/851.png")
        tool_messages = [message for message in request_bodies[1]["messages"] if message.get("role") == "tool"]
        self.assertEqual(tool_messages[-1]["tool_name"], "web_image_search")

    def test_stream_response_replays_tool_rounds_without_compaction(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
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
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "Inspect the files."}],
            latest_user_text="Inspect the files.",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: f"result:{arguments['path']}:" + ("A" * 1400),
        )
        request_bodies: list[dict[str, object]] = []
        responses = [
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Inspect A first.","tool_calls":[{"function":{"name":"file.read","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Try A again.","tool_calls":[{"function":{"name":"file.read","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Finished."},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
        ]

        def fake_urlopen(request_object, timeout=None):
            request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        self.assertEqual(events[-1].text, "Finished.")
        progress_phases = [event.phase for event in events if event.type == "progress"]
        self.assertIn("running_tools", progress_phases)
        self.assertGreaterEqual(progress_phases.count("thinking"), 2)
        third_messages = request_bodies[2]["messages"]
        tool_messages = [message for message in third_messages if message.get("role") == "tool"]
        self.assertEqual(len(tool_messages), 1)
        self.assertNotIn("tool output elided by orchestrator", str(tool_messages[0].get("content") or ""))
        self.assertGreater(len(str(tool_messages[0].get("content") or "")), 1005)
        serialized = json.dumps(third_messages)
        self.assertNotIn("Tool loop summary from orchestrator", serialized)

    def test_tool_loop_context_is_ignored_after_first_tool_call(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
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
            model="qwen2.5-coder",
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
                    '{"message":{"content":"Reading.","tool_calls":[{"function":{"name":"file.read","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Done."},"done":false}\n',
                    '{"done":true}\n',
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

    def test_rejected_tool_round_counts_against_tool_round_budget(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig(max_tool_rounds=1))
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
            model="qwen2.5-coder",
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
                    '{"message":{"content":"Try reading it.","tool_calls":[{"function":{"name":"read_file","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Try reading it again.","tool_calls":[{"function":{"name":"read_file","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
        ]

        with patch("urllib.request.urlopen", side_effect=lambda request_object, timeout=None: responses.pop(0)):
            with self.assertRaisesRegex(LLMProviderError, "maximum number of tool rounds"):
                list(provider.stream_response(request))

    def test_stream_response_can_stop_silent_ollama_round_without_timeout(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig(request_timeout_seconds=0.05, stream_idle_timeout_seconds=0.05))
        request = ProviderStreamRequest(
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "Hello"}],
            latest_user_text="Hello",
            allow_web_tools=False,
        )
        response = _BlockingHTTPResponse()
        stop_checks = 0

        def stop_requested() -> bool:
            nonlocal stop_checks
            stop_checks += 1
            return stop_checks >= 2

        with patch("urllib.request.urlopen", side_effect=lambda request_object, timeout=None: response):
            events = list(provider.stream_response(request, stop_requested=stop_requested))

        self.assertEqual(events[0].type, "response.created")
        self.assertTrue(response._closed.is_set())

    def test_logs_request_payload_replay_and_response_stats(self) -> None:
        provider = OllamaProvider(OllamaProviderConfig())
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
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "Inspect the file."}],
            latest_user_text="Inspect the file.",
            backend_tools=[tool],
            backend_tool_callback=lambda name, arguments, _stop=None: f"contents:{arguments['path']}",
        )
        responses = [
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Reading.","tool_calls":[{"function":{"name":"read_file","arguments":{"path":"A.py"}}}]},"done":false}\n',
                    '{"done":true}\n',
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"message":{"content":"Finished."},"done":false}\n',
                    '{"done":true,"total_duration":10000000,"load_duration":1000000,"prompt_eval_count":123,"prompt_eval_duration":4000000,"eval_count":5,"eval_duration":2000000}\n',
                ]
            ),
        ]

        with self.assertLogs("workspace.backend.ollama", level="INFO") as captured:
            with patch("urllib.request.urlopen", side_effect=lambda request_object, timeout=None: responses.pop(0)):
                events = list(provider.stream_response(request))

        self.assertEqual(events[-1].type, "response.completed")
        log_text = "\n".join(captured.output)
        self.assertIn("ollama_request_payload", log_text)
        self.assertIn("base_tool_messages=0", log_text)
        self.assertIn("turn_tool_messages=1", log_text)
        self.assertIn("assistant_tool_calls=1", log_text)
        self.assertIn("tool_schema_chars=", log_text)
        self.assertIn("ollama_response_stats", log_text)
        self.assertIn("prompt_eval_count=123", log_text)
        self.assertIn("prompt_eval_ms=4", log_text)


if __name__ == "__main__":
    unittest.main()
