"""Workspace exceptions with stable machine-readable codes (DESIGN.md §4.4)."""

from __future__ import annotations

from typing import Any


class WorkspaceError(RuntimeError):
    code = "WORKSPACE"

    def __init__(self, message: str, **detail: Any):
        super().__init__(message)
        self.detail = detail

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": str(self), **self.detail}


class PathViolation(WorkspaceError):
    code = "PERMISSION"


class StaleWrite(WorkspaceError):
    code = "STALE_WRITE"


class BusyError(WorkspaceError):
    code = "BUSY"


class WorkspaceConflict(WorkspaceError):
    code = "CONFLICT"


class NotFound(WorkspaceError):
    code = "NOT_FOUND"


class ImmutableFile(WorkspaceError):
    code = "PERMISSION"
