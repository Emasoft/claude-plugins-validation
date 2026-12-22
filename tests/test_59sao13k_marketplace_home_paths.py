"""TRDD-59SAO13K: the marketplace scan reports a home path whatever characters it holds.

It skipped every match holding a backslash or a star, so no backslash Windows home was reported
and a wildcard in the tail of a POSIX one hid a real login.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from validate_marketplace import validate_marketplace_private_info  # noqa: E402

B = chr(92)
LOGIN = "marisol"


def _majors(tmp_path: Path, path: str) -> list[str]:
    infra = tmp_path / "scripts"
    infra.mkdir()
    (infra / "thing.json").write_text("{\"p\": \"" + path + "\"}\n", encoding="utf-8")
    return [r.message for r in validate_marketplace_private_info(tmp_path, []) if r.level == "MAJOR"]


def _windows(sep: str, name: str) -> str:
    return "C:" + sep + "Users" + sep + name + sep + "x.txt"


@pytest.mark.parametrize("sep", [B, B * 2, "/"])
def test_a_windows_login_is_reported(tmp_path: Path, sep: str) -> None:
    found = _majors(tmp_path, _windows(sep, LOGIN))
    assert found and all(LOGIN in m for m in found)


def test_a_wildcard_in_the_tail_does_not_hide_the_login(tmp_path: Path) -> None:
    found = _majors(tmp_path, "/Users/" + LOGIN + "/projects/*")
    assert len(found) == 1 and LOGIN in found[0]


@pytest.mark.parametrize("sep", [B, B * 2])
@pytest.mark.parametrize("name", ["username", "Public", "<name>", "[A-Za-z]+", "*"])
def test_a_placeholder_or_regex_source_is_not_a_login(tmp_path: Path, sep: str, name: str) -> None:
    assert _majors(tmp_path, _windows(sep, name)) == []


def test_a_plus_in_a_posix_login_is_still_reported(tmp_path: Path) -> None:
    """Control: reported before the change, and the shared regex test alone would drop it."""
    assert len(_majors(tmp_path, "/Users/mari+sol/x.txt")) == 1


@pytest.mark.parametrize("path, count", [("/root/tool/*", 0), ("/root/tool/x", 1)])
def test_system_paths_are_judged_as_before(tmp_path: Path, path: str, count: int) -> None:
    assert len(_majors(tmp_path, path)) == count


@pytest.mark.parametrize(
    "path",
    [
        "/home/$USER/.config/x",
        "C:/Users/$USER/x.txt",
        _windows(B, "%USERNAME%"),
        _windows(B * 2, "%USERNAME%"),
        "/home/" + B + "w+/.ssh/x",
        "/Users/[^/]+/x",
        "/home/*/x",
    ],
)
def test_a_variable_or_posix_regex_source_is_still_skipped(tmp_path: Path, path: str) -> None:
    """Control: none of these was reported before the change, and none names a login."""
    assert _majors(tmp_path, path) == []
