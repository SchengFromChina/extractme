"""Unit tests for the forensic tool pack (no network)."""

from __future__ import annotations

import hashlib
import importlib
import struct
import sys
import types
from pathlib import Path

import pytest

from extractme.audit.ledger import AuditLedger
from extractme.case import create_case
from extractme.config.loader import load_config
from extractme.evidence.service import EvidenceService
from extractme.workspace.registry import Registry
from extractme.workspace.service import WorkspaceService


def _load_forensic_module():
    """Import forensic tools, tolerating a broken unrelated core package.

    The repository snapshot used for this task has ``tools/core`` imports that
    point at ``extractme.tools.workspace`` instead of ``extractme.workspace``.
    That is outside this task's file scope.  When the core package imports
    cleanly we use it normally; otherwise we expose ``extractme.tools`` as a
    namespace package so the independent forensic pack can still be tested.
    """

    try:
        return importlib.import_module("extractme.tools.forensic")
    except Exception as exc:
        location = f"{exc} {getattr(exc, 'filename', '')}".replace("\\", "/")
        if "extractme/tools/core" not in location and "extractme.tools.core" not in location:
            raise
    for name in [item for item in sys.modules if item == "extractme.tools" or item.startswith("extractme.tools.")]:
        del sys.modules[name]
    import extractme

    package = types.ModuleType("extractme.tools")
    package.__path__ = [str(Path(extractme.__file__).parent / "tools")]
    package.__package__ = "extractme.tools"
    sys.modules["extractme.tools"] = package
    extractme.tools = package
    return importlib.import_module("extractme.tools.forensic")


forensic = _load_forensic_module()
from extractme.tools.base import ToolContext, ToolRegistry  # noqa: E402

register_forensic_tools = forensic.register_forensic_tools

EXPECTED_TOOLS = {
    "evidence.add",
    "evidence.verify",
    "evidence.list",
    "disk.partitions",
    "disk.fsstat",
    "disk.ls",
    "disk.extract",
    "disk.timeline",
    "disk.carve",
    "mem.run",
    "mem.symbols",
    "win.evtx",
    "win.registry",
    "win.mft",
    "win.prefetch",
    "win.shimcache",
    "win.amcache",
    "pcap.summary",
    "pcap.flows",
    "pcap.objects",
    "yara.scan",
    "hash.file",
    "strings",
    "binwalk",
    "rev.analyze",
    "rev.decompile",
    "rev.xrefs",
    "rev.strings",
    "rev.packers",
    "ioc.extract",
    "vt.lookup",
}


@pytest.fixture()
def registry() -> ToolRegistry:
    reg = ToolRegistry()
    register_forensic_tools(reg)
    return reg


@pytest.fixture()
def ctx(tmp_path):
    paths = create_case(tmp_path / "cases", "CASE-2026-001")
    config = load_config(
        paths.root,
        user_path=tmp_path / "no-user-config.toml",
        overrides={
            "security": {"network": "allow", "require_confirm": []},
            "forensics": {
                "volatility_path": "",
                "tshark_path": "",
                "ghidra_path": "",
                "yara_rules_dir": "",
                "sleuthkit_path": "",
                "qemu_img_path": "",
                "strings_path": "",
                "ez_tools_path": "",
                "rizin_path": "",
                "die_path": "",
                "capinfos_path": "",
            },
        },
    )
    ledger = AuditLedger(paths.ledger, "CASE-2026-001")
    reg = Registry(paths.registry_db)
    workspace = WorkspaceService(paths, config, ledger=ledger, registry=reg)
    evidence = EvidenceService(paths, registry=reg, ledger=ledger)
    context = ToolContext(
        paths=paths,
        config=config,
        workspace=workspace,
        branch="B0",
        ledger=ledger,
        evidence=evidence,
    )
    yield context
    workspace.close()
    for item in paths.evidence.rglob("*"):
        try:
            item.chmod(0o666)
        except OSError:
            pass


async def call(registry: ToolRegistry, ctx: ToolContext, name: str, **arguments):
    return await registry.execute(name, arguments, ctx)


def test_registration_complete(registry: ToolRegistry) -> None:
    assert set(registry.names()) == EXPECTED_TOOLS
    for spec in registry.specs():
        assert spec.pack == "forensic"
        assert spec.timeout_sec > 0
    assert registry.get("vt.lookup").needs_network is True
    assert all(not registry.get(name).needs_network for name in EXPECTED_TOOLS - {"vt.lookup"})
    assert registry.get("evidence.add").read_only is False
    assert registry.get("hash.file").read_only is True


async def test_hash_file_known_digests(registry: ToolRegistry, ctx: ToolContext) -> None:
    sample = ctx.paths.work / "samples" / "hash.bin"
    sample.parent.mkdir(parents=True, exist_ok=True)
    data = b"ExtractMe forensic hash test\x00\x01\x02" * 1000
    sample.write_bytes(data)
    result = await call(
        registry,
        ctx,
        "hash.file",
        path="samples/hash.bin",
        algorithms=["sha256", "sha1", "md5"],
    )
    assert result["ok"] is True, result
    hashes = result["data"]["hashes"]
    assert hashes["sha256"] == hashlib.sha256(data).hexdigest()
    assert hashes["sha1"] == hashlib.sha1(data).hexdigest()
    assert hashes["md5"] == hashlib.md5(data).hexdigest()
    assert result["data"]["size"] == len(data)


async def test_strings_and_binwalk(registry: ToolRegistry, ctx: ToolContext) -> None:
    sample = ctx.paths.work / "samples" / "mixed.bin"
    sample.parent.mkdir(parents=True, exist_ok=True)
    blob = (
        b"\x00\x01ASCII_MARKER_123\x00"
        + "UTF16_MARKER_456".encode("utf-16-le")
        + b"\x00"
        + b"%PDF-1.7\nfake pdf body\n%%EOF\n"
        + b"PK\x03\x04fake zip"
    )
    sample.write_bytes(blob)

    strings_result = await call(registry, ctx, "strings", path="samples/mixed.bin", min_len=6)
    assert strings_result["ok"] is True, strings_result
    values = {item["value"]: item for item in strings_result["data"]["strings"]}
    assert "ASCII_MARKER_123" in values
    assert values["UTF16_MARKER_456"]["encoding"] == "utf-16le"
    assert values["ASCII_MARKER_123"]["offset"] == 2

    binwalk_result = await call(registry, ctx, "binwalk", path="samples/mixed.bin")
    assert binwalk_result["ok"] is True, binwalk_result
    signatures = {item["signature"] for item in binwalk_result["data"]["hits"]}
    assert {"pdf", "zip"} <= signatures


async def test_ioc_extract_text(registry: ToolRegistry, ctx: ToolContext) -> None:
    text = (
        "Contact analyst@example.org or visit https://evil.example.com/a?b=1\n"
        "IPv4 203.0.113.7 IPv6 2001:db8::1\n"
        f"SHA256 {'a' * 64} SHA1 {'b' * 40} MD5 {'c' * 32}\n"
        r"HKLM\SOFTWARE\Microsoft\Windows\CurrentVersion\Run"
        "\nGlobal\\ExtractMeMutex{42}\n"
    )
    result = await call(registry, ctx, "ioc.extract", text=text)
    assert result["ok"] is True, result
    data = result["data"]
    assert "203.0.113.7" in data["by_type"]["ipv4"]
    assert "2001:db8::1" in data["by_type"]["ipv6"]
    assert "analyst@example.org" in data["by_type"]["email"]
    assert "evil.example.com" in data["by_type"]["domain"]
    assert "https://evil.example.com/a?b=1" in data["by_type"]["url"]
    assert "a" * 64 in data["by_type"]["sha256"]
    assert "b" * 40 in data["by_type"]["sha1"]
    assert "c" * 32 in data["by_type"]["md5"]
    assert any("HKLM\\SOFTWARE" in value for value in data["by_type"]["windows_registry"])
    assert any("ExtractMeMutex" in value for value in data["by_type"]["mutex"])


async def test_yara_scan_when_available(registry: ToolRegistry, ctx: ToolContext) -> None:
    pytest.importorskip("yara")
    rule = ctx.paths.work / "rules" / "demo.yar"
    rule.parent.mkdir(parents=True, exist_ok=True)
    rule.write_text(
        """
rule DemoMarker : test {
    meta:
        author = "unit-test"
    strings:
        $a = "FORENSIC_MARKER" ascii wide
    condition:
        $a
}
""".strip(),
        encoding="utf-8",
    )
    sample = ctx.paths.work / "samples" / "yara-target.bin"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_bytes(b"prefix FORENSIC_MARKER suffix")
    result = await call(
        registry,
        ctx,
        "yara.scan",
        path="samples/yara-target.bin",
        rules="rules/demo.yar",
        write_json=True,
    )
    assert result["ok"] is True, result
    matches = result["data"]["matches"]
    assert matches and matches[0]["rule"] == "DemoMarker"
    assert matches[0]["meta"]["author"] == "unit-test"
    assert result["artifacts"]
    assert result["artifacts"][0]["path"].startswith("work/exports/B0/yara/")


async def test_evidence_external_reference_does_not_copy(ctx: ToolContext, tmp_path) -> None:
    source = tmp_path / "outside" / "PC.E01"
    source.parent.mkdir(parents=True)
    payload = b"EVF\x09\x0d\x0a\xff\x00" + b"external evidence" * 32
    source.write_bytes(payload)
    before = {path.name for path in ctx.paths.evidence.iterdir()}
    record = ctx.evidence.add(source, external=True, note="external")
    after = {path.name for path in ctx.paths.evidence.iterdir()}
    assert record.external is True
    assert record.path == str(source.resolve())
    assert before == after
    assert ctx.evidence.path_of(record.id) == source.resolve()
    assert ctx.evidence.verify(record.id, full=True)["ok"] is True


@pytest.mark.skipif(sys.platform != "win32", reason="directory junctions are Windows-only")
async def test_evidence_external_ascii_alias_for_non_ascii_path(ctx: ToolContext, tmp_path) -> None:
    source = tmp_path / "\u5916\u90e8" / "PC.E01"
    source.parent.mkdir(parents=True)
    source.write_bytes(b"EVF\x09\x0d\x0a\xff\x00" + b"external" * 16)
    record = ctx.evidence.add(source, external=True)
    assert record.external is True
    assert record.access_path
    assert record.access_path.isascii()
    assert Path(record.access_path).is_file()
    assert ctx.evidence.verify(record.id, full=True)["ok"] is True


async def test_evidence_add_verify_list(registry: ToolRegistry, ctx: ToolContext, tmp_path) -> None:
    source = tmp_path / "chain-of-custody.bin"
    payload = b"evidence source bytes" * 10
    source.write_bytes(payload)

    added = await call(registry, ctx, "evidence.add", path=str(source), note="unit")
    assert added["ok"] is True, added
    evidence_id = added["data"]["id"]
    assert evidence_id == "E001"
    assert added["data"]["sha256"] == hashlib.sha256(payload).hexdigest()

    verified = await call(registry, ctx, "evidence.verify", id=evidence_id, full=True)
    assert verified["ok"] is True, verified
    assert verified["data"]["ok"] is True

    listed = await call(registry, ctx, "evidence.list")
    assert listed["ok"] is True
    assert listed["data"]["count"] == 1
    assert listed["data"]["evidence"][0]["id"] == evidence_id

    hashed = await call(registry, ctx, "hash.file", evidence_id=evidence_id)
    assert hashed["ok"] is True
    assert hashed["data"]["hashes"]["sha256"] == hashlib.sha256(payload).hexdigest()

    missing = await call(registry, ctx, "evidence.verify", id="E999")
    assert missing["ok"] is False
    assert missing["error"]["code"] == "NOT_FOUND"


def _make_fat12(path: Path) -> None:
    """Create a minimal 1.44MB FAT12 image with one root file."""

    sector = 512
    sectors = 2880
    image = bytearray(sector * sectors)
    image[0:3] = b"\xeb\x3c\x90"
    image[3:11] = b"MSDOS5.0"
    struct.pack_into("<H", image, 11, sector)
    image[13] = 1
    struct.pack_into("<H", image, 14, 1)
    image[16] = 2
    struct.pack_into("<H", image, 17, 224)
    struct.pack_into("<H", image, 19, sectors)
    image[21] = 0xF0
    struct.pack_into("<H", image, 22, 9)
    struct.pack_into("<H", image, 24, 18)
    struct.pack_into("<H", image, 26, 2)
    image[38] = 0x29
    struct.pack_into("<I", image, 39, 0x12345678)
    image[43:54] = b"NO NAME    "
    image[54:62] = b"FAT12   "
    image[510:512] = b"\x55\xaa"
    fat_offset = sector
    struct.pack_into("<H", image, fat_offset, 0xFF0)
    struct.pack_into("<H", image, fat_offset + 2, 0xFFF)

    root_offset = (1 + 2 * 9) * sector
    entry = bytearray(32)
    entry[0:11] = b"HELLO   TXT"
    entry[11] = 0x20
    date = ((2025 - 1980) << 9) | (1 << 5) | 1
    time = 12 << 11
    for offset in (14, 22):
        struct.pack_into("<H", entry, offset, time)
    for offset in (16, 18, 24):
        struct.pack_into("<H", entry, offset, date)
    struct.pack_into("<H", entry, 26, 2)
    content = b"Hello from FAT12!\n"
    struct.pack_into("<I", entry, 28, len(content))
    image[root_offset : root_offset + 32] = entry
    data_offset = (1 + 2 * 9 + 14) * sector
    image[data_offset : data_offset + len(content)] = content
    path.write_bytes(image)


async def test_disk_tools_with_fat12(registry: ToolRegistry, ctx: ToolContext) -> None:
    pytest.importorskip("pytsk3")
    image = ctx.paths.work / "samples" / "fat12.img"
    image.parent.mkdir(parents=True, exist_ok=True)
    _make_fat12(image)

    fsstat = await call(registry, ctx, "disk.fsstat", path="samples/fat12.img", offset=0)
    assert fsstat["ok"] is True, fsstat
    assert fsstat["data"]["filesystem"] == "fat12"

    listing = await call(registry, ctx, "disk.ls", path="samples/fat12.img", offset=0, fs_path="/")
    assert listing["ok"] is True, listing
    by_name = {entry["name"]: entry for entry in listing["data"]["entries"]}
    assert "HELLO.TXT" in by_name

    record = ctx.evidence.add(image, note="fat12 fixture")
    design_listing = await call(registry, ctx, "disk.ls", evidence_id=record.id, offset=0, path="/")
    assert design_listing["ok"] is True, design_listing
    assert "HELLO.TXT" in {entry["name"] for entry in design_listing["data"]["entries"]}

    extraction = await call(
        registry,
        ctx,
        "disk.extract",
        path="samples/fat12.img",
        offset=0,
        inode=by_name["HELLO.TXT"]["inode"],
    )
    assert extraction["ok"] is True, extraction
    artifact_path = ctx.paths.root / extraction["artifacts"][0]["path"]
    assert artifact_path.read_bytes() == b"Hello from FAT12!\n"

    timeline = await call(registry, ctx, "disk.timeline", path="samples/fat12.img", offset=0)
    assert timeline["ok"] is True, timeline
    assert "HELLO.TXT" in timeline["data"]["bodyfile"]

    partitions = await call(registry, ctx, "disk.partitions", path="samples/fat12.img")
    assert partitions["ok"] is True, partitions
    assert partitions["data"]["partition_table"] is False
    assert partitions["data"]["partitions"][0]["filesystem"] == "fat12"


async def test_disk_missing_and_bad_args(registry: ToolRegistry, ctx: ToolContext) -> None:
    missing = await call(registry, ctx, "disk.partitions", path="samples/not-there.img")
    assert missing["ok"] is False
    assert missing["error"]["code"] == "NOT_FOUND"

    bad = await call(registry, ctx, "disk.fsstat")
    assert bad["ok"] is False
    assert bad["error"]["code"] == "BAD_ARGS"


async def test_external_tools_missing_are_enveloped(registry: ToolRegistry, ctx: ToolContext, monkeypatch) -> None:
    import shutil

    import extractme.tools.forensic.memory as memory_module

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(memory_module, "module_available", lambda _name: False)

    sample = ctx.paths.work / "samples" / "dummy.bin"
    sample.parent.mkdir(parents=True, exist_ok=True)
    sample.write_bytes(b"not a real artifact")

    calls = {
        "mem.run": {"path": "samples/dummy.bin", "plugin": "banners.Banners"},
        "pcap.summary": {"path": "samples/dummy.bin"},
        "win.mft": {"path": "samples/dummy.bin"},
        "rev.decompile": {"path": "samples/dummy.bin", "function": "main"},
    }
    for name, arguments in calls.items():
        result = await call(registry, ctx, name, **arguments)
        assert result["ok"] is False, (name, result)
        assert result["error"]["code"] == "TOOL_MISSING", (name, result)


async def test_vt_missing_key_does_not_network(registry: ToolRegistry, ctx: ToolContext, monkeypatch) -> None:
    monkeypatch.delenv("VT_API_KEY", raising=False)
    result = await call(registry, ctx, "vt.lookup", indicator="203.0.113.7")
    assert result["ok"] is False
    assert result["error"]["code"] == "PERMISSION"
