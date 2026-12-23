"""Issue #322: oxlint no-control-regex stays MINOR unless the regex is verifiably a deliberate control-character check.

Owner order: never soften a finding; make the detector precise. A diagnostic becomes INFO only when every flagged
character is spelled as an escape AND the regex is used to reject or strip control characters: the pattern of a
`.replace()`, a `.test()`/`.match()` inside an `if` whose body rejects, or a binding whose every use is one of those.
Proof is by use only: a binding or function name proves nothing and gives no INFO. A control-character regex in unrelated code
(a `.split()` delimiter, a stored `.test()` result, a binding with an unrelated use) stays MINOR, as does a raw
control byte and anything that cannot be checked.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from cpv_lint_engine import _parse_oxlint_json  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

CODE = "eslint(no-control-regex)"


class FakeResult:
    def __init__(self, stdout: str, returncode: int = 1) -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = ""


def _diag(filename: str, spans: list[tuple[int, int]], code: str = CODE) -> dict:
    return {
        "message": "Unexpected control character",
        "code": code,
        "severity": "error",
        "filename": filename,
        "labels": [{"span": {"offset": o, "length": n, "line": 1, "column": o + 1}} for o, n in spans],
    }


def _levels(root: Path, body: bytes, escapes: list[bytes], name: str = "a.ts", code: str = CODE) -> list[str]:
    """Write ``body``, flag each escape (first occurrence, in order) as one diagnostic, return the row levels."""
    (root / name).write_bytes(body)
    spans = []
    pos = 0
    for esc in escapes:
        at = body.index(esc, pos)
        spans.append((at, len(esc)))
        pos = at + len(esc)
    report = ValidationReport()
    _parse_oxlint_json(root, FakeResult(json.dumps({"diagnostics": [_diag(name, spans, code)]})), report)
    return [r.level for r in report.results if r.message.startswith("oxlint")]


DELIBERATE = {
    "test_in_rejecting_if": (
        rb"""export function check(s: string) {
  if (/[\x00-\x1f]/.test(s)) {
    throw new Error("bad");
  }
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    "direct_replace": (rb"""export const clean = (s: string) => s.replace(/[\u0000-\u001f]/g, "");
""", [rb"\u0000", rb"\u001f"]),
    "every_use_of_binding_strips": (
        rb"""const re = /[\x00-\x1f]/g;
export function f(s: string) {
  return s.replace(re, "");
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    "rejecting_body_with_brace_in_string": (
        rb"""export function k(s: string) {
  if (/\x1b/.test(s)) { throw new Error("bad } value {"); }
  return s;
}
""",
        [rb"\x1b"],
    ),
    "division_before_regex_on_line": (rb"""export const f = (a: number, b: number, s: string) => (a / b > 1 ? s.replace(/\x1f/g, "") : s);
""", [rb"\x1f"]),
    "regexp_string_in_rejecting_if": (
        rb"""export function g(s: string) {
  if (new RegExp("\\x07").test(s)) return null;
  return s;
}
""",
        [rb"\\x07"],
    ),
    "match_in_rejecting_if": (
        rb"""export function h(s: string) {
  if (s.match(/\x1b/)) return false;
  return true;
}
""",
        [rb"\x1b"],
    ),
    "multibyte_before_span": (
        "export const clean = (s: string) => s.replace(/é|".encode() + rb"""[\x00-\x1f]/g, "");
""",
        [rb"\x00", rb"\x1f"],
    ),
    # One operand of an `||` chain: the other operands can only reject more.
    "first_operand_of_a_rejecting_or": (
        rb"""export function f(body: string, c: string) {
  if (/[\n\r\0]/.test(body) || (c === "q" && /[$|(]/.test(body))) return null;
  return body;
}
""",
        [rb"\0"],
    ),
    "last_operand_of_a_rejecting_or": (
        rb"""export function f(s: string) {
  if (s === "" || s.length > 9 || /\x1b/.test(s)) throw new Error("x");
}
""",
        [rb"\x1b"],
    ),
    # A returned conjunction with the negated test is false for every input that holds a control character.
    "negated_operand_of_a_returned_and": (
        rb"""export function literalEntryName(name: string): boolean {
  return name !== "" && name !== "." && !/[/\\\x00]/.test(name)
}
""",
        [rb"\x00"],
    ),
    "negated_test_returned_alone": (
        rb"""export function clean(s: string) {
  return !/\x1b/.test(s);
}
""",
        [rb"\x1b"],
    ),
    # Benign replacements that cannot re-insert a control character.
    "replace_with_printable_literal": (rb"""export const clean = (s: string) => s.replace(/[\x00-\x1f]/g, "?");
""", [rb"\x00", rb"\x1f"]),
    "replace_all_with_empty_literal": (rb"""export const clean = (s: string) => s.replaceAll(/[\x00-\x1f]/g, "");
""", [rb"\x00", rb"\x1f"]),
}

UNRELATED = {
    "split_delimiter": (rb"""export const parts = (line: string) => line.split(/\x1f/);
""", [rb"\x1f"]),
    "binding_used_as_delimiter": (rb"""const SEP = /\x1e/;
export const p = (t: string) => t.split(SEP);
""", [rb"\x1e"]),
    "stored_test_result": (rb"""export const hasSep = (line: string) => /\x1f/.test(line);
""", [rb"\x1f"]),
    "test_in_non_rejecting_if": (
        rb"""export function count(s: string) {
  let n = 0;
  if (/\x1f/.test(s)) {
    n++;
  }
  return n;
}
""",
        [rb"\x1f"],
    ),
    "binding_with_one_unrelated_use": (
        rb"""const re = /[\x00-\x1f]/g;
export const a = (s: string) => s.replace(re, "");
export const b = (s: string) => s.split(re);
""",
        [rb"\x00", rb"\x1f"],
    ),
    "control_word_without_noun": (rb"""const controllerPattern = /\x1f/;
export { controllerPattern };
""", [rb"\x1f"]),
    "unrelated_use_before_definition": (
        rb"""export const b = (s: string) => s.split(re);
const re = /[\x00-\x1f]/g;
export const a = (s: string) => s.replace(re, "");
""",
        [rb"\x00", rb"\x1f"],
    ),
    # The function-name route was dropped: a split delimiter inside a purpose-named function stays MINOR.
    "split_inside_purpose_named_function": (
        rb"""export function stripControlChars(s: string) {
  return s.split(/\x1f/).join("");
}
""",
        [rb"\x1f"],
    ),
    # Decoys in strings and comments must not steer the scans: masked, these are bare stored tests.
    "if_and_return_inside_strings": (rb"""export const has = (s: string) => log("if (", /\x1f/.test(s), ") return");
""", [rb"\x1f"]),
    "if_and_return_inside_comments": (rb"""export const has = (s: string) => log(/* if ( */ /\x1f/.test(s) /* ) return */);
""", [rb"\x1f"]),
    # A binding name that also appears in a string: that occurrence is not a deliberate use, so doubt keeps MINOR.
    "binding_name_also_in_a_string": (
        rb"""const re = /[\x00-\x1f]/g;
export const a = (s: string) => s.replace(re, "");
console.log("re");
""",
        [rb"\x00", rb"\x1f"],
    ),
    # A name alone is not proof (orchestrator decision): purpose-stating binding names stay MINOR without a
    # deliberate use, whether they are only exported or used for something unrelated.
    "purpose_named_binding_only_exported": (rb"""const CONTROL_CHARS_RE = /[\x00-\x1f]/;
export { CONTROL_CHARS_RE };
""", [rb"\x00", rb"\x1f"]),
    "purpose_named_binding_with_unrelated_use": (
        rb"""const stripControlChars = /[\x00-\x1f]/g;
export const parts = (s: string) => s.split(stripControlChars);
""",
        [rb"\x00", rb"\x1f"],
    ),
    # Scope-blind binding search: an unused regex whose NAME is shadowed by a deliberate use elsewhere. The
    # shadowing declaration is itself an occurrence that is not a deliberate use, so the check keeps MINOR.
    "name_shadowed_by_inner_const": (
        rb"""const re = /[\x00-\x1f]/g;
export function f(s: string) {
  const re = /a/g;
  return s.replace(re, "");
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    "name_shadowed_by_parameter": (
        rb"""const re = /[\x00-\x1f]/g;
export function f(s: string, re: RegExp) {
  return s.replace(re, "");
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    # A division right after a generic call: the regex is still bounded from its own slash, never the division.
    "division_after_generic_call": (rb"""export const q = (s: string) => (id<number>(1) / 2 > 0 ? s.split(/\x1f/) : s);
""", [rb"\x1f"]),
    # A line comment ending in "if" right before a parenthesised test: masked, there is no `if` (stays MINOR).
    "if_keyword_inside_line_comment": (
        rb"""const x = 1; // run the check if
(/\x1f/.test(s)) && process.exit(1);
""",
        [rb"\x1f"],
    ),
    # Red-team #322 section 4: a replace that keeps or injects the characters is not stripping.
    "replace_with_identity_function": (rb"""export const keep = (s: string) => s.replace(/[\x00-\x1f]/g, (m) => m);
""", [rb"\x00", rb"\x1f"]),
    "replace_with_backreference": (rb"""export const keep = (s: string) => s.replace(/[\x00-\x1f]/g, "$&");
""", [rb"\x00", rb"\x1f"]),
    "replace_with_control_escape_literal": (rb"""export const swap = (s: string) => s.replace(/[\x00-\x1f]/g, "\x07");
""", [rb"\x00", rb"\x1f"]),
    "replace_with_variable": (rb"""export const swap = (s: string, repl: string) => s.replace(/[\x00-\x1f]/g, repl);
""", [rb"\x00", rb"\x1f"]),
    "binding_replace_with_identity_function": (
        rb"""const re = /[\x00-\x1f]/g;
export const keep = (s: string) => s.replace(re, (m) => m);
""",
        [rb"\x00", rb"\x1f"],
    ),
    # Red-team #322 section 4: a negated or compared test rejects CLEAN input; it never counts.
    "negated_test_in_rejecting_if": (
        rb"""export function f(s: string) {
  if (!/[\x00-\x1f]/.test(s)) throw new Error("x");
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    "negated_match_in_rejecting_if": (
        rb"""export function f(s: string) {
  if (!s.match(/\x1b/)) return false;
  return true;
}
""",
        [rb"\x1b"],
    ),
    "compared_test_in_rejecting_if": (
        rb"""export function f(s: string) {
  if (/\x1f/.test(s) === false) return null;
  return s;
}
""",
        [rb"\x1f"],
    ),
    "binding_negated_test_in_rejecting_if": (
        rb"""const re = /[\x00-\x1f]/;
export function f(s: string) {
  if (!re.test(s)) throw new Error("x");
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    # Near misses of the two chains above.
    "operand_of_an_and_in_a_rejecting_if": (
        rb"""export function f(s: string, strict: boolean) {
  if (strict && /\x1b/.test(s)) return null;
  return s;
}
""",
        [rb"\x1b"],
    ),
    "and_inside_the_or": (
        rb"""export function f(s: string, strict: boolean) {
  if (s === "" || strict && /\x1b/.test(s)) return null;
  return s;
}
""",
        [rb"\x1b"],
    ),
    "else_branch_of_a_ternary_before_the_or": (
        rb"""export function f(s: string, a: boolean) {
  if (a ? s === "" : s === "x" || /\x1b/.test(s)) return null;
  return s;
}
""",
        [rb"\x1b"],
    ),
    "or_in_an_if_that_does_not_reject": (
        rb"""export function f(s: string) {
  let n = 0;
  if (s === "" || /\x1b/.test(s)) { n++; }
  return n;
}
""",
        [rb"\x1b"],
    ),
    "negated_operand_of_a_rejecting_or": (
        rb"""export function f(s: string) {
  if (s === "" || !/\x1b/.test(s)) return null;
  return s;
}
""",
        [rb"\x1b"],
    ),
    "or_inside_a_call_argument": (
        rb"""export function f(s: string) {
  if (check(s === "" || /\x1b/.test(s))) return null;
  return s;
}
""",
        [rb"\x1b"],
    ),
    "negated_test_in_a_returned_or": (
        rb"""export function f(s: string, ok: boolean) {
  return ok || !/\x1b/.test(s);
}
""",
        [rb"\x1b"],
    ),
    "returned_or_on_the_next_line": (
        rb"""export function f(s: string, ok: boolean) {
  return s !== "" && !/\x1b/.test(s)
    || ok
}
""",
        [rb"\x1b"],
    ),
    "returned_ternary": (
        rb"""export function f(s: string) {
  return !/\x1b/.test(s) ? 1 : 2;
}
""",
        [rb"\x1b"],
    ),
    "positive_test_returned": (
        rb"""export function f(s: string) {
  return s !== "" && /\x1b/.test(s);
}
""",
        [rb"\x1b"],
    ),
    "double_negation_returned": (
        rb"""export function f(s: string) {
  return !!/\x1b/.test(s);
}
""",
        [rb"\x1b"],
    ),
    # Review #322: a replace whose result is discarded strips nothing (strings are immutable).
    "replace_result_discarded": (
        rb"""export function f(s: string) {
  s.replace(/[\x00-\x1f]/g, "");
  return s;
}
""",
        [rb"\x00", rb"\x1f"],
    ),
    "binding_replace_result_discarded": (
        rb"""const re = /[\x00-\x1f]/g;
export function f(s: string) {
  s.replace(re, "");
  return s;
}
""",
        [rb"\x00", rb"\x1f"],
    ),
}


@pytest.mark.parametrize("case", sorted(DELIBERATE))
def test_deliberate_escaped_check_is_info(tmp_path: Path, case: str) -> None:
    body, escapes = DELIBERATE[case]
    assert _levels(tmp_path, body, escapes) == ["INFO"]


@pytest.mark.parametrize("case", sorted(UNRELATED))
def test_escaped_regex_in_unrelated_code_stays_minor(tmp_path: Path, case: str) -> None:
    body, escapes = UNRELATED[case]
    assert _levels(tmp_path, body, escapes) == ["MINOR"]



@pytest.mark.parametrize("case", sorted(DELIBERATE) + sorted(UNRELATED))
def test_regex_expression_is_bounded_in_every_case(case: str) -> None:
    """Non-vacuity: every case reaches the purpose check (the regex is bounded), so a MINOR is a real verdict."""
    from cpv_lint_engine import _mask_js, _regex_expr_bounds

    body, escapes = {**DELIBERATE, **UNRELATED}[case]
    text = body.decode("latin-1")
    at = body.index(escapes[0])
    bounds = _regex_expr_bounds(text, at, at + len(escapes[0]), _mask_js(text))
    assert bounds is not None
    expr = text[bounds[0] : bounds[1]]
    assert expr.startswith(("/", "new RegExp(")), expr
    assert escapes[-1].decode("latin-1") in expr


def test_division_before_the_regex_is_not_taken_as_its_start() -> None:
    """`a / b > 1 ? s.replace(/\\x1f/g, ...)`: the bounds are exactly the literal, never from the division slash."""
    from cpv_lint_engine import _mask_js, _regex_expr_bounds

    body, escapes = DELIBERATE["division_before_regex_on_line"]
    text = body.decode("latin-1")
    at = body.index(escapes[0])
    bounds = _regex_expr_bounds(text, at, at + len(escapes[0]), _mask_js(text))
    assert bounds is not None and text[bounds[0] : bounds[1]] == "/\\x1f/g"



def test_division_after_a_generic_call_is_not_taken_as_the_regex_start() -> None:
    """`id<number>(1) / 2 > 0 ? s.split(/\\x1f/) ...`: bounded exactly to the literal."""
    from cpv_lint_engine import _mask_js, _regex_expr_bounds

    body, escapes = UNRELATED["division_after_generic_call"]
    text = body.decode("latin-1")
    at = body.index(escapes[0])
    bounds = _regex_expr_bounds(text, at, at + len(escapes[0]), _mask_js(text))
    assert bounds is not None and text[bounds[0] : bounds[1]] == "/\\x1f/"



def test_division_right_after_a_generic_close_is_not_bounded_as_a_regex() -> None:
    """`Foo<T> / "...".length / 2`: the slash after `Foo<T>` is a division, so nothing is bounded (MINOR stays)."""
    from cpv_lint_engine import _mask_js, _regex_expr_bounds

    text = (rb"""const y = Foo<T> / "\x1f".length / 2;
""").decode("latin-1")
    at = text.index("\\x1f")
    assert _regex_expr_bounds(text, at, at + 4, _mask_js(text)) is None
    assert _regex_expr_bounds(text, at, at + 4) is None


def test_comparison_greater_than_still_starts_a_regex() -> None:
    """`a > /\\x1f/`: a comparison ">" is an operator, so the regex after it is bounded."""
    from cpv_lint_engine import _mask_js, _regex_expr_bounds

    text = (rb"""const ok = a > /\x1f/.source.length;
""").decode("latin-1")
    at = text.index("\\x1f")
    bounds = _regex_expr_bounds(text, at, at + 4, _mask_js(text))
    assert bounds is not None and text[bounds[0] : bounds[1]] == "/\\x1f/"


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [("const y = Foo<T>", True), ("x as Map<string, number[]>", True), ("const ok = a >", False), ("const f = (x) =>", False)],
)
def test_generic_close_detection(prefix: str, expected: bool) -> None:
    from cpv_lint_engine import _gt_closes_generic

    assert _gt_closes_generic(prefix, len(prefix) - 1) is expected


@pytest.mark.parametrize(
    ("case", "raw_fooled"),
    [("if_and_return_inside_strings", False), ("if_and_return_inside_comments", False), ("if_keyword_inside_line_comment", True)],
)
def test_decoys_against_the_if_scan(case: str, raw_fooled: bool) -> None:
    """Non-vacuity of the decoys.

    The whole-condition rule already rejects the string and comment decoys on the RAW text. The line-comment decoy
    (a line comment ending in "if", then `(/re/.test(s)) && process.exit(1)`) DOES fool a raw scan, and the masked
    copy keeps MINOR.
    """
    from cpv_lint_engine import (
        _in_rejecting_if,
        _mask_js,
        _matching_close,
        _regex_expr_bounds,
    )

    body, escapes = UNRELATED[case]
    text = body.decode("latin-1")
    at = body.index(escapes[0])
    bounds = _regex_expr_bounds(text, at, at + len(escapes[0]), _mask_js(text))
    assert bounds is not None
    call_open = text.index("(", text.index(".test", bounds[1] - 1))
    call_end = _matching_close(text, call_open)
    assert call_end is not None
    assert _in_rejecting_if(text, bounds[0], call_end) is raw_fooled
    assert _in_rejecting_if(_mask_js(text), bounds[0], call_end) is False


def test_raw_control_byte_in_deliberate_replace_stays_minor(tmp_path: Path) -> None:
    body = b"export const clean = (s: string) => s.replace(/[\x01]/g, \"\");\n"
    assert _levels(tmp_path, body, [b"\x01"]) == ["MINOR"]


def test_one_raw_label_among_escapes_stays_minor(tmp_path: Path) -> None:
    body = b"export const clean = (s: string) => s.replace(/[" + rb"\x00" + b"-\x1f]/g, \"\");\n"
    assert _levels(tmp_path, body, [rb"\x00", b"\x1f"]) == ["MINOR"]


def test_other_rule_over_deliberate_check_stays_minor(tmp_path: Path) -> None:
    body, escapes = DELIBERATE["direct_replace"]
    assert _levels(tmp_path, body, escapes, code="eslint(no-debugger)") == ["MINOR"]


@pytest.mark.parametrize("spans", [[], [(10_000, 4)], [(-1, 4)], [(0, 0)]])
def test_uncheckable_span_stays_minor(tmp_path: Path, spans: list[tuple[int, int]]) -> None:
    body, _ = DELIBERATE["direct_replace"]
    (tmp_path / "a.ts").write_bytes(body)
    report = ValidationReport()
    _parse_oxlint_json(tmp_path, FakeResult(json.dumps({"diagnostics": [_diag("a.ts", spans)]})), report)
    assert [r.level for r in report.results if r.message.startswith("oxlint")] == ["MINOR"]


def test_missing_file_stays_minor(tmp_path: Path) -> None:
    report = ValidationReport()
    _parse_oxlint_json(tmp_path, FakeResult(json.dumps({"diagnostics": [_diag("gone.ts", [(0, 4)])]})), report)
    assert [r.level for r in report.results if r.message.startswith("oxlint")] == ["MINOR"]


def test_path_outside_the_plugin_root_stays_minor(tmp_path: Path) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    body, _ = DELIBERATE["direct_replace"]
    (tmp_path / "outside.ts").write_bytes(body)
    at = body.index(rb"\u0000")
    report = ValidationReport()
    _parse_oxlint_json(root, FakeResult(json.dumps({"diagnostics": [_diag("../outside.ts", [(at, 6)])]})), report)
    assert [r.level for r in report.results if r.message.startswith("oxlint")] == ["MINOR"]


@pytest.mark.skipif(shutil.which("oxlint") is None, reason="oxlint not on PATH")
def test_real_oxlint_deliberate_is_info_and_delimiter_is_minor(tmp_path: Path) -> None:
    """End to end on real oxlint output with the CPV config: the strip is INFO, the split delimiter MINOR."""
    body = (
        rb"""export const clean = (s: string) => s.replace(/[\u0000-\u001f]/g, "");
export const parts = (line: string) => line.split(/\x1f/);
"""
    )
    (tmp_path / "a.ts").write_bytes(body)
    config = REPO_ROOT / "scripts" / "cpv_lint_configs" / "cpv-oxlintrc.json"
    proc = subprocess.run(
        ["oxlint", "--format=json", "-c", str(config), "a.ts"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    report = ValidationReport()
    _parse_oxlint_json(tmp_path, FakeResult(proc.stdout, proc.returncode), report)
    rows = sorted((r.line, r.level) for r in report.results if r.message.startswith("oxlint"))
    assert rows == [(1, "INFO"), (2, "MINOR")], rows
