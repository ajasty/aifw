from __future__ import annotations

from PyQt6.QtGui import QColor, QPalette
from PyQt6.QtWidgets import QApplication, QStyleFactory

from lib.workspace_defaults import (
    API_METRICS_REFRESH_INTERVAL_MS,
    API_METRICS_REQUEST_TIMEOUT_SECONDS,
    APP_NAME,
    APP_SLUG,
    AVAILABLE_MODELS,
    CATEGORY_INSTRUCTION_MODE_OPTIONS,
    DB_FILENAME,
    DEFAULT_MODEL,
    FAST_FLUSH_INTERVAL_MS,
    IDLE_REFRESH_INTERVAL_MS,
    ORGANIZATION_NAME,
    PROFILE_TO_REASONING_EFFORT,
    REASONING_EFFORT_OPTIONS,
    RESPONSE_PROFILE_OPTIONS,
    SETTINGS_NAMESPACE,
    ollama_model_supports_thinking,
    ollama_reasoning_requests_thinking,
    ollama_think_argument_for_reasoning_effort,
)
from lib.workspace_paths import AppPaths, get_app_paths


def apply_theme(app: QApplication, theme_name: str) -> None:
    theme = theme_name or "dark"
    app.setStyle(QStyleFactory.create("Fusion"))
    app.setPalette(_build_dark_palette() if theme == "dark" else _build_light_palette())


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
