"""lint_yaml must really run yamllint (TRDD-P6138VNO).

WHY: lint_yaml passed ``-d relaxed`` while the sandbox always adds ``--config-file <CPV config>``; yamllint refuses
the two together ("argument -d/--config-data: not allowed with argument -c/--config-file", exit 2), so no YAML was
ever linted. The CPV config already extends ``relaxed``, so ``-d`` is dropped. These tests run the real yamllint.
"""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_lint_engine import lint_yaml  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _require_yamllint() -> None:
    if shutil.which("yamllint") is None:
        pytest.skip("yamllint is not installed")


def test_valid_yaml_is_linted_without_argument_clash(tmp_path: Path) -> None:
    _require_yamllint()
    f = tmp_path / "ok.yml"
    f.write_text("key: value\nlist:\n  - one\n  - two\n", encoding="utf-8")
    report = ValidationReport()
    ok = lint_yaml(tmp_path, [f], report, own_repo=False)
    messages = [r.message for r in report.results]
    assert ok is True, messages
    assert not any("exited" in m or "not allowed with argument" in m for m in messages), messages
    assert any(r.level == "PASSED" and "yamllint passed" in r.message for r in report.results), messages


def test_yaml_syntax_error_becomes_major_with_real_yamllint(tmp_path: Path) -> None:
    _require_yamllint()
    f = tmp_path / "bad.yml"
    f.write_text("k: [\n", encoding="utf-8")
    report = ValidationReport()
    ok = lint_yaml(tmp_path, [f], report, own_repo=False)
    messages = [r.message for r in report.results]
    assert ok is False, messages
    majors = [r.message for r in report.results if r.level == "MAJOR"]
    assert any("[error]" in m and "syntax error" in m for m in majors), messages
    assert not any("not allowed with argument" in m for m in messages), messages
