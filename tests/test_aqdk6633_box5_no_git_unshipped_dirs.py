"""TRDD-AQDK6633 Acceptance box 5 (no git; main-agent reading, re-askable).

Without git, files in the skillaudit _SKIP_IF_UNSHIPPED_DIRS folders (dist/,
build/, docs_dev/, reports/, ...) are scanned. skillaudit name-skips them at
the first path component when git is unavailable (cpv_skillaudit_native.py
_file_passes_scan_filters); other scanners carry their own name lists (taint
skip_dirs and the _dev suffix, _VENDORED_DEP_DIR_PARTS, _is_dev_scratch_path via
PathJudge.exempt). Each red cell names the scanner that still skips the folder.
No .gitignore in the fixture, so only name-based skips can decide.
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
    isolated_git_env,
    make_plugin,
    write_payloads,
)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not available")
_FIXTURES = (isolated_git_env,)

UNSHIPPED_NAMED_DIRS = ["dist", "build", "docs_dev", "reports"]


@pytest.mark.parametrize("scanner", ALL_PROBES)
@pytest.mark.parametrize("folder", UNSHIPPED_NAMED_DIRS)
def test_no_git_unshipped_named_folder_is_scanned(
    tmp_path: Path, isolated_git_env: None, folder: str, scanner: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = make_plugin(tmp_path)
    write_payloads(root, folder)
    assert cvc.gitignored_unshipped_paths(root) is None, "fixture must not be inside a git work tree"
    assert_sanity(scanner, root, monkeypatch)
    assert PROBES[scanner](root, folder, monkeypatch), f"{scanner}: no-git {folder}/ payload not reported"
