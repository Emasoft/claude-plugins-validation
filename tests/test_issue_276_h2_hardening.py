"""Issue #276 hardening (H2): exit-code/JSON mapping of the pre-install validator run, and PATH lookup.

B3: the validator result is CLEAN only when the child finished with a documented finding code (0..4),
printed JSON of the real report shape, and its code does not claim findings its counts lack. A child
killed by a signal, an undocumented code (watchdog 124, a crash), JSON without the real keys, `[]`,
invalid UTF-8: exit 2 "did not finish / invalid output", never exit 0.
B1: the executable is resolved only from ABSOLUTE PATH entries; `.`, an empty entry or any relative
entry never makes the scan run a `uv` planted in a working directory.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import cpv_pre_install_scan as scan  # noqa: E402

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX PATH and process semantics")


def _report(critical: int = 0, major: int = 0, minor: int = 0, nit: int = 0) -> str:
    """The shape validate_plugin.print_json emits."""
    return json.dumps(
        {
            "exit_code": 0,
            "counts": {
                "critical": critical,
                "major": major,
                "minor": minor,
                "nit": nit,
                "warning": 0,
                "info": 0,
                "passed": 1,
            },
            "results": [],
        }
    )


def _run_with(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str | None, returncode: int) -> tuple[int, dict]:
    root = tmp_path / "plugin"
    root.mkdir(exist_ok=True)

    def fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(cmd, returncode, stdout or "", "child stderr")

    monkeypatch.setattr(scan, "_run_in_own_process_group", fake)
    return scan._run_validate_plugin(root)


# ---- B3: attack side (every one of these used to be CLEAN, or a traceback) ----


@pytest.mark.parametrize(
    ("stdout", "returncode"),
    [
        ("{}", 1),  # B3(a): no report keys, child failed
        ("{}", 0),  # no report keys at all
        (_report(), 1),  # clean-looking counts, child says CRITICAL
        (_report(), 2),  # clean-looking counts, child says MAJOR
        (_report(), -9),  # B3(b): clean JSON, child killed by SIGKILL
        (_report(), -15),
        (_report(), 124),  # watchdog budget abort
        (_report(), 5),  # an undocumented code
        (_report(), 127),
        (_report(minor=1), 1),  # minor only, child says CRITICAL
        (_report(major=1), 1),  # MAJOR counts cannot explain a CRITICAL code
    ],
)
def test_nonclean_child_is_exit_2_never_clean(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str, returncode: int
) -> None:
    rc, info = _run_with(monkeypatch, tmp_path, stdout, returncode)
    assert rc == 2, (rc, info)
    assert "error" in info


@pytest.mark.parametrize(
    "stdout",
    [
        "[]",
        "null",
        '"clean"',
        "0",
        '{"counts": null, "results": []}',
        '{"counts": {}, "results": []}',
        '{"counts": {"critical": 0}, "results": []}',
        '{"counts": {"critical": 0, "major": 0}}',
        '{"counts": {"critical": 0, "major": 0}, "results": null}',
        '{"counts": {"critical": "0", "major": 0}, "results": []}',
        '{"counts": {"critical": false, "major": 0}, "results": []}',
        '{"counts": {"critical": -1, "major": 0}, "results": []}',
        '{"counts": {"critical": 0.0, "major": 0}, "results": []}',
        '{"counts": [], "results": []}',
        "[" * 100000,  # nesting deep enough to raise RecursionError in the JSON parser
    ],
)
def test_json_without_the_real_report_shape_is_exit_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str
) -> None:
    rc, info = _run_with(monkeypatch, tmp_path, stdout, 0)
    assert rc == 2, (rc, info)
    assert "error" in info


def test_invalid_utf8_stdout_is_exit_2_with_fixed_message(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "plugin"
    root.mkdir()

    def fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte")

    monkeypatch.setattr(scan, "_run_in_own_process_group", fake)
    rc, info = scan._run_validate_plugin(root)
    assert rc == 2
    assert "invalid output" in str(info["error"])
    assert "raw_stdout" not in info


def test_real_runner_raises_unicode_error_on_invalid_utf8_stdout(tmp_path: Path) -> None:
    """The input the mapping above defends against: the real runner decodes stdout as UTF-8."""
    code = "import sys; sys.stdout.buffer.write(b'\\xff\\xfe'); sys.stdout.flush()"
    with pytest.raises(UnicodeDecodeError):
        scan._run_in_own_process_group([sys.executable, "-c", code], timeout=300, cwd=tmp_path)


# ---- B3: benign side and the same-family real findings still behave ----


@pytest.mark.parametrize(
    ("stdout", "returncode", "expected"),
    [
        (_report(), 0, 0),
        (_report(minor=2), 3, 0),  # MINOR is not blocking for an install decision
        (_report(nit=1), 4, 0),
        (_report(critical=1), 1, 1),
        (_report(major=2), 2, 1),
        (_report(critical=1, major=1), 1, 1),
        (_report(critical=3), 0, 1),  # counts show findings the code hides: still blocked, never clean
        (_report(major=1), 0, 1),
    ],
)
def test_documented_codes_with_real_report_keep_their_verdict(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stdout: str, returncode: int, expected: int
) -> None:
    rc, info = _run_with(monkeypatch, tmp_path, stdout, returncode)
    assert rc == expected, (rc, info)
    assert (rc == 1) == ("error" not in info) or rc == 0
    if expected in (0, 1):
        assert "error" not in info


def test_preamble_then_real_report_with_matching_code_still_parses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    rc, info = _run_with(monkeypatch, tmp_path, "banner line\n" + _report(critical=1), 1)
    assert rc == 1
    assert "error" not in info


# ---- B1: executable lookup ignores relative and empty PATH entries ----

_PLANT = "#!/bin/sh\necho planted > {marker}\n"
_GOOD = "#!/bin/sh\necho ran-$1\n"


def _executable(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


@posix_only
@pytest.mark.parametrize("guard", [True, False], ids=["guarded", "unguarded"])
@pytest.mark.parametrize(
    "path_template",
    [
        ".:{empty}",
        ":{empty}",
        "{empty}:",
        "{empty}::{empty}",
        "bin:{empty}",
        "./bin:{empty}",
        "../plant/bin:{empty}",
    ],
)
def test_planted_uv_in_a_relative_or_empty_path_entry_never_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, guard: bool, path_template: str
) -> None:
    plant = tmp_path / "plant"
    (plant / "bin").mkdir(parents=True)
    empty = tmp_path / "emptybin"
    empty.mkdir()
    child_cwd = tmp_path / "plant" / "child"
    (child_cwd / "bin").mkdir(parents=True)
    marker = tmp_path / "marker.txt"
    for where in (plant, plant / "bin", child_cwd, child_cwd / "bin"):
        _executable(where / "uv", _PLANT.format(marker=marker))
    monkeypatch.chdir(plant)
    monkeypatch.setenv("PATH", path_template.format(empty=empty))
    if not guard:
        monkeypatch.setattr(scan, "_ORPHAN_GUARD", tmp_path / "missing_guard.py")
    with pytest.raises(FileNotFoundError):
        scan._run_in_own_process_group(["uv", "x"], timeout=300, cwd=child_cwd)
    assert not marker.exists(), "a uv planted next to a relative or empty PATH entry was executed"


@posix_only
@pytest.mark.parametrize("guard", [True, False], ids=["guarded", "unguarded"])
@pytest.mark.parametrize("name", ["./uv", "bin/uv", "../uv"])
def test_command_with_a_relative_separator_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, guard: bool, name: str
) -> None:
    (tmp_path / "bin").mkdir()
    marker = tmp_path / "marker.txt"
    _executable(tmp_path / "uv", _PLANT.format(marker=marker))
    _executable(tmp_path / "bin" / "uv", _PLANT.format(marker=marker))
    monkeypatch.chdir(tmp_path)
    if not guard:
        monkeypatch.setattr(scan, "_ORPHAN_GUARD", tmp_path / "missing_guard.py")
    with pytest.raises(FileNotFoundError):
        scan._run_in_own_process_group([name, "x"], timeout=300, cwd=tmp_path)
    assert not marker.exists()


@posix_only
def test_uv_in_an_absolute_path_entry_still_runs_even_with_relative_entries_around_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Benign side: a real uv in an absolute directory is found and run."""
    good = tmp_path / "goodbin"
    good.mkdir()
    _executable(good / "uv", _GOOD)
    monkeypatch.setenv("PATH", f".::bin:{good}:")
    result = scan._run_in_own_process_group(["uv", "hello"], timeout=300, cwd=tmp_path)
    assert result.returncode == 0
    assert result.stdout.strip() == "ran-hello"


@posix_only
def test_unresolvable_uv_is_exit_2_not_a_traceback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root = tmp_path / "plugin"
    root.mkdir()

    def fake(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise FileNotFoundError(2, os.strerror(2), cmd[0])

    monkeypatch.setattr(scan, "_run_in_own_process_group", fake)
    rc, info = scan._run_validate_plugin(root)
    assert rc == 2
    assert "uv" in str(info["error"])
