from __future__ import annotations

import json
import os

from PyQt6.QtCore import QSettings

from ui.app.config import APP_NAME, AVAILABLE_MODELS, DEFAULT_MODEL, ORGANIZATION_NAME
from backend.shared_settings import BackendGlobalSettings, BackendSettingsService


class GlobalSettings(BackendGlobalSettings):
    theme: str
    restore_open_windows: bool

    def __init__(
        self,
        *,
        api_key: str,
        resolved_api_key: str,
        admin_api_key: str,
        resolved_admin_api_key: str,
        authenticated_user_id: int | None,
        login_name: str,
        user_display_name: str,
        user_role: str,
        can_manage_global_settings: bool,
        agent_instructions: str,
        default_model: str,
        default_response_profile: str | None,
        default_reasoning_effort: str | None,
        default_instruction_text: str,
        default_temperature: float | None,
        new_conversation_inherits_project_settings: bool,
        auto_generate_titles: bool,
        theme: str,
        restore_open_windows: bool,
    ) -> None:
        super().__init__(
            api_key=api_key,
            resolved_api_key=resolved_api_key,
            admin_api_key=admin_api_key,
            resolved_admin_api_key=resolved_admin_api_key,
            authenticated_user_id=authenticated_user_id,
            login_name=login_name,
            user_display_name=user_display_name,
            user_role=user_role,
            can_manage_global_settings=can_manage_global_settings,
            agent_instructions=agent_instructions,
            default_model=default_model,
            default_response_profile=default_response_profile,
            default_reasoning_effort=default_reasoning_effort,
            default_instruction_text=default_instruction_text,
            default_temperature=default_temperature,
            new_conversation_inherits_project_settings=new_conversation_inherits_project_settings,
            auto_generate_titles=auto_generate_titles,
        )
        self.theme = theme
        self.restore_open_windows = restore_open_windows


class SettingsService:
    def __init__(self) -> None:
        self._settings = QSettings(ORGANIZATION_NAME, APP_NAME)
        self._backend_settings: BackendSettingsService | None = None

    def configure_backend(self, backend_settings_service: BackendSettingsService) -> None:
        self._backend_settings = backend_settings_service

    def get_api_key(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_api_key()
        value = self._settings.value("settings/openai_api_key", "", type=str)
        return value.strip()

    def get_resolved_api_key(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_resolved_api_key()
        stored = self.get_api_key()
        if stored:
            return stored
        return os.environ.get("OPENAI_API_KEY", "").strip()

    def set_api_key(self, api_key: str) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_api_key(api_key)
            return
        self._settings.setValue("settings/openai_api_key", api_key.strip())

    def get_admin_api_key(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_admin_api_key()
        value = self._settings.value("settings/openai_admin_api_key", "", type=str)
        return value.strip()

    def get_resolved_admin_api_key(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_resolved_admin_api_key()
        stored = self.get_admin_api_key()
        if stored:
            return stored
        from_env = os.environ.get("OPENAI_ADMIN_API_KEY", "").strip()
        if from_env:
            return from_env
        return self.get_resolved_api_key()

    def set_admin_api_key(self, api_key: str) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_admin_api_key(api_key)
            return
        self._settings.setValue("settings/openai_admin_api_key", api_key.strip())

    def get_user_display_name(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_user_display_name()
        value = self._settings.value("settings/user_display_name", "User", type=str)
        return value.strip() or "User"

    def get_authenticated_user_id(self) -> int | None:
        if self._backend_settings is not None:
            return self._backend_settings.get_authenticated_user_id()
        return None

    def set_user_display_name(self, user_display_name: str) -> None:
        clean = user_display_name.strip()
        if self._backend_settings is not None:
            return
        self._settings.setValue("settings/user_display_name", clean or "User")

    def get_agent_instructions(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_agent_instructions()
        return self._settings.value("settings/agent_instructions", "", type=str).strip()

    def set_agent_instructions(self, agent_instructions: str) -> None:
        text = agent_instructions.strip()
        if self._backend_settings is not None:
            self._backend_settings.set_agent_instructions(text)
            return
        self._settings.setValue("settings/agent_instructions", text)

    def get_default_model(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_default_model()
        value = self._settings.value("settings/default_model", DEFAULT_MODEL, type=str)
        return value.strip() or DEFAULT_MODEL

    def set_default_model(self, model: str) -> None:
        clean_model = model.strip() or DEFAULT_MODEL
        if self._backend_settings is not None:
            self._backend_settings.set_default_model(clean_model)
            self.remember_model(clean_model)
            return
        self._settings.setValue("settings/default_model", clean_model)
        self.remember_model(clean_model)

    def get_default_response_profile(self) -> str | None:
        if self._backend_settings is not None:
            return self._backend_settings.get_default_response_profile()
        value = self._settings.value("settings/default_response_profile", "", type=str)
        normalized = value.strip().lower()
        return normalized or None

    def set_default_response_profile(self, response_profile: str | None) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_default_response_profile(response_profile)
            return
        normalized = (response_profile or "").strip().lower()
        if not normalized:
            self._settings.remove("settings/default_response_profile")
            return
        self._settings.setValue("settings/default_response_profile", normalized)

    def get_default_reasoning_effort(self) -> str | None:
        if self._backend_settings is not None:
            return self._backend_settings.get_default_reasoning_effort()
        value = self._settings.value("settings/default_reasoning_effort", "", type=str)
        normalized = value.strip().lower()
        return normalized or None

    def set_default_reasoning_effort(self, reasoning_effort: str | None) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_default_reasoning_effort(reasoning_effort)
            return
        normalized = (reasoning_effort or "").strip().lower()
        if not normalized:
            self._settings.remove("settings/default_reasoning_effort")
            return
        self._settings.setValue("settings/default_reasoning_effort", normalized)

    def get_default_instruction_text(self) -> str:
        if self._backend_settings is not None:
            return self._backend_settings.get_default_instruction_text()
        return self._settings.value("settings/default_instruction_text", "", type=str).strip()

    def set_default_instruction_text(self, instruction_text: str) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_default_instruction_text(instruction_text)
            return
        self._settings.setValue("settings/default_instruction_text", instruction_text.strip())

    def get_default_temperature(self) -> float | None:
        if self._backend_settings is not None:
            return self._backend_settings.get_default_temperature()
        value = self._settings.value("settings/default_temperature", "", type=str).strip()
        if not value:
            return None
        try:
            return float(value)
        except ValueError:
            return None

    def set_default_temperature(self, temperature: float | None) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_default_temperature(temperature)
            return
        if temperature is None:
            self._settings.remove("settings/default_temperature")
            return
        self._settings.setValue("settings/default_temperature", str(temperature))

    def should_new_conversations_inherit_project_settings(self) -> bool:
        if self._backend_settings is not None:
            return self._backend_settings.should_new_conversations_inherit_project_settings()
        return self._as_bool(
            self._settings.value("settings/new_conversation_inherits_project_settings", True),
            default=True,
        )

    def set_new_conversations_inherit_project_settings(self, enabled: bool) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_new_conversations_inherit_project_settings(enabled)
            return
        self._settings.setValue("settings/new_conversation_inherits_project_settings", bool(enabled))

    def should_auto_generate_titles(self) -> bool:
        if self._backend_settings is not None:
            return self._backend_settings.should_auto_generate_titles()
        return self._as_bool(self._settings.value("settings/auto_generate_titles", True), default=True)

    def set_auto_generate_titles(self, enabled: bool) -> None:
        if self._backend_settings is not None:
            self._backend_settings.set_auto_generate_titles(enabled)
            return
        self._settings.setValue("settings/auto_generate_titles", bool(enabled))

    def get_theme(self) -> str:
        value = self._settings.value("settings/theme", "dark", type=str)
        return value if value in {"dark", "light"} else "dark"

    def set_theme(self, theme: str) -> None:
        self._settings.setValue("settings/theme", "light" if theme == "light" else "dark")

    def should_restore_open_windows(self) -> bool:
        return self._as_bool(self._settings.value("settings/restore_open_windows", True), default=True)

    def set_restore_open_windows(self, enabled: bool) -> None:
        self._settings.setValue("settings/restore_open_windows", bool(enabled))

    def get_global_settings(self) -> GlobalSettings:
        if self._backend_settings is not None:
            backend = self._backend_settings.get_global_settings()
        else:
            backend = BackendGlobalSettings(
                api_key=self.get_api_key(),
                resolved_api_key=self.get_resolved_api_key(),
                admin_api_key=self.get_admin_api_key(),
                resolved_admin_api_key=self.get_resolved_admin_api_key(),
                authenticated_user_id=None,
                login_name="",
                user_display_name=self.get_user_display_name(),
                user_role="admin",
                can_manage_global_settings=True,
                agent_instructions=self.get_agent_instructions(),
                default_model=self.get_default_model(),
                default_response_profile=self.get_default_response_profile(),
                default_reasoning_effort=self.get_default_reasoning_effort(),
                default_instruction_text=self.get_default_instruction_text(),
                default_temperature=self.get_default_temperature(),
                new_conversation_inherits_project_settings=self.should_new_conversations_inherit_project_settings(),
                auto_generate_titles=self.should_auto_generate_titles(),
            )
        return GlobalSettings(
            api_key=backend.api_key,
            resolved_api_key=backend.resolved_api_key,
            admin_api_key=backend.admin_api_key,
            resolved_admin_api_key=backend.resolved_admin_api_key,
            authenticated_user_id=getattr(backend, "authenticated_user_id", None),
            login_name=getattr(backend, "login_name", ""),
            user_display_name=getattr(backend, "user_display_name", "User"),
            user_role=getattr(backend, "user_role", "admin"),
            can_manage_global_settings=bool(getattr(backend, "can_manage_global_settings", True)),
            agent_instructions=getattr(backend, "agent_instructions", ""),
            default_model=backend.default_model,
            default_response_profile=backend.default_response_profile,
            default_reasoning_effort=backend.default_reasoning_effort,
            default_instruction_text=backend.default_instruction_text,
            default_temperature=backend.default_temperature,
            new_conversation_inherits_project_settings=backend.new_conversation_inherits_project_settings,
            auto_generate_titles=backend.auto_generate_titles,
            theme=self.get_theme(),
            restore_open_windows=self.should_restore_open_windows(),
        )

    def get_recent_models(self) -> list[str]:
        raw = self._settings.value("settings/recent_models", "[]", type=str)
        try:
            models = json.loads(raw)
        except json.JSONDecodeError:
            models = []
        if not isinstance(models, list):
            models = []
        normalized = [str(item).strip() for item in models if str(item).strip()]
        backend_models: list[str] = []
        if self._backend_settings is not None:
            getter = getattr(self._backend_settings, "get_available_models", None)
            if callable(getter):
                backend_models = [str(item).strip() for item in getter() if str(item).strip()]
        ordered: list[str] = []
        for model in [self.get_default_model(), *backend_models, *AVAILABLE_MODELS, *normalized]:
            if model and model not in ordered:
                ordered.append(model)
        return ordered

    def refresh_available_models(self) -> list[str]:
        if self._backend_settings is not None:
            refresh = getattr(self._backend_settings, "refresh", None)
            if callable(refresh):
                refresh()
        return self.get_recent_models()

    def remember_model(self, model: str) -> None:
        clean_model = model.strip()
        if not clean_model:
            return
        models = self.get_recent_models()
        if clean_model in models:
            models.remove(clean_model)
        models.insert(0, clean_model)
        self._settings.setValue("settings/recent_models", json.dumps(models[:12]))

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
