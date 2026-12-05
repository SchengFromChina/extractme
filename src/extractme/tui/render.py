"""Character-grid renderer for the tree canvas.

We render into a fixed viewport grid instead of composing Rich tables so that
wide (CJK) glyphs, box borders, edges and hit regions share one coordinate
system.  This keeps the 120×40 layout deterministic and testable.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime

from rich.cells import cell_len
from rich.text import Text

from ..orchestration.tree import TreeNode
from .layout import Layout, LayoutOptions, Rect

STATE_LABEL = {
    "pending": "等待",
    "running": "运行中",
    "paused": "已暂停",
    "evaluating": "评审中",
    "waiting_input": "等待输入",
    "committed": "完成",
    "superseded": "已替换",
    "rolled_back": "已回退",
    "failed": "失败",
    "cancelled": "已取消",
    "interrupted": "中断",
}

STATE_STYLE = {
    "pending": "grey58",
    "running": "bold cyan",
    "paused": "yellow",
    "evaluating": "yellow",
    "waiting_input": "bright_blue",
    "committed": "green",
    "superseded": "grey58",
    "rolled_back": "magenta",
    "failed": "bold red",
    "cancelled": "dark_red",
    "interrupted": "red",
}

STATE_DOT = {
    "pending": "·",
    "running": "●",
    "paused": "⏸",
    "evaluating": "◇",
    "waiting_input": "?",
    "committed": "✓",
    "superseded": "↩",
    "rolled_back": "↩",
    "failed": "!",
    "cancelled": "×",
    "interrupted": "!",
}

BORDER = "┌┐└┘─│├┤"
DOUBLE = "╔╗╚╝═║"


@dataclass(slots=True)
class CanvasRender:
    text: Text
    node_hits: dict[str, Rect] = field(default_factory=dict)
    button_hits: list[tuple[str, str, Rect]] = field(default_factory=list)
    minimap_hits: list[tuple[str, Rect]] = field(default_factory=list)
    content_width: int = 0
    content_height: int = 0
    viewport_width: int = 0
    viewport_height: int = 0
    v_scrollbar: Rect | None = None
    v_thumb: Rect | None = None
    h_scrollbar: Rect | None = None
    h_thumb: Rect | None = None


def viewport_metrics(
    content_width: int,
    content_height: int,
    width: int,
    height: int,
    *,
    top: int = 1,
) -> tuple[int, int, bool, bool]:
    """Resolve the canvas viewport and which scrollbars are needed.

    Scrollbars take up a cell themselves, so visibility has to be solved as a
    fixed point: adding a vertical bar can make a previously fitting layout
    need a horizontal bar, and vice versa.  Returns ``(view_width,
    view_height, show_vertical, show_horizontal)``.
    """
    width = max(1, int(width))
    height = max(1, int(height))
    top = max(0, min(int(top), height - 1))
    show_v = content_height + top > height
    show_h = content_width > width
    for _ in range(3):
        view_w = max(1, width - (1 if show_v else 0))
        view_h = max(1, height - top - (1 if show_h else 0))
        next_v = content_height > view_h
        next_h = content_width > view_w
        if (next_v, next_h) == (show_v, show_h):
            break
        show_v, show_h = next_v, next_h
    view_w = max(1, width - (1 if show_v else 0))
    view_h = max(1, height - top - (1 if show_h else 0))
    return view_w, view_h, show_v, show_h


def _thumb_geometry(
    track_start: int,
    track_length: int,
    viewport: int,
    content: int,
    offset: int,
) -> tuple[int, int]:
    """Return ``(thumb_length, thumb_start)`` for one scrollbar."""
    track_length = max(1, track_length)
    thumb_length = max(1, min(track_length, round(track_length * viewport / max(1, content))))
    max_scroll = max(0, content - viewport)
    travel = max(0, track_length - thumb_length)
    if max_scroll <= 0 or travel <= 0:
        return thumb_length, track_start
    offset = max(0, min(int(offset), max_scroll))
    return thumb_length, track_start + round(travel * offset / max_scroll)


class Grid:
    def __init__(self, width: int, height: int):
        self.width = width
        self.height = height
        self.cells: list[list[tuple[str, str]]] = [
            [(" ", "") for _ in range(width)] for _ in range(height)
        ]

    def put(self, x: int, y: int, char: str, style: str = "") -> None:
        width = cell_len(char)
        if width <= 0:
            return
        if x < 0 or y < 0 or x + width > self.width or y >= self.height:
            return
        self.cells[y][x] = (char, style)
        if width == 2 and x + 1 < self.width:
            self.cells[y][x + 1] = ("", style)

    def text(self, x: int, y: int, value: str, style: str = "", max_width: int | None = None) -> int:
        if y < 0 or y >= self.height:
            return x
        limit = min(self.width, x + (max_width if max_width is not None else self.width))
        cursor = x
        for char in value:
            w = cell_len(char)
            if w <= 0:
                continue
            if cursor + w > limit:
                break
            self.put(cursor, y, char, style)
            if w == 2:
                self.put(cursor + 1, y, "", style)
            cursor += w
        return cursor

    def hline(self, x1: int, x2: int, y: int, char: str = "─", style: str = "") -> None:
        if x1 > x2:
            x1, x2 = x2, x1
        for x in range(x1, x2 + 1):
            self.put(x, y, char, style)

    def vline(self, x: int, y1: int, y2: int, char: str = "│", style: str = "") -> None:
        if y1 > y2:
            y1, y2 = y2, y1
        for y in range(y1, y2 + 1):
            self.put(x, y, char, style)

    def to_text(self) -> Text:
        text = Text(no_wrap=True, overflow="crop")
        for y in range(self.height):
            for char, style in self.cells[y]:
                if char == "":
                    continue
                text.append(char, style=style or None)
            if y < self.height - 1:
                text.append("\n")
        return text


def clip(value: str, width: int, ellipsis: str = "…") -> str:
    if width <= 0:
        return ""
    if cell_len(value) <= width:
        return value
    out: list[str] = []
    used = 0
    target = max(0, width - cell_len(ellipsis))
    for char in value:
        w = cell_len(char)
        if used + w > target:
            break
        out.append(char)
        used += w
    return "".join(out) + ellipsis


def pad(value: str, width: int) -> str:
    value = clip(value, width)
    return value + " " * max(0, width - cell_len(value))


def _elapsed(node: TreeNode) -> str:
    start = node.started_at
    if not start:
        return ""
    try:
        dt = datetime.fromisoformat(start.replace("Z", "+00:00"))
        end = datetime.now(UTC)
        if node.ended_at:
            end = datetime.fromisoformat(node.ended_at.replace("Z", "+00:00"))
        seconds = max(0, int((end - dt).total_seconds()))
        return f"{seconds // 60:02d}:{seconds % 60:02d}"
    except ValueError:
        return ""


def _progress(node: TreeNode, width: int = 8) -> str:
    ratio = min(1.0, node.spent_tokens / node.budget_tokens) if node.budget_tokens else 0.0
    filled = round(ratio * width)
    bar = "█" * filled + "░" * max(0, width - filled)
    return f"{bar} {node.steps}步"


def _node_title(node: TreeNode, width: int) -> str:
    title = f"{node.id} · {node.title}"
    if node.pruned:
        title = "✗ " + title
    if node.kind == "review":
        title = "◇ " + title
    elif node.kind == "report":
        title = "▤ " + title
    return clip(title, width)


def _status(node: TreeNode) -> tuple[str, str]:
    style = STATE_STYLE.get(node.state, "white")
    dot = STATE_DOT.get(node.state, "·")
    label = STATE_LABEL.get(node.state, node.state)
    detail = ""
    if node.state == "failed" and node.error:
        detail = f" · {clip(node.error, 16)}"
    elif node.state == "committed":
        if node.score is not None:
            detail = f" · {node.score:.2f}"
        elif node.checkpoint:
            detail = f" · {node.checkpoint}"
    elif node.state == "running":
        detail = f" · {node.branch}"
    if node.pruned:
        detail = " · 已剪枝"
    return f"{dot} {label}{detail}", style


def render_canvas(
    layout: Layout,
    *,
    width: int,
    height: int,
    scroll_x: int = 0,
    scroll_y: int = 0,
    selected: str | None = None,
    hover: str | None = None,
    breadcrumb: str = "",
    options: LayoutOptions | None = None,
    show_minimap: bool = True,
    tick: int = 0,
    collapsed: set[str] | None = None,
) -> CanvasRender:
    options = options or LayoutOptions()
    width = int(width)
    height = int(height)
    scroll_x = int(scroll_x)
    scroll_y = int(scroll_y)
    grid = Grid(max(1, width), max(1, height))
    render = CanvasRender(text=Text(), content_width=layout.width, content_height=layout.height + 1)
    top = 1
    view_w, view_h, show_v, show_h = viewport_metrics(
        layout.width, layout.height, width, height, top=top
    )
    render.viewport_width = view_w
    render.viewport_height = view_h
    if breadcrumb:
        grid.text(0, 0, clip(breadcrumb, view_w), "bold #7dd3fc")
        grid.put(0, 0, "▌", "bold #38bdf8")

    def sx(x: int) -> int:
        return int(x) - scroll_x

    def sy(y: int) -> int:
        return top + int(y) - scroll_y

    # edges first
    for edge in layout.edges:
        points = [(sx(x), sy(y)) for x, y in edge.points]
        style = "grey37" if edge.pruned else "grey54"
        char = "╌" if edge.pruned else "─"
        vchar = "┊" if edge.pruned else "│"
        for index in range(len(points) - 1):
            (x1, y1), (x2, y2) = points[index], points[index + 1]
            if y1 == y2:
                grid.hline(x1, x2 - 1, y1, char, style)
            elif x1 == x2:
                grid.vline(x1, y1, y2, vchar, style)
        if len(points) >= 2:
            ex, ey = points[-1]
            grid.put(ex, ey, "▶", style)
        if len(points) == 4:
            lx, ly = points[1]
            grid.put(lx, ly, "╮" if points[2][1] > ly else "╯", style)
            grid.put(points[2][0], points[2][1], "╰" if points[2][1] > ly else "╭", style)

    # nodes
    for box in layout.boxes.values():
        node = box.node
        x = sx(box.x)
        y = sy(box.y)
        if x + box.w <= 0 or x >= view_w or y + box.h <= 0 or y >= top + view_h:
            continue
        node_rect = Rect(x, y, box.w, box.h)
        render.node_hits[node.id] = node_rect
        state_style = STATE_STYLE.get(node.state, "white")
        border_style = "bold bright_white" if node.id == selected else state_style
        if node.pruned:
            border_style = "grey37"
        if node.id == hover and node.id != selected:
            border_style = "underline " + state_style
        is_review = node.kind == "review"
        if is_review:
            tl, tr, bl, br, hz, vt = "╔", "╗", "╚", "╝", "═", "║"
        else:
            tl, tr, bl, br, hz, vt = "┌", "┐", "└", "┘", "─", "│"
        # top / bottom borders
        grid.hline(x + 1, x + box.w - 2, y, hz, border_style)
        grid.put(x, y, tl, border_style)
        grid.put(x + box.w - 1, y, tr, border_style)
        grid.hline(x + 1, x + box.w - 2, y + box.h - 1, hz, border_style)
        grid.put(x, y + box.h - 1, bl, border_style)
        grid.put(x + box.w - 1, y + box.h - 1, br, border_style)
        for row in range(y + 1, y + box.h - 1):
            grid.put(x, row, vt, border_style)
            grid.put(x + box.w - 1, row, vt, border_style)
        title = _node_title(node, box.w - 4)
        if node.children:
            folded = collapsed is not None and node.id in collapsed
            grid.put(x + 1, y, "▸" if folded else "▾", state_style)
            render.button_hits.append(("collapse", node.id, Rect(x + 1, y, 1, 1)))
        grid.text(x + 2, y, title, f"bold {state_style}")
        if box.h <= 3:
            action = node.action or node.title
            grid.text(x + 2, y + 1, clip(action, box.w - 4), state_style)
            continue
        action = node.action or "等待调度"
        grid.text(x + 2, y + 1, clip(action, box.w - 4), state_style)
        progress = _progress(node, 8)
        grid.text(x + 2, y + 2, clip(progress, box.w - 12), "grey70")
        elapsed = _elapsed(node)
        if elapsed:
            grid.text(x + box.w - 2 - len(elapsed), y + 2, elapsed, "grey58")
        status, status_style = _status(node)
        grid.text(x + 2, y + 3, clip(status, box.w - 4), status_style)
        # action buttons on the last content row
        button_y = y + box.h - 2
        buttons = [
            ("pause", "⏸", x + 2, 2),
            ("cancel", "✕", x + 6, 2),
            ("add", "＋", x + 10, 2),
        ]
        if node.state in {"committed", "failed", "rolled_back"}:
            buttons.append(("rollback", "↩", x + 14, 2))
        for action_name, glyph, bx, bw in buttons:
            if bx + bw <= x + box.w - 1:
                grid.put(bx, button_y, glyph, state_style)
                render.button_hits.append((action_name, node.id, Rect(bx, button_y, bw, 1)))
        if node.state == "running":
            pulse = "◆" if tick % 2 == 0 else "◇"
            grid.put(x + box.w - 3, button_y, pulse, "bold cyan")

    # minimap (2x2 cells per node), placed in a free corner if possible
    if show_minimap and view_w >= 70 and view_h >= 16 and layout.boxes:
        mm_w, mm_h = 22, 7
        bottom = top + view_h
        candidates = [
            (view_w - mm_w - 1, top),
            (view_w - mm_w - 1, bottom - mm_h - 1),
            (1, bottom - mm_h - 1),
        ]
        chosen = None
        for cx, cy in candidates:
            candidate = Rect(cx, cy, mm_w, mm_h)
            if not any(candidate.intersection(rect) for rect in render.node_hits.values()):
                chosen = (cx, cy)
                break
        if chosen is None:
            show_minimap = False
        else:
            mx, my = chosen
            grid.text(mx, my, "┌ minimap ──────────┐", "grey37")
            for box in layout.boxes.values():
                px = mx + 2 + int(box.x / max(1, layout.width) * (mm_w - 5))
                py = my + 2 + int(box.y / max(1, layout.height) * (mm_h - 3))
                if py >= my + mm_h - 1:
                    py = my + mm_h - 2
                style = STATE_STYLE.get(box.node.state, "white")
                if box.node.id == selected:
                    style = "reverse " + style
                grid.put(px, py, "▮", style)
                grid.put(px + 1, py, "▮", style)
                render.minimap_hits.append((box.node.id, Rect(px, py, 2, 1)))
            grid.text(mx, my + mm_h - 1, "└────────────────────┘", "grey37")

    # scrollbars: real, draggable thumbs (see TreeCanvas.on_mouse_*).
    if show_v:
        track = Rect(width - 1, top, 1, view_h)
        thumb_len, thumb_start = _thumb_geometry(top, view_h, view_h, layout.height, scroll_y)
        thumb = Rect(width - 1, thumb_start, 1, thumb_len)
        for row in range(track.y, track.y + track.h):
            grid.put(track.x, row, "░", "grey30")
        for row in range(thumb.y, thumb.y + thumb.h):
            grid.put(thumb.x, row, "█", "bold #7dd3fc")
        render.v_scrollbar = track
        render.v_thumb = thumb
        grid.put(width - 1, height - 1, " ", "")
    if show_h:
        track = Rect(0, height - 1, view_w, 1)
        thumb_len, thumb_start = _thumb_geometry(0, view_w, view_w, layout.width, scroll_x)
        thumb = Rect(thumb_start, height - 1, thumb_len, 1)
        for col in range(track.x, track.x + track.w):
            grid.put(col, track.y, "░", "grey30")
        for col in range(thumb.x, thumb.x + thumb.w):
            grid.put(col, thumb.y, "█", "bold #7dd3fc")
        render.h_scrollbar = track
        render.h_thumb = thumb
        grid.put(width - 1, height - 1, " ", "")

    render.text = grid.to_text()
    return render
