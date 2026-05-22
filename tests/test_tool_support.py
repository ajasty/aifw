from __future__ import annotations

import unittest

from executors.tool_support import (
    BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME,
    FILE_TOOL_DEFINITIONS,
    OPENAI_HARMONY_TOOL_FORMAT,
    REMOTE_FILE_TOOL_NAMES,
    WEB_FETCH_TOOL,
    WEB_SEARCH_TOOL,
    ProviderFunctionTool,
    canonical_executor_tool_name,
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

        self.assertEqual(
            payload["function"]["description"],
            "Read file; use line_start=1 and line_end=200 for initial reads.",
        )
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
        self.assertIn("find_files", REMOTE_FILE_TOOL_NAMES)
        self.assertNotIn("file.find", REMOTE_FILE_TOOL_NAMES)

    def test_gpt_executor_aliases_are_available_for_dotted_tools(self) -> None:
        self.assertIn("write_file", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("run_git", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("exec_command", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("python_load_module", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("python_list_packages", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("python_package_add", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("python_call", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("python_restart_worker", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("python_retire_worker", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertEqual(canonical_executor_tool_name("write_file"), "file.write")
        self.assertEqual(canonical_executor_tool_name("run_git"), "git.exec")
        self.assertEqual(canonical_executor_tool_name("exec_command"), "shell.exec")
        self.assertEqual(canonical_executor_tool_name("python_load_module"), "python.load_module")
        self.assertEqual(canonical_executor_tool_name("python_list_packages"), "python.list_packages")
        self.assertEqual(canonical_executor_tool_name("python_package_add"), "python.package_add")
        self.assertEqual(canonical_executor_tool_name("python_call"), "python.call")
        self.assertEqual(canonical_executor_tool_name("python_restart_worker"), "python.restart_worker")

        patch_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["apply_patch"].parameters_json_schema
        command_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["exec_command"].parameters_json_schema
        python_load_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["python_load_module"].parameters_json_schema
        python_list_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["python_list_packages"].parameters_json_schema
        python_package_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["python_package_add"].parameters_json_schema
        python_restart_schema = (
            BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["python_restart_worker"].parameters_json_schema
        )
        self.assertEqual(patch_schema["required"], ["patch"])
        self.assertEqual(command_schema["required"], ["cmd"])
        self.assertIn("workdir", command_schema["properties"])
        self.assertEqual(python_load_schema["required"], ["module_path", "alias"])
        self.assertEqual(python_list_schema["properties"], {})
        self.assertEqual(python_package_schema["required"], ["packages"])
        self.assertIn("upgrade", python_package_schema["properties"])
        self.assertEqual(python_restart_schema["properties"], {})

    def test_admin_executor_aliases_are_available(self) -> None:
        self.assertIn("admin_set_remote_alias", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("admin_list_nodes", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("admin_dump_node", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("admin_add_perm", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertIn("admin_disable_user", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME)
        self.assertEqual(canonical_executor_tool_name("admin_set_remote_alias"), "admin.set_remote_alias")
        self.assertEqual(canonical_executor_tool_name("admin_list_nodes"), "admin.list_nodes")
        self.assertEqual(canonical_executor_tool_name("admin_dump_node"), "admin.dump_node")
        self.assertEqual(canonical_executor_tool_name("admin_add_perm"), "admin.add_perm")
        self.assertEqual(canonical_executor_tool_name("admin_disable_user"), "admin.disable_user")
        create_user_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["admin.create_user"].parameters_json_schema
        self.assertIn("connector", create_user_schema["properties"]["role"]["enum"])

    def test_remote_file_read_schema_accepts_initial_line_range(self) -> None:
        read_tool = next(tool for tool in FILE_TOOL_DEFINITIONS if tool.name == "file.read")

        self.assertTrue(read_tool.parameters_json_schema.get("additionalProperties") is False)
        self.assertIn("line_start=1", read_tool.description)
        self.assertEqual(read_tool.parameters_json_schema["properties"]["line_start"]["default"], 1)
        self.assertEqual(read_tool.parameters_json_schema["properties"]["line_end"]["default"], 200)
        payload = tool_to_compact_function_call_payload(read_tool)
        self.assertEqual(
            payload["function"]["description"],
            "Read text file; use line_start=1 and line_end=200 for initial reads.",
        )

    def test_file_find_schema_requires_query_or_glob(self) -> None:
        alias_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["find_files"].parameters_json_schema
        canonical_tool = next(tool for tool in FILE_TOOL_DEFINITIONS if tool.name == "file.find")
        canonical_schema = canonical_tool.parameters_json_schema

        for schema in (alias_schema, canonical_schema):
            self.assertEqual(schema["required"], ["path"])
            self.assertEqual(schema["anyOf"], [{"required": ["query"]}, {"required": ["glob"]}])
            self.assertEqual(schema["properties"]["query"]["minLength"], 1)
            self.assertEqual(schema["properties"]["glob"]["minLength"], 1)

        self.assertIn("Requires query or glob", canonical_tool.description)
        self.assertIn("Use this, not find_files", BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["list_files"].description)

    def test_file_list_schema_exposes_sort_options(self) -> None:
        alias_schema = BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME["list_files"].parameters_json_schema
        canonical_tool = next(tool for tool in FILE_TOOL_DEFINITIONS if tool.name == "file.list")
        canonical_schema = canonical_tool.parameters_json_schema

        for schema in (alias_schema, canonical_schema):
            self.assertEqual(schema["required"], ["path"])
            self.assertEqual(schema["properties"]["sort"]["enum"], ["alpha", "size", "modified"])
            self.assertEqual(schema["properties"]["reversed"]["type"], "boolean")

    def test_prefers_xml_tool_format_for_nemotron_models(self) -> None:
        self.assertEqual(preferred_tool_format_for_model("nemotron-3-super"), XML_TOOL_FORMAT)

    def test_prefers_harmony_tool_format_for_gpt_oss_aliases(self) -> None:
        self.assertEqual(preferred_tool_format_for_model("gpt-oss-20b"), OPENAI_HARMONY_TOOL_FORMAT)
        self.assertEqual(preferred_tool_format_for_model("gpt20"), OPENAI_HARMONY_TOOL_FORMAT)
        self.assertEqual(preferred_tool_format_for_model("llm_run:gpt120"), OPENAI_HARMONY_TOOL_FORMAT)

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
