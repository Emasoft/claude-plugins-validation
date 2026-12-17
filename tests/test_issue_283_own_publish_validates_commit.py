"""Issue 283: CPV's own publish.py validates the exact COMMITTED release candidate before the push.

Real throwaway git repository; only the validator subprocess is replaced (it records what it saw), so
the checkout, the anchor and the cleanup are the real code paths. Each case can fail: the working tree
is made dirty after the commit and the validator must still see the committed bytes.
"""

from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

import pytest

_SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import publish  # noqa: E402

_GIT = ["git", "-c", "core.hooksPath=/dev/null", "-c", "user.name=t", "-c", "user.email=t@example.com"]


def _repo(tmp_path: Path) -> Path:
    root = tmp_path / "plug"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "marker.txt").write_text("committed\n", encoding="utf-8")
    (root / ".plugin-self-hashes.json").write_text('{"files": {}}\n', encoding="utf-8")
    subprocess.run([*_GIT, "-C", str(root), "add", "marker.txt", ".plugin-self-hashes.json"], check=True)
    subprocess.run([*_GIT, "-C", str(root), "commit", "-q", "-m", "release"], check=True)
    # Dirty the working tree AFTER the commit: the validator must not see this.
    (root / "marker.txt").write_text("DIRTY working tree\n", encoding="utf-8")
    return root


class _Seen:
    cwd: Path | None = None
    marker: str = ""
    env: dict[str, str] | None = None


def _fake_run(seen: _Seen, code: int):
    def run(cmd, cwd, *, check=True, env=None, timeout=0):  # noqa: ANN001
        seen.cwd = Path(cwd)
        seen.marker = (Path(cwd) / "marker.txt").read_text(encoding="utf-8")
        seen.env = env
        return subprocess.CompletedProcess(cmd, code, stdout="", stderr="")

    return run


def _worktrees(root: Path) -> str:
    return subprocess.run(
        ["git", "-C", str(root), "worktree", "list"], capture_output=True, text=True, check=True
    ).stdout


def test_validator_sees_the_commit_not_the_working_tree_and_checkout_is_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _repo(tmp_path)
    seen = _Seen()
    monkeypatch.setattr(publish, "run", _fake_run(seen, 0))
    assert publish.stage_validate_committed_candidate(root) == 0
    assert seen.marker == "committed\n"
    assert seen.cwd is not None and seen.cwd != root and ".git" not in seen.cwd.parts and seen.cwd.name == root.name
    assert not seen.cwd.exists()
    assert len(_worktrees(root).strip().splitlines()) == 1


def test_anchor_names_the_committed_manifest_and_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = _repo(tmp_path)
    seen = _Seen()
    monkeypatch.setattr(publish, "run", _fake_run(seen, 0))
    publish.stage_validate_committed_candidate(root)
    head = subprocess.run(["git", "-C", str(root), "rev-parse", "HEAD"], capture_output=True, text=True, check=True)
    manifest = hashlib.sha256(b'{"files": {}}\n').hexdigest()
    assert seen.env is not None
    assert seen.env[publish._RELEASE_CANDIDATE_ENV] == f"{manifest}:{head.stdout.strip()}"


@pytest.mark.parametrize("code", [1, 2, 3, 4, 5, 127, 137])
def test_any_non_clean_verdict_or_failure_to_run_blocks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    root = _repo(tmp_path)
    monkeypatch.setattr(publish, "run", _fake_run(_Seen(), code))
    assert publish.stage_validate_committed_candidate(root) == code
    assert len(_worktrees(root).strip().splitlines()) == 1


def test_an_unreadable_repository_blocks_without_calling_the_validator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    called = []
    monkeypatch.setattr(publish, "run", lambda *a, **k: called.append(1))
    not_a_repo = tmp_path / "plain"
    not_a_repo.mkdir()
    assert publish.stage_validate_committed_candidate(not_a_repo) == 1
    assert called == []


def test_the_release_flow_calls_the_gate_before_the_push_and_stops_on_it() -> None:
    """Wiring: stage_commit_tag_push must run the gate ahead of Gate 12 and return its code, else the
    gate exists but nothing pushes through it."""
    import inspect  # noqa: PLC0415

    src = inspect.getsource(publish.stage_commit_tag_push)
    call = src.index("stage_validate_committed_candidate(plugin_root)")
    push = src.index("Gate 12: Push to origin")
    assert call < push
    assert "return rc" in src[call:push]


def _stub_gates_10_11(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """No-op Gates 10-11 and record every `git push` the release flow would run."""
    ok = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")
    monkeypatch.setattr(publish, "run", lambda cmd, *_a, **_k: ok)
    monkeypatch.setattr(publish, "_head_commit_message", lambda _root: "feat: unrelated")
    monkeypatch.setattr(publish, "_git_porcelain_clean", lambda _root: False)
    monkeypatch.setattr(publish, "_local_tag_exists", lambda _root, _tag: False)
    monkeypatch.setattr(publish, "_remote_tag_exists", lambda _root, _tag: False)
    monkeypatch.setattr(publish, "_resolve_owner_repo", lambda _root: ("Alice", "repo"))
    monkeypatch.setattr(publish, "_ensure_gh_auth", lambda _o, _r: None)
    monkeypatch.setattr(publish, "_ensure_submodules_pushed", lambda _root: None)
    pushes: list[list[str]] = []

    def fake_git_with_retry(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if cmd[:2] == ["git", "push"]:
            pushes.append(cmd)
        return ok

    monkeypatch.setattr(publish, "git_with_retry", fake_git_with_retry)
    return pushes


@pytest.mark.parametrize("code", [1, 3, 5])
def test_a_blocking_gate_stops_the_release_before_any_push(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: int
) -> None:
    pushes = _stub_gates_10_11(monkeypatch)
    monkeypatch.setattr(publish, "stage_validate_committed_candidate", lambda _root: code)
    assert publish.stage_commit_tag_push(tmp_path, "v1.0.1") == code
    assert pushes == []


def test_a_clean_gate_lets_the_push_happen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive control for the test above: same flow, gate clean, the push is attempted."""
    pushes = _stub_gates_10_11(monkeypatch)
    monkeypatch.setattr(publish, "stage_validate_committed_candidate", lambda _root: 0)
    assert publish.stage_commit_tag_push(tmp_path, "v1.0.1") == 0
    assert len(pushes) == 1
