"""Tests for issue #325: standardize --fix re-pinned the CPV ref DOWN to an older release.

Reported on v5.33.1: a scaffold made with --cpv-ref claude-plugins-validation--v5.33.1
and then processed by standardize --fix had its workflows re-pinned to @v5.31.0.
The re-pin target is the resolver answer, which was the older installed CPV.
Expected: a newer pin is never replaced by an older one, and a stale pin older
than the installed CPV is still raised. The control cases must still fire.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import standardize_plugin  # noqa: E402
from standardize_plugin import _repin_workflow_text, repin_stale_cpv_ref  # noqa: E402


def _ci_yml(ref: str) -> str:
    """A minimal ci.yml line that pins the CPV ref ``ref`` on the remote validator."""
    return (
        "name: CI\n"
        "jobs:\n"
        "  validate:\n"
        "    steps:\n"
        "      - run: uvx --from git+https://github.com/Emasoft/claude-plugins-validation@"
        f"{ref} cpv-remote-validate plugin . --strict\n"
    )


def test_newer_invalid_pin_is_not_downgraded() -> None:
    """Issue #325: a pin naming v5.33.1 is NOT rewritten to the older resolved v5.31.0."""
    text = _ci_yml("claude-plugins-validation--v5.33.1")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert new_text == text
    assert stale == set()


def test_newer_prerelease_pin_is_not_downgraded() -> None:
    """A pre-release of a version newer than the resolved one is not downgraded either."""
    text = _ci_yml("claude-plugins-validation--v5.33.1-rc.1")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert new_text == text
    assert stale == set()


def test_older_invalid_pin_is_still_raised() -> None:
    """A stale pin OLDER than the resolved CPV is still re-pinned up to it."""
    ref = "claude-plugins-validation--v5.20.0"
    text = _ci_yml(ref)
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert stale == {ref}
    assert new_text == _ci_yml("v5.31.0")


def test_same_version_invalid_pin_is_raised_to_resolved() -> None:
    """A stale pin of exactly the resolved version is re-pinned to the bare resolved ref."""
    ref = "claude-plugins-validation--v5.31.0"
    text = _ci_yml(ref)
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert stale == {ref}
    assert new_text == _ci_yml("v5.31.0")


def test_control_branch_embedding_higher_version_is_still_raised() -> None:
    """CONTROL (malicious shape): a branch name that merely embeds a higher version is stale."""
    text = _ci_yml("feature-v9.0.0-hack")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert stale == {"feature-v9.0.0-hack"}
    assert new_text == _ci_yml("v5.31.0")


def test_control_main_is_still_raised() -> None:
    """CONTROL: the classic stale main pin is still re-pinned to the resolved ref."""
    text = _ci_yml("main")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert stale == {"main"}
    assert new_text == _ci_yml("v5.31.0")


def test_control_foreign_prefix_with_higher_version_is_still_raised() -> None:
    """CONTROL: a foreign tag name such as evil--v99.0.0 is not the CPV shape, so it is re-pinned."""
    text = _ci_yml("evil--v99.0.0")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert stale == {"evil--v99.0.0"}
    assert new_text == _ci_yml("v5.31.0")


def test_newer_single_dash_cpv_pin_is_not_downgraded() -> None:
    """The single-dash CPV tag form claude-plugins-validation-v5.33.1 is parsed, so it is not downgraded."""
    text = _ci_yml("claude-plugins-validation-v5.33.1")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert new_text == text
    assert stale == set()


def test_resolved_prerelease_does_not_allow_a_downgrade() -> None:
    """A release pin is not downgraded to a pre-release of the same version."""
    text = _ci_yml("claude-plugins-validation--v5.31.0")
    new_text, stale = _repin_workflow_text(text, "v5.31.0-rc.1")
    assert new_text == text
    assert stale == set()


def test_older_prerelease_pin_is_still_raised() -> None:
    """CONTROL: a pre-release pin older than the resolved release is still raised to it."""
    text = _ci_yml("claude-plugins-validation--v5.31.0-rc.1")
    new_text, stale = _repin_workflow_text(text, "v5.31.0")
    assert stale == {"claude-plugins-validation--v5.31.0-rc.1"}
    assert new_text == _ci_yml("v5.31.0")


def test_kept_pin_is_reported_to_the_caller() -> None:
    """The skipped newer pin is handed back through the kept set, so --fix can report it."""
    kept: set[str] = set()
    _repin_workflow_text(_ci_yml("claude-plugins-validation--v5.33.1"), "v5.31.0", kept)
    assert kept == {"claude-plugins-validation--v5.33.1"}


def test_validator_still_flags_the_kept_pin(tmp_path: Path) -> None:
    """The kept newer pin is an invalid ref, so validate_workflow_cpv_ref still raises a MAJOR naming it."""
    from cpv_validation_common import ValidationReport
    from validate_plugin import validate_workflow_cpv_ref

    wf = tmp_path / ".github" / "workflows"
    wf.mkdir(parents=True)
    (wf / "ci.yml").write_text(_ci_yml("claude-plugins-validation--v5.33.1"), encoding="utf-8")
    report = ValidationReport()
    validate_workflow_cpv_ref(tmp_path, report)
    majors = [r for r in report.results if r.level == "MAJOR"]
    assert len(majors) == 1
    assert "@claude-plugins-validation--v5.33.1" in majors[0].message
    assert "ci.yml" in (majors[0].file or "")


def test_file_level_newer_pin_is_left_untouched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Issue #325 on disk: a ci.yml naming v5.33.1 is not rewritten to v5.31.0, and --fix reports it."""
    monkeypatch.setattr(standardize_plugin, "_resolved_cpv_ref", lambda: "v5.31.0")
    root = tmp_path / "plug"
    wf = root / ".github" / "workflows"
    wf.mkdir(parents=True)
    ci = wf / "ci.yml"
    original = _ci_yml("claude-plugins-validation--v5.33.1")
    ci.write_text(original, encoding="utf-8")
    notes = repin_stale_cpv_ref(root)
    assert len(notes) == 1
    assert "left newer invalid CPV ref" in notes[0]
    assert ci.read_text(encoding="utf-8") == original
