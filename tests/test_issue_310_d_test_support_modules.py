#!/usr/bin/env python3
"""Issue #310 D: test-support modules under hooks/tests/ were listed as untested components.

A file under a `tests` / `test` / `__tests__` segment of hooks/ is test support, not a
runtime hook. Guard (triage correction): it stays a component when hooks.json, the
manifest or a non-test hook file references it (a runtime hook placed under
hooks/tests/ must not escape the list).
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.check_test_coverage(root, report)
    return [r.message for r in report.results if "[RC-TEST-COVERAGE]" in r.message]


def _plugin(tmp_path: Path, register_ts: str = "export const register = () => {}\n") -> Path:
    root = tmp_path / "plug"
    (root / "hooks" / "tests").mkdir(parents=True)
    (root / "hooks" / "register.ts").write_text(register_ts, encoding="utf-8")
    (root / "hooks" / "tests" / "helper.ts").write_text("export const fixture = 1\n", encoding="utf-8")
    (root / "hooks" / "__tests__").mkdir()
    (root / "hooks" / "__tests__" / "mock.js").write_text("module.exports = {}\n", encoding="utf-8")
    # No import of ./helper: the benign case must pass by the #310 D skip alone, not by
    # the #310 A relative-import credit.
    (root / "hooks" / "tests" / "register.test.ts").write_text("const target = \"hooks/register.ts\"\n", encoding="utf-8")
    return root


def test_support_modules_under_tests_are_not_components(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path)) == []


def test_hook_under_tests_named_by_hooks_json_still_listed(tmp_path: Path) -> None:
    root = _plugin(tmp_path)
    (root / "hooks" / "tests" / "runtime.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (root / "hooks" / "hooks.json").write_text(
        "{\"hooks\": {\"SessionStart\": [{\"hooks\": [{\"type\": \"command\", "
        "\"command\": \"${CLAUDE_PLUGIN_ROOT}/hooks/tests/runtime.sh\"}]}]}}",
        encoding="utf-8",
    )
    rows = _rows(root)
    assert len(rows) == 1 and "hooks/tests/runtime.sh" in rows[0], rows
    assert "hooks/tests/helper.ts" not in rows[0]


def test_module_under_tests_imported_by_runtime_hook_still_listed(tmp_path: Path) -> None:
    root = _plugin(tmp_path, register_ts="import { lib } from \"./tests/lib\"\nexport const register = () => lib\n")
    (root / "hooks" / "tests" / "lib.ts").write_text("export const lib = 1\n", encoding="utf-8")
    rows = _rows(root)
    assert len(rows) == 1 and "hooks/tests/lib.ts" in rows[0], rows



def test_hook_under_tests_named_by_a_script_still_listed(tmp_path: Path) -> None:
    """Guard widened to every non-test file: a scripts/ reference keeps the file listed."""
    root = _plugin(tmp_path)
    (root / "hooks" / "tests" / "runtime.sh").write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    (root / "scripts").mkdir()
    (root / "scripts" / "launch.sh").write_text("#!/bin/sh\nexec \"$ROOT/hooks/tests/runtime.sh\"\n", encoding="utf-8")
    rows = _rows(root)
    assert len(rows) == 1 and "hooks/tests/runtime.sh" in rows[0], rows
    assert "hooks/tests/helper.ts" not in rows[0]


def test_reference_from_root_tests_folder_does_not_keep_it(tmp_path: Path) -> None:
    """A reference from test code (tests/ at the root) is not a runtime reference."""
    root = _plugin(tmp_path)
    (root / "tests").mkdir()
    (root / "tests" / "helpers.py").write_text("FIXTURE = \"hooks/tests/helper.ts\"\n", encoding="utf-8")
    assert _rows(root) == []
