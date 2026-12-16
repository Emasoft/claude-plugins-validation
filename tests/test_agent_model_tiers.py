#!/usr/bin/env python3
"""Tests for the agent model and effort pins.

**Owner order 2026-12-16 reverses the v2.102.0 no-pinning policy.** Earlier revisions used a
per-agent model tier (TRDD-82e836dc), v2.102.0 removed it because a `model:` frontmatter
forces an in-line switch that fragments the prompt cache (CA-04). That premise holds for a
command or a skill, which run inline in the session. It does not hold for an agent: a
non-fork subagent runs in its own conversation with its own prompt cache (Claude Code docs,
sub-agents and prompt-caching). CA-04 now exempts agents, and every CPV agent pins the
minimum model and effort judged enough for its job. The skills-menu roster copies those pins
(`scripts/cpv_agent_roster.py`), so a main agent spawns each expert with the right pair.

The architectural invariants from the menu-unification line of TRDDs are
still enforced here because they are independent of the model field:

* **TRDD-bcbceeed** (v2.89.0): the four `*-menu` haiku dispatcher subagents
  were deleted — subagents cannot spawn other subagents per the Anthropic
  spec (https://code.claude.com/docs/en/sub-agents), so a menu-subagent
  dispatch chain is a documented no-op. They must stay deleted.
* **TRDD-c50531c2** (v2.90.0 — menu unification): every workflow routes
  through `/cpv-main-menu`; the opus work agents carry no First Contact menu
  (the slash-command body already made the choice before dispatch).
* **TRDD-4de479a0 → Phase 4**: the `cpv-format-menu` fork-skill +
  `scripts/format_menu.py` were REMOVED (safe-deleted into `.trashcan/`).
  Menus now render via the externalised `claude-menu-system` plugin's
  Stop-hook emitter, brokered through the `scripts/print_menu.py` bridge.
  The hook prints via the `systemMessage` JSON field — zero cache cost,
  no subagent fork, no transcript entry.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
AGENTS_DIR = PLUGIN_ROOT / "agents"
COMMANDS_DIR = PLUGIN_ROOT / "commands"


def _load_frontmatter(path: Path) -> dict:
    """Parse the YAML frontmatter block from a markdown file.

    Splits on the literal newline-fence-newline boundary to avoid false
    positives on `---` characters inside the YAML body.
    """
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---"):
        raise AssertionError(f"{path} missing frontmatter — first line is not '---'")
    parts = text.split("\n---\n", 1)
    if len(parts) != 2:
        parts = text.split("\n---", 1)
        if len(parts) != 2:
            raise AssertionError(f"{path} missing closing frontmatter fence")
    head = parts[0]
    yaml_body = head.split("\n", 1)[1] if "\n" in head else ""
    data = yaml.safe_load(yaml_body) or {}
    if not isinstance(data, dict):
        raise AssertionError(f"{path} frontmatter is not a mapping: {type(data).__name__}")
    return data


_ALLOWED_MODELS = {"haiku", "sonnet", "opus", "fable"}
_ALLOWED_EFFORTS = {"low", "medium", "high", "xhigh", "max"}

# Minimum viable model and effort per agent, judged from what each agent does, not measured live
# (`/cpv-evaluate-agent-variants` measures). A new agent file needs a row here AND a pin in its
# frontmatter, so the skills-menu roster always has an answer for it.
_EXPECTED_PIN: dict[str, tuple[str, str]] = {
    "cpv-agent": ("sonnet", "medium"),
    "cpv-cache-optimizer-agent": ("sonnet", "high"),
    "cpv-doctor-agent": ("sonnet", "medium"),
    "cpv-marketplace-fixer-agent": ("sonnet", "high"),
    "cpv-plugin-creator-agent": ("sonnet", "medium"),
    "cpv-plugin-devitalizer-agent": ("sonnet", "high"),
    "cpv-plugin-diagnoser-agent": ("sonnet", "medium"),
    "cpv-plugin-fixer-agent": ("sonnet", "high"),
    "cpv-plugin-leaks-preventer-agent": ("sonnet", "high"),
    "cpv-plugin-manager-agent": ("sonnet", "medium"),
    "cpv-plugin-validator-agent": ("haiku", "low"),
    "cpv-semantic-validator-agent": ("opus", "high"),
    "cpv-skill-validation-agent": ("haiku", "low"),
    "cpv-skills-menu-agent": ("sonnet", "medium"),
    "cpv-spark-agent": ("haiku", "medium"),
}


def _pin(fm: dict) -> tuple[str, str]:
    """The (model, effort) a frontmatter pins; the string 'None' for a missing key."""
    return str(fm.get("model")), str(fm.get("effort"))


# ---------------------------------------------------------------------------
# Agent model and effort pins (owner order 2026-12-16; replaces the v2.102.0 no-pinning policy)
# ---------------------------------------------------------------------------


def test_every_agent_pins_model_and_effort() -> None:
    """Every CPV agent pins a concrete model and an effort, both from the allowed sets."""
    offenders = []
    for agent_md in sorted(AGENTS_DIR.glob("*.md")):
        model, effort = _pin(_load_frontmatter(agent_md))
        if model not in _ALLOWED_MODELS or effort not in _ALLOWED_EFFORTS:
            offenders.append(f"{agent_md.name}: model={model} effort={effort}")
    assert not offenders, "These agents lack a valid model/effort pin:\n  " + "\n  ".join(offenders)


def test_pin_table_covers_exactly_the_agent_files() -> None:
    """The assignment table names every agent file and no other, so a new agent cannot skip it."""
    on_disk = {p.stem for p in AGENTS_DIR.glob("*.md")}
    assert on_disk == set(_EXPECTED_PIN), (
        f"agents without a table row: {sorted(on_disk - set(_EXPECTED_PIN))}; "
        f"rows without an agent file: {sorted(set(_EXPECTED_PIN) - on_disk)}"
    )


@pytest.mark.parametrize("name,expected", sorted(_EXPECTED_PIN.items()))
def test_agent_pin_matches_the_assignment_table(name: str, expected: tuple[str, str]) -> None:
    """The pin of each agent equals the table: changing a pin is a deliberate edit of both."""
    assert _pin(_load_frontmatter(AGENTS_DIR / f"{name}.md")) == expected


def test_every_agent_file_parses_and_keeps_name_description() -> None:
    """Removing `model:` must not have broken any agent's frontmatter."""
    for agent_md in sorted(AGENTS_DIR.glob("*.md")):
        fm = _load_frontmatter(agent_md)
        assert "name" in fm, f"{agent_md.name} lost its `name:` field"
        assert "description" in fm, f"{agent_md.name} lost its `description:` field"


# ---------------------------------------------------------------------------
# Architectural invariants (menu unification) — independent of the model field
# ---------------------------------------------------------------------------

# (work-agent file, slash-command file, work-agent name). These four slash
# commands were main-session menu orchestrators per v2.89.0 (now folded into
# /cpv-main-menu by v2.90.0); the work agents still exist and do the heavy
# lifting.
_MAIN_SESSION_MENUS = [
    ("cpv-plugin-fixer-agent.md", "cpv-fix-validation.md", "cpv-plugin-fixer-agent"),
    ("cpv-marketplace-fixer-agent.md", "cpv-fix-marketplace-validation.md", "cpv-marketplace-fixer-agent"),
    ("cpv-cache-optimizer-agent.md", "cpv-cache-optimize.md", "cpv-cache-optimizer-agent"),
    ("cpv-doctor-agent.md", "cpv-doctor.md", "cpv-doctor-agent"),
]

# Menu subagent files that were deleted in v2.89.0. They must stay gone:
# they are subagents that try to spawn other subagents (a documented no-op).
_DELETED_MENU_AGENTS = [
    "cpv-doctor-menu.md",
    "plugin-fixer-menu.md",
    "marketplace-fixer-menu.md",
    "cache-optimizer-menu.md",
]


@pytest.mark.parametrize("menu_filename", _DELETED_MENU_AGENTS)
def test_menu_subagent_is_deleted(menu_filename: str) -> None:
    """The four `*-menu` subagent files must stay deleted (v2.89.0).

    Per TRDD-bcbceeed: subagents cannot spawn other subagents per the
    current Anthropic spec, so the menu-subagent layer is replaced by a
    main-session orchestrator living in the slash-command body. Re-creating
    any of these files would re-introduce a broken dispatch chain.
    """
    path = AGENTS_DIR / menu_filename
    assert not path.exists(), (
        f"{menu_filename} was re-introduced. Per TRDD-bcbceeed (v2.89.0) "
        f"this file MUST stay deleted — subagents cannot spawn other "
        f"subagents, so the menu-subagent dispatch chain is broken by "
        f"spec. The slash-command body is now the menu orchestrator."
    )


@pytest.mark.parametrize("work,cmd,_work_name", _MAIN_SESSION_MENUS)
def test_work_agent_pin_matches_the_assignment(work: str, cmd: str, _work_name: str) -> None:
    """Each work agent pins the model and effort the assignment table gives it (owner order 2026-12-16).

    These agents declared `model: opus` under TRDD-82e836dc, then pinned nothing from
    v2.102.0 on. They now pin the minimum judged enough for their job, so the skills-menu
    roster can tell a main agent what to spawn them with.
    """
    fm = _load_frontmatter(AGENTS_DIR / work)
    expected = _EXPECTED_PIN[work.removesuffix(".md")]
    assert _pin(fm) == expected, f"{work} (dispatched by {cmd}) must pin {expected}, found {_pin(fm)}"


@pytest.mark.parametrize("work", ["cpv-plugin-fixer-agent.md", "cpv-marketplace-fixer-agent.md", "cpv-cache-optimizer-agent.md"])
def test_work_agent_has_no_first_contact_menu(work: str) -> None:
    """Work agents must not contain First Contact / numbered-menu blocks.

    They are dispatched by the slash-command body which already made the
    choice. A leftover menu in the work agent risks the user being
    re-prompted after dispatch.

    Detected via TWO concrete signals — the heavy table-drawing `┏━` row
    that every legacy menu uses, AND a markdown section header that begins
    with `## First Contact`. Bare prose mentions are allowed (they
    document what was MOVED). The fail is on the SECTION, not the phrase.

    cpv-doctor-agent.md is special-cased separately because it keeps a
    POST-SCAN follow-up menu that requires scanner-output context.
    """
    body = (AGENTS_DIR / work).read_text(encoding="utf-8")
    assert "┏━" not in body, (
        f"{work} still contains a Unicode-bordered menu table (`┏━` found). "
        f"First Contact menus belong on the slash-command body."
    )
    has_first_contact_section = any(line.startswith("## First Contact") for line in body.splitlines())
    assert not has_first_contact_section, (
        f"{work} still contains a `## First Contact` section. The menu "
        f"belongs on the slash-command body. Bare prose mentions of the "
        f"term are allowed; only the section header is forbidden."
    )


# ---------------------------------------------------------------------------
# print_menu.py bridge — claude-menu-system Stop-hook emit (TRDD-4de479a0 Phase 4,
# TRDD-ef3fc7d8 Phase 5 relocated the bridge core here and retired cpv_menu.py)
# ---------------------------------------------------------------------------


def test_cpv_menu_bridge_exists_and_no_legacy_format_menu() -> None:
    """`scripts/print_menu.py` is the sole CPV-side menu bridge (TRDD-ef3fc7d8).

    TRDD-4de479a0 Phase 4 removed `scripts/format_menu.py` and the
    `cpv-format-menu` fork-skill (safe-deleted). TRDD-ef3fc7d8 Phase 5 then
    relocated the bridge core out of the interim `cpv_menu.py` script into
    `print_menu.py` and deleted `cpv_menu.py` (no-legacy: one script).
    Menus go through `print_menu.write_menu()`, which writes a
    claude-menu-system spec and ends the orchestrator's turn; the bundled
    Stop / SubagentStop / StopFailure hook (`menu_emit.py`) prints the
    rendered menu via the hook JSON `systemMessage` field — zero token
    cost, no transcript entry, no subagent fork.

    This test pins the new invariant: the bridge exists, and the legacy
    `format_menu.py` script does not.
    """
    bridge = PLUGIN_ROOT / "scripts" / "print_menu.py"
    assert bridge.is_file(), f"{bridge} is the sole CPV-side menu bridge after TRDD-ef3fc7d8 Phase 5 — it must exist."
    legacy_script = PLUGIN_ROOT / "scripts" / "format_menu.py"
    assert not legacy_script.exists(), (
        f"{legacy_script} was safe-deleted in TRDD-4de479a0 Phase 4 and "
        f"must not be re-introduced. Use print_menu.write_menu() instead."
    )
    legacy_skill = PLUGIN_ROOT / "skills" / "cpv-format-menu" / "SKILL.md"
    assert not legacy_skill.exists(), (
        f"{legacy_skill} fork-skill was safe-deleted in TRDD-4de479a0 "
        f"Phase 4. Menus render via the claude-menu-system Stop hook, "
        f"not via a CPV-side fork skill."
    )
