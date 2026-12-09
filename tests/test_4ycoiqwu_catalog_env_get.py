#!/usr/bin/env python3
"""TRDD-4YCOIQWU (S2) step 1: the fixture that reproduces the security catalog result on the one form a mod
can use to read a credential, `$.env.get("GITHUB_TOKEN")`.

Measured on 2026-12-09: scan_for_credential_harvest reports RC-146 CRITICAL on that line of a hooks module,
while `process.env.GITHUB_TOKEN` gets no RC-146 (the read exemption the card names covers process.env and
os.getenv, not $.env.get). These tests pin both sides as they are. Step 2 (MOD-CAP-ENV-SECRET-READ) is in
tests/test_4ycoiqwu_env_secret_read.py. Step 3, giving $.env.get the process.env exemption, needs an owner
ruling and belongs to the security lane; it would leave a $.env.get token read in a module that does not
call $.http.fetch with no finding at all, so when it lands this file must change on purpose, never by
dropping the CRITICAL to INFO."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import validate_security as vs  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

MOD_LINE = '  on("session.start", async ($) => { const t = await $.env.get("GITHUB_TOKEN") })'


def harvest(content: str, path: str = "hooks/register.ts") -> list[tuple[str, str]]:
    report = ValidationReport()
    vs.scan_for_credential_harvest(content, path, report)
    return [(r.level, r.message[:8]) for r in report.results]


def test_mod_env_get_token_read_is_rc146_critical_today() -> None:
    content = "export function register(on) {\n" + MOD_LINE + "\n}\n"
    assert harvest(content) == [("CRITICAL", "[RC-146]")]


def test_process_env_token_read_gets_no_rc146() -> None:
    """The asymmetry the card describes: the Node form is exempt, the mod form is not."""
    assert harvest("const t = process.env.GITHUB_TOKEN\n", "hooks/register.js") == []
