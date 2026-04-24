from __future__ import annotations

from contextvars import ContextVar, Token
from dataclasses import dataclass
import base64
import hashlib
import hmac
import secrets

from backend.models.user import User


PASSWORD_SCHEME = "scrypt"
_CURRENT_USER: ContextVar[User | None] = ContextVar("workspace_current_user", default=None)


@dataclass(slots=True, frozen=True)
class AuthContext:
    user: User | None

    @property
    def is_authenticated(self) -> bool:
        return self.user is not None and self.user.role != "guest" and not self.user.disabled

    @property
    def is_guest(self) -> bool:
        return self.user is not None and self.user.role == "guest" and not self.user.disabled

    @property
    def is_executor(self) -> bool:
        return self.user is not None and self.user.role == "executor" and not self.user.disabled

    @property
    def is_agent(self) -> bool:
        return self.user is not None and self.user.role == "agent" and not self.user.disabled

    @property
    def is_agent_connector(self) -> bool:
        return self.user is not None and self.user.role == "agent_connector" and not self.user.disabled

    @property
    def is_connector(self) -> bool:
        return self.user is not None and self.user.role == "connector" and not self.user.disabled

    @property
    def is_admin(self) -> bool:
        return self.user is not None and self.user.role == "admin" and not self.user.disabled


def normalize_login_name(value: str) -> str:
    return str(value or "").strip().lower()


def hash_password(password: str) -> str:
    normalized = str(password or "")
    if not normalized:
        raise ValueError("Password must not be empty.")
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        normalized.encode("utf-8"),
        salt=salt,
        n=2**14,
        r=8,
        p=1,
        dklen=64,
    )
    return "$".join(
        [
            PASSWORD_SCHEME,
            "16384",
            "8",
            "1",
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        ]
    )


def verify_password(password: str, encoded_hash: str) -> bool:
    try:
        scheme, n_text, r_text, p_text, salt_text, digest_text = str(encoded_hash or "").split("$", 5)
    except ValueError:
        return False
    if scheme != PASSWORD_SCHEME:
        return False
    try:
        salt = base64.b64decode(salt_text.encode("ascii"))
        expected = base64.b64decode(digest_text.encode("ascii"))
        digest = hashlib.scrypt(
            str(password or "").encode("utf-8"),
            salt=salt,
            n=int(n_text),
            r=int(r_text),
            p=int(p_text),
            dklen=len(expected),
        )
    except Exception:
        return False
    return hmac.compare_digest(digest, expected)


def set_current_user(user: User | None) -> Token[User | None]:
    return _CURRENT_USER.set(user)


def reset_current_user(token: Token[User | None]) -> None:
    _CURRENT_USER.reset(token)


def get_current_user() -> User | None:
    return _CURRENT_USER.get()


def get_current_auth_context() -> AuthContext:
    return AuthContext(user=get_current_user())


__all__ = [
    "AuthContext",
    "PASSWORD_SCHEME",
    "get_current_auth_context",
    "get_current_user",
    "hash_password",
    "normalize_login_name",
    "reset_current_user",
    "set_current_user",
    "verify_password",
]
