"""Issue #311 / TRDD-44AU5TPZ: the generated pre-push hook decides against the remote being pushed to.

The hook used to read the default branch from `refs/remotes/origin/HEAD`, so a push to a second
remote (or a repo with no `origin`) was classified against the wrong remote. Now git's own `$1`
(the remote name; `$2` is its URL) picks the remote, `$CPV_PUBLISH_REMOTE` counts only when it is
that same remote, and an undeterminable default fails closed.

Real git, real local bare remotes in tmp_path, the generator's own rendered hook, a stub
trufflehog and a stub publish.py that records the gate call. Nothing is ever pushed anywhere.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from test_issue_169_prepush_branch_aware import (  # type: ignore[import-not-found]  # noqa: E402
    SH,
    ZERO,
    _env,
    _git,
    _stdin,
    _stub_bin,
    _write_generated_hook,
)

# Distinct default branches, neither main nor master (those are always gated as releases, which
# would hide the bug): origin defaults to "develop", upstream to "trunk".
ORIGIN_DEFAULT = "develop"
UPSTREAM_DEFAULT = "trunk"


class _World:
    """A work repo with two local bare remotes whose default branches differ."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        _git(self.repo, "config", "user.email", "t@t.t")
        _git(self.repo, "config", "user.name", "t")
        _git(self.repo, "symbolic-ref", "HEAD", f"refs/heads/{ORIGIN_DEFAULT}")
        (self.repo / "f.txt").write_text("clean\n")
        _git(self.repo, "add", "f.txt")
        _git(self.repo, "commit", "-qm", "base")
        for branch in (UPSTREAM_DEFAULT, "feat"):
            _git(self.repo, "branch", branch)
        self.head = _git(self.repo, "rev-parse", "HEAD").stdout.strip()
        self.url: dict[str, str] = {}
        for name, default in (("origin", ORIGIN_DEFAULT), ("upstream", UPSTREAM_DEFAULT)):
            bare = tmp_path / f"{name}.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-q", "-b", default)
            _git(self.repo, "remote", "add", name, str(bare))
            _git(self.repo, "push", "-q", name, default)
            _git(self.repo, "fetch", "-q", name)
            _git(self.repo, "remote", "set-head", name, default)
            self.url[name] = str(bare)
        self.binp = _stub_bin(tmp_path, trufflehog_exit=0)
        _write_generated_hook(self.repo)

    def push(
        self,
        remote: str,
        branch: str,
        *,
        arg2: str | None = None,
        publish_remote: str | None = None,
        stdin: str | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Run the hook as git would for a push of `branch` (or the raw `stdin` lines) to `remote` (name or URL)."""
        env = _env(self.binp)
        env.pop("CPV_PUBLISH_REMOTE", None)
        if publish_remote is not None:
            env["CPV_PUBLISH_REMOTE"] = publish_remote
        return subprocess.run(
            [SH, str(self.repo / "hook.sh"), remote, arg2 if arg2 is not None else self.url.get(remote, remote)],
            cwd=str(self.repo),
            input=stdin if stdin is not None else _stdin(f"refs/heads/{branch}", self.head, ZERO),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )

    def gate_ran(self) -> bool:
        return (self.repo / "GATE_CALLED").exists()

    def recording_trufflehog(self, exit_code: int) -> None:
        """Replace the stub trufflehog with one that logs each call and exits with `exit_code`."""
        stub = self.binp / "trufflehog"
        stub.write_text(f"#!/bin/sh\necho scan >> '{self.tmp_path / 'th.log'}'\nexit {exit_code}\n")
        stub.chmod(0o755)

    def scan_calls(self) -> int:
        log = self.tmp_path / "th.log"
        return len(log.read_text().splitlines()) if log.exists() else 0


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path)


def test_control_origin_default_branch_is_gated(world: _World) -> None:
    """Control: a push to origin of origin's own default branch is still a release (gate runs, exit 7)."""
    r = world.push("origin", ORIGIN_DEFAULT)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_control_origin_feature_branch_is_scanned_not_gated(world: _World) -> None:
    """Control: pushing upstream's default name to origin is a feature push there (scan passes, no gate)."""
    r = world.push("origin", UPSTREAM_DEFAULT)
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()


def test_upstream_default_branch_is_gated_against_upstream(world: _World) -> None:
    """The bug: upstream's default branch must be a release even though origin's default differs."""
    r = world.push("upstream", UPSTREAM_DEFAULT)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran(), "release gate must run for the pushed remote's default branch"


def test_origin_default_name_is_a_feature_push_on_upstream(world: _World) -> None:
    """Mirror image: origin's default name pushed to upstream is NOT a release there (no gate)."""
    r = world.push("upstream", ORIGIN_DEFAULT)
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()


def test_missing_origin_does_not_matter_when_pushing_upstream(world: _World) -> None:
    """With no origin remote at all, upstream's default branch is still recognised and gated."""
    _git(world.repo, "remote", "remove", "origin")
    r = world.push("upstream", UPSTREAM_DEFAULT)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def _drop_remote_head(world: _World) -> None:
    """Delete refs/remotes/upstream/HEAD (the scaffold state before any fetch sets it)."""
    _git(world.repo, "symbolic-ref", "--delete", "refs/remotes/upstream/HEAD")


def test_missing_local_head_is_asked_from_the_remote(world: _World) -> None:
    """No local upstream/HEAD but the remote answers: its default is still recognised (no origin fallback)."""
    _drop_remote_head(world)
    r = world.push("upstream", UPSTREAM_DEFAULT)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_missing_local_head_feature_branch_is_still_shared(world: _World) -> None:
    """Fleet-regression guard: with the remote reachable, a feature push is scanned and allowed, not gated."""
    _drop_remote_head(world)
    r = world.push("upstream", "feat")
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()


def test_unknown_default_is_gated_as_a_release(world: _World) -> None:
    """No local HEAD and an unreachable remote: a feature push is gated as a release, with a NOTE on how to fix it."""
    _drop_remote_head(world)
    missing = str(world.tmp_path / "missing.git")
    _git(world.repo, "remote", "set-url", "upstream", missing)
    # premise: the local HEAD is really absent (git 2.48+ recreates it on the next fetch), so $2 == get-url cannot
    # make a trusted local HEAD answer: the unknown-default path is the one taken
    probe = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "refs/remotes/upstream/HEAD"],
        cwd=str(world.repo),
        capture_output=True,
        timeout=60,
    )
    assert probe.returncode != 0, "premise: no refs/remotes/upstream/HEAD"
    # TRDD-Y0Z9RUCU: git passes the configured url (now missing) as $2; the helper default is the url from before set-url
    r = world.push("upstream", "feat", arg2=missing)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()
    assert "git remote set-head upstream" in r.stderr


def test_mixed_push_with_unknown_default_runs_the_gate(world: _World) -> None:
    """master + a feature ref in one push, default unknown: the release gate runs."""
    _drop_remote_head(world)
    _git(world.repo, "remote", "set-url", "upstream", str(world.tmp_path / "missing.git"))
    _git(world.repo, "branch", "master")
    stdin = _stdin("refs/heads/master", world.head, ZERO) + _stdin("refs/heads/feat", world.head, ZERO)
    r = world.push("upstream", "feat", stdin=stdin)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_first_publish_to_empty_remote_is_gated_not_blocked(world: _World) -> None:
    """A fresh empty bare remote (default trunk, no HEAD ref anywhere): publishing trunk reaches the gate."""
    bare = world.tmp_path / "fresh.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "-q", "-b", UPSTREAM_DEFAULT)
    _git(world.repo, "remote", "add", "fresh", str(bare))
    r = world.push("fresh", UPSTREAM_DEFAULT)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_main_master_and_tags_are_gated_with_no_remote_head(world: _World) -> None:
    """The release path does not depend on the remote default: master and a tag ref still go to the gate."""
    _drop_remote_head(world)
    _git(world.repo, "branch", "master")
    r = world.push("upstream", "master")
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()
    (world.repo / "GATE_CALLED").unlink()
    tag = f"refs/tags/v1 {world.head} refs/tags/v1 {ZERO}\n"
    r = world.push("upstream", "feat", stdin=tag)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_publish_remote_env_for_another_remote_is_ignored(world: _World) -> None:
    """CPV_PUBLISH_REMOTE naming a DIFFERENT remote must not change which remote the decision uses."""
    r = world.push("upstream", UPSTREAM_DEFAULT, publish_remote="origin")
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_url_push_resolves_through_matching_publish_remote(world: _World) -> None:
    """`git push <url>`: $1 is the URL; CPV_PUBLISH_REMOTE counts because it names that very remote."""
    r = world.push(world.url["upstream"], UPSTREAM_DEFAULT, publish_remote="upstream")
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_url_push_ignores_publish_remote_with_a_different_url(world: _World) -> None:
    """URL guard: $1 = upstream's URL, CPV_PUBLISH_REMOTE=origin. origin's default must NOT be used.

    The remote is asked instead (upstream's default is trunk), so origin's default name is a feature push.
    """
    r = world.push(world.url["upstream"], ORIGIN_DEFAULT, publish_remote="origin")
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()


def test_url_push_without_matching_remote_asks_the_url(world: _World) -> None:
    """`git push <url>` with no remote of that URL and no env: the default comes from the URL itself."""
    r = world.push(world.url["upstream"], "feat")
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    r = world.push(world.url["upstream"], UPSTREAM_DEFAULT)
    assert r.returncode == 7, r.stderr
    assert world.gate_ran()


def test_unknown_default_still_runs_the_secret_scan(world: _World) -> None:
    """Unknown default: the ref is gated as a release AND secret-scanned; a finding blocks before the gate."""
    _drop_remote_head(world)
    _git(world.repo, "remote", "set-url", "upstream", str(world.tmp_path / "missing.git"))
    world.recording_trufflehog(183)  # trufflehog's "results found"
    r = world.push("upstream", "feat")
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran(), "a secret finding must stop the push before the release gate"
    assert world.scan_calls() == 1


def test_ref_lines_on_stdin_survive_the_ls_remote_fallback(world: _World) -> None:
    """The remote lookup runs before the ref loop and must not eat the hook's stdin: the feature ref is still scanned."""
    _drop_remote_head(world)
    world.recording_trufflehog(0)
    r = world.push("upstream", "feat")
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    assert world.scan_calls() == 1, "the pushed ref line was lost: no secret scan ran"
