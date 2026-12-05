"""Disk image tools backed by pytsk3 (DESIGN.md §7.1).

``offset`` is always a **sector offset** (512-byte sectors), default 0.
No mount is required: images and filesystems are opened read-only in user
space.
"""

from __future__ import annotations

import csv
import io
import mmap
import re
import struct
from pathlib import Path
from typing import Any

from pydantic import Field

try:  # optional dependency
    import pytsk3
except ImportError:  # pragma: no cover - exercised only without the extra
    pytsk3 = None

try:  # optional EWF container reader (libewf-python)
    import pyewf
except ImportError:  # pragma: no cover - exercised only without the extra
    pyewf = None

from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import RefParams, pick_ref, resolve_input, text_output, write_export

SECTOR_SIZE = 512

FS_TYPES = {
    0x0001: "ntfs",
    0x0002: "fat12",
    0x0004: "fat16",
    0x0008: "fat32",
    0x000A: "exfat",
    0x0010: "ext2",
    0x0020: "ext3",
    0x0040: "swap",
    0x0080: "raw",
    0x0100: "iso9660",
    0x0200: "hfs",
    0x0400: "apfs",
    0x0800: "ext4",
    0x1000: "f2fs",
}
META_TYPES = {
    0: "undef",
    1: "file",
    2: "directory",
    3: "char",
    4: "block",
    5: "symlink",
    6: "socket",
    7: "whiteout",
    8: "virtual",
    9: "virt-dir",
    10: "virtual",
    11: "virtual",
}

CARVE_SIGNATURES: dict[str, tuple[bytes, str]] = {
    "jpg": (b"\xff\xd8\xff", "JPEG image"),
    "png": (b"\x89PNG\r\n\x1a\n", "PNG image"),
    "gif": (b"GIF89a", "GIF image"),
    "gif87": (b"GIF87a", "GIF image"),
    "pdf": (b"%PDF-", "PDF document"),
    "zip": (b"PK\x03\x04", "ZIP archive"),
    "gzip": (b"\x1f\x8b\x08", "gzip stream"),
    "7z": (b"7z\xbc\xaf\x27\x1c", "7-Zip archive"),
    "pe": (b"MZ", "PE executable"),
    "elf": (b"\x7fELF", "ELF executable"),
    "sqlite": (b"SQLite format 3\x00", "SQLite database"),
    "evtx": (b"ElfFile\x00", "Windows EVTX log"),
    "registry": (b"regf", "Windows registry hive"),
}
CARVE_EXT = {
    "jpg": "jpg",
    "png": "png",
    "gif": "gif",
    "gif87": "gif",
    "pdf": "pdf",
    "zip": "zip",
    "gzip": "gz",
    "7z": "7z",
    "pe": "exe",
    "elf": "elf",
    "sqlite": "sqlite",
    "evtx": "evtx",
    "registry": "hive",
}


def _require_pytsk3():
    if pytsk3 is None:
        raise ToolError(
            "TOOL_MISSING",
            "安装建议：pip install pytsk3（需要 SleuthKit 运行库）",
            dependency="pytsk3",
        )
    return pytsk3


def _require_pyewf():
    if pyewf is None:
        raise ToolError(
            "TOOL_MISSING",
            "安装建议：pip install libewf-python（提供 E01/Ex01 读取）",
            dependency="pyewf",
        )
    return pyewf


def _is_ewf(path: Path) -> bool:
    suffix = path.suffix.lower()
    if suffix in {".e01", ".ex01", ".e02", ".e03", ".e04", ".e05"}:
        return True
    try:
        with path.open("rb") as handle:
            return handle.read(8) == b"EVF\x09\x0d\x0a\xff\x00"
    except OSError:
        return False


if pytsk3 is not None:

    class _EwfImgInfo(pytsk3.Img_Info):
        """pytsk3 image backed by a pyewf handle (no raw conversion/copy)."""

        def __init__(self, ewf_handle: Any):
            self._ewf_handle = ewf_handle
            super().__init__(url="", type=pytsk3.TSK_IMG_TYPE_EXTERNAL)

        def read(self, offset: int, size: int) -> bytes:
            return self._ewf_handle.read_buffer_at_offset(size, offset)

        def get_size(self) -> int:
            return int(self._ewf_handle.media_size)

else:  # pragma: no cover - only reached when pytsk3 is missing
    _EwfImgInfo = None  # type: ignore[assignment,misc]


def _open_image(path: Path):
    tsk = _require_pytsk3()
    if _is_ewf(path):
        ewf = _require_pyewf()
        try:
            segments = ewf.glob(str(path)) or [str(path)]
            handle = ewf.handle()
            handle.open(segments)
            if _EwfImgInfo is None:  # pragma: no cover - defensive
                raise ToolError("TOOL_MISSING", "pytsk3 不可用", dependency="pytsk3")
            return _EwfImgInfo(handle)
        except ToolError:
            raise
        except OSError as exc:
            raise ToolError(
                "BAD_ARGS",
                f"无法打开 EWF 镜像: {path.name}: {exc}",
                dependency="pyewf",
            ) from exc
    try:
        return tsk.Img_Info(str(path))
    except OSError as exc:
        raise ToolError("BAD_ARGS", f"无法打开磁盘镜像: {path.name}: {exc}") from exc


def _open_fs(img, offset_sectors: int):
    tsk = _require_pytsk3()
    if offset_sectors < 0:
        raise ToolError("BAD_ARGS", "offset 必须 >= 0（扇区偏移）")
    try:
        return tsk.FS_Info(img, offset=offset_sectors * SECTOR_SIZE)
    except OSError as exc:
        raise ToolError(
            "BAD_ARGS",
            f"无法在扇区偏移 {offset_sectors} 打开文件系统；请先用 disk.partitions 确认偏移",
            offset_sectors=offset_sectors,
        ) from exc


def _fs_type(value: Any) -> str:
    try:
        return FS_TYPES.get(int(value), f"type-{int(value)}")
    except (TypeError, ValueError):
        return str(value)


def _meta_type(value: Any) -> str:
    try:
        return META_TYPES.get(int(value), f"type-{int(value)}")
    except (TypeError, ValueError):
        return str(value)


def _decode(value: Any) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").rstrip("\x00")
    return str(value)


def _time_value(meta: Any, name: str) -> int:
    try:
        value = getattr(meta, name, 0)
    except (AttributeError, OSError):
        return 0
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _entry_deleted(meta: Any) -> bool:
    # pytsk3 exposes the TSK enum, whose numeric values differ across builds
    # (ALLOC is 1 here and 2 in upstream TSK).  Prefer the ALLOC bit and fall
    # back to UNALLOC only when the build does not publish ALLOC.
    flags = getattr(pytsk3, "TSK_FS_META_FLAG_ALLOC", None)
    if flags is not None:
        allocated = int(flags)
        try:
            return not bool(int(getattr(meta, "flags", 0)) & allocated)
        except (TypeError, ValueError):
            return False
    unalloc = int(getattr(pytsk3, "TSK_FS_META_FLAG_UNALLOC", 0x0002))
    try:
        return bool(int(getattr(meta, "flags", 0)) & unalloc)
    except (TypeError, ValueError):
        return False


def _entry_name(entry: Any) -> str:
    try:
        name = entry.info.name.name
    except AttributeError:
        return ""
    return _decode(name)


def _looks_like_image_ref(ctx: ToolContext, value: str) -> bool:
    if not value:
        return False
    normalized = value.replace("\\", "/")
    if re.fullmatch(r"E\d+", normalized.upper()):
        return True
    if normalized.startswith(("evidence/", "work/")):
        return True
    candidate = Path(normalized)
    if candidate.is_absolute():
        return candidate.is_file()
    return (ctx.paths.work / normalized).exists()


def _probe_fs(img, offset_sectors: int) -> str | None:
    try:
        fs = pytsk3.FS_Info(img, offset=offset_sectors * SECTOR_SIZE)
        return _fs_type(fs.info.ftype)
    except (OSError, AttributeError, TypeError):
        return None


class DiskParams(RefParams):
    offset: int = Field(0, ge=0, description="扇区偏移（每扇区 512 字节），默认 0")


class DiskLsParams(DiskParams):
    fs_path: str = Field("/", description="文件系统内目录路径，如 / 或 /Windows/System32")
    deleted: bool = Field(False, description="是否包含已删除条目")
    limit: int = Field(5000, ge=1, le=200000, description="最多返回条目数")


class DiskExtractParams(DiskParams):
    inode: int = Field(..., ge=0, description="文件 inode / MFT 记录号")
    out: str = Field("", description="产物文件名；留空使用文件系统内文件名")
    max_bytes: int = Field(256 * 1024 * 1024, ge=1, description="安全上限，防止误提取超大文件")


class DiskTimelineParams(DiskParams):
    max_entries: int = Field(20000, ge=1, le=1000000, description="最多输出条目数")
    write_csv: bool = Field(False, description="同时写 CSV 产物")


class DiskCarveParams(DiskParams):
    types: list[str] = Field(default_factory=list, description="要雕刻的签名类型；留空表示全部常见类型")
    limit: int = Field(50, ge=1, le=1000, description="最多雕刻文件数")
    max_size: int = Field(8 * 1024 * 1024, ge=64, description="单个雕刻文件最大字节数")


async def disk_partitions(params: RefParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    _require_pytsk3()
    img = _open_image(path)
    partitions: list[dict[str, Any]] = []
    table_found = True
    try:
        volume = pytsk3.Volume_Info(img)
        for part in volume:
            start = int(getattr(part, "start", 0) or 0)
            length = int(getattr(part, "len", 0) or 0)
            flags = int(getattr(part, "flags", 0) or 0)
            partitions.append(
                {
                    "index": int(getattr(part, "addr", len(partitions)) or 0),
                    "start_sector": start,
                    "length_sectors": length,
                    "description": _decode(getattr(part, "desc", b"")),
                    "flags": flags,
                    "allocated": bool(flags & 0x0001),
                    "filesystem": _probe_fs(img, start) if length else None,
                }
            )
    except OSError:
        table_found = False
        fs_name = _probe_fs(img, 0)
        partitions = [
            {
                "index": 0,
                "start_sector": 0,
                "length_sectors": path.stat().st_size // SECTOR_SIZE,
                "description": "no partition table (raw filesystem or unknown layout)",
                "flags": 0,
                "allocated": True,
                "filesystem": fs_name,
            }
        ] if fs_name else []
    warnings = []
    if not table_found:
        warnings.append("未找到 MBR/GPT 分区表；若为裸文件系统请使用 offset=0")
    return ToolOutput(
        data={
            "image": key,
            "partition_table": table_found,
            "sector_size": SECTOR_SIZE,
            "partitions": partitions,
        },
        warnings=warnings,
    )


async def disk_fsstat(params: DiskParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    img = _open_image(path)
    fs = _open_fs(img, params.offset)
    info = fs.info
    fs_id = getattr(info, "fs_id", b"")
    data = {
        "image": key,
        "offset_sectors": params.offset,
        "offset_bytes": params.offset * SECTOR_SIZE,
        "filesystem": _fs_type(getattr(info, "ftype", None)),
        "block_size": int(getattr(info, "block_size", 0) or 0),
        "block_count": int(getattr(info, "block_count", 0) or 0),
        "dev_block_size": int(getattr(info, "dev_bsize", 0) or 0),
        "first_block": int(getattr(info, "first_block", 0) or 0),
        "last_block": int(getattr(info, "last_block", 0) or 0),
        "last_block_act": int(getattr(info, "last_block_act", 0) or 0),
        "root_inode": int(getattr(info, "root_inum", 0) or 0),
        "last_inode": int(getattr(info, "last_inum", 0) or 0),
        "inode_count": int(getattr(info, "inum_count", 0) or 0),
        "flags": int(getattr(info, "flags", 0) or 0),
        "endian": int(getattr(info, "endian", 0) or 0),
        "fs_id": fs_id.hex() if isinstance(fs_id, bytes) else str(fs_id),
    }
    return ToolOutput(data=data)


async def disk_ls(params: DiskLsParams, ctx: ToolContext) -> ToolOutput:
    image_ref = params.evidence_id or params.id
    fs_path = (params.fs_path or "/").replace("\\", "/")
    # Support DESIGN's disk.ls(id, offset, path) call shape while still
    # allowing path to name the image itself (contract-compatible form).
    if image_ref and params.path and not _looks_like_image_ref(ctx, params.path):
        fs_path = params.path
    elif not image_ref:
        image_ref = params.path
    path, key = resolve_input(ctx, pick_ref(image_ref))
    img = _open_image(path)
    fs = _open_fs(img, params.offset)
    try:
        directory = fs.open_dir(path=fs_path)
    except OSError as exc:
        raise ToolError("NOT_FOUND", f"目录不存在或不可读: {fs_path}") from exc
    entries: list[dict[str, Any]] = []
    truncated = False
    for entry in directory:
        if len(entries) >= params.limit:
            truncated = True
            break
        meta = getattr(entry.info, "meta", None)
        if meta is None:
            continue
        deleted = _entry_deleted(meta)
        if deleted and not params.deleted:
            continue
        entries.append(
            {
                "name": _entry_name(entry),
                "inode": int(getattr(meta, "addr", 0) or 0),
                "type": _meta_type(getattr(meta, "type", None)),
                "size": int(getattr(meta, "size", 0) or 0),
                "mode": oct(int(getattr(meta, "mode", 0) or 0)),
                "flags": int(getattr(meta, "flags", 0) or 0),
                "deleted": deleted,
                "uid": int(getattr(meta, "uid", 0) or 0),
                "gid": int(getattr(meta, "gid", 0) or 0),
                "atime": _time_value(meta, "atime"),
                "mtime": _time_value(meta, "mtime"),
                "ctime": _time_value(meta, "ctime"),
                "crtime": _time_value(meta, "crtime"),
            }
        )
    return ToolOutput(
        data={
            "image": key,
            "offset_sectors": params.offset,
            "path": fs_path,
            "entries": entries,
            "count": len(entries),
        },
        truncated=truncated,
    )


async def disk_extract(params: DiskExtractParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    img = _open_image(path)
    fs = _open_fs(img, params.offset)
    try:
        meta_file = fs.open_meta(inode=params.inode)
    except OSError as exc:
        raise ToolError("NOT_FOUND", f"inode 不存在: {params.inode}") from exc
    meta = meta_file.info.meta
    if meta is None:
        raise ToolError("NOT_FOUND", f"inode 无元数据: {params.inode}")
    if _meta_type(getattr(meta, "type", None)) == "directory":
        raise ToolError("BAD_ARGS", f"inode {params.inode} 是目录，不能按文件提取")
    size = int(getattr(meta, "size", 0) or 0)
    if size > params.max_bytes:
        raise ToolError(
            "BAD_ARGS",
            f"文件大小 {size} 超过 max_bytes={params.max_bytes}",
            size=size,
        )
    chunks: list[bytes] = []
    offset = 0
    while offset < size:
        try:
            chunk = meta_file.read_random(offset, min(1024 * 1024, size - offset))
        except OSError as exc:
            raise ToolError("EXEC_FAILED", f"读取 inode {params.inode} 失败: {exc}") from exc
        if not chunk:
            break
        chunks.append(chunk)
        offset += len(chunk)
    data = b"".join(chunks)
    fs_name = _entry_name(meta_file) or f"inode-{params.inode}.bin"
    out_name = params.out.strip() or fs_name
    artifact = write_export(
        ctx,
        out_name,
        data,
        intent=f"disk.extract {key} inode={params.inode}",
        subdir="disk",
    )
    return ToolOutput(
        data={
            "image": key,
            "offset_sectors": params.offset,
            "inode": params.inode,
            "name": fs_name,
            "size": len(data),
            "declared_size": size,
        },
        artifacts=[artifact],
        truncated=len(data) < size,
        warnings=[] if len(data) == size else [f"实际读取 {len(data)} / {size} bytes"],
    )


def _walk_timeline(fs, inode: int, prefix: str, rows: list[dict[str, Any]], max_entries: int, seen: set[int]) -> bool:
    """Depth-first walk; return True when the entry limit was reached."""

    if inode in seen:
        return False
    seen.add(inode)
    try:
        directory = fs.open_dir(inode=inode)
    except OSError:
        return False
    for entry in directory:
        if len(rows) >= max_entries:
            return True
        meta = getattr(entry.info, "meta", None)
        if meta is None:
            continue
        name = _entry_name(entry)
        if name in (".", "..", ""):
            continue
        child = f"{prefix.rstrip('/')}/{name}" if prefix not in ("", "/") else f"/{name}"
        mtype = _meta_type(getattr(meta, "type", None))
        deleted = _entry_deleted(meta)
        rows.append(
            {
                "name": child + (" (deleted)" if deleted else ""),
                "inode": int(getattr(meta, "addr", 0) or 0),
                "mode": int(getattr(meta, "mode", 0) or 0),
                "uid": int(getattr(meta, "uid", 0) or 0),
                "gid": int(getattr(meta, "gid", 0) or 0),
                "size": int(getattr(meta, "size", 0) or 0),
                "atime": _time_value(meta, "atime"),
                "mtime": _time_value(meta, "mtime"),
                "ctime": _time_value(meta, "ctime"),
                "crtime": _time_value(meta, "crtime"),
                "deleted": deleted,
            }
        )
        if mtype == "directory":
            child_inode = int(getattr(meta, "addr", 0) or 0)
            if child_inode and _walk_timeline(fs, child_inode, child, rows, max_entries, seen):
                return True
    return False


async def disk_timeline(params: DiskTimelineParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    img = _open_image(path)
    fs = _open_fs(img, params.offset)
    rows: list[dict[str, Any]] = []
    truncated = _walk_timeline(fs, int(fs.info.root_inum), "/", rows, params.max_entries, set())
    bodyfile_lines = []
    for row in rows:
        name = str(row["name"]).replace("|", "_")
        bodyfile_lines.append(
            "0|{name}|{inode}|{mode}|{uid}|{gid}|{size}|{atime}|{mtime}|{ctime}|{crtime}".format(
                name=name,
                inode=row["inode"],
                mode=row["mode"],
                uid=row["uid"],
                gid=row["gid"],
                size=row["size"],
                atime=row["atime"],
                mtime=row["mtime"],
                ctime=row["ctime"],
                crtime=row["crtime"],
            )
        )
    bodyfile = "\n".join(bodyfile_lines)
    full_path, preview, spilled = text_output(ctx, "disk-timeline", bodyfile, threshold=12000)
    artifacts: list[dict[str, Any]] = []
    if params.write_csv:
        buffer = io.StringIO()
        writer = csv.DictWriter(
            buffer,
            fieldnames=["name", "inode", "mode", "uid", "gid", "size", "atime", "mtime", "ctime", "crtime", "deleted"],
        )
        writer.writeheader()
        writer.writerows(rows)
        stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", path.stem)[:60]
        artifacts.append(
            write_export(
                ctx,
                f"timeline-{stem}.csv",
                buffer.getvalue().encode("utf-8"),
                intent=f"disk.timeline {key} offset={params.offset}",
                subdir="timeline",
            )
        )
    return ToolOutput(
        data={
            "image": key,
            "offset_sectors": params.offset,
            "count": len(rows),
            "bodyfile": preview,
            "format": "bodyfile",
            "csv": artifacts[0]["path"] if artifacts else None,
        },
        artifacts=artifacts,
        truncated=truncated or spilled,
        full_output=full_path,
    )


def _valid_pe(blob: Any, offset: int) -> bool:
    try:
        e_lfanew = struct.unpack_from("<I", blob, offset + 0x3C)[0]
        return blob[offset + e_lfanew : offset + e_lfanew + 4] == b"PE\x00\x00"
    except (struct.error, ValueError):
        return False


def _carve_end(blob: Any, start: int, max_size: int, kind: str) -> int:
    end_limit = min(len(blob), start + max_size)
    if kind == "jpg":
        pos = blob.find(b"\xff\xd9", start + 2, end_limit)
        return pos + 2 if pos != -1 else end_limit
    if kind == "png":
        pos = blob.find(b"IEND\xaeB`\x82", start + 8, end_limit)
        return pos + 8 if pos != -1 else end_limit
    if kind == "pdf":
        pos = blob.find(b"%%EOF", start + 5, end_limit)
        return pos + 5 if pos != -1 else end_limit
    if kind in ("gif", "gif87"):
        pos = blob.find(b"\x3b", start + 6, end_limit)
        return pos + 1 if pos != -1 else end_limit
    return end_limit


async def disk_carve(params: DiskCarveParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    if _is_ewf(path):
        raise ToolError(
            "BAD_ARGS",
            "EWF 是压缩容器，不能直接按字节雕刻；请先用 disk.extract 提取目标文件",
        )
    if params.types:
        requested = [item.lower() for item in params.types]
        unknown = sorted(set(requested) - set(CARVE_SIGNATURES))
        if unknown:
            raise ToolError("BAD_ARGS", f"未知签名类型: {', '.join(unknown)}")
        wanted = list(dict.fromkeys(requested))
    else:
        wanted = list(CARVE_SIGNATURES)
    size = path.stat().st_size
    if size == 0:
        return ToolOutput(data={"image": key, "hits": [], "count": 0})
    hits: list[dict[str, Any]] = []
    artifacts: list[dict[str, Any]] = []
    truncated = False
    found_more = False
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as blob:
        candidates: list[tuple[int, str]] = []
        for kind in wanted:
            signature = CARVE_SIGNATURES[kind][0]
            pos = blob.find(signature)
            while pos != -1:
                candidates.append((pos, kind))
                pos = blob.find(signature, pos + 1)
        candidates.sort()
        source_stem = re.sub(r"[^A-Za-z0-9_.-]+", "_", path.stem)[:60] or "image"
        seen_offsets: set[int] = set()
        for offset, kind in candidates:
            if offset in seen_offsets:
                continue
            seen_offsets.add(offset)
            if len(hits) >= params.limit:
                found_more = True
                break
            end = _carve_end(blob, offset, params.max_size, kind)
            data = bytes(blob[offset:end])
            if len(data) < 8:
                continue
            ext = CARVE_EXT[kind]
            artifact = write_export(
                ctx,
                f"0x{offset:08x}.{ext}",
                data,
                intent=f"disk.carve {key} offset={offset} type={kind}",
                subdir=f"carve/{source_stem}",
            )
            artifacts.append(artifact)
            hits.append(
                {
                    "offset": offset,
                    "type": kind,
                    "description": CARVE_SIGNATURES[kind][1],
                    "size": len(data),
                    "valid_pe": _valid_pe(blob, offset) if kind == "pe" else None,
                    "artifact": artifact["path"],
                }
            )
    if found_more:
        truncated = True
    return ToolOutput(
        data={"image": key, "hits": hits, "count": len(hits)},
        artifacts=artifacts,
        truncated=truncated,
        warnings=[f"达到 carve 数量上限 {params.limit}"] if found_more else [],
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="disk.partitions",
            description="用 pytsk3 解析 MBR/GPT 分区表，返回每分区起始扇区与可识别文件系统。",
            params=RefParams,
            handler=disk_partitions,
            read_only=True,
            pack="forensic",
            timeout_sec=300,
        )
    )
    registry.register(
        ToolSpec(
            name="disk.fsstat",
            description="显示指定扇区偏移处文件系统信息（块大小、inode 范围、标志等）。offset 为扇区偏移。",
            params=DiskParams,
            handler=disk_fsstat,
            read_only=True,
            pack="forensic",
            timeout_sec=300,
        )
    )
    registry.register(
        ToolSpec(
            name="disk.ls",
            description="列出文件系统内目录条目（含已删除标记、时间戳、inode）。offset 为扇区偏移。",
            params=DiskLsParams,
            handler=disk_ls,
            read_only=True,
            pack="forensic",
            timeout_sec=300,
        )
    )
    registry.register(
        ToolSpec(
            name="disk.extract",
            description="按 inode 从文件系统提取文件到 exports/<branch>/disk/ 并返回哈希。",
            params=DiskExtractParams,
            handler=disk_extract,
            read_only=False,
            pack="forensic",
            timeout_sec=600,
        )
    )
    registry.register(
        ToolSpec(
            name="disk.timeline",
            description="递归生成 bodyfile 时间线（mtime/atime/ctime/crtime），可选写 CSV。",
            params=DiskTimelineParams,
            handler=disk_timeline,
            read_only=False,
            destructive=False,
            pack="forensic",
            timeout_sec=900,
        )
    )
    registry.register(
        ToolSpec(
            name="disk.carve",
            description="按文件签名（jpg/png/pdf/zip/PE/ELF/EVTX/registry 等）雕刻嵌入文件到 exports/<branch>/carve/。",
            params=DiskCarveParams,
            handler=disk_carve,
            read_only=False,
            pack="forensic",
            timeout_sec=900,
        )
    )
