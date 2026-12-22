"""Issue 376: only a plain relative path may hide a home/ or Users/ folder from the absolute-path scans.

The first fix put a left boundary in the pattern. It cleared src/home/a.ts, but it also dropped real home
paths with something in front of them (/mnt/c/Users/x, /System/Volumes/Data/Users/x, ../../Users/x). The
forms below come from card MGIOTCPX and from real plugins that version 5.39.5 reported.
"""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_validation_common as cvc  # noqa: E402
from validate_marketplace import validate_marketplace_private_info  # noqa: E402

LOGIN = "realperson999"

STILL_REPORTED = [
    f"/mnt/c/Users/{LOGIN}/Downloads/x",
    f"/c/Users/{LOGIN}/.copilot/x",
    f"c/Users/{LOGIN}/.copilot/x",
    f"mnt/c/Users/{LOGIN}/x",
    f"/System/Volumes/Data/Users/{LOGIN}/x/y",
    f"Volumes/Disk/Users/{LOGIN}/x",
    f"/var/home/{LOGIN}/a.md",
    f"../../Users/{LOGIN}/x",
    f"src/../../home/{LOGIN}/x",
    f"-I/Users/{LOGIN}/include/x",
    f"file:///home/{LOGIN}/x",
    f"file://localhost/Users/{LOGIN}/x",
    f"https://example.com/home/{LOGIN}/x",
    "${ROOT}" + f"/home/{LOGIN}/x",
    f"$ROOT/home/{LOGIN}/x",
    f"~/Users/{LOGIN}/x",
    f"_/Users/{LOGIN}/x_",
    f"src/a:/home/{LOGIN}/x",
    f"src/home/a:/home/{LOGIN}/x",
    f"src/home/a,/Users/{LOGIN}/x",
    f"1.2.3-/Users/{LOGIN}/x",
    f"file.txt./home/{LOGIN}/x",
    f">/home/{LOGIN}/x",
    rf"a\n/Users/{LOGIN}/x",
    rf"a\r/c/Users/{LOGIN}/x",
    rf"\x27/Users/{LOGIN}/x",
    rf"\e[1m/Users/{LOGIN}/x",
]

CLEARED = [
    "src/home/components/a.ts",
    "./src/home/components/a.ts",
    "app/Users/Models/User.php",
    "b/app/Users/Models/User.php",
    "a/Users/Models/User.php",
    "packages/web-app/src/home/index/x.ts",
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
@pytest.mark.parametrize("path", STILL_REPORTED)
def test_a_real_home_path_with_text_before_it_is_reported(tmp_path, scan, path):
    assert scan(tmp_path, f"cp {path} .\n") >= 1


def test_a_home_path_joined_by_an_at_sign_is_not_relative(tmp_path):
    """Marketplace scan only: the plugin scan skips every path after an at sign (the @/lib import alias)."""
    assert _marketplace_hits(tmp_path, f"cp rust-analyzer@/home/{LOGIN}/x .\n") >= 1


@pytest.mark.parametrize("scan", [_plugin_hits, _marketplace_hits], ids=["plugin", "marketplace"])
@pytest.mark.parametrize("path", CLEARED)
@pytest.mark.parametrize("wrap", ["cp {} .\n", "\"{}\"\n", "{}\n", "(`{}`)\n"])
def test_a_plain_relative_path_is_not_reported(tmp_path, scan, path, wrap):
    assert scan(tmp_path, wrap.format(path)) == 0


def test_a_word_longer_than_the_window_is_reported(tmp_path):
    """The start of the word is out of sight, so it cannot be shown to be relative."""
    assert _plugin_hits(tmp_path, "cp " + "a/" * 200 + f"home/{LOGIN}/x .\n") >= 1


def test_the_iterator_matches_finditer_for_the_other_patterns():
    text = "x /usr/lib/a /opt/b C:\\\\Users\\\\bob\\\\x src/usr/lib/a\n"
    for pattern, desc in cvc.ABSOLUTE_PATH_PATTERNS:
        if desc != "home directory path":
            found = [m.span() for m in cvc.iter_absolute_path_matches(pattern, desc, text)]
            assert found == [m.span() for m in re.finditer(pattern, text)]


def test_many_relative_matches_stay_fast():
    text = "src" + "/home/a" * 20000
    pattern, desc = cvc.ABSOLUTE_PATH_PATTERNS[0]
    began = time.process_time()
    list(cvc.iter_absolute_path_matches(pattern, desc, text))
    assert time.process_time() - began < 20
