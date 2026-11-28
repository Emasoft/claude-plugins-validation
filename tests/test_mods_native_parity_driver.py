"""Tests of scripts/cpv_mods_native_parity.py that need no claude CLI (TRDD-29QP66H2).

The CPV half on three tracked fixture cases, the gate decision of compare_case, the manifest parser,
and the exit code when the CLI is missing. The full native comparison runs in CI only
(.github/workflows/mods-native-parity.yml); real fixture files, no mocks.
"""

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

from cpv_mod_register_scan import _EVENT_NAMES, EVENT_TABLE_CLAUDE_VERSION  # noqa: E402
from cpv_mods_native_parity import (  # noqa: E402
    DEFAULT_FIXTURES,
    EXIT_CLI_UNUSABLE,
    Finding,
    ManifestError,
    _drift_pin_text,
    case_dirs,
    compare_case,
    cpv_findings,
    load_manifest,
    rules_of,
)

CASES = DEFAULT_FIXTURES / "cases"
MANIFEST = DEFAULT_FIXTURES / "manifest.json"
# The native message of p08-unknown-event, as claude 2.1.332 printed it (path replaced by <D>).
P08_NATIVE = "p08-unknown-event: <D>/hooks/register.js:2: \"tool.cal\" is not an event"


def test_cpv_half_gives_c1_with_native_sentence_and_line():
    """p08-unknown-event: CPV tags C1 on line 2 with the sentence native prints."""
    findings = cpv_findings(CASES / "p08-unknown-event")
    c1 = [f for f in findings if "C1" in f.rules]
    assert c1, findings
    assert {f.line for f in c1} == {2}
    assert any("\"tool.cal\" is not an event" in f.message for f in c1)
    assert rules_of(findings) == load_manifest(MANIFEST).cases["p08-unknown-event"].native_rules


def test_cpv_half_gives_the_undeclared_state_reference():
    """s-atom-undeclared-key: CPV tags C6 for the same plugin.key native names."""
    findings = cpv_findings(CASES / "s-atom-undeclared-key")
    assert rules_of(findings) == ("C6",)
    assert any("s-atom-undeclared-key.count is not declared: " in f.message for f in findings)


def test_cpv_half_is_silent_on_the_all_events_case():
    """e-all-events hooks every 2.1.332 event and passes natively: CPV tags no rule."""
    assert load_manifest(MANIFEST).cases["e-all-events"].native_verdict == "PASS"
    assert cpv_findings(CASES / "e-all-events") == []


def test_compare_fails_on_cpv_only_rule_and_cpv_only_line():
    """A CPV rule native lacks is cpv-only, and a CPV C1 line native lacks is a cpv-only detail."""
    cpv = cpv_findings(CASES / "p08-unknown-event")
    expected = load_manifest(MANIFEST).cases["p08-unknown-event"]
    same = compare_case("p08", [Finding(frozenset({"C1"}), "ERROR", P08_NATIVE, 2)], "ERROR", cpv, expected)
    assert same.status == {"C1": "both"} and same.cpv_only_detail == []
    moved = P08_NATIVE.replace(":2:", ":3:")
    shifted = compare_case("p08", [Finding(frozenset({"C1"}), "ERROR", moved, 3)], "ERROR", cpv, expected)
    assert shifted.cpv_only_detail == ["C1 line 2"]
    alone = compare_case("p08", [], "PASS", cpv, expected)
    assert alone.status == {"C1": "cpv-only"}


def test_tracked_manifest_matches_the_case_directories():
    """The tracked manifest parses, names each of the 239 case directories once, and pins 2.1.332."""
    manifest = load_manifest(MANIFEST)
    assert manifest.claude_version == "2.1.332"
    assert set(manifest.cases) == set(case_dirs(CASES))
    assert len(manifest.cases) == 239
    assert sum(c.native_verdict == "PASS" for c in manifest.cases.values()) == 89


@pytest.mark.parametrize(
    "bad_case",
    [
        {"name": "p00-baseline", "native_verdict": "PASS", "native_rules": ["C10"]},
        {"name": "../p00-baseline", "native_verdict": "PASS", "native_rules": []},
        {"name": "p00-baseline", "native_verdict": "MAYBE", "native_rules": []},
        {"name": "p00-baseline", "native_verdict": "ERROR", "native_rules": ["C5", "C1"]},
    ],
)
def test_malformed_manifest_case_is_refused(tmp_path, bad_case):
    """An unknown rule, a path-like name, a bad verdict or unsorted rules raise ManifestError."""
    document = json.loads(MANIFEST.read_text(encoding="utf-8"))
    document["cases"] = [bad_case]
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(ManifestError):
        load_manifest(path)


def test_missing_cli_exits_2_and_never_passes(tmp_path):
    """With no claude CLI at the given path the driver exits 2, says why, and records it in --out."""
    out = tmp_path / "result.json"
    proc = subprocess.run(
        [
            sys.executable,
            str(REPO / "scripts" / "cpv_mods_native_parity.py"),
            "--claude",
            str(tmp_path / "no-such-claude"),
            "--out",
            str(out),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == EXIT_CLI_UNUSABLE, proc.stdout + proc.stderr
    assert "CLI unusable" in proc.stderr
    assert json.loads(out.read_text(encoding="utf-8"))["exit_code"] == EXIT_CLI_UNUSABLE


def test_event_table_pin_matches_manifest_and_workflow():
    """TRDD-29QP66H2 (C1 pin): the scanner constant, manifest claude_version, workflow CLAUDE_CODE_VERSION and table size agree."""
    assert load_manifest(MANIFEST).claude_version == EVENT_TABLE_CLAUDE_VERSION
    workflow = (REPO / ".github" / "workflows" / "mods-native-parity.yml").read_text(encoding="utf-8")
    pinned = re.search(r"CLAUDE_CODE_VERSION:\s*\"([^\"]+)\"", workflow)
    assert pinned is not None
    assert pinned.group(1) == EVENT_TABLE_CLAUDE_VERSION
    assert len(_EVENT_NAMES) == 171


def test_drift_pin_text_warns_only_when_the_cli_is_not_the_pinned_release():
    """TRDD-29QP66H2 (C1 pin): drift prints a `::warning` annotation naming both versions only when the CLI is not the pinned release."""
    text, pin_matches = _drift_pin_text(EVENT_TABLE_CLAUDE_VERSION)
    assert pin_matches is True
    assert "::warning" not in text
    assert EVENT_TABLE_CLAUDE_VERSION in text
    text, pin_matches = _drift_pin_text("9.9.999")
    assert pin_matches is False
    warning = [line for line in text.splitlines() if line.startswith("::warning")]
    assert len(warning) == 1
    assert EVENT_TABLE_CLAUDE_VERSION in warning[0] and "9.9.999" in warning[0]
