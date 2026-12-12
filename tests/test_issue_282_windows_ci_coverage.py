#!/usr/bin/env python3
"""Issue #282 (static part): CPV said valid while the plugin Windows CI failed; nothing said Windows is unverified.

Static check only (diagnosing a CI run needs the network, split out): a plugin that
targets Windows (ships .ps1 / .cmd / .bat / .exe files) and has no GitHub workflow on
a Windows runner gets a WARNING [RC-WINDOWS-CI-001] "Windows not verified by CI".
WARNING never blocks, not even under --strict, so no plugin newly fails.
Controls: a commented-out Windows runner does not count; no Windows target, no row.
"""

from __future__ import annotations

import inspect
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-WINDOWS-CI-001]"
UBUNTU = "jobs:\n  test:\n    runs-on: ubuntu-latest\n    steps:\n      - run: echo hi\n"
MATRIX = "jobs:\n  test:\n    strategy:\n      matrix:\n        os: [ubuntu-latest, windows-latest]\n    runs-on: ${{ matrix.os }}\n"


def _plugin(tmp_path: Path, files: dict[str, str], workflow: str | None) -> Path:
    root = tmp_path / "plug"
    root.mkdir()
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
    if workflow is not None:
        (root / ".github" / "workflows").mkdir(parents=True)
        (root / ".github" / "workflows" / "ci.yml").write_text(workflow, encoding="utf-8")
    return root


def _rows(root: Path) -> list[tuple[str, str]]:
    report = ValidationReport()
    vp.check_windows_ci_coverage(root, report)
    return [(str(r.level), r.message) for r in report.results if RULE in r.message]


def test_powershell_without_windows_runner_warns(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, {"scripts/install.ps1": "Write-Host hi\n"}, UBUNTU))
    assert len(rows) == 1
    assert rows[0][0].endswith("WARNING")
    assert "scripts/install.ps1" in rows[0][1]


def test_exe_without_any_workflow_warns(tmp_path: Path) -> None:
    assert len(_rows(_plugin(tmp_path, {"bin/tool.exe": "MZ"}, None))) == 1


def test_windows_matrix_runner_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, {"hooks/run.cmd": "@echo off\n"}, MATRIX)) == []


def test_commented_windows_runner_still_warns(tmp_path: Path) -> None:
    wf = "jobs:\n  test:\n    # runs-on: windows-latest\n    runs-on: ubuntu-latest\n"
    assert len(_rows(_plugin(tmp_path, {"scripts/a.bat": "@echo off\n"}, wf))) == 1


def test_no_windows_target_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, {"scripts/a.sh": "echo hi\n"}, UBUNTU)) == []


def test_vendored_windows_file_does_not_count(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, {"node_modules/x/run.cmd": "@echo off\n"}, UBUNTU)) == []


def test_wired_into_main() -> None:
    assert "check_windows_ci_coverage" in inspect.getsource(vp.main)


# RC-WINDOWS-CI-002: a Windows CI job exists, but CPV never reads run results, so a CPV pass
# must say Windows is not verified by CPV itself (the #282 release had a failing Windows job).
INFO_RULE = "[RC-WINDOWS-CI-002]"


def _info_rows(root: Path) -> list[tuple[str, str]]:
    report = ValidationReport()
    vp.check_windows_ci_coverage(root, report)
    return [(str(r.level), r.message) for r in report.results if INFO_RULE in r.message]


def test_windows_job_without_windows_files_gets_the_limitation_info(tmp_path: Path) -> None:
    """The #282 shape: a TypeScript plugin, no .ps1/.cmd, a windows-latest matrix job."""
    rows = _info_rows(_plugin(tmp_path, {"src/a.ts": "export {}\n"}, MATRIX))
    assert len(rows) == 1
    assert rows[0][0].endswith("INFO")
    assert ".github/workflows/ci.yml" in rows[0][1]
    assert "does not read CI run results" in rows[0][1]


def test_windows_job_with_windows_files_gets_info_not_warning(tmp_path: Path) -> None:
    root = _plugin(tmp_path, {"hooks/run.cmd": "@echo off\n"}, MATRIX)
    assert len(_info_rows(root)) == 1
    assert _rows(root) == []


def test_no_windows_job_gets_no_limitation_info(tmp_path: Path) -> None:
    assert _info_rows(_plugin(tmp_path, {"scripts/install.ps1": "Write-Host hi\n"}, UBUNTU)) == []
    other = tmp_path / "b"
    other.mkdir()
    assert _info_rows(_plugin(other, {"src/a.ts": "export {}\n"}, None)) == []


def test_commented_windows_runner_gets_no_limitation_info(tmp_path: Path) -> None:
    wf = "jobs:\n  test:\n    # runs-on: windows-latest\n    runs-on: ubuntu-latest\n"
    assert _info_rows(_plugin(tmp_path, {"src/a.ts": "export {}\n"}, wf)) == []
