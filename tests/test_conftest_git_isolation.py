"""The suite must not run the developer's global git hooks on its temporary repositories.

Two releases were blocked by a `git commit` in a temporary repository; the global
pre-commit hook is the likely, not proven, cause (timeouts in one, an exit 1 in the other; see tests/conftest.py).
The suite also turns off automatic git maintenance, whose maintenance.lock vanished while tests copied or archived a repository.
"""

from __future__ import annotations

import subprocess
from pathlib import Path


def test_a_fresh_temporary_repo_sees_no_global_hooks_path(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)
    found = subprocess.run(
        ["git", "-C", str(tmp_path), "config", "--get", "core.hooksPath"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert found.returncode == 1, f"a hooks path reaches temporary repos: {found.stdout.strip()}"


def test_a_temporary_repo_starts_no_background_maintenance(tmp_path: Path) -> None:
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True, timeout=60)
    found = subprocess.run(
        ["git", "-C", str(tmp_path), "config", "--get", "maintenance.auto"],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert found.stdout.strip() == "false", "a commit would start background maintenance"
