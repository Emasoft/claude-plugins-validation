"""Issue 376: src/home/components/a.ts is not a home path when that file exists in the scanned plugin.

Guessing from the text before the match hid real homes three times (tests/test_home_paths_with_text_before_them.py
keeps those forms reported). The proof used here is the file system: the whole relative path must exist inside
the scanned tree.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_validation_common as cvc  # noqa: E402

SCANS = [cvc.scan_file_for_absolute_paths, cvc.scan_file_for_private_info]


def hits(root: Path, scan, text: str, name: str = "docs/notes.md") -> int:
    target = root / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    return scan(target, cvc.ValidationReport(), name)


def make(root: Path, *names: str) -> None:
    for name in names:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("x", encoding="utf-8")


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize(
    "text",
    [
        "see src/home/components/a.ts\n",
        "see `src/home/components/a.ts`.\n",
        "import x from \"app/Users/Models/User.php\"\n",
        "[link](src/home/components/a.ts)\n",
        "beside this file: local/home/bob/x.ts\n",
    ],
)
def test_a_relative_path_that_exists_is_not_reported(tmp_path, scan, text):
    make(tmp_path, "src/home/components/a.ts", "app/Users/Models/User.php", "docs/local/home/bob/x.ts")
    assert hits(tmp_path, scan, text) == 0


@pytest.mark.parametrize("scan", SCANS)
@pytest.mark.parametrize(
    "text",
    [
        "see src/home/components/missing.ts\n",
        "see /src/home/components/a.ts\n",
        "see /Volumes/My src/home/components/a.ts and /Users/realperson999/x/y\n",
        "see ../src/home/components/a.ts\n",
        "see docs/../src/home/components/a.ts\n",
        "see $ROOT/src/home/components/a.ts\n",
        "see ~/src/home/components/a.ts\n",
        "see file://src/home/components/a.ts\n",
        "see /home/components/a.ts\n",
        "see C:src/home/components/a.ts\n",
    ],
)
def test_anything_else_is_reported(tmp_path, scan, text):
    make(tmp_path, "src/home/components/a.ts")
    assert hits(tmp_path, scan, text) >= 1


@pytest.mark.parametrize("scan", SCANS)
def test_a_link_that_leaves_the_plugin_proves_nothing(tmp_path, scan):
    outside = tmp_path / "outside"
    make(outside, "Users/realperson999/x")
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "HD").symlink_to(outside, target_is_directory=True)
    assert hits(plugin, scan, "cp HD/Users/realperson999/x .\n") >= 1
