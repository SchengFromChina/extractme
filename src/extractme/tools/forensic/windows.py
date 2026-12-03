"""Windows artifact tools: EVTX, registry and EZ Tools wrappers."""

from __future__ import annotations

import csv
import io
import json
import re
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

from pydantic import Field

try:  # optional dependency
    from Evtx.Evtx import Evtx
except ImportError:  # pragma: no cover
    Evtx = None

try:  # optional dependency
    from regipy.registry import RegistryHive
except ImportError:  # pragma: no cover
    RegistryHive = None  # type: ignore

from ...ids import new_ulid
from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import (
    RefParams,
    jsonable,
    pick_ref,
    resolve_input,
    run_command,
    text_output,
    write_export,
)

EVTX_NS = {"e": "http://schemas.microsoft.com/win/2004/08/events/event"}


class WinEvtxParams(RefParams):
    query: str = Field("", description="在原始 XML 中搜索的子串或正则")
    regex: bool = Field(False, description="true 时 query 按 Python 正则解释")
    limit: int = Field(1000, ge=1, le=200000, description="最多返回事件数")
    include_xml: bool = Field(False, description="每条事件附带截断后的原始 XML")
    max_xml_chars: int = Field(4000, ge=200, le=100000)
    write_json: bool = Field(False, description="将命中事件写入 exports/<branch>/evtx/*.json")


class WinRegistryParams(RefParams):
    key: str = Field("", description="注册表键路径，如 \\ControlSet001\\Services；留空递归整库")
    query: str = Field("", description="按路径/值内容过滤（不区分大小写子串）")
    limit: int = Field(1000, ge=1, le=200000, description="最多返回键数")


class WinEzParams(RefParams):
    limit: int = Field(5000, ge=1, le=500000, description="预览最多行数")
    out_name: str = Field("", description="产物文件名前缀；留空使用工具默认")
    extra_args: list[str] = Field(default_factory=list, description="追加给 EZ Tools 的参数")
    timeout_sec: int = Field(900, ge=1, le=3600)


EZ_SPECS: dict[str, dict[str, Any]] = {
    "win.mft": {
        "config_keys": ("mftexcmd_path", "mft_path"),
        "names": ("MFTECmd.exe", "MFTECmd.dll"),
        "csv_name": "mft.csv",
        "tool": "MFTECmd",
    },
    "win.prefetch": {
        "config_keys": ("pecmd_path", "prefetch_path"),
        "names": ("PECmd.exe", "PECmd.dll"),
        "csv_name": "prefetch.csv",
        "tool": "PECmd",
    },
    "win.shimcache": {
        "config_keys": ("appcompatcacheparser_path", "shimcache_path"),
        "names": ("AppCompatCacheParser.exe", "AppCompatCacheParser.dll"),
        "csv_name": "shimcache.csv",
        "tool": "AppCompatCacheParser",
    },
    "win.amcache": {
        "config_keys": ("amcacheparser_path", "amcache_path"),
        "names": ("AmcacheParser.exe", "AmcacheParser.dll"),
        "csv_name": "amcache.csv",
        "tool": "AmcacheParser",
    },
}


def _text(node: ET.Element | None) -> str | None:
    return None if node is None or node.text is None else node.text


def _attr(node: ET.Element | None, name: str) -> str | None:
    return None if node is None else node.get(name)


def _parse_event_xml(xml: str) -> dict[str, Any]:
    root = ET.fromstring(xml)
    system = root.find("e:System", EVTX_NS)
    event_data = root.find("e:EventData", EVTX_NS)
    data: dict[str, str] = {}
    if event_data is not None:
        unnamed = 0
        for item in event_data.findall("e:Data", EVTX_NS):
            name = item.get("Name")
            if not name:
                name = f"data{unnamed}"
                unnamed += 1
            data[name] = item.text or ""
    user_data = root.find("e:UserData", EVTX_NS)
    if user_data is not None:
        for child in user_data:
            tag = child.tag.rsplit("}", 1)[-1]
            data[tag] = "".join(child.itertext()).strip()
    if system is None:
        return {"event_data": data}
    return {
        "event_id": _text(system.find("e:EventID", EVTX_NS)),
        "provider": _attr(system.find("e:Provider", EVTX_NS), "Name"),
        "level": _text(system.find("e:Level", EVTX_NS)),
        "task": _text(system.find("e:Task", EVTX_NS)),
        "opcode": _text(system.find("e:Opcode", EVTX_NS)),
        "channel": _text(system.find("e:Channel", EVTX_NS)),
        "computer": _text(system.find("e:Computer", EVTX_NS)),
        "user_id": _attr(system.find("e:Security", EVTX_NS), "UserID"),
        "event_data": data,
    }


def _evtx_records(params: WinEvtxParams, path: Path) -> tuple[list[dict[str, Any]], int, bool]:
    matcher = None
    if params.query:
        if params.regex:
            try:
                matcher = re.compile(params.query, re.IGNORECASE | re.MULTILINE)
            except re.error as exc:
                raise ToolError("BAD_ARGS", f"query 正则无效: {exc}") from exc
        else:
            needle = params.query.lower()
    rows: list[dict[str, Any]] = []
    errors = 0
    truncated = False
    with Evtx(str(path)) as log:
        for record in log.records():
            try:
                xml = record.xml()
            except Exception:
                errors += 1
                continue
            if params.query:
                hit = bool(matcher.search(xml)) if matcher is not None else needle in xml.lower()
                if not hit:
                    continue
            try:
                item = _parse_event_xml(xml)
            except ET.ParseError:
                errors += 1
                item = {"raw_xml": xml[: params.max_xml_chars]}
            item["record_id"] = int(record.record_num())
            try:
                item["timestamp"] = record.timestamp().isoformat()
            except (AttributeError, ValueError, OSError):
                item["timestamp"] = None
            if params.include_xml:
                item["xml"] = xml[: params.max_xml_chars]
            rows.append(item)
            if len(rows) > params.limit:
                rows.pop()
                truncated = True
                break
    return rows, errors, truncated


async def win_evtx(params: WinEvtxParams, ctx: ToolContext) -> ToolOutput:
    if Evtx is None:
        raise ToolError("TOOL_MISSING", "安装建议：pip install python-evtx", dependency="python-evtx")
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    rows, errors, truncated = _evtx_records(params, path)
    warnings = [f"跳过 {errors} 条损坏/不可解析记录"] if errors else []
    artifacts: list[dict[str, Any]] = []
    if params.write_json:
        artifact = write_export(
            ctx,
            f"evtx-{path.stem[:60]}.json",
            json.dumps(rows, ensure_ascii=False, indent=2, default=str).encode("utf-8"),
            intent=f"win.evtx {key}",
            subdir="evtx",
        )
        artifacts.append(artifact)
    return ToolOutput(
        data={
            "path": key,
            "records": rows,
            "count": len(rows),
            "query": params.query or None,
        },
        artifacts=artifacts,
        truncated=truncated,
        warnings=warnings,
    )


def _hive_item(item: Any) -> dict[str, Any]:
    if hasattr(item, "to_dict"):
        return jsonable(item.to_dict())
    if isinstance(item, dict):
        return jsonable(item)
    return {"value": jsonable(item)}


async def win_registry(params: WinRegistryParams, ctx: ToolContext) -> ToolOutput:
    if RegistryHive is None:
        raise ToolError("TOOL_MISSING", "安装建议：pip install regipy", dependency="regipy")
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    try:
        hive = RegistryHive(str(path))
    except Exception as exc:
        raise ToolError("BAD_ARGS", f"无法解析注册表 hive: {exc}") from exc
    try:
        if params.key:
            try:
                root_key = hive.get_key(params.key)
            except Exception as exc:
                raise ToolError("NOT_FOUND", f"注册表键不存在: {params.key}") from exc
            iterator = hive.recurse_subkeys(
                nk_record=root_key,
                path_root=params.key,
                as_json=True,
                fetch_values=True,
            )
        else:
            iterator = hive.recurse_subkeys(as_json=True, fetch_values=True)
        rows: list[dict[str, Any]] = []
        truncated = False
        parse_warnings: list[str] = []
        needle = params.query.lower()
        try:
            for item in iterator:
                record = _hive_item(item)
                if needle and needle not in json.dumps(record, ensure_ascii=False, default=str).lower():
                    continue
                rows.append(record)
                if len(rows) > params.limit:
                    rows.pop()
                    truncated = True
                    break
        except Exception as exc:
            if not rows:
                raise ToolError("EXEC_FAILED", f"注册表遍历失败: {exc}") from exc
            parse_warnings.append(f"注册表遍历中断（已返回 {len(rows)} 个键）: {exc}")
    finally:
        hive_name = getattr(hive, "name", None)
        hive_type = getattr(hive, "hive_type", None)
    name = hive_name.decode("utf-8", "replace") if isinstance(hive_name, bytes) else hive_name
    return ToolOutput(
        data={
            "path": key,
            "hive_type": hive_type,
            "hive_name": name,
            "key": params.key or "\\",
            "keys": rows,
            "count": len(rows),
        },
        truncated=truncated,
        warnings=parse_warnings + ([] if rows else ["没有匹配的注册表键"]),
    )


def _ez_command(ctx: ToolContext, spec: dict[str, Any]) -> list[str]:
    configured: list[str] = []
    extra = getattr(ctx.config.forensics, "model_extra", None) or {}
    for config_key in spec["config_keys"]:
        value = getattr(ctx.config.forensics, config_key, "") or extra.get(config_key, "")
        if value:
            configured.append(str(value))
    ez_root = getattr(ctx.config.forensics, "ez_tools_path", "") or extra.get("ez_tools_path", "")
    if ez_root:
        configured.append(str(ez_root))
    for raw in configured:
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return _wrap_dotnet(candidate)
        if candidate.is_dir():
            for name in spec["names"]:
                direct = candidate / name
                if direct.is_file():
                    return _wrap_dotnet(direct)
            for name in spec["names"]:
                try:
                    found = next(candidate.rglob(name))
                except StopIteration:
                    continue
                return _wrap_dotnet(found)
    for name in spec["names"]:
        found = shutil.which(name)
        if found:
            return _wrap_dotnet(Path(found))
    raise ToolError(
        "TOOL_MISSING",
        f"未找到 {spec['tool']}。安装建议：下载 Eric Zimmerman's Tools，并配置 "
        f"config.forensics.{spec['config_keys'][0]} 或 config.forensics.ez_tools_path",
        tool=spec["tool"],
    )


def _wrap_dotnet(path: Path) -> list[str]:
    if path.suffix.lower() != ".dll":
        return [str(path)]
    dotnet = shutil.which("dotnet")
    if not dotnet:
        raise ToolError("TOOL_MISSING", "EZ Tools 的 .dll 版本需要 .NET 运行时（dotnet）", tool=str(path))
    return [dotnet, str(path)]


async def _run_ez(params: WinEzParams, ctx: ToolContext, name: str) -> ToolOutput:
    spec = EZ_SPECS[name]
    command = _ez_command(ctx, spec)
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    outdir = ctx.workspace.tmpdir(ctx.branch) / f"ez-{spec['tool'].lower()}-{new_ulid()}"
    outdir.mkdir(parents=True, exist_ok=True)
    csv_name = params.out_name or spec["csv_name"]
    argv = [*command, "-f", str(path), "--csv", str(outdir), "--csvf", csv_name, *params.extra_args]
    result = await run_command(ctx, argv, timeout_sec=params.timeout_sec)
    if result.timed_out:
        raise ToolError("TIMEOUT", f"{spec['tool']} 超时（{params.timeout_sec}s）")
    files = sorted(item for item in outdir.rglob("*") if item.is_file())
    if not files and result.exit_code != 0:
        raise ToolError(
            "EXEC_FAILED",
            f"{spec['tool']} 失败（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
            exit_code=result.exit_code,
        )
    artifacts: list[dict[str, Any]] = []
    preview: list[dict[str, Any]] = []
    columns: list[str] = []
    for item in files:
        try:
            data = item.read_bytes()
        except OSError:
            continue
        artifact = write_export(
            ctx,
            item.name,
            data,
            intent=f"{name} {key}",
            subdir=name.replace(".", "-"),
        )
        artifacts.append(artifact)
        if not preview and item.suffix.lower() == ".csv":
            try:
                text = data.decode("utf-8-sig", "replace")
                reader = csv.DictReader(io.StringIO(text))
                columns = list(reader.fieldnames or [])
                for index, row in enumerate(reader):
                    if index >= params.limit:
                        break
                    preview.append(dict(row))
            except csv.Error:
                continue
    full_path, _preview, spilled = text_output(ctx, f"ez-{spec['tool'].lower()}", result.combined())
    warnings = []
    if result.exit_code != 0:
        warnings.append(f"{spec['tool']} 退出码 {result.exit_code}")
    if not files:
        warnings.append("工具未生成输出文件")
    return ToolOutput(
        data={
            "path": key,
            "tool": spec["tool"],
            "rows": preview,
            "columns": columns,
            "count": len(preview),
            "output_files": [artifact["path"] for artifact in artifacts],
        },
        artifacts=artifacts,
        truncated=spilled,
        full_output=full_path,
        warnings=warnings,
    )


async def win_mft(params: WinEzParams, ctx: ToolContext) -> ToolOutput:
    return await _run_ez(params, ctx, "win.mft")


async def win_prefetch(params: WinEzParams, ctx: ToolContext) -> ToolOutput:
    return await _run_ez(params, ctx, "win.prefetch")


async def win_shimcache(params: WinEzParams, ctx: ToolContext) -> ToolOutput:
    return await _run_ez(params, ctx, "win.shimcache")


async def win_amcache(params: WinEzParams, ctx: ToolContext) -> ToolOutput:
    return await _run_ez(params, ctx, "win.amcache")


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="win.evtx",
            description="用 python-evtx 解析 EVTX，支持 XML 子串/正则查询、limit 与 JSON 产物。",
            params=WinEvtxParams,
            handler=win_evtx,
            read_only=False,
            pack="forensic",
            timeout_sec=600,
        )
    )
    registry.register(
        ToolSpec(
            name="win.registry",
            description="用 regipy 解析注册表 hive，可按键路径与内容过滤；返回键值和时间戳。",
            params=WinRegistryParams,
            handler=win_registry,
            read_only=True,
            pack="forensic",
            timeout_sec=600,
        )
    )
    for tool_name, spec in EZ_SPECS.items():
        registry.register(
            ToolSpec(
                name=tool_name,
                description=f"调用 EZ Tools {spec['tool']} 解析 Windows 取证产物并导出 CSV。",
                params=WinEzParams,
                handler={
                    "win.mft": win_mft,
                    "win.prefetch": win_prefetch,
                    "win.shimcache": win_shimcache,
                    "win.amcache": win_amcache,
                }[tool_name],
                read_only=False,
                pack="forensic",
                timeout_sec=1800,
            )
        )
