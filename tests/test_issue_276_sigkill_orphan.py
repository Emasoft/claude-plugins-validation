"""Issue #276 (SIGKILL part): a SIGKILLed CPV process must not leave its scanner child running.

No handler runs on SIGKILL, so the scanner is started through scripts/cpv_orphan_guard.py, which
holds the read end of a pipe whose write end only the CPV process holds. When CPV dies for any
reason the kernel closes the write end, the guard reads EOF and kills the scanner process group.

Real processes, no mocks. A python driver stands in for CPV and starts a stand-in scanner (which
itself starts a grandchild) through the module's own runner; every stand-in carries a unique token
in its argv. The test SIGKILLs the driver, writes a ps snapshot to a FILE and reads that file
(never pgrep or a live ps | grep, which match their own shell), and asserts no token survives.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import cpv_skill_scanner as css  # noqa: E402

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="pipe-EOF guard and SIGKILL are POSIX-only here")

# Stand-in scanner: starts a grandchild (same token in argv), records "pid grandchild_pid pgid"
# atomically in the marker file, then sleeps. argv: <token> <marker>.
_SCANNER = """
import os, subprocess, sys, time
token, marker = sys.argv[1], sys.argv[2]
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", token])
with open(marker + ".tmp", "w") as fh:
    fh.write(f"{os.getpid()} {grandchild.pid} {os.getpgrp()}")
os.replace(marker + ".tmp", marker)
time.sleep(120)
"""

# Stand-in CPV process: runs the stand-in scanner through the module runner, in the main thread.
_DRIVER = """
import sys
sys.path.insert(0, {scripts!r})
import cpv_skill_scanner as css
css._run_in_own_process_group([sys.executable, "-c", {scanner!r}, {token!r}, {marker!r}], 600)
"""


def _token_processes(snapshot: Path, token: str) -> list[str]:
    """Write a ps snapshot to ``snapshot``, then return the live (non-zombie) rows naming ``token``."""
    with snapshot.open("w", encoding="utf-8") as fh:
        subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], stdout=fh, check=True, timeout=300)
    rows = []
    for line in snapshot.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and token in parts[2] and not parts[1].startswith("Z"):
            rows.append(line.strip())
    return rows


def _read_marker(marker: Path, seconds: float = 10.0) -> tuple[int, int, int]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if marker.is_file():
            fields = marker.read_text(encoding="utf-8").split()
            if len(fields) == 3 and all(f.isdigit() for f in fields):
                return int(fields[0]), int(fields[1]), int(fields[2])
        time.sleep(0.05)
    raise AssertionError(f"stand-in scanner never wrote {marker}")


@posix_only
def test_sigkill_of_caller_kills_scanner_and_grandchild(tmp_path: Path) -> None:
    """kill -9 of the CPV stand-in leaves no scanner or scanner grandchild running."""
    token = f"cpv-276-sigkill-{uuid.uuid4().hex}"
    marker = tmp_path / "scanner.pids"
    snapshot = tmp_path / "ps-snapshot.txt"
    code = _DRIVER.format(scripts=str(REPO_ROOT / "scripts"), scanner=_SCANNER, token=token, marker=str(marker))
    driver = subprocess.Popen([sys.executable, "-c", code], cwd=REPO_ROOT)
    pgid = 0
    try:
        _scanner_pid, _grandchild_pid, pgid = _read_marker(marker)
        before = _token_processes(snapshot, token)
        assert len(before) >= 2, f"snapshot did not see the running stand-ins: {before}"
        os.kill(driver.pid, signal.SIGKILL)
        driver.wait(timeout=120)
        survivors = before
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            survivors = _token_processes(snapshot, token)
            if not survivors:
                break
            time.sleep(0.1)
        assert not survivors, f"scanner processes survived kill -9 of their caller: {survivors}"
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.wait()
        # Test hygiene: kill the group this test started only while its token is still running.
        if pgid and _token_processes(snapshot, token):
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass


def test_control_output_and_returncode_pass_through(tmp_path: Path) -> None:
    """Still-works control: stdout, stderr and a non-zero exit status reach the caller intact."""
    completed = css._run_in_own_process_group(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"],
        timeout=300,
    )
    assert completed.returncode == 3
    assert completed.stdout == "out\n"
    assert completed.stderr == "err\n"
    assert not css._live_scanners


@posix_only
def test_control_signal_death_keeps_negative_returncode() -> None:
    """Still-works control: a scanner killed by a signal still reports -signum, as Popen does."""
    completed = css._run_in_own_process_group(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGTERM)"], timeout=300
    )
    assert completed.returncode == -signal.SIGTERM


@posix_only
@posix_only
def test_control_sigkill_death_keeps_negative_returncode() -> None:
    """Still-works control: a scanner that dies by SIGKILL reports -9, not a guard error."""
    completed = css._run_in_own_process_group(
        [sys.executable, "-c", "import os, signal; os.kill(os.getpid(), signal.SIGKILL)"], timeout=300
    )
    assert completed.returncode == -signal.SIGKILL, completed.stderr


def test_control_missing_binary_still_raises_file_not_found() -> None:
    """Still-works control: a missing scanner binary still raises FileNotFoundError (run_cisco_scan exit_code -3)."""
    with pytest.raises(FileNotFoundError):
        css._run_in_own_process_group([f"cpv-no-such-scanner-{uuid.uuid4().hex}"], timeout=300)


_GUARD = REPO_ROOT / "scripts" / "cpv_orphan_guard.py"


def _run_guard(command: list[str]) -> subprocess.CompletedProcess[str]:
    """Run the guard directly on ``command`` with a pipe whose write end this test holds open."""
    read_fd, write_fd = os.pipe()
    try:
        return subprocess.run(
            [sys.executable, "-I", str(_GUARD), str(read_fd), "--", *command],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
            start_new_session=True,
            pass_fds=(read_fd,),
        )
    finally:
        os.close(read_fd)
        os.close(write_fd)


@posix_only
def test_guard_refuses_relative_command() -> None:
    """The guard runs only an absolute path: a bare name is refused with its own exit code, nothing started."""
    result = _run_guard(["python3", "-c", "print(1)"])
    assert result.returncode == 3, result.stderr
    assert "refused" in result.stderr
    assert result.stdout == ""


@posix_only
def test_guard_refuses_missing_file(tmp_path: Path) -> None:
    """An absolute path that does not exist is refused with the same exit code."""
    result = _run_guard([str(tmp_path / "no-such-scanner")])
    assert result.returncode == 3, result.stderr
    assert "refused" in result.stderr


@posix_only
def test_guard_runs_valid_absolute_executable() -> None:
    """Still-works control: an absolute path to an existing executable runs, output and status intact."""
    result = _run_guard([sys.executable, "-c", 'import sys; print("ok"); sys.exit(4)'])
    assert result.returncode == 4, result.stderr
    assert result.stdout == "ok\n"


@posix_only
def test_missing_guard_file_falls_back_with_one_stderr_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A missing guard file still runs the scan, and says so on stderr (fixed text, no path)."""
    monkeypatch.setattr(css, "_ORPHAN_GUARD", tmp_path / "absent-guard.py")
    completed = css._run_in_own_process_group([sys.executable, "-c", 'print("ran")'], timeout=300)
    assert completed.returncode == 0
    assert completed.stdout == "ran\n"
    err = capsys.readouterr().err
    assert css._UNGUARDED_NOTICE in err
    assert str(tmp_path) not in err
