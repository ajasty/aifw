from __future__ import annotations

from lib.workspace_transport.headless import ExecutorEvent, ExecutorJSONConnection


def __getattr__(name: str) -> object:
    if name == "JSONServerConnection":
        from lib.workspace_transport.qt import JSONServerConnection

        return JSONServerConnection
    raise AttributeError(name)


__all__ = ["ExecutorEvent", "ExecutorJSONConnection"]
