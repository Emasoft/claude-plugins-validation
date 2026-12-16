"""Issue 362: the marketplace receiver template must not push to the default branch.

Why: the live marketplace ruleset requires a pull request and the `validate`
check, and the old receiver got past both only through an admin bypass. The
template now validates locally, pushes a unique branch, opens a pull request and
enables auto-merge, so the repository's required checks decide the merge.
This covers the TEMPLATE only; the live marketplace workflow is a separate file.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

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


def _run_script(block: str) -> str:
    """The dedented shell of the step that opens the pull request."""
    start = block.index("- name: Validate, open a pull request")
    step = block[start:]
    body = step.split("run: |\n", 1)[1]
    return textwrap.dedent(body)


def test_two_receivers_commit() -> None:
    assert len(_push_blocks()) == 2


def test_no_push_to_default_branch() -> None:
    for block in _push_blocks():
        pushes = [ln.strip() for ln in block.splitlines() if "git push" in ln]
        assert pushes, "a commit step with no push"
        for ln in pushes:
            assert ln == 'git push origin "$BRANCH"', ln


def test_branch_name_is_unique_per_run() -> None:
    for block in _push_blocks():
        assert "${GITHUB_RUN_ID}" in block


def test_validates_before_the_push() -> None:
    for block in _push_blocks():
        assert block.index("SystemExit") < block.index("git push")
        assert block.index("render_readme_table.py --check") < block.index("git push")


def test_pull_request_and_visible_auto_merge_failure() -> None:
    for block in _push_blocks():
        assert "gh pr create" in block
        assert "gh pr merge" in block and "--auto" in block
        assert "::error::Auto-merge could not be enabled" in block


def test_commit_subject_does_not_skip_ci() -> None:
    for block in _push_blocks():
        assert "[skip ci]" not in block


def test_no_bypass_advice() -> None:
    text = TEMPLATE.read_text(encoding="utf-8")
    assert "must be able to bypass" not in text
    assert "grant the PAT user admin bypass" not in text


@pytest.mark.parametrize("index", [0, 1])
def test_shell_syntax(index: int, tmp_path: Path) -> None:
    script = tmp_path / "step.sh"
    script.write_text(_run_script(_push_blocks()[index]), encoding="utf-8")
    result = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def _python_heredoc(block: str) -> str:
    shell = _run_script(block)
    return shell.split("python3 - <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(
    ("entries", "version", "ok"),
    [
        ([{"name": "p", "version": "2.0.0"}], "2.0.0", True),
        ([{"name": "p", "version": "1.0.0"}], "2.0.0", False),
        ([{"name": "p", "version": "2.0.0"}, {"name": "p", "version": "2.0.0"}], "2.0.0", False),
        ([{"name": "q", "version": "2.0.0"}], "2.0.0", False),
    ],
)
def test_embedded_validation_runs(
    index: int, entries: list[dict[str, str]], version: str, ok: bool, tmp_path: Path
) -> None:
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"plugins": entries}), encoding="utf-8")
    script = tmp_path / "check.py"
    script.write_text(_python_heredoc(_push_blocks()[index]), encoding="utf-8")
    result = subprocess.run(
        [sys.executable, "-I", str(script)],
        cwd=tmp_path,
        env={"PLUGIN": "p", "VERSION": version},
        capture_output=True,
        text=True,
    )
    assert (result.returncode == 0) is ok, result.stderr


def _guard_script(block: str) -> str:
    shell = _run_script(block)
    start = shell.index("if git status --porcelain")
    return shell[start : shell.index("\nfi\n", start) + 4]


@pytest.mark.parametrize("index", [0, 1])
@pytest.mark.parametrize(("extra", "ok"), [(None, True), ("stray.txt", False)])
def test_dirty_tree_guard_runs(index: int, extra: str | None, ok: bool, tmp_path: Path) -> None:
    # The script lives OUTSIDE the repository so it is not itself an untracked file.
    repo = tmp_path / "repo"
    repo.mkdir()
    env = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
        "HOME": str(tmp_path),
        "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin",
    }

    def git(*args: str) -> None:
        subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", *args],
            cwd=repo,
            check=True,
            capture_output=True,
            env=env,
        )

    git("init", "-q")
    (repo / ".claude-plugin").mkdir()
    (repo / ".claude-plugin" / "marketplace.json").write_text("{}\n", encoding="utf-8")
    (repo / "README.md").write_text("a\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-q", "-m", "base")
    (repo / ".claude-plugin" / "marketplace.json").write_text('{"x": 1}\n', encoding="utf-8")
    (repo / "README.md").write_text("b\n", encoding="utf-8")
    if extra:
        (repo / extra).write_text("x\n", encoding="utf-8")
    git("add", ".claude-plugin/marketplace.json", "README.md")
    script = tmp_path / "guard.sh"
    script.write_text("set -euo pipefail\n" + _guard_script(_push_blocks()[index]), encoding="utf-8")
    result = subprocess.run(["bash", str(script)], cwd=repo, capture_output=True, text=True, env=env)
    assert (result.returncode == 0) is ok, result.stdout + result.stderr


def test_missing_readme_script_warns_visibly() -> None:
    for block in _push_blocks():
        assert "::warning::scripts/render_readme_table.py not found" in block
