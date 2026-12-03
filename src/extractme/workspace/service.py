"""Shared workspace service: version registration, leases, CAS, checkpoints,
rollback, delta injection and external-write reconciliation (DESIGN.md §6).
"""

from __future__ import annotations

import hashlib
import os
import shutil
import socket
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..case import CasePaths
from ..config.schema import AppConfig
from ..events import EventBus
from ..ids import utcnow_iso
from .blobs import BlobStore
from .diff import diff_stats, merge3, unified_diff
from .errors import (
    BusyError,
    ImmutableFile,
    NotFound,
    StaleWrite,
    WorkspaceConflict,
    WorkspaceError,
)
from .paths import resolve_work, snapshot_tree
from .registry import LeaseBusy, Registry

if TYPE_CHECKING:
    from ..audit.ledger import AuditLedger

MAX_TEXT_BYTES = 32 * 1024 * 1024


@dataclass(slots=True)
class ReadResult:
    path: str
    content: str
    version: int
    sha256: str
    size: int
    previous_version: int | None = None
    added: int = 0
    removed: int = 0


@dataclass(slots=True)
class WriteResult:
    path: str
    version: int
    sha256: str
    noop: bool = False
    merged: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Checkpoint:
    id: str
    branch: str
    label: str
    created_at: str
    files: dict[str, int] = field(default_factory=dict)


@dataclass(slots=True)
class DeltaItem:
    path: str
    branch: str
    from_version: int
    to_version: int
    added: int
    removed: int
    created_at: str


@dataclass(slots=True)
class RollbackReport:
    checkpoint: str
    restored: list[dict[str, Any]] = field(default_factory=list)
    quarantined: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    requires_review: bool = False


def _sha_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


class WorkspaceService:
    def __init__(
        self,
        paths: CasePaths,
        config: AppConfig,
        *,
        bus: EventBus | None = None,
        ledger: AuditLedger | None = None,
        registry: Registry | None = None,
    ):
        self.paths = paths
        self.config = config
        self.bus = bus
        self.ledger = ledger
        self.registry = registry or Registry(paths.registry_db)
        self.blobs = BlobStore(paths.objects)
        self._lock = threading.RLock()

    # ------------------------------------------------------------- helpers
    def _emit(self, event_type: str, **payload: Any) -> None:
        if self.bus is not None:
            self.bus.emit(event_type, payload, actor={"type": "workspace", "id": "ws"})

    def _audit(
        self,
        action: str,
        target: str,
        *,
        branch: str,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> None:
        if self.ledger is None:
            return
        self.ledger.append(
            action,
            target,
            actor={"type": "branch", "id": branch},
            before=before,
            after=after,
            detail=detail,
        )

    def _adopt(self, target: Path, key: str) -> Any:
        row = self.registry.file_row(key)
        if not target.exists():
            return row
        st = target.stat()
        if row is not None and int(row["size"]) == st.st_size and int(row["mtime_ns"]) == st.st_mtime_ns:
            return row
        sha = _sha_file(target)
        if row is None:
            version = 1
            intent = "adopted"
        else:
            version = int(row["version"]) + 1
            intent = "external change detected on access"
        with self.registry.tx() as conn:
            self.registry.upsert_file(conn, key, version, sha, st.st_size, st.st_mtime_ns, "external")
            self.registry.add_version(conn, key, version, sha, "external", intent)
        self._emit("file.adopt", path=key, version=version, branch="external")
        return self.registry.file_row(key)

    def resolve(self, value: str, *, must_exist: bool = False) -> tuple[Path, str]:
        return resolve_work(self.paths.root, value, must_exist=must_exist)

    def _check_immutable(self, target: Path, content_len: int) -> None:
        limit = self.config.workspace.immutable_mb * 1024 * 1024
        if content_len > limit:
            raise ImmutableFile(f"内容超过 {self.config.workspace.immutable_mb}MB，视为不可变文件")
        if target.exists() and target.stat().st_size > limit:
            raise ImmutableFile(f"文件超过 {self.config.workspace.immutable_mb}MB，禁止编辑，请新建文件")

    # ---------------------------------------------------------------- read
    def read_text(self, branch: str, path: str) -> ReadResult:
        target, key = self.resolve(path, must_exist=True)
        if not target.is_file():
            raise NotFound(f"不是文件: {key}")
        size = target.stat().st_size
        if size > MAX_TEXT_BYTES:
            raise WorkspaceError(f"文件过大（{size} bytes），请使用专用工具")
        raw = target.read_bytes()
        if b"\x00" in raw[:8192]:
            raise WorkspaceError("检测到二进制内容，read 仅支持文本；请使用 forensic 工具")
        row = self._adopt(target, key)
        assert row is not None
        previous = self.registry.read_row(branch, key)
        previous_version = int(previous["version_seen"]) if previous else None
        added = removed = 0
        if previous_version is not None and previous_version < int(row["version"]):
            old = self.registry.version_row(key, previous_version)
            if old and self.blobs.exists(old["sha256"]):
                try:
                    old_text = self.blobs.get(old["sha256"]).decode("utf-8", "replace")
                    added, removed = diff_stats(old_text, raw.decode("utf-8", "replace"))
                except Exception:
                    pass
        content = raw.decode("utf-8", "replace")
        self.registry.record_read(branch, key, int(row["version"]))
        self._emit("file.read", path=key, version=int(row["version"]), branch=branch, size=size)
        return ReadResult(
            path=key,
            content=content,
            version=int(row["version"]),
            sha256=row["sha256"],
            size=size,
            previous_version=previous_version,
            added=added,
            removed=removed,
        )

    # --------------------------------------------------------------- write
    def write_bytes(
        self,
        branch: str,
        path: str,
        data: bytes,
        *,
        base_version: int | None = None,
        intent: str = "",
    ) -> WriteResult:
        """Binary-safe write used by extraction tools.  No text merging."""
        target, key = self.resolve(path)
        if target.exists() and target.is_dir():
            raise WorkspaceError(f"目标是目录: {key}")
        self._check_immutable(target, len(data))
        target.parent.mkdir(parents=True, exist_ok=True)
        current = self._adopt(target, key)
        current_version = int(current["version"]) if current else 0
        if base_version is None:
            seen = self.registry.read_row(branch, key)
            if seen is not None:
                base_version = int(seen["version_seen"])
            elif current_version == 0:
                base_version = 0
            else:
                raise StaleWrite(
                    f"{key} 已存在 v{current_version}，写入前必须先读取或显式传 base_version",
                    path=key,
                    current_version=current_version,
                )
        if base_version != current_version:
            raise StaleWrite(
                f"{key} 版本不匹配：base v{base_version}，当前 v{current_version}",
                path=key,
                current_version=current_version,
                base_version=base_version,
            )
        if current_version > 0 and target.exists() and target.read_bytes() == data:
            self.registry.release_lease(key, branch)
            self.registry.record_read(branch, key, current_version)
            return WriteResult(
                path=key,
                version=current_version,
                sha256=current["sha256"] if current else _sha_bytes(data),
                noop=True,
            )
        try:
            self.registry.acquire_lease(key, branch, base_version, self.config.workspace.lease_ttl_sec)
        except LeaseBusy as exc:
            raise BusyError(str(exc), path=key, owner=exc.owner, expires=exc.expires) from exc
        try:
            return self._commit_write(
                branch, key, target, data, base_version, intent, merged=False, warnings=[]
            )
        except Exception:
            self.registry.release_lease(key, branch)
            raise

    def write_text(
        self,
        branch: str,
        path: str,
        content: str,
        *,
        base_version: int | None = None,
        intent: str = "",
    ) -> WriteResult:
        target, key = self.resolve(path)
        if target.exists() and target.is_dir():
            raise WorkspaceError(f"目标是目录: {key}")
        data = content.encode("utf-8")
        self._check_immutable(target, len(data))
        target.parent.mkdir(parents=True, exist_ok=True)
        current = self._adopt(target, key)
        current_version = int(current["version"]) if current else 0
        if base_version is None:
            seen = self.registry.read_row(branch, key)
            if seen is not None:
                base_version = int(seen["version_seen"])
            elif current_version == 0:
                base_version = 0
            else:
                diff = self._current_diff(key, content, current_version)
                raise StaleWrite(
                    f"{key} 已存在 v{current_version}，写入前必须先读取（或显式传 base_version）",
                    path=key,
                    current_version=current_version,
                    diff=diff,
                )
        if base_version > current_version:
            raise StaleWrite(
                f"base_version v{base_version} 大于当前 v{current_version}",
                path=key,
                current_version=current_version,
                base_version=base_version,
            )
        warnings: list[str] = []
        merged = False
        if base_version < current_version:
            merged_ok, merged_text = self._try_merge(key, base_version, content, current_version)
            if merged_ok:
                content = merged_text
                data = content.encode("utf-8")
                base_version = current_version
                merged = True
                warnings.append("检测到并发修改，已 diff3 自动合并")
            else:
                qpath = self.quarantine(branch, key, ours=content, base_version=base_version)
                raise WorkspaceConflict(
                    f"{key} 发生写入冲突，已隔离到 {qpath}",
                    path=key,
                    current_version=current_version,
                    base_version=base_version,
                    conflict_dir=str(qpath),
                )
        if current_version > 0 and target.exists():
            existing = target.read_bytes()
            if existing == data:
                self.registry.release_lease(key, branch)
                self.registry.record_read(branch, key, current_version)
                return WriteResult(
                    path=key,
                    version=current_version,
                    sha256=current["sha256"] if current else _sha_bytes(data),
                    noop=True,
                )
        ttl = self.config.workspace.lease_ttl_sec
        try:
            self.registry.acquire_lease(key, branch, base_version, ttl)
        except LeaseBusy as exc:
            raise BusyError(str(exc), path=key, owner=exc.owner, expires=exc.expires) from exc
        try:
            result = self._commit_write(
                branch,
                key,
                target,
                data,
                base_version,
                intent,
                merged=merged,
                warnings=warnings,
            )
        except Exception:
            self.registry.release_lease(key, branch)
            raise
        return result

    def _commit_write(
        self,
        branch: str,
        key: str,
        target: Path,
        data: bytes,
        base_version: int,
        intent: str,
        *,
        merged: bool,
        warnings: list[str],
    ) -> WriteResult:
        sha = self.blobs.put_bytes(data)
        st = self._atomic_write(target, data)
        version = base_version + 1
        with self.registry.tx() as conn:
            row = conn.execute("SELECT version FROM files WHERE path=?", (key,)).fetchone()
            actual = int(row["version"]) if row else 0
            if actual != base_version:
                raise StaleWrite(
                    f"{key} 在提交瞬间被外部修改（v{actual}）",
                    path=key,
                    current_version=actual,
                    base_version=base_version,
                )
            self.registry.upsert_file(conn, key, version, sha, st.st_size, st.st_mtime_ns, branch)
            self.registry.add_version(conn, key, version, sha, branch, intent or None)
            conn.execute("DELETE FROM leases WHERE path=? AND branch=?", (key, branch))
            conn.execute(
                """INSERT INTO reads(branch,path,version_seen,read_at) VALUES(?,?,?,?)
                   ON CONFLICT(branch,path) DO UPDATE SET version_seen=excluded.version_seen,
                     read_at=excluded.read_at""",
                (branch, key, version, utcnow_iso()),
            )
        self._emit(
            "file.write",
            path=key,
            version=version,
            branch=branch,
            sha256=sha,
            size=st.st_size,
            merged=merged,
        )
        self._audit(
            "file.write",
            key,
            branch=branch,
            before={"version": base_version},
            after={"version": version, "sha256": sha},
            detail={"intent": intent, "merged": merged},
        )
        return WriteResult(
            path=key,
            version=version,
            sha256=sha,
            merged=merged,
            warnings=warnings,
        )

    def _atomic_write(self, target: Path, data: bytes) -> os.stat_result:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
        return target.stat()

    def _current_diff(self, key: str, content: str, version: int) -> str:
        row = self.registry.version_row(key, version)
        if row and self.blobs.exists(row["sha256"]):
            try:
                old = self.blobs.get(row["sha256"]).decode("utf-8", "replace")
                return unified_diff(old, content, f"v{version}", "proposed")
            except Exception:
                pass
        return ""

    def _try_merge(self, key: str, base_version: int, ours: str, current_version: int) -> tuple[bool, str]:
        if self.config.workspace.conflict != "diff3" or base_version <= 0:
            return False, ""
        base_row = self.registry.version_row(key, base_version)
        cur_row = self.registry.version_row(key, current_version)
        if not base_row or not cur_row:
            return False, ""
        if not (self.blobs.exists(base_row["sha256"]) and self.blobs.exists(cur_row["sha256"])):
            return False, ""
        try:
            base = self.blobs.get(base_row["sha256"]).decode("utf-8")
            theirs = self.blobs.get(cur_row["sha256"]).decode("utf-8")
        except UnicodeDecodeError:
            return False, ""
        return merge3(base, ours, theirs)

    def quarantine(
        self,
        branch: str,
        key: str,
        *,
        ours: str | None = None,
        base_version: int | None = None,
        reason: str = "concurrent write",
    ) -> Path:
        target = self.paths.root / key
        stamp = utcnow_iso().replace(":", "").replace("-", "").replace("T", "-").rstrip("Z")
        dest_root = self.paths.conflicts / branch / stamp
        dest = dest_root / Path(key).relative_to("work")
        dest.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            shutil.copy2(target, dest)
        if ours is not None:
            (dest_root / (dest.name + ".ours")).write_text(ours, encoding="utf-8")
        if base_version is not None:
            row = self.registry.version_row(key, base_version)
            if row and self.blobs.exists(row["sha256"]):
                (dest_root / (dest.name + ".base")).write_bytes(self.blobs.get(row["sha256"]))
        current = self.registry.file_row(key)
        if current and self.blobs.exists(current["sha256"]):
            (dest_root / (dest.name + ".theirs")).write_bytes(self.blobs.get(current["sha256"]))
        report = dest_root / "CONFLICT.md"
        with report.open("a", encoding="utf-8") as fh:
            fh.write(f"# 冲突 {key}\n\n- 分支: {branch}\n- 时间: {utcnow_iso()}\n- 原因: {reason}\n")
            fh.write(f"- 当前版本: v{current['version'] if current else 0}\n")
            fh.write(f"- 隔离目录: {dest_root}\n")
        self._emit("file.conflict", path=key, branch=branch, dir=str(dest_root), reason=reason)
        self._audit(
            "file.conflict",
            key,
            branch=branch,
            detail={"dir": str(dest_root), "reason": reason},
        )
        return dest

    # ---------------------------------------------------------- checkpoints
    def checkpoint(self, branch: str, label: str, *, tree_revision: int | None = None) -> Checkpoint:
        touched = self.registry.touched_paths(branch)
        files = {row["path"]: int(row["version"]) for row in touched}
        ckpt_id = f"ckpt-{self.registry.bump('checkpoint_seq'):04d}"
        self.registry.create_checkpoint(
            ckpt_id,
            branch,
            label,
            tree_revision,
            [(row["path"], int(row["version"]), row["sha256"]) for row in touched],
        )
        ckpt = Checkpoint(
            id=ckpt_id,
            branch=branch,
            label=label,
            created_at=utcnow_iso(),
            files=files,
        )
        self._emit("checkpoint.created", id=ckpt_id, branch=branch, label=label, files=len(files))
        self._audit(
            "checkpoint.create",
            ckpt_id,
            branch=branch,
            after={"files": len(files)},
            detail={"label": label},
        )
        return ckpt

    def restore(self, branch: str, checkpoint_id: str) -> RollbackReport:
        ckpt = self.registry.checkpoint(checkpoint_id)
        if ckpt is None:
            raise NotFound(f"检查点不存在: {checkpoint_id}")
        if ckpt["branch"] != branch:
            raise WorkspaceError(
                f"检查点属于分支 {ckpt['branch']}，不能由 {branch} 回退",
                checkpoint=checkpoint_id,
            )
        report = RollbackReport(checkpoint=checkpoint_id)
        conflicts = 0
        for row in self.registry.checkpoint_files(checkpoint_id):
            key = row["path"]
            target = self.paths.root / key
            current = self.registry.file_row(key)
            last = self.registry.latest_version_for_branch(key, branch)
            if current is None:
                report.quarantined.append({"path": key, "reason": "missing"})
                report.warnings.append(f"{key} 当前不存在，未恢复")
                conflicts += 1
                continue
            if last is None or int(current["version"]) != int(last["version"]):
                dest = self.quarantine(branch, key, reason="rollback would overwrite another branch")
                report.quarantined.append(
                    {"path": key, "current_version": int(current["version"]), "dir": str(dest)}
                )
                conflicts += 1
                continue
            if not self.blobs.exists(row["sha256"]):
                report.warnings.append(f"{key} 的 v{row['version']} blob 缺失")
                continue
            data = self.blobs.get(row["sha256"])
            self._check_immutable(target, len(data))
            try:
                self.registry.acquire_lease(key, branch, int(current["version"]), self.config.workspace.lease_ttl_sec)
            except LeaseBusy:
                dest = self.quarantine(branch, key, reason="lease busy during rollback")
                report.quarantined.append({"path": key, "reason": "busy", "dir": str(dest)})
                conflicts += 1
                continue
            try:
                st = self._atomic_write(target, data)
                new_version = int(current["version"]) + 1
                sha = _sha_bytes(data)
                self.blobs.put_bytes(data)
                with self.registry.tx() as conn:
                    self.registry.upsert_file(conn, key, new_version, sha, st.st_size, st.st_mtime_ns, branch)
                    self.registry.add_version(conn, key, new_version, sha, branch, f"rollback:{checkpoint_id}")
                    conn.execute("DELETE FROM leases WHERE path=? AND branch=?", (key, branch))
                    conn.execute(
                        """INSERT INTO reads(branch,path,version_seen,read_at) VALUES(?,?,?,?)
                           ON CONFLICT(branch,path) DO UPDATE SET version_seen=excluded.version_seen,
                             read_at=excluded.read_at""",
                        (branch, key, new_version, utcnow_iso()),
                    )
                report.restored.append(
                    {"path": key, "from_version": int(current["version"]), "to_version": new_version}
                )
                self._emit(
                    "file.rollback",
                    path=key,
                    branch=branch,
                    version=new_version,
                    checkpoint=checkpoint_id,
                )
                self._audit(
                    "file.rollback",
                    key,
                    branch=branch,
                    before={"version": int(current["version"])},
                    after={"version": new_version, "sha256": sha},
                    detail={"checkpoint": checkpoint_id},
                )
            finally:
                self.registry.release_lease(key, branch)
        report.requires_review = conflicts > 3
        self._emit(
            "workspace.rollback",
            branch=branch,
            checkpoint=checkpoint_id,
            restored=len(report.restored),
            quarantined=len(report.quarantined),
        )
        return report

    # -------------------------------------------------------------- delta
    def delta(self, branch: str, *, limit: int = 10) -> list[DeltaItem]:
        reads = {row["path"]: row for row in self.registry.reads_for(branch)}
        if not reads:
            return []
        earliest = min(row["read_at"] for row in reads.values())
        recent = self.registry.recent_versions(earliest, branch)
        latest: dict[str, Any] = {}
        for row in recent:
            if row["path"] in reads:
                latest[row["path"]] = row
        items: list[DeltaItem] = []
        for path, row in latest.items():
            seen = int(reads[path]["version_seen"])
            if int(row["version"]) <= seen:
                continue
            added = removed = 0
            old = self.registry.version_row(path, seen)
            if old and self.blobs.exists(old["sha256"]) and self.blobs.exists(row["sha256"]):
                try:
                    a = self.blobs.get(old["sha256"]).decode("utf-8", "replace")
                    b = self.blobs.get(row["sha256"]).decode("utf-8", "replace")
                    added, removed = diff_stats(a, b)
                except UnicodeDecodeError:
                    pass
            items.append(
                DeltaItem(
                    path=path,
                    branch=row["branch"],
                    from_version=seen,
                    to_version=int(row["version"]),
                    added=added,
                    removed=removed,
                    created_at=row["created_at"],
                )
            )
        items.sort(key=lambda item: item.created_at, reverse=True)
        return items[:limit]

    # ------------------------------------------------------ external writes
    def snapshot(self) -> dict[str, tuple[int, int]]:
        return snapshot_tree(self.paths.work)

    def reconcile_external(self, branch: str, before: dict[str, tuple[int, int]]) -> list[dict[str, Any]]:
        if not self.config.workspace.watch_external:
            return []
        after = self.snapshot()
        changes: list[dict[str, Any]] = []
        for rel, (size, mtime) in after.items():
            if before.get(rel) == (size, mtime):
                continue
            key = f"work/{rel}"
            target = self.paths.work / rel
            row = self.registry.file_row(key)
            if row and int(row["size"]) == size and int(row["mtime_ns"]) == mtime:
                continue
            try:
                sha = _sha_file(target)
            except OSError:
                continue
            version = int(row["version"]) + 1 if row else 1
            st = target.stat()
            with self.registry.tx() as conn:
                self.registry.upsert_file(conn, key, version, sha, st.st_size, st.st_mtime_ns, "external")
                self.registry.add_version(conn, key, version, sha, "external", "external write")
            self._emit("file.external", path=key, version=version, branch=branch, size=size)
            self._audit(
                "file.write",
                key,
                branch=branch,
                before={"version": version - 1},
                after={"version": version, "sha256": sha},
                detail={"external": True},
            )
            changes.append({"path": key, "version": version, "sha256": sha})
        for rel in before:
            if rel not in after:
                key = f"work/{rel}"
                self._emit("file.external_deleted", path=key, branch=branch)
                self._audit("file.delete", key, branch=branch, detail={"external": True})
        return changes

    # ------------------------------------------------------------ queries
    def status(self, path: str | None = None) -> dict[str, Any]:
        if path:
            _target, key = self.resolve(path)
            row = self.registry.file_row(key)
            lease = self.registry.active_lease(key)
            return {
                "path": key,
                "version": int(row["version"]) if row else 0,
                "sha256": row["sha256"] if row else None,
                "size": int(row["size"]) if row else 0,
                "owner": row["owner_branch"] if row else None,
                "lease": dict(lease) if lease else None,
            }
        files = []
        for row in self.registry.all_files():
            lease = self.registry.active_lease(row["path"])
            files.append(
                {
                    "path": row["path"],
                    "version": int(row["version"]),
                    "size": int(row["size"]),
                    "owner": row["owner_branch"],
                    "lease": lease["branch"] if lease else None,
                }
            )
        return {"files": files, "count": len(files)}

    def history(self, path: str) -> list[dict[str, Any]]:
        _, key = self.resolve(path)
        return [dict(row) for row in self.registry.versions_for(key)]

    def diff(self, path: str, from_version: int, to_version: int) -> str:
        _, key = self.resolve(path)
        a = self.registry.version_row(key, from_version)
        b = self.registry.version_row(key, to_version)
        if not a or not b:
            raise NotFound(f"版本不存在: {key} v{from_version}..v{to_version}")
        old = self.blobs.get(a["sha256"]).decode("utf-8", "replace")
        new = self.blobs.get(b["sha256"]).decode("utf-8", "replace")
        return unified_diff(old, new, f"v{from_version}", f"v{to_version}")

    def read_version_text(self, path: str, version: int) -> str | None:
        _, key = self.resolve(path)
        row = self.registry.version_row(key, version)
        if not row or not self.blobs.exists(row["sha256"]):
            return None
        try:
            return self.blobs.get(row["sha256"]).decode("utf-8", "replace")
        except UnicodeDecodeError:
            return None

    # ---------------------------------------------------------- resources
    def allocate_port(self, branch: str) -> int:
        """Return a stable port leased by this branch for its lifetime."""
        resource_name = f"port:branch:{branch}"
        for row in self.registry.resources():
            if row["name"] == resource_name and row["branch"] == branch:
                import json

                try:
                    return int(json.loads(row["meta"] or "{}").get("port"))
                except (ValueError, TypeError):
                    break
        start = 41000 + (hash(branch) % 400)
        for offset in range(1000):
            port = 41000 + (start - 41000 + offset) % 1000
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
                    sock.bind(("127.0.0.1", port))
            except OSError:
                continue
            try:
                self.registry.acquire_resource(resource_name, branch, 86400, {"port": port})
            except LeaseBusy:
                continue
            return port
        raise BusyError("无可用端口（41000–41999）")

    def tmpdir(self, branch: str) -> Path:
        path = self.paths.tmp / branch
        path.mkdir(parents=True, exist_ok=True)
        return path

    def register_proc(self, branch: str, pid: int, argv: str) -> None:
        self.registry.register_proc(branch, pid, argv)
        self._emit("proc.start", branch=branch, pid=pid, argv=argv)

    def unregister_proc(self, pid: int) -> None:
        self.registry.unregister_proc(pid)
        self._emit("proc.exit", pid=pid)

    def release_branch(self, branch: str) -> None:
        import signal
        import subprocess
        import sys

        for proc in self.registry.procs():
            if proc["branch"] != branch:
                continue
            pid = int(proc["pid"])
            try:
                if sys.platform == "win32":
                    subprocess.run(
                        ["taskkill", "/T", "/F", "/PID", str(pid)],
                        capture_output=True,
                        timeout=10,
                    )
                else:
                    os.killpg(os.getpgid(pid), signal.SIGKILL)
            except (OSError, subprocess.SubprocessError):
                pass
            self.registry.unregister_proc(pid)
        for lease in self.registry.leases():
            if lease["branch"] == branch:
                self.registry.release_lease(lease["path"], branch)
        for resource in self.registry.resources():
            if resource["branch"] == branch:
                self.registry.release_resource(resource["name"], branch)
        self._emit("branch.released", branch=branch)

    def close(self) -> None:
        self.registry.close()
