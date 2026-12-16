"""Issue 313 review: the default branch is read from the remote, not assumed main or master.

A repo whose default branch is `trunk` must be refused by --prepare on that branch and
accepted by --release-reviewed there, while a branch called `main` is then an ordinary
feature branch. Real git against a real local bare remote; only GitHub calls are stubbed.
"""

from __future__ import annotations

import pytest

from tests import test_issues_299_300_301_313_canon_publish as canon
from tests.test_issues_299_300_301_313_canon_publish import _git

# Same shared fixtures as the other 313 tests: bound by plain assignment.
emitted = canon.emitted
rerun_repo = canon.rerun_repo


def _make_trunk_default(repo) -> None:
    _git(repo, "branch", "-m", "trunk")
    _git(repo, "push", "-q", "origin", "trunk")
    _git(repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/trunk")


def _prepared_release(repo) -> None:
    (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [0.1.0] - 2026-12-13\n\n- prepared\n")
    _git(repo, "add", "CHANGELOG.md")
    _git(repo, "commit", "-q", "-m", "chore: bump version to 0.1.0")
    _git(repo, "push", "-q", "origin", "trunk")


def _stub_github(emitted, monkeypatch) -> None:
    monkeypatch.setattr(emitted, "_resolve_owner_repo", lambda root: ("o", "r"))
    monkeypatch.setattr(emitted, "_ensure_gh_auth", lambda owner, repo: None)


def test_default_branch_name_comes_from_the_remote(emitted, rerun_repo) -> None:
    _make_trunk_default(rerun_repo)
    assert emitted._default_branch_names(rerun_repo, "origin") == ("trunk",)


def test_default_branch_falls_back_to_main_and_master(emitted, tmp_path) -> None:
    assert emitted._default_branch_names(tmp_path, "origin") == ("main", "master")


def test_prepare_refuses_on_a_trunk_default_branch(emitted, rerun_repo) -> None:
    _make_trunk_default(rerun_repo)
    (rerun_repo / "a.txt").write_text("changed\n")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_prepare_commit(rerun_repo, "0.3.0", False)
    assert exc.value.code == 1


def test_prepare_accepts_a_branch_named_main_when_the_default_is_trunk(emitted, rerun_repo) -> None:
    _make_trunk_default(rerun_repo)
    _git(rerun_repo, "checkout", "-q", "-b", "main")
    (rerun_repo / "a.txt").write_text("changed\n")
    emitted.stage_prepare_commit(rerun_repo, "0.3.0", False)
    assert _git(rerun_repo, "log", "-1", "--format=%s").strip() == "chore: bump version to 0.3.0"


def test_release_reviewed_works_on_a_trunk_default_branch(emitted, monkeypatch, rerun_repo) -> None:
    _stub_github(emitted, monkeypatch)
    _make_trunk_default(rerun_repo)
    _prepared_release(rerun_repo)
    assert emitted.stage_release_reviewed(rerun_repo, False) == "0.1.0"


def test_release_reviewed_refuses_main_when_the_default_is_trunk(emitted, monkeypatch, rerun_repo) -> None:
    _stub_github(emitted, monkeypatch)
    _make_trunk_default(rerun_repo)
    _prepared_release(rerun_repo)
    _git(rerun_repo, "checkout", "-q", "-b", "main")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_release_reviewed(rerun_repo, False)
    assert exc.value.code == 1


def test_a_second_prepare_on_the_same_branch_is_a_clean_no_op(emitted, rerun_repo, capsys) -> None:
    _git(rerun_repo, "checkout", "-q", "-b", "release/0.3.0")
    (rerun_repo / "a.txt").write_text("bump 0.3.0\n")
    emitted.stage_prepare_commit(rerun_repo, "0.3.0", False)
    head = _git(rerun_repo, "rev-parse", "HEAD").strip()
    capsys.readouterr()
    emitted.stage_prepare_commit(rerun_repo, "0.3.0", False)
    assert _git(rerun_repo, "rev-parse", "HEAD").strip() == head, "a second commit was made"
    assert "already prepared" in capsys.readouterr().out


def test_gate_g1_accepts_equal_versions_only_for_a_reviewed_release(emitted, tmp_path) -> None:
    root = tmp_path
    abs_publish = str((root / "scripts" / "publish.py").resolve())
    reviewed = [(1, f"python {abs_publish} --release-reviewed")]
    assert emitted._release_reviewed_in_flight(root, reviewed) is True
    assert emitted._release_reviewed_in_flight(root, [(1, "python scripts/publish.py --release-reviewed")]) is True
    # the gate run itself, a normal publish, another repo and no ancestor must not qualify
    assert (
        emitted._release_reviewed_in_flight(root, [(1, "python scripts/publish.py --gate --release-reviewed")]) is False
    )
    assert emitted._release_reviewed_in_flight(root, [(1, "python scripts/publish.py --minor")]) is False
    assert (
        emitted._release_reviewed_in_flight(root, [(1, "python /other/scripts/publish.py --release-reviewed")]) is False
    )
    assert emitted._release_reviewed_in_flight(root, []) is False


def test_g1_consults_the_reviewed_release_check_before_blocking(emitted) -> None:
    import inspect

    src = inspect.getsource(emitted.run_gate)
    assert src.index("_release_reviewed_in_flight(") < src.index("BLOCKED: Version not bumped")
