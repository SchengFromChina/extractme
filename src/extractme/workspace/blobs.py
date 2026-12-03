"""Content-addressed blob store (SHA-256) with atomic writes."""

from __future__ import annotations

import hashlib
import os
import tempfile
import time
from pathlib import Path


class BlobStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def path_for(self, sha256: str) -> Path:
        return self.root / sha256[:2] / sha256

    def exists(self, sha256: str) -> bool:
        return self.path_for(sha256).is_file()

    def put_bytes(self, data: bytes) -> str:
        sha = hashlib.sha256(data).hexdigest()
        target = self.path_for(sha)
        if target.exists():
            return sha
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=".blob-")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        return sha

    def get(self, sha256: str) -> bytes:
        return self.path_for(sha256).read_bytes()

    def size(self, sha256: str) -> int:
        try:
            return self.path_for(sha256).stat().st_size
        except OSError:
            return 0

    def gc_orphans(self, referenced: set[str], *, older_than_days: int = 7) -> int:
        cutoff = time.time() - older_than_days * 86400
        removed = 0
        for prefix in self.root.iterdir():
            if not prefix.is_dir():
                continue
            for blob in prefix.iterdir():
                if blob.name in referenced:
                    continue
                try:
                    if blob.stat().st_mtime < cutoff:
                        blob.unlink()
                        removed += 1
                except OSError:
                    continue
        return removed
