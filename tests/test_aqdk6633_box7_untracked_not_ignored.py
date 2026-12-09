"""TRDD-AQDK6633 Acceptance box 8 of the card list (real repository).

An untracked file that .gitignore does not match, outside the name-skipped
folders, is reported by every scanner, as by CPV own rules on master 1ab5b0ac.
Expected GREEN on the current code (a regression guard for the fix, which must
not narrow the scan set to the tracked list alone). The folder is a neutral
non-hidden name: dot-folders are an open question (GitignoreFilter.walk has
skip_hidden=True), not covered here.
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


@pytest.mark.parametrize("scanner", ALL_PROBES)
def test_untracked_not_ignored_payload_is_reported(
    tmp_path: Path, isolated_git_env: None, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_plugin(tmp_path)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "extra")
    init_repo(root)
    git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
    git(root, "commit", "-qm", "fixture")
    assert "extra/payload.sh" not in tracked(root)
    assert_sanity(scanner, root, monkeypatch)
    assert PROBES[scanner](root, "extra", monkeypatch), f"{scanner}: untracked non-ignored extra/ not reported"
