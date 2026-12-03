from __future__ import annotations

from pathlib import Path

import pytest

from extractme.skills import Skill, SkillLoader

EXPECTED_SKILLS = {
    "chain-of-custody",
    "disk-image-triage",
    "linux-artifacts",
    "malware-static-triage",
    "memory-triage",
    "pcap-triage",
    "report-writing",
    "reverse-engineering",
    "timeline-correlation",
    "windows-artifacts",
}

REQUIRED_HEADINGS = ("## 适用条件", "## 步骤", "## 输出", "## 证据引用要求", "## 失败处理")


def write_skill(
    root: Path,
    name: str,
    *,
    description: str = "测试 Skill",
    body: str = "# 测试\n\n## 适用条件\n- 测试\n\n## 步骤\n1. 测试\n\n## 输出\n- 测试\n\n## 证据引用要求\n- 测试\n\n## 失败处理\n- 测试\n",
    version: str = "1.0.0",
    requires_tools: str = "[hash.file, evidence.verify]",
    applies_to: str = "[memory]",
    outputs: str = "[report]",
) -> Path:
    directory = root / name
    directory.mkdir(parents=True)
    path = directory / "SKILL.md"
    path.write_text(
        "---\n"
        f"name: {name}\n"
        f"description: {description}\n"
        f'version: "{version}"\n'
        f"requires_tools: {requires_tools}\n"
        "requires_mcp: []\n"
        f"applies_to: {applies_to}\n"
        f"outputs: {outputs}\n"
        "---\n\n"
        f"{body}",
        encoding="utf-8",
    )
    return path


@pytest.fixture
def builtin_loader() -> SkillLoader:
    return SkillLoader(user_dirs=[])


def test_builtin_skills_load(builtin_loader: SkillLoader) -> None:
    skills = builtin_loader.list()

    assert {skill.name for skill in skills} == EXPECTED_SKILLS
    assert len(skills) == 10
    assert builtin_loader.warnings == []
    assert all(skill.path is not None and skill.path.name == "SKILL.md" for skill in skills)


def test_frontmatter_fields_complete(builtin_loader: SkillLoader) -> None:
    for skill in builtin_loader.list():
        assert skill.name
        assert skill.description
        assert skill.version
        assert isinstance(skill.requires_tools, list) and skill.requires_tools
        assert isinstance(skill.requires_mcp, list)
        assert isinstance(skill.applies_to, list) and skill.applies_to
        assert isinstance(skill.outputs, list) and skill.outputs
        assert skill.body.strip()
        assert skill.path is not None and skill.path.is_absolute()

        for heading in REQUIRED_HEADINGS:
            assert heading in skill.body, f"{skill.name} missing {heading}"

        # 单篇正文远小于 4k tokens, 按字符数做宽松守卫。
        assert len(skill.body) < 12_000, f"{skill.name} body is too large"


def test_match_memory_and_pcap(builtin_loader: SkillLoader) -> None:
    memory = builtin_loader.match(["memory"])
    assert memory, "expected a memory skill"
    assert memory[0].name == "memory-triage"

    pcap = builtin_loader.match("pcap", "分析 pcap 流量、DNS 与 HTTP 对象")
    assert pcap, "expected a pcap skill"
    assert pcap[0].name == "pcap-triage"

    limited = builtin_loader.match(["windows"], "EVTX 注册表", limit=1)
    assert len(limited) == 1
    assert limited[0].name == "windows-artifacts"


def test_render_interpolation(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    write_skill(
        builtin,
        "render-test",
        body="目标={{target}}, 未知={{unknown}}, 重复={{ target }}。\n\n"
        "## 适用条件\n- x\n\n## 步骤\n1. x\n\n## 输出\n- x\n\n"
        "## 证据引用要求\n- x\n\n## 失败处理\n- x\n",
    )
    loader = SkillLoader(builtin_dir=builtin, user_dirs=[])

    rendered = loader.render("render-test", {"target": "CASE-1", "unknown": "已提供"})
    assert "目标=CASE-1" in rendered
    assert "未知=已提供" in rendered
    assert "重复=CASE-1" in rendered

    skill = loader.get("render-test")
    assert isinstance(skill, Skill)
    assert "{{unknown}}" in loader.render(skill)

    with pytest.raises(KeyError):
        loader.render("missing-skill")


def test_bad_yaml_is_skipped(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    write_skill(builtin, "good-skill")

    bad = builtin / "bad-yaml"
    bad.mkdir()
    (bad / "SKILL.md").write_text("---\nname: [unclosed\ndescription: broken\n---\nbody\n", encoding="utf-8")

    no_frontmatter = builtin / "no-frontmatter"
    no_frontmatter.mkdir()
    (no_frontmatter / "SKILL.md").write_text("# just markdown\n", encoding="utf-8")

    missing_file = builtin / "missing-file"
    missing_file.mkdir()

    loader = SkillLoader(builtin_dir=builtin, user_dirs=[])

    assert [skill.name for skill in loader.list()] == ["good-skill"]
    assert any("invalid YAML" in warning for warning in loader.warnings)
    assert any("missing YAML front-matter" in warning for warning in loader.warnings)
    assert any("SKILL.md missing" in warning for warning in loader.warnings)


def test_user_override(tmp_path: Path) -> None:
    builtin = tmp_path / "builtin"
    user = tmp_path / "user"
    write_skill(builtin, "memory-triage", body="# builtin\n\n## 适用条件\n- x\n\n## 步骤\n1. x\n\n"
                 "## 输出\n- x\n\n## 证据引用要求\n- x\n\n## 失败处理\n- x\n")
    write_skill(user, "memory-triage", body="# user override\n\n## 适用条件\n- x\n\n## 步骤\n1. x\n\n"
                 "## 输出\n- x\n\n## 证据引用要求\n- x\n\n## 失败处理\n- x\n")

    loader = SkillLoader(builtin_dir=builtin, user_dirs=[user])

    skill = loader.get("memory-triage")
    assert skill is not None
    assert "user override" in skill.body
    assert [item.name for item in loader.list()] == ["memory-triage"]


def test_missing_tools(builtin_loader: SkillLoader) -> None:
    skill = builtin_loader.get("memory-triage")
    assert skill is not None

    available = ["evidence.add", "evidence.verify", "mem.symbols"]
    missing = builtin_loader.missing_tools(skill, available)
    assert missing == [tool for tool in skill.requires_tools if tool not in available]
    assert "mem.run" in missing

    assert builtin_loader.missing_tools(skill, list(skill.requires_tools)) == []
