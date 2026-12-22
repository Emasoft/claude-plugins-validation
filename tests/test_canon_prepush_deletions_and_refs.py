"""The generated (canon) pre-push hook: mixed-push scans, ref deletions, untrusted ref input.

* TRDD-M9FGGOHU: a push carrying a release ref plus a feature ref must not drop a failed feature
  scan (the release gate does not secret-scan).
* TRDD-5R51F14P: a deletion of a tag, main, master or the remote default branch (any branch when
  the default is unknown) takes the release path; a feature-branch deletion stays allowed.
* Option injection: a remote default-branch name starting with "-" is not trusted (the default is
  then unknown), and every object id on a ref line must be 40/64 lowercase hex, else the line is
  release-gated and scanned, never skipped.
* The scan covers the pushed commit: trufflehog gets a local branch whose tip IS the pushed sha
  (`git push origin dirty:feat` used to scan the clean local feat), else the push is blocked; a
  ref shape that is neither a tag nor a branch is scanned, then release-gated; the scanner runs
  with stdin from /dev/null so it cannot eat the ref lines still to come.

Real git, a real local bare remote in tmp_path, the generator's own rendered hook, a recording
trufflehog stub and a stub scripts/publish.py whose gate call leaves GATE_CALLED and exits 7.
CANON_PREPUSH_TEST_SHELL picks the shell that runs the hook (default /bin/sh).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, gen_pre_push_hook  # noqa: E402

# The shell that runs the rendered hook. Only these fixed paths are accepted, so the
# environment can choose among them but can never name another executable for argv[0]
# (UBS flagged a direct environment read here as executable selection by user input).
_ALLOWED_SHELLS = ("/bin/sh", "/bin/bash", "/bin/dash")


def _select_shell(requested: str) -> str:
    """Return the allowed shell equal to ``requested``; raise for anything else.

    The value returned is always one of the ``_ALLOWED_SHELLS`` constants, never the
    caller's string, so an environment value can only pick among the fixed paths.
    """
    for shell in _ALLOWED_SHELLS:
        if shell == requested:
            return shell
    raise RuntimeError(f"CANON_PREPUSH_TEST_SHELL must be one of {_ALLOWED_SHELLS}, got {requested!r}")


SH = _select_shell(os.environ.get("CANON_PREPUSH_TEST_SHELL", "/bin/sh"))
ZERO = "0" * 40
DEFAULT = "trunk"  # neither main nor master, so the default-branch rule is tested on its own
GATE_EXIT = 7
FINDING_EXIT = 183  # trufflehog's "results found"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, timeout=60
    ).stdout.strip()


def _line(local_ref: str, local_sha: str, remote_ref: str, remote_sha: str) -> str:
    return f"{local_ref} {local_sha} {remote_ref} {remote_sha}\n"


class _World:
    """A work repo with one bare remote `origin` whose default branch is `trunk`."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.repo = tmp_path / "repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-q")
        # WHY: the developer machine's GLOBAL core.hooksPath (e.g. a pre-commit secret shield)
        # must not run in throwaway fixture repos; the repo-local default .git/hooks keeps hook tests working.
        _git(self.repo, "config", "core.hooksPath", str(self.repo / ".git" / "hooks"))
        _git(self.repo, "config", "user.email", "t@t.t")
        _git(self.repo, "config", "user.name", "t")
        _git(self.repo, "symbolic-ref", "HEAD", f"refs/heads/{DEFAULT}")
        (self.repo / "f.txt").write_text("clean\n")
        _git(self.repo, "add", "f.txt")
        _git(self.repo, "commit", "-qm", "base")
        for branch in ("feat", "master", "main"):
            _git(self.repo, "branch", branch)
        self.head = _git(self.repo, "rev-parse", "HEAD")
        self.bare = tmp_path / "origin.git"
        self.bare.mkdir()
        _git(self.bare, "init", "--bare", "-q", "-b", DEFAULT)
        _git(self.repo, "remote", "add", "origin", str(self.bare))
        _git(self.repo, "push", "-q", "origin", DEFAULT)
        _git(self.repo, "fetch", "-q", "origin")
        _git(self.repo, "remote", "set-head", "origin", DEFAULT)
        self.binp = tmp_path / "bin"
        self.binp.mkdir()
        (self.binp / "python3").symlink_to(sys.executable)
        git_real = shutil.which("git")
        assert git_real, "git must be installed"
        (self.binp / "git").symlink_to(git_real)
        self.trufflehog(0)
        hook = self.repo / "hook.sh"
        hook.write_text(
            gen_pre_push_hook(
                PluginParams(
                    name="demo-plugin",
                    description="demo",
                    author="Emasoft",
                    author_email="demo@example.com",
                    github_owner="Emasoft",
                )
            )
        )
        hook.chmod(0o755)
        (self.repo / "scripts").mkdir()
        (self.repo / "scripts" / "publish.py").write_text(
            # TRDD-XK00V1IY: `--validate-commit <sha>` (the feature-push validation) records the sha
            # in VALIDATE_CALLED and passes; any other call is the release gate.
            "import pathlib, sys\n"
            "if sys.argv[1:2] == ['--validate-commit']:\n"
            "    with open('VALIDATE_CALLED', 'a') as fh:\n"
            "        fh.write(sys.argv[2] + '\\n')\n"
            "    sys.exit(0)\n"
            f"pathlib.Path('GATE_CALLED').write_text('x')\nsys.exit({GATE_EXIT})\n"
        )

    def trufflehog(self, exit_code: int, *, drain_stdin: bool = False) -> None:
        """A trufflehog stub: logs the --branch value of each call (one line per call).

        It also logs each call's --since-commit value ("" when absent) to th_since.log.
        It exits FINDING_EXIT when that branch is listed by secret_on(), else `exit_code`.
        With `drain_stdin` it first reads all of its stdin, as a scanner that reads stdin would.
        """
        log = self.tmp_path / "th.log"
        since_log = self.tmp_path / "th_since.log"
        secret = self.tmp_path / "secret_branches"
        stub = self.binp / "trufflehog"
        stub.write_text(
            "#!/bin/sh\n" + ("cat >/dev/null\n" if drain_stdin else "") + 'b=""\ns=""\nprev=""\n'
            'for a in "$@"; do\n'
            '  [ "$prev" = "--branch" ] && b="$a"\n'
            '  [ "$prev" = "--since-commit" ] && s="$a"\n'
            '  prev="$a"\n'
            "done\n"
            f"echo \"$b\" >> '{log}'\n"
            f"echo \"$s\" >> '{since_log}'\n"
            f"if [ -f '{secret}' ] && grep -qxF -e \"$b\" '{secret}'; then exit {FINDING_EXIT}; fi\n"
            f"exit {exit_code}\n"
        )
        stub.chmod(0o755)

    def secret_on(self, branch: str) -> None:
        """Make the stub report a finding whenever it is asked to scan `branch`."""
        with (self.tmp_path / "secret_branches").open("a") as fh:
            fh.write(branch + "\n")

    def scanned_branches(self) -> list[str]:
        log = self.tmp_path / "th.log"
        return log.read_text().splitlines() if log.exists() else []

    def since_commits(self) -> list[str]:
        log = self.tmp_path / "th_since.log"
        return log.read_text().splitlines() if log.exists() else []

    def scan_calls(self) -> int:
        return len(self.scanned_branches())

    def gate_ran(self) -> bool:
        return (self.repo / "GATE_CALLED").exists()

    def feature(self, branch: str = "feat") -> str:
        return _line(f"refs/heads/{branch}", self.head, f"refs/heads/{branch}", ZERO)

    def delete(self, remote_ref: str, zero: str = ZERO) -> str:
        return _line("(delete)", zero, remote_ref, self.head)

    def unknown_default(self) -> None:
        """No local origin/HEAD and an unreachable remote: the default branch is unknown."""
        _git(self.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
        _git(self.repo, "remote", "set-url", "origin", str(self.tmp_path / "missing.git"))

    def push(
        self,
        stdin: str,
        url: str | None = None,
        remote: str = "origin",
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        env = dict(os.environ)
        env["PATH"] = f"{self.binp}:/usr/bin:/bin"
        env.pop("CPV_PUBLISH_REMOTE", None)
        env.pop("GIT_SSH_COMMAND", None)
        env.update(extra_env or {})
        # git hands the hook the PUSH url as $2 (the pushurl when one is set); `url` stands in for it.
        url = url if url is not None else _git(self.repo, "config", "--get", "remote.origin.url")
        # argv[0] is SH, always one of the three fixed paths in _ALLOWED_SHELLS: an
        # environment value only picks among them and anything else stops collection.
        # ubs:ignore -- reviewed: no outside value can choose the executable
        return subprocess.run(
            [SH, str(self.repo / "hook.sh"), remote, url],
            cwd=str(self.repo),
            input=stdin,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def world(tmp_path: Path) -> _World:
    return _World(tmp_path)


# --- Mixed release + feature push: a failed feature scan is never dropped -----------------------


def test_mixed_push_failed_feature_scan_blocks_before_gate(world: _World) -> None:
    """master + feat in one push, the feat scan finds a secret: exit 1, the release gate never runs."""
    world.trufflehog(FINDING_EXIT)
    r = world.push(world.feature("master") + world.feature("feat"))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran(), "the release gate must not run over a failed feature scan"
    assert world.scan_calls() == 1


def test_mixed_push_failed_scan_blocks_with_release_ref_last(world: _World) -> None:
    """Same with the feature line first: the release line after it still does not rescue the push."""
    world.trufflehog(FINDING_EXIT)
    r = world.push(world.feature("feat") + world.feature("master"))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()


def test_control_mixed_push_clean_scan_reaches_gate(world: _World) -> None:
    """Control: master + feat with a clean scan: the feature ref is scanned, then the release gate runs."""
    r = world.push(world.feature("master") + world.feature("feat"))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scan_calls() == 1


def test_control_feature_only_failed_scan_blocks(world: _World) -> None:
    """Control: a feature-only push with a finding is blocked (unchanged behaviour)."""
    world.trufflehog(FINDING_EXIT)
    r = world.push(world.feature("feat"))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()


# --- Ref deletions -------------------------------------------------------------------------------


@pytest.mark.parametrize("ref", ["refs/tags/v1", "refs/heads/main", "refs/heads/master", f"refs/heads/{DEFAULT}"])
def test_release_ref_deletion_next_to_feature_push_takes_release_gate(world: _World, ref: str) -> None:
    """`git push origin feat :<release ref>` must not pass as a feature-only push."""
    r = world.push(world.feature("feat") + world.delete(ref))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran(), f"deleting {ref} is a release operation"


def test_guard_sha256_zero_release_deletion_takes_release_gate(world: _World) -> None:
    """Guard: the 64-zero id (SHA-256 repos) deleting a release ref reaches the release gate."""
    r = world.push(world.feature("feat") + _line("(delete)", "0" * 64, "refs/heads/master", "a" * 64))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()


def test_sha256_zero_feature_deletion_is_not_scanned(world: _World) -> None:
    """A 64-zero feature deletion next to a feature push is a deletion: not scanned, push allowed."""
    r = world.push(world.feature("feat") + _line("(delete)", "0" * 64, "refs/heads/old", "a" * 64))
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    assert world.scan_calls() == 1


def test_guard_feature_deletion_next_to_feature_push_is_allowed(world: _World) -> None:
    """Guard: deleting a non-default branch alongside a feature push stays a feature push."""
    r = world.push(world.feature("feat") + world.delete("refs/heads/old"))
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()


def test_control_feature_deletion_only_takes_gate_as_empty_push(world: _World) -> None:
    """Control: a deletion-only push of a feature branch has no parsed ref: release gate, as before."""
    r = world.push(world.delete("refs/heads/old"))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scan_calls() == 0


def test_guard_branch_deletion_with_unknown_default_is_gated_not_scanned(world: _World) -> None:
    """Guard: default unknown, a branch deletion is release-gated and never scanned (no commit to scan)."""
    world.unknown_default()
    world.trufflehog(FINDING_EXIT)
    r = world.push(world.delete("refs/heads/old"))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scan_calls() == 0


# --- Untrusted object ids on the ref lines -------------------------------------------------------


@pytest.mark.parametrize(
    "local_sha, remote_sha",
    [
        ("deadbeef", ZERO),  # short id
        ("HEAD_SHA", "A" * 40),  # uppercase remote id (HEAD_SHA is replaced by the real head)
        ("HEAD_SHA", "-" + "a" * 39),  # option-looking remote id
    ],
)
def test_malformed_object_id_is_gated_and_scanned_never_allowed(world: _World, local_sha: str, remote_sha: str) -> None:
    """A feature line with a malformed id is unclassifiable: release-gated and scanned, which blocks."""
    local = world.head if local_sha == "HEAD_SHA" else local_sha
    r = world.push(_line("refs/heads/feat", local, "refs/heads/feat", remote_sha))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()


def test_missing_remote_sha_field_is_not_skipped(world: _World) -> None:
    """A three-field line (no remote id) is not a clean feature push."""
    r = world.push(f"refs/heads/feat {world.head} refs/heads/feat\n")
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()


def test_malformed_deletion_line_is_not_skipped(world: _World) -> None:
    """A zero local id with a malformed remote id is not trusted as a deletion: it blocks."""
    r = world.push(world.feature("feat") + _line("(delete)", ZERO, "refs/heads/master", "xyz"))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()


def test_control_sha256_length_ids_are_accepted(world: _World) -> None:
    """Control: a 64-hex remote id is a valid id; the feature line is scanned and allowed."""
    r = world.push(_line("refs/heads/feat", world.head, "refs/heads/feat", "b" * 64))
    assert r.returncode == 0, r.stderr
    assert world.scan_calls() == 1


# --- Untrusted default-branch names --------------------------------------------------------------


def test_local_default_name_starting_with_dash_is_unknown(world: _World) -> None:
    """refs/remotes/origin/HEAD -> origin/-x: the name is not trusted, so feat is gated as a release."""
    _git(world.repo, "update-ref", "refs/remotes/origin/-x", world.head)
    _git(world.repo, "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/-x")
    r = world.push(world.feature("feat"))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert "git remote set-head origin" in r.stderr


def test_remote_default_name_starting_with_dash_is_unknown(world: _World) -> None:
    """No local HEAD; the remote answers HEAD -> refs/heads/-x: not trusted, feat is gated as a release."""
    _git(world.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    _git(world.bare, "update-ref", "refs/heads/-x", world.head)
    (world.bare / "HEAD").write_text("ref: refs/heads/-x" + chr(10))
    r = world.push(world.feature("feat"))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()


def test_control_valid_remote_default_name_still_shares_feature(world: _World) -> None:
    """Control: no local HEAD, the remote answers trunk: feat is a feature push (scanned, allowed)."""
    _git(world.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    r = world.push(world.feature("feat"))
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    assert world.scan_calls() == 1


# --- The scan covers the pushed commit, not a same-named local branch ---------------------------


def _commit_on(world: _World, branch: str, filename: str) -> str:
    """Add one commit on a new local `branch` (from the base) and return its sha; HEAD is restored."""
    _git(world.repo, "checkout", "-q", "-b", branch)
    (world.repo / filename).write_text("extra\n")
    _git(world.repo, "add", filename)
    _git(world.repo, "commit", "-qm", f"commit on {branch}")
    sha = _git(world.repo, "rev-parse", "HEAD")
    _git(world.repo, "checkout", "-q", DEFAULT)
    return sha


def test_renamed_push_scans_the_pushed_branch_not_the_same_named_one(world: _World) -> None:
    """`git push origin dirty:feat`: the secret is only on dirty, local feat is clean -> blocked."""
    dirty = _commit_on(world, "dirty", "leak.txt")
    world.secret_on("dirty")
    r = world.push(_line("refs/heads/dirty", dirty, "refs/heads/feat", ZERO))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()
    assert world.scanned_branches() == ["dirty"], "the scan must cover the pushed commit (dirty), not local feat"


def test_head_push_to_new_name_is_scanned_by_a_branch_at_that_commit(world: _World) -> None:
    """`git push origin HEAD:refs/heads/new` with HEAD on a branch tip: scanned via that branch, allowed."""
    r = world.push(_line("HEAD", world.head, "refs/heads/new", ZERO))
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    scanned = world.scanned_branches()
    assert len(scanned) == 1
    assert _git(world.repo, "rev-parse", f"refs/heads/{scanned[0]}") == world.head


def test_detached_push_with_no_branch_at_the_commit_is_blocked(world: _World) -> None:
    """A detached commit no local branch points at, pushed to feat: nothing can scan it -> blocked."""
    tree = _git(world.repo, "rev-parse", "HEAD^{tree}")
    detached = _git(world.repo, "commit-tree", tree, "-p", world.head, "-m", "detached")
    r = world.push(_line("HEAD", detached, "refs/heads/feat", world.head))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()
    assert world.scan_calls() == 0
    assert "no local branch points at the pushed" in r.stderr


def test_control_same_named_branch_at_the_commit_is_scanned_by_name(world: _World) -> None:
    """Control: an ordinary `git push origin feat` scans local feat itself."""
    r = world.push(world.feature("feat"))
    assert r.returncode == 0, r.stderr
    assert world.scanned_branches() == ["feat"]


# --- Other ref shapes (refs/notes/*, refs/for/*) are scanned, then release-gated ----------------


def test_notes_ref_is_scanned_then_release_gated(world: _World) -> None:
    """refs/notes/commits pointing at a branch tip: scanned (clean), then the release gate runs."""
    r = world.push(_line("refs/notes/commits", world.head, "refs/notes/commits", ZERO))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scan_calls() == 1


def test_other_ref_shape_with_a_finding_blocks_before_gate(world: _World) -> None:
    """refs/for/master whose commit carries a secret: blocked, the release gate never runs."""
    dirty = _commit_on(world, "dirty", "leak.txt")
    world.secret_on("dirty")
    r = world.push(_line("refs/heads/dirty", dirty, "refs/for/master", ZERO))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()


@pytest.mark.parametrize("kind", ["blob", "missing"])
def test_other_ref_shape_with_non_commit_or_unknown_id_blocks(world: _World, kind: str) -> None:
    """refs/for/master pointing at a blob, or at an id that does not exist: unscannable -> blocked."""
    if kind == "blob":
        oid = _git(world.repo, "hash-object", "-w", "f.txt")
    else:
        oid = "c" * 40
    r = world.push(_line("refs/heads/feat", oid, "refs/for/master", ZERO))
    assert r.returncode == 1, r.stderr
    assert not world.gate_ran()
    assert world.scan_calls() == 0


# --- The scanner never eats the ref lines still to come ------------------------------------------


def test_scanner_reading_stdin_does_not_swallow_later_ref_lines(world: _World) -> None:
    """Two feature lines and a scanner that drains its stdin: both lines are still scanned."""
    _git(world.repo, "branch", "feat2")
    world.trufflehog(0, drain_stdin=True)
    r = world.push(world.feature("feat") + world.feature("feat2"))
    assert r.returncode == 0, r.stderr
    assert world.scanned_branches() == ["feat", "feat2"], "the first scan swallowed the second ref line"


# --- The check-ref-format half of the default-branch name check ---------------------------------


def _advertise_remote_head(world: _World, name: str) -> None:
    """No local origin/HEAD, and `git ls-remote` answers HEAD -> refs/heads/<name> verbatim.

    Real git drops an invalid advertised name itself, so a git wrapper stands in for a remote
    (or a git) that passes it through; every other git command runs the real git. The wrapper looks for
    `ls-remote` in ANY argument position: the hook runs `git -c <bound> ls-remote ...`, so it is not $1.
    """
    _git(world.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    git_real = shutil.which("git")
    assert git_real
    wrapper = world.binp / "git"
    wrapper.unlink()
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        '  if [ "$a" = ls-remote ]; then\n'
        f"    echo 'ref: refs/heads/{name}{chr(9)}HEAD'\n"
        f"    echo '{world.head}{chr(9)}HEAD'\n"
        "    exit 0\n"
        "  fi\n"
        "done\n"
        f"exec '{git_real}' \"$@\"\n"
    )
    wrapper.chmod(0o755)


@pytest.mark.parametrize("name", ["a..b", "x@{y"])
def test_advertised_default_rejected_by_check_ref_format_is_unknown(world: _World, name: str) -> None:
    """An advertised HEAD name git's check-ref-format rejects: default unknown, feat gated as a release."""
    _advertise_remote_head(world, name)
    r = world.push(world.feature("feat"))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert "git remote set-head origin" in r.stderr


def test_control_advertised_valid_default_through_wrapper_shares_feature(world: _World) -> None:
    """Control for the wrapper: an advertised valid name (trunk) makes feat a feature push."""
    _advertise_remote_head(world, DEFAULT)
    r = world.push(world.feature("feat"))
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()


# --- The scan base must be a commit this clone has ------------------------------------------------


def test_unknown_remote_tip_scans_the_whole_branch_with_a_note(world: _World) -> None:
    """A remote sha this clone never fetched: no --since-commit (whole branch scanned), a NOTE, allowed."""
    missing = "d" * 40
    r = world.push(_line("refs/heads/feat", world.head, "refs/heads/feat", missing))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""], "an unknown base must not reach trufflehog"
    assert f"remote tip {missing[:12]} is not in this clone: scanning the whole branch" in r.stderr


def test_control_known_remote_tip_is_the_scan_base(world: _World) -> None:
    """Control: a remote tip this clone has is passed as --since-commit."""
    newer = _commit_on(world, "feat2", "more.txt")
    r = world.push(_line("refs/heads/feat2", newer, "refs/heads/feat2", world.head))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [world.head]
    assert "is not in this clone" not in r.stderr


def _unpushed_default_commit(world: _World) -> str:
    """Commit S on the LOCAL default branch (trunk, checked out) that was never pushed; return its sha."""
    (world.repo / "unpushed.txt").write_text("s\n")
    _git(world.repo, "add", "unpushed.txt")
    _git(world.repo, "commit", "-qm", "unpushed default-branch commit")
    return _git(world.repo, "rev-parse", "HEAD")


def test_new_branch_base_never_uses_the_local_default_branch(world: _World) -> None:
    """Fail-open guard: the remote-tracking default ref is gone, local trunk holds an unpushed S.

    A new branch built on S used to take the local trunk tip (S) as --since-commit, so S sat
    below the scan start and went to the remote unscanned. No tracking ref: whole-branch scan.
    """
    s = _unpushed_default_commit(world)
    _git(world.repo, "update-ref", "-d", f"refs/remotes/origin/{DEFAULT}")
    _git(world.repo, "branch", "newb", s)
    r = world.push(_line("refs/heads/newb", s, "refs/heads/newb", ZERO))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""], "the local default branch must never be the scan base"
    assert world.scanned_branches() == ["newb"]


def test_control_new_branch_base_is_the_remote_tracking_tip(world: _World) -> None:
    """Control: tracking ref at T, local trunk ahead at S, new branch at S: the base is T, not S."""
    t = world.head
    s = _unpushed_default_commit(world)
    _git(world.repo, "branch", "newb", s)
    r = world.push(_line("refs/heads/newb", s, "refs/heads/newb", ZERO))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [t]


# --- The tracking tip is a scan base only while the remote confirms it (TRDD-S17CN875) -----------


def _rewrite_remote_trunk(world: _World, bare: Path) -> str:
    """Force-move `bare`'s trunk to a parentless commit (the purge shape); the clone keeps its tracking ref.

    The new commit does not contain the old tip T. The push updates refs/remotes/origin/trunk,
    so that ref is put back to T: a clone that has not fetched since the rewrite.
    """
    t = world.head
    rewritten = _git(world.repo, "commit-tree", "HEAD^{tree}", "-m", "history rewritten after a purge")
    _git(world.repo, "push", "-q", "-f", str(bare), f"{rewritten}:refs/heads/{DEFAULT}")
    _git(world.repo, "update-ref", f"refs/remotes/origin/{DEFAULT}", t)
    return rewritten


def _new_branch_on_tip(world: _World) -> str:
    """A NEW local branch `newb` one commit above T; return its tip."""
    return _commit_on(world, "newb", "newb.txt")


def test_remote_history_rewrite_drops_the_stale_tracking_base(world: _World) -> None:
    """The remote trunk was force-moved off T and the clone kept T: whole-branch scan plus a NOTE."""
    _rewrite_remote_trunk(world, world.bare)
    tip = _new_branch_on_tip(world)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""], "a tracking tip the remote no longer confirms must not be the base"
    assert world.scanned_branches() == ["newb"]
    assert f"refs/remotes/origin/{DEFAULT}" in r.stderr
    assert "scanning the whole branch" in r.stderr
    assert "git fetch origin" in r.stderr
    assert str(world.bare) not in r.stderr + r.stdout, "the push url can carry credentials: never printed"


def test_control_tracking_tip_equal_to_remote_tip_stays_the_base(world: _World) -> None:
    """Control: the remote answers exactly T: --since-commit T and no NOTE."""
    tip = _new_branch_on_tip(world)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [world.head]
    assert "scanning the whole branch" not in r.stderr


def test_control_remote_advanced_past_tracking_tip_stays_the_base(world: _World) -> None:
    """Control: the remote tip R descends from T and R is in this clone: --since-commit stays T."""
    t = world.head
    _git(world.repo, "checkout", "-q", "-b", "adv")
    (world.repo / "adv.txt").write_text("adv\n")
    _git(world.repo, "add", "adv.txt")
    _git(world.repo, "commit", "-qm", "remote advances")
    _git(world.repo, "push", "-q", "origin", f"adv:refs/heads/{DEFAULT}")
    _git(world.repo, "checkout", "-q", DEFAULT)
    _git(world.repo, "update-ref", f"refs/remotes/origin/{DEFAULT}", t)
    tip = _new_branch_on_tip(world)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [t]
    assert "scanning the whole branch" not in r.stderr


def test_unreachable_push_url_drops_the_tracking_base_with_a_note(world: _World) -> None:
    """The remote cannot be asked: the tracking tip is unconfirmed, so the whole branch is scanned."""
    tip = _new_branch_on_tip(world)
    missing = str(world.tmp_path / "missing.git")
    _git(world.repo, "remote", "set-url", "origin", missing)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""]
    assert world.scanned_branches() == ["newb"]
    assert f"refs/remotes/origin/{DEFAULT}" in r.stderr
    assert "scanning the whole branch" in r.stderr
    assert missing not in r.stderr + r.stdout, "the push url can carry credentials: never printed"


def test_confirmation_is_asked_from_the_push_url_not_the_fetch_url(world: _World) -> None:
    """pushurl names a second bare repo whose trunk differs: the fetch url would confirm T, the push url must not."""
    other = world.tmp_path / "other.git"
    other.mkdir()
    _git(other, "init", "--bare", "-q", "-b", DEFAULT)
    _rewrite_remote_trunk(world, other)
    _git(world.repo, "config", "remote.origin.pushurl", str(other))
    tip = _new_branch_on_tip(world)
    # git passes the pushurl to the hook as $2.
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO), url=str(other))
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""], "the base must be confirmed by the push url, not the fetch url"
    assert "scanning the whole branch" in r.stderr
    assert str(other) not in r.stderr + r.stdout, "the push url can carry credentials: never printed"


def test_two_new_branches_in_one_push_are_both_scanned_and_the_remote_is_asked_once(world: _World) -> None:
    """The guard runs inside the hook's `while read` loop: it must not eat the second ref line, and
    it asks the remote once per push, not once per ref."""
    first = _commit_on(world, "newb", "newb.txt")
    second = _commit_on(world, "newb2", "newb2.txt")
    ls_log = world.tmp_path / "ls_remote.log"
    git_real = shutil.which("git")
    assert git_real
    wrapper = world.binp / "git"
    wrapper.unlink()
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        # The wrapper drains its own stdin, as a git that read the hook's ref lines would.
        f"  [ \"$a\" = ls-remote ] && {{ echo x >> '{ls_log}'; cat >/dev/null; }}\n"
        "done\n"
        f"exec '{git_real}' \"$@\"\n"
    )
    wrapper.chmod(0o755)
    stdin = _line("refs/heads/newb", first, "refs/heads/newb", ZERO) + _line(
        "refs/heads/newb2", second, "refs/heads/newb2", ZERO
    )
    r = world.push(stdin)
    assert r.returncode == 0, r.stderr
    assert world.scanned_branches() == ["newb", "newb2"], "the guard swallowed the second ref line"
    assert world.since_commits() == [world.head, world.head]
    assert ls_log.read_text().splitlines() == ["x"], "the remote must be asked once per push"


# --- TRDD-XFDWU3M6: the push url ($2, and $1 on a push by URL) can carry credentials and is never printed --------
# The fake token is the url USER NAME only. 127.0.0.1:9 refuses at once, so ls-remote on it fails fast.
# LEAK_MARKER: the string whose absence from the hook output proves no url leaked (not a credential).
LEAK_MARKER = "fake-token-for-tests"
LEAK_MARKER_URL = f"https://{LEAK_MARKER}@127.0.0.1:9/owner/repo.git"
URL_HIDDEN = "<url hidden>"


def _assert_no_url_leak(r: subprocess.CompletedProcess[str]) -> None:
    out = r.stdout + r.stderr
    assert LEAK_MARKER not in out, out
    assert "127.0.0.1" not in out, out
    assert "owner/repo.git" not in out, out


def test_token_url_as_dollar_two_is_never_printed_and_the_note_names_no_url(world: _World) -> None:
    """Red on the unchanged hook only for the note text; the url was already kept out of the NOTE."""
    tip = _new_branch_on_tip(world)
    # TRDD-Y0Z9RUCU: fetch url = push url, so the local HEAD stays trusted and the default branch is known
    _git(world.repo, "remote", "set-url", "origin", LEAK_MARKER_URL)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO), url=LEAK_MARKER_URL)
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""]
    assert f"refs/remotes/origin/{DEFAULT}" in r.stderr  # presence: the NOTE was printed, so the absence is not vacuous
    assert "unreachable, or no push url given" in r.stderr
    _assert_no_url_leak(r)


def test_push_by_url_dollar_one_is_never_printed(world: _World) -> None:
    """$1 and $2 are the credentialed url (a push by URL). Red on the unchanged hook (by assertion): the unknown
    default branch NOTE and the set-head hint printed $1."""
    tip = _new_branch_on_tip(world)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO), url=LEAK_MARKER_URL, remote=LEAK_MARKER_URL)
    assert r.returncode == GATE_EXIT, r.stderr  # unknown default: gated as a release, the stub gate exits 7
    assert f"the default branch of remote '{URL_HIDDEN}' is unknown" in r.stderr
    # TRDD-Y0Z9RUCU: a url is never a trusted local HEAD, so the advice is the push-url one, not set-head
    assert "Push through scripts/publish.py, or retry when the push url answers." in r.stderr
    assert "set-head" not in r.stderr
    _assert_no_url_leak(r)


@pytest.mark.parametrize("name", ["we@ird", "we:ird"], ids=["at-sign", "colon"])
def test_configured_remote_name_with_a_colon_or_an_at_sign_is_hidden(world: _World, name: str) -> None:
    """A configured remote named like a url or an scp address is never printed. Red on the unchanged hook."""
    gone = str(world.tmp_path / "missing.git")
    _git(world.repo, "config", f"remote.{name}.url", gone)
    assert _git(world.repo, "config", "--get", f"remote.{name}.url") == gone
    ssh = world.binp / "ssh"  # `we:ird` reads as an ssh address: a failing stub keeps the test off the network
    ssh.write_text("#!/bin/sh\nexit 255\n")
    ssh.chmod(0o755)
    r = world.push(world.feature(), url=gone, remote=name)
    assert f"the default branch of remote '{URL_HIDDEN}' is unknown" in r.stderr, r.stderr
    assert name not in r.stderr + r.stdout


def test_control_configured_remote_name_is_printed_as_is(world: _World) -> None:
    """Control (passes before and after): a plain configured name stays readable."""
    world.unknown_default()
    r = world.push(world.feature())
    assert "the default branch of remote 'origin' is unknown" in r.stderr, r.stderr
    assert "'git remote set-head origin --auto'" in r.stderr
    assert URL_HIDDEN not in r.stderr


def test_no_push_url_asks_nobody_and_gates_the_branch_as_a_release(world: _World) -> None:
    """TRDD-S17CN875 NEXT ACTION 1, tightened by TRDD-Y0Z9RUCU: with no $2 nobody is asked (not the remote NAME,
    which reads the FETCH url) and the local HEAD is not trusted either, so the default branch is unknown and the
    push is gated as a release (before: the stale local HEAD made it a feature push with a whole-branch scan)."""
    tip = _new_branch_on_tip(world)
    ls_log = world.tmp_path / "ls_remote.log"
    git_real = shutil.which("git")
    assert git_real
    wrapper = world.binp / "git"
    wrapper.unlink()
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        f"  [ \"$a\" = ls-remote ] && {{ echo x >> '{ls_log}'; cat >/dev/null; }}\n"
        "done\n"
        f"exec '{git_real}' \"$@\"\n"
    )
    wrapper.chmod(0o755)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO), url="")
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    # the release gate does not secret-scan, so the unknown-default path must scan the new branch (whole, no base) first
    assert world.scanned_branches() == ["newb"]
    assert world.since_commits() == [""]
    assert not ls_log.exists(), "with no push url the remote must not be asked at all"
    assert "the default branch of remote 'origin' is unknown (the push url could not be" in r.stderr


# --- TRDD-XFDWU3M6 NEXT ACTION 3: a printed remote name is shown only when it is plain (allowlist) ----------------
# Only a configured name made of letters, digits, dot, underscore, slash and hyphen is printed; any other name is
# replaced by the fixed text. The hook runs in a UTF-8 locale so the locale trap of bracket ranges is exercised
# (the macOS /bin/bash 3.2 collates a range such as A-Z by locale; the hook must evaluate its allowlist under C).
UTF8_LOCALE = {"LANG": "en_US.UTF-8", "LC_ALL": "en_US.UTF-8"}
REMOTE_NAME_CASES = [
    pytest.param("we:ird", URL_HIDDEN, id="colon"),
    pytest.param("we@ird", URL_HIDDEN, id="at-sign"),
    pytest.param("up\N{RIGHT-TO-LEFT OVERRIDE}stream", URL_HIDDEN, id="bidi"),
    pytest.param("my.fork-1", "my.fork-1", id="plain"),
]


@pytest.mark.parametrize(("name", "shown"), REMOTE_NAME_CASES)
def test_allowlist_remote_name_is_shown_only_when_plain(world: _World, name: str, shown: str) -> None:
    gone = str(world.tmp_path / "missing.git")
    _git(world.repo, "config", f"remote.{name}.url", gone)
    ssh = world.binp / "ssh"  # `we:ird` reads as an ssh address: a failing stub keeps the test off the network
    ssh.write_text("#!/bin/sh\nexit 255\n")
    ssh.chmod(0o755)
    r = world.push(world.feature(), url=gone, remote=name, extra_env=UTF8_LOCALE)
    assert f"the default branch of remote '{shown}' is unknown" in r.stderr, r.stderr
    assert f"'git remote set-head {shown} --auto'" in r.stderr, r.stderr
    if shown == URL_HIDDEN:
        assert name not in r.stderr + r.stdout


def test_allowlist_remote_with_only_a_push_url_shows_its_name(world: _World) -> None:
    """A remote configured through remote.<name>.pushurl alone (no url key) is configured too."""
    gone = str(world.tmp_path / "missing.git")
    _git(world.repo, "config", "remote.pushonly.pushurl", gone)
    r = world.push(world.feature(), url=gone, remote="pushonly", extra_env=UTF8_LOCALE)
    assert "the default branch of remote 'pushonly' is unknown" in r.stderr, r.stderr
    assert URL_HIDDEN not in r.stderr


# --- TRDD-S17CN875 NEXT ACTION 4: refusal paths of the tracking-tip check -----------------------------------------
# tracking_tip_ask returns 1 (unconfirmed) and the caller prints the NOTE and scans the whole branch (base empty).
def _assert_whole_branch_scan_with_note(world: _World, r: subprocess.CompletedProcess[str]) -> None:
    assert r.returncode == 0, r.stderr
    assert world.since_commits() == [""], "an unconfirmed tracking tip must not be the scan base"
    assert world.scanned_branches() == ["newb"]
    assert f"refs/remotes/origin/{DEFAULT}" in r.stderr, "presence: the NOTE was printed"
    assert "scanning the whole branch" in r.stderr
    assert "git fetch origin" in r.stderr


def test_remote_tip_not_in_this_clone_is_unconfirmed_and_scans_the_whole_branch(world: _World) -> None:
    """The remote advanced (a push from another clone) and this clone has not fetched: its tip R is unknown here,
    so the ancestry check cannot run and the tracking tip T is not confirmed."""
    other = world.tmp_path / "other"
    _git(world.tmp_path, "clone", "-q", str(world.bare), str(other))
    _git(other, "config", "core.hooksPath", str(other / ".git" / "hooks"))
    _git(other, "config", "user.email", "t@t.t")
    _git(other, "config", "user.name", "t")
    (other / "adv.txt").write_text("advance\n")
    _git(other, "add", "adv.txt")
    _git(other, "commit", "-qm", "remote advances")
    _git(other, "push", "-q", "origin", f"HEAD:refs/heads/{DEFAULT}")
    remote_tip = _git(other, "rev-parse", "HEAD")
    tip = _new_branch_on_tip(world)
    probe = subprocess.run(
        ["git", "cat-file", "-e", f"{remote_tip}^{{commit}}"], cwd=str(world.repo), capture_output=True, timeout=60
    )
    assert probe.returncode != 0, "premise: the remote tip is not in this clone"
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO))
    _assert_whole_branch_scan_with_note(world, r)


@pytest.mark.parametrize(
    "remote_id",
    ["not-a-hex-id", "AB" * 20, "a" * 39, ""],
    ids=["not-hex", "uppercase", "short", "empty"],
)
def test_malformed_remote_tip_id_is_unconfirmed_and_scans_the_whole_branch(world: _World, remote_id: str) -> None:
    """The remote answers a line whose id is not a full lowercase object id: nothing is trusted."""
    tip = _new_branch_on_tip(world)
    git_real = shutil.which("git")
    assert git_real
    wrapper = world.binp / "git"
    wrapper.unlink()
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        f"  [ \"$a\" = ls-remote ] && {{ printf '%s\\t%s\\n' '{remote_id}' 'refs/heads/{DEFAULT}'; exit 0; }}\n"
        "done\n"
        f"exec '{git_real}' \"$@\"\n"
    )
    wrapper.chmod(0o755)
    r = world.push(_line("refs/heads/newb", tip, "refs/heads/newb", ZERO))
    _assert_whole_branch_scan_with_note(world, r)


# --- The default branch is read from the PUSH side, never from a fetch-side mirror ---------------------------------
# WHY: refs/remotes/<name>/HEAD records what the FETCH url said at the last fetch, and `git ls-remote <name>` reads the
# fetch url too. When a separate push url is set, the fetch side can be a stale mirror with another default branch, so
# the push would be classified against the wrong branch. git hands the hook the push url as $2.
# Seam used below to tell the feature path from the release path: the stub trufflehog's call log (world.scanned_branches,
# a feature push is scanned) and the stub scripts/publish.py --gate marker (world.gate_ran, a release push runs it and
# exits GATE_EXIT); the unknown-default NOTE on stderr is the third signal.
def _log_ls_remote(world: _World) -> Path:
    """Wrap git so every `ls-remote` call is recorded (then run by real git); return the log path.

    `ls-remote` is looked for in ANY argument position: the hook runs `git -c <bound> ls-remote ...`."""
    log = world.tmp_path / "ls_remote_calls.log"
    git_real = shutil.which("git")
    assert git_real
    wrapper = world.binp / "git"
    wrapper.unlink()
    wrapper.write_text(
        "#!/bin/sh\n"
        'for a in "$@"; do\n'
        f'  [ "$a" = ls-remote ] && echo "$@" >> \'{log}\'\n'
        "done\n"
        f"exec '{git_real}' \"$@\"\n"
    )
    wrapper.chmod(0o755)
    return log


def _two_sided(world: _World, *, set_head: bool = True) -> Path:
    """Fetch side `origin.git`: default branch develop (tracked locally unless `set_head` is False). Push side: HEAD trunk, with a commit on it."""
    _git(world.repo, "push", "-q", "origin", f"{world.head}:refs/heads/develop")
    _git(world.repo, "branch", "develop")  # the scan picks the local branch named like the pushed ref
    _git(world.bare, "symbolic-ref", "HEAD", "refs/heads/develop")
    _git(world.repo, "fetch", "-q", "origin")
    _git(world.repo, "remote", "set-head", "origin", "develop")
    if not set_head:
        _git(world.repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    push = world.tmp_path / "push.git"
    push.mkdir()
    _git(push, "init", "--bare", "-q", "-b", DEFAULT)
    _git(world.repo, "push", "-q", str(push), f"{world.head}:refs/heads/{DEFAULT}")
    _git(world.repo, "config", "remote.origin.pushurl", str(push))
    return push


def test_push_url_default_branch_is_release_even_when_the_fetch_side_names_another(world: _World) -> None:
    """Red on the unchanged hook: it trusted refs/remotes/origin/HEAD (develop), so a push to trunk was a feature push."""
    push = _two_sided(world)
    r = world.push(world.feature(DEFAULT), url=str(push))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scanned_branches() == []
    assert "is unknown" not in r.stderr


def test_push_url_default_branch_is_release_with_no_local_head_at_all(world: _World) -> None:
    """Red on the unchanged hook: with no refs/remotes/origin/HEAD it asked the remote NAME (the fetch url), got
    develop, and called a push to trunk a feature push. Now it asks $2, gets trunk, and gates a release."""
    push = _two_sided(world, set_head=False)
    premise = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"],
        cwd=str(world.repo),
        capture_output=True,
        timeout=60,
    )
    assert premise.returncode != 0, "premise: no local refs/remotes/origin/HEAD"
    r = world.push(world.feature(DEFAULT), url=str(push))
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scanned_branches() == []
    assert "is unknown" not in r.stderr
    (world.repo / "GATE_CALLED").unlink()
    feature = world.push(world.feature("develop"), url=str(push))
    assert feature.returncode == 0, feature.stderr
    assert not world.gate_ran()
    assert world.scanned_branches() == ["develop"]


def test_fetch_side_default_branch_is_a_feature_push_when_the_push_side_names_another(world: _World) -> None:
    """Red on the unchanged hook: it gated develop (the fetch-side default) although the push side's default is trunk."""
    push = _two_sided(world)
    r = world.push(world.feature("develop"), url=str(push))
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    assert world.scanned_branches() == ["develop"]
    assert "is unknown" not in r.stderr


def test_a_dash_led_remote_name_never_speaks_for_the_push_side(world: _World) -> None:
    """TRDD-Y0Z9RUCU: `git remote get-url -x` reads the name as an option, so the local HEAD of such a remote cannot
    be checked against $2. It must not be trusted: $2 is asked, and its default (trunk) is gated as a release.
    Trusting the local HEAD (develop) would class the same push as a feature push."""
    push = _two_sided(world)
    _git(world.repo, "config", "remote.-x.url", str(push))
    _git(world.repo, "update-ref", "refs/remotes/-x/develop", world.head)
    _git(world.repo, "symbolic-ref", "refs/remotes/-x/HEAD", "refs/remotes/-x/develop")
    r = world.push(world.feature(DEFAULT), url=str(push), remote="-x")
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scanned_branches() == []
    (world.repo / "GATE_CALLED").unlink()
    feature = world.push(world.feature("develop"), url=str(push), remote="-x")
    assert feature.returncode == 0, feature.stderr
    assert not world.gate_ran()


def test_unreachable_push_url_leaves_the_default_unknown_and_does_not_advise_set_head(world: _World) -> None:
    """The push url differs from the fetch url and cannot be asked: unknown, so the branch is scanned and then gated as
    a release, and the NOTE says the push url could not be asked (no set-head advice: the local HEAD is not trusted)."""
    _two_sided(world)
    gone = str(world.tmp_path / "gone.git")
    _git(world.repo, "config", "remote.origin.pushurl", gone)
    r = world.push(world.feature("feat"), url=gone)
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scanned_branches() == ["feat"]
    assert "the default branch of remote 'origin' is unknown (the push url could not be" in r.stderr
    assert "scripts/publish.py" in r.stderr
    assert "set-head" not in r.stderr
    assert gone not in r.stdout + r.stderr


def test_equal_fetch_and_push_urls_trust_the_local_head_and_ask_nobody(world: _World) -> None:
    """control: with no pushurl, $2 equals `git remote get-url origin`, so the local HEAD (trunk) is used. The url is
    unreachable, so an ask would answer nothing (unknown means release): a scanned feature push proves no ask was needed."""
    gone = str(world.tmp_path / "gone.git")
    _git(world.repo, "remote", "set-url", "origin", gone)
    log = _log_ls_remote(world)
    r = world.push(world.feature("feat"), url=gone)
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    assert world.scanned_branches() == ["feat"]
    assert "is unknown" not in r.stderr
    # the new-branch tip confirmation may ask the push url (no --symref); the DEFAULT-branch ask uses --symref
    assert not log.exists() or "--symref" not in log.read_text(), "the local HEAD is trusted: " + log.read_text()


def test_insteadof_rewritten_url_equal_to_get_url_trusts_the_local_head(world: _World) -> None:
    """control: url.<base>.insteadOf rewrites both `git remote get-url` and $2, so they stay equal and the local HEAD is used.
    The rewritten url points nowhere, so an ask would fail (unknown = release): a scanned feature push proves no ask happened."""
    _git(world.repo, "config", f"url.file://{world.tmp_path}/nowhere/.insteadOf", "alias:")
    _git(world.repo, "remote", "set-url", "origin", "alias:origin.git")
    rewritten = _git(world.repo, "remote", "get-url", "origin")
    assert rewritten == f"file://{world.tmp_path}/nowhere/origin.git"
    log = _log_ls_remote(world)
    r = world.push(world.feature("feat"), url=rewritten)
    assert r.returncode == 0, r.stderr
    assert not world.gate_ran()
    assert world.scanned_branches() == ["feat"]
    # the new-branch tip confirmation may ask the push url (no --symref); the DEFAULT-branch ask uses --symref
    assert not log.exists() or "--symref" not in log.read_text()


@pytest.mark.parametrize("url", ["", "-oBad"], ids=["empty", "dash-led"])
def test_no_usable_push_url_leaves_the_default_branch_unknown_and_asks_nobody(world: _World, url: str) -> None:
    """Red on the unchanged hook: it fell back to refs/remotes/origin/HEAD, so `feat` was a feature push."""
    log = _log_ls_remote(world)
    r = world.push(world.feature("feat"), url=url)
    assert r.returncode == GATE_EXIT, r.stderr
    assert world.gate_ran()
    assert world.scanned_branches() == ["feat"]
    assert "the default branch of remote 'origin' is unknown (the push url could not be" in r.stderr
    assert "set-head" not in r.stderr
    assert not log.exists(), "with no usable push url nobody is asked: " + (log.read_text() if log.exists() else "")


class TestShellAllowlist:
    """CANON_PREPUSH_TEST_SHELL may only pick one of the fixed shells; anything else is refused."""

    def test_listed_shell_is_returned(self) -> None:
        got = _select_shell("/bin/dash")
        assert got == "/bin/dash"
        assert got in _ALLOWED_SHELLS

    def test_unlisted_executable_is_refused(self) -> None:
        with pytest.raises(RuntimeError, match="must be one of"):
            _select_shell("/usr/bin/env")

    def test_module_shell_is_listed(self) -> None:
        assert SH in _ALLOWED_SHELLS
