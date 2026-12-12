r"""Issue #317 — skillaudit false positives on a defensive mod (sections A and B).

Reconstructed fixtures: the reporter removed the source lines, so each case is
built from the described kind of line. Two shapes are cleared by a proof, and
every malicious control keeps firing at its catalog severity:

* A: a CMD_INJECTION shell word inside a regex literal consumed directly by
  ``.test(`` (``if (/\b(?:bash|sh|zsh)\s+<</.test(cmd))``).
* B: SSRF_ADVANCED pattern 4 on ``const target = toolPath(input);`` where the
  same-file helper returns node:path ``resolve(...)``: a filesystem path.

Comment-line findings are not changed (owner ruling: no softening).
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

_PATH = "hooks/auto-allow/logic.ts"
_RESOLVE_IMPORT = 'import { resolve } from "node:path";\n'
_HELPER = (
    "function toolPath(input: { file_path?: string }): string {\n"
    '  return resolve(process.cwd(), input.file_path ?? "");\n}\n'
)


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable the skillaudit content cache so every scan runs fresh."""
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _hits(content: str, rule: str) -> list[dict]:
    """Actionable (non-suppressed) findings of ``rule`` for ``content``."""
    return [f for f in scan_content(content, _PATH) if f.get("ruleId") == rule and not f.get("suppressed")]


def test_tested_regex_literal_is_not_cmd_injection() -> None:
    """A shell word in a detector regex fed straight to ``.test(`` is not a command."""
    src = "export function f(cmd: string): boolean {\n  if (/\\b(?:bash|sh|zsh)\\s+<</.test(cmd)) return true;\n  return false;\n}\n"
    assert not _hits(src, "CMD_INJECTION"), _hits(src, "CMD_INJECTION")


@pytest.mark.parametrize(
    "src",
    [
        # (each regex body has a character after the shell word, so the catalog
        # match sits INSIDE the body and only the guards decide)
        # the regex text handed to a process through .source
        "if (/x|sh\\b/.test(c)) run(OTHER.source);\n",
        # an exec sink on the same line as the test
        'if (/x|sh\\b/.test(c)) execSync("y");\n',
        # the regex stored, not consumed on the line
        "const r = /x|sh\\b/;\n",
        # a regex-looking text inside a string, in regex position after a paren
        'const s = "(/x|sh\\b/.test(c))";\n',
        # a second match outside the literal
        'if (/x|sh\\b/.test(c) || run("a; bash")) {}\n',
        # an earlier regex holding a quote is lexed whole (issue 317); an exec after it still fires
        'const q = /["\x27]/;\nif (/x|sh\\b/.test(c)) execSync("y");\n',
        # a backtick in an earlier regex makes the lexer read a string as code
        'const q = /`/;\nconst s = "`; if (/x|sh\\b/.test(c)) {} `";\nconst z = 1; // `\n',
        # a deny-table row: later uses are not proven
        'const DENY = [["curl-pipe-shell", /curl[^|]*\\|\\s*(?:bash|sh)\\b/]];\n',
    ],
)
def test_cmd_injection_controls_still_fire(src: str) -> None:
    """Regex text that can reach a process, or an unproven use, stays critical."""
    hits = _hits(src, "CMD_INJECTION")
    assert hits, f"must fire CMD_INJECTION: {src!r}"
    assert all(f.get("severity") == "critical" for f in hits), hits


@pytest.mark.parametrize(
    "src",
    [
        _RESOLVE_IMPORT
        + _HELPER
        + "export function check(input: { file_path?: string }) {\n  const target = toolPath(input);\n  return target;\n}\n",
        _RESOLVE_IMPORT
        + "export const f = (input: { file_path: string }) => {\n  const target = resolve(input.file_path);\n  return target;\n};\n",
    ],
)
def test_path_resolve_target_is_not_ssrf(src: str) -> None:
    """A node:path ``resolve`` result named ``target`` is a filesystem path."""
    assert not _hits(src, "SSRF_ADVANCED"), _hits(src, "SSRF_ADVANCED")


@pytest.mark.parametrize(
    "src",
    [
        # join can yield a URL (http:/h/x)
        'import { join } from "node:path";\nconst target = join(base, input.url);\n',
        # the helper returns the input itself
        "function toolPath(i: { url: string }): string {\n  return i.url;\n}\nconst target = toolPath(input);\n",
        # one return is not a resolve call
        _RESOLVE_IMPORT
        + "function toolPath(i: any): string {\n  if (i.x) return i.url;\n  return resolve(i.p);\n}\n"
        + "const target = toolPath(input);\n",
        # the helper is rebound later
        _RESOLVE_IMPORT + _HELPER + "toolPath = (i: any) => i.url;\nconst target = toolPath(input);\n",
        # a parameter shadows the node:path import
        _RESOLVE_IMPORT
        + "export function g(resolve: (p: string) => string) {\n  const target = resolve(input.url);\n}\n",
        # red-team rt3 S1: a sink fetched through a computed globalThis member
        _RESOLVE_IMPORT + 'const target = resolve(cwd, input.p);\nconst g = globalThis["fe" + "tch"]; g(target);\n',
        # red-team rt3 S2: a network module required by a concatenated name
        _RESOLVE_IMPORT + 'const hx = require("ht" + "tps");\nconst target = resolve(cwd, input.p);\nhx.get(target);\n',
        # a computed member through a cast, index held in a variable
        _RESOLVE_IMPORT
        + 'const target = resolve(cwd, input.p);\nconst k = "fe" + "tch"; (globalThis as any)[k](target);\n',
        # a network module import whose export may be aliased
        _RESOLVE_IMPORT
        + 'import * as h from "node:https";\nconst target = resolve(cwd, input.p);\nconst q = h; q.get(target);\n',
        # review follow-up routes: built-in module loader with a computed name
        _RESOLVE_IMPORT
        + 'const hx = process.getBuiltinModule("ht" + "tps");\nconst target = resolve(cwd, input.p);\nhx.get(target);\n',
        # the internal module loader
        _RESOLVE_IMPORT
        + 'const hx = module.constructor._load("ht" + "tps");\nconst target = resolve(cwd, input.p);\nhx.get(target);\n',
        # indirect eval
        _RESOLVE_IMPORT + 'const target = resolve(cwd, input.p);\n(0, eval)("fe" + "tch")(target);\n',
        # a Function constructor call
        _RESOLVE_IMPORT + 'const target = resolve(cwd, input.p);\nnew Function("t", "return fe" + "tch(t)")(target);\n',
        # a dynamic import of a computed module name
        _RESOLVE_IMPORT
        + 'const target = resolve(cwd, input.p);\nconst m = await import("ht" + "tps"); m.get(target);\n',
        # destructuring from a built-in module loader
        _RESOLVE_IMPORT
        + "const { get } = process.getBuiltinModule(name);\nconst target = resolve(cwd, input.p);\nget(target);\n",
        # destructuring from a require of a concatenated name
        _RESOLVE_IMPORT
        + 'const { get } = require("ht" + "tps");\nconst target = resolve(cwd, input.p);\nget(target);\n',
        # resolve from another module
        'import { resolve } from "./my-path.js";\nconst target = resolve(input.file_path);\n',
        # a request hidden in the arguments
        _RESOLVE_IMPORT + "const target = resolve(await fetch(input.url));\n",
        # a request sink anywhere in the file (Windows UNC / new URL(target, base))
        _RESOLVE_IMPORT + _HELPER + "const target = toolPath(input);\nawait fetch(new URL(target, base));\n",
        # more after the call
        _RESOLVE_IMPORT + 'const target = resolve(input.p) + "?u=" + input.url;\n',
    ],
)
def test_ssrf_controls_still_fire(src: str) -> None:
    """A value that can carry an attacker URL, or an unproven helper, stays high."""
    hits = _hits(src, "SSRF_ADVANCED")
    assert hits, f"must fire SSRF_ADVANCED: {src!r}"
    assert all(f.get("severity") == "high" for f in hits), hits
