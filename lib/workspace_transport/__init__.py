from __future__ import annotations

from .headless import ExecutorEvent, ExecutorJSONConnection


def __getattr__(name: str) -> object:
    if name == "JSONServerConnection":
        from .qt import JSONServerConnection

        return JSONServerConnection
    raise AttributeError(name)

__all__ = ["ExecutorEvent", "ExecutorJSONConnection", "JSONServerConnection"]
