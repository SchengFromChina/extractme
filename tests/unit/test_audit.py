from __future__ import annotations

from extractme.audit.ledger import AuditLedger


def test_audit_chain_and_tamper(tmp_path):
    path = tmp_path / "ledger.jsonl"
    ledger = AuditLedger(path, "CASE-2026-001")
    for index in range(3):
        ledger.append("file.write", f"work/f{index}.md", after={"version": index + 1})
    result = ledger.verify()
    assert result.ok and result.count == 3
    lines = path.read_text(encoding="utf-8").splitlines()
    lines[1] = lines[1].replace("work/f1.md", "work/tampered.md")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    result = ledger.verify()
    assert not result.ok
    assert result.error_seq == 2
