"""TRDD-AQDK6633 Acceptance box 1 (real repository).

A tracked, force-added, gitignored file with a payload must be reported by CPV
own rules, the taint scanner, the manifest searches, skillaudit and the
external-scanner post-filter. On the current code the pattern-pruning scanners
(GitignoreFilter walk / rglob) skip it: those cells are red by design.
skillaudit and the external post-filter already key on tracked-ness, so their
cells are green regression guards.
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


@pytest.fixture
def repo(tmp_path: Path, isolated_git_env: None) -> Path:
    root = make_plugin(tmp_path)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "hidden")
    init_repo(root)
    git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
    git(root, "add", "-f", "--", "hidden")
    git(root, "commit", "-qm", "fixture")
    assert "hidden/payload.sh" in tracked(root), "fixture: hidden/ must be force-added"
    return root


@pytest.mark.parametrize("scanner", ALL_PROBES)
def test_force_added_gitignored_payload_is_reported(repo: Path, scanner: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert_sanity(scanner, repo, monkeypatch)
    assert PROBES[scanner](repo, "hidden", monkeypatch), (
        f"{scanner}: tracked force-added gitignored hidden/ payload not reported"
    )
