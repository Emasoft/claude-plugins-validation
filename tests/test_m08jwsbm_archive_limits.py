#!/usr/bin/env python3
"""TRDD-M08JWSBM: the pre-install scan extracts untrusted zip and tar archives. It had no cap on the total
uncompressed size or the entry count (zip and tar bombs), and colliding member names overwrote earlier
entries: measured on 2026-12-08 on this case-insensitive filesystem, pkg/A.txt and pkg/a.txt, or the same
name twice, left one file holding the second member. The extractor now refuses, before writing anything,
an archive past either cap or with duplicate or case-colliding names (RuntimeError, exit 2 in main). The
caps are module constants; the tests lower them, so no test writes more than a few kilobytes."""

from __future__ import annotations

import io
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
