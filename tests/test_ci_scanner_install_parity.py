#!/usr/bin/env python3
"""Parity of the scanner install across the workflows that run pytest (the install-scanners composite action).

WHY: the Release workflow failed because trufflehog and hadolint were installed only in ci.yml, through an
unpinned curl-into-shell install. These checks keep every pytest job behind the shared, checksum-verified step.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parent.parent
WORKFLOWS = REPO / ".github" / "workflows"
ACTIONS = REPO / ".github" / "actions"
ACTION_FILE = ACTIONS / "install-scanners" / "action.yml"
ACTION_USES = "./.github/actions/install-scanners"
PIPE_CURL_INTO_SHELL = re.compile(r"\bcurl\b[^|]*\|\s*(?:sh|bash)\b")
# The only pytest job allowed without the scanner install: the Windows job (the action downloads Linux binaries)
# runs one file that starts no real scanner. Matched on the exact command, so widening that job fails this test.
SCANNER_FREE_JOBS = {
    ("ci.yml", "windows-path-hardening"): [
        "uv run --no-project --python 3.12 --with pytest==9.0.3 python -m pytest "
        "tests/test_hd4aniv5_planted_scanners.py -q -p no:cacheprovider"
    ],
}


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _runs_pytest(step: dict) -> bool:
    run = step.get("run")
    return isinstance(run, str) and "pytest" in run


def _joined_lines(text: str) -> list[str]:
    # A backslash-newline continues one shell command, so join it before matching: "curl ... \" then "| sh" is one pipe.
    return re.sub(r"\\\n[ \t]*", " ", text).splitlines()


def _curl_pipes_into_shell(text: str) -> list[str]:
    return [line for line in _joined_lines(text) if PIPE_CURL_INTO_SHELL.search(line)]


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml", "serial-suite.yml"])
def test_pytest_jobs_install_scanners_first(workflow: str) -> None:
    doc = _load(WORKFLOWS / workflow)
    pytest_jobs = {
        job_id: job.get("steps", [])
        for job_id, job in doc["jobs"].items()
        if any(_runs_pytest(step) for step in job.get("steps", []))
    }
    assert pytest_jobs, f"{workflow}: control failed, no job runs pytest, so the check would pass vacuously"
    for job_id, steps in pytest_jobs.items():
        if [step["run"] for step in steps if _runs_pytest(step)] == SCANNER_FREE_JOBS.get((workflow, job_id)):
            continue
        first_pytest = next(i for i, step in enumerate(steps) if _runs_pytest(step))
        installs = [i for i, step in enumerate(steps) if step.get("uses") == ACTION_USES]
        assert installs and installs[0] < first_pytest, (
            f"{workflow} job {job_id!r} runs pytest at step {first_pytest} without an earlier "
            f"{ACTION_USES} step, so trufflehog and hadolint would be missing there"
        )


def test_no_workflow_or_action_pipes_curl_into_a_shell() -> None:
    # Positive control: the detector must catch the old install split by a backslash, or a clean scan proves nothing.
    old_install = (
        "          curl -sSfL https://raw.githubusercontent.com/trufflesecurity/trufflehog/main/scripts/install.sh \\\n"
        '            | sh -s -- -b "$HOME/.local/bin"\n'
    )
    assert _curl_pipes_into_shell(old_install), "control failed: the detector missed a curl pipe split by a backslash"
    scanned = sorted(
        [*WORKFLOWS.glob("*.yml"), *WORKFLOWS.glob("*.yaml"), *ACTIONS.rglob("*.yml"), *ACTIONS.rglob("*.yaml")]
    )
    assert scanned, "control failed: no workflow or action file found to scan"
    offenders: dict[str, list[str]] = {}
    for path in scanned:
        hits = _curl_pipes_into_shell(path.read_text(encoding="utf-8"))
        if hits:
            offenders[str(path.relative_to(REPO))] = hits
    assert not offenders, f"curl piped into sh or bash found (unpinned install): {offenders}"


def test_action_checks_pinned_sha256_before_use() -> None:
    step = _load(ACTION_FILE)["runs"]["steps"][0]
    env = step["env"]
    code = [line.strip() for line in step["run"].splitlines()]
    code = [line for line in code if line and not line.startswith("#")]
    for var, use_prefix in (("TRUFFLEHOG_SHA256", "tar "), ("HADOLINT_SHA256", "install -m")):
        digest = str(env.get(var, ""))
        assert re.fullmatch(r"[0-9a-fA-F]{64}", digest), f"{var} must be 64 hex chars, got {len(digest)} chars"
        checks = [i for i, line in enumerate(code) if "sha256sum -c" in line and var in line]
        uses = [i for i, line in enumerate(code) if line.startswith(use_prefix)]
        assert checks, f"no `sha256sum -c` line checks the file pinned by {var}"
        assert uses, f"no `{use_prefix}` line uses the file pinned by {var}"
        assert checks[0] < uses[0], f"the {var} check comes after the `{use_prefix}` line that uses the file"
