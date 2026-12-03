from __future__ import annotations

from pathlib import Path

from rich.cells import cell_len

from extractme.orchestration.tree import TreeNode
from extractme.tui.layout import LayoutOptions, layout_tree
from extractme.tui.render import render_canvas

SNAPSHOT = Path(__file__).resolve().parent.parent / "snapshots" / "tui_80x24.txt"


def test_canvas_80x24_snapshot():
    root = TreeNode(
        id="N001",
        title="案件分析",
        state="committed",
        action="协调完成",
        branch="N001",
        budget_tokens=120000,
        spent_tokens=24000,
        steps=3,
        score=0.82,
        children=["N002"],
    )
    child = TreeNode(
        id="N002",
        parent="N001",
        title="内存初筛",
        state="running",
        action="malfind 扫描注入区域",
        branch="N002",
        budget_tokens=40000,
        spent_tokens=12000,
        steps=2,
    )
    layout = layout_tree({"N001": root, "N002": child}, "N001", options=LayoutOptions())
    out = render_canvas(
        layout,
        width=80,
        height=24,
        selected="N002",
        breadcrumb="根 / N001 · 案件分析",
        show_minimap=False,
    )
    assert out.text.plain == SNAPSHOT.read_text(encoding="utf-8")
    for line in out.text.plain.splitlines():
        assert cell_len(line) <= 80
