"""TRDD-EC72XAC1 (G2e tracked-only manifests) and TRDD-D348LE41 (G1 fetches, fails closed on an unreadable remote).

Both gates live inside the publish.py the generator emits, so these tests render the template,
load the emitted module and drive it against real git repositories (bare repos on disk as
remotes, a missing path as the unreachable remote, a real submodule). No mocks; the only
monkeypatches fix the process ancestry (push vs standalone), zero the fetch backoff, and clear
the publish-remote override.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from cpv_pipeline_profile import KNOWN_PROFILES  # noqa: E402

e4 = importlib.import_module("test_trdd_e4bthvzo_generated_fetch_fail_closed")

_PROFILES = sorted(KNOWN_PROFILES)
_STANDALONE = [(10, "python scripts/publish.py --gate")]
_PUSH = [
    (12, "python scripts/publish.py --gate"),
    (11, "sh .git/hooks/pre-push origin url"),
    (10, "git push --atomic origin HEAD v1.2.3"),
    (9, "python scripts/publish.py --patch"),
]
_CONTEXTS = [pytest.param(_STANDALONE, False, id="standalone"), pytest.param(_PUSH, True, id="push")]


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CPV_PUBLISH_REMOTE", raising=False)


# ---------------------------------------------------------------- G2e (TRDD-EC72XAC1)


def _find_manifests_fn(mod: Any, root: Path) -> Any:
    """Return the emitted G2e `_find_manifests` closure, run against `root`.

    `_find_manifests` is nested in `run_gate` (G2e needs the whole gate's locals), so the
    emitted G2e prelude is cut out of the rendered source, written next to it as a module and
    loaded with importlib into a namespace seeded with the emitted module's globals: the code
    under test is the emitted bytes, not a copy (same loader as the E4BTHVZO tests).
    """
    text = Path(mod.__file__).read_text(encoding="utf-8")
    start = text.index("    _compiled_skip = {")
    end = text.index("    # (label, manifest glob, toolchain")
    prelude = Path(mod.__file__).with_name("g2e_prelude.py")
    prelude.write_text("def _g2e_prelude(root):\n" + text[start:end] + "    return _find_manifests\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"{mod.__name__}_g2e_prelude", prelude)
    assert spec is not None and spec.loader is not None
    prelude_mod: Any = importlib.util.module_from_spec(spec)
    prelude_mod.__dict__.update({k: v for k, v in vars(mod).items() if not k.startswith("__")})
    spec.loader.exec_module(prelude_mod)
    return prelude_mod._g2e_prelude(root)


def _repo_with_scratch(tmp_path: Path, filename: str) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    e4._git(repo, "init", "-b", "master")
    (repo / ".gitignore").write_text("scripts_dev/\n", encoding="utf-8")
    (repo / "scripts_dev").mkdir()
    (repo / "scripts_dev" / filename).write_text("scratch\n", encoding="utf-8")  # ignored + untracked
    (repo / "untracked_dir").mkdir()
    (repo / "untracked_dir" / filename).write_text("scratch\n", encoding="utf-8")  # untracked, not ignored
    (repo / "crate").mkdir()
    (repo / "crate" / filename).write_text("tracked\n", encoding="utf-8")
    e4._git(repo, "add", ".gitignore", f"crate/{filename}")
    e4._git(repo, "commit", "-m", "init")
    return repo


@pytest.mark.parametrize("filename", ["Cargo.toml", "go.mod"])
def test_untracked_and_ignored_manifests_are_not_picked_up(tmp_path: Path, filename: str) -> None:
    """Only the tracked manifest is built; the gitignored scripts_dev/ one and the untracked one are dropped."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    repo = _repo_with_scratch(tmp_path, filename)

    found = _find_manifests_fn(mod, repo)(filename)

    assert found == [repo / "crate" / filename]


def test_force_tracked_manifest_under_ignored_dir_is_kept(tmp_path: Path) -> None:
    """A manifest force-added under an ignored directory is tracked, so CI builds it and so does the gate."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    repo = _repo_with_scratch(tmp_path, "Cargo.toml")
    e4._git(repo, "add", "-f", "scripts_dev/Cargo.toml")
    e4._git(repo, "commit", "-m", "track scratch")

    found = _find_manifests_fn(mod, repo)("Cargo.toml")

    assert repo / "scripts_dev" / "Cargo.toml" in found


def test_untracked_manifest_above_does_not_hide_a_tracked_nested_one(tmp_path: Path) -> None:
    """The tracked filter runs before the top-level pruning: an untracked root Cargo.toml must not swallow crate/Cargo.toml."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    repo = _repo_with_scratch(tmp_path, "Cargo.toml")
    (repo / "Cargo.toml").write_text("untracked workspace\n", encoding="utf-8")

    found = _find_manifests_fn(mod, repo)("Cargo.toml")

    assert found == [repo / "crate" / "Cargo.toml"]


def test_checked_out_submodule_manifest_is_kept(tmp_path: Path) -> None:
    """--recurse-submodules keeps the manifest of a checked-out build-source submodule."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    sub = tmp_path / "sub"
    sub.mkdir()
    e4._git(sub, "init", "-b", "master")
    (sub / "Cargo.toml").write_text("[package]\n", encoding="utf-8")
    e4._git(sub, "add", "Cargo.toml")
    e4._git(sub, "commit", "-m", "sub")
    repo = tmp_path / "repo"
    repo.mkdir()
    e4._git(repo, "init", "-b", "master")
    (repo / "README.md").write_text("x\n", encoding="utf-8")
    e4._git(repo, "add", "README.md")
    e4._git(repo, "commit", "-m", "init")
    e4._git(repo, "-c", "protocol.file.allow=always", "submodule", "add", str(sub), "native")
    e4._git(repo, "commit", "-m", "add submodule")

    found = _find_manifests_fn(mod, repo)("Cargo.toml")

    assert found == [repo / "native" / "Cargo.toml"]


def test_not_a_git_repo_blocks_g2e(tmp_path: Path) -> None:
    """git cannot answer (not a repository): _git_tracked_set is None, which the gate turns into BLOCKED, never a guess."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    plain = tmp_path / "plain"
    plain.mkdir()
    assert mod._git_tracked_set(plain, recurse_submodules=True) is None
    # The emitted prelude is the start of run_gate: on None it executes `return 1` (BLOCKED), so
    # the exec-wrapped function returns the int 1 instead of the `_find_manifests` closure.
    assert _find_manifests_fn(mod, plain) == 1


def test_g2e_source_filters_manifests_and_tree_probe_by_tracked_set(tmp_path: Path) -> None:
    """Structural pin: both the manifest walk and the C/C++ probe consult the tracked set, and a None answer returns 1."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    text = Path(mod.__file__).read_text(encoding="utf-8")
    g2e = text.split("[G2e]")[1].split("[G2f]")[0]
    assert g2e.count("in _g2e_tracked") == 2
    assert "_git_tracked_set(root, recurse_submodules=True)" in g2e
    assert "if _g2e_tracked is None:" in g2e
    assert "return 1" in g2e.split("if _g2e_tracked is None:")[1].split("def _find_manifests")[0]


# ---------------------------------------------------------------- G1 (TRDD-D348LE41)


def _gate(mod: Any, plugin: Path, ancestry: list[tuple[int, str]], monkeypatch: pytest.MonkeyPatch,
          capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    """Run the emitted run_gate on `plugin` (no scripts/ dir, so it stops at G2) and return (rc, G1 section)."""
    monkeypatch.setattr(mod, "_get_process_ancestry", lambda: ancestry)
    rc = mod.run_gate(plugin)
    out = capsys.readouterr().out
    return rc, out


def _g1(out: str) -> str:
    return out.split("[G1]")[1].split("[G2]")[0]


def _clone_with_local_bump(tmp_path: Path, remote_version: str = "5.30.0") -> Path:
    plugin: Path = e4._plugin_with_origin(tmp_path, remote_version)
    e4._write_version_files(plugin, "5.31.0")
    return plugin


@pytest.mark.parametrize("profile", _PROFILES)
@pytest.mark.parametrize(("ancestry", "is_push"), _CONTEXTS)
def test_unreachable_remote(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                            profile: str, ancestry: list[tuple[int, str]], is_push: bool) -> None:
    """Configured but unfetchable remote (stale tracking ref still readable): push context BLOCKS, standalone WARNS and runs on."""
    mod = e4._emitted(tmp_path, profile)
    plugin = _clone_with_local_bump(tmp_path)
    e4._break_origin(plugin, tmp_path)

    rc, out = _gate(mod, plugin, ancestry, monkeypatch, capsys)
    g1 = _g1(out)

    assert "UNKNOWN" in g1 and "cannot fetch publish remote 'origin'" in g1
    assert rc == 1
    if is_push:
        assert "BLOCKED" in g1
        assert "[G2]" not in out  # stopped at G1
    else:
        assert "WARNING" in g1 and "BLOCKED" not in g1
        assert "cannot lint" in out  # carried on to G2


@pytest.mark.parametrize(("ancestry", "is_push"), _CONTEXTS)
def test_no_remote_configured_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                    capsys: pytest.CaptureFixture[str], ancestry: list[tuple[int, str]],
                                    is_push: bool) -> None:
    """A repo with no remote at all (first release) skips the check in both contexts."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    e4._git(plugin, "init", "-b", "master")
    e4._write_version_files(plugin, "5.31.0")

    _, out = _gate(mod, plugin, ancestry, monkeypatch, capsys)

    assert "skipping version-bump check" in _g1(out) and "BLOCKED" not in _g1(out)
    assert "cannot lint" in out


@pytest.mark.parametrize(("ancestry", "is_push"), _CONTEXTS)
def test_empty_remote_skips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str],
                            ancestry: list[tuple[int, str]], is_push: bool) -> None:
    """Reachable remote with no branch yet (first push) skips the check in both contexts."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    origin = tmp_path / "origin.git"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    e4._git(origin, "init", "--bare", "-b", "master")
    e4._git(tmp_path, "clone", str(origin), str(plugin))
    e4._write_version_files(plugin, "5.31.0")

    _, out = _gate(mod, plugin, ancestry, monkeypatch, capsys)

    assert "skipping version-bump check" in _g1(out) and "BLOCKED" not in _g1(out)
    assert "cannot lint" in out


@pytest.mark.parametrize(("ancestry", "is_push"), _CONTEXTS)
def test_remote_branch_without_plugin_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                           capsys: pytest.CaptureFixture[str], ancestry: list[tuple[int, str]],
                                           is_push: bool) -> None:
    """Fetch works, the remote branch exists but has no plugin.json: push BLOCKS, standalone WARNS."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    seed.mkdir()
    e4._git(origin, "init", "--bare", "-b", "master")
    e4._git(seed, "init", "-b", "master")
    (seed / "README.md").write_text("no manifest\n", encoding="utf-8")
    e4._git(seed, "add", ".")
    e4._git(seed, "commit", "-m", "seed")
    e4._git(seed, "remote", "add", "origin", str(origin))
    e4._git(seed, "push", "origin", "master")
    e4._git(tmp_path, "clone", str(origin), str(plugin))
    e4._write_version_files(plugin, "5.31.0")

    rc, out = _gate(mod, plugin, ancestry, monkeypatch, capsys)
    g1 = _g1(out)

    assert "could not be read" in g1 and "UNKNOWN" in g1
    assert rc == 1
    if is_push:
        assert "BLOCKED" in g1 and "[G2]" not in out
    else:
        assert "WARNING" in g1 and "BLOCKED" not in g1 and "cannot lint" in out


@pytest.mark.parametrize(("ancestry", "is_push"), _CONTEXTS)
def test_reachable_remote_is_fetched_before_comparing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      capsys: pytest.CaptureFixture[str],
                                                      ancestry: list[tuple[int, str]], is_push: bool) -> None:
    """The remote advanced to 5.31.0 after the clone: only a real fetch sees "not bumped"; the stale ref would say "bump OK"."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    plugin = _clone_with_local_bump(tmp_path)
    seed = tmp_path / "seed"
    e4._write_version_files(seed, "5.31.0")
    e4._git(seed, "commit", "-am", "someone else released 5.31.0")
    e4._git(seed, "push", "origin", "master")

    rc, out = _gate(mod, plugin, ancestry, monkeypatch, capsys)
    g1 = _g1(out)

    assert "5.31.0 == origin/master" in g1
    if is_push:
        assert rc == 1 and "BLOCKED: Version not bumped" in g1
    else:
        assert "Version not bumped yet" in g1 and "cannot lint" in out


@pytest.mark.parametrize(("ancestry", "is_push"), _CONTEXTS)
def test_reachable_remote_with_bump_passes_g1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                              capsys: pytest.CaptureFixture[str],
                                              ancestry: list[tuple[int, str]], is_push: bool) -> None:
    """Reachable remote at 5.30.0, local 5.31.0: G1 passes in both contexts and the gate reaches G2."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    plugin = _clone_with_local_bump(tmp_path)

    _, out = _gate(mod, plugin, ancestry, monkeypatch, capsys)

    assert "Version bump OK: 5.30.0 → 5.31.0 (via origin/" in _g1(out)
    assert "cannot lint" in out
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"] == "5.31.0"


def test_unknown_ancestry_still_blocks_before_g1(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                 capsys: pytest.CaptureFixture[str]) -> None:
    """Control: with no process ancestry G0 fails closed first, so G1 never runs (G1 treats None like a push)."""
    mod = e4._emitted(tmp_path, _PROFILES[0])
    plugin = _clone_with_local_bump(tmp_path)

    rc, out = _gate(mod, plugin, [], monkeypatch, capsys)

    assert rc == 1 and "[G1]" not in out
