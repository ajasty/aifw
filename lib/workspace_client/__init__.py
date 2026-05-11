"""Shared client wrappers for workspace backend connections."""

from .executor_connection import ExecutorEvent, ExecutorJSONConnection


def __getattr__(name: str) -> object:
    if name == "JSONServerConnection":
        from .connection import JSONServerConnection

        return JSONServerConnection
    raise AttributeError(name)


# Keep Qt-only exports out of __all__ so wildcard imports remain headless.
__all__ = ["ExecutorEvent", "ExecutorJSONConnection"]
