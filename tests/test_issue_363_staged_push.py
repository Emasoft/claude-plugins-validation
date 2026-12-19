"""Issue 363: a release reaches the default branch only after GitHub's required checks passed on the exact commit.

Owner orders 2026-12-17: nothing invalid or unsafe reaches GitHub by any route, no bypass, no
relaxing. When the default branch's rulesets require status checks, the generated publisher now
(1) reads the required contexts, (2) pushes the release commit - only after every local gate and the
committed-candidate validation - to a staging branch outside the ruleset, (3) waits until every
required context is green on that exact commit, and only then (4) pushes the commit and tags to the
default branch. A failing, skipped, missing or timed-out check stops the release.

Tests import the RENDERED canon; GitHub and git are replaced by fakes passed in.
"""

from __future__ import annotations

import importlib.util
import inspect
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, gen_ci_yml, gen_publish_py  # noqa: E402

_PARAMS = PluginParams(
    name="probe-plugin",
    description="probe",
    author="probe",
    author_email="probe@example.com",
    license="MIT",
    python_version="3.12",
    github_owner="probe-owner",
    marketplace="probe-marketplace",
)


@pytest.fixture(scope="module")
def emitted(tmp_path_factory):
    root = tmp_path_factory.mktemp("emitted-publish-363")
    path = root / "publish.py"
    path.write_text(gen_publish_py(_PARAMS), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("emitted_publish_363", path)
    mod = importlib.util.module_from_spec(spec)
    # P3V2YA7P: the emitted publisher inserts its own folder at sys.path[0] when imported (to load
    # its sibling cpv_network_resilience). That folder holds a file named publish.py, so leaving the
    # entry behind made a later `import publish` in this process load this generated publisher
    # instead of scripts/publish.py. Restore sys.path so the import leaves nothing behind.
    saved_path = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved_path
    return mod


def _ruleset(name="r", enforcement="active", target="branch", include=("~DEFAULT_BRANCH",), exclude=(), contexts=("Lint",)):
    return {
        "name": name,
        "enforcement": enforcement,
        "target": target,
        "conditions": {"ref_name": {"include": list(include), "exclude": list(exclude)}},
        "rules": [
            {"type": "required_status_checks", "parameters": {"required_status_checks": [{"context": c} for c in contexts]}},
            {"type": "deletion"},
        ],
    }


def _run(name, status="completed", conclusion="success", rid=1):
    return {"name": name, "status": status, "conclusion": conclusion, "id": rid}


# --- the required contexts -------------------------------------------------------------------
def test_active_default_branch_ruleset_contexts_are_read(emitted) -> None:
    got = emitted._contexts_from_rulesets([_ruleset(contexts=("Lint", "Test", "Validate"))], ("main",))
    assert got == ["Lint", "Test", "Validate"]


def test_contexts_of_several_rulesets_are_merged_once(emitted) -> None:
    rs = [_ruleset(name="a", contexts=("Lint", "Test")), _ruleset(name="b", contexts=("Test", "Commitlint"))]
    assert emitted._contexts_from_rulesets(rs, ("main",)) == ["Commitlint", "Lint", "Test"]


def test_evaluate_or_disabled_ruleset_does_not_count(emitted) -> None:
    rs = [_ruleset(enforcement="evaluate"), _ruleset(enforcement="disabled")]
    assert emitted._contexts_from_rulesets(rs, ("main",)) == []


def test_tag_ruleset_does_not_count(emitted) -> None:
    assert emitted._contexts_from_rulesets([_ruleset(target="tag", include=("refs/tags/v*",))], ("main",)) == []


def test_ruleset_on_another_branch_does_not_count(emitted) -> None:
    assert emitted._contexts_from_rulesets([_ruleset(include=("refs/heads/develop",))], ("main",)) == []


def test_ruleset_naming_the_default_branch_counts(emitted) -> None:
    assert emitted._contexts_from_rulesets([_ruleset(include=("refs/heads/main",))], ("main",)) == ["Lint"]


def test_ruleset_excluding_the_default_branch_does_not_count(emitted) -> None:
    rs = [_ruleset(include=("~DEFAULT_BRANCH",), exclude=("refs/heads/main",))]
    assert emitted._contexts_from_rulesets(rs, ("main",)) == []


# --- the verdict -----------------------------------------------------------------------------
def test_all_required_contexts_green_passes(emitted) -> None:
    v, _ = emitted._checks_verdict(["Lint", "Test"], [_run("Lint"), _run("Test", rid=2)], [])
    assert v == "pass"


def test_a_missing_context_is_pending_not_pass(emitted) -> None:
    v, detail = emitted._checks_verdict(["Lint", "Commitlint"], [_run("Lint")], [])
    assert v == "pending" and "Commitlint" in detail


def test_a_running_context_is_pending(emitted) -> None:
    v, _ = emitted._checks_verdict(["Lint"], [_run("Lint", status="in_progress", conclusion=None)], [])
    assert v == "pending"


@pytest.mark.parametrize("conclusion", ["failure", "cancelled", "timed_out", "action_required", "startup_failure"])
def test_a_failed_required_context_fails(emitted, conclusion) -> None:
    v, detail = emitted._checks_verdict(["Lint"], [_run("Lint", conclusion=conclusion)], [])
    assert v == "fail" and "Lint" in detail


def test_a_skipped_required_context_fails_with_an_actionable_message(emitted) -> None:
    v, detail = emitted._checks_verdict(["Commitlint"], [_run("Commitlint", conclusion="skipped")], [])
    assert v == "fail" and "skipped" in detail


def test_a_legacy_commit_status_can_satisfy_a_context(emitted) -> None:
    v, _ = emitted._checks_verdict(["ci/legacy"], [], [{"context": "ci/legacy", "state": "success"}])
    assert v == "pass"


def test_the_newest_run_of_a_context_decides(emitted) -> None:
    runs = [_run("Test", conclusion="failure", rid=1), _run("Test", conclusion="success", rid=2)]
    assert emitted._checks_verdict(["Test"], runs, [])[0] == "pass"


# --- the staging step ------------------------------------------------------------------------
class _Fakes:
    def __init__(self, verdicts):
        self.pushed: list[str] = []
        self.polls = 0
        self._verdicts = list(verdicts)

    def push(self, refspec):
        self.pushed.append(refspec)

    def fetch(self):
        self.polls += 1
        return self._verdicts.pop(0) if len(self._verdicts) > 1 else self._verdicts[0]


def _stage(emitted, fakes, contexts, timeout=100.0, clock=None):
    ticks = iter(range(0, 10_000, 5)) if clock is None else clock
    return emitted._stage_release_and_wait_for_checks(
        Path("."), "origin", "o", "r", "a" * 40, "1.2.3",
        contexts=contexts, push=fakes.push, fetch=fakes.fetch,
        sleep=lambda _s: None, now=lambda: float(next(ticks)), timeout_sec=timeout,
    )


def test_no_required_contexts_means_no_staging_push(emitted) -> None:
    f = _Fakes([([], [])])
    assert _stage(emitted, f, []) is False
    assert f.pushed == []


def test_unreadable_rulesets_leave_the_flow_unchanged(emitted) -> None:
    f = _Fakes([([], [])])
    assert _stage(emitted, f, None) is False
    assert f.pushed == []


def test_staging_waits_for_green_then_returns_true(emitted) -> None:
    f = _Fakes([([_run("Lint", status="in_progress", conclusion=None)], []), ([_run("Lint")], [])])
    assert _stage(emitted, f, ["Lint"]) is True
    assert f.pushed == ["+" + "a" * 40 + ":refs/heads/cpv-release-stage/1.2.3"]
    assert f.polls == 2


def test_a_failed_check_stops_the_release_after_the_staging_push(emitted) -> None:
    f = _Fakes([([_run("Lint", conclusion="failure")], [])])
    with pytest.raises(SystemExit) as exc:
        _stage(emitted, f, ["Lint"])
    assert exc.value.code == 1
    assert len(f.pushed) == 1


def test_a_check_that_never_appears_times_out_and_stops(emitted) -> None:
    f = _Fakes([([], [])])
    with pytest.raises(SystemExit) as exc:
        _stage(emitted, f, ["Lint"], timeout=50.0)
    assert exc.value.code == 1


# --- the bypass notice ---------------------------------------------------------------------------
def test_bypass_notice_in_push_output_is_detected(emitted) -> None:
    assert emitted._push_reports_bypass("remote: Bypassed rule violations for refs/heads/main:\n") is True
    assert emitted._push_reports_bypass("To github.com:o/r.git\n   a..b  main -> main\n") is False


# --- order of the steps and the CI trigger ----------------------------------------------------
def test_staging_comes_after_the_committed_candidate_validation_and_before_the_final_push(emitted) -> None:
    src = inspect.getsource(emitted.stage_commit_and_push)
    validate = src.index("_validate_committed_candidate(")
    staging = src.index("_stage_release_and_wait_for_checks(")
    final = src.index('"push", "--atomic"')
    assert validate < staging < final


def test_generated_ci_runs_on_the_staging_branch_and_reports_commitlint_there() -> None:
    ci = gen_ci_yml(_PARAMS)
    assert "cpv-release-stage/**" in ci
    assert "startsWith(github.ref, 'refs/heads/cpv-release-stage/')" in ci
