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


def test_regex_with_quote_in_body_is_lexed_whole_and_is_not_doubt() -> None:
    src = "const q = /[\"\x27`]/g;\nconst a = 1;\n"
    toks = ctx._ts_lex(src)
    assert toks is not None and ("other", 10, 18) in toks
    assert ctx._lexer_may_misread_strings(src) is False


def test_quote_regex_then_tested_regex_clears_but_exec_after_it_does_not() -> None:
    rx = "if (/(?:curl|wget)\\s+[^|]*\\|\\s*(?:ba)?sh/.test(cmd))"
    src = "const q = /[\"\x27]/;\n" + rx + " {}\nexec(userInput);\n"
    assert ctx._cmd_injection_only_in_tested_regex(src, 1) is True
    assert ctx._cmd_injection_only_in_tested_regex(src, 2) is False


def test_lexer_and_span_scanner_disagreeing_on_a_slash_keeps_doubt() -> None:
    # Line starts with a slash after a call on the previous line: the span scanner sees
    # a regex (line start), the lexer sees a division after ")". They disagree, so the
    # quote-bearing literal is not proven whole and the file stays doubtful.
    src = "const a = f(b)\n/[\"]/g.test(x)\nexec(userInput);\n"
    assert ctx._lexer_may_misread_strings(src) is True


def test_division_and_template_after_a_quote_regex_do_not_hide_a_hostile_exec() -> None:
    src = "const q = /[\"\x27]/;\nconst h = a / b;\nconst t = `${x}` + y;\nexec(userInput);\n"
    assert ctx._lexer_may_misread_strings(src) is False
    assert ctx._cmd_injection_only_in_tested_regex(src, 3) is False


def test_original_benign_shapes_after_a_quote_regex_now_clear_the_guard() -> None:
    # The three shapes the old doubt wrongly kept critical (issue 317 false positives).
    for tail in (
        "const a = readdirSync(join(h, \"Library\", \"LaunchAgents\"));\n",
        "const threadsEnv = KEYS.server_threads.env;\n",
        "if (/x|sh\\b/.test(c)) return true;\n",
    ):
        assert ctx._lexer_may_misread_strings("const q = /[\"\x27]/;\n" + tail) is False


def test_unclosed_quote_keeps_doubt_and_cannot_hide_a_later_regex_with_quote() -> None:
    # A template continuing on the next line, then a regex whose body holds a quote.
    line = "const t = `start ${x} then /[\"]+/.test(y)"
    assert ctx._js_regex_literal_spans(line) is None
    assert ctx._lexer_may_misread_strings(line + "\n") is True


def test_apostrophe_in_block_comment_keeps_doubt() -> None:
    line = "/* it's */ const r = /[\"]+/g;"
    assert ctx._js_regex_literal_spans(line) is None


def test_slash_comment_line_alone_does_not_make_a_file_doubtful() -> None:
    # Guard-level: a comment slash no longer causes doubt, but an exec sink after a
    # clean regex line is still reported by the CMD_INJECTION clear as not-test-only.
    src = "// pathspec :/ note\nconst r = /ab+c/;\nexec(userInput);\n"
    assert ctx._lexer_may_misread_strings(src) is False

def test_multiline_template_then_regex_with_quote_makes_file_doubtful() -> None:
    src = "const t = `line one\nstill template\nend`; const r = /[\"]+/;\nconst q = `open ${x} /[\"]+/.test(y)\nnext line\n"
    assert ctx._lexer_may_misread_strings(src) is True


def test_hostile_exec_line_is_never_cleared_as_tested_regex() -> None:
    src = "// pathspec :/ note\nif (/ab+c/.test(cmd)) {}\nexec(userInput);\n"
    assert ctx._cmd_injection_only_in_tested_regex(src, 2) is False
    assert ctx._cmd_injection_only_in_tested_regex(src, 1) is False

def test_tested_regex_clear_has_a_positive_control_and_a_hostile_variant() -> None:
    rx = "if (/(?:curl|wget)\\s+[^|]*\\|\\s*(?:ba)?sh/.test(cmd))"
    clean = "// pathspec :/ note\n" + rx + " {}\nexec(userInput);\n"
    assert ctx._lexer_may_misread_strings(clean) is False
    assert ctx._cmd_injection_only_in_tested_regex(clean, 1) is True  # control: it does clear
    assert ctx._cmd_injection_only_in_tested_regex(clean, 2) is False  # the exec line does not
    hostile = rx + " exec(cmd);\n"
    assert ctx._cmd_injection_only_in_tested_regex(hostile, 0) is False
