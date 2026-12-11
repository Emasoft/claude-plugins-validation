"""Issue #315 hardening (H2): the main report is written through an unpredictable exclusive temp file.

The old `<report>.tmp` name was predictable and opened with write_text, which follows a symlink planted
at that name (the victim file was overwritten with the report). The report is now written to a
tempfile.mkstemp file (new, mode 0600) in the same directory and moved over the target with os.replace,
which replaces a symlink at the target path instead of following it.

A denied destination: the main report is not written, the run exits non-zero, and the
[RC-REPORT-OUTPUT-001] findings already recorded on the report (for example the denied cache-audit
sibling) are printed with the main denial, so the sibling denial is visible too.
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

posix_only = pytest.mark.skipif(os.name == "nt", reason="symlink and mode semantics are POSIX")
not_root = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX non-root permission semantics"
)
RULE = "[RC-REPORT-OUTPUT-001]"


def _print_fn(report: ValidationReport) -> None:
    print("FULL REPORT BODY")


def _report() -> ValidationReport:
    report = ValidationReport()
    report.passed("everything fine")
    return report


@posix_only
@pytest.mark.parametrize("old_tmp_name", ["report.md.tmp", "report.tmp"])
def test_symlink_planted_at_the_old_predictable_tmp_name_is_not_followed(tmp_path: Path, old_tmp_name: str) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("VICTIM", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / old_tmp_name).symlink_to(victim)
    save_report_and_print_summary(_report(), out / "report.md", "Title", _print_fn)
    assert victim.read_text(encoding="utf-8") == "VICTIM"
    assert (out / "report.md").read_text() == "FULL REPORT BODY\n"


@posix_only
def test_symlink_planted_at_the_target_is_replaced_not_followed(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("VICTIM", encoding="utf-8")
    out = tmp_path / "out"
    out.mkdir()
    (out / "report.md").symlink_to(victim)
    save_report_and_print_summary(_report(), out / "report.md", "Title", _print_fn)
    assert victim.read_text(encoding="utf-8") == "VICTIM"
    assert not (out / "report.md").is_symlink()
    assert (out / "report.md").read_text() == "FULL REPORT BODY\n"


@posix_only
def test_dangling_symlink_at_the_old_tmp_name_does_not_create_its_target(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    created_by_attack = tmp_path / "created-by-attack.txt"
    (out / "report.md.tmp").symlink_to(created_by_attack)
    save_report_and_print_summary(_report(), out / "report.md", "Title", _print_fn)
    assert not created_by_attack.exists()


@posix_only
def test_report_is_private_and_nothing_else_is_left_in_the_directory(tmp_path: Path) -> None:
    out = tmp_path / "out"
    save_report_and_print_summary(_report(), out / "report.md", "Title", _print_fn)
    assert stat.S_IMODE((out / "report.md").stat().st_mode) == 0o600
    assert sorted(p.name for p in out.iterdir()) == ["report.md"]


def test_temp_name_is_unpredictable_and_distinct_per_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sources: list[str] = []
    real_replace = os.replace

    def spy(src: object, dst: object) -> None:
        sources.append(os.fspath(src))  # type: ignore[arg-type]
        real_replace(src, dst)  # type: ignore[arg-type]

    monkeypatch.setattr(common.os, "replace", spy)
    report_path = tmp_path / "report.md"
    save_report_and_print_summary(_report(), report_path, "Title", _print_fn)
    save_report_and_print_summary(_report(), report_path, "Title", _print_fn)
    assert len(sources) == 2
    assert sources[0] != sources[1]
    assert all(s != str(report_path) + ".tmp" and s != str(report_path.with_suffix(".tmp")) for s in sources)


def test_failed_replace_leaves_no_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(src: object, dst: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(common.os, "replace", boom)
    with pytest.raises(SystemExit):
        save_report_and_print_summary(_report(), tmp_path / "report.md", "Title", _print_fn)
    assert list(tmp_path.iterdir()) == []


def test_failed_write_leaves_no_temp_file(tmp_path: Path) -> None:
    def bad_print_fn(report: ValidationReport) -> None:
        print("caf\udcff")  # a lone surrogate cannot be encoded: the write raises ValueError

    out = tmp_path / "out"
    with pytest.raises(ValueError):
        save_report_and_print_summary(_report(), out / "report.md", "Title", bad_print_fn)
    assert list(out.iterdir()) == []


@not_root
def test_denied_directory_prints_the_recorded_sibling_denial_and_exits_nonzero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    locked = tmp_path / "locked"
    locked.mkdir()
    report = _report()
    report.major(f"{RULE} cache-audit report could not be written: EACCES")
    report.major(f"unrelated finding that names {tmp_path}/secret/path")
    locked.chmod(stat.S_IRUSR | stat.S_IXUSR)
    try:
        with pytest.raises(SystemExit) as exc:
            save_report_and_print_summary(report, locked / "report.md", "Title", _print_fn)
    finally:
        locked.chmod(stat.S_IRWXU)
    assert exc.value.code not in (0, None)
    err = capsys.readouterr().err
    assert f"{RULE} cache-audit report could not be written: EACCES" in err
    assert f"{RULE} detailed report could not be written: EACCES" in err
    assert "unrelated finding" not in err
    assert str(tmp_path) not in err
    assert list(locked.iterdir()) == []


def test_writable_destination_prints_no_denial(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Control: nothing is printed to stderr when the report is written."""
    report = _report()
    save_report_and_print_summary(report, tmp_path / "report.md", "Title", _print_fn)
    assert RULE not in capsys.readouterr().err
