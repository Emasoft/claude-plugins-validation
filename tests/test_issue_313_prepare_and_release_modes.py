"""Issue 313: the generated publisher's --prepare and --release-reviewed modes.

Real git against a real local bare remote; only the GitHub calls are stubbed. Each
mode has a refusal case and a success case, so a test can fail on either side.
"""

from __future__ import annotations

import importlib
import shutil

import pytest

from tests import test_issues_299_300_301_313_canon_publish as canon
from tests.test_issues_299_300_301_313_canon_publish import _git

# Imported after canon, which puts scripts/ on sys.path (an import statement here would be
# sorted above it by ruff and fail).
_generator = importlib.import_module("generate_plugin_repo")

# Same shared fixtures as the 283 test: bound by plain assignment, see that file.
emitted = canon.emitted
rerun_repo = canon.rerun_repo


def _branch(repo) -> str:
    return _git(repo, "symbolic-ref", "--short", "HEAD").strip()


def _remote_tags(repo) -> list[str]:
    return _git(repo, "ls-remote", "--tags", "origin").split()


def _stub_github(emitted, monkeypatch) -> None:
    monkeypatch.setattr(emitted, "_resolve_owner_repo", lambda root: ("o", "r"))
    monkeypatch.setattr(emitted, "_ensure_gh_auth", lambda owner, repo: None)


def _push_prepared_release(repo) -> None:
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0] - 2026-12-13\n\n- prepared\n")
    _git(repo, "add", "CHANGELOG.md")
    _git(repo, "commit", "-q", "-m", "chore: bump version to 0.1.0")
    _git(repo, "push", "-q", "origin", "HEAD")


def test_prepare_refuses_on_the_default_branch(emitted, rerun_repo) -> None:
    (rerun_repo / "a.txt").write_text("changed\n")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_prepare_commit(rerun_repo, "0.3.0", False)
    assert exc.value.code == 1
    assert "bump version to 0.3.0" not in _git(rerun_repo, "log", "-1", "--format=%s")


def test_prepare_commits_once_on_a_feature_branch_and_pushes_nothing(emitted, rerun_repo) -> None:
    _git(rerun_repo, "checkout", "-q", "-b", "release/0.3.0")
    (rerun_repo / "a.txt").write_text("bump 0.3.0\n")
    emitted.stage_prepare_commit(rerun_repo, "0.3.0", False)
    assert _git(rerun_repo, "log", "-1", "--format=%s").strip() == "chore: bump version to 0.3.0"
    assert not emitted._local_tag_exists(rerun_repo, "v0.3.0")
    assert _remote_tags(rerun_repo) == []
    assert _git(rerun_repo, "ls-remote", "--heads", "origin", "release/0.3.0").strip() == ""


def test_release_reviewed_refuses_when_head_is_not_the_remote_tip(emitted, monkeypatch, rerun_repo) -> None:
    _stub_github(emitted, monkeypatch)
    # rerun_repo holds two local commits that were never pushed: HEAD is ahead of the remote tip.
    with pytest.raises(SystemExit) as exc:
        emitted.stage_release_reviewed(rerun_repo, False)
    assert exc.value.code == 1
    assert _remote_tags(rerun_repo) == []


def test_release_reviewed_refuses_a_feature_branch(emitted, monkeypatch, rerun_repo) -> None:
    _stub_github(emitted, monkeypatch)
    _git(rerun_repo, "checkout", "-q", "-b", "feature/x")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_release_reviewed(rerun_repo, False)
    assert exc.value.code == 1


def test_release_reviewed_refuses_a_version_already_released(emitted, monkeypatch, rerun_repo, capsys) -> None:
    _stub_github(emitted, monkeypatch)
    (rerun_repo / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0] - 2026-12-13\n\n- prepared\n")
    _git(rerun_repo, "add", "CHANGELOG.md")
    _git(rerun_repo, "commit", "-q", "-m", "chore: bump version to 0.1.0")
    _git(rerun_repo, "push", "-q", "origin", "HEAD")
    _git(rerun_repo, "tag", "-a", "v0.1.0", "-m", "x")
    _git(rerun_repo, "push", "-q", "origin", "v0.1.0")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_release_reviewed(rerun_repo, False)
    assert exc.value.code == 1
    assert "already on" in capsys.readouterr().out


def test_release_reviewed_refuses_a_tip_with_no_changelog_section(emitted, monkeypatch, rerun_repo) -> None:
    _stub_github(emitted, monkeypatch)
    _git(rerun_repo, "push", "-q", "origin", "HEAD")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_release_reviewed(rerun_repo, False)
    assert exc.value.code == 1
    assert _remote_tags(rerun_repo) == []


def test_release_reviewed_tags_the_merged_commit_and_pushes_only_tags(emitted, monkeypatch, rerun_repo) -> None:
    _stub_github(emitted, monkeypatch)
    validated: list[str] = []
    # The remote validator itself is covered by test_issue_283_validate_committed_candidate.py.
    monkeypatch.setattr(emitted, "_validate_committed_candidate", lambda root, sha: validated.append(sha) or 0)
    _push_prepared_release(rerun_repo)
    head_before = _git(rerun_repo, "rev-parse", "HEAD").strip()
    released = emitted.stage_release_reviewed(rerun_repo, False)
    assert released == "0.1.0"
    assert validated == [head_before], "the tagged commit was not the validated one"
    assert _git(rerun_repo, "rev-parse", "HEAD").strip() == head_before, "a new commit was made"
    tags = _remote_tags(rerun_repo)
    assert any(t.endswith("refs/tags/v0.1.0") for t in tags)
    assert any(t.endswith("refs/tags/p--v0.1.0") for t in tags)
    for name in ("v0.1.0", "p--v0.1.0"):
        local = _git(rerun_repo, "rev-parse", f"{name}^{{commit}}").strip()
        assert local == head_before


def test_release_reviewed_stops_before_tagging_when_the_commit_fails_validation(
    emitted, monkeypatch, rerun_repo
) -> None:
    _stub_github(emitted, monkeypatch)
    monkeypatch.setattr(emitted, "_validate_committed_candidate", lambda root, sha: 1)
    _push_prepared_release(rerun_repo)
    with pytest.raises(SystemExit) as exc:
        emitted.stage_release_reviewed(rerun_repo, False)
    assert exc.value.code == 1
    assert not emitted._local_tag_exists(rerun_repo, "v0.1.0")
    assert not emitted._local_tag_exists(rerun_repo, "p--v0.1.0")
    assert _remote_tags(rerun_repo) == []


def test_the_two_modes_exclude_each_other(emitted, monkeypatch, rerun_repo) -> None:
    monkeypatch.chdir(rerun_repo)
    monkeypatch.setattr("sys.argv", ["publish.py", "--prepare", "--release-reviewed"])
    assert emitted.main() == 1


# The gate stages --prepare runs before the bump. Each needs tools or network (ruff, the plugin
# test suite, uvx CPV, GitHub), and none of them decides whether a second --prepare commits.
_PREPARE_GATE_STAGES = (
    "stage_bypass_guard",
    "stage_lint",
    "stage_tests",
    "stage_validate",
    "stage_secret_scan",
    "stage_fork_parity",
    "stage_ci_preflight",
    "stage_marketplace_registration",
    "stage_consistency",
)


@pytest.mark.skipif(
    shutil.which("git-cliff") is None,
    reason="git-cliff is not installed: the double --prepare check needs the real changelog step",
)
def test_a_second_prepare_adds_no_second_bump_commit(emitted, monkeypatch, tmp_path) -> None:
    """Issue 313: --prepare run twice on a feature branch leaves ONE bump commit.

    Real git, real git-cliff and the generated cliff.toml: before the skip rule
    `^chore: bump version to [0-9]` the second changelog listed the first bump commit,
    so the staged diff was never empty and every rerun committed again.
    """
    # tests/conftest.py already points GIT_CONFIG_GLOBAL at a throwaway file (maintenance.auto=false);
    # overriding it brings back the git maintenance race. Only the system config is cut off here.
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("CPV_PUBLISH_REMOTE", raising=False)
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "t")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "t@example.com")
    bare = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(bare))
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".claude-plugin").mkdir()
    (repo / ".claude-plugin" / "plugin.json").write_text('{"name": "p", "version": "0.1.0"}\n')
    (repo / "pyproject.toml").write_text('[project]\nname = "p"\nversion = "0.1.0"\n')
    params = _generator.PluginParams(
        name="p",
        description="d",
        author="a",
        author_email="a@example.com",
        license="MIT",
        python_version="3.12",
        github_owner="o",
        marketplace="m",
        version="0.1.0",
    )
    (repo / "cliff.toml").write_text(_generator.gen_cliff_toml(params), encoding="utf-8")
    # The release notes go to reports_dev/, which a generated plugin repo ignores.
    (repo / ".gitignore").write_text("reports_dev/\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat: initial")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "HEAD")
    _git(repo, "checkout", "-q", "-b", "release/0.2.0")
    for stage in _PREPARE_GATE_STAGES:
        monkeypatch.setattr(emitted, stage, lambda *args, **kwargs: None)
    monkeypatch.chdir(repo)
    monkeypatch.setattr("sys.argv", ["publish.py", "--prepare", "--minor"])

    assert emitted.main() == 0
    assert emitted.main() == 0

    subjects = _git(repo, "log", "--format=%s").splitlines()
    assert subjects.count("chore: bump version to 0.2.0") == 1, subjects
    assert _git(repo, "status", "--porcelain") == ""
    assert _remote_tags(repo) == []
