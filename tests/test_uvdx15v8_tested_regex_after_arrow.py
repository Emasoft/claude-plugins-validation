"""TRDD-UVDX15V8 and issue 386: a regex that is only tested is not a command, also right after an arrow.

A shell word in a regex tested right after an arrow was a CRITICAL, because the proof for a tested regex did not
read a slash after an arrow as the start of a regex. Issue 386, an unpaired backtick in another regex of the
file, is pinned here too.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402

RX = r"/^cd\b.*(;bash|;zsh)\b/"
TICK = chr(96)
LIVE = f"export const live = (s: string) => /[${TICK}]/.test(s)\n"


def fires(text: str) -> bool:
    return any(
        r["ruleId"] == "CMD_INJECTION" and not r.get("suppressed") for r in native.scan_content(text, "hooks/a.ts")
    )


@pytest.mark.parametrize("extra", ["", LIVE], ids=["alone", "with-an-unpaired-backtick"])
@pytest.mark.parametrize(
    "source",
    [
        f"export const bad = (s: string) => {RX}.test(s)\n",
        f"export const bad = (s: string) => {RX}.exec(s) !== null\n",
        f"const PIPE = {RX}\nexport const bad = (s: string) => PIPE.test(s)\n",
    ],
    ids=["arrow-test", "arrow-exec", "const"],
)
def test_a_regex_that_is_only_tested_is_cleared(source, extra):
    assert not fires(source + extra)
    assert not fires(extra + source)


@pytest.mark.parametrize(
    "source",
    [
        f"export const text = () => {RX}.source\n",
        f"export const give = () => {RX}\n",
        f"export const run = (s: string) => {RX}.test(s) && execSync(s)\n",
        f"export const run = (s: string) => {RX}.exec(s) && cp.exec(s)\n",
        f"export const run = (s: string) => cp.exec(s, {RX}.exec(s))\n",
        f"export const run = (s: string) => {RX}.exec(s) && spawn(s)\n",
        f"export const both = (s: string) => {RX}.test(s) ? \"cd x;bash y\" : \"\"\n",
        "export const cmd = () => \"cd x;bash y\"\n",
        f"export const half = (a: number, b: string) => a > {RX}.test(b)\n",
    ],
    ids=["source", "returned", "exec-on-the-line", "launch-after-regex-exec", "launch-around-it", "spawn-after-it", "command-string-beside-it", "string", "after-greater-than"],
)
def test_a_command_or_a_regex_that_leaves_is_reported(source):
    assert fires(source)
