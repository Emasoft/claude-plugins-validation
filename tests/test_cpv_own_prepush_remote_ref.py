#!/usr/bin/env python3
"""CPV's OWN pre-push hook must classify a push by the REMOTE ref it updates.

The bypass: ``git push origin feat:master`` hands the hook the stdin line
``refs/heads/feat <sha> refs/heads/master <zero>``. The hook classified by the
LOCAL ref (``feat``), so the push was treated as a feature push: only the secret
scan ran, and the release gate (publish.py ancestry) and the version-bump gate
were skipped -- while the remote's ``master`` was updated. Pinned from both
sides: each release case has a feature control through the same code path.

The default branch is resolved for the remote actually being pushed to
(``sys.argv[1]``), never a hardcoded ``origin``. When it cannot be resolved the
hook gates every non-main/master branch as a release (conservative).

Hermetic: stub PATH (real git/python3, stub ps and trufflehog); every remote is
a local bare repo under tmp_path; nothing is pushed by the hook.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
# CPV_PREPUSH_HOOK points the suite at another copy of the hook (e.g. the original one),
# to record which tests are red/green on it; unset, the tracked git-hooks/pre-push is used.
CPV_HOOK = Path(os.environ.get("CPV_PREPUSH_HOOK") or REPO_ROOT / "git-hooks" / "pre-push")
ZERO = "0" * 40
DIRECT = "Direct push not allowed"


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=str(cwd), check=True, capture_output=True, text=True, timeout=60)


def _stub_bin(
    tmp_path: Path,
    *,
    publish_ancestor: bool = False,
    trufflehog_exit: int = 0,
    trufflehog_log: Path | None = None,
    trufflehog_fail_on_branch: str | None = None,
    real_trufflehog: bool = False,
    git_eats_stdin: bool = False,
    ls_remote_head_branch: str | None = None,
    ssh_log: Path | None = None,
) -> Path:
    """PATH dir: real python3/git, stub trufflehog (exit code given), stub ps.

    The stub ps reports no publish.py ancestor unless ``publish_ancestor`` is set,
    in which case the release gate's ancestry check passes and the version gate runs.
    ``trufflehog_log`` records the stub's argv; ``real_trufflehog`` links the real
    binary instead; ``git_eats_stdin`` makes `git` drain stdin before running (a
    child that would steal the ref lines from a hook that has not read them yet);
    ``ssh_log`` adds an `ssh` that records its argv and fails.
    """
    binp = tmp_path / "bin"
    binp.mkdir(exist_ok=True)
    (binp / "python3").symlink_to(sys.executable)
    git_real = shutil.which("git")
    assert git_real, "git must be installed to run these tests"
    if git_eats_stdin or ls_remote_head_branch is not None:
        wrapper = binp / "git"
        lines = ["#!/bin/sh"]
        if git_eats_stdin:
            lines.append("cat >/dev/null")
        if ls_remote_head_branch is not None:
            # a remote that answers `ls-remote --symref` with this HEAD branch name, whatever it is
            lines.append(
                'if [ "$1" = "ls-remote" ]; then '
                + "printf 'ref: refs/heads/%s\\tHEAD\\n' '"
                + ls_remote_head_branch
                + "'; exit 0; fi"
            )
        lines.append(f'exec "{git_real}" "$@"')
        wrapper.write_text("\n".join(lines) + "\n")
        wrapper.chmod(0o755)
    else:
        (binp / "git").symlink_to(git_real)
    ps = binp / "ps"
    cmd = "python scripts/publish.py --patch" if publish_ancestor else "test-runner"
    ps.write_text(f"#!/bin/sh\necho '1 {cmd}'\n")
    ps.chmod(0o755)
    th = binp / "trufflehog"
    if real_trufflehog:
        real = shutil.which("trufflehog")
        assert real, "real_trufflehog needs trufflehog installed"
        th.symlink_to(real)
    else:
        log = f'echo "$@" >> "{trufflehog_log}"\n' if trufflehog_log else ""
        only = (
            f'case " $* " in *" --branch {trufflehog_fail_on_branch} "*) exit {trufflehog_exit or 183};; esac\n'
            if trufflehog_fail_on_branch
            else ""
        )
        th.write_text(f"#!/bin/sh\n{log}{only}exit {0 if trufflehog_fail_on_branch else trufflehog_exit}\n")
        th.chmod(0o755)
    if ssh_log is not None:
        ssh = binp / "ssh"
        ssh.write_text(f'#!/bin/sh\necho "$@" >> "{ssh_log}"\nexit 255\n')
        ssh.chmod(0o755)
    return binp


def _make_repo(
    tmp_path: Path,
    remote: str,
    default: str,
    *,
    set_head: bool,
    version: str | None = None,
) -> tuple[Path, str]:
    """Local repo + a bare remote named ``remote`` whose HEAD branch is ``default``.

    ``set_head`` creates refs/remotes/<remote>/HEAD; without it the hook must
    resolve the default branch from the remote itself (ls-remote).
    """
    bare = tmp_path / f"{remote}.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True, capture_output=True, timeout=60)
    _git(bare, "symbolic-ref", "HEAD", f"refs/heads/{default}")
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    # WHY: the developer machine's GLOBAL core.hooksPath (e.g. a pre-commit secret shield)
    # must not run in throwaway fixture repos; the repo-local default .git/hooks keeps hook tests working.
    _git(repo, "config", "core.hooksPath", str(repo / ".git" / "hooks"))
    _git(repo, "config", "user.email", "t@t.t")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    _git(repo, "symbolic-ref", "HEAD", f"refs/heads/{default}")
    (repo / "f.txt").write_text("clean\n")
    files = ["f.txt"]
    if version is not None:
        (repo / ".claude-plugin").mkdir()
        (repo / ".claude-plugin" / "plugin.json").write_text(f'{{"name": "demo", "version": "{version}"}}\n')
        files.append(".claude-plugin/plugin.json")
    _git(repo, "add", *files)
    _git(repo, "commit", "-qm", "base")
    _git(repo, "remote", "add", remote, str(bare))
    _git(repo, "push", "-q", remote, default)
    _git(repo, "fetch", "-q", remote)
    if set_head:
        _git(repo, "remote", "set-head", remote, default)
    _git(repo, "branch", "feat")
    return repo, _git(repo, "rev-parse", "HEAD").stdout.strip()


def _env(binp: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["PATH"] = f"{binp}:/usr/bin:/bin"
    env["NO_COLOR"] = "1"
    # hermetic: the host's own ssh transport choice must not leak into the hook under test
    env.pop("GIT_SSH", None)
    env.pop("GIT_SSH_COMMAND", None)
    return env


def _run(
    repo: Path,
    binp: Path,
    remote: str,
    url: str,
    *lines: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(CPV_HOOK), remote, url],
        cwd=str(repo),
        input="".join(f"{ln}\n" for ln in lines),
        env={**_env(binp), **(extra_env or {})},
        timeout=60,
        capture_output=True,
        text=True,
    )


def _line(local_ref: str, sha: str, remote_ref: str, remote_sha: str = ZERO) -> str:
    return f"{local_ref} {sha} {remote_ref} {remote_sha}"


def test_feature_local_ref_to_default_remote_ref_is_a_release_push(tmp_path: Path) -> None:
    """`git push origin feat:master` -> RELEASE gate (was classified feature by the local name).

    regression: red on the original hook (the bypass itself).
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", head, "refs/heads/master"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_default_local_ref_to_feature_remote_ref_is_a_feature_push(tmp_path: Path) -> None:
    """`git push origin master:feat` -> feature path (secret scan only). Counterpart of the case above.

    regression: red on the original hook (it classified by the LOCAL name `master`, so it gated this push).
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/master", head, "refs/heads/feat"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert DIRECT not in r.stdout
    assert "Feature-branch push" in r.stdout


def test_tag_push_under_non_origin_remote_name_is_still_gated(tmp_path: Path) -> None:
    """control: also passes on the original hook (a tag line was always release-gated)."""
    repo, head = _make_repo(tmp_path, "upstream", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "upstream",
        str(tmp_path / "upstream.git"),
        _line("refs/tags/v1", head, "refs/tags/v1"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_non_branch_local_ref_to_default_remote_ref_is_gated(tmp_path: Path) -> None:
    """`git push origin HEAD:master`: a local ref that is not refs/heads/* is no reason to skip the line.

    control: also passes on the original hook (it dropped the line, and an empty push is release-gated).
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), _line("HEAD", head, "refs/heads/master")
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_unclassifiable_line_next_to_a_feature_line_is_gated(tmp_path: Path) -> None:
    """`git push origin HEAD:master feat` must not pass because the HEAD:master line was dropped."""
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("HEAD", head, "refs/heads/master"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


@pytest.mark.parametrize("set_head", [True, False], ids=["symbolic-ref", "ls-remote"])
def test_default_branch_comes_from_the_pushed_remote_not_origin(tmp_path: Path, set_head: bool) -> None:
    """Remote `upstream` with HEAD `trunk`, no origin remote at all: trunk gated, feat feature."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=set_head)
    binp = _stub_bin(tmp_path)
    url = str(tmp_path / "upstream.git")
    gated = _run(repo, binp, "upstream", url, _line("refs/heads/trunk", head, "refs/heads/trunk"))
    assert gated.returncode != 0, gated.stdout + gated.stderr
    assert DIRECT in gated.stdout
    feature = _run(repo, binp, "upstream", url, _line("refs/heads/feat", head, "refs/heads/feat"))
    assert feature.returncode == 0, feature.stdout + feature.stderr
    assert DIRECT not in feature.stdout
    # the feature push is also gated when it targets trunk from another local name
    cross = _run(repo, binp, "upstream", url, _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert cross.returncode != 0, cross.stdout + cross.stderr
    assert DIRECT in cross.stdout


def test_unknown_default_branch_gates_non_main_master_as_release_and_names_the_fix(tmp_path: Path) -> None:
    """Remote name `ghost` is not configured and its URL is unreachable: default branch unknown."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "ghost",
        str(tmp_path / "does-not-exist.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "git remote set-head ghost --auto" in r.stdout
    assert DIRECT in r.stdout


def test_unknown_default_branch_ref_is_still_secret_scanned_and_a_failed_scan_blocks(tmp_path: Path) -> None:
    """The release path does not scan, so a branch gated only for an unknown default must be scanned first.

    control: also passes on the original hook (it scanned that branch as a feature push).
    """
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    r = _run(
        repo,
        _stub_bin(tmp_path, trufflehog_exit=183),
        "ghost",
        str(tmp_path / "does-not-exist.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Scanning 'feat'" in r.stdout
    assert "secret scan flagged" in r.stdout


def test_version_gate_compares_against_the_pushed_remote_not_origin(tmp_path: Path) -> None:
    """Release push `feat:trunk` to `upstream` at an unbumped version is blocked by the version gate."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        _line("refs/heads/feat", head, "refs/heads/trunk"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Version not bumped" in r.stdout
    assert "upstream/trunk" in r.stdout


# --- round 2: the exact stdin shapes git 2.56.1 hands the hook (measured) ---------
#   git push --atomic origin HEAD v10  ->  `HEAD <sha> refs/heads/trunk <old>` + `refs/tags/v10 <sha> refs/tags/v10 <zero>`
#   git push origin HEAD:refs/heads/feat2 -> `HEAD <sha> refs/heads/feat2 <zero>`
# The local ref of a `HEAD` push is the literal word HEAD.


def _stub_validate(repo: Path) -> None:
    """A validate_plugin.py that passes, so a push that clears every gate ends PASSED."""
    (repo / "scripts").mkdir(exist_ok=True)
    (repo / "scripts" / "validate_plugin.py").write_text("import sys\nsys.exit(0)\n")


def _bump_commit(repo: Path, version: str) -> str:
    """publish.py's ordering: the version bump is COMMITTED on the default branch before the push."""
    (repo / ".claude-plugin" / "plugin.json").write_text(f'{{"name": "demo", "version": "{version}"}}\n')
    _git(repo, "add", ".claude-plugin/plugin.json")
    _git(repo, "commit", "-qm", f"bump {version}")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _publish_shape(branch: str, sha: str, old: str, tag: str) -> tuple[str, str]:
    return _line("HEAD", sha, f"refs/heads/{branch}", old), _line(f"refs/tags/{tag}", sha, f"refs/tags/{tag}")


def test_publish_py_shape_with_bump_and_matching_tag_clears_the_gates(tmp_path: Path) -> None:
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        *_publish_shape("trunk", new, old, "v1.0.1"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Version bump OK: 1.0.0 → 1.0.1 (via upstream/trunk)" in r.stdout
    assert "Tag(s) match local version: v1.0.1" in r.stdout


def test_publish_py_shape_with_unbumped_version_is_blocked_by_the_bump_check(tmp_path: Path) -> None:
    """The matching tag must not let an unbumped branch through (the old tag-only fast path did).

    regression: red on the original hook (tag-only fast path skipped the bump check); guard on the round-1
    code, per the coordinator, which already ran the bump check for a branch+tag push.
    """
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        *_publish_shape("trunk", head, head, "v1.0.0"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Tag(s) match local version: v1.0.0" in r.stdout
    assert "Version not bumped" in r.stdout


def test_publish_py_shape_with_a_tag_that_does_not_match_the_version_is_blocked_by_the_tag_check(
    tmp_path: Path,
) -> None:
    """A correct bump must not let a wrong tag through: the TAG check is what blocks.

    control: also passes on the original hook (its tag-only fast path ran the tag check).
    """
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        *_publish_shape("trunk", new, old, "v9.9.9"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Tag name does not match plugin version" in r.stdout
    assert "Pushed tag(s): v9.9.9" in r.stdout
    assert "Version not bumped" not in r.stdout


def test_new_commit_at_the_already_released_version_is_blocked_with_a_bump_again_message(tmp_path: Path) -> None:
    """Resume case: version == remote version, but HEAD carries a NEW commit. Refused (fail closed), and the
    message tells the user to bump the version again."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    (repo / "extra.txt").write_text("late fix\n")
    _git(repo, "add", "extra.txt")
    _git(repo, "commit", "-qm", "late fix after release")
    new = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        *_publish_shape("trunk", new, old, "v1.0.0"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Version not bumped" in r.stdout
    assert "bump the version again" in r.stdout


def test_head_on_a_feature_branch_pushed_to_a_feature_ref_is_a_feature_push(tmp_path: Path) -> None:
    """`git push origin HEAD:refs/heads/feat2` with HEAD == feat tip: scan only, no release gate."""
    repo, _base = _make_repo(tmp_path, "origin", "master", set_head=True)
    _git(repo, "checkout", "-q", "feat")
    (repo / "g.txt").write_text("more\n")
    _git(repo, "add", "g.txt")
    _git(repo, "commit", "-qm", "feat work")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    r = _run(repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), _line("HEAD", tip, "refs/heads/feat2"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Feature-branch push" in r.stdout
    assert DIRECT not in r.stdout


def test_head_on_a_feature_branch_pushed_to_the_default_ref_is_still_a_release_push(tmp_path: Path) -> None:
    """(h) The branch HEAD resolves to only picks what is scanned; the REMOTE ref classifies.

    `git push origin HEAD:master` with HEAD on `feat` must never become a feature push.

    control: also passes on the original hook (it dropped the HEAD line, so the push was release-gated).
    """
    repo, _base = _make_repo(tmp_path, "origin", "master", set_head=True)
    _git(repo, "checkout", "-q", "feat")
    (repo / "g.txt").write_text("more\n")
    _git(repo, "add", "g.txt")
    _git(repo, "commit", "-qm", "feat work")
    tip = _git(repo, "rev-parse", "HEAD").stdout.strip()
    r = _run(
        repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), _line("HEAD", tip, "refs/heads/master", tip)
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "Feature-branch push — secret scan" not in r.stdout


def test_moved_head_pushed_to_a_feature_ref_takes_the_release_gate(tmp_path: Path) -> None:
    """HEAD no longer at the pushed sha: the hook judges the commit actually pushed, not the branch HEAD names now.

    control: also passes on the original hook (it dropped the HEAD line, so the push was release-gated).
    """
    repo, base = _make_repo(tmp_path, "origin", "master", set_head=True)
    _git(repo, "checkout", "-q", "feat")
    (repo / "g.txt").write_text("more\n")
    _git(repo, "add", "g.txt")
    _git(repo, "commit", "-qm", "feat moved on")
    r = _run(repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), _line("HEAD", base, "refs/heads/feat2"))
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_push_by_url_matching_a_configured_pushurl_is_that_remote(tmp_path: Path) -> None:
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True)
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True, capture_output=True, timeout=60)
    _git(repo, "config", "remote.upstream.pushurl", str(mirror))
    binp = _stub_bin(tmp_path)
    # the default branch (trunk) is known only through the mapped remote `upstream`
    feature = _run(repo, binp, str(mirror), str(mirror), _line("refs/heads/feat", head, "refs/heads/feat"))
    assert feature.returncode == 0, feature.stdout + feature.stderr
    assert DIRECT not in feature.stdout
    release = _run(repo, binp, str(mirror), str(mirror), _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert release.returncode != 0, release.stdout + release.stderr
    assert DIRECT in release.stdout


def test_release_push_by_url_through_a_configured_pushurl_compares_against_that_remote(tmp_path: Path) -> None:
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    mirror = tmp_path / "mirror.git"
    subprocess.run(["git", "init", "-q", "--bare", str(mirror)], check=True, capture_output=True, timeout=60)
    _git(repo, "config", "remote.upstream.pushurl", str(mirror))
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        str(mirror),
        str(mirror),
        *_publish_shape("trunk", new, old, "v1.0.1"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "(via upstream/trunk)" in r.stdout


def test_release_push_by_a_url_that_matches_no_remote_is_blocked_with_the_push_by_name_message(tmp_path: Path) -> None:
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True)
    nowhere = str(tmp_path / "nowhere.git")
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        nowhere,
        nowhere,
        _line("refs/heads/feat", head, "refs/heads/master"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "Push by remote NAME" in r.stdout
    assert DIRECT not in r.stdout


@pytest.mark.parametrize(
    "line_kind",
    ["named-branch-unknown-sha", "head-unknown-sha", "detached-head-no-branch-at-sha"],
)
def test_unscannable_pushed_commit_fails_closed(tmp_path: Path, line_kind: str) -> None:
    """Issue #213 shape: trufflehog given a ref it cannot resolve scans 0 bytes and exits 0 (a stub exiting 0 here).

    The hook must block BEFORE scanning, never fall back to scanning another branch.
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    unknown = "1" * 40
    if line_kind == "named-branch-unknown-sha":
        line = _line("refs/heads/feat", unknown, "refs/heads/feat")
    elif line_kind == "head-unknown-sha":
        line = _line("HEAD", unknown, "refs/heads/feat2")
    else:
        _git(repo, "checkout", "-q", "--detach")
        (repo / "g.txt").write_text("detached\n")
        _git(repo, "add", "g.txt")
        _git(repo, "commit", "-qm", "detached work")
        line = _line("HEAD", _git(repo, "rev-parse", "HEAD").stdout.strip(), "refs/heads/feat2")
    r = _run(repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), line)
    assert r.returncode != 0, r.stdout + r.stderr
    if line_kind != "named-branch-unknown-sha":
        assert "cannot secret-scan" in r.stdout


# --- round 3 ---------------------------------------------------------------------


def _feat_commit(repo: Path, name: str = "g.txt", text: str = "more\n") -> str:
    _git(repo, "checkout", "-q", "feat")
    (repo / name).write_text(text)
    _git(repo, "add", name)
    _git(repo, "commit", "-qm", "feat work")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def _delete_line(remote_ref: str, remote_sha: str) -> str:
    return f"(delete) {ZERO} {remote_ref} {remote_sha}"


def test_scan_is_handed_a_verified_branch_name_not_a_sha(tmp_path: Path) -> None:
    """trufflehog gets `--branch feat` (the branch HEAD resolves to), never the bare sha."""
    repo, _base = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    log = tmp_path / "th.log"
    r = _run(
        repo,
        _stub_bin(tmp_path, trufflehog_log=log),
        "origin",
        str(tmp_path / "origin.git"),
        _line("HEAD", tip, "refs/heads/feat2"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    argv = log.read_text().split()
    assert argv[argv.index("--branch") + 1] == "feat"
    assert tip not in argv


def test_branch_line_whose_local_branch_moved_off_the_pushed_sha_fails_closed(tmp_path: Path) -> None:
    """`refs/heads/feat <old sha>` while feat now points elsewhere: no branch name proves the pushed commit clean."""
    repo, base = _make_repo(tmp_path, "origin", "master", set_head=True)
    _feat_commit(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", base, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "cannot secret-scan" in r.stdout


def test_feature_line_plus_deletion_of_the_default_branch_takes_the_release_path(tmp_path: Path) -> None:
    """`git push origin feat :master`: the deletion of master makes this a release push."""
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
        _delete_line("refs/heads/master", head),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_deletion_of_the_resolved_non_main_default_branch_is_a_release_push(tmp_path: Path) -> None:
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "upstream",
        str(tmp_path / "upstream.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
        _delete_line("refs/heads/trunk", head),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_deletion_of_a_tag_is_a_release_push(tmp_path: Path) -> None:
    """control: also passes on the original hook (a deletion-only push is an empty push, release-gated)."""
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), _delete_line("refs/tags/v1", head))
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_unknown_default_branch_sends_any_branch_deletion_to_the_release_path(tmp_path: Path) -> None:
    """Default branch unknown (no tracking HEAD, ls-remote fails): a deletion of ANY branch is release-gated.

    Observable limit: a deletion-only push of a non-release branch reaches the release gate as an empty push
    even when the default is known (see the guard below), so this pins that it can never become an allowed
    feature path under an unknown default either.

    control: also passes on the original hook (a deletion-only push was an empty push there).
    """
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    _git(repo, "remote", "set-url", "upstream", str(tmp_path / "does-not-exist.git"))
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "upstream",
        str(tmp_path / "does-not-exist.git"),
        _delete_line("refs/heads/old-topic", head),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_deleting_a_tag_through_the_release_path_is_not_blocked_by_version_checks(tmp_path: Path) -> None:
    """A deletion line is not a branch or a tag line: with publish.py ancestry it is judged by ancestry alone.

    control: also passes on the original hook (deletions were skipped, so no version check ran).
    """
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        _delete_line("refs/tags/v0.9.0", head),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Version not bumped" not in r.stdout
    assert "Tag name does not match" not in r.stdout


def test_feature_line_plus_deletion_of_another_feature_branch_stays_a_feature_push(tmp_path: Path) -> None:
    """Deleting a non-release branch does not turn a feature push into a release push.

    guard: passes before and after; fails only under a wrong implementation (deletions treated as release).
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
        _delete_line("refs/heads/old-topic", head),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert DIRECT not in r.stdout


def test_deletion_of_a_feature_branch_alone_is_gated_as_an_empty_push_as_before(tmp_path: Path) -> None:
    """Guard (unchanged behaviour): a deletion-only push of a non-release branch has no feature line to scan, so it
    reaches the release gate exactly as it did on the original hook.

    guard: passes before and after; fails only under a wrong implementation (deletion-only turned into an allowed feature push).
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo, _stub_bin(tmp_path), "origin", str(tmp_path / "origin.git"), _delete_line("refs/heads/old-topic", head)
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_default_branch_name_containing_a_slash_survives_a_same_named_local_branch(tmp_path: Path) -> None:
    """refs/remotes/upstream/HEAD -> upstream/rel/x; a local branch `upstream/rel/x` makes `--short` print
    `remotes/upstream/rel/x`. The exact-prefix strip must still yield `rel/x`, so a push to rel/x is a release push."""
    repo, head = _make_repo(tmp_path, "upstream", "rel/x", set_head=True)
    _git(repo, "branch", "upstream/rel/x")
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "upstream",
        str(tmp_path / "upstream.git"),
        _line("refs/heads/feat", head, "refs/heads/rel/x"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def test_ref_lines_are_read_before_any_child_process_can_consume_stdin(tmp_path: Path) -> None:
    """A `git` that drains stdin must not starve the hook of its ref lines (it would see an empty push and gate it)."""
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path, git_eats_stdin=True),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Scanning 'feat'" in r.stdout


def test_ls_remote_runs_ssh_non_interactively_with_a_connect_timeout(tmp_path: Path) -> None:
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    ssh_log = tmp_path / "ssh.log"
    url = "ssh://host.invalid/repo.git"
    r = _run(
        repo,
        _stub_bin(tmp_path, ssh_log=ssh_log),
        url,
        url,
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr  # unreachable remote: default unknown -> release-gated
    assert ssh_log.exists(), "the hook did not reach ls-remote over ssh"
    logged = ssh_log.read_text()
    assert "BatchMode=yes" in logged
    assert "ConnectTimeout=5" in logged


def test_ls_remote_leaves_a_user_configured_git_ssh_alone(tmp_path: Path) -> None:
    """GIT_SSH is the user's transport choice, like GIT_SSH_COMMAND: the hook must not override it."""
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    path_ssh_log = tmp_path / "path-ssh.log"
    own_ssh = tmp_path / "own-ssh"
    own_log = tmp_path / "own-ssh.log"
    own_ssh.write_text(f'#!/bin/sh\necho "$@" >> "{own_log}"\nexit 255\n')
    own_ssh.chmod(0o755)
    url = "ssh://host.invalid/repo.git"
    _run(
        repo,
        _stub_bin(tmp_path, ssh_log=path_ssh_log),
        url,
        url,
        _line("refs/heads/feat", head, "refs/heads/feat"),
        extra_env={"GIT_SSH": str(own_ssh)},
    )
    assert own_log.exists(), "GIT_SSH was not used"
    assert not path_ssh_log.exists(), "the hook overrode the user's GIT_SSH with its own ssh command"


_AWS_KEY_ID = "AKIA" + "4NNXQ2ZG" + "TABCD3XY"
_AWS_SECRET = "Xb9v2Qk7pLmN3rTyU8wZ" + "1aScDfGhJkLpQrStUvWx"


@pytest.mark.skipif(shutil.which("trufflehog") is None, reason="trufflehog not installed")
def test_real_trufflehog_blocks_a_planted_secret_in_the_pushed_range_and_passes_the_clean_range(tmp_path: Path) -> None:
    """End to end with the REAL trufflehog on a feature push: planted fake AWS key blocks, a clean commit passes.

    guard: passes on the original hook too (the real scan flagged it there as well).
    """
    repo, _base = _make_repo(tmp_path, "origin", "master", set_head=True)
    binp = _stub_bin(tmp_path, real_trufflehog=True)
    url = str(tmp_path / "origin.git")
    clean = _feat_commit(repo, "code.py", "print('nothing secret')\n")
    ok = _run(repo, binp, "origin", url, _line("refs/heads/feat", clean, "refs/heads/feat"))
    assert ok.returncode == 0, ok.stdout + ok.stderr
    planted = _feat_commit(repo, "creds.env", f"AWS_ACCESS_KEY_ID={_AWS_KEY_ID}\nAWS_SECRET_ACCESS_KEY={_AWS_SECRET}\n")
    direct = subprocess.run(
        ["trufflehog", "git", f"file://{repo}", "--branch", "feat", "--since-commit", _base, "--no-update", "--fail"],
        env=_env(binp),
        timeout=60,
        capture_output=True,
        text=True,
    )
    # trufflehog may try to verify the key over the network; the measured exit code of an
    # UNVERIFIED hit with --fail is 183 (the fake key is assembled from fragments above and
    # only ever written into the tmp repo). 0 here means the pattern was not flagged offline.
    if direct.returncode == 0:
        pytest.skip("trufflehog does not flag the planted pattern without network verification")
    assert direct.returncode == 183, direct.stdout + direct.stderr
    blocked = _run(repo, binp, "origin", url, _line("refs/heads/feat", planted, "refs/heads/feat"))
    assert blocked.returncode != 0, blocked.stdout + blocked.stderr
    assert "secret scan flagged" in blocked.stdout


# --- round 4 ---------------------------------------------------------------------


def test_feature_line_plus_deletion_of_a_release_tag_takes_the_release_gate(tmp_path: Path) -> None:
    """`git push origin feat :refs/tags/v1.0.0`: the tag deletion must not ride a feature-only push.

    regression: red on the original hook (the deletion line was dropped and the push allowed as feature-only).
    """
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
        _delete_line("refs/tags/v1.0.0", head),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout


def _mixed_release_and_feature_push(tmp_path: Path, **stub: object) -> subprocess.CompletedProcess[str]:
    """publish.py-ancestry push of master (bumped) together with the feature branch `feat`.

    Remote `origin` with default `master` so the ORIGINAL hook also resolves the default branch and classes
    master as release (a non-origin remote would make the original treat both lines as feature pushes).
    """
    repo, old = _make_repo(tmp_path, "origin", "master", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    return _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True, **stub),  # type: ignore[arg-type]
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/master", new, "refs/heads/master", old),
        _line("refs/heads/feat", old, "refs/heads/feat"),
    )


def test_mixed_release_and_feature_push_blocks_when_the_feature_scan_fails(tmp_path: Path) -> None:
    """The feature ref riding next to a release ref is still secret-scanned; a failed scan blocks BEFORE the gate.

    regression: red on the original hook (it skipped the scan of the feature line once a release line was present).
    """
    r = _mixed_release_and_feature_push(tmp_path, trufflehog_fail_on_branch="feat")
    assert r.returncode != 0, r.stdout + r.stderr
    assert "secret scan flagged 'feat'" in r.stdout
    assert "Version bump OK" not in r.stdout


def test_mixed_release_and_feature_push_continues_to_the_release_gate_when_the_scan_passes(tmp_path: Path) -> None:
    log = tmp_path / "th.log"
    r = _mixed_release_and_feature_push(tmp_path, trufflehog_log=log, trufflehog_fail_on_branch="feat-never-scanned")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Secret scan clean (release gate continues)" in r.stdout
    assert "Version bump OK" in r.stdout
    assert log.read_text().split().count("--branch") == 1, "only the feature ref is scanned, once"


def test_scan_base_unknown_to_this_clone_scans_without_since_commit_and_says_so(tmp_path: Path) -> None:
    """Force push over a remote tip this clone never fetched: scan the whole branch (superset), never skip."""
    repo, base = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    url = str(tmp_path / "origin.git")
    log = tmp_path / "th.log"
    binp = _stub_bin(tmp_path, trufflehog_log=log)
    unknown_tip = "ab" * 20
    r = _run(repo, binp, "origin", url, _line("refs/heads/feat", tip, "refs/heads/feat", unknown_tip))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "is not in this clone" in r.stdout
    assert "--since-commit" not in log.read_text()
    # control: a remote tip this clone has IS used as the base
    log.unlink()
    known = _run(repo, binp, "origin", url, _line("refs/heads/feat", tip, "refs/heads/feat", base))
    assert known.returncode == 0, known.stdout + known.stderr
    assert f"--since-commit {base}" in log.read_text()


# --- round 5 ---------------------------------------------------------------------


@pytest.mark.parametrize("head_branch", ["a..b", "-evil", "has space", "x@{y", "end.lock"])
def test_default_branch_name_failing_check_ref_format_is_treated_as_unknown(tmp_path: Path, head_branch: str) -> None:
    """A remote-supplied HEAD branch name that is not a valid branch name must not become the default branch:
    the default is unknown, so a feature-named push is release-gated (the conservative path)."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    r = _run(
        repo,
        _stub_bin(tmp_path, ls_remote_head_branch=head_branch),
        "ghost",
        str(tmp_path / "does-not-exist.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "git remote set-head ghost --auto" in r.stdout


def test_default_branch_name_from_ls_remote_that_is_valid_is_still_used(tmp_path: Path) -> None:
    """Same stub with a valid name -> default known, `feat` is a feature push.

    control: also passes on the original hook.
    """
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    r = _run(
        repo,
        _stub_bin(tmp_path, ls_remote_head_branch="trunk"),
        "ghost",
        str(tmp_path / "does-not-exist.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert DIRECT not in r.stdout


def test_default_branch_at_previous_branch_shorthand_is_not_expanded_into_a_real_branch(tmp_path: Path) -> None:
    """`@{-1}` advertised as the HEAD branch: `git check-ref-format --branch` would expand it to the previously
    checked-out branch (exit 0), so the check uses the full `refs/heads/<name>` form. The default stays unknown."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    _git(repo, "checkout", "-q", "feat")
    _git(repo, "checkout", "-q", "trunk")  # now @{-1} names `feat`
    r = _run(
        repo,
        _stub_bin(tmp_path, ls_remote_head_branch="@{-1}"),
        "ghost",
        str(tmp_path / "does-not-exist.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "git remote set-head ghost --auto" in r.stdout


def test_a_brand_new_branch_scan_starts_from_the_default_branch_tip_as_a_hex_sha(tmp_path: Path) -> None:
    """The base reaches trufflehog's --since-commit only as a full hex sha: for a brand-new branch it is the
    default branch tip.

    guard: passes before and after; fails only under a wrong implementation.
    """
    repo, base = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    log = tmp_path / "th.log"
    r = _run(
        repo,
        _stub_bin(tmp_path, trufflehog_log=log),
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", tip, "refs/heads/feat"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"--since-commit {base}" in log.read_text()


@pytest.mark.parametrize(
    ("local_sha", "remote_sha"),
    [("TIP", "origin/master"), ("feat", "ZERO"), ("TIP", "ABCDEF" + "0" * 34), ("TIP", "-x")],
    ids=["ref-looking-remote-sha", "ref-looking-local-sha", "uppercase-remote-sha", "option-looking-remote-sha"],
)
def test_a_line_with_a_malformed_sha_is_unclassifiable_never_skipped_and_never_scanned_with_it(
    tmp_path: Path, local_sha: str, remote_sha: str
) -> None:
    """Every sha read from stdin is validated as full lowercase hex before use. A line that fails is treated as
    unclassifiable: it is NOT allowed as a feature push (blocked by the release gate or by the failed scan),
    and the bad value never reaches trufflehog as a --since-commit base."""
    repo, _base = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    log = tmp_path / "th.log"
    r = _run(
        repo,
        _stub_bin(tmp_path, trufflehog_log=log),
        "origin",
        str(tmp_path / "origin.git"),
        _line(
            "refs/heads/feat",
            tip if local_sha == "TIP" else local_sha,
            "refs/heads/feat",
            ZERO if remote_sha == "ZERO" else remote_sha,
        ),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout or "cannot secret-scan" in r.stdout
    assert not log.exists() or "--since-commit" not in log.read_text()


def _load_hook_module() -> ModuleType:
    """Import the hook file (no .py suffix) as a module so its helpers can be called directly."""
    loader = importlib.machinery.SourceFileLoader("cpv_own_prepush_under_test", str(CPV_HOOK))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def _unpushed_main_commit(repo: Path) -> str:
    """Commit S on the checked-out local default branch (main) without pushing it; return its sha."""
    (repo / "unpushed.txt").write_text("s\n")
    _git(repo, "add", "unpushed.txt")
    _git(repo, "commit", "-qm", "unpushed default-branch commit")
    return _git(repo, "rev-parse", "HEAD").stdout.strip()


def test_scan_base_for_a_new_branch_never_comes_from_the_local_default_branch(tmp_path: Path) -> None:
    """Fail-open guard: with no refs/remotes/origin/main the base is None (whole-branch scan).

    The old code fell back to local main, whose unpushed commit S then sat below --since-commit
    and went to the remote unscanned.
    """
    repo, _t = _make_repo(tmp_path, "origin", "main", set_head=True)
    _unpushed_main_commit(repo)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    assert _load_hook_module()._secret_scan_base(repo, ZERO, "main", "origin") is None


def test_scan_base_for_a_new_branch_never_comes_from_a_local_branch_named_like_the_tracking_ref(
    tmp_path: Path,
) -> None:
    """Fail-open guard: a LOCAL branch literally named origin/main must not stand in for refs/remotes/origin/main."""
    repo, _t = _make_repo(tmp_path, "origin", "main", set_head=True)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    _unpushed_main_commit(repo)
    _git(repo, "branch", "origin/main")
    assert _load_hook_module()._secret_scan_base(repo, ZERO, "main", "origin") is None


def test_control_scan_base_for_a_new_branch_is_the_remote_tracking_tip(tmp_path: Path) -> None:
    """Control: refs/remotes/origin/main at T, local main ahead at S: the base is T."""
    repo, t = _make_repo(tmp_path, "origin", "main", set_head=True)
    _unpushed_main_commit(repo)
    assert _git(repo, "rev-parse", "refs/remotes/origin/main").stdout.strip() == t
    base = _load_hook_module()._secret_scan_base(repo, ZERO, "main", "origin")
    # ubs:ignore -- reviewed: base and t are git commit ids, not secrets (the name _secret_scan_base trips the rule)
    assert base == t
