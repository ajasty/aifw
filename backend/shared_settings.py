from __future__ import annotations

import os

from lib.workspace_defaults import DEFAULT_MODEL, REASONING_EFFORT_OPTIONS, RESPONSE_PROFILE_OPTIONS
from backend.auth import get_current_auth_context, get_current_user
from backend.data.repositories.app_settings_repository import AppSettingsRepository
from backend.data.repositories.project_repository import ProjectRepository
from backend.models.project import Project
from backend.services.workspace_access import TOP_PROJECT_NAME, is_top_project_name
from backend.data.repositories.user_repository import UserRepository
from lib.workspace_protocol.contracts import BackendGlobalSettings


class BackendSettingsService:
    def __init__(
        self,
        repository: AppSettingsRepository,
        user_repository: UserRepository,
        project_repository: ProjectRepository | None = None,
    ) -> None:
        self._repository = repository
        self._user_repository = user_repository
        self._project_repository = project_repository

    def get_api_key(self) -> str:
        return _clean_text(self._repository.get("backend/openai_api_key", "")) or ""

    def get_resolved_api_key(self) -> str:
        stored = self.get_api_key()
        if stored:
            return stored
        return os.environ.get("OPENAI_API_KEY", "").strip()

    def set_api_key(self, api_key: str) -> None:
        clean = api_key.strip()
        if clean:
            self._repository.set("backend/openai_api_key", clean)
            return
        self._repository.delete("backend/openai_api_key")

    def get_admin_api_key(self) -> str:
        return _clean_text(self._repository.get("backend/openai_admin_api_key", "")) or ""

    def get_resolved_admin_api_key(self) -> str:
        stored = self.get_admin_api_key()
        if stored:
            return stored
        from_env = os.environ.get("OPENAI_ADMIN_API_KEY", "").strip()
        if from_env:
            return from_env
        return self.get_resolved_api_key()

    def set_admin_api_key(self, api_key: str) -> None:
        clean = api_key.strip()
        if clean:
            self._repository.set("backend/openai_admin_api_key", clean)
            return
        self._repository.delete("backend/openai_admin_api_key")

    def get_user_display_name(self) -> str:
        current_user = get_current_user()
        if current_user is not None and not current_user.disabled:
            return current_user.display_name.strip() or current_user.login_name or "User"
        return _clean_text(self._repository.get("backend/user_display_name", "")) or "User"

    def get_current_user_id(self) -> int | None:
        current_user = get_current_user()
        return current_user.id if current_user is not None and not current_user.disabled else None

    def get_current_login_name(self) -> str:
        current_user = get_current_user()
        if current_user is None or current_user.disabled:
            return ""
        return current_user.login_name

    def get_current_user_role(self) -> str:
        current_user = get_current_user()
        if current_user is None or current_user.disabled:
            return "user"
        return current_user.role

    def current_user_is_admin(self) -> bool:
        return get_current_auth_context().is_admin

    def get_agent_instructions(self) -> str:
        return _clean_text(self._repository.get("backend/agent_instructions", "")) or ""

    def set_agent_instructions(self, agent_instructions: str) -> None:
        text = agent_instructions.strip()
        if text:
            self._repository.set("backend/agent_instructions", text)
            return
        self._repository.delete("backend/agent_instructions")

    def get_default_model(self) -> str:
        top_project = self._top_project()
        value = _clean_text(top_project.default_model if top_project is not None else None)
        if value is None:
            value = _clean_text(self._repository.get("backend/default_model", DEFAULT_MODEL))
        return value or DEFAULT_MODEL

    def set_default_model(self, model: str) -> None:
        clean_model = model.strip() or DEFAULT_MODEL
        self._repository.set("backend/default_model", clean_model)
        self._update_top_project(default_model=clean_model)

    def get_default_response_profile(self) -> str | None:
        top_project = self._top_project()
        if top_project is not None and top_project.default_response_profile is not None:
            return _normalize_option(top_project.default_response_profile, RESPONSE_PROFILE_OPTIONS)
        return _normalize_option(self._repository.get("backend/default_response_profile"), RESPONSE_PROFILE_OPTIONS)

    def set_default_response_profile(self, response_profile: str | None) -> None:
        normalized = _normalize_option(response_profile, RESPONSE_PROFILE_OPTIONS)
        if normalized is None:
            self._repository.delete("backend/default_response_profile")
            self._update_top_project(default_response_profile=None)
            return
        self._repository.set("backend/default_response_profile", normalized)
        self._update_top_project(default_response_profile=normalized)

    def get_default_reasoning_effort(self) -> str | None:
        top_project = self._top_project()
        if top_project is not None and top_project.default_reasoning_effort is not None:
            return _normalize_option(top_project.default_reasoning_effort, REASONING_EFFORT_OPTIONS)
        return _normalize_option(self._repository.get("backend/default_reasoning_effort"), REASONING_EFFORT_OPTIONS)

    def set_default_reasoning_effort(self, reasoning_effort: str | None) -> None:
        normalized = _normalize_option(reasoning_effort, REASONING_EFFORT_OPTIONS)
        if normalized is None:
            self._repository.delete("backend/default_reasoning_effort")
            self._update_top_project(default_reasoning_effort=None)
            return
        self._repository.set("backend/default_reasoning_effort", normalized)
        self._update_top_project(default_reasoning_effort=normalized)

    def get_default_instruction_text(self) -> str:
        top_project = self._top_project()
        if top_project is not None:
            return top_project.instruction_text.strip()
        return _clean_text(self._repository.get("backend/default_instruction_text", "")) or ""

    def set_default_instruction_text(self, instruction_text: str) -> None:
        text = instruction_text.strip()
        if text:
            self._repository.set("backend/default_instruction_text", text)
            self._update_top_project(instruction_text=text)
            return
        self._repository.delete("backend/default_instruction_text")
        self._update_top_project(instruction_text="")

    def get_default_temperature(self) -> float | None:
        top_project = self._top_project()
        if top_project is not None and top_project.default_temperature is not None:
            return top_project.default_temperature
        return _safe_float(self._repository.get("backend/default_temperature"))

    def set_default_temperature(self, temperature: float | None) -> None:
        if temperature is None:
            self._repository.delete("backend/default_temperature")
            self._update_top_project(default_temperature=None)
            return
        clean_temperature = float(temperature)
        self._repository.set("backend/default_temperature", clean_temperature)
        self._update_top_project(default_temperature=clean_temperature)

    def should_new_conversations_inherit_project_settings(self) -> bool:
        top_project = self._top_project()
        if top_project is not None:
            return top_project.inherit_by_default
        return _as_bool(self._repository.get("backend/new_conversation_inherits_project_settings", True), default=True)

    def set_new_conversations_inherit_project_settings(self, enabled: bool) -> None:
        clean_enabled = bool(enabled)
        self._repository.set("backend/new_conversation_inherits_project_settings", clean_enabled)
        self._update_top_project(inherit_by_default=clean_enabled)

    def should_auto_generate_titles(self) -> bool:
        return _as_bool(self._repository.get("backend/auto_generate_titles", True), default=True)

    def set_auto_generate_titles(self, enabled: bool) -> None:
        self._repository.set("backend/auto_generate_titles", bool(enabled))

    def get_global_settings(self) -> BackendGlobalSettings:
        auth_context = get_current_auth_context()
        visible_api_key = self.get_api_key() if auth_context.is_admin else ""
        visible_resolved_api_key = self.get_resolved_api_key() if auth_context.is_admin else ""
        visible_admin_api_key = self.get_admin_api_key() if auth_context.is_admin else ""
        visible_resolved_admin_api_key = self.get_resolved_admin_api_key() if auth_context.is_admin else ""
        return BackendGlobalSettings(
            api_key=visible_api_key,
            resolved_api_key=visible_resolved_api_key,
            admin_api_key=visible_admin_api_key,
            resolved_admin_api_key=visible_resolved_admin_api_key,
            authenticated_user_id=self.get_current_user_id(),
            login_name=self.get_current_login_name(),
            user_display_name=self.get_user_display_name(),
            user_role=self.get_current_user_role(),
            can_manage_global_settings=auth_context.is_admin,
            agent_instructions=self.get_agent_instructions(),
            default_model=self.get_default_model(),
            default_response_profile=self.get_default_response_profile(),
            default_reasoning_effort=self.get_default_reasoning_effort(),
            default_instruction_text=self.get_default_instruction_text(),
            default_temperature=self.get_default_temperature(),
            new_conversation_inherits_project_settings=self.should_new_conversations_inherit_project_settings(),
            auto_generate_titles=self.should_auto_generate_titles(),
        )

    def export_for_json(self) -> dict[str, object]:
        settings = self.get_global_settings()
        return {
            "api_key": settings.api_key,
            "resolved_api_key": settings.resolved_api_key,
            "admin_api_key": settings.admin_api_key,
            "resolved_admin_api_key": settings.resolved_admin_api_key,
            "authenticated_user_id": settings.authenticated_user_id,
            "login_name": settings.login_name,
            "user_display_name": settings.user_display_name,
            "user_role": settings.user_role,
            "can_manage_global_settings": settings.can_manage_global_settings,
            "agent_instructions": settings.agent_instructions,
            "default_model": settings.default_model,
            "default_response_profile": settings.default_response_profile,
            "default_reasoning_effort": settings.default_reasoning_effort,
            "default_instruction_text": settings.default_instruction_text,
            "default_temperature": settings.default_temperature,
            "new_conversation_inherits_project_settings": settings.new_conversation_inherits_project_settings,
            "auto_generate_titles": settings.auto_generate_titles,
        }

    def _top_project(self) -> Project | None:
        if self._project_repository is None:
            return None
        candidates = [
            project
            for project in self._project_repository.list_all(include_archived=True)
            if is_top_project_name(project.name)
        ]
        return min(candidates, key=lambda project: project.id) if candidates else None

    def _update_top_project(self, **overrides: object) -> None:
        project = self._top_project()
        if project is None:
            return
        self._project_repository.update(
            project.id,
            name=TOP_PROJECT_NAME,
            description=project.description,
            default_model=_override(overrides, "default_model", project.default_model),
            default_response_profile=_override(
                overrides,
                "default_response_profile",
                project.default_response_profile,
            ),
            default_reasoning_effort=_override(
                overrides,
                "default_reasoning_effort",
                project.default_reasoning_effort,
            ),
            instruction_text=str(_override(overrides, "instruction_text", project.instruction_text) or ""),
            instruction_mode=project.instruction_mode,
            default_temperature=_override(overrides, "default_temperature", project.default_temperature),
            inherit_by_default=bool(_override(overrides, "inherit_by_default", project.inherit_by_default)),
            archived=False,
        )


def _clean_text(value: object) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _normalize_option(value: object, allowed_values: list[str]) -> str | None:
    normalized = _clean_text(value)
    if normalized is None:
        return None
    lowered = normalized.lower()
    return lowered if lowered in allowed_values else None


def _safe_float(value: object) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _as_bool(value: object, *, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"", "none"}:
        return default
    return normalized not in {"false", "0", "no", "off"}


def _override(overrides: dict[str, object], key: str, default: object) -> object:
    return overrides[key] if key in overrides else default
