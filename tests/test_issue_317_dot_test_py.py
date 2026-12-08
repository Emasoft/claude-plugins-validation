#!/usr/bin/env python3
"""Issue #317: tests named `*.test.py` were not recognised by RC-TEST-COVERAGE.

The fix adds `*.test.py` to _COVERAGE_TEST_GLOBS. Control: a module no test names
(scripts/other.py) is still listed as not referenced.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _coverage_rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.check_test_coverage(root, report)
    return [r.message for r in report.results if "[RC-TEST-COVERAGE]" in r.message]


def test_dot_test_py_is_a_test_file(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    (root / "scripts").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "scripts" / "helper.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    (root / "scripts" / "other.py").write_text("def g():\n    return 2\n", encoding="utf-8")
    (root / "tests" / "helper.test.py").write_text("import helper\n\nassert helper.f() == 1\n", encoding="utf-8")
    rows = _coverage_rows(root)
    assert len(rows) == 1, rows
    assert "scripts/other.py" in rows[0]
    assert "scripts/helper.py" not in rows[0]


def test_glob_listed() -> None:
    assert "*.test.py" in vp._COVERAGE_TEST_GLOBS
