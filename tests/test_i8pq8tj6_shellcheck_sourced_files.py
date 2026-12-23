"""TRDD-I8PQ8TJ6: a script that sources another script of the plugin is not told that the file does not exist."""

from __future__ import annotations

import shutil
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from cpv_lint_engine import lint_shell  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402
from validate_hook import lint_bash_script  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("shellcheck") is None, reason="shellcheck is not installed")

LIB = "#!/bin/bash\ngreet() { echo \"hi $1\"; }\n"
SAME = "#!/bin/bash\nHERE=\"$(cd \"$(dirname \"$0\")\" && pwd)\"\n# shellcheck source-path=SCRIPTDIR\n# shellcheck source=lib.sh\n. \"$HERE/lib.sh\"\ngreet you\n"
OTHER = SAME.replace("source=lib.sh", "source=../scripts/lib.sh").replace("$HERE/lib.sh", "$HERE/../scripts/lib.sh")


def _rows(root: Path, files: dict[str, str]) -> list[tuple[str, str, str]]:
    paths = []
    for rel, text in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text(text, encoding="utf-8")
        paths.append(root / rel)
    report = ValidationReport()
    lint_shell(root, paths, report)
    return [(r.level, r.file or "", r.message) for r in report.results if r.level not in ("PASSED", "INFO")]


def test_a_sourced_file_of_the_plugin_is_found(tmp_path: Path) -> None:
    assert _rows(tmp_path, {"scripts/lib.sh": LIB, "scripts/a.sh": SAME, "bin/b.sh": OTHER}) == []


def test_a_sourced_file_that_is_missing_is_reported(tmp_path: Path) -> None:
    rows = _rows(tmp_path, {"scripts/a.sh": SAME})
    assert [(level, file) for level, file, _ in rows] == [("MINOR", "scripts/a.sh")]
    assert "SC1091" in rows[0][2]


def test_each_finding_names_the_file_it_is_in_and_comes_once(tmp_path: Path) -> None:
    bad = LIB + "echo $1\n"
    rows = _rows(tmp_path, {"scripts/lib.sh": bad, "scripts/a.sh": SAME, "bin/b.sh": OTHER})
    assert [(file, message[:18]) for _, file, message in rows] == [("scripts/lib.sh", "shellcheck SC2086:")]


def test_a_link_out_of_the_plugin_is_not_followed(tmp_path: Path) -> None:
    root = tmp_path / "plugin"
    (root / "scripts").mkdir(parents=True)
    (tmp_path / "outside.sh").write_text(LIB, encoding="utf-8")
    (root / "scripts/lib.sh").symlink_to(tmp_path / "outside.sh")
    (root / "scripts/a.sh").write_text(SAME, encoding="utf-8")
    report = ValidationReport()
    assert lint_shell(root, [root / "scripts/lib.sh", root / "scripts/a.sh"], report) is False
    assert any("SC1091" in r.message for r in report.results)


def test_the_hook_linter_reports_no_missing_file_either(tmp_path: Path) -> None:
    (tmp_path / "lib.sh").write_text(LIB, encoding="utf-8")
    (tmp_path / "a.sh").write_text(SAME, encoding="utf-8")
    report = ValidationReport()
    lint_bash_script(tmp_path / "a.sh", report)
    assert not any("SC1091" in r.message for r in report.results)


@pytest.mark.parametrize("output", ["", "not json", "[]"])
def test_a_failed_run_without_a_finding_is_not_a_clean_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, output: str
) -> None:
    import cpv_lint_sandbox as sandbox

    (tmp_path / "a.sh").write_text(LIB, encoding="utf-8")
    failed = sandbox.ToolResult("shellcheck", 2, stdout=output, stderr="openBinaryFile: resource busy")
    monkeypatch.setattr(sandbox, "run_tool", lambda *_a, **_k: failed)
    report = ValidationReport()
    assert lint_shell(tmp_path, [tmp_path / "a.sh"], report) is False
    assert any(r.level == "MAJOR" and "resource busy" in r.message for r in report.results)
