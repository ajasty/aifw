from __future__ import annotations

import unittest

from backend.llm_backends.external_provider import (
    ExternalProvider,
    ExternalProviderConfig,
    _OPENAI_HARMONY_TOOL_FORMAT,
    _decorate_tools_for_transport,
    _extract_harmony_tool_calls,
)
from executors.tool_support import XML_TOOL_FORMAT


class ExternalProviderHarmonyTests(unittest.TestCase):
    def test_decorates_tools_with_harmony_recipients(self) -> None:
        tools = [
            {
                "name": "file.read",
                "description": "Read a file.",
                "parameters_json_schema": {"type": "object"},
            },
            {
                "name": "agent.consult",
                "description": "Consult another agent.",
                "parameters_json_schema": {"type": "object"},
            },
        ]

        decorated = _decorate_tools_for_transport(tools, tool_format=_OPENAI_HARMONY_TOOL_FORMAT)

        self.assertEqual(decorated[0]["harmony_name"], "file_read")
        self.assertEqual(decorated[0]["recipient"], "functions.file_read")
        self.assertEqual(decorated[1]["harmony_name"], "agent_consult")
        self.assertEqual(decorated[1]["recipient"], "functions.agent_consult")

    def test_extracts_harmony_tool_calls_back_to_canonical_names(self) -> None:
        tools = [
            {
                "name": "file.read",
                "description": "Read a file.",
                "parameters_json_schema": {"type": "object"},
            },
            {
                "name": "search_code_lexical",
                "description": "Search code.",
                "parameters_json_schema": {"type": "object"},
            },
        ]

        text = (
            '<|channel|>commentary to=functions.file_read <|constrain|>json'
            '<|message|>{"path":"README.md"}<|call|>\n'
            '<|channel|>commentary to=functions.search_code_lexical <|constrain|>json'
            '<|message|>{"query":"harmony"}<|call|>'
        )

        calls = _extract_harmony_tool_calls(text, tools)

        self.assertEqual([call.name for call in calls], ["file.read", "search_code_lexical"])
        self.assertEqual(calls[0].arguments, {"path": "README.md"})
        self.assertEqual(calls[1].arguments, {"query": "harmony"})

    def test_auto_selects_harmony_for_gpt_oss_models(self) -> None:
        provider = ExternalProvider(ExternalProviderConfig(tool_format="auto"))
        provider._supports_tools = False

        self.assertEqual(provider._effective_tool_format("gpt-oss-20b"), _OPENAI_HARMONY_TOOL_FORMAT)
        self.assertEqual(provider._effective_tool_format("other-model"), "auto")

    def test_auto_selects_xml_for_nemotron_models(self) -> None:
        provider = ExternalProvider(ExternalProviderConfig(tool_format="auto"))
        provider._supports_tools = False

        self.assertEqual(provider._effective_tool_format("nemotron-3-super"), XML_TOOL_FORMAT)


if __name__ == "__main__":
    unittest.main()
