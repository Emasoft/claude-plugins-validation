"""Tests for scripts/add_component.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import add_component as ac  # noqa: E402


@pytest.fixture
def plugin(tmp_path):
    p = tmp_path / "p"
    (p / ".claude-plugin").mkdir(parents=True)
    (p / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "p", "version": "0.1.0", "description": "x"}),
    )
    return p


# ── add_skill ────────────────────────────────────────────────────────────────


def test_add_skill_creates_dir_and_skill_md(plugin):
    rc = ac.add_skill(plugin, "my-skill", "What it does", force=False)
    assert rc == 0
    skill_md = plugin / "skills" / "my-skill" / "SKILL.md"
    assert skill_md.is_file()
    text = skill_md.read_text(encoding="utf-8")
    assert "name: my-skill" in text
    assert "description: What it does" in text


def test_add_skill_refuses_overwrite_without_force(plugin):
    ac.add_skill(plugin, "x", "first", force=False)
    rc = ac.add_skill(plugin, "x", "second", force=False)
    assert rc == 1


def test_add_skill_overwrites_with_force(plugin):
    ac.add_skill(plugin, "x", "first", force=False)
    rc = ac.add_skill(plugin, "x", "second", force=True)
    assert rc == 0
    text = (plugin / "skills" / "x" / "SKILL.md").read_text()
    assert "second" in text


# ── add_skill + cpv-the-skills-menu catalog sync (TRDD-9dd64dbf) ─────────────────


def _seed_the_skills_menu(plugin: Path) -> Path:
    """Create a minimal cpv-the-skills-menu/SKILL.md so add_skill registers new skills."""
    catalog_dir = plugin / "skills" / "cpv-the-skills-menu"
    catalog_dir.mkdir(parents=True)
    catalog = catalog_dir / "SKILL.md"
    catalog.write_text(
        """---
name: cpv-the-skills-menu
description: "Dynamic skill menu for the p plugin."
user-invocable: false
allowed-tools: Read
---

# cpv-the-skills-menu

## Plugin Skills

| # | Domain | Skills |
|---|--------|--------|
| 1 | Validate | `existing-skill` |
""",
        encoding="utf-8",
    )
    return catalog


def test_add_skill_registers_in_catalog_when_method_adopted(plugin):
    catalog = _seed_the_skills_menu(plugin)
    rc = ac.add_skill(plugin, "freshly-added", "Does the thing", force=False)
    assert rc == 0
    body = catalog.read_text(encoding="utf-8")
    assert "freshly-added" in body, "new skill must be appended to cpv-the-skills-menu/SKILL.md when the catalog exists"
    # existing entry preserved
    assert "existing-skill" in body


def test_add_skill_no_catalog_change_when_method_not_adopted(plugin):
    # No cpv-the-skills-menu/SKILL.md → no catalog to update, but add_skill must still succeed.
    rc = ac.add_skill(plugin, "freshly-added", "Does the thing", force=False)
    assert rc == 0
    catalog = plugin / "skills" / "cpv-the-skills-menu" / "SKILL.md"
    assert not catalog.exists()


def test_add_skill_never_lists_the_skills_menu_itself(plugin):
    catalog = _seed_the_skills_menu(plugin)
    before = catalog.read_text(encoding="utf-8")
    # Adding `cpv-the-skills-menu` again would be recursive self-reference.
    ac.add_skill(plugin, "cpv-the-skills-menu", "should be skipped", force=True)
    after = catalog.read_text(encoding="utf-8")
    # The catalog's "Plugin Skills" table must not gain a `cpv-the-skills-menu` row.
    assert after.count("cpv-the-skills-menu") == before.count("cpv-the-skills-menu"), (
        "cpv-the-skills-menu must never list itself in its own Plugin Skills table"
    )


def test_add_skill_idempotent_when_already_listed(plugin):
    catalog = _seed_the_skills_menu(plugin)
    ac.add_skill(plugin, "freshly-added", "v1", force=False)
    first = catalog.read_text(encoding="utf-8")
    # Re-add the same skill → catalog must not grow.
    ac.add_skill(plugin, "freshly-added", "v2", force=True)
    second = catalog.read_text(encoding="utf-8")
    assert first == second, "re-adding the same skill must be idempotent on the catalog"


# ── add_agent ────────────────────────────────────────────────────────────────


def test_add_agent_creates_md_with_tools(plugin):
    rc = ac.add_agent(plugin, "ag", "agent desc", "Read, Bash", force=False)
    assert rc == 0
    text = (plugin / "agents" / "ag.md").read_text()
    assert "name: ag" in text
    assert "tools: Read, Bash" in text


def test_add_agent_no_tools_omits_field(plugin):
    rc = ac.add_agent(plugin, "ag", "desc", "", force=False)
    assert rc == 0
    text = (plugin / "agents" / "ag.md").read_text()
    assert "tools:" not in text


# ── add_command ──────────────────────────────────────────────────────────────


def test_add_command_creates_md(plugin):
    rc = ac.add_command(plugin, "do", "command desc", "Bash(uv:*)", force=False)
    assert rc == 0
    text = (plugin / "commands" / "do.md").read_text()
    frontmatter = text.split("---")[1]
    # Claude Code ignores `name` in a command file (skills.md): the file name is the command name.
    assert "name:" not in frontmatter
    assert "description: command desc" in frontmatter
    assert "allowed-tools: Bash(uv:*)" in text
    assert "user-invocable: true" in text


def test_add_command_default_allowed_tools(plugin):
    rc = ac.add_command(plugin, "do", "x", "", force=False)
    assert rc == 0
    text = (plugin / "commands" / "do.md").read_text()
    assert "allowed-tools: Bash" in text


# ── add_hook ─────────────────────────────────────────────────────────────────


def test_add_hook_creates_hooks_json(plugin):
    rc = ac.add_hook(plugin, "PreToolUse", "echo hi")
    assert rc == 0
    data = json.loads((plugin / "hooks" / "hooks.json").read_text())
    assert "hooks" in data
    assert "PreToolUse" in data["hooks"]
    assert data["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "echo hi"


def test_add_hook_appends_to_existing(plugin):
    ac.add_hook(plugin, "PreToolUse", "first")
    ac.add_hook(plugin, "PreToolUse", "second")
    data = json.loads((plugin / "hooks" / "hooks.json").read_text())
    assert len(data["hooks"]["PreToolUse"]) == 2


def test_add_hook_idempotent_dup_skipped(plugin):
    ac.add_hook(plugin, "Stop", "echo same")
    ac.add_hook(plugin, "Stop", "echo same")
    data = json.loads((plugin / "hooks" / "hooks.json").read_text())
    assert len(data["hooks"]["Stop"]) == 1


# ── add_mcp ──────────────────────────────────────────────────────────────────


def test_add_mcp_stdio(plugin):
    rc = ac.add_mcp(plugin, "my-server", "node /path/to/server.js", "")
    assert rc == 0
    data = json.loads((plugin / ".mcp.json").read_text())
    assert "my-server" in data["mcpServers"]
    assert data["mcpServers"]["my-server"]["command"] == "node /path/to/server.js"


def test_add_mcp_http(plugin):
    rc = ac.add_mcp(plugin, "remote", "", "https://api.example.com/mcp")
    assert rc == 0
    data = json.loads((plugin / ".mcp.json").read_text())
    assert data["mcpServers"]["remote"]["type"] == "http"
    assert data["mcpServers"]["remote"]["url"] == "https://api.example.com/mcp"


def test_add_mcp_dup_skipped(plugin):
    ac.add_mcp(plugin, "srv", "cmd", "")
    ac.add_mcp(plugin, "srv", "different-cmd", "")
    data = json.loads((plugin / ".mcp.json").read_text())
    # First-write wins; second is skipped without complaint.
    assert data["mcpServers"]["srv"]["command"] == "cmd"
