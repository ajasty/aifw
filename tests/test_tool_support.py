from __future__ import annotations

import unittest

from executors.tool_support import (
    OPENAI_HARMONY_TOOL_FORMAT,
    REMOTE_FILE_TOOL_NAMES,
    WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
    ProviderFunctionTool,
    compact_json_schema,
    decorate_tools_for_transport,
    extract_harmony_tool_calls,
    extract_xml_tool_calls,
    preferred_tool_format_for_model,
    render_xml_tool_calling_guidance,
    tool_to_compact_function_call_payload,
    tool_to_function_call_payload,
    tool_to_openai_responses_payload,
    XML_TOOL_FORMAT,
)


class ToolSupportTests(unittest.TestCase):
    def test_openai_responses_payload_uses_hosted_web_search_type(self) -> None:
        self.assertEqual(tool_to_openai_responses_payload(WEB_SEARCH_TOOL), {"type": "web_search"})

    def test_function_payload_wraps_schema_for_chat_style_tools(self) -> None:
        payload = tool_to_function_call_payload(WEB_FETCH_TOOL)

        self.assertEqual(payload["type"], "function")
        self.assertEqual(payload["function"]["name"], "web_fetch")
        self.assertEqual(payload["function"]["parameters"]["required"], ["url"])

    def test_compact_function_payload_strips_nested_schema_prose(self) -> None:
        tool = ProviderFunctionTool(
            name="read_file",
            description="Very long description that should be overridden.",
            parameters_json_schema={
                "type": "object",
                "required": ["path"],
                "additionalProperties": False,
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Long path description.",
                        "default": "README.md",
                    },
                },
            },
        )

        payload = tool_to_compact_function_call_payload(tool)

        self.assertEqual(payload["function"]["description"], "Full file read only. No line args; use read_span for line ranges.")
        self.assertEqual(payload["function"]["parameters"]["properties"]["path"], {"type": "string"})

    def test_compact_json_schema_preserves_constraints(self) -> None:
        schema = {
            "type": "object",
            "description": "drop me",
            "required": ["encoding"],
            "properties": {
                "encoding": {
                    "type": "string",
                    "description": "drop me",
                    "enum": ["utf-8", "base64"],
                    "default": "utf-8",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 10,
                },
            },
        }

        self.assertEqual(
            compact_json_schema(schema),
            {
                "type": "object",
                "required": ["encoding"],
                "properties": {
                    "encoding": {"type": "string", "enum": ["utf-8", "base64"]},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 10},
                },
            },
        )

    def test_harmony_transport_decorates_tool_recipients(self) -> None:
        tools = [
            ProviderFunctionTool(
                name="file.read",
                description="Read a file.",
                parameters_json_schema={"type": "object"},
            ),
            ProviderFunctionTool(
                name="agent.consult",
                description="Consult another agent.",
                parameters_json_schema={"type": "object"},
            ),
        ]

        decorated = decorate_tools_for_transport(tools, tool_format=OPENAI_HARMONY_TOOL_FORMAT)

        self.assertEqual(decorated[0]["harmony_name"], "file_read")
        self.assertEqual(decorated[0]["recipient"], "functions.file_read")
        self.assertEqual(decorated[1]["harmony_name"], "agent_consult")
        self.assertEqual(decorated[1]["recipient"], "functions.agent_consult")

    def test_extract_harmony_tool_calls_returns_canonical_names(self) -> None:
        tools = [
            ProviderFunctionTool(
                name="file.read",
                description="Read a file.",
                parameters_json_schema={"type": "object"},
            ),
            ProviderFunctionTool(
                name="search_code_lexical",
                description="Search code.",
                parameters_json_schema={"type": "object"},
            ),
        ]

        text = (
            '<|channel|>commentary to=functions.file_read <|constrain|>json'
            '<|message|>{"path":"README.md"}<|call|>\n'
            '<|channel|>commentary to=functions.search_code_lexical <|constrain|>json'
            '<|message|>{"query":"harmony"}<|call|>'
        )

        calls = extract_harmony_tool_calls(text, tools)

        self.assertEqual(calls[0], ("file.read", {"path": "README.md"}))
        self.assertEqual(calls[1], ("search_code_lexical", {"query": "harmony"}))

    def test_remote_file_tools_include_find(self) -> None:
        self.assertIn("file.find", REMOTE_FILE_TOOL_NAMES)

    def test_prefers_xml_tool_format_for_nemotron_models(self) -> None:
        self.assertEqual(preferred_tool_format_for_model("nemotron-3-super"), XML_TOOL_FORMAT)

    def test_extract_xml_tool_calls_returns_canonical_names(self) -> None:
        tools = [
            ProviderFunctionTool(
                name="file.read",
                description="Read a file.",
                parameters_json_schema={"type": "object"},
            ),
            ProviderFunctionTool(
                name="agent.consult",
                description="Consult another agent.",
                parameters_json_schema={"type": "object"},
            ),
        ]

        text = (
            "<tool_call>\n"
            "<function=file.read>\n"
            "<parameter=path>README.md</parameter>\n"
            "</function>\n"
            "</tool_call>"
        )

        self.assertEqual(extract_xml_tool_calls(text, tools), [("file.read", {"path": "README.md"})])

    def test_render_xml_tool_calling_guidance_lists_whitelist(self) -> None:
        tools = [
            ProviderFunctionTool(
                name="file.read",
                description="Read a file.",
                parameters_json_schema={
                    "type": "object",
                    "required": ["path"],
                    "properties": {
                        "path": {"type": "string", "description": "Path to read."},
                    },
                },
            ),
        ]

        guidance = render_xml_tool_calling_guidance(tools)

        self.assertIn("<tool_call>", guidance)
        self.assertIn("- file.read:", guidance)
        self.assertIn("path:string required", guidance)


if __name__ == "__main__":
    unittest.main()
