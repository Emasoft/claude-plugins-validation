"""TRDD-AQDK6633 Acceptance box 9 of the card list (main-agent reading, re-askable).

When the no-git rule applies (no git, an empty .git, or a .git inside a
pre-install archive), the files under that .git folder are scanned as shipped
bytes like every other file on disk; with a real repository they are not in
the scan set. Today every walker drops .git by name (skillaudit
_ALWAYS_SKIP_DIRS, GitignoreFilter.walk skip_hidden, rglob _VCS_CACHE_DIR_NAMES,
taint skip_dirs, _VENDORED_DEP_DIR_PARTS via PathJudge.exempt): red cells.
The payload sits under .git/extra/, never under a real hook name, and is written
after git init so git never reads it.

Control: a real repository keeps .git out, checked by every probe. A red cell
there (trufflehog_walk) is a known gap for phase 2, never dropped.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cpv_validation_common as cvc  # noqa: E402
from _aqdk6633_fixtures import (  # noqa: E402
    ALL_PROBES,
    PROBES,
    assert_sanity,
    git,
    init_repo,
    isolated_git_env,
    make_plugin,
    make_tarball,
    pre_install_findings,
    tracked,
    write_payloads,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
_FIXTURES = (isolated_git_env,)

DOT_GIT_DIR = ".git/extra"
SHAPES = ["no_git_plain_dot_git_folder", "init_only", "empty_commit"]


def _tree(tmp_path: Path, shape: str) -> Path:
    root = make_plugin(tmp_path)
    if shape == "no_git_plain_dot_git_folder":
        # A .git folder that is not a repository (no HEAD, no objects): git cannot answer.
        write_payloads(root, DOT_GIT_DIR)
        assert cvc.gitignored_unshipped_paths(root) is None, "fixture: plain .git folder must not be a repo"
        return root
    init_repo(root)
    if shape == "empty_commit":
        git(root, "commit", "-q", "--allow-empty", "-m", "empty")
    assert tracked(root) == set()
    write_payloads(root, DOT_GIT_DIR)
    return root


@pytest.mark.parametrize("scanner", ALL_PROBES)
@pytest.mark.parametrize("shape", SHAPES)
def test_dot_git_contents_scanned_when_no_git_rule_applies(
    tmp_path: Path, isolated_git_env: None, shape: str, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _tree(tmp_path, shape)
    assert_sanity(scanner, root, monkeypatch)
    assert PROBES[scanner](root, DOT_GIT_DIR, monkeypatch), f"{scanner}: {shape}: {DOT_GIT_DIR}/ payload not reported"


def _has(files: set[str], want: str) -> bool:
    return any(f == want or f.endswith("/" + want) for f in files)


def test_archive_dot_git_contents_scanned_by_pre_install_scan(tmp_path: Path, isolated_git_env: None) -> None:
    root = make_plugin(tmp_path, manifest=False)
    init_repo(root)
    git(root, "add", "--", "src")
    git(root, "commit", "-qm", "fixture")
    write_payloads(root, DOT_GIT_DIR)
    tarball = make_tarball(root, tmp_path / "plugin.tar.gz")
    _kind, files = pre_install_findings(str(tarball), tmp_path / "sandbox")
    assert _has(files, "src/payload.sh"), f"SANITY: tracked src/ payload not reported: {sorted(files)}"
    assert _has(files, f"{DOT_GIT_DIR}/payload.sh"), "archive .git: .git/extra payload not reported"


@pytest.mark.parametrize("scanner", ALL_PROBES)
def test_real_repository_keeps_dot_git_out(
    tmp_path: Path, isolated_git_env: None, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_plugin(tmp_path)
    init_repo(root)
    git(root, "add", "--", ".claude-plugin", "src")
    git(root, "commit", "-qm", "fixture")
    write_payloads(root, DOT_GIT_DIR)
    assert_sanity(scanner, root, monkeypatch)
    assert not PROBES[scanner](root, DOT_GIT_DIR, monkeypatch), f"{scanner}: real repo {DOT_GIT_DIR}/ scanned"
