from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
import json
import re
from typing import Any


OPENAI_HARMONY_TOOL_FORMAT = "openai_harmony"
XML_TOOL_FORMAT = "xml"
_COMPACT_SCHEMA_DROP_KEYS = frozenset({"description", "default", "examples", "title"})
_COMPACT_TOOL_DESCRIPTIONS = {
    "web_search": "Search current web results.",
    "web_fetch": "Fetch URL content.",
    "web_image_search": "Search image results and return direct media URLs.",
    "agent.consult": "Ask another participant privately; target_agent must match enum.",
    "agent.instruct": "Trigger another participant to reply in this chat; target_agent must match enum.",
    "agent.address": "Send task to an agent or @all in another conversation.",
    "conversation.start": "Create a new conversation with a personal agent and optionally start its reply.",
    "identity.create": "Create a child identity/persona for the current human user.",
    "identity.alter": "Alter non-name identity aspects and exposure handles.",
    "get_credentials": "Admin-only lookup for account-level user credentials.",
    "file.read": "Read text file; use line_start=1 and line_end=200 for initial reads.",
    "file.write": "Write full file content.",
    "file.mkdir": "Create directory.",
    "file.move": "Move or rename path.",
    "file.patch": "Apply patch text to file.",
    "file.list": "List directory entries.",
    "file.find": "Find paths by query/glob.",
    "file.classify": "Classify path type.",
    "file.stat": "Get path metadata.",
    "file.search_text": "Search text in files.",
    "read_text_file": "Read text file; use line_start=1 and line_end=200 for initial reads.",
    "write_file": "Write full file content.",
    "create_directory": "Create directory.",
    "move_file": "Move or rename path.",
    "apply_patch": "Apply patch text to file.",
    "list_files": "List directory entries.",
    "find_files": "Find paths by query/glob.",
    "classify_file": "Classify path type.",
    "stat_file": "Get path metadata.",
    "search_text": "Search text in files.",
    "document.read": "Read supported document.",
    "read_document": "Read supported document.",
    "git.exec": "Run git argv, no shell.",
    "run_git": "Run git argv, no shell.",
    "build.exec": "Run whitelisted build argv.",
    "run_build": "Run whitelisted build argv.",
    "python.load_module": "Load a workspace Python module under an alias.",
    "python.list_packages": "List Python modules loaded in this worker.",
    "python.package_add": "Install Python packages into the executor venv.",
    "python.call": "Call a public function from a loaded Python module.",
    "python.restart_worker": "Restart the Python worker process.",
    "python.retire_worker": "Retire the Python worker to unload modules.",
    "python_load_module": "Load a workspace Python module under an alias.",
    "python_list_packages": "List Python modules loaded in this worker.",
    "python_package_add": "Install Python packages into the executor venv.",
    "python_call": "Call a public function from a loaded Python module.",
    "python_restart_worker": "Restart the Python worker process.",
    "python_retire_worker": "Retire the Python worker to unload modules.",
    "email.check_connection": "Check mail connection.",
    "email.list_mailboxes": "List mailboxes.",
    "email.list_messages": "List mailbox messages.",
    "email.read_message": "Read email message.",
    "email.read_attachment": "Read email attachment.",
    "email.delete_messages": "Delete message UIDs.",
    "email.copy_messages": "Copy message UIDs.",
    "email.move_messages": "Move message UIDs.",
    "email.write_message": "Send email.",
    "email.create_mailbox": "Create mailbox.",
    "email.rename_mailbox": "Rename mailbox.",
    "email.delete_mailbox": "Delete mailbox.",
    "check_email_connection": "Check mail connection.",
    "list_mailboxes": "List mailboxes.",
    "list_email_messages": "List mailbox messages.",
    "read_email_message": "Read email message.",
    "read_email_attachment": "Read email attachment.",
    "delete_email_messages": "Delete message UIDs.",
    "copy_email_messages": "Copy message UIDs.",
    "move_email_messages": "Move message UIDs.",
    "send_email": "Send email.",
    "create_mailbox": "Create mailbox.",
    "rename_mailbox": "Rename mailbox.",
    "delete_mailbox": "Delete mailbox.",
    "memory.lookup": "Search stored memories.",
    "memory.write": "Write memory note.",
    "lookup_memory": "Search stored memories.",
    "write_memory": "Write memory note.",
    "admin.set_remote_alias": "Set node remote alias.",
    "admin.clear_remote_alias": "Clear node remote alias.",
    "admin.resolve_remote_alias": "Show node remote alias.",
    "admin.list_nodes": "List tree nodes.",
    "admin.dump_node": "Dump node subtree JSON.",
    "admin.add_perm": "Grant node rights.",
    "admin.rm_perm": "Remove node rights.",
    "admin.list_perm": "List node grants.",
    "admin.create_user": "Create backend user.",
    "admin.set_password": "Set user password.",
    "admin.set_role": "Set user role.",
    "admin.enable_user": "Enable backend user.",
    "admin.disable_user": "Disable backend user.",
    "admin.list_users": "List backend users.",
    "admin_set_remote_alias": "Set node remote alias.",
    "admin_clear_remote_alias": "Clear node remote alias.",
    "admin_resolve_remote_alias": "Show node remote alias.",
    "admin_list_nodes": "List tree nodes.",
    "admin_dump_node": "Dump node subtree JSON.",
    "admin_add_perm": "Grant node rights.",
    "admin_rm_perm": "Remove node rights.",
    "admin_list_perm": "List node grants.",
    "admin_create_user": "Create backend user.",
    "admin_set_password": "Set user password.",
    "admin_set_role": "Set user role.",
    "admin_enable_user": "Enable backend user.",
    "admin_disable_user": "Disable backend user.",
    "admin_list_users": "List backend users.",
    "browser.get_url": "Get browser URL.",
    "browser.set_url": "Set browser URL.",
    "get_browser_url": "Get browser URL.",
    "set_browser_url": "Set browser URL.",
    "cache_image": "Cache a remote image and return a backend-local image URL.",
    "shell.exec": "Run unsafe shell command.",
    "exec_command": "Run unsafe shell command.",
    "repo_map": "Find likely files/symbols for query.",
    "symbol_lookup": "Find declarations/definitions by symbol name.",
    "search_code_lexical": "Ripgrep text/code search.",
    "expand_neighbors": "Expand symbol graph neighbors.",
    "memory_lookup": "Search repository memory notes.",
    "read_span": "Read path lines start_line through end_line.",
    "read_file": "Read file; use line_start=1 and line_end=200 for initial reads.",
    "write_memory_note": "Write repository memory note.",
    "get_file_hash": "Hash file for staleness.",
    "reindex_file": "Reindex one file.",
    "reindex_repo": "Reindex repository root.",
}
FILE_READ_DEFAULT_LINE_START = 1
FILE_READ_DEFAULT_LINE_END = 200
FILE_READ_LINE_START_KEYS = ("line_start", "start_line")
FILE_READ_LINE_END_KEYS = ("line_end", "end_line")
FILE_READ_RANGE_ARGUMENT_KEYS = frozenset((*FILE_READ_LINE_START_KEYS, *FILE_READ_LINE_END_KEYS))
FILE_READ_RANGE_REJECTION = (
    "Rejected file.read call: invalid line range. "
    "Use positive line_start and line_end values with line_end >= line_start."
)
GPT_EXECUTOR_TOOL_ALIASES = {
    "file.read": "read_text_file",
    "file.write": "write_file",
    "file.mkdir": "create_directory",
    "file.move": "move_file",
    "file.patch": "apply_patch",
    "file.list": "list_files",
    "file.find": "find_files",
    "file.classify": "classify_file",
    "file.stat": "stat_file",
    "file.search_text": "search_text",
    "document.read": "read_document",
    "git.exec": "run_git",
    "build.exec": "run_build",
    "python.load_module": "python_load_module",
    "python.list_packages": "python_list_packages",
    "python.package_add": "python_package_add",
    "python.call": "python_call",
    "python.restart_worker": "python_restart_worker",
    "python.retire_worker": "python_retire_worker",
    "email.check_connection": "check_email_connection",
    "email.list_mailboxes": "list_mailboxes",
    "email.list_messages": "list_email_messages",
    "email.read_message": "read_email_message",
    "email.read_attachment": "read_email_attachment",
    "email.delete_messages": "delete_email_messages",
    "email.copy_messages": "copy_email_messages",
    "email.move_messages": "move_email_messages",
    "email.write_message": "send_email",
    "email.create_mailbox": "create_mailbox",
    "email.rename_mailbox": "rename_mailbox",
    "email.delete_mailbox": "delete_mailbox",
    "memory.lookup": "lookup_memory",
    "memory.write": "write_memory",
    "admin.set_remote_alias": "admin_set_remote_alias",
    "admin.clear_remote_alias": "admin_clear_remote_alias",
    "admin.resolve_remote_alias": "admin_resolve_remote_alias",
    "admin.list_nodes": "admin_list_nodes",
    "admin.dump_node": "admin_dump_node",
    "admin.add_perm": "admin_add_perm",
    "admin.rm_perm": "admin_rm_perm",
    "admin.list_perm": "admin_list_perm",
    "admin.create_user": "admin_create_user",
    "admin.set_password": "admin_set_password",
    "admin.set_role": "admin_set_role",
    "admin.enable_user": "admin_enable_user",
    "admin.disable_user": "admin_disable_user",
    "admin.list_users": "admin_list_users",
    "browser.get_url": "get_browser_url",
    "browser.set_url": "set_browser_url",
    "cache_image": "cache_image",
    "shell.exec": "exec_command",
}
EXECUTOR_TOOL_ALIAS_TO_CANONICAL = {
    alias: canonical for canonical, alias in GPT_EXECUTOR_TOOL_ALIASES.items()
}
_GPT_EXECUTOR_TOOL_DESCRIPTION_OVERRIDES = {
    "read_text_file": (
        "Read a UTF-8 text file. For initial inspection, pass line_start=1 and line_end=200; "
        "expand the range only when needed."
    ),
    "write_file": (
        "Write a complete file. Use for new files or full-file replacement; use apply_patch for focused edits "
        "to existing text files."
    ),
    "create_directory": "Create a directory. Parent directories are created by default.",
    "move_file": "Move or rename a file or directory.",
    "apply_patch": (
        "Apply a patch to one or more text files. Prefer the standard apply_patch format with "
        "*** Begin Patch and explicit Update/Add/Delete File sections."
    ),
    "list_files": "List the immediate entries in a directory. Use this, not find_files, to list a directory.",
    "find_files": "Find files by name substring or glob from a base directory; requires query or glob.",
    "classify_file": "Identify a file or directory type, MIME type, size, and basic metadata.",
    "stat_file": "Return basic file or directory metadata.",
    "search_text": "Search for a literal text string under a file or directory.",
    "read_document": "Read a PDF, Office document, or image into structured model-friendly data.",
    "run_git": "Run a git command using argv, without a shell.",
    "run_build": "Run a whitelisted build or test command using argv, without a shell.",
    "exec_command": "Run a shell command with bash -lc on an unsafe executor.",
    "python_load_module": (
        "Load a Python .py file or package __init__.py from the executor workspace under a stable alias. "
        "This is not a security sandbox."
    ),
    "python_call": (
        "Call a public function from a module previously loaded by python_load_module. "
        "Set pass_context=true only when the function needs scoped file helpers."
    ),
    "python_list_packages": (
        "List modules loaded in this Python executor worker, including alias/import-as name and __version__."
    ),
    "python_package_add": (
        "Install Python packages into the virtualenv running this executor using sys.executable -m pip install."
    ),
    "python_restart_worker": (
        "Request a clean Python executor process restart. The supervisor should respawn after the worker exits."
    ),
    "python_retire_worker": (
        "Mark the Python executor worker for retirement. Restarting the worker is the unload mechanism."
    ),
}
_GPT_EXECUTOR_TOOL_SCHEMA_OVERRIDES: dict[str, dict[str, Any]] = {
    "read_text_file": {
        "type": "object",
        "required": ["path"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "File path to read."},
            "line_start": {
                "type": "integer",
                "description": "1-based first line to read. Defaults to 1 when line_end is provided.",
                "minimum": 1,
                "default": FILE_READ_DEFAULT_LINE_START,
            },
            "line_end": {
                "type": "integer",
                "description": "1-based last line to read. Defaults to 200 when line_start is provided.",
                "minimum": 1,
                "default": FILE_READ_DEFAULT_LINE_END,
            },
        },
    },
    "write_file": {
        "type": "object",
        "required": ["path", "content"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Target file path."},
            "content": {"type": "string", "description": "Complete file contents."},
            "encoding": {
                "type": "string",
                "description": "Use utf-8 for text or base64 for binary content. Defaults to utf-8.",
                "enum": ["utf-8", "base64"],
            },
        },
    },
    "create_directory": {
        "type": "object",
        "required": ["path"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Directory path to create."},
            "parents": {"type": "boolean", "description": "Create parent directories as needed. Defaults to true."},
            "exist_ok": {"type": "boolean", "description": "Do not fail if the directory exists. Defaults to true."},
        },
    },
    "move_file": {
        "type": "object",
        "required": ["old_path", "new_path"],
        "additionalProperties": False,
        "properties": {
            "old_path": {"type": "string", "description": "Existing source path."},
            "new_path": {"type": "string", "description": "Destination path."},
            "create_parent": {"type": "boolean", "description": "Create destination parents. Defaults to true."},
            "overwrite": {"type": "boolean", "description": "Replace an existing destination file when true."},
        },
    },
    "apply_patch": {
        "type": "object",
        "required": ["patch"],
        "additionalProperties": False,
        "properties": {
            "patch": {
                "type": "string",
                "description": (
                    "Patch body. Prefer the apply_patch format beginning with *** Begin Patch and ending "
                    "with *** End Patch."
                ),
            },
            "path": {
                "type": "string",
                "description": "Optional target file path for plain unified patches; omit for apply_patch format.",
            },
        },
    },
    "list_files": {
        "type": "object",
        "required": ["path"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Directory or file path to list."},
            "sort": {
                "type": "string",
                "enum": ["alpha", "size", "modified"],
                "description": "Sort entries by name, byte size, or modification time. Defaults to alpha.",
            },
            "reversed": {
                "type": "boolean",
                "description": "Reverse the selected sort order when true.",
            },
        },
    },
    "find_files": {
        "type": "object",
        "required": ["path"],
        "anyOf": [{"required": ["query"]}, {"required": ["glob"]}],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Base directory or file path."},
            "query": {
                "type": "string",
                "minLength": 1,
                "description": "Case-insensitive substring to match in names or paths. Required unless glob is set.",
            },
            "glob": {
                "type": "string",
                "minLength": 1,
                "description": "Glob pattern such as '*.py' or 'src/*test*'. Required unless query is set.",
            },
            "limit": {"type": "integer", "description": "Maximum matches to return."},
            "include_directories": {"type": "boolean", "description": "Include matching directories when true."},
        },
    },
    "classify_file": {
        "type": "object",
        "required": ["path"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Path to classify."},
        },
    },
    "stat_file": {
        "type": "object",
        "required": ["path"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Path to inspect."},
        },
    },
    "search_text": {
        "type": "object",
        "required": ["path", "query"],
        "additionalProperties": False,
        "properties": {
            "path": {"type": "string", "description": "Base file or directory path."},
            "query": {"type": "string", "description": "Literal text to search for."},
            "limit": {"type": "integer", "description": "Maximum matches to return."},
        },
    },
    "run_git": {
        "type": "object",
        "required": ["argv"],
        "additionalProperties": False,
        "properties": {
            "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "cwd": {"type": "string", "description": "Optional working directory."},
            "timeout_seconds": {"type": "integer", "description": "Optional command timeout."},
        },
    },
    "run_build": {
        "type": "object",
        "required": ["argv"],
        "additionalProperties": False,
        "properties": {
            "argv": {"type": "array", "items": {"type": "string"}, "minItems": 1},
            "cwd": {"type": "string", "description": "Optional working directory."},
            "timeout_seconds": {"type": "integer", "description": "Optional command timeout."},
        },
    },
    "exec_command": {
        "type": "object",
        "required": ["cmd"],
        "additionalProperties": False,
        "properties": {
            "cmd": {"type": "string", "description": "Shell command to execute with bash -lc."},
            "workdir": {"type": "string", "description": "Optional working directory."},
            "yield_time_ms": {
                "type": "integer",
                "description": "Accepted for GPT tool compatibility; currently ignored by the executor.",
            },
            "max_output_tokens": {
                "type": "integer",
                "description": "Accepted for GPT tool compatibility; currently ignored by the executor.",
            },
        },
    },
}


@dataclass(slots=True, frozen=True)
class ProviderFunctionTool:
    name: str
    description: str
    parameters_json_schema: dict[str, Any]
    openai_responses_type: str | None = None
    harmony_name: str | None = None


def canonical_executor_tool_name(tool_name: str) -> str:
    normalized = str(tool_name or "").strip()
    return EXECUTOR_TOOL_ALIAS_TO_CANONICAL.get(normalized, normalized)


def executor_tool_equivalent_names(tool_name: str) -> tuple[str, ...]:
    normalized = str(tool_name or "").strip()
    if not normalized:
        return ()
    canonical = canonical_executor_tool_name(normalized)
    names = [canonical]
    alias = GPT_EXECUTOR_TOOL_ALIASES.get(canonical)
    if alias:
        names.append(alias)
    if normalized not in names:
        names.append(normalized)
    return tuple(dict.fromkeys(name for name in names if name))


def coerce_file_read_line_range(arguments: Mapping[str, Any]) -> tuple[int, int] | None:
    if not any(key in arguments for key in FILE_READ_RANGE_ARGUMENT_KEYS):
        return None
    start = _coerce_file_read_line_number(
        _first_present_value(arguments, FILE_READ_LINE_START_KEYS),
        default=FILE_READ_DEFAULT_LINE_START,
        label="line_start",
    )
    end = _coerce_file_read_line_number(
        _first_present_value(arguments, FILE_READ_LINE_END_KEYS),
        default=FILE_READ_DEFAULT_LINE_END,
        label="line_end",
    )
    if end < start:
        raise RuntimeError("file.read requires line_end >= line_start.")
    return start, end


def _first_present_value(arguments: Mapping[str, Any], keys: Sequence[str]) -> Any:
    for key in keys:
        if key in arguments:
            return arguments.get(key)
    return None


def _coerce_file_read_line_number(value: Any, *, default: int, label: str) -> int:
    if value is None or value == "":
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"file.read {label} must be an integer.") from exc
    if number <= 0:
        raise RuntimeError(f"file.read {label} must be positive.")
    return number


def tool_to_canonical_payload(tool: ProviderFunctionTool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": tool.description,
        "parameters_json_schema": deepcopy(tool.parameters_json_schema),
    }


def tool_to_openai_responses_payload(tool: ProviderFunctionTool) -> dict[str, Any]:
    if tool.openai_responses_type:
        return {"type": tool.openai_responses_type}
    return {
        "type": "function",
        "name": tool.name,
        "description": tool.description,
        "parameters": deepcopy(tool.parameters_json_schema),
    }


def tool_to_function_call_payload(tool: ProviderFunctionTool) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": tool.description,
            "parameters": deepcopy(tool.parameters_json_schema),
        },
    }


def tool_to_compact_function_call_payload(tool: ProviderFunctionTool) -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": tool.name,
            "description": compact_tool_description(tool.name, tool.description),
            "parameters": compact_json_schema(tool.parameters_json_schema),
        },
    }


def tool_to_compact_canonical_payload(tool: ProviderFunctionTool) -> dict[str, Any]:
    return {
        "name": tool.name,
        "description": compact_tool_description(tool.name, tool.description),
        "parameters_json_schema": compact_json_schema(tool.parameters_json_schema),
    }


def compact_tool_description(tool_name: str, description: str) -> str:
    normalized_name = str(tool_name or "").strip()
    override = _COMPACT_TOOL_DESCRIPTIONS.get(normalized_name)
    if override is not None:
        return override
    text = " ".join(str(description or "").strip().split())
    if not text:
        return ""
    first_sentence = text.split(". ", 1)[0].rstrip(".")
    return first_sentence[:96].rstrip()


def compact_json_schema(schema: Mapping[str, Any]) -> dict[str, Any]:
    return _compact_schema_value(schema)


def _compact_schema_value(value: Any) -> Any:
    if isinstance(value, Mapping):
        compacted: dict[str, Any] = {}
        for key, nested in value.items():
            if key in _COMPACT_SCHEMA_DROP_KEYS:
                continue
            compacted[str(key)] = _compact_schema_value(nested)
        return compacted
    if isinstance(value, list):
        return [_compact_schema_value(item) for item in value]
    return deepcopy(value)


def decorate_tools_for_transport(
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]],
    *,
    tool_format: str,
) -> list[dict[str, Any]]:
    payloads = [_canonical_payload_from_any(tool) for tool in tools]
    if tool_format == XML_TOOL_FORMAT:
        decorated: list[dict[str, Any]] = []
        for payload in payloads:
            updated = dict(payload)
            updated["xml_schema"] = _render_xml_tool_definition(payload)
            decorated.append(updated)
        return decorated
    if tool_format != OPENAI_HARMONY_TOOL_FORMAT:
        return payloads
    assigned = harmony_name_by_tool_name(tools)
    decorated: list[dict[str, Any]] = []
    for payload in payloads:
        tool_name = str(payload.get("name") or "").strip()
        harmony_name = assigned.get(tool_name)
        updated = dict(payload)
        if harmony_name:
            updated["harmony_name"] = harmony_name
            updated["namespace"] = "functions"
            updated["recipient"] = f"functions.{harmony_name}"
        decorated.append(updated)
    return decorated


def harmony_name_by_tool_name(
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]],
) -> dict[str, str]:
    assigned: dict[str, str] = {}
    used: set[str] = set()
    for tool in tools:
        tool_name = _tool_name(tool)
        if not tool_name:
            continue
        preferred = _tool_harmony_name(tool)
        candidate = preferred or _make_harmony_tool_name(tool_name)
        unique = candidate
        suffix = 2
        while unique in used:
            unique = f"{candidate}_{suffix}"
            suffix += 1
        used.add(unique)
        assigned[tool_name] = unique
    return assigned


def extract_harmony_tool_calls(
    text: str,
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]],
) -> list[tuple[str, dict[str, Any]]]:
    normalized = str(text or "").strip()
    if not normalized:
        return []
    tool_name_by_harmony_name = {
        harmony_name: tool_name
        for tool_name, harmony_name in harmony_name_by_tool_name(tools).items()
    }
    known_tool_names = {_tool_name(tool) for tool in tools}
    calls: list[tuple[str, dict[str, Any]]] = []
    for match in _HARMONY_TOOL_CALL_RE.finditer(normalized):
        recipient = str(match.group("recipient") or "").strip()
        harmony_name = recipient.removeprefix("functions.").strip()
        tool_name = tool_name_by_harmony_name.get(harmony_name)
        if not tool_name and harmony_name in known_tool_names:
            tool_name = harmony_name
        if not tool_name:
            continue
        raw_arguments = str(match.group("body") or "").strip()
        try:
            parsed_arguments = json.loads(raw_arguments) if raw_arguments else {}
        except json.JSONDecodeError:
            parsed_arguments = {}
        arguments = dict(parsed_arguments) if isinstance(parsed_arguments, dict) else {}
        calls.append((tool_name, arguments))
    return calls


def preferred_tool_format_for_model(model: str) -> str | None:
    normalized = str(model or "").strip().lower()
    if not normalized:
        return None
    if _is_gpt_oss_model(normalized):
        return OPENAI_HARMONY_TOOL_FORMAT
    if is_nemotron_model(normalized):
        return XML_TOOL_FORMAT
    return None


def _is_gpt_oss_model(normalized: str) -> bool:
    if "gpt-oss" in normalized:
        return True
    parts = [part for part in re.split(r"[/:\s]+", normalized) if part]
    # Local deployments commonly expose GPT-OSS 20B/120B under short aliases.
    return any(part in {"gpt20", "gpt120"} for part in parts)


def is_nemotron_model(model: str) -> bool:
    normalized = str(model or "").strip().lower()
    if not normalized:
        return False
    if normalized.startswith("nemotron"):
        return True
    return any(part.startswith("nemotron") for part in re.split(r"[/:\s]+", normalized) if part)


def extract_xml_tool_calls(
    text: str,
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    _leading_text, calls = extract_xml_tool_calls_with_leading_text(text, tools)
    return calls


def extract_xml_tool_calls_with_leading_text(
    text: str,
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]] | None = None,
) -> tuple[str, list[tuple[str, dict[str, Any]]]]:
    normalized = str(text or "")
    matches = list(_XML_TOOL_CALL_BLOCK_RE.finditer(normalized))
    if not matches:
        return normalized, []
    allowed_tool_names = {_tool_name(tool) for tool in tools} if tools is not None else None
    calls: list[tuple[str, dict[str, Any]]] = []
    for match in matches:
        function_name = str(match.group("name") or "").strip()
        if not function_name:
            continue
        if allowed_tool_names is not None and function_name not in allowed_tool_names:
            continue
        body = str(match.group("body") or "")
        arguments: dict[str, Any] = {}
        for parameter_match in _XML_TOOL_PARAMETER_RE.finditer(body):
            parameter_name = str(parameter_match.group("name") or "").strip()
            if not parameter_name:
                continue
            raw_value = str(parameter_match.group("value") or "").strip()
            arguments[parameter_name] = _coerce_xml_tool_argument(raw_value)
        calls.append((function_name, arguments))
    leading_content = normalized[: matches[0].start()].strip()
    return leading_content, calls


def render_tool_format_guidance(
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]],
    *,
    tool_format: str | None,
) -> str:
    if tool_format == OPENAI_HARMONY_TOOL_FORMAT:
        return render_harmony_tool_calling_guidance(tools)
    if tool_format == XML_TOOL_FORMAT:
        return render_xml_tool_calling_guidance(tools)
    return ""


def render_harmony_tool_calling_guidance(
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]],
) -> str:
    payloads = [_canonical_payload_from_any(tool) for tool in tools if _tool_name(tool)]
    if not payloads:
        return ""
    harmony_names = harmony_name_by_tool_name(payloads)
    lines = [
        "Harmony tool calling is enabled for this model.",
        "When you need a tool, emit exactly:",
        "<|channel|>commentary to=functions.TOOL_NAME <|constrain|>json",
        "<|message|>{\"arg\":\"value\"}<|call|>",
        "Use only the function recipients and canonical tool names listed below.",
        "Whitelisted tools:",
    ]
    for payload in payloads:
        tool_name = str(payload.get("name") or "").strip()
        if not tool_name:
            continue
        harmony_name = harmony_names.get(tool_name, tool_name)
        detail = _render_xml_tool_summary(payload).removeprefix(f"- {tool_name}:").strip()
        lines.append(f"- functions.{harmony_name} -> {tool_name}: {detail}".rstrip(": ").strip())
    return "\n".join(line for line in lines if line.strip())


def render_xml_tool_calling_guidance(
    tools: Sequence[ProviderFunctionTool | Mapping[str, Any]],
) -> str:
    payloads = [_canonical_payload_from_any(tool) for tool in tools if _tool_name(tool)]
    if not payloads:
        return ""
    lines = [
        "XML tool calling is enabled for this model.",
        "When you need a tool, emit exactly:",
        "<tool_call>",
        "<function=TOOL_NAME>",
        "<parameter=ARG_NAME>JSON_VALUE</parameter>",
        "</function>",
        "</tool_call>",
        (
            "Use only the whitelisted tool names and parameter names below. "
            "Omit parameters you are not using. Encode arrays, objects, booleans, numbers, and null as JSON inside the parameter tag."
        ),
        "Whitelisted tools:",
    ]
    lines.extend(_render_xml_tool_summary(payload) for payload in payloads)
    return "\n".join(line for line in lines if line.strip())


FILE_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="file.read",
        description=(
            "Read a UTF-8 text file from a connected executor. For initial inspection, pass line_start=1 "
            "and line_end=200; expand the range only when needed."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "File path to read."},
                "line_start": {
                    "type": "integer",
                    "description": "1-based first line to read. Defaults to 1 when line_end is provided.",
                    "minimum": 1,
                    "default": FILE_READ_DEFAULT_LINE_START,
                },
                "line_end": {
                    "type": "integer",
                    "description": "1-based last line to read. Defaults to 200 when line_start is provided.",
                    "minimum": 1,
                    "default": FILE_READ_DEFAULT_LINE_END,
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="file.write",
        description="Write text or base64-decoded bytes to a file on a connected executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["path", "content"],
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "content": {
                    "type": "string",
                    "description": "Full replacement content, as UTF-8 text or base64 data.",
                },
                "encoding": {
                    "type": "string",
                    "description": "Content encoding. Use 'utf-8' for text or 'base64' for binary uploads.",
                    "enum": ["utf-8", "base64"],
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="file.mkdir",
        description="Create a directory on a connected executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Directory path to create."},
                "parents": {
                    "type": "boolean",
                    "description": "Create parent directories as needed. Defaults to true.",
                },
                "exist_ok": {
                    "type": "boolean",
                    "description": "Do not fail if the directory already exists. Defaults to true.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="file.move",
        description="Move or rename a file or directory on a connected executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["old_path", "new_path"],
            "properties": {
                "old_path": {
                    "type": "string",
                    "description": "Existing source path to move or rename.",
                },
                "new_path": {
                    "type": "string",
                    "description": "Destination path after the move or rename.",
                },
                "create_parent": {
                    "type": "boolean",
                    "description": "Create destination parent directories as needed. Defaults to true.",
                },
                "overwrite": {
                    "type": "boolean",
                    "description": "Replace an existing destination file when true.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="file.patch",
        description="Apply a textual patch to a file on a connected executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["path", "patch"],
            "properties": {
                "path": {"type": "string", "description": "Target file path."},
                "patch": {"type": "string", "description": "Patch text to apply."},
            },
        },
    ),
    ProviderFunctionTool(
        name="file.list",
        description=(
            "List immediate files or directories under a path on a connected executor. "
            "Use this, not file.find, to list a directory."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "Directory or file path to inspect."},
                "sort": {
                    "type": "string",
                    "enum": ["alpha", "size", "modified"],
                    "description": "Sort entries by name, byte size, or modification time. Defaults to alpha.",
                },
                "reversed": {
                    "type": "boolean",
                    "description": "Reverse the selected sort order when true.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="file.find",
        description=(
            "Find files or directories by name substring or glob under a path on a connected executor. "
            "Requires query or glob; use file.list to list a directory."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "anyOf": [{"required": ["query"]}, {"required": ["glob"]}],
            "additionalProperties": False,
            "properties": {
                "path": {"type": "string", "description": "Directory or file path to search under."},
                "query": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Case-insensitive substring to match in names or relative paths. Required unless glob is set.",
                },
                "glob": {
                    "type": "string",
                    "minLength": 1,
                    "description": "Glob pattern such as '*.pdf' or 'drivers/*hwmon*'. Required unless query is set.",
                },
                "limit": {"type": "integer", "description": "Maximum number of matches to return."},
                "include_directories": {
                    "type": "boolean",
                    "description": "Whether to include directory matches in addition to files.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="file.classify",
        description="Classify a file or directory on a connected executor, similar to the unix file command.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Path to classify."},
            },
        },
    ),
    ProviderFunctionTool(
        name="file.stat",
        description="Return file or directory metadata for a path on a connected executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Path to inspect."},
            },
        },
    ),
    ProviderFunctionTool(
        name="file.search_text",
        description="Search for plain text within files on a connected executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["path", "query"],
            "properties": {
                "path": {"type": "string", "description": "Base file or directory path to search."},
                "query": {"type": "string", "description": "Plain text query to search for."},
            },
        },
    ),
)

DOCUMENT_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="document.read",
        description=(
            "Read a supported document from a connected document executor and return structured data. "
            "Supports PDF, DOC(X), PPT(X), XLS(X), and common image formats when the executor has a compatible parser."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["path"],
            "properties": {
                "path": {"type": "string", "description": "Document path to read."},
            },
        },
    ),
)

GIT_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="git.exec",
        description=(
            "Run a git command on a connected executor that was started with --enable git. "
            "This uses direct argv execution, not a shell."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["argv"],
            "properties": {
                "argv": {
                    "type": "array",
                    "description": "Git arguments, for example ['status', '--short'] or ['diff', '--stat'].",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
                "cwd": {"type": "string", "description": "Optional working directory for the git command."},
                "timeout_seconds": {"type": "integer", "description": "Optional timeout for the command."},
            },
        },
    ),
)

BUILD_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="build.exec",
        description=(
            "Run a whitelisted build command on a connected executor that was started with --enable build. "
            "Allowed commands include make, cmake, ctest, ninja, meson, mvn, gradle, bazel, pants, and approved local wrappers."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["argv"],
            "properties": {
                "argv": {
                    "type": "array",
                    "description": "Command argv, for example ['make', 'test'] or ['./gradlew', 'build'].",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
                "cwd": {"type": "string", "description": "Optional working directory for the build command."},
                "timeout_seconds": {"type": "integer", "description": "Optional timeout for the command."},
            },
        },
    ),
)

PYTHON_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="python.load_module",
        description=(
            "Load a Python module from a connected Python executor's allowed workspace roots under a stable alias. "
            "This uses the executor's interpreter and is not a security sandbox."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["module_path", "alias"],
            "additionalProperties": False,
            "properties": {
                "module_path": {
                    "type": "string",
                    "description": (
                        "Relative or absolute path to a .py file, package directory, or package __init__.py."
                    ),
                },
                "alias": {
                    "type": "string",
                    "description": "Stable alias used later by python.call.",
                },
                "is_package": {
                    "type": "boolean",
                    "description": "Set true when loading a package directory or __init__.py.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="python.call",
        description=(
            "Call a public function from a Python module previously loaded under an alias. "
            "Private function names beginning with '_' are rejected."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["alias", "function"],
            "additionalProperties": False,
            "properties": {
                "alias": {
                    "type": "string",
                    "description": "Alias returned by python.load_module.",
                },
                "function": {
                    "type": "string",
                    "description": "Public callable name to invoke.",
                },
                "args": {
                    "type": "array",
                    "description": "Positional JSON arguments. Defaults to an empty list.",
                    "items": {},
                },
                "kwargs": {
                    "type": "object",
                    "description": "Keyword JSON arguments. Defaults to an empty object.",
                },
                "pass_context": {
                    "type": "boolean",
                    "description": "When true, pass a narrow file helper context as the first argument.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="python.list_packages",
        description=(
            "List Python modules loaded in this executor worker, including registered alias "
            "and __version__ when present."
        ),
        parameters_json_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    ),
    ProviderFunctionTool(
        name="python.package_add",
        description=(
            "Install one or more Python package specs into the virtualenv running this executor. "
            "Uses the current interpreter's pip and recommends a worker restart after success."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["packages"],
            "additionalProperties": False,
            "properties": {
                "packages": {
                    "type": "array",
                    "description": "Package specs such as ['requests==2.32.3'].",
                    "items": {"type": "string"},
                    "minItems": 1,
                },
                "upgrade": {
                    "type": "boolean",
                    "description": "Pass --upgrade to pip install.",
                },
                "timeout_seconds": {
                    "type": "integer",
                    "description": "Install timeout in seconds. Defaults to 600.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="python.restart_worker",
        description=(
            "Request a clean Python executor worker restart. The worker exits after submitting this result, "
            "and an external supervisor should respawn it."
        ),
        parameters_json_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    ),
    ProviderFunctionTool(
        name="python.retire_worker",
        description=(
            "Mark the Python executor worker for retirement. Worker restart is the supported way to unload modules."
        ),
        parameters_json_schema={
            "type": "object",
            "additionalProperties": False,
            "properties": {},
        },
    ),
)
PYTHON_TOOL_NAMES = tuple(tool.name for tool in PYTHON_TOOL_DEFINITIONS)

EMAIL_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="email.check_connection",
        description="Check IMAP/SMTP connectivity and account defaults on a connected email executor.",
        parameters_json_schema={"type": "object", "properties": {}},
    ),
    ProviderFunctionTool(
        name="email.list_mailboxes",
        description="List mailboxes or folders from a connected email executor.",
        parameters_json_schema={"type": "object", "properties": {}},
    ),
    ProviderFunctionTool(
        name="email.list_messages",
        description="List messages from a mailbox on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "mailbox": {"type": "string", "description": "Mailbox to read from. Defaults to INBOX."},
                "limit": {"type": "integer", "description": "Maximum number of messages to return."},
                "search": {
                    "type": "string",
                    "description": "Raw IMAP search query, for example ALL or UNSEEN.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="email.read_message",
        description="Read message headers, body, and attachment metadata from a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["uid"],
            "properties": {
                "mailbox": {
                    "type": "string",
                    "description": "Mailbox containing the message. Defaults to INBOX.",
                },
                "uid": {"type": "string", "description": "IMAP UID of the message to read."},
                "body_limit_chars": {
                    "type": "integer",
                    "description": "Maximum body characters to return per body variant.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="email.read_attachment",
        description="Read one attachment from a message on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["uid"],
            "properties": {
                "mailbox": {
                    "type": "string",
                    "description": "Mailbox containing the message. Defaults to INBOX.",
                },
                "uid": {
                    "type": "string",
                    "description": "IMAP UID of the message containing the attachment.",
                },
                "attachment_index": {"type": "integer", "description": "Zero-based attachment index."},
                "attachment_filename": {
                    "type": "string",
                    "description": "Attachment filename to select.",
                },
                "decode_text": {
                    "type": "boolean",
                    "description": "Decode text attachments as text when true.",
                },
                "max_bytes": {"type": "integer", "description": "Maximum attachment bytes to return."},
            },
        },
    ),
    ProviderFunctionTool(
        name="email.delete_messages",
        description="Delete one or more messages from a mailbox on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "mailbox": {
                    "type": "string",
                    "description": "Mailbox containing the messages. Defaults to INBOX.",
                },
                "uid": {"type": "string", "description": "Single IMAP UID to delete."},
                "uids": {
                    "type": ["array", "string"],
                    "description": "One or more IMAP UIDs to delete. May be an array or comma-separated string.",
                },
                "expunge": {
                    "type": "boolean",
                    "description": "Expunge immediately after marking deleted. Defaults to true.",
                },
            },
            "anyOf": [{"required": ["uid"]}, {"required": ["uids"]}],
        },
    ),
    ProviderFunctionTool(
        name="email.copy_messages",
        description="Copy one or more messages from one mailbox to another on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["destination_mailbox"],
            "properties": {
                "source_mailbox": {"type": "string", "description": "Source mailbox. Defaults to INBOX."},
                "destination_mailbox": {"type": "string", "description": "Destination mailbox."},
                "uid": {"type": "string", "description": "Single IMAP UID to copy."},
                "uids": {
                    "type": ["array", "string"],
                    "description": "One or more IMAP UIDs to copy. May be an array or comma-separated string.",
                },
            },
            "anyOf": [{"required": ["uid"]}, {"required": ["uids"]}],
        },
    ),
    ProviderFunctionTool(
        name="email.move_messages",
        description="Move one or more messages from one mailbox to another on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["destination_mailbox"],
            "properties": {
                "source_mailbox": {"type": "string", "description": "Source mailbox. Defaults to INBOX."},
                "destination_mailbox": {"type": "string", "description": "Destination mailbox."},
                "uid": {"type": "string", "description": "Single IMAP UID to move."},
                "uids": {
                    "type": ["array", "string"],
                    "description": "One or more IMAP UIDs to move. May be an array or comma-separated string.",
                },
            },
            "anyOf": [{"required": ["uid"]}, {"required": ["uids"]}],
        },
    ),
    ProviderFunctionTool(
        name="email.write_message",
        description="Send an email through a connected email executor using SMTP.",
        parameters_json_schema={
            "type": "object",
            "required": ["to", "subject"],
            "properties": {
                "to": {
                    "type": ["array", "string"],
                    "description": "Recipient or recipient list for the To field.",
                },
                "cc": {"type": ["array", "string"], "description": "Optional CC recipients."},
                "bcc": {"type": ["array", "string"], "description": "Optional BCC recipients."},
                "subject": {"type": "string", "description": "Message subject."},
                "text_body": {"type": "string", "description": "Plain-text body."},
                "html_body": {"type": "string", "description": "Optional HTML body."},
                "from_email": {
                    "type": "string",
                    "description": "Optional override for the From email address.",
                },
                "from_name": {
                    "type": "string",
                    "description": "Optional override for the From display name.",
                },
                "save_copy": {
                    "type": "boolean",
                    "description": "Whether to append a copy to the configured sent mailbox.",
                },
                "attachments": {
                    "type": "array",
                    "description": "Optional base64 attachments.",
                    "items": {
                        "type": "object",
                        "required": ["filename", "content_base64"],
                        "properties": {
                            "filename": {"type": "string"},
                            "content_base64": {"type": "string"},
                            "content_type": {"type": "string"},
                        },
                    },
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="email.create_mailbox",
        description="Create a mailbox or folder on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["mailbox"],
            "properties": {"mailbox": {"type": "string", "description": "Mailbox name to create."}},
        },
    ),
    ProviderFunctionTool(
        name="email.rename_mailbox",
        description="Rename a mailbox or folder on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["old_mailbox", "new_mailbox"],
            "properties": {
                "old_mailbox": {"type": "string", "description": "Existing mailbox name."},
                "new_mailbox": {"type": "string", "description": "New mailbox name."},
            },
        },
    ),
    ProviderFunctionTool(
        name="email.delete_mailbox",
        description="Delete a mailbox or folder on a connected email executor.",
        parameters_json_schema={
            "type": "object",
            "required": ["mailbox"],
            "properties": {"mailbox": {"type": "string", "description": "Mailbox name to delete."}},
        },
    ),
)
EMAIL_TOOL_NAMES = tuple(tool.name for tool in EMAIL_TOOL_DEFINITIONS)

MEMORY_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="memory.lookup",
        description="Search category-scoped memories from a connected memory executor.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "Text to search in available memories. Leave empty for recent memories.",
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of memories to return.",
                    "minimum": 1,
                    "maximum": 100,
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="memory.write",
        description="Write a structured memory note for the current category or its parent category.",
        parameters_json_schema={
            "type": "object",
            "required": ["summary"],
            "properties": {
                "summary": {"type": "string", "description": "Short memory summary to save."},
                "facts": {
                    "type": "array",
                    "description": "Optional concrete facts to store with the memory.",
                    "items": {"type": "string"},
                },
                "confidence": {
                    "type": "number",
                    "description": "Optional confidence score between 0 and 1.",
                },
                "scope": {
                    "type": "string",
                    "description": "Where to write the memory relative to the current conversation category.",
                    "enum": ["current_category", "parent_category"],
                },
            },
        },
    ),
)

ADMIN_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="admin.set_remote_alias",
        description="Attach a lazy remote alias to a project or category node. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["node_path", "host", "port"],
            "properties": {
                "node_path": {"type": "string", "description": "Node path, integer id, or stable node id."},
                "host": {"type": "string", "description": "Remote backend host."},
                "port": {"type": "integer", "description": "Remote backend port."},
                "remote_path": {"type": "string", "description": "Remote path to mount. Defaults to /."},
                "label": {"type": "string", "description": "Optional display label for the remote alias."},
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.clear_remote_alias",
        description="Remove a remote alias from a node. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["node_path"],
            "properties": {"node_path": {"type": "string", "description": "Node path, integer id, or stable node id."}},
        },
    ),
    ProviderFunctionTool(
        name="admin.resolve_remote_alias",
        description="Return the remote alias endpoint for a node. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["node_path"],
            "properties": {"node_path": {"type": "string", "description": "Node path, integer id, or stable node id."}},
        },
    ),
    ProviderFunctionTool(
        name="admin.list_nodes",
        description="List tree nodes below a parent path, node id, stable node id, or virtual root. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "parent_node": {
                    "type": "string",
                    "description": "Parent path, integer id, stable node id, or 0/top/root. Defaults to 0.",
                },
                "recursive": {"type": "boolean", "description": "List the full descendant subtree."},
                "include_archived": {"type": "boolean", "description": "Include archived conversations."},
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.dump_node",
        description="Write a recursive JSON dump of a node's children, stopping at aliases. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["node_path"],
            "properties": {
                "node_path": {"type": "string", "description": "Source node path, integer id, stable node id, or 0/top/root."},
                "include_root": {"type": "boolean", "description": "Include the selected node itself instead of only its children."},
                "include_archived": {"type": "boolean", "description": "Include archived conversations."},
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.add_perm",
        description="Grant a user rights to a node. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["user_path", "node_path", "permission_set"],
            "properties": {
                "user_path": {"type": "string", "description": "User login, user id, or user path ending in login."},
                "node_path": {"type": "string", "description": "Node path or node id to modify."},
                "permission_set": {
                    "type": "string",
                    "description": "Comma/space separated rights or aliases such as read, rw, full.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.rm_perm",
        description="Remove a user's rights from a node. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["user_path", "node_path", "permission_set"],
            "properties": {
                "user_path": {"type": "string", "description": "User login, user id, or user path ending in login."},
                "node_path": {"type": "string", "description": "Node path or node id to modify."},
                "permission_set": {
                    "type": "string",
                    "description": "Comma/space separated rights or aliases such as read, rw, full.",
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.list_perm",
        description="List access-group grants, optionally filtered by node. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "properties": {
                "node_path": {"type": "string", "description": "Optional node path or node id filter."},
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.create_user",
        description="Create a backend login user. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["login", "password"],
            "properties": {
                "login": {"type": "string", "description": "Login name."},
                "password": {"type": "string", "description": "Initial password."},
                "name": {"type": "string", "description": "Display name. Defaults to login."},
                "role": {
                    "type": "string",
                    "enum": ["admin", "agent", "agent_connector", "connector", "executor", "guest", "user"],
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.set_password",
        description="Set a backend user's password. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["user_path", "password"],
            "properties": {
                "user_path": {"type": "string", "description": "User login, user id, or user path ending in login."},
                "password": {"type": "string", "description": "New password."},
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.set_role",
        description="Set a backend user's role. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["user_path", "role"],
            "properties": {
                "user_path": {"type": "string", "description": "User login, user id, or user path ending in login."},
                "role": {
                    "type": "string",
                    "enum": ["admin", "agent", "agent_connector", "connector", "executor", "guest", "user"],
                },
            },
        },
    ),
    ProviderFunctionTool(
        name="admin.enable_user",
        description="Enable a disabled backend login user. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["user_path"],
            "properties": {"user_path": {"type": "string", "description": "User login, user id, or user path."}},
        },
    ),
    ProviderFunctionTool(
        name="admin.disable_user",
        description="Disable a backend login user. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "required": ["user_path"],
            "properties": {"user_path": {"type": "string", "description": "User login, user id, or user path."}},
        },
    ),
    ProviderFunctionTool(
        name="admin.list_users",
        description="List backend login users. Temporary privileged admin tool.",
        parameters_json_schema={
            "type": "object",
            "properties": {"include_disabled": {"type": "boolean", "description": "Include disabled users."}},
        },
    ),
)
ADMIN_TOOL_NAMES = tuple(tool.name for tool in ADMIN_TOOL_DEFINITIONS)

BROWSER_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="browser.get_url",
        description="Return the current page URL from a connected browser executor.",
        parameters_json_schema={"type": "object", "properties": {}},
    ),
    ProviderFunctionTool(
        name="browser.set_url",
        description="Navigate a connected browser executor to a URL.",
        parameters_json_schema={
            "type": "object",
            "required": ["url"],
            "properties": {
                "url": {"type": "string", "description": "Destination URL to open in the browser."},
            },
        },
    ),
)

SHELL_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="shell.exec",
        description=(
            "Run a shell command on a connected unsafe executor. "
            "Use only when file tools are insufficient and a concrete shell action is required."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["command"],
            "properties": {
                "command": {
                    "type": "string",
                    "description": "Shell command to execute with bash -lc on the executor machine.",
                },
                "cwd": {
                    "type": "string",
                    "description": "Optional working directory for the command.",
                },
            },
        },
    ),
)

IMAGE_CACHE_TOOL_DEFINITIONS = (
    ProviderFunctionTool(
        name="cache_image",
        description=(
            "Download a remote image URL through a connected image-cache executor and return a backend-local "
            "cached_url suitable for inline rendering. Use after finding a direct image URL when third-party "
            "hotlinking may fail."
        ),
        parameters_json_schema={
            "type": "object",
            "required": ["url"],
            "properties": {
                "url": {
                    "type": "string",
                    "description": "Direct remote image URL to cache.",
                },
                "max_bytes": {
                    "type": "integer",
                    "description": "Optional maximum image size to fetch in bytes. Defaults to the executor limit.",
                },
            },
        },
    ),
)


_CANONICAL_EXECUTOR_TOOL_DEFINITIONS = (
    *FILE_TOOL_DEFINITIONS,
    *DOCUMENT_TOOL_DEFINITIONS,
    *GIT_TOOL_DEFINITIONS,
    *BUILD_TOOL_DEFINITIONS,
    *PYTHON_TOOL_DEFINITIONS,
    *EMAIL_TOOL_DEFINITIONS,
    *MEMORY_TOOL_DEFINITIONS,
    *ADMIN_TOOL_DEFINITIONS,
    *BROWSER_TOOL_DEFINITIONS,
    *IMAGE_CACHE_TOOL_DEFINITIONS,
    *SHELL_TOOL_DEFINITIONS,
)
_CANONICAL_EXECUTOR_TOOL_DEFINITIONS_BY_NAME = {
    tool.name: tool for tool in _CANONICAL_EXECUTOR_TOOL_DEFINITIONS
}


def _alias_executor_tool(canonical_name: str, alias_name: str) -> ProviderFunctionTool:
    canonical_tool = _CANONICAL_EXECUTOR_TOOL_DEFINITIONS_BY_NAME[canonical_name]
    description = _GPT_EXECUTOR_TOOL_DESCRIPTION_OVERRIDES.get(alias_name)
    schema = _GPT_EXECUTOR_TOOL_SCHEMA_OVERRIDES.get(alias_name)
    return ProviderFunctionTool(
        name=alias_name,
        description=description
        or compact_tool_description(alias_name, canonical_tool.description)
        or canonical_tool.description,
        parameters_json_schema=deepcopy(schema or canonical_tool.parameters_json_schema),
        harmony_name=alias_name,
    )


GPT_EXECUTOR_TOOL_DEFINITIONS = tuple(
    _alias_executor_tool(canonical_name, alias_name)
    for canonical_name, alias_name in GPT_EXECUTOR_TOOL_ALIASES.items()
)

WEB_SEARCH_TOOL = ProviderFunctionTool(
    name="web_search",
    description="Search the web for current information and return ranked results with titles, URLs, and snippets.",
    parameters_json_schema={
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {"type": "string", "description": "The web search query."},
            "max_results": {
                "type": "integer",
                "description": "Maximum number of search results to return, up to 10.",
            },
        },
    },
    openai_responses_type="web_search",
)

WEB_FETCH_TOOL = ProviderFunctionTool(
    name="web_fetch",
    description="Fetch a web page by URL and return its main content.",
    parameters_json_schema={
        "type": "object",
        "required": ["url"],
        "properties": {
            "url": {"type": "string", "description": "The URL to fetch."},
        },
    },
)

WEB_IMAGE_SEARCH_TOOL = ProviderFunctionTool(
    name="web_image_search",
    description=(
        "Search image results for a meme, reaction image, GIF, or visual request and return ranked direct media URLs. "
        "Use this instead of ordinary web search when the final answer needs to be an image URL. "
        "Results are filtered to direct .gif, .jpg, .jpeg, .png, .webp, or .avif assets."
    ),
    parameters_json_schema={
        "type": "object",
        "required": ["query"],
        "properties": {
            "query": {
                "type": "string",
                "description": "Specific image or meme search query, including concrete clue words and aliases.",
            },
            "max_results": {
                "type": "integer",
                "description": "Maximum number of direct image results to return, up to 10.",
            },
        },
    },
)

WEB_TOOL_DEFINITIONS = (
    WEB_SEARCH_TOOL,
    WEB_FETCH_TOOL,
    WEB_IMAGE_SEARCH_TOOL,
)

REMOTE_FILE_TOOL_DEFINITIONS = tuple(
    tool for tool in GPT_EXECUTOR_TOOL_DEFINITIONS if canonical_executor_tool_name(tool.name).startswith("file.")
)
REMOTE_FILE_TOOL_NAMES = tuple(tool.name for tool in REMOTE_FILE_TOOL_DEFINITIONS)

BUILTIN_EXECUTOR_TOOL_DEFINITIONS = (
    *GPT_EXECUTOR_TOOL_DEFINITIONS,
    *_CANONICAL_EXECUTOR_TOOL_DEFINITIONS,
)
BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME = {
    tool.name: tool for tool in BUILTIN_EXECUTOR_TOOL_DEFINITIONS
}

_HARMONY_TOOL_CALL_RE = re.compile(
    r"to=(?P<recipient>functions\.[A-Za-z0-9_.]+)\b(?:(?!<\|message\|>).)*<\|message\|>(?P<body>.*?)(?:<\|call\|>)",
    re.DOTALL,
)
_XML_TOOL_CALL_BLOCK_RE = re.compile(
    r"<tool_call>\s*<function=(?P<name>[^>\n]+)>\s*(?P<body>.*?)</function>\s*</tool_call>",
    re.IGNORECASE | re.DOTALL,
)
_XML_TOOL_PARAMETER_RE = re.compile(
    r"<parameter=(?P<name>[^>\n]+)>\s*(?P<value>.*?)</parameter>",
    re.IGNORECASE | re.DOTALL,
)


def _canonical_payload_from_any(tool: ProviderFunctionTool | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(tool, ProviderFunctionTool):
        return tool_to_canonical_payload(tool)
    return dict(tool)


def _tool_name(tool: ProviderFunctionTool | Mapping[str, Any]) -> str:
    if isinstance(tool, ProviderFunctionTool):
        return str(tool.name or "").strip()
    return str(tool.get("name") or "").strip()


def _tool_harmony_name(tool: ProviderFunctionTool | Mapping[str, Any]) -> str:
    if isinstance(tool, ProviderFunctionTool):
        return str(tool.harmony_name or "").strip()
    return str(tool.get("harmony_name") or "").strip()


def _make_harmony_tool_name(tool_name: str) -> str:
    normalized = re.sub(r"[^A-Za-z0-9_]+", "_", str(tool_name or "").strip()).strip("_")
    if not normalized:
        normalized = "tool"
    if normalized[0].isdigit():
        normalized = f"tool_{normalized}"
    return normalized


def _coerce_xml_tool_argument(raw_value: str) -> Any:
    text = raw_value.strip()
    if not text:
        return ""
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text


def _render_xml_tool_definition(tool: Mapping[str, Any]) -> str:
    name = str(tool.get("name") or "").strip()
    description = str(tool.get("description") or "").strip()
    schema = tool.get("parameters_json_schema")
    parameter_lines: list[str] = []
    if isinstance(schema, Mapping):
        properties = schema.get("properties")
        required = set(str(item) for item in schema.get("required", []) if str(item).strip())
        if isinstance(properties, Mapping):
            for parameter_name, parameter_schema in properties.items():
                if not isinstance(parameter_schema, Mapping):
                    continue
                parameter_lines.append(
                    f'  <parameter name="{parameter_name}" required="{"true" if parameter_name in required else "false"}"'
                    f' type="{_json_schema_type_summary(parameter_schema) or "any"}">'
                    f'{str(parameter_schema.get("description") or "").strip()}'
                    "</parameter>"
                )
    parts = [f'<tool name="{name}">']
    if description:
        parts.append(f"  <description>{description}</description>")
    if parameter_lines:
        parts.append("  <parameters>")
        parts.extend(parameter_lines)
        parts.append("  </parameters>")
    parts.append("</tool>")
    return "\n".join(parts)


def _render_xml_tool_summary(tool: Mapping[str, Any]) -> str:
    name = str(tool.get("name") or "").strip()
    description = str(tool.get("description") or "").strip()
    schema = tool.get("parameters_json_schema")
    parameter_summaries: list[str] = []
    requirement_note = ""
    if isinstance(schema, Mapping):
        properties = schema.get("properties")
        required = set(str(item) for item in schema.get("required", []) if str(item).strip())
        if isinstance(properties, Mapping):
            for parameter_name, parameter_schema in properties.items():
                if not isinstance(parameter_schema, Mapping):
                    continue
                parameter_type = _json_schema_type_summary(parameter_schema) or "any"
                mode = "required" if parameter_name in required else "optional"
                default_note = ""
                if "default" in parameter_schema:
                    default_note = f" default={json.dumps(parameter_schema.get('default'), ensure_ascii=False)}"
                parameter_summaries.append(f"{parameter_name}:{parameter_type} {mode}{default_note}")
        requirement_note = _json_schema_requirement_note(schema)
    detail_parts: list[str] = []
    if description:
        detail_parts.append(description)
    if parameter_summaries:
        detail_parts.append("Parameters: " + "; ".join(parameter_summaries))
    if requirement_note:
        detail_parts.append("Constraint: " + requirement_note)
    detail = " ".join(part.strip() for part in detail_parts if part.strip())
    return f"- {name}: {detail}".rstrip(": ").strip()


def _json_schema_type_summary(schema: Mapping[str, Any]) -> str:
    raw_type = schema.get("type")
    if isinstance(raw_type, list):
        names = [str(item).strip() for item in raw_type if str(item).strip()]
        return "|".join(names)
    if raw_type is not None:
        return str(raw_type).strip()
    if "enum" in schema:
        return "enum"
    if "properties" in schema:
        return "object"
    if "items" in schema:
        return "array"
    return ""


def _json_schema_requirement_note(schema: Mapping[str, Any]) -> str:
    raw_any_of = schema.get("anyOf")
    if not isinstance(raw_any_of, Sequence):
        return ""
    groups: list[str] = []
    for item in raw_any_of:
        if not isinstance(item, Mapping):
            continue
        required = item.get("required")
        if not isinstance(required, Sequence):
            continue
        names = [str(name).strip() for name in required if str(name).strip()]
        if names:
            groups.append(" + ".join(names))
    if not groups:
        return ""
    return "one of " + " | ".join(groups) + " must be provided"


__all__ = [
    "ADMIN_TOOL_DEFINITIONS",
    "ADMIN_TOOL_NAMES",
    "BUILD_TOOL_DEFINITIONS",
    "BROWSER_TOOL_DEFINITIONS",
    "BUILTIN_EXECUTOR_TOOL_DEFINITIONS",
    "BUILTIN_EXECUTOR_TOOL_DEFINITIONS_BY_NAME",
    "DOCUMENT_TOOL_DEFINITIONS",
    "EMAIL_TOOL_DEFINITIONS",
    "EMAIL_TOOL_NAMES",
    "FILE_TOOL_DEFINITIONS",
    "GIT_TOOL_DEFINITIONS",
    "GPT_EXECUTOR_TOOL_ALIASES",
    "GPT_EXECUTOR_TOOL_DEFINITIONS",
    "IMAGE_CACHE_TOOL_DEFINITIONS",
    "EXECUTOR_TOOL_ALIAS_TO_CANONICAL",
    "FILE_READ_DEFAULT_LINE_END",
    "FILE_READ_DEFAULT_LINE_START",
    "FILE_READ_RANGE_ARGUMENT_KEYS",
    "MEMORY_TOOL_DEFINITIONS",
    "OPENAI_HARMONY_TOOL_FORMAT",
    "ProviderFunctionTool",
    "PYTHON_TOOL_DEFINITIONS",
    "PYTHON_TOOL_NAMES",
    "REMOTE_FILE_TOOL_DEFINITIONS",
    "REMOTE_FILE_TOOL_NAMES",
    "SHELL_TOOL_DEFINITIONS",
    "WEB_FETCH_TOOL",
    "WEB_IMAGE_SEARCH_TOOL",
    "WEB_SEARCH_TOOL",
    "WEB_TOOL_DEFINITIONS",
    "canonical_executor_tool_name",
    "coerce_file_read_line_range",
    "compact_json_schema",
    "compact_tool_description",
    "decorate_tools_for_transport",
    "executor_tool_equivalent_names",
    "extract_harmony_tool_calls",
    "extract_xml_tool_calls",
    "extract_xml_tool_calls_with_leading_text",
    "harmony_name_by_tool_name",
    "is_nemotron_model",
    "preferred_tool_format_for_model",
    "render_harmony_tool_calling_guidance",
    "render_tool_format_guidance",
    "render_xml_tool_calling_guidance",
    "tool_to_canonical_payload",
    "tool_to_compact_canonical_payload",
    "tool_to_compact_function_call_payload",
    "tool_to_function_call_payload",
    "tool_to_openai_responses_payload",
    "XML_TOOL_FORMAT",
]
