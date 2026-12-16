"""Issue 344: REGEX_DOS must not fire on a regex the automaton proof clears, and must keep firing otherwise."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_skillaudit_native as native  # noqa: E402


def _redos(src: str) -> list[dict]:
    # A cleared finding stays in the list with suppressed=True; only live ones count.
    return [
        f for f in native.scan_content(src, "hooks/logic.ts") if f["ruleId"] == "REGEX_DOS" and not f.get("suppressed")
    ]


def test_disjoint_class_repeat_is_cleared() -> None:
    # Every repetition starts with an uppercase letter and the inner loop takes lowercase only.
    assert _redos("const W = /^[a-z]*(?:[A-Z][a-z]+)*[0-9]{0,2}$/\n") == []


def test_classic_nested_quantifier_still_fires() -> None:
    assert _redos("const W = /^(a+)+$/\n") != []


def test_overlapping_classes_still_fire() -> None:
    assert _redos("const W = /^(?:[a-z][a-z]+)*$/\n") != []


def test_safe_regex_does_not_mask_a_catastrophic_neighbour_on_the_same_line() -> None:
    src = "const A = /^[a-z]*(?:[A-Z][a-z]+)*$/, B = /^(a+)+$/\n"
    assert _redos(src) != []
