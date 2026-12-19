"""TRDD-P6138VNO: a linter finding must be reported wherever it sits in the output, and a failed run is never silent."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import cpv_lint_engine as cle
import pytest
from cpv_validation_common import ValidationReport

NOISE = 40  # more than the largest old limit (30)


def _setup(monkeypatch: pytest.MonkeyPatch, returncode: int, stdout: str, stderr: str = "") -> None:
    """Every tool resolves and every run returns this result."""
    result = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr, rows=())
    monkeypatch.setattr(cle, "_resolve", lambda _tool: ["/bin/tool"])
    monkeypatch.setattr(cle, "_run_sandboxed", lambda *_a, **_k: (result, True))
    monkeypatch.setattr(cle, "_run_linter", lambda *_a, **_k: result)


def _run(name: str, root: Path) -> tuple[bool, ValidationReport]:
    report = ValidationReport()
    (root / "Cargo.toml").write_text("[package]\nname='x'\nversion='0.1.0'\n")
    (root / "go.mod").write_text("module x\n")
    target = root / "scripts" / "a.py"
    target.parent.mkdir(exist_ok=True)
    target.write_text("x = 1\n")
    if name == "mypy":
        cle._lint_mypy_sandboxed(root, [target], report, own_repo=False)
        return True, report
    kwargs: dict[str, Any] = {"allow_compile": True} if name in ("lint_go", "lint_rust") else {}
    return getattr(cle, name)(root, [target], report, **kwargs), report


def _messages(report: ValidationReport, level: str) -> list[str]:
    return [r.message for r in report.results if r.level == level]


@pytest.mark.parametrize(
    ("name", "level"),
    [
        ("mypy", "MINOR"),
        ("lint_css", "MINOR"),
        ("lint_html", "MINOR"),
        ("lint_sql", "MINOR"),
        ("lint_powershell", "MINOR"),
        ("lint_dockerfile", "MAJOR"),
        ("lint_yaml", "MINOR"),
    ],
)
def test_last_line_is_reported(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, level: str) -> None:
    lines = [f"row {i}" for i in range(NOISE)] + ["LAST-FINDING"]
    _setup(monkeypatch, 1, "\n".join(lines))
    _ok, report = _run(name, tmp_path)
    assert any("LAST-FINDING" in m for m in _messages(report, level))


def test_yaml_late_error_is_major_and_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lines = [f"a.yml:{i}:1: [warning] w" for i in range(NOISE)] + ["a.yml:99:1: [error] LAST-FINDING"]
    _setup(monkeypatch, 1, "\n".join(lines))
    ok, report = _run("lint_yaml", tmp_path)
    assert ok is False
    assert any("LAST-FINDING" in m for m in _messages(report, "MAJOR"))


def test_gofmt_reports_every_file_and_go_vet_every_line(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    lines = [f"f{i}.go" for i in range(NOISE)] + ["LAST.go"]
    _setup(monkeypatch, 1, "\n".join(lines))
    ok, report = _run("lint_go", tmp_path)
    assert ok is False
    assert any("LAST.go" in m for m in _messages(report, "MAJOR"))
    assert any("go vet: LAST.go" in m for m in _messages(report, "MINOR"))


def test_clippy_reports_a_late_diagnostic_and_skips_cargo_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    lines = ["   Compiling thiserror v1.0.50", "    Checking proc-macro-error v1.0.4", "  --> src/error.rs:3:5"]
    lines += ["    Removing error-chain v0.12.4", "3 | fn f() -> Result<(), Error> {"]
    lines += [f"note {i}" for i in range(NOISE)] + ["error[E0425]: LAST-FINDING"]
    lines += ["\x1b[1m\x1b[33mwarning\x1b[0m: COLOURED"]
    _setup(monkeypatch, 101, "", "\n".join(lines))
    # rustfmt shares the fake, so its own MAJOR row is expected here; only the clippy rows are checked.
    _ok, report = _run("lint_rust", tmp_path)
    clippy = [m for m in _messages(report, "MINOR") if m.startswith("clippy")]
    assert clippy == ["clippy: error[E0425]: LAST-FINDING", "clippy: warning: COLOURED"]


@pytest.mark.parametrize(
    ("name", "level", "tool"),
    [
        ("mypy", "MINOR", "mypy"),
        ("lint_css", "MINOR", "stylelint"),
        ("lint_html", "MINOR", "htmlhint"),
        ("lint_sql", "MINOR", "sqlfluff"),
        ("lint_powershell", "MINOR", "PSScriptAnalyzer"),
        ("lint_dockerfile", "MAJOR", "hadolint"),
        ("lint_yaml", "MINOR", "yamllint"),
        ("lint_go", "MINOR", "gofmt"),
        ("lint_go", "MINOR", "go vet"),
        ("lint_rust", "MINOR", "clippy"),
    ],
)
def test_failed_run_with_no_finding_line_is_not_silent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str, level: str, tool: str
) -> None:
    # Only stderr carries text, and it names neither "error:" nor "warning:".
    _setup(monkeypatch, 3, "", "" if name in ("lint_powershell", "lint_dockerfile", "lint_go") else "BOOM")
    _ok, report = _run(name, tmp_path)
    assert any(tool in m and "exited 3" in m for m in _messages(report, level))
