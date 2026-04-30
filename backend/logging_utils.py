from __future__ import annotations

import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path

from lib.workspace_paths import get_app_paths


LOGGER_NAME = "workspace.backend"
DEFAULT_LOG_FILENAME = "backend.log"
DEFAULT_MAX_BYTES = 2 * 1024 * 1024
DEFAULT_BACKUP_COUNT = 3


class FlushingRotatingFileHandler(RotatingFileHandler):
    def emit(self, record: logging.LogRecord) -> None:
        super().emit(record)
        self.flush()


def default_backend_log_path() -> Path:
    return get_app_paths().base_dir / DEFAULT_LOG_FILENAME


def configure_backend_logging(log_path: Path | None = None, *, level: int = logging.INFO) -> Path:
    path = log_path or default_backend_log_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    logger = logging.getLogger(LOGGER_NAME)
    if getattr(logger, "_workspace_configured", False):
        logger.setLevel(level)
        for handler in logger.handlers:
            handler.setLevel(level)
            _flush_handler(handler)
        return path

    logger.setLevel(level)
    logger.propagate = False

    handler = FlushingRotatingFileHandler(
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


def flush_backend_logging(logger: logging.Logger | None = None) -> None:
    target_logger = logger or logging.getLogger(LOGGER_NAME)
    for current in _logger_chain(target_logger):
        for handler in current.handlers:
            _flush_handler(handler)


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
    flush_backend_logging(logger)


def _logger_chain(logger: logging.Logger) -> list[logging.Logger]:
    chain: list[logging.Logger] = []
    current: logging.Logger | None = logger
    while current is not None:
        chain.append(current)
        if not current.propagate:
            break
        current = current.parent
    return chain


def _flush_handler(handler: logging.Handler) -> None:
    try:
        handler.flush()
    except Exception:
        pass
