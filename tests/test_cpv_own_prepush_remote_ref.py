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
import json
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
    # TRDD-XK00V1IY: the CPV hook validates a feature push with `uv run python scripts/publish.py
    # --validate-commit <sha>` and blocks when uv is absent. This stub uv forwards
    # `uv run python ARGS` to the test interpreter (and answers `uv --version`), so the
    # fixture's stub scripts/publish.py is what runs.
    uv_stub = binp / "uv"
    uv_stub.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "--version" ]; then echo "uv 0.0.0-stub"; exit 0; fi\n'
        'if [ "$1" = "run" ] && [ "$2" = "python" ]; then shift 2; exec python3 "$@"; fi\n'
        "exit 127\n"
    )
    uv_stub.chmod(0o755)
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
    # TRDD-XK00V1IY: a feature push now runs `scripts/publish.py --validate-commit <sha>` after a
    # clean scan. An UNTRACKED stub stands in for it: it appends the sha to VALIDATE_CALLED and
    # exits with the number in VALIDATE_EXIT (0 when that file is absent).
    (repo / "scripts").mkdir()
    (repo / "scripts" / "publish.py").write_text(
        "import pathlib, sys\n"
        "if sys.argv[1:2] == ['--validate-commit']:\n"
        "    with open('VALIDATE_CALLED', 'a') as fh:\n"
        "        fh.write(sys.argv[2] + '\\n')\n"
        "    p = pathlib.Path('VALIDATE_EXIT')\n"
        "    sys.exit(int(p.read_text()) if p.exists() else 0)\n"
        "sys.exit(99)\n"
    )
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
        timeout=180,  # was 60 (issue 379): one parallel run timed out here; the cause was not reproduced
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
    # TRDD-XFDWU3M6: `ghost` is not a configured remote (it may be a url or a path), so it is never printed
    # TRDD-Y0Z9RUCU: a url is never a trusted local HEAD, so the advice is the push-url one, not set-head
    assert "Default branch of '<url hidden>' is unknown (the push url could not be asked" in r.stdout
    assert "Push through scripts/publish.py, or retry when the push url answers." in r.stdout
    assert "set-head" not in r.stdout
    assert "ghost" not in r.stdout + r.stderr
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
        # the remote tip on the stdin line (not a tracking ref) is the counterpart; here it equals the local version
        _line("refs/heads/feat", head, "refs/heads/trunk", head),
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
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "trunk", str(mirror)], check=True, capture_output=True, timeout=60
    )
    # TRDD-Y0Z9RUCU: the default branch now comes from the PUSH url ($2 = the mirror), so the mirror must advertise
    # trunk (a HEAD with a commit on it); an empty mirror would leave the default unknown and gate every branch.
    _git(repo, "push", "-q", str(mirror), f"{head}:refs/heads/trunk")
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
    # TRDD-XFDWU3M6: never the remote; TRDD-Y0Z9RUCU: no set-head advice, the push url could not be asked
    assert "Default branch of '<url hidden>' is unknown (the push url could not be asked" in r.stdout
    assert "set-head" not in r.stdout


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
    # TRDD-XFDWU3M6: never the remote; TRDD-Y0Z9RUCU: no set-head advice, the push url could not be asked
    assert "Default branch of '<url hidden>' is unknown (the push url could not be asked" in r.stdout
    assert "set-head" not in r.stdout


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
    assert _load_hook_module()._secret_scan_base(repo, ZERO, "main", "origin", str(tmp_path / "origin.git")) is None


def test_scan_base_for_a_new_branch_never_comes_from_a_local_branch_named_like_the_tracking_ref(
    tmp_path: Path,
) -> None:
    """Fail-open guard: a LOCAL branch literally named origin/main must not stand in for refs/remotes/origin/main."""
    repo, _t = _make_repo(tmp_path, "origin", "main", set_head=True)
    _git(repo, "update-ref", "-d", "refs/remotes/origin/main")
    _unpushed_main_commit(repo)
    _git(repo, "branch", "origin/main")
    assert _load_hook_module()._secret_scan_base(repo, ZERO, "main", "origin", str(tmp_path / "origin.git")) is None


def test_control_scan_base_for_a_new_branch_is_the_remote_tracking_tip(tmp_path: Path) -> None:
    """Control: refs/remotes/origin/main at T, local main ahead at S: the base is T."""
    repo, t = _make_repo(tmp_path, "origin", "main", set_head=True)
    _unpushed_main_commit(repo)
    assert _git(repo, "rev-parse", "refs/remotes/origin/main").stdout.strip() == t
    url = str(tmp_path / "origin.git")  # the push target holds T itself: the guard runs and CONFIRMS it
    hook = _load_hook_module()
    base = hook._secret_scan_base(repo, ZERO, "main", "origin", url)
    assert hook._TIP_CONFIRMATIONS == {(url, "refs/heads/main", t): True}, "the remote was not asked, or refused T"
    # ubs:ignore -- reviewed: base and t are git commit ids, not secrets (the name _secret_scan_base trips the rule)
    assert base == t


# --- TRDD-1J20UUBT: the version-bump check must not fail open --------------------------------------
# A release ref that already exists on the remote is compared with the remote tip named on its stdin
# line (never a tracking ref); a NEW remote branch is compared with the release tags the REMOTE reports.
# "red before the fix" tests fail on the old hook; "control" tests pass before and after.

NO_VALIDATION = "Running full plugin validation"


def _commit_plugin_json(repo: Path, version: str) -> str:
    """Commit .claude-plugin/plugin.json at ``version`` (creating the folder when the base had none)."""
    (repo / ".claude-plugin").mkdir(exist_ok=True)
    return _bump_commit(repo, version)


def _bump_run(repo: Path, tmp_path: Path, *lines: str) -> subprocess.CompletedProcess[str]:
    return _run(repo, _stub_bin(tmp_path, publish_ancestor=True), "upstream", str(tmp_path / "upstream.git"), *lines)


def _remote_tag(tmp_path: Path, tag: str, sha: str) -> None:
    """Tag ``sha`` in the fixture bare remote (git ls-remote reads a bare path offline)."""
    _git(tmp_path / "upstream.git", "tag", tag, sha)


def _expect_bump_block(r: subprocess.CompletedProcess[str], text: str) -> None:
    assert r.returncode != 0, r.stdout + r.stderr
    assert text in r.stdout, r.stdout
    assert NO_VALIDATION not in r.stdout, "the bump check must block before validation runs"


def _expect_bump_pass(r: subprocess.CompletedProcess[str]) -> None:
    assert r.returncode == 0, r.stdout + r.stderr
    assert "PASSED" in r.stdout


def _counterpart_push(tmp_path: Path, remote_version: str, local_version: str) -> subprocess.CompletedProcess[str]:
    """Release push of trunk: the remote tip (stdin) carries ``remote_version``, the pushed commit ``local_version``."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version=remote_version)
    new = old if local_version == remote_version else _bump_commit(repo, local_version)
    _stub_validate(repo)
    return _bump_run(repo, tmp_path, *_publish_shape("trunk", new, old, f"v{local_version}"))


@pytest.mark.parametrize(
    ("plugin_json", "expected"),
    [
        (None, "missing or unreadable"),
        ("{not json", "missing or unreadable"),
        ('{"name": "demo"}', "missing or unreadable"),
        ('{"name": "demo", "version": 5}', "missing or unreadable"),
        ('{"name": "demo", "version": "1.0"}', "not valid semver"),
    ],
    ids=["no-file", "bad-json", "no-version-key", "non-string-version", "not-semver"],
)
def test_missing_or_invalid_local_version_blocks(tmp_path: Path, plugin_json: str | None, expected: str) -> None:
    """F1/F5, red before the fix: the old hook printed "skipping version check" and let the push through."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    _stub_validate(repo)
    target = repo / ".claude-plugin" / "plugin.json"
    if plugin_json is None:
        target.unlink()
    else:
        target.write_text(plugin_json + "\n")
    r = _bump_run(repo, tmp_path, *_publish_shape("trunk", old, old, "v1.0.0"))
    _expect_bump_block(r, expected)
    assert "skipping version check" not in r.stdout


def test_local_version_lower_than_the_remote_blocks(tmp_path: Path) -> None:
    """F2, red before the fix: only equality blocked, so a downgrade passed as "Version bump OK"."""
    r = _counterpart_push(tmp_path, "1.0.1", "1.0.0")
    _expect_bump_block(r, "Version not bumped")
    assert "Local: 1.0.0  upstream/trunk: 1.0.1" in r.stdout
    assert "Version bump OK" not in r.stdout


def test_local_version_equal_to_the_remote_blocks(tmp_path: Path) -> None:
    """Control: an equal version was already blocked."""
    r = _counterpart_push(tmp_path, "1.0.0", "1.0.0")
    _expect_bump_block(r, "Version not bumped")
    assert "Local: 1.0.0  upstream/trunk: 1.0.0" in r.stdout


def test_local_version_greater_than_the_remote_passes(tmp_path: Path) -> None:
    """Control: a strictly greater version clears the bump check."""
    r = _counterpart_push(tmp_path, "1.0.0", "1.1.0")
    _expect_bump_pass(r)
    assert "Version bump OK: 1.0.0 → 1.1.0 (via upstream/trunk)" in r.stdout


@pytest.mark.parametrize(
    ("remote_version", "local_version", "ok"),
    [
        ("5.9.9", "5.10.0", True),
        ("5.10.0", "5.9.9", False),
        ("1.0.0", "1.0.0-rc1", False),
        ("1.0.0-rc1", "1.0.0", True),
        ("1.0.0+build1", "1.0.0+build2", False),
    ],
)
def test_versions_are_compared_as_semver_not_as_strings(
    tmp_path: Path, remote_version: str, local_version: str, ok: bool
) -> None:
    """F5: numeric parts compare numerically, a release beats its pre-release, build metadata is ignored.

    red before the fix: 5.10.0 -> 5.9.9, 1.0.0 -> 1.0.0-rc1 and a build-metadata-only change passed (string inequality).
    """
    r = _counterpart_push(tmp_path, remote_version, local_version)
    if ok:
        _expect_bump_pass(r)
    else:
        _expect_bump_block(r, "Version not bumped")


def test_remote_tip_missing_from_this_clone_blocks_with_fetch_first(tmp_path: Path) -> None:
    """F4, red before the fix: the old hook compared with a (stale) tracking ref and ignored the stdin remote sha."""
    repo, _old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    r = _bump_run(repo, tmp_path, *_publish_shape("trunk", new, "a" * 40, "v1.0.1"))
    _expect_bump_block(r, "not in this clone")
    assert "git fetch upstream" in r.stdout


def test_remote_tip_that_is_not_a_full_object_id_blocks(tmp_path: Path) -> None:
    """A malformed remote sha is never a basis for a bump comparison."""
    repo, _old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    r = _bump_run(repo, tmp_path, _line("HEAD", new, "refs/heads/trunk", "zzzz"))
    _expect_bump_block(r, "not a full object id")


def test_remote_branch_without_plugin_json_blocks(tmp_path: Path) -> None:
    """F3, red before the fix: a remote branch lacking plugin.json counted as a "first push".

    Blocks on purpose: CPV own repo always carries .claude-plugin/plugin.json, so a release branch without it is
    not a first push.
    """
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True)
    new = _commit_plugin_json(repo, "1.0.0")
    _stub_validate(repo)
    r = _bump_run(repo, tmp_path, *_publish_shape("trunk", new, old, "v1.0.0"))
    _expect_bump_block(r, "no readable .claude-plugin/plugin.json")


def test_heads_ref_of_kind_other_is_compared_and_named_without_the_refs_heads_prefix(tmp_path: Path) -> None:
    """A detached HEAD pushed to refs/heads/trunk is an "other" ref; it still gets the strict comparison."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.1")
    new = _bump_commit(repo, "1.0.0")
    _stub_validate(repo)
    _git(repo, "checkout", "-q", "--detach")
    r = _bump_run(repo, tmp_path, _line("HEAD", new, "refs/heads/trunk", old))
    _expect_bump_block(r, "Version not bumped")
    assert "Local: 1.0.0  upstream/trunk: 1.0.1" in r.stdout


def _first_push(
    tmp_path: Path,
    local_version: str,
    remote_tags: list[str],
    *,
    local_tags: tuple[str, ...] = (),
    push_tag: bool = False,
) -> tuple[subprocess.CompletedProcess[str], Path]:
    """First push of a NEW remote branch (zero remote sha) of the default branch `master`.

    The base has no plugin.json, so a tracking-ref comparison finds nothing (the old fail-open). ``remote_tags``
    exist ONLY in the bare remote; ``local_tags`` only in the clone.
    """
    repo, base = _make_repo(tmp_path, "upstream", "master", set_head=True)
    for tag in remote_tags:
        _remote_tag(tmp_path, tag, base)
    new = _commit_plugin_json(repo, local_version)
    for tag in local_tags:
        _git(repo, "tag", tag, new)
    _stub_validate(repo)
    lines = [_line("HEAD", new, "refs/heads/master")]
    if push_tag:
        # publish.py creates the release tag locally before the atomic push
        _git(repo, "tag", f"v{local_version}", new)
        lines.append(_line(f"refs/tags/v{local_version}", new, f"refs/tags/v{local_version}"))
    return _bump_run(repo, tmp_path, *lines), repo


@pytest.mark.parametrize(("local_version", "ok"), [("5.22.2", True), ("5.22.1", False), ("5.22.0", False)])
def test_first_push_on_a_line_with_a_release_tag_needs_a_strictly_greater_version(
    tmp_path: Path, local_version: str, ok: bool
) -> None:
    """F3, red before the fix for 5.22.1 (equal to a tag) and 5.22.0 (lower); 5.22.2 is the control."""
    r, _repo = _first_push(tmp_path, local_version, ["v5.22.1"])
    if ok:
        _expect_bump_pass(r)
    else:
        _expect_bump_block(r, "Version not bumped")
        assert "v5.22.1" in r.stdout


@pytest.mark.parametrize(
    ("remote_tags", "local_version", "ok"),
    [
        (["v5.32.1", "v5.34.0-rc1"], "5.33.0", True),
        (["v5.32.1"], "5.33.0", True),
        (["v5.32.1"], "5.30.0", False),
        (["v5.32.1", "v5.34.0-rc1"], "5.31.0", False),
    ],
)
def test_first_push_on_a_new_minor_line_needs_more_than_the_highest_release_tag(
    tmp_path: Path, remote_tags: list[str], local_version: str, ok: bool
) -> None:
    """A new MAJOR.MINOR line must beat the highest release tag overall; a pre-release tag does not count."""
    r, _repo = _first_push(tmp_path, local_version, remote_tags)
    if ok:
        _expect_bump_pass(r)
    else:
        _expect_bump_block(r, "Version not bumped")


def test_first_push_reads_release_tags_from_the_remote_not_this_clone(tmp_path: Path) -> None:
    """Red before the fix. The clone has NO tags at all; only the remote knows v5.32.1, so 5.30.0 must block."""
    r, repo = _first_push(tmp_path, "5.30.0", ["v5.32.1"])
    assert _git(repo, "tag", "--list").stdout.strip() == ""
    _expect_bump_block(r, "Version not bumped")
    assert "v5.32.1" in r.stdout


def test_first_push_ignores_a_tag_that_exists_only_in_this_clone(tmp_path: Path) -> None:
    """A local-only tag (never pushed) is no release: 5.33.0 passes although the clone holds v5.40.0."""
    r, _repo = _first_push(tmp_path, "5.33.0", ["v5.32.1"], local_tags=("v5.40.0",))
    _expect_bump_pass(r)


def test_first_push_tag_sent_in_the_same_push_is_not_yet_a_remote_release(tmp_path: Path) -> None:
    """Control: the new release tag of this push is not on the remote yet, so it is no prior release.

    ls-remote reads the remote before the push lands (publish.py pushes the branch with its new tag).
    """
    r, _repo = _first_push(tmp_path, "5.22.2", ["v5.22.1"], push_tag=True)
    _expect_bump_pass(r)
    assert "Tag(s) match local version: v5.22.2" in r.stdout


def test_first_push_blocks_a_re_sent_tag_the_remote_already_holds(tmp_path: Path) -> None:
    """Red before the fix: the remote already holds v5.22.2, so 5.22.2 is released.

    Re-sending that tag in the same push used to exclude it from the comparison and let the released version through.
    """
    r, _repo = _first_push(tmp_path, "5.22.2", ["v5.22.1", "v5.22.2"], push_tag=True)
    _expect_bump_block(r, "Version not bumped")
    assert "remote tag v5.22.2" in r.stdout


def test_first_push_with_no_release_tag_on_the_remote_is_a_first_release(tmp_path: Path) -> None:
    r, _repo = _first_push(tmp_path, "1.0.0", [])
    _expect_bump_pass(r)
    assert "first release" in r.stdout


def test_first_push_with_unreadable_remote_tags_blocks(tmp_path: Path) -> None:
    """A failed ls-remote is never read as "no tags": it blocks."""
    repo, _base = _make_repo(tmp_path, "upstream", "master", set_head=True)
    new = _commit_plugin_json(repo, "1.0.0")
    _stub_validate(repo)
    gone = str(tmp_path / "gone.git")
    _git(repo, "remote", "set-url", "upstream", gone)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        gone,
        _line("HEAD", new, "refs/heads/master"),
    )
    _expect_bump_block(r, "cannot read the remote tags")


SEMVER_ASCENDING = [
    "0.0.1",
    "1.0.0-alpha",
    "1.0.0-alpha.1",
    "1.0.0-alpha.beta",
    "1.0.0-beta",
    "1.0.0-beta.2",
    "1.0.0-beta.11",
    "1.0.0-rc.1",
    "1.0.0",
    "1.0.1",
    "1.9.0",
    "1.10.0",
    "2.0.0",
    "5.9.9",
    "5.10.0",
]


def test_semver_key_orders_versions_per_semver_2_0_0() -> None:
    semver_key = _load_hook_module()._semver_key
    keys = [semver_key(v) for v in SEMVER_ASCENDING]
    assert all(k is not None for k in keys)
    assert all(a < b for a, b in zip(keys, keys[1:], strict=False))
    assert semver_key("1.0.0+a") == semver_key("1.0.0+b") == semver_key("1.0.0")


@pytest.mark.parametrize(
    "bad",
    ["", "1.0", "1", "01.0.0", "1.0.0-", "1.0.0-01", "v1.0.0", " 1.0.0", "1.0.0\n", "1.0.0-a..b", "1.0.0+", "a.b.c"],
)
def test_semver_key_rejects_what_is_not_semver(bad: str) -> None:
    assert _load_hook_module()._semver_key(bad) is None


def test_first_push_reads_release_tags_from_the_push_url_not_the_fetch_url(tmp_path: Path) -> None:
    """Red before the fix: ls-remote of the remote NAME reads remote.<name>.url (the fetch URL).

    When remote.<name>.pushurl differs, the tags must come from the repository the push goes to (git hands the
    hook that URL as $2), or a new branch is judged against another repository.
    """
    repo, base = _make_repo(tmp_path, "upstream", "master", set_head=True)
    push_target = tmp_path / "pushtarget.git"
    _git(tmp_path, "clone", "-q", "--bare", str(tmp_path / "upstream.git"), str(push_target))
    _git(push_target, "tag", "v5.32.1", base)
    _git(repo, "config", "remote.upstream.pushurl", str(push_target))
    new = _commit_plugin_json(repo, "5.30.0")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(push_target),
        _line("HEAD", new, "refs/heads/master"),
    )
    _expect_bump_block(r, "Version not bumped")
    assert "v5.32.1" in r.stdout


@pytest.mark.parametrize(("local_version", "ok"), [("5.22.2", True), ("5.22.1", False), ("5.22.0", False)])
def test_first_push_on_an_older_line_compares_with_that_line_only(tmp_path: Path, local_version: str, ok: bool) -> None:
    """Pins the same-line rule: with v5.22.1 and v5.33.0 on the remote, a 5.22.x hotfix is judged against v5.22.1."""
    r, _repo = _first_push(tmp_path, local_version, ["v5.22.1", "v5.33.0"])
    if ok:
        _expect_bump_pass(r)
    else:
        _expect_bump_block(r, "Version not bumped")


# --- TRDD-1J20UUBT 5a: pushed commits must agree with the working-tree plugin identity ---------------------------

IDENTITY = "does not match the working-tree plugin identity"


def _plugin_json_text(version: str, name: str = "demo") -> str:
    return json.dumps({"name": name, "version": version}) + "\n"


def _identity_run(tmp_path: Path, repo: Path, *lines: str) -> subprocess.CompletedProcess[str]:
    _stub_validate(repo)
    return _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        str(tmp_path / "upstream.git"),
        *lines,
    )


def _expect_identity_block(r: subprocess.CompletedProcess[str], *needles: str) -> None:
    assert r.returncode != 0, r.stdout + r.stderr
    assert IDENTITY in r.stdout, r.stdout + r.stderr
    for needle in needles:
        assert needle in r.stdout, f"{needle!r} missing: {r.stdout + r.stderr}"
    # the identity check is what blocks, not the older bump or tag-name check
    assert "Version not bumped" not in r.stdout
    assert "Tag name does not match" not in r.stdout


def test_uncommitted_version_bump_in_the_working_tree_does_not_clear_the_bump_check(tmp_path: Path) -> None:
    """The pushed commit carries 1.0.0; only the working tree says 1.0.1. The old check read the working tree only.

    regression: red on the hook before 5a (the unpushed working-tree bump cleared the bump check).
    """
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    (repo / "extra.txt").write_text("late fix\n")
    _git(repo, "add", "extra.txt")
    _git(repo, "commit", "-qm", "late fix")
    new = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / ".claude-plugin" / "plugin.json").write_text(_plugin_json_text("1.0.1"))
    r = _identity_run(tmp_path, repo, _line("HEAD", new, "refs/heads/trunk", old))
    _expect_identity_block(r, new[:12], "1.0.0", "1.0.1", "trunk")
    assert "Version bump OK" not in r.stdout


@pytest.mark.parametrize("annotated", [False, True], ids=["lightweight-tag", "annotated-tag"])
def test_tag_on_an_older_commit_named_after_the_working_tree_version_is_blocked(
    tmp_path: Path, annotated: bool
) -> None:
    """Branch bumped to 1.0.1 and committed; tag v1.0.1 sits on the OLD 1.0.0 commit. The stdin sha of an annotated
    tag line is the TAG OBJECT, so the check must peel it to the commit.

    regression: red on the hook before 5a (the tag-name check read only the working-tree version).
    """
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    if annotated:
        _git(repo, "-c", "tag.gpgSign=false", "tag", "-a", "-m", "x", "v1.0.1", old)
    else:
        _git(repo, "tag", "v1.0.1", old)
    tag_sha = _git(repo, "rev-parse", "v1.0.1").stdout.strip()
    assert (tag_sha != old) is annotated
    r = _identity_run(
        tmp_path,
        repo,
        _line("HEAD", new, "refs/heads/trunk", old),
        _line("refs/tags/v1.0.1", tag_sha, "refs/tags/v1.0.1"),
    )
    _expect_identity_block(r, f"tag object or commit {tag_sha[:12]}", "refs/tags/v1.0.1", "1.0.0", "1.0.1")


def test_annotated_tag_on_the_release_commit_clears_the_identity_check(tmp_path: Path) -> None:
    """control: the tag object sha on stdin is peeled to the bumped commit, which agrees with the working tree."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _git(repo, "-c", "tag.gpgSign=false", "tag", "-a", "-m", "x", "v1.0.1", new)
    tag_sha = _git(repo, "rev-parse", "v1.0.1").stdout.strip()
    assert tag_sha != new
    r = _identity_run(
        tmp_path,
        repo,
        _line("HEAD", new, "refs/heads/trunk", old),
        _line("refs/tags/v1.0.1", tag_sha, "refs/tags/v1.0.1"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert IDENTITY not in r.stdout
    assert "Tag(s) match local version: v1.0.1" in r.stdout


def test_pushed_commit_with_another_plugin_name_is_blocked_even_at_the_same_version(tmp_path: Path) -> None:
    """red before 5a (the old code never compared names): the version agrees, the NAME of the pushed commit differs."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    (repo / ".claude-plugin" / "plugin.json").write_text(_plugin_json_text("1.0.1", "other"))
    _git(repo, "add", ".claude-plugin/plugin.json")
    _git(repo, "commit", "-qm", "bump with another name")
    new = _git(repo, "rev-parse", "HEAD").stdout.strip()
    (repo / ".claude-plugin" / "plugin.json").write_text(_plugin_json_text("1.0.1"))
    r = _identity_run(tmp_path, repo, *_publish_shape("trunk", new, old, "v1.0.1"))
    _expect_identity_block(r, new[:12], "other", "demo")


def test_refs_notes_ref_in_a_release_push_is_not_read_for_a_plugin_identity(tmp_path: Path) -> None:
    """control: a refs/notes commit has no plugin.json and is not a release ref; the matching release still passes."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    empty_tree = _git(repo, "hash-object", "-t", "tree", "/dev/null").stdout.strip()
    notes = _git(repo, "commit-tree", empty_tree, "-m", "notes").stdout.strip()
    _git(repo, "branch", "notesb", notes)
    r = _identity_run(
        tmp_path,
        repo,
        *_publish_shape("trunk", new, old, "v1.0.1"),
        _line("refs/notes/commits", notes, "refs/notes/commits"),
    )
    # the push passes fully (the notes ref is scanned by the local branch notesb): the identity message is absent
    # because nothing blocked it, not because the secret scan blocked first; the scan is never stubbed or skipped
    assert r.returncode == 0, r.stdout + r.stderr
    assert IDENTITY not in r.stdout, r.stdout + r.stderr
    assert "Tag(s) match local version: v1.0.1" in r.stdout


def test_pushed_commit_without_a_name_blocks_even_when_the_working_tree_has_none_either(tmp_path: Path) -> None:
    """A missing string name (or version) in the pushed commit blocks; two missing fields are not "equal"."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    nameless = json.dumps({"version": "1.0.1"}) + "\n"
    (repo / ".claude-plugin" / "plugin.json").write_text(nameless)
    _git(repo, "add", ".claude-plugin/plugin.json")
    _git(repo, "commit", "-qm", "bump without a name")
    new = _git(repo, "rev-parse", "HEAD").stdout.strip()
    r = _identity_run(tmp_path, repo, _line("HEAD", new, "refs/heads/trunk", old))
    _expect_identity_block(r, new[:12], "None", "1.0.1")


def test_tag_that_points_at_a_tree_with_the_matching_plugin_json_is_not_a_pushed_commit(tmp_path: Path) -> None:
    """`git show <tree>:<path>` would read the matching file from a tag on a TREE; `^{commit}` makes it a block.

    (git itself peels an annotated tag for `<rev>:<path>`, so the peel is not what the tag-object tests pin: it is
    what refuses a tag that points at a non-commit.)
    """
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    tree = _git(repo, "rev-parse", f"{new}^{{tree}}").stdout.strip()
    _git(repo, "tag", "v1.0.1", tree)
    r = _identity_run(
        tmp_path,
        repo,
        _line("HEAD", new, "refs/heads/trunk", old),
        _line("refs/tags/v1.0.1", tree, "refs/tags/v1.0.1"),
    )
    _expect_identity_block(r, f"tag object or commit {tree[:12]}", "refs/tags/v1.0.1", "unreadable")


@pytest.mark.parametrize(
    ("func", "content", "expected"),
    [
        ("extract_version", b'["1.0.0"]', None),
        ("extract_version", b'{"version": 5}', None),
        ("extract_version", b'{"version": "1.0.0"}\xff\xfe', None),
        ("extract_version", b'{"version": "1.0.0"}', "1.0.0"),
        ("extract_name", b'["demo"]', None),
        ("extract_name", b'{"name": 123}', None),
        ("extract_name", b'{"name": ""}', None),
        ("extract_name", b'{"name": "demo"}\xff\xfe', None),
        ("extract_name", b'{"name": "demo"}', "demo"),
    ],
    ids=[
        "version-array",
        "version-not-a-string",
        "version-invalid-utf8",
        "version-valid",
        "name-array",
        "name-not-a-string",
        "name-empty",
        "name-invalid-utf8",
        "name-valid",
    ],
)
def test_working_tree_plugin_json_reads_accept_only_the_same_shape_as_the_pushed_commit_read(
    tmp_path: Path, func: str, content: bytes, expected: str | None
) -> None:
    """TRDD-1J20UUBT 5a: both sides of the identity check must agree. A non-object JSON, a non-string or empty
    value, or bytes that are not UTF-8 read as None on the working-tree side, never as a value or a traceback."""
    plugin_json = tmp_path / "plugin.json"
    plugin_json.write_bytes(content)
    assert getattr(_load_hook_module(), func)(plugin_json) == expected


# --- TRDD-S17CN875: the tracking tip is a scan base only while the push target confirms it ---------
# After a secret-purge history rewrite of the remote, a clone that has not fetched still holds the OLD
# tip; as the --since-commit base of a NEW branch it put the purged commit below the scan start.
NOTE_TIP = "refs/remotes/origin/master is not confirmed on the push target"


def _rewrite_default(bare: Path, default: str = "master") -> str:
    """Force-move the bare remote's default branch to a parentless commit (what a purge rewrite leaves)."""
    tree = _git(bare, "rev-parse", f"{default}^{{tree}}").stdout.strip()
    new = _git(
        bare, "-c", "user.name=t", "-c", "user.email=t@t.t", "commit-tree", tree, "-m", "rewritten"
    ).stdout.strip()
    _git(bare, "update-ref", f"refs/heads/{default}", new)
    return new


def _since_commit(log: Path) -> str | None:
    """The --since-commit value the stub trufflehog was given, or None when it ran without one."""
    words = log.read_text().split()
    return words[words.index("--since-commit") + 1] if "--since-commit" in words else None


def _new_branch_scan(
    tmp_path: Path, repo: Path, url: str, tip: str
) -> tuple[subprocess.CompletedProcess[str], str | None]:
    """Push a brand-new `feat` (remote side all-zeros) by `url`; return the hook result and its scan base."""
    log = tmp_path / "th.log"
    r = _run(
        repo,
        _stub_bin(tmp_path, trufflehog_log=log),
        "origin",
        url,
        _line("refs/heads/feat", tip, "refs/heads/feat"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    return r, _since_commit(log)


def test_rewritten_remote_default_is_not_confirmed_and_the_new_branch_is_scanned_whole(tmp_path: Path) -> None:
    """Red on the unchanged hook: the stale tracking tip T became the --since-commit base and no NOTE was printed."""
    repo, t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    bare = tmp_path / "origin.git"
    _rewrite_default(bare)  # the clone has not fetched: refs/remotes/origin/master still names T
    assert _git(repo, "rev-parse", "refs/remotes/origin/master").stdout.strip() == t
    r, base = _new_branch_scan(tmp_path, repo, str(bare), tip)
    assert base is None, f"stale tracking tip used as the scan base: {base}"
    assert NOTE_TIP in r.stdout
    assert "git fetch origin" in r.stdout
    assert str(bare) not in r.stdout + r.stderr, "the push url (it can carry credentials) must never be printed"


def test_control_remote_default_equal_to_the_tracking_tip_keeps_it_as_the_base(tmp_path: Path) -> None:
    """Control: the remote, asked now, names T itself: base T, no NOTE (passes before and after)."""
    repo, t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    r, base = _new_branch_scan(tmp_path, repo, str(tmp_path / "origin.git"), tip)
    assert base == t
    assert NOTE_TIP not in r.stdout


def test_control_remote_default_that_descends_from_the_tracking_tip_keeps_it_as_the_base(tmp_path: Path) -> None:
    """Control: the remote moved ahead (R descends from T) and this clone has R via another ref: base T, no NOTE."""
    repo, t = _make_repo(tmp_path, "origin", "master", set_head=True)
    bare = tmp_path / "origin.git"
    _git(repo, "checkout", "-q", "-b", "other")
    (repo / "r.txt").write_text("r\n")
    _git(repo, "add", "r.txt")
    _git(repo, "commit", "-qm", "ahead")
    _git(repo, "push", "-q", str(bare), "other:master")
    _git(repo, "update-ref", "refs/remotes/origin/master", t)  # as if never fetched since
    tip = _feat_commit(repo)
    r, base = _new_branch_scan(tmp_path, repo, str(bare), tip)
    assert base == t
    assert NOTE_TIP not in r.stdout


def test_remote_default_that_this_clone_has_but_that_does_not_descend_from_the_tracking_tip_is_not_confirmed(
    tmp_path: Path,
) -> None:
    """R is a commit of this clone (cat-file succeeds) but T is not its ancestor: the ancestor check alone refuses."""
    repo, t = _make_repo(tmp_path, "origin", "master", set_head=True)
    bare = tmp_path / "origin.git"
    tree = _git(repo, "rev-parse", "HEAD^{tree}").stdout.strip()
    side = _git(repo, "commit-tree", tree, "-m", "side").stdout.strip()
    _git(repo, "branch", "side", side)
    _git(repo, "push", "-q", "--force", str(bare), "side:master")
    _git(repo, "update-ref", "refs/remotes/origin/master", t)
    tip = _feat_commit(repo)
    r, base = _new_branch_scan(tmp_path, repo, str(bare), tip)
    assert base is None
    assert NOTE_TIP in r.stdout


def test_unreachable_push_url_is_not_confirmed_and_the_new_branch_is_scanned_whole(tmp_path: Path) -> None:
    """Red on the unchanged hook: the tracking tip was used without asking anyone."""
    repo, _t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    gone = tmp_path / "gone.git"
    # TRDD-Y0Z9RUCU: the fetch url IS the unreachable push url, so the local HEAD stays trusted (default master is
    # known) and only the tracking-tip confirmation fails; with a differing fetch url the default would be unknown.
    _git(repo, "remote", "set-url", "origin", str(gone))
    r, base = _new_branch_scan(tmp_path, repo, str(gone), tip)
    assert base is None
    assert NOTE_TIP in r.stdout
    assert "git fetch origin" in r.stdout
    assert str(gone) not in r.stdout + r.stderr


def test_the_tip_is_confirmed_on_the_push_url_not_on_the_fetch_url(tmp_path: Path) -> None:
    """Red on the unchanged hook: remote.origin.url still holds T, but the push goes to a pushurl whose default
    branch was rewritten; git hands the hook that pushurl as $2 and it is the one to ask."""
    repo, _t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    push_target = tmp_path / "pushtarget.git"
    _git(tmp_path, "clone", "-q", "--bare", str(tmp_path / "origin.git"), str(push_target))
    _rewrite_default(push_target)
    _git(repo, "config", "remote.origin.pushurl", str(push_target))
    r, base = _new_branch_scan(tmp_path, repo, str(push_target), tip)
    assert base is None
    assert NOTE_TIP in r.stdout
    assert str(push_target) not in r.stdout + r.stderr


@pytest.mark.parametrize("rewritten", [False, True], ids=["confirmed", "unconfirmed"])
def test_two_new_branches_in_one_push_ask_the_remote_once(tmp_path: Path, rewritten: bool) -> None:
    """Red on the unchanged hook (it never asked): one ls-remote per hook run, whatever the answer."""
    repo, _t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    _git(repo, "branch", "feat2", tip)
    if rewritten:
        _rewrite_default(tmp_path / "origin.git")
    calls = tmp_path / "ls-remote.log"
    binp = _stub_bin(tmp_path)
    (binp / "git").unlink()
    git_real = shutil.which("git")
    assert git_real
    wrapper = binp / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        "cat >/dev/null\n"
        f'for a in "$@"; do [ "$a" = ls-remote ] && echo ls-remote >> "{calls}"; done\n'
        f'exec "{git_real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    r = _run(
        repo,
        binp,
        "origin",
        str(tmp_path / "origin.git"),
        _line("refs/heads/feat", tip, "refs/heads/feat"),
        _line("refs/heads/feat2", tip, "refs/heads/feat2"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.stdout.count("Scanning '") == 2
    asked = len(calls.read_text().splitlines()) if calls.exists() else 0
    assert asked == 1, f"the remote was asked {asked} times"


@pytest.mark.parametrize(
    "answer",
    ["ab" * 20, "not-a-hex-id", "ABCDEF" + "0" * 34, "", "ab" * 19],
    ids=["unknown-to-this-clone", "not-hex", "uppercase-hex", "empty", "too-short"],
)
def test_remote_answer_that_is_unknown_to_this_clone_or_malformed_is_not_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    """Only the ls-remote call is replaced (the seam _ls_remote_ref); the confirmation logic itself runs for real.

    Red on the unchanged hook (the tracking tip was returned without asking). A remote id that is not full
    lowercase hex, or a commit this clone lacks, never confirms the tip.
    """
    repo, _t = _make_repo(tmp_path, "origin", "master", set_head=True)
    hook = _load_hook_module()
    asked: list[tuple[str, str]] = []

    def fake(_repo: Path, target: str, ref: str) -> str:
        asked.append((target, ref))
        return answer

    monkeypatch.setattr(hook, "_ls_remote_ref", fake)
    url = str(tmp_path / "origin.git")
    assert hook._secret_scan_base(repo, ZERO, "master", "origin", url) is None
    assert asked == [(url, "refs/heads/master")], "the remote must be asked exactly once, for the default branch"


def test_remote_answer_naming_the_tracking_tip_through_the_seam_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Control for the seam tests: the same stubbed call answering T confirms it (base T)."""
    repo, t = _make_repo(tmp_path, "origin", "master", set_head=True)
    hook = _load_hook_module()
    asked: list[tuple[str, str]] = []

    def fake(_repo: Path, target: str, ref: str) -> str:
        asked.append((target, ref))
        return t

    monkeypatch.setattr(hook, "_ls_remote_ref", fake)
    url = str(tmp_path / "origin.git")
    # ubs:ignore -- reviewed: the base and t are git commit ids, not secrets (the name _secret_scan_base trips the rule)
    assert hook._secret_scan_base(repo, ZERO, "master", "origin", url) == t
    assert asked == [(url, "refs/heads/master")]


def test_push_url_with_credentials_is_asked_but_never_printed(tmp_path: Path) -> None:
    """The push url (here with fake credentials, unreachable) is the target of the confirmation and must never
    reach stdout or stderr: the NOTE names only the tracking ref and the remote NAME."""
    repo, _t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    url = "https://fake-token-for-tests@example.invalid/owner/repo.git"
    # TRDD-Y0Z9RUCU: fetch url = push url, so the local HEAD stays trusted and the default branch is known
    _git(repo, "remote", "set-url", "origin", url)
    r, base = _new_branch_scan(tmp_path, repo, url, tip)
    assert base is None
    assert NOTE_TIP in r.stdout
    out = r.stdout + r.stderr
    assert "fake-token-for-tests" not in out
    assert "example.invalid" not in out
    assert url not in out


# --- TRDD-XFDWU3M6: the push url ($2, and $1 on a push by URL) can carry credentials and is never printed ---------
# Fixtures carry the fake token as the url USER NAME only (never a user:password pair). 127.0.0.1:9 refuses at once,
# so an ls-remote on it fails fast and the hook sees an unreachable remote.
# LEAK_MARKER: the string whose absence from the hook output proves no url leaked (not a credential).
LEAK_MARKER = "fake-token-for-tests"
LEAK_MARKER_URL = f"https://{LEAK_MARKER}@127.0.0.1:9/owner/repo.git"
URL_HIDDEN = "<url hidden>"


def _assert_no_url_leak(r: subprocess.CompletedProcess[str]) -> None:
    out = r.stdout + r.stderr
    assert LEAK_MARKER not in out, out
    assert "127.0.0.1" not in out, out
    assert "owner/repo.git" not in out, out


def test_release_push_never_prints_the_push_url_and_prints_the_remote_name(tmp_path: Path) -> None:
    """Red on the unchanged hook (by assertion): "Pushing to: upstream (<url>)" printed the url on every release push."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        LEAK_MARKER_URL,
        *_publish_shape("trunk", new, old, "v1.0.1"),
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Pushing to: upstream\n" in r.stdout  # presence: the line exists, so the absence below is not vacuous
    _assert_no_url_leak(r)


def test_feature_push_by_url_never_prints_the_url_and_hides_it(tmp_path: Path) -> None:
    """$1 and $2 are the credentialed url. Red on the unchanged hook (by assertion): the scan line, the "Default
    branch of <remote>" line and "git remote set-head <remote>" printed $1."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True)
    r = _run(
        repo, _stub_bin(tmp_path), LEAK_MARKER_URL, LEAK_MARKER_URL, _line("refs/heads/feat", head, "refs/heads/feat")
    )
    assert r.returncode != 0, r.stdout + r.stderr  # default branch unknown: gated as a release, no publish.py
    assert f"Scanning 'feat' -> {URL_HIDDEN}/feat" in r.stdout
    # TRDD-Y0Z9RUCU: the remote is a url, so the local HEAD is not trusted and set-head would not help
    assert f"Default branch of '{URL_HIDDEN}' is unknown (the push url could not be asked" in r.stdout
    assert "set-head" not in r.stdout
    _assert_no_url_leak(r)


def test_release_push_by_url_matching_no_remote_is_blocked_without_the_url(tmp_path: Path) -> None:
    """Red on the unchanged hook (by assertion): the BLOCKED box printed "({url})." """
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=True)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        LEAK_MARKER_URL,
        LEAK_MARKER_URL,
        _line("refs/tags/v1", head, "refs/tags/v1"),
    )
    assert r.returncode != 0, r.stdout + r.stderr
    assert "matches no configured remote" in r.stdout
    assert URL_HIDDEN in r.stdout
    _assert_no_url_leak(r)


def test_unreachable_token_url_as_dollar_two_on_a_new_branch_never_reaches_the_output(tmp_path: Path) -> None:
    """The remote is asked for the tracking tip, fails, and the NOTE is printed: no url in any output."""
    repo, _t = _make_repo(tmp_path, "origin", "master", set_head=True)
    tip = _feat_commit(repo)
    # TRDD-Y0Z9RUCU: fetch url = push url, so the local HEAD stays trusted and the default branch is known
    _git(repo, "remote", "set-url", "origin", LEAK_MARKER_URL)
    r, base = _new_branch_scan(tmp_path, repo, LEAK_MARKER_URL, tip)
    assert base is None
    assert NOTE_TIP in r.stdout
    _assert_no_url_leak(r)


@pytest.mark.parametrize("name", ["we@ird", "we:ird"], ids=["at-sign", "colon"])
def test_configured_remote_whose_name_has_a_colon_or_an_at_sign_is_hidden(tmp_path: Path, name: str) -> None:
    """A configured name shaped like a url or an scp address is never printed, even though it is configured."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    gone = str(tmp_path / "gone.git")
    _git(repo, "config", f"remote.{name}.url", gone)
    assert _git(repo, "config", "--get", f"remote.{name}.url").stdout.strip() == gone
    r = _run(
        repo,
        _stub_bin(tmp_path, ssh_log=tmp_path / "ssh.log"),
        name,
        gone,
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert f"Scanning 'feat' -> {URL_HIDDEN}/feat" in r.stdout, r.stdout + r.stderr
    assert name not in r.stdout + r.stderr


def test_configured_remote_name_is_printed_as_is_on_the_scan_and_unknown_default_lines(tmp_path: Path) -> None:
    """Control: a plain configured name stays readable, so the url-hiding is not a blanket blackout."""
    repo, head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    _git(repo, "remote", "set-url", "upstream", str(tmp_path / "gone.git"))
    # a recent git creates refs/remotes/<remote>/HEAD on fetch: drop it so the default branch is really unknown
    subprocess.run(
        ["git", "symbolic-ref", "--delete", "refs/remotes/upstream/HEAD"], cwd=str(repo), capture_output=True
    )
    r = _run(
        repo,
        _stub_bin(tmp_path),
        "upstream",
        str(tmp_path / "gone.git"),
        _line("refs/heads/feat", head, "refs/heads/feat"),
    )
    assert "Default branch of 'upstream' is unknown" in r.stdout, r.stdout + r.stderr
    assert "git remote set-head upstream --auto" in r.stdout
    assert "Scanning 'feat' -> upstream/feat" in r.stdout
    assert URL_HIDDEN not in r.stdout


def _stub_run(returncode: int) -> object:
    def fake(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args=[], returncode=returncode, stdout="x\n", stderr="")

    return fake


@pytest.mark.parametrize(
    ("remote", "git_knows_it", "expected"),
    [
        ("origin", True, "origin"),
        ("origin", False, URL_HIDDEN),
        ("we@ird", True, URL_HIDDEN),
        ("we:ird", True, URL_HIDDEN),
        (LEAK_MARKER_URL, True, URL_HIDDEN),
        ("up\x1b[31mstream", True, URL_HIDDEN),  # Cc: a terminal escape
        ("up\N{RIGHT-TO-LEFT OVERRIDE}stream", True, URL_HIDDEN),  # Cf: a bidi override
        ("", True, URL_HIDDEN),
        ("<unknown>", False, URL_HIDDEN),
    ],
    ids=["configured", "not-configured", "at-sign", "colon", "url", "escape", "bidi", "empty", "unknown"],
)
def test_display_target_prints_only_a_configured_plain_name(
    monkeypatch: pytest.MonkeyPatch, remote: str, git_knows_it: bool, expected: str
) -> None:
    """The git answer is stubbed, so each rule (name shape, character class) is tested apart from git itself."""
    hook = _load_hook_module()
    monkeypatch.setattr(hook.subprocess, "run", _stub_run(0 if git_knows_it else 1))
    assert hook._display_target(remote) == expected


def test_display_target_fails_safe_on_any_error_and_asks_git_once_per_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()
    calls: list[object] = []

    def boom(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(1)
        raise OSError("no git")

    monkeypatch.setattr(hook.subprocess, "run", boom)
    assert hook._display_target("origin") == URL_HIDDEN
    assert hook._display_target("origin") == URL_HIDDEN
    assert len(calls) == 1, "the answer is computed once per hook run"


def test_display_target_asks_the_real_git_for_the_url_key_of_that_remote(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo, _head = _make_repo(tmp_path, "upstream", "trunk", set_head=False)
    monkeypatch.chdir(repo)
    hook = _load_hook_module()
    assert hook._display_target("upstream") == "upstream"
    assert hook._display_target("ghost") == URL_HIDDEN


@pytest.mark.parametrize("url", ["", "<unknown>"], ids=["empty", "unknown"])
def test_no_push_url_asks_nobody_and_the_tracking_tip_is_unconfirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], url: str
) -> None:
    """TRDD-S17CN875 NEXT ACTION 1 and 3. Red on the unchanged hook: it fell back to asking the remote NAME (which
    reads the FETCH url) and returned the tracking tip T when that answered T."""
    repo, t = _make_repo(tmp_path, "origin", "master", set_head=True)
    hook = _load_hook_module()
    asked: list[tuple[str, str]] = []

    def fake(_repo: Path, target: str, ref: str) -> str:
        asked.append((target, ref))
        return t  # a stale fetch mirror that "confirms" the old tip

    monkeypatch.setattr(hook, "_ls_remote_ref", fake)
    assert hook._secret_scan_base(repo, ZERO, "master", "origin", url) is None
    assert asked == [], "with no push url the remote is not asked at all"
    out = capsys.readouterr().out
    assert "no push url given" in out


# --- TRDD-XFDWU3M6 NEXT ACTION 1: a printed remote name is shown only when it is plain (allowlist) -----------------
# A hand-edited remote name can hold any text. Only a configured name made of letters, digits, dot, underscore, slash
# and hyphen is printed; every other name is replaced by the fixed text and never reaches stdout or stderr.
REMOTE_NAME_CASES = [
    pytest.param("we:ird", URL_HIDDEN, id="colon"),
    pytest.param("we@ird", URL_HIDDEN, id="at-sign"),
    pytest.param("up\N{RIGHT-TO-LEFT OVERRIDE}stream", URL_HIDDEN, id="bidi"),
    pytest.param("my.fork-1", "my.fork-1", id="plain"),
]


def _named_release_push(tmp_path: Path, name: str, key: str = "url") -> subprocess.CompletedProcess[str]:
    """A bumped release push BY NAME to a remote configured only through `remote.<name>.<key>` (the bare repo)."""
    repo, old = _make_repo(tmp_path, "upstream", "trunk", set_head=True, version="1.0.0")
    new = _bump_commit(repo, "1.0.1")
    _stub_validate(repo)
    bare = str(tmp_path / "upstream.git")
    _git(repo, "config", f"remote.{name}.{key}", bare)
    return _run(
        repo,
        # `we:ird` reads as an ssh address: the failing ssh stub keeps the test off the network
        _stub_bin(tmp_path, publish_ancestor=True, ssh_log=tmp_path / "ssh.log"),
        name,
        bare,
        *_publish_shape("trunk", new, old, "v1.0.1"),
    )


@pytest.mark.parametrize(("name", "shown"), REMOTE_NAME_CASES)
def test_allowlist_remote_name_on_pushing_to_and_version_bump_ok(tmp_path: Path, name: str, shown: str) -> None:
    r = _named_release_push(tmp_path, name)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"Pushing to: {shown}\n" in r.stdout, r.stdout
    assert f"(via {shown}/trunk)" in r.stdout, r.stdout
    if shown == URL_HIDDEN:
        assert name not in r.stdout + r.stderr


@pytest.mark.parametrize(("name", "shown"), REMOTE_NAME_CASES)
def test_allowlist_remote_name_in_the_bump_block_messages(tmp_path: Path, name: str, shown: str) -> None:
    """The bump headlines and detail lines that name the remote: unreadable tags, a tip missing from the clone."""
    repo, _base = _make_repo(tmp_path, "upstream", "master", set_head=True)
    new = _commit_plugin_json(repo, "1.0.0")
    _stub_validate(repo)
    gone = str(tmp_path / "gone.git")
    _git(repo, "config", f"remote.{name}.url", gone)
    binp = _stub_bin(tmp_path, publish_ancestor=True, ssh_log=tmp_path / "ssh.log")
    first = _run(repo, binp, name, gone, _line("HEAD", new, "refs/heads/master"))
    _expect_bump_block(first, "cannot read the remote tags")
    assert f"push URL of {shown} failed" in first.stdout, first.stdout
    missing = _run(repo, binp, name, gone, _line("HEAD", new, "refs/heads/master", "ab" * 20))
    _expect_bump_block(missing, "is not in this clone")
    assert f"the remote tip of {shown}/master" in missing.stdout, missing.stdout
    assert f"Run: git fetch {shown}\n" in missing.stdout, missing.stdout
    if shown == URL_HIDDEN:
        assert name not in first.stdout + first.stderr + missing.stdout + missing.stderr


@pytest.mark.parametrize("key", ["url", "pushurl"])
def test_remote_configured_by_url_or_pushurl_only_shows_its_name(tmp_path: Path, key: str) -> None:
    """NEXT ACTION 1: a pushurl-only remote (no remote.<name>.url) is configured too, so its plain name is shown."""
    r = _named_release_push(tmp_path, "pushonly", key)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "Pushing to: pushonly\n" in r.stdout, r.stdout
    assert URL_HIDDEN not in r.stdout


def test_first_push_by_name_to_an_unreachable_url_prints_the_name_and_never_the_url(tmp_path: Path) -> None:
    """NEXT ACTION 2: a release first push BY NAME whose remote url is the unreachable token url. The headline
    names only the remote; the url, its token, its host and its path appear nowhere.

    This is not red-then-green: the message already printed only the name. Its teeth are one mutation (the url put
    into the message), run once by hand and shown to fail; it is not part of the suite."""
    repo, _base = _make_repo(tmp_path, "upstream", "master", set_head=True)
    new = _commit_plugin_json(repo, "1.0.0")
    _stub_validate(repo)
    _git(repo, "remote", "set-url", "upstream", LEAK_MARKER_URL)
    r = _run(
        repo,
        _stub_bin(tmp_path, publish_ancestor=True),
        "upstream",
        LEAK_MARKER_URL,
        _line("HEAD", new, "refs/heads/master"),
    )
    _expect_bump_block(r, "cannot read the remote tags")
    assert "push URL of upstream failed" in r.stdout, r.stdout
    _assert_no_url_leak(r)


def test_empty_push_url_on_a_release_first_push_blocks_and_asks_no_remote(tmp_path: Path) -> None:
    """TRDD-1J20UUBT: with an empty $2 the tags used to be read from the remote NAME (the fetch url, here a bare repo
    that answers). Now nobody is asked and the first push blocks."""
    repo, _base = _make_repo(tmp_path, "upstream", "master", set_head=True)
    new = _commit_plugin_json(repo, "1.0.0")
    _stub_validate(repo)
    binp = _stub_bin(tmp_path, publish_ancestor=True)
    asked = tmp_path / "ls_remote.log"
    git_real = shutil.which("git")
    assert git_real
    (binp / "git").unlink()
    wrapper = binp / "git"
    wrapper.write_text(f'#!/bin/sh\n[ "$1" = ls-remote ] && echo "$@" >> "{asked}"\nexec "{git_real}" "$@"\n')
    wrapper.chmod(0o755)
    r = _run(repo, binp, "upstream", "", _line("HEAD", new, "refs/heads/master"))
    _expect_bump_block(r, "cannot read the remote tags")
    assert not asked.exists(), "with no push url nobody is asked: " + (asked.read_text() if asked.exists() else "")


# --- TRDD-Y0Z9RUCU: the default branch is read from the PUSH side, never from a fetch-side mirror --------------------
# WHY: refs/remotes/<name>/HEAD records what the FETCH url said at the last fetch, and `git ls-remote <name>` reads the
# fetch url too. When a separate push url is set, the fetch side can be a stale mirror with another default branch, so
# the push would be classified against the wrong branch. git hands the hook the push url as $2.
# Seam used by every test below to tell the feature path from the release path: the hook's own stdout line
# "Feature-branch push — secret scan" header (the stub trufflehog on PATH exits 0) versus DIRECT ("Direct push not allowed", printed by the
# release gate), and the "Default branch of ... is unknown" line for the unknown case.
def _log_ls_remote(binp: Path, log: Path) -> None:
    """Replace the git symlink of `binp` by a wrapper that records every `ls-remote` call, then runs real git.
    `ls-remote` is looked for in ANY argument position, so a `git -c <bound> ls-remote ...` call is seen too."""
    git_real = shutil.which("git")
    assert git_real
    (binp / "git").unlink()
    wrapper = binp / "git"
    wrapper.write_text(
        f'#!/bin/sh\nfor a in "$@"; do\n  [ "$a" = ls-remote ] && echo "$@" >> "{log}"\ndone\nexec "{git_real}" "$@"\n'
    )
    wrapper.chmod(0o755)


def _two_sided_repo(tmp_path: Path, *, set_head: bool = True) -> tuple[Path, str, Path]:
    """Fetch side `origin.git` (HEAD develop; tracked as refs/remotes/origin/HEAD when `set_head`) and a push side whose HEAD is trunk."""
    repo, head = _make_repo(tmp_path, "origin", "develop", set_head=set_head)
    if not set_head:
        # git 2.48+ creates refs/remotes/<name>/HEAD on the first fetch (remote.<name>.followRemoteHEAD); drop it
        # so the "no local HEAD" case really has none.
        _git(repo, "symbolic-ref", "--delete", "refs/remotes/origin/HEAD")
    push = tmp_path / "push.git"
    subprocess.run(
        ["git", "init", "-q", "--bare", "-b", "trunk", str(push)], check=True, capture_output=True, timeout=60
    )
    _git(repo, "push", "-q", str(push), f"{head}:refs/heads/trunk")
    _git(repo, "config", "remote.origin.pushurl", str(push))
    return repo, head, push


def test_push_url_default_branch_is_release_even_when_the_fetch_side_names_another(tmp_path: Path) -> None:
    """Red on the unchanged hook: it trusted refs/remotes/origin/HEAD (develop) and called a push to trunk a feature push.

    Observable: the release gate prints DIRECT ("Direct push not allowed"); a feature push prints "Feature-branch push — secret scan"
    (stub trufflehog on PATH exits 0), and the default-branch-unknown line must be absent (trunk was KNOWN, from $2)."""
    repo, head, push = _two_sided_repo(tmp_path)
    r = _run(repo, _stub_bin(tmp_path), "origin", str(push), _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "is unknown" not in r.stdout
    assert "Feature-branch push — secret scan" not in r.stdout


def test_push_url_default_branch_is_release_with_no_local_head_at_all(tmp_path: Path) -> None:
    """Red on the unchanged hook: with no refs/remotes/origin/HEAD it asked the remote NAME (the fetch url), got
    develop, and called a push to trunk a feature push. Now it asks $2, gets trunk, and gates a release."""
    repo, head, push = _two_sided_repo(tmp_path, set_head=False)
    premise = subprocess.run(
        ["git", "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], cwd=str(repo), capture_output=True, timeout=60
    )
    assert premise.returncode != 0, "premise: no local refs/remotes/origin/HEAD"
    binp = _stub_bin(tmp_path)
    r = _run(repo, binp, "origin", str(push), _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "is unknown" not in r.stdout
    assert "Feature-branch push — secret scan" not in r.stdout
    feature = _run(repo, binp, "origin", str(push), _line("refs/heads/feat", head, "refs/heads/develop"))
    assert feature.returncode == 0, feature.stdout + feature.stderr
    assert "Feature-branch push — secret scan" in feature.stdout


def test_fetch_side_default_branch_is_a_feature_push_when_the_push_side_names_another(tmp_path: Path) -> None:
    """Red on the unchanged hook: it gated develop (the fetch-side default) although the push side's default is trunk."""
    repo, head, push = _two_sided_repo(tmp_path)
    r = _run(repo, _stub_bin(tmp_path), "origin", str(push), _line("refs/heads/feat", head, "refs/heads/develop"))
    assert r.returncode == 0, r.stdout + r.stderr
    assert DIRECT not in r.stdout
    assert "Feature-branch push — secret scan" in r.stdout


def test_unreachable_push_url_leaves_the_default_unknown_and_does_not_advise_set_head(tmp_path: Path) -> None:
    """The push url differs from the fetch url and cannot be asked: unknown, every branch is gated, and the NOTE says the
    push url could not be asked (no `git remote set-head`, which would not help: the local HEAD is not trusted)."""
    repo, head, _push = _two_sided_repo(tmp_path)
    gone = str(tmp_path / "gone.git")
    _git(repo, "config", "remote.origin.pushurl", gone)
    r = _run(repo, _stub_bin(tmp_path), "origin", gone, _line("refs/heads/feat", head, "refs/heads/feat"))
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "Default branch of 'origin' is unknown (the push url could not be asked" in r.stdout
    assert "Push through scripts/publish.py, or retry when the push url answers." in r.stdout
    assert "set-head" not in r.stdout
    assert gone not in r.stdout + r.stderr


def test_equal_fetch_and_push_urls_trust_the_local_head_and_ask_nobody(tmp_path: Path) -> None:
    """control: with no pushurl, $2 equals `git remote get-url origin`, so the local HEAD (trunk) is used. The url is
    unreachable, so an ask would answer nothing (unknown means release): a feature push proves no ask was needed."""
    repo, head = _make_repo(tmp_path, "origin", "trunk", set_head=True)
    gone = str(tmp_path / "gone.git")
    _git(repo, "remote", "set-url", "origin", gone)
    binp = _stub_bin(tmp_path)
    asked = tmp_path / "ls_remote.log"
    _log_ls_remote(binp, asked)
    feature = _run(repo, binp, "origin", gone, _line("refs/heads/feat", head, "refs/heads/feat"))
    assert feature.returncode == 0, feature.stdout + feature.stderr
    assert "Feature-branch push — secret scan" in feature.stdout
    assert "is unknown" not in feature.stdout
    release = _run(repo, binp, "origin", gone, _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert release.returncode != 0, release.stdout + release.stderr
    assert DIRECT in release.stdout
    # the new-branch tip confirmation may ask the push url (no --symref); the DEFAULT-branch ask uses --symref
    assert not asked.exists() or "--symref" not in asked.read_text(), "the local HEAD is trusted: " + asked.read_text()


def test_insteadof_rewritten_url_equal_to_get_url_trusts_the_local_head(tmp_path: Path) -> None:
    """control: url.<base>.insteadOf rewrites both `git remote get-url` and $2, so they stay equal and the local HEAD is used.
    The rewritten url points nowhere, so an ask would fail (unknown = release): a feature push proves no ask happened."""
    repo, head = _make_repo(tmp_path, "origin", "trunk", set_head=True)
    _git(repo, "config", f"url.file://{tmp_path}/nowhere/.insteadOf", "alias:")
    _git(repo, "remote", "set-url", "origin", "alias:origin.git")
    rewritten = _git(repo, "remote", "get-url", "origin").stdout.strip()
    assert rewritten == f"file://{tmp_path}/nowhere/origin.git"
    binp = _stub_bin(tmp_path)
    asked = tmp_path / "ls_remote.log"
    _log_ls_remote(binp, asked)
    feature = _run(repo, binp, "origin", rewritten, _line("refs/heads/feat", head, "refs/heads/feat"))
    assert feature.returncode == 0, feature.stdout + feature.stderr
    assert "Feature-branch push — secret scan" in feature.stdout
    release = _run(repo, binp, "origin", rewritten, _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert release.returncode != 0, release.stdout + release.stderr
    assert DIRECT in release.stdout
    # the new-branch tip confirmation may ask the push url (no --symref); the DEFAULT-branch ask uses --symref
    assert not asked.exists() or "--symref" not in asked.read_text()


@pytest.mark.parametrize("url", ["", "<unknown>", "-oBad", None], ids=["empty", "unknown", "dash-led", "omitted"])
def test_no_usable_push_url_leaves_the_default_branch_unknown_and_asks_nobody(tmp_path: Path, url: str | None) -> None:
    """Red on the unchanged hook: it fell back to refs/remotes/origin/HEAD (or the remote name), so `feat` was a feature push."""
    repo, head = _make_repo(tmp_path, "origin", "master", set_head=True)
    binp = _stub_bin(tmp_path)
    asked = tmp_path / "ls_remote.log"
    _log_ls_remote(binp, asked)
    stdin_line = _line("refs/heads/feat", head, "refs/heads/feat")
    if url is None:
        # git always passes $2; with $1 only the hook is run the way a by-hand call would run it
        r = subprocess.run(
            [sys.executable, str(CPV_HOOK), "origin"],
            cwd=str(repo),
            input=f"{stdin_line}\n",
            env=_env(binp),
            timeout=60,
            capture_output=True,
            text=True,
        )
    else:
        r = _run(repo, binp, "origin", url, stdin_line)
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "Feature-branch push — secret scan" not in r.stdout
    assert "Default branch of 'origin' is unknown (the push url could not be asked" in r.stdout
    assert "set-head" not in r.stdout
    assert not asked.exists(), "with no usable push url nobody is asked: " + (
        asked.read_text() if asked.exists() else ""
    )


def test_a_dash_led_remote_name_never_speaks_for_the_push_side(tmp_path: Path) -> None:
    """TRDD-Y0Z9RUCU: `git remote get-url -x` reads the name as an option, so the local HEAD of such a remote
    cannot be checked against $2. It must not be trusted: $2 is asked, and its default (trunk) is a release.

    The remote is configured with url == $2 and its local HEAD says develop, so trusting it would class the push
    to trunk as a feature push."""
    repo, head, push = _two_sided_repo(tmp_path)
    _git(repo, "config", "remote.-x.url", str(push))
    _git(repo, "update-ref", "refs/remotes/-x/develop", head)
    _git(repo, "symbolic-ref", "refs/remotes/-x/HEAD", "refs/remotes/-x/develop")
    binp = _stub_bin(tmp_path)
    r = _run(repo, binp, "-x", str(push), _line("refs/heads/feat", head, "refs/heads/trunk"))
    assert r.returncode != 0, r.stdout + r.stderr
    assert DIRECT in r.stdout
    assert "Feature-branch push — secret scan" not in r.stdout
    feature = _run(repo, binp, "-x", str(push), _line("refs/heads/feat", head, "refs/heads/feat"))
    assert feature.returncode == 0, feature.stdout + feature.stderr
    assert "Feature-branch push — secret scan" in feature.stdout
