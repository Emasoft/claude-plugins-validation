"""TRDD-AQDK6633 Acceptance box 3 (no git).

Without git, tracked-ness cannot be proven, so a gitignored file with a payload
must be reported by every scanner, and no external-scanner finding in it may be
dropped. Today every scanner except skillaudit (and the trufflehog walk, whose
exclude list is empty without git) skips or drops it: those cells are red.
The unit tests of _external_finding_is_gitignored cover the external scanners
not installed or not run here (cc-audit, tirith, semgrep, cisco, snyk all call it).
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import cpv_validation_common as cvc  # noqa: E402
import validate_security as vs  # noqa: E402
from _aqdk6633_fixtures import (  # noqa: E402
    ALL_PROBES,
    PROBES,
    assert_sanity,
    isolated_git_env,
    make_plugin,
    write_payloads,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
_FIXTURES = (isolated_git_env,)


@pytest.fixture
def tree(tmp_path: Path, isolated_git_env: None) -> Path:
    root = make_plugin(tmp_path)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    write_payloads(root, "hidden")
    assert cvc.gitignored_unshipped_paths(root) is None, "fixture must not be inside a git work tree"
    return root


@pytest.mark.parametrize("scanner", ALL_PROBES)
def test_no_git_gitignored_payload_is_reported(tree: Path, scanner: str, monkeypatch: pytest.MonkeyPatch) -> None:
    assert_sanity(scanner, tree, monkeypatch)
    assert PROBES[scanner](tree, "hidden", monkeypatch), f"{scanner}: no-git gitignored hidden/ payload not reported"


@pytest.mark.parametrize("form", ["relative", "absolute"])
def test_external_finding_in_gitignored_file_is_not_dropped_without_git(tree: Path, form: str) -> None:
    gi = cvc.get_gitignore_filter(tree)
    ref = "hidden/payload.sh" if form == "relative" else str(tree / "hidden" / "payload.sh")
    # Sanity: the same call keeps a finding in the plain src/ folder.
    assert vs._external_finding_is_gitignored("src/payload.sh", gi) is False
    assert vs._external_finding_is_gitignored(ref, gi) is False, "no-git finding in a gitignored file was dropped"
