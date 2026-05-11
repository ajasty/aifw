from __future__ import annotations

from importlib import import_module


_EXPORT_MODULES = {
    "BaseExecutorApp": ".executor",
    "BaseExecutorToolRunner": ".executor",
    "DocumentExecutorToolRunner": ".document_executor",
    "EmailExecutorToolRunner": ".email_executor",
    "ExecutorToolRunner": ".file_executor",
    "FileExecutorToolRunner": ".file_executor",
    "FileOpenAuthTokenStore": ".openauth",
    "ImageCacheExecutorToolRunner": ".image_cache_executor",
    "MemoryExecutorToolRunner": ".memory_executor",
    "MemoryOpenAuthTokenStore": ".openauth",
    "OpenAuthAuthorizationRequest": ".openauth",
    "OpenAuthCallbackResult": ".openauth",
    "OpenAuthClient": ".openauth",
    "OpenAuthClientConfig": ".openauth",
    "OpenAuthError": ".openauth",
    "OpenAuthLoopbackReceiver": ".openauth",
    "OpenAuthMetadata": ".openauth",
    "OpenAuthStateMismatchError": ".openauth",
    "OpenAuthTimeoutError": ".openauth",
    "OpenAuthTokenSet": ".openauth",
    "OPENAI_HARMONY_TOOL_FORMAT": ".tool_support",
    "ProviderFunctionTool": ".tool_support",
    "XML_TOOL_FORMAT": ".tool_support",
    "canonical_executor_tool_name": ".tool_support",
    "decorate_tools_for_transport": ".tool_support",
    "executor_tool_equivalent_names": ".tool_support",
    "extract_harmony_tool_calls": ".tool_support",
    "extract_xml_tool_calls": ".tool_support",
    "extract_xml_tool_calls_with_leading_text": ".tool_support",
    "harmony_name_by_tool_name": ".tool_support",
    "is_nemotron_model": ".tool_support",
    "main": ".file_executor",
    "preferred_tool_format_for_model": ".tool_support",
    "render_tool_format_guidance": ".tool_support",
    "render_xml_tool_calling_guidance": ".tool_support",
    "tool_to_canonical_payload": ".tool_support",
    "tool_to_function_call_payload": ".tool_support",
    "tool_to_openai_responses_payload": ".tool_support",
}


def __getattr__(name: str) -> object:
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError(name)
    module = import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


__all__ = [
    "BaseExecutorApp",
    "BaseExecutorToolRunner",
    "DocumentExecutorToolRunner",
    "EmailExecutorToolRunner",
    "ExecutorToolRunner",
    "FileExecutorToolRunner",
    "FileOpenAuthTokenStore",
    "ImageCacheExecutorToolRunner",
    "MemoryExecutorToolRunner",
    "MemoryOpenAuthTokenStore",
    "OpenAuthAuthorizationRequest",
    "OpenAuthCallbackResult",
    "OpenAuthClient",
    "OpenAuthClientConfig",
    "OpenAuthError",
    "OpenAuthLoopbackReceiver",
    "OpenAuthMetadata",
    "OpenAuthStateMismatchError",
    "OpenAuthTimeoutError",
    "OpenAuthTokenSet",
    "OPENAI_HARMONY_TOOL_FORMAT",
    "ProviderFunctionTool",
    "XML_TOOL_FORMAT",
    "canonical_executor_tool_name",
    "decorate_tools_for_transport",
    "executor_tool_equivalent_names",
    "extract_harmony_tool_calls",
    "extract_xml_tool_calls",
    "extract_xml_tool_calls_with_leading_text",
    "harmony_name_by_tool_name",
    "is_nemotron_model",
    "main",
    "preferred_tool_format_for_model",
    "render_tool_format_guidance",
    "render_xml_tool_calling_guidance",
    "tool_to_canonical_payload",
    "tool_to_function_call_payload",
    "tool_to_openai_responses_payload",
]
