from __future__ import annotations

import pytest

from extractme.workspace.errors import BusyError, PathViolation, StaleWrite, WorkspaceConflict


def test_write_read_version_and_noop(case_env):
    ws = case_env.workspace
    first = ws.write_text("B0", "notes/findings.md", "line1\n", base_version=0)
    assert first.version == 1
    read = ws.read_text("B0", "notes/findings.md")
    assert read.version == 1
    second = ws.write_text("B0", "notes/findings.md", "line1\nline2\n", base_version=read.version)
    assert second.version == 2
    again = ws.write_text("B0", "notes/findings.md", "line1\nline2\n", base_version=second.version)
    assert again.noop
    assert again.version == 2


def test_stale_write_requires_read(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/a.md", "one\n", base_version=0)
    with pytest.raises(StaleWrite):
        ws.write_text("B1", "notes/a.md", "two\n")


def test_lease_busy(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/a.md", "one\n", base_version=0)
    ws.registry.acquire_lease("work/notes/a.md", "B0", 1, 60)
    ws.registry.record_read("B1", "work/notes/a.md", 1)
    with pytest.raises(BusyError):
        ws.write_text("B1", "notes/a.md", "two\n", base_version=1)
    ws.registry.release_lease("work/notes/a.md", "B0")


def test_diff3_auto_merge(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/merge.md", "header\nalpha\n\nbeta\nfooter\n", base_version=0)
    ws.read_text("B0", "notes/merge.md")
    ws.read_text("B1", "notes/merge.md")
    ws.write_text("B1", "notes/merge.md", "header\nalpha\n\nbeta-b1\nfooter\n", base_version=1)
    merged = ws.write_text("B0", "notes/merge.md", "header\nalpha-b0\n\nbeta\nfooter\n", base_version=1)
    assert merged.merged
    content = (case_env.paths.work / "notes/merge.md").read_text(encoding="utf-8")
    assert "alpha-b0" in content and "beta-b1" in content


def test_conflict_quarantine(case_env):
    ws = case_env.workspace
    cfg = case_env.config.model_copy(deep=True)
    cfg.workspace.conflict = "quarantine"
    ws.config = cfg
    ws.write_text("B0", "notes/conflict.md", "same\nold\n", base_version=0)
    ws.read_text("B0", "notes/conflict.md")
    ws.write_text("B1", "notes/conflict.md", "same\nnew\n", base_version=1)
    with pytest.raises(WorkspaceConflict):
        ws.write_text("B0", "notes/conflict.md", "same\nmine\n", base_version=1)
    conflicts = list(case_env.paths.conflicts.rglob("CONFLICT.md"))
    assert conflicts
    assert (case_env.paths.work / "notes/conflict.md").read_text(encoding="utf-8").endswith("new\n")


def test_rollback_restores_only_own_version(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/rb.md", "v1\n", base_version=0)
    ckpt = ws.checkpoint("B0", "after v1")
    ws.write_text("B0", "notes/rb.md", "v2\n", base_version=1)
    report = ws.restore("B0", ckpt.id)
    assert report.restored and not report.quarantined
    assert (case_env.paths.work / "notes/rb.md").read_text(encoding="utf-8") == "v1\n"


def test_rollback_quarantines_other_branch(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/rb2.md", "v1\n", base_version=0)
    ckpt = ws.checkpoint("B0", "after v1")
    ws.write_text("B0", "notes/rb2.md", "v2\n", base_version=1)
    ws.read_text("B1", "notes/rb2.md")
    ws.write_text("B1", "notes/rb2.md", "v3-other\n", base_version=2)
    report = ws.restore("B0", ckpt.id)
    assert report.quarantined
    assert (case_env.paths.work / "notes/rb2.md").read_text(encoding="utf-8") == "v3-other\n"


def test_delta_and_external_write(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/delta.md", "one\n", base_version=0)
    ws.read_text("B0", "notes/delta.md")
    ws.read_text("B1", "notes/delta.md")
    ws.write_text("B1", "notes/delta.md", "one\ntwo\n", base_version=1)
    delta = ws.delta("B0")
    assert any(item.path == "work/notes/delta.md" and item.branch == "B1" for item in delta)

    before = ws.snapshot()
    (case_env.paths.work / "notes/external.md").write_text("outside\n", encoding="utf-8")
    changes = ws.reconcile_external("B0", before)
    assert any(item["path"] == "work/notes/external.md" for item in changes)
    row = ws.registry.file_row("work/notes/external.md")
    assert row["owner_branch"] == "external"


def test_external_change_detected_on_read(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/ext.md", "one\n", base_version=0)
    target = case_env.paths.work / "notes/ext.md"
    target.write_text("changed outside\n", encoding="utf-8")
    read = ws.read_text("B0", "notes/ext.md")
    assert read.version >= 2
    row = ws.registry.file_row("work/notes/ext.md")
    assert row["owner_branch"] == "external"


def test_path_jail(case_env):
    ws = case_env.workspace
    with pytest.raises(PathViolation):
        ws.write_text("B0", "../escape.md", "x", base_version=0)
    with pytest.raises(PathViolation):
        ws.read_text("B0", "C:/Windows/win.ini")


def test_history_and_diff(case_env):
    ws = case_env.workspace
    ws.write_text("B0", "notes/h.md", "one\n", base_version=0)
    ws.write_text("B0", "notes/h.md", "one\ntwo\n", base_version=1)
    history = ws.history("notes/h.md")
    assert [item["version"] for item in history] == [1, 2]
    diff = ws.diff("notes/h.md", 1, 2)
    assert "+two" in diff
