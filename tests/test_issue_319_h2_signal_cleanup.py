"""Issue #319 hardening (H2): the mypy config of remote_validation is removed on every abort path.

C1: the watchdog budget abort ends the process with os._exit(124), which skips atexit, so the config
    was left in the temp folder. The launcher registers the path with the watchdog from main(), and the
    watchdog unlinks it right before os._exit.
C4: an OSError from the unlink inside the SIGTERM handler must not swallow SIGTERM: the default
    disposition is restored and SIGTERM is re-sent whatever the unlink did.
Real child processes with a private TMPDIR; every child is killed and reaped in a finally.
"""

from __future__ import annotations

import os
import signal
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"

posix_only = pytest.mark.skipif(os.name == "nt", reason="POSIX signals and permissions")
not_root = pytest.mark.skipif(
    os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="POSIX non-root permission semantics"
)


def _entries(folder: Path, prefix: str) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(prefix))


def _env(folder: Path) -> dict[str, str]:
    return dict(os.environ, TMPDIR=str(folder))


@pytest.fixture
def private(tmp_path: Path) -> Path:
    folder = tmp_path / "private-tmp"
    folder.mkdir()
    return folder


# main() with the validator it dispatches to replaced by a hang, and a 1 s budget, through the real arm().
_HANG_CHILD = (
    "import sys, time, types\n"
    f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
    "import remote_validation as rv\n"
    "import cpv_watchdog\n"
    "cpv_watchdog.resolve_budget_s = lambda: 1.0\n"
    'fake = types.ModuleType("validate_plugin")\n'
    "fake.main = lambda: time.sleep(120)\n"
    'sys.modules["validate_plugin"] = fake\n'
    'sys.argv = ["remote_validation.py", "plugin", "/nonexistent-cpv-h2"]\n'
    "print(rv._tmpfile.name, flush=True)\n"
    "sys.exit(rv.main())\n"
)


@posix_only
def test_watchdog_budget_abort_removes_the_mypy_config(private: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _HANG_CHILD], env=_env(private), stdout=subprocess.PIPE, text=True
    )
    try:
        cfg = Path(proc.stdout.readline().strip())
        assert cfg.name.startswith("cpv_mypy_")
        code = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert code == 124, "the watchdog must end the hung run with its own exit code"
    assert _entries(private, "cpv_mypy_") == []


@posix_only
def test_watchdog_unlink_failure_still_exits_124(private: Path) -> None:
    """The cleanup is best effort: a registered path that cannot be removed never stops the abort."""
    child = _HANG_CHILD.replace(
        "print(rv._tmpfile.name, flush=True)\n",
        'import cpv_watchdog as w\nw.register_cleanup_path("/nonexistent-dir-cpv-h2/never-there")\n'
        "print(rv._tmpfile.name, flush=True)\n",
    )
    proc = subprocess.Popen([sys.executable, "-B", "-c", child], env=_env(private), stdout=subprocess.PIPE, text=True)
    try:
        proc.stdout.readline()
        code = proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert code == 124


# A host loop with a broad except: it swallows any exception the SIGTERM handler raises into it.
_SWALLOWING_CHILD = (
    "import sys, time\n"
    f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
    "import remote_validation as rv\n"
    "print(rv._tmpfile.name, flush=True)\n"
    "while True:\n"
    "    try:\n"
    "        time.sleep(0.2)\n"
    "    except Exception:\n"
    "        pass\n"
)


@not_root
@posix_only
def test_sigterm_still_ends_the_process_when_the_unlink_is_denied(private: Path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _SWALLOWING_CHILD], env=_env(private), stdout=subprocess.PIPE, text=True
    )
    cfg: Path | None = None
    try:
        cfg = Path(proc.stdout.readline().strip())
        assert cfg.is_file()
        private.chmod(stat.S_IRUSR | stat.S_IXUSR)  # the unlink in the handler now raises PermissionError
        proc.send_signal(signal.SIGTERM)
        try:
            code = proc.wait(timeout=120)
        except subprocess.TimeoutExpired:
            code = None
    finally:
        private.chmod(stat.S_IRWXU)
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        if cfg is not None and cfg.exists():
            cfg.unlink()
    assert code == -signal.SIGTERM, "SIGTERM was swallowed by the unlink error in the handler"


@posix_only
def test_sigterm_with_a_writable_folder_still_removes_the_file_and_dies_by_sigterm(private: Path) -> None:
    """Control: the normal SIGTERM path is unchanged."""
    proc = subprocess.Popen(
        [sys.executable, "-B", "-c", _SWALLOWING_CHILD], env=_env(private), stdout=subprocess.PIPE, text=True
    )
    try:
        cfg = Path(proc.stdout.readline().strip())
        assert cfg.is_file()
        proc.send_signal(signal.SIGTERM)
        code = proc.wait(timeout=120)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert code == -signal.SIGTERM
    assert _entries(private, "cpv_mypy_") == []
