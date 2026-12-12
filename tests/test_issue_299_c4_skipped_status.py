"""Issue #299 C4: a Mega-Linter sub-linter the plugin did not opt into is SKIPPED, never PASS.

Two-sided: the not-enabled case prints under SKIPPED and does not block; a linter that
IS enabled and ran clean still prints under PASS.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_ci_preflight  # noqa: E402
from cpv_ci_preflight import PreflightResult  # noqa: E402


def test_not_enabled_linter_is_skipped_and_report_says_so(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    result = PreflightResult(plugin_path=tmp_path)
    cpv_ci_preflight._gate_megalinter_tool(
        result,
        gate="bandit",
        linter_id="PYTHON_BANDIT",
        tool_name="bandit",
        install_hint="pip install bandit",
        build_argv=lambda tool_bin, root: [tool_bin],
        enabled=set(),
    )
    assert [f.severity for f in result.findings] == ["SKIPPED"]
    assert result.exit_code == 0
    assert not result.passes
    cpv_ci_preflight._print_report(result)
    out = capsys.readouterr().out
    assert "SKIPPED (1)" in out
    assert "SKIPPED=1" in out
    assert "PASS=0" in out
    assert "✓ bandit" not in out


@pytest.mark.parametrize(
    "gate_name",
    ["_gate_cspell", "_gate_shellcheck", "_gate_shfmt", "_gate_bandit", "_gate_ruff"],
)
def test_every_not_enabled_site_is_skipped(gate_name: str, tmp_path: Path) -> None:
    result = PreflightResult(plugin_path=tmp_path)
    getattr(cpv_ci_preflight, gate_name)(result, set())
    assert [f.severity for f in result.findings] == ["SKIPPED"], gate_name
    assert "not enabled" in result.findings[0].message
    assert result.exit_code == 0


def test_pass_still_prints_under_pass(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    result = PreflightResult(plugin_path=tmp_path)
    result.add("mypy", "PASS", "Type check passed.")
    cpv_ci_preflight._print_report(result)
    out = capsys.readouterr().out
    assert "PASS (1)" in out
    assert "SKIPPED (" not in out
    assert "PASS=1  SKIPPED=0" in out
