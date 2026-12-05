"""Evidence registration, hashing and verification (DESIGN.md §7.2–7.3)."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import subprocess
import tomllib
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import tomli_w

from ..audit.ledger import AuditLedger
from ..case import CasePaths
from ..events import EventBus
from ..workspace.registry import Registry

MAGIC_KINDS: list[tuple[bytes, str]] = [
    (b"EVF\x09\x0d\x0a\xff\x00", "ewf"),
    (b"KDMV", "vmdk"),
    (b"conectix", "vhd"),
    (b"\xd4\xc3\xb2\xa1", "pcap"),
    (b"\xa1\xb2\xc3\xd4", "pcap"),
    (b"\x0a\x0d\x0d\x0a", "pcapng"),
    (b"regf", "registry"),
    (b"ElfFile\x00", "evtx"),
    (b"MZ", "pe"),
    (b"\x7fELF", "elf"),
    (b"SQLite format 3\x00", "sqlite"),
    (b"PK\x03\x04", "zip"),
    (b"%PDF", "pdf"),
    (b"\x1f\x8b", "gzip"),
]

EXT_KINDS = {
    ".e01": "ewf",
    ".ex01": "ewf",
    ".dd": "raw",
    ".img": "raw",
    ".raw": "raw",
    ".mem": "memory",
    ".vmem": "memory",
    ".dmp": "memory",
    ".vmdk": "vmdk",
    ".vhd": "vhd",
    ".vhdx": "vhd",
    ".pcap": "pcap",
    ".pcapng": "pcapng",
    ".evtx": "evtx",
    ".evt": "evtx",
    ".hiv": "registry",
    ".dat": "registry",
    ".exe": "pe",
    ".dll": "pe",
    ".sys": "pe",
}


@dataclass(slots=True)
class EvidenceRecord:
    id: str
    path: str
    sha256: str
    size: int
    kind: str
    note: str = ""
    source: str = ""
    added_at: str = ""
    verified_at: str | None = None
    access_path: str = ""
    external: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "path": self.path,
            "sha256": self.sha256,
            "size": self.size,
            "kind": self.kind,
            "note": self.note,
            "source": self.source,
            "added_at": self.added_at,
            "verified_at": self.verified_at,
            "access_path": self.access_path,
            "external": self.external,
        }


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def detect_kind(path: Path) -> str:
    try:
        head = path.open("rb").read(32)
    except OSError:
        head = b""
    for magic, kind in MAGIC_KINDS:
        if head.startswith(magic):
            return kind
    return EXT_KINDS.get(path.suffix.lower(), "unknown")


class EvidenceService:
    def __init__(
        self,
        paths: CasePaths,
        *,
        registry: Registry,
        ledger: AuditLedger | None = None,
        bus: EventBus | None = None,
    ):
        self.paths = paths
        self.registry = registry
        self.ledger = ledger
        self.bus = bus

    def _emit(self, event_type: str, **payload: Any) -> None:
        if self.bus is not None:
            self.bus.emit(event_type, payload, actor={"type": "evidence", "id": "evidence"})

    def _audit(self, action: str, target: str, **kwargs: Any) -> None:
        if self.ledger is not None:
            self.ledger.append(action, target, actor={"type": "evidence", "id": "evidence"}, **kwargs)

    def _ensure_ascii_access(self, src: Path) -> Path:
        """Return an ASCII-only path to an external image without copying it.

        The official libewf Windows build used by pyewf rejects non-ASCII
        paths (it passes ``\\\\?\\A:\\<wide-name>`` to a narrow file API).  A
        directory junction is a filesystem link, not a copy, and gives libewf
        an ASCII path while the bytes stay on the original drive.
        """

        if os.name != "nt" or str(src).isascii():
            return src
        alias_root = self.paths.meta / "external"
        alias_root.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha1(str(src.parent).encode("utf-8")).hexdigest()[:10]
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", src.parent.name).strip("._-")[:32] or "source"
        link = alias_root / f"{safe}-{digest}"
        if not link.exists():
            try:
                subprocess.run(
                    ["cmd", "/c", "mklink", "/J", str(link), str(src.parent)],
                    check=True,
                    capture_output=True,
                )
            except (OSError, subprocess.CalledProcessError) as exc:
                raise OSError(
                    f"Failed to create ASCII junction for external evidence: "
                    f"{link} -> {src.parent}: {exc}"
                ) from exc
        candidate = link / src.name
        if str(candidate).isascii():
            return candidate
        # A non-ASCII filename also needs an ASCII alias.  Try a hardlink
        # first (same volume), then a symbolic link.
        file_link = alias_root / f"file-{digest}{src.suffix}"
        if not file_link.exists():
            try:
                os.link(src, file_link)
            except OSError:
                try:
                    subprocess.run(
                        ["cmd", "/c", "mklink", str(file_link), str(src)],
                        check=True,
                        capture_output=True,
                    )
                except (OSError, subprocess.CalledProcessError) as exc:
                    raise OSError(
                        f"Failed to create ASCII alias for external evidence filename: "
                        f"{src.name}: {exc}"
                    ) from exc
        return file_link

    def add(
        self,
        source: str | Path,
        *,
        kind: str | None = None,
        note: str = "",
        external: bool = False,
    ) -> EvidenceRecord:
        """Register evidence.

        ``external=True`` keeps the source in place and reads it read-only via
        an ASCII junction when the original path is non-ASCII.  No image bytes
        are copied.  The normal mode copies into ``evidence/`` as before.
        """

        src = Path(source).expanduser().resolve()
        if not src.is_file():
            raise FileNotFoundError(f"证据文件不存在: {src}")
        evidence_root = self.paths.evidence.resolve()
        access_rel = ""
        if external:
            target = self._ensure_ascii_access(src)
            rel = str(src)
            access_rel = str(target)
            existing = self.registry.evidence_by_path(rel) or self.registry.evidence_by_source(rel)
            evidence_id = existing["id"] if existing else f"E{self.registry.bump('evidence_seq'):03d}"
        else:
            inside = src.is_relative_to(evidence_root)
            if inside:
                target = src
                rel = target.relative_to(self.paths.root).as_posix()
                existing = self.registry.evidence_by_path(rel)
                evidence_id = existing["id"] if existing else f"E{self.registry.bump('evidence_seq'):03d}"
            else:
                evidence_id = f"E{self.registry.bump('evidence_seq'):03d}"
                safe_name = src.name.replace(" ", "_")
                target = evidence_root / f"{evidence_id}-{safe_name}"
                evidence_root.mkdir(parents=True, exist_ok=True)
                if not target.exists():
                    shutil.copy2(src, target)
                rel = target.relative_to(self.paths.root).as_posix()
                existing = self.registry.evidence_by_path(rel)
                if existing:
                    evidence_id = existing["id"]
        sha = sha256_file(target)
        size = target.stat().st_size
        mtime_ns = target.stat().st_mtime_ns
        detected = kind or detect_kind(target)
        existing = self.registry.evidence_by_path(rel) or self.registry.evidence_by_source(rel)
        row: Any | None
        if existing:
            row = existing
            evidence_id = row["id"]
        else:
            self.registry.add_evidence(
                evidence_id,
                rel,
                sha,
                size,
                mtime_ns,
                detected,
                note,
                str(src),
                access_path=access_rel or None,
            )
            row = self.registry.evidence_by_id(evidence_id)
        assert row is not None
        if not external:
            self._make_readonly(target)
        self._append_hash(sha, rel)
        self._update_case_toml(
            evidence_id,
            rel,
            sha,
            size,
            detected,
            note,
            access_path=access_rel,
            external=external,
        )
        self._emit(
            "evidence.add",
            id=evidence_id,
            path=rel,
            sha256=sha,
            size=size,
            kind=detected,
            external=external,
            access_path=access_rel,
        )
        self._audit(
            "evidence.add",
            rel,
            after={"sha256": sha, "size": size, "id": evidence_id},
            detail={
                "kind": detected,
                "source": str(src),
                "note": note,
                "external": external,
                "access_path": access_rel,
            },
        )
        return EvidenceRecord(
            id=evidence_id,
            path=rel,
            sha256=sha,
            size=size,
            kind=detected,
            note=note,
            source=str(src),
            added_at=row["added_at"],
            verified_at=row["verified_at"],
            access_path=access_rel,
            external=external,
        )

    @staticmethod
    def _make_readonly(path: Path) -> None:
        try:
            mode = path.stat().st_mode
            path.chmod(mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
        except OSError:
            pass

    def _append_hash(self, sha: str, rel: str) -> None:
        line = f"{sha}  {rel}\n"
        current = self.paths.hashes.read_text(encoding="utf-8") if self.paths.hashes.exists() else ""
        if line not in current:
            with self.paths.hashes.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)

    def _update_case_toml(
        self,
        evidence_id: str,
        rel: str,
        sha: str,
        size: int,
        kind: str,
        note: str,
        *,
        access_path: str = "",
        external: bool = False,
    ) -> None:
        try:
            with self.paths.case_toml.open("rb") as fh:
                data = tomllib.load(fh)
        except (OSError, tomllib.TOMLDecodeError):
            return
        case = data.setdefault("case", {})
        entries = case.setdefault("evidence", [])
        if any(entry.get("id") == evidence_id for entry in entries):
            return
        entry = {
            "id": evidence_id,
            "path": rel,
            "sha256": sha,
            "size": size,
            "kind": kind,
            "note": note,
        }
        if external:
            entry["external"] = True
            entry["access_path"] = access_path
        entries.append(entry)
        with self.paths.case_toml.open("wb") as fh:
            tomli_w.dump(data, fh)

    # ------------------------------------------------------------- lookups
    @staticmethod
    def _record(row: Any) -> EvidenceRecord:
        access = row["access_path"] or ""
        path = row["path"]
        return EvidenceRecord(
            id=row["id"],
            path=path,
            sha256=row["sha256"],
            size=int(row["size"]),
            kind=row["kind"] or "unknown",
            note=row["note"] or "",
            source=row["source"] or "",
            added_at=row["added_at"],
            verified_at=row["verified_at"],
            access_path=access,
            external=bool(access) or Path(path).is_absolute(),
        )

    def get(self, ref: str) -> EvidenceRecord:
        ref = str(ref)
        row = None
        if ref.upper().startswith("E") and ref[1:].isdigit():
            row = self.registry.evidence_by_id(ref.upper())
        if row is None:
            row = (
                self.registry.evidence_by_path(ref)
                or self.registry.evidence_by_access_path(ref)
                or self.registry.evidence_by_source(ref)
            )
        if row is None:
            cleaned = ref.replace("\\", "/")
            if cleaned.startswith("evidence/"):
                row = self.registry.evidence_by_path(cleaned)
                if row is None:
                    # External evidence is registered by its original absolute
                    # path; allow the conventional evidence/<name> reference.
                    basename = Path(cleaned).name
                    row = next(
                        (
                            item
                            for item in self.registry.evidence_list()
                            if Path(item["path"]).name == basename
                        ),
                        None,
                    )
            else:
                candidate = (self.paths.evidence / cleaned).resolve()
                if candidate.is_relative_to(self.paths.evidence.resolve()):
                    rel = candidate.relative_to(self.paths.root).as_posix()
                    row = self.registry.evidence_by_path(rel)
        if row is None:
            raise KeyError(f"未登记的证据: {ref}")
        return self._record(row)

    def path_of(self, ref: str) -> Path:
        record = self.get(ref)
        raw = record.access_path or record.path
        path = Path(raw)
        if path.is_absolute():
            # Keep the ASCII junction path for EWF readers; resolving it would
            # turn the path back into the original non-ASCII source path.
            return path
        return (self.paths.root / raw).resolve()

    def list(self) -> Sequence[EvidenceRecord]:
        return [self._record(row) for row in self.registry.evidence_list()]

    # -------------------------------------------------------------- verify
    def verify(self, ref: str, *, full: bool = True) -> dict[str, Any]:
        record = self.get(ref)
        path = self.path_of(record.id)
        if not path.exists():
            return {"id": record.id, "ok": False, "error": "MISSING"}
        st = path.stat()
        if st.st_size != record.size:
            return {"id": record.id, "ok": False, "error": "SIZE_MISMATCH", "expected": record.size, "actual": st.st_size}
        sha = sha256_file(path) if full else record.sha256
        ok = sha == record.sha256
        if full and ok:
            self.registry.mark_evidence_verified(record.id)
        self._emit("evidence.verify", id=record.id, ok=ok, full=full)
        self._audit(
            "evidence.verify",
            record.path,
            after={"ok": ok, "sha256": sha},
            detail={"full": full},
        )
        return {
            "id": record.id,
            "ok": ok,
            "full": full,
            "sha256": sha,
            "expected": record.sha256,
            "size": st.st_size,
        }

    def verify_all(self, *, full: bool = True) -> Sequence[dict[str, Any]]:
        return [self.verify(record.id, full=full) for record in self.list()]

    def read_bytes(self, ref: str, *, offset: int = 0, length: int = 1024 * 1024) -> bytes:
        path = self.path_of(ref)
        with path.open("rb") as fh:
            fh.seek(offset)
            return fh.read(length)
