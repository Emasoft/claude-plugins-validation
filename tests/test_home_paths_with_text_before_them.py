"""A home path with text before it is reported by both path scans (issue 376, TRDD-MGIOTCPX).

Issue 376 asks to skip relative paths such as src/home/a.ts. Three attempts to do so also hid real homes,
and were taken out again. Each form below was hidden by one of them or is listed on the card; any new
attempt must keep all of them reported.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_validation_common as cvc  # noqa: E402
from validate_marketplace import validate_marketplace_private_info  # noqa: E402

LOGIN = "realperson999"

REPORTED = [
    f"/mnt/c/Users/{LOGIN}/Downloads/x",
    f"/c/Users/{LOGIN}/.copilot/x",
    f"c/Users/{LOGIN}/.copilot/x",
    f"/System/Volumes/Data/Users/{LOGIN}/x/y",
    f"/var/home/{LOGIN}/a.md",
    f"../../Users/{LOGIN}/x",
    f"src/../../home/{LOGIN}/x",
    f"-I/Users/{LOGIN}/include/x",
    f"file:///home/{LOGIN}/x",
    f"file://localhost/Users/{LOGIN}/x",
    "${ROOT}" + f"/home/{LOGIN}/x",
    f"$ROOT/home/{LOGIN}/x",
    f"~/Users/{LOGIN}/x",
    f"_/Users/{LOGIN}/x_",
    f"src/a:/home/{LOGIN}/x",
    f"src/home/a:/home/{LOGIN}/x",
    f">/home/{LOGIN}/x",
    f"1.2.3-/Users/{LOGIN}/x",
    rf"a\n/Users/{LOGIN}/x",
    rf"a\r/c/Users/{LOGIN}/x",
    rf"\x27/Users/{LOGIN}/x",
    rf"\e[1m/Users/{LOGIN}/x",
    f"/Volumes/Macintosh HD/Users/{LOGIN}/x",
    rf"/Volumes/Macintosh\ HD/Users/{LOGIN}/x",
    f"/Volumes/Time Machine Backups/home/{LOGIN}/x",
    f"/mnt/My Drive/backup/Users/{LOGIN}/x",
    f"**/Volumes/My Disk/Users/{LOGIN}/x**",
    f"Macintosh HD/Users/{LOGIN}/x",
    "\"/Volumes/\"" + f"Disk/Users/{LOGIN}/x",
    "join(\"/Volumes\", " + f"\"Disk/Users/{LOGIN}/x\")",
]


def _plugin_hits(tmp_path: Path, text: str) -> int:
    target = tmp_path / "notes.sh"
    target.write_text(text, encoding="utf-8")
    return cvc.scan_file_for_absolute_paths(target, cvc.ValidationReport(), "notes.sh")


def _marketplace_hits(tmp_path: Path, text: str) -> int:
    plugin = tmp_path / "plugins" / "p"
    plugin.mkdir(parents=True)
    (plugin / "notes.sh").write_text(text, encoding="utf-8")
    rows = validate_marketplace_private_info(tmp_path, [{"name": "p", "source": "./plugins/p"}])
    return sum(row.level == "MAJOR" for row in rows)


@pytest.mark.parametrize("scan", [_plugin_hits, _marketplace_hits], ids=["plugin", "marketplace"])
@pytest.mark.parametrize("path", REPORTED)
def test_a_home_path_with_text_before_it_is_reported(tmp_path, scan, path):
    assert scan(tmp_path, f"cp {path} .\n") >= 1
