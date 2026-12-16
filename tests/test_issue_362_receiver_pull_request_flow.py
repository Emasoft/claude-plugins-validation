"""Issue 362: the marketplace receiver workflow must not push to the default branch.

Why: the live marketplace ruleset requires a pull request and the `validate`
check, and the old receiver got past both only through an admin bypass. The
template now validates locally, pushes a branch, opens a pull request and
enables auto-merge, so the repository's required checks decide the merge.
"""

from __future__ import annotations

import re
from pathlib import Path

TEMPLATE = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "cpv-setup-marketplace-auto-notification"
    / "references"
    / "receiver-workflow-template.md"
)


def _push_blocks() -> list[str]:
    text = TEMPLATE.read_text(encoding="utf-8")
    fences = re.findall(r"```yaml\n(.*?)\n```", text, re.S)
    return [f for f in fences if "git commit" in f]

def test_two_receivers_commit() -> None:
    assert len(_push_blocks()) == 2


def test_no_push_to_default_branch() -> None:
    for block in _push_blocks():
        pushes = [ln.strip() for ln in block.splitlines() if "git push" in ln]
        assert pushes, "a commit step with no push"
        for ln in pushes:
            assert 'origin "$BRANCH"' in ln, ln
            assert "--force-with-lease" in ln, ln


def test_validates_before_the_push() -> None:
    for block in _push_blocks():
        assert block.index("SystemExit") < block.index("git push")


def test_pull_request_and_auto_merge() -> None:
    for block in _push_blocks():
        assert "gh pr create" in block
        assert "gh pr merge" in block and "--auto" in block
        assert "cpv-marketplace-update/" in block


def test_commit_subject_does_not_skip_ci() -> None:
    for block in _push_blocks():
        assert "[skip ci]" not in block


def test_no_bypass_advice() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "must be able to bypass" not in text
    assert "grant the PAT user admin bypass" not in text
