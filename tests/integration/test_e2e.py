from __future__ import annotations

import pytest

from extractme.case import create_case
from extractme.config.loader import load_case
from extractme.orchestration.orchestrator import Orchestrator
from extractme.providers.demo import demo_registry


@pytest.mark.asyncio
async def test_end_to_end_fake_case(tmp_path):
    paths = create_case(tmp_path, "CASE-2026-030", goal="find intrusion artifacts")
    evidence_file = tmp_path / "sample.log"
    evidence_file.write_text("2026-12-03 10:00:00 login failure\n", encoding="utf-8")
    _, config = load_case(paths.root)
    config, providers = demo_registry(config)
    orch = Orchestrator(paths.root, config=config, providers=providers, auto_confirm=True)
    record = orch.evidence.add(evidence_file, note="sample")
    assert record.id == "E001"
    result = await orch.run("find intrusion artifacts", auto_report=True)
    assert result.error is None
    assert result.nodes_total >= 3
    assert result.committed >= 3
    assert result.report_paths
    report = (paths.root / result.report_paths[0]).read_text(encoding="utf-8")
    assert "CASE-2026-030" in report
    assert "E001" in report
    assert orch.ledger.verify().ok
    verify = orch.evidence.verify("E001", full=True)
    assert verify["ok"]
    orch.close()


@pytest.mark.asyncio
async def test_end_to_end_branch_prune_rollback(tmp_path):
    paths = create_case(tmp_path, "CASE-2026-031", goal="branch test")
    _, config = load_case(paths.root)
    config, providers = demo_registry(config)
    orch = Orchestrator(paths.root, config=config, providers=providers, auto_confirm=True)
    await orch.ensure_plan("branch test")
    root = orch.tree.get(orch.tree.root)
    assert len(root.children) == 1, "plan steps must be chained, not flat siblings"
    chain = []
    current = orch.tree.children_of(root.id)[0]
    while current is not None:
        chain.append(current.id)
        children = orch.tree.children_of(current.id)
        current = children[0] if children else None
    assert len(chain) >= 2
    first = orch.tree.children_of(root.id)[0]
    branch = orch.tree.add_branch(first.id, hypothesis="alternate", budget_tokens=30000)
    # A branch can be pruned when another live sibling remains.
    from extractme.orchestration.tree_ops import PruneOp, ReviewPayload

    review = ReviewPayload(
        review_id=orch.tree.next_review_id(),
        tree_revision=orch.tree.revision,
        ops=[PruneOp(node=branch.id, reason="test")],
    )
    orch.ops.apply(review)
    assert orch.tree.get(branch.id).pruned
    # Rollback uses the workspace checkpoint, never overwriting another branch.
    orch.workspace.write_text(first.branch, "notes/e2e.md", "v1\n", base_version=0)
    ckpt = orch.workspace.checkpoint(first.branch, "e2e")
    orch.workspace.write_text(first.branch, "notes/e2e.md", "v2\n", base_version=1)
    report = orch.workspace.restore(first.branch, ckpt.id)
    assert report.restored
    orch.close()
