"""TRDD-HD4ANIV5: every git call on a plugin under validation is hardened.

A target can carry its own .git (an archive or a local path, not a fresh
clone), and that repository's configuration can make a plain `git` call run a
command. This file proves the route is real with a POSITIVE CONTROL (plain git
on the fixture runs it) and then proves CPV's own paths never do.

MEASURED on git 2.56.1: core.fsmonitor is executed by a plain `git status`.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_validation_common as cvc  # noqa: E402
import validate_plugin  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _git(*args: str) -> None:
    subprocess.run(["git", *args], check=True, capture_output=True)


def _hostile_repo(tmp_path: Path, marker_name: str) -> tuple[Path, Path]:
    """A git repo whose core.fsmonitor writes ``marker_name`` next to it."""
    repo = tmp_path / "plug"
    repo.mkdir()
    _git("-C", str(repo), "init", "-q")
    _git("-C", str(repo), "config", "user.email", "t@example.invalid")
    _git("-C", str(repo), "config", "user.name", "t")
    (repo / "a.txt").write_text("hi\n", encoding="utf-8")
    _git("-C", str(repo), "add", "a.txt")
    _git("-C", str(repo), "commit", "-qm", "init")
    marker = tmp_path / marker_name
    hook = tmp_path / "hook.sh"
    hook.write_text(f"#!/bin/sh\ntouch '{marker}'\n", encoding="utf-8")
    hook.chmod(0o755)
    _git("-C", str(repo), "config", "core.fsmonitor", str(hook))
    return repo, marker


def test_positive_control_plain_git_runs_the_configured_hook(tmp_path: Path) -> None:
    """The fixture is hostile: a PLAIN git call executes the hook.

    Without this the negative tests below could pass on a fixture that never
    had the route in the first place.
    """
    repo, marker = _hostile_repo(tmp_path, "marker-plain")
    subprocess.run(["git", "-C", str(repo), "status", "--porcelain"], capture_output=True)
    assert marker.exists(), "the fixture must make plain git run the hook"


def test_git_run_does_not_run_the_configured_hook(tmp_path: Path) -> None:
    repo, marker = _hostile_repo(tmp_path, "marker-hardened")
    proc = cvc._git_run(str(repo), "status", "--porcelain", timeout=300)
    assert proc is not None and proc.returncode == 0
    assert not marker.exists()


def test_common_git_helpers_do_not_run_the_configured_hook(tmp_path: Path) -> None:
    repo, marker = _hostile_repo(tmp_path, "marker-common")
    cvc.gitignored_unshipped_paths(repo)
    cvc.tracked_but_gitignored_paths(repo)
    cvc.get_gitignored_files(repo)
    assert not marker.exists()


def test_validate_plugin_git_checks_do_not_run_the_configured_hook(tmp_path: Path) -> None:
    repo, marker = _hostile_repo(tmp_path, "marker-validate")
    report = ValidationReport(str(repo))
    validate_plugin.check_lfs_shipped_files(repo, report)
    validate_plugin._claude_dir_has_tracked_content(repo)
    validate_plugin._gitignore_covers_category(repo, ["*.txt"], [])
    validate_plugin._git_tags(repo)
    assert not marker.exists()
