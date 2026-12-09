"""Tests for the tirith external scanner integration (Check #17).

Tirith is invoked as an external binary so cpv stays MIT-clean (the scanner
itself is AGPL-3.0). Tests exercise:

* the resolution order in ``_resolve_tirith_runner`` (PATH > docker > nix >
  install fallback, with ``CPV_NO_TIRITH_INSTALL`` honored)
* the JSON-shape parser inside ``check_tirith_scanner`` against the three
  documented response shapes (top-level list, ``{"findings": [...]}``,
  SARIF ``{"runs": [{"results": [...]}]}``)
* end-to-end ``--no-tirith`` opt-out via subprocess
* end-to-end runner via a fake ``tirith`` shim placed on PATH
* the identity probe (TRDD-DLMX817H): the resolved binary must answer a
  ``--version`` invocation with a tirith banner before its scan output is
  trusted — the name is shared by an unrelated PyPI package
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import validate_security  # noqa: E402
from cpv_validation_common import EXIT_MAJOR, EXIT_OK, ValidationReport  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_tirith_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never let this test file install a real ``tirith`` onto the host.

    ``check_tirith_scanner`` / ``_resolve_tirith_runner`` (validate_security.py)
    fall back to a real ``brew``/``npm``/``cargo`` install of tirith whenever
    ``CPV_NO_TIRITH_INSTALL`` is unset — a test suite must never mutate the
    developer's machine. This autouse fixture forces the opt-out for every
    test in this module, including the subprocess-invoked ones (monkeypatch's
    ``setenv`` mutates ``os.environ`` in place, which subprocess.run's default
    ``env=None`` inherits). Individual tests that already set the var
    explicitly are unaffected — setting it twice to the same value is a no-op.
    """
    monkeypatch.setenv("CPV_NO_TIRITH_INSTALL", "1")

# -----------------------------------------------------------------------------
# _resolve_tirith_runner — pure resolution logic
# -----------------------------------------------------------------------------


def test_resolver_prefers_path_when_tirith_present(monkeypatch: pytest.MonkeyPatch) -> None:
    """If tirith is already on PATH, no docker/nix probe is needed."""
    monkeypatch.setattr(
        validate_security.shutil, "which", lambda name: "/usr/local/bin/tirith" if name == "tirith" else None
    )
    runner = validate_security._resolve_tirith_runner()
    assert runner == (["tirith"], "local")


def test_resolver_falls_back_to_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """Docker is the second-preference runner — no install, no host mutation."""
    available = {"docker": "/usr/local/bin/docker"}
    monkeypatch.setattr(validate_security.shutil, "which", lambda name: available.get(name))
    runner = validate_security._resolve_tirith_runner()
    assert runner is not None
    prefix, mode = runner
    assert mode == "docker"
    assert prefix[0] == "docker"
    assert validate_security.TIRITH_IMAGE in prefix


def test_resolver_falls_back_to_nix(monkeypatch: pytest.MonkeyPatch) -> None:
    """Nix is preferred over auto-install when neither tirith nor docker is on PATH."""
    available = {"nix": "/run/current-system/sw/bin/nix"}
    monkeypatch.setattr(validate_security.shutil, "which", lambda name: available.get(name))
    runner = validate_security._resolve_tirith_runner()
    assert runner is not None
    prefix, mode = runner
    assert mode == "nix"
    assert prefix[:2] == ["nix", "run"]


def test_resolver_returns_none_when_install_opt_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """CPV_NO_TIRITH_INSTALL=1 disables the install fallback even when brew/npm/cargo are present."""
    available = {"brew": "/opt/homebrew/bin/brew"}  # would normally trigger install
    monkeypatch.setattr(validate_security.shutil, "which", lambda name: available.get(name))
    monkeypatch.setenv("CPV_NO_TIRITH_INSTALL", "1")
    assert validate_security._resolve_tirith_runner() is None


def test_resolver_returns_none_when_nothing_available(monkeypatch: pytest.MonkeyPatch) -> None:
    """No PATH hit, no docker, no nix, no installer probe — give up cleanly."""
    monkeypatch.setattr(validate_security.shutil, "which", lambda _name: None)
    monkeypatch.setenv("CPV_NO_TIRITH_INSTALL", "1")
    assert validate_security._resolve_tirith_runner() is None


# -----------------------------------------------------------------------------
# check_tirith_scanner — JSON shape parsing via fake-binary shim
# -----------------------------------------------------------------------------


def _write_shim(
    tmp_path: Path,
    name: str,
    json_payload: str,
    exit_code: int = 0,
    version_output: str = "tirith 0.4.2\n",
) -> Path:
    """Write a tiny POSIX shell shim that dispatches on argv[1].

    ``tirith --version`` answers ``version_output`` (the identity probe must
    see a tirith banner); any other invocation (the real scan) emits
    ``json_payload`` on stdout. This lets us drop a fake ``tirith`` binary
    onto PATH and exercise ``check_tirith_scanner`` end-to-end without ever
    touching docker, nix, or a real install.
    """
    shim = tmp_path / name
    # printf %s preserves the literal JSON without injecting trailing newlines
    # that would change downstream parsing semantics.
    shim.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then\n"
        f"    printf '%s\\n' {version_output!r}\n"
        "    exit 0\n"
        "fi\n"
        f"printf '%s' {json_payload!r}\n"
        f"exit {exit_code}\n"
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return shim


def _run_with_shim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    payload: str,
    exit_code: int = 0,
    version_output: str = "tirith 0.4.2\n",
) -> ValidationReport:
    """Place a fake ``tirith`` on PATH, run the check, return the populated report.

    ``tmp_path`` may name a subdirectory that does not exist yet (callers
    that run several shims in one test pass distinct names). ``version_output``
    is what the shim answers on ``--version`` (the identity probe)."""
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    _write_shim(bin_dir, "tirith", payload, exit_code, version_output)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    report = ValidationReport()
    validate_security.check_tirith_scanner(plugin, report)
    return report


def test_check_tirith_top_level_list(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Tirith JSON shape #1: bare list of finding objects."""
    payload = '[{"severity": "high", "rule": "pipe_to_interpreter", "message": "curl | bash detected", "file": "install.sh", "line": 42}]'
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    assert any("tirith pipe_to_interpreter" in m for m in msgs)
    # high → major severity
    assert any(r.level == "MAJOR" for r in report.results)


def test_check_tirith_findings_object(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Tirith JSON shape #2: ``{"findings": [...]}`` wrapper."""
    payload = '{"findings": [{"verdict": "block", "ruleId": "homograph", "description": "Cyrillic lookalike domain", "location": {"file": "README.md", "line": 7}}]}'
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    assert any("tirith homograph" in m for m in msgs)


def test_check_tirith_sarif_shape(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Tirith JSON shape #3: SARIF runs/results structure."""
    payload = (
        '{"runs": [{"results": [{"level": "low", "rule_id": "ansi_escape", "title": "ANSI escape sequence found"}]}]}'
    )
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    assert any("tirith ansi_escape" in m for m in msgs)
    # low → warning
    assert any(r.level == "WARNING" for r in report.results)


def test_check_tirith_empty_clean_run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Empty findings + exit 0 surfaces a PASSED message, no findings."""
    report = _run_with_shim(monkeypatch, tmp_path, "[]", exit_code=0)
    passed = [r.message for r in report.results if r.level == "PASSED"]
    assert any("tirith" in m and "no findings" in m for m in passed)


def test_check_tirith_nested_files_shape_trdd_dlmx817h(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Tirith 0.4.x shape #4: findings NESTED under ``files[].findings[]``.

    The 0.4.x scan JSON carries per-file objects (path on the parent,
    findings dicts with ``rule_id`` + uppercase severity, no file key of
    their own). Before the parser gained this branch, a REAL findings-present
    scan parsed as zero findings and read "external scan clean" — a silent
    FN confirmed first-hand 2026-09-26 (TRDD-DLMX817H).
    """
    payload = (
        '{"total_findings": 2, "schema_version": 5, "files": ['
        '{"path": "/abs/plugin/install.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "workflow_dangerous_trigger", "description": "pull_request_target with rw token"},'
        '{"severity": "MEDIUM", "rule_id": "workflow_unpinned_action", "description": "unpinned action"}'
        ']}]}'
    )
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    # Both findings survive the parse — the FN was 0.
    assert any("tirith workflow_dangerous_trigger" in m for m in msgs)
    assert any("tirith workflow_unpinned_action" in m for m in msgs)
    # Severity map works unchanged on 0.4.x casing/keys: HIGH → major, MEDIUM → minor.
    assert any(r.level == "MAJOR" for r in report.results)
    assert any(r.level == "MINOR" for r in report.results)
    # The parent files[].path is threaded so gitignore/self-scan filters can
    # see the path (file must not be empty).
    file_refs = [str(r.file or "") for r in report.results if "tirith" in r.message]
    assert all(refs for refs in file_refs), f"file lost on nested findings: {file_refs!r}"
    assert any("install.sh" in ref for ref in file_refs)


def test_check_tirith_nested_files_with_empty_file_list_is_clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Control: 0.4.x schema with files but NO findings still reads clean.

    Without this sibling, a fix that counts files[] entries could mislabel
    a genuinely clean scan as findings-present."""
    payload = '{"total_findings": 0, "files": [{"path": "/abs/plugin/x.sh", "findings": []}]}'
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    passed = [r.message for r in report.results if r.level == "PASSED"]
    blocking = [r for r in report.results if r.level in ("CRITICAL", "MAJOR", "MINOR", "NIT")]
    assert any("tirith" in m and "no findings" in m for m in passed)
    assert blocking == []


def test_check_tirith_nested_and_legacy_shapes_coexist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Both-shapes coexistence: files[].findings[] AND a top-level findings
    key must BOTH survive the parse.

    The legacy key loop originally ASSIGNED the top-level list, silently
    discarding whatever _flatten_nested_files had already appended — the
    next schema-drift FN (review round 8). This test pins the extend
    semantics: 2 nested + 1 top-level = EXACTLY 3 findings.

    The count pin is load-bearing, not cosmetic: presence-only assertions
    (any(...)) cannot catch a cardinality regression — if a future parser
    change re-flattens or double-appends, all three rule-id messages still
    appear but the counts are wrong. A dual-shape payload as a COMPATIBILITY
    MIRROR (same findings under both shapes) would then double-count; this
    test can't distinguish coexist-from-mirror, but it guarantees the
    count is whatever the shapes literally add up to, so a mirroring
    regression at least changes a pinned number instead of passing
    silently."""
    payload = (
        '{"total_findings": 3, "files": ['
        '{"path": "/abs/plugin/one.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_nested_one", "description": "nested finding one"}'
        "]},"
        '{"path": "/abs/plugin/two.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_nested_two", "description": "nested finding two"}'
        "]}],"
        '"findings": ['
        '{"severity": "medium", "rule": "rule_top_level", "message": "top level finding", "file": "three.sh"}'
        "]}"
    )
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    assert any("tirith rule_nested_one" in m for m in msgs)
    assert any("tirith rule_nested_two" in m for m in msgs)
    assert any("tirith rule_top_level" in m for m in msgs)
    # Cardinality pin: exactly the three findings the payload carries, no
    # double-emission and no drop.
    tirith_msgs = [m for m in msgs if "tirith rule_" in m]
    assert len(tirith_msgs) == 3, f"expected exactly 3 tirith findings, got {len(tirith_msgs)}: {tirith_msgs!r}"


def test_check_tirith_nested_files_with_empty_top_level_findings_survive(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The empty-shadow case the extend fix closed silently (review finding 3a):
    populated files[].findings[] PLUS an empty top-level ``findings: []``.

    Under the round-7 code the assign discarded the nested findings and the
    ``if not findings`` check then read the payload as CLEAN — a second FN
    sibling of the same root cause. Under extend they survive."""
    payload = (
        '{"total_findings": 2, "files": ['
        '{"path": "/abs/plugin/evil.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_shadow_a", "description": "shadowed by empty top-level"},'
        '{"severity": "HIGH", "rule_id": "rule_shadow_b", "description": "also shadowed"}'
        "]}],"
        '"findings": []}'
    )
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    assert any("tirith rule_shadow_a" in m for m in msgs)
    assert any("tirith rule_shadow_b" in m for m in msgs)
    blocking = [r for r in report.results if r.level in ("CRITICAL", "MAJOR", "MINOR", "NIT")]
    assert len(blocking) == 2, f"expected 2 blocking findings, got {len(blocking)}"


def test_check_tirith_total_findings_mismatch_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Schema-drift canary (review round 9): a parse that misses a shape
    leaves len(findings) short of the scanner's own total_findings count —
    the exact FN the 0.4.x nesting fix closed, now caught loudly.

    A parser regression that drops findings must NOT read clean again."""
    payload = (
        '{"total_findings": 2, "files": ['
        '{"path": "/abs/plugin/x.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_a", "description": "one"},'
        '{"severity": "HIGH", "rule_id": "rule_b", "description": "two"}'
        "]}],"
        '"other_findings_key": []}'
    )
    report = _run_with_shim(monkeypatch, tmp_path, payload)
    msgs = [r.message for r in report.results]
    # Neither legacy key matches, so the nested findings are the only ones —
    # count matches and NO canary warning fires.
    assert not any("total_findings" in m for m in msgs)
    assert any("tirith rule_a" in m for m in msgs)

    # Mismatch: the payload claims 5 but the parser can only see 2.
    payload_mismatch = (
        '{"total_findings": 5, "files": ['
        '{"path": "/abs/plugin/x.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_a", "description": "one"},'
        '{"severity": "HIGH", "rule_id": "rule_b", "description": "two"}'
        "]}]}"
    )
    report2 = _run_with_shim(monkeypatch, tmp_path / "mismatch", payload_mismatch)
    msgs2 = [r.message for r in report2.results]
    assert any("total_findings" in m and "UNVERIFIED" in m for m in msgs2), (
        f"canary did not fire on a count mismatch: {msgs2!r}"
    )

    # Control: a version that OMITS the field never warns (guarded canary —
    # presence-gated, so an older schema cannot false-WARN).
    payload_no_field = (
        '{"files": [{"path": "/abs/plugin/x.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_a", "description": "one"}'
        "]}]}"
    )
    report3 = _run_with_shim(monkeypatch, tmp_path / "nofield", payload_no_field)
    msgs3 = [r.message for r in report3.results]
    assert not any("total_findings" in m for m in msgs3)
    assert any("tirith rule_a" in m for m in msgs3)


def test_check_tirith_bool_total_findings_never_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Bool guard control (review round 9): a JSON bool `total_findings` (e.g.
    a schema that repurposed the key as a flag) must NEVER fire the canary —
    `isinstance(True, int)` is True in Python, so without the explicit
    `not isinstance(total_raw, bool)` gate a truthy mismatch would false-WARN."""
    payload = (
        '{"total_findings": true, "files": ['
        '{"path": "/abs/plugin/x.sh", "findings": ['
        '{"severity": "HIGH", "rule_id": "rule_a", "description": "one"}'
        "]}]}"
    )
    report = _run_with_shim(monkeypatch, tmp_path / "boolfield", payload)
    msgs = [r.message for r in report.results]
    # Counts "mismatch" (1 parsed vs bool True), but the bool guard keeps the
    # canary silent — the field is not a count.
    assert not any("UNVERIFIED" in m for m in msgs), f"canary fired on a bool total_findings: {msgs!r}"
    assert any("tirith rule_a" in m for m in msgs)


_SCHEMA5_DIR = REPO_ROOT / "tests" / "fixtures" / "tirith_schema5"


def _schema5(name: str) -> dict[str, Any]:
    """Load a captured tirith 0.5.0 schema-5 payload (TRDD-CUDV1TAB, issue #288).

    Fixtures are real captures with ONE edit: absolute home paths were made relative, and in large.json
    ``large/reports_dev/`` became ``large/content/`` so the dev-scratch path filter keeps the findings.
    ``original_serialized_bytes`` still describes the original capture, not the file on disk.
    """
    data: dict[str, Any] = json.loads((_SCHEMA5_DIR / name).read_text(encoding="utf-8"))
    return data


def _compact(data: dict[str, Any]) -> str:
    """Serialize one line: the shim embeds the payload in a shell single-quoted printf, so no raw newlines."""
    return json.dumps(data, separators=(",", ":"))


def _truncation_results(report: ValidationReport) -> list[Any]:
    """Results that name a truncated tirith scan."""
    return [r for r in report.results if "tirith" in r.message and "truncat" in r.message.lower()]


def test_check_tirith_truncated_payload_parses_priority_findings_and_blocks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Issue #288: a truncated schema-5 payload surfaces its priority findings AND a blocking UNVERIFIED result, never clean."""
    report = _run_with_shim(monkeypatch, tmp_path, _compact(_schema5("large.json")), exit_code=1)
    msgs = [r.message for r in report.results]
    assert any("tirith zero_width_chars" in m for m in msgs), f"priority_findings not parsed: {msgs!r}"
    trunc = _truncation_results(report)
    assert len(trunc) == 1, f"expected exactly one truncation finding: {msgs!r}"
    assert trunc[0].level == "MAJOR"
    assert "UNVERIFIED" in trunc[0].message and "313" in trunc[0].message
    assert not any(r.level == "PASSED" and "tirith" in r.message for r in report.results)
    # The omitted count explains the 32-vs-401 mismatch: the drift canary must not double-report it.
    assert not any("parser may not recognise" in m for m in msgs), f"canary double-reported: {msgs!r}"


def test_check_tirith_small_schema5_payload_has_no_truncation_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Control: the complete small schema-5 payload parses as before and carries no truncation finding."""
    report = _run_with_shim(monkeypatch, tmp_path, _compact(_schema5("small.json")), exit_code=1)
    msgs = [r.message for r in report.results]
    assert sum("tirith zero_width_chars" in m for m in msgs) == 1, f"small payload misparsed: {msgs!r}"
    assert _truncation_results(report) == []
    assert not any("UNVERIFIED" in m for m in msgs)


def test_check_tirith_truncation_flag_blocks_even_when_nothing_was_omitted(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """presentation_truncated=true with priority_findings_omitted=0 and every finding present still blocks."""
    data = _schema5("large.json")
    data["priority_findings_omitted"] = 0
    data["total_findings"] = len(data["priority_findings"])
    report = _run_with_shim(monkeypatch, tmp_path, _compact(data), exit_code=1)
    msgs = [r.message for r in report.results]
    assert any("tirith zero_width_chars" in m for m in msgs)
    trunc = _truncation_results(report)
    assert len(trunc) == 1 and trunc[0].level == "MAJOR", f"truncation flag did not block: {msgs!r}"
    assert "UNVERIFIED" in trunc[0].message


def test_check_tirith_truncated_payload_strict_exit_is_nonzero(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """--strict exit code (ValidationReport.exit_code_strict) is non-zero for a truncated payload, on the truncation alone."""
    report = _run_with_shim(monkeypatch, tmp_path, _compact(_schema5("large.json")), exit_code=1)
    assert report.exit_code_strict() != EXIT_OK
    # Isolate the truncation finding: downgrade every parsed finding to info so only it can block.
    data = _schema5("large.json")
    for item in data["priority_findings"]:
        item["severity"] = "info"
    report2 = _run_with_shim(monkeypatch, tmp_path / "info-only", _compact(data), exit_code=1)
    assert report2.exit_code_strict() == EXIT_MAJOR, [(r.level, r.message) for r in report2.results]


def test_check_tirith_count_mismatch_without_truncation_flags_keeps_canary(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A plain total_findings mismatch with every truncation flag false still fires the old canary and no truncation finding."""
    data = _schema5("small.json")
    data["total_findings"] = 5
    report = _run_with_shim(monkeypatch, tmp_path, _compact(data), exit_code=1)
    msgs = [r.message for r in report.results]
    assert any("total_findings" in m and "UNVERIFIED" in m for m in msgs), f"canary lost: {msgs!r}"
    assert _truncation_results(report) == []


# TRDD-AQDK6633: git flags that isolate the fixture from the machine git config (no signing, no hooks).
_GIT_ISOLATED = [
    "-c",
    "user.name=t",
    "-c",
    "user.email=t@t",
    "-c",
    "commit.gpgsign=false",
    "-c",
    "core.hooksPath=/dev/null",
]


def _commit_only(root: Path, tracked: list[str]) -> None:
    """A REAL repository with ONE commit holding exactly ``tracked``; every other file stays untracked."""
    subprocess.run(["git", "init", "-q", str(root)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(root), *_GIT_ISOLATED, "add", "--", *tracked], check=True, capture_output=True)
    subprocess.run(
        ["git", "-C", str(root), *_GIT_ISOLATED, "commit", "-q", "-m", "fixture"], check=True, capture_output=True
    )


def _tirith_gitignore_case(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, *, commit: bool) -> list[str]:
    """Plugin with ignored/a.md (gitignored) and src/b.md; a fake tirith reports both. Returns the result messages."""
    plugin = tmp_path / "plugin"
    (plugin / "ignored").mkdir(parents=True)
    (plugin / "src").mkdir()
    (plugin / ".gitignore").write_text("ignored/\n", encoding="utf-8")
    (plugin / "ignored" / "a.md").write_text("x\n", encoding="utf-8")
    (plugin / "src" / "b.md").write_text("y\n", encoding="utf-8")
    if commit:
        _commit_only(plugin, [".gitignore", "src/b.md"])
    items = [
        {
            "path": str(plugin / "ignored" / "a.md"),
            "rule_id": "rule_ignored",
            "severity": "HIGH",
            "title": "t",
            "description": "d",
        },
        {
            "path": str(plugin / "src" / "b.md"),
            "rule_id": "rule_tracked",
            "severity": "HIGH",
            "title": "t",
            "description": "d",
        },
    ]
    data = {"schema_version": 5, "total_findings": 2, "priority_findings": items, "priority_findings_omitted": 0}
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    _write_shim(bin_dir, "tirith", _compact(data), 1)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    report = ValidationReport()
    validate_security.check_tirith_scanner(plugin, report)
    return [r.message for r in report.results]


# TRDD-AQDK6633: rewritten from a no-git fixture; owner answers 2026-11-29 (no git, empty .git) now scan everything; committed repo keeps tracked-files scope.
def test_check_tirith_priority_findings_go_through_the_gitignore_filter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """priority_findings items hit the same post-parse gitignore filter as files[].findings[]: in a committed repo
    gitignored untracked dropped, tracked kept."""
    msgs = _tirith_gitignore_case(monkeypatch, tmp_path, commit=True)
    assert any("tirith rule_tracked" in m for m in msgs), msgs
    assert not any("tirith rule_ignored" in m for m in msgs), msgs


def test_check_tirith_priority_findings_kept_without_git(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """TRDD-AQDK6633 owner answer 2026-11-29: with no git, a gitignored priority finding is kept."""
    msgs = _tirith_gitignore_case(monkeypatch, tmp_path, commit=False)
    assert any("tirith rule_tracked" in m for m in msgs), msgs
    assert any("tirith rule_ignored" in m for m in msgs), msgs


# TRDD-AQDK6633: rewritten from a no-git fixture; the name skip is kept on a committed repo (dir untracked, not ignored); its reversal where git proves nothing is a main-agent reading, re-askable, not an owner ruling.
def test_check_tirith_truncation_blocks_when_every_priority_finding_is_dev_scratch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Committed repo: every priority finding under an untracked dev-scratch path is filtered out, yet the truncation MAJOR still blocks --strict."""
    plugin = tmp_path / "plugin"
    (plugin / "reports_dev").mkdir(parents=True)
    (plugin / "README.md").write_text("# ok\n", encoding="utf-8")
    (plugin / "reports_dev" / "x.md").write_text("x\n", encoding="utf-8")
    _commit_only(plugin, ["README.md"])
    data = _schema5("large.json")
    data["priority_findings"] = [
        {
            "path": "reports_dev/x.md",
            "rule_id": "rule_dev_scratch",
            "severity": "HIGH",
            "title": "t",
            "description": "d",
        }
    ]
    # Inline shim: _run_with_shim creates tmp_path/plugin itself and would collide with the committed repo.
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir()
    _write_shim(bin_dir, "tirith", _compact(data), 1)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    report = ValidationReport()
    validate_security.check_tirith_scanner(plugin, report)
    msgs = [r.message for r in report.results]
    assert not any("tirith rule_dev_scratch" in m for m in msgs), f"dev-scratch finding not filtered: {msgs!r}"
    trunc = _truncation_results(report)
    assert len(trunc) == 1 and trunc[0].level == "MAJOR", msgs
    assert report.exit_code_strict() == EXIT_MAJOR
    assert not any(r.level == "PASSED" and "tirith" in r.message for r in report.results)


def test_check_tirith_dev_scratch_priority_finding_kept_without_git(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """TRDD-AQDK6633 (main-agent reading, re-askable): with no git a reports_dev/ finding is kept; the truncation MAJOR still blocks."""
    data = _schema5("large.json")
    data["priority_findings"] = [
        {
            "path": "reports_dev/x.md",
            "rule_id": "rule_dev_scratch",
            "severity": "HIGH",
            "title": "t",
            "description": "d",
        }
    ]
    report = _run_with_shim(monkeypatch, tmp_path, _compact(data), exit_code=1)
    msgs = [r.message for r in report.results]
    assert any("tirith rule_dev_scratch" in m for m in msgs), f"no-git dev-scratch finding dropped: {msgs!r}"
    trunc = _truncation_results(report)
    assert len(trunc) == 1 and trunc[0].level == "MAJOR", msgs


def test_check_tirith_both_shapes_count_each_finding_once(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A complete payload with files[] AND priority_findings counts a shared finding once; a priority-only item still shows."""
    data = _schema5("small.json")
    shared = dict(data["files"][0]["findings"][0], path=data["files"][0]["path"])
    shared.pop("evidence", None)
    extra = {"path": "small/other.md", "rule_id": "rule_priority_only", "severity": "HIGH", "title": "t", "description": "d"}
    data["priority_findings"] = [shared, extra]
    data["priority_findings_omitted"] = 0
    data["total_findings"] = 2
    report = _run_with_shim(monkeypatch, tmp_path, _compact(data), exit_code=1)
    msgs = [r.message for r in report.results]
    assert sum("tirith zero_width_chars" in m for m in msgs) == 1, f"shared finding counted twice: {msgs!r}"
    assert any("tirith rule_priority_only" in m for m in msgs), f"priority-only item dropped: {msgs!r}"
    assert not any("UNVERIFIED" in m for m in msgs), f"canary or truncation fired: {msgs!r}"


def test_check_tirith_unavailable_emits_one_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """When no runner is reachable + install is disabled, one WARNING is added."""
    monkeypatch.setattr(validate_security.shutil, "which", lambda _name: None)
    monkeypatch.setenv("CPV_NO_TIRITH_INSTALL", "1")
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    report = ValidationReport()
    validate_security.check_tirith_scanner(plugin, report)
    warnings = [r.message for r in report.results if r.level == "WARNING"]
    assert any("tirith" in m for m in warnings)


# -----------------------------------------------------------------------------
# Identity probe (TRDD-DLMX817H) — the resolved binary must answer a tirith
# version banner before its scan output is trusted.
# -----------------------------------------------------------------------------


def test_identity_probe_passes_version_banner_scan_proceeds(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Probe answers 'tirith 0.4.2' → identity plausible → scan proceeds and
    findings parse exactly as before the probe existed."""
    payload = '[{"severity": "high", "rule": "pipe_to_interpreter", "message": "curl | bash detected", "file": "install.sh", "line": 42}]'
    report = _run_with_shim(monkeypatch, tmp_path, payload, version_output="tirith 0.4.2\n")
    msgs = [r.message for r in report.results]
    assert any("tirith pipe_to_interpreter" in m for m in msgs), f"scan did not proceed: {msgs!r}"
    assert not any("UNVERIFIED" in m for m in msgs), f"probe warned on a correct banner: {msgs!r}"


def test_identity_probe_rejects_wrong_binary(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Probe answers 'wamp-monitor 1.0' (the same-named PyPI package) →
    UNVERIFIED WARNING, scan NOT run, no findings reported."""
    payload = '[{"severity": "high", "rule": "would_have_been_a_finding", "message": "x", "file": "y.sh", "line": 1}]'
    report = _run_with_shim(monkeypatch, tmp_path, payload, version_output="wamp-monitor 1.0\n")
    msgs = [r.message for r in report.results]
    assert any("UNVERIFIED" in m and "version probe" in m for m in msgs), f"no UNVERIFIED warning: {msgs!r}"
    assert not any("would_have_been_a_finding" in m for m in msgs), "scan RAN against the wrong binary"
    assert any("shared by an unrelated PyPI package" in m for m in msgs)
    # The scanner-unavailable advisory is a different finding; only the probe
    # warning may appear here.
    assert not any("scanner not available" in m for m in msgs)


def test_identity_probe_timeout_is_unverified_not_clean(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Probe hangs past its timeout (a real TimeoutExpired) → cannot identify →
    UNVERIFIED WARNING, scan NOT run — 'cannot check is never clean'.

    The probe budget is monkeypatched to 1s and the shim sleeps 5s, so the
    test exercises the actual timeout branch in ~1s instead of burning the
    production 10s budget."""
    payload = '[{"severity": "high", "rule": "never_seen", "message": "x", "file": "y.sh", "line": 1}]'
    bin_dir = tmp_path / "fake-bin"
    bin_dir.mkdir(parents=True)
    shim = bin_dir / "tirith"
    shim.write_text(
        "#!/bin/sh\n"
        "if [ \"$1\" = \"--version\" ]; then\n"
        "    sleep 5\n"
        "    exit 0\n"
        "fi\n"
        f"printf '%s' {payload!r}\n"
        "exit 0\n"
    )
    shim.chmod(shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setattr(validate_security, "_TIRITH_PROBE_TIMEOUT", 1)
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    report = ValidationReport()
    validate_security.check_tirith_scanner(plugin, report)
    msgs = [r.message for r in report.results]
    assert any("UNVERIFIED" in m and "probe" in m for m in msgs), f"no UNVERIFIED warning: {msgs!r}"
    assert not any("never_seen" in m for m in msgs), "scan RAN after a failed probe"
    assert any("could not" in m or "timed out" in m for m in msgs), (
        f"warning must name the probe failure mode: {msgs!r}"
    )



# -----------------------------------------------------------------------------
# CLI integration — tirith always runs (no opt-out flag)
# -----------------------------------------------------------------------------


def test_tirith_always_runs_via_cli(tmp_path: Path) -> None:
    """tirith ALWAYS runs from the CLI — there is no opt-out flag.

    The validator was changed so external scanners are no longer optional.
    Each scanner self-skips with an INFO marker if its source binary cannot
    be resolved on PATH or installed from its source URL.

    Reproducer: build a minimal plugin tree, run validate_security.py with
    ``CPV_NO_TIRITH_INSTALL=1`` (suppresses auto-install). When tirith is
    absent from PATH, the scan still INVOKES the tirith check — the check
    self-skips and emits a "tirith: scanner not available" message. That
    presence is the contract we now assert.

    The legacy ``--no-tirith`` flag was removed; passing it would cause an
    argparse "unrecognized arguments" error.
    """
    plugin = tmp_path / "demo-plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text(
        '{"name": "demo", "version": "0.0.1", "description": "test"}\n'
    )

    env = {**os.environ, "CPV_NO_TIRITH_INSTALL": "1"}
    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "validate_security.py"),
            str(plugin),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode in (0, 1, 2, 3), f"unexpected exit {result.returncode}\nstderr: {result.stderr}"
    # tirith runs unconditionally now. When the scanner binary is absent and
    # auto-install is disabled, the check_tirith_scanner step self-skips and
    # emits an advisory message starting with "tirith". That advisory IS the
    # signal we use to confirm the check ran end-to-end.
    import json as _json

    payload = _json.loads(result.stdout)
    messages = [r.get("message", "") for r in payload.get("results", [])]
    tirith_msgs = [m for m in messages if m.lower().startswith("tirith")]
    # Either the tirith check ran and self-skipped (one of: scanner not
    # available, install disabled, install failed) OR — when an operator
    # has tirith available locally — it produced findings/PASSED messages.
    # Either way we expect at least one tirith-prefixed message to confirm
    # the always-runs contract.
    assert tirith_msgs, (
        "Expected at least one 'tirith' message confirming the check ran. "
        "External scanners are now non-optional; the check should self-skip "
        "with an advisory rather than being silently bypassed."
    )


def test_legacy_no_tirith_flag_is_rejected(tmp_path: Path) -> None:
    """Old ``--no-tirith`` flag was removed; argparse must reject it.

    Tests the negative side of the contract change: callers passing the
    legacy opt-out flag get an explicit error rather than silently having
    the flag ignored. This guarantees no caller ever thinks they're
    skipping the scanner when in fact they aren't.
    """
    plugin = tmp_path / "demo-plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "demo", "version": "0.0.1"}\n')

    result = subprocess.run(
        [
            sys.executable,
            str(REPO_ROOT / "scripts" / "validate_security.py"),
            str(plugin),
            "--no-tirith",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "unrecognized arguments" in result.stderr or "--no-tirith" in result.stderr


# -----------------------------------------------------------------------------
# TRDD-21ES7XEX defect B — proof that this file's autouse fixture actually
# stops _resolve_tirith_runner from installing a real binary onto the host.
# -----------------------------------------------------------------------------


def test_no_real_install_attempted_under_the_autouse_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the module's autouse ``CPV_NO_TIRITH_INSTALL`` fixture in effect,
    forcing the "tirith not found" branch (no tirith/docker/nix on PATH) must
    never invoke brew/npm/cargo — verified by recording every subprocess.run
    call ``_resolve_tirith_runner`` makes, not by trusting its return value.
    """
    # Only the three installer probe binaries resolve; tirith/docker/nix don't.
    monkeypatch.setattr(
        validate_security.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"brew", "npm", "cargo"} else None,
    )
    install_calls: list[list[str]] = []
    real_run = validate_security.subprocess.run

    def _recording_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        install_calls.append(argv)
        kwargs.pop("timeout", None)
        return real_run(["true"], **kwargs)  # type: ignore[no-any-return]

    monkeypatch.setattr(validate_security.subprocess, "run", _recording_run)

    runner = validate_security._resolve_tirith_runner()

    assert runner is None, "opted out — no install fallback should ever resolve to a runner"
    assert install_calls == [], f"CPV_NO_TIRITH_INSTALL=1 must block every install attempt; got {install_calls}"


def test_control_without_the_opt_out_the_same_setup_would_install(monkeypatch: pytest.MonkeyPatch) -> None:
    """Negative control: with the SAME setup as the test above but
    ``CPV_NO_TIRITH_INSTALL`` explicitly cleared, ``_resolve_tirith_runner``
    DOES attempt an install — proving the assertion above can actually fail
    (i.e. it is not vacuously true regardless of the guard)."""
    monkeypatch.delenv("CPV_NO_TIRITH_INSTALL", raising=False)
    monkeypatch.setattr(
        validate_security.shutil,
        "which",
        lambda name: f"/usr/bin/{name}" if name in {"brew", "npm", "cargo"} else None,
    )
    install_calls: list[list[str]] = []
    real_run = validate_security.subprocess.run

    def _recording_run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        install_calls.append(argv)
        kwargs.pop("timeout", None)
        return real_run(["true"], **kwargs)  # type: ignore[no-any-return]

    monkeypatch.setattr(validate_security.subprocess, "run", _recording_run)

    validate_security._resolve_tirith_runner()

    assert install_calls, "control setup should attempt an install when the opt-out is cleared"
    assert install_calls[0] == ["brew", "install", "sheeki03/tap/tirith"]
