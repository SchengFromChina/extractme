"""SQLite registry: file versions, reads, leases, resources, processes,
checkpoints and evidence metadata (DESIGN.md §6.2).

One connection per Registry, serialized by a re-entrant lock.  WAL allows a
second process (e.g. ``extractme mcp serve``) to read while the main process
writes; all write transactions use ``BEGIN IMMEDIATE`` with a busy timeout.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from ..ids import utcnow, utcnow_iso

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS meta(
  key TEXT PRIMARY KEY,
  value TEXT
);
CREATE TABLE IF NOT EXISTS files(
  path TEXT PRIMARY KEY,
  version INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  owner_branch TEXT,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  path TEXT NOT NULL,
  version INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  branch TEXT NOT NULL,
  intent TEXT,
  created_at TEXT NOT NULL,
  UNIQUE(path, version)
);
CREATE INDEX IF NOT EXISTS idx_versions_path ON versions(path, version);
CREATE INDEX IF NOT EXISTS idx_versions_created ON versions(created_at);
CREATE INDEX IF NOT EXISTS idx_versions_branch ON versions(branch);
CREATE TABLE IF NOT EXISTS reads(
  branch TEXT NOT NULL,
  path TEXT NOT NULL,
  version_seen INTEGER NOT NULL,
  read_at TEXT NOT NULL,
  PRIMARY KEY(branch, path)
);
CREATE TABLE IF NOT EXISTS leases(
  path TEXT PRIMARY KEY,
  branch TEXT NOT NULL,
  base_version INTEGER NOT NULL,
  mode TEXT NOT NULL,
  acquired_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  heartbeat_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS resources(
  name TEXT PRIMARY KEY,
  branch TEXT NOT NULL,
  ttl_sec INTEGER NOT NULL,
  meta TEXT,
  acquired_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS procs(
  branch TEXT NOT NULL,
  pid INTEGER NOT NULL,
  argv TEXT,
  started_at TEXT NOT NULL,
  PRIMARY KEY(branch, pid)
);
CREATE TABLE IF NOT EXISTS checkpoints(
  id TEXT PRIMARY KEY,
  branch TEXT NOT NULL,
  label TEXT,
  created_at TEXT NOT NULL,
  tree_revision INTEGER,
  meta TEXT
);
CREATE TABLE IF NOT EXISTS checkpoint_files(
  checkpoint_id TEXT NOT NULL,
  path TEXT NOT NULL,
  version INTEGER NOT NULL,
  sha256 TEXT NOT NULL,
  PRIMARY KEY(checkpoint_id, path)
);
CREATE TABLE IF NOT EXISTS evidence(
  id TEXT PRIMARY KEY,
  path TEXT NOT NULL UNIQUE,
  access_path TEXT,
  sha256 TEXT NOT NULL,
  size INTEGER NOT NULL,
  mtime_ns INTEGER NOT NULL,
  kind TEXT,
  note TEXT,
  source TEXT,
  added_at TEXT NOT NULL,
  verified_at TEXT
);
CREATE TABLE IF NOT EXISTS reviews(
  id TEXT PRIMARY KEY,
  created_at TEXT NOT NULL,
  tree_revision INTEGER,
  payload TEXT
);
"""


class Registry:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path), timeout=15, isolation_level=None, check_same_thread=False
        )
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA busy_timeout=15000")
        self._conn.executescript(SCHEMA)
        self._migrate()
        self._conn.commit()

    def _migrate(self) -> None:
        """Additive migrations for cases created by older builds."""

        columns = {
            str(row["name"])
            for row in self._conn.execute("PRAGMA table_info(evidence)").fetchall()
        }
        if "access_path" not in columns:
            self._conn.execute("ALTER TABLE evidence ADD COLUMN access_path TEXT")

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except Exception:
                pass

    def __enter__(self) -> Registry:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------- meta
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )

    def bump(self, key: str) -> int:
        with self.tx() as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            value = int(row["value"]) + 1 if row else 1
            conn.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )
        return value

    def counter(self, key: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return int(row["value"]) if row else 0

    # ------------------------------------------------------------ files
    def file_row(self, path: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM files WHERE path=?", (path,)).fetchone()

    def file_version(self, path: str) -> int:
        row = self.file_row(path)
        return int(row["version"]) if row else 0

    def all_files(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute("SELECT * FROM files ORDER BY path"))

    def upsert_file(
        self,
        conn: sqlite3.Connection,
        path: str,
        version: int,
        sha256: str,
        size: int,
        mtime_ns: int,
        branch: str,
    ) -> None:
        conn.execute(
            """INSERT INTO files(path,version,sha256,size,mtime_ns,owner_branch,updated_at)
               VALUES(?,?,?,?,?,?,?)
               ON CONFLICT(path) DO UPDATE SET version=excluded.version, sha256=excluded.sha256,
                 size=excluded.size, mtime_ns=excluded.mtime_ns, owner_branch=excluded.owner_branch,
                 updated_at=excluded.updated_at""",
            (path, version, sha256, size, mtime_ns, branch, utcnow_iso()),
        )

    def add_version(
        self,
        conn: sqlite3.Connection,
        path: str,
        version: int,
        sha256: str,
        branch: str,
        intent: str | None,
    ) -> None:
        conn.execute(
            "INSERT INTO versions(path,version,sha256,branch,intent,created_at) VALUES(?,?,?,?,?,?)",
            (path, version, sha256, branch, intent, utcnow_iso()),
        )

    def versions_for(self, path: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM versions WHERE path=? ORDER BY version", (path,)
                )
            )

    def version_row(self, path: str, version: int) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM versions WHERE path=? AND version=?", (path, version)
            ).fetchone()

    def latest_version_for_branch(self, path: str, branch: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM versions WHERE path=? AND branch=? ORDER BY version DESC LIMIT 1",
                (path, branch),
            ).fetchone()

    def touched_paths(self, branch: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    """SELECT v.path, MAX(v.version) AS version, v.sha256
                       FROM versions v WHERE v.branch=? GROUP BY v.path ORDER BY v.path""",
                    (branch,),
                )
            )

    def recent_versions(self, since: str, exclude_branch: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    """SELECT * FROM versions WHERE created_at >= ? AND branch != ?
                       ORDER BY created_at""",
                    (since, exclude_branch),
                )
            )

    # ------------------------------------------------------------ reads
    def record_read(self, branch: str, path: str, version_seen: int) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO reads(branch,path,version_seen,read_at) VALUES(?,?,?,?)
                   ON CONFLICT(branch,path) DO UPDATE SET version_seen=excluded.version_seen,
                     read_at=excluded.read_at""",
                (branch, path, version_seen, utcnow_iso()),
            )

    def read_row(self, branch: str, path: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM reads WHERE branch=? AND path=?", (branch, path)
            ).fetchone()

    def reads_for(self, branch: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute("SELECT * FROM reads WHERE branch=?", (branch,)))

    # ----------------------------------------------------------- leases
    def lease(self, path: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM leases WHERE path=?", (path,)).fetchone()

    def active_lease(self, path: str) -> sqlite3.Row | None:
        row = self.lease(path)
        if row is None:
            return None
        if row["expires_at"] <= utcnow_iso():
            return None
        return row

    def acquire_lease(self, path: str, branch: str, base_version: int, ttl_sec: int) -> None:
        now = utcnow()
        expires = (now + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds").replace("+00:00", "Z")
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM leases WHERE path=?", (path,)).fetchone()
            if row and row["branch"] != branch and row["expires_at"] > utcnow_iso():
                raise LeaseBusy(row["branch"], row["expires_at"])
            conn.execute(
                """INSERT INTO leases(path,branch,base_version,mode,acquired_at,expires_at,heartbeat_at)
                   VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(path) DO UPDATE SET branch=excluded.branch, base_version=excluded.base_version,
                     acquired_at=excluded.acquired_at, expires_at=excluded.expires_at,
                     heartbeat_at=excluded.heartbeat_at""",
                (path, branch, base_version, "write", utcnow_iso(), expires, utcnow_iso()),
            )

    def heartbeat(self, path: str, branch: str, ttl_sec: int) -> bool:
        expires = (
            (utcnow() + timedelta(seconds=ttl_sec)).isoformat(timespec="seconds").replace("+00:00", "Z")
        )
        with self.tx() as conn:
            cur = conn.execute(
                "UPDATE leases SET heartbeat_at=?, expires_at=? WHERE path=? AND branch=?",
                (utcnow_iso(), expires, path, branch),
            )
            return cur.rowcount > 0

    def release_lease(self, path: str, branch: str | None = None) -> None:
        with self.tx() as conn:
            if branch is None:
                conn.execute("DELETE FROM leases WHERE path=?", (path,))
            else:
                conn.execute("DELETE FROM leases WHERE path=? AND branch=?", (path, branch))

    def leases(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute("SELECT * FROM leases ORDER BY path"))

    def expire_leases(self) -> int:
        with self.tx() as conn:
            cur = conn.execute("DELETE FROM leases WHERE expires_at <= ?", (utcnow_iso(),))
            return cur.rowcount

    # --------------------------------------------------------- resources
    def acquire_resource(self, name: str, branch: str, ttl_sec: int, meta: dict[str, Any] | None = None) -> None:
        with self.tx() as conn:
            row = conn.execute("SELECT * FROM resources WHERE name=?", (name,)).fetchone()
            if row and row["branch"] != branch:
                raise LeaseBusy(row["branch"], "")
            conn.execute(
                """INSERT INTO resources(name,branch,ttl_sec,meta,acquired_at) VALUES(?,?,?,?,?)
                   ON CONFLICT(name) DO UPDATE SET branch=excluded.branch, ttl_sec=excluded.ttl_sec,
                     meta=excluded.meta, acquired_at=excluded.acquired_at""",
                (name, branch, ttl_sec, json.dumps(meta or {}, ensure_ascii=False), utcnow_iso()),
            )

    def release_resource(self, name: str, branch: str | None = None) -> None:
        with self.tx() as conn:
            if branch is None:
                conn.execute("DELETE FROM resources WHERE name=?", (name,))
            else:
                conn.execute("DELETE FROM resources WHERE name=? AND branch=?", (name, branch))

    def resources(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute("SELECT * FROM resources ORDER BY name"))

    # ------------------------------------------------------------- procs
    def register_proc(self, branch: str, pid: int, argv: str) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO procs(branch,pid,argv,started_at) VALUES(?,?,?,?)",
                (branch, pid, argv, utcnow_iso()),
            )

    def unregister_proc(self, pid: int) -> None:
        with self.tx() as conn:
            conn.execute("DELETE FROM procs WHERE pid=?", (pid,))

    def procs(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute("SELECT * FROM procs ORDER BY started_at"))

    # ------------------------------------------------------- checkpoints
    def create_checkpoint(
        self,
        checkpoint_id: str,
        branch: str,
        label: str,
        tree_revision: int | None,
        files: list[tuple[str, int, str]],
        meta: dict[str, Any] | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO checkpoints(id,branch,label,created_at,tree_revision,meta) VALUES(?,?,?,?,?,?)",
                (checkpoint_id, branch, label, utcnow_iso(), tree_revision, json.dumps(meta or {})),
            )
            for path, version, sha in files:
                conn.execute(
                    "INSERT OR REPLACE INTO checkpoint_files(checkpoint_id,path,version,sha256) VALUES(?,?,?,?)",
                    (checkpoint_id, path, version, sha),
                )

    def checkpoint(self, checkpoint_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM checkpoints WHERE id=?", (checkpoint_id,)
            ).fetchone()

    def checkpoint_files(self, checkpoint_id: str) -> list[sqlite3.Row]:
        with self._lock:
            return list(
                self._conn.execute(
                    "SELECT * FROM checkpoint_files WHERE checkpoint_id=? ORDER BY path",
                    (checkpoint_id,),
                )
            )

    def checkpoints(self, branch: str | None = None) -> list[sqlite3.Row]:
        with self._lock:
            if branch:
                return list(
                    self._conn.execute(
                        "SELECT * FROM checkpoints WHERE branch=? ORDER BY created_at DESC", (branch,)
                    )
                )
            return list(self._conn.execute("SELECT * FROM checkpoints ORDER BY created_at DESC"))

    # ---------------------------------------------------------- evidence
    def add_evidence(
        self,
        evidence_id: str,
        path: str,
        sha256: str,
        size: int,
        mtime_ns: int,
        kind: str,
        note: str,
        source: str,
        access_path: str | None = None,
    ) -> None:
        with self.tx() as conn:
            conn.execute(
                """INSERT INTO evidence(
                     id,path,access_path,sha256,size,mtime_ns,kind,note,source,added_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?)""",
                (
                    evidence_id,
                    path,
                    access_path,
                    sha256,
                    size,
                    mtime_ns,
                    kind,
                    note,
                    source,
                    utcnow_iso(),
                ),
            )

    def evidence_by_id(self, evidence_id: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM evidence WHERE id=?", (evidence_id,)).fetchone()

    def evidence_by_path(self, path: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute("SELECT * FROM evidence WHERE path=?", (path,)).fetchone()

    def evidence_by_access_path(self, path: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM evidence WHERE access_path=?", (path,)
            ).fetchone()

    def evidence_by_source(self, source: str) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(
                "SELECT * FROM evidence WHERE source=?", (source,)
            ).fetchone()

    def evidence_list(self) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute("SELECT * FROM evidence ORDER BY id"))

    def mark_evidence_verified(self, evidence_id: str) -> None:
        with self.tx() as conn:
            conn.execute("UPDATE evidence SET verified_at=? WHERE id=?", (utcnow_iso(), evidence_id))

    # ----------------------------------------------------------- reviews
    def add_review(self, review_id: str, revision: int, payload: dict[str, Any]) -> None:
        with self.tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO reviews(id,created_at,tree_revision,payload) VALUES(?,?,?,?)",
                (review_id, utcnow_iso(), revision, json.dumps(payload, ensure_ascii=False)),
            )


class LeaseBusy(RuntimeError):
    def __init__(self, owner: str, expires: str):
        super().__init__(f"文件被分支 {owner} 持有租约（到期 {expires or '未知'}）")
        self.owner = owner
        self.expires = expires
