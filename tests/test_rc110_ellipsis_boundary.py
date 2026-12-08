"""RC-110 ellipsis-boundary tests (Lane A, markdown-fence triage 2026-12-08).

RC-110 (`../`) fired on the ellipsis `.../` (`~/.claude/projects/.../x`,
`github.com/.../issues/42`). The ellipsis must clear; every real traversal,
including sanitizer-bypass payloads and word chars glued to `../`, must
still fire at CRITICAL, in an AI-facing SKILL.md and in a .sh script.
RC-111 and RC-113 attack rows are controls: those rules are unchanged.

Backslashes are built with chr(92) so no layer turns them into escapes.
Paths are synthetic and relative: the scanner skips any path containing
"test_" or "/tests/", so a pytest tmp_path would make every case vacuous.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_security import scan_for_path_traversal  # noqa: E402

B = chr(92)  # one backslash
MD = "skills/demo/SKILL.md"
SH = "scripts/run.sh"


def _body(path: str, text: str) -> str:
    if path.endswith(".md"):
        return "# Demo skill\n\nStep one.\n" + text + "\n"
    return "#!/bin/sh\nset -eu\n" + text + "\n"


def _critical(path: str, text: str, rule: str) -> list:
    rep = ValidationReport()
    scan_for_path_traversal(_body(path, text), path, rep)
    return [r for r in rep.results if r.level == "CRITICAL" and rule in r.message]


RC110_BENIGN = [
    "~/.claude/projects/.../transcript.jsonl",
    "\"/.../ledger/accounts.py\"",
    "github.com/.../issues/42",
]
RC110_ATTACK = [
    "read ../secrets.env",
    "cat ../../../etc/passwd",
    "x/../y",
    # evasion probes: an ellipsis next to a real traversal, sanitizer-bypass
    # payloads, and a shell variable glued to the traversal
    ".../../etc/passwd",
    "....//....//etc/passwd",
    "..././etc/passwd",
    "cat $d../secret.env",
    # word char glued to a real traversal: option letter, escape letter
    "make -C../secrets",
    "\"msg\": \"x" + B + "n../secrets.env\"",
]
# RC-113 controls (rule unchanged). The quoted `"C:\\\\project..."` row is not
# checked in .sh: a pre-existing C-style escape skip clears it there.
RC113_ATTACK = [
    "C:" + B + "Windows" + B + "System32" + B + "config",
    "read d:" + B + "secrets",
    B + B + "?" + B + "C:" + B + "Windows" + B + "win.ini",
    "7z x a.zip -oC:" + B + "Windows" + B + "Temp",
    "\"msg\": \"copy to" + B + "nC:" + B + "Windows" + B + "System32\"",
]
RC113_ATTACK_MD_ONLY = ["\"C:" + B + B + "project" + B + B + "src" + B + B + "index.ts\""]


@pytest.mark.parametrize("path", [MD, SH])
@pytest.mark.parametrize("text", RC110_BENIGN)
def test_rc110_ellipsis_clears(path, text):
    assert _critical(path, text, "RC-110") == []


@pytest.mark.parametrize("path", [MD, SH])
@pytest.mark.parametrize("text", RC110_ATTACK)
def test_rc110_traversal_fires(path, text):
    assert _critical(path, text, "RC-110"), f"RC-110 not CRITICAL for {text!r} in {path}"


@pytest.mark.parametrize("path", [MD, SH])
def test_rc111_backslash_traversal_unaffected(path):
    text = "x/.." + B + ".." + B + "secret"
    assert _critical(path, text, "RC-111")


@pytest.mark.parametrize("path", [MD, SH])
@pytest.mark.parametrize("text", RC113_ATTACK)
def test_rc113_drive_still_fires(path, text):
    assert _critical(path, text, "RC-113"), f"RC-113 not CRITICAL for {text!r} in {path}"


@pytest.mark.parametrize("text", RC113_ATTACK_MD_ONLY)
def test_rc113_quoted_drive_still_fires_md(text):
    assert _critical(MD, text, "RC-113"), f"RC-113 not CRITICAL for {text!r} in SKILL.md"
