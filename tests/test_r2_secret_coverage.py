"""R2 (TRDD-GOXSY4RT): secrets and private usernames in skipped paths are reported.

Two holes, both "a skip meant for one rule hid a leak from another":

1. ``check_trufflehog`` dropped every finding whose path looked like a test
   (``tests/``, ``fixtures/``, ``test_*.py``). A committed secret is a leak
   wherever it sits. The skip also keyed on the ABSOLUTE path trufflehog
   emits, so a plugin checked out under any ``/tests/`` directory lost every
   finding.
2. ``validate_no_absolute_paths`` ran the CRITICAL private-username scan only
   on files that survived the portability rule's skips (``rules/*.json``,
   vendored / excluded trees), so a real username in one of those was never
   seen.

Every test here is two-sided: the leak fires, and a control proves the test
can tell the difference.
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cpv_validation_common as ccm  # noqa: E402
from cpv_validation_common import (  # noqa: E402
    EXAMPLE_USERNAMES,
    PRIVATE_INFO_SKIP_DIRS,
    ValidationReport,
    is_vendored_path,
    scan_file_for_private_usernames,
    validate_no_absolute_paths,
)
from validate_security import _is_test_file_path, check_trufflehog  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

# Tokens are assembled at runtime so THIS file carries no live-looking secret
# (GitHub push protection and CPV's own scanners would otherwise flag it).
_SLACK = "xo" + "xb-" + "1234567890" + "-" + "1234567890123" + "-" + "aBcDeFgHiJkLmNoPqRsTuVwX"
_GITHUB = "gh" + "p_" + "Q7zR2mK9vT4xW1bN8cJ5hL3pF6sD0aY2eU9i"

_LEAK_USER = "zqleakuser"

# Text where `dev` and _LEAK_USER appear only as non-home segments or inside
# other words. Shared by the no-fire test and its mutation proof.
_CLEAN_TEXT = (
    "mounted at /opt/device/x and /srv/devices/y\n"
    f"see /Users/{_LEAK_USER}ish/notes and /home/x{_LEAK_USER}/y\n"
    "the dev team and our device driver\n"
    "redirect to /dev/null, build in /opt/dev/x\n"
)


def _make_plugin(root: Path) -> Path:
    plugin = root / "third-party-plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin" / "plugin.json").write_text('{"name": "third-party-plugin"}\n')
    return plugin


def _findings_for(report: ValidationReport, needle: str) -> list:
    return [r for r in report.results if r.message.startswith("trufflehog") and r.file and needle in r.file]


def _private_criticals(report: ValidationReport, rel: str) -> list:
    return [
        r
        for r in report.results
        if r.level == "CRITICAL" and r.message.startswith("Private path leaked") and r.file == rel
    ]


def _portability_findings(report: ValidationReport, rel: str) -> list:
    return [r for r in report.results if r.message.startswith("Absolute path found") and r.file == rel]


# ---------------------------------------------------------------------------
# 1. trufflehog reports secrets in test paths
# ---------------------------------------------------------------------------


def test_trufflehog_reports_secret_in_test_fixture_and_in_scripts(tmp_path: Path) -> None:
    """A token in tests/fixtures/x.py is reported, like the same token in scripts/x.py."""
    # A missing binary must FAIL this test: check_trufflehog would return 0
    # with a WARNING and every "finding present" assertion would fail for a
    # misleading reason.
    assert shutil.which("trufflehog"), "trufflehog is a CPV dependency and must be installed for this test"

    plugin = _make_plugin(tmp_path)
    body = f'SLACK = "{_SLACK}"\nGH = "{_GITHUB}"\n'
    (plugin / "tests" / "fixtures").mkdir(parents=True)
    (plugin / "tests" / "fixtures" / "x.py").write_text(body)
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "x.py").write_text(body)

    # Non-vacuity: the fixture path IS one the removed skip would have dropped.
    assert _is_test_file_path("tests/fixtures/x.py") is True

    report = ValidationReport()
    check_trufflehog(plugin, report)

    fixture_hits = _findings_for(report, "tests/fixtures/x.py")
    control_hits = _findings_for(report, "scripts/x.py")
    assert control_hits, f"control: scripts/x.py secret not reported: {[r.message for r in report.results]}"
    assert fixture_hits, "secret under tests/fixtures/ was dropped — the test-path skip is back"
    # The control is not in a test path, so it keeps its undemoted tier;
    # the fixture copy may be demoted one tier but must still be a finding.
    assert all(r.level in ("CRITICAL", "MAJOR") for r in control_hits)
    assert all(r.level in ("CRITICAL", "MAJOR", "MINOR") for r in fixture_hits)


# ---------------------------------------------------------------------------
# 2. private-username scan runs on files the portability rule skips
# ---------------------------------------------------------------------------


def _live_example_usernames() -> set[str]:
    """The CURRENT ``EXAMPLE_USERNAMES`` placeholders, imported live rather than hardcoded.

    The fixture needs one name that ``_get_private_usernames`` will REJECT as a
    placeholder, so that its final assertion (``example not in
    PRIVATE_USERNAMES``) actually exercises the env-var path. Hardcoding a name
    made these 3 tests break the day that name left the set (GOXSY4RT
    cherry-pick onto 5.33.0), which is a test defect, not a product one.
    """
    return set(EXAMPLE_USERNAMES)

@pytest.fixture
def leak_user(monkeypatch: pytest.MonkeyPatch) -> str:
    """Make the private-username list exactly what CLAUDE_PRIVATE_USERNAMES says (plus this host)."""
    example = next(iter(sorted(_live_example_usernames())))
    assert example in EXAMPLE_USERNAMES
    monkeypatch.setenv("CLAUDE_PRIVATE_USERNAMES", f"{_LEAK_USER},{example}")
    monkeypatch.setattr(ccm, "PRIVATE_USERNAMES", ccm._get_private_usernames())
    assert _LEAK_USER in ccm.PRIVATE_USERNAMES
    assert example not in ccm.PRIVATE_USERNAMES
    return _LEAK_USER


def test_private_username_in_rules_json_is_critical(tmp_path: Path, leak_user: str) -> None:
    """rules/foo.json is skipped by the portability rule but still gets the CRITICAL scan."""
    plugin = _make_plugin(tmp_path)
    (plugin / "rules").mkdir()
    (plugin / "rules" / "foo.json").write_text(f'{{"cache": "/Users/{leak_user}/cache/db"}}\n')
    (plugin / "rules" / "bar.json").write_text('{"cache": "/Users/john/cache/db"}\n')

    report = ValidationReport()
    validate_no_absolute_paths(plugin, report, respect_gitignore=False)

    assert _private_criticals(report, "rules/foo.json"), "private username in rules/*.json not reported"
    # Example username is not a leak.
    assert not _private_criticals(report, "rules/bar.json")
    # Portability scope unchanged: rules/*.json is still out of that rule's scope.
    assert not _portability_findings(report, "rules/foo.json")
    assert not _portability_findings(report, "rules/bar.json")


def _vendored_fixture(tmp_path: Path, leak_user: str) -> tuple[Path, str, str]:
    """A plugin repo (git init + staged manifest, no commit) with an untracked third_party/lib/ holding a leak."""
    plugin = _make_plugin(tmp_path)
    vend = plugin / "third_party" / "lib"
    vend.mkdir(parents=True)
    (vend / "notes.md").write_text(f"built on /home/{leak_user}/src/lib\n")
    (vend / "example.md").write_text("built on /home/john/src/lib\n")
    subprocess.run(
        ["git", "init", "-q", str(plugin)], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(plugin), "add", ".claude-plugin"],
        check=True,
        capture_output=True,
    )
    return plugin, str(Path("third_party") / "lib" / "notes.md"), str(Path("third_party") / "lib" / "example.md")


def test_private_username_in_vendored_dir_is_critical(tmp_path: Path, leak_user: str) -> None:
    """A vendored file is skipped by the portability rule but still gets the CRITICAL scan."""
    plugin, rel, rel_example = _vendored_fixture(tmp_path, leak_user)
    # Non-vacuity: the walker reaches this dir, and the portability rule skips it.
    # ``is_vendored_path`` only exempts content git does NOT track inside a real
    # repository (a commit and a tracked file, TRDD-AQDK6633), so the fixture must
    # BE one: otherwise the assertion is unsatisfiable and this test could never
    # distinguish a skip from a scan. Hooks and global excludes are off so the
    # machine pre-commit hook cannot refuse the fixture.
    subprocess.run(
        [
            "git", "-C", str(plugin),
            "-c", "core.excludesFile=/dev/null", "-c", "core.hooksPath=/dev/null",
            "-c", "user.email=t@t.t", "-c", "user.name=t",
            "commit", "-qm", "x",
        ],
        check=True,
        capture_output=True,
    )
    assert "third_party" not in PRIVATE_INFO_SKIP_DIRS
    assert is_vendored_path(Path(rel), plugin)

    report = ValidationReport()
    validate_no_absolute_paths(plugin, report, respect_gitignore=False)

    assert _private_criticals(report, rel), "private username in a vendored file not reported"
    assert not _private_criticals(report, rel_example)
    assert not _portability_findings(report, rel)
    assert not _portability_findings(report, rel_example)


def test_private_username_in_vendored_dir_of_a_no_commit_repo_is_critical(tmp_path: Path, leak_user: str) -> None:
    """TRDD-AQDK6633 twin: with no commit nothing is proven vendored, so both rules scan the file."""
    plugin, rel, rel_example = _vendored_fixture(tmp_path, leak_user)
    assert not is_vendored_path(Path(rel), plugin)

    report = ValidationReport()
    validate_no_absolute_paths(plugin, report, respect_gitignore=False)

    assert _private_criticals(report, rel), "private username in an unproven vendored file not reported"
    assert not _private_criticals(report, rel_example)
    assert _portability_findings(report, rel)


def test_portability_rule_still_fires_on_ordinary_file(tmp_path: Path, leak_user: str) -> None:
    """Control: outside the skipped scopes both rules fire, so the scope assertions above mean something."""
    plugin = _make_plugin(tmp_path)
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "run.sh").write_text(f'DATA="/Users/{leak_user}/data/x"\n')

    report = ValidationReport()
    validate_no_absolute_paths(plugin, report, respect_gitignore=False)

    rel = str(Path("scripts") / "run.sh")
    assert _private_criticals(report, rel)
    assert _portability_findings(report, rel)


# ---------------------------------------------------------------------------
# 3. the username matches as a path segment, never inside another word
# ---------------------------------------------------------------------------


def test_username_inside_another_word_does_not_fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """'dev' inside 'device', or the name glued into a longer word, is not a leak; /home/dev/ is."""
    monkeypatch.setattr(ccm, "PRIVATE_USERNAMES", {"dev", _LEAK_USER})

    clean = tmp_path / "clean.txt"
    clean.write_text(_CLEAN_TEXT)
    report = ValidationReport()
    assert scan_file_for_private_usernames(clean, report, "clean.txt") == 0
    assert not [r for r in report.results if r.level == "CRITICAL"]

    leak = tmp_path / "leak.txt"
    leak.write_text(f"cd /home/dev/project\ncd /Users/{_LEAK_USER}/project\n")
    report = ValidationReport()
    assert scan_file_for_private_usernames(leak, report, "leak.txt") >= 2
    crit = [r for r in report.results if r.level == "CRITICAL"]
    assert {r.line for r in crit} == {1, 2}


# ---------------------------------------------------------------------------
# Round 2 — home-anchored matching, its mutation proof, in-process secrets,
# absolute-path normalisation of the trufflehog filters
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "cd /home/dev/x\n",
        "cd /Users/dev/x\n",
        'p = "/Users/dev"\n',
        "see ~dev/notes\n",
        '{"p": "C:\\\\Users\\\\dev\\\\x"}\n',
        "C:\\Users\\dev\\x\n",
        "C:/Users/dev/x\n",
    ],
)
def test_home_anchored_username_fires_critical(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """Every home-anchored form of the username is CRITICAL."""
    monkeypatch.setattr(ccm, "PRIVATE_USERNAMES", {"dev"})
    f = tmp_path / "f.txt"
    f.write_text(text)
    report = ValidationReport()
    assert scan_file_for_private_usernames(f, report, "f.txt") >= 1
    assert all(r.level == "CRITICAL" for r in report.results)


@pytest.mark.parametrize("text", ["cat x > /dev/null\n", "cd /opt/dev/x\n", "/srv/dev/y\n", "~devops/x\n"])
def test_non_home_segment_does_not_fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, text: str) -> None:
    """A bare `/dev/` segment outside a home root is not a leak for user `dev`."""
    monkeypatch.setattr(ccm, "PRIVATE_USERNAMES", {"dev"})
    f = tmp_path / "f.txt"
    f.write_text(text)
    report = ValidationReport()
    assert scan_file_for_private_usernames(f, report, "f.txt") == 0


def test_mutation_substring_pattern_would_be_caught(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation proof for the no-fire test: a substring matcher makes _CLEAN_TEXT fire.

    If this ever passes with zero findings, the no-fire assertions above are
    vacuous (the scan is not reading the patterns we think it reads).
    """
    import re

    monkeypatch.setattr(ccm, "PRIVATE_USERNAMES", {"dev", _LEAK_USER})
    real = ccm.build_home_anchored_username_patterns

    def _mutant(usernames: set[str]) -> list:
        return real(usernames) + [(re.compile(re.escape(u), re.IGNORECASE), "mutant substring") for u in usernames]

    monkeypatch.setattr(ccm, "build_home_anchored_username_patterns", _mutant)
    f = tmp_path / "clean.txt"
    f.write_text(_CLEAN_TEXT)
    report = ValidationReport()
    assert scan_file_for_private_usernames(f, report, "clean.txt") > 0


def test_line_numbers_survive_undecodable_bytes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """errors='replace' keeps the reported line pointing at the real line."""
    monkeypatch.setattr(ccm, "PRIVATE_USERNAMES", {_LEAK_USER})
    f = tmp_path / "f.txt"
    f.write_bytes(b"\xff\xfe junk\n\xc3 more\nx = '/home/" + _LEAK_USER.encode() + b"/a'\n")
    report = ValidationReport()
    scan_file_for_private_usernames(f, report, "f.txt")
    assert [r.line for r in report.results] == [3]


# -- in-process scan_for_secrets ---------------------------------------------


@pytest.mark.parametrize(
    "rel",
    [
        "tests/fixtures/x.py",
        "tests/test_x.py",
        "tests/unit/x.py",
        "src/a.spec.ts",
        "fixtures/x.py",
        "latest_config.py",  # old skip matched "test_" anywhere in the path
        "scripts/x.py",  # control
    ],
)
def test_scan_for_secrets_reports_test_paths(rel: str) -> None:
    """A committed token is CRITICAL in every test-shaped path, like in scripts/."""
    from validate_security import scan_for_secrets

    report = ValidationReport()
    assert scan_for_secrets(f'GH = "{_GITHUB}"\n', rel, report) == 1
    assert [r.level for r in report.results] == ["CRITICAL"]


def test_scan_for_secrets_placeholder_filter_still_applies_in_tests() -> None:
    """FP control: the precise example-secret filter still clears a documented example in tests/."""
    from validate_security import scan_for_secrets

    example = "AKIA" + "IOSFODNN7" + "EXAMPLE"
    report = ValidationReport()
    assert scan_for_secrets(f'KEY = "{example}"\n', "tests/test_x.py", report) == 0


def test_scan_for_secrets_research_data_scope_unchanged() -> None:
    """Scope boundary: a NON-test research-data dir keeps its existing skip (not R2's call)."""
    from validate_security import scan_for_secrets

    report = ValidationReport()
    assert scan_for_secrets(f'GH = "{_GITHUB}"\n', "datasets/x.py", report) == 0


# -- trufflehog under a parent named tests/ or vendor/ -----------------------


@pytest.mark.parametrize("parent", ["tests", "vendor", "fixtures", "reports"])
def test_trufflehog_filters_ignore_dirs_above_plugin_root(tmp_path: Path, parent: str) -> None:
    """A plugin checked out under /x/<parent>/ still reports, undemoted, a secret in scripts/."""
    assert shutil.which("trufflehog"), "trufflehog is a CPV dependency and must be installed for this test"
    plugin = _make_plugin(tmp_path / parent)
    (plugin / "scripts").mkdir()
    (plugin / "scripts" / "x.py").write_text(f'SLACK = "{_SLACK}"\n')

    report = ValidationReport()
    check_trufflehog(plugin, report)

    hits = _findings_for(report, "scripts/x.py")
    assert hits, f"secret dropped for plugin under /{parent}/: {[r.message for r in report.results]}"
    assert all(r.level in ("CRITICAL", "MAJOR") for r in hits), f"demoted by a dir above the root: {hits}"
    # Reported path is plugin-relative, not the absolute checkout path.
    assert all(r.file == "scripts/x.py" for r in hits)
