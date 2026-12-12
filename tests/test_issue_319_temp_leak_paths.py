"""Issue #319: temp folders and files must not outlive an exception or a SIGTERM on their path.

Each test counts the entries whose name starts with a cpv prefix in a private TMPDIR, before and after the call.
Red before the fix: the failing path leaves the entry behind. Controls: the success path keeps or removes it as designed.
"""

from __future__ import annotations

import errno
import os
import signal
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import cpv_marketplace_input as cmi  # noqa: E402
import cpv_staging as stg  # noqa: E402


def _entries(folder: Path, prefix: str) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith(prefix))


@pytest.fixture
def private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    folder = tmp_path / "private-tmp"
    folder.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(folder))
    return folder


def _plugin_dir(root: Path) -> Path:
    plugin = root / "plugin"
    plugin.mkdir()
    (plugin / "a.txt").write_text("x", encoding="utf-8")
    return plugin


def test_stage_target_failure_removes_stage_root(
    private: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _plugin_dir(tmp_path)

    def _exdev(src: object, dst: object) -> None:
        raise OSError(errno.EXDEV, "cross-device link")

    def _boom(path: object) -> int:
        raise RuntimeError("simulated size measurement failure")

    monkeypatch.setattr(stg, "hardlink_tree", _exdev)
    monkeypatch.setattr(stg, "_measure_tree_bytes", _boom)
    with pytest.raises(RuntimeError, match="simulated"):
        stg.stage_target(target)
    assert _entries(private, "cpv-stage-") == []


def test_stage_target_success_keeps_stage_root_until_cleanup(private: Path, tmp_path: Path) -> None:
    """Control: on success the caller owns the stage root and cleanup_staging removes it."""
    result = stg.stage_target(_plugin_dir(tmp_path))
    assert len(_entries(private, "cpv-stage-")) == 1
    stg.cleanup_staging(result.stage_root)
    assert _entries(private, "cpv-stage-") == []


def test_stage_marketplace_failure_removes_stage_root(
    private: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = _plugin_dir(tmp_path)

    def _exdev(src: object, dst: object) -> None:
        raise OSError(errno.EXDEV, "cross-device link")

    def _boom(path: object) -> int:
        raise RuntimeError("simulated size measurement failure")

    monkeypatch.setattr(stg, "hardlink_tree", _exdev)
    monkeypatch.setattr(stg, "_measure_tree_bytes", _boom)
    with pytest.raises(RuntimeError, match="simulated"):
        stg.stage_marketplace([plugin])
    assert _entries(private, "cpv-stage-") == []


def test_ingest_archive_interrupt_removes_tmpdir(
    private: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    archive = tmp_path / "plug.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("a.txt", "x")

    def _interrupt(archive_path: object, dest: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("cpv_management_common.extract_archive", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        stg.ingest_archive(archive)
    assert _entries(private, "cpv-ingest-ar-") == []


def test_ingest_github_url_interrupt_removes_tmpdir(private: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(stg.shutil, "which", lambda name: "/usr/bin/gh")

    def _interrupt(*args: object, **kwargs: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(stg.subprocess, "run", _interrupt)
    with pytest.raises(KeyboardInterrupt):
        stg.ingest_github_url("https://github.com/owner/repo")
    assert _entries(private, "cpv-ingest-gh-") == []


def test_resolve_single_url_clone_crash_removes_clone_dir(private: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _crash(owner: str, repo: str, dest: Path, branch: str | None = None) -> Path:
        raise RuntimeError("simulated clone crash")

    monkeypatch.setattr(cmi, "_shallow_clone", _crash)
    with pytest.raises(RuntimeError, match="simulated"):
        cmi._resolve_single_url("https://github.com/owner/repo")
    assert _entries(private, "cpv-batch-input-") == []


def test_sigterm_during_remote_validation_removes_mypy_config(private: Path) -> None:
    """SIGTERM skips atexit, so the launcher must unlink its mypy config from a signal handler."""
    code = (
        "import sys, time\n"
        f"sys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import remote_validation as rv\n"
        "print(rv._tmpfile.name, flush=True)\n"
        "time.sleep(120)\n"
    )
    env = dict(os.environ, TMPDIR=str(private))
    proc = subprocess.Popen([sys.executable, "-B", "-c", code], env=env, stdout=subprocess.PIPE, text=True)
    try:
        cfg = Path(proc.stdout.readline().strip())
        assert cfg.name.startswith("cpv_mypy_") and cfg.is_file()
        proc.send_signal(signal.SIGTERM)
        proc.wait(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    assert _entries(private, "cpv_mypy_") == []


def test_normal_exit_removes_mypy_config(private: Path) -> None:
    """Control: a normal exit still removes the mypy config through atexit."""
    code = (
        f"import sys\nsys.path.insert(0, {str(SCRIPTS)!r})\n"
        "import remote_validation as rv\nprint(rv._tmpfile.name, flush=True)\n"
    )
    env = dict(os.environ, TMPDIR=str(private))
    done = subprocess.run(
        [sys.executable, "-B", "-c", code], env=env, capture_output=True, text=True, timeout=120, check=True
    )
    assert Path(done.stdout.strip()).name.startswith("cpv_mypy_")
    assert _entries(private, "cpv_mypy_") == []
