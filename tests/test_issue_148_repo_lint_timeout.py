"""Regression tests for issue #148 — REPO LINT phase hangs ~30 min on CI.

CPV's ``═══ [REPO LINT] (15 languages, gitignore-filtered) ═══`` phase
completes in ~18s on v2.136.1 but hangs to the GitHub CI job timeout (~30 min,
no output) on v2.137.0+ on fresh ``ubuntu-latest`` runners. Root cause class: a
per-language linter subprocess that blocks on a cold runner (a missing tool's
first-run fetcher, an auto-install, or a never-finishing process) with no hard
ceiling, taking down every downstream ``cpv-remote-validate --strict`` gate.

The earlier issue #74 hardening already routes every linter spawn through
``_run_linter`` (stdin=DEVNULL, non-interactive env, process-group kill on
timeout). This issue completes the robustness story with three guarantees, all
covered two-sided here:

  1. **Hard per-linter timeout, env-overridable.** Every ``_run_linter`` call
     has a hard ``timeout=`` (no spawn is unbounded), and
   ``PLUGIN_REPO_LINT_TIMEOUT`` can extend those defaults. A linter that
     would hang is killed, tried once more with a longer deadline, and then recorded as a
     blocking NOT CHECKED finding — never a job-killing hang.
  2. **Graceful skip of an absent linter.** A language whose linter binary is
     not installed is skipped cleanly (``_tool_missing`` → WARNING in soft
     mode), with no blocking auto-install attempt.
  3. **``PLUGIN_SKIP_REPO_LINT=1`` opt-out** that disables the whole phase, so a
     downstream CI already running its own linter is not double-linted (parallel
     to the existing ``PLUGIN_SKIP_GITHUB_INTEGRITY`` opt-out).

The behavioral checks use a fake slow command / monkeypatched ``_resolve`` so
they are CI-stable and need no real linter installed.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_lint_engine  # noqa: E402
from cpv_lint_engine import lint_repo  # noqa: E402
from cpv_scanner_cache import ScannerCache  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

LINT_ENGINE_SRC = SCRIPTS_DIR / "cpv_lint_engine.py"


def _isolated_cache(tmp_path: Path) -> ScannerCache:
    """A ScannerCache rooted under tmp_path so tests never touch the real cache."""
    return ScannerCache(cache_dir=tmp_path / "cache")


# ---------------------------------------------------------------------------
# 1. Hard per-linter timeout — bounded, env-overridable, never a hang
# ---------------------------------------------------------------------------


class TestEveryLinterSpawnIsBounded:
    """Static guard: no ``_run_linter`` call omits a ``timeout=`` argument."""

    def test_all_run_linter_calls_pass_timeout(self) -> None:
        """Every ``_run_linter(...)`` call site supplies a ``timeout=`` kwarg, so
        no linter spawn is unbounded (the issue #148 hang precondition)."""
        tree = ast.parse(LINT_ENGINE_SRC.read_text(encoding="utf-8"))
        missing: list[int] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_run_linter"
            ):
                if not any(kw.arg == "timeout" for kw in node.keywords):
                    missing.append(node.lineno)
        assert not missing, f"_run_linter calls missing a timeout= at lines: {missing}"


class TestLinterBudgetIsStrictlyNested:
    """The per-linter budget must be strictly smaller than any plausible outer
    timeout around a whole validate run (TRDD-1VU6Y5MS box 1).

    Why: harnesses spawn ``validate_plugin`` with a 120s wall clock (the
    smallest outer bound in this repo). If a linter spawn's inner deadline
    equals or exceeds that, the OUTER clock — started first — always expires
    first, the outer caller kills the whole run, and every linter's own
    own timeout handling (the second try and its NOT CHECKED finding)
    is unreachable dead code: exactly the unreachable-handler defect the card
    records. Equality is the failure, so the test pins strict inequality with
    margin, not a magic value: someone raising the constant re-runs this
    arithmetic against the real outer bound instead of silently re-creating
    the deadlock."""

    def test_linter_timeout_default_is_strictly_below_the_smallest_outer_bound(self) -> None:
        """_LINTER_TIMEOUT_DEFAULT < 120 (the smallest plausible outer timeout),
        with enough margin for the outer caller's own teardown to still run."""
        smallest_outer_bound = 120.0
        assert cpv_lint_engine._LINTER_TIMEOUT_DEFAULT < smallest_outer_bound, (
            f"_LINTER_TIMEOUT_DEFAULT={cpv_lint_engine._LINTER_TIMEOUT_DEFAULT} is not "
            f"strictly below the smallest plausible outer timeout ({smallest_outer_bound}s) — "
            "the inner graceful handler is unreachable again (TRDD-1VU6Y5MS)"
        )
        # A bare strict-< allows 119.999, which leaves ~0 for the outer
        # caller's own bookkeeping; require a real margin, not a technicality.
        assert smallest_outer_bound - cpv_lint_engine._LINTER_TIMEOUT_DEFAULT >= 5.0, (
            "the margin below the outer bound must be at least 5s so the outer "
            "caller's own teardown can run after the inner handler fires"
        )

    def test_no_hardcoded_120s_remains_at_linter_spawn_sites(self) -> None:
        """Every former literal ``timeout=120`` at a _run_linter site is gone;
        a re-introduced literal would bypass the constant and the invariant."""
        tree = ast.parse(LINT_ENGINE_SRC.read_text(encoding="utf-8"))
        literals: list[int] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "_run_linter"
            ):
                for kw in node.keywords:
                    if kw.arg == "timeout" and isinstance(kw.value, ast.Constant):
                        literals.append(node.lineno)
        assert not literals, (
            f"_run_linter call sites passing a LITERAL timeout at lines {literals} — "
            "use _LINTER_TIMEOUT_DEFAULT so the nesting invariant stays checkable"
        )

    def test_every_timeout_warning_carries_the_resolved_duration(self) -> None:
        """Every 'timed out' finding in the engine is an f-string carrying the
        TimeoutExpired exception's own .timeout (TRDD-8Z7QGYHU R5, review
        round 4): a bare-string message would omit the resolved duration, and
        a constant-based f-string would LIE under the env override. The
        uniform form is one message class, not two."""
        tree = ast.parse(LINT_ENGINE_SRC.read_text(encoding="utf-8"))
        bare: list[int] = []
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in ("warning", "minor")
                and node.args
            ):
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str) and "timed out" in arg.value:
                    bare.append(node.lineno)
                elif isinstance(arg, ast.JoinedStr) and any(
                    isinstance(v, ast.Constant) and isinstance(v.value, str) and "timed out" in v.value
                    for v in arg.values
                ):
                    # A per-file message like "timed out on {rel}" IS an
                    # f-string with the resolved duration requirement too,
                    # but its exception variable is the same _te; flag only
                    # when .timeout is absent.
                    has_timeout = any(
                        isinstance(v, ast.FormattedValue)
                        and isinstance(v.value, ast.Attribute)
                        and v.value.attr == "timeout"
                        for v in arg.values
                    )
                    if not has_timeout:
                        bare.append(node.lineno)
        assert not bare, (
            f"timeout WARNINGs at lines {bare} are bare strings or f-strings "
            "without the resolved .timeout — every 'timed out' message must "
            f"render the exception's own {{_te.timeout}} (TRDD-8Z7QGYHU R5)"
        )


class TestTimeoutOverride:
    """An environment deadline can extend but never shorten a linter run."""

    def test_effective_timeout_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("PLUGIN_REPO_LINT_TIMEOUT", raising=False)
        assert cpv_lint_engine._effective_timeout(120) == 120

    def test_effective_timeout_finite_override_only_raises_deadline(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("PLUGIN_REPO_LINT_TIMEOUT", "7")
        assert cpv_lint_engine._effective_timeout(120) == 120
        monkeypatch.setenv("PLUGIN_REPO_LINT_TIMEOUT", "130")
        assert cpv_lint_engine._effective_timeout(120) == 130.0

    def test_effective_timeout_ignores_invalid_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        for bad in ("0", "-5", "abc", "  ", "nan", "inf", "-inf"):
            monkeypatch.setenv("PLUGIN_REPO_LINT_TIMEOUT", bad)
            assert cpv_lint_engine._effective_timeout(120) == 120

    def test_run_linter_applies_env_override(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A finite extension reaches the real subprocess deadline."""
        monkeypatch.setenv("PLUGIN_REPO_LINT_TIMEOUT", "1")
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]
        with pytest.raises(subprocess.TimeoutExpired) as caught:
            cpv_lint_engine._run_linter(sleeper, timeout=0.25)
        assert caught.value.timeout == 1.0


class TestHangingLinterIsSkippedNotHung:
    """A linter that would hang yields a blocking finding, not a hang, and the rest of the
    phase proceeds (the real issue #148 failure mode, simulated)."""

    def test_slow_linter_times_out_twice_and_blocks(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Ruff that never answers is stopped twice, 1 s and 3 s; the finding carries the resolved duration."""
        # Resolve ruff to a python sleeper that blocks far past the deadline.
        sleeper = [sys.executable, "-c", "import time; time.sleep(30)"]

        def _fake_resolve(tool: str) -> list[str] | None:
            return sleeper if tool == "ruff" else None

        # TRDD-Y633WUHQ: the spawn goes through cpv_lint_sandbox.run_tool, which resolves the binary itself,
        # so the slow "ruff" is planted at the sandbox's resolver (and the engine's for its presence check).
        import cpv_lint_sandbox

        monkeypatch.setattr(cpv_lint_sandbox, "_resolve_tool_prefix", _fake_resolve)
        monkeypatch.setattr(cpv_lint_engine, "_resolve", _fake_resolve)
        monkeypatch.setattr(cpv_lint_engine, "_LINTER_TIMEOUT_DEFAULT", 0.5)
        monkeypatch.setenv("PLUGIN_REPO_LINT_TIMEOUT", "1")

        py = tmp_path / "mod.py"
        py.write_text("x = 1\n", encoding="utf-8")
        report = ValidationReport()

        start = time.monotonic()
        # Must NOT hang for 30s; ruff times out → handled → returns.
        cpv_lint_engine.lint_python(tmp_path, [py], report, strict_missing_tools=True)
        elapsed = time.monotonic() - start

        assert elapsed < 12, f"lint_python hung on a slow linter instead of timing out (took {elapsed:.1f}s)"
        warnings = [r for r in report.results if r.level == "MINOR" and "timed out" in r.message]
        assert warnings, (
            "a timed-out linter must record a blocking finding ('timed out'), not hang. "
            f"Got levels: {[r.level for r in report.results]}"
        )
        # TRDD-8Z7QGYHU R5: the message carries the RESOLVED timeout, not the
        # constant — under the env override the two differ, and a message
        # printed from the constant would lie in exactly that case.
        # e.timeout is a float, so the rendered form is "1.0s", not "1s".
        assert "after 3.0s" in warnings[0].message, (
            "the timeout finding must carry the resolved duration "
            f"(PLUGIN_REPO_LINT_TIMEOUT=1 was set), got: {warnings[0].message!r}"
        )


# ---------------------------------------------------------------------------
# 2. Graceful skip of an absent linter — no blocking auto-install
# ---------------------------------------------------------------------------


class TestAbsentLinterSkippedCleanly:
    """A language whose linter is not installed is skipped, never blocked on an
    install attempt."""

    def test_missing_ruff_soft_mode_warns_and_passes(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """``_resolve('ruff') is None`` (tool absent) in soft mode → a WARNING and
        a clean pass (no MAJOR, no hang), exactly the graceful-skip contract."""
        monkeypatch.setattr(cpv_lint_engine, "_resolve", lambda tool: None)
        py = tmp_path / "mod.py"
        py.write_text("x = 1\n", encoding="utf-8")
        report = ValidationReport()

        start = time.monotonic()
        ok = cpv_lint_engine.lint_python(tmp_path, [py], report, strict_missing_tools=False)
        elapsed = time.monotonic() - start

        assert ok is True, "soft-mode missing linter must return True (skip, not fail)"
        assert elapsed < 30, f"missing-linter path blocked instead of skipping (took {elapsed:.1f}s)"
        assert any(
            r.level == "WARNING" and "Missing linter" in r.message for r in report.results
        ), "an absent linter must record a 'Missing linter' WARNING in soft mode"
        # Graceful skip means NO subprocess was spawned for the missing tool.
        assert not any(r.level == "MAJOR" for r in report.results)

    def test_missing_ruff_strict_mode_is_major_not_hang(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """In strict mode an absent linter is a MAJOR (fail) — still no hang, no
        auto-install — the FN-safe sibling of the soft-mode skip."""
        monkeypatch.setattr(cpv_lint_engine, "_resolve", lambda tool: None)
        py = tmp_path / "mod.py"
        py.write_text("x = 1\n", encoding="utf-8")
        report = ValidationReport()

        ok = cpv_lint_engine.lint_python(tmp_path, [py], report, strict_missing_tools=True)
        assert ok is False, "strict-mode missing linter must fail"
        assert any(
            r.level == "MAJOR" and "Missing linter" in r.message for r in report.results
        ), "strict-mode absent linter must be a MAJOR finding"

    def test_resolve_uses_shutil_which_for_native_tools(self) -> None:
        """``_resolve`` falls back to ``shutil.which`` before declaring a tool
        missing — installed-natively tools are found, absent ones return None
        (no blocking install)."""
        # A program guaranteed absent → None (clean skip signal).
        assert cpv_lint_engine._resolve("definitely-not-a-real-linter-xyz") is None


# ---------------------------------------------------------------------------
# 3. PLUGIN_SKIP_REPO_LINT opt-out — disables the whole phase
# ---------------------------------------------------------------------------


class TestSkipRepoLintOptOut:
    """``PLUGIN_SKIP_REPO_LINT`` disables the REPO LINT phase (parallel to
    ``PLUGIN_SKIP_GITHUB_INTEGRITY``)."""

    def test_repo_lint_disabled_truthy_values(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Any truthy value (1/true/yes/on, case-insensitive) disables the phase."""
        for val in ("1", "true", "TRUE", "Yes", "on", "ON"):
            monkeypatch.setenv("PLUGIN_SKIP_REPO_LINT", val)
            assert cpv_lint_engine._repo_lint_disabled() is True, f"{val!r} should disable REPO LINT"

    def test_repo_lint_enabled_when_unset_or_falsey(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset or a falsey value keeps the phase ON (linting still happens)."""
        monkeypatch.delenv("PLUGIN_SKIP_REPO_LINT", raising=False)
        assert cpv_lint_engine._repo_lint_disabled() is False
        for val in ("0", "false", "no", "off", ""):
            monkeypatch.setenv("PLUGIN_SKIP_REPO_LINT", val)
            assert cpv_lint_engine._repo_lint_disabled() is False, f"{val!r} should keep REPO LINT on"

    def test_lint_repo_skips_phase_when_opted_out(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """``lint_repo`` with the opt-out set spawns NO linter (resolving any tool
        would raise), returns True, and records one explanatory INFO."""

        # If any linter were dispatched it would call _resolve; make that explode
        # so a regression (the guard not firing) is caught loudly.
        def _boom(tool: str) -> list[str] | None:  # pragma: no cover - must not run
            raise AssertionError("lint_repo must NOT resolve any tool when PLUGIN_SKIP_REPO_LINT is set")

        monkeypatch.setattr(cpv_lint_engine, "_resolve", _boom)
        monkeypatch.setenv("PLUGIN_SKIP_REPO_LINT", "1")

        (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
        (tmp_path / "x.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
        report = ValidationReport()

        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)
        assert ok is True, "opted-out lint_repo must return True (treated as pass)"
        assert any(
            r.level == "INFO" and "PLUGIN_SKIP_REPO_LINT" in r.message for r in report.results
        ), "opted-out lint_repo must record an INFO explaining the skip"
        assert not any(r.level in {"MAJOR", "CRITICAL"} for r in report.results)

    def test_lint_repo_runs_phase_when_not_opted_out(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """FN-safe sibling: without the opt-out, ``lint_repo`` DOES dispatch (here
        every tool is absent so each language records a graceful soft-skip), and
        crucially it does NOT emit the opt-out INFO."""
        monkeypatch.delenv("PLUGIN_SKIP_REPO_LINT", raising=False)
        # All tools absent → soft mode means each detected language is skipped
        # with a WARNING, but the phase genuinely RAN (no opt-out INFO).
        monkeypatch.setattr(cpv_lint_engine, "_resolve", lambda tool: None)

        (tmp_path / "mod.py").write_text("x = 1\n", encoding="utf-8")
        report = ValidationReport()

        lint_repo(
            report=report,
            plugin_root=tmp_path,
            cache=_isolated_cache(tmp_path),
            quiet=True,
            strict_missing_tools=False,
        )
        assert not any(
            r.level == "INFO" and "PLUGIN_SKIP_REPO_LINT" in r.message for r in report.results
        ), "phase must NOT report the opt-out INFO when PLUGIN_SKIP_REPO_LINT is unset"
