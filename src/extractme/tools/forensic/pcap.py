"""Packet capture tools using tshark / capinfos (DESIGN.md §7.1)."""

from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

from ...ids import new_ulid
from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import (
    RefParams,
    find_tool,
    pick_ref,
    require_tool,
    resolve_input,
    run_command,
    sibling_tool,
    text_output,
    write_export,
)

TSHARK_HINT = "安装 Wireshark 并将 tshark 加入 PATH，或配置 config.forensics.tshark_path"
CAPINFOS_HINT = "安装 Wireshark（capinfos），或配置 config.forensics.tshark_path 指向同目录的 tshark"


class PcapParams(RefParams):
    pass


class PcapObjectsParams(RefParams):
    proto: Literal["http", "smb", "tftp", "dicom", "imf"] = Field("http", description="导出协议")
    timeout_sec: int = Field(600, ge=1, le=3600)


def _tshark(ctx: ToolContext) -> Path:
    return require_tool(ctx, "tshark_path", ("tshark",), TSHARK_HINT)


def _capinfos(ctx: ToolContext) -> Path | None:
    tshark = find_tool(ctx, "tshark_path", "tshark")
    if tshark is not None:
        sibling = sibling_tool(tshark, "capinfos")
        if sibling is not None:
            return sibling
    return find_tool(ctx, "capinfos_path", "capinfos")


def _parse_capinfos(text: str) -> dict[str, Any]:
    summary: dict[str, Any] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        lowered = value.lower()
        cleaned = value.replace(",", "")
        if cleaned.isdigit():
            summary[key] = int(cleaned)
        elif "." in cleaned:
            try:
                summary[key] = float(cleaned)
            except ValueError:
                summary[key] = value
        elif lowered in ("true", "false"):
            summary[key] = lowered == "true"
        else:
            summary[key] = value
    return summary


async def pcap_summary(params: PcapParams, ctx: ToolContext) -> ToolOutput:
    capinfos = _capinfos(ctx)
    if capinfos is None:
        _tshark(ctx)
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    if capinfos is not None:
        result = await run_command(ctx, [str(capinfos), "-M", str(path)], timeout_sec=300)
        if result.exit_code != 0:
            raise ToolError(
                "EXEC_FAILED",
                f"capinfos 失败（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
                exit_code=result.exit_code,
            )
        return ToolOutput(
            data={
                "path": key,
                "tool": "capinfos",
                "summary": _parse_capinfos(result.stdout),
            },
            warnings=[] if result.stdout.strip() else ["capinfos 未返回内容"],
        )
    tshark = _tshark(ctx)
    result = await run_command(
        ctx,
        [str(tshark), "-r", str(path), "-q", "-z", "io,stat,0"],
        timeout_sec=300,
    )
    if result.exit_code != 0:
        raise ToolError(
            "EXEC_FAILED",
            f"tshark 概要失败（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
            exit_code=result.exit_code,
        )
    full_path, preview, spilled = text_output(ctx, "pcap-summary", result.stdout, threshold=12000)
    return ToolOutput(
        data={"path": key, "tool": "tshark", "io_stat": preview},
        truncated=spilled,
        full_output=full_path,
    )


FLOW_FIELDS = (
    "frame.number",
    "frame.time_epoch",
    "ip.src",
    "ipv6.src",
    "tcp.srcport",
    "udp.srcport",
    "ip.dst",
    "ipv6.dst",
    "tcp.dstport",
    "udp.dstport",
    "_ws.col.Protocol",
    "frame.len",
)


async def pcap_flows(params: PcapParams, ctx: ToolContext) -> ToolOutput:
    tshark = _tshark(ctx)
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    argv = [str(tshark), "-r", str(path), "-n", "-T", "fields", "-E", "separator=\t", "-E", "quote=d"]
    for field in FLOW_FIELDS:
        argv.extend(["-e", field])
    result = await run_command(ctx, argv, timeout_sec=600)
    if result.exit_code != 0:
        raise ToolError(
            "EXEC_FAILED",
            f"tshark 流提取失败（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
            exit_code=result.exit_code,
        )
    flows: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    packet_count = 0
    for row in csv.reader(io.StringIO(result.stdout), delimiter="\t"):
        if len(row) < len(FLOW_FIELDS):
            row += [""] * (len(FLOW_FIELDS) - len(row))
        packet_count += 1
        src = row[2] or row[3]
        dst = row[6] or row[7]
        sport = row[4] or row[5]
        dport = row[8] or row[9]
        proto = row[10] or "unknown"
        try:
            frame_len = int(row[11] or 0)
        except ValueError:
            frame_len = 0
        try:
            timestamp = float(row[1] or 0)
        except ValueError:
            timestamp = 0.0
        flow_key = (src, sport, dst, dport, proto)
        flow = flows.setdefault(
            flow_key,
            {
                "src": src,
                "src_port": sport,
                "dst": dst,
                "dst_port": dport,
                "protocol": proto,
                "packets": 0,
                "bytes": 0,
                "first_seen": timestamp,
                "last_seen": timestamp,
            },
        )
        flow["packets"] += 1
        flow["bytes"] += frame_len
        if timestamp:
            flow["first_seen"] = min(flow["first_seen"] or timestamp, timestamp)
            flow["last_seen"] = max(flow["last_seen"] or timestamp, timestamp)
    ordered = sorted(flows.values(), key=lambda item: int(item["bytes"]), reverse=True)
    limit = 2000
    truncated = len(ordered) > limit
    return ToolOutput(
        data={
            "path": key,
            "packets": packet_count,
            "flows": ordered[:limit],
            "count": min(len(ordered), limit),
            "total_flows": len(ordered),
        },
        truncated=truncated,
        warnings=([f"流数量超过 {limit}，按字节数截断"] if truncated else []),
    )


async def pcap_objects(params: PcapObjectsParams, ctx: ToolContext) -> ToolOutput:
    tshark = _tshark(ctx)
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    outdir = ctx.workspace.tmpdir(ctx.branch) / f"pcap-objects-{new_ulid()}"
    outdir.mkdir(parents=True, exist_ok=True)
    argv = [str(tshark), "-r", str(path), "-q", "--export-objects", f"{params.proto},{outdir}"]
    result = await run_command(ctx, argv, timeout_sec=params.timeout_sec)
    files = sorted(item for item in outdir.rglob("*") if item.is_file())
    if result.timed_out:
        raise ToolError("TIMEOUT", f"tshark 导出对象超时（{params.timeout_sec}s）")
    if not files and result.exit_code != 0:
        raise ToolError(
            "EXEC_FAILED",
            f"tshark 导出对象失败（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
            exit_code=result.exit_code,
        )
    objects: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    for item in files:
        try:
            data = item.read_bytes()
        except OSError:
            continue
        relative = item.relative_to(outdir).as_posix()
        artifact = write_export(
            ctx,
            relative,
            data,
            intent=f"pcap.objects {key} proto={params.proto}",
            subdir="pcap-objects",
        )
        artifacts.append(artifact)
        objects.append({"name": relative, "size": len(data), "sha256": artifact["sha256"], "path": artifact["path"]})
    return ToolOutput(
        data={
            "path": key,
            "proto": params.proto,
            "objects": objects,
            "count": len(objects),
        },
        artifacts=artifacts,
        warnings=[] if objects else [f"未导出任何 {params.proto} 对象"],
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="pcap.summary",
            description="用 capinfos（缺失时退回 tshark -z io,stat）生成 PCAP 概要。",
            params=PcapParams,
            handler=pcap_summary,
            read_only=True,
            pack="forensic",
            timeout_sec=600,
        )
    )
    registry.register(
        ToolSpec(
            name="pcap.flows",
            description="用 tshark 提取网络五元组并聚合会话（包数/字节数/首末时间）。",
            params=PcapParams,
            handler=pcap_flows,
            read_only=True,
            pack="forensic",
            timeout_sec=900,
        )
    )
    registry.register(
        ToolSpec(
            name="pcap.objects",
            description="用 tshark --export-objects 导出 HTTP/SMB 等对象到 exports/<branch>/pcap-objects/。",
            params=PcapObjectsParams,
            handler=pcap_objects,
            read_only=False,
            pack="forensic",
            timeout_sec=1800,
        )
    )
