from __future__ import annotations

import pytest

from extractme.case import create_case
from extractme.tui.app import ExtractMeApp


@pytest.mark.asyncio
async def test_tui_smoke_and_fake_run(tmp_path):
    paths = create_case(tmp_path, "CASE-2026-021", goal="demo")
    app = ExtractMeApp(paths.root, fake=True)
    app.auto_confirm = True
    async with app.run_test(size=(120, 40)) as pilot:
        await pilot.pause()
        assert app.canvas is not None
        assert app.canvas.size.width > 20
        result = await app._run_goal("find artifacts")
        await pilot.pause()
        assert result is not None and result.committed >= 1
        assert len(app.orchestrator.tree.nodes) >= 3
        await pilot.press("h")
        await pilot.press("P")
        await pilot.press("P")
        await pilot.press("f")
        await pilot.press("escape")
        await pilot.pause()
        # Mouse: click selects the root, double-click focuses it, Escape returns.
        root_box = app.canvas._layout.boxes["N001"]
        click_at = (root_box.x + 5, 1 + root_box.y - app.canvas.scroll_y + 2)
        await pilot.click("#canvas", offset=click_at)
        await pilot.double_click("#canvas", offset=click_at)
        await pilot.pause()
        assert app.canvas.focus_node is not None
        await pilot.press("escape")
        await pilot.pause()
        assert app.canvas.focus_node is None
        await pilot.press("slash")
        await pilot.pause()
        assert app.screen.__class__.__name__ == "CommandPalette"
        await pilot.press("escape")
        await pilot.pause()
        svg = app.export_screenshot()
        assert "ExtractMe" in svg
        assert "N001" in svg
        paths_report = await app.orchestrator.generate_report(confirm=False, formats=("md",))
        assert paths_report
    if app.orchestrator:
        app.orchestrator.close()


@pytest.mark.asyncio
async def test_tui_empty_case(tmp_path):
    app = ExtractMeApp(None, fake=True)
    async with app.run_test(size=(80, 24)) as pilot:
        await pilot.pause()
        assert app.orchestrator is None
        assert app.query_one("#empty")
