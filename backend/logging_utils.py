from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from lib.workspace_paths import get_app_paths


LOGGER_NAME = "workspace.backend"
DEFAULT_LOG_FILENAME = "backend.log"
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3


def default_backend_log_path() -> Path:
    return get_app_paths().base_dir / DEFAULT_LOG_FILENAME


def configure_backend_logging(log_path: Path | None = None, *, level: int = logging.INFO) -> Path:
    path = log_path or default_backend_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_workspace_configured", False):
        return path

    logger.setLevel(level)
    logger.propagate = False

    handler = RotatingFileHandler(
        path,
        maxBytes=DEFAULT_MAX_BYTES,
        backupCount=DEFAULT_BACKUP_COUNT,
        encoding="utf-8",
    )
    handler.setLevel(level)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s %(levelname)s %(name)s %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )
    logger.addHandler(handler)
    setattr(logger, "_workspace_configured", True)
    return path


def get_backend_logger(name: str | None = None) -> logging.Logger:
    if not name:
        return logging.getLogger(LOGGER_NAME)
    normalized = name if name.startswith(LOGGER_NAME) else f"{LOGGER_NAME}.{name}"
    return logging.getLogger(normalized)


def log_web_request(
    logger: logging.Logger,
    *,
    method: str,
    url: str,
    target_url: str | None = None,
    detail: str | None = None,
) -> None:
    parts = [f"{method.strip().upper()} {url.strip()}"]
    if target_url:
        parts.append(f"target={target_url.strip()}")
    if detail:
        parts.append(detail.strip())
    logger.info("web_request %s", " | ".join(part for part in parts if part))
