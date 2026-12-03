"""Static reverse engineering tools: pefile fallback plus Ghidra/rizin hooks."""

from __future__ import annotations

import json
import math
import mmap
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import Field

try:  # optional dependency
    import pefile
except ImportError:  # pragma: no cover
    pefile = None

from ...ids import new_ulid
from ..base import ToolContext, ToolError, ToolOutput, ToolRegistry, ToolSpec
from .common import (
    RefParams,
    find_tool,
    pick_ref,
    resolve_input,
    run_command,
    text_output,
)

MACHINES = {
    0x014C: "x86",
    0x8664: "x86-64",
    0x01C0: "arm",
    0xAA64: "arm64",
    0x0200: "ia64",
}
SUBSYSTEMS = {
    1: "native",
    2: "windows-gui",
    3: "windows-console",
    9: "windows-ce",
    10: "efi-application",
    11: "efi-boot-service",
    12: "efi-runtime",
}
PACKER_SECTIONS = {
    "upx0": "UPX",
    "upx1": "UPX",
    "upx2": "UPX",
    ".aspack": "ASPack",
    ".adata": "ASPack",
    ".themida": "Themida",
    ".winlice": "Themida",
    ".vmp0": "VMProtect",
    ".vmp1": "VMProtect",
    ".vmp2": "VMProtect",
    ".enigma1": "Enigma",
    ".enigma2": "Enigma",
    ".petite": "Petite",
    ".mpress1": "MPRESS",
    ".mpress2": "MPRESS",
}
PACKER_MARKERS: dict[bytes, str] = {
    b"UPX!": "UPX",
    b"MPRESS": "MPRESS",
    b"Themida": "Themida",
    b"VMProtect": "VMProtect",
    b"ASPack": "ASPack",
    b"Enigma protector": "Enigma",
    b"PECompact": "PECompact",
    b"Nullsoft.NSIS": "NSIS installer",
}
GHIDRA_SCRIPT = r"""
import ghidra.app.script.GhidraScript;
import ghidra.app.decompiler.*;
import ghidra.program.model.address.Address;
import ghidra.program.model.data.Data;
import ghidra.program.model.listing.*;
import ghidra.program.model.symbol.Reference;
import java.io.*;

public class ExtractMeForensic extends GhidraScript {
    private Function findFunction(String target) {
        for (Function f : currentProgram.getFunctionManager().getFunctions(true)) {
            if (f.getName().equals(target) || f.getEntryPoint().toString().equalsIgnoreCase(target)) {
                return f;
            }
        }
        return null;
    }

    @Override
    public void run() throws Exception {
        String mode = System.getenv("EXTRACTME_GHIDRA_MODE");
        String target = System.getenv("EXTRACTME_GHIDRA_TARGET");
        String outPath = System.getenv("EXTRACTME_GHIDRA_OUT");
        PrintWriter out = new PrintWriter(new FileWriter(outPath));
        try {
            if ("analyze".equals(mode)) {
                for (Function f : currentProgram.getFunctionManager().getFunctions(true)) {
                    out.println(f.getEntryPoint() + "\t" + f.getName() + "\t" + f.getBody().getNumAddresses());
                }
            } else if ("decompile".equals(mode)) {
                Function f = findFunction(target);
                if (f == null) {
                    out.println("NOT_FOUND");
                } else {
                    DecompInterface di = new DecompInterface();
                    di.openProgram(currentProgram);
                    DecompileResults res = di.decompileFunction(f, 60, monitor);
                    if (res.decompileCompleted()) {
                        out.println(res.getDecompiledFunction().getC());
                    } else {
                        out.println("DECOMPILE_FAILED: " + res.getErrorMessage());
                    }
                }
            } else if ("xrefs".equals(mode)) {
                Address addr = currentProgram.getAddressFactory().getAddress(target);
                if (addr == null) {
                    out.println("BAD_ADDRESS");
                } else {
                    for (Reference ref : currentProgram.getReferenceManager().getReferencesTo(addr)) {
                        out.println(ref.getFromAddress() + "\t" + ref.getReferenceType());
                    }
                }
            } else if ("strings".equals(mode)) {
                DataIterator it = currentProgram.getListing().getDefinedData(true);
                while (it.hasNext()) {
                    Data d = it.next();
                    Object value = d.getValue();
                    if (value instanceof String) {
                        String s = (String) value;
                        out.println(d.getAddress() + "\t" + s.replace("\t", " "));
                    }
                }
            } else {
                out.println("BAD_MODE");
            }
        } finally {
            out.close();
        }
    }
}
"""


class RevParams(RefParams):
    limit: int = Field(10000, ge=1, le=1000000, description="rev.analyze 最多返回函数数")
    timeout_sec: int = Field(600, ge=1, le=3600)


class RevDecompileParams(RefParams):
    function: str = Field("", description="函数名或地址")
    timeout_sec: int = Field(600, ge=1, le=3600)


class RevXrefsParams(RefParams):
    address: str = Field(..., description="目标地址，如 0x401000 或函数入口")
    timeout_sec: int = Field(600, ge=1, le=3600)


class RevStringsParams(RefParams):
    min_len: int = Field(4, ge=3, le=4096)
    limit: int = Field(5000, ge=1, le=200000)
    timeout_sec: int = Field(600, ge=1, le=3600)


def _require_pefile():
    if pefile is None:
        raise ToolError("TOOL_MISSING", "安装建议：pip install pefile", dependency="pefile")
    return pefile


def _entropy(data: bytes) -> float:
    if not data:
        return 0.0
    counts = [0] * 256
    for byte in data:
        counts[byte] += 1
    length = len(data)
    return round(-sum((count / length) * math.log2(count / length) for count in counts if count), 4)


def _load_pe(path: Path):
    module = _require_pefile()
    try:
        return module.PE(str(path), fast_load=False)
    except Exception as exc:
        raise ToolError("BAD_ARGS", f"不是可解析的 PE 文件: {exc}") from exc


def _section_records(pe: Any) -> list[dict[str, Any]]:
    records = []
    for section in getattr(pe, "sections", []) or []:
        name = section.Name.rstrip(b"\x00").decode("utf-8", "replace")
        try:
            entropy = round(float(section.get_entropy()), 4)
        except (AttributeError, ValueError, TypeError):
            entropy = None
        records.append(
            {
                "name": name,
                "virtual_address": hex(int(section.VirtualAddress)),
                "virtual_size": int(section.Misc_VirtualSize),
                "raw_offset": int(section.PointerToRawData),
                "raw_size": int(section.SizeOfRawData),
                "characteristics": hex(int(section.Characteristics)),
                "entropy": entropy,
            }
        )
    return records


def _import_records(pe: Any) -> list[dict[str, Any]]:
    records = []
    for entry in getattr(pe, "DIRECTORY_ENTRY_IMPORT", []) or []:
        functions = []
        for imported in getattr(entry, "imports", [])[:2000]:
            name = imported.name.decode("utf-8", "replace") if imported.name else f"ordinal_{imported.ordinal}"
            functions.append(name)
        dll = entry.dll.decode("utf-8", "replace") if entry.dll else ""
        records.append({"dll": dll, "functions": functions, "count": len(functions)})
    return records


def _export_records(pe: Any) -> list[dict[str, Any]]:
    directory = getattr(pe, "DIRECTORY_ENTRY_EXPORT", None)
    if directory is None:
        return []
    records = []
    for symbol in getattr(directory, "symbols", [])[:5000]:
        name = symbol.name.decode("utf-8", "replace") if symbol.name else ""
        records.append(
            {
                "name": name,
                "ordinal": int(getattr(symbol, "ordinal", 0) or 0),
                "address": hex(int(getattr(symbol, "address", 0) or 0)),
            }
        )
    return records


def _pe_summary(pe: Any, path: Path) -> dict[str, Any]:
    header = pe.FILE_HEADER
    optional = pe.OPTIONAL_HEADER
    timestamp = int(getattr(header, "TimeDateStamp", 0) or 0)
    compiled = None
    if timestamp:
        try:
            compiled = datetime.fromtimestamp(timestamp, UTC).isoformat()
        except (OSError, ValueError, OverflowError):
            compiled = None
    data_dirs = getattr(optional, "DATA_DIRECTORY", []) or []
    dotnet = bool(len(data_dirs) > 14 and int(getattr(data_dirs[14], "VirtualAddress", 0) or 0))
    overlay_offset = None
    overlay_size = 0
    try:
        overlay_offset = pe.get_overlay_data_start_offset()
        if overlay_offset is not None:
            overlay_size = max(0, path.stat().st_size - int(overlay_offset))
    except (AttributeError, OSError, ValueError):
        pass
    section_entropies = [item["entropy"] for item in _section_records(pe) if item["entropy"] is not None]
    return {
        "machine": MACHINES.get(int(getattr(header, "Machine", 0) or 0), hex(int(getattr(header, "Machine", 0) or 0))),
        "characteristics": hex(int(getattr(header, "Characteristics", 0) or 0)),
        "timestamp": timestamp,
        "compiled_at": compiled,
        "image_base": hex(int(getattr(optional, "ImageBase", 0) or 0)),
        "entry_point": hex(int(getattr(optional, "AddressOfEntryPoint", 0) or 0)),
        "subsystem": SUBSYSTEMS.get(int(getattr(optional, "Subsystem", 0) or 0), "unknown"),
        "dll": bool(int(getattr(header, "Characteristics", 0) or 0) & 0x2000),
        "dotnet": dotnet,
        "sections": _section_records(pe),
        "imports": _import_records(pe),
        "exports": _export_records(pe),
        "imphash": pe.get_imphash() if hasattr(pe, "get_imphash") else None,
        "overlay_offset": overlay_offset,
        "overlay_size": overlay_size,
        "section_entropy_max": max(section_entropies) if section_entropies else None,
        "file_entropy": _entropy(path.read_bytes()[: 64 * 1024 * 1024]),
    }


def _compiler(summary: dict[str, Any], blob: bytes) -> str:
    dlls = " ".join(item["dll"].lower() for item in summary.get("imports", []))
    if summary.get("dotnet") or "mscoree.dll" in dlls:
        return ".NET / CLR"
    if "vcruntime" in dlls or "msvcp" in dlls or "ucrtbase" in dlls:
        return "Microsoft Visual C++"
    if "msvcrt.dll" in dlls:
        return "Microsoft Visual C/C++ (legacy)"
    if b"Go build ID" in blob or b"go1." in blob:
        return "Go"
    if b"rustc" in blob or b"RUST_BACKTRACE" in blob:
        return "Rust"
    if b"MinGW" in blob or b"GCC: (" in blob:
        return "MinGW/GCC"
    return "unknown"


def _packer_heuristics(pe: Any, path: Path, summary: dict[str, Any]) -> dict[str, Any]:
    packers: list[str] = []
    indicators: list[str] = []
    for section in summary.get("sections", []):
        name = section["name"].lower()
        for marker, packer in PACKER_SECTIONS.items():
            if name.startswith(marker) and packer not in packers:
                packers.append(packer)
        entropy = section.get("entropy")
        if entropy is not None and entropy > 7.2 and section["raw_size"]:
            indicators.append(f"high entropy section {section['name']} ({entropy})")
        try:
            characteristics = int(section["characteristics"], 16)
        except (TypeError, ValueError):
            characteristics = 0
        if characteristics & 0x20000000 and characteristics & 0x80000000:
            indicators.append(f"writable+executable section {section['name']}")
    if not summary.get("imports"):
        indicators.append("no import directory")
    elif sum(item["count"] for item in summary["imports"]) < 10:
        indicators.append("very few imports")
    try:
        blob = path.read_bytes()[: 64 * 1024 * 1024]
    except OSError:
        blob = b""
    for magic, packer_name in PACKER_MARKERS.items():
        if magic in blob and packer_name not in packers:
            packers.append(packer_name)
    if summary.get("overlay_size", 0) > 1024 * 1024:
        indicators.append(f"large overlay ({summary['overlay_size']} bytes)")
    return {
        "packers": packers,
        "compiler": _compiler(summary, blob),
        "indicators": indicators,
        "likely_packed": bool(packers) or any("high entropy" in item for item in indicators),
    }


def _rizin(ctx: ToolContext) -> Path | None:
    return find_tool(ctx, "rizin_path", "rizin")


def _ghidra_headless(ctx: ToolContext) -> Path | None:
    raw = str(getattr(ctx.config.forensics, "ghidra_path", "") or "").strip()
    if not raw:
        extra = getattr(ctx.config.forensics, "model_extra", None) or {}
        raw = str(extra.get("ghidra_path", "") or "").strip()
    if raw:
        candidate = Path(raw).expanduser()
        if candidate.is_file():
            return candidate
        if candidate.is_dir():
            for name in ("analyzeHeadless.bat", "analyzeHeadless", "analyzeHeadless.exe"):
                direct = candidate / "support" / name
                if direct.is_file():
                    return direct
                direct = candidate / name
                if direct.is_file():
                    return direct
            for name in ("analyzeHeadless.bat", "analyzeHeadless", "analyzeHeadless.exe"):
                try:
                    return next(candidate.rglob(name))
                except StopIteration:
                    continue
    for alias in ("analyzeHeadless.bat", "analyzeHeadless", "analyzeHeadless.exe"):
        found = shutil.which(alias)
        if found:
            return Path(found)
    return None


def _headless_argv(path: Path, *args: str) -> list[str]:
    if sys.platform == "win32" and path.suffix.lower() in (".bat", ".cmd"):
        return ["cmd.exe", "/c", str(path), *args]
    return [str(path), *args]


async def _ghidra_run(
    ctx: ToolContext,
    path: Path,
    mode: str,
    target: str,
    timeout_sec: int,
) -> tuple[str, list[str]]:
    headless = _ghidra_headless(ctx)
    if headless is None:
        raise ToolError("TOOL_MISSING", "未找到 analyzeHeadless。安装建议：安装 Ghidra 并配置 config.forensics.ghidra_path")
    base = ctx.workspace.tmpdir(ctx.branch) / f"ghidra-{new_ulid()}"
    script_dir = base / "scripts"
    project_dir = base / "project"
    out_path = base / "output.txt"
    script_dir.mkdir(parents=True, exist_ok=True)
    project_dir.mkdir(parents=True, exist_ok=True)
    (script_dir / "ExtractMeForensic.java").write_text(GHIDRA_SCRIPT, encoding="utf-8")
    argv = _headless_argv(
        headless,
        str(project_dir),
        "ExtractMeProject",
        "-import",
        str(path),
        "-scriptPath",
        str(script_dir),
        "-postScript",
        "ExtractMeForensic.java",
        "-deleteProject",
    )
    result = await run_command(
        ctx,
        argv,
        timeout_sec=timeout_sec,
        env_extra={
            "EXTRACTME_GHIDRA_MODE": mode,
            "EXTRACTME_GHIDRA_TARGET": target,
            "EXTRACTME_GHIDRA_OUT": str(out_path),
        },
    )
    if result.timed_out:
        raise ToolError("TIMEOUT", f"Ghidra headless 超时（{timeout_sec}s）")
    if not out_path.exists():
        raise ToolError(
            "EXEC_FAILED",
            f"Ghidra 未生成输出（exit={result.exit_code}）: {result.stderr.strip()[:1000]}",
            exit_code=result.exit_code,
        )
    return out_path.read_text(encoding="utf-8", errors="replace"), argv


def _parse_functions(text: str) -> list[dict[str, Any]]:
    rows = []
    for line in text.splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        rows.append(
            {
                "address": parts[0],
                "name": parts[1],
                "size": int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else None,
            }
        )
    return rows


async def rev_analyze(params: RevParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    ghidra = _ghidra_headless(ctx)
    rizin = _rizin(ctx)
    if ghidra is not None:
        text, argv = await _ghidra_run(ctx, path, "analyze", "", params.timeout_sec)
        functions = _parse_functions(text)
        truncated = len(functions) > params.limit
        functions = functions[: params.limit]
        return ToolOutput(
            data={
                "path": key,
                "tool": "ghidra",
                "functions": functions,
                "count": len(functions),
                "argv": argv,
            },
            truncated=truncated,
        )
    if rizin is not None:
        result = await run_command(
            ctx,
            [str(rizin), "-q", "-e", "scr.color=0", "-c", "aaa", "-c", "aflj", "-c", "q", str(path)],
            timeout_sec=params.timeout_sec,
        )
        if result.exit_code != 0:
            raise ToolError("EXEC_FAILED", f"rizin 分析失败: {result.stderr.strip()[:1000]}")
        payload = _extract_json(result.stdout)
        functions = []
        if isinstance(payload, list):
            for item in payload:
                if isinstance(item, dict):
                    functions.append(
                        {
                            "name": item.get("name"),
                            "address": item.get("offset"),
                            "size": item.get("size"),
                            "type": item.get("type"),
                        }
                    )
        truncated = len(functions) > params.limit
        functions = functions[: params.limit]
        return ToolOutput(
            data={"path": key, "tool": "rizin", "functions": functions, "count": len(functions)},
            truncated=truncated,
            warnings=[] if functions else ["rizin 未返回函数"],
        )
    _require_pefile()
    pe = _load_pe(path)
    summary = _pe_summary(pe, path)
    return ToolOutput(
        data={
            "path": key,
            "tool": "pefile",
            "format": "PE",
            "functions": [],
            **summary,
        },
        warnings=["未配置 Ghidra headless 或 rizin：已返回 PE 静态结构，但函数列表不可用"],
    )


def _extract_json(text: str) -> Any | None:
    for opener, closer in (("[", "]"), ("{", "}")):
        start = text.find(opener)
        end = text.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                continue
    return None


def _resolve_target(params: RevDecompileParams | RevXrefsParams) -> str:
    target = params.function.strip() if isinstance(params, RevDecompileParams) else params.address.strip()
    if not target:
        raise ToolError("BAD_ARGS", "必须提供函数名/地址")
    return target


async def rev_decompile(params: RevDecompileParams, ctx: ToolContext) -> ToolOutput:
    target = _resolve_target(params)
    ghidra = _ghidra_headless(ctx)
    rizin = _rizin(ctx)
    if ghidra is None and rizin is None:
        raise ToolError(
            "TOOL_MISSING",
            "反编译需要 Ghidra headless 或 rizin。安装建议：配置 config.forensics.ghidra_path，或将 rizin 加入 PATH",
        )
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    if ghidra is not None:
        text, argv = await _ghidra_run(ctx, path, "decompile", target, params.timeout_sec)
        if text.strip().startswith(("NOT_FOUND", "DECOMPILE_FAILED")):
            raise ToolError("NOT_FOUND", f"无法反编译 {target}: {text.strip()[:300]}")
        full_path, preview, spilled = text_output(ctx, "rev-decompile", text, threshold=16000)
        return ToolOutput(
            data={"path": key, "tool": "ghidra", "target": target, "code": preview, "argv": argv},
            truncated=spilled,
            full_output=full_path,
        )
    if rizin is not None:
        result = await run_command(
            ctx,
            [str(rizin), "-q", "-e", "scr.color=0", "-c", "aaa", "-c", f"s {target}", "-c", "pdc", "-c", "q", str(path)],
            timeout_sec=params.timeout_sec,
        )
        if result.exit_code != 0:
            raise ToolError("EXEC_FAILED", f"rizin 反编译失败: {result.stderr.strip()[:1000]}")
        full_path, preview, spilled = text_output(ctx, "rev-decompile", result.stdout, threshold=16000)
        return ToolOutput(
            data={"path": key, "tool": "rizin", "target": target, "code": preview},
            truncated=spilled,
            full_output=full_path,
        )
    raise ToolError("TOOL_MISSING", "反编译需要 Ghidra headless 或 rizin")


async def rev_xrefs(params: RevXrefsParams, ctx: ToolContext) -> ToolOutput:
    target = _resolve_target(params)
    ghidra = _ghidra_headless(ctx)
    rizin = _rizin(ctx)
    if ghidra is None and rizin is None:
        raise ToolError(
            "TOOL_MISSING",
            "交叉引用需要 Ghidra headless 或 rizin。安装建议：配置 config.forensics.ghidra_path，或将 rizin 加入 PATH",
        )
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    if ghidra is not None:
        text, argv = await _ghidra_run(ctx, path, "xrefs", target, params.timeout_sec)
        rows = []
        for line in text.splitlines():
            parts = line.split("\t")
            if parts and parts[0] not in ("BAD_ADDRESS", ""):
                rows.append({"from": parts[0], "type": parts[1] if len(parts) > 1 else ""})
        return ToolOutput(
            data={"path": key, "tool": "ghidra", "target": target, "xrefs": rows, "count": len(rows), "argv": argv}
        )
    if rizin is not None:
        result = await run_command(
            ctx,
            [str(rizin), "-q", "-e", "scr.color=0", "-c", "aaa", "-c", f"axt @ {target}", "-c", "q", str(path)],
            timeout_sec=params.timeout_sec,
        )
        if result.exit_code != 0:
            raise ToolError("EXEC_FAILED", f"rizin 交叉引用失败: {result.stderr.strip()[:1000]}")
        full_path, preview, spilled = text_output(ctx, "rev-xrefs", result.stdout, threshold=12000)
        return ToolOutput(
            data={"path": key, "tool": "rizin", "target": target, "xrefs_text": preview},
            truncated=spilled,
            full_output=full_path,
        )
    raise ToolError(
        "TOOL_MISSING",
        "交叉引用需要 Ghidra headless 或 rizin。安装建议：配置 config.forensics.ghidra_path，或将 rizin 加入 PATH",
    )


def _static_strings(path: Path, pe: Any, min_len: int, limit: int) -> list[dict[str, Any]]:
    ascii_re = re.compile(rb"[\x20-\x7e]{%d,}" % min_len)
    utf16_re = re.compile(rb"(?:[\x20-\x7e]\x00){%d,}" % min_len)
    image_base = int(getattr(pe.OPTIONAL_HEADER, "ImageBase", 0) or 0)
    rows: list[dict[str, Any]] = []
    with path.open("rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as blob:
        for encoding, regex in (("ascii", ascii_re), ("utf-16le", utf16_re)):
            for match in regex.finditer(blob):
                if len(rows) >= limit:
                    return rows
                pos = match.start()
                try:
                    rva = int(pe.get_rva_from_offset(pos))
                    va = hex(image_base + rva)
                except (AttributeError, ValueError, TypeError):
                    rva = None
                    va = None
                raw = match.group(0)
                try:
                    text = raw.decode("utf-16-le") if encoding == "utf-16le" else raw.decode("ascii")
                except UnicodeDecodeError:
                    continue
                rows.append({"offset": pos, "rva": rva, "va": va, "encoding": encoding, "value": text})
    return rows


async def rev_strings(params: RevStringsParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    ghidra = _ghidra_headless(ctx)
    rizin = _rizin(ctx)
    if ghidra is not None:
        text, argv = await _ghidra_run(ctx, path, "strings", "", params.timeout_sec)
        rows = []
        for line in text.splitlines():
            parts = line.split("\t", 1)
            if len(parts) == 2:
                rows.append({"address": parts[0], "value": parts[1]})
        return ToolOutput(
            data={"path": key, "tool": "ghidra", "strings": rows[: params.limit], "count": min(len(rows), params.limit), "argv": argv},
            truncated=len(rows) > params.limit,
        )
    if rizin is not None:
        result = await run_command(
            ctx,
            [str(rizin), "-q", "-e", "scr.color=0", "-c", "izzj", "-c", "q", str(path)],
            timeout_sec=params.timeout_sec,
        )
        if result.exit_code == 0:
            payload = _extract_json(result.stdout)
            string_rows: list[dict[str, Any]] = []
            if isinstance(payload, list):
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    value = item.get("string")
                    if not isinstance(value, str) or len(value) < params.min_len:
                        continue
                    string_rows.append(
                        {
                            "offset": str(item.get("paddr") or ""),
                            "vaddr": str(item.get("vaddr") or ""),
                            "encoding": str(item.get("type") or ""),
                            "value": value,
                        }
                    )
            rows = string_rows
            return ToolOutput(
                data={"path": key, "tool": "rizin", "strings": rows[: params.limit], "count": min(len(rows), params.limit)},
                truncated=len(rows) > params.limit,
            )
    pe = _load_pe(path)
    rows = _static_strings(path, pe, params.min_len, params.limit + 1)
    truncated = len(rows) > params.limit
    rows = rows[: params.limit]
    return ToolOutput(
        data={"path": key, "tool": "pefile", "strings": rows, "count": len(rows)},
        truncated=truncated,
    )


def _detect_it_easy(ctx: ToolContext) -> Path | None:
    for key in ("detect_it_easy_path", "die_path", "diec_path"):
        found = find_tool(ctx, key, "diec", "die")
        if found is not None:
            return found
    return None


async def rev_packers(params: RevParams, ctx: ToolContext) -> ToolOutput:
    path, key = resolve_input(ctx, pick_ref(params.evidence_id, params.id, params.path))
    die = _detect_it_easy(ctx)
    if die is not None:
        result = await run_command(ctx, [str(die), "-j", str(path)], timeout_sec=params.timeout_sec)
        if result.exit_code == 0:
            parsed = _extract_json(result.stdout)
            return ToolOutput(
                data={"path": key, "tool": "detect-it-easy", "result": parsed, "raw": result.stdout[:12000]},
                truncated=len(result.stdout) > 12000,
                warnings=[] if parsed is not None else ["DIE 输出不是 JSON，已返回原始文本"],
            )
    pe = _load_pe(path)
    summary = _pe_summary(pe, path)
    heuristics = _packer_heuristics(pe, path, summary)
    return ToolOutput(
        data={
            "path": key,
            "tool": "pefile",
            "packers": heuristics["packers"],
            "compiler": heuristics["compiler"],
            "indicators": heuristics["indicators"],
            "likely_packed": heuristics["likely_packed"],
            "file_entropy": summary["file_entropy"],
            "section_entropy_max": summary["section_entropy_max"],
        },
        warnings=[] if die is None else ["detect-it-easy 调用失败，已退回 pefile 启发式"],
    )


def register(registry: ToolRegistry) -> None:
    registry.register(
        ToolSpec(
            name="rev.analyze",
            description="优先 Ghidra headless/rizin 列出函数；否则用 pefile 输出 PE 头、节、导入导出、时间戳与熵。",
            params=RevParams,
            handler=rev_analyze,
            read_only=True,
            pack="forensic",
            timeout_sec=900,
        )
    )
    registry.register(
        ToolSpec(
            name="rev.decompile",
            description="用 Ghidra headless 或 rizin 反编译指定函数；无外部工具时返回 TOOL_MISSING。",
            params=RevDecompileParams,
            handler=rev_decompile,
            read_only=True,
            pack="forensic",
            timeout_sec=900,
        )
    )
    registry.register(
        ToolSpec(
            name="rev.xrefs",
            description="用 Ghidra headless 或 rizin 查询地址交叉引用；无外部工具时返回 TOOL_MISSING。",
            params=RevXrefsParams,
            handler=rev_xrefs,
            read_only=True,
            pack="forensic",
            timeout_sec=900,
        )
    )
    registry.register(
        ToolSpec(
            name="rev.strings",
            description="提取带地址字符串：优先 Ghidra/rizin，否则用 pefile 将文件偏移映射到 RVA/VA。",
            params=RevStringsParams,
            handler=rev_strings,
            read_only=True,
            pack="forensic",
            timeout_sec=600,
        )
    )
    registry.register(
        ToolSpec(
            name="rev.packers",
            description="查壳/编译器：可选 detect-it-easy，否则 pefile 节名/熵/导入与特征字符串启发式。",
            params=RevParams,
            handler=rev_packers,
            read_only=True,
            pack="forensic",
            timeout_sec=600,
        )
    )
