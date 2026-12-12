#!/usr/bin/env python3
"""Issue #323: a feature-branch push passed the pre-push hook on an EMPTY secret-scan range.

trufflehog printed "no commits in range" with base == head and exited 0, so the push went
out with nothing scanned. Reproduced mechanism: trufflehog gets the SHORT branch name and
resolves it like git does, where a tag of the same name wins over refs/heads/<name>; a tag
at an older commit made the scan head that commit, and trufflehog rewrites base to the
merge base, so base == head and the range is empty.

Both hooks must FAIL CLOSED:
* the hook counts the pushed commits itself; commits present + scanner reports "no commits
  in range" => BLOCKED (control: nothing new pushed => allowed with a NOTE);
* a branch name whose bare resolution is not the pushed commit (shadowed by a tag) is never
  handed to the scanner; another branch at the commit is used, else BLOCKED.

Both the generated POSIX-sh hook (gen_pre_push_hook) and CPV's own Python git-hooks/pre-push
are driven through the fixtures of test_issue_169_prepush_branch_aware.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

TESTS = Path(__file__).resolve().parent
if str(TESTS) not in sys.path:
    sys.path.insert(0, str(TESTS))

from test_issue_169_prepush_branch_aware import (  # noqa: E402
    _add_feature_commit,
    _git,
    _init_repo,
    _run_cpv,
    _run_generated,
    _stub_bin,
    _write_generated_hook,
)

_EMPTY_RANGE_LINE = (
    "2026-12-09T00:00:00+00:00\tinfo-0\ttrufflehog\tno commits in range\t"
    "{\"base\": \"x\", \"head\": \"x\"}"
)


def _stub_trufflehog(binp: Path, log: Path, *, empty_range: bool) -> None:
    """A trufflehog stub: logs its --branch value; optionally prints the empty-range line; exits 0."""
    say = f"echo \"{_EMPTY_RANGE_LINE}\" >&2\n" if empty_range else ""
    stub = binp / "trufflehog"
    stub.write_text(
        "#!/bin/sh\n"
        "prev=\"\"\n"
        "for a in \"$@\"; do\n"
        f"  [ \"$prev\" = \"--branch\" ] && echo \"$a\" >> \"{log}\"\n"
        "  prev=\"$a\"\n"
        "done\n"
        f"{say}"
        "exit 0\n"
    )
    stub.chmod(0o755)


def _scanned(log: Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def _line(local_sha: str, remote_sha: str, ref: str = "refs/heads/feat") -> str:
    return f"{ref} {local_sha} {ref} {remote_sha}\n"


@pytest.fixture(params=["generated", "cpv"])
def hook(request: pytest.FixtureRequest):
    """Run either hook with the same (repo, binp, stdin) signature."""
    kind = request.param

    def run(repo: Path, binp: Path, stdin: str):
        if kind == "generated":
            _write_generated_hook(repo)
            return _run_generated(repo, binp, stdin)
        return _run_cpv(repo, binp, stdin)

    return run


def test_empty_scanner_range_with_pushed_commits_is_blocked(tmp_path: Path, hook) -> None:
    repo, base = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    log = tmp_path / "branch.log"
    _stub_trufflehog(binp, log, empty_range=True)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    r = hook(repo, binp, _line(tip, base))
    assert _scanned(log) == ["feat"], r.stdout + r.stderr
    assert r.returncode != 0, "an empty scanner range over pushed commits must fail closed"
    assert "covered no commit" in (r.stdout + r.stderr)


def test_empty_scanner_range_with_nothing_new_is_allowed(tmp_path: Path, hook) -> None:
    """Control: the same stub output, but the push sends no commit past the scan start."""
    repo, base = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    log = tmp_path / "branch.log"
    _stub_trufflehog(binp, log, empty_range=True)
    r = hook(repo, binp, _line(base, base))
    assert r.returncode == 0, r.stdout + r.stderr
    assert "sends no commit past the scan start" in (r.stdout + r.stderr)


def test_clean_scan_with_pushed_commits_is_allowed(tmp_path: Path, hook) -> None:
    """Control: commits pushed, the scanner reports no empty range => allowed."""
    repo, base = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    log = tmp_path / "branch.log"
    _stub_trufflehog(binp, log, empty_range=False)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    r = hook(repo, binp, _line(tip, base))
    assert r.returncode == 0, r.stdout + r.stderr
    assert _scanned(log) == ["feat"]


def test_branch_name_shadowed_by_a_tag_is_never_scanned(tmp_path: Path, hook) -> None:
    """A tag `feat` at the old base shadows branch feat: the name must not reach the scanner."""
    repo, base = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    log = tmp_path / "branch.log"
    _stub_trufflehog(binp, log, empty_range=False)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    _git(repo, "tag", "feat", base)
    r = hook(repo, binp, _line(tip, base))
    assert "feat" not in _scanned(log), "a shadowed name would make the scan head the tagged commit"
    assert r.returncode != 0, r.stdout + r.stderr


def test_shadowed_name_falls_back_to_an_unshadowed_branch_at_the_commit(tmp_path: Path) -> None:
    """Generated hook: (a) refuses the shadowed `feat`, (b) scans another branch whose tip is the commit."""
    repo, base = _init_repo(tmp_path)
    binp = _stub_bin(tmp_path, trufflehog_exit=0)
    log = tmp_path / "branch.log"
    _stub_trufflehog(binp, log, empty_range=False)
    tip = _add_feature_commit(repo, "code.py", "print(1)\n")
    _git(repo, "tag", "feat", base)
    _git(repo, "branch", "feat-copy", tip)
    _write_generated_hook(repo)
    r = _run_generated(repo, binp, _line(tip, base))
    assert r.returncode == 0, r.stdout + r.stderr
    assert _scanned(log) == ["feat-copy"]
