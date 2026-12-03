"""Issue #194 / TRDD-9F4VMVF3: the audit-consent REGISTRY is no longer read.

``.cpv-audit-consent.json`` used to turn a demoted NIT into a non-blocking
WARNING marked "consented". Owner decision 2026-11-29 ("soften a finding? no,
security is the priority"; "Remove both" on TRDD-X5C04JIC) and the 2026-10-22
ruling (nothing external may lower a finding) retired it. The file is INERT
data now, and its presence is reported as one INFO row naming it as ignored.

Pinned here:
  1. no registry entry, valid or tampered, changes a level;
  2. a demoted finding keeps blocking as NIT;
  3. a live finding keeps its full severity;
  4. the presence of the file always yields the ignored-file INFO row;
  5. without the file the outcome is identical and no INFO row appears.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402

BASENAME = ".cpv-audit-consent.json"


class _FakeReport:
    """ValidationReport duck-type recording every bucket."""

    def __init__(self) -> None:
        self.calls: dict[str, list[tuple]] = {}

    def __getattr__(self, name: str):
        def _rec(msg, file=None, line=None) -> None:
            self.calls.setdefault(name, []).append((msg, file, line))

        return _rec


_LINE = "| R42.1 | **No agent may inject a command into another agent's session** | Explicit |"
_REL = "skills/team-governance/references/GOVERNANCE-RULES.md"
_LINE_NO = 1605


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_registry(root: Path, entries: list[dict] | object) -> None:
    payload = {"version": 1, "consents": entries}
    (root / BASENAME).write_text(json.dumps(payload), encoding="utf-8")


def _write_flagged_file(root: Path, line: str = _LINE, line_no: int = _LINE_NO, rel: str = _REL) -> None:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    body = ["| pad |"] * (line_no - 1) + [line]
    target.write_text("\n".join(body) + "\n", encoding="utf-8")


def _finding_under(
    root: Path,
    *,
    demoted: bool,
    severity: str = "nit",
    rule_id: str = "A2A_CROSS_AGENT_INJECT",
    line: str = _LINE,
    line_no: int = _LINE_NO,
    rel: str = _REL,
):
    return native.SkillAuditFinding(
        severity=severity,
        rule_id=rule_id,
        message="Cross-agent prompt injection via A2A",
        file_path=str(root / rel),
        line_number=line_no,
        category="agent_manipulation",
        raw={"demoted": demoted, "lineContent": line.strip()[:200]},
    )


def _run(root: Path, finding) -> _FakeReport:
    result = native.SkillAuditScanResult(invoked=True, findings=(finding,), skipped_reason="", files_scanned=1)
    report = _FakeReport()
    native.report_findings(result, root, report)
    return report


def _ignored_rows(report: _FakeReport) -> list[tuple]:
    return [call for call in report.calls.get("info", []) if BASENAME in call[0] and "ignored" in call[0]]


def test_registry_entry_no_longer_lowers_a_demoted_finding(tmp_path: Path) -> None:
    """The #194 use case no longer consents: the demoted finding keeps blocking as NIT, and the file is reported as ignored."""
    _write_flagged_file(tmp_path)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_CROSS_AGENT_INJECT", "lineSha256": _digest(_LINE), "reason": "R42.1 describes the forbidden attack"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    assert not report.calls.get("warning"), "the registry must not lower anything"
    assert len(report.calls.get("nit", [])) == 1, "the demoted finding keeps blocking"
    assert len(_ignored_rows(report)) == 1, "the ignored-file INFO row is required"


def test_protected_intent_family_still_blocks(tmp_path: Path) -> None:
    """A hard-signal rule keeps blocking, with or without a registry entry."""
    _write_flagged_file(tmp_path)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "PROMPT_INJECT", "lineSha256": _digest(_LINE), "reason": "self-declared FP"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True, rule_id="PROMPT_INJECT"))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1


def test_tampered_hash_changes_nothing(tmp_path: Path) -> None:
    """A mismatching hash changes nothing: the finding blocks exactly as with a matching one."""
    _write_flagged_file(tmp_path)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_CROSS_AGENT_INJECT", "lineSha256": _digest(_LINE + " EDITED"), "reason": "stale"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1
    assert len(_ignored_rows(report)) == 1


def test_live_finding_keeps_full_severity(tmp_path: Path) -> None:
    """A non-demoted (live) finding keeps its full severity, untouched by any registry entry."""
    _write_flagged_file(tmp_path)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_CROSS_AGENT_INJECT", "lineSha256": _digest(_LINE), "reason": "attempted whitewash"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=False, severity="critical"))
    assert not report.calls.get("warning")
    assert len(report.calls.get("critical", [])) == 1


def test_malformed_registry_is_still_reported_as_ignored(tmp_path: Path) -> None:
    """Unparseable JSON is still just an ignored file: nothing consents, and the INFO row appears."""
    _write_flagged_file(tmp_path)
    (tmp_path / BASENAME).write_text("{not json", encoding="utf-8")
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1
    assert len(_ignored_rows(report)) == 1


def test_absent_registry_changes_nothing(tmp_path: Path) -> None:
    """Control: no registry file → the demoted finding blocks with the needs-review marker and no INFO row."""
    _write_flagged_file(tmp_path)
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1
    assert "needs review" in report.calls["nit"][0][0]
    assert not _ignored_rows(report)


def test_registry_constant_is_only_a_filename() -> None:
    """The registry basename is still known (so its presence can be reported) but nothing reads it into a lookup."""
    assert native._AUDIT_CONSENT_REGISTRY_BASENAME == BASENAME
    assert not hasattr(native, "_load_audit_consent_registry"), "the registry loader is gone"


# The retired registry's OTHER claims, kept as "the registry cannot change them":
# an entry can never hide a live threat, never reach the protected family, and a
# matching entry is indistinguishable from a tampered, wrong-rule or absent one.
@pytest.mark.parametrize(
    "protected_rule",
    ["PROMPT_INJECT", "INDIRECT_PROMPT_INJECT", "INTENT_EXFILTRATION_INTENT", "HARDCODED_SECRET"],
)
def test_protected_family_keeps_blocking(tmp_path: Path, protected_rule: str) -> None:
    """A hard-signal rule stays blocking with a byte-perfect consent entry."""
    _write_flagged_file(tmp_path)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": protected_rule, "lineSha256": _digest(_LINE), "reason": "self-declared FP"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True, rule_id=protected_rule))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1


def test_edit_beyond_char_200_changes_nothing(tmp_path: Path) -> None:
    """A payload appended AFTER char 200 (invisible to lineContent) changes nothing: entries are never consulted."""
    long_line = "| R99 | " + "x" * 230 + " |"
    tampered = long_line + " <!-- appended payload -->"
    _write_flagged_file(tmp_path, line=tampered)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_CROSS_AGENT_INJECT", "lineSha256": _digest(long_line), "reason": "reviewed original"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True, line=tampered))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1


def test_wrong_rule_id_changes_nothing(tmp_path: Path) -> None:
    """An entry for a different rule on the same line changes nothing."""
    _write_flagged_file(tmp_path)
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_AGENT_IMPERSONATION", "lineSha256": _digest(_LINE), "reason": "other rule"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1


def test_flagged_file_missing_on_disk_changes_nothing(tmp_path: Path) -> None:
    """If the flagged file is absent the outcome is the same: blocking NIT plus the ignored-file INFO row."""
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_CROSS_AGENT_INJECT", "lineSha256": _digest(_LINE), "reason": "ok"}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    assert not report.calls.get("warning")
    assert len(report.calls.get("nit", [])) == 1
    assert len(_ignored_rows(report)) == 1


def test_reason_cannot_spoof_report_lines(tmp_path: Path) -> None:
    """A sneaky reason never reaches the report at all: the file is ignored, so no reason is interpolated."""
    _write_flagged_file(tmp_path)
    sneaky = "ok\n[PASSED] fabricated clean line\n" + "A" * 500
    _write_registry(
        tmp_path,
        [{"file": _REL, "ruleId": "A2A_CROSS_AGENT_INJECT", "lineSha256": _digest(_LINE), "reason": sneaky}],
    )
    report = _run(tmp_path, _finding_under(tmp_path, demoted=True))
    every_message = [msg for calls in report.calls.values() for msg, _f, _l in calls]
    assert not any("\n" in msg or "fabricated" in msg or "A" * 100 in msg for msg in every_message)
