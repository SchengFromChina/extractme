"""Core file tools: read / write / edit (DESIGN.md §4.4, §6.3)."""

from __future__ import annotations

from pydantic import BaseModel, Field

from ...workspace.errors import StaleWrite
from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec


class ReadParams(BaseModel):
    path: str = Field(description="工作区相对路径，如 notes/findings.md 或 work/notes/findings.md")
    offset: int = Field(0, ge=0, description="起始行（0-based）")
    limit: int = Field(2000, ge=1, le=20000, description="最多返回行数")


async def read_tool(params: ReadParams, ctx: ToolContext) -> ToolOutput:
    result = ctx.workspace.read_text(ctx.branch, params.path)
    lines = result.content.splitlines(keepends=True)
    total = len(lines)
    selected = lines[params.offset : params.offset + params.limit]
    body = "".join(selected)
    header = f"[ws] {result.path} v{result.version} · sha256:{result.sha256[:12]}\n"
    if result.previous_version is not None and result.previous_version < result.version:
        header += (
            f"[ws] 你上次读取的是 v{result.previous_version}；期间变更："
            f"+{result.added} 行 / -{result.removed} 行\n"
        )
    elif result.previous_version is None:
        header += "[ws] 首次读取\n"
    truncated = params.offset + params.limit < total
    if truncated:
        body += f"\n[ws] 已截断：显示 {params.offset + 1}-{params.offset + len(selected)} / 共 {total} 行\n"
    return ToolOutput(
        data={
            "path": result.path,
            "version": result.version,
            "sha256": result.sha256,
            "content": header + body,
            "total_lines": total,
            "truncated": truncated,
        },
        truncated=truncated,
    )


class WriteParams(BaseModel):
    path: str
    content: str
    base_version: int | None = Field(None, description="读取时获得的版本号；新文件为 0")
    intent: str = Field("", description="本次写入意图，写入审计")


async def write_tool(params: WriteParams, ctx: ToolContext) -> ToolOutput:
    result = ctx.workspace.write_text(
        ctx.branch,
        params.path,
        params.content,
        base_version=params.base_version,
        intent=params.intent,
    )
    return ToolOutput(
        data={
            "path": result.path,
            "version": result.version,
            "sha256": result.sha256,
            "noop": result.noop,
            "merged": result.merged,
        },
        warnings=result.warnings,
    )


class EditParams(BaseModel):
    path: str
    old: str = Field(min_length=1, description="要替换的精确文本（含空白）")
    new: str
    base_version: int | None = None
    replace_all: bool = False
    intent: str = ""


async def edit_tool(params: EditParams, ctx: ToolContext) -> ToolOutput:
    current = ctx.workspace.read_text(ctx.branch, params.path)
    if params.base_version is not None and params.base_version != current.version:
        raise StaleWrite(
            f"{current.path} 版本不匹配：base v{params.base_version}，当前 v{current.version}",
            path=current.path,
            current_version=current.version,
            base_version=params.base_version,
        )
    count = current.content.count(params.old)
    if count == 0:
        raise ToolError("BAD_ARGS", "old 文本未找到；请先 read 并复制精确内容")
    if count > 1 and not params.replace_all:
        raise ToolError("BAD_ARGS", f"old 文本出现 {count} 次；设置 replace_all=true 或提供更长上下文")
    updated = current.content.replace(params.old, params.new) if params.replace_all else current.content.replace(
        params.old, params.new, 1
    )
    result = ctx.workspace.write_text(
        ctx.branch,
        params.path,
        updated,
        base_version=current.version,
        intent=params.intent or f"edit {count} occurrence(s)",
    )
    return ToolOutput(
        data={
            "path": result.path,
            "version": result.version,
            "sha256": result.sha256,
            "occurrences": count if params.replace_all else 1,
        },
        warnings=result.warnings,
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="read",
            description="读取工作区文本文件；返回版本号与相对上次读取的变更摘要。",
            params=ReadParams,
            handler=read_tool,
            read_only=True,
            pack="core",
        )
    )
    registry.register(
        ToolSpec(
            name="write",
            description="写入工作区文本文件（新建或覆盖）。覆盖时必须带读取得到的 base_version。",
            params=WriteParams,
            handler=write_tool,
            read_only=False,
            pack="core",
        )
    )
    registry.register(
        ToolSpec(
            name="edit",
            description="按精确文本替换编辑工作区文件，遵循版本 CAS。",
            params=EditParams,
            handler=edit_tool,
            read_only=False,
            pack="core",
        )
    )
