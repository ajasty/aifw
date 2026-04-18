"""Shared client wrappers for workspace backend connections."""

from .connection import JSONServerConnection
from .executor_connection import ExecutorEvent, ExecutorJSONConnection

__all__ = ["ExecutorEvent", "ExecutorJSONConnection", "JSONServerConnection"]

