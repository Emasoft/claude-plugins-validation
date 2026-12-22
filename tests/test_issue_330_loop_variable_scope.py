"""Issue 330: a detector table stays inert when another function reuses the name of the loop variable.

The proof that a regex row is only matched against read the loop variable over the whole file, so an unrelated
parameter with the same name kept a CRITICAL. It now reads the scope of the loop alone.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402

TABLE = "const FLOORS: Array<[string, RegExp]> = [\n  [\"pipe\", /\\b(curl|wget)\\b[^;&]*\\|\\s*sh\\b/],\n]\n"
UNRELATED = "const narrow = (pattern: string) => pattern.replace(\"a\", \"b\")\n"
LOOP = "for (const [name, pattern] of FLOORS)"


def fires(text: str) -> bool:
    return any(
        r["ruleId"] == "CMD_INJECTION" and not r.get("suppressed") for r in native.scan_content(text, "hooks/a.ts")
    )


@pytest.mark.parametrize("before", ["", UNRELATED], ids=["alone", "same-name-before"])
@pytest.mark.parametrize("after", ["", UNRELATED], ids=["alone", "same-name-after"])
@pytest.mark.parametrize(
    "body", ["if (pattern.test(c)) return name", "{ if (pattern.test(c)) { return name } }"], ids=["unbraced", "braced"]
)
def test_a_table_that_is_only_matched_against_is_cleared(before, after, body):
    assert not fires(f"{TABLE}{before}function f(c: string) {{\n  {LOOP} {body}\n  return null\n}}\n{after}")


@pytest.mark.parametrize(
    "body",
    [
        "run(pattern)",
        "{ if (pattern.test(c)) { run(pattern.source) } }",
        "if (pattern.test(c))\n    run(pattern)",
        "{ const o = { a: 1 }; run(`${pattern}`) }",
        "{ [1].forEach(() => { run(pattern) }) }",
    ],
    ids=["passed", "source", "next-line", "after-an-object", "nested-function"],
)
def test_a_regex_that_leaves_the_loop_body_is_reported(body):
    assert fires(f"{TABLE}{UNRELATED}function f(c: string) {{\n  {LOOP} {body}\n  return null\n}}\n")


def test_a_second_loop_that_hands_the_regex_on_is_reported():
    good = f"function f(c: string) {{ {LOOP} if (pattern.test(c)) return name }}\n"
    assert not fires(f"{TABLE}{good}")
    assert fires(f"{TABLE}{good}function g() {{ {LOOP} run(pattern) }}\n")
