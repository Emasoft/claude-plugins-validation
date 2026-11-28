r"""Regression tests for two TypeScript classifier false positives on a string array of script text.

A TS file may hold a string array that is joined and run by another process (``node -e``)::

    export const STEP = [
      'const id = look()',
      'const { spawn } = require("child_process"), os = require("os")',
    ].join('\n')

A: declarations spelled inside a quoted string are code for that other process, so they must not make a unique
``const id = "<literal>"`` of this file look redeclared (REGEX_DOS on a provably linear ``new RegExp`` built from it).
B: a quoted element holding only ``require`` bindings is a binding line, not a call (SHELL_EXEC). Every other shape,
including a real redeclaration, a quote pair spanning code, and a call after the require, must keep firing. Real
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

from cpv_skillaudit_native import scan_content  # noqa: E402

TS_NAME = "hooks/plugin-setup/logic.ts"


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _hits(content: str, rule: str, name: str = TS_NAME) -> list[dict]:
    """Actionable (non-suppressed) findings of ``rule`` for ``content``."""
    return [f for f in scan_content(content, name) if f.get("ruleId") == rule and not f.get("suppressed")]


def _catalog_pattern_matches(content: str) -> bool:
    """True iff some REGEX_DOS catalog pattern (read from the shipped JSON) hits a line: the pre-proof baseline."""
    catalog = json.loads((SCRIPTS_DIR / "rules" / "skillaudit_patterns.json").read_text(encoding="utf-8"))
    patterns = next(r["patterns"] for r in catalog["rules"] if r["id"] == "REGEX_DOS")
    return any(re.search(p, line) for p in patterns for line in content.split("\n"))


_SEMVER = (
    "export function parseSemver(v: string) {\n"
    "  const id = '[0-9A-Za-z-]+'\n"
    "  const m = new RegExp(`^v?(\\\\d+)\\\\.(\\\\d+)\\\\.(\\\\d+)(?:-(${id}(?:\\\\.${id})*))?"
    "(?:\\\\+${id}(?:\\\\.${id})*)?$`).exec(v)\n"
    "  return m\n"
    "}\n"
)
_ID_STRINGS = "export const SCRIPT = [\n  'const id = look()',\n  'let id = null',\n  'let id = null',\n  'let id = null',\n].join('\\n')\n"


def test_a_decls_inside_string_array_do_not_block_linear_regex() -> None:
    """parseSemver's linear template regex does not fire when the other ``id`` declarations sit in quoted strings."""
    src = _SEMVER + _ID_STRINGS
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert not _hits(src, "REGEX_DOS")


def test_a_real_second_declaration_still_fires() -> None:
    """A real ``let id = req.query.x`` (not in a string) makes ``id`` redeclared: unresolved, still fires."""
    src = _SEMVER + "export function g(req: any) {\n  let id = req.query.x\n  return id\n}\n" + _ID_STRINGS
    assert _hits(src, "REGEX_DOS")


def test_a_quote_pair_spanning_code_does_not_hide_a_declaration() -> None:
    """``x = 'a'; let id = userInput; y = 'b'`` on one line: the real declaration between two strings still counts."""
    src = _SEMVER + "export function g(userInput: string) {\n  x = 'a'; let id = userInput; y = 'b'\n}\n"
    assert _hits(src, "REGEX_DOS")


def test_a_regex_literal_quote_does_not_hide_a_declaration() -> None:
    """``const re = /'/; let id = userInput; x = 'y'``: the regex quote must not pair with ``'y`` and hide ``let id``."""
    src = _SEMVER + "export function g(userInput: string) {\n  const re = /'/; let id = userInput; x = 'y'\n}\n"
    assert _hits(src, "REGEX_DOS")


def test_a_division_between_slashes_does_not_hide_a_declaration() -> None:
    """``a / b; let id = x; c / d``: division slashes hide nothing, the real declaration still counts."""
    src = (
        _SEMVER
        + "export function g(a: number, b: number, c: number, d: number, x: string) {\n  a / b; let id = x; c / d\n}\n"
    )
    assert _hits(src, "REGEX_DOS")


def test_a_string_element_with_trailing_code_still_counts() -> None:
    """A line that starts with a string but carries code after it (``'x' + 1; let id = u``) is not a whole-line string."""
    src = _SEMVER + "export function g(u: string) {\n  'x' + 1; let id = u\n}\n"
    assert _hits(src, "REGEX_DOS")


def test_a_quote_inside_template_does_not_pair_across_a_declaration() -> None:
    """Apostrophes in a backtick template do not pair into a string that hides ``let id`` inside its ``${}``."""
    src = _SEMVER + "export const t = `it's ${(() => { let id = 1; return id })()} don't`\n"
    assert _hits(src, "REGEX_DOS")


def test_a_declaration_in_backtick_template_is_not_masked() -> None:
    """A ``let id`` declared inside a template's ``${}`` is code and still counts as a second declaration."""
    src = _SEMVER + "export const t = `${(() => { let id = 1; return id })()}`\n"
    assert _hits(src, "REGEX_DOS")


def test_a_lone_quoted_line_with_interpolation_in_multiline_template_still_counts() -> None:
    """A lone-quoted line inside a multi-line template holding a real ``${}`` declaration is not blanked: still fires."""
    src = _SEMVER + "export const t = `\n'${(() => { let id = 1; return id })()}'\n`\n"
    assert _hits(src, "REGEX_DOS")


def test_a_eval_of_string_array_element_shadowing_const_still_fires() -> None:
    """A direct ``eval`` of an element ``var id = …`` can shadow the outer const: the string-line discount is off."""
    src = (
        "const id = '[a-z]+'\n"
        "export function f(userInput: string) {\n"
        "  eval([\n    'var id = userInput',\n  ].join('\\n'))\n"
        "  return new RegExp(`^\\\\d+(?:\\\\.${id})*$`)\n"
        "}\n"
    )
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert _hits(src, "REGEX_DOS")


def test_a_new_function_of_string_array_element_shadowing_const_still_fires() -> None:
    """``new Function`` over an element ``var id = …`` can shadow the outer const: the discount is off."""
    src = (
        "const id = '[a-z]+'\n"
        "export function f(userInput: string) {\n"
        "  new Function([\n    'var id = userInput',\n  ].join('\\n'))()\n"
        "  return new RegExp(`^\\\\d+(?:\\\\.${id})*$`)\n"
        "}\n"
    )
    assert _hits(src, "REGEX_DOS")


def test_a_eval_with_catastrophic_const_still_fires() -> None:
    """The eval shape with ``const id = "a+"`` under ``(?:${id})+`` fires."""
    src = (
        "const id = 'a+'\n"
        "export function f(userInput: string) {\n"
        "  eval([\n    'var id = userInput',\n  ].join('\\n'))\n"
        "  return new RegExp(`^(?:${id})+$`)\n"
        "}\n"
    )
    assert _hits(src, "REGEX_DOS")


def test_a_identifier_ending_in_eval_does_not_disable_the_discount() -> None:
    """``retrieval(`` / ``medieval(`` are not ``eval(``: the 3-pillars positive still clears."""
    src = _SEMVER + _ID_STRINGS + "export const r = retrieval(1) + medieval(2)\n"
    assert not _hits(src, "REGEX_DOS")


def test_a_catastrophic_shape_still_fires() -> None:
    """The catastrophic ``(?:${A})+`` shape with ``A = "a+"`` fires even with the string-array noise around it."""
    src = (
        'const A = "a+"\n'
        "export const re = new RegExp(`^(?:${A})+$`)\n"
        "export const SCRIPT = [\n  'const A = look()',\n].join('\\n')\n"
    )
    assert _hits(src, "REGEX_DOS")


_VAR_USE = "    RE = new RegExp(`^\\\\d+(?:\\\\.${NAME})*$`);\n"
_VAR_BASE = 'var NAME, RE;\nvar init_x = __esm({\n  "x.ts"() {\n    NAME = "[a-z]+";\n'


def test_a_var_path_clears_without_eval() -> None:
    """Control: a ``var NAME;`` list written once by ``NAME = "[a-z]+";`` resolves and the linear regex clears."""
    src = _VAR_BASE + _VAR_USE + "  }\n});\n"
    assert _catalog_pattern_matches(src), "baseline: the catalog REGEX_DOS pattern must hit this source"
    assert not _hits(src, "REGEX_DOS")


def test_a_var_path_rebound_through_eval_string_still_fires() -> None:
    """``eval("NAME = x")`` can rebind a ``var`` in sloppy mode: the string mention keeps the var path unresolved."""
    src = _VAR_BASE + '    eval("NAME = x");\n' + _VAR_USE + "  }\n});\n"
    assert _hits(src, "REGEX_DOS")


def test_a_var_path_catastrophic_literal_still_fires() -> None:
    """The var path with ``NAME = "a+"`` under a ``(?:${NAME})+`` shape fires."""
    src = 'var NAME, RE;\nNAME = "a+";\nRE = new RegExp(`^(?:${NAME})+$`);\n'
    assert _hits(src, "REGEX_DOS")


_REQUIRE_ELEMENT = '  \'const { spawn } = require("child_process"), os = require("os")\',\n'


def _array(element: str) -> str:
    """A TS string array holding ``element`` between two harmless script lines."""
    return "export const STEP = [\n  'const o = 1',\n" + element + "  'o',\n].join('\\n')\n"


def test_b_quoted_require_binding_element_does_not_fire() -> None:
    """A quoted element that only binds ``child_process`` / ``os`` through ``require`` is not SHELL_EXEC."""
    assert not _hits(_array(_REQUIRE_ELEMENT), "SHELL_EXEC")


def test_b_quoted_require_with_call_still_fires() -> None:
    """A quoted ``require("child_process").execSync(cmd)`` is a call and still fires SHELL_EXEC."""
    assert _hits(_array("  'require(\"child_process\").execSync(cmd)',\n"), "SHELL_EXEC")


def test_b_quoted_exec_call_still_fires() -> None:
    """A quoted element calling ``execSync(`` still fires SHELL_EXEC."""
    assert _hits(_array("  'execSync(cmd)',\n"), "SHELL_EXEC")


def test_b_quoted_binding_followed_by_call_still_fires() -> None:
    """A quoted require binding followed by ``; exec(cmd)`` is more than bindings and still fires SHELL_EXEC."""
    assert _hits(_array("  'const cp = require(\"child_process\"); cp.exec(cmd)',\n"), "SHELL_EXEC")
