from __future__ import annotations

from dataclasses import dataclass

from backend.auth import normalize_login_name, verify_password
from backend.data.repositories.user_repository import UserRepository
from backend.models.user import User


@dataclass(slots=True, frozen=True)
class AuthenticationResult:
    user: User
    used_sqlite_bypass: bool = False


class AuthService:
    def __init__(
        self,
        user_repository: UserRepository,
        *,
        database_backend: str,
        sqlite_allow_all_logins: bool = False,
    ) -> None:
        self._user_repository = user_repository
        self._database_backend = str(database_backend or "").strip().lower()
        self._sqlite_allow_all_logins = bool(sqlite_allow_all_logins)
        self._no_auth = False

    @property
    def sqlite_allow_all_logins(self) -> bool:
        return self._sqlite_allow_all_logins

    @property
    def no_auth(self) -> bool:
        return self._no_auth

    def set_no_auth(self, enabled: bool) -> None:
        self._no_auth = bool(enabled)

    def issue_guest_user(self) -> User:
        if not self._no_auth:
            raise PermissionError("Guest access is disabled.")
        return self._user_repository.create_guest_user()

    def authenticate(self, *, login_name: str, password: str) -> AuthenticationResult:
        normalized_login = normalize_login_name(login_name)
        if not normalized_login:
            raise ValueError("login_name is required")
        user = self._user_repository.get_by_login_name(normalized_login)
        if user is not None:
            if user.disabled:
                raise PermissionError(f"User '{normalized_login}' is disabled.")
            if self._database_backend == "sqlite" and self._sqlite_allow_all_logins:
                user = self._user_repository.touch_login(user.id)
                return AuthenticationResult(user=user, used_sqlite_bypass=True)
            password_hash = self._user_password_hash(normalized_login)
            if password_hash and verify_password(password, password_hash):
                user = self._user_repository.touch_login(user.id)
                return AuthenticationResult(user=user)
            raise PermissionError("Invalid login or password.")

        if self._database_backend == "sqlite" and self._sqlite_allow_all_logins:
            role = "admin" if self._user_repository.count_non_guest() == 0 else "user"
            created = self._user_repository.ensure_sqlite_auto_user(login_name=normalized_login, role=role)
            created = self._user_repository.touch_login(created.id)
            return AuthenticationResult(user=created, used_sqlite_bypass=True)
        raise PermissionError("Invalid login or password.")

    def _user_password_hash(self, login_name: str) -> str:
        return self._user_repository.get_password_hash(login_name)


__all__ = ["AuthService", "AuthenticationResult"]
