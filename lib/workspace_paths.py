from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path

from lib.workspace_defaults import APP_NAME, DB_FILENAME, ORGANIZATION_NAME


@dataclass(slots=True)
class AppPaths:
    base_dir: Path
    database_path: Path


def default_workspace_base_dir() -> Path:
    xdg_data_home = os.environ.get("XDG_DATA_HOME", "").strip()
    if xdg_data_home:
        return Path(xdg_data_home).expanduser() / ORGANIZATION_NAME / APP_NAME
    return Path.home() / ".local" / "share" / ORGANIZATION_NAME / APP_NAME


def default_backend_database_path(*, base_dir: Path | None = None) -> Path:
    root = base_dir or default_workspace_base_dir()
    return root / DB_FILENAME


def get_app_paths() -> AppPaths:
    base_dir = default_workspace_base_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    return AppPaths(
        base_dir=base_dir,
        database_path=default_backend_database_path(base_dir=base_dir),
    )
