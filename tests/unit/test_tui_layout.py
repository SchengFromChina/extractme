from __future__ import annotations

from rich.cells import cell_len

from extractme.case import create_case
from extractme.config.loader import load_case
from extractme.orchestration.tree import TreeService
from extractme.tui.layout import LayoutOptions, layout_tree
from extractme.tui.render import clip, render_canvas


def _tree(tmp_path):
    paths = create_case(tmp_path, "CASE-2026-020")
    _, config = load_case(paths.root)
    from extractme.workspace.registry import Registry

    tree = TreeService(paths, "CASE-2026-020", config, registry=Registry(paths.registry_db))
    root = tree.ensure_root()
    a = tree.add_task(root.id, title="磁盘初筛", goal="disk")
    b = tree.add_task(root.id, title="内存初筛", goal="memory")
    c = tree.add_task(a.id, title="时间线", goal="timeline")
    return tree, root, a, b, c


def test_layout_is_left_to_right_and_centered(tmp_path):
    tree, root, a, b, c = _tree(tmp_path)
    layout = layout_tree(tree.nodes, root.id, options=LayoutOptions())
    assert layout.boxes[root.id].x == 0
    assert layout.boxes[a.id].x == 28 + 6
    assert layout.boxes[c.id].x == 2 * (28 + 6)
    assert layout.boxes[root.id].y == (layout.boxes[a.id].y + layout.boxes[b.id].y) // 2
    assert layout.width > 0 and layout.height > 0
    assert len(layout.edges) == 3


def test_cjk_clip_uses_cell_width():
    assert clip("内存取证分析", 8) == "内存取…"
    assert cell_len(clip("内存取证分析", 9)) <= 9
    assert clip("abcdef", 4) == "abc…"


def test_render_canvas_hit_regions(tmp_path):
    tree, root, a, _b, _c = _tree(tmp_path)
    layout = layout_tree(tree.nodes, root.id, options=LayoutOptions())
    result = render_canvas(layout, width=120, height=40, selected=a.id, breadcrumb="根 / N001")
    assert "N001" in result.text.plain
    assert root.id in result.node_hits
    assert any(node_id == a.id for _, node_id, _ in result.button_hits)
    for rect in result.node_hits.values():
        assert rect.w == 28 and rect.h == 6


def test_pruned_ghost_and_focus(tmp_path):
    tree, root, a, _b, _c = _tree(tmp_path)
    a.pruned = True
    ghost = layout_tree(tree.nodes, root.id, options=LayoutOptions(), show_pruned="ghost")
    assert a.id in ghost.boxes
    hidden = layout_tree(tree.nodes, root.id, options=LayoutOptions(), show_pruned="hide")
    assert a.id not in hidden.boxes
    focused = layout_tree(tree.nodes, root.id, options=LayoutOptions(), focus=a.id)
    assert focused.root == a.id
    assert root.id not in focused.boxes
