"""Hashing, strings, binwalk-style signature scan and YARA (DESIGN.md §7.1)."""

from __future__ import annotations

import asyncio
import json
import mmap
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import Field

try:  # optional dependency
    import yara
except ImportError:  # pragma: no cover
    yara = None

from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import (
    RefParams,
    hashlib_file,
    jsonable,
    pick_ref,
    resolve_input,
    resolve_work_path,
    write_export,
)

BINWALK_SIGNATURES: list[tuple[bytes, str, str]] = [
    (b"PK\x03\x04", "zip", "ZIP local file header"),
    (b"\x89PNG\r\n\x1a\n", "png", "PNG image"),
    (b"\xff\xd8\xff", "jpg", "JPEG image"),
    (b"GIF87a", "gif", "GIF image"),
    (b"GIF89a", "gif", "GIF image"),
    (b"%PDF-", "pdf", "PDF document"),
    (b"\x1f\x8b\x08", "gzip", "gzip stream"),
    (b"7z\xbc\xaf\x27\x1c", "7z", "7-Zip archive"),
    (b"Rar!\x1a\x07", "rar", "RAR archive"),
    (b"MSCF", "cab", "Microsoft Cabinet"),
    (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1", "ole", "OLE compound file"),
    (b"MZ", "pe", "PE executable"),
    (b"\x7fELF", "elf", "ELF executable"),
    (b"SQLite format 3\x00", "sqlite", "SQLite database"),
    (b"ElfFile\x00", "evtx", "Windows EVTX log"),
    (b"regf", "registry", "Windows registry hive"),
]


class YaraParams(RefParams):
    target: str = Field("", description="扫描目标（与 path/evidence_id 等价，兼容 DESIGN 签名）")
    rules: str = Field("", description="规则 .yar 文件、规则目录或内联规则源码；留空使用 config.forensics.yara_rules_dir")
    timeout_sec: int = Field(60, ge=1, le=3600, description="单次扫描超时")
    limit: int = Field(1000, ge=1, le=100000, description="最多返回命中规则数")
    write_json: bool = Field(False, description="将命中结果写入 exports/<branch>/yara/*.json")


def _default_algorithms() -> list[Literal["sha256", "sha1", "md5"]]:
    return ["sha256"]


class HashParams(RefParams):
    algorithms: list[Literal["sha256", "sha1", "md5"]] = Field(
        default_factory=_default_algorithms,
        description="要计算的哈希算法",
    )


class StringsParams(RefParams):
    min_len: int = Field(6, ge=3, le=4096, description="最小字符串长度")
    limit: int = Field(10000, ge=1, le=1000000, description="最多返回字符串数")
    offset: int = Field(0, ge=0, description="起始字节偏移")


class BinwalkParams(RefParams):
    offset: int = Field(0, ge=0, description="起始字节偏移")
    limit: int = Field(1000, ge=1, le=100000, description="最多返回签名命中数")


def _resolve_rules_source(ctx: ToolContext, rules: str) -> str | dict[str, str]:
    raw = rules.strip() or str(getattr(ctx.config.forensics, "yara_rules_dir", "") or "").strip()
    if not raw:
        raise ToolError("BAD_ARGS", "未提供 rules，且 config.forensics.yara_rules_dir 为空")
    path = Path(raw).expanduser()
    if not path.is_absolute():
        if path.exists():
            pass
        else:
            try:
                candidate = resolve_work_path(ctx, raw)
            except ToolError:
                candidate = None
            if candidate is not None and candidate.exists():
                path = candidate
    if path.exists() and path.is_file():
        return {"rules": str(path)}
    if path.exists() and path.is_dir():
        files = sorted(item for item in path.rglob("*") if item.is_file() and item.suffix.lower() in (".yar", ".yara"))
        if not files:
            raise ToolError("BAD_ARGS", f"规则目录中没有 .yar/.yara 文件: {path}")
        return {f"rules_{index}": str(item) for index, item in enumerate(files)}
    if "rule " in raw or "import " in raw:
        return raw
    raise ToolError("NOT_FOUND", f"YARA 规则不存在: {raw}")


def _match_to_dict(match: Any) -> dict[str, Any]:
    strings: list[dict[str, Any]] = []
    for string_match in getattr(match, "strings", []) or []:
        instances = []
        for instance in getattr(string_match, "instances", []) or []:
            raw = getattr(instance, "matched_data", b"") or b""
            instances.append(
                {
                    "offset": int(getattr(instance, "offset", 0) or 0),
                    "length": int(getattr(instance, "matched_length", len(raw)) or len(raw)),
                    "data": raw[:128].hex(),
                    "xor_key": getattr(instance, "xor_key", None),
                }
            )
        strings.append({"identifier": getattr(string_match, "identifier", ""), "instances": instances})
    return {
        "rule": getattr(match, "rule", ""),
        "namespace": getattr(match, "namespace", ""),
        "tags": list(getattr(match, "tags", []) or []),
        "meta": jsonable(dict(getattr(match, "meta", {}) or {})),
        "strings": strings,
    }


async def yara_scan(params: YaraParams, ctx: ToolContext) -> ToolOutput:
    if yara is None:
        raise ToolError("TOOL_MISSING", "安装建议：pip install yara-python", dependency="yara-python")
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path, params.target))
    source = _resolve_rules_source(ctx, params.rules)
    try:
        compiled = yara.compile(filepaths=source) if isinstance(source, dict) else yara.compile(source=source)
    except Exception as exc:
        raise ToolError("BAD_ARGS", f"YARA 规则编译失败: {exc}") from exc
    try:
        matches = compiled.match(str(path), timeout=params.timeout_sec)
    except yara.TimeoutError as exc:
        raise ToolError("TIMEOUT", f"YARA 扫描超时（{params.timeout_sec}s）") from exc
    except Exception as exc:
        raise ToolError("EXEC_FAILED", f"YARA 扫描失败: {exc}") from exc
    truncated = len(matches) > params.limit
    records = [_match_to_dict(match) for match in matches[: params.limit]]
    artifacts: list[dict[str, Any]] = []
    if params.write_json:
        artifact = write_export(
            ctx,
            f"yara-{path.stem[:60]}.json",
            json.dumps(records, ensure_ascii=False, indent=2).encode("utf-8"),
            intent=f"yara.scan {key}",
            subdir="yara",
        )
        artifacts.append(artifact)
    return ToolOutput(
        data={"path": key, "matches": records, "count": len(records), "total": len(matches)},
        artifacts=artifacts,
        truncated=truncated,
        warnings=([f"命中超过 limit={params.limit}"] if truncated else []),
    )


async def hash_file(params: HashParams, ctx: ToolContext) -> ToolOutput:
    algorithms = list(dict.fromkeys(params.algorithms))
    if not algorithms:
        raise ToolError("BAD_ARGS", "至少提供一种哈希算法")
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    hashes = await asyncio.to_thread(hashlib_file, path, algorithms)
    return ToolOutput(
        data={
            "path": key,
            "size": path.stat().st_size,
            "algorithms": algorithms,
            "hashes": hashes,
        }
    )


def _iter_strings(path: Path, *, min_len: int, offset: int, limit: int) -> tuple[list[dict[str, Any]], bool]:
    ascii_re = re.compile(rb"[\x20-\x7e]{%d,}" % min_len)
    utf16_re = re.compile(rb"(?:[\x20-\x7e]\x00){%d,}" % min_len)
    results: list[dict[str, Any]] = []
    truncated = False
    size = path.stat().st_size
    if size == 0:
        return results, truncated
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as blob:
        for encoding, regex in (("ascii", ascii_re), ("utf-16le", utf16_re)):
            for match in regex.finditer(blob, offset):
                if len(results) >= limit:
                    truncated = True
                    break
                raw = match.group(0)
                position = match.start()
                try:
                    text = raw.decode("utf-16-le") if encoding == "utf-16le" else raw.decode("ascii")
                except UnicodeDecodeError:
                    continue
                # A UTF-16LE run can start on the last printable byte of a
                # preceding ASCII run (the ASCII NUL terminator doubles as the
                # high byte of the first UTF-16 character).  Trim that artifact.
                if encoding == "utf-16le" and position > 0 and 0x20 <= blob[position - 1] <= 0x7E:
                    text = text[1:]
                    position += 2
                    if len(text) < min_len:
                        continue
                results.append({"offset": position, "encoding": encoding, "value": text})
            if truncated:
                break
    results.sort(key=lambda item: (item["offset"], item["encoding"]))
    return results, truncated


async def strings_tool(params: StringsParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    results, truncated = _iter_strings(
        path,
        min_len=params.min_len,
        offset=params.offset,
        limit=params.limit,
    )
    return ToolOutput(
        data={
            "path": key,
            "min_len": params.min_len,
            "strings": results,
            "count": len(results),
        },
        truncated=truncated,
        warnings=([f"字符串超过 limit={params.limit}"] if truncated else []),
    )


def _valid_pe(blob: Any, offset: int) -> bool:
    try:
        e_lfanew = int.from_bytes(blob[offset + 0x3C : offset + 0x40], "little")
        return blob[offset + e_lfanew : offset + e_lfanew + 4] == b"PE\x00\x00"
    except (ValueError, IndexError):
        return False


async def binwalk(params: BinwalkParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    hits: list[dict[str, Any]] = []
    truncated = False
    size = path.stat().st_size
    if size == 0:
        return ToolOutput(data={"path": key, "hits": [], "count": 0})
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as blob:
        for signature, name, description in BINWALK_SIGNATURES:
            position = blob.find(signature, params.offset)
            while position != -1:
                hit = {
                    "offset": position,
                    "signature": name,
                    "description": description,
                }
                if name == "pe":
                    hit["valid_pe"] = _valid_pe(blob, position)
                hits.append(hit)
                if len(hits) > params.limit:
                    hits.pop()
                    truncated = True
                    break
                position = blob.find(signature, position + 1)
            if truncated:
                break
    hits.sort(key=lambda item: item["offset"])
    return ToolOutput(
        data={"path": key, "hits": hits[: params.limit], "count": len(hits[: params.limit])},
        truncated=truncated,
        warnings=([f"签名命中超过 limit={params.limit}"] if truncated else []),
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="yara.scan",
            description="用 yara-python 编译 .yar 文件/目录或内联规则并扫描目标，返回 tags/meta/strings 命中。",
            params=YaraParams,
            handler=yara_scan,
            read_only=False,
            pack="forensic",
            timeout_sec=900,
        )
    )
    registry.register(
        ToolSpec(
            name="hash.file",
            description="流式计算文件 SHA-256/SHA-1/MD5（默认 SHA-256）。",
            params=HashParams,
            handler=hash_file,
            read_only=True,
            pack="forensic",
            timeout_sec=3600,
        )
    )
    registry.register(
        ToolSpec(
            name="strings",
            description="自研 ASCII 与 UTF-16LE 字符串提取，支持最小长度、偏移和数量限制。",
            params=StringsParams,
            handler=strings_tool,
            read_only=True,
            pack="forensic",
            timeout_sec=300,
        )
    )
    registry.register(
        ToolSpec(
            name="binwalk",
            description="自研文件签名扫描：zip/png/jpg/gif/pdf/gzip/7z/RAR/PE/ELF/SQLite/EVTX/registry。",
            params=BinwalkParams,
            handler=binwalk,
            read_only=True,
            pack="forensic",
            timeout_sec=300,
        )
    )
