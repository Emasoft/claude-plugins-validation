"""Issue #315 (main report half): a failed write of the detailed report must fail closed.

`save_report_and_print_summary` wrote the report through a sibling `.tmp` and
`os.replace` with no error handling: a PermissionError aborted the run with a
traceback, left the `.tmp` behind, and gave no classification. The fix catches
OSError, removes the `.tmp`, prints `[RC-REPORT-OUTPUT-001]` with the errno name
only (never the path), exits non-zero, and never prints the success receipt
(the compact summary that names the report file).

Two-sided: a writable destination still writes the report and prints the
summary (control); an unwritable one fails closed.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_validation_common as common  # noqa: E402
from cpv_validation_common import (  # noqa: E402
    ValidationReport,
    save_report_and_print_summary,
)


def _print_fn(report: ValidationReport) -> None:
    print("FULL REPORT BODY")


def _report() -> ValidationReport:
    report = ValidationReport()
    report.passed("everything fine")
    return report


def test_writable_destination_writes_report_and_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Control: the normal path is unchanged."""
    report_path = tmp_path / "out" / "report.md"
    save_report_and_print_summary(_report(), report_path, "Title", _print_fn)
    assert report_path.read_text() == "FULL REPORT BODY\n"
    assert not report_path.with_suffix(".md.tmp").exists()
    out = capsys.readouterr()
    assert "RC-REPORT-OUTPUT-001" not in out.out + out.err
    assert str(report_path) in out.out  # the receipt names the written report


@pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX non-root permission semantics"
)
def test_unwritable_directory_fails_closed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """PermissionError on the tmp sibling: classified, non-zero, no receipt, no path."""
    locked = tmp_path / "locked"
    locked.mkdir()
    report_path = locked / "report.md"
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        with pytest.raises(SystemExit) as exc:
            save_report_and_print_summary(_report(), report_path, "Title", _print_fn)
    finally:
        locked.chmod(stat.S_IRWXU)
    assert exc.value.code not in (0, None)
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "[RC-REPORT-OUTPUT-001]" in out.err
    assert "EACCES" in out.err
    assert str(locked) not in combined  # no path in the message
    assert "report.md" not in out.out  # no success receipt
    assert not report_path.exists()
    assert not report_path.with_suffix(".md.tmp").exists()


def test_replace_failure_removes_tmp_and_fails_closed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """OSError on the atomic rename: the written .tmp is removed, run fails closed."""
    report_path = tmp_path / "report.md"

    def _boom(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(common.os, "replace", _boom)
    with pytest.raises(SystemExit) as exc:
        save_report_and_print_summary(_report(), report_path, "Title", _print_fn)
    assert exc.value.code not in (0, None)
    out = capsys.readouterr()
    assert "[RC-REPORT-OUTPUT-001]" in out.err
    assert "ENOSPC" in out.err
    assert str(tmp_path) not in out.out + out.err
    assert "report.md" not in out.out
    assert not report_path.with_suffix(".md.tmp").exists()
    assert not report_path.exists()


def test_path_bearing_title_is_not_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Callers put the validated file in the title ("Hook Validation: <path>"); it must not leak."""
    report_path = tmp_path / "report.md"
    secret_dir = tmp_path / "home-like" / "someuser"

    def _boom(src: object, dst: object) -> None:
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(common.os, "replace", _boom)
    with pytest.raises(SystemExit):
        save_report_and_print_summary(_report(), report_path, f"Hook Validation: {secret_dir}/hooks.json", _print_fn)
    out = capsys.readouterr()
    assert "[RC-REPORT-OUTPUT-001]" in out.err
    assert "EACCES" in out.err
    assert str(secret_dir) not in out.out + out.err
    assert "someuser" not in out.out + out.err
