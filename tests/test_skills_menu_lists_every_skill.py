"""Every skill folder must be named in the skills menu catalog (card JV1Z1EI5).

Why: cpv-diagnose-plugin-architecture and cpv-evaluate-agent-variants said they
are "used dynamically via cpv-the-skills-menu" but the menu never named them, so
an agent reading the menu could not find them. Nothing enforced completeness.
"""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MENU = ROOT / "skills" / "cpv-the-skills-menu" / "SKILL.md"


def test_every_skill_is_named_in_the_menu() -> None:
    text = MENU.read_text(encoding="utf-8")
    skills = sorted(p.name for p in (ROOT / "skills").iterdir() if (p / "SKILL.md").is_file())
    assert skills, "no skills found"
    missing = [name for name in skills if name not in text]
    assert not missing, f"skills not named in cpv-the-skills-menu: {missing}"
