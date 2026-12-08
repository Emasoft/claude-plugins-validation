"""TRDD-AQDK6633 Acceptance box 6 (real repository) - controls.

Untracked gitignored files of a real repository (the author scratch) stay out
of the scan set of every scanner. Every cell is expected GREEN on the current
code and must stay green after the fix.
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
def test_untracked_gitignored_payload_stays_out(
    tmp_path: Path, isolated_git_env: None, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_plugin(tmp_path)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "hidden")
    init_repo(root)
    git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
    git(root, "commit", "-qm", "fixture")
    assert "hidden/payload.sh" not in tracked(root)
    assert_sanity(scanner, root, monkeypatch)
    assert not PROBES[scanner](root, "hidden", monkeypatch), f"{scanner}: untracked gitignored hidden/ scanned"
