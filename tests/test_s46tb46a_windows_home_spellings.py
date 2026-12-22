"""TRDD-S46TB46A: every spelling of a Windows home path is found, not only the single-backslash one.

JSON, JavaScript and Python source write a Windows path with doubled backslashes. That spelling
gave no finding in any file type, so an unknown developer login in a config file went out unseen.

By the owner ruling of 2026-10-18 on the card, the backslash spellings act like the
forward-slash form, a bare home path included, and nothing flagged before stops being flagged.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_validation_common import (  # noqa: E402
    ValidationReport,
    scan_file_for_absolute_paths,
    scan_file_for_private_info,
)
from validate_security import scan_for_user_paths  # noqa: E402

B = chr(92)
LOGIN = "marisol"


def _home(sep1: str, sep2: str, name: str, *, drive: str = "C", users: str = "Users", tail: bool = True) -> str:
    """A home path built from its parts, so this file holds no literal one for the scanner to find."""
    return f"{drive}:{sep1}{users}{sep1}{name}" + (f"{sep2}code{sep2}x.txt" if tail else "")


SPELLINGS = {
    "single": (B, B),
    "doubled": (B * 2, B * 2),
    "single-then-forward": (B, "/"),
    "doubled-then-forward": (B * 2, "/"),
}
EXTENSIONS = ["json", "js", "py", "ps1", "md"]


def _levels(tmp_path: Path, ext: str, text: str) -> tuple[list[str], list[str]]:
    f = tmp_path / f"notes.{ext}"
    f.write_text(text, encoding="utf-8")
    paths, private = ValidationReport(), ValidationReport()
    scan_file_for_absolute_paths(f, paths, f.name)
    scan_file_for_private_info(f, private, f.name)
    return [r.level for r in paths.results], [r.level for r in private.results]


@pytest.mark.parametrize("ext", EXTENSIONS)
@pytest.mark.parametrize("spelling", SPELLINGS)
def test_a_real_login_is_found_by_both_scanners(tmp_path: Path, ext: str, spelling: str) -> None:
    text = "path = \"" + _home(*SPELLINGS[spelling], LOGIN) + "\"\n"
    assert _levels(tmp_path, ext, text) == (["MAJOR"], ["MAJOR"])


@pytest.mark.parametrize("spelling", ["single", "doubled"])
def test_any_drive_and_any_case(tmp_path: Path, spelling: str) -> None:
    text = "see " + _home(*SPELLINGS[spelling], LOGIN, drive="d", users="users") + "\n"
    assert _levels(tmp_path, "json", text) == (["MAJOR"], ["MAJOR"])


@pytest.mark.parametrize("spelling", ["single", "doubled"])
def test_a_bare_home_is_found_like_the_forward_slash_form(tmp_path: Path, spelling: str) -> None:
    forward = _levels(tmp_path, "json", "see " + _home("/", "/", LOGIN, tail=False) + "\n")
    assert forward == (["MAJOR"], [])
    assert _levels(tmp_path, "json", "see " + _home(*SPELLINGS[spelling], LOGIN, tail=False) + "\n") == forward


@pytest.mark.parametrize("name", ["username", "you", "Public", "Default"])
@pytest.mark.parametrize("spelling", ["single", "doubled"])
def test_a_placeholder_or_system_profile_names_nobody(tmp_path: Path, spelling: str, name: str) -> None:
    text = "see " + _home(*SPELLINGS[spelling], name) + "\n"
    assert _levels(tmp_path, "json", text) == ([], [])


def test_the_source_of_a_regex_for_such_paths_is_not_a_path(tmp_path: Path) -> None:
    source = "C:" + B * 2 + "Users" + B * 2 + "[^" + B * 2 + "]+" + B * 2
    assert _levels(tmp_path, "json", "{\"pattern\": \"" + source + "\"}\n") == ([], [])


@pytest.mark.parametrize("name, expected", [(LOGIN, ["MAJOR"]), ("username", []), ("Public", [])])
@pytest.mark.parametrize("spelling", ["single", "doubled"])
def test_the_security_scan_agrees(spelling: str, name: str, expected: list[str]) -> None:
    report = ValidationReport()
    scan_for_user_paths("root = \"" + _home(*SPELLINGS[spelling], name) + "\"\n", "scripts/run.sh", report)
    assert [r.level for r in report.results] == expected


@pytest.mark.parametrize("name", ["[^" + B * 2 + "]+", "[A-Za-z][A-Za-z0-9_-]+", "*"])
def test_the_security_scan_skips_the_source_of_a_regex(name: str) -> None:
    """A redactor's own pattern, found by the census of installed plugins. Its line has no re.compile to skip it."""
    source = "C:" + B * 2 + "Users" + B * 2 + name + B * 2
    report = ValidationReport()
    scan_for_user_paths("    r\"" + source + "\",\n", "scripts/redact.py", report)
    assert report.results == []


def test_the_security_scan_still_reads_a_login_beside_a_wildcard() -> None:
    """The regex test reads the username alone: a star further on does not hide the login."""
    path = _home(B * 2, B * 2, LOGIN, tail=False) + B * 2 + "*"
    report = ValidationReport()
    scan_for_user_paths("root = \"" + path + "\"\n", "scripts/run.sh", report)
    assert [r.level for r in report.results] == ["MAJOR"]


@pytest.mark.parametrize("root", ["Users", "home"])
def test_the_regex_skip_leaves_posix_findings_alone(root: str) -> None:
    """Control: this POSIX pattern was reported before the skip existed, and it must stay reported."""
    source = "/" + root + "/[^" + B * 2 + "/]+/"
    report = ValidationReport()
    scan_for_user_paths("P = " + source + "\n", "scripts/run.sh", report)
    assert [r.level for r in report.results] == ["MAJOR"]
