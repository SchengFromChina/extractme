"""Expose remote MCP tools as ExtractMe :class:`ToolSpec` entries."""

from __future__ import annotations

import json
import re
from itertools import count
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, create_model

from ..tools.base import (
    ToolContext,
    ToolError,
    ToolOutput,
    ToolRegistry,
    ToolSpec,
    spill_text,
)
from .acl import ToolAcl
from .client import McpClient, McpError, McpTimeoutError, McpToolResult

_MODEL_SEQ = count(1)
MAX_RESULT_BYTES = 1_000_000
MAX_RESULT_LINES = 20_000
_JSON_PYTHON: dict[str, Any] = {
    "string": str,
    "integer": int,
    "number": float,
    "boolean": bool,
    "array": list,
    "object": dict,
}


class GenericMcpParams(BaseModel):
    """Fallback parameter model that accepts any JSON object."""

    model_config = ConfigDict(extra="allow")


def tool_read_only(tool: dict[str, Any]) -> bool:
    annotations = tool.get("annotations")
    if isinstance(annotations, dict) and "readOnlyHint" in annotations:
        return bool(annotations["readOnlyHint"])
    for key in ("read_only", "readOnly"):
        if key in tool:
            return bool(tool[key])
    return False


def tool_destructive(tool: dict[str, Any], *, read_only: bool | None = None) -> bool:
    annotations = tool.get("annotations")
    if isinstance(annotations, dict) and "destructiveHint" in annotations:
        return bool(annotations["destructiveHint"])
    if read_only is None:
        read_only = tool_read_only(tool)
    # Unknown write tools are treated as destructive so they require confirmation.
    return not read_only


def _field_type(schema: dict[str, Any]) -> Any:
    declared = schema.get("type")
    if isinstance(declared, str):
        return _JSON_PYTHON.get(declared, Any)
    if isinstance(declared, list):
        for item in declared:
            if isinstance(item, str) and item in _JSON_PYTHON and item != "null":
                return _JSON_PYTHON[item]
    return Any


def build_params_model(tool_name: str, input_schema: Any) -> type[BaseModel]:
    """Create a Pydantic model from an MCP JSON Schema (best effort).

    Only top-level primitive object properties become typed fields; unknown or
    invalid field names stay accepted through ``extra="allow"`` so no valid
    remote argument is lost.
    """
    if not isinstance(input_schema, dict) or input_schema.get("type", "object") != "object":
        return GenericMcpParams
    properties = input_schema.get("properties")
    if not isinstance(properties, dict) or not properties:
        return GenericMcpParams
    required = input_schema.get("required")
    required_names = {str(name) for name in required} if isinstance(required, list) else set()
    fields: dict[str, tuple[Any, Any]] = {}
    for name, prop in properties.items():
        if not isinstance(name, str) or not name.isidentifier() or name.startswith("_"):
            continue
        if name in {"model_config", "model_fields"}:
            continue
        prop_schema = prop if isinstance(prop, dict) else {}
        py_type = _field_type(prop_schema)
        description = str(prop_schema.get("description", "")) or None
        if name in required_names:
            fields[name] = (py_type, Field(..., description=description))
        else:
            fields[name] = (py_type, Field(prop_schema.get("default"), description=description))
    if not fields:
        return GenericMcpParams
    safe = re.sub(r"[^0-9A-Za-z_]", "_", tool_name) or "tool"
    model_name = f"McpParams_{safe}_{next(_MODEL_SEQ)}"
    return create_model(  # type: ignore[call-overload]
        model_name,
        __config__=ConfigDict(extra="allow"),
        __module__=__name__,
        **fields,
    )


class McpToolProxy:
    """A registered adapter that forwards tool calls to an MCP client."""

    def __init__(self, client: McpClient, server_name: str, tool: dict[str, Any]):
        tool_name = str(tool.get("name", "")).strip()
        if not tool_name:
            raise ValueError("MCP 工具缺少 name 字段")
        self.client = client
        self.server_name = server_name
        self.tool = tool
        self.read_only = tool_read_only(tool)
        self.destructive = tool_destructive(tool, read_only=self.read_only)
        self.spec_name = f"mcp.{server_name}.{tool_name}"
        params = build_params_model(tool_name, tool.get("inputSchema"))
        description = str(tool.get("description") or f"MCP 工具 {server_name}/{tool_name}")
        self.spec = ToolSpec(
            name=self.spec_name,
            description=description,
            params=params,
            handler=self.invoke,
            read_only=self.read_only,
            destructive=self.destructive,
            pack="mcp",
            timeout_sec=client.timeout_sec,
            requires_confirm=self.destructive,
            confirm_action=self.spec_name,
        )

    @property
    def name(self) -> str:
        return self.spec.name

    @property
    def tool_name(self) -> str:
        return str(self.tool.get("name", self.spec.name))

    @classmethod
    def from_tool(
        cls,
        client: McpClient,
        server_name: str,
        tool: dict[str, Any],
    ) -> McpToolProxy:
        return cls(client, server_name, tool)

    async def invoke(self, params: BaseModel, ctx: ToolContext) -> ToolOutput:
        arguments = params.model_dump(exclude_none=True) if isinstance(params, BaseModel) else dict(params)
        try:
            result = await self.client.call_tool(self.tool_name, arguments)
        except McpTimeoutError as exc:
            raise ToolError("TIMEOUT", str(exc), server=self.server_name, tool=self.tool_name) from exc
        except McpError as exc:
            raise ToolError(
                "EXEC_FAILED",
                str(exc),
                server=self.server_name,
                tool=self.tool_name,
                rpc_code=exc.code,
            ) from exc
        if result.is_error:
            raise ToolError(
                "EXEC_FAILED",
                result.text or f"MCP 工具 {self.tool_name} 返回 isError",
                server=self.server_name,
                tool=self.tool_name,
                content=result.content,
            )
        spilled = self._spill_if_needed(result, ctx)
        return spilled if spilled is not None else result.to_tool_output()

    def _spill_if_needed(self, result: McpToolResult, ctx: ToolContext) -> ToolOutput | None:
        payload = result.text
        if result.structured_content is not None:
            structured_text = json.dumps(result.structured_content, ensure_ascii=False, default=str)
            if len(structured_text.encode("utf-8")) > len(payload.encode("utf-8")):
                payload = structured_text
        size = len(payload.encode("utf-8"))
        lines = payload.count("\n") + 1
        if size <= MAX_RESULT_BYTES and lines <= MAX_RESULT_LINES:
            return None
        safe_tool = re.sub(r"[^0-9A-Za-z_.-]", "_", self.tool_name) or "tool"
        safe_server = re.sub(r"[^0-9A-Za-z_.-]", "_", self.server_name) or "server"
        relative, _ = spill_text(
            ctx,
            f"mcp-{safe_server}-{safe_tool}",
            payload,
            threshold=0,
        )
        return ToolOutput(
            data={
                "spilled_to": relative,
                "bytes": size,
                "lines": lines,
                "preview": payload[:8000],
                "structured_content": result.structured_content
                if size <= MAX_RESULT_BYTES
                else None,
            },
            truncated=True,
            full_output=relative,
            warnings=[f"MCP 结果过大 ({size} bytes / {lines} lines), 已落盘"],
        )

    def describe(self) -> dict[str, Any]:
        return {
            "name": self.spec.name,
            "server": self.server_name,
            "tool": self.tool_name,
            "read_only": self.read_only,
            "destructive": self.destructive,
        }


def acl_allows_proxy(acl: ToolAcl, proxy: McpToolProxy) -> bool:
    """ACL patterns may address either the bare MCP name or ``mcp.<server>.<tool>``."""
    return acl.allows(proxy.tool_name, read_only=proxy.read_only) or acl.allows(
        proxy.name, read_only=proxy.read_only
    )


async def register_mcp_tools(
    registry: ToolRegistry,
    client: McpClient,
    server_name: str,
    *,
    acl: ToolAcl | None = None,
) -> list[McpToolProxy]:
    """List remote tools, filter by ACL, and register ``mcp.<server>.<tool>`` specs."""
    tools = await client.list_tools()
    proxies = [
        McpToolProxy.from_tool(client, server_name, tool)
        for tool in tools
        if isinstance(tool, dict) and str(tool.get("name", "")).strip()
    ]
    if acl is not None:
        proxies = [proxy for proxy in proxies if acl_allows_proxy(acl, proxy)]
    names: set[str] = set()
    duplicates: list[str] = []
    for proxy in proxies:
        if proxy.name in names or registry.get(proxy.name) is not None:
            duplicates.append(proxy.name)
        names.add(proxy.name)
    if duplicates:
        raise ValueError(f"MCP 工具名冲突: {', '.join(sorted(duplicates))}")
    for proxy in proxies:
        registry.register(proxy.spec)
    return proxies
