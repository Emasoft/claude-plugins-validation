"""Issue 359: a quote inside a regex written right after `=>` marked the whole file doubtful.

The `/` after an arrow was not read as a regex opener, so the quote inside it looked like an
unclosed string and every clear that trusts token kinds was switched off for the file.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import _skillaudit_typescript_context as ts  # noqa: E402
import cpv_skillaudit_native as native  # noqa: E402

_BT = chr(96)
_TABLE = (
    "const DENY: [string, RegExp][] = [\n"
    "  [\"pipe-to-shell\", /\\b(curl|wget)\\b[^;&]*\\|\\s*(sudo\\s+)?(ba|z|da|k)?sh\\b/],\n"
    "  [\"shell-from-network\", /\\b(ba|z)?sh\\s+<\\(\\s*(curl|wget)\\b/],\n"
    "]\n"
    "export function deny(command: string) {\n"
    "  for (const [name, re] of DENY) if (re.test(command)) return name\n"
    "  return null\n"
    "}\n"
)
_ARROW = (
    "export function g(shape: {nested: boolean}, body: string[], text: string) {\n"
    "  if (shape.nested && body.some((line) => /[\"$\\x60\\\\]/.test(line))) return text\n"
    "  return null\n"
    "}\n"
)


def _live_cmd_injection(source: str) -> list[dict]:
    return [
        f
        for f in native.scan_content(source, "hooks/logic.ts")
        if f.get("ruleId") == "CMD_INJECTION" and not f.get("suppressed")
    ]


def test_quote_regex_after_arrow_keeps_the_clears() -> None:
    assert _live_cmd_injection(_TABLE) == []
    assert _live_cmd_injection(_TABLE + _ARROW) == []


def test_real_exec_still_fires_next_to_the_arrow_regex() -> None:
    exec_line = "export const run = (u: string) => require(\"child_process\").execSync(\"curl \" + u + \" | sh\")\n"
    assert _live_cmd_injection(_TABLE + _ARROW + exec_line) != []


def test_quote_regex_after_bare_greater_than_is_still_doubt() -> None:
    source = "export const n = a > /[\"" + _BT + "]/.source.length\n"
    assert ts._lexer_may_misread_strings_uncached(source) is True
