#!/usr/bin/env python3
"""Two-sided tests for the RC-125 / RC-126 double count (lane-534, node_modules tranche 1).

RC-125 (`Function(`) also matched the `Function(` inside `new Function(`, so every RC-126
line was reported twice. RC-125 now skips a `Function(` directly preceded by `new `
(word-bounded), so `new Function(` raises RC-126 once; a bare `Function(...)` call, a
`$Function(` alias call, and `renew Function(` still raise RC-125.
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


def _ids(content: str, file_path: str = "src/a.js") -> list[str]:
    report = cvc.ValidationReport()
    vs.scan_for_injection(content, file_path, report)
    out = []
    for r in report.results:
        msg = r.message or ""
        for rc in ("RC-125", "RC-126"):
            if msg.startswith(f"[{rc}]"):
                out.append(rc)
    return out


@pytest.mark.parametrize(
    "content",
    [
        "const f = new Function(\"return 1\");\n",
        "      var makeValidate = new Function(\n",
        "const f = new\tFunction(userInput);\n",
    ],
)
def test_new_function_is_reported_once_as_rc126(content: str) -> None:
    assert _ids(content) == ["RC-126"]


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("const fn = Function(\"return \" + code);\n", ["RC-125"]),
        ("  return $Function(\x27\"use strict\"; return (\x27 + expr + \x27).constructor;\x27)();\n", ["RC-125"]),
        ("renew Function(code);\n", ["RC-125"]),
        ("const a = new Function(\"x\"); const b = Function(code);\n", ["RC-125", "RC-126"]),
    ],
)
def test_bare_function_constructor_still_fires_rc125(content: str, expected: list[str]) -> None:
    assert sorted(_ids(content)) == expected
