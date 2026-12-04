"""Issue #290 — markdownlint skips repo-root `design/archived/` (immutable TRDD history).

Owner ruling 2026-11-28: archived cards cannot be edited (trddgrep refuses every
edit), so a markdownlint NIT on one would block `--strict` forever. The skip is
CPV-side, style-tier only, and anchored at the repo root (a nested
`skills/x/design/archived/` is shipped content and stays linted).
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_lint_engine import (  # noqa: E402
    _is_root_design_archived,
    _resolve,
    lint_markdown,
)
from cpv_validation_common import ValidationReport  # noqa: E402

# Prose directly under a table is parsed as a one-cell row -> MD056.
MD056_CONTENT = "# Card\n\n| a | b |\n|---|---|\n| 1 | 2 |\nprose directly under the table\n"

needs_markdownlint = pytest.mark.skipif(_resolve("markdownlint-cli2") is None, reason="markdownlint-cli2 not available")


def _write(root: Path, rel: str) -> Path:
    f = root / rel
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(MD056_CONTENT)
    return f


def _md056_nits(report: ValidationReport) -> list[str]:
    return [r.message for r in report.results if r.level == "NIT" and "MD056" in r.message]


def test_helper_matches_root_design_archived_absolute_and_relative(tmp_path: Path) -> None:
    """Root `design/archived/` files match, given as absolute or repo-relative paths."""
    f = _write(tmp_path, "design/archived/TRDD-x.md")
    assert _is_root_design_archived(tmp_path, f)
    assert _is_root_design_archived(tmp_path, Path("design/archived/TRDD-x.md"))


def test_helper_rejects_other_paths(tmp_path: Path) -> None:
    """design/tasks, nested design/archived and paths outside the root do not match."""
    assert not _is_root_design_archived(tmp_path, _write(tmp_path, "design/tasks/TRDD-x.md"))
    assert not _is_root_design_archived(tmp_path, _write(tmp_path, "skills/demo/design/archived/x.md"))
    assert not _is_root_design_archived(tmp_path / "plug", _write(tmp_path, "design/archived/outside.md"))


def test_only_archived_files_returns_true_without_findings(tmp_path: Path) -> None:
    """A files list of only `design/archived/*.md` filters to empty: pass, no findings."""
    f = _write(tmp_path, "design/archived/TRDD-x.md")
    report = ValidationReport()
    assert lint_markdown(tmp_path, [f], report) is True
    assert not report.results


@needs_markdownlint
def test_archived_card_draws_no_markdownlint_finding(tmp_path: Path) -> None:
    """Real markdownlint: an MD056 violation in design/archived/ draws no finding."""
    f = _write(tmp_path, "design/archived/TRDD-x.md")
    report = ValidationReport()
    lint_markdown(tmp_path, [f], report)
    assert _md056_nits(report) == []


@needs_markdownlint
def test_tasks_card_still_draws_md056(tmp_path: Path) -> None:
    """Real markdownlint: the same content in design/tasks/ still draws MD056."""
    f = _write(tmp_path, "design/tasks/TRDD-x.md")
    report = ValidationReport()
    lint_markdown(tmp_path, [f], report)
    assert _md056_nits(report)


@needs_markdownlint
def test_nested_design_archived_still_linted(tmp_path: Path) -> None:
    """Real markdownlint: skills/demo/design/archived/x.md is shipped and still draws MD056."""
    f = _write(tmp_path, "skills/demo/design/archived/x.md")
    report = ValidationReport()
    lint_markdown(tmp_path, [f], report)
    assert _md056_nits(report)
