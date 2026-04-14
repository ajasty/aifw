from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from PyQt6.QtCore import QCoreApplication, QStandardPaths
from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication, QStyleFactory

from runtime_config import (
    BACKEND_CONNECT_TIMEOUT_SECONDS,
    BACKEND_DEFAULT_HOST,
    BACKEND_DEFAULT_PORT,
    BACKEND_REQUEST_TIMEOUT_SECONDS,
    BACKEND_STARTUP_TIMEOUT_SECONDS,
)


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

@dataclass(slots=True)
class AppPaths:
    base_dir: Path
    database_path: Path


def get_app_paths() -> AppPaths:
    app = QCoreApplication.instance()
    if app is None:
        generic_location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.GenericDataLocation)
        base_dir = Path(generic_location) / ORGANIZATION_NAME / APP_NAME
    else:
        location = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)
        base_dir = Path(location)
    base_dir.mkdir(parents=True, exist_ok=True)
    return AppPaths(base_dir=base_dir, database_path=base_dir / DB_FILENAME)


def apply_theme(app: QApplication, theme_name: str) -> None:
    theme = theme_name or "dark"
    app.setStyle(QStyleFactory.create("Fusion"))
    app.setPalette(_build_dark_palette() if theme == "dark" else _build_light_palette())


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


def _build_dark_palette() -> QPalette:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#12151a"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#e9edf2"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#0d1015"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#171c23"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#171c23"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#e9edf2"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#e9edf2"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#1a2028"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#e9edf2"))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#3576f6"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#92a0b3"))
    return palette


def _build_light_palette() -> QPalette:
    palette = QPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor("#f4f6f8"))
    palette.setColor(QPalette.ColorRole.WindowText, QColor("#1f2933"))
    palette.setColor(QPalette.ColorRole.Base, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#eef2f6"))
    palette.setColor(QPalette.ColorRole.ToolTipBase, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.ToolTipText, QColor("#1f2933"))
    palette.setColor(QPalette.ColorRole.Text, QColor("#1f2933"))
    palette.setColor(QPalette.ColorRole.Button, QColor("#e7edf4"))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor("#1f2933"))
    palette.setColor(QPalette.ColorRole.BrightText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.Highlight, QColor("#2f6fed"))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor("#ffffff"))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor("#718096"))
    return palette
