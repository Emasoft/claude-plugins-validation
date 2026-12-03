"""Every Generator anchor in the publishing canon spec must still resolve.

WHY: the spec deliberately anchors on SYMBOL names, never line numbers, so a
merge that moves code cannot silently invalidate it. But a rename or a deletion
CAN, and a stale anchor is worse than a stale line number: it looks stable.
This test fails when an anchor names a symbol no source file defines any more.
"""

from __future__ import annotations

import re
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
SPEC = Path(__file__).resolve().parent.parent / "design" / "specs" / "cpv-publishing-canon-spec.md"


def _source_text() -> str:
    parts = []
    for path in sorted(SCRIPTS.rglob("*.py")):
        try:
            parts.append(path.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
    return "\n".join(parts)


def test_the_spec_exists_and_declares_anchors() -> None:
    text = SPEC.read_text(encoding="utf-8")
    anchors = re.findall(r"Generator anchor: `([^`]+)`", text)
    assert anchors, "no Generator anchor clauses found: the spec format changed"


def test_every_generator_anchor_resolves() -> None:
    text = SPEC.read_text(encoding="utf-8")
    source = _source_text()
    missing = []
    for anchor in re.findall(r"Generator anchor: `([^`]+)`", text):
        for name in re.findall(r"[A-Za-z_][A-Za-z0-9_]*", anchor):
            if not re.search(rf"\b{re.escape(name)}\b", source):
                missing.append((anchor, name))
    assert not missing, f"anchors name symbols no script defines: {missing}"


def test_anchors_carry_no_line_numbers() -> None:
    """A line-number cite would drift with every merge; the format is symbol-only."""
    text = SPEC.read_text(encoding="utf-8")
    for anchor in re.findall(r"Generator anchor: `([^`]+)`", text):
        assert not re.search(r":\d+|\bL\d+\b|\bline \d+", anchor), f"anchor carries a line number: {anchor}"
