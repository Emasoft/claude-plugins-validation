#!/usr/bin/env python3
"""TRDD-VCHYLHCV: Gate 7 must fail closed when origin cannot be fetched.

On 2026-11-28 a fetch that failed under host load made `stage_bump` bump from
the local plugin.json (already 5.31.0, origin at 5.30.0) to 5.32.0 and push,
skipping 5.31.0. These tests use real git repositories (a bare repo as origin,
a clone as the plugin) and no mocks; the only monkeypatch zeroes the fetch
retry backoff so a failing case does not wait 7 s.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import publish  # noqa: E402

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
    (root / "CLAUDE.md").write_text(f"| **version** | `{version}` |\n", encoding="utf-8")


def _snapshot(root: Path) -> dict[str, str]:
    names = (".claude-plugin/plugin.json", "pyproject.toml", "CLAUDE.md")
    return {n: (root / n).read_text(encoding="utf-8") for n in names}


@pytest.fixture(autouse=True)
def _fast_fetch_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    """Zero the fetch retry waits and drop the per-process fetch memo."""
    monkeypatch.setattr(publish, "_FETCH_RETRY_BACKOFF_SEC", (0.0, 0.0))
    publish._refresh_remote_tracking_refs.cache_clear()


def _make_plugin_with_origin(tmp_path: Path, remote_version: str) -> Path:
    """Bare origin holding `remote_version` on master, plus a clone of it."""
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    seed.mkdir()
    _git(origin, "init", "--bare", "-b", "master")
    # Keep pushed objects loose (never unpacked into a pack) so tests that delete a
    # blob file do not depend on the machine's git packing defaults.
    _git(origin, "config", "receive.unpackLimit", "100000")
    _git(seed, "init", "-b", "master")
    _write_version_files(seed, remote_version)
    _git(seed, "add", ".")
    _git(seed, "commit", "-m", "seed")
    _git(seed, "remote", "add", "origin", str(origin))
    _git(seed, "push", "origin", "master")
    _git(tmp_path, "clone", str(origin), str(plugin))
    return plugin


def test_unreachable_origin_refuses_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Origin URL points to a missing path: stage_bump returns 1 and no version file changes."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    _git(plugin, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))
    before = _snapshot(plugin)

    rc, new_version = publish.stage_bump(plugin, "minor", dry_run=False)

    assert rc == 1
    assert new_version is None
    assert _snapshot(plugin) == before
    assert "UNKNOWN" in capsys.readouterr().err


def test_idempotent_recovery_when_local_already_at_target(tmp_path: Path) -> None:
    """Origin reachable at 5.30.0, local already 5.31.0, --minor: returns (0, 5.31.0), no file changed."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    _write_version_files(plugin, "5.31.0")
    _git(plugin, "commit", "-am", "chore(release): v5.31.0")
    before = _snapshot(plugin)

    rc, new_version = publish.stage_bump(plugin, "minor", dry_run=False)

    assert (rc, new_version) == (0, "5.31.0")
    assert _snapshot(plugin) == before


def test_no_origin_bumps_from_local(tmp_path: Path) -> None:
    """A repo with no origin remote (first release) still bumps from the local plugin.json."""
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    _git(plugin, "init", "-b", "master")
    _write_version_files(plugin, "5.31.0")

    rc, new_version = publish.stage_bump(plugin, "patch", dry_run=False)

    assert (rc, new_version) == (0, "5.31.1")
    assert json.loads((plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))["version"] == "5.31.1"


def test_local_equals_remote_bumps_normally(tmp_path: Path) -> None:
    """Origin reachable and local equals remote: the normal bump is applied to every version file."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")

    rc, new_version = publish.stage_bump(plugin, "patch", dry_run=False)

    assert (rc, new_version) == (0, "5.30.1")
    snap = _snapshot(plugin)
    assert "5.30.1" in snap[".claude-plugin/plugin.json"]
    assert "5.30.1" in snap["pyproject.toml"]
    assert "5.30.1" in snap["CLAUDE.md"]


def test_unreachable_origin_refuses_even_when_local_is_already_bumped(tmp_path: Path) -> None:
    """The skip-the-bump recovery path (local 5.31.0, remote 5.30.0) also refuses when origin is unfetchable."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    _write_version_files(plugin, "5.31.0")
    _git(plugin, "commit", "-am", "chore(release): v5.31.0")
    _git(plugin, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))
    before = _snapshot(plugin)

    rc, new_version = publish.stage_bump(plugin, "minor", dry_run=False)

    assert (rc, new_version) == (1, None)
    assert _snapshot(plugin) == before


def test_corrupt_git_config_is_unknown_not_no_origin(tmp_path: Path) -> None:
    """A git error other than "no such remote" (corrupt .git/config) counts as origin configured, so stage_bump refuses."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    with (plugin / ".git" / "config").open("a", encoding="utf-8") as fh:
        fh.write('[remote "broken\n')
    before = _snapshot(plugin)

    assert publish._origin_configured(plugin) is True
    rc, new_version = publish.stage_bump(plugin, "patch", dry_run=False)

    assert (rc, new_version) == (1, None)
    assert _snapshot(plugin) == before


def test_cached_fetch_failure_is_retried_once_before_gate_7_refuses(tmp_path: Path) -> None:
    """Fetch failure memoised earlier, origin restored, local 5.31.0 vs remote 5.30.0: Gate 7 re-reads the remote, takes the idempotent path."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    _write_version_files(plugin, "5.31.0")
    _git(plugin, "commit", "-am", "chore(release): v5.31.0")
    real_origin = str(tmp_path / "origin.git")
    _git(plugin, "remote", "set-url", "origin", str(tmp_path / "does-not-exist.git"))
    assert publish._read_remote_version(plugin) is None
    assert publish._remote_state_unknown(plugin) is True  # failure is now memoised
    _git(plugin, "remote", "set-url", "origin", real_origin)
    before = _snapshot(plugin)

    rc, new_version = publish.stage_bump(plugin, "minor", dry_run=False)

    # Without the recomputed remote, baseline falls back to local 5.31.0 and this would bump to 5.32.0.
    assert (rc, new_version) == (0, "5.31.0")
    assert _snapshot(plugin) == before


def test_origin_branch_without_plugin_json_refuses(tmp_path: Path) -> None:
    """Fetch works and origin/master exists but has no plugin.json: stage_bump returns 1, no version file changes."""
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
    before = _snapshot(plugin)

    rc, new_version = publish.stage_bump(plugin, "minor", dry_run=False)

    assert (rc, new_version) == (1, None)
    assert _snapshot(plugin) == before


def test_unreadable_plugin_json_blob_on_existing_branch_refuses(tmp_path: Path) -> None:
    """Fetch works but `git show origin/master:plugin.json` fails (missing blob, as under load): stage_bump returns 1."""
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    blob = subprocess.run(
        ["git", "rev-parse", "origin/master:.claude-plugin/plugin.json"],
        cwd=str(plugin),
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (plugin / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    _write_version_files(plugin, "5.31.0")
    before = _snapshot(plugin)

    rc, new_version = publish.stage_bump(plugin, "minor", dry_run=False)

    assert (rc, new_version) == (1, None)
    assert _snapshot(plugin) == before


def test_empty_remote_bumps_from_local(tmp_path: Path) -> None:
    """Origin is a bare repo with no branches (first push): stage_bump still bumps from the local plugin.json."""
    origin = tmp_path / "origin.git"
    plugin = tmp_path / "plugin"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "master")
    _git(tmp_path, "clone", str(origin), str(plugin))
    _write_version_files(plugin, "5.31.0")

    rc, new_version = publish.stage_bump(plugin, "patch", dry_run=False)

    assert (rc, new_version) == (0, "5.31.1")
    assert "5.31.1" in (plugin / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8")


def _rev(cwd: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref], cwd=str(cwd), check=True, capture_output=True, text=True
    ).stdout.strip()


def test_local_tag_differing_from_origin_does_not_block_the_fetch(tmp_path: Path) -> None:
    """A local tag that differs from origin's same-name tag must not read as "origin unreachable".

    On 2026-11-28 `git fetch --tags origin` exited 1 on 485 such tags ("would clobber
    existing tag") and Gate 7 refused every release from that clone. The fetch now
    refreshes branch refs only; it must succeed, move origin/master, and leave the
    local tag where it was.
    """
    plugin = _make_plugin_with_origin(tmp_path, "5.30.0")
    seed = tmp_path / "seed"
    _git(seed, "tag", "v1")
    _git(seed, "push", "origin", "v1")
    (plugin / "local.txt").write_text("local\n", encoding="utf-8")
    _git(plugin, "add", "local.txt")
    _git(plugin, "commit", "-m", "local")
    _git(plugin, "tag", "v1")
    local_tag = _rev(plugin, "refs/tags/v1")
    _write_version_files(seed, "5.31.0")
    _git(seed, "commit", "-am", "bump")
    _git(seed, "push", "origin", "master")
    new_master = _rev(seed, "HEAD")

    assert publish._refresh_remote_tracking_refs(plugin) is True
    assert _rev(plugin, "refs/remotes/origin/master") == new_master
    assert _rev(plugin, "refs/tags/v1") == local_tag
    assert publish._remote_state_unknown(plugin) is False
    assert publish._read_remote_version(plugin) == "5.31.0"
