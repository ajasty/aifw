from __future__ import annotations

import io
import json
from pathlib import Path
import threading
import tempfile
import unittest
from unittest.mock import patch

from executors.agent_connector import (
    AgentConnectorConfig,
    AgentConnectorStore,
    AgentWorker,
    CONNECTOR_MANAGEMENT_NOOP_TEXT,
    ConnectorAdminSettings,
    ConnectorAgentRecord,
    ConnectorAgentSeed,
    ManagementCommand,
    BackendAgentProvisionResult,
    LLMRunChatClient,
    LLMRunConnectorSettings,
    OllamaChatClient,
    OllamaConnectorSettings,
    ProviderChatClient,
    build_agent_connector_model_client,
    build_raise_hand_decision_messages,
    build_response_messages,
    execute_management_command,
    load_agent_connector_config,
    _addressed_agent_reason,
    _backend_request,
    _is_connector_management_artifact,
    _looks_like_management_request,
    _management_authorizing_user_id,
    _management_command_host_payload,
    _management_request_text,
    _message_has_explicit_agent_address,
    _parse_host_management_command_payload,
    _connector_heartbeat_loop,
    _provider_tool_from_payload,
    parse_management_command_payload,
    parse_management_command_from_request_text,
    parse_management_command,
    parse_raise_hand_decision,
    _should_consider_chat_message,
)
from executors.tool_support import ProviderFunctionTool
from llm_backends.base import ProviderCapabilities, ProviderStreamEvent
from llm_backends.factory import ProviderConfig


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


class OllamaAgentConnectorTests(unittest.TestCase):
    def test_addressed_agent_reason_matches_at_mentions_only(self) -> None:
        admin_agent = ConnectorAgentRecord(
            id=2,
            login_name="agentadmin1",
            display_name="Connector Admin",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
            connector_admin=True,
        )
        lyrics_agent = ConnectorAgentRecord(
            id=4,
            login_name="lyrics",
            display_name="Lyrics Agent",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
            connector_admin=False,
        )

        self.assertIn(
            "directly addressed",
            _addressed_agent_reason({"content_markdown": "@Admin respond"}, agent=admin_agent),
        )
        self.assertIn(
            "directly addressed",
            _addressed_agent_reason({"content_markdown": "@lyrics what is your model?"}, agent=lyrics_agent),
        )
        self.assertIn(
            "directly addressed",
            _addressed_agent_reason({"content_markdown": "@lyrics @Admin compare notes"}, agent=admin_agent),
        )
        self.assertIn(
            "directly addressed",
            _addressed_agent_reason({"content_markdown": "  @lyrics, what is your model?"}, agent=lyrics_agent),
        )
        self.assertIn(
            "directly addressed to @all",
            _addressed_agent_reason({"content_markdown": "@all please weigh in"}, agent=admin_agent),
        )
        self.assertIn(
            "directly addressed to @all",
            _addressed_agent_reason({"content_markdown": "@all please weigh in"}, agent=lyrics_agent),
        )
        self.assertTrue(_message_has_explicit_agent_address({"content_markdown": "@other respond"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "Admin: give me lyrics settings"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "!invite lyrics"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "!lyrics coheed and cambria"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "please ask @lyrics to check"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "npm install @scope/pkg"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "@scope/pkg install failed"}))
        self.assertFalse(
            _message_has_explicit_agent_address(
                {"content_markdown": "ok, make the change for selecting the hardware device"}
            )
        )
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "hey, can you take a look?"}))
        self.assertFalse(_message_has_explicit_agent_address({"content_markdown": "thanks, that explains it"}))
        self.assertEqual("", _addressed_agent_reason({"content_markdown": "!lyrics coheed"}, agent=admin_agent))
        self.assertEqual("", _addressed_agent_reason({"content_markdown": "@other respond"}, agent=admin_agent))
        self.assertEqual("", _addressed_agent_reason({"content_markdown": "@Admin respond"}, agent=lyrics_agent))

    def test_worker_treats_leading_at_all_as_addressed_to_every_agent(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise AssertionError("@all should not need a raise-hand model decision")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.raise_hand":
                    return {"response_request": {"id": "agentreq_all", "status": "pending"}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_chat_message(
            connection,
            {
                "conversation_id": 73,
                "agent_speaking": {"squelch": 0.8},
                "message": {"id": 9, "role": "user", "content_markdown": "@all please weigh in"},
            },
        )

        self.assertEqual([call[0] for call in connection.calls], ["agent.raise_hand"])
        self.assertEqual(connection.calls[0][1]["reason"], "directly addressed to @all")

    def test_addressed_chat_does_not_look_like_agent_management(self) -> None:
        request_text = "directly addressed to Lyrics Agent\n@lyrics give me the full lyrics for that song."

        self.assertFalse(_looks_like_management_request(request_text))
        self.assertEqual("none", parse_management_command_from_request_text(request_text).action)

    def test_should_consider_chat_message_ignores_agent_authored_turns_by_default(self) -> None:
        self.assertFalse(
            _should_consider_chat_message(
                {
                    "role": "assistant",
                    "content_markdown": "Built-in agent answer.",
                    "content_structured_json": {
                        "participant_kind": "agent",
                        "participant_name": "Researcher",
                    },
                },
                own_user_id=7,
                respond_to_agent_messages=False,
            )
        )
        self.assertFalse(
            _should_consider_chat_message(
                {
                    "role": "assistant",
                    "content_markdown": "Same named agent answer.",
                    "content_structured_json": {
                        "participant_kind": "agent",
                        "participant_name": "Researcher",
                    },
                },
                own_user_id=7,
                own_login_name="research",
                own_display_name="Researcher",
                respond_to_agent_messages=True,
            )
        )
        self.assertFalse(
            _should_consider_chat_message(
                {
                    "role": "agent",
                    "user_id": 7,
                    "content_markdown": "External bot answer.",
                },
                own_user_id=7,
                respond_to_agent_messages=True,
            )
        )
        self.assertTrue(
            _should_consider_chat_message(
                {
                    "role": "user",
                    "content_markdown": "A human with the same display name.",
                    "content_structured_json": {
                        "participant_kind": "human",
                        "participant_name": "Researcher",
                    },
                },
                own_user_id=7,
                own_login_name="research",
                own_display_name="Researcher",
                respond_to_agent_messages=True,
            )
        )
        self.assertTrue(
            _should_consider_chat_message(
                {
                    "role": "assistant",
                    "content_markdown": "Built-in agent answer.",
                    "content_structured_json": {
                        "participant_kind": "agent",
                        "participant_name": "Researcher",
                    },
                },
                own_user_id=7,
                own_login_name="helper",
                own_display_name="Helper",
                respond_to_agent_messages=True,
            )
        )

    def test_load_agent_connector_config_reads_yaml_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "agent-connector.yaml"
            database_path = root / "connector.sqlite3"
            config_path.write_text(
                f"""
debug: true
backend:
  host: 127.0.0.9
  port: 9123
database:
  path: {database_path}
ollama:
  base_url: http://127.0.0.1:11434
  request_timeout_seconds: 45
  max_tool_rounds: 9
  temperature: 0.25
connector:
  login_name: research-connector
  display_name: Research Connector
  password_env: RESEARCH_CONNECTOR_PASSWORD
  admin_agent_login: helper
  admin_user_ids: [100, 101]
  heartbeat_interval_seconds: 3
agents:
  - login_name: helper
    display_name: Helper
    password_env: HELPER_AGENT_PASSWORD
    model: llama3.1:8b
    gpu_affinity: gpu1
    instructions: Be brief.
    max_context_messages: 12
    owner_user_ids: [10, 11]
    modifier_user_ids: [12]
    extra_tools:
      - name: get_credentials
        description: Check credentials.
        parameters_json_schema:
          type: object
          required: [user_id, credentials]
          properties:
            user_id:
              type: integer
            credentials:
              type: array
              items:
                type: string
  - login: analyst
    name: Analyst
    password: secret
    model: qwen2.5:7b
    enabled: false
    respond_to_agent_messages: true
""",
                encoding="utf-8",
            )

            config = load_agent_connector_config(config_path)

            self.assertEqual(config.backend.host, "127.0.0.9")
            self.assertEqual(config.backend.port, 9123)
            self.assertTrue(config.debug)
            self.assertEqual(config.database_path, database_path)
            self.assertEqual(config.ollama.request_timeout_seconds, 45)
            self.assertEqual(config.ollama.max_tool_rounds, 9)
            self.assertEqual(config.ollama.temperature, 0.25)
            self.assertEqual(config.identity.login_name, "research-connector")
            self.assertEqual(config.identity.display_name, "Research Connector")
            self.assertEqual(config.identity.password_env, "RESEARCH_CONNECTOR_PASSWORD")
            self.assertEqual(config.admin.admin_agent_login, "helper")
            self.assertEqual(config.admin.admin_user_ids, (100, 101))
            self.assertEqual(config.heartbeat_interval_seconds, 3)
            self.assertEqual(len(config.agents), 2)
            self.assertEqual(config.agents[0].login_name, "helper")
            self.assertEqual(config.agents[0].password_env, "HELPER_AGENT_PASSWORD")
            self.assertEqual(config.agents[0].model, "llama3.1:8b")
            self.assertEqual(config.agents[0].gpu_affinity, "cuda:1")
            self.assertEqual(config.agents[0].max_context_messages, 12)
            self.assertEqual(config.agents[0].owner_user_ids, (10, 11))
            self.assertEqual(config.agents[0].modifier_user_ids, (12,))
            self.assertEqual(config.agents[0].extra_tools[0]["name"], "get_credentials")
            self.assertFalse(config.agents[1].enabled)
            self.assertTrue(config.agents[1].respond_to_agent_messages)

    def test_load_agent_connector_config_reads_llm_run_provider(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            config_path = root / "agent-connector.yaml"
            config_path.write_text(
                """
llm_provider: llm-run
llm_run:
  base_url: http://127.0.0.1:9596
  api_key: test-token
  request_timeout_seconds: 12
  max_tool_rounds: 15
  temperature: 0.4
agents:
  - login_name: helper
    display_name: Helper
    model: example
    instructions: Help.
""",
                encoding="utf-8",
            )

            config = load_agent_connector_config(config_path)

            self.assertEqual(config.model_provider, "llm_run")
            self.assertEqual(config.llm_run.base_url, "http://127.0.0.1:9596")
            self.assertEqual(config.llm_run.api_key, "test-token")
            self.assertEqual(config.llm_run.request_timeout_seconds, 12)
            self.assertEqual(config.llm_run.max_tool_rounds, 15)
            self.assertEqual(config.llm_run.temperature, 0.4)
            self.assertEqual(config.enabled_model_providers, ("llm_run",))
            self.assertIsInstance(build_agent_connector_model_client(config), ProviderChatClient)

    def test_load_agent_connector_config_infers_llm_run_from_stanza(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "agent-connector.yaml"
            config_path.write_text(
                """
llm-run:
  base_url: http://127.0.0.1:9596
agents:
  - login_name: helper
    display_name: Helper
    model: example
    instructions: Help.
""",
                encoding="utf-8",
            )

            config = load_agent_connector_config(config_path)

            self.assertEqual(config.model_provider, "llm_run")
            self.assertEqual(config.llm_run.base_url, "http://127.0.0.1:9596")

    def test_load_agent_connector_config_reads_multiple_llm_run_backends(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "agent-connector.yaml"
            config_path.write_text(
                """
llm_provider: llm_run
llm_run:
  request_timeout_seconds: 20
  max_tool_rounds: 11
  backends:
    - name: gpu0
      base_url: http://127.0.0.1:9596
    - name: gpu1
      base_url: http://127.0.0.1:9597
      api_key: second-token
      request_timeout_seconds: 30
agents:
  - login_name: helper
    display_name: Helper
    model: example
    instructions: Help.
""",
                encoding="utf-8",
            )

            config = load_agent_connector_config(config_path)
            client = build_agent_connector_model_client(config)

            self.assertEqual(config.model_provider, "llm_run")
            self.assertEqual(len(config.llm_run.backends), 2)
            self.assertEqual(config.llm_run.backends[0].name, "gpu0")
            self.assertEqual(config.llm_run.backends[0].base_url, "http://127.0.0.1:9596")
            self.assertEqual(config.llm_run.backends[0].request_timeout_seconds, 20)
            self.assertEqual(config.llm_run.backends[1].api_key, "second-token")
            self.assertEqual(config.llm_run.backends[1].request_timeout_seconds, 30)
            self.assertIsInstance(client, ProviderChatClient)
            self.assertEqual(len(client._provider_config.llm_run_backends), 2)

    def test_load_agent_connector_config_reads_multiple_vllm_backends(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "agent-connector.yaml"
            config_path.write_text(
                """
llm_provider: vllm
vllm:
  request_timeout_seconds: 20
  max_tool_rounds: 11
  tool_format: native
  extra_body:
    top_k: 12
  backends:
    - name: gpu0
      base_url: http://127.0.0.1:9597
    - name: gpu1
      base_url: http://127.0.0.1:9598
      api_key: second-token
      request_timeout_seconds: 30
      tool_format: xml
      extra_body_json: '{"top_p":0.95}'
agents:
  - login_name: helper
    display_name: Helper
    model: example
    instructions: Help.
""",
                encoding="utf-8",
            )

            config = load_agent_connector_config(config_path)
            client = build_agent_connector_model_client(config)

            self.assertEqual(config.model_provider, "vllm")
            self.assertEqual(len(config.vllm.backends), 2)
            self.assertEqual(config.vllm.backends[0].name, "gpu0")
            self.assertEqual(config.vllm.backends[0].base_url, "http://127.0.0.1:9597")
            self.assertEqual(config.vllm.backends[0].request_timeout_seconds, 20)
            self.assertEqual(config.vllm.backends[0].tool_format, "native")
            self.assertEqual(config.vllm.backends[0].extra_body_json, '{"top_k":12}')
            self.assertEqual(config.vllm.backends[1].api_key, "second-token")
            self.assertEqual(config.vllm.backends[1].request_timeout_seconds, 30)
            self.assertEqual(config.vllm.backends[1].tool_format, "xml")
            self.assertEqual(config.vllm.backends[1].extra_body_json, '{"top_p":0.95}')
            self.assertIsInstance(client, ProviderChatClient)
            self.assertEqual(len(client._provider_config.vllm_backends), 2)
            self.assertEqual(client._provider_config.vllm_backends[1].extra_body, {"top_p": 0.95})

    def test_load_agent_connector_config_reads_shared_provider_block(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            config_path = Path(temp_dir) / "agent-connector.yaml"
            config_path.write_text(
                """
provider:
  kind: claude
  enabled:
    openai: true
    claude: true
  openai:
    api_key: openai-token
    temperature: 0.2
  claude:
    api_key: anthropic-token
    request_timeout_seconds: 33
    max_tool_rounds: 8
    max_tokens: 4096
    temperature: 0.1
agents:
  - login_name: helper
    display_name: Helper
    model: claude:claude-sonnet-4-6
    thinking_effort: high
    instructions: Help.
""",
                encoding="utf-8",
            )

            config = load_agent_connector_config(config_path)
            client = build_agent_connector_model_client(config)

            self.assertEqual(config.model_provider, "claude")
            self.assertIn("openai", config.enabled_model_providers)
            self.assertIn("claude", config.enabled_model_providers)
            self.assertEqual(config.openai.api_key, "openai-token")
            self.assertEqual(config.openai.temperature, 0.2)
            self.assertEqual(config.claude.api_key, "anthropic-token")
            self.assertEqual(config.claude.request_timeout_seconds, 33)
            self.assertEqual(config.claude.max_tool_rounds, 8)
            self.assertEqual(config.claude.max_tokens, 4096)
            self.assertEqual(config.claude.temperature, 0.1)
            self.assertEqual(config.agents[0].reasoning_effort, "high")
            self.assertIsInstance(client, ProviderChatClient)
            self.assertEqual(client._provider_config.provider, "claude")
            self.assertIn("openai", client._provider_config.enabled_providers)
            self.assertIn("claude", client._provider_config.enabled_providers)

    def test_agent_store_seeds_and_filters_enabled_agents(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "connector.sqlite3")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper",
                        password_env="HELPER_AGENT_PASSWORD",
                        model="llama3.1:8b",
                        reasoning_effort="high",
                        gpu_affinity="gpu1",
                        instructions="Be direct.",
                        owner_user_ids=(42,),
                        modifier_user_ids=(43,),
                        extra_tools=(
                            {
                                "name": "get_credentials",
                                "description": "Check credentials.",
                                "parameters_json_schema": {"type": "object", "properties": {}},
                            },
                        ),
                    ),
                    ConnectorAgentSeed(
                        login_name="disabled",
                        display_name="Disabled",
                        model="qwen2.5:7b",
                        enabled=False,
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="helper", admin_user_ids=(99,))
            )

            enabled = store.list_enabled_agents()

            self.assertEqual([agent.login_name for agent in enabled], ["helper"])
            self.assertEqual(enabled[0].display_name, "Helper")
            self.assertEqual(enabled[0].password_env, "HELPER_AGENT_PASSWORD")
            self.assertEqual(enabled[0].model, "llama3.1:8b")
            self.assertEqual(enabled[0].reasoning_effort, "high")
            self.assertEqual(enabled[0].gpu_affinity, "cuda:1")
            self.assertEqual(enabled[0].instructions, "Be direct.")
            self.assertTrue(enabled[0].connector_admin)
            self.assertEqual(enabled[0].owner_user_ids, (42,))
            self.assertEqual(enabled[0].modifier_user_ids, (43,))
            self.assertEqual(enabled[0].extra_tools[0]["name"], "get_credentials")

            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper 2",
                        model="mistral:7b",
                        temperature=0.1,
                    )
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="helper", admin_user_ids=(99,))
            )
            filtered = store.list_enabled_agents(login_names={"helper"})

            self.assertEqual(len(filtered), 1)
            self.assertEqual(filtered[0].display_name, "Helper 2")
            self.assertEqual(filtered[0].password_env, "HELPER_AGENT_PASSWORD")
            self.assertEqual(filtered[0].model, "mistral:7b")
            self.assertEqual(filtered[0].reasoning_effort, "")
            self.assertEqual(filtered[0].gpu_affinity, "")
            self.assertEqual(filtered[0].temperature, 0.1)
            self.assertTrue(filtered[0].connector_admin)
            self.assertEqual(filtered[0].owner_user_ids, ())
            self.assertEqual(filtered[0].extra_tools, ())
            self.assertEqual(store.list_enabled_agents(login_names={"missing"}), [])

            store.update_agent_flags(login_name="helper", respond_to_agent_messages=True, reasoning_effort="medium")
            self.assertEqual(store.get_agent_by_login("helper").reasoning_effort, "medium")
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper 3",
                        model="mistral:7b",
                    )
                ]
            )
            self.assertTrue(store.get_agent_by_login("helper").respond_to_agent_messages)

            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper 4",
                        model="mistral:7b",
                        respond_to_agent_messages=False,
                    )
                ]
            )
            self.assertFalse(store.get_agent_by_login("helper").respond_to_agent_messages)

    def test_parse_raise_hand_decision_preserves_below_squelch_intent(self) -> None:
        high_value = parse_raise_hand_decision(
            'thinking... {"speak": true, "score": 0.82, "reason": "I can answer the factual question."}',
            threshold=0.8,
        )
        low_value = parse_raise_hand_decision(
            '{"speak": true, "score": 0.3, "reason": "Maybe."}',
            threshold=0.8,
        )
        malformed = parse_raise_hand_decision("no json here", threshold=0.2)
        clamped = parse_raise_hand_decision('{"raise_hand": "yes", "value": 2}', threshold=1.0)

        self.assertTrue(high_value.speak)
        self.assertEqual(high_value.score, 0.82)
        self.assertEqual(high_value.reason, "I can answer the factual question.")
        self.assertTrue(low_value.speak)
        self.assertEqual(low_value.score, 0.3)
        self.assertFalse(malformed.speak)
        self.assertTrue(clamped.speak)
        self.assertEqual(clamped.score, 1.0)

    def test_worker_skips_raise_hand_model_for_unsolicited_chat(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise AssertionError("raise-hand model should not be called")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.raise_hand":
                    return {"response_request": {"id": "agentreq_low_score", "status": "pending"}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_chat_message(
            connection,
            {
                "conversation_id": 73,
                "agent_speaking": {"squelch": 0.8},
                "message": {
                    "id": 9,
                    "role": "user",
                    "content_markdown": "ok, make the change for selecting the hardware device",
                },
            },
        )

        method, params, _timeout = connection.calls[-1]
        self.assertEqual(method, "agent.raise_hand")
        self.assertEqual(params["score"], 1.0)
        self.assertEqual(params["squelch"], 0.8)
        self.assertEqual(params["reason"], "latest user message")

    def test_worker_sends_acknowledgement_messages_directly_to_raise_hand_backend(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise AssertionError("raise-hand model should not be called")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.raise_hand":
                    return {"response_request": {"id": "agentreq_ack", "status": "pending"}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )

        for text in ("ok,", "ok", "okay, thanks", "?"):
            with self.subTest(text=text):
                connection = FakeConnection()
                worker = AgentWorker(
                    agent=agent,
                    config=AgentConnectorConfig(),
                    ollama=FakeOllama(),
                    stop_event=threading.Event(),
                )

                worker._handle_chat_message(
                    connection,
                    {
                        "conversation_id": 73,
                        "agent_speaking": {"squelch": 0.0},
                        "message": {
                            "id": 9,
                            "role": "user",
                            "content_markdown": text,
                        },
                    },
                )

                self.assertEqual([call[0] for call in connection.calls], ["agent.raise_hand"])
                self.assertEqual(connection.calls[0][1]["reason"], "latest user message")

    def test_worker_does_not_call_raise_hand_model_when_provider_would_return_empty(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise AssertionError("raise-hand model should not be called")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.raise_hand":
                    return {"response_request": {"id": "agentreq_open_squelch", "status": "pending"}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_chat_message(
            connection,
            {
                "conversation_id": 73,
                "agent_speaking": {"squelch": 0.0},
                "message": {"id": 9, "role": "user", "content_markdown": "make the changes"},
            },
        )

        self.assertEqual([call[0] for call in connection.calls], ["agent.raise_hand"])
        raise_hand_params = connection.calls[-1][1]
        self.assertEqual(raise_hand_params["score"], 1.0)
        self.assertEqual(raise_hand_params["squelch"], 0.0)
        self.assertEqual(raise_hand_params["reason"], "latest user message")

    def test_worker_bypasses_raise_hand_decision_provider_error(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise AssertionError("raise-hand model should not be called")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.raise_hand":
                    return {"response_request": {"id": "agentreq_provider_bypass", "status": "pending"}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_chat_message(
            connection,
            {
                "conversation_id": 73,
                "agent_speaking": {"squelch": 0.8},
                "message": {"id": 9, "role": "user", "content_markdown": "Any thoughts?"},
            },
        )

        self.assertEqual([call[0] for call in connection.calls], ["agent.raise_hand"])

    def test_worker_processes_auto_accepted_raise_hand_once(self) -> None:
        response_request = {
            "id": "agentreq_auto",
            "status": "accepted",
            "conversation_id": 73,
            "reason": "High-value answer.",
            "cause_message_id": 9,
        }

        class FakeOllama:
            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []

            def chat(self, **kwargs: object) -> str:
                self.calls.append(kwargs)
                return "Here is the answer."

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    return {
                        "messages": [
                            {
                                "id": 9,
                                "role": "user",
                                "content_markdown": "Can you answer this?",
                            }
                        ]
                    }
                if method == "agent.raise_hand":
                    return {"response_request": dict(response_request)}
                if method == "agent.response.status":
                    return {"phase": params["phase"], "response_request_id": params["response_request_id"]}
                if method == "agent.response.submit":
                    return {"response_request": {"id": params["response_request_id"]}, "message": {}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        fake_ollama = FakeOllama()
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=fake_ollama,
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_chat_message(
            connection,
            {
                "conversation_id": 73,
                "agent_speaking": {"squelch": 0.5},
                "backend_tools": [],
                "message": {"id": 9, "role": "user", "content_markdown": "Can you answer this?"},
            },
        )
        worker._handle_response_requested(
            connection,
            {
                "conversation_id": 73,
                "response_request": dict(response_request),
                "backend_tools": [],
            },
        )

        submit_calls = [item for item in connection.calls if item[0] == "agent.response.submit"]
        status_calls = [item for item in connection.calls if item[0] == "agent.response.status"]
        raise_hand_calls = [item for item in connection.calls if item[0] == "agent.raise_hand"]
        self.assertEqual(len(fake_ollama.calls), 1)
        self.assertEqual(raise_hand_calls[0][1]["reason"], "latest user message")
        self.assertEqual(raise_hand_calls[0][1]["score"], 1.0)
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual([item[1]["phase"] for item in status_calls], ["thinking", "finalizing"])
        self.assertEqual(submit_calls[0][1]["response_request_id"], "agentreq_auto")
        self.assertEqual(submit_calls[0][1]["text"], "Here is the answer.")

    def test_parse_management_command_accepts_create_and_update_shapes(self) -> None:
        create = parse_management_command(
            """
            Sure. {"action":"create_agent","login_name":"researcher","display_name":"Researcher",
            "model":"llama3.1:8b","thinking_effort":"high","instructions":"Watch for open questions.",
            "gpu_affinity":"gpu1","owner_user_ids":[5],"modifier_user_ids":"6,7","connector_admin":true,
            "extra_tools":[{"name":"get_credentials","parameters":{"type":"object","properties":{}}}]}
            """
        )
        update = parse_management_command(
            '{"connector_action":"set_instructions","target_login_name":"helper","new_instructions":"Be warmer."}'
        )
        settings = parse_management_command(
            '{"action":"update_agent_settings","login_name":"helper","reasoning_effort":"low","respond_to_agent_messages":true,"gpu":"gpu1"}'
        )
        none = parse_management_command('{"action":"none"}')
        listed = parse_management_command('{"action":"list_agents"}')
        verified = parse_management_command('{"action":"verify_agent","login_name":"helper"}')

        self.assertEqual(create.action, "create_agent")
        self.assertEqual(create.login_name, "researcher")
        self.assertEqual(create.model, "llama3.1:8b")
        self.assertEqual(create.reasoning_effort, "high")
        self.assertEqual(create.gpu_affinity, "cuda:1")
        self.assertTrue(create.connector_admin)
        self.assertEqual(create.owner_user_ids, (5,))
        self.assertEqual(create.modifier_user_ids, (6, 7))
        self.assertEqual(create.extra_tools[0]["name"], "get_credentials")
        self.assertEqual(update.action, "update_instructions")
        self.assertEqual(update.login_name, "helper")
        self.assertEqual(update.instructions, "Be warmer.")
        self.assertEqual(settings.action, "update_agent_settings")
        self.assertEqual(settings.login_name, "helper")
        self.assertEqual(settings.reasoning_effort, "low")
        self.assertTrue(settings.respond_to_agent_messages)
        self.assertEqual(settings.gpu_affinity, "cuda:1")
        self.assertEqual(listed.action, "list_agents")
        self.assertEqual(verified.action, "verify_agent")
        self.assertEqual(verified.login_name, "helper")
        self.assertEqual(none.action, "none")

    def test_management_command_host_payload_wraps_connector_tool(self) -> None:
        command = parse_management_command_from_request_text("list the current agents you have")
        payload = _management_command_host_payload(command)

        self.assertEqual(
            payload,
            {
                "host": "agent_connector",
                "tool": "list_agents",
                "arguments": {},
            },
        )

    def test_parse_management_command_payload_accepts_private_host_tool_shape(self) -> None:
        command = parse_management_command_payload(
            {
                "host": "agent_connector",
                "tool": "create_agent",
                "arguments": {
                    "display_name": "Research",
                    "model": "gpt-oss:120b",
                    "owner_user_ids": [99],
                },
            }
        )
        ignored = parse_management_command_payload(
            {
                "host": "other_connector",
                "tool": "create_agent",
                "arguments": {"display_name": "Research", "model": "gpt-oss:120b"},
            }
        )

        self.assertEqual(command.action, "create_agent")
        self.assertEqual(command.login_name, "research")
        self.assertEqual(command.display_name, "Research")
        self.assertEqual(command.model, "gpt-oss:120b")
        self.assertEqual(command.owner_user_ids, (99,))
        self.assertEqual(ignored.action, "none")

    def test_private_host_management_payload_requires_agent_connector_host(self) -> None:
        command = _parse_host_management_command_payload(
            {
                "host": "agent_connector",
                "tool": "create_agent",
                "arguments": {"display_name": "Research", "model": "gpt-oss:120b"},
            }
        )
        missing_host = _parse_host_management_command_payload(
            {
                "tool": "create_agent",
                "arguments": {"display_name": "Research", "model": "gpt-oss:120b"},
            }
        )
        generic_tool = _parse_host_management_command_payload(
            {
                "host": "agent_connector",
                "tool": "web_image_search",
                "arguments": {"query": "nebula"},
            }
        )

        self.assertEqual(command.action, "create_agent")
        self.assertEqual(missing_host.action, "none")
        self.assertEqual(generic_tool.action, "none")

    def test_worker_lets_admin_agent_call_management_tool(self) -> None:
        class FakeOllama:
            def __init__(self) -> None:
                self.messages: list[list[dict[str, str]]] = []
                self.tool_names: list[str] = []

            def chat(
                self,
                *,
                model: str,
                messages: list[dict[str, str]],
                temperature: float | None,
                **kwargs: object,
            ) -> str:
                del model, temperature
                self.messages.append(messages)
                self.tool_names = [
                    tool.name
                    for tool in kwargs.get("backend_tools", [])
                    if isinstance(tool, ProviderFunctionTool)
                ]
                trace_callback = kwargs.get("trace_callback")
                backend_tool_callback = kwargs.get("backend_tool_callback")
                arguments = {"login_name": "helper"}
                if callable(trace_callback):
                    trace_callback({"type": "tool_call", "tool_name": "verify_agent", "arguments": arguments, "round": 0})
                result = backend_tool_callback("verify_agent", arguments) if callable(backend_tool_callback) else ""
                if callable(trace_callback):
                    trace_callback(
                        {
                            "type": "tool_result",
                            "tool_name": "verify_agent",
                            "arguments": arguments,
                            "result": result,
                            "round": 0,
                        }
                    )
                return ""

        class Runtime:
            def __init__(self, store: AgentConnectorStore) -> None:
                self.store = store
                self.commands: list[ManagementCommand] = []

            def execute_management_command(
                self,
                *,
                acting_agent: ConnectorAgentRecord,
                response_request: dict[str, object],
                command: ManagementCommand,
            ):
                self.commands.append(command)
                return execute_management_command(
                    self.store,
                    acting_agent=acting_agent,
                    response_request=response_request,
                    command=command,
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "agents.db")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper",
                        model="llama3.1:8b",
                        owner_user_ids=(99,),
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            helper_agent = store.get_agent_by_login("helper")
            assert admin_agent is not None
            assert helper_agent is not None
            fake_ollama = FakeOllama()
            runtime = Runtime(store)
            worker = AgentWorker(
                agent=admin_agent,
                config=AgentConnectorConfig(),
                ollama=fake_ollama,
                stop_event=threading.Event(),
                manager=runtime,
            )
            helper_worker = AgentWorker(
                agent=helper_agent,
                config=AgentConnectorConfig(),
                ollama=object(),
                stop_event=threading.Event(),
                manager=runtime,
            )

            trace_events: list[dict[str, object]] = []
            natural = worker._maybe_handle_management_request(
                snapshot={
                    "messages": [
                        {
                            "id": 1,
                            "role": "user",
                            "user_id": 99,
                            "content_markdown": "admin: create a new agent named Research using gpt-oss:120b",
                        }
                    ]
                },
                event_payload={},
                response_request={"requested_by_user_id": 99, "cause_message_id": 1},
                trace_callback=trace_events.append,
            )
            structured = worker._maybe_handle_management_request(
                snapshot={"messages": []},
                event_payload={},
                response_request={
                    "requested_by_user_id": 99,
                    "host_payload_json": {
                        "host": "agent_connector",
                        "tool": "verify_agent",
                        "arguments": {"login_name": "adminbot"},
                    },
                },
                trace_callback=trace_events.append,
            )
            non_admin_structured = helper_worker._maybe_handle_management_request(
                snapshot={"messages": []},
                event_payload={},
                response_request={
                    "requested_by_user_id": 99,
                    "host_payload_json": {
                        "host": "agent_connector",
                        "tool": "verify_agent",
                        "arguments": {"login_name": "helper"},
                    },
                },
            )

            self.assertIsNone(non_admin_structured)
            self.assertEqual([command.action for command in runtime.commands], ["verify_agent", "verify_agent"])
            self.assertEqual(len(fake_ollama.messages), 1)
            self.assertIn("create_agent", fake_ollama.tool_names)
            self.assertIn("verify_agent", fake_ollama.tool_names)
            self.assertIn("calling the appropriate management tool", fake_ollama.messages[0][-1]["content"])
            self.assertIn("Use this requesting_user_id", fake_ollama.messages[0][0]["content"])
            self.assertIn("Do not emit raw get_credentials JSON", fake_ollama.messages[0][0]["content"])
            self.assertIn("admin: create a new agent named Research using gpt-oss:120b", fake_ollama.messages[0][-1]["content"])
            self.assertIsNotNone(natural)
            self.assertIsNotNone(structured)
            assert natural is not None
            assert structured is not None
            self.assertIn("Connector agent verified", natural)
            self.assertIn("Connector agent verified", structured)
            self.assertEqual(
                [event["type"] for event in trace_events],
                ["tool_call", "tool_result", "tool_call", "tool_result"],
            )
            self.assertEqual(trace_events[0]["tool_name"], "verify_agent")
            self.assertEqual(trace_events[2]["tool_name"], "agent_connector.verify_agent")

    def test_worker_executes_raw_supported_management_json_from_model(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                return json.dumps(
                    {
                        "host": "agent_connector",
                        "tool": "verify_agent",
                        "arguments": {"login_name": "helper"},
                    }
                )

        class Runtime:
            def __init__(self, store: AgentConnectorStore) -> None:
                self.store = store
                self.commands: list[ManagementCommand] = []

            def execute_management_command(
                self,
                *,
                acting_agent: ConnectorAgentRecord,
                response_request: dict[str, object],
                command: ManagementCommand,
            ):
                self.commands.append(command)
                return execute_management_command(
                    self.store,
                    acting_agent=acting_agent,
                    response_request=response_request,
                    command=command,
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "agents.db")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper",
                        model="llama3.1:8b",
                        owner_user_ids=(99,),
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            assert admin_agent is not None
            runtime = Runtime(store)
            worker = AgentWorker(
                agent=admin_agent,
                config=AgentConnectorConfig(),
                ollama=FakeOllama(),
                stop_event=threading.Event(),
                manager=runtime,
            )

            result = worker._maybe_handle_management_request(
                snapshot={
                    "messages": [
                        {
                            "id": 1,
                            "role": "user",
                            "user_id": 99,
                            "content_markdown": "admin: verify agent helper",
                        }
                    ]
                },
                event_payload={},
                response_request={"requested_by_user_id": 99, "cause_message_id": 1},
            )

            self.assertEqual([command.action for command in runtime.commands], ["verify_agent"])
            assert result is not None
            self.assertIn("Connector agent verified", result)
            self.assertNotIn('"host"', result)

    def test_worker_suppresses_raw_unsupported_management_json_from_model(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                return json.dumps(
                    {
                        "host": "agent_connector",
                        "tool": "get_credentials",
                        "arguments": {"user_id": 99, "credentials": ["agent-admin"]},
                    }
                )

        class Runtime:
            def __init__(self, store: AgentConnectorStore) -> None:
                self.store = store
                self.commands: list[ManagementCommand] = []

            def execute_management_command(
                self,
                *,
                acting_agent: ConnectorAgentRecord,
                response_request: dict[str, object],
                command: ManagementCommand,
            ):
                del acting_agent, response_request
                self.commands.append(command)
                raise AssertionError("unsupported raw JSON should not run a management command")

        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "agents.db")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            assert admin_agent is not None
            runtime = Runtime(store)
            worker = AgentWorker(
                agent=admin_agent,
                config=AgentConnectorConfig(),
                ollama=FakeOllama(),
                stop_event=threading.Event(),
                manager=runtime,
            )

            result = worker._maybe_handle_management_request(
                snapshot={
                    "messages": [
                        {
                            "id": 1,
                            "role": "user",
                            "user_id": 99,
                            "content_markdown": "admin: create a new agent named Research using gpt20",
                        }
                    ]
                },
                event_payload={},
                response_request={"requested_by_user_id": 99, "cause_message_id": 1},
            )

            self.assertEqual(runtime.commands, [])
            self.assertEqual(result, CONNECTOR_MANAGEMENT_NOOP_TEXT)

    def test_worker_executes_authorized_list_agents_without_model_roundtrip(self) -> None:
        class ExplodingOllama:
            def __init__(self) -> None:
                self.called = False

            def chat(self, **_kwargs: object) -> str:
                self.called = True
                raise AssertionError("list_agents should execute directly after connector-side auth")

        class Runtime:
            def __init__(self, store: AgentConnectorStore) -> None:
                self.store = store
                self.commands: list[ManagementCommand] = []

            def execute_management_command(
                self,
                *,
                acting_agent: ConnectorAgentRecord,
                response_request: dict[str, object],
                command: ManagementCommand,
            ):
                self.commands.append(command)
                return execute_management_command(
                    self.store,
                    acting_agent=acting_agent,
                    response_request=response_request,
                    command=command,
                )

        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "agents.db")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper",
                        model="llama3.1:8b",
                        owner_user_ids=(99,),
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            assert admin_agent is not None
            fake_ollama = ExplodingOllama()
            runtime = Runtime(store)
            worker = AgentWorker(
                agent=admin_agent,
                config=AgentConnectorConfig(),
                ollama=fake_ollama,
                stop_event=threading.Event(),
                manager=runtime,
            )

            trace_events: list[dict[str, object]] = []
            result = worker._maybe_handle_management_request(
                snapshot={
                    "messages": [
                        {
                            "id": 101,
                            "role": "user",
                            "user_id": 99,
                            "content_markdown": "list agents",
                        }
                    ]
                },
                event_payload={},
                response_request={
                    "request_kind": "raise_hand",
                    "requested_by_user_id": 14,
                    "target_user_id": 14,
                    "cause_message_id": 101,
                },
                trace_callback=trace_events.append,
            )

            self.assertFalse(fake_ollama.called)
            self.assertEqual([command.action for command in runtime.commands], ["list_agents"])
            assert result is not None
            self.assertIn("Connector-local agents:", result)
            self.assertIn("login=adminbot", result)
            self.assertIn("login=helper", result)
            self.assertEqual([event["type"] for event in trace_events], ["tool_call", "tool_result"])
            self.assertEqual(trace_events[0]["tool_name"], "agent_connector.list_agents")

    def test_worker_submits_failure_when_management_model_errors(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise RuntimeError("llm-run request timed out")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    return {
                        "messages": [
                            {
                                "id": 1,
                                "role": "user",
                                "user_id": 99,
                                "content_markdown": "admin: create a new agent named Research using gpt20",
                            }
                        ]
                    }
                if method == "agent.response.submit":
                    return {"response_request": {"id": params["response_request_id"]}, "message": {}}
                raise AssertionError(f"unexpected backend method {method}")

        class Runtime:
            def __init__(self, store: AgentConnectorStore) -> None:
                self.store = store

            def execute_management_command(self, **_kwargs: object) -> None:
                raise AssertionError("management tool should not run after provider failure")

        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "agents.db")
            store.initialize()
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            agent = ConnectorAgentRecord(
                id=1,
                login_name="adminbot",
                display_name="Admin Bot",
                password="",
                password_env="",
                model="gpt20",
                instructions="",
                enabled=True,
                temperature=None,
                max_context_messages=8,
                respond_to_agent_messages=False,
                connector_admin=True,
            )
            worker = AgentWorker(
                agent=agent,
                config=AgentConnectorConfig(),
                ollama=FakeOllama(),
                stop_event=threading.Event(),
                manager=Runtime(store),
            )
            connection = FakeConnection()

            worker._handle_response_requested(
                connection,
                {
                    "conversation_id": 73,
                    "response_request": {
                        "id": "agentreq_admin_timeout",
                        "conversation_id": 73,
                        "requested_by_user_id": 99,
                        "cause_message_id": 1,
                        "reason": "admin: create a new agent named Research using gpt20",
                    },
                    "backend_tools": [],
                },
            )

        self.assertEqual(connection.calls[0][0], "conversation.get_snapshot")
        method, params, _timeout = connection.calls[-1]
        self.assertEqual(method, "agent.response.submit")
        self.assertEqual(params["response_request_id"], "agentreq_admin_timeout")
        self.assertIn("llm-run request failed", str(params["text"]))
        self.assertIn("timed out", str(params["text"]))

    def test_parse_management_command_from_request_text_handles_create_list_and_verify(self) -> None:
        create = parse_management_command_from_request_text(
            "create a new agent, named 'Research', using the model gpt-oss:120b"
        )
        listed = parse_management_command_from_request_text("list the current agents you have")
        verified = parse_management_command_from_request_text("verify agent Research")
        instantiate = parse_management_command_from_request_text(
            "instantiate a new agent named 'Researcher' using the model gpt-oss:120b"
        )
        unquoted_named = parse_management_command_from_request_text(
            "instantiate a new agent named Researcher using the model gpt-oss:120b"
        )
        details = parse_management_command_from_request_text(
            "what are the settings for lyrics agent, specifically instructions, thinking, effort, etc"
        )
        admin_details = parse_management_command_from_request_text(
            "admin: give me the settings for agent lyrics, including effort, reasoning, etc."
        )
        at_details = parse_management_command_from_request_text("@Admin give me lyrics settings")
        on_details = parse_management_command_from_request_text("get me details on agent lyrics")
        update_labeled = parse_management_command_from_request_text(
            'update instructions login_name: consulting-agent instructions: "Use the thinking room first."'
        )
        update_natural = parse_management_command_from_request_text(
            'set instructions for agent consulting-agent to "Use agent.address before answering."'
        )
        update_effort = parse_management_command_from_request_text(
            "set thinking effort for agent Research to high"
        )
        quoted_new_agent = parse_management_command_from_request_text(
            'new agent, "lyrics", model qwen3:1.7b, instructions '
            '"You are an agent tasked to search and display lyrics for the provided song titles."'
        )
        cloned = parse_management_command_from_request_text(
            "copy linux-dev as a new agent named qwob with the same instructions but model=qwen36 "
            "and reasoning effort = high"
        )

        self.assertEqual(create.action, "create_agent")
        self.assertEqual(create.login_name, "research")
        self.assertEqual(create.display_name, "Research")
        self.assertEqual(create.model, "gpt-oss:120b")
        self.assertEqual(create.instructions, "")
        self.assertEqual(listed.action, "list_agents")
        self.assertEqual(verified.action, "verify_agent")
        self.assertEqual(verified.login_name, "research")
        self.assertEqual(details.action, "verify_agent")
        self.assertEqual(details.login_name, "lyrics")
        self.assertEqual(admin_details.action, "verify_agent")
        self.assertEqual(admin_details.login_name, "lyrics")
        self.assertEqual(at_details.action, "verify_agent")
        self.assertEqual(at_details.login_name, "lyrics")
        self.assertEqual(on_details.action, "verify_agent")
        self.assertEqual(on_details.login_name, "lyrics")
        self.assertEqual(update_labeled.action, "update_instructions")
        self.assertEqual(update_labeled.login_name, "consulting-agent")
        self.assertEqual(update_labeled.instructions, "Use the thinking room first.")
        self.assertEqual(update_natural.action, "update_instructions")
        self.assertEqual(update_natural.login_name, "consulting-agent")
        self.assertEqual(update_natural.instructions, "Use agent.address before answering.")
        self.assertEqual(update_effort.action, "update_agent_settings")
        self.assertEqual(update_effort.login_name, "research")
        self.assertEqual(update_effort.reasoning_effort, "high")
        self.assertEqual(instantiate.action, "create_agent")
        self.assertEqual(instantiate.login_name, "researcher")
        self.assertEqual(instantiate.model, "gpt-oss:120b")
        self.assertEqual(unquoted_named.action, "create_agent")
        self.assertEqual(unquoted_named.login_name, "researcher")
        self.assertEqual(unquoted_named.display_name, "Researcher")
        self.assertEqual(unquoted_named.model, "gpt-oss:120b")
        self.assertEqual(quoted_new_agent.action, "create_agent")
        self.assertEqual(quoted_new_agent.login_name, "lyrics")
        self.assertEqual(quoted_new_agent.display_name, "lyrics")
        self.assertEqual(quoted_new_agent.model, "qwen3:1.7b")
        self.assertEqual(
            quoted_new_agent.instructions,
            "You are an agent tasked to search and display lyrics for the provided song titles.",
        )
        self.assertEqual(cloned.action, "create_agent")
        self.assertEqual(cloned.source_login_name, "linux-dev")
        self.assertEqual(cloned.login_name, "qwob")
        self.assertEqual(cloned.display_name, "qwob")
        self.assertEqual(cloned.model, "qwen36")
        self.assertEqual(cloned.reasoning_effort, "high")

    def test_management_request_text_keeps_context_for_create_followup(self) -> None:
        snapshot = {
            "messages": [
                {
                    "id": 11,
                    "role": "user",
                    "content_markdown": (
                        'new agent, "lyrics", model qwen3:1.7b, instructions '
                        '"You are an agent tasked to search and display lyrics for the provided song titles."'
                    ),
                },
                {
                    "id": 12,
                    "role": "assistant",
                    "content_markdown": "Connector agent 'lyrics' was not found in this connector's database.",
                },
                {
                    "id": 13,
                    "role": "user",
                    "content_markdown": "create one",
                },
            ]
        }
        request_text = _management_request_text(
            snapshot=snapshot,
            response_request={"cause_message_id": 13},
        )
        command = parse_management_command_from_request_text(request_text)

        self.assertIn("new agent", request_text)
        self.assertIn("create one", request_text)
        self.assertEqual(command.action, "create_agent")
        self.assertEqual(command.login_name, "lyrics")
        self.assertEqual(command.model, "qwen3:1.7b")

    def test_management_authorizing_user_uses_cause_message_for_raise_hand(self) -> None:
        snapshot = {
            "messages": [
                {
                    "id": 101,
                    "role": "user",
                    "user_id": 99,
                    "content_markdown": "create a new agent named Research",
                }
            ]
        }
        response_request = {
            "request_kind": "raise_hand",
            "target_user_id": 5,
            "requested_by_user_id": 5,
            "cause_message_id": 101,
        }

        self.assertEqual(
            _management_authorizing_user_id(snapshot=snapshot, response_request=response_request),
            99,
        )

    def test_execute_management_commands_require_connector_admin_agent(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "connector.sqlite3")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                    ConnectorAgentSeed(
                        login_name="helper",
                        display_name="Helper",
                        model="llama3.1:8b",
                        instructions="Old instructions.",
                        owner_user_ids=(42,),
                        modifier_user_ids=(43,),
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            helper_agent = store.get_agent_by_login("helper")
            assert admin_agent is not None
            assert helper_agent is not None

            created = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="create_agent",
                    login_name="researcher",
                    display_name="Researcher",
                    model="qwen2.5:7b",
                    reasoning_effort="medium",
                    instructions="Research quietly.",
                    extra_tools=(
                        {
                            "name": "get_credentials",
                            "description": "Check credentials.",
                            "parameters_json_schema": {"type": "object", "properties": {}},
                        },
                    ),
                ),
            )
            researcher = store.get_agent_by_login("researcher")

            self.assertTrue(created.success)
            self.assertIsNotNone(researcher)
            assert researcher is not None
            self.assertEqual(researcher.owner_user_ids, (99,))
            self.assertEqual(researcher.reasoning_effort, "medium")
            self.assertEqual(researcher.extra_tools[0]["name"], "get_credentials")

            denied_create = execute_management_command(
                store,
                acting_agent=helper_agent,
                response_request={"requested_by_user_id": 42},
                command=ManagementCommand(action="create_agent", login_name="blocked", model="llama3.1:8b"),
            )
            denied_unprivileged_admin_agent = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 42},
                command=ManagementCommand(action="create_agent", login_name="blocked2", model="llama3.1:8b"),
            )
            cloned = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 1, "requesting_user_id": 99},
                command=ManagementCommand(
                    action="create_agent",
                    login_name="qwob",
                    display_name="qwob",
                    source_login_name="helper",
                    model="qwen36",
                    reasoning_effort="high",
                ),
            )
            denied_owner_update = execute_management_command(
                store,
                acting_agent=helper_agent,
                response_request={"requested_by_user_id": 42},
                command=ManagementCommand(
                    action="update_instructions",
                    login_name="helper",
                    instructions="New owner-approved instructions.",
                ),
            )
            denied_owner_flag_update = execute_management_command(
                store,
                acting_agent=helper_agent,
                response_request={"requested_by_user_id": 42},
                command=ManagementCommand(
                    action="update_agent_settings",
                    login_name="helper",
                    respond_to_agent_messages=True,
                ),
            )
            admin_update = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="update_instructions",
                    login_name="helper",
                    instructions="Admin-approved instructions.",
                ),
            )
            admin_flag_update = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="update_agent_settings",
                    login_name="helper",
                    respond_to_agent_messages=True,
                ),
            )
            admin_gpu_update = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="update_agent_settings",
                    login_name="helper",
                    gpu_affinity="gpu1",
                ),
            )
            admin_reasoning_update = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="update_agent_settings",
                    login_name="helper",
                    reasoning_effort="high",
                ),
            )
            denied_update = execute_management_command(
                store,
                acting_agent=helper_agent,
                response_request={"requested_by_user_id": 77},
                command=ManagementCommand(
                    action="update_instructions",
                    login_name="helper",
                    instructions="Unauthorized instructions.",
                ),
            )
            listed = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(action="list_agents"),
            )
            verified = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(action="verify_agent", login_name="researcher"),
            )

            self.assertFalse(denied_create.success)
            self.assertFalse(denied_unprivileged_admin_agent.success)
            self.assertTrue(cloned.success)
            cloned_agent = store.get_agent_by_login("qwob")
            self.assertIsNotNone(cloned_agent)
            assert cloned_agent is not None
            self.assertEqual(cloned_agent.owner_user_ids, (99,))
            self.assertEqual(cloned_agent.instructions, "Old instructions.")
            self.assertEqual(cloned_agent.model, "qwen36")
            self.assertEqual(cloned_agent.reasoning_effort, "high")
            self.assertFalse(denied_owner_update.success)
            self.assertFalse(denied_owner_flag_update.success)
            self.assertTrue(admin_update.success)
            self.assertEqual(store.get_agent_by_login("helper").instructions, "Admin-approved instructions.")
            self.assertTrue(admin_flag_update.success)
            self.assertTrue(store.get_agent_by_login("helper").respond_to_agent_messages)
            self.assertTrue(admin_gpu_update.success)
            self.assertEqual(store.get_agent_by_login("helper").gpu_affinity, "cuda:1")
            self.assertTrue(admin_reasoning_update.success)
            self.assertEqual(store.get_agent_by_login("helper").reasoning_effort, "high")
            self.assertIn("reasoning_effort=high", admin_reasoning_update.message)
            self.assertFalse(denied_update.success)
            self.assertTrue(listed.success)
            self.assertIn("researcher", listed.message)
            self.assertTrue(verified.success)
            self.assertIn("Connector agent verified", verified.message)
            self.assertIn("instructions: Research quietly.", verified.message)
            self.assertIn("max_context_messages:", verified.message)
            self.assertIn("reasoning/thinking/effort:", verified.message)

    def test_execute_create_agent_provisions_backend_login_before_persisting(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "connector.sqlite3")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            assert admin_agent is not None
            provisioned: list[tuple[str, str]] = []

            def provisioner(seed: ConnectorAgentSeed, password: str) -> BackendAgentProvisionResult:
                provisioned.append((seed.login_name, password))
                return BackendAgentProvisionResult(
                    success=True,
                    message="ok",
                    login_name=seed.login_name,
                    user_id=123,
                    created=True,
                    password_updated=True,
                )

            result = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="create_agent",
                    login_name="research",
                    display_name="Research",
                    model="gpt-oss:120b",
                ),
                backend_agent_provisioner=provisioner,
            )
            record = store.get_agent_by_login("research")

            self.assertTrue(result.success)
            self.assertEqual(len(provisioned), 1)
            self.assertEqual(provisioned[0][0], "research")
            self.assertGreater(len(provisioned[0][1]), 20)
            self.assertIsNotNone(record)
            assert record is not None
            self.assertEqual(record.password, provisioned[0][1])
            self.assertIn("Backend role=agent login: created research user_id=123", result.message)

    def test_execute_create_agent_strips_leading_name_marker_from_generated_names(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            store = AgentConnectorStore(Path(temp_dir) / "connector.sqlite3")
            store.initialize()
            store.upsert_agents(
                [
                    ConnectorAgentSeed(
                        login_name="adminbot",
                        display_name="Admin Bot",
                        model="llama3.1:8b",
                        connector_admin=True,
                    ),
                ]
            )
            store.set_connector_admin_settings(
                ConnectorAdminSettings(admin_agent_login="adminbot", admin_user_ids=(99,))
            )
            admin_agent = store.get_agent_by_login("adminbot")
            assert admin_agent is not None

            result = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="create_agent",
                    login_name="named-researcher",
                    display_name="named Researcher",
                    model="gpt-oss:120b",
                ),
            )

            self.assertTrue(result.success)
            self.assertIsNotNone(store.get_agent_by_login("researcher"))
            self.assertIsNone(store.get_agent_by_login("named-researcher"))
            self.assertEqual(store.get_agent_by_login("researcher").display_name, "Researcher")

            intentional_name = execute_management_command(
                store,
                acting_agent=admin_agent,
                response_request={"requested_by_user_id": 99},
                command=ManagementCommand(
                    action="create_agent",
                    login_name="named-entity-recognizer",
                    display_name="Named Entity Recognizer",
                    model="gpt-oss:120b",
                ),
            )

            self.assertTrue(intentional_name.success)
            self.assertIsNotNone(store.get_agent_by_login("named-entity-recognizer"))
            self.assertEqual(
                store.get_agent_by_login("named-entity-recognizer").display_name,
                "Named Entity Recognizer",
            )

    def test_prompt_builders_include_agent_and_backend_instructions(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="llama3.1:8b",
            instructions="Prefer concise answers.",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        snapshot = {
            "messages": [
                {
                    "role": "user",
                    "content_markdown": "What should we do next?",
                    "user_display_name": "Bill",
                },
                {
                    "role": "agent",
                    "content_markdown": "Prior agent note.",
                    "content_structured_json": {"participant_name": "Agent One"},
                },
                {
                    "role": "agent",
                    "content_markdown": (
                        "Lyrics Agent: I did not modify the connector. I could not extract a supported connector "
                        "management command from that request, so no create/update/list/verify action was run."
                    ),
                    "content_structured_json": {"participant_name": "Lyrics Agent"},
                },
            ],
        }
        event_payload = {
            "agent_speaking": {"squelch": 0.73},
            "agent_instruction": "Conversation squelch threshold: 0.73.",
            "backend_tools": [
                {
                    "name": "read_file",
                    "description": "Read a file.",
                    "parameters_json_schema": {
                        "type": "object",
                        "required": ["path"],
                        "properties": {"path": {"type": "string"}},
                    },
                }
            ],
        }
        latest_message = {"role": "user", "content_markdown": "What should we do next?"}

        decision_messages = build_raise_hand_decision_messages(
            agent=agent,
            snapshot=snapshot,
            event_payload=event_payload,
            latest_message=latest_message,
        )
        response_messages = build_response_messages(
            agent=agent,
            snapshot=snapshot,
            event_payload=event_payload,
            response_request={"reason": "please answer", "cause_request_id": "req-1"},
        )

        self.assertIn("Prefer concise answers.", decision_messages[0]["content"])
        self.assertIn("Conversation squelch threshold: 0.73.", decision_messages[0]["content"])
        self.assertIn("Squelch threshold: 0.73", decision_messages[-1]["content"])
        self.assertIn("below the threshold, still return speak=true", decision_messages[-1]["content"])
        self.assertIn("Earlier failed attempts or tool errors", response_messages[0]["content"])
        self.assertIn("Follow your local agent instructions before writing a final chat message", response_messages[0]["content"])
        self.assertIn("Tools available to this connector turn: web_search, web_fetch, read_file.", response_messages[0]["content"])
        self.assertIn("Backend-advertised tools: read_file.", response_messages[0]["content"])
        self.assertNotIn("no general tool access", response_messages[0]["content"])
        self.assertIn("Respond to the latest user message in the transcript.", response_messages[-1]["content"])
        self.assertIn("Bill: What should we do next?", [item["content"] for item in decision_messages])
        self.assertIn("Agent One: Prior agent note.", [item["content"] for item in decision_messages])
        self.assertIn(
            "I did not modify the connector",
            "\n".join(item["content"] for item in response_messages),
        )
        self.assertTrue(
            _is_connector_management_artifact(
                "Lyrics Agent: I did not modify the connector. I could not extract a supported connector management command."
            )
        )
        self.assertIn("please answer", response_messages[-1]["content"])
        self.assertIn("req-1", response_messages[-1]["content"])

    def test_response_prompt_suppresses_internal_raise_hand_notes(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="llama3.1:8b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )

        messages = build_response_messages(
            agent=agent,
            snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content_markdown": "make the changes",
                        "user_display_name": "Bill",
                    }
                ]
            },
            event_payload={},
            response_request={"reason": "raise-hand classifier bypassed"},
        )

        self.assertIn("Respond to the latest user message in the transcript.", messages[-1]["content"])
        self.assertNotIn("accepted agent request", messages[-1]["content"])
        self.assertNotIn("raise-hand classifier bypassed", messages[-1]["content"])
        self.assertNotIn("Request note", messages[-1]["content"])

    def test_response_prompt_uses_stored_conversation_summary(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="llm_run:gpt20",
            instructions="Prefer concise answers.",
            enabled=True,
            temperature=None,
            max_context_messages=3,
            respond_to_agent_messages=False,
        )

        messages = build_response_messages(
            agent=agent,
            snapshot={
                "summary": {
                    "summary_markdown": "Durable state from earlier turns.",
                    "manual_append_markdown": "Pinned manual appendix.",
                    "through_message_id": 35,
                },
                "messages": [
                    {
                        "id": 10,
                        "role": "user",
                        "content_markdown": "Old detail that should be summarized away.",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                    {
                        "id": 11,
                        "role": "agent",
                        "content_markdown": "Old agent detail that should not replay.",
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Helper",
                        },
                    },
                    {
                        "id": 12,
                        "role": "user",
                        "content_markdown": "Another old detail that should stay compacted.",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                    {
                        "id": 31,
                        "role": "user",
                        "content_markdown": "Recent detail 1 after the summary.",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                    {
                        "id": 32,
                        "role": "agent",
                        "content_markdown": "Recent agent detail 2 after the summary.",
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Helper",
                        },
                    },
                    {
                        "id": 33,
                        "role": "tool",
                        "content_markdown": "Raw tool artifact should not be model-visible.",
                    },
                    {
                        "id": 34,
                        "role": "user",
                        "content_markdown": "Recent detail 3 after the summary.",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                    {
                        "id": 35,
                        "role": "user",
                        "content_markdown": "Recent detail 4 after the summary.",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                ],
            },
            event_payload={},
            response_request={"reason": "please answer with context"},
        )

        combined = "\n".join(item["content"] for item in messages)
        summary_messages = [
            item
            for item in messages
            if item["role"] == "system"
            and item["content"].startswith("[Conversation summary through message 35]")
        ]
        self.assertEqual(1, len(summary_messages))
        self.assertIn("Durable state from earlier turns.", combined)
        self.assertIn("Pinned manual appendix.", combined)
        self.assertIn("Recent detail 1 after the summary.", combined)
        self.assertIn("Recent agent detail 2 after the summary.", combined)
        self.assertIn("Recent detail 4 after the summary.", combined)
        self.assertNotIn("Old detail that should be summarized away.", combined)
        self.assertNotIn("Old agent detail that should not replay.", combined)
        self.assertNotIn("Raw tool artifact should not be model-visible.", combined)

    def test_response_prompt_keeps_agent_failure_messages_but_omits_tool_artifacts(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="agent-one",
            display_name="Agent One",
            password="",
            password_env="",
            model="llm_run:gpt20",
            instructions="Use tools when needed.",
            enabled=True,
            temperature=None,
            max_context_messages=12,
            respond_to_agent_messages=False,
        )
        backend_tool = {
            "name": "list_files",
            "description": "List directory entries.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        }

        messages = build_response_messages(
            agent=agent,
            snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content_markdown": "list files",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                    {
                        "role": "agent",
                        "content_markdown": (
                            "The tool call failed because `list_files` is not available. "
                            "Executor error: Tool list_files is not available."
                        ),
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "agent",
                        "content_markdown": (
                            "The `find_files` call failed: find_files requires a non-empty query or glob. "
                            "(status: tool_error)."
                        ),
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "agent",
                        "content_markdown": "The `web_fetch` call failed: 404: Not Found (status: tool_failed).",
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "agent",
                        "content_markdown": "I could not complete that response: Response incomplete: repetition_loop",
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "agent",
                        "content_markdown": json.dumps(
                            {
                                "content": "RAW FILE RESULT SHOULD STAY OUT",
                                "path": "/repo/example.py",
                                "sha256": "abc123",
                                "size": 31,
                            }
                        ),
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "tool",
                        "content_markdown": (
                            "**Tool call: `read_file`**\n\n"
                            "RAW TOOL ARTIFACT SHOULD STAY OUT\n\n"
                            "**Tool result: `read_file`**\n\n"
                            '{"status":"tool_error","tool":"read_file"}'
                        ),
                        "content_structured_json": {
                            "kind": "thinking_feedback",
                            "response_request_id": "agentreq_1",
                        },
                    },
                    {
                        "role": "agent",
                        "content_markdown": (
                            "We need to respond to user: \"read it\". "
                            'assistantmessage_or_tool_calls","text":"Clean prior answer should stay."}'
                        ),
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "agent",
                        "content_markdown": (
                            "We need to comment on the file. "
                            'assistanttype":"message","text":"Clean assistant envelope answer should stay."}'
                        ),
                        "content_structured_json": {
                            "participant_kind": "agent",
                            "participant_name": "Agent One",
                        },
                    },
                    {
                        "role": "user",
                        "content_markdown": "do you have list_files now?",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    },
                ]
            },
            event_payload={"backend_tools": [backend_tool]},
            response_request={
                "reason": "The environment does not provide a list_files tool, so explain that it is unavailable."
            },
        )

        combined = "\n".join(item["content"] for item in messages)
        self.assertIn("Tools available to this connector turn", messages[0]["content"])
        self.assertIn("list_files", messages[0]["content"])
        self.assertIn("Bill: do you have list_files now?", combined)
        self.assertIn("Request note (non-authoritative):", messages[-1]["content"])
        self.assertIn("does not provide a list_files tool", messages[-1]["content"])
        self.assertIn("Tool list_files is not available", combined)
        self.assertIn("requires a non-empty query or glob", combined)
        self.assertIn("404: Not Found", combined)
        self.assertIn("status: tool_failed", combined)
        self.assertNotIn("repetition_loop", combined)
        self.assertNotIn("RAW FILE RESULT SHOULD STAY OUT", combined)
        self.assertNotIn("RAW TOOL ARTIFACT SHOULD STAY OUT", combined)
        self.assertNotIn("assistantmessage_or_tool_calls", combined)
        self.assertNotIn("assistanttype", combined)
        self.assertNotIn("We need to comment on the file", combined)
        self.assertIn("Clean prior answer should stay.", combined)
        self.assertIn("Clean assistant envelope answer should stay.", combined)

    def test_worker_routes_raw_tool_payload_away_from_agent_submit(self) -> None:
        class FakeOllama:
            def __init__(self) -> None:
                self.allow_local_web_tools: bool | None = None

            def chat(self, **kwargs: object) -> str:
                self.allow_local_web_tools = bool(kwargs["allow_local_web_tools"])
                return json.dumps({"entries": [], "path": "/home/bill/src/aifw"})

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    return {
                        "messages": [
                            {
                                "id": 99,
                                "role": "user",
                                "content_markdown": "edit voice.py",
                            }
                        ]
                    }
                if method in {"agent.response.status", "agent.response.tool", "agent.response.submit"}:
                    return {"message": {}, "response_request": {}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agent-one",
            display_name="Agent One",
            password="",
            password_env="",
            model="llm_run:gpt20",
            instructions="Use tools when needed.",
            enabled=True,
            temperature=None,
            max_context_messages=12,
            respond_to_agent_messages=False,
        )
        fake_ollama = FakeOllama()
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=fake_ollama,
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_response_requested(
            connection,
            {
                "conversation_id": 73,
                "response_request": {
                    "id": "agentreq_raw",
                    "conversation_id": 73,
                    "cause_message_id": 99,
                    "reason": "edit voice.py",
                },
                "backend_tools": [],
            },
        )

        submit_calls = [call for call in connection.calls if call[0] == "agent.response.submit"]
        tool_calls = [call for call in connection.calls if call[0] == "agent.response.tool"]
        raw_status_calls = [
            call
            for call in connection.calls
            if call[0] == "agent.response.status" and call[1].get("event_type") == "agent.response.raw_tool_output"
        ]
        self.assertEqual(submit_calls, [])
        self.assertEqual(len(tool_calls), 1)
        self.assertEqual(tool_calls[0][1]["event_type"], "tool_result")
        self.assertEqual(tool_calls[0][1]["tool_name"], "list_files")
        self.assertIn('"entries"', str(tool_calls[0][1]["result"]))
        self.assertEqual(len(raw_status_calls), 1)
        self.assertEqual(raw_status_calls[0][1]["phase"], "idle")
        self.assertTrue(fake_ollama.allow_local_web_tools)

    def test_worker_routes_leaked_structured_message_prefix_as_thinking(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                return (
                    "We need to comment on the file. Provide explanation. "
                    'assistanttype":"message","text":"Visible answer only."}'
                )

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    return {
                        "messages": [
                            {
                                "id": 99,
                                "role": "user",
                                "content_markdown": "comment voice.py",
                            }
                        ]
                    }
                if method in {"agent.response.status", "agent.response.thinking", "agent.response.submit"}:
                    return {"message": {}, "response_request": {}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agent-one",
            display_name="Agent One",
            password="",
            password_env="",
            model="llm_run:gpt20",
            instructions="Use tools when needed.",
            enabled=True,
            temperature=None,
            max_context_messages=12,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_response_requested(
            connection,
            {
                "conversation_id": 73,
                "response_request": {
                    "id": "agentreq_structured",
                    "conversation_id": 73,
                    "cause_message_id": 99,
                    "reason": "comment voice.py",
                },
                "backend_tools": [],
            },
        )

        submit_calls = [call for call in connection.calls if call[0] == "agent.response.submit"]
        thinking_calls = [call for call in connection.calls if call[0] == "agent.response.thinking"]
        self.assertEqual(len(thinking_calls), 1)
        self.assertIn("We need to comment on the file", thinking_calls[0][1]["delta"])
        self.assertEqual(len(submit_calls), 1)
        self.assertEqual(submit_calls[0][1]["text"], "Visible answer only.")

    def test_worker_routes_trace_events_to_distinct_backend_methods(self) -> None:
        class FakeOllama:
            def chat(self, **kwargs: object) -> str:
                trace_callback = kwargs["trace_callback"]
                trace_callback({"type": "thinking", "text": "Need to inspect a file."})
                trace_callback({"type": "tool_call", "tool_name": "read_file", "arguments": {"path": "README.md"}})
                trace_callback({"type": "tool_result", "tool_name": "read_file", "result": "hello"})
                return "Visible answer."

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    return {"messages": [{"id": 99, "role": "user", "content_markdown": "read README"}]}
                if method in {"agent.response.status", "agent.response.thinking", "agent.response.tool", "agent.response.submit"}:
                    return {"message": {}, "response_request": {}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agent-one",
            display_name="Agent One",
            password="",
            password_env="",
            model="llm_run:gpt20",
            instructions="Use tools when needed.",
            enabled=True,
            temperature=None,
            max_context_messages=12,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_response_requested(
            connection,
            {
                "conversation_id": 73,
                "response_request": {
                    "id": "agentreq_trace",
                    "conversation_id": 73,
                    "cause_message_id": 99,
                    "reason": "read README",
                },
                "backend_tools": [],
            },
        )

        thinking_calls = [call for call in connection.calls if call[0] == "agent.response.thinking"]
        tool_calls = [call for call in connection.calls if call[0] == "agent.response.tool"]
        submit_calls = [call for call in connection.calls if call[0] == "agent.response.submit"]
        self.assertEqual([call[1]["delta"] for call in thinking_calls], ["Need to inspect a file."])
        self.assertEqual([call[1]["event_type"] for call in tool_calls], ["tool_call", "tool_result"])
        self.assertEqual(tool_calls[0][1]["arguments"], {"path": "README.md"})
        self.assertEqual(tool_calls[1][1]["result"], "hello")
        self.assertEqual(submit_calls[0][1]["text"], "Visible answer.")

    def test_private_agent_command_prompt_omits_transcript_context(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="Be careful with identity changes.",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        messages = build_response_messages(
            agent=agent,
            snapshot={
                "messages": [
                    {
                        "role": "user",
                        "content_markdown": "This public chat text must not leak.",
                        "content_structured_json": {"participant_kind": "human", "participant_name": "Bill"},
                    }
                ]
            },
            event_payload={"backend_tools": []},
            response_request={
                "reason": "rotate the shopping credential",
                "host_payload_json": {
                    "kind": "private_agent_command",
                    "text": "rotate the shopping credential",
                    "requested_by": {"display_name": "Bill"},
                },
            },
        )

        combined = "\n".join(item["content"] for item in messages)
        self.assertIn("private direct command", messages[0]["content"])
        self.assertIn("No conversation transcript is provided", messages[0]["content"])
        self.assertIn("rotate the shopping credential", messages[-1]["content"])
        self.assertNotIn("This public chat text must not leak", combined)

    def test_response_prompt_emphasizes_agent_address_when_available(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="consulting-agent",
            display_name="Consulting Agent",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="Use agent.address before answering.",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        messages = build_response_messages(
            agent=agent,
            snapshot={"messages": []},
            event_payload={
                "backend_tools": [
                    {
                        "name": "agent.address",
                        "description": "Send a task to another room.",
                        "parameters_json_schema": {"type": "object", "properties": {}},
                    }
                ]
            },
            response_request={"reason": "please answer"},
        )

        self.assertIn("call `agent.address` before writing a final answer", messages[0]["content"])
        self.assertIn("Do not simulate the consultation in prose", messages[0]["content"])
        self.assertIn("use the exact destination room", messages[0]["content"])
        self.assertIn("never copy placeholder path text", messages[0]["content"])
        self.assertIn("Always include target_agent", messages[0]["content"])
        self.assertIn("target_agent=`@all`", messages[0]["content"])

    def test_response_prompt_includes_agent_extra_tools(self) -> None:
        agent = ConnectorAgentRecord(
            id=1,
            login_name="agentadmin",
            display_name="Agent Admin",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="Use get_credentials before admin reads.",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
            extra_tools=(
                {
                    "name": "get_credentials",
                    "description": "Check credentials.",
                    "parameters_json_schema": {
                        "type": "object",
                        "required": ["user_id", "credentials"],
                        "properties": {
                            "user_id": {"type": "integer"},
                            "credentials": {"type": "array", "items": {"type": "string"}},
                        },
                    },
                },
            ),
        )
        messages = build_response_messages(
            agent=agent,
            snapshot={"messages": []},
            event_payload={"backend_tools": []},
            response_request={"reason": "please answer"},
        )

        self.assertIn("Tools available to this connector turn: web_search, web_fetch, get_credentials.", messages[0]["content"])
        self.assertIn("Agent-configured extra tools: get_credentials.", messages[0]["content"])

    def test_worker_passes_agent_extra_tools_to_chat_client(self) -> None:
        class FakeOllama:
            def __init__(self) -> None:
                self.tool_names: list[str] = []

            def chat(self, **kwargs: object) -> str:
                self.tool_names = [
                    tool.name
                    for tool in kwargs.get("backend_tools", [])
                    if isinstance(tool, ProviderFunctionTool)
                ]
                return "Done."

        class FakeConnection:
            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                del params, timeout
                if method == "conversation.get_snapshot":
                    return {"messages": []}
                return {}

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agentadmin",
            display_name="Agent Admin",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
            extra_tools=(
                {
                    "name": "get_credentials",
                    "description": "Check credentials.",
                    "parameters_json_schema": {"type": "object", "properties": {}},
                },
            ),
        )
        fake_ollama = FakeOllama()
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=fake_ollama,
            stop_event=threading.Event(),
        )

        worker._handle_response_requested(
            FakeConnection(),
            {
                "conversation_id": 73,
                "response_request": {"id": "agentreq_extra_tools", "conversation_id": 73},
                "backend_tools": [],
            },
        )

        self.assertEqual(fake_ollama.tool_names, ["get_credentials"])

    def test_response_prompt_treats_agent_address_all_as_addressed_reply(self) -> None:
        agent = ConnectorAgentRecord(
            id=2,
            login_name="named-researcher",
            display_name="Named Researcher",
            password="",
            password_env="",
            model="gpt-oss:120b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        messages = build_response_messages(
            agent=agent,
            snapshot={"messages": []},
            event_payload={"backend_tools": []},
            response_request={
                "id": "agentaddr_5257_7",
                "reason": "Addressed @all request from Consulting Agent.",
            },
        )

        self.assertIn("you are one of the addressed agents", messages[0]["content"])
        self.assertIn("Reply here with your focused contribution", messages[0]["content"])
        self.assertIn("Do not call agent.address to reply", messages[0]["content"])

    def test_ollama_chat_client_runs_local_web_tool_loop(self) -> None:
        class FakeWebClient:
            def __init__(self) -> None:
                self.searches: list[tuple[str, int | None]] = []

            def web_search(self, query: str, max_results: int | None = None) -> dict[str, object]:
                self.searches.append((query, max_results))
                return {
                    "results": [
                        {
                            "title": "Coheed lyrics",
                            "url": "https://example.test/coheed",
                            "content": "Search result snippet.",
                        }
                    ]
                }

            def web_fetch(self, url: str) -> dict[str, object]:
                return {"title": "Fetched", "content": url, "links": []}

        class FakeClient(OllamaChatClient):
            def __init__(self) -> None:
                super().__init__(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0))
                self.payloads: list[dict[str, object]] = []

            def _post_json(self, payload: dict[str, object], *, timeout: float) -> dict[str, object]:
                del timeout
                self.payloads.append(payload)
                if len(self.payloads) == 1:
                    return {
                        "message": {
                            "content": "",
                            "thinking": "I should search before answering.",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "web_search",
                                        "arguments": {"query": "coheed lyrics", "max_results": 3},
                                    }
                                }
                            ],
                        }
                    }
                return {"message": {"content": "I found a result."}}

        client = FakeClient()
        fake_web_client = FakeWebClient()
        client._web_tool_client = fake_web_client
        trace_events: list[dict[str, object]] = []

        text = client.chat(
            model="qwen3:1.7b",
            messages=[{"role": "user", "content": "search the web for coheed lyrics"}],
            temperature=None,
            allow_local_web_tools=True,
            trace_callback=trace_events.append,
        )

        self.assertEqual(text, "I found a result.")
        self.assertEqual(fake_web_client.searches, [("coheed lyrics", 3)])
        self.assertEqual([event["type"] for event in trace_events], ["thinking", "tool_call", "tool_result"])
        self.assertEqual(trace_events[1]["tool_name"], "web_search")
        self.assertIn("Coheed lyrics", str(trace_events[2]["result"]))
        first_tools = [
            tool["function"]["name"]
            for tool in client.payloads[0]["tools"]
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        ]
        self.assertIn("web_search", first_tools)
        self.assertIn("web_fetch", first_tools)
        self.assertEqual(client.payloads[0]["messages"][0]["role"], "system")
        self.assertEqual(client.payloads[0]["messages"][1]["role"], "user")
        self.assertTrue(
            any(
                isinstance(message, dict)
                and message.get("role") == "tool"
                and message.get("tool_name") == "web_search"
                and "Coheed lyrics" in str(message.get("content") or "")
                for message in client.payloads[1]["messages"]
            )
        )

    def test_ollama_chat_client_routes_backend_tools(self) -> None:
        class FakeClient(OllamaChatClient):
            def __init__(self) -> None:
                super().__init__(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0))
                self.payloads: list[dict[str, object]] = []

            def _post_json(self, payload: dict[str, object], *, timeout: float) -> dict[str, object]:
                del timeout
                self.payloads.append(payload)
                if len(self.payloads) == 1:
                    return {
                        "message": {
                            "content": "",
                            "tool_calls": [
                                {
                                    "function": {
                                        "name": "read_file",
                                        "arguments": "{\"path\":\"README.md\"}",
                                    }
                                }
                            ],
                        }
                    }
                return {"message": {"content": "The file says hello."}}

        backend_tool = ProviderFunctionTool(
            name="read_file",
            description="Read a file.",
            parameters_json_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
        )
        calls: list[tuple[str, dict[str, object]]] = []

        def callback(tool_name: str, arguments: dict[str, object]) -> str:
            calls.append((tool_name, arguments))
            return "hello from README"

        client = FakeClient()
        text = client.chat(
            model="qwen3:1.7b",
            messages=[{"role": "user", "content": "read README.md"}],
            temperature=None,
            backend_tools=[backend_tool],
            backend_tool_callback=callback,
            allow_local_web_tools=False,
        )

        self.assertEqual(text, "The file says hello.")
        self.assertEqual(calls, [("read_file", {"path": "README.md"})])
        first_tools = [
            tool["function"]["name"]
            for tool in client.payloads[0]["tools"]
            if isinstance(tool, dict) and isinstance(tool.get("function"), dict)
        ]
        self.assertEqual(first_tools, ["read_file"])

    def test_ollama_chat_client_sends_think_for_reasoning_effort(self) -> None:
        class FakeClient(OllamaChatClient):
            def __init__(self) -> None:
                super().__init__(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0))
                self.payloads: list[dict[str, object]] = []

            def _post_json(self, payload: dict[str, object], *, timeout: float) -> dict[str, object]:
                del timeout
                self.payloads.append(payload)
                return {"message": {"content": "Done"}}

        client = FakeClient()

        text = client.chat(
            model="qwen3:1.7b",
            messages=[{"role": "user", "content": "hello"}],
            temperature=None,
            reasoning_effort="high",
        )

        self.assertEqual(text, "Done")
        self.assertEqual(client.payloads[0]["think"], True)

    def test_llm_run_chat_client_routes_backend_tools(self) -> None:
        backend_tool = ProviderFunctionTool(
            name="read_file",
            description="Read a file.",
            parameters_json_schema={"type": "object", "required": ["path"], "properties": {"path": {"type": "string"}}},
        )
        request_bodies: list[dict[str, object]] = []
        calls: list[tuple[str, dict[str, object]]] = []
        responses = [
            _FakeHTTPResponse(body=json.dumps({"supports_streaming": True, "supports_tools": True})),
            _FakeHTTPResponse(body=json.dumps({"models": [{"id": "example", "tool_format": "json"}]})),
            _FakeHTTPResponse(
                lines=[
                    '{"type":"response.started","response_id":"resp_1"}\n',
                    (
                        '{"type":"response.requires_tool_outputs","response_id":"resp_1",'
                        '"tool_calls":[{"id":"call_1","name":"read_file","arguments":{"path":"README.md"}}]}\n'
                    ),
                ]
            ),
            _FakeHTTPResponse(
                lines=[
                    '{"type":"response.started","response_id":"resp_2"}\n',
                    '{"type":"response.completed","response_id":"resp_2","text":"The file says hello."}\n',
                ]
            ),
        ]

        def callback(tool_name: str, arguments: dict[str, object]) -> str:
            calls.append((tool_name, arguments))
            return "hello from README"

        def fake_urlopen(request_object, timeout=None):
            del timeout
            if request_object.data:
                request_bodies.append(json.loads(request_object.data.decode("utf-8")))
            return responses.pop(0)

        trace_events: list[dict[str, object]] = []
        client = LLMRunChatClient(
            LLMRunConnectorSettings(
                base_url="http://llm-run.test",
                request_timeout_seconds=1.0,
                max_tool_rounds=3,
            )
        )
        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            text = client.chat(
                model="example",
                messages=[{"role": "user", "content": "read README.md"}],
                temperature=None,
                backend_tools=[backend_tool],
                backend_tool_callback=callback,
                allow_local_web_tools=False,
                trace_callback=trace_events.append,
            )

        self.assertEqual(text, "The file says hello.")
        self.assertEqual(calls, [("read_file", {"path": "README.md"})])
        self.assertEqual(request_bodies[0]["tools"][0]["name"], "read_file")
        self.assertNotIn("reasoning_visibility", request_bodies[0])
        self.assertEqual(request_bodies[1]["previous_response_id"], "resp_1")
        self.assertNotIn("messages", request_bodies[1])
        self.assertEqual(request_bodies[1]["tool_outputs"][0]["tool_call_id"], "call_1")
        self.assertEqual(request_bodies[1]["tool_outputs"][0]["output"], "hello from README")
        self.assertEqual([event["type"] for event in trace_events], ["tool_call", "tool_result"])

    def test_provider_chat_client_uses_shared_provider_request(self) -> None:
        class FakeProvider:
            def __init__(self) -> None:
                self.request = None

            def capabilities(self):
                return ProviderCapabilities(
                    provider_name="openai",
                    supports_remote_threads=True,
                    supports_response_retrieval=True,
                    supports_usage_metrics=True,
                    supports_reasoning_effort=True,
                    supports_web_search=True,
                )

            def list_models(self):
                return ["example"]

            def stream_response(self, request, *, stop_requested=None):
                del stop_requested
                self.request = request
                yield ProviderStreamEvent(type="response.output_text.delta", delta="Done")
                yield ProviderStreamEvent(type="response.completed", text="Done")

            def retrieve_response(self, request, response_id):
                raise AssertionError("not used")

        backend_tool = ProviderFunctionTool(
            name="read_file",
            description="Read a file.",
            parameters_json_schema={"type": "object", "properties": {"path": {"type": "string"}}},
        )
        fake_provider = FakeProvider()
        client = ProviderChatClient(
            ProviderConfig(provider="openai", enabled_providers=("openai",)),
            openai_api_key="openai-token",
            provider=fake_provider,
        )

        text = client.chat(
            model="openai:example",
            messages=[{"role": "user", "content": "hello"}],
            temperature=0.3,
            reasoning_effort="high",
            gpu_affinity="cuda:1",
            backend_tools=[backend_tool],
            backend_tool_callback=lambda _name, _arguments: "tool-result",
            allow_local_web_tools=True,
        )

        self.assertEqual(text, "Done")
        self.assertIsNotNone(fake_provider.request)
        self.assertEqual(fake_provider.request.model, "example")
        self.assertEqual(fake_provider.request.api_key, "openai-token")
        self.assertEqual(fake_provider.request.temperature, 0.3)
        self.assertEqual(fake_provider.request.reasoning_effort, "high")
        self.assertEqual(fake_provider.request.gpu_affinity, "cuda:1")
        self.assertFalse(fake_provider.request.allow_web_tools)
        self.assertEqual([tool.name for tool in fake_provider.request.backend_tools], ["web_search", "web_fetch", "read_file"])

    def test_provider_chat_client_does_not_force_llm_run_visible_reasoning_for_traces(self) -> None:
        class FakeProvider:
            def __init__(self) -> None:
                self.request = None

            def capabilities(self):
                return ProviderCapabilities(
                    provider_name="llm_run",
                    supports_remote_threads=True,
                    supports_response_retrieval=True,
                    supports_usage_metrics=True,
                    supports_reasoning_effort=True,
                    supports_web_search=False,
                )

            def list_models(self):
                return ["example"]

            def stream_response(self, request, *, stop_requested=None):
                del stop_requested
                self.request = request
                yield ProviderStreamEvent(type="response.thinking.done", text="Checking the request.")
                yield ProviderStreamEvent(type="response.completed", text="Done")

            def retrieve_response(self, request, response_id):
                raise AssertionError("not used")

        fake_provider = FakeProvider()
        trace_events: list[dict[str, object]] = []
        client = ProviderChatClient(
            ProviderConfig(provider="llm_run", enabled_providers=("llm_run",)),
            provider=fake_provider,
        )

        text = client.chat(
            model="llm_run:example",
            messages=[{"role": "user", "content": "hello"}],
            temperature=None,
            trace_callback=trace_events.append,
        )

        self.assertEqual(text, "Done")
        self.assertIsNotNone(fake_provider.request)
        self.assertIsNone(fake_provider.request.reasoning_visibility)
        self.assertEqual(trace_events[0]["type"], "thinking")
        self.assertEqual(trace_events[0]["text"], "Checking the request.")

    def test_provider_chat_client_traces_local_web_tool_results(self) -> None:
        class FakeWebClient:
            def __init__(self) -> None:
                self.searches: list[tuple[str, int | None]] = []
                self.fetches: list[str] = []

            def web_search(self, query: str, max_results: int | None = None) -> dict[str, object]:
                self.searches.append((query, max_results))
                return {
                    "results": [
                        {
                            "title": "Coheed lyrics",
                            "url": "https://example.test/coheed",
                            "content": "Search result snippet.",
                        }
                    ]
                }

            def web_fetch(self, url: str) -> dict[str, object]:
                self.fetches.append(url)
                return {"title": "Fetched Page", "content": "Fetched content.", "links": ["https://example.test/next"]}

        class FakeProvider:
            def __init__(self) -> None:
                self.request = None

            def capabilities(self):
                return ProviderCapabilities(
                    provider_name="llm_run",
                    supports_remote_threads=True,
                    supports_response_retrieval=True,
                    supports_usage_metrics=True,
                    supports_reasoning_effort=True,
                    supports_web_search=False,
                )

            def list_models(self):
                return ["example"]

            def stream_response(self, request, *, stop_requested=None):
                del stop_requested
                self.request = request
                assert request.backend_tool_callback is not None
                request.backend_tool_callback("web_search", {"query": "coheed lyrics", "max_results": 3}, None)
                request.backend_tool_callback("web_fetch", {"url": "https://example.test/coheed"}, None)
                yield ProviderStreamEvent(type="response.completed", text="Done")

            def retrieve_response(self, request, response_id):
                raise AssertionError("not used")

        fake_provider = FakeProvider()
        fake_web_client = FakeWebClient()
        trace_events: list[dict[str, object]] = []
        client = ProviderChatClient(
            ProviderConfig(provider="llm_run", enabled_providers=("llm_run",)),
            provider=fake_provider,
        )
        client._web_tool_client = fake_web_client

        text = client.chat(
            model="llm_run:example",
            messages=[{"role": "user", "content": "search and fetch"}],
            temperature=None,
            allow_local_web_tools=True,
            trace_callback=trace_events.append,
        )

        self.assertEqual(text, "Done")
        self.assertIsNotNone(fake_provider.request)
        self.assertEqual([tool.name for tool in fake_provider.request.backend_tools], ["web_search", "web_fetch"])
        self.assertEqual(fake_web_client.searches, [("coheed lyrics", 3)])
        self.assertEqual(fake_web_client.fetches, ["https://example.test/coheed"])
        self.assertEqual(
            [event["type"] for event in trace_events],
            ["tool_call", "tool_result", "tool_call", "tool_result"],
        )
        self.assertEqual(trace_events[0]["tool_name"], "web_search")
        self.assertIn("Coheed lyrics", str(trace_events[1]["result"]))
        self.assertEqual(trace_events[2]["tool_name"], "web_fetch")
        self.assertIn("Fetched Page", str(trace_events[3]["result"]))

    def test_ollama_chat_client_accepts_action_json_for_backend_tool(self) -> None:
        class FakeClient(OllamaChatClient):
            def __init__(self) -> None:
                super().__init__(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0))

            def _post_json(self, payload: dict[str, object], *, timeout: float) -> dict[str, object]:
                del payload, timeout
                if not calls:
                    return {
                        "message": {
                            "content": (
                                "{\"action\":\"agent_address\","
                                "\"target_conversation\":\"top/Users/all/bill/thinking/Thinking room\","
                                "\"target_agent\":\"@all\","
                                "\"task\":\"Give one diagnostic suggestion.\","
                                "\"timeout_seconds\":0}"
                            )
                        }
                    }
                return {"message": {"content": "Synthesized answer."}}

        backend_tool = ProviderFunctionTool(
            name="agent.address",
            description="Send a task to another room.",
            parameters_json_schema={
                "type": "object",
                "required": ["target_conversation", "target_agent", "task"],
                "properties": {
                    "target_conversation": {"type": "string"},
                    "target_agent": {"type": "string"},
                    "task": {"type": "string"},
                    "timeout_seconds": {"type": "number"},
                },
            },
        )
        calls: list[tuple[str, dict[str, object]]] = []

        def callback(tool_name: str, arguments: dict[str, object]) -> str:
            calls.append((tool_name, arguments))
            return "Thinking Helper: check receptor downregulation."

        client = FakeClient()
        text = client.chat(
            model="qwen3:1.7b",
            messages=[{"role": "user", "content": "consult the thinking room"}],
            temperature=None,
            backend_tools=[backend_tool],
            backend_tool_callback=callback,
            allow_local_web_tools=False,
        )

        self.assertEqual(text, "Synthesized answer.")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "agent.address")
        self.assertEqual(calls[0][1]["target_agent"], "@all")
        self.assertEqual(calls[0][1]["timeout_seconds"], 0)

    def test_agent_address_backend_tool_uses_backend_rpc(self) -> None:
        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.address":
                    return {"result": "consultation delivered"}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="consulting-agent",
            display_name="Consulting Agent",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=OllamaChatClient(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0)),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        result = worker._execute_backend_tool_request(
            connection,
            conversation_id=73,
            tool_name="agent.address",
            arguments={
                "target_conversation": "top/Users/all/bill/thinking/Thinking room",
                "target_agent": "@all",
                "task": "Give one diagnostic suggestion.",
                "timeout_seconds": 0,
            },
            request_message_id=999,
        )

        self.assertEqual(result, "consultation delivered")
        self.assertEqual(len(connection.calls), 1)
        method, params, _timeout = connection.calls[0]
        self.assertEqual(method, "agent.address")
        self.assertEqual(params["conversation_id"], 73)
        self.assertEqual(params["target_agent"], "@all")
        self.assertNotIn("tool_name", params)
        self.assertNotIn("request_message_id", params)

    def test_identity_backend_tool_uses_backend_rpc(self) -> None:
        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "identity.alter":
                    return {"identity": {"stable_id": "ident_test", "exposures": []}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="consulting-agent",
            display_name="Consulting Agent",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=OllamaChatClient(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0)),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        result = worker._execute_backend_tool_request(
            connection,
            conversation_id=73,
            tool_name="identity.alter",
            arguments={"description": "Updated agent identity"},
            request_message_id=999,
        )

        self.assertIn("ident_test", result)
        self.assertEqual(len(connection.calls), 1)
        method, params, _timeout = connection.calls[0]
        self.assertEqual(method, "identity.alter")
        self.assertEqual(params["description"], "Updated agent identity")
        self.assertNotIn("tool_name", params)
        self.assertNotIn("request_message_id", params)

    def test_get_credentials_backend_tool_uses_backend_rpc(self) -> None:
        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "get_credentials":
                    return {"user_id": 7, "credentials": [{"name": "agent-admin", "write_access": True}]}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agentadmin",
            display_name="Agent Admin",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=OllamaChatClient(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0)),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        result = worker._execute_backend_tool_request(
            connection,
            conversation_id=73,
            tool_name="get_credentials",
            arguments={"user_id": 7, "credentials": ["agent-admin"]},
            request_message_id=999,
        )

        self.assertIn("agent-admin", result)
        self.assertEqual(len(connection.calls), 1)
        method, params, _timeout = connection.calls[0]
        self.assertEqual(method, "get_credentials")
        self.assertEqual(params, {"user_id": 7, "credentials": ["agent-admin"]})

    def test_stale_builtin_tool_payload_is_refreshed(self) -> None:
        tool = _provider_tool_from_payload(
            {
                "name": "list_files",
                "description": "List the immediate entries in a directory.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "Directory or file path to list.",
                        }
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            }
        )

        self.assertIsNotNone(tool)
        assert tool is not None
        properties = tool.parameters_json_schema["properties"]
        self.assertIn("path", properties)
        self.assertEqual(properties["sort"]["enum"], ["alpha", "size", "modified"])
        self.assertEqual(properties["reversed"]["type"], "boolean")

    def test_backend_tool_complete_result_uses_compact_json(self) -> None:
        entries = [
            {
                "name": f"Artist {index:03d}",
                "path": f"/mnt/vent/Music/Artist {index:03d}",
                "type": "file",
            }
            for index in range(133)
        ]

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "tool.create_request":
                    return {"tool_request": {"id": 5452, "status": "pending"}}
                if method == "tool.get_request":
                    return {
                        "tool_request": {
                            "id": 5452,
                            "status": "complete",
                            "result_json": {"path": "/mnt/vent/Music", "entries": entries},
                        }
                    }
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agentadmin",
            display_name="Agent Admin",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=OllamaChatClient(OllamaConnectorSettings(base_url="http://ollama.test")),
            stop_event=threading.Event(),
        )

        result = worker._execute_backend_tool_request(
            FakeConnection(),
            conversation_id=73,
            tool_name="list_files",
            arguments={"path": "/mnt/vent/Music", "reversed": True},
            request_message_id=999,
        )

        self.assertLess(len(result), 12000)
        self.assertNotIn("\n", result)
        payload = json.loads(result)
        self.assertEqual(len(payload["entries"]), 133)
        self.assertEqual(payload["entries"][-1]["name"], "Artist 132")

    def test_backend_tool_timeout_identifies_claiming_executor(self) -> None:
        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "tool.create_request":
                    return {"tool_request": {"id": 5399, "status": "pending"}}
                if method == "tool.get_request":
                    return {
                        "tool_request": {
                            "id": 5399,
                            "status": "claimed",
                            "claimed_by_name": "Files",
                            "claimed_by_client_id": "file-client",
                            "lease_expires_at": "2026-05-22T00:00:30.000+00:00",
                        }
                    }
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="agentadmin",
            display_name="Agent Admin",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(
                ollama=OllamaConnectorSettings(
                    base_url="http://ollama.test",
                    request_timeout_seconds=1.0,
                )
            ),
            ollama=OllamaChatClient(
                OllamaConnectorSettings(
                    base_url="http://ollama.test",
                    request_timeout_seconds=1.0,
                )
            ),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()
        times = [0.0, 0.1, 2.0, 2.0]

        def fake_monotonic() -> float:
            return times.pop(0) if times else 2.0

        with (
            patch("executors.agent_connector.time.monotonic", side_effect=fake_monotonic),
            patch("executors.agent_connector.time.sleep"),
        ):
            result = worker._execute_backend_tool_request(
                connection,
                conversation_id=73,
                tool_name="search_code_lexical",
                arguments={"query": "needle"},
                request_message_id=999,
            )

        payload = json.loads(result)
        self.assertEqual(payload["status"], "tool_timed_out")
        self.assertEqual(payload["tool_request_id"], 5399)
        self.assertEqual(payload["last_status"], "claimed")
        self.assertEqual(payload["claimed_by_name"], "Files")
        self.assertIn("Claimed by executor 'Files'", payload["error"]["message"])
        self.assertIn("did not submit a result", payload["error"]["message"])

    def test_agent_address_backend_tool_defaults_missing_target_agent_to_all(self) -> None:
        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "agent.address":
                    return {"result": "consultation delivered"}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="consulting-agent",
            display_name="Consulting Agent",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=OllamaChatClient(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0)),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        result = worker._execute_backend_tool_request(
            connection,
            conversation_id=73,
            tool_name="agent.address",
            arguments={
                "target_conversation": "Thinking room",
                "task": "Give one diagnostic suggestion.",
                "timeout_seconds": 0,
            },
            request_message_id=999,
        )

        self.assertEqual(result, "consultation delivered")
        _method, params, _timeout = connection.calls[0]
        self.assertEqual(params["target_agent"], "@all")

    def test_worker_uses_embedded_conversation_summary_payload(self) -> None:
        class FakeOllama:
            def __init__(self) -> None:
                self.messages: list[dict[str, str]] = []

            def chat(self, **kwargs: object) -> str:
                self.messages = list(kwargs["messages"])
                return "Compact summary from connector."

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    raise AssertionError("summary payload should avoid snapshot fetch")
                if method == "agent.response.thinking":
                    return {"message": {}}
                if method == "agent.response.submit":
                    return {"response_request": {"id": params["response_request_id"]}, "summary": {}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="summarizer",
            display_name="Summarizer",
            password="",
            password_env="",
            model="gpt20",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        fake_ollama = FakeOllama()
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=fake_ollama,
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_response_requested(
            connection,
            {
                "conversation_id": 73,
                "response_request": {
                    "id": "summary_job",
                    "conversation_id": 73,
                    "request_kind": "system",
                    "host_payload_json": {
                        "kind": "conversation_summary",
                        "instructions": "Return only a durable summary.",
                        "messages": [
                            {"role": "user", "content": "Summarize this transcript."},
                        ],
                    },
                },
                "backend_tools": [{"name": "agent.address"}],
            },
        )

        self.assertEqual([message["role"] for message in fake_ollama.messages], ["system", "user"])
        self.assertIn("durable summary", fake_ollama.messages[0]["content"])
        self.assertEqual(connection.calls[-1][0], "agent.response.submit")
        self.assertEqual(connection.calls[-1][1]["text"], "Compact summary from connector.")

    def test_response_tool_round_limit_submits_failure_without_stopping_worker(self) -> None:
        class FakeOllama:
            def chat(self, **_kwargs: object) -> str:
                raise RuntimeError("Ollama exceeded the agent connector tool round limit.")

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if method == "conversation.get_snapshot":
                    return {"messages": []}
                if method == "agent.response.submit":
                    return {"response_request": {"id": params["response_request_id"]}, "message": {}}
                raise AssertionError(f"unexpected backend method {method}")

        agent = ConnectorAgentRecord(
            id=1,
            login_name="helper",
            display_name="Helper",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        worker = AgentWorker(
            agent=agent,
            config=AgentConnectorConfig(),
            ollama=FakeOllama(),
            stop_event=threading.Event(),
        )
        connection = FakeConnection()

        worker._handle_response_requested(
            connection,
            {
                "conversation_id": 73,
                "response_request": {
                    "id": "agentreq_tool_rounds",
                    "conversation_id": 73,
                    "reason": "please inspect files",
                },
                "backend_tools": [],
            },
        )

        self.assertEqual(connection.calls[0][0], "conversation.get_snapshot")
        method, params, _timeout = connection.calls[-1]
        self.assertEqual(method, "agent.response.submit")
        self.assertEqual(params["response_request_id"], "agentreq_tool_rounds")
        self.assertIn("tool-round limit", str(params["text"]))
        self.assertIn("still connected", str(params["text"]))

    def test_connector_heartbeat_does_not_wait_for_connector_request_lock(self) -> None:
        called = threading.Event()
        stop_event = threading.Event()

        class FakeConnection:
            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                called.set()
                stop_event.set()
                return {}

        connection = FakeConnection()
        request_lock = threading.RLock()
        request_lock.acquire()
        thread = threading.Thread(
            target=_connector_heartbeat_loop,
            args=(
                connection,
                stop_event,
                0.01,
                request_lock,
                False,
                lambda: ["research-agent"],
            ),
        )

        try:
            thread.start()
            self.assertTrue(called.wait(0.5))
        finally:
            request_lock.release()
            stop_event.set()
            thread.join(timeout=1.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(connection.calls, [
            ("agent_connector.heartbeat", {"agent_login_names": ["research-agent"]}, 10.0)
        ])

    def test_connector_heartbeat_retries_transient_request_failure(self) -> None:
        called = threading.Event()
        stop_event = threading.Event()

        class FakeConnection:
            is_connected = True

            def __init__(self) -> None:
                self.calls: list[tuple[str, dict[str, object], float]] = []

            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                self.calls.append((method, params, timeout))
                if len(self.calls) == 1:
                    raise RuntimeError("temporary backend delay")
                called.set()
                stop_event.set()
                return {}

        connection = FakeConnection()
        thread = threading.Thread(
            target=_connector_heartbeat_loop,
            args=(
                connection,
                stop_event,
                0.01,
                None,
                False,
                lambda: ["research-agent"],
            ),
        )

        try:
            thread.start()
            self.assertTrue(called.wait(1.0))
        finally:
            stop_event.set()
            thread.join(timeout=1.0)

        self.assertFalse(thread.is_alive())
        self.assertEqual(
            connection.calls,
            [
                ("agent_connector.heartbeat", {"agent_login_names": ["research-agent"]}, 10.0),
                ("agent_connector.heartbeat", {"agent_login_names": ["research-agent"]}, 10.0),
            ],
        )

    def test_backend_request_debug_suppresses_heartbeat_noise(self) -> None:
        class FakeConnection:
            def request(self, method: str, params: dict[str, object], *, timeout: float) -> dict[str, object]:
                del method, params, timeout
                return {"ok": True}

        stdout = io.StringIO()
        with patch("sys.stdout", stdout):
            heartbeat_response = _backend_request(
                FakeConnection(),
                "agent_connector.heartbeat",
                {"agent_login_names": ["research-agent"]},
                timeout=10.0,
                debug=True,
            )
            normal_response = _backend_request(
                FakeConnection(),
                "conversation.get_snapshot",
                {"conversation_id": 1},
                timeout=10.0,
                debug=True,
            )

        self.assertEqual(heartbeat_response, {"ok": True})
        self.assertEqual(normal_response, {"ok": True})
        log_text = stdout.getvalue()
        self.assertNotIn("agent_connector.heartbeat", log_text)
        self.assertIn("backend.request.conversation.get_snapshot", log_text)
        self.assertIn("backend.response.conversation.get_snapshot", log_text)

    def test_ollama_chat_client_does_not_duplicate_existing_tool_guidance(self) -> None:
        class FakeClient(OllamaChatClient):
            def __init__(self) -> None:
                super().__init__(OllamaConnectorSettings(base_url="http://ollama.test", request_timeout_seconds=1.0))
                self.payloads: list[dict[str, object]] = []

            def _post_json(self, payload: dict[str, object], *, timeout: float) -> dict[str, object]:
                del timeout
                self.payloads.append(payload)
                return {"message": {"content": "No tool needed."}}

        agent = ConnectorAgentRecord(
            id=1,
            login_name="lyrics",
            display_name="Lyrics Agent",
            password="",
            password_env="",
            model="qwen3:1.7b",
            instructions="",
            enabled=True,
            temperature=None,
            max_context_messages=8,
            respond_to_agent_messages=False,
        )
        backend_tool = {
            "name": "read_file",
            "description": "Read a file.",
            "parameters_json_schema": {
                "type": "object",
                "required": ["path"],
                "properties": {"path": {"type": "string"}},
            },
        }
        messages = build_response_messages(
            agent=agent,
            snapshot={"messages": []},
            event_payload={"backend_tools": [backend_tool]},
            response_request={"reason": "answer"},
        )
        client = FakeClient()
        client.chat(
            model="qwen3:1.7b",
            messages=messages,
            temperature=None,
            backend_tools=[
                ProviderFunctionTool(
                    name="read_file",
                    description="Read a file.",
                    parameters_json_schema={
                        "type": "object",
                        "required": ["path"],
                        "properties": {"path": {"type": "string"}},
                    },
                )
            ],
            backend_tool_callback=lambda _name, _arguments: "",
            allow_local_web_tools=True,
        )

        payload_messages = client.payloads[0]["messages"]
        system_messages = [
            message
            for message in payload_messages
            if isinstance(message, dict) and message.get("role") == "system"
        ]
        system_text = "\n\n".join(str(message.get("content") or "") for message in system_messages)
        self.assertEqual(len(system_messages), 1)
        self.assertEqual(system_text.count("When a tool is needed"), 1)
        self.assertIn("Tools available to this connector turn", system_text)


if __name__ == "__main__":
    unittest.main()
