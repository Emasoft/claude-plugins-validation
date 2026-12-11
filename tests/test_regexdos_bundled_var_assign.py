r"""Regression tests for the REGEX_DOS false positive on a linear template-literal
regex whose ``${NAME}`` constants come from an esbuild bundle.

esbuild hoists every top-level ``const`` into one ``var A, B, C;`` list with no
initialisers and assigns each once, as a bare statement, inside an init function::

    var PRRD_META_KEY, PRRD_META_VALUE, PRRD_META_ENTRY, PRRD_META_TAIL_RE;
    ...
        PRRD_META_KEY = "[a-z][a-z0-9-]*";

A const-only resolver left every such ``${NAME}`` opaque, so a provably linear
delimiter-anchored regex fired. The resolver now also accepts a name declared
exactly once, in a no-initialiser ``var``/``let`` list, written exactly once by a
bare ``NAME = <literal>;`` statement. Every other shape must keep firing. Real
scanner, no mocks.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _skillaudit_typescript_context import (  # noqa: E402
    _is_anchored_repeat_in_unrepeated_groups,
)
from cpv_skillaudit_native import scan_content  # noqa: E402


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _redos_hits(content: str) -> list[dict]:
    """Actionable (non-suppressed) REGEX_DOS findings for ``content``."""
    return [
        f
        for f in scan_content(content, "bin/lib/specgrep.mjs")
        if f.get("ruleId") == "REGEX_DOS" and not f.get("suppressed")
    ]


def _catalog_pattern_matches(content: str) -> bool:
    """True iff some REGEX_DOS catalog pattern (read from the shipped JSON) hits a line: the pre-proof baseline."""
    catalog = json.loads((SCRIPTS_DIR / "rules" / "skillaudit_patterns.json").read_text(encoding="utf-8"))
    patterns = next(r["patterns"] for r in catalog["rules"] if r["id"] == "REGEX_DOS")
    return any(re.search(p, line) for p in patterns for line in content.split("\n"))


_USE = r"    RE = new RegExp(`^\\d+(?:\\.${ID})*$`);" + "\n"


def _bundle(decl: str, body: str) -> str:
    """Wrap ``body`` statements in an esbuild-style init function after the ``decl`` line(s)."""
    return decl + '\nvar init_x = __esm({\n  "x.ts"() {\n' + body + "  }\n});\n"


_ESBUILD_POSITIVE = _bundle(
    "var PRRD_RULE_DASH, PRRD_META_KEY, PRRD_META_VALUE, PRRD_META_ENTRY,\n  PRRD_META_TAIL_RE;",
    '    PRRD_RULE_DASH = "\\u2014";\n'
    '    PRRD_META_KEY = "[a-z][a-z0-9-]*";\n'
    '    PRRD_META_VALUE = "[^\\\\s,{}]+";\n'
    "    PRRD_META_ENTRY = `${PRRD_META_KEY}:${PRRD_META_VALUE}`;\n"
    "    PRRD_META_TAIL_RE = new RegExp(`(?<![ \\\\t])[ \\\\t]+\\\\{(${PRRD_META_ENTRY}"
    "(?:, *${PRRD_META_ENTRY})*)\\\\}\\\\s*$`);\n",
)


def test_esbuild_var_list_assignment_shape_clears() -> None:
    """The real esbuild shape (var list, one bare assignment per name, chained templates) is linear: no REGEX_DOS."""
    assert _catalog_pattern_matches(_ESBUILD_POSITIVE), "baseline: the catalog REGEX_DOS pattern must hit this source"
    hits = _redos_hits(_ESBUILD_POSITIVE)
    assert not hits, f"bundled linear regex must not fire: {hits!r}"

# Near misses of the esbuild shape above: the leading lookbehind must not clear any of them.
@pytest.mark.parametrize(
    ("old", "new"),
    [
        # The value class can eat the ``,`` separator: exponential backtracking.
        ("[^\\\\s,{}]+", "[^\\\\s{}]+"),
        # The value class can eat the ``{`` that fences the repeat off from the lookbehind.
        ("[^\\\\s,{}]+", "[^\\\\s,}]+"),
        # No ``{`` at all: nothing separates the lookbehind from the repeat.
        ("[ \\\\t]+\\\\{(", "[ \\\\t]+("),
        # The lookbehind excludes another class, so every position of a blank run is rescanned: quadratic.
        ("(?<![ \\\\t])", "(?<![x])"),
    ],
    ids=["value-eats-comma", "value-eats-brace", "no-brace", "unrelated-lookbehind"],
)
def test_esbuild_near_miss_still_fires(old: str, new: str) -> None:
    """One change away from the safe esbuild shape: still fires."""
    assert old in _ESBUILD_POSITIVE, "the edit must apply"
    src = _ESBUILD_POSITIVE.replace(old, new)
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert _redos_hits(src)

# A repeated group holding the lookbehind can hide a feeder: quadratic in node (32k chars, 6 s).
# Judged at the predicate, because another REGEX_DOS check also fires on this line.
def test_repeated_group_with_lookbehind_is_not_cleared() -> None:
    """The delimiter-anchored clear must refuse a repeat followed by a repeated group holding a lookbehind."""
    assert not _is_anchored_repeat_in_unrepeated_groups("const RE = /^x(-[a-z]+)*(?:(?<![;])[;]+|[-a-z])*$/;")


def _id_bundle(decl: str, body: str) -> str:
    """Bundle that assigns ``ID`` per ``body`` and then builds the delimiter-anchored regex from it."""
    return _bundle(decl, body + _USE)


_ID_OK = '    ID = "[a-z]+";\n'


def test_simple_var_list_assignment_clears() -> None:
    """Control: ``var A, ID;`` plus one ``ID = "[a-z]+";`` resolves and the delimiter-anchored regex clears."""
    src = _id_bundle("var A, ID, RE;", _ID_OK)
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert not _redos_hits(src)


def test_second_non_literal_assignment_fires() -> None:
    """``ID`` assigned a literal and then a non-literal: two writes, unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK + "    ID = other();\n")
    assert _redos_hits(src)


def test_second_literal_assignment_fires() -> None:
    """``ID`` assigned two different literals: two writes, unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK + '    ID = "[.a-z]+";\n')
    assert _redos_hits(src)


def test_compound_assignment_fires() -> None:
    """``ID += "x"`` is a second write to ``ID``: unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK + '    ID += "x";\n')
    assert _redos_hits(src)


def test_increment_write_fires() -> None:
    """``ID++`` is a second write to ``ID``: unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK + "    ID++;\n")
    assert _redos_hits(src)


COMPOUND_OPS = ["??=", "||=", "&&=", "<<=", ">>=", ">>>=", "**=", "-=", "*=", "/=", "%=", "|=", "&=", "^="]


@pytest.mark.parametrize("op", COMPOUND_OPS)
def test_compound_operator_write_fires(op: str) -> None:
    """Every compound assignment operator on ``ID`` is a second write: unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK + f"    ID {op} y;\n")
    assert _redos_hits(src)


def test_function_parameter_with_same_name_fires() -> None:
    """``ID`` also a function parameter anywhere in the file: may be shadowed, unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK) + "function f(ID) { return ID; }\n"
    assert _redos_hits(src)


def test_arrow_parameter_with_same_name_fires() -> None:
    """``ID`` also an arrow-function parameter anywhere in the file: unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK) + "const g = (a, ID) => ID;\n"
    assert _redos_hits(src)


def test_catch_parameter_with_same_name_fires() -> None:
    """``ID`` also a ``catch`` parameter anywhere in the file: unresolved, still fires."""
    src = _id_bundle("var ID, RE;", _ID_OK) + "try { x(); } catch (ID) { y(ID); }\n"
    assert _redos_hits(src)


def test_call_assignment_fires() -> None:
    """``ID = f();`` is not a literal: unresolved, still fires."""
    src = _id_bundle("var ID, RE;", "    ID = f();\n")
    assert _redos_hits(src)


def test_declared_twice_var_and_let_fires() -> None:
    """``var ID;`` plus ``let ID;`` is a double declaration: unresolved, still fires."""
    src = _id_bundle("var ID, RE;\nlet ID;", _ID_OK)
    assert _redos_hits(src)


def test_declared_in_two_var_lists_fires() -> None:
    """``ID`` listed in two separate ``var`` lists is a double declaration: still fires."""
    src = _id_bundle("var ID, RE;\nvar B, ID;", _ID_OK)
    assert _redos_hits(src)


def test_declaration_with_initialiser_in_list_fires() -> None:
    """``var ID = "[a-z]+", RE;`` is a list entry WITH an initialiser plus an assignment: two writes, still fires."""
    src = _id_bundle('var ID = "[a-z]+", RE;', _ID_OK)
    assert _redos_hits(src)


def test_assignment_inside_expression_fires() -> None:
    """``x = ID = "[a-z]+";`` is a chained assignment, not a bare statement: unresolved, still fires."""
    src = _id_bundle("var x, ID, RE;", '    x = ID = "[a-z]+";\n')
    assert _redos_hits(src)


def test_resolved_value_that_can_match_delimiter_fires() -> None:
    """``ID = "[.a-z]+"`` resolves but can match the ``.`` delimiter: ambiguous, still fires."""
    src = _id_bundle("var ID, RE;", '    ID = "[.a-z]+";\n')
    assert _redos_hits(src)


def test_resolved_value_with_catastrophic_shape_fires() -> None:
    """``A = "a+"`` used in ``(?:${A}a+)*`` assembles ``(?:a+a+)*``: catastrophic, still fires."""
    src = _bundle("var A, RE;", '    A = "a+";\n    RE = new RegExp(`^(?:${A}a+)*$`);\n')
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert _redos_hits(src)


@pytest.mark.parametrize(
    "extra",
    [
        "[ID] = arr;\n",
        "({ID} = obj);\n",
        "function g(o) {\n  const { ID } = o;\n  return ID;\n}\n",
        "for (ID of xs) { use(ID); }\n",
        "for (ID in o) { use(ID); }\n",
        'import { ID } from "x";\n',
        "globalThis.ID = x;\n",
    ],
)
def test_other_binding_or_write_of_the_name_fires(extra: str) -> None:
    """Destructuring, for-of/in target, import binding or ``globalThis`` write of ``ID`` leaves it unresolved: fires."""
    src = _id_bundle("var ID, RE;", _ID_OK) + extra
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert _redos_hits(src)
