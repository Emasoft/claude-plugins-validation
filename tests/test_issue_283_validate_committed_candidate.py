"""Issue 283 (remainder): the generated publisher validates the exact COMMITTED release candidate.

Stage 5 validates the tree before the version bump and the release commit; the pre-push hook is the
only other validation and it is absent when the hook is not installed or `core.hooksPath` was reset.
`_validate_committed_candidate(root, sha)` checks the release commit out into a detached worktree and
runs the same strict validator as gate G3 on THAT tree, so untracked or edited working-tree files
cannot influence the verdict, and a non-clean verdict stops the release before the push.

The tests import the RENDERED canon and use a real throwaway git repository (no hooks: it is a fixture
repo in a temp dir, not a project repo).
"""

from __future__ import annotations

import importlib.util
import inspect
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, gen_publish_py  # noqa: E402


def _render() -> str:
    p = PluginParams(
        name="probe-plugin",
        description="probe",
        author="probe",
        author_email="probe@example.com",
        license="MIT",
        python_version="3.12",
        github_owner="probe-owner",
        marketplace="probe-marketplace",
    )
    return gen_publish_py(p)


@pytest.fixture(scope="module")
def emitted(tmp_path_factory):
    root = tmp_path_factory.mktemp("emitted-publish-283")
    path = root / "publish.py"
    path.write_text(_render(), encoding="utf-8")
    spec = importlib.util.spec_from_file_location("emitted_publish_283", path)
    mod = importlib.util.module_from_spec(spec)
    # P3V2YA7P: the emitted publisher inserts its own folder at sys.path[0] when imported (to load
    # its sibling cpv_network_resilience). That folder holds a file named publish.py, so leaving the
    # entry behind made a later `import publish` in this process load this generated publisher
    # instead of scripts/publish.py. Restore sys.path so the import leaves nothing behind.
    saved_path = list(sys.path)
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path[:] = saved_path
    return mod


def _git(root: Path, *args: str) -> str:
    r = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=root, capture_output=True, text=True, check=True, timeout=60,
    )
    return r.stdout.strip()


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "probe-plugin"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "a.txt").write_text("committed\n", encoding="utf-8")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "release candidate")
    sha = _git(root, "rev-parse", "HEAD")
    # The working tree now differs from the commit: an edit and an untracked file.
    (root / "a.txt").write_text("dirty working tree\n", encoding="utf-8")
    (root / "extra.txt").write_text("untracked\n", encoding="utf-8")
    return root, sha


def _record(monkeypatch, emitted, verdict):
    seen: list[dict] = []

    def fake(cwd):
        seen.append({
            "cwd": Path(cwd),
            "a": (Path(cwd) / "a.txt").read_text(encoding="utf-8"),
            "extra": (Path(cwd) / "extra.txt").exists(),
        })
        return verdict

    monkeypatch.setattr(emitted, "_run_candidate_validator", fake)
    return seen


def test_the_validator_sees_the_commit_not_the_working_tree(monkeypatch, emitted, repo):
    root, sha = repo
    seen = _record(monkeypatch, emitted, 0)
    assert emitted._validate_committed_candidate(root, sha) == 0
    assert len(seen) == 1
    assert seen[0]["a"] == "committed\n"
    assert seen[0]["extra"] is False
    assert seen[0]["cwd"] != root


def test_the_checkout_keeps_the_repository_folder_name(monkeypatch, emitted, repo):
    root, sha = repo
    seen = _record(monkeypatch, emitted, 0)
    emitted._validate_committed_candidate(root, sha)
    assert seen[0]["cwd"].name == root.name


def test_the_checkout_is_removed_afterwards(monkeypatch, emitted, repo):
    root, sha = repo
    seen = _record(monkeypatch, emitted, 0)
    emitted._validate_committed_candidate(root, sha)
    assert not seen[0]["cwd"].exists()
    assert "worktree" not in _git(root, "worktree", "list").replace(str(root), "").replace("detached", "")  # only the main one


@pytest.mark.parametrize("verdict", [1, 2, 3, 4])
def test_a_blocking_verdict_stops_the_release(monkeypatch, emitted, repo, capsys, verdict):
    root, sha = repo
    _record(monkeypatch, emitted, verdict)
    assert emitted._validate_committed_candidate(root, sha) == 1
    assert "BLOCKED" in capsys.readouterr().out


@pytest.mark.parametrize("verdict", [5, 127, 137])
def test_a_validator_that_failed_to_run_stops_the_release(monkeypatch, emitted, repo, capsys, verdict):
    root, sha = repo
    _record(monkeypatch, emitted, verdict)
    assert emitted._validate_committed_candidate(root, sha) == 1
    assert "FAILED TO RUN" in capsys.readouterr().out


def test_a_validator_timeout_stops_the_release(monkeypatch, emitted, repo, capsys):
    root, sha = repo
    _record(monkeypatch, emitted, None)
    assert emitted._validate_committed_candidate(root, sha) == 1
    assert "timed out" in capsys.readouterr().out


def test_an_unreadable_commit_never_reaches_the_validator(monkeypatch, emitted, repo, capsys):
    root, _sha = repo
    seen = _record(monkeypatch, emitted, 0)
    assert emitted._validate_committed_candidate(root, "0" * 40) == 1
    assert seen == []
    assert "BLOCKED" in capsys.readouterr().out


def test_a_failed_worktree_remove_leaves_no_dangling_entry(monkeypatch, emitted, repo):
    root, sha = repo
    _record(monkeypatch, emitted, 0)
    real_run = subprocess.run

    def flaky(argv, **kw):
        if "remove" in argv:
            return subprocess.CompletedProcess(argv, 1, stdout="", stderr="simulated failure")
        return real_run(argv, **kw)

    monkeypatch.setattr(emitted.subprocess, "run", flaky)
    assert emitted._validate_committed_candidate(root, sha) == 0
    listing = _git(root, "worktree", "list", "--porcelain")
    assert listing.count("worktree ") == 1  # only the main checkout is left


def test_the_checkout_is_removed_when_the_validator_raises(monkeypatch, emitted, repo):
    root, sha = repo
    holder: list[Path] = []

    def boom(cwd):
        holder.append(Path(cwd))
        raise RuntimeError("validator crashed")

    monkeypatch.setattr(emitted, "_run_candidate_validator", boom)
    with pytest.raises(RuntimeError):
        emitted._validate_committed_candidate(root, sha)
    assert holder and not holder[0].exists()


def test_the_validator_call_is_the_same_strict_command_as_gate_g3(monkeypatch, emitted, tmp_path):
    calls: list[tuple[list[str], str]] = []

    class _R:
        returncode = 0

    def fake_run(argv, **kw):
        calls.append((list(argv), str(kw.get("cwd"))))
        return _R()

    monkeypatch.setattr(emitted.subprocess, "run", fake_run)
    assert emitted._run_candidate_validator(tmp_path) == 0
    argv, cwd = calls[0]
    # The renderer pins the validator URL to the generator's own release; the helper must carry the
    # SAME pinned URL as stage 5 and gate G3, not a second spelling.
    url = argv[2]
    assert url.startswith("git+https://github.com/Emasoft/claude-plugins-validation")
    assert argv[1:] == ["--from", url, "--with", "pyyaml", "cpv-remote-validate", "plugin", ".", "--strict"]
    assert url in inspect.getsource(emitted.stage_validate)
    assert url in inspect.getsource(emitted.run_gate)
    assert cwd == str(tmp_path)


def test_the_check_runs_after_the_release_sha_is_recorded_and_before_the_push(emitted):
    src = inspect.getsource(emitted.stage_commit_and_push)
    recorded = src.index("_release_sha =")
    call = src.index("_validate_committed_candidate(")
    assert recorded < call
    assert call < src.index("_ensure_gh_auth(")
    assert call < src.index('"push", "--atomic"')
