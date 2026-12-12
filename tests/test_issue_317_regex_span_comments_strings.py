"""Issue #317: a slash inside a // comment or a quoted string is not a regex opener.

Two-sided: prose slashes no longer make a line "unterminated" (doubt), while a real
unterminated regex opener in code position and a real regex literal still do.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import _skillaudit_typescript_context as ctx  # noqa: E402


def test_slash_in_line_comment_is_not_an_opener() -> None:
    assert ctx._js_regex_literal_spans("  // git reads a pathspec (:/ is the top) ") == []


def test_slash_in_string_is_not_an_opener() -> None:
    assert ctx._js_regex_literal_spans("const a = (x ? \"/jev-auto-allow status\" : \"b\")") == []


def test_slash_in_template_literal_is_not_an_opener() -> None:
    assert ctx._js_regex_literal_spans("return `${label}: (/jev-auto-allow ${cmd})`") == []


def test_real_regex_literal_is_still_found() -> None:
    line = "if (/\\b(?:bash|sh)\\b/.test(cmd)) return true"
    spans = ctx._js_regex_literal_spans(line)
    assert spans is not None and len(spans) == 1


def test_real_unterminated_regex_opener_is_still_doubt() -> None:
    assert ctx._js_regex_literal_spans("const r = /abc") is None


def test_regex_with_quote_in_body_is_still_found_and_flagged_as_doubt() -> None:
    src = "const r = /[\"]+/g\\n"
    assert ctx._lexer_may_misread_strings(src) is True
