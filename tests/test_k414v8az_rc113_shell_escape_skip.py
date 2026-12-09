"""TRDD-K414V8AZ: the RC-113 C-style escape skip must not hide a real drive path.

The skip clears an RC-113 hit (`X:\\`) when the character after the colon and
backslash is an escape letter, so `printf "plan:\\n"` in a shell script is not
reported as a Windows path. It used to look only at the FIRST `X:\\` of the
line, so a later real drive path on the same line was hidden:
`printf "plan:\\n"; type C:\\Windows\\win.ini` gave no finding in a .sh file.
It also treated a doubled backslash as an escape in shell files, so a quoted
`"C:\\\\project\\\\src\\\\index.ts"` was cleared in .sh while it fires in SKILL.md.

Every RC-113 occurrence on the line must now be escape-shaped for the skip to
clear the line; in shell-like files a backslash after `X:\\` is a path, not an
escape. The benign printf row must still clear; SKILL.md rows are controls.

Backslashes are built with chr(92) so no layer turns them into escapes.
Paths are synthetic and relative: the scanner skips any path containing
"test_" or "/tests/", so a pytest tmp_path would make every case vacuous.
"""

from __future__ import annotations

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_security import scan_for_path_traversal  # noqa: E402

B = chr(92)  # one backslash
MD = "skills/demo/SKILL.md"
SH = "scripts/run.sh"

PRINTF_PLAN = 'printf "plan:' + B + 'n"'
REAL_DRIVE = "C:" + B + "Windows" + B + "win.ini"
DOUBLED_DRIVE = '"C:' + B * 2 + "project" + B * 2 + "src" + B * 2 + 'index.ts"'


def _body(path: str, text: str) -> str:
    if path.endswith(".md"):
        return "# Demo skill\n\nStep one.\n" + text + "\n"
    return "#!/bin/sh\nset -eu\n" + text + "\n"


def _rc113(path: str, text: str) -> list:
    rep = ValidationReport()
    scan_for_path_traversal(_body(path, text), path, rep)
    return [r for r in rep.results if r.level == "CRITICAL" and "RC-113" in r.message]


def test_printf_escape_then_real_drive_path_fires_in_sh() -> None:
    # Evasion: an escape-shaped X:\\ first on the line must not clear a later real path.
    assert _rc113(SH, PRINTF_PLAN + "; type " + REAL_DRIVE)


def test_quoted_double_backslash_drive_path_fires_in_sh() -> None:
    # A doubled backslash after C: is a quoted Windows path in a shell script.
    assert _rc113(SH, "cp x " + DOUBLED_DRIVE)


def test_printf_plan_escape_alone_clears_in_sh() -> None:
    # Benign: the only X:\\ on the line is an escape, so the skip still clears it.
    assert not _rc113(SH, PRINTF_PLAN)


def test_skill_md_control_fires() -> None:
    # Control: both shapes already fire in an AI-facing SKILL.md.
    assert _rc113(MD, "Copy " + DOUBLED_DRIVE + " now")
    assert _rc113(MD, "Run " + PRINTF_PLAN + "; type " + REAL_DRIVE)
