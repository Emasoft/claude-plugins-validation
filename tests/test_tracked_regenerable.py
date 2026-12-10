"""RC-TRACKED-REGENERABLE — regenerable/redownloadable files that ship (owner src/ ruling 2026-11-28, TRDD-NFKQ65E1).

Real git repositories are built in tmp_path (`git init` + `git add`); no mocks. The shipped
set is the git index in a checkout, and every file on disk in a non-git tree.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from cpv_ship_canon import verify_tracked_regenerable  # noqa: E402

RULE = "RC-TRACKED-REGENERABLE"


def _write(root: Path, files: dict[str, str]) -> None:
    for rel, text in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _git_repo(tmp_path: Path, files: dict[str, str], *, track: list[str] | None = None) -> Path:
    root = tmp_path / "plug"
    root.mkdir()
    _write(root, files)
    # Global excludes and hooks off and a fixed identity on every call, as in _aqdk6633_fixtures.git: the machine
    # config must not decide what the fixture stages or commits.
    git = ["git", "-c", "core.excludesFile=/dev/null", "-c", "core.hooksPath=/dev/null"]
    git += ["-c", "user.email=t@t.t", "-c", "user.name=t"]
    subprocess.run([*git, "init", "-q"], cwd=root, check=True)
    names = track if track is not None else sorted(files)
    subprocess.run([*git, "add", "--", *names], cwd=root, check=True)
    # TRDD-AQDK6633 WHY: git proves what ships only with a commit; with none every file on disk is scanned, so the
    # fixture commits to stay a real repository.
    subprocess.run([*git, "commit", "-qm", "x"], cwd=root, check=True, capture_output=True)
    return root


def _found(root: Path) -> list[str]:
    findings = verify_tracked_regenerable(root)
    assert all(rule == RULE for rule, _ in findings)
    return [message for _, message in findings]


def test_tracked_node_modules_fires_once(tmp_path: Path) -> None:
    """A git-tracked node_modules/ draws one finding naming node_modules."""
    root = _git_repo(tmp_path, {"README.md": "x", "node_modules/x/index.js": "1"})
    messages = _found(root)
    assert len(messages) == 1
    assert "node_modules" in messages[0]


def test_gitignored_untracked_node_modules_is_silent(tmp_path: Path) -> None:
    """node_modules on disk but untracked and gitignored does not ship, so no finding."""
    root = _git_repo(
        tmp_path,
        {"README.md": "x", ".gitignore": "node_modules/\n", "node_modules/x/index.js": "1"},
        track=["README.md", ".gitignore"],
    )
    assert _found(root) == []


def test_non_git_tree_with_node_modules_fires(tmp_path: Path) -> None:
    """In a non-git tree every file present ships, so node_modules fires."""
    root = tmp_path / "plug"
    root.mkdir()
    _write(root, {"README.md": "x", "node_modules/x/index.js": "1"})
    messages = _found(root)
    assert len(messages) == 1
    assert "node_modules" in messages[0]


def test_nested_tracked_pycache_fires(tmp_path: Path) -> None:
    """A tracked __pycache__/a.pyc nested several levels deep fires once."""
    root = _git_repo(tmp_path, {"README.md": "x", "scripts/pkg/sub/__pycache__/a.pyc": "0"})
    messages = _found(root)
    assert len(messages) == 1
    assert "__pycache__" in messages[0]


def test_target_needs_cargo_or_pom(tmp_path: Path) -> None:
    """target/ fires only when a Cargo.toml or pom.xml ships in the same or a parent dir."""
    with_cargo = tmp_path / "a"
    with_cargo.mkdir()
    root = _git_repo(with_cargo, {"Cargo.toml": "[package]", "target/debug/app": "0"})
    messages = _found(root)
    assert len(messages) == 1
    assert "target" in messages[0]

    bare = tmp_path / "b"
    bare.mkdir()
    root = _git_repo(bare, {"README.md": "x", "target/notes.txt": "0"})
    assert _found(root) == []


def test_vendor_needs_go_mod(tmp_path: Path) -> None:
    """vendor/ fires only when go.mod, composer.json or Gemfile ships in the same or a parent dir."""
    with_mod = tmp_path / "a"
    with_mod.mkdir()
    root = _git_repo(with_mod, {"go.mod": "module x", "vendor/dep/dep.go": "package dep"})
    messages = _found(root)
    assert len(messages) == 1
    assert "vendor" in messages[0]

    bare = tmp_path / "b"
    bare.mkdir()
    root = _git_repo(bare, {"README.md": "x", "vendor/dep/dep.go": "package dep"})
    assert _found(root) == []


def test_built_binaries_in_bin_with_source_are_silent(tmp_path: Path) -> None:
    """The required src/ -> bin/ shape (binaries tracked in bin/, source in src/) draws nothing."""
    root = _git_repo(
        tmp_path,
        {
            "src/main.rs": "fn main() {}",
            "Cargo.toml": "[package]",
            "bin/tool": "ELF",
            "bin/tool.exe": "MZ",
            "bin/libx.a": "!<arch>",
        },
    )
    assert _found(root) == []


def test_regenerable_dir_nested_in_bin_fires(tmp_path: Path) -> None:
    """bin/ is exempt except for a regenerable directory nested inside it."""
    root = _git_repo(tmp_path, {"bin/tool": "ELF", "bin/node_modules/x/index.js": "1"})
    messages = _found(root)
    assert len(messages) == 1
    assert "bin/node_modules" in messages[0]


def test_many_files_in_one_dir_yield_one_finding_with_count(tmp_path: Path) -> None:
    """300 files in one node_modules is exactly one finding, carrying the count 300."""
    files = {"README.md": "x"}
    files.update({f"node_modules/pkg/f{i}.js": "1" for i in range(300)})
    root = _git_repo(tmp_path, files)
    messages = _found(root)
    assert len(messages) == 1
    assert "300 files" in messages[0]


def test_dot_venv_is_always_regenerable(tmp_path: Path) -> None:
    """A tracked .venv/ is regenerable even with no pyvenv.cfg or bin/activate, so it fires once."""
    root = _git_repo(tmp_path, {"README.md": "x", ".venv/lib/x.py": "1"})
    messages = _found(root)
    assert len(messages) == 1
    assert "'.venv/'" in messages[0]
