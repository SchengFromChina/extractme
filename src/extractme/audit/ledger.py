"""Append-only hash-chained audit ledger (DESIGN.md §7.4)."""

from __future__ import annotations

import hashlib
import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filelock import FileLock

from ..ids import utcnow_iso

GENESIS = "0" * 64
_SECRET_KEYS = {"api_key", "authorization", "password", "token", "secret", "prompt", "content", "output"}


def canonical_json(record: dict[str, Any]) -> bytes:
    return json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def record_hash(record: dict[str, Any]) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(canonical_json(body)).hexdigest()


def _scrub(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: ("<redacted>" if k.lower() in _SECRET_KEYS else _scrub(v)) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


@dataclass(slots=True)
class VerifyResult:
    ok: bool
    count: int
    error: str = ""
    error_seq: int | None = None


class AuditLedger:
    def __init__(self, path: Path, case: str, *, full_content: bool = False):
        self.path = Path(path)
        self.case = case
        self.full_content = full_content
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = FileLock(str(self.path) + ".lock", timeout=30)
        self._thread_lock = threading.RLock()
        if not self.path.exists():
            self.path.touch()

    def _last_record(self) -> tuple[int, str]:
        try:
            with self.path.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                fh.seek(max(0, size - 65536))
                tail = fh.read().decode("utf-8", errors="replace")
            lines = [line for line in tail.splitlines() if line.strip()]
            if not lines:
                return 0, GENESIS
            data = json.loads(lines[-1])
            return int(data.get("seq", 0)), str(data.get("hash", GENESIS))
        except (OSError, json.JSONDecodeError, ValueError):
            return 0, GENESIS

    def append(
        self,
        action: str,
        target: str,
        *,
        actor: dict[str, Any] | None = None,
        before: dict[str, Any] | None = None,
        after: dict[str, Any] | None = None,
        detail: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._thread_lock, self._lock:
            seq, prev_hash = self._last_record()
            record: dict[str, Any] = {
                "seq": seq + 1,
                "ts": utcnow_iso(),
                "case": self.case,
                "actor": actor or {"type": "system", "id": "extractme"},
                "action": action,
                "target": target,
                "before": (before or {}) if self.full_content else _scrub(before or {}),
                "after": (after or {}) if self.full_content else _scrub(after or {}),
                "detail": (detail or {}) if self.full_content else _scrub(detail or {}),
                "prev_hash": prev_hash,
            }
            record["hash"] = record_hash(record)
            line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            with self.path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        return record

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out: list[dict[str, Any]] = []
        with self.path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    out.append(json.loads(line))
                except json.JSONDecodeError as exc:
                    raise ValueError(f"账本 JSON 损坏: {exc}") from exc
        return out

    def tail(self, n: int = 20) -> list[dict[str, Any]]:
        return self.records()[-n:]

    def verify(self) -> VerifyResult:
        prev = GENESIS
        count = 0
        try:
            for line in self.path.read_text(encoding="utf-8", errors="replace").splitlines():
                if not line.strip():
                    continue
                data = json.loads(line)
                count += 1
                if data.get("seq") != count:
                    return VerifyResult(False, count, "seq 不连续", data.get("seq"))
                if data.get("prev_hash") != prev:
                    return VerifyResult(False, count, "prev_hash 断链", data.get("seq"))
                if data.get("hash") != record_hash(data):
                    return VerifyResult(False, count, "记录哈希不匹配", data.get("seq"))
                prev = data["hash"]
        except (json.JSONDecodeError, ValueError) as exc:
            return VerifyResult(False, count, f"账本损坏: {exc}", count + 1)
        return VerifyResult(True, count)

    def digest(self) -> str:
        return self._last_record()[1]
