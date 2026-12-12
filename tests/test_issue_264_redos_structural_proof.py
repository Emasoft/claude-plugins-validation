r"""Issue #264 (false negative found on clean HEAD) and issue #317 section D.

Catalog REGEX_DOS pattern 2 only matches a repeated group whose body ENDS in
``+`` or ``*``, so a TypeScript literal such as ``/^(\w+\s?)*$/`` drew no finding
at all. A structural proof (``_skillaudit_typescript_context.js_regex_needs_redos_finding``)
now parses every complete JS/TS regex into a position automaton and reports
REGEX_DOS unless the automaton is proven free of exponential (EDA) and
polynomial (IDA) ambiguity. The proof only ADDS findings. The catalog finding on
a class-lead shape (``/^[a-z]+(?:[A-Z][a-z]+)*$/``, #317 section D) still fires:
a clearance for it was cut before release.

Timed in node 26 on this host, 2026-12-10, one run each, 3 s cap per case:
every attack shape below that was timed hit the cap (``(\w+\s?)*``,
``(a|aa)*``, ``(.*a){12}``, the ``i``-flag class lead at 3,000 chars,
``(?:s|ſ)+`` under ``iu``), ``^x(-[a-z-_]+)*$`` took 2.1 s at 24 segments.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cpv_skillaudit_native import scan_content  # noqa: E402

TS = "hooks/x/logic.ts"


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _redos(content: str, path: str = TS) -> list[dict]:
    """Actionable (non-suppressed) REGEX_DOS findings for ``content``."""
    return [f for f in scan_content(content, path) if f.get("ruleId") == "REGEX_DOS" and not f.get("suppressed")]


# JS/TS catastrophic shapes. 17 of these 20 drew NO finding on the old code
# (red there); D, I and O already fired through catalog patterns 2 and 3.
@pytest.mark.parametrize(
    "src",
    [
        r"const A = /^(\w+\s?)*$/;",  # the #264 repro: optional inner part
        r"const B = /^(a|aa)*$/;",  # overlapping alternation
        r"const C = /^(.*a){12}$/;",  # counted repeat of a wildcard body
        r"const D = /^(?:\d+|\d+\.\d+)*$/;",  # branches sharing a prefix
        r"const E = /^(?:[a-z]+?\s??)+?$/;",  # lazy quantifiers
        r"const F = /^(\w+)\1*$/;",  # repeated back reference
        r"const G = /^(?:s|ſ)+$/iu;",  # escape that case-folds to s
        r"const H = /^(?:\x41|A)+$/;",  # hex escape equal to the other branch
        r"const I = /^(?:-?\d+)+$/;",  # optional lead, digits split anywhere
        r"const J = /^(?:[^/]+\/?)*x$/;",  # class body with an optional separator
        r"const K = /^(\d{1,3}\.?){4,}$/;",  # counted digits, optional dot
        r"const L = /^(?=(a|aa)*b)/;",  # inside a lookahead
        r"const M = /^(?<w>\w+\s?)*$/u;",  # named group
        'const N = new RegExp("(a|aa)*$");',  # literal RegExp call
        'const O = new RegExp(String.raw`^(?:\\d+|\\d+\\.\\d+)*$`, "u");',
        r"const P = /^x(-[a-z]+)*$/.test(a) && /^(\w+\s?)*$/.test(b);",  # masked after a safe regex
        r"const Q = /^(\w+\s?)*$/.test(b) && /^x(-[a-z]+)*$/.test(a);",  # masked before a safe regex
        r"const W = /^(a|a){25}$/;",  # counted repeat of an ambiguous body (3.9 s in node at 25 a + !)
        r"const X = /^(?:(b)|a)+\1a+$/;",  # reference to a group that may not take part matches empty
        'const Y = globalThis.RegExp("(a|aa)*$");',  # the constructor reached through an object
    ],
)
def test_structural_false_negatives_fire(src: str) -> None:
    """Catastrophic JS/TS regexes the catalog patterns could not see now fire (medium)."""
    hits = _redos(src)
    assert hits, f"must fire REGEX_DOS: {src}"
    assert all(f.get("severity") == "medium" for f in hits), hits


# Shapes that already fired and must keep firing (same attack family).
@pytest.mark.parametrize(
    "src",
    [
        r"const R = /^[a-z]+(?:[A-Z][a-z]+)*$/i;",  # i flag: the lead class is no longer disjoint
        r"const S = /^x(-[a-z-_]+)*$/;",  # a - after a range is a literal -: the class holds the lead
        r"const T = /^(a+)+$/;",
        r"const U = /^[a-z]+(?:[A-Z][a-z]+)*$/.source;",  # spliced into another regex
        r"const V = /^(\s*\w+)*$/m;",
        'const C1 = new RegExp("(a|aa)" + "*$");',  # shape assembled across a concatenation
        'const C2 = /^\\d+$/.test(a) && window.RegExp(req.query.q + "$").test(b);',  # dynamic call beside a safe literal
        'const C3 = /^\\d+$/.test(a) && XRegExp(req.query.q + "$").test(b);',
    ],
)
def test_existing_attacks_keep_firing(src: str) -> None:
    """Shapes that fired before the structural scanner still fire."""
    assert _redos(src), f"must fire REGEX_DOS: {src}"


def test_source_splice_on_another_line_keeps_firing() -> None:
    """A literal reused through ``.source`` elsewhere in the file is not cleared."""
    src = 'const A = /^[a-z]+(?:[A-Z][a-z]+)*$/;\nconst B = new RegExp("(" + A.source + ")*");\n'
    assert any(f["line"] == 1 for f in _redos(src)), _redos(src)


# Linear shapes: these guard the new scanner against firing on linear regexes,
# including punctuation-lead loops.
@pytest.mark.parametrize(
    "src",
    [
        r"const c0 = /^[a-z]+(?:-[a-z]+)*$/;",  # punctuation lead
        r"const c1 = /^(?:_[0-9]+)*$/;",
        r"const c = /^[A-Z][a-z]+(?: [A-Z][a-z]+)*$/;",
        r"const d = /^(?:\/[^/]+)*$/;",  # #317 D: path segments start with /
        r"const e = /^(?:[a-z0-9-]+\.)+[a-z]{2,}$/;",
        'const f = s.replace(/\\B(?=(\\d{3})+(?!\\d))/g, ",");',
        r"const g = /^\d+(?:\.\d+)*$/;",
        r"const h = /(.)\1{7,}/;",
        r"const i = /^(\d{1,3}\.){3}\d{1,3}$/;",
        r"const j = /(?:\r?\n)+/;",
    ],
)
def test_linear_shapes_stay_clear(src: str) -> None:
    """Regexes proven linear draw no REGEX_DOS row."""
    assert not _redos(src), _redos(src)


def test_deeply_nested_regex_fires_and_does_not_crash() -> None:
    """Hostile nesting that overflows the recursive parser is reported, not raised."""
    src = "const A = /" + "(" * 400 + "a" + ")*" * 400 + "$/;"
    assert _redos(src), "deep nesting must still fire REGEX_DOS"


def test_bash_letter_class_lead_still_fires() -> None:
    """The bash ``=~`` path keeps its punctuation-only proof: a letter-class lead
    is not cleared there (locale collation and ``nocasematch`` break disjointness)."""
    src = '#!/usr/bin/env bash\n[[ "$1" =~ ^[a-z]+([A-Z][a-z]+)*$ ]] && echo ok\n'
    assert _redos(src, "skills/x/scripts/check.sh"), _redos(src, "skills/x/scripts/check.sh")
