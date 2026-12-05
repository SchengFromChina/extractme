"""Evidence registration and integrity tools (DESIGN.md §7.2–7.3)."""

from __future__ import annotations

import asyncio
from pathlib import Path

from pydantic import BaseModel, Field

from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec


def _require_evidence(ctx: ToolContext):
    if ctx.evidence is None:
        raise ToolError("BAD_ARGS", "当前上下文未启用 EvidenceService（ctx.evidence 为空）")
    return ctx.evidence


class EvidenceAddParams(BaseModel):
    path: str = Field(description="待登记文件的路径（可绝对路径；相对路径按 work/ 解析）")
    kind: str | None = Field(None, description="覆盖自动识别的格式，如 raw/ewf/evtx/registry")
    note: str = Field("", description="证据备注")
    external: bool = Field(
        False,
        description="原位只读引用，不复制镜像；适合 46GB 级 E01 且源盘空间不足的情况",
    )


async def evidence_add(params: EvidenceAddParams, ctx: ToolContext) -> ToolOutput:
    service = _require_evidence(ctx)
    raw = Path(params.path).expanduser()
    if not raw.is_absolute():
        normalized = params.path.replace("\\", "/")
        if normalized.startswith(("evidence/", "work/")):
            raw = (ctx.paths.root / normalized).resolve(strict=False)
        else:
            raw = (ctx.paths.work / raw).resolve(strict=False)
    if not raw.is_file():
        raise ToolError("NOT_FOUND", f"待登记文件不存在: {params.path}")
    record = await asyncio.to_thread(
        service.add,
        raw,
        kind=params.kind,
        note=params.note,
        external=params.external,
    )
    return ToolOutput(data=record.to_dict())


class EvidenceVerifyParams(BaseModel):
    id: str = Field("", description="证据 ID，如 E001")
    evidence_id: str = Field("", description="证据 ID 的别名")
    full: bool = Field(True, description="是否完整重算 SHA-256（false 仅比较大小）")


async def evidence_verify(params: EvidenceVerifyParams, ctx: ToolContext) -> ToolOutput:
    service = _require_evidence(ctx)
    ref = params.evidence_id or params.id
    if not ref:
        raise ToolError("BAD_ARGS", "必须提供证据 id")
    try:
        result = await asyncio.to_thread(service.verify, ref, full=params.full)
    except KeyError as exc:
        raise ToolError("NOT_FOUND", str(exc)) from exc
    return ToolOutput(data=result, warnings=[] if result.get("ok") else [result.get("error", "校验失败")])


class EvidenceListParams(BaseModel):
    pass


async def evidence_list(params: EvidenceListParams, ctx: ToolContext) -> ToolOutput:
    service = _require_evidence(ctx)
    records = [record.to_dict() for record in service.list()]
    return ToolOutput(data={"evidence": records, "count": len(records)})


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="evidence.add",
            description="登记证据文件并计算 SHA-256、识别格式、写入案件清单。默认复制入 evidence/；external=true 时原位只读引用，不复制镜像。",
            params=EvidenceAddParams,
            handler=evidence_add,
            read_only=False,
            pack="forensic",
            timeout_sec=3600,
        )
    )
    registry.register(
        ToolSpec(
            name="evidence.verify",
            description="校验已登记证据的大小与 SHA-256；full=false 时仅比较大小。",
            params=EvidenceVerifyParams,
            handler=evidence_verify,
            read_only=False,
            pack="forensic",
            timeout_sec=3600,
        )
    )
    registry.register(
        ToolSpec(
            name="evidence.list",
            description="列出案件内已登记证据及其哈希、大小、格式与校验时间。",
            params=EvidenceListParams,
            handler=evidence_list,
            read_only=True,
            pack="forensic",
            timeout_sec=60,
        )
    )
