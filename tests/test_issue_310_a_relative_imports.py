#!/usr/bin/env python3
"""Issue #310 A: relative imports in tests (`../hooks/switches/logic`) did not credit hooks components.

The fix resolves each relative import / require / dynamic import of a test file
against the test file folder (literal, emitted .js -> .ts source, suffix and index
variants, inside the plugin root) and credits the resolved component. Control: an
import of another folder (`../hooks/other/logic`) never credits hooks/switches/logic.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.check_test_coverage(root, report)
    return [r.message for r in report.results if "[RC-TEST-COVERAGE]" in r.message]


def _plugin(tmp_path: Path, test_body: str) -> Path:
    root = tmp_path / "plug"
    (root / "hooks" / "switches").mkdir(parents=True)
    (root / "hooks" / "other").mkdir()
    (root / "tests").mkdir()
    (root / "hooks" / "switches" / "logic.ts").write_text("export const f = 1\n", encoding="utf-8")
    (root / "hooks" / "switches" / "index.ts").write_text("export * from \"./logic\"\n", encoding="utf-8")
    (root / "hooks" / "other" / "logic.ts").write_text("export const g = 1\n", encoding="utf-8")
    (root / "tests" / "logic.test.ts").write_text(test_body, encoding="utf-8")
    return root


@pytest.mark.parametrize(
    "spec",
    ["../hooks/switches/logic", "../hooks/switches/logic.js", "../hooks/switches/logic.ts"],
)
def test_relative_import_credits_component(tmp_path: Path, spec: str) -> None:
    body = f"import {{ f }} from \"{spec}\"\nimport \"../hooks/switches\"\nconst g = require(\"../hooks/other/logic\")\n"
    assert _rows(_plugin(tmp_path, body)) == []


def test_dynamic_import_credits_component(tmp_path: Path) -> None:
    body = "await import(\"../hooks/switches/logic\")\nimport \"../hooks/switches/index.js\"\nimport \"../hooks/other/logic\"\n"
    assert _rows(_plugin(tmp_path, body)) == []


def test_import_of_other_folder_does_not_credit(tmp_path: Path) -> None:
    body = "import { g } from \"../hooks/other/logic\"\n"
    rows = _rows(_plugin(tmp_path, body))
    assert len(rows) == 1
    assert "hooks/switches/logic.ts" in rows[0]
    assert "hooks/other/logic.ts" not in rows[0]


def test_import_climbing_back_into_root_credits(tmp_path: Path) -> None:
    body = "import { f } from \"../../plug/hooks/switches/logic\"\nimport \"../hooks/other/logic\"\nimport \"../hooks/switches\"\n"
    rows = _rows(_plugin(tmp_path, body))
    # "../../plug/..." resolves back INTO the root, so it is a real reference and credits.
    assert rows == []
