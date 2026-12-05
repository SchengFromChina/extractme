"""Interactive left-to-right tree canvas (DESIGN.md §3.2–3.3)."""

from __future__ import annotations

import time
from typing import Any

from rich.text import Text
from textual import events
from textual.message import Message
from textual.widget import Widget

from ..orchestration.tree import TreeNode, TreeService
from .layout import Layout, LayoutOptions, Rect, layout_tree
from .render import CanvasRender, render_canvas, viewport_metrics


class TreeCanvas(Widget, can_focus=True):
    class NodeSelected(Message):
        def __init__(self, node_id: str):
            super().__init__()
            self.node_id = node_id

    class NodeAction(Message):
        def __init__(self, action: str, node_id: str):
            super().__init__()
            self.action = action
            self.node_id = node_id

    class ContextRequested(Message):
        def __init__(self, node_id: str, screen_x: int, screen_y: int):
            super().__init__()
            self.node_id = node_id
            self.screen_x = screen_x
            self.screen_y = screen_y

    class NodeDropped(Message):
        def __init__(self, source: str, target: str):
            super().__init__()
            self.source = source
            self.target = target

    class HoverChanged(Message):
        def __init__(self, node_id: str | None):
            super().__init__()
            self.node_id = node_id

    BINDINGS = []

    def __init__(
        self,
        tree: TreeService | None = None,
        *,
        config: Any = None,
        compact: bool = False,
        show_pruned: str = "ghost",
        id: str | None = None,
    ):
        super().__init__(id=id)
        self.tree_service = tree
        self.config = config
        self.selected: str | None = None
        self.focus_node: str | None = None
        self.hover_node: str | None = None
        self.collapsed: set[str] = set()
        self.compact = compact
        self.show_pruned = show_pruned
        self.view_mode = "agent"
        self.view_x: int = 0
        self.view_y: int = 0
        self.tick = 0
        self._render_result: CanvasRender | None = None
        self._layout: Layout | None = None
        self._dragging = False
        self._drag_start: tuple[int, int] | None = None
        self._drag_origin: tuple[int, int] = (0, 0)
        self._drag_origin = (self.view_x, self.view_y)
        self._drag_node: str | None = None
        self._drag_moved = False
        self._last_click: tuple[str, float] | None = None
        self._minimap: list[tuple[str, Rect]] = []
        self._scroll_drag: str | None = None
        self._scroll_grab = 0

    # -------------------------------------------------------------- data
    def attach(self, tree: TreeService) -> None:
        self.tree_service = tree
        if self.selected is None and tree.root:
            self.selected = tree.root
        self.refresh_data()

    def refresh_data(self) -> None:
        if self.tree_service and self.selected is None and self.tree_service.root:
            self.selected = self.tree_service.root
        self.refresh()

    def node(self, node_id: str | None = None) -> TreeNode | None:
        if not self.tree_service or not node_id:
            return None
        return self.tree_service.nodes.get(node_id)

    def _options(self) -> LayoutOptions:
        width = 28
        if self.config is not None:
            width = max(24, min(36, int(self.config.tui.node_width)))
        return LayoutOptions(node_width=width, compact=self.compact)

    def _process_nodes(self) -> tuple[dict[str, TreeNode], str]:
        nodes: dict[str, TreeNode] = {}
        root = TreeNode(id="P000", title="OS 进程树", role="system", state="committed", action="真实子进程")
        nodes[root.id] = root
        try:
            procs = self.tree_service.registry.procs() if self.tree_service else []
        except Exception:
            procs = []
        for row in procs:
            node_id = f"P{row['pid']}"
            node = TreeNode(
                id=node_id,
                parent="P000",
                title=f"PID {row['pid']}",
                role="tool",
                state="running",
                action=(row["argv"] or "")[:80],
                branch=row["branch"],
            )
            nodes[node_id] = node
            root.children.append(node_id)
        return nodes, root.id

    def compute_layout(self) -> Layout | None:
        if not self.tree_service or not self.tree_service.root:
            return None
        if self.view_mode == "process":
            nodes, root_id = self._process_nodes()
            return layout_tree(nodes, root_id, options=self._options(), show_pruned="ghost")
        return layout_tree(
            self.tree_service.nodes,
            self.focus_node or self.tree_service.root,
            options=self._options(),
            show_pruned=self.show_pruned,
            collapsed=self.collapsed,
        )

    def _breadcrumb(self) -> str:
        if not self.tree_service or not self.tree_service.root:
            return "未加载案件"
        if self.view_mode == "process":
            return "真实 OS 进程树 · P 切回 Agent 树"
        if not self.focus_node:
            return f"根 / {self.tree_service.root} · {self.tree_service.get(self.tree_service.root).title}   (双击节点 Focus · Esc 返回)"
        chain = [self.focus_node]
        current = self.tree_service.nodes.get(self.focus_node)
        while current and current.parent:
            chain.append(current.parent)
            current = self.tree_service.nodes.get(current.parent)
        chain.reverse()
        labels = []
        for node_id in chain:
            node = self.tree_service.nodes.get(node_id)
            labels.append(f"{node_id} {node.title[:16]}" if node else node_id)
        return "根 / " + " / ".join(labels) + "   (Esc 返回)"

    def _clamp(self, layout: Layout) -> None:
        view_w, view_h, _, _ = viewport_metrics(
            layout.width, layout.height, self.size.width, self.size.height, top=1
        )
        max_x = max(0, layout.width - view_w)
        max_y = max(0, layout.height - view_h)
        self.view_x = max(0, min(self.view_x, max_x))
        self.view_y = max(0, min(self.view_y, max_y))

    # ------------------------------------------------------------- render
    def render(self) -> Text:
        if not self.tree_service or not self.tree_service.root:
            return Text("没有案件\n\n新建或打开案件后开始分析。", style="grey58")
        if self.size.width <= 4 or self.size.height <= 3:
            return Text("")
        layout = self.compute_layout()
        if layout is None:
            return Text("没有可显示节点。", style="grey58")
        self._layout = layout
        self._clamp(layout)
        result = render_canvas(
            layout,
            width=self.size.width,
            height=self.size.height,
            scroll_x=self.view_x,
            scroll_y=self.view_y,
            selected=self.selected,
            hover=self.hover_node,
            breadcrumb=self._breadcrumb(),
            options=self._options(),
            show_minimap=True,
            tick=self.tick,
            collapsed=self.collapsed if self.view_mode == "agent" else set(),
        )
        self._render_result = result
        self._minimap = result.minimap_hits
        return result.text

    # ------------------------------------------------------------ selection
    def select(self, node_id: str | None, *, scroll: bool = True) -> None:
        known = bool(node_id and self.tree_service and node_id in self.tree_service.nodes)
        in_view = bool(node_id and self._layout and node_id in self._layout.boxes)
        if node_id and (known or in_view):
            self.selected = node_id
            if scroll and self._layout and node_id in self._layout.boxes:
                view_w, view_h, _, _ = viewport_metrics(
                    self._layout.width,
                    self._layout.height,
                    self.size.width,
                    self.size.height,
                    top=1,
                )
                box = self._layout.boxes[node_id]
                if box.x < self.view_x:
                    self.view_x = max(0, box.x - 2)
                elif box.x + box.w > self.view_x + view_w:
                    self.view_x = box.x + box.w - view_w + 2
                if box.y < self.view_y:
                    self.view_y = max(0, box.y - 1)
                elif box.y + box.h > self.view_y + view_h:
                    self.view_y = box.y + box.h - view_h + 2
            self.post_message(self.NodeSelected(node_id))
            self.refresh()

    def move_selection(self, dx: int, dy: int) -> None:
        if not self.tree_service or not self._layout:
            return
        current = self._layout.boxes.get(self.selected or "")
        if current is None:
            if self._layout.boxes:
                self.select(next(iter(self._layout.boxes)))
            elif self.tree_service.root:
                self.select(self.tree_service.root)
            return
        best: tuple[float, str] | None = None
        for node_id, box in self._layout.boxes.items():
            if node_id == current.node.id:
                continue
            vx = box.x - current.x
            vy = box.y - current.y
            if dx and (vx * dx <= 0):
                continue
            if dy and (vy * dy <= 0):
                continue
            distance = abs(vx) * (1 if dx else 4) + abs(vy) * (1 if dy else 4)
            if best is None or distance < best[0]:
                best = (distance, node_id)
        if best:
            self.select(best[1])

    def select_parent(self) -> None:
        node = self.node(self.selected)
        if node and node.parent:
            self.select(node.parent)

    def action_toggle_collapse(self) -> None:
        if not self.selected:
            return
        if self.selected in self.collapsed:
            self.collapsed.remove(self.selected)
        else:
            self.collapsed.add(self.selected)
        self.refresh()

    def action_focus(self) -> None:
        if self.selected:
            self.focus_node = self.selected
            self.refresh()

    def action_unfocus(self) -> None:
        if self.focus_node:
            self.focus_node = None
            self.refresh()
        elif self.view_mode == "process":
            self.view_mode = "agent"
            self.refresh()

    def action_toggle_pruned(self) -> None:
        self.show_pruned = "hide" if self.show_pruned == "ghost" else "ghost"
        self.refresh()

    def action_toggle_compact(self) -> None:
        self.compact = not self.compact
        self.refresh()

    def action_toggle_process(self) -> None:
        self.view_mode = "process" if self.view_mode == "agent" else "agent"
        self.view_x = self.view_y = 0
        if self.view_mode == "process":
            self.selected = "P000"
        elif self.tree_service and self.tree_service.root:
            self.selected = self.tree_service.root
        self.refresh()

    # ------------------------------------------------------------- mouse
    def _local(self, event: events.MouseEvent) -> tuple[int, int]:
        offset = getattr(event, "offset", None)
        if offset is not None:
            return int(offset.x), int(offset.y)
        return int(event.x), int(event.y)

    def _hit_node(self, x: int, y: int) -> str | None:
        if self._render_result is None:
            return None
        for node_id, rect in self._render_result.node_hits.items():
            if rect.contains(x, y):
                return node_id
        return None

    def _hit_button(self, x: int, y: int) -> tuple[str, str] | None:
        if self._render_result is None:
            return None
        for action, node_id, rect in self._render_result.button_hits:
            if rect.contains(x, y):
                return action, node_id
        return None

    def _hit_minimap(self, x: int, y: int) -> str | None:
        for node_id, rect in self._minimap:
            if rect.contains(x, y):
                return node_id
        return None

    def _scrollbar_hit(self, x: int, y: int) -> tuple[str, str] | None:
        """Return ``(axis, "thumb"|"track")`` when the pointer is on a scrollbar."""
        result = self._render_result
        if result is None:
            return None
        for axis, thumb, track in (
            ("v", result.v_thumb, result.v_scrollbar),
            ("h", result.h_thumb, result.h_scrollbar),
        ):
            if thumb is not None and thumb.contains(x, y):
                return axis, "thumb"
            if track is not None and track.contains(x, y):
                return axis, "track"
        return None

    def _scroll_from_thumb(self, axis: str, thumb_start: int) -> None:
        """Map a desired thumb start (cell coordinate) to the scroll offset."""
        result = self._render_result
        layout = self._layout
        if result is None or layout is None:
            return
        if axis == "v" and result.v_scrollbar and result.v_thumb:
            travel = result.v_scrollbar.h - result.v_thumb.h
            max_scroll = max(0, layout.height - result.viewport_height)
            relative = max(0, min(thumb_start - result.v_scrollbar.y, travel))
            self.view_y = round(relative * max_scroll / travel) if travel else 0
        elif axis == "h" and result.h_scrollbar and result.h_thumb:
            travel = result.h_scrollbar.w - result.h_thumb.w
            max_scroll = max(0, layout.width - result.viewport_width)
            relative = max(0, min(thumb_start - result.h_scrollbar.x, travel))
            self.view_x = round(relative * max_scroll / travel) if travel else 0

    def _begin_scroll_drag(self, axis: str, part: str, coordinate: int) -> None:
        result = self._render_result
        if result is None:
            return
        if axis == "v":
            track, thumb = result.v_scrollbar, result.v_thumb
        else:
            track, thumb = result.h_scrollbar, result.h_thumb
        if track is None or thumb is None:
            return
        track_start = track.y if axis == "v" else track.x
        track_length = track.h if axis == "v" else track.w
        thumb_length = thumb.h if axis == "v" else thumb.w
        thumb_start = thumb.y if axis == "v" else thumb.x
        travel = max(0, track_length - thumb_length)
        if part == "thumb":
            grab = coordinate - thumb_start
        else:
            # Clicking the track jumps the thumb under the pointer, then drags.
            relative = max(0, min(coordinate - thumb_length // 2 - track_start, travel))
            grab = coordinate - (track_start + relative)
            self._scroll_from_thumb(axis, track_start + relative)
        self._scroll_drag = axis
        self._scroll_grab = max(0, min(grab, max(0, thumb_length - 1)))
        self.capture_mouse()
        self.refresh()

    def on_mouse_down(self, event: events.MouseDown) -> None:
        x, y = self._local(event)
        if event.button == 3:
            node_id = self._hit_node(x, y)
            if node_id:
                self.select(node_id)
                self.post_message(self.ContextRequested(node_id, int(event.screen_x), int(event.screen_y)))
            return
        if event.button == 2:
            node_id = self._hit_node(x, y)
            if node_id:
                self.select(node_id)
            return
        if event.button != 1:
            return
        scrollbar = self._scrollbar_hit(x, y)
        if scrollbar:
            axis, part = scrollbar
            self._drag_node = None
            self._dragging = False
            self._begin_scroll_drag(axis, part, y if axis == "v" else x)
            return
        button = self._hit_button(x, y)
        if button:
            action, node_id = button
            self.select(node_id)
            self.post_message(self.NodeAction(action, node_id))
            return
        mini = self._hit_minimap(x, y)
        if mini:
            self.select(mini)
            return
        node_id = self._hit_node(x, y)
        if node_id:
            now = time.monotonic()
            double = self._last_click is not None and self._last_click[0] == node_id and now - self._last_click[1] < 0.45
            self._last_click = (node_id, now)
            self.select(node_id)
            if double:
                self.focus_node = node_id
                self.refresh()
            self._drag_node = node_id
            self._drag_start = (x, y)
            self._drag_moved = False
            self.capture_mouse()
            return
        self._dragging = True
        self._drag_start = (x, y)
        self._drag_origin = (self.view_x, self.view_y)
        self.capture_mouse()

    def on_mouse_move(self, event: events.MouseMove) -> None:
        x, y = self._local(event)
        if self._scroll_drag:
            coordinate = y if self._scroll_drag == "v" else x
            self._scroll_from_thumb(self._scroll_drag, coordinate - self._scroll_grab)
            self.refresh()
            return
        if self._dragging and self._drag_start:
            dx = x - self._drag_start[0]
            dy = y - self._drag_start[1]
            self.view_x = max(0, self._drag_origin[0] - dx)
            self.view_y = max(0, self._drag_origin[1] - dy)
            if self._layout:
                self._clamp(self._layout)
            self.refresh()
            return
        if self._drag_node and self._drag_start:
            if abs(x - self._drag_start[0]) + abs(y - self._drag_start[1]) > 3:
                self._drag_moved = True
            return
        if self._scrollbar_hit(x, y):
            if self.hover_node is not None:
                self.hover_node = None
                self.post_message(self.HoverChanged(None))
                self.refresh()
            return
        node_id = self._hit_node(x, y)
        if node_id != self.hover_node:
            self.hover_node = node_id
            self.post_message(self.HoverChanged(node_id))
            self.refresh()

    def on_mouse_up(self, event: events.MouseUp) -> None:
        if event.button != 1:
            return
        if self._scroll_drag:
            self._scroll_drag = None
            self.release_mouse()
            return
        if self._drag_node and self._drag_moved:
            x, y = self._local(event)
            target = self._hit_node(x, y)
            if target and target != self._drag_node:
                self.post_message(self.NodeDropped(self._drag_node, target))
        self._drag_node = None
        self._drag_moved = False
        self._dragging = False
        self.release_mouse()

    def on_mouse_scroll_down(self, event: events.MouseScrollDown) -> None:
        if event.ctrl:
            self.action_toggle_compact()
            return
        elif event.shift:
            self.view_x += 4
        else:
            self.view_y += 3
        if self._layout:
            self._clamp(self._layout)
        self.refresh()

    def on_mouse_scroll_up(self, event: events.MouseScrollUp) -> None:
        if event.ctrl:
            self.action_toggle_compact()
            return
        elif event.shift:
            self.view_x = max(0, self.view_x - 4)
        else:
            self.view_y = max(0, self.view_y - 3)
        if self._layout:
            self._clamp(self._layout)
        self.refresh()

    def on_mouse_scroll_left(self, event: events.MouseScrollLeft) -> None:
        self.view_x = max(0, self.view_x - 4)
        if self._layout:
            self._clamp(self._layout)
        self.refresh()

    def on_mouse_scroll_right(self, event: events.MouseScrollRight) -> None:
        self.view_x += 4
        if self._layout:
            self._clamp(self._layout)
        self.refresh()

    def key_escape(self) -> None:
        self.action_unfocus()
