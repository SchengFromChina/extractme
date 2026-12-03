"""Workspace introspection tools, visible to every branch."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ..base import ToolContext, ToolOutput, ToolRegistry, ToolSpec


class StatusParams(BaseModel):
    path: str | None = None


async def status_tool(params: StatusParams, ctx: ToolContext) -> ToolOutput:
    return ToolOutput(data=ctx.workspace.status(params.path))


class HistoryParams(BaseModel):
    path: str


async def history_tool(params: HistoryParams, ctx: ToolContext) -> ToolOutput:
    return ToolOutput(data={"path": params.path, "versions": ctx.workspace.history(params.path)})


class DiffParams(BaseModel):
    path: str
    from_version: int = Field(ge=1)
    to_version: int = Field(ge=1)


async def diff_tool(params: DiffParams, ctx: ToolContext) -> ToolOutput:
    return ToolOutput(
        data={
            "path": params.path,
            "diff": ctx.workspace.diff(params.path, params.from_version, params.to_version),
        }
    )


class ClaimsParams(BaseModel):
    pass


async def claims_tool(params: ClaimsParams, ctx: ToolContext) -> ToolOutput:
    leases = [
        {
            "path": row["path"],
            "branch": row["branch"],
            "base_version": row["base_version"],
            "expires_at": row["expires_at"],
        }
        for row in ctx.workspace.registry.leases()
    ]
    resources = [
        {"name": row["name"], "branch": row["branch"], "acquired_at": row["acquired_at"]}
        for row in ctx.workspace.registry.resources()
    ]
    return ToolOutput(data={"leases": leases, "resources": resources})


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="ws_status",
            description="查询工作区文件版本、所有者与租约；不传 path 返回全部。",
            params=StatusParams,
            handler=status_tool,
            read_only=True,
            pack="workspace",
        )
    )
    registry.register(
        ToolSpec(
            name="ws_history",
            description="列出一个文件的全部版本（版本号、分支、意图、时间）。",
            params=HistoryParams,
            handler=history_tool,
            read_only=True,
            pack="workspace",
        )
    )
    registry.register(
        ToolSpec(
            name="ws_diff",
            description="比较文件两个版本，返回 unified diff。",
            params=DiffParams,
            handler=diff_tool,
            read_only=True,
            pack="workspace",
        )
    )
    registry.register(
        ToolSpec(
            name="ws_claims",
            description="列出当前租约与资源占用。",
            params=ClaimsParams,
            handler=claims_tool,
            read_only=True,
            pack="workspace",
        )
    )
