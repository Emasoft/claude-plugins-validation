"""TRDD-ZEC9BPZF part 2: a first publish whose bump commit landed but whose push failed must resume, not re-bump.

With no publish-remote branch (empty remote, or no remote at all) the generated publish.py has no
remote baseline, so the re-run used to bump again from the already-bumped local version and lost
one version. Real git, local bare remotes, no mocks. main() is not driven.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(REPO_ROOT / "tests"))

gpr = importlib.import_module("scripts.generate_plugin_repo")
prof = importlib.import_module("scripts.cpv_pipeline_profile")

from test_canon_143_genrepo import (
    _params,  # type: ignore[import-not-found]  # noqa: E402
)

_PROFILES = [
    prof.PROFILE_STANDARD,
    prof.PROFILE_REMOTE_VALIDATION,
    prof.PROFILE_SUBMODULE_BUILD,
    prof.PROFILE_BINARY_RELEASE,
]
_BUMP_SUBJECT = "chore: bump version to 0.2.2"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True).stdout.strip()


def _emit(tmp_path: Path) -> Any:
    scripts = tmp_path / "emitted"
    scripts.mkdir()
    path = scripts / "publish.py"
    path.write_text(gpr.gen_publish_py(_params()), encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"emitted_publish_zec_p2_{uuid.uuid4().hex}", path)
    assert spec is not None and spec.loader is not None
    module: Any = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module._publish_remote_override = None
    module._publish_remote_cache = None
    return module


def _commit_version(root: Path, version: str, subject: str) -> None:
    manifest = root / ".claude-plugin" / "plugin.json"
    manifest.parent.mkdir(exist_ok=True)
    manifest.write_text(json.dumps({"name": "my-plugin", "version": version}), encoding="utf-8")
    _git(root, "add", ".claude-plugin/plugin.json")
    _git(root, "commit", "-q", "-m", subject)


def _work_repo(tmp_path: Path, *, remote: str) -> Path:
    """Work repo; ``remote`` is "empty" (bare, no branch), "none" (not configured) or "pushed" (bare, has master)."""
    root = tmp_path / "work"
    root.mkdir()
    _git(root, "init", "-q", "-b", "master")
    _git(root, "config", "user.email", "t@example.invalid")
    _git(root, "config", "user.name", "t")
    _git(root, "config", "core.hooksPath", str(tmp_path / "no-hooks"))
    if remote != "none":
        bare = tmp_path / "owner" / "repo.git"
        bare.mkdir(parents=True)
        _git(bare, "init", "--bare", "-q", "-b", "master")
        _git(root, "remote", "add", "origin", str(bare))
    return root


def _resume_state(tmp_path: Path, *, remote: str) -> Path:
    """The interrupted first publish: 0.2.1 commit, then the 0.2.2 bump commit, bump never pushed."""
    root = _work_repo(tmp_path, remote=remote)
    _commit_version(root, "0.2.1", "feat: initial")
    if remote == "pushed":
        _git(root, "push", "-q", "origin", "master")
    _commit_version(root, "0.2.2", _BUMP_SUBJECT)
    return root


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CPV_SKIP_GH_AUTH_CHECK", "1")
    for name in ("CPV_PUBLISH_REMOTE", "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS"):
        monkeypatch.delenv(name, raising=False)


def test_resume_empty_remote_returns_pre_bump_baseline(tmp_path: Path) -> None:
    """Empty remote + bump commit at HEAD: the release resumes at (0.2.1 -> 0.2.2), no second bump."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="empty")
    assert mod._resolve_release_version(root, "0.2.2", None, None) == ("0.2.1", "0.2.2")


def test_empty_remote_without_bump_commit_bumps_from_local(tmp_path: Path) -> None:
    """Empty remote, HEAD is not a bump commit, forced patch: the first release still bumps from local."""
    mod = _emit(tmp_path)
    root = _work_repo(tmp_path, remote="empty")
    _commit_version(root, "0.2.2", "feat: initial")
    assert mod._resolve_release_version(root, "0.2.2", None, "patch") == ("0.2.2", "0.2.3")


def test_remote_branch_baseline_is_unchanged_by_resume_logic(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Remote branch at 0.2.1, local bump commit 0.2.2, forced patch: the remote stays the baseline and is named."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="pushed")
    remote_version = mod._read_remote_version(root)
    assert remote_version == "0.2.1"
    assert mod._resolve_release_version(root, "0.2.2", remote_version, "patch") == ("0.2.1", "0.2.2")
    out = capsys.readouterr().out
    assert "Local plugin.json is at 0.2.2 but origin is at 0.2.1" in out
    assert "resuming interrupted first publish" not in out


def test_resume_with_forced_bump_exits_1(tmp_path: Path) -> None:
    """A forced --minor on an interrupted first publish is ambiguous: exit 1."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="empty")
    with pytest.raises(SystemExit) as exc:
        mod._resolve_release_version(root, "0.2.2", None, "minor")
    assert exc.value.code == 1


def test_resume_with_tag_already_on_remote_exits_1(tmp_path: Path) -> None:
    """The release tag is on the remote while its branch is missing: inconsistent state, exit 1."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="empty")
    _git(root, "tag", "v0.2.2")
    _git(root, "push", "-q", "origin", "refs/tags/v0.2.2")
    with pytest.raises(SystemExit) as exc:
        mod._resolve_release_version(root, "0.2.2", None, None)
    assert exc.value.code == 1


def test_bump_commit_with_unreadable_parent_manifest_exits_1(tmp_path: Path) -> None:
    """The bump commit parent has no plugin.json: the pre-bump version is unreadable, exit 1."""
    mod = _emit(tmp_path)
    root = _work_repo(tmp_path, remote="empty")
    (root / "README.md").write_text("x", encoding="utf-8")
    _git(root, "add", "README.md")
    _git(root, "commit", "-q", "-m", "docs: readme")
    _commit_version(root, "0.2.2", _BUMP_SUBJECT)
    with pytest.raises(SystemExit) as exc:
        mod._resolve_release_version(root, "0.2.2", None, None)
    assert exc.value.code == 1


def test_resume_without_configured_remote_skips_tag_check(tmp_path: Path) -> None:
    """No remote configured + bump commit at HEAD: resumes at (0.2.1 -> 0.2.2) without asking a remote."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="none")
    assert mod._resolve_release_version(root, "0.2.2", None, None) == ("0.2.1", "0.2.2")


def test_stage_bump_skips_when_local_already_at_target_with_empty_remote(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """stage_bump on the resume state (empty remote) leaves plugin.json untouched and says it skipped."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="empty")
    manifest = root / ".claude-plugin" / "plugin.json"
    before = manifest.read_bytes()
    mod.stage_bump(root, "0.2.2", False)
    assert manifest.read_bytes() == before
    assert "skipping bump" in capsys.readouterr().out


def test_resume_with_unreachable_remote_exits_1_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A configured remote that cannot be asked about the tag refuses the resume and leaves plugin.json untouched."""
    mod = _emit(tmp_path)
    root = _resume_state(tmp_path, remote="none")
    _git(root, "remote", "add", "origin", str(tmp_path / "missing" / "repo.git"))
    manifest = root / ".claude-plugin" / "plugin.json"
    before = manifest.read_bytes()
    with pytest.raises(SystemExit) as exc:
        mod._resolve_release_version(root, "0.2.2", None, None)
    assert exc.value.code == 1
    assert "Could not ask" in capsys.readouterr().out
    assert manifest.read_bytes() == before


@pytest.mark.parametrize("profile", _PROFILES)
def test_rendered_profile_defines_resume_helpers_and_main_calls_them(profile: str) -> None:
    """Every rendered profile parses, defines both resume helpers, and main() calls _resolve_release_version."""
    tree = ast.parse(gpr.gen_publish_py(_params(), profile))
    defined = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert {"_resolve_release_version", "_interrupted_first_publish"} <= defined
    mains = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "main"]
    assert len(mains) == 1
    called = {
        c.func.id for c in ast.walk(mains[0]) if isinstance(c, ast.Call) and isinstance(c.func, ast.Name)
    }
    assert "_resolve_release_version" in called
