from __future__ import annotations

import pytest

from extractme.orchestration.tree import TreeService
from extractme.orchestration.tree_ops import (
    AddOp,
    PruneOp,
    ReviewPayload,
    SwitchOp,
    TreeOpError,
    TreeOpsService,
)


def _tree(case_env) -> TreeService:
    return TreeService(
        case_env.paths,
        case_env.meta.id,
        case_env.config,
        bus=case_env.bus,
        ledger=case_env.ledger,
        registry=case_env.registry,
    )


def test_tree_add_and_states(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root(goal="x")
    task = tree.add_task(root.id, title="Task", goal="do it")
    assert task.branch == task.id
    assert root.children == [task.id]
    tree.set_state(root.id, "running")
    tree.set_state(task.id, "running")
    tree.set_state(task.id, "committed", final_text="done")
    tree.set_state(root.id, "committed")
    assert tree.get(task.id).state == "committed"
    assert tree.completed()


def test_runnable_waits_for_parent_in_a_chain(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root(goal="chain")
    tree.set_state(root.id, "running")
    first = tree.add_task(root.id, title="first", goal="1")
    second = tree.add_task(first.id, title="second", goal="2")
    third = tree.add_task(second.id, title="third", goal="3")
    assert [node.id for node in tree.runnable()] == [first.id]
    tree.set_state(first.id, "running")
    tree.set_state(first.id, "committed", final_text="ok")
    assert [node.id for node in tree.runnable()] == [second.id]
    tree.set_state(second.id, "running")
    tree.set_state(second.id, "committed", final_text="ok")
    assert [node.id for node in tree.runnable()] == [third.id]


def test_invalid_transition_rejected(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root()
    with pytest.raises(ValueError):
        tree.set_state(root.id, "committed")


def test_add_then_prune_sibling(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root()
    task = tree.add_task(root.id, title="Original", goal="g")
    ops = TreeOpsService(tree, case_env.workspace, case_env.config, bus=case_env.bus, ledger=case_env.ledger)
    review = ReviewPayload(
        review_id="R1",
        tree_revision=tree.revision,
        summary="try alternate",
        ops=[AddOp(parent=root.id, hypothesis="alternate", budget_tokens=30000)],
    )
    result = ops.apply(review)
    assert result.created
    branch = result.created[0]
    assert tree.get(branch).state == "pending"

    review2 = ReviewPayload(
        review_id="R2",
        tree_revision=tree.revision,
        summary="prune original",
        ops=[PruneOp(node=task.id, reason="lower coverage")],
    )
    ops.apply(review2)
    assert tree.get(task.id).pruned
    assert tree.get(task.id).state == "cancelled"


def test_cannot_prune_only_live_branch(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root()
    task = tree.add_task(root.id, title="Only", goal="g")
    ops = TreeOpsService(tree, case_env.workspace, case_env.config)
    review = ReviewPayload(review_id="R1", tree_revision=tree.revision, ops=[PruneOp(node=task.id)])
    errors = ops.validate(review)
    assert any("唯一存活" in error for error in errors)
    with pytest.raises(TreeOpError):
        ops.apply(review)
    assert not tree.get(task.id).pruned


def test_atomic_invalid_batch_changes_nothing(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root()
    task = tree.add_task(root.id, title="Keep", goal="g")
    before = len(tree.nodes)
    ops = TreeOpsService(tree, case_env.workspace, case_env.config)
    review = ReviewPayload(
        review_id="R1",
        tree_revision=tree.revision,
        ops=[AddOp(parent=root.id, hypothesis="new", budget_tokens=30000), PruneOp(node=root.id)],
    )
    with pytest.raises(TreeOpError):
        ops.apply(review)
    assert len(tree.nodes) == before
    assert not tree.get(task.id).pruned


def test_switch(case_env):
    tree = _tree(case_env)
    root = tree.ensure_root()
    a = tree.add_task(root.id, title="A", goal="a")
    b = tree.add_task(root.id, title="B", goal="b")
    for node, score in ((a, 0.4), (b, 0.8)):
        tree.set_state(node.id, "running")
        tree.set_state(node.id, "committed")
        tree.update(node.id, score=score)
    ops = TreeOpsService(tree, case_env.workspace, case_env.config, bus=case_env.bus)
    review = ReviewPayload(
        review_id="R1",
        tree_revision=tree.revision,
        summary="B wins",
        scores={a.id: 0.4, b.id: 0.8},
        ops=[SwitchOp(from_node=a.id, to=b.id, reason="higher score")],
    )
    ops.apply(review)
    assert tree.get(a.id).state == "superseded"
    assert tree.get(b.id).score == 0.8
    assert any(edge["kind"] == "switch" for edge in tree.edges)
