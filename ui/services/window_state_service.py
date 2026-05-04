from __future__ import annotations

import json

from PyQt6.QtCore import QByteArray, QSettings

from ui.app.config import APP_NAME, ORGANIZATION_NAME


class WindowStateService:
    def __init__(self) -> None:
        self._settings = QSettings(ORGANIZATION_NAME, APP_NAME)

    def restore_main_window(self, window) -> None:
        geometry = self._settings.value("ui/main/geometry", QByteArray())
        state = self._settings.value("ui/main/state", QByteArray())
        if isinstance(geometry, QByteArray) and not geometry.isEmpty():
            window.restoreGeometry(geometry)
        if isinstance(state, QByteArray) and not state.isEmpty():
            window.restoreState(state)

    def save_main_window(self, window) -> None:
        self._settings.setValue("ui/main/geometry", window.saveGeometry())
        self._settings.setValue("ui/main/state", window.saveState())

    def restore_main_splitter(self, splitter) -> None:
        state = self._settings.value("ui/main/splitter", QByteArray())
        if isinstance(state, QByteArray) and not state.isEmpty():
            splitter.restoreState(state)

    def save_main_splitter(self, splitter) -> None:
        self._settings.setValue("ui/main/splitter", splitter.saveState())

    def get_tree_expanded_ids(self) -> list[str]:
        raw = self._settings.value("ui/main/tree_expanded_ids", "[]", type=str)
        try:
            values = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return [str(value) for value in values if str(value).strip()]

    def set_tree_expanded_ids(self, node_ids: list[object]) -> None:
        self._settings.setValue("ui/main/tree_expanded_ids", json.dumps(node_ids))

    def get_selected_tree_node_id(self) -> str | None:
        value = self._settings.value("ui/main/selected_tree_node_id", "")
        text = str(value).strip()
        return text or None

    def set_selected_tree_node_id(self, node_id: object | None) -> None:
        self._settings.setValue("ui/main/selected_tree_node_id", "" if node_id is None else str(node_id))

    def get_selected_tree_item_key(self) -> str | None:
        value = self._settings.value("ui/main/selected_tree_item_key", "")
        text = str(value).strip()
        return text or None

    def set_selected_tree_item_key(self, item_key: object | None) -> None:
        self._settings.setValue("ui/main/selected_tree_item_key", "" if item_key is None else str(item_key))

    def get_show_hidden_nodes(self) -> bool:
        return self._as_bool(self._settings.value("ui/main/show_hidden_nodes", False), default=False)

    def set_show_hidden_nodes(self, enabled: bool) -> None:
        self._settings.setValue("ui/main/show_hidden_nodes", bool(enabled))

    def get_tree_sort_mode(self) -> str:
        return str(self._settings.value("ui/main/tree_sort_mode", "manual")).strip() or "manual"

    def set_tree_sort_mode(self, sort_mode: str) -> None:
        self._settings.setValue("ui/main/tree_sort_mode", str(sort_mode))

    def get_open_chat_windows(self) -> list[int]:
        raw = self._settings.value("ui/chat/open_ids", "[]", type=str)
        try:
            values = json.loads(raw)
        except json.JSONDecodeError:
            return []
        return [int(value) for value in values]

    def set_open_chat_windows(self, conversation_ids: list[int]) -> None:
        self._settings.setValue("ui/chat/open_ids", json.dumps(conversation_ids))

    def restore_chat_window(self, conversation_id: int, window) -> None:
        geometry = self._settings.value(f"ui/chat/{conversation_id}/geometry", QByteArray())
        if isinstance(geometry, QByteArray) and not geometry.isEmpty():
            window.restoreGeometry(geometry)

    def save_chat_window(self, conversation_id: int, window) -> None:
        self._settings.setValue(f"ui/chat/{conversation_id}/geometry", window.saveGeometry())

    @staticmethod
    def _as_bool(value: object, *, default: bool) -> bool:
        if value is None:
            return default
        if isinstance(value, bool):
            return value
        normalized = str(value).strip().lower()
        if normalized in {"", "none"}:
            return default
        return normalized not in {"false", "0", "no", "off"}
