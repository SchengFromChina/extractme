from __future__ import annotations

from types import SimpleNamespace

import pytest
from textual.app import App

from extractme.orchestration.tree import TreeNode
from extractme.tui.canvas import TreeCanvas
from extractme.tui.layout import LayoutOptions, layout_tree
from extractme.tui.render import render_canvas, viewport_metrics


def _tree() -> tuple[dict[str, TreeNode], str]:
    root = TreeNode(
        id="N001",
        title="root",
        state="committed",
        children=["N002", "N003", "N004", "N005"],
    )
    nodes = {"N001": root}
    for index in range(2, 6):
        nodes[f"N00{index}"] = TreeNode(
            id=f"N00{index}",
            parent="N001",
            title=f"child {index}",
            state="running",
        )
    return nodes, root.id


def test_viewport_metrics_reserves_room_for_bars():
    # Content fits without bars.
    assert viewport_metrics(40, 10, 40, 12) == (40, 11, False, False)
    # Vertical bar needs a column and a horizontal bar a row.
    view_w, view_h, show_v, show_h = viewport_metrics(64, 27, 40, 12)
    assert (view_w, view_h, show_v, show_h) == (39, 10, True, True)
    # Exactly as wide as the viewport triggers a vertical bar when content is
    # taller, which in turn makes the content too wide and needs a horizontal bar.
    assert viewport_metrics(40, 50, 40, 12)[2:] == (True, True)


def test_render_draws_scrollbars_only_on_overflow():
    nodes, root_id = _tree()
    layout = layout_tree(nodes, root_id, options=LayoutOptions())

    fits = render_canvas(layout, width=120, height=40)
    assert fits.v_scrollbar is None and fits.h_scrollbar is None

    out = render_canvas(layout, width=40, height=12, breadcrumb="根 / N001")
    assert out.v_scrollbar is not None and out.v_thumb is not None
    assert out.h_scrollbar is not None and out.h_thumb is not None
    assert out.v_scrollbar.x == 39
    assert out.h_scrollbar.y == 11
    assert out.v_thumb.w == 1 and out.v_thumb.y == out.v_scrollbar.y
    assert out.h_thumb.h == 1 and out.h_thumb.x == out.h_scrollbar.x
    # Bars are drawn with track and thumb glyphs.
    lines = out.text.plain.splitlines()
    assert "█" in lines[out.v_thumb.y] and "░" in lines[out.h_scrollbar.y]


def test_render_thumb_tracks_scroll_offset():
    nodes, root_id = _tree()
    layout = layout_tree(nodes, root_id, options=LayoutOptions())
    top = render_canvas(layout, width=40, height=12, scroll_x=0, scroll_y=0)
    bottom = render_canvas(
        layout,
        width=40,
        height=12,
        scroll_x=layout.width - top.viewport_width,
        scroll_y=layout.height - top.viewport_height,
    )
    assert bottom.v_thumb is not None and top.v_thumb is not None
    assert bottom.h_thumb is not None and top.h_thumb is not None
    assert bottom.v_thumb.y > top.v_thumb.y
    assert bottom.h_thumb.x > top.h_thumb.x
    assert bottom.v_thumb.y + bottom.v_thumb.h <= bottom.v_scrollbar.y + bottom.v_scrollbar.h
    assert bottom.h_thumb.x + bottom.h_thumb.w <= bottom.h_scrollbar.x + bottom.h_scrollbar.w


class _CanvasApp(App):
    def __init__(self, tree_service: SimpleNamespace):
        super().__init__()
        self.tree_service = tree_service

    def compose(self):
        yield TreeCanvas(self.tree_service, id="canvas")


def _canvas_tree() -> SimpleNamespace:
    nodes, root_id = _tree()
    return SimpleNamespace(nodes=nodes, root=root_id, get=lambda node_id: nodes.get(node_id))


@pytest.mark.asyncio
async def test_canvas_scrollbar_can_be_dragged():
    app = _CanvasApp(_canvas_tree())
    async with app.run_test(size=(40, 12)) as pilot:
        await pilot.pause()
        canvas = app.query_one("#canvas", TreeCanvas)
        result = canvas._render_result
        assert result is not None
        assert result.v_scrollbar is not None and result.v_thumb is not None
        assert result.h_scrollbar is not None and result.h_thumb is not None

        # Drag the vertical thumb down.
        x = result.v_thumb.x
        y = result.v_thumb.y
        await pilot.mouse_down("#canvas", offset=(x, y))
        await pilot.hover("#canvas", offset=(x, y + 4))
        await pilot.mouse_up("#canvas", offset=(x, y + 4))
        await pilot.pause()
        assert canvas.view_y > 0
        first_y = canvas.view_y

        # Drag the horizontal thumb right.
        hx = result.h_thumb.x + 1
        hy = result.h_thumb.y
        await pilot.mouse_down("#canvas", offset=(hx, hy))
        await pilot.hover("#canvas", offset=(hx + 10, hy))
        await pilot.mouse_up("#canvas", offset=(hx + 10, hy))
        await pilot.pause()
        assert canvas.view_x > 0

        # Clicking the vertical track near the bottom jumps to the end.
        await pilot.click("#canvas", offset=(x, result.v_scrollbar.y + result.v_scrollbar.h - 1))
        await pilot.pause()
        assert canvas.view_y == canvas._layout.height - canvas._render_result.viewport_height
        assert canvas.view_y >= first_y
        end_thumb = canvas._render_result.v_thumb
        assert end_thumb is not None
        assert end_thumb.y + end_thumb.h == result.v_scrollbar.y + result.v_scrollbar.h
