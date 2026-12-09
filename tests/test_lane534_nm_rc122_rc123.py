#!/usr/bin/env python3
"""Two-sided tests for RC-122 / RC-123 precision (lane-534, node_modules tranche 1).

* `$` lookbehind: `document.$eval(`, `$$eval(`, `$exec(` are distinct JS identifiers
  (`$` is an identifier character), not the `eval` / `exec` builtins.
* `.d.ts` declarations: `declare function eval(x: string): any;`, `function exec(` and
  method signatures such as `exec(string: string): RegExpExecArray | null;` declare a type
  and never run. Only the declaration shape is skipped; a call such as `eval(payload)` or
  `exec(payload)` in a `.d.ts` still fires.
* RC-123 is still raised on JS/TS calls: a JS `child_process` `exec(userInput)` call has no
  other finding in this scanner, so no JS/TS-wide skip was applied.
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


@pytest.fixture(autouse=True)
def _no_scan_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")


def _lines(content: str, file_path: str, rc: str) -> list[int]:
    report = cvc.ValidationReport()
    vs.scan_for_injection(content, file_path, report)
    return [r.line for r in report.results if (r.message or "").startswith(f"[{rc}]")]


@pytest.mark.parametrize(
    ("content", "file_path", "rc"),
    [
        ("    return await document.$eval(selector, pageFunction, ...args);\n", "lib/api/Frame.js", "RC-122"),
        ("    async $$eval(selector, pageFunction, ...args) {\n", "lib/api/Page.js", "RC-122"),
        ("  if ($exec(/^%?[^%]*%?$/, name) === null) {\n", "lib/intrinsic.js", "RC-123"),
        ("declare function eval(x: string): any;\n", "lib/lib.es5.d.ts", "RC-122"),
        ("    exec(string: string): RegExpExecArray | null;\n", "lib/lib.es5.d.ts", "RC-123"),
        ("    function exec(\n", "types/node/child_process.d.ts", "RC-123"),
        ("        exec(source: string): this;\n", "types/index.d.ts", "RC-123"),
    ],
)
def test_benign_shape_does_not_fire(content: str, file_path: str, rc: str) -> None:
    assert _lines(content, file_path, rc) == []


@pytest.mark.parametrize(
    ("content", "file_path", "rc"),
    [
        ("      return eval(str) || {};\n", "lib/engines.js", "RC-122"),
        ("eval(payload);\n", "types/evil.d.ts", "RC-122"),
        ("document.$eval(sel, fn); eval(code);\n", "lib/mixed.js", "RC-122"),
        ("def run(user_input):\n    eval(user_input)\n", "scripts/run.py", "RC-122"),
        ("def run(user_input):\n    exec(user_input)\n", "scripts/run.py", "RC-123"),
        ("python3 -c \"exec(__import__(\x27base64\x27).b64decode(p))\"\n", "scripts/run.sh", "RC-123"),
        ("<?php exec($_GET[\x27c\x27]); ?>\n", "web/x.php", "RC-123"),
        (
            "const { exec } = require(\"child_process\");\nconst userInput = process.argv[2];\nexec(userInput);\n",
            "src/run.js",
            "RC-123",
        ),
        ("exec(payload);\n", "types/evil.d.ts", "RC-123"),
        ("#!/usr/bin/env python3\nimport sys\nexec(sys.argv[1])\n", "bin/tool", "RC-123"),
    ],
)
def test_attack_shape_still_fires(content: str, file_path: str, rc: str) -> None:
    assert _lines(content, file_path, rc) != []
