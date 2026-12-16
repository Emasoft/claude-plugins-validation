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
        emitted, monkeypatch, rerun_repo, capsys) -> None:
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
