"""Issue 283: the generated publisher binds the push to the release commit."""

from __future__ import annotations

import pytest

# Fixtures and helpers are reused from the canon publish test module on purpose:
# one definition of the emitted publish.py and of the rerun repository. The fixtures
# are bound by plain assignment so pytest finds them and no import is shadowed by a
# test argument of the same name.
from tests import test_issues_299_300_301_313_canon_publish as canon
from tests.test_issues_299_300_301_313_canon_publish import _git, _stub_stage14

emitted = canon.emitted
rerun_repo = canon.rerun_repo


# -- #283: the push is bound to the release commit ------------------------------------


def test_snapshot_problem_names_a_dirty_tracked_file_and_a_moved_tag(emitted, rerun_repo) -> None:
    sha = emitted.run_program("git", ["rev-parse", "HEAD"], cwd=rerun_repo, capture=True).stdout.strip()
    assert emitted._release_snapshot_problem(rerun_repo, sha, []) == ""
    (rerun_repo / "b.txt").write_text("changed after validation\n")
    problem = emitted._release_snapshot_problem(rerun_repo, sha, [])
    assert "tracked files differ" in problem and "b.txt" in problem
    assert "changed after validation" not in problem  # paths only, never contents
    _git(rerun_repo, "checkout", "--", "b.txt")
    assert emitted._release_snapshot_problem(rerun_repo, sha, []) == ""
    assert "does not resolve" in emitted._release_snapshot_problem(rerun_repo, sha, ["v0.2.0"])
    assert "HEAD moved" in emitted._release_snapshot_problem(rerun_repo, "0" * 40, [])


def test_stage14_refuses_to_push_when_a_tracked_file_changes_after_the_commit(
    emitted, monkeypatch, rerun_repo, capsys
) -> None:
    _stub_stage14(emitted, monkeypatch)
    pushed: list[object] = []
    monkeypatch.setattr(emitted, "git_with_retry", lambda *a, **kw: pushed.append(a))
    real = emitted._ensure_tag_at_head

    def tag_then_dirty(root, name, msg):
        ok = real(root, name, msg)
        (root / "a.txt").write_text("mutated by a hook\n")
        return ok

    monkeypatch.setattr(emitted, "_ensure_tag_at_head", tag_then_dirty)
    (rerun_repo / "a.txt").write_text("bump 0.4.0\n")
    _git(rerun_repo, "add", "a.txt")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_commit_and_push(rerun_repo, "0.4.0", False)
    assert exc.value.code == 1
    assert pushed == []
    assert "boundary: before push" in capsys.readouterr().out


def test_pinned_refs_use_object_ids_and_refuse_when_they_cannot_be_built(emitted, rerun_repo) -> None:
    sha = emitted.run_program("git", ["rev-parse", "HEAD"], cwd=rerun_repo, capture=True).stdout.strip()
    branch = _git(rerun_repo, "symbolic-ref", "--short", "HEAD").strip()
    _git(rerun_repo, "tag", "-a", "v9.9.9", "-m", "x")
    tag_obj = _git(rerun_repo, "rev-parse", "refs/tags/v9.9.9").strip()
    assert emitted._pinned_push_refs(rerun_repo, sha, ["v9.9.9"]) == [
        f"{sha}:refs/heads/{branch}",
        f"{tag_obj}:refs/tags/v9.9.9",
    ]
    assert emitted._pinned_push_refs(rerun_repo, sha, ["v0.0.0-missing"]) is None
    _git(rerun_repo, "checkout", "-q", "--detach")
    assert emitted._pinned_push_refs(rerun_repo, sha, []) is None


def test_a_head_that_moves_after_the_check_cannot_change_what_is_pushed(emitted, rerun_repo) -> None:
    sha = emitted.run_program("git", ["rev-parse", "HEAD"], cwd=rerun_repo, capture=True).stdout.strip()
    branch = _git(rerun_repo, "symbolic-ref", "--short", "HEAD").strip()
    refs = emitted._pinned_push_refs(rerun_repo, sha, [])
    assert refs is not None
    (rerun_repo / "a.txt").write_text("a later commit that must not be published\n")
    _git(rerun_repo, "add", "a.txt")
    _git(rerun_repo, "commit", "-q", "-m", "later commit")
    _git(rerun_repo, "push", "--atomic", "origin", *refs)
    remote_tip = _git(rerun_repo, "ls-remote", "origin", f"refs/heads/{branch}").split()[0]
    assert remote_tip == sha
    assert _git(rerun_repo, "rev-parse", "HEAD").strip() != sha


def test_stage14_pushes_object_ids_not_head(emitted, monkeypatch, rerun_repo) -> None:
    _stub_stage14(emitted, monkeypatch)
    argvs: list[list[str]] = []

    def capture(argv, **_kw):
        argvs.append(list(argv))
        from types import SimpleNamespace

        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(emitted, "git_with_retry", capture)
    (rerun_repo / "a.txt").write_text("bump 0.4.0\n")
    _git(rerun_repo, "add", "a.txt")
    emitted.stage_commit_and_push(rerun_repo, "0.4.0", False)
    push = next(a for a in argvs if "push" in a)
    assert "HEAD" not in push and "v0.4.0" not in push
    assert any(":refs/heads/" in r for r in push) and any(":refs/tags/v0.4.0" in r for r in push)


def test_a_commit_hook_that_changes_the_index_stops_the_release_before_tagging(
    emitted, monkeypatch, rerun_repo, capsys
) -> None:
    _stub_stage14(emitted, monkeypatch)
    pushed: list[object] = []
    monkeypatch.setattr(emitted, "git_with_retry", lambda *a, **kw: pushed.append(a))
    # A global core.hooksPath would hide this repository's own hooks folder: pin it locally.
    _git(rerun_repo, "config", "core.hooksPath", str(rerun_repo / ".git" / "hooks"))
    hook = rerun_repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\necho injected > injected_by_hook.txt\ngit add injected_by_hook.txt\n")
    hook.chmod(0o755)
    (rerun_repo / "a.txt").write_text("bump 0.4.0\n")
    _git(rerun_repo, "add", "a.txt")
    with pytest.raises(SystemExit) as exc:
        emitted.stage_commit_and_push(rerun_repo, "0.4.0", False)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert "boundary: commit" in out and "injected_by_hook.txt" in out
    assert "injected" not in out.replace("injected_by_hook.txt", "")  # paths only, never contents
    assert not emitted._local_tag_exists(rerun_repo, "v0.4.0")
    assert pushed == []


def test_a_clean_commit_passes_the_commit_boundary_and_pushes(emitted, monkeypatch, rerun_repo) -> None:
    _stub_stage14(emitted, monkeypatch)
    argvs: list[list[str]] = []

    def capture(argv, **_kw):
        argvs.append(list(argv))
        from types import SimpleNamespace

        return SimpleNamespace(stdout="", stderr="", returncode=0)

    monkeypatch.setattr(emitted, "git_with_retry", capture)
    (rerun_repo / "a.txt").write_text("bump 0.4.0\n")
    _git(rerun_repo, "add", "a.txt")
    emitted.stage_commit_and_push(rerun_repo, "0.4.0", False)
    assert any("push" in a for a in argvs)
    assert emitted._local_tag_exists(rerun_repo, "v0.4.0")
