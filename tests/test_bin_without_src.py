"""verify_bin_has_source — the inverse of RC-TRACKED-REGENERABLE (owner src/ ruling 2026-11-28, TRDD-NFKQ65E1).

The ruling: src/ git-tracks the sources that build the binaries shipped in bin/. A compiled
binary in bin/ with no compile source anywhere is RC-BIN-WITHOUT-SRC (major); with source that
is not under src/ it is RC-SRC-OUTSIDE-SRC (warning). Real git repos, tiny data, no mocks.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from cpv_ship_canon import verify_bin_has_source  # noqa: E402

ELF = b"\x7fELF\x02\x01\x01\x00"


def _repo(tmp_path: Path, files: dict[str, bytes]) -> Path:
    """A real git repo with every file committed, so `git ls-files` defines what ships."""
    root = tmp_path / "plug"
    for rel, data in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(["git", "-C", str(root), "add", "."], check=True)
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.hooksPath=/dev/null"]
    subprocess.run(["git", "-C", str(root), *identity, "commit", "-qm", "c"], check=True)
    return root


def _rules(root: Path) -> list[str]:
    return [rule for rule, _ in verify_bin_has_source(root)]


def test_native_binary_without_any_source_is_major(tmp_path: Path) -> None:
    """A compiled bin/tool with no compile source anywhere draws RC-BIN-WITHOUT-SRC naming it."""
    root = _repo(tmp_path, {"bin/tool": ELF})
    findings = verify_bin_has_source(root)
    assert [rule for rule, _ in findings] == ["RC-BIN-WITHOUT-SRC"]
    assert "bin/tool" in findings[0][1]
    assert "src/" in findings[0][1]


def test_source_under_src_is_silent(tmp_path: Path) -> None:
    """bin/tool plus src/main.rs is the canon shape: no finding."""
    root = _repo(tmp_path, {"bin/tool": ELF, "src/main.rs": b"fn main() {}\n"})
    assert _rules(root) == []


def test_source_outside_src_is_a_warning_rule(tmp_path: Path) -> None:
    """bin/tool plus rust/main.rs ships source in the wrong place: RC-SRC-OUTSIDE-SRC only."""
    root = _repo(tmp_path, {"bin/tool": ELF, "rust/main.rs": b"fn main() {}\n"})
    findings = verify_bin_has_source(root)
    assert [rule for rule, _ in findings] == ["RC-SRC-OUTSIDE-SRC"]
    assert "rust/main.rs" in findings[0][1]


def test_shebang_script_in_bin_never_triggers(tmp_path: Path) -> None:
    """A text launcher in bin/ is not a compiled binary, so it needs no source."""
    root = _repo(tmp_path, {"bin/run.sh": b"#!/bin/sh\necho hi\n"})
    assert _rules(root) == []


def test_src_submodule_counts_as_source(tmp_path: Path) -> None:
    """A .gitmodules path under src/ is source present although git ls-files lists only the gitlink."""
    gitmodules = b'[submodule "engine"]\n\tpath = src/engine\n\turl = https://github.com/acme/engine\n'
    root = _repo(tmp_path, {"bin/tool": ELF, ".gitmodules": gitmodules})
    assert _rules(root) == []


def test_submodule_outside_src_is_misplaced_not_missing(tmp_path: Path) -> None:
    """A submodule at rust/engine ships source (so not WITHOUT-SRC) but not under src/."""
    gitmodules = b'[submodule "engine"]\n\tpath = rust/engine\n\turl = https://github.com/acme/engine\n'
    root = _repo(tmp_path, {"bin/tool": ELF, ".gitmodules": gitmodules})
    assert _rules(root) == ["RC-SRC-OUTSIDE-SRC"]


def test_no_bin_directory_is_silent(tmp_path: Path) -> None:
    """A plugin with no bin/ ships no binaries, so nothing to source."""
    root = _repo(tmp_path, {"README.md": b"hello\n"})
    assert _rules(root) == []


def test_untracked_binary_does_not_ship(tmp_path: Path) -> None:
    """A bin/ binary that is on disk but not git-tracked does not ship and must not fire."""
    root = _repo(tmp_path, {"README.md": b"hello\n"})
    (root / "bin").mkdir()
    (root / "bin" / "tool").write_bytes(ELF)
    assert _rules(root) == []


def test_jar_built_from_java_source_under_src_is_clean(tmp_path: Path) -> None:
    """A bin/app.jar built from src/Main.java has its compile source under src/: no finding."""
    root = _repo(tmp_path, {"bin/app.jar": b"PK\x03\x04", "src/Main.java": b"class Main {}\n"})
    assert verify_bin_has_source(root) == []
