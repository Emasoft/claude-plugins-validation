"""TRDD-AQDK6633 Acceptance box 2 (real repository).

A tracked file with a payload inside node_modules/ or vendor/ must be reported
by every scanner (skillaudit, CPV own rules, the taint scanner, the manifest
searches, the external-scanner post-filter, trufflehog); an untracked file there
is not scanned. Name-based skips (skillaudit _ALWAYS_SKIP_DIRS, the taint
skip_dirs set, _VENDORED_DEP_DIR_PARTS / _is_vendored_dep_path, PathJudge.exempt)
drop the tracked file today: those cells are red by design.

The fixture does NOT gitignore the vendored folder for the tracked case, so
the red cells isolate the name-based skip (box 1 covers gitignore pruning).
Two untracked controls, both over every probe: gitignored (green today) and not
ignored. Per the card STATE the name-skip applies only to untracked files, so
the not-ignored one must stay out of every scan set; the cells that scan it
today (own_rules, dangerous_files, script_permissions, external_predicate,
trufflehog_walk) are intended red.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _aqdk6633_fixtures import (  # noqa: E402
    ALL_PROBES,
    PROBES,
    assert_sanity,
    git,
    init_repo,
    isolated_git_env,
    make_plugin,
    tracked,
    write_payloads,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
_FIXTURES = (isolated_git_env,)

VENDORED = ["node_modules/dep", "vendor/lib"]


def _repo(tmp_path: Path, vendored: str, *, track: bool, ignore: bool) -> Path:
    root = make_plugin(tmp_path)
    top = vendored.split("/")[0]
    (root / ".gitignore").write_text(f"{top}/\n" if ignore else "# none\n", encoding="utf-8")
    write_payloads(root, vendored)
    init_repo(root)
    git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
    if track:
        git(root, "add", "--", vendored)
    git(root, "commit", "-qm", "fixture")
    assert (f"{vendored}/payload.sh" in tracked(root)) is track
    return root


@pytest.mark.parametrize("scanner", ALL_PROBES)
@pytest.mark.parametrize("vendored", VENDORED)
def test_tracked_vendored_payload_is_reported(
    tmp_path: Path, isolated_git_env: None, vendored: str, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, vendored, track=True, ignore=False)
    assert_sanity(scanner, root, monkeypatch)
    assert PROBES[scanner](root, vendored, monkeypatch), f"{scanner}: tracked {vendored}/ payload not reported"


@pytest.mark.parametrize("scanner", ALL_PROBES)
@pytest.mark.parametrize("vendored", VENDORED)
def test_untracked_gitignored_vendored_payload_stays_out(
    tmp_path: Path, isolated_git_env: None, vendored: str, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, vendored, track=False, ignore=True)
    assert_sanity(scanner, root, monkeypatch)
    assert not PROBES[scanner](root, vendored, monkeypatch), f"{scanner}: untracked gitignored {vendored}/ scanned"


@pytest.mark.parametrize("scanner", ALL_PROBES)
@pytest.mark.parametrize("vendored", VENDORED)
def test_untracked_not_ignored_vendored_payload_stays_out(
    tmp_path: Path, isolated_git_env: None, vendored: str, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path, vendored, track=False, ignore=False)
    assert_sanity(scanner, root, monkeypatch)
    assert not PROBES[scanner](root, vendored, monkeypatch), f"{scanner}: untracked {vendored}/ scanned"
