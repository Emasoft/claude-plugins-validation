#!/usr/bin/env python3
"""Issue #310 E: `path.join(.., "commands", "x.md")` and Path `/` chains did not credit commands/x.

The fix joins consecutive quoted segments of path.join / path.resolve / os.path.join
calls and of `/ "seg" / "seg"` chains into one path before matching, and renders a Python
f-string over the literal values of its loop variable (a literal, a module constant or a
single-name parametrize list). Controls: `path.join("commands", "x-ray.md")` never credits
commands/x, and an f-string whose value is not provable is never rendered.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.check_test_coverage(root, report)
    return [r.message for r in report.results if "[RC-TEST-COVERAGE]" in r.message]


def _plugin(tmp_path: Path, name: str, body: str) -> Path:
    root = tmp_path / "plug"
    (root / "commands").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "commands" / "x.md").write_text("# x\n", encoding="utf-8")
    (root / "commands" / "y.md").write_text("# y\n", encoding="utf-8")
    (root / "tests" / name).write_text(body, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("cmd.test.js", "const p = path.join(__dirname, \"..\", \"commands\", \"x.md\")\n"),
        ("cmd.test.ts", "const p = path.resolve(root, \x27commands\x27, \x27x\x27)\n"),
        ("test_cmd.py", "p = os.path.join(ROOT, \"commands\", \"x.md\")\n"),
        ("test_cmd2.py", "p = ROOT / \"commands\" / \"x.md\"\n"),
        ("test_cmd3.py", "p = os.path.join(os.path.dirname(__file__), \"..\", \"commands\", \"x.md\")\n"),
    ],
)
def test_joined_segments_credit_component(tmp_path: Path, name: str, body: str) -> None:
    rows = _rows(_plugin(tmp_path, name, body))
    assert len(rows) == 1, rows
    assert "commands/y.md" in rows[0]
    assert "commands/x.md" not in rows[0]


def test_longer_name_does_not_credit(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, "cmd.test.js", "const p = path.join(\"commands\", \"x-ray.md\")\n"))
    assert len(rows) == 1
    assert "commands/x.md" in rows[0]


def test_non_literal_break_does_not_join(tmp_path: Path) -> None:
    """A variable between literals breaks the chain: "commands" + name + "x.md" is not commands/x."""
    rows = _rows(_plugin(tmp_path, "cmd.test.js", "const p = path.join(\"commands\", sub, \"x.md\")\n"))
    assert len(rows) == 1
    assert "commands/x.md" in rows[0]



# Issue #310 E, second shape: an f-string rendered over the literal values of its loop variable.
@pytest.mark.parametrize(
    "body",
    [
        "for name in (\"x\", \"z\"):\n    p = ROOT / f\"commands/{name}.md\"\n",
        "NAMES = (\"x\",)\n\n\ndef test_a():\n    for name in NAMES:\n        assert (ROOT / f\"commands/{name}.md\").exists()\n",
        "import pytest\n\n\n@pytest.mark.parametrize(\"name\", [\"x\"])\ndef test_a(name):\n    p = f\"commands/{name}.md\"\n",
        "paths = [f\"commands/{n}.md\" for n in (\"x\",)]\n",
    ],
)
def test_fstring_over_literal_values_credits_component(tmp_path: Path, body: str) -> None:
    rows = _rows(_plugin(tmp_path, "test_cmd.py", body))
    assert len(rows) == 1, rows
    assert "commands/y.md" in rows[0]
    assert "commands/x.md" not in rows[0]


@pytest.mark.parametrize(
    "body",
    [
        # A value that is not in the literal never credits: x-ray is not x.
        "for name in (\"x-ray\",):\n    p = f\"commands/{name}.md\"\n",
        # A placeholder that is not the loop variable leaves the f-string unrendered.
        "for name in (\"x\",):\n    p = f\"commands/{other}.md\"\n",
        # Values that are not a literal (a call) are never evaluated.
        "for name in names():\n    p = f\"commands/{name}.md\"\n",
        # A conversion is not the bare value.
        "for name in (\"x\",):\n    p = f\"commands/{name!s}.md\"\n",
        # An f-string outside the loop is not rendered with the loop values.
        "for name in (\"x\",):\n    pass\np = f\"commands/{name}.md\"\n",
    ],
)
def test_fstring_without_provable_value_does_not_credit(tmp_path: Path, body: str) -> None:
    rows = _rows(_plugin(tmp_path, "test_cmd.py", body))
    assert len(rows) == 1, rows
    assert "commands/x.md" in rows[0]
    assert "commands/y.md" in rows[0]



def test_fstring_over_skill_tuple_credits_the_skill(tmp_path: Path) -> None:
    """The issue shape: `f"skills/{skill}/SKILL.md"` over a tuple naming the skill credits that skill only."""
    root = tmp_path / "plug"
    for skill in ("alpha", "beta"):
        (root / "skills" / skill).mkdir(parents=True)
        (root / "skills" / skill / "SKILL.md").write_text(f"---\nname: {skill}\ndescription: d\n---\n# {skill}\n", encoding="utf-8")
    (root / "tests").mkdir()
    body = "SKILLS = (\"alpha\",)\n\n\ndef test_skills():\n    for skill in SKILLS:\n        assert (ROOT / f\"skills/{skill}/SKILL.md\").read_text()\n"
    (root / "tests" / "test_skills.py").write_text(body, encoding="utf-8")
    rows = _rows(root)
    assert len(rows) == 1, rows
    assert "skills/beta" in rows[0]
    assert "skills/alpha" not in rows[0]


@pytest.mark.parametrize(
    "body",
    [
        # A constant rebound later is not provable.
        "NAMES = (\"x\",)\nNAMES = (\"z\",)\nfor name in NAMES:\n    p = f\"commands/{name}.md\"\n",
        # A parameter of the same name shadows the constant somewhere: not provable.
        "NAMES = (\"x\",)\n\n\ndef f(NAMES):\n    return NAMES\n\n\nfor name in NAMES:\n    p = f\"commands/{name}.md\"\n",
        # Two names that collide once the text is lowercased.
        "NAMES = (\"x\",)\nnames = (\"z\",)\nfor name in NAMES:\n    p = f\"commands/{name}.md\"\n",
        # The loop body reassigns the loop variable before the f-string.
        "for name in (\"x\",):\n    name = pick()\n    p = f\"commands/{name}.md\"\n",
    ],
)
def test_fstring_over_rebound_name_does_not_credit(tmp_path: Path, body: str) -> None:
    rows = _rows(_plugin(tmp_path, "test_cmd.py", body))
    assert len(rows) == 1, rows
    assert "commands/x.md" in rows[0]
