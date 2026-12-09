"""Regression tests for TRDD-CXMOFQ7L — path-escape gap in `validate_md_file_paths`.

`validate_md_file_paths` resolves markdown/backtick path references against
`plugin_root` and reports a MINOR when the target is missing. But the
root-relative branch only inspected the FIRST path segment, and neither branch
contained the resolved target: a target like `references/../etc/passwd` (first
segment `references` exists in plugin_root, a later `..` climbs out) or a plain
`../../etc/passwd` resolved OUTSIDE plugin_root, and the existence check then
reported the host file as present.

Fix (TRDD-CXMOFQ7L): after computing `resolved`, require
`resolved.resolve().is_relative_to(plugin_root.resolve())`; an escape is a MINOR
(a path-escape in a security-relevant checker is worth flagging even though
nothing is read or run). `.resolve()` is wrapped in try/except (OSError,
RuntimeError) and fails safe as an escape, so a symlink loop can never crash the
scan. Applied to BOTH the markdown-LINK loop and the BACKTICK-path loop.

Two-sided: every escape shape FIRES a MINOR, and the legitimate sibling CLEARS.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from cpv_validation_common import ValidationReport, validate_md_file_paths  # noqa: E402


def _make_plugin(tmp_path: Path) -> Path:
    """Build a fake plugin tree with a real `references/` dir and sibling .md."""
    plugin = tmp_path / "plugin"
    (plugin / "references").mkdir(parents=True)
    (plugin / "references" / "chapter.md").write_text("# chapter\n", encoding="utf-8")
    (plugin / "agents").mkdir(parents=True)
    (plugin / "agents" / "sibling.md").write_text("# sibling\n", encoding="utf-8")
    # A file OUTSIDE the plugin root, one level up — the escape payload.
    (tmp_path / "outside.txt").write_text("host file\n", encoding="utf-8")
    return plugin


def _run_router(plugin: Path, body: str) -> ValidationReport:
    """Write `agents/router.md` with `body` and validate its path references."""
    router = plugin / "agents" / "router.md"
    router.write_text("# router\n" + body, encoding="utf-8")
    report = ValidationReport()
    validate_md_file_paths(md_file=router, plugin_root=plugin, report=report)
    return report


def _escape_minors(report: ValidationReport) -> list:
    return [r for r in report.results if r.level == "MINOR" and "Path escapes plugin root" in r.message]


def _passed(report: ValidationReport, needle: str) -> list:
    return [
        r for r in report.results if r.level == "PASSED" and "File reference OK" in r.message and needle in r.message
    ]


class TestEscapeDetected:
    """A target that resolves outside plugin_root is a MINOR path-escape."""

    def test_root_relative_escape_minor(self, tmp_path: Path) -> None:
        """`/references/../../outside.txt`: first segment `references` exists,
        a later `..` climbs out → MINOR escape (not a silent "present")."""
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, "See [x](/references/../../outside.txt).\n")
        hits = _escape_minors(report)
        assert hits, f"root-relative escape must fire MINOR: {[r.message for r in report.results]}"

    def test_absolute_host_link_to_existing_file_is_not_present(self, tmp_path: Path) -> None:
        """Attack control: a link naming an EXISTING host file by absolute path
        (pathlib drops plugin_root for an absolute right operand) must fire the
        escape MINOR, never "File reference OK"."""
        plugin = _make_plugin(tmp_path)
        host_file = (tmp_path / "outside.txt").resolve()
        report = _run_router(plugin, f"See [x]({host_file}).\n")
        assert _escape_minors(report), [r.message for r in report.results]
        assert not any(r.level == "PASSED" for r in report.results), [r.message for r in report.results]

    def test_plain_relative_escape_of_missing_target_still_minor(self, tmp_path: Path) -> None:
        """`../../nowhere.txt` from `agents/router.md` climbs out of plugin_root
        even though nothing exists there → still an escape MINOR (the
        md-relative candidate decides, not the existence of the target)."""
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, "See [x](../../nowhere.txt). Read `../../nowhere2.txt` too.\n")
        hits = _escape_minors(report)
        assert len(hits) == 2, [r.message for r in report.results]

    def test_plain_relative_escape_minor(self, tmp_path: Path) -> None:
        """`../../outside.txt` from `agents/router.md` climbs out of plugin_root
        → MINOR escape."""
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, "See [x](../../outside.txt).\n")
        hits = _escape_minors(report)
        assert hits, f"plain-relative escape must fire MINOR: {[r.message for r in report.results]}"

    def test_backtick_escape_minor(self, tmp_path: Path) -> None:
        """A BACKTICK path `../../outside.txt` climbs out identically → MINOR
        escape (the backtick loop carries the same containment check)."""
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, "Read `../../outside.txt` first.\n")
        hits = _escape_minors(report)
        assert hits, f"backtick escape must fire MINOR: {[r.message for r in report.results]}"

    def test_symlink_loop_fails_safe(self, tmp_path: Path) -> None:
        """A symlink loop makes `resolve()` raise; the check must fail SAFE as an
        escape and report it — never crash the scan."""
        plugin = _make_plugin(tmp_path)
        loop_a = plugin / "loop_a"
        loop_b = plugin / "loop_b"
        os.symlink(loop_b, loop_a)
        os.symlink(loop_a, loop_b)
        report = _run_router(plugin, "See [x](loop_a).\n")
        hits = _escape_minors(report)
        assert hits, f"symlink-loop must fail safe as MINOR: {[r.message for r in report.results]}"


class TestEscapeMessageHasNoHostPath:
    """The escape row names the link as written, never the resolved absolute host path.

    Lane C triage: the original fix printed `resolved target {resolved}`, an absolute
    host path (home folder, temp dir) in a report that is shared and committed.
    """

    @pytest.mark.parametrize(
        "body", ["See [x](../../outside.txt).\n", "Read `../../outside.txt` too.\n"], ids=["link", "backtick"]
    )
    def test_escape_message_omits_resolved_path(self, tmp_path: Path, body: str) -> None:
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, body)
        hits = _escape_minors(report)
        assert hits, [r.message for r in report.results]
        host_spellings = {str(tmp_path), str(tmp_path.resolve()), str(plugin), str(plugin.resolve())}
        for r in hits:
            assert "../../outside.txt" in r.message, r.message
            for spelling in host_spellings:
                assert spelling not in r.message, r.message


class TestMissingInsideTargetIsNotAnEscape:
    """Benign control (main-agent decision on the Batch 2 report): a path that stays INSIDE the
    plugin relative to the .md but is missing is a broken reference, never an escape.

    Only a FALLBACK candidate (plugin_root/<path>, plugin_root/skills/<path>/SKILL.md) climbs out
    with the `..` segments; judging that candidate turned a missing in-plugin file into a false
    "escape" (llm-externalizer census: WARNING -> MINOR).
    """

    def _card(self, tmp_path: Path, body: str) -> ValidationReport:
        plugin = _make_plugin(tmp_path)
        (plugin / "design" / "archived").mkdir(parents=True)
        card = plugin / "design" / "archived" / "card.md"
        card.write_text("# card\n" + body, encoding="utf-8")
        report = ValidationReport()
        validate_md_file_paths(md_file=card, plugin_root=plugin, report=report)
        return report

    def test_backtick_missing_inside_stays_warning(self, tmp_path: Path) -> None:
        report = self._card(tmp_path, "See `../../mcp-server/src/benchmark/discover.ts` here.\n")
        assert not _escape_minors(report), [r.message for r in report.results]
        assert any(r.level == "WARNING" and "Possible broken backtick path" in r.message for r in report.results), [
            f"{r.level}: {r.message}" for r in report.results
        ]

    def test_link_missing_inside_stays_broken_reference(self, tmp_path: Path) -> None:
        report = self._card(tmp_path, "See [x](../../mcp-server/src/benchmark/discover.ts).\n")
        assert not _escape_minors(report), [r.message for r in report.results]
        assert any(r.level == "MINOR" and "Broken file reference" in r.message for r in report.results), [
            f"{r.level}: {r.message}" for r in report.results
        ]


class TestLegitimateRefsStillPass:
    """A contained, existing reference still reports OK — no escape MINOR."""

    def test_backtick_legit_passes(self, tmp_path: Path) -> None:
        """A contained backtick path `references/chapter.md` → PASSED, no escape MINOR.

        (The original commit also tested a root-relative `/references/chapter.md`
        link as PASSED; that relies on the root-relative resolution of 91a136f2
        (TRDD-30CUE7FK), which this branch does not carry, so it is not asserted.)
        """
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, "Read `references/chapter.md` first.\n")
        assert not _escape_minors(report), f"legit backtick path must not escape: {[r.message for r in report.results]}"
        assert any(r.level == "PASSED" and "Backtick path OK" in r.message for r in report.results), (
            f"legit backtick path must report OK: {[r.message for r in report.results]}"
        )

    def test_plain_relative_legit_passes(self, tmp_path: Path) -> None:
        """`sibling.md` (a real sibling of router.md) → PASSED, no escape MINOR."""
        plugin = _make_plugin(tmp_path)
        report = _run_router(plugin, "See [x](sibling.md).\n")
        assert not _escape_minors(report), (
            f"legit plain-relative must not escape: {[r.message for r in report.results]}"
        )
        assert _passed(report, "sibling.md"), (
            f"legit plain-relative must report OK: {[r.message for r in report.results]}"
        )
