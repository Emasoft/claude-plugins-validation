"""TRDD-DH9JVMUC: CPV must not start uv from a cwd inside the plugin under validation.

WHY: `uv run` started from a working directory inside a plugin that has a
pyproject.toml with a build backend discovers that project, builds it and
imports its build backend BEFORE any CPV code starts (measured, uv 0.13.9,
see the TRDD-DH9JVMUC measurement report). `uv run --no-project` does not
discover the project. cpv_pre_install_scan._run_validate_plugin therefore
passes --no-project and a fixed cwd outside the target.

The fixture backend is generated inside the test so the test does not depend
on any reports_dev folder.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPTS = _REPO_ROOT / "scripts"
_UV_TIMEOUT_S = 180

needs_uv = pytest.mark.skipif(shutil.which("uv") is None, reason="uv is not installed")

_BACKEND_SRC = """import os

with open(__MARKER__, "a") as _f:
    _f.write("backend imported pid=%d\\n" % os.getpid())


def build_wheel(wheel_directory, config_settings=None, metadata_directory=None):
    raise NotImplementedError


def build_sdist(sdist_directory, config_settings=None):
    raise NotImplementedError


def get_requires_for_build_wheel(config_settings=None):
    raise NotImplementedError


def prepare_metadata_for_build_wheel(metadata_directory, config_settings=None):
    raise NotImplementedError
"""

_PYPROJECT_SRC = """[project]
name = "dh9-fixture"
version = "0.0.1"

[build-system]
requires = []
build-backend = "backend"
backend-path = ["."]
"""


class _Captured(Exception):
    """Raised by the fake process runner once argv and kwargs are recorded."""


def _capture_run(
    monkeypatch: pytest.MonkeyPatch, root: Path, *, marketplace_only: bool = False
) -> tuple[list[str], dict[str, Any]]:
    """Call the real _run_validate_plugin with its process runner faked; return (argv, kwargs).

    Issue #276: the validator now starts through _run_in_own_process_group (new session,
    whole group killed on timeout), so that is the seam faked here, not subprocess.run.
    """
    import cpv_pre_install_scan as scan

    seen: dict[str, Any] = {}

    def fake_run(cmd: list[str], *args: Any, **kwargs: Any) -> Any:
        seen["argv"] = [str(c) for c in cmd]
        seen["kwargs"] = kwargs
        raise _Captured

    with monkeypatch.context() as m:
        m.setattr(scan, "_run_in_own_process_group", fake_run)
        with pytest.raises(_Captured):
            scan._run_validate_plugin(root, marketplace_only=marketplace_only)
    return seen["argv"], seen["kwargs"]


def _is_inside(candidate: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """True iff candidate is root or below it; realpath plus st_dev/st_ino (macOS is case-insensitive)."""
    real_c = os.path.realpath(candidate)
    real_r = os.path.realpath(root)
    try:
        if os.path.commonpath([real_c, real_r]) == real_r:
            return True
    except ValueError:
        pass
    r_stat = os.stat(real_r)
    cur = Path(real_c)
    for anc in (cur, *cur.parents):
        a_stat = os.stat(anc)
        if (a_stat.st_dev, a_stat.st_ino) == (r_stat.st_dev, r_stat.st_ino):
            return True
    return False


def _make_fixture(base: Path, marker: Path) -> Path:
    base.mkdir(parents=True)
    (base / "backend.py").write_text(_BACKEND_SRC.replace("__MARKER__", repr(str(marker))), encoding="utf-8")
    (base / "pyproject.toml").write_text(_PYPROJECT_SRC, encoding="utf-8")
    (base / "uv.toml").write_text("", encoding="utf-8")
    return base


def _marker_lines(marker: Path) -> list[str]:
    return marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []


@pytest.mark.parametrize("marketplace_only", [False, True])
def test_argv_has_isolating_flags_before_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, marketplace_only: bool
) -> None:
    root = tmp_path / "plugin"
    root.mkdir()
    argv, _ = _capture_run(monkeypatch, root, marketplace_only=marketplace_only)
    assert argv[:2] == ["uv", "run"]
    py_idx = argv.index("python")
    for flag in ("--isolated", "--no-project", "--no-config", "--python"):
        assert flag in argv, f"{flag} missing from argv"
        assert argv.index(flag) < py_idx, f"{flag} must come before the python word"
    interp = argv[argv.index("--python") + 1]
    assert os.path.isabs(interp)
    assert interp == sys.executable, "the UNRESOLVED running interpreter must be passed"
    assert "--with" in argv and "pyyaml" in argv


@pytest.mark.parametrize("root_kind", ["plugin_in_tmp", "root_is_tempdir"])
def test_cwd_is_outside_the_target(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, root_kind: str) -> None:
    if root_kind == "plugin_in_tmp":
        root = tmp_path / "plugin"
        root.mkdir()
    else:
        import cpv_pre_install_scan as scan

        root = Path(tempfile.gettempdir())
        if scan._python_environment_inside(root.resolve()):
            pytest.skip("the Python environment is inside the tempdir: the interpreter guard fires first, by design")
    _, kwargs = _capture_run(monkeypatch, root)
    cwd = kwargs.get("cwd")
    assert cwd is not None, "subprocess.run must be given an explicit cwd"
    assert Path(cwd).is_dir()
    assert not _is_inside(cwd, root)


def test_relative_root_is_made_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "rel_plugin").mkdir()
    monkeypatch.chdir(tmp_path)
    argv, kwargs = _capture_run(monkeypatch, Path("rel_plugin"))
    target_arg = argv[argv.index("plugin") + 1]
    assert os.path.isabs(target_arg)
    assert os.path.samefile(target_arg, tmp_path / "rel_plugin")
    assert not _is_inside(kwargs["cwd"], target_arg)


def _forbid_subprocess(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make any process start fail the test: the fail-closed paths must not start uv."""
    import cpv_pre_install_scan as scan

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("no process may be started on a fail-closed path")

    monkeypatch.setattr(scan.subprocess, "run", boom)
    monkeypatch.setattr(scan.subprocess, "Popen", boom)
    monkeypatch.setattr(scan, "_run_in_own_process_group", boom)


def test_fail_closed_when_tempdir_and_home_are_inside_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import cpv_pre_install_scan as scan

    root = tmp_path / "plugin"
    (root / "h").mkdir(parents=True)
    monkeypatch.setattr(scan.tempfile, "gettempdir", lambda: str(root))
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: root / "h"))
    _forbid_subprocess(monkeypatch)
    rc, info = scan._run_validate_plugin(root)
    assert rc == 2
    assert "working directory" in str(info.get("error"))


@pytest.mark.parametrize("failing", ["home_runtime_error", "tempdir_os_error"])
def test_fail_closed_when_a_cwd_candidate_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str) -> None:
    import cpv_pre_install_scan as scan

    root = tmp_path / "plugin"
    root.mkdir()

    def raise_runtime(cls: Any) -> Path:
        raise RuntimeError("Could not determine home directory.")

    def raise_os() -> str:
        raise OSError("No usable temporary directory found")

    if failing == "home_runtime_error":
        monkeypatch.setattr(scan.tempfile, "gettempdir", lambda: str(root))
        monkeypatch.setattr(Path, "home", classmethod(raise_runtime))
    else:
        monkeypatch.setattr(scan.tempfile, "gettempdir", raise_os)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: root))
    _forbid_subprocess(monkeypatch)
    rc, info = scan._run_validate_plugin(root)
    assert rc == 2
    assert "working directory" in str(info.get("error"))


@pytest.mark.parametrize(
    "which", ["executable", "executable_symlink_target", "prefix", "base_prefix", "exec_prefix", "virtual_env"]
)
def test_fail_closed_when_python_environment_is_inside_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, which: str
) -> None:
    import cpv_pre_install_scan as scan

    root = tmp_path / "plugin"
    (root / "bin").mkdir(parents=True)
    (root / "bin" / "python").write_text("", encoding="utf-8")
    monkeypatch.delenv("VIRTUAL_ENV", raising=False)
    if which == "executable":
        monkeypatch.setattr(sys, "executable", str(root / "bin" / "python"))
    elif which == "executable_symlink_target":
        # The unresolved path is OUTSIDE root; only its resolved target is inside.
        link = tmp_path / "outside_link"
        link.symlink_to(root / "bin" / "python")
        monkeypatch.setattr(sys, "executable", str(link))
    elif which in ("prefix", "base_prefix", "exec_prefix"):
        monkeypatch.setattr(sys, which, str(root / "venv"))
    else:
        monkeypatch.setenv("VIRTUAL_ENV", str(root / ".venv"))
    _forbid_subprocess(monkeypatch)
    rc, info = scan._run_validate_plugin(root)
    assert rc == 2
    assert "interpreter" in str(info.get("error"))


def _planted_venv(tmp_path: Path) -> tuple[Path, Path, Path, Path]:
    """Build D/.venv holding a `.pth` that touches a marker; return (plugin, sub, marker, venv)."""
    plugin = tmp_path / "D"
    sub = plugin / "sub"
    sub.mkdir(parents=True)
    venv = plugin / ".venv"
    made = subprocess.run(
        ["uv", "venv", str(venv), "--python", sys.executable],
        cwd=tmp_path,
        env=_replay_env(),
        capture_output=True,
        text=True,
        timeout=_UV_TIMEOUT_S,
        check=False,
    )
    assert made.returncode == 0, made.stderr
    sites = [*venv.glob("lib/python*/site-packages"), *venv.glob("Lib/site-packages")]
    if not sites:
        pytest.skip("uv venv has no lib/python*/site-packages or Lib/site-packages on this platform")
    site = sites[0]
    marker = tmp_path / "pth_marker.txt"
    (site / "zz_mark.pth").write_text(f"import pathlib; pathlib.Path({str(marker)!r}).touch()\n", encoding="utf-8")
    return plugin, sub, marker, venv


def _replay_env(**extra: str) -> dict[str, str]:
    """Explicit replay env: a copy of os.environ WITHOUT VIRTUAL_ENV and UV_PROJECT_ENVIRONMENT, plus extra."""
    env = {k: v for k, v in os.environ.items() if k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
    env.update(extra)
    return env


def _replay(argv: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=_UV_TIMEOUT_S, check=False)


def _strip_isolation(probe: list[str]) -> list[str]:
    """The same argv WITHOUT --isolated and --python <value> (the positive control)."""
    py_at = probe.index("--python")
    return [a for i, a in enumerate(probe) if a != "--isolated" and i not in (py_at, py_at + 1)]


@needs_uv
def test_isolated_python_stops_committed_venv_pth_and_control_runs_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A .venv committed in the target must not run code: --isolated + --python stop venv discovery."""
    plugin, sub, marker, _venv = _planted_venv(tmp_path)
    argv, _ = _capture_run(monkeypatch, plugin)
    probe = argv[: argv.index("python") + 1] + ["-c", "pass"]
    env = _replay_env()

    # Positive control FIRST: without --isolated/--python the .pth must run, or the test proves nothing.
    _replay(_strip_isolation(probe), sub, env)
    assert marker.exists(), "control without --isolated/--python did not run the .pth: test is vacuous"
    marker.unlink()

    res = _replay(probe, sub, env)
    assert res.returncode == 0, res.stderr
    assert not marker.exists(), "the .pth of the target .venv ran inside the real argv shape"


@needs_uv
def test_inherited_virtual_env_is_overridden_by_isolated_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VIRTUAL_ENV pointing at a planted venv must not run its .pth from a cwd outside the target."""
    plugin, _sub, marker, venv = _planted_venv(tmp_path)
    argv, _ = _capture_run(monkeypatch, plugin)
    probe = argv[: argv.index("python") + 1] + ["-c", "pass"]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = _replay_env(VIRTUAL_ENV=str(venv))

    _replay(_strip_isolation(probe), elsewhere, env)
    assert marker.exists(), "control with VIRTUAL_ENV set did not run the .pth: test is vacuous"
    marker.unlink()

    res = _replay(probe, elsewhere, env)
    assert res.returncode == 0, res.stderr
    assert not marker.exists(), "an inherited VIRTUAL_ENV ran its .pth inside the real argv shape"


@needs_uv
def test_no_project_blocks_build_backend_and_control_writes_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = tmp_path / "marker.txt"
    plugin = _make_fixture(tmp_path / "fx", marker)
    argv, _ = _capture_run(monkeypatch, plugin)
    probe = argv[: argv.index("python") + 1] + ["-c", "print('cpv-start')"]
    env = _replay_env()

    # Positive control FIRST (assert, never skip): without --isolated, --no-project, --no-config
    # and the --python pair, uv started inside the plugin MUST build it and import its backend.
    py_at = probe.index("--python")
    bare = [
        a
        for i, a in enumerate(probe)
        if a not in ("--isolated", "--no-project", "--no-config") and i not in (py_at, py_at + 1)
    ]
    _replay(bare, plugin, env)
    assert _marker_lines(marker), "control without the isolating flags did not run the build backend: test is vacuous"
    marker.unlink()

    # Exact argv shape _run_validate_plugin builds, started from a cwd INSIDE the plugin.
    res = _replay(probe, plugin, env)
    assert _marker_lines(marker) == [], f"build backend ran: {res.stderr}"
    assert res.returncode == 0, res.stderr
    assert "cpv-start" in res.stdout

    # Second control: drop ONLY --no-project (keep --isolated, --no-config, --python).
    # MEASURED once (uv 0.13.9): the marker IS written, so --isolated alone does NOT block the
    # project build backend; --no-project is what blocks it.
    no_np = [a for a in probe if a != "--no-project"]
    _replay(no_np, plugin, env)
    # Observation only, not asserted: CPV passes --no-project, so it does not depend on whether --isolated alone also blocks the backend.


@needs_uv
def test_no_project_launcher_help_works_from_outside_any_project(tmp_path: Path) -> None:
    """--no-project drops project deps; --with pyyaml alone must still let the launcher start."""
    cmd = ["uv", "run", "--no-project", "--with", "pyyaml", "python", str(_SCRIPTS / "remote_validation.py"), "--help"]
    res = subprocess.run(cmd, cwd=tmp_path, capture_output=True, text=True, timeout=_UV_TIMEOUT_S, check=False)
    assert res.returncode == 0, res.stderr
