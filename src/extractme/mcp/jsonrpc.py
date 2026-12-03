"""JSON-RPC 2.0 helpers shared by the MCP client and server.

Batch policy
------------
The server accepts JSON-RPC batches: every request in the array is processed
and an array of responses is returned (notifications produce no element).  An
empty batch is rejected with ``-32600``.  The clients send only single
requests, but their response parsers accept a batch response and pick the
message whose ``id`` matches the pending request.

Exported error codes are the JSON-RPC 2.0 reserved range plus a small
application range used by ExtractMe (``-32001`` .. ``-32099``).
"""

from __future__ import annotations

import json
from typing import Any

JSONRPC_VERSION = "2.0"

# JSON-RPC 2.0 reserved codes.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# ExtractMe application codes (implementation-defined server errors).
SERVER_ERROR = -32000
REQUEST_TIMEOUT = -32001
NOT_STARTED = -32002
PERMISSION_DENIED = -32003
TOOL_MISSING = -32004
CLIENT_CLOSED = -32005

ERROR_NAMES: dict[int, str] = {
    PARSE_ERROR: "PARSE_ERROR",
    INVALID_REQUEST: "INVALID_REQUEST",
    METHOD_NOT_FOUND: "METHOD_NOT_FOUND",
    INVALID_PARAMS: "INVALID_PARAMS",
    INTERNAL_ERROR: "INTERNAL_ERROR",
    SERVER_ERROR: "SERVER_ERROR",
    REQUEST_TIMEOUT: "TIMEOUT",
    NOT_STARTED: "NOT_STARTED",
    PERMISSION_DENIED: "PERMISSION",
    TOOL_MISSING: "TOOL_MISSING",
    CLIENT_CLOSED: "CLIENT_CLOSED",
}


def error_name(code: int) -> str:
    return ERROR_NAMES.get(code, f"ERROR_{code}")


class JsonRpcError(Exception):
    """An error that should be serialised into a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data

    def to_response(self, request_id: Any = None) -> dict[str, Any]:
        return make_error(request_id, self.code, self.message, self.data)

    def to_dict(self) -> dict[str, Any]:
        error: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.data is not None:
            error["data"] = self.data
        return error


def is_valid_id(value: Any) -> bool:
    """JSON-RPC ids are strings, integers or null (never booleans)."""
    return value is None or (isinstance(value, int) and not isinstance(value, bool)) or isinstance(value, str)


def make_request(request_id: Any, method: str, params: Any = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "id": request_id, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


def make_notification(method: str, params: Any = None) -> dict[str, Any]:
    payload: dict[str, Any] = {"jsonrpc": JSONRPC_VERSION, "method": method}
    if params is not None:
        payload["params"] = params
    return payload


def make_response(request_id: Any, result: Any) -> dict[str, Any]:
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "result": result}


def make_error(
    request_id: Any,
    code: int,
    message: str,
    data: Any = None,
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": JSONRPC_VERSION, "id": request_id, "error": error}


def dumps(payload: Any, *, ascii_only: bool = False) -> str:
    """Compact wire encoding; stdio uses ASCII escapes for terminal safety."""
    return json.dumps(payload, ensure_ascii=ascii_only, separators=(",", ":"), default=str)


def loads(text: str | bytes) -> Any:
    if isinstance(text, bytes):
        text = text.decode("utf-8")
    return json.loads(text)


def is_request(payload: Any) -> bool:
    return isinstance(payload, dict) and "method" in payload and "id" in payload


def is_notification(payload: Any) -> bool:
    return isinstance(payload, dict) and "method" in payload and "id" not in payload


def is_response(payload: Any) -> bool:
    return isinstance(payload, dict) and "id" in payload and "method" not in payload
