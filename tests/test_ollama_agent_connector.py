from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from executors.agent_connector import (
    AgentConnectorStore,
    ConnectorAdminSettings,
    ConnectorAgentRecord,
    ConnectorAgentSeed,
    ManagementCommand,
    BackendAgentProvisionResult,
    build_raise_hand_decision_messages,
    build_response_messages,
    execute_management_command,
    load_agent_connector_config,
    _management_authorizing_user_id,
    parse_management_command_payload,
    parse_management_command_from_request_text,
    parse_management_command,
    parse_raise_hand_decision,
    _should_consider_chat_message,
)


class OllamaAgentConnectorTests(unittest.TestCase):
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
backend:
  host: 127.0.0.9
  port: 9123
database:
  path: {database_path}
ollama:
  base_url: http://127.0.0.1:11434
  request_timeout_seconds: 45
  temperature: 0.25
connector:
  login_name: research-connector
  display_name: Research Connector
  password_env: RESEARCH_CONNECTOR_PASSWORD
  admin_agent_login: helper
  admin_user_ids: [100, 101]
agents:
  - login_name: helper
    display_name: Helper
    password_env: HELPER_AGENT_PASSWORD
    model: llama3.1:8b
    instructions: Be brief.
    max_context_messages: 12
    owner_user_ids: [10, 11]
    modifier_user_ids: [12]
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
            self.assertEqual(config.database_path, database_path)
            self.assertEqual(config.ollama.request_timeout_seconds, 45)
            self.assertEqual(config.ollama.temperature, 0.25)
            self.assertEqual(config.identity.login_name, "research-connector")
            self.assertEqual(config.identity.display_name, "Research Connector")
            self.assertEqual(config.identity.password_env, "RESEARCH_CONNECTOR_PASSWORD")
            self.assertEqual(config.admin.admin_agent_login, "helper")
            self.assertEqual(config.admin.admin_user_ids, (100, 101))
            self.assertEqual(len(config.agents), 2)
            self.assertEqual(config.agents[0].login_name, "helper")
            self.assertEqual(config.agents[0].password_env, "HELPER_AGENT_PASSWORD")
            self.assertEqual(config.agents[0].model, "llama3.1:8b")
            self.assertEqual(config.agents[0].max_context_messages, 12)
            self.assertEqual(config.agents[0].owner_user_ids, (10, 11))
            self.assertEqual(config.agents[0].modifier_user_ids, (12,))
            self.assertFalse(config.agents[1].enabled)
            self.assertTrue(config.agents[1].respond_to_agent_messages)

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
                        instructions="Be direct.",
                        owner_user_ids=(42,),
                        modifier_user_ids=(43,),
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
            self.assertEqual(enabled[0].instructions, "Be direct.")
            self.assertTrue(enabled[0].connector_admin)
            self.assertEqual(enabled[0].owner_user_ids, (42,))
            self.assertEqual(enabled[0].modifier_user_ids, (43,))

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
            self.assertEqual(filtered[0].temperature, 0.1)
            self.assertTrue(filtered[0].connector_admin)
            self.assertEqual(filtered[0].owner_user_ids, ())
            self.assertEqual(store.list_enabled_agents(login_names={"missing"}), [])

            store.update_agent_flags(login_name="helper", respond_to_agent_messages=True)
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

    def test_parse_raise_hand_decision_respects_squelch(self) -> None:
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
        self.assertFalse(low_value.speak)
        self.assertEqual(low_value.score, 0.3)
        self.assertFalse(malformed.speak)
        self.assertTrue(clamped.speak)
        self.assertEqual(clamped.score, 1.0)

    def test_parse_management_command_accepts_create_and_update_shapes(self) -> None:
        create = parse_management_command(
            """
            Sure. {"action":"create_agent","login_name":"researcher","display_name":"Researcher",
            "model":"llama3.1:8b","instructions":"Watch for open questions.",
            "owner_user_ids":[5],"modifier_user_ids":"6,7","connector_admin":true}
            """
        )
        update = parse_management_command(
            '{"connector_action":"set_instructions","target_login_name":"helper","new_instructions":"Be warmer."}'
        )
        settings = parse_management_command(
            '{"action":"update_agent_settings","login_name":"helper","respond_to_agent_messages":true}'
        )
        none = parse_management_command('{"action":"none"}')
        listed = parse_management_command('{"action":"list_agents"}')
        verified = parse_management_command('{"action":"verify_agent","login_name":"helper"}')

        self.assertEqual(create.action, "create_agent")
        self.assertEqual(create.login_name, "researcher")
        self.assertEqual(create.model, "llama3.1:8b")
        self.assertTrue(create.connector_admin)
        self.assertEqual(create.owner_user_ids, (5,))
        self.assertEqual(create.modifier_user_ids, (6, 7))
        self.assertEqual(update.action, "update_instructions")
        self.assertEqual(update.login_name, "helper")
        self.assertEqual(update.instructions, "Be warmer.")
        self.assertEqual(settings.action, "update_agent_settings")
        self.assertEqual(settings.login_name, "helper")
        self.assertTrue(settings.respond_to_agent_messages)
        self.assertEqual(listed.action, "list_agents")
        self.assertEqual(verified.action, "verify_agent")
        self.assertEqual(verified.login_name, "helper")
        self.assertEqual(none.action, "none")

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

        self.assertEqual(create.action, "create_agent")
        self.assertEqual(create.login_name, "research")
        self.assertEqual(create.display_name, "Research")
        self.assertEqual(create.model, "gpt-oss:120b")
        self.assertEqual(listed.action, "list_agents")
        self.assertEqual(verified.action, "verify_agent")
        self.assertEqual(verified.login_name, "research")
        self.assertEqual(instantiate.action, "create_agent")
        self.assertEqual(instantiate.login_name, "researcher")
        self.assertEqual(instantiate.model, "gpt-oss:120b")
        self.assertEqual(unquoted_named.action, "create_agent")
        self.assertEqual(unquoted_named.login_name, "researcher")
        self.assertEqual(unquoted_named.display_name, "Researcher")
        self.assertEqual(unquoted_named.model, "gpt-oss:120b")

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

    def test_execute_management_commands_enforces_connector_and_user_rights(self) -> None:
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
                    instructions="Research quietly.",
                ),
            )
            researcher = store.get_agent_by_login("researcher")

            self.assertTrue(created.success)
            self.assertIsNotNone(researcher)
            assert researcher is not None
            self.assertEqual(researcher.owner_user_ids, (99,))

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
            allowed_update = execute_management_command(
                store,
                acting_agent=helper_agent,
                response_request={"requested_by_user_id": 42},
                command=ManagementCommand(
                    action="update_instructions",
                    login_name="helper",
                    instructions="New owner-approved instructions.",
                ),
            )
            allowed_flag_update = execute_management_command(
                store,
                acting_agent=helper_agent,
                response_request={"requested_by_user_id": 42},
                command=ManagementCommand(
                    action="update_agent_settings",
                    login_name="helper",
                    respond_to_agent_messages=True,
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
            self.assertTrue(allowed_update.success)
            self.assertEqual(store.get_agent_by_login("helper").instructions, "New owner-approved instructions.")
            self.assertTrue(allowed_flag_update.success)
            self.assertTrue(store.get_agent_by_login("helper").respond_to_agent_messages)
            self.assertFalse(denied_update.success)
            self.assertTrue(listed.success)
            self.assertIn("researcher", listed.message)
            self.assertTrue(verified.success)
            self.assertIn("Connector agent verified", verified.message)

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
            ],
        }
        event_payload = {
            "agent_speaking": {"squelch": 0.73},
            "agent_instruction": "Conversation squelch threshold: 0.73.",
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
        self.assertIn("Bill: What should we do next?", [item["content"] for item in decision_messages])
        self.assertIn("Agent One: Prior agent note.", [item["content"] for item in decision_messages])
        self.assertIn("please answer", response_messages[-1]["content"])
        self.assertIn("req-1", response_messages[-1]["content"])


if __name__ == "__main__":
    unittest.main()
