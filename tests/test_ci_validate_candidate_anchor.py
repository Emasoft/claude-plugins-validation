"""Guard the PR-only release-candidate anchor in the strict plugin validation step.

WHY: the strict "Run plugin validation (strict)" step in the validate job failed on EVERY
pull request. The version under review is unreleased, so no GitHub manifest exists for it and
the GitHub-manifest integrity check cannot pass. The fix anchors that check to the committed
.plugin-self-hashes.json of the candidate itself, bound to the exact HEAD commit, and only when
the event is pull_request. Push and tag runs keep the GitHub-manifest check, so the anchor must
never be exported in release.yml, and no skip flag may appear in the step.
"""

from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
CI_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "release.yml"
JOB_NAME = "validate"
STEP_NAME = "Run plugin validation (strict)"
IF_LINE = 'if [ "${GITHUB_EVENT_NAME}" = "pull_request" ]; then'
EXPORT_MARKER = "PLUGIN_INTEGRITY_RELEASE_CANDIDATE="
VALIDATE_MARKER = "validate_plugin.py . --verbose --strict"


def _step_run_text() -> str:
    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    steps = workflow["jobs"][JOB_NAME]["steps"]
    matches = [step for step in steps if step.get("name") == STEP_NAME]
    assert len(matches) == 1, "expected exactly one step named " + repr(STEP_NAME)
    return matches[0]["run"]


def _find_line(lines: list[str], needle: str) -> int:
    hits = [index for index, line in enumerate(lines) if needle in line]
    assert len(hits) == 1, "expected exactly one line containing " + repr(needle)
    return hits[0]


def test_anchor_guarded_by_pull_request_if():
    lines = [line.strip() for line in _step_run_text().splitlines()]
    assert IF_LINE in lines


def test_export_sits_between_if_and_its_fi():
    lines = _step_run_text().splitlines()
    if_index = _find_line(lines, IF_LINE)
    export_index = _find_line(lines, EXPORT_MARKER)
    fi_index = next(
        index for index in range(if_index + 1, len(lines)) if lines[index].strip() == "fi"
    )
    assert if_index < export_index < fi_index


def test_anchor_built_from_manifest_hash_and_head_commit():
    text = _step_run_text()
    assert "sha256sum .plugin-self-hashes.json" in text
    assert "git rev-parse --verify 'HEAD^{commit}'" in text


def test_no_skip_flag_in_validation_step():
    text = _step_run_text()
    assert "PLUGIN_SKIP_GITHUB_INTEGRITY" not in text
    assert "CPV_SKIP_GITHUB_INTEGRITY" not in text


def test_export_precedes_validator_call():
    lines = _step_run_text().splitlines()
    export_index = _find_line(lines, EXPORT_MARKER)
    validate_index = _find_line(lines, VALIDATE_MARKER)
    assert export_index < validate_index


def test_release_workflow_never_exports_anchor():
    text = RELEASE_WORKFLOW.read_text(encoding="utf-8")
    assert "PLUGIN_INTEGRITY_RELEASE_CANDIDATE" not in text
