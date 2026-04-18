from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from workspace_backend_config import default_backend_database_path, default_workspace_base_dir


@dataclass(slots=True)
class AppPaths:
    base_dir: Path
    database_path: Path


def get_app_paths() -> AppPaths:
    base_dir = default_workspace_base_dir()
    base_dir.mkdir(parents=True, exist_ok=True)
    return AppPaths(
        base_dir=base_dir,
        database_path=default_backend_database_path(base_dir=base_dir),
    )

