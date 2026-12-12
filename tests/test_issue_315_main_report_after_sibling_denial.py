"""Issue #315: a denied cache-audit sibling must not stop the main report from being written.

main() calls _run_cache_audit_separate before save_report_and_print_summary. The denial becomes a MAJOR
(it blocks the verdict) and the main report is still saved, so the finding reaches the file. This runs the
real sibling function and the real main-report save in the same order as main().
Control: with every destination writable, both the main report and the cache report are written.
"""

from __future__ import annotations

import errno
import json
import os
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import (  # noqa: E402
    ValidationReport,
    save_report_and_print_summary,
)

REAL_REPLACE = os.replace
RULE = "[RC-REPORT-OUTPUT-001]"


def _plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "plug", "version": "1.0.0"}), encoding="utf-8"
    )
    return root


def _print_fn(report: ValidationReport) -> None:
    print("\n".join(r.message for r in report.results))


def _deny_cache_audit_only(src: object, dst: object) -> None:
    if "cache-audit" in str(dst):
        raise PermissionError(errno.EACCES, "Permission denied", str(dst))
    REAL_REPLACE(src, dst)


def test_denied_sibling_still_writes_main_report(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _plugin(tmp_path)
    main_report = tmp_path / "out" / "20261208-plug.md"
    monkeypatch.setattr(vp.os, "replace", _deny_cache_audit_only)
    report = ValidationReport()
    assert vp._run_cache_audit_separate(root, str(main_report), report) is None
    save_report_and_print_summary(report, main_report, "Plugin Validation", _print_fn)
    assert main_report.is_file()
    assert RULE in main_report.read_text(encoding="utf-8")
    assert report.exit_code != 0
    assert not (tmp_path / "out" / "20261208-plug-cache-audit.md").exists()


def test_writable_destinations_write_both_reports(tmp_path: Path) -> None:
    """Control: with nothing denied, the main report is written and carries no output-error finding."""
    root = _plugin(tmp_path)
    main_report = tmp_path / "out" / "20261208-plug.md"
    report = ValidationReport()
    assert vp._run_cache_audit_separate(root, str(main_report), report) is not None
    save_report_and_print_summary(report, main_report, "Plugin Validation", _print_fn)
    assert main_report.is_file()
    assert (tmp_path / "out" / "20261208-plug-cache-audit.md").is_file()
    assert RULE not in main_report.read_text(encoding="utf-8")
