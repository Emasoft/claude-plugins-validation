#!/usr/bin/env python3
"""Issue #310 E: `path.join(.., "commands", "x.md")` and Path `/` chains did not credit commands/x.

The fix joins consecutive quoted segments of path.join / path.resolve / os.path.join
calls and of `/ "seg" / "seg"` chains into one path before matching. Not handled
(needs evaluation, stated in the report): an f-string over a tuple. Control:
`path.join("commands", "x-ray.md")` never credits commands/x.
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
