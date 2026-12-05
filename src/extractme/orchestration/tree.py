"""Case tree model, persistence and state machine (DESIGN.md §5.1–5.2)."""

from __future__ import annotations

import json
import threading
from dataclasses import asdict, dataclass, field
from typing import Any

from ..case import CasePaths
from ..config.schema import AppConfig
from ..events import EventBus
from ..ids import utcnow_iso
from ..workspace.registry import Registry

STATES = {
    "pending",
    "running",
    "paused",
    "evaluating",
    "waiting_input",
    "committed",
    "superseded",
    "rolled_back",
    "failed",
    "cancelled",
    "interrupted",
}

TRANSITIONS: dict[str, set[str]] = {
    "pending": {"running", "cancelled", "paused", "waiting_input"},
    "running": {
        "evaluating",
        "committed",
        "failed",
        "cancelled",
        "paused",
        "rolled_back",
        "interrupted",
    },
    "paused": {"running", "cancelled", "committed", "failed", "rolled_back"},
    "evaluating": {"committed", "superseded", "rolled_back", "failed", "cancelled"},
    "waiting_input": {"running", "cancelled"},
    "committed": {"superseded", "rolled_back", "evaluating"},
    "superseded": {"evaluating", "rolled_back"},
    "rolled_back": {"running", "committed", "superseded"},
    "failed": {"running", "cancelled", "evaluating"},
    "cancelled": {"pending", "running"},
    "interrupted": {"running", "cancelled", "failed"},
}


@dataclass(slots=True)
class TreeNode:
    id: str
    parent: str | None = None
    kind: str = "task"
    role: str = "worker"
    title: str = ""
    action: str = ""
    state: str = "pending"
    branch: str = ""
    created_at: str = field(default_factory=utcnow_iso)
    started_at: str | None = None
    ended_at: str | None = None
    checkpoint: str | None = None
    budget_tokens: int = 120_000
    spent_tokens: int = 0
    usd: float = 0.0
    score: float | None = None
    scores: dict[str, float] = field(default_factory=dict)
    children: list[str] = field(default_factory=list)
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    pruned: bool = False
    collapsed: bool = False
    goal: str = ""
    acceptance: str = ""
    hypothesis: str = ""
    skill: str = ""
    tool_names: list[str] = field(default_factory=list)
    steps: int = 0
    model: str = ""
    final_text: str = ""
    review_notes: str = ""

    def __post_init__(self) -> None:
        if not self.branch:
            self.branch = self.id

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TreeNode:
        allowed = set(cls.__dataclass_fields__)
        return cls(**{k: v for k, v in data.items() if k in allowed})


class TreeService:
    def __init__(
        self,
        paths: CasePaths,
        case_id: str,
        config: AppConfig,
        *,
        bus: EventBus | None = None,
        ledger: Any = None,
        registry: Registry | None = None,
    ):
        self.paths = paths
        self.case_id = case_id
        self.config = config
        self.bus = bus
        self.ledger = ledger
        self.registry = registry or Registry(paths.registry_db)
        self._lock = threading.RLock()
        self.nodes: dict[str, TreeNode] = {}
        self.edges: list[dict[str, Any]] = []
        self.root: str | None = None
        self.revision = 0
        self.notes: list[str] = []
        self._load()

    # ------------------------------------------------------------- persist
    def _load(self) -> None:
        if not self.paths.tree_json.exists():
            return
        try:
            data = json.loads(self.paths.tree_json.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.revision = int(data.get("revision", 0))
        self.root = data.get("root")
        self.nodes = {
            node_id: TreeNode.from_dict(node) for node_id, node in (data.get("nodes") or {}).items()
        }
        self.edges = list(data.get("edges") or [])
        self.notes = list(data.get("notes") or [])

    def save(self) -> int:
        with self._lock:
            self.revision += 1
            data = self.to_dict()
            tmp = self.paths.tree_json.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.paths.tree_json)
            revision = self.revision
        if self.bus is not None:
            self.bus.emit(
                "tree.changed",
                {"revision": revision, "nodes": len(self.nodes), "root": self.root},
                actor={"type": "tree", "id": "tree"},
            )
        return revision

    def to_dict(self) -> dict[str, Any]:
        return {
            "case_id": self.case_id,
            "revision": self.revision,
            "root": self.root,
            "nodes": {node_id: node.to_dict() for node_id, node in self.nodes.items()},
            "edges": self.edges,
            "notes": self.notes,
        }

    # ---------------------------------------------------------------- ids
    def next_node_id(self) -> str:
        return f"N{self.registry.bump('node_seq'):03d}"

    def next_review_id(self) -> str:
        return f"R{self.registry.bump('review_seq')}"

    # ------------------------------------------------------------- create
    def ensure_root(self, title: str = "案件分析", goal: str = "") -> TreeNode:
        with self._lock:
            if self.root and self.root in self.nodes:
                return self.nodes[self.root]
            node_id = self.next_node_id()
            root = TreeNode(
                id=node_id,
                kind="task",
                role="planner",
                title=title,
                action="拆解目标",
                state="pending",
                branch=node_id,
                goal=goal,
                budget_tokens=self.config.budget.default_tokens,
            )
            self.root = node_id
            self.nodes[node_id] = root
            self.save()
            self._audit("tree.create", node_id, after={"title": title})
            return root

    def add_task(
        self,
        parent_id: str,
        *,
        title: str,
        goal: str,
        acceptance: str = "",
        role: str = "worker",
        skill: str = "",
        tool_names: list[str] | None = None,
        budget_tokens: int | None = None,
        kind: str = "task",
        node_id: str | None = None,
        hypothesis: str = "",
        model: str = "",
    ) -> TreeNode:
        with self._lock:
            parent = self.nodes.get(parent_id)
            if parent is None:
                raise KeyError(f"父节点不存在: {parent_id}")
            nid = node_id or self.next_node_id()
            if nid in self.nodes:
                raise ValueError(f"节点 ID 已存在: {nid}")
            node = TreeNode(
                id=nid,
                parent=parent_id,
                kind=kind,
                role=role,
                title=title,
                action="等待调度",
                state="pending",
                branch=nid,
                goal=goal,
                acceptance=acceptance,
                skill=skill,
                tool_names=list(tool_names or []),
                budget_tokens=budget_tokens or self.config.budget.default_tokens,
                hypothesis=hypothesis,
                model=model,
            )
            parent.children.append(nid)
            self.nodes[nid] = node
            self.edges.append({"from": parent_id, "to": nid, "kind": "spawn", "state": "active"})
            self.save()
            self._audit(
                "tree.add",
                nid,
                after={"parent": parent_id, "title": title, "branch": node.branch},
                detail={"hypothesis": hypothesis},
            )
        if self.bus is not None:
            self.bus.emit(
                "node.created",
                {"node_id": nid, "parent": parent_id, "title": title, "role": role},
                actor={"type": "tree", "id": "tree"},
            )
        return node

    def add_branch(
        self,
        parent_id: str,
        *,
        hypothesis: str,
        budget_tokens: int | None = None,
        title: str | None = None,
    ) -> TreeNode:
        parent = self.nodes.get(parent_id)
        if parent is None:
            raise KeyError(f"父节点不存在: {parent_id}")
        if len(parent.children) >= self.config.branches.max_fanout:
            raise ValueError(f"父节点 {parent_id} 已达扇出上限 {self.config.branches.max_fanout}")
        if self.depth_of(parent_id) + 1 > self.config.branches.max_depth:
            raise ValueError(f"超过最大深度 {self.config.branches.max_depth}")
        workers = [node for node in self.live_nodes() if node.role != "planner"]
        if len(workers) >= self.config.branches.max_live:
            raise ValueError(f"超过存活分支上限 {self.config.branches.max_live}")
        index = 1
        existing = {child for child in parent.children}
        while f"{parent_id}-B{index}" in existing:
            index += 1
        node = self.add_task(
            parent_id,
            title=title or f"分支：{hypothesis[:40]}",
            goal=hypothesis,
            acceptance="产生可复核的新证据；引用证据路径与哈希",
            node_id=f"{parent_id}-B{index}",
            hypothesis=hypothesis,
            budget_tokens=budget_tokens,
            kind="task",
        )
        return node

    # -------------------------------------------------------------- state
    def get(self, node_id: str) -> TreeNode:
        node = self.nodes.get(node_id)
        if node is None:
            raise KeyError(f"节点不存在: {node_id}")
        return node

    def set_state(
        self,
        node_id: str,
        state: str,
        *,
        action: str | None = None,
        error: str | None = None,
        final_text: str | None = None,
    ) -> TreeNode:
        if state not in STATES:
            raise ValueError(f"未知状态: {state}")
        with self._lock:
            node = self.get(node_id)
            if state != node.state and state not in TRANSITIONS.get(node.state, set()):
                raise ValueError(f"非法状态转移: {node.state} -> {state} ({node_id})")
            node.state = state
            if action is not None:
                node.action = action
            if error is not None:
                node.error = error
            if final_text is not None:
                node.final_text = final_text
            if state == "running" and not node.started_at:
                node.started_at = utcnow_iso()
            if state in {"committed", "failed", "cancelled", "rolled_back", "superseded"}:
                node.ended_at = utcnow_iso()
            self.save()
        if self.bus is not None:
            self.bus.emit(
                "node.state",
                {"node_id": node_id, "state": state, "action": node.action, "error": error},
                actor={"type": "tree", "id": "tree"},
                level="error" if state == "failed" else "info",
            )
        return node

    def update(self, node_id: str, **fields: Any) -> TreeNode:
        with self._lock:
            node = self.get(node_id)
            for key, value in fields.items():
                if hasattr(node, key):
                    setattr(node, key, value)
            self.save()
        if self.bus is not None:
            self.bus.emit(
                "node.updated",
                {"node_id": node_id, "fields": sorted(fields)},
                actor={"type": "tree", "id": "tree"},
            )
        return node

    def note(self, text: str) -> None:
        with self._lock:
            self.notes.append(text)
            self.save()

    # ------------------------------------------------------------- queries
    def children_of(self, node_id: str) -> list[TreeNode]:
        return [self.nodes[child] for child in self.nodes[node_id].children if child in self.nodes]

    def depth_of(self, node_id: str) -> int:
        depth = 0
        current = self.nodes.get(node_id)
        while current and current.parent:
            depth += 1
            current = self.nodes.get(current.parent)
        return depth

    def ancestors(self, node_id: str) -> list[TreeNode]:
        out: list[TreeNode] = []
        current = self.nodes.get(node_id)
        while current and current.parent:
            current = self.nodes.get(current.parent)
            if current:
                out.append(current)
        return out

    def descendants(self, node_id: str) -> list[TreeNode]:
        out: list[TreeNode] = []
        stack = list(self.nodes[node_id].children)
        while stack:
            child = stack.pop(0)
            node = self.nodes.get(child)
            if node:
                out.append(node)
                stack.extend(node.children)
        return out

    def live_nodes(self) -> list[TreeNode]:
        return [node for node in self.nodes.values() if not node.pruned and node.state not in {"cancelled", "superseded"}]

    def runnable(self) -> list[TreeNode]:
        """Pending nodes whose parent has finished (or is the root coordinator).

        Plan steps are chained, so a step must not start before its parent has
        reached a terminal state.  Sibling branches under a failed node are
        still allowed to run.  Children of the root are always eligible while
        the root is coordinating, which preserves the old flat-plan behaviour.
        """

        ready: list[TreeNode] = []
        terminal = {"committed", "failed", "cancelled", "superseded"}
        for node in self.nodes.values():
            if node.state != "pending" or node.pruned:
                continue
            parent = self.nodes.get(node.parent or "")
            if parent is None or parent.id == self.root or parent.state in terminal:
                ready.append(node)
        return ready

    def completed(self) -> bool:
        return not any(node.state in {"pending", "running", "paused", "waiting_input", "evaluating"} for node in self.nodes.values())

    def summary(self, *, limit: int = 40) -> str:
        lines = [f"revision={self.revision} nodes={len(self.nodes)} live={len(self.live_nodes())}"]
        for node in list(self.nodes.values())[:limit]:
            indent = "  " * self.depth_of(node.id)
            score = f" score={node.score:.2f}" if node.score is not None else ""
            mark = "✗" if node.pruned else {"committed": "✓", "failed": "!", "running": "●"}.get(node.state, "·")
            lines.append(
                f"{indent}{mark} {node.id} [{node.state}] {node.title} — {node.action}{score}"
            )
        if len(self.nodes) > limit:
            lines.append(f"… 另有 {len(self.nodes) - limit} 个节点")
        return "\n".join(lines)

    def sibling_scores(self, node_id: str) -> dict[str, float]:
        node = self.nodes.get(node_id)
        if not node or not node.parent:
            return {}
        return {
            child.id: child.score
            for child in self.children_of(node.parent)
            if child.score is not None
        }

    def unique_live(self, node_id: str) -> bool:
        node = self.nodes.get(node_id)
        if not node:
            return False
        if node.parent:
            siblings = [child for child in self.children_of(node.parent) if not child.pruned and child.state != "cancelled"]
            return len(siblings) <= 1 and not node.pruned
        return len(self.live_nodes()) <= 1

    def _audit(self, action: str, target: str, **kwargs: Any) -> None:
        if self.ledger is not None:
            self.ledger.append(action, target, actor={"type": "tree", "id": "tree"}, **kwargs)

    def close(self) -> None:
        self.registry.close()
