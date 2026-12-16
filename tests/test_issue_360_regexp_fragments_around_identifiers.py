"""Issue 360: ``REGEX_DOS`` on ``new RegExp("^( " + FLAGS + " )" + LAST_TEXT)``.

Each string literal of a concatenation was judged alone, so a fragment such as ``"^( "`` (an
open group closed by a later literal) counted as catastrophic and the linearity proof failed
for every pattern split around an identifier. The assembled skeleton is the real judge for the
whole shape. An unbalanced fragment is therefore left to it, while a quantified group around an
unknown identifier, a nesting split across the identifier and a request source still fire.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402


def _regex_dos(src: str) -> list[dict]:
    return [r for r in native.scan_content(src, "hooks/logic.ts") if r.get("ruleId") == "REGEX_DOS" and not r.get("suppressed")]


_DECLS = (
    "const LAST_TEXT = String.raw`(?:\"[^\"$\\x60\\\\]*\"|'[^']*')\\s*$`\n"
    'const GH_TEXT_FLAGS = "(?:-b|--body|--notes)"\n'
)


def test_reported_shape_with_two_constants_is_cleared() -> None:
    src = _DECLS + 'const x = { end: new RegExp("^( " + GH_TEXT_FLAGS + " )" + LAST_TEXT) }\n'
    assert _regex_dos(src) == []


def test_open_group_closed_after_an_identifier_is_cleared() -> None:
    src = 'const FLAGS = "(?:-b|-c)"\nexport const re = new RegExp("^( " + FLAGS + " )$")\n'
    assert _regex_dos(src) == []


def test_quantified_group_around_an_identifier_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("(" + X + ")+")\n') != []


def test_nesting_split_across_an_identifier_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("(a+" + X + ")+")\n') != []


def test_catastrophic_group_plus_an_open_paren_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("(a+)+(" + X)\n') != []


def test_group_never_closed_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("^( " + X)\n') != []


def test_request_source_inside_the_open_group_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("^( " + req.body + " )")\n') != []


def test_alternation_split_across_an_identifier_and_quantified_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("(a|b" + X + ")+")\n') != []


def test_alternation_around_an_identifier_in_a_plain_group_is_still_judged() -> None:
    assert _regex_dos('export const re = new RegExp("(a|a" + X + ")*")\n') != []
