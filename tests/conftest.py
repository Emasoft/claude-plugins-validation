"""Shared pytest fixtures for validation tests."""

from __future__ import annotations

import atexit
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

import pytest

# Add scripts directory to path for imports
scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))


# ----------------------------------------------------------------------------
# Issue #255 — the CPV self-integrity check no longer skips itself when
# PYTEST_CURRENT_TEST is set (that was an environment variable anyone can set:
# an unsanctioned bypass with no owner behind it). The suite runs the WORKING
# TREE, whose files differ from any released tag manifest, and dozens of tests
# run validate_*.py as CHILD processes that a monkeypatch cannot reach. So the
# suite sets the ONE owner-sanctioned dev skip, PLUGIN_SKIP_GITHUB_INTEGRITY,
# for its own process tree, here and nowhere else (never in scripts/ or
# publish.py). It keeps its trail: every skipping process prints a WARNING and
# appends one audit line. It is ignored for package installs and by the
# release-candidate anchor, and publish.py Gate 0 refuses it in the publisher's
# own environment. Tests that exercise the real check monkeypatch.delenv it.
os.environ["PLUGIN_SKIP_GITHUB_INTEGRITY"] = "1"


# ----------------------------------------------------------------------------
# Temporary test repositories must not run the developer's global git hooks. A global pre-commit runs on
# them and is the likely, not proven, cause of two blocked releases (two commits timed out in one, one exited 1).
# This hides the WHOLE global config from the test process tree, never from the publisher or real commits.
#
# The replacement config turns off automatic maintenance: a commit starts it detached, and its short-lived
# .git/objects/maintenance.lock vanished while a test copied or archived the repository (two releases blocked).
# It is a throwaway file, not the null device, because it has to carry maintenance.auto=false.
_git_config_fd, _git_config_path = tempfile.mkstemp(prefix="cpv-test-gitconfig-")
os.write(_git_config_fd, b"[maintenance]\n\tauto = false\n")
os.close(_git_config_fd)
atexit.register(Path(_git_config_path).unlink, missing_ok=True)
os.environ["GIT_CONFIG_GLOBAL"] = _git_config_path


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):
    """Put the stderr of a failed subprocess into the report: CalledProcessError does not print it."""
    outcome = yield
    error = call.excinfo.value if call.excinfo else None
    stderr = getattr(error, "stderr", None)
    if stderr:
        outcome.get_result().sections.append(("subprocess stderr", str(stderr)))


# ----------------------------------------------------------------------------
# TRDD-fa70f9b8 — suite-pollution defence.
#
# Two tests historically failed only when run via the full `pytest tests/`
# directory glob (NOT in isolation, NOT with explicit-file lists):
#   - tests/test_validate_security.py::TestMainCLI::test_main_verbose_text_output
#   - tests/test_phase4_minor_observability.py::TestCheckPhase4All::test_phase4_fires_on_real_file
#
# The TRDD identified the suspected polluters as module-level globals on
# `validate_security` (`_CPV_SELF_SCAN_*`, `_CLASSIFIER_*`) plus the two
# `functools.lru_cache`-wrapped helpers in `cpv_validation_common`
# (`_read_gitmodules_paths`, `_load_cpv_config_cached`). Any earlier test
# that called `validate_security()` against the real CPV plugin (or directly
# poked `_set_cpv_self_scan(True, ...)` / `_set_classifier_active(True, ...)`)
# could leak that state into later tests that bypass the orchestrator and
# call the lower-level phase checkers directly.
#
# This autouse fixture defensively resets every suspected polluter BEFORE
# each test. The cost is microseconds; the upside is deterministic per-test
# isolation that closes the Heisenbug regardless of pytest collection order
# or worker-id assignment under `-n auto --dist=worksteal`.
#
# DO NOT remove without a corresponding rewrite of the production globals
# into context-managed state (see TRDD-fa70f9b8 §"Why we can't easily fix it").
# ----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _trdd_fa70f9b8_reset_global_state():
    """Reset suspected suite-pollution globals BEFORE every test.

    Hardens the suite against TRDD-fa70f9b8: previous tests that activate
    self-scan / classifier or fill the cpv-config / gitmodules lru_caches
    used to leak state into the next test, producing a Heisenbug whose
    symptom (test passes alone, fails in directory mode) defied bisection.

    The reset is idempotent and side-effect-free when the globals are
    already at their default values.
    """
    # Only attempt the reset when the validator modules are importable in
    # this test process. They WILL be importable in every test under
    # tests/ because conftest.py adds scripts/ to sys.path above, but the
    # try/except keeps the fixture safe if the test layout ever changes.
    try:
        import validate_security as _vs

        _vs._set_cpv_self_scan(False, plugin_root=None, notice_report=None)
        _vs._set_classifier_active(False)
    except ImportError:
        pass

    try:
        from cpv_validation_common import (
            _load_cpv_config_cached,
            _read_gitmodules_paths,
        )

        _read_gitmodules_paths.cache_clear()
        # Task G (4g): the git tracked-set cache and the positive index-path map.
        import cpv_validation_common as _cvc

        _cvc._git_tracked_sets.cache_clear()
        _cvc._resolve_git_outside_tree.cache_clear()  # lane-534: memoised git resolution
        _cvc._git_tree_bound.cache_clear()
        _cvc._git_child_path.cache_clear()  # keyed on PATH
        _cvc._GIT_MISSING_WARNED = False  # the once-per-process "no git" warning
        _cvc._HARDENED_ROOTS.clear()  # roots of harden_process_path calls (lane-534): they only ever grow
        _cvc._GIT_INDEX_PATHS.clear()
        _cvc._GIT_INDEX_NEGATIVE.clear()
        _load_cpv_config_cached.cache_clear()
    except ImportError:
        pass

    # TRDD-a0ab2363: validate_plugin._gi is a module-global GitignoreFilter set
    # fresh per run inside main() (production-correct, process exits after). A
    # test that runs validate_plugin.main() in-process leaves _gi pointing at
    # THAT plugin_root; a later test calling validate_cross_platform()/the
    # binary checks directly then rglobs the stale (deleted) root and finds no
    # bin/ files, silently dropping its expected findings. Only bites under
    # serial collection (CI) — parallel xdist masks it. Reset to the default.
    try:
        import validate_plugin as _vp

        _vp._gi = None
    except ImportError:
        pass

    yield

    # Post-test reset — guards against tests that activate state and rely
    # on a "clean exit" but forget to reset (or raise mid-test).
    try:
        import validate_security as _vs

        _vs._set_cpv_self_scan(False, plugin_root=None, notice_report=None)
        _vs._set_classifier_active(False)
    except ImportError:
        pass

    try:
        from cpv_validation_common import (
            _load_cpv_config_cached,
            _read_gitmodules_paths,
        )

        _read_gitmodules_paths.cache_clear()
        # Task G (4g): the git tracked-set cache and the positive index-path map.
        import cpv_validation_common as _cvc

        _cvc._git_tracked_sets.cache_clear()
        _cvc._resolve_git_outside_tree.cache_clear()  # lane-534: memoised git resolution
        _cvc._git_tree_bound.cache_clear()
        _cvc._git_child_path.cache_clear()  # keyed on PATH
        _cvc._GIT_MISSING_WARNED = False  # the once-per-process "no git" warning
        _cvc._HARDENED_ROOTS.clear()  # roots of harden_process_path calls (lane-534): they only ever grow
        _cvc._GIT_INDEX_PATHS.clear()
        _cvc._GIT_INDEX_NEGATIVE.clear()
        _load_cpv_config_cached.cache_clear()
    except ImportError:
        pass

    try:
        import validate_plugin as _vp

        _vp._gi = None
    except ImportError:
        pass


# ----------------------------------------------------------------------------
# TRDD-21ES7XEX defect B — repo-wide guard against a real tirith host install.
#
# scripts/validate_security.py::_resolve_tirith_runner falls back to a real
# brew/npm/cargo install of the `tirith` scanner whenever CPV_NO_TIRITH_INSTALL
# is unset. tests/test_tirith_integration.py has its own local autouse fixture
# for that file, but `check_tirith_scanner`/`_resolve_tirith_runner` are also
# reachable indirectly through `validate_security()` (the top-level security
# orchestrator many other test files call directly, e.g.
# tests/test_validate_security.py) and through subprocess invocations of
# validate_plugin.py / remote_validation.py, none of which set the env var.
# A test suite must never mutate the developer's machine, so the guard is set
# HERE, repo-wide, rather than re-added to every one of those call sites —
# this is the narrowest scope that still covers every caller. Setting the
# env var is idempotent with the per-file fixture in test_tirith_integration.py
# (monkeypatch.setenv to the same value twice is a no-op), and any test that
# genuinely needs the opposite can still monkeypatch.delenv it locally within
# its own test body (fixtures run before the test body, so a later delenv in
# the test always wins for that test).
# ----------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _trdd_21es7xex_no_real_tirith_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force CPV_NO_TIRITH_INSTALL=1 for every test in the suite.

    See the module comment above for why this must be repo-wide rather than
    scoped to tests/test_tirith_integration.py alone.
    """
    monkeypatch.setenv("CPV_NO_TIRITH_INSTALL", "1")


@pytest.fixture(autouse=True)
def _integrity_audit_log_in_tmp(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """Point the integrity audit log at a session temp file for in-process tests.

    _plugin_verify_hashes appends every refusal, skip and release-candidate
    check to ~/.cache/cpv/integrity-audit.log (the trail an integrity bypass
    leaves). A test must not write to the developer's real log. Subprocesses
    still use the real path; the module has no override by design (an override
    would also let an attacker point the trail at /dev/null).
    """
    import _plugin_verify_hashes as _pvh

    monkeypatch.setattr(_pvh, "_AUDIT_LOG", tmp_path_factory.getbasetemp() / "integrity-audit.log")


# TRDD-78DSJXL7 review: the per-test fixture below does not cover collection-time scans or module- and
# session-scoped fixtures, which run before any function-scoped fixture. These two hooks give the whole run a
# private scan-cache folder, so none of them ever sees an unset CPV_SCAN_CACHE_DIR (and so a real user cache).
_SCAN_CACHE_RUN_DIR: str | None = None
_SCAN_CACHE_RUN_PREVIOUS: str | None = None


def pytest_configure(config: pytest.Config) -> None:
    """Point CPV_SCAN_CACHE_DIR at a private temporary folder for the whole run."""
    global _SCAN_CACHE_RUN_DIR, _SCAN_CACHE_RUN_PREVIOUS
    _SCAN_CACHE_RUN_PREVIOUS = os.environ.get("CPV_SCAN_CACHE_DIR")
    _SCAN_CACHE_RUN_DIR = tempfile.mkdtemp(prefix="cpv-scan-cache-run-")
    os.environ["CPV_SCAN_CACHE_DIR"] = _SCAN_CACHE_RUN_DIR


def pytest_unconfigure(config: pytest.Config) -> None:
    """Restore the previous CPV_SCAN_CACHE_DIR and remove only the folder pytest_configure created."""
    global _SCAN_CACHE_RUN_DIR
    if _SCAN_CACHE_RUN_DIR is None:
        return
    if os.environ.get("CPV_SCAN_CACHE_DIR") == _SCAN_CACHE_RUN_DIR:
        if _SCAN_CACHE_RUN_PREVIOUS is None:
            os.environ.pop("CPV_SCAN_CACHE_DIR", None)
        else:
            os.environ["CPV_SCAN_CACHE_DIR"] = _SCAN_CACHE_RUN_PREVIOUS
    shutil.rmtree(_SCAN_CACHE_RUN_DIR, ignore_errors=True)
    _SCAN_CACHE_RUN_DIR = None


@pytest.fixture(autouse=True)
def _trdd_pspt83m8_isolated_scan_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory
) -> None:
    """Point CPV_SCAN_CACHE_DIR at a fresh temporary folder for EVERY test.

    TRDD-PSPT83M8: tests must never read or write a real user cache. A shared
    on-disk cache let verdicts cached by one worktree's scanner code (or an
    earlier run) answer another tree's tests. Restored at teardown by monkeypatch.

    Function scope, not session scope (TRDD-78DSJXL7 review): inside one session a
    cache shared by all tests let a verdict cached by one test, run with code another
    test had patched in memory (a monkeypatched scanner function or rule set), answer
    a later test, so no test could trust a cache hit. A fresh folder per test also keeps
    the entry counts that cache tests read independent of test order.
    """
    monkeypatch.setenv("CPV_SCAN_CACHE_DIR", str(tmp_path_factory.mktemp("cpv-scan-cache")))


@pytest.fixture(autouse=True)
def _restore_no_bytecode_preamble_state():
    """Restore the process-wide bytecode settings the #256 preamble changes.

    remote_validation.main() and the cli.py wrappers set sys.pycache_prefix to
    their own file path (so every cache read fails and modules compile from
    source), plus PYTHONPYCACHEPREFIX / PYTHONDONTWRITEBYTECODE for children.
    That is correct for a real CLI process, which exits afterwards. A test that
    calls main() in-process would leave the prefix pointing at a FILE, and any
    later test in the same xdist worker that compiles explicitly
    (py_compile.compile(doraise=True)) fails with NotADirectoryError. The
    failure depended on xdist scheduling: the full suite passed once and the
    publish gate then failed on the same commit. Restoring after every test
    keeps tests independent of each other.
    """
    saved_prefix = sys.pycache_prefix
    saved_dont_write = sys.dont_write_bytecode
    saved_env = {key: os.environ.get(key) for key in ("PYTHONPYCACHEPREFIX", "PYTHONDONTWRITEBYTECODE")}
    yield
    sys.pycache_prefix = saved_prefix
    sys.dont_write_bytecode = saved_dont_write
    for key, value in saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


# A test that reaches remote_validation.main() arms a timer that os._exit()s the whole worker later.
@pytest.fixture(autouse=True)
def _cancel_leaked_watchdog():
    """Cancel a wall-clock watchdog that a test left armed.

    remote_validation.main() arms a 30-minute timer that ends the process with
    os._exit. Called in-process by a test, the timer outlived it and killed the
    xdist worker half an hour later, in whatever test was running then
    ("node down: Not properly terminated", no traceback).
    """
    yield
    watchdog = sys.modules.get("cpv_watchdog")
    if watchdog is not None:
        watchdog._reset()


def _sys_path_restored():
    """Save sys.path, yield, restore it in place (P3V2YA7P)."""
    saved = list(sys.path)
    yield
    sys.path[:] = saved


@pytest.fixture(autouse=True, scope="module")
def _restore_sys_path_per_module():
    """Keep one test file from leaving sys.path entries for the next.

    A generated publisher puts its own folder at sys.path[0] when loaded, and that folder holds a
    publish.py, so a later `import publish` got the generated one instead of scripts/publish.py.
    Module scope: the entry stays while the file that loaded it is running.
    """
    yield from _sys_path_restored()


@pytest.fixture
def temp_dir():
    """Create a temporary directory for test files.

    Yields a Path object to the temp directory.
    Directory is cleaned up after the test completes.
    """
    d = tempfile.mkdtemp()
    yield Path(d)
    shutil.rmtree(d)


@pytest.fixture
def valid_plugin_json():
    """Return a valid plugin.json structure.

    Contains all required fields for a minimal valid plugin manifest.
    """
    return {
        "name": "test-plugin",
        "version": "1.0.0",
        "description": "Test plugin for validation",
        "author": {"name": "Test Author", "email": "test@example.com"},
    }


@pytest.fixture
def valid_plugin_dir(temp_dir, valid_plugin_json):
    """Create a minimal valid plugin directory structure.

    Creates:
    - .claude-plugin/plugin.json with valid manifest
    - README.md with basic content

    Returns the path to the plugin directory.
    """
    plugin_dir = temp_dir / "test-plugin"
    plugin_dir.mkdir()

    # Create .claude-plugin directory with plugin.json
    claude_plugin = plugin_dir / ".claude-plugin"
    claude_plugin.mkdir()
    (claude_plugin / "plugin.json").write_text(json.dumps(valid_plugin_json, indent=2))

    # Create README.md
    (plugin_dir / "README.md").write_text(
        "# Test Plugin\n\nA test plugin for validation.\n\n"
        "## Installation\n\nRun `claude plugin install test-plugin`\n\n"
        "## Usage\n\nJust use it.\n"
    )

    return plugin_dir


@pytest.fixture
def valid_agent_frontmatter():
    """Return valid agent YAML frontmatter content."""
    return """---
name: test-agent
description: A test agent for validation
model: sonnet
tools:
  - Read
  - Write
  - Bash
---

# Test Agent

This is a test agent for validation purposes.

## Instructions

Follow the test instructions.
"""


@pytest.fixture
def valid_skill_frontmatter():
    """Return valid skill YAML frontmatter content."""
    return """---
name: test-skill
description: A test skill for validation
triggers:
  - when user asks about testing
  - when user mentions validation
---

# Test Skill

This skill teaches how to test things.

## When to use

Use this skill when you need to test validation.
"""


@pytest.fixture
def invalid_plugin_json():
    """Return an invalid plugin.json structure (missing required fields)."""
    return {
        "version": "1.0.0",
        # Missing: name (required)
        # Missing: description (required)
    }


@pytest.fixture
def fixtures_dir():
    """Return path to the fixtures directory."""
    return Path(__file__).parent / "fixtures"


@pytest.fixture
def valid_fixture_plugin(fixtures_dir):
    """Return path to the valid_plugin fixture."""
    return fixtures_dir / "valid_plugin"


@pytest.fixture
def invalid_fixture_plugin(fixtures_dir):
    """Return path to the invalid_plugin fixture."""
    return fixtures_dir / "invalid_plugin"


# ----------------------------------------------------------------------------
# TRDD-Y633WUHQ: the lint engine, the hook linter and the scanner cache spawn every linter through
# cpv_lint_sandbox.run_tool on a per-tool mirror. Unit tests keep mocking the OUTERMOST seam (run_tool), so
# they never copy files or spawn a process; build_mirror is replaced by a stand-in that lists real files.
# ----------------------------------------------------------------------------
class _FakeMirror:
    """A build_mirror stand-in: every listed file is a real file under ``root``."""

    def __init__(self, root, target, files):
        self.root = root
        self.target = target
        self.rows = []
        self._files = []
        for f in files:
            p = root / Path(f).name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("x\n")
            self._files.append(p)

    def paths(self):
        return [str(p) for p in self._files]

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)


def fake_build_mirror(target_root, files, tool, label=None):  # noqa: ARG001
    """build_mirror stand-in used by the sandboxed-linter tests (no copy, real paths)."""
    root = Path(tempfile.mkdtemp(prefix="fake-mirror-"))
    return _FakeMirror(root, Path(target_root), [Path(f) for f in files])


def sandbox_result(returncode=0, stdout="", stderr="", rows=None, tool="fake"):
    """A lint_sandbox.ToolResult stand-in."""
    import cpv_lint_sandbox as sb

    return sb.ToolResult(tool, returncode, stdout, stderr, list(rows or []))
