from __future__ import annotations


APP_NAME = "OpenAI Workspace Client"
APP_SLUG = "openai_workspace_client"
ORGANIZATION_NAME = "BaseUtils"
SETTINGS_NAMESPACE = "desktop"
DEFAULT_MODEL = "gpt-5.4"
AVAILABLE_MODELS = [
    "gpt-5.4",
    "gpt-5-mini",
    "gpt-4.1",
    "o3",
]
RESPONSE_PROFILE_OPTIONS = [
    "instant",
    "fast",
    "balanced",
    "pro",
]
CATEGORY_INSTRUCTION_MODE_OPTIONS = [
    "inherit",
    "override",
    "append",
]
REASONING_EFFORT_OPTIONS = [
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
]
PROFILE_TO_REASONING_EFFORT = {
    "instant": "minimal",
    "fast": "low",
    "balanced": "medium",
    "pro": "high",
}
OLLAMA_THINKING_MODEL_PREFIXES = (
    "deepseek-r1",
    "deepseek-v3.1",
    "gpt-oss",
    "nemotron-3-super",
    "qwen3",
)
OLLAMA_THINKING_REASONING_EFFORTS = {
    "medium",
    "high",
    "xhigh",
}
FAST_FLUSH_INTERVAL_MS = 150
IDLE_REFRESH_INTERVAL_MS = 3000
API_METRICS_REFRESH_INTERVAL_MS = 300000
API_METRICS_REQUEST_TIMEOUT_SECONDS = 20
DB_FILENAME = "workspace.sqlite3"


def ollama_model_supports_thinking(model: str) -> bool:
    normalized = model.strip().lower()
    return any(normalized.startswith(prefix) for prefix in OLLAMA_THINKING_MODEL_PREFIXES)


def ollama_reasoning_requests_thinking(model: str, reasoning_effort: str | None) -> bool:
    normalized_model = model.strip().lower()
    normalized = (reasoning_effort or "").strip().lower()
    if normalized_model.startswith("nemotron-3-super"):
        return normalized in {"low", "medium", "high", "xhigh"}
    return normalized in OLLAMA_THINKING_REASONING_EFFORTS


def ollama_think_argument_for_reasoning_effort(model: str, reasoning_effort: str | None) -> bool | str | None:
    normalized_model = model.strip().lower()
    normalized_effort = (reasoning_effort or "").strip().lower()
    if normalized_model.startswith("nemotron-3-super"):
        if normalized_effort in {"", "none", "minimal"}:
            return False
        if normalized_effort == "low":
            return "low"
        if normalized_effort in {"medium", "high", "xhigh"}:
            return "high"
        return None
    if not ollama_reasoning_requests_thinking(model, reasoning_effort):
        return None
    if normalized_model.startswith("gpt-oss"):
        return "high" if normalized_effort in {"high", "xhigh"} else "medium"
    return True
