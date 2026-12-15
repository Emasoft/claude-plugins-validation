r"""Issues #329, #331, #332: binding-scoped consumption of a regex, and option-name tables.

Reconstructed fixtures (the reporter removed the source lines). Cleared: a non-exported
const regex or const ``[name, /re/]`` table only matched against; a row of option-shaped
strings. Every control keeps firing at catalog severity.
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

_PATH = "hooks/logic.ts"


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _hits(content: str, rule: str) -> list[dict]:
    return [f for f in scan_content(content, _PATH) if f.get("ruleId") == rule and not f.get("suppressed")]


_TABLE = (
    "const DENY: Array<[string, RegExp]> = [\n"
    '  ["pipe", /curl[^|]*\\|\\s*(?:bash|sh)\\b/],\n'
    '  ["psub", /\\b(?:bash|sh)\\s+<\\(\\s*curl/],\n'
    "];\n"
)
_LOOP = "for (const [name, rx] of DENY) { if (rx.test(c)) return name; }\n"
_MAP = "const names = DENY.map(([n]) => n);\n"


def test_deny_table_consumed_by_test_loop_and_name_map_is_cleared() -> None:
    src = "// DENY lists what is refused\n" + _TABLE + _LOOP + _MAP
    assert not _hits(src, "CMD_INJECTION"), _hits(src, "CMD_INJECTION")


@pytest.mark.parametrize(
    "src",
    [
        # exported table
        "export " + _TABLE + _LOOP,
        # regex slot turned into text and handed on
        _TABLE + "for (const [n, rx] of DENY) { run(rx.source); }\n",
        # regex slot passed to another call
        _TABLE + "for (const [n, rx] of DENY) { use(rx); }\n",
        # table escapes the module another way
        _TABLE + _LOOP + "export { DENY };\n",
        # table used by an unrecognised consumer
        _TABLE + "other(DENY);\n",
        # the table text is not a table of rows: plain string literal holds the same text
        'const t = "curl x | bash";\n',
    ],
)
def test_table_controls_still_fire(src: str) -> None:
    assert _hits(src, "CMD_INJECTION"), src


def test_const_regex_consumed_only_by_test_is_not_persistence() -> None:
    src = (
        "const STARTUP = /(?:\\.zshrc|Library\\/LaunchAgents)/;\n"
        "export function g(p: string) { return STARTUP.test(p); }\n"
    )
    assert not _hits(src, "PERSISTENCE"), _hits(src, "PERSISTENCE")


@pytest.mark.parametrize(
    "src",
    [
        # exported regex
        "export const STARTUP = /(?:\\.zshrc|Library\\/LaunchAgents)/;\nexport function g(p: string) { return STARTUP.test(p); }\n",
        # regex converted to text and used to build a path
        "const S = /Library\\/LaunchAgents/;\nwriteFileSync(S.source, x);\n",
        # same folder name inside a string handed to a write call
        'writeFileSync("/Users/a/Library/LaunchAgents/a.plist", x);\n',
        # the binding is used by something other than a match call
        "const S = /Library\\/LaunchAgents/;\nconst t = [S].map(String);\n",
    ],
)
def test_persistence_controls_still_fire(src: str) -> None:
    assert _hits(src, "PERSISTENCE"), src


_OPTS = 'const W: Record<string, string[]> = {\n  doas: ["--set-uid", "--user"],\n  sudo: ["--setuid", "--setgid", "-u"],\n};\n'
_MEMBER = "export function takes(w: string, o: string) { return (W[w] ?? []).includes(o); }\n"


def test_option_name_table_only_membership_tested_is_not_privilege_escalation() -> None:
    src = _OPTS + _MEMBER
    assert not _hits(src, "PRIVILEGE_ESC"), _hits(src, "PRIVILEGE_ESC")


@pytest.mark.parametrize(
    "src",
    [
        'spawn("sudo", ["--setuid", "root"]);\n',
        'const a = ["--setuid", userInput];\n',
        'chmod(f, "u+s");\nsetuid(0);\n',
        # the table is never tested: stored, not consumed
        _OPTS,
        # the table is handed to a process call on another line
        _OPTS + _MEMBER + 'spawn("sudo", W.sudo);\n',
        # the table is spread into an argument list
        _OPTS + _MEMBER + 'spawn("x", [...W.sudo]);\n',
        # exported table
        "export " + _OPTS + _MEMBER,
    ],
)
def test_privilege_controls_still_fire(src: str) -> None:
    assert _hits(src, "PRIVILEGE_ESC"), src


@pytest.mark.parametrize(
    "src",
    [
        # an element of the table passed to a call
        _TABLE + _LOOP + "run(DENY[0][1]);\n",
        # the regex slot copied to a local and used
        _TABLE + "for (const [n, rx] of DENY) { let r = rx; use(r); }\n",
        # a same-named parameter handed to an exec call
        _TABLE + _LOOP + "function f(DENY: string[]) { return exec(DENY[0]); }\n",
    ],
)
def test_aliasing_and_shadowing_controls_still_fire(src: str) -> None:
    assert _hits(src, "CMD_INJECTION"), src


def test_issue_330_quote_regex_elsewhere_does_not_put_the_file_in_doubt() -> None:
    """A quote-bearing regex literal elsewhere must not stop the .test() clear (issue 330)."""
    src = (
        "const q = /[\"']/;\n"
        "function f(seg: string) {\n"
        "  if (/(?:\\||;|&&)\\s*(?:bash|sh|curl)\\b/.test(seg)) return true;\n"
        "  return false;\n}\n"
    )
    assert not _hits(src, "CMD_INJECTION"), _hits(src, "CMD_INJECTION")
    # control: the same words in a plain string handed to an exec call still fire
    assert _hits('const q = /["\']/;\nexecSync("a; bash");\n', "CMD_INJECTION")
