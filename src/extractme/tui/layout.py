"""Transposed tidy-tree layout for the left-to-right canvas (DESIGN.md §3.2.4)."""

from __future__ import annotations

from dataclasses import dataclass, field

from ..orchestration.tree import TreeNode


@dataclass(slots=True)
class LayoutOptions:
    node_width: int = 28
    node_height: int = 6
    gap_x: int = 6
    gap_y: int = 1
    compact: bool = False
    max_nodes: int = 200

    @property
    def height(self) -> int:
        return 3 if self.compact else self.node_height


@dataclass(slots=True)
class Rect:
    x: int
    y: int
    w: int
    h: int

    def contains(self, x: int, y: int) -> bool:
        return self.x <= x < self.x + self.w and self.y <= y < self.y + self.h

    def intersection(self, other: Rect) -> bool:
        return not (
            self.x + self.w <= other.x
            or other.x + other.w <= self.x
            or self.y + self.h <= other.y
            or other.y + other.h <= self.y
        )


@dataclass(slots=True)
class NodeBox:
    node: TreeNode
    x: int
    y: int
    w: int
    h: int
    depth: int
    rect: Rect = field(init=False)

    def __post_init__(self) -> None:
        self.rect = Rect(self.x, self.y, self.w, self.h)


@dataclass(slots=True)
class Edge:
    parent: str
    child: str
    points: list[tuple[int, int]]
    pruned: bool = False
    kind: str = "spawn"


@dataclass(slots=True)
class Layout:
    boxes: dict[str, NodeBox]
    edges: list[Edge]
    width: int
    height: int
    root: str
    folded: int = 0
    max_depth: int = 0


def _visible_children(
    node: TreeNode,
    nodes: dict[str, TreeNode],
    *,
    collapsed: set[str],
    show_pruned: str,
    focus: str | None,
) -> list[TreeNode]:
    if node.id in collapsed:
        return []
    children = []
    for child_id in node.children:
        child = nodes.get(child_id)
        if child is None:
            continue
        if child.pruned and show_pruned == "hide":
            continue
        children.append(child)
    return children


def layout_tree(
    nodes: dict[str, TreeNode],
    root_id: str,
    *,
    options: LayoutOptions | None = None,
    focus: str | None = None,
    show_pruned: str = "ghost",
    collapsed: set[str] | None = None,
) -> Layout:
    options = options or LayoutOptions()
    options = LayoutOptions(
        node_width=int(options.node_width),
        node_height=int(options.node_height),
        gap_x=int(options.gap_x),
        gap_y=int(options.gap_y),
        compact=bool(options.compact),
        max_nodes=int(options.max_nodes),
    )
    collapsed = collapsed or set()
    if focus and focus in nodes:
        root_id = focus
    if root_id not in nodes:
        return Layout({}, [], 0, 0, root_id)
    boxes: dict[str, NodeBox] = {}
    leaf_row = 0
    h = options.height
    row_pitch = h + options.gap_y

    def place(node_id: str, depth: int) -> int:
        nonlocal leaf_row
        node = nodes[node_id]
        children = _visible_children(
            node, nodes, collapsed=collapsed, show_pruned=show_pruned, focus=focus
        )
        if not children:
            y = leaf_row * row_pitch
            leaf_row += 1
        else:
            ys = [place(child.id, depth + 1) for child in children]
            y = (ys[0] + ys[-1]) // 2
        boxes[node_id] = NodeBox(
            node=node,
            x=depth * (options.node_width + options.gap_x),
            y=y,
            w=options.node_width,
            h=h,
            depth=depth,
        )
        return y

    place(root_id, 0)
    edges: list[Edge] = []
    for box in boxes.values():
        children = _visible_children(
            box.node, nodes, collapsed=collapsed, show_pruned=show_pruned, focus=focus
        )
        for index, child in enumerate(children):
            child_box = boxes.get(child.id)
            if child_box is None:
                continue
            sy = box.y + box.h // 2
            ey = child_box.y + child_box.h // 2
            start = (box.x + box.w, sy)
            end = (child_box.x - 1, ey)
            if sy == ey:
                points = [start, end]
            else:
                lane = box.x + box.w + 2 + (index % 4)
                points = [start, (lane, sy), (lane, ey), end]
            edges.append(
                Edge(
                    parent=box.node.id,
                    child=child.id,
                    points=points,
                    pruned=child.pruned,
                    kind="prune" if child.pruned else "spawn",
                )
            )
    width = max((box.x + box.w for box in boxes.values()), default=0) + 2
    height = max((box.y + box.h for box in boxes.values()), default=0)
    max_depth = max((box.depth for box in boxes.values()), default=0)
    return Layout(
        boxes=boxes,
        edges=edges,
        width=width,
        height=height,
        root=root_id,
        folded=max(0, len(nodes) - len(boxes)),
        max_depth=max_depth,
    )
