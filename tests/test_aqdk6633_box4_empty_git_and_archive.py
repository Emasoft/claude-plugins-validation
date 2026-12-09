"""TRDD-AQDK6633 Acceptance box 4.

An empty .git (no commit, or no tracked file) and a .git inside an archive the
pre-install scan unpacks behave like no git: a gitignored, untracked file with a
payload is reported. Three empty-.git shapes: bare git init, files staged but
never committed (index non-empty, no HEAD), and a commit with no tracked file.
Today git answers in all three, so the scanners skip the gitignored file: red.

The archive case runs the pre-install scan in-process on a LOOSE target
(_fetch_target + _run_scan -> native skillaudit). The plugin-kind path launches
validate_plugin in a subprocess and is not covered here. The local-folder
control keeps repository scope (owner decision), so its cell is green.
"""

from __future__ import annotations

import shutil
import subprocess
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
    make_tarball,
    pre_install_findings,
    tracked,
    write_payloads,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
_FIXTURES = (isolated_git_env,)

SHAPES = ["init_only", "staged_no_commit", "empty_commit"]


def _empty_git_tree(tmp_path: Path, shape: str) -> Path:
    root = make_plugin(tmp_path)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "hidden")
    init_repo(root)
    if shape == "staged_no_commit":
        git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
        head = subprocess.run(["git", "rev-parse", "--verify", "-q", "HEAD"], cwd=root, capture_output=True)
        assert head.returncode != 0, "fixture: staged_no_commit must have no HEAD"
    elif shape == "empty_commit":
        git(root, "commit", "-q", "--allow-empty", "-m", "empty")
        assert tracked(root) == set(), "fixture: empty_commit must track nothing"
    else:
        assert tracked(root) == set()
    return root


@pytest.mark.parametrize("scanner", ALL_PROBES)
@pytest.mark.parametrize("shape", SHAPES)
def test_empty_git_gitignored_payload_is_reported(
    tmp_path: Path, isolated_git_env: None, shape: str, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _empty_git_tree(tmp_path, shape)
    assert_sanity(scanner, root, monkeypatch)
    assert PROBES[scanner](root, "hidden", monkeypatch), f"{scanner}: {shape} .git, gitignored hidden/ not reported"


def _real_repo_loose(tmp_path: Path) -> Path:
    """Real repository (commit + tracked src/), gitignored untracked hidden/,
    no plugin manifest so the pre-install scan treats it as a loose target."""
    root = make_plugin(tmp_path, manifest=False)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "hidden")
    init_repo(root)
    git(root, "add", "--", ".gitignore", "src")
    git(root, "commit", "-qm", "fixture")
    assert "hidden/payload.sh" not in tracked(root)
    return root


def _has(files: set[str], want: str) -> bool:
    return any(f == want or f.endswith("/" + want) for f in files)


def test_archive_git_is_treated_as_absent_by_pre_install_scan(tmp_path: Path, isolated_git_env: None) -> None:
    root = _real_repo_loose(tmp_path)
    tarball = make_tarball(root, tmp_path / "plugin.tar.gz")
    _kind, files = pre_install_findings(str(tarball), tmp_path / "sandbox")
    assert _has(files, "src/payload.sh"), f"SANITY: tracked src/ payload not reported: {sorted(files)}"
    assert _has(files, "hidden/payload.sh"), "archive .git: gitignored hidden/ payload not reported"


def test_local_folder_keeps_repository_scope_in_pre_install_scan(tmp_path: Path, isolated_git_env: None) -> None:
    root = _real_repo_loose(tmp_path)
    _kind, files = pre_install_findings(str(root), tmp_path / "sandbox")
    assert _has(files, "src/payload.sh"), f"SANITY: tracked src/ payload not reported: {sorted(files)}"
    assert not _has(files, "hidden/payload.sh"), "local folder: untracked gitignored hidden/ was scanned"


def test_archive_without_git_reports_gitignored_payload(tmp_path: Path, isolated_git_env: None) -> None:
    """Discriminating twin of the archive test: the same loose tree with no .git.
    Shows that pre_install_findings CAN report hidden/payload.sh, so the archive
    test is red because of the archived .git, not because of the harness."""
    root = make_plugin(tmp_path, manifest=False)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "hidden")
    tarball = make_tarball(root, tmp_path / "plugin.tar.gz")
    _kind, files = pre_install_findings(str(tarball), tmp_path / "sandbox")
    assert _has(files, "src/payload.sh"), f"SANITY: src/ payload not reported: {sorted(files)}"
    assert _has(files, "hidden/payload.sh"), "archive without .git: gitignored hidden/ payload not reported"
