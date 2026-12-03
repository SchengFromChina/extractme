"""Review operations: validated, atomic add/prune/rollback/switch (DESIGN.md §5.4–5.9)."""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ..config.schema import AppConfig
from ..events import EventBus
from ..workspace.service import WorkspaceService
from .tree import TreeNode, TreeService

MIN_BRANCH_BUDGET = 20_000


class AddOp(BaseModel):
    op: Literal["add"] = "add"
    parent: str
    count: int = Field(1, ge=1, le=3)
    hypothesis: str = ""
    budget_tokens: int = Field(40_000, ge=MIN_BRANCH_BUDGET)


class PruneOp(BaseModel):
    op: Literal["prune"] = "prune"
    node: str
    reason: str = ""
    keep_artifacts: bool = True


class RollbackOp(BaseModel):
    op: Literal["rollback"] = "rollback"
    node: str
    to: str
    mode: Literal["surgical", "fork"] = "surgical"


class SwitchOp(BaseModel):
    model_config = ConfigDict(populate_by_name=True)
    op: Literal["switch"] = "switch"
    from_node: str = Field(alias="from")
    to: str
    reason: str = ""


class NoteOp(BaseModel):
    op: Literal["note"] = "note"
    text: str


TreeOp = Annotated[AddOp | PruneOp | RollbackOp | SwitchOp | NoteOp, Field(discriminator="op")]


class ReviewPayload(BaseModel):
    review_id: str = ""
    tree_revision: int = 0
    summary: str = ""
    evidence: list[str] = Field(default_factory=list)
    scores: dict[str, float] = Field(default_factory=dict)
    ops: list[TreeOp] = Field(default_factory=list)


class TreeOpError(RuntimeError):
    def __init__(self, errors: list[str]):
        super().__init__("; ".join(errors))
        self.errors = errors


@dataclass(slots=True)
class ApplyResult:
    review_id: str
    applied: list[dict[str, Any]] = field(default_factory=list)
    created: list[str] = field(default_factory=list)
    rollback_reports: list[dict[str, Any]] = field(default_factory=list)
    revision: int = 0


class TreeOpsService:
    def __init__(
        self,
        tree: TreeService,
        workspace: WorkspaceService,
        config: AppConfig,
        *,
        bus: EventBus | None = None,
        ledger: Any = None,
    ):
        self.tree = tree
        self.workspace = workspace
        self.config = config
        self.bus = bus
        self.ledger = ledger

    # ------------------------------------------------------------ validate
    def validate(self, review: ReviewPayload) -> list[str]:
        errors: list[str] = []
        if review.tree_revision not in (0, self.tree.revision):
            errors.append(
                f"review.tree_revision={review.tree_revision} 已过期（当前 {self.tree.revision}）"
            )
        cfg = self.config.branches
        working: dict[str, TreeNode] = dict(self.tree.nodes)
        added: dict[str, TreeNode] = {}
        pruned: set[str] = {node_id for node_id, node in working.items() if node.pruned}
        live_count = len(
            [
                n
                for n in working.values()
                if n.role != "planner" and not n.pruned and n.state not in {"cancelled", "superseded"}
            ]
        )
        parent_children: dict[str, int] = {}
        for node in working.values():
            if node.parent:
                parent_children[node.parent] = parent_children.get(node.parent, 0) + 1
        for index, op in enumerate(review.ops):
            prefix = f"ops[{index}] {op.op}"
            if isinstance(op, AddOp):
                parent = working.get(op.parent)
                if parent is None:
                    errors.append(f"{prefix}: 父节点不存在 {op.parent}")
                    continue
                depth = self.tree.depth_of(op.parent) + 1
                if depth > cfg.max_depth:
                    errors.append(f"{prefix}: 超过最大深度 {cfg.max_depth}")
                if parent_children.get(op.parent, 0) + op.count > cfg.max_fanout:
                    errors.append(f"{prefix}: 超过扇出上限 {cfg.max_fanout}")
                if live_count + op.count > cfg.max_live:
                    errors.append(f"{prefix}: 超过存活分支上限 {cfg.max_live}")
                remaining = parent.budget_tokens - parent.spent_tokens
                if op.budget_tokens > remaining:
                    errors.append(f"{prefix}: 父节点剩余预算不足（{remaining} < {op.budget_tokens}）")
                if op.budget_tokens < MIN_BRANCH_BUDGET:
                    errors.append(f"{prefix}: 分支预算低于 {MIN_BRANCH_BUDGET}")
                for _n in range(op.count):
                    new_id = self._next_branch_id(op.parent, parent_children, added)
                    node = TreeNode(
                        id=new_id,
                        parent=op.parent,
                        title=f"分支：{op.hypothesis[:40] or 'alternate'}",
                        goal=op.hypothesis,
                        state="pending",
                        branch=new_id,
                        budget_tokens=op.budget_tokens,
                        hypothesis=op.hypothesis,
                    )
                    working[new_id] = node
                    added[new_id] = node
                    parent_children[op.parent] = parent_children.get(op.parent, 0) + 1
                    live_count += 1
            elif isinstance(op, PruneOp):
                prune_node = working.get(op.node)
                if prune_node is None:
                    errors.append(f"{prefix}: 节点不存在 {op.node}")
                    continue
                if op.node == self.tree.root:
                    errors.append(f"{prefix}: 不能剪枝根节点")
                    continue
                if prune_node.pruned:
                    errors.append(f"{prefix}: 节点已剪枝 {op.node}")
                    continue
                parent_node = working.get(prune_node.parent) if prune_node.parent else None
                siblings = [
                    child
                    for child in (parent_node.children if parent_node else [])
                    if child != op.node and child not in pruned and working.get(child) and not working[child].pruned
                ]
                if prune_node.parent:
                    siblings += [nid for nid, n in added.items() if n.parent == prune_node.parent and nid not in pruned]
                parent_worker = bool(parent_node and parent_node.role != "planner")
                if not siblings and not parent_worker:
                    errors.append(f"{prefix}: 不能剪枝唯一存活分支 {op.node}（需先 add 新分支）")
                for nid in [op.node, *self._descendants(op.node, working)]:
                    pruned.add(nid)
                    live_count -= 1
            elif isinstance(op, RollbackOp):
                rollback_node = working.get(op.node)
                if rollback_node is None:
                    errors.append(f"{prefix}: 节点不存在 {op.node}")
                    continue
                ckpt = self.workspace.registry.checkpoint(op.to)
                if ckpt is None:
                    errors.append(f"{prefix}: 检查点不存在 {op.to}")
                elif ckpt["branch"] != rollback_node.branch:
                    errors.append(f"{prefix}: 检查点 {op.to} 属于 {ckpt['branch']}，不是 {rollback_node.branch}")
                if op.mode == "fork":
                    errors.append(f"{prefix}: fork 模式尚未实现；请使用 surgical")
            elif isinstance(op, SwitchOp):
                from_node = working.get(op.from_node)
                to_node = working.get(op.to)
                if from_node is None or to_node is None:
                    errors.append(f"{prefix}: switch 节点不存在 {op.from_node} -> {op.to}")
                    continue
                if op.from_node == op.to:
                    errors.append(f"{prefix}: switch 源与目标相同")
                    continue
                if from_node.pruned or to_node.pruned:
                    errors.append(f"{prefix}: 不能切换到已剪枝分支")
                if from_node.state not in {"running", "committed", "evaluating", "paused", "superseded"}:
                    errors.append(f"{prefix}: 分支 {op.from_node} 当前状态 {from_node.state} 不能切换")
                switches = sum(
                    1
                    for edge in self.tree.edges
                    if edge.get("kind") == "switch" and edge.get("from") == op.from_node
                )
                if switches >= cfg.max_switches:
                    errors.append(f"{prefix}: 超过最大切换次数 {cfg.max_switches}")
            elif isinstance(op, NoteOp) and not op.text.strip():
                errors.append(f"{prefix}: note 文本为空")
        return errors

    @staticmethod
    def _descendants(node_id: str, nodes: dict[str, TreeNode]) -> list[str]:
        out: list[str] = []
        stack = list(nodes[node_id].children) if node_id in nodes else []
        while stack:
            child = stack.pop(0)
            if child in nodes:
                out.append(child)
                stack.extend(nodes[child].children)
        return out

    def _next_branch_id(self, parent_id: str, counts: dict[str, int], added: dict[str, TreeNode]) -> str:
        existing = {
            child
            for child in self.tree.nodes.get(parent_id, TreeNode(id=parent_id)).children
        } | {nid for nid, node in added.items() if node.parent == parent_id}
        index = 1
        while f"{parent_id}-B{index}" in existing:
            index += 1
        return f"{parent_id}-B{index}"

    # --------------------------------------------------------------- apply
    def apply(self, review: ReviewPayload) -> ApplyResult:
        errors = self.validate(review)
        if errors:
            raise TreeOpError(errors)
        result = ApplyResult(review_id=review.review_id or self.tree.next_review_id())
        for _index, op in enumerate(review.ops):
            if isinstance(op, AddOp):
                for _ in range(op.count):
                    node = self.tree.add_branch(
                        op.parent,
                        hypothesis=op.hypothesis,
                        budget_tokens=op.budget_tokens,
                        title=f"分支：{op.hypothesis[:40] or 'alternate'}",
                    )
                    result.created.append(node.id)
                    result.applied.append({"op": "add", "node": node.id, "parent": op.parent})
            elif isinstance(op, PruneOp):
                self._prune(op, review.review_id)
                result.applied.append({"op": "prune", "node": op.node, "reason": op.reason})
            elif isinstance(op, RollbackOp):
                report = self.workspace.restore(self.tree.get(op.node).branch, op.to)
                self.tree.set_state(op.node, "rolled_back", action=f"回退到 {op.to}")
                result.rollback_reports.append(
                    {
                        "node": op.node,
                        "checkpoint": op.to,
                        "restored": report.restored,
                        "quarantined": report.quarantined,
                    }
                )
                result.applied.append(
                    {
                        "op": "rollback",
                        "node": op.node,
                        "to": op.to,
                        "restored": len(report.restored),
                        "quarantined": len(report.quarantined),
                    }
                )
            elif isinstance(op, SwitchOp):
                self.tree.set_state(op.from_node, "superseded", action=f"切换到 {op.to}")
                if self.tree.get(op.to).state in {"pending", "paused"}:
                    self.tree.set_state(op.to, "running", action="胜出分支")
                self.tree.edges.append(
                    {
                        "from": op.from_node,
                        "to": op.to,
                        "kind": "switch",
                        "state": "active",
                        "reason": op.reason,
                    }
                )
                self.tree.save()
                result.applied.append({"op": "switch", "from": op.from_node, "to": op.to})
            elif isinstance(op, NoteOp):
                self.tree.note(op.text)
                result.applied.append({"op": "note", "text": op.text})
        for node_id, score in review.scores.items():
            if node_id in self.tree.nodes:
                node = self.tree.nodes[node_id]
                node.score = max(0.0, min(1.0, float(score)))
                node.scores = {"overall": node.score}
        self.tree.update(
            self.tree.root,
            review_notes=review.summary,
        ) if self.tree.root else None
        self.tree.registry.add_review(result.review_id, self.tree.revision, review.model_dump(by_alias=True))
        result.revision = self.tree.save()
        if self.bus is not None:
            self.bus.emit(
                "review.applied",
                {
                    "review_id": result.review_id,
                    "ops": result.applied,
                    "created": result.created,
                    "revision": result.revision,
                },
                actor={"type": "reviewer", "id": result.review_id},
            )
        if self.ledger is not None:
            self.ledger.append(
                "review.apply",
                result.review_id,
                actor={"type": "reviewer", "id": result.review_id},
                after={"revision": result.revision, "created": result.created},
                detail={"ops": [op.model_dump(by_alias=True) for op in review.ops]},
            )
        return result

    def _prune(self, op: PruneOp, review_id: str) -> None:
        node = self.tree.get(op.node)
        targets = [node, *self.tree.descendants(op.node)]
        if op.keep_artifacts:
            dest_root = self.workspace.paths.pruned / node.id
            dest_root.mkdir(parents=True, exist_ok=True)
            for target in targets:
                for artifact in target.artifacts:
                    rel = artifact.get("path")
                    if not rel:
                        continue
                    source = self.workspace.paths.root / rel
                    if source.is_file():
                        dest = dest_root / rel.replace("work/", "")
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        try:
                            shutil.copy2(source, dest)
                        except OSError:
                            pass
        for target in targets:
            self.workspace.release_branch(target.branch)
            if target.state not in {"cancelled", "committed", "failed"}:
                try:
                    self.tree.set_state(target.id, "cancelled", action="已剪枝")
                except ValueError:
                    pass
            target.pruned = True
            for edge in self.tree.edges:
                if edge.get("to") == target.id:
                    edge["state"] = "pruned"
        self.tree.save()
        if self.bus is not None:
            self.bus.emit(
                "branch.pruned",
                {"node": op.node, "reason": op.reason, "review_id": review_id, "artifacts_kept": op.keep_artifacts},
                actor={"type": "reviewer", "id": review_id},
                level="warning",
            )
