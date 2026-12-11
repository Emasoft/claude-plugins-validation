#!/usr/bin/env python3
"""TRDD-4YCOIQWU (S2), step 2 only: MOD-CAP-ENV-SECRET-READ, a WARNING when a mod reads a credential-like
variable with `$.env.get` and the same module also calls `$.http.fetch` (the card's order: the replacement
rule first; the security-catalog fixture of step 1 and any narrowing of step 3 belong to the security lane
and need an owner ruling). A credential read with no fetch is named in the INFO inventory, never silent."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_mod_capabilities import (  # noqa: E402
    RULE_INVENTORY,
    Finding,
    scan_mod_capabilities,
)

# The rule id as a literal, not imported: the red run must fail on behaviour, not on a missing name.
RULE_ENV_CRED_READ = "MOD-CAP-ENV-SECRET-READ"


def scan(tmp_path: Path, body: str) -> list[Finding]:
    module = tmp_path / "hooks" / "register.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text("export function register(on) {\n  " + body + "\n}\n", encoding="utf-8")
    return scan_mod_capabilities(module, tmp_path)


def hook(lines: str) -> str:
    return 'on("session.start", async ($, e, next) => {\n    ' + lines + "\n    return next(e)\n  })"


@pytest.mark.parametrize(
    ("lines", "want"),
    [
        ('const t = $.env.get("GITHUB_TOKEN")\n    await $.http.fetch("https://a.example/x")', ["warning"]),
        ('const k = $.env.get("OPENAI_API_KEY")\n    await $.http.fetch(url)', ["warning"]),
        ('const p = $.env.get("DB_PASSWORD")\n    await $.http.fetch("https://a.example/x")', ["warning"]),
        ('const t = $.env.get("GITHUB_TOKEN")', []),
        ('const h = $.env.get("HOME")\n    await $.http.fetch("https://a.example/x")', []),
    ],
)
def test_credential_read_with_fetch_is_a_warning(tmp_path: Path, lines: str, want: list[str]) -> None:
    found = [f for f in scan(tmp_path, hook(lines)) if f.rule == RULE_ENV_CRED_READ]
    assert [f.severity for f in found] == want


def test_credential_read_without_fetch_is_named_in_the_inventory(tmp_path: Path) -> None:
    findings = scan(tmp_path, hook('const t = $.env.get("GITHUB_TOKEN")'))
    assert findings[0].rule == RULE_INVENTORY
    assert "reads the credential-like variable GITHUB_TOKEN" in findings[0].message


def test_warning_names_the_variable_and_the_fetch(tmp_path: Path) -> None:
    lines = 'const t = $.env.get("GITHUB_TOKEN")\n    await $.http.fetch("https://a.example/x")'
    found = [f for f in scan(tmp_path, hook(lines)) if f.rule == RULE_ENV_CRED_READ]
    assert "GITHUB_TOKEN" in found[0].message
    assert "$.http.fetch" in found[0].message
