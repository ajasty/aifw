from __future__ import annotations

from .headless import ExecutorEvent, ExecutorJSONConnection


def __getattr__(name: str) -> object:
    if name == "JSONServerConnection":
        from .qt import JSONServerConnection

        return JSONServerConnection
    raise AttributeError(name)

# Keep Qt-only exports out of __all__ so wildcard imports remain headless.
__all__ = ["ExecutorEvent", "ExecutorJSONConnection"]
