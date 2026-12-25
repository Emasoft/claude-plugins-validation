"""Issue #276 (one level up): the pre-install scan must not leave its validator tree running.

cpv_pre_install_scan._run_validate_plugin used `subprocess.run(timeout=600)`, which kills only
the direct child (`uv`); the validator python under it kept running reparented to PID 1. The
runner now starts the child in its own session and kills the whole group on timeout.

Real processes, no mocks, for the group kill: a grandchild (marked in its argv with
GRANDCHILD_MARKER so a ps snapshot can find it) stands in for the validator python under uv.
Every test kills and reaps what it started in try/finally.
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

import cpv_pre_install_scan as scan  # noqa: E402

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="process-group kill is POSIX-specific here")

GRANDCHILD_MARKER = "cpv276-preinstall-grandchild"


def _grandchild_command(pid_file: Path) -> list[str]:
    """A child that starts a marked grandchild (which writes its pid to ``pid_file``), then sleeps."""
    grandchild_code = f'import os, time; open({str(pid_file)!r}, "w").write(str(os.getpid())); time.sleep(60)'
    child_code = (
        "import subprocess, sys, time; "
        f'subprocess.Popen([sys.executable, "-c", {grandchild_code!r}, {GRANDCHILD_MARKER!r}]); '
        "time.sleep(60)"
    )
    return [sys.executable, "-c", child_code]


def _wait_for_pid(pid_file: Path, seconds: float = 10.0) -> int:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if pid_file.is_file():
            text = pid_file.read_text(encoding="utf-8").strip()
            if text.isdigit():
                return int(text)
        time.sleep(0.05)
    raise AssertionError("the grandchild never wrote its pid")


def _alive(pid: int) -> bool:
    """True while ``pid`` is a live (non-zombie) process."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    stat = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False)
    return bool(stat.stdout.strip()) and not stat.stdout.strip().startswith("Z")


def _gone_within(pid: int, seconds: float = 5.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if not _alive(pid):
            return True
        time.sleep(0.05)
    return False


def _force_kill(pid: int | None) -> None:
    """Test hygiene: never leave the sleeping grandchild behind, whatever the outcome."""
    if pid is None:
        return
    try:
        os.kill(pid, signal.SIGKILL)
    except OSError:
        pass
    _gone_within(pid)


@posix_only
def test_timeout_kills_the_grandchild_too(tmp_path: Path) -> None:
    """Fixed runner: on timeout the WHOLE group dies, the grandchild included."""
    pid_file = tmp_path / "grandchild.pid"
    grandchild: int | None = None
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            scan._run_in_own_process_group(_grandchild_command(pid_file), timeout=3, cwd=tmp_path)
        grandchild = _wait_for_pid(pid_file)
        assert _gone_within(grandchild), "the grandchild outlived the timeout of its runner"
    finally:
        if grandchild is None and pid_file.is_file():
            text = pid_file.read_text(encoding="utf-8").strip()
            grandchild = int(text) if text.isdigit() else None
        _force_kill(grandchild)


@posix_only
def test_plain_subprocess_run_timeout_leaves_the_grandchild(tmp_path: Path) -> None:
    """Control (the old call shape): subprocess.run(timeout=) kills only the direct child.

    Proves the stand-in tree reproduces the defect, so the test above can fail for a real reason.
    """
    pid_file = tmp_path / "grandchild.pid"
    grandchild: int | None = None
    try:
        with pytest.raises(subprocess.TimeoutExpired):
            subprocess.run(_grandchild_command(pid_file), capture_output=True, text=True, timeout=3, check=False)
        grandchild = _wait_for_pid(pid_file)
        assert _alive(grandchild), "control failed: the old call shape did not leave the grandchild running"
    finally:
        if grandchild is None and pid_file.is_file():
            text = pid_file.read_text(encoding="utf-8").strip()
            grandchild = int(text) if text.isdigit() else None
        _force_kill(grandchild)
        if grandchild is not None:
            assert _gone_within(grandchild), "test hygiene: the control grandchild could not be killed"


def test_runner_returns_output_exit_code_and_honours_cwd(tmp_path: Path) -> None:
    """A command that finishes in time behaves like subprocess.run(capture_output=True, text=True)."""
    code = 'import os, sys; print(os.getcwd()); print("err", file=sys.stderr); sys.exit(3)'
    result = scan._run_in_own_process_group([sys.executable, "-c", code], timeout=300, cwd=tmp_path)
    assert result.returncode == 3
    assert os.path.samefile(result.stdout.strip(), tmp_path)
    assert result.stderr.strip() == "err"


def _run_validate_plugin_with(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fake) -> tuple[int, dict]:
    root = tmp_path / "plugin"
    root.mkdir()
    monkeypatch.setattr(scan, "_run_in_own_process_group", fake)
    return scan._run_validate_plugin(root)


def test_validator_timeout_is_exit_2_never_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A validator that times out yields the internal-error exit 2 with a timeout message, never 0."""

    def times_out(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    rc, info = _run_validate_plugin_with(monkeypatch, tmp_path, times_out)
    assert rc == 2
    assert "did not finish" in str(info.get("error"))


def test_validator_that_finishes_clean_is_exit_0(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Other side: a finished clean validator still yields exit 0 through the new runner."""
    body = '{"counts": {"critical": 0, "major": 0}, "results": []}'

    def finishes(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, body, "")

    rc, info = _run_validate_plugin_with(monkeypatch, tmp_path, finishes)
    assert rc == 0
    assert "error" not in info


# Parent death (SIGKILL): the new session detaches the validator from the caller's group, so the
# runner starts it under cpv_orphan_guard.py. A driver stands in for the pre-install scan and is
# killed with SIGKILL; a ps snapshot written to a FILE (never pgrep) must show no token left.
_STANDIN = """
import os, subprocess, sys, time
token, marker = sys.argv[1], sys.argv[2]
grandchild = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", token])
with open(marker + ".tmp", "w") as fh:
    fh.write(f"{os.getpid()} {grandchild.pid} {os.getpgrp()}")
os.replace(marker + ".tmp", marker)
time.sleep(120)
"""

_DRIVER_FIXED = """
import sys
from pathlib import Path
sys.path.insert(0, {scripts!r})
import cpv_pre_install_scan as scan
scan._run_in_own_process_group([sys.executable, "-c", {standin!r}, {token!r}, {marker!r}], timeout=600, cwd=Path({cwd!r}))
"""

# The call shape before the fix, for the control.
_DRIVER_OLD = """
import subprocess, sys
subprocess.run([sys.executable, "-c", {standin!r}, {token!r}, {marker!r}], capture_output=True, text=True, timeout=600, check=False)
"""


def _token_rows(snapshot: Path, token: str) -> list[str]:
    """Write a ps snapshot to ``snapshot``, then return its live (non-zombie) rows naming ``token``."""
    with snapshot.open("w", encoding="utf-8") as fh:
        subprocess.run(["ps", "-axww", "-o", "pid=,stat=,command="], stdout=fh, check=True, timeout=300)
    rows = []
    for line in snapshot.read_text(encoding="utf-8", errors="replace").splitlines():
        parts = line.split(None, 2)
        if len(parts) == 3 and token in parts[2] and not parts[1].startswith("Z"):
            rows.append(line.strip())
    return rows


def _read_pids(marker: Path, seconds: float = 10.0) -> tuple[int, int, int]:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if marker.is_file():
            fields = marker.read_text(encoding="utf-8").split()
            if len(fields) == 3 and all(f.isdigit() for f in fields):
                return int(fields[0]), int(fields[1]), int(fields[2])
        time.sleep(0.05)
    raise AssertionError("the stand-in validator never wrote its pids")


def _sigkill_driver_and_list_survivors(tmp_path: Path, driver_src: str) -> list[str]:
    """Start ``driver_src``, SIGKILL it once the stand-in runs, return the token rows still alive after 8 s."""
    token = f"cpv-276-preinstall-sigkill-{uuid.uuid4().hex}"
    marker = tmp_path / "standin.pids"
    snapshot = tmp_path / "ps-snapshot.txt"
    code = driver_src.format(
        scripts=str(REPO_ROOT / "scripts"), standin=_STANDIN, token=token, marker=str(marker), cwd=str(tmp_path)
    )
    driver = subprocess.Popen([sys.executable, "-c", code], cwd=tmp_path)
    standin_pid = grandchild_pid = 0
    try:
        standin_pid, grandchild_pid, _pgid = _read_pids(marker)
        before = _token_rows(snapshot, token)
        assert len(before) >= 2, f"snapshot did not see the running stand-ins: {before}"
        os.kill(driver.pid, signal.SIGKILL)
        driver.wait(timeout=120)
        survivors = before
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            survivors = _token_rows(snapshot, token)
            if not survivors:
                break
            time.sleep(0.1)
        return survivors
    finally:
        if driver.poll() is None:
            driver.kill()
            driver.wait()
        # Test hygiene: kill only the two pids this test started, and wait until they are gone.
        for pid in (grandchild_pid, standin_pid):
            if pid:
                _force_kill(pid)
        assert not _token_rows(snapshot, token), "test hygiene: a stand-in process is still running"


@posix_only
def test_sigkill_of_the_scan_kills_the_validator_tree(tmp_path: Path) -> None:
    survivors = _sigkill_driver_and_list_survivors(tmp_path, _DRIVER_FIXED)
    assert not survivors, f"validator processes survived kill -9 of the pre-install scan: {survivors}"


@posix_only
def test_control_old_call_shape_leaves_the_validator_tree_on_sigkill(tmp_path: Path) -> None:
    """Control: with the old subprocess.run call the stand-ins survive a SIGKILLed caller."""
    survivors = _sigkill_driver_and_list_survivors(tmp_path, _DRIVER_OLD)
    assert len(survivors) >= 2, "control failed: the old call shape did not leave the stand-ins running"


@posix_only
def test_missing_guard_never_starts_the_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Broken install: no guard file. Fail closed: the command is not started."""
    monkeypatch.setattr(scan, "_ORPHAN_GUARD", tmp_path / "missing_guard.py")
    marker = tmp_path / "started.txt"
    child = f'open({str(marker)!r}, "w").write("x")'
    with pytest.raises(scan._OrphanGuardMissing):
        scan._run_in_own_process_group([sys.executable, "-c", child], timeout=300, cwd=tmp_path)
    assert not marker.exists(), "the command ran without the orphan guard"


@posix_only
def test_missing_guard_is_exit_2_with_its_own_message(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The scan reports that it did not run, and names the guard, not a missing uv."""
    monkeypatch.setattr(scan, "_ORPHAN_GUARD", tmp_path / "missing_guard.py")
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    marker = tmp_path / "started.txt"
    (fake_bin / "uv").write_text(f"#!/bin/sh\necho x > {marker}\n", encoding="utf-8")
    (fake_bin / "uv").chmod(0o755)
    monkeypatch.setenv("PATH", str(fake_bin))
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    rc, info = scan._run_validate_plugin(plugin)
    assert rc == 2
    assert "orphan guard" in info["error"]
    assert not marker.exists()


@posix_only
def test_missing_binary_raises_file_not_found(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        scan._run_in_own_process_group(["cpv-276-no-such-binary"], timeout=300, cwd=tmp_path)
