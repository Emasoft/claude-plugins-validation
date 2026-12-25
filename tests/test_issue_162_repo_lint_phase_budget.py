"""Regression tests for issue #162 — REPO LINT hangs ~27 min on CI despite the
v2.145.0 per-linter timeout (recurrence of #148, different root cause).

#148 (v2.145.0) added a HARD PER-LINTER ceiling (``PLUGIN_REPO_LINT_TIMEOUT``)
so no single linter spawn is unbounded. That is necessary but NOT sufficient:
it bounds each linter, never their SUM. ~17 linters each capped at 60-180s is
~34 min, and on a cold CI runner uv/npm serialize the concurrent ``uvx``/``npx``
first-run fetches on a global cache lock — so the parallel fan-out degrades
toward serial and the phase marches past the CI job's own ``timeout-minutes``,
getting the job SIGKILL'd with the orphaned ``uv``/``python`` children #162
reported. An aggregate budget (``PLUGIN_REPO_LINT_PHASE_TIMEOUT``, default
600s) bounds result collection in parallel and stops new languages from
starting in serial. Uncollected results block validation while the
collected findings are retained.

Every behavioral check uses fake sleeping lint functions (monkeypatched
``detect_languages`` + ``_DISPATCH`` + ``_build_cache_key``) so the tests are
CI-stable, need no real linter, and spawn no subprocess. Each assertion is
two-sided: the budget TRIPS on a slow storm AND does NOT trip on a fast run.
"""

from __future__ import annotations

import ast
import sys
import time
from pathlib import Path
from typing import Callable

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import cpv_lint_engine  # noqa: E402
from cpv_lint_engine import lint_repo  # noqa: E402
from cpv_scanner_cache import ScannerCache  # noqa: E402
from cpv_validation_common import EXIT_MAJOR, ValidationReport  # noqa: E402

LINT_ENGINE_SRC = SCRIPTS_DIR / "cpv_lint_engine.py"
PHASE_ENV = "PLUGIN_REPO_LINT_PHASE_TIMEOUT"


def _isolated_cache(tmp_path: Path) -> ScannerCache:
    """A ScannerCache rooted under tmp_path so tests never touch the real cache."""
    return ScannerCache(cache_dir=tmp_path / "cache")


def _sleeper_lint(sleep_s: float, marker: str) -> Callable[..., bool]:
    """A fake lint function that sleeps then records a per-language marker.

    A marker reaches the shared report only if that result is collected and
    merged. Its absence does not prove the linter never started.
    """

    def _fn(plugin_root: Path, files: list[Path], report: ValidationReport, *, strict_missing_tools: bool = True, own_repo=False, allow_compile=False) -> bool:
        time.sleep(sleep_s)
        report.info(marker)
        return True

    return _fn


def _install_fake_langs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    specs: dict[str, float],
) -> dict[str, str]:
    """Wire ``detect_languages``/``_DISPATCH``/``_build_cache_key`` so ``lint_repo``
    sees the given fake ``{lang: sleep_seconds}`` map. Returns ``{lang: marker}``."""
    langs = sorted(specs)
    markers = {lang: f"__ran__{lang}" for lang in langs}
    monkeypatch.setattr(
        cpv_lint_engine, "detect_languages", lambda root: {lang: [tmp_path / f"{lang}.x"] for lang in langs}
    )
    monkeypatch.setattr(
        cpv_lint_engine, "_DISPATCH", {lang: _sleeper_lint(specs[lang], markers[lang]) for lang in langs}
    )
    # Disable the result cache so every language actually invokes its (fake) linter.
    monkeypatch.setattr(cpv_lint_engine, "_build_cache_key", lambda *a, **k: None)
    return markers


def _phase_findings(report: ValidationReport) -> list[tuple[str, str]]:
    return [(r.level, r.message) for r in report.results if "phase budget" in r.message]


def _assert_incomplete_phase(report: ValidationReport, uncollected: str) -> None:
    findings = _phase_findings(report)
    assert len(findings) == 1, findings
    level, message = findings[0]
    assert level == "MAJOR"
    assert message.endswith(f"Uncollected language results: {uncollected}.")
    assert report.exit_code == EXIT_MAJOR
    assert report.exit_code_strict() == EXIT_MAJOR


def _infos(report: ValidationReport) -> list[str]:
    return [r.message for r in report.results if r.level == "INFO"]


# ---------------------------------------------------------------------------
# 1. _phase_timeout() env parsing (unit) — mirrors the #148 _effective_timeout
# ---------------------------------------------------------------------------


class TestPhaseTimeoutEnvParsing:
    """``PLUGIN_REPO_LINT_PHASE_TIMEOUT`` resolves to a positive float or the default."""

    def test_default_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Unset env → the built-in default budget (never disabled by omission)."""
        monkeypatch.delenv(PHASE_ENV, raising=False)
        assert cpv_lint_engine._phase_timeout() == cpv_lint_engine._DEFAULT_PHASE_TIMEOUT

    def test_positive_override_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A positive value replaces the default."""
        monkeypatch.setenv(PHASE_ENV, "45")
        assert cpv_lint_engine._phase_timeout() == 45.0

    def test_ignores_zero_negative_and_garbage(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A non-positive / non-numeric / blank value falls back to the default, so
        a typo can never DISABLE the guard or set a near-zero ceiling that skips
        every language."""
        for bad in ("0", "-5", "abc", "  "):
            monkeypatch.setenv(PHASE_ENV, bad)
            assert cpv_lint_engine._phase_timeout() == cpv_lint_engine._DEFAULT_PHASE_TIMEOUT


class TestPhaseBudgetMessage:
    """The diagnostic names the budget, issue, setting, and missing results."""

    def test_message_content(self) -> None:
        msg = cpv_lint_engine._phase_budget_skip_message(600.0, ["python", "rust"])
        assert PHASE_ENV in msg
        assert "600s" in msg
        assert "#162" in msg
        assert "python" in msg and "rust" in msg


# ---------------------------------------------------------------------------
# 2. Static guard — the parallel path keeps its aggregate deadline
# ---------------------------------------------------------------------------


class TestParallelMapHasAggregateTimeout:
    """Regression-lock: the parallel ``executor.map`` call in ``lint_repo`` passes a
    ``timeout=`` so a future refactor cannot silently drop the aggregate bound."""

    def test_ex_map_has_timeout_kwarg(self) -> None:
        tree = ast.parse(LINT_ENGINE_SRC.read_text(encoding="utf-8"))
        map_calls_with_timeout = [
            node
            for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "map"
            and any(kw.arg == "timeout" for kw in node.keywords)
        ]
        assert map_calls_with_timeout, "the parallel executor.map(...) must pass timeout= (issue #162 aggregate bound)"


# ---------------------------------------------------------------------------
# 3. Budget TRIPS on a slow storm — parallel path
# ---------------------------------------------------------------------------


class TestPhaseBudgetTripsParallel:
    """The parallel path stops collecting at the aggregate deadline."""

    def test_partial_completion_parallel(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Retain the fast results and block without waiting on the slow ones."""
        markers = _install_fake_langs(
            monkeypatch, tmp_path, {"aaa": 0.02, "bbb": 0.02, "ccc": 12.0, "ddd": 12.0}
        )
        monkeypatch.delenv("CPV_LINT_PARALLEL", raising=False)  # parallel (default)
        monkeypatch.setenv(PHASE_ENV, "3.0")
        report = ValidationReport()

        start = time.monotonic()
        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)
        elapsed = time.monotonic() - start

        assert ok is False
        assert elapsed < 10.0, f"phase waited on the 12s slow linters instead of stopping at the budget ({elapsed:.1f}s)"
        _assert_incomplete_phase(report, "ccc, ddd")
        infos = _infos(report)
        assert markers["aaa"] in infos and markers["bbb"] in infos, "fast early languages must complete and merge"
        assert markers["ccc"] not in infos and markers["ddd"] not in infos, "uncollected results must not merge"

    def test_all_skipped_parallel_does_not_crash(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """A deadline before the first result blocks without crashing."""
        _install_fake_langs(monkeypatch, tmp_path, {"aaa": 12.0})
        monkeypatch.delenv("CPV_LINT_PARALLEL", raising=False)
        monkeypatch.setenv(PHASE_ENV, "0.5")
        report = ValidationReport()

        start = time.monotonic()
        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)
        elapsed = time.monotonic() - start

        assert ok is False
        assert elapsed < 10.0, f"phase waited on the 12s slow linter ({elapsed:.1f}s)"
        _assert_incomplete_phase(report, "aaa")


# ---------------------------------------------------------------------------
# 4. Budget TRIPS on a slow storm — serial path (CPV_LINT_PARALLEL=0)
# ---------------------------------------------------------------------------


class TestPhaseBudgetTripsSerial:
    """The serial fallback stops launching new languages once the budget is spent."""

    def test_partial_completion_serial(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """The first language merges; any missing results block validation."""
        markers = _install_fake_langs(
            monkeypatch, tmp_path, {"aaa": 1.0, "bbb": 0.02, "ccc": 0.02, "ddd": 0.02}
        )
        monkeypatch.setenv("CPV_LINT_PARALLEL", "0")
        monkeypatch.setenv(PHASE_ENV, "0.5")
        report = ValidationReport()

        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)

        assert ok is False
        _assert_incomplete_phase(report, "bbb, ccc, ddd")
        infos = _infos(report)
        assert markers["aaa"] in infos, "the first (slow) language ran and merged before the budget tripped"
        assert all(markers[lang] not in infos for lang in ("bbb", "ccc", "ddd"))

    def test_at_least_one_language_always_runs_serial(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """Even a near-zero budget runs the FIRST language (the ``idx > 0`` guard)
        before skipping the rest — the budget can never skip everything serially."""
        markers = _install_fake_langs(monkeypatch, tmp_path, {"aaa": 0.02, "bbb": 0.02})
        monkeypatch.setenv("CPV_LINT_PARALLEL", "0")
        monkeypatch.setenv(PHASE_ENV, "0.001")
        report = ValidationReport()

        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)

        assert ok is False
        infos = _infos(report)
        assert markers["aaa"] in infos, "the first language must ALWAYS run regardless of budget"
        _assert_incomplete_phase(report, "bbb")


# ---------------------------------------------------------------------------
# 5. Control — a fast run does NOT trip the budget (two-sided sibling)
# ---------------------------------------------------------------------------


class TestPhaseBudgetDoesNotTripFastRun:
    """A normal run collects every result and emits no phase finding."""

    def test_fast_run_completes_all_parallel(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        markers = _install_fake_langs(monkeypatch, tmp_path, {"aaa": 0.02, "bbb": 0.02, "ccc": 0.02, "ddd": 0.02})
        monkeypatch.delenv("CPV_LINT_PARALLEL", raising=False)
        monkeypatch.setenv(PHASE_ENV, "60")  # ample budget
        report = ValidationReport()

        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)

        assert ok is True
        assert not _phase_findings(report)
        assert report.exit_code_strict() == 0
        infos = _infos(report)
        assert all(m in infos for m in markers.values()), "every language must complete and merge on a fast run"

    def test_fast_run_completes_all_serial(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        markers = _install_fake_langs(monkeypatch, tmp_path, {"aaa": 0.02, "bbb": 0.02, "ccc": 0.02})
        monkeypatch.setenv("CPV_LINT_PARALLEL", "0")
        monkeypatch.setenv(PHASE_ENV, "60")
        report = ValidationReport()

        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)

        assert ok is True
        assert not _phase_findings(report)
        assert report.exit_code_strict() == 0
        infos = _infos(report)
        assert all(m in infos for m in markers.values())

    def test_default_budget_does_not_trip_normal_run(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        """With the env UNSET (600s default), a fast run is unaffected — the guard
        only bites a pathological cold-runner storm, never a healthy run."""
        markers = _install_fake_langs(monkeypatch, tmp_path, {"aaa": 0.02, "bbb": 0.02})
        monkeypatch.delenv("CPV_LINT_PARALLEL", raising=False)
        monkeypatch.delenv(PHASE_ENV, raising=False)
        report = ValidationReport()

        ok = lint_repo(report=report, plugin_root=tmp_path, cache=_isolated_cache(tmp_path), quiet=True)

        assert ok is True
        assert not _phase_findings(report)
        assert report.exit_code_strict() == 0
        infos = _infos(report)
        assert all(m in infos for m in markers.values())
