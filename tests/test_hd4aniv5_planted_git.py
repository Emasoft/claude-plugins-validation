"""TRDD-HD4ANIV5 / lane-534: `_git_run` never executes a `git` that lives inside the tree it inspects.

Measured 2026-12-11 (reports/cpv-lane-534/20261211_013516+0100-planted-binary.md): `_git_run` started a bare
"git" resolved on the caller PATH, so a plugin `bin/` on PATH (Claude Code adds an installed plugin bin/ to
PATH), or a relative / empty PATH entry with the cwd inside the plugin, ran the plugin-planted `git`. Each
planted file here appends to a marker file with an absolute path; a test fails when the marker exists. The
planted entry is always placed BEFORE the real git on PATH: a planted git only wins when it comes first. Since
2026-12-11 git is chosen only from literal install locations, never from PATH.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import cc_scope_rules
import cpv_validate_gitmodules as cvg
import cpv_validation_common as cvc
import pytest

# git now runs only from the literal install locations (cvc._GIT_LOCATIONS); tests that need a git at such a
# location to be inside or outside the tree replace that tuple with monkeypatch (``_locations``).
REAL_GIT = next((c for c in cvc._GIT_LOCATIONS if os.path.isfile(c) and os.access(c, os.X_OK)), None)
pytestmark = pytest.mark.skipif(REAL_GIT is None, reason="no git at a fixed install location")


def _locations(monkeypatch: pytest.MonkeyPatch, *paths: Path | str) -> None:
    """Replace the fixed git install locations with ``paths`` (the resolver memo key holds the tuple)."""
    monkeypatch.setattr(cvc, "_GIT_LOCATIONS", tuple(str(p) for p in paths))


def _plant(path: Path, marker: Path) -> Path:
    """A fake git that appends its argv to ``marker`` and exits 0 with no output."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\necho \"$0 $*\" >> \x27{marker}\x27\nexit 0\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def _plugin(tmp_path: Path) -> tuple[Path, Path]:
    """A plugin tree with a manifest, a skills/ subfolder and a planted bin/git. Returns (root, marker)."""
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t", "version": "1.0.0"}), "utf-8")
    (root / "skills" / "demo").mkdir(parents=True)
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(root / "bin" / "git", marker)
    _plant(root / "git", marker)
    return root, marker


def _real_dir() -> str:
    assert REAL_GIT is not None
    return os.path.dirname(REAL_GIT)


def _answered(proc: subprocess.CompletedProcess[bytes] | None) -> bool:
    return proc is not None and proc.returncode == 0 and proc.stdout.startswith(b"git version")


def test_plugin_bin_on_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    proc = cvc._git_run(str(root), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_relative_path_entry_with_cwd_in_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", os.pathsep.join(["bin", _real_dir()]))
    proc = cvc._git_run(str(root), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_empty_path_entry_with_cwd_in_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", os.pathsep.join(["", _real_dir()]))
    proc = cvc._git_run(str(root), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_symlinked_dir_outside_pointing_into_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    link = tmp_path / "outside" / "bin"
    link.parent.mkdir()
    link.symlink_to(root / "bin", target_is_directory=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(link), _real_dir()]))
    _locations(monkeypatch, link / "git", REAL_GIT)
    proc = cvc._git_run(str(root), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_symlinked_file_outside_pointing_into_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    outside = tmp_path / "outside2"
    outside.mkdir()
    (outside / "git").symlink_to(root / "bin" / "git")
    monkeypatch.setenv("PATH", os.pathsep.join([str(outside), _real_dir()]))
    _locations(monkeypatch, outside / "git", REAL_GIT)
    proc = cvc._git_run(str(root), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_root_is_a_subfolder_of_the_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    proc = cvc._git_run(str(root / "skills" / "demo"), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)



def test_root_is_a_symlink_in_the_plugin_pointing_outside(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """root_str is plugin/link -> a folder outside: its realpath leaves the plugin, its spelling does not."""
    root, marker = _plugin(tmp_path)
    outside = tmp_path / "outside-target"
    outside.mkdir()
    (root / "link").symlink_to(outside, target_is_directory=True)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    _locations(monkeypatch, root / "bin" / "git", REAL_GIT)
    proc = cvc._git_run(str(root / "link"), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_only_planted_git_on_path_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The planted git is the ONLY git on PATH: PATH is never searched, so a fixed-location git answers."""
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", str(root / "bin"))
    proc = cvc._git_run(str(root / "skills"), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_only_in_tree_git_locations_give_none_and_warn_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Every fixed location is inside the tree: None (fail closed), and one stderr warning per process."""
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    _locations(monkeypatch, root / "bin" / "git", root / "git")
    first = cvc._git_run(str(root / "skills"), "--version", timeout=300)
    second = cvc._git_run(str(root), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert first is None and second is None
    err = capsys.readouterr().err
    assert err.count("CPV warning: no git found at a fixed install location") == 1, err


def test_pinned_git_bin_inside_plugin_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    proc = cvc._git_run(str(root), "--version", timeout=300, git_bin=str(root / "bin" / "git"))
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_pin_outside_the_tree_that_is_not_a_fixed_location_is_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git_bin pin outside the tree but not one of the fixed locations is never the executable."""
    root, _marker = _plugin(tmp_path)
    ran = tmp_path / "marks" / "pinned-git-ran"
    pinned = _plant(tmp_path / "elsewhere" / "git", ran)
    monkeypatch.setenv("PATH", os.pathsep.join([str(pinned.parent), _real_dir()]))
    proc = cvc._git_run(str(root), "--version", timeout=300, git_bin=str(pinned))
    assert not ran.exists(), ran.read_text("utf-8")
    assert _answered(proc)


def test_cc_scope_rules_pinned_planted_git_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    monkeypatch.setattr(cc_scope_rules, "GIT_BIN", str(root / "bin" / "git"))
    proc = cc_scope_rules._run_git(["--version"], root)
    assert not marker.exists(), marker.read_text("utf-8")
    assert proc is not None and proc.stdout.startswith("git version")



def test_cc_scope_rules_answers_without_a_git_bin_pin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GIT_BIN is None (no git at import) and PATH holds only the planted git: _run_git still answers from a fixed
    location. Before lane-534 it returned None at once when GIT_BIN was None."""
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", str(root / "bin"))
    monkeypatch.setattr(cc_scope_rules, "GIT_BIN", None)
    proc = cc_scope_rules._run_git(["--version"], root)
    assert not marker.exists(), marker.read_text("utf-8")
    assert proc is not None and proc.stdout.startswith("git version")


def test_gitmodules_read_from_neutral_dir_skips_planted_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    (root / ".gitmodules").write_text(
        "[submodule \"x\"]\n\tpath = x\n\turl = https://github.com/o/x.git\n", encoding="utf-8"
    )
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    entries = cvg.parse_gitmodules_urls(root)
    assert not marker.exists(), marker.read_text("utf-8")
    assert [e[1] for e in entries] == ["https://github.com/o/x.git"]



def test_tree_kwarg_symlink_pointing_outside_keeps_the_outer_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """tree= is market/plugins/p, a symlink to a folder outside: the marketplace bin/git must still be refused."""
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    (market / "plugins").mkdir()
    real_plugin = tmp_path / "real-plugin"
    (real_plugin / ".claude-plugin").mkdir(parents=True)
    (market / "plugins" / "p").symlink_to(real_plugin, target_is_directory=True)
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(market / "bin" / "git", marker)
    neutral = tmp_path / "neutral"
    neutral.mkdir()
    monkeypatch.setenv("PATH", os.pathsep.join([str(market / "bin"), _real_dir()]))
    _locations(monkeypatch, market / "bin" / "git", REAL_GIT)
    proc = cvc._git_run(str(neutral), "--version", timeout=300, tree=str(market / "plugins" / "p"))
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)



def test_manage_plugin_git_probe_skips_planted_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """manage_plugin._build_gitignore_matcher probed `git --version` by bare name before reading the plugin."""
    import manage_plugin  # noqa: PLC0415

    root, marker = _plugin(tmp_path)
    subprocess.run([REAL_GIT, "init", "-q", str(root)], check=True, capture_output=True)
    (root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (root / "ignored.txt").write_text("x\n", encoding="utf-8")
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    matcher = manage_plugin._build_gitignore_matcher(root)
    assert not marker.exists(), marker.read_text("utf-8")
    assert matcher(root / "ignored.txt")


def test_git_under_a_home_repository_runs_only_from_a_fixed_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A home folder that is a git repository, with a git installed under it, above the plugin.

    Until 2026-12-11 a HOME exception let that git (the only one on PATH) run; it was residual case 1, because a
    planted git under the home repository ran the same way. Now PATH is never searched, so the fixed-location
    git answers; and when the home git IS the only fixed location, the home repository stays part of the tree
    and the answer is None. The wrapper is a real file under the home folder (a symlink would realpath outside
    it and not exercise the check), and it records whether it ran.
    """
    home, legit = _home_git(tmp_path)
    wrapper = home / ".local" / "bin" / "git"
    plugin = home / "work" / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(wrapper.parent))
    proc = cvc._git_run(str(plugin), "--version", timeout=300)
    assert _answered(proc)
    assert not legit.exists()
    _locations(monkeypatch, wrapper)
    assert cvc._git_run(str(plugin), "--version", timeout=300) is None
    assert not legit.exists()



def _home_git(tmp_path: Path) -> tuple[Path, Path]:
    """A home folder that is a git repository with the only real git installed under it. Returns (home, ran)."""
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    legit = tmp_path / "marks-legit" / "home-git-ran"
    legit.parent.mkdir()
    wrapper = home / ".local" / "bin" / "git"
    wrapper.parent.mkdir(parents=True)
    wrapper.write_text(f"#!/bin/sh\necho ran >> \x27{legit}\x27\nexec \x27{REAL_GIT}\x27 \"$@\"\n", encoding="utf-8")
    wrapper.chmod(0o755)
    return home, legit


def test_git_only_repo_under_home_repository_refuses_its_own_git(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A target marked only by .git (no .claude-plugin), inspected from a subfolder, inside a home repository.

    The planted git in the target bin/ comes first on PATH and among the fixed locations; the next one is a git
    under the home repository. The tree bound must step down to the target repository, not to the subfolder
    alone, so the planted git is refused; the home repository is part of the tree too (no HOME exception since
    2026-12-11), so its git is refused as well and the real fixed-location git answers.
    """
    home, legit = _home_git(tmp_path)
    repo = home / "work" / "repo"
    (repo / ".git").mkdir(parents=True)
    (repo / "sub").mkdir()
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(repo / "bin" / "git", marker)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", os.pathsep.join([str(repo / "bin"), str(home / ".local" / "bin")]))
    _locations(monkeypatch, repo / "bin" / "git", home / ".local" / "bin" / "git", REAL_GIT)
    proc = cvc._git_run(str(repo / "sub"), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)
    assert not legit.exists()



def test_nested_plugin_does_not_run_the_marketplace_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A plugin nested in a marketplace (both with .claude-plugin): the marketplace bin/git is the tree too.

    With that planted git first on PATH and as the only fixed location, the answer must be None (fail closed),
    never the planted git.
    """
    market = tmp_path / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    plugin = market / "plugins" / "p"
    (plugin / ".claude-plugin").mkdir(parents=True)
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(market / "bin" / "git", marker)
    monkeypatch.setenv("PATH", str(market / "bin"))
    _locations(monkeypatch, market / "bin" / "git")
    proc = cvc._git_run(str(plugin), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert proc is None



def test_repo_root_git_is_not_run_for_a_manifest_subfolder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A .git-only repository (no manifest, NOT the home folder) holding a plugin subfolder and a planted bin/git.

    The marked ancestor stays in the tree: with the planted git first on PATH and as the only fixed location,
    the answer is None (fail closed).
    """
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    plugin = repo / "plugins" / "p"
    (plugin / ".claude-plugin").mkdir(parents=True)
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(repo / "bin" / "git", marker)
    monkeypatch.setenv("PATH", str(repo / "bin"))
    _locations(monkeypatch, repo / "bin" / "git")
    proc = cvc._git_run(str(plugin), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert proc is None


def test_report_root_lookup_skips_planted_git(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """validate_security._resolve_report_root ran a bare `git worktree list` in the caller cwd."""
    import validate_security  # noqa: PLC0415

    root, marker = _plugin(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), "bin", _real_dir()]))
    validate_security._resolve_report_root()
    assert not marker.exists(), marker.read_text("utf-8")


def test_relative_root_cache_does_not_leak_across_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same relative root_str under two cwds names two trees; the memoised answer must not cross over.

    Under cwd a/, "plugin" is a/plugin, so b/plugin/bin/git (a fixed location here) is outside that tree and may
    run. Under cwd b/, "plugin" is b/plugin, and the same bin/git is inside it: it must not run again from a
    cached answer.
    """
    (tmp_path / "a" / "plugin").mkdir(parents=True)
    root, marker = _plugin(tmp_path / "b")
    monkeypatch.setenv("PATH", os.pathsep.join([str(root / "bin"), _real_dir()]))
    _locations(monkeypatch, root / "bin" / "git", REAL_GIT)
    monkeypatch.chdir(tmp_path / "a")
    cvc._git_run("plugin", "--version", timeout=300)
    before = marker.read_text("utf-8") if marker.exists() else ""
    monkeypatch.chdir(root.parent)
    proc = cvc._git_run("plugin", "--version", timeout=300)
    after = marker.read_text("utf-8") if marker.exists() else ""
    assert after == before
    assert _answered(proc)


def test_positive_control_real_git_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root, marker = _plugin(tmp_path)
    monkeypatch.setenv("PATH", _real_dir())
    proc = cvc._git_run(str(root), "--version", timeout=300)
    assert _answered(proc)
    assert not marker.exists()



def test_planted_git_under_a_home_repository_is_not_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Residual case 1: HOME is a marked ancestor (.git) and its planted bin/git is the only git on PATH.

    The old resolver dropped a HOME ancestor from the tree when no other git was found, so the planted git ran.
    """
    home = tmp_path / "home"
    (home / ".git").mkdir(parents=True)
    plugin = home / "work" / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(home / "bin" / "git", marker)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", str(home / "bin"))
    proc = cvc._git_run(str(plugin), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)


def test_unmarked_target_root_git_is_not_run_through_a_subfolder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Residual case 2: a target with no .git and no .claude-plugin at its root, validated through a subfolder.

    Nothing marks the target root, so its bin/ was outside the computed tree and the planted git there ran.
    """
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    target = tmp_path / "target"
    (target / "sub").mkdir(parents=True)
    marker = tmp_path / "marks" / "planted-git-ran"
    marker.parent.mkdir()
    _plant(target / "bin" / "git", marker)
    monkeypatch.setenv("PATH", os.pathsep.join([str(target / "bin"), _real_dir()]))
    proc = cvc._git_run(str(target / "sub"), "--version", timeout=300)
    assert not marker.exists(), marker.read_text("utf-8")
    assert _answered(proc)
