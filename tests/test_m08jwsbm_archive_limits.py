#!/usr/bin/env python3
"""TRDD-M08JWSBM: the pre-install scan extracts untrusted zip and tar archives. It had no cap on the total
uncompressed size or the entry count (zip and tar bombs), and colliding member names overwrote earlier
entries: measured on 2026-12-08 on this case-insensitive filesystem, pkg/A.txt and pkg/a.txt, or the same
name twice, left one file holding the second member. The extractor now refuses, before writing anything,
an archive past either cap or with duplicate or case-colliding names (RuntimeError, exit 2 in main). The
caps are module constants; the tests lower them, so no test writes more than a few kilobytes."""

from __future__ import annotations

import contextlib
import io
import os
import sys
import tarfile
import warnings
import zipfile
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_pre_install_scan as scan_mod  # noqa: E402


def make_zip(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns on a duplicate name; the test wants one
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for name, data in members:
                zf.writestr(name, data)
    return path


def make_tar(path: Path, members: list[tuple[str, bytes]]) -> Path:
    with tarfile.open(path, "w") as tf:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
    return path


def extract(tmp_path: Path, src: Path) -> Path:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    return scan_mod._extract_archive(src, sandbox)


def make_zip_with_modes(path: Path, members: list[tuple[str, bytes, int]]) -> Path:
    """Each member is (name, data, external_attr); a Unix mode sits in the high 16 bits of external_attr."""
    with zipfile.ZipFile(path, "w") as zf:
        for name, data, attr in members:
            info = zipfile.ZipInfo(name)
            info.external_attr = attr
            zf.writestr(info, data)
    return path


def make_tar_entries(path: Path, members: list[tuple[str, bytes, str, bytes]]) -> Path:
    """Each member is (name, tar type, linkname, data); only a regular file carries data."""
    with tarfile.open(path, "w") as tf:
        for name, kind, linkname, data in members:
            info = tarfile.TarInfo(name)
            info.type = kind
            info.linkname = linkname
            regular = kind == tarfile.REGTYPE
            info.size = len(data) if regular else 0
            tf.addfile(info, io.BytesIO(data) if regular else None)
    return path


def make_outside(tmp_path: Path) -> Path:
    """A folder and a marker file beside the sandbox; an escaping member would land on or change them."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    (tmp_path / "marker.txt").write_text("marker")
    return outside


def snapshot(root: Path) -> set[str]:
    """Every path under root; os.walk does not follow links, so a write through a link shows up as new."""
    found: set[str] = set()
    for dirpath, dirnames, filenames in os.walk(root):
        for name in dirnames + filenames:
            found.add(os.path.join(dirpath, name))
    return found


def assert_contained(tmp_path: Path, before: set[str], outside: Path) -> None:
    """Every path the extraction created lies inside sandbox/target, both lexically and after resolving
    links, and the files beside the sandbox are unchanged."""
    target = os.path.realpath(tmp_path / "sandbox" / "target")
    sandbox = os.path.join(str(tmp_path), "sandbox")
    for created in sorted(snapshot(tmp_path) - before):
        if created == sandbox:
            continue
        lexical = os.path.join(os.path.realpath(os.path.dirname(created)), os.path.basename(created))
        resolved = os.path.realpath(created)
        for candidate in (lexical, resolved):
            assert candidate == target or candidate.startswith(target + os.sep), created
    assert sorted(os.listdir(outside)) == ["secret.txt"]
    assert (outside / "secret.txt").read_text() == "secret"
    assert (tmp_path / "marker.txt").read_text() == "marker"


@pytest.mark.parametrize("maker", [make_zip, make_tar])
def test_total_size_past_the_cap_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maker) -> None:
    monkeypatch.setattr(scan_mod, "_MAX_ARCHIVE_BYTES", 1000, raising=False)
    src = maker(tmp_path / ("b.zip" if maker is make_zip else "b.tar"), [("pkg/big.bin", b"\0" * 5000)])
    with pytest.raises(RuntimeError, match="uncompressed"):
        extract(tmp_path, src)
    assert not any((tmp_path / "sandbox" / "target").rglob("*"))


@pytest.mark.parametrize("maker", [make_zip, make_tar])
def test_entry_count_past_the_cap_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, maker) -> None:
    monkeypatch.setattr(scan_mod, "_MAX_ARCHIVE_ENTRIES", 3, raising=False)
    members = [(f"pkg/f{n}.txt", b"x") for n in range(5)]
    src = maker(tmp_path / ("c.zip" if maker is make_zip else "c.tar"), members)
    with pytest.raises(RuntimeError, match="entries"):
        extract(tmp_path, src)


@pytest.mark.parametrize(
    ("maker", "names"),
    [
        (make_zip, ["pkg/A.txt", "pkg/a.txt"]),
        (make_zip, ["pkg/x.txt", "pkg/x.txt"]),
        (make_tar, ["pkg/A.txt", "pkg/a.txt"]),
        (make_tar, ["pkg/x.txt", "pkg/x.txt"]),
    ],
)
def test_colliding_member_names_are_refused(tmp_path: Path, maker, names: list[str]) -> None:
    src = maker(tmp_path / ("d.zip" if maker is make_zip else "d.tar"), [(n, b"x") for n in names])
    with pytest.raises(RuntimeError, match="colliding"):
        extract(tmp_path, src)


def test_traversal_member_is_refused_and_nothing_escapes(tmp_path: Path) -> None:
    """The traversal test the card asks for (the UBS zip extractall critical was labelled a false positive
    with no test): a ../ member is refused before anything is written."""
    src = make_zip(tmp_path / "t.zip", [("../evil.txt", b"x"), ("pkg/ok.txt", b"y")])
    with pytest.raises(RuntimeError, match="unsafe path"):
        extract(tmp_path, src)
    assert not (tmp_path / "evil.txt").exists()


@pytest.mark.parametrize("maker", [make_zip, make_tar])
def test_small_clean_archive_still_extracts(tmp_path: Path, maker) -> None:
    src = maker(tmp_path / ("e.zip" if maker is make_zip else "e.tar"), [("pkg/a.txt", b"1"), ("pkg/b.txt", b"2")])
    root = extract(tmp_path, src)
    assert sorted(p.name for p in root.iterdir()) == ["a.txt", "b.txt"]


# Traversal shapes measured on 2026-12-08 on macOS, Python 3.12 (probe report
# reports_dev/lane-534/20261208_171914+0100-extract-probe.md): nothing escaped. A backslash or a drive
# prefix is an ordinary name character on POSIX, so those members landed inside target under their literal
# name. Since the TRDD-HD4ANIV5 follow-up both are refused on every platform (Windows reads them as paths
# outside the folder); containment is still asserted everywhere.


def test_zip_nested_dotdot_name_is_refused(tmp_path: Path) -> None:
    outside = make_outside(tmp_path)
    src = make_zip(tmp_path / "n.zip", [("a/../../x", b"1")])
    before = snapshot(tmp_path)
    with pytest.raises(RuntimeError, match="unsafe path"):
        extract(tmp_path, src)
    assert_contained(tmp_path, before, outside)


def test_zip_backslash_dotdot_name_stays_inside(tmp_path: Path) -> None:
    outside = make_outside(tmp_path)
    src = make_zip(tmp_path / "bs.zip", [("..\\..\\x", b"1")])
    before = snapshot(tmp_path)
    # TRDD-HD4ANIV5 follow-up: refused on EVERY platform (stricter than the 2026-12-08 behaviour, which wrote
    # the literal name on POSIX): on Windows the backslashes are separators and the name climbs out.
    with pytest.raises(RuntimeError, match="unsafe path"):
        extract(tmp_path, src)
    assert_contained(tmp_path, before, outside)


def test_zip_absolute_name_is_refused(tmp_path: Path) -> None:
    outside = make_outside(tmp_path)
    src = make_zip(tmp_path / "abs.zip", [(str(outside / "abs_x"), b"1")])
    before = snapshot(tmp_path)
    if os.name == "posix":
        with pytest.raises(RuntimeError, match="unsafe path"):
            extract(tmp_path, src)
    else:
        with contextlib.suppress(RuntimeError):
            extract(tmp_path, src)
    assert_contained(tmp_path, before, outside)


def test_zip_drive_prefixed_name_stays_inside(tmp_path: Path) -> None:
    outside = make_outside(tmp_path)
    src = make_zip(tmp_path / "drv.zip", [("C:\\probe\\x", b"1")])
    before = snapshot(tmp_path)
    # TRDD-HD4ANIV5 follow-up: refused on EVERY platform (stricter than the 2026-12-08 behaviour, which wrote
    # the literal name on POSIX): on Windows the same name is a drive path outside the extraction folder.
    with pytest.raises(RuntimeError, match="unsafe path"):
        extract(tmp_path, src)
    assert_contained(tmp_path, before, outside)


def test_zip_symlink_member_is_not_followed(tmp_path: Path) -> None:
    """zipfile writes a member with a Unix symlink mode as a regular file holding the link text, so the
    next member, written through the link name, fails on a file where a folder should be."""
    outside = make_outside(tmp_path)
    src = make_zip_with_modes(
        tmp_path / "sym.zip",
        [("pkg/link", str(outside).encode(), 0o120777 << 16), ("pkg/link/y", b"pwn", 0)],
    )
    before = snapshot(tmp_path)
    with pytest.raises(NotADirectoryError if os.name == "posix" else OSError):
        extract(tmp_path, src)
    assert not (tmp_path / "sandbox" / "target" / "pkg" / "link").is_symlink()
    assert_contained(tmp_path, before, outside)


def test_tar_symlink_out_then_write_through_it_is_refused(tmp_path: Path) -> None:
    outside = make_outside(tmp_path)
    src = make_tar_entries(
        tmp_path / "sym.tar",
        [("pkg/link", tarfile.SYMTYPE, str(outside), b""), ("pkg/link/y", tarfile.REGTYPE, "", b"pwn")],
    )
    before = snapshot(tmp_path)
    with pytest.raises(RuntimeError, match="unsafe entry"):
        extract(tmp_path, src)
    assert not (outside / "y").exists()
    assert_contained(tmp_path, before, outside)


def test_tar_hardlink_to_outside_file_is_refused(tmp_path: Path) -> None:
    """A hardlink inside target resolves to itself, so the realpath check alone cannot see it; the member
    must not exist at all."""
    outside = make_outside(tmp_path)
    src = make_tar_entries(tmp_path / "hl.tar", [("pkg/hl", tarfile.LNKTYPE, str(outside / "secret.txt"), b"")])
    before = snapshot(tmp_path)
    with pytest.raises(RuntimeError, match="unsafe entry"):
        extract(tmp_path, src)
    assert not (tmp_path / "sandbox" / "target" / "pkg" / "hl").exists()
    assert (outside / "secret.txt").stat().st_nlink == 1
    assert_contained(tmp_path, before, outside)
