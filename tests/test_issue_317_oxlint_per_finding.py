"""Issue #317: oxlint findings are one row per DIAGNOSTIC, never one per printed line.

lint_javascript ran oxlint with its default (pretty) output and turned every
non-empty stdout line into a MINOR row, capped at the first 20 lines: 3 oxlint
findings became 17 MINOR rows (code frames, help lines, the summary), and any
finding past line 20 was silently dropped. The fix runs oxlint with
`--format=json` (added to the oxlint sandbox policy) and emits exactly one row
per diagnostic, with its file and line, with no cap. Output that cannot be
parsed is a MAJOR and never a pass.
"""

from __future__ import annotations

import json
import shutil
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cpv_lint_sandbox as lint_sandbox  # noqa: E402
from cpv_lint_engine import lint_javascript  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


class FakeResult:
    def __init__(self, returncode: int, stdout: str = "", stderr: str = "") -> None:
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr
        self.tool = "oxlint"
        self.rows: list = []
        self.argv: list[str] | None = None
        self.spawned = 1


def _diag(i: int, filename: str = "src/app.ts", severity: str = "error") -> dict:
    return {
        "message": f"problem number {i}",
        "code": "eslint(no-debugger)",
        "severity": severity,
        "causes": [],
        "help": "a help line that must not become a row",
        "filename": filename,
        "labels": [{"span": {"offset": 0, "length": 1, "line": i + 1, "column": 1}}],
        "related": [],
    }


def _payload(n: int) -> str:
    return json.dumps({"diagnostics": [_diag(i) for i in range(n)], "number_of_files": 1, "number_of_rules": 93})


def _run(tmp_path: Path, result: FakeResult, argv_out: list | None = None) -> tuple[bool, ValidationReport]:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    f = src / "app.ts"
    f.write_text("debugger;\n", encoding="utf-8")
    report = ValidationReport()

    def fake_run_tool(tool, mirror, files, **kwargs):  # noqa: ARG001
        if argv_out is not None:
            argv_out.append([tool, *kwargs.get("extra_args", ())])
        return result

    with patch("cpv_lint_engine._resolve", return_value=["/bin/oxlint"]):
        with patch("cpv_lint_sandbox.run_tool", side_effect=fake_run_tool):
            ok = lint_javascript(tmp_path, [f], report)
    return ok, report


def _ox_rows(report: ValidationReport) -> list:
    return [r for r in report.results if r.message.startswith("oxlint") and r.level in ("MINOR", "MAJOR")]


def test_oxlint_runs_with_json_format(tmp_path: Path) -> None:
    argv: list = []
    _run(tmp_path, FakeResult(0, _payload(0)), argv)
    assert argv and "--format=json" in argv[0], argv


def test_oxlint_policy_accepts_json_format() -> None:
    assert "--format=json" in lint_sandbox.TOOL_POLICY["oxlint"].allowed_extra_args


def test_three_diagnostics_are_three_rows_with_file_and_line(tmp_path: Path) -> None:
    _ok, report = _run(tmp_path, FakeResult(1, _payload(3)))
    rows = _ox_rows(report)
    assert len(rows) == 3, [r.message for r in rows]
    assert all(r.file == "src/app.ts" for r in rows), [r.file for r in rows]
    assert sorted(r.line for r in rows) == [1, 2, 3]
    assert not any("help line" in r.message for r in report.results)


def test_concatenated_batch_documents_are_all_read(tmp_path: Path) -> None:
    """run_tool joins the stdout of each argv batch: two JSON documents back to back -> every diagnostic."""
    _ok, report = _run(tmp_path, FakeResult(1, _payload(2) + "\n" + _payload(3)))
    assert len(_ox_rows(report)) == 5, [f"{r.level}: {r.message}" for r in report.results]
    assert not any(r.level == "MAJOR" for r in report.results)


def test_valid_document_then_garbage_is_major(tmp_path: Path) -> None:
    ok, report = _run(tmp_path, FakeResult(1, _payload(2) + "\nnot json"))
    assert ok is False
    assert any(r.level == "MAJOR" and r.message.startswith("oxlint") for r in report.results)


def test_no_twenty_row_cap(tmp_path: Path) -> None:
    _ok, report = _run(tmp_path, FakeResult(1, _payload(25)))
    assert len(_ox_rows(report)) == 25


@pytest.mark.parametrize("stdout", ["this is not json\n  x  1 | debugger;\n", "", "[1, 2, 3]", '{"no_diagnostics": 1}'])
def test_unparseable_output_is_major_never_a_pass(tmp_path: Path, stdout: str) -> None:
    ok, report = _run(tmp_path, FakeResult(1, stdout, "boom"))
    assert ok is False
    assert any(r.level == "MAJOR" and r.message.startswith("oxlint") for r in report.results), [
        f"{r.level}: {r.message}" for r in report.results
    ]
    assert not any(r.level == "PASSED" and "oxlint" in r.message for r in report.results)


def test_clean_run_still_passes(tmp_path: Path) -> None:
    """Control: rc 0 is a pass and adds no finding row."""
    ok, report = _run(tmp_path, FakeResult(0, _payload(0)))
    assert ok is True
    assert any(r.level == "PASSED" and "oxlint" in r.message for r in report.results)
    assert not _ox_rows(report)


@pytest.mark.skipif(shutil.which("oxlint") is None, reason="oxlint not on PATH")
def test_real_oxlint_three_findings_three_rows(tmp_path: Path) -> None:
    """End to end through the real sandbox: 1 error + 2 warnings -> exactly 3 rows."""
    plugin = tmp_path / "plugin"
    (plugin / "src").mkdir(parents=True)
    f = plugin / "src" / "x.ts"
    f.write_text("const a = 1;\nconst b = 2;\ndebugger;\nexport {};\n", encoding="utf-8")
    report = ValidationReport()
    lint_javascript(plugin, [f], report)
    rows = _ox_rows(report)
    assert len(rows) == 3, [f"{r.level}: {r.message} {r.file}:{r.line}" for r in report.results]
    assert all(r.file and r.file.endswith("x.ts") for r in rows), [r.file for r in rows]
    assert sorted(r.line for r in rows) == [1, 2, 3]
