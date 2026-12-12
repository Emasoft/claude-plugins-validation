#!/usr/bin/env python3
"""Issue #315 (cache sibling): a failed write of the *-cache-audit.md report aborted with a traceback.

The fix catches OSError at the sibling write, removes the tmp file, and records a
MAJOR "[RC-REPORT-OUTPUT-001] cache-audit report could not be written: <errno name>"
(no path) in the main report: fail closed, the verdict blocks, and no success pointer
("see <path>") is returned. The call sits before the main-report save and the exit-code
computation in main(), so the MAJOR reaches the exit code (asserted via report.exit_code).
Control: a writable directory still writes the report and returns the pointer.
"""

from __future__ import annotations

import errno
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-REPORT-OUTPUT-001]"


def _plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "plug", "version": "1.0.0"}), encoding="utf-8")
    return root


def _majors(report: ValidationReport) -> list[str]:
    return [r.message for r in report.results if str(r.level).endswith("MAJOR") and RULE in r.message]


def test_replace_failure_is_major_and_no_receipt(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plugin(tmp_path)
    main_report = tmp_path / "out" / "20261208-plug.md"

    def _deny(src: object, dst: object) -> None:
        raise PermissionError(errno.EACCES, "Permission denied", str(dst))

    monkeypatch.setattr(vp.os, "replace", _deny)
    report = ValidationReport()
    pointer = vp._run_cache_audit_separate(root, str(main_report), report)
    assert pointer is None
    majors = _majors(report)
    assert len(majors) == 1
    assert "EACCES" in majors[0]
    assert str(tmp_path) not in majors[0]
    assert report.exit_code != 0
    assert not any("see " in r.message for r in report.results)
    assert list((tmp_path / "out").glob("*.tmp")) == []


def test_write_failure_is_major(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plugin(tmp_path)
    main_report = tmp_path / "out" / "20261208-plug.md"
    real_write = Path.write_text

    def _deny_tmp(self: Path, *a: object, **k: object) -> int:
        if self.name.endswith(".tmp"):
            raise OSError(errno.ENOSPC, "No space left on device", str(self))
        return real_write(self, *a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "write_text", _deny_tmp)
    report = ValidationReport()
    assert vp._run_cache_audit_separate(root, str(main_report), report) is None
    majors = _majors(report)
    assert len(majors) == 1 and "ENOSPC" in majors[0]


def test_mkdir_failure_is_major(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plugin(tmp_path)
    blocker = tmp_path / "file"
    blocker.write_text("x", encoding="utf-8")
    report = ValidationReport()
    assert vp._run_cache_audit_separate(root, str(blocker / "sub" / "r.md"), report) is None
    assert len(_majors(report)) == 1


def test_writable_dir_still_writes_and_points(tmp_path: Path) -> None:
    root = _plugin(tmp_path)
    main_report = tmp_path / "out" / "20261208-plug.md"
    report = ValidationReport()
    pointer = vp._run_cache_audit_separate(root, str(main_report), report)
    assert pointer is not None and "see " in pointer
    assert (tmp_path / "out" / "20261208-plug-cache-audit.md").is_file()
    assert _majors(report) == []
