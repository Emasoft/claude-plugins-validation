"""TRDD-SOVAC6JF — fork-parity must not leak CPV's issue #256 pycache sentinel into the probed suite."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from cpv_fork_parity import _probe_env, run_under_linux_fork_default  # noqa: E402


def test_file_valued_pycache_prefix_is_removed(tmp_path: Path) -> None:
    """A PYTHONPYCACHEPREFIX naming a regular file (the #256 sentinel) is dropped."""
    sentinel = tmp_path / "sentinel.py"
    sentinel.write_text("x = 1\n", encoding="utf-8")
    env = _probe_env({"PYTHONPYCACHEPREFIX": str(sentinel)}, tmp_path)
    assert "PYTHONPYCACHEPREFIX" not in env


def test_directory_valued_pycache_prefix_is_kept(tmp_path: Path) -> None:
    """A PYTHONPYCACHEPREFIX naming a directory is the user's own setting and stays."""
    cache_dir = tmp_path / "cache"
    cache_dir.mkdir()
    env = _probe_env({"PYTHONPYCACHEPREFIX": str(cache_dir)}, tmp_path)
    assert env["PYTHONPYCACHEPREFIX"] == str(cache_dir)


def test_unset_pycache_prefix_stays_unset(tmp_path: Path) -> None:
    """With no PYTHONPYCACHEPREFIX the child env has none either."""
    assert "PYTHONPYCACHEPREFIX" not in _probe_env({}, tmp_path)


def test_pythonpath_is_prefixed_with_site_dir(tmp_path: Path) -> None:
    """PYTHONPATH starts with site_dir, keeps any existing value after os.pathsep, else equals site_dir."""
    with_existing = _probe_env({"PYTHONPATH": "/existing"}, tmp_path)
    assert with_existing["PYTHONPATH"] == f"{tmp_path}{os.pathsep}/existing"
    assert _probe_env({}, tmp_path)["PYTHONPATH"] == str(tmp_path)


def test_base_env_is_not_mutated(tmp_path: Path) -> None:
    """The caller's mapping is left untouched."""
    sentinel = tmp_path / "sentinel.py"
    sentinel.write_text("x = 1\n", encoding="utf-8")
    base = {"PYTHONPYCACHEPREFIX": str(sentinel), "PYTHONPATH": "/existing"}
    snapshot = dict(base)
    _probe_env(base, tmp_path)
    assert base == snapshot


def test_py_compile_works_in_probe_child_despite_file_valued_prefix(tmp_path: Path) -> None:
    """End to end: a child that py_compiles a file succeeds although the parent env carries the #256 sentinel."""
    sentinel = tmp_path / "sentinel.py"
    sentinel.write_text("x = 1\n", encoding="utf-8")
    code = (
        "import py_compile,sys,tempfile,os; "
        "p=os.path.join(tempfile.mkdtemp(),'m.py'); "
        "open(p,'w').write('x=1\\n'); "
        "py_compile.compile(p, doraise=True); print('COMPILED')"
    )
    result = run_under_linux_fork_default(
        [sys.executable, "-c", code],
        tmp_path,
        timeout=60,
        env={**os.environ, "PYTHONPYCACHEPREFIX": str(sentinel.resolve())},
    )
    if result.status != "ran":
        pytest.skip(result.detail)
    assert result.returncode == 0, result.output
    assert "COMPILED" in result.output
