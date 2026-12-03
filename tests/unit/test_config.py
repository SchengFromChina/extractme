from __future__ import annotations

import tomllib

from extractme.case import create_case
from extractme.config.loader import load_case, load_config, write_config
from extractme.config.schema import AppConfig


def test_case_layout_and_meta(tmp_path):
    paths = create_case(tmp_path, "CASE-2026-010", examiner="张三", goal="分析内存")
    assert paths.case_toml.exists()
    assert paths.evidence.is_dir()
    assert paths.work.is_dir()
    assert paths.hashes.exists()
    assert paths.registry_db.exists()
    case, cfg = load_case(paths.root)
    assert case.case.id == "CASE-2026-010"
    assert case.case.examiner == "张三"
    assert cfg.workspace.lease_ttl_sec == 120


def test_config_precedence(tmp_path):
    user = tmp_path / "config.toml"
    user.write_text(
        "[tui]\nnode_width = 30\n[branches]\nmax_live = 4\n",
        encoding="utf-8",
    )
    tmp_path / "CASE-2026-011"
    paths = create_case(tmp_path, "CASE-2026-011")
    # case.toml overrides user
    data = tomllib.loads(paths.case_toml.read_text(encoding="utf-8"))
    data["branches"] = {"max_live": 3}
    import tomli_w

    with paths.case_toml.open("wb") as fh:
        tomli_w.dump(data, fh)
    cfg = load_config(paths.root, user_path=user, overrides={"branches": {"max_live": 2}})
    assert cfg.tui.node_width == 30
    assert cfg.branches.max_live == 2
    assert cfg.budget.default_tokens == 120000


def test_model_routing():
    cfg = AppConfig()
    provider, model = cfg.model_for("worker")
    assert provider == "deepseek"
    assert model == "deepseek-chat"
    assert cfg.model_for("reviewer") == ("opencode", "deepseek-v4.1-flash")


def test_write_and_reload_config(tmp_path):
    path = tmp_path / "config.toml"
    cfg = AppConfig()
    cfg.tui.node_width = 33
    write_config(cfg, path)
    loaded = load_config(user_path=path)
    assert loaded.tui.node_width == 33
