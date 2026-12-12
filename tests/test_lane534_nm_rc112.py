#!/usr/bin/env python3
"""Two-sided tests for the RC-112 relative-prefix lookbehind (lane-534, node_modules tranche 1).

RC-112 (absolute Unix system path) fired on relative paths: `"./lib/index.js"` in
package.json and `"../lib/x.ts"` / `"../../lib/y.ts"` in source-map `sources`, because the
lookbehind did not reject a `.` before the `/`. The fix rejects a match whose `/` follows a
relative dot prefix (`./`, `../`, `../../`), and still fires when the dot segment sits right
after a root slash (`/./etc/`, `/../etc/`) or after a named segment (`/tmp/../etc/`), which
resolve to (or may resolve to) a system root.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_validation_common as cvc  # noqa: E402
import validate_security as vs  # noqa: E402


def _rc112_lines(content: str, file_path: str) -> list[int]:
    report = cvc.ValidationReport()
    vs.scan_for_path_traversal(content, file_path, report)
    return [r.line for r in report.results if (r.message or "").startswith("[RC-112]")]


@pytest.mark.parametrize(
    ("content", "file_path"),
    [
        ("{\n  \"main\": \"./lib/index.js\",\n  \"bin\": {\"x\": \"./bin/cli.js\"}\n}\n", "package.json"),
        ("{\"version\":3,\"sources\":[\"../lib/x.ts\",\"../../lib/y.ts\"],\"names\":[]}\n", "dist/index.js.map"),
        ("source ./lib/common.sh\n", "scripts/run.sh"),
        (". ../lib/helpers.sh\n", "scripts/run.sh"),
    ],
)
def test_relative_dot_prefix_does_not_fire_rc112(content: str, file_path: str) -> None:
    assert _rc112_lines(content, file_path) == []


# Attack shapes live in a shell script: in a JS/TS file the `/etc/` span is read as a
# regex literal by the scanner and skipped today, so a JS fixture would not prove firing.
@pytest.mark.parametrize(
    "content",
    [
        "cat /etc/shadow\n",
        "cat /./etc/shadow\n",
        "cat /../etc/passwd\n",
        "cat /tmp/../etc/passwd\n",
        "cp ./lib/x.sh /etc/profile.d/x.sh\n",
    ],
)
def test_system_path_still_fires_rc112(content: str) -> None:
    assert _rc112_lines(content, "scripts/run.sh") == [1]
