#!/usr/bin/env python3
"""Canon publish pipeline fixes: issues #300, #301 (defect 1), #313 (dry-run lockfile), #299 (C3).

Each test drives the RENDERED canon (the bytes plugins receive), imported as a module.

* #300: `--gate` (run_gate) must run the same CI-parity preflight as the publish path,
  so a gate-green tree cannot fail CI on a Mega-Linter sub-linter (cspell, ...).
* #301 defect 1: a rerun after a refused push must not render a second `## [X]`
  CHANGELOG section. A local release tag the remote confirms unpushed is dropped
  before git-cliff runs; a pushed tag or an unreadable remote refuses (fail closed).
* #313: `--dry-run` must not commit a re-resolved uv.lock.
* #299 C3: the standardize "would downgrade" skip line names which hardening markers
  the plugin is ahead on and which it is behind on.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, gen_publish_py  # noqa: E402

_REAL_RUN = subprocess.run
_REAL_COMPLETED = subprocess.CompletedProcess


def _render() -> str:
    params = PluginParams(
        name="p", description="d", author="a", author_email="a@example.com", license="MIT",
        python_version="3.12", github_owner="o", marketplace="m", version="0.1.0",
    )
    return gen_publish_py(params)


@pytest.fixture
def emitted(tmp_path: Path) -> ModuleType:
    path = tmp_path / "generated_publish.py"
    path.write_text(_render(), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("generated_publish_lane534", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    r = _REAL_RUN(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com",
         "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false",
         "-c", "tag.gpgsign=false", *args],
        cwd=repo, check=True, capture_output=True, text=True, timeout=60,
    )
    return r.stdout.strip()


# -- #300: the gate runs the CI-parity preflight ---------------------------------------


def _stub_gate_world(emitted: ModuleType, monkeypatch: pytest.MonkeyPatch, preflight) -> list[list[str]]:
    """Make every gate tool succeed; `preflight(argv)` decides the ci-preflight result."""
    calls: list[list[str]] = []

    def fake_run(cmd, *args, **kwargs):
        argv = [str(x) for x in cmd]
        calls.append(argv)
        empty = "" if kwargs.get("text") else b""
        rc = preflight(argv) if "ci-preflight" in argv else 0
        return _REAL_COMPLETED(argv, rc, stdout=empty, stderr=empty)

    monkeypatch.setattr(emitted.subprocess, "run", fake_run)
    monkeypatch.setattr(emitted.shutil, "which", lambda name: f"/usr/bin/{name}")
    monkeypatch.setattr(emitted, "_get_process_ancestry", lambda: [(10, "python scripts/publish.py --gate")])
    monkeypatch.setattr(emitted, "_secret_scan", lambda root: 0)
    monkeypatch.setattr(emitted, "_fork_parity_probe", lambda root, timeout: 0)
    return calls


def _gate_tree(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / "scripts").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "tests" / "test_x.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    return root


def test_gate_blocks_when_ci_preflight_fails(emitted, monkeypatch, tmp_path, capsys) -> None:
    """Red before the fix: run_gate never called ci-preflight, so it returned 0 here."""
    calls = _stub_gate_world(emitted, monkeypatch, lambda argv: 1)
    rc = emitted.run_gate(_gate_tree(tmp_path))
    out = capsys.readouterr().out
    assert any("ci-preflight" in c for c in calls), "the gate never ran the CI-parity preflight"
    assert rc == 1
    assert "CI-parity preflight FAILED" in out
    assert "All gates passed" not in out


def test_gate_passes_when_ci_preflight_passes(emitted, monkeypatch, tmp_path, capsys) -> None:
    calls = _stub_gate_world(emitted, monkeypatch, lambda argv: 0)
    rc = emitted.run_gate(_gate_tree(tmp_path))
    out = capsys.readouterr().out
    assert any("ci-preflight" in c for c in calls)
    assert rc == 0
    assert "All gates passed" in out


def test_gate_blocks_when_ci_preflight_times_out(emitted, monkeypatch, tmp_path, capsys) -> None:
    def timeout(argv):
        raise subprocess.TimeoutExpired(argv, 1)

    _stub_gate_world(emitted, monkeypatch, timeout)
    assert emitted.run_gate(_gate_tree(tmp_path)) == 1
    assert "timed out" in capsys.readouterr().out


def test_gate_preflight_uses_the_pinned_cpv_and_the_push_budget_covers_it(emitted) -> None:
    text = _render()
    body = text.split("def _ci_preflight(")[1].split("\ndef ")[0]
    assert "git+https://github.com/Emasoft/claude-plugins-validation@" in body
    assert "ci-preflight" in body
    # The pre-push gate runs inside the push wall clock: two remote CPV runs now.
    assert emitted._PUSH_TIMEOUT_SEC >= 2 * emitted._CPV_TIMEOUT_SEC + 2 * emitted._DEFAULT_TEST_SUITE_TIMEOUT


# -- #301 defect 1: unpushed local release tags are dropped before git-cliff -----------


@pytest.fixture
def rerun_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A publish that tagged locally, had its push refused, then got a fix commit."""
    monkeypatch.delenv("CPV_PUBLISH_REMOTE", raising=False)
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "t")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "t@example.com")
    bare = tmp_path / "remote.git"
    _REAL_RUN(["git", "init", "-q", "--bare", str(bare)], check=True, timeout=60)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / ".claude-plugin").mkdir()
    (repo / ".claude-plugin" / "plugin.json").write_text("{\"name\": \"p\", \"version\": \"0.1.0\"}\n")
    (repo / "cliff.toml").write_text("[changelog]\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "feat: initial")
    _git(repo, "remote", "add", "origin", str(bare))
    _git(repo, "push", "-q", "origin", "HEAD")
    (repo / "a.txt").write_text("bump\n")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-q", "-m", "chore: bump version to 0.2.0")
    _git(repo, "tag", "-a", "v0.2.0", "-m", "Release v0.2.0")
    _git(repo, "tag", "-a", "p--v0.2.0", "-m", "p 0.2.0")
    (repo / "b.txt").write_text("fix\n")
    _git(repo, "add", "b.txt")
    _git(repo, "commit", "-q", "-m", "fix: the cause of the refused push")
    return repo


def _stub_cliff(emitted: ModuleType, monkeypatch: pytest.MonkeyPatch, repo: Path) -> list[dict[str, bool]]:
    """Record which release tags exist locally at the moment git-cliff would run."""
    seen: list[dict[str, bool]] = []
    real_run_program = emitted.run_program

    def fake_run_program(program, args, *a, **kw):
        if program == "git-cliff":
            seen.append({t: emitted._local_tag_exists(repo, t) for t in ("v0.2.0", "p--v0.2.0")})
            (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [0.2.0]\n\n- Fix\n", encoding="utf-8")  # as -o does
            return _REAL_COMPLETED([program, *args], 0, stdout="", stderr="")
        return real_run_program(program, args, *a, **kw)

    real_which = emitted.shutil.which
    monkeypatch.setattr(emitted, "run_program", fake_run_program)
    monkeypatch.setattr(emitted.shutil, "which",
                        lambda name: "/usr/bin/git-cliff" if name == "git-cliff" else real_which(name))
    monkeypatch.setattr(emitted, "_write_release_notes", lambda root, new_ver, tag, written: None)
    return seen


def test_rerun_drops_unpushed_tags_before_git_cliff(emitted, monkeypatch, rerun_repo) -> None:
    """Red before the fix: both tags still sat on the old bump commit when git-cliff ran."""
    seen = _stub_cliff(emitted, monkeypatch, rerun_repo)
    emitted.stage_changelog(rerun_repo, "0.2.0", False)
    assert seen == [{"v0.2.0": False, "p--v0.2.0": False}]


def test_rerun_refuses_when_the_tag_is_already_pushed(emitted, monkeypatch, rerun_repo) -> None:
    _git(rerun_repo, "push", "-q", "origin", "v0.2.0")
    seen = _stub_cliff(emitted, monkeypatch, rerun_repo)
    with pytest.raises(SystemExit) as exc:
        emitted.stage_changelog(rerun_repo, "0.2.0", False)
    assert exc.value.code == 1
    assert seen == []
    assert emitted._local_tag_exists(rerun_repo, "v0.2.0")


def test_rerun_refuses_when_the_remote_is_unreadable(emitted, monkeypatch, rerun_repo, tmp_path) -> None:
    _git(rerun_repo, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    seen = _stub_cliff(emitted, monkeypatch, rerun_repo)
    with pytest.raises(SystemExit) as exc:
        emitted.stage_changelog(rerun_repo, "0.2.0", False)
    assert exc.value.code == 1
    assert seen == []
    assert emitted._local_tag_exists(rerun_repo, "v0.2.0")
    assert emitted._local_tag_exists(rerun_repo, "p--v0.2.0")


def test_first_run_without_tags_is_unchanged(emitted, monkeypatch, rerun_repo) -> None:
    _git(rerun_repo, "tag", "-d", "v0.2.0", "p--v0.2.0")
    seen = _stub_cliff(emitted, monkeypatch, rerun_repo)
    emitted.stage_changelog(rerun_repo, "0.2.0", False)
    assert seen == [{"v0.2.0": False, "p--v0.2.0": False}]


def test_dry_run_changelog_never_touches_tags(emitted, monkeypatch, rerun_repo) -> None:
    seen = _stub_cliff(emitted, monkeypatch, rerun_repo)
    emitted.stage_changelog(rerun_repo, "0.2.0", True)
    assert seen == []
    assert emitted._local_tag_exists(rerun_repo, "v0.2.0")
    assert emitted._local_tag_exists(rerun_repo, "p--v0.2.0")


# -- #313: --dry-run must not commit a re-resolved uv.lock -----------------------------


@pytest.fixture
def lock_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    # The stage commits through the plain `git` on PATH: give it an identity and keep
    # any globally configured hook or signing setup out of the scratch repo.
    for var in ("GIT_AUTHOR_NAME", "GIT_COMMITTER_NAME"):
        monkeypatch.setenv(var, "t")
    for var in ("GIT_AUTHOR_EMAIL", "GIT_COMMITTER_EMAIL"):
        monkeypatch.setenv(var, "t@example.com")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "2")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "core.hooksPath")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_KEY_1", "commit.gpgsign")
    monkeypatch.setenv("GIT_CONFIG_VALUE_1", "false")
    repo = tmp_path / "lockrepo"
    repo.mkdir()
    _git(repo, "init", "-q")
    (repo / "uv.lock").write_text("version = 1\n")
    _git(repo, "add", "uv.lock")
    _git(repo, "commit", "-q", "-m", "init")
    (repo / "uv.lock").write_text("version = 2\n")
    return repo


def test_dry_run_does_not_commit_uv_lock(emitted, lock_repo, capsys) -> None:
    """Red before the fix: stage_check_clean took no dry_run and committed uv.lock."""
    head = _git(lock_repo, "rev-parse", "HEAD")
    emitted.stage_check_clean(lock_repo, True)
    assert _git(lock_repo, "rev-parse", "HEAD") == head
    assert _git(lock_repo, "status", "--porcelain") == "M uv.lock"
    assert "Would auto-commit uv.lock" in capsys.readouterr().out


def test_real_run_still_commits_only_uv_lock(emitted, lock_repo) -> None:
    head = _git(lock_repo, "rev-parse", "HEAD")
    emitted.stage_check_clean(lock_repo, False)
    assert _git(lock_repo, "rev-parse", "HEAD") != head
    assert _git(lock_repo, "status", "--porcelain") == ""


def test_main_passes_dry_run_to_the_clean_check() -> None:
    main_src = _render().split("\ndef main(")[1]
    assert "stage_check_clean(root, args.dry_run)" in main_src


# -- #299 C3: the downgrade skip line says what is ahead and what is behind ------------


def test_skip_line_names_ahead_and_behind_markers(tmp_path: Path) -> None:
    from standardize_plugin import _force_template_skip_reason

    rel = ".github/workflows/release.yml"
    canon = "name: x\nstep: SHA256SUMS\n"
    plugin = "name: x\ntimeout-minutes: 30\n"
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_text(plugin, encoding="utf-8")
    line = _force_template_skip_reason(f, rel, canon, set(), tmp_path, "standard")
    assert line is not None
    assert "at/AHEAD of canon (would downgrade)" in line
    assert "ahead on: timeout-minutes" in line
    assert "behind on: SHA256SUMS" in line


def test_skip_line_ahead_only_says_behind_on_none(tmp_path: Path) -> None:
    from standardize_plugin import _force_template_skip_reason

    rel = ".github/workflows/release.yml"
    canon = "permissions: read\nname: x\n"
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_text(canon + "timeout-minutes: 30\n", encoding="utf-8")
    line = _force_template_skip_reason(f, rel, canon, set(), tmp_path, "standard")
    assert line is not None
    assert "ahead on: timeout-minutes" in line
    assert "behind on: none" in line


# -- #301 defect 3: stage 14 names earlier unpushed bump commits, never rewrites -------


def _stub_stage14(emitted: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(emitted, "_resolve_owner_repo", lambda root: ("o", "r"))
    monkeypatch.setattr(emitted, "_ensure_gh_auth", lambda owner, repo: None)
    # Issue 283: the committed-candidate validation has its own tests; this helper is about stage 14 only.
    monkeypatch.setattr(emitted, "_validate_committed_candidate", lambda root, sha: 0)
    monkeypatch.setattr(emitted, "_remote_tag_exists", lambda root, tag: True)
    monkeypatch.setattr(emitted, "git_with_retry",
                        lambda *a, **kw: _REAL_COMPLETED(list(a[:1]), 0, stdout="", stderr=""))


def test_stage14_notes_an_earlier_unpushed_bump_commit(emitted, monkeypatch, rerun_repo, capsys) -> None:
    """The rerun_repo already holds one unpushed bump commit; stage 14 adds a second."""
    _stub_stage14(emitted, monkeypatch)
    (rerun_repo / "plugin_change.txt").write_text("x\n")
    _git(rerun_repo, "add", "plugin_change.txt")
    _git(rerun_repo, "commit", "-q", "-m", "docs: unrelated change")
    (rerun_repo / "a.txt").write_text("bumped again\n")
    _git(rerun_repo, "add", "a.txt")
    before = emitted._unpushed_subjects(rerun_repo)
    emitted.stage_commit_and_push(rerun_repo, "0.2.0", False)
    out = capsys.readouterr().out
    assert before.count("chore: bump version to 0.2.0") == 1
    assert "NOTE: 1 earlier unpushed 'chore: bump version to 0.2.0'" in out
    # Nothing rewrote history: the earlier bump commit is still in the log.
    assert emitted._unpushed_subjects(rerun_repo).count("chore: bump version to 0.2.0") == 2


def test_stage14_prints_no_note_without_an_earlier_bump_commit(emitted, monkeypatch, rerun_repo, capsys) -> None:
    _stub_stage14(emitted, monkeypatch)
    _git(rerun_repo, "push", "-q", "origin", "HEAD")
    (rerun_repo / "a.txt").write_text("bump 0.3.0\n")
    _git(rerun_repo, "add", "a.txt")
    emitted.stage_commit_and_push(rerun_repo, "0.3.0", False)
    assert "NOTE:" not in capsys.readouterr().out
