"""TRDD-E4BTHVZO: the publish.py the generator emits must fail closed on an unreadable publish remote.

CPV's own publish.py got this in TRDD-VCHYLHCV: on 2026-11-28 a fetch that failed under
host load made Gate 7 bump from the local plugin.json (already 5.31.0, origin at 5.30.0)
to 5.32.0. The generated template had the same fallback. These tests render the template
for every pipeline profile, load the emitted module, and drive it against real git
repositories (bare repos on disk as remotes, a missing path as the unreachable remote).
No mocks; the only monkeypatches zero the fetch retry backoff and set the CLI argv.
"""

from __future__ import annotations

import importlib
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

gpr = importlib.import_module("scripts.generate_plugin_repo")

_PROFILES = sorted(v for k, v in vars(gpr).items() if k.startswith("PROFILE_"))
_GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.invalid",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.invalid",
}


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=str(cwd),
        env=_GIT_ENV,
        check=True,
        capture_output=True,
        text=True,
    )


def _write_version_files(root: Path, version: str) -> None:
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin" / "plugin.json").write_text(
        json.dumps({"name": "demo", "version": version}, indent=2) + "\n", encoding="utf-8"
    )
    (root / "pyproject.toml").write_text(f'[project]\nname = "demo"\nversion = "{version}"\n', encoding="utf-8")


def _snapshot(root: Path) -> dict[str, str]:
    return {n: (root / n).read_text(encoding="utf-8") for n in (".claude-plugin/plugin.json", "pyproject.toml")}


def _emitted(tmp_path: Path, profile: str) -> Any:
    """Render the template for `profile`, load it as a module, zero the fetch backoff."""
    params_factory = importlib.import_module("test_canon_143_genrepo")._params

    path = tmp_path / "emitted" / "publish.py"
    path.parent.mkdir()
    path.write_text(str(gpr.gen_publish_py(params_factory(), profile)), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"emitted_publish_e4_{profile.replace('-', '_')}", path)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._publish_remote_override = None
    module._publish_remote_cache = None
    module._FETCH_RETRY_BACKOFF_SEC = (0.0, 0.0)
    return module


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CPV_PUBLISH_REMOTE", raising=False)


def _plugin_with_origin(tmp_path: Path, remote_version: str) -> Path:
    """Bare origin holding `remote_version` on master, plus a clone of it."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    seed.mkdir()
    _git(origin, "init", "--bare", "-b", "master")
    _git(seed, "init", "-b", "master")
    _write_version_files(seed, remote_version)
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "origin", "master")
    _git(tmp_path, "clone", str(origin), str(plugin))
    return plugin


def _break_origin(plugin: Path, tmp_path: Path, remote: str = "origin") -> None:
    _git(plugin, "remote", "set-url", remote, str(tmp_path / "does-not-exist.git"))


@pytest.mark.parametrize("profile", _PROFILES)
def test_unreachable_remote_read_refuses(tmp_path: Path, profile: str, capsys: pytest.CaptureFixture[str]) -> None:
    """Configured remote that cannot be fetched: _read_remote_version exits 1 naming the remote as UNKNOWN."""
    mod = _emitted(tmp_path, profile)
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    _break_origin(plugin, tmp_path)

    with pytest.raises(SystemExit) as exc:
        mod._read_remote_version(plugin)

    assert exc.value.code == 1
    assert "UNKNOWN" in capsys.readouterr().out


@pytest.mark.parametrize("profile", _PROFILES)
def test_unreachable_remote_stage_bump_refuses_and_writes_nothing(tmp_path: Path, profile: str) -> None:
    """Local already 5.31.0, remote 5.30.0 but unreachable: stage_bump exits 1 and leaves every version file untouched."""
    mod = _emitted(tmp_path, profile)
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    _write_version_files(plugin, "5.31.0")
    _git(plugin, "commit", "-am", "chore(release): v5.31.0")
    _break_origin(plugin, tmp_path)
    before = _snapshot(plugin)

    with pytest.raises(SystemExit) as exc:
        mod.stage_bump(plugin, "5.32.0", dry_run=False)

    assert exc.value.code == 1
    assert _snapshot(plugin) == before


def test_unreachable_remote_refuses_at_main_before_any_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """main() reads the baseline first: an unreachable remote exits 1 before bypass-guard, lint or tests run."""
    mod = _emitted(tmp_path, _PROFILES[0])
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    _break_origin(plugin, tmp_path)
    before = _snapshot(plugin)
    monkeypatch.chdir(plugin)
    monkeypatch.setattr(sys, "argv", ["publish.py", "--patch", "--dry-run"])

    with pytest.raises(SystemExit) as exc:
        mod.main()

    out = capsys.readouterr().out
    assert exc.value.code == 1
    assert "UNKNOWN" in out
    assert "Publish pipeline:" not in out
    assert _snapshot(plugin) == before


def test_explicit_publish_remote_is_the_one_fetched(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """--remote plugin: a broken `plugin` remote refuses even though `origin` is healthy, and the message names it."""
    mod = _emitted(tmp_path, _PROFILES[0])
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    _git(plugin, "remote", "add", "plugin", str(tmp_path / "does-not-exist.git"))
    mod._publish_remote_override = "plugin"

    with pytest.raises(SystemExit) as exc:
        mod._read_remote_version(plugin)

    assert exc.value.code == 1
    assert "'plugin'" in capsys.readouterr().out


@pytest.mark.parametrize("profile", _PROFILES)
def test_no_remote_at_all_falls_back_to_local(tmp_path: Path, profile: str) -> None:
    """A repo with no remotes (first release): the read returns None and stage_bump bumps from the local version."""
    mod = _emitted(tmp_path, profile)
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    _git(plugin, "init", "-b", "master")
    _write_version_files(plugin, "5.31.0")

    assert mod._read_remote_version(plugin) is None
    mod.stage_bump(plugin, "5.31.1", dry_run=False)

    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"] == "5.31.1"


def test_empty_remote_falls_back_to_local(tmp_path: Path) -> None:
    """Remote reachable but with no branch yet (first push): the read returns None instead of refusing."""
    mod = _emitted(tmp_path, _PROFILES[0])
    origin = tmp_path / "origin.git"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "master")
    _git(tmp_path, "clone", str(origin), str(plugin))
    _write_version_files(plugin, "5.31.0")

    assert mod._read_remote_version(plugin) is None


@pytest.mark.parametrize("profile", _PROFILES)
def test_reachable_remote_version_is_the_baseline(tmp_path: Path, profile: str) -> None:
    """Reachable remote at 5.30.0 with local 5.31.0: the read returns the REMOTE version, and the recovery skip leaves files alone."""
    mod = _emitted(tmp_path, profile)
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    _write_version_files(plugin, "5.31.0")
    _git(plugin, "commit", "-am", "chore(release): v5.31.0")
    before = _snapshot(plugin)

    assert mod._read_remote_version(plugin) == "5.30.0"
    mod.stage_bump(plugin, "5.31.0", dry_run=False)

    assert _snapshot(plugin) == before


def test_stale_tracking_ref_is_refreshed_by_the_fetch(tmp_path: Path) -> None:
    """The remote moves to 5.40.0 after the clone: the fetch makes the read see 5.40.0, not the stale 5.30.0."""
    mod = _emitted(tmp_path, _PROFILES[0])
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    seed = tmp_path / "seed"
    _write_version_files(seed, "5.40.0")
    _git(seed, "commit", "-am", "advance")
    _git(seed, "push", "origin", "master")

    assert mod._read_remote_version(plugin) == "5.40.0"


def test_origin_branch_without_plugin_json_refuses(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Fetch works and the remote branch exists but has no plugin.json: exit 1, not a silent local fallback."""
    mod = _emitted(tmp_path, _PROFILES[0])
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    seed.mkdir()
    _git(origin, "init", "--bare", "-b", "master")
    _git(seed, "init", "-b", "master")
    (seed / "README.md").write_text("no manifest here\n", encoding="utf-8")
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "seed without plugin.json")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "origin", "master")
    _git(tmp_path, "clone", str(origin), str(plugin))
    _write_version_files(plugin, "5.31.0")

    with pytest.raises(SystemExit) as exc:
        mod._read_remote_version(plugin)

    assert exc.value.code == 1
    assert "could not be read" in capsys.readouterr().out


def test_corrupt_git_config_is_unknown_not_no_remote(tmp_path: Path) -> None:
    """A git error other than "no such remote" (corrupt .git/config) counts as configured, so the read does not fall back."""
    mod = _emitted(tmp_path, _PROFILES[0])
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    with (plugin / ".git" / "config").open("a", encoding="utf-8") as fh:
        fh.write('[remote "broken\n')

    assert mod._remote_configured(plugin, "origin") is True
    with pytest.raises(SystemExit):
        mod._read_remote_version(plugin)



def test_local_tag_differing_from_remote_tag_does_not_refuse(tmp_path: Path) -> None:
    """A local tag that differs from the remote tag of the same name must not read as an unreachable remote."""
    mod = _emitted(tmp_path, _PROFILES[0])
    plugin = _plugin_with_origin(tmp_path, "5.30.0")
    seed = tmp_path / "seed"
    _git(seed, "tag", "v5.30.0")
    _git(seed, "push", "origin", "v5.30.0")
    _git(plugin, "fetch", "--tags", "origin")
    # Re-point the local tag at a different commit: `git fetch --tags` now exits 1 ("would clobber existing tag").
    (plugin / "extra.txt").write_text("local only\n", encoding="utf-8")
    _git(plugin, "add", "extra.txt")
    _git(plugin, "commit", "-m", "local commit")
    _git(plugin, "tag", "-f", "v5.30.0")

    assert mod._read_remote_version(plugin) == "5.30.0"
