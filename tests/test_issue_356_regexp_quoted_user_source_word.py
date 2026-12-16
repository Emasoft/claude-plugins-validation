"""Issue 356: ``REGEX_DOS`` on ``new RegExp("^( (?:-b|--body|--notes) )..." + TAIL)``.

The word ``body`` inside a QUOTED string literal (a CLI flag name) was read as a request
source, so the linearity proof was skipped. A quoted literal is text, never a variable: only
code outside quoted literals can name a request source. A real ``req.body`` / ``body`` filler
and a catastrophic literal still fire.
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


_TAIL = 'const TAIL = "\\\\s*$"\n'


def test_flag_name_body_in_double_quotes_is_not_a_request_source() -> None:
    src = _TAIL + 'export const re = new RegExp("^( (?:-b|--body|--notes) )(?:\\"[^\\"]*\\")" + TAIL)\n'
    assert _regex_dos(src) == []


def test_flag_name_body_in_single_quotes_is_not_a_request_source() -> None:
    src = _TAIL + "export const re = new RegExp('^( (?:-b|--body|--notes) )' + TAIL)\n"
    assert _regex_dos(src) == []


def test_flag_name_text_control_stays_clear() -> None:
    src = _TAIL + 'export const re = new RegExp("^( (?:-b|--text|--notes) )(?:\\"[^\\"]*\\")" + TAIL)\n'
    assert _regex_dos(src) == []


def test_request_body_filler_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("^(" + req.body + ")")\n') != []


def test_bare_body_identifier_filler_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("^" + body)\n') != []


def test_catastrophic_literal_next_to_a_quoted_body_word_still_fires() -> None:
    assert _regex_dos('export const re = new RegExp("^(a+)+" + "--body")\n') != []


def test_template_hole_after_an_apostrophe_cannot_hide_a_request_source() -> None:
    # The apostrophes sit inside one template literal: they must not pair up and blank req.body.
    src = "export const re = new RegExp(`it's ${req.body} here's`)\n"
    assert _regex_dos(src) != []
