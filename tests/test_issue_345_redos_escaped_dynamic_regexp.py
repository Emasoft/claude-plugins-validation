"""Issue 345: REGEX_DOS clears new RegExp over an escaped dynamic part and keeps firing otherwise."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_skillaudit_native as native  # noqa: E402

ESCAPER = (
    'const escapeRegExp = (s: string) => s.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&")\nconst PATH_END = "(?:/|$)"\n'
)
CALL = 'const p = new RegExp(escapeRegExp(literal.find) + (literal.path ? PATH_END : ""), "gi")\n'


def _redos(src: str) -> list[dict]:
    # A cleared finding stays in the list with suppressed=True; only live ones count.
    return [
        f for f in native.scan_content(src, "hooks/logic.ts") if f["ruleId"] == "REGEX_DOS" and not f.get("suppressed")
    ]


def test_escaped_dynamic_part_with_linear_constant_is_cleared() -> None:
    assert _redos(ESCAPER + CALL) == []


def test_an_undefined_escape_function_keeps_firing() -> None:
    assert _redos('const PATH_END = "(?:/|$)"\n' + CALL) != []


def test_a_function_that_does_not_escape_keeps_firing() -> None:
    fake = 'const escapeRegExp = (s: string) => s\nconst PATH_END = "(?:/|$)"\n'
    assert _redos(fake + CALL) != []


def test_a_catastrophic_ternary_constant_keeps_firing() -> None:
    bad = ESCAPER.replace('"(?:/|$)"', '"(a+)+"')
    assert _redos(bad + CALL) != []
