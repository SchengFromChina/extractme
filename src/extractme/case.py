"""Case directory layout and lifecycle (DESIGN.md §6.1)."""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import tomli_w

from .config.schema import CaseMeta
from .ids import utcnow_iso

CASE_ID_RE = re.compile(r"^CASE-\d{4}-\d{3,}$")

WORK_SUBDIRS = ("notes", "scripts", "exports", "artifacts")
META_SUBDIRS = ("objects", "tmp", "tools", "checkpoints")


@dataclass(frozen=True, slots=True)
class CasePaths:
    root: Path

    @property
    def case_toml(self) -> Path:
        return self.root / "case.toml"

    @property
    def evidence(self) -> Path:
        return self.root / "evidence"

    @property
    def hashes(self) -> Path:
        return self.root / "hashes.sha256"

    @property
    def work(self) -> Path:
        return self.root / "work"

    @property
    def meta(self) -> Path:
        return self.root / ".extractme"

    @property
    def registry_db(self) -> Path:
        return self.meta / "registry.db"

    @property
    def objects(self) -> Path:
        return self.meta / "objects"

    @property
    def tree_json(self) -> Path:
        return self.meta / "tree.json"

    @property
    def events_jsonl(self) -> Path:
        return self.meta / "events.jsonl"

    @property
    def tmp(self) -> Path:
        return self.meta / "tmp"

    @property
    def tools_dir(self) -> Path:
        return self.meta / "tools"

    @property
    def conflicts(self) -> Path:
        return self.work / ".conflicts"

    @property
    def pruned(self) -> Path:
        return self.work / ".pruned"

    @property
    def tool_output(self) -> Path:
        return self.work / ".tool-output"

    @property
    def audit(self) -> Path:
        return self.root / "audit"

    @property
    def ledger(self) -> Path:
        return self.audit / "ledger.jsonl"

    @property
    def reports(self) -> Path:
        return self.root / "reports"

    def ensure(self) -> CasePaths:
        for path in (
            self.root,
            self.evidence,
            self.work,
            self.meta,
            self.objects,
            self.tmp,
            self.tools_dir,
            self.audit,
            self.reports,
            self.conflicts,
            self.pruned,
            self.tool_output,
        ):
            path.mkdir(parents=True, exist_ok=True)
        for name in WORK_SUBDIRS:
            (self.work / name).mkdir(exist_ok=True)
        (self.work / "exports" / "B0").mkdir(parents=True, exist_ok=True)
        if not self.hashes.exists():
            self.hashes.write_text("", encoding="utf-8")
        return self

    @classmethod
    def open(cls, case_dir: Path | str) -> CasePaths:
        root = Path(case_dir).expanduser().resolve()
        if root.is_file():
            root = root.parent
        if not (root / "case.toml").exists():
            raise FileNotFoundError(f"不是有效案件目录（缺少 case.toml）: {root}")
        return cls(root)


def create_case(
    base_dir: Path,
    case_id: str,
    *,
    examiner: str = "",
    timezone: str = "UTC",
    description: str = "",
    goal: str = "",
) -> CasePaths:
    if not CASE_ID_RE.match(case_id):
        raise ValueError("案件 ID 必须形如 CASE-YYYY-NNN")
    root = (Path(base_dir) / case_id).resolve()
    if root.exists() and any(root.iterdir()):
        raise FileExistsError(f"案件目录已存在且非空: {root}")
    paths = CasePaths(root).ensure()
    meta = CaseMeta(
        id=case_id,
        name=case_id,
        examiner=examiner,
        timezone=timezone,
        created_at=utcnow_iso(),
        description=description,
        goal=goal,
    )
    data = {"case": meta.model_dump(mode="json", exclude_none=True)}
    with paths.case_toml.open("wb") as fh:
        tomli_w.dump(data, fh)
    # Create registry eagerly so IDs and leases work before the first run.
    from .workspace.registry import Registry

    Registry(paths.registry_db).close()
    return paths


def list_cases(base_dir: Path) -> list[CasePaths]:
    base = Path(base_dir)
    if not base.exists():
        return []
    out: list[CasePaths] = []
    for child in sorted(base.iterdir()):
        if child.is_dir() and (child / "case.toml").exists():
            out.append(CasePaths(child.resolve()))
    return out


def next_case_id(base_dir: Path, *, year: int | None = None) -> str:
    """Return the next free ``CASE-YYYY-NNN`` id for a case base directory."""
    base = Path(base_dir)
    year = year or datetime.now().year
    prefix = f"CASE-{year}-"
    highest = 0
    if base.exists():
        for child in base.iterdir():
            if not child.is_dir() or not child.name.startswith(prefix):
                continue
            if CASE_ID_RE.match(child.name):
                try:
                    highest = max(highest, int(child.name.rsplit("-", 1)[1]))
                except ValueError:
                    continue
    return f"{prefix}{highest + 1:03d}"


def archive_case(paths: CasePaths, target: Path) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    return Path(shutil.move(str(paths.root), str(target)))
