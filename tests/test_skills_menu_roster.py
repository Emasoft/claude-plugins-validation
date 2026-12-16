"""Expert-agent roster in the skills menu (owner order 2026-12-16, card YRNHO0K2).

Covers the deterministic script ``cpv_agent_roster.py`` both ways (drift is found, a clean roster
passes), CPV's own roster, the two user-invocable skills and the agent they fork, and the canon
choice of ``standardize_plugin.py`` (publishing only, or publishing plus skills menu plus roster).
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path

import pytest

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = PLUGIN_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_agent_roster as roster  # noqa: E402
import standardize_plugin as std  # noqa: E402

MENU_STUB = (
    "---\nname: demo-the-skills-menu\ndescription: menu\n---\n\n# Menu\n\n## Overview\n\ntext\n\n"
    "## Invocation rules\n\nrules\n"
)


def _agent(root: Path, name: str, model: str | None = "sonnet", effort: str | None = "medium", desc: str = "Does work.") -> None:
    lines = ["---", f"name: {name}", f"description: {desc}"]
    if model:
        lines.append(f"model: {model}")
    if effort:
        lines.append(f"effort: {effort}")
    lines += ["---", "", "body", ""]
    (root / "agents").mkdir(exist_ok=True)
    (root / "agents" / f"{name}.md").write_text("\n".join(lines), encoding="utf-8")


def _plugin(tmp_path: Path, menu: str | None = MENU_STUB) -> Path:
    root = tmp_path / "demo"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "demo", "version": "0.1.0"}))
    if menu is not None:
        (root / "skills" / "demo-the-skills-menu").mkdir(parents=True)
        (root / "skills" / "demo-the-skills-menu" / "SKILL.md").write_text(menu, encoding="utf-8")
    return root


def _menu_text(root: Path) -> str:
    return (root / "skills" / "demo-the-skills-menu" / "SKILL.md").read_text(encoding="utf-8")


def _ref_path(root: Path) -> Path:
    return root / "skills" / "demo-the-skills-menu" / "references" / "expert-agents.md"


def _ref_text(root: Path) -> str:
    return _ref_path(root).read_text(encoding="utf-8")


def _fill_prose(root: Path, name: str, stage: str = "Validate") -> None:
    path = _ref_path(root)
    path.write_text(
        path.read_text(encoding="utf-8").replace("| unclassified | `" + name + "` | Does work. | — |", f"| {stage} | `{name}` | Runs checks | Fixing |"),
        encoding="utf-8",
    )


class TestRosterScript:
    def test_no_menu_is_reported_and_nothing_is_created(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path, menu=None)
        _agent(root, "a-agent")
        assert roster.check(root) == ["no skills menu found (skills/*the-skills-menu/SKILL.md)"]
        menu, changes = roster.sync(root)
        assert menu is None and "create it with the cpv-the-skills-menu-create skill" in changes[0]

    def test_write_creates_the_reference_and_links_it_from_the_menu(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent", model="haiku", effort="low")
        _agent(root, "b-agent", model=None, effort=None)
        menu, changes = roster.sync(root)
        assert menu is not None and "created references/expert-agents.md" in changes
        assert roster.START in text and roster.END in text
        # The validator requires a Table of Contents section in every reference file.
        assert "## Table of Contents" in text and "(#roster)" in text
        assert roster.START in text and roster.END in text
        assert "| unclassified | `a-agent` | Does work. | — | haiku | low | `Agent(subagent_type=\"demo:a-agent\")` |" in text
        assert "`b-agent` | Does work. | — | inherit | default |" in text
        # The menu keeps only a short linking section, placed before the invocation section.
        menu_text = _menu_text(root)
        assert roster.START not in menu_text and "(references/expert-agents.md)" in menu_text
        assert menu_text.index("## Expert agents by stage") < menu_text.index("## Invocation rules")

    def test_a_clean_check_needs_prose_first(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent")
        roster.sync(root)
        assert any("placeholder" in p for p in roster.check(root))
        _fill_prose(root, "a-agent")
        assert roster.check(root) == []

    def test_write_keeps_prose_and_fixes_drifted_cells(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent", model="sonnet", effort="medium")
        roster.sync(root)
        _fill_prose(root, "a-agent")
        _agent(root, "a-agent", model="opus", effort="high")  # the agent is re-pinned
        assert any("roster model" in p for p in roster.check(root))
        roster.sync(root)
        assert "| Validate | `a-agent` | Runs checks | Fixing | opus | high |" in _ref_text(root)
        assert roster.check(root) == []

    def test_a_new_agent_is_appended_and_a_gone_agent_is_dropped(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent")
        roster.sync(root)
        _fill_prose(root, "a-agent")
        _agent(root, "b-agent")
        assert "agent b-agent has no roster row" in roster.check(root)
        (root / "agents" / "a-agent.md").unlink()
        _menu, changes = roster.sync(root)
        assert "added b-agent" in changes and "dropped a-agent (no such agent)" in changes
        assert "`a-agent`" not in _ref_text(root)

    def test_a_row_for_a_missing_agent_is_reported_by_check(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent")
        roster.sync(root)
        _fill_prose(root, "a-agent")
        (root / "agents" / "a-agent.md").unlink()
        assert "roster row a-agent names no agent in agents/" in roster.check(root)

    def test_the_old_plain_agents_table_is_replaced(self, tmp_path: Path) -> None:
        old = MENU_STUB.replace("## Invocation rules", "## Agents (specialist workers)\n\n| a | b |\n|---|---|\n| x | y |\n\n## Invocation rules")
        root = _plugin(tmp_path, menu=old)
        _agent(root, "a-agent")
        roster.sync(root)
        text = _menu_text(root)
        assert "## Agents (specialist workers)" not in text and "## Expert agents by stage" in text
        assert "## Invocation rules" in text

    def test_a_pipe_in_a_description_does_not_break_the_row(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent", desc="Runs a | b checks.")
        roster.sync(root)
        parsed = roster.parse_block(_ref_text(root))
        assert parsed is not None and "a-agent" in parsed[0]

    def test_a_plugin_with_no_agents_writes_nothing(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        menu, changes = roster.sync(root)
        assert menu is not None and changes == [] and not _ref_path(root).exists()

    def test_dry_run_writes_nothing(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent")
        before = _menu_text(root)
        _menu, changes = roster.sync(root, dry_run=True)
        assert changes and _menu_text(root) == before and not _ref_path(root).exists()


    def test_an_older_roster_inside_skill_md_is_moved_out_keeping_its_prose(self, tmp_path: Path) -> None:
        root = _plugin(tmp_path)
        _agent(root, "a-agent", model="haiku", effort="low")
        old_block = (
            "## Expert agents by stage\n\nold intro\n\n" + roster.START + "\n" + roster.HEADER + "\n" + roster.DIVIDER + "\n"
            "| Validate | `a-agent` | Hand written use | Hand written not for | haiku | low | `Agent(subagent_type=\"demo:a-agent\")` |\n"
            + roster.END + "\n\n"
        )
        menu = root / "skills" / "demo-the-skills-menu" / "SKILL.md"
        menu.write_text(MENU_STUB.replace("## Invocation rules", old_block + "## Invocation rules"), encoding="utf-8")
        _menu, changes = roster.sync(root)
        assert any("moved the roster out of SKILL.md" in c for c in changes)
        assert roster.START not in _menu_text(root) and "old intro" not in _menu_text(root)
        assert "Hand written use" in _ref_text(root) and roster.check(root) == []


class TestCpvRoster:
    def test_cpv_own_roster_is_in_step_with_its_agents(self) -> None:
        assert roster.check(PLUGIN_ROOT) == []

    def test_every_agent_has_a_row_with_its_own_pin(self) -> None:
        agents = roster.load_agents(PLUGIN_ROOT)
        assert len(agents) >= 15
        ref = PLUGIN_ROOT / "skills" / "cpv-the-skills-menu" / "references" / "expert-agents.md"
        parsed = roster.parse_block(ref.read_text(encoding="utf-8"))
        assert parsed is not None
        rows, _order = parsed
        for agent in agents:
            assert rows[agent.name][1][4:6] == [agent.model, agent.effort], agent.name
            assert agent.model != "inherit" and agent.effort != "default", f"{agent.name} pins nothing"


class TestSkillsAndAgent:
    @pytest.mark.parametrize("skill", ["cpv-add-expert-agents-to-skill-menu", "cpv-the-skills-menu-create"])
    def test_both_skills_fork_the_same_expert_agent(self, skill: str) -> None:
        from cpv_validation_common import parse_frontmatter

        fm, _body, _end = parse_frontmatter((PLUGIN_ROOT / "skills" / skill / "SKILL.md").read_text(encoding="utf-8"))
        assert fm is not None
        assert fm["user-invocable"] is True
        assert fm["context"] == "fork"
        assert fm["agent"] == "claude-plugins-validation:cpv-skills-menu-agent"
        assert (PLUGIN_ROOT / "agents" / "cpv-skills-menu-agent.md").is_file()

    def test_the_create_skill_adds_the_roster_by_default(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "cpv-the-skills-menu-create" / "SKILL.md").read_text(encoding="utf-8")
        assert "Add the expert-agent roster (always, by default)" in text
        assert "cpv_agent_roster.py" in text

    def test_the_roster_skill_calls_the_create_skill_when_there_is_no_menu(self) -> None:
        text = (PLUGIN_ROOT / "skills" / "cpv-add-expert-agents-to-skill-menu" / "SKILL.md").read_text(encoding="utf-8")
        assert "claude-plugins-validation:cpv-the-skills-menu-create" in text
        assert "--check" in text and "--write" in text


class TestCanonChoice:
    @pytest.mark.parametrize(
        ("skills_menu", "no_skills_menu", "force", "expected"),
        [
            (False, False, False, False),  # plain run: unchanged
            (False, False, True, True),  # --force-templates alone keeps migrating agents (legacy)
            (True, False, False, True),  # --skills-menu: publishing + menu + roster
            (True, False, True, True),
            (False, True, True, False),  # --no-skills-menu: publishing only, even under --force-templates
            (False, True, False, False),
        ],
    )
    def test_want_skills_menu_truth_table(self, skills_menu: bool, no_skills_menu: bool, force: bool, expected: bool) -> None:
        ns = argparse.Namespace(skills_menu=skills_menu, no_skills_menu=no_skills_menu, force_templates=force)
        assert std._want_skills_menu(ns) is expected

    @staticmethod
    def _demo(tmp_path: Path) -> Path:
        root = tmp_path / "demo"
        (root / ".claude-plugin").mkdir(parents=True)
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "demo", "version": "0.1.0", "description": "demo plugin for a test"}))
        (root / "skills" / "do-it").mkdir(parents=True)
        (root / "skills" / "do-it" / "SKILL.md").write_text("---\nname: do-it\ndescription: Do the thing. Use when asked.\n---\n\n# do-it\n")
        _agent(root, "demo-agent", model="haiku", effort="low")
        return root

    @staticmethod
    def _run(root: Path, *flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPTS / "standardize_plugin.py"), str(root), *flags],
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def test_skills_menu_creates_menu_and_roster_together(self, tmp_path: Path) -> None:
        root = self._demo(tmp_path)
        result = self._run(root, "--skills-menu")
        assert "Expert-agent roster" in result.stdout
        menu = (root / "skills" / "cpv-the-skills-menu" / "SKILL.md").read_text(encoding="utf-8")
        ref = (root / "skills" / "cpv-the-skills-menu" / "references" / "expert-agents.md").read_text(encoding="utf-8")
        assert "references/expert-agents.md" in menu
        assert "`demo-agent`" in ref and "| haiku | low |" in ref
        assert "cpv-the-skills-menu" in (root / "agents" / "demo-agent.md").read_text(encoding="utf-8")

    def test_no_skills_menu_leaves_agents_menu_and_roster_alone_even_when_forced(self, tmp_path: Path) -> None:
        root = self._demo(tmp_path)
        agent_before = (root / "agents" / "demo-agent.md").read_text(encoding="utf-8")
        result = self._run(root, "--force-templates", "--no-skills-menu")
        assert "Fix Mode" in result.stdout and "cpv-the-skills-menu migration" not in result.stdout  # the canon ran, minus the menu
        assert not (root / "skills" / "cpv-the-skills-menu").exists()
        assert (root / "agents" / "demo-agent.md").read_text(encoding="utf-8") == agent_before

    def test_the_two_flags_exclude_each_other(self, tmp_path: Path) -> None:
        root = self._demo(tmp_path)
        result = self._run(root, "--skills-menu", "--no-skills-menu")
        assert result.returncode == 2 and "exclude each other" in result.stderr
