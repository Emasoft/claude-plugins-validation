"""Lane C review C3 (MAJOR): a Cisco scanner that cannot start must not read as RAN with 0 findings.

a88b39fe starts the scanner through cpv_orphan_guard.py. When `shutil.which` finds a
`skill-scanner` that cannot be exec-ed (missing interpreter: the guard exits 127), or
the guard refuses it (exit 3), or the scanner exits non-zero without writing a report,
run_cisco_scan returned invoked=True with no findings, report_findings added no row and
validate_security recorded the step as RAN. Before a88b39fe the missing-interpreter case
gave the INFO row "Cisco skill-scanner skipped — uvx invocation failed".
Now: a non-zero exit with no parsable report is invoked=False, and report_findings emits
an INFO "skipped" row that validate_security reads as SKIPPED (never RAN, never the
"timeout" wording that means FAILED). A non-zero exit WITH a report keeps its findings,
and exit 0 keeps the old behaviour. Inputs: reports_dev/lane-c/review/probe_cisco_real.py.
"""

from __future__ import annotations

import json
import os
import stat
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cpv_skill_scanner as css  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX shebang stand-in for skill-scanner")

_SAMPLE = {
    "results": [
        {"findings": [{"severity": "high", "rule_id": "static.x", "message": "leaks env", "location": {"file": "a.md", "line": 3}}]}
    ]
}


def _fake_scanner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, body: str) -> Path:
    bindir = tmp_path / "bin"
    bindir.mkdir()
    fake = bindir / "skill-scanner"
    fake.write_text(body, encoding="utf-8")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{bindir}{os.pathsep}/usr/bin{os.pathsep}/bin")
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    return plugin


def _security_step_status(report: ValidationReport) -> str:
    """The status rule of validate_security (Cisco step): SKIPPED on a skipped/unavailable row,
    FAILED on a timeout row, otherwise RAN."""
    msgs = [(r.message or "").lower() for r in report.results]
    cisco = [m for m in msgs if "cisco" in m or "skill-scanner" in m]
    if any("timeout" in m and "cisco" in m for m in msgs):
        return "FAILED"
    if any(k in m for m in cisco for k in ("unavailable", "not found", "skipped", "failed to resolve")):
        return "SKIPPED"
    return "RAN"


def _run(plugin: Path) -> tuple[css.CiscoScanResult, ValidationReport]:
    result = css.run_cisco_scan(plugin, timeout_seconds=30)
    report = ValidationReport()
    css.report_findings(result, plugin, report)
    return result, report


@posix_only
def test_missing_interpreter_is_skipped_not_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _fake_scanner(tmp_path, monkeypatch, "#!/nonexistent/interpreter\necho never\n")
    result, report = _run(plugin)
    assert result.invoked is False, (result.exit_code, result.raw_stderr)
    assert result.exit_code != 0
    assert [r.level for r in report.results] == ["INFO"], [(r.level, r.message) for r in report.results]
    assert _security_step_status(report) == "SKIPPED"


@posix_only
def test_exit_1_without_report_is_skipped_not_ran(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    plugin = _fake_scanner(tmp_path, monkeypatch, "#!/bin/sh\necho \"scanner crashed\" >&2\nexit 1\n")
    result, report = _run(plugin)
    assert result.invoked is False
    assert result.exit_code == 1
    assert "exited 1" in result.skipped_reason
    assert _security_step_status(report) == "SKIPPED"


@dataclass
class _FakeCompleted:
    stdout: str
    stderr: str
    returncode: int


@pytest.mark.parametrize("code", [3, 127, -9, 2])
def test_guard_refusal_and_signal_exits_are_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    """Exit 3 = cpv_orphan_guard refused the argv, 127 = it could not exec, -9 = killed: no report."""
    monkeypatch.setattr(css, "is_uvx_available", lambda: True)
    monkeypatch.setattr(
        css, "_run_in_own_process_group", lambda *a, **kw: _FakeCompleted(stdout="", stderr="guard: refused", returncode=code)
    )
    result, report = _run(tmp_path)
    assert result.invoked is False
    assert result.exit_code == code
    assert "timeout" not in result.skipped_reason.lower()
    assert "guard: refused" not in result.skipped_reason  # scanner stderr is never echoed into the report
    assert _security_step_status(report) == "SKIPPED"


@posix_only
def test_nonzero_exit_with_report_keeps_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control: a scanner that writes its JSON and exits non-zero (findings present) still RAN."""
    sample = tmp_path / "sample.json"
    sample.write_text(json.dumps(_SAMPLE), encoding="utf-8")
    body = (
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        "  if [ \"$1\" = \"--output-json\" ]; then cp \"" + str(sample) + "\" \"$2\"; fi\n"
        "  shift\n"
        "done\n"
        "exit 1\n"
    )
    plugin = _fake_scanner(tmp_path, monkeypatch, body)
    result, report = _run(plugin)
    assert result.invoked is True
    assert len(result.findings) == 1
    assert _security_step_status(report) == "RAN"
    assert [r.level for r in report.results] == ["MAJOR"]


def test_nonzero_exit_with_stdout_report_keeps_findings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(css, "is_uvx_available", lambda: True)
    monkeypatch.setattr(
        css,
        "_run_in_own_process_group",
        lambda *a, **kw: _FakeCompleted(stdout=json.dumps(_SAMPLE), stderr="", returncode=1),
    )
    result, _report = _run(tmp_path)
    assert result.invoked is True
    assert len(result.findings) == 1


@posix_only
def test_exit_0_without_report_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Control (old behaviour, pinned by test_n4glzxz6 too): exit 0 with no report stays invoked=True."""
    plugin = _fake_scanner(tmp_path, monkeypatch, "#!/bin/sh\nexit 0\n")
    result, _report = _run(plugin)
    assert result.invoked is True
    assert result.findings == ()


def test_skipped_row_any(monkeypatch: pytest.MonkeyPatch) -> None:
    """The INFO row text keeps the "skipped" keyword validate_security keys on."""
    res: Any = css.CiscoScanResult(
        invoked=False, findings=(), skipped_reason="x", raw_stdout="", raw_stderr="", exit_code=1
    )
    report = ValidationReport()
    css.report_findings(res, Path("."), report)
    assert _security_step_status(report) == "SKIPPED"
