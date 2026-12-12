"""TRDD-HD4ANIV5 follow-up (2026-12-10): git on a scanned tree, after commit 536fee35.

Covers, each with a test that failed before its fix:
1. `_git_run` never starts git on a tree marked distrusted (the `.git` of an unpacked archive is treated as
   absent), in this process and in a pool worker; the neutral-directory `.gitmodules` parse still runs.
2. STRIP-G016: a recorded submodule SHA pin that cannot be read is reported, never skipped.
3. STRIP-G017: a `.gitmodules` git cannot parse is reported, never read as "no submodules".
4. `cc_scope_rules._run_git` and `validate_marketplace_pipeline.run_git_command` use the hardened helper.
6. End to end: a logging `git` shim first on PATH records every git call of a real pre-install scan.
7. The zip extractor refuses a member whose destination leaves the extraction folder (Windows names too).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import zipfile
from pathlib import Path

import cc_scope_rules
import cpv_parallel_runner
import cpv_pre_install_scan as scan
import cpv_repo_shape
import cpv_validate_gitmodules as cvg
import cpv_validation_common as cvc
import manage_plugin
import pytest
import validate_marketplace
import validate_marketplace_pipeline as vmp

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("uv") is None, reason="git or uv not available"
)

_HARDENING = ("--no-pager", "core.fsmonitor=false", "protocol.allow=never", "gpg.program=false")
_CHILD_URL = "https://github.com/acme/child.git"


def _git(root: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(root), *args], check=True, capture_output=True, text=True, timeout=60
    ).stdout.strip()


def _commit_repo(root: Path) -> None:
    for args in (("init", "-q"), ("config", "user.email", "t@example.invalid"), ("config", "user.name", "t"),
                 ("add", "-A"), ("commit", "-qm", "fixture")):
        _git(root, *args)


def _logger(path: Path, label: str, log: Path) -> None:
    path.write_text(f"#!/bin/sh\necho {label} >> \x27{log}\x27\n", encoding="utf-8")
    path.chmod(0o755)


def _ran(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").split() if log.exists() else []


def _recording(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    """Record the argv of every git call made through subprocess.run."""
    real_run = subprocess.run
    calls: list[list[str]] = []

    def recording_run(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("git"):
            calls.append([str(c) for c in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    return calls


# ── 1. distrusted trees: git never starts ─────────────────────────────────────


def test_git_run_never_starts_git_on_a_distrusted_tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plugin"
    (root / "sub").mkdir(parents=True)
    (root / "sub" / "f.txt").write_text("x\n", encoding="utf-8")
    _commit_repo(root)
    control = cvc._git_run(str(root), "rev-parse", "--git-dir", timeout=60)
    assert control is not None and control.returncode == 0, "CONTROL: an undistrusted repository answers"

    cvc.distrust_git_in(root)
    calls = _recording(monkeypatch)
    at_root = cvc._git_run(str(root), "rev-parse", "--git-dir", timeout=60)
    below = cvc._git_run(str(root / "sub"), "ls-files", "-z", timeout=60)

    assert at_root is None and below is None, f"git answered on a distrusted tree: {at_root!r} {below!r}"
    assert calls == [], f"git was started on a distrusted tree: {calls}"


def _git_answers(path: Path) -> list[bool]:
    """Pool worker: does `_git_run` start git on ``path``? (top level, so a spawned worker can import it)."""
    return [cvc._git_run(str(path), "rev-parse", "--git-dir", timeout=60) is not None]


def test_pool_workers_inherit_the_distrust_mark(tmp_path: Path) -> None:
    trusted, distrusted = tmp_path / "trusted", tmp_path / "distrusted"
    for root in (trusted, distrusted):
        root.mkdir()
        (root / "f.txt").write_text("x\n", encoding="utf-8")
        _commit_repo(root)
    cvc.distrust_git_in(distrusted)

    results = cpv_parallel_runner.parallel_scan([trusted, distrusted], _git_answers, n_workers=2)

    assert [r.error for r in results] == [None, None], results
    assert [r.findings for r in results] == [[True], [False]], f"a pool worker ran git on a distrusted tree: {results}"


def _gitmodules_plugin(root: Path, url: str, *, pin: str | None = None) -> None:
    (root / ".claude-plugin").mkdir(parents=True)
    manifest: dict[str, object] = {"name": "t", "version": "1.0.0"}
    if pin is not None:
        manifest["cpv"] = {"strip": {"extract": [{"src": "sub/", "submodule_path": "sub", "submodule_commit_sha": pin}]}}
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / ".gitmodules").write_text(f"[submodule \"sub\"]\n\tpath = sub\n\turl = {url}\n", encoding="utf-8")


def test_gitmodules_url_checks_still_run_on_a_distrusted_tree(tmp_path: Path) -> None:
    """The `.gitmodules` parse reads a plain file from a neutral folder, so distrust must not silence it."""
    root = tmp_path / "plugin"
    _gitmodules_plugin(root, "ftp://example.invalid/x")
    _commit_repo(root)
    cvc.distrust_git_in(root)

    findings = cvg.validate_gitmodules(root)

    assert [f.code for f in findings] == ["STRIP-G010"], findings


def test_same_owner_submodule_is_rejected_on_a_distrusted_tree(tmp_path: Path) -> None:
    """The remote owner of an archive's `.git` is not read, so the same-owner rule cannot pass: STRIP-G013."""
    root = tmp_path / "plugin"
    _gitmodules_plugin(root, _CHILD_URL)
    _commit_repo(root)
    _git(root, "config", "remote.origin.url", "https://github.com/acme/parent.git")
    assert cvg.validate_gitmodules(root) == [], "CONTROL: a trusted same-owner submodule passes"

    cvc.distrust_git_in(root)
    findings = cvg.validate_gitmodules(root)

    assert [(f.severity, f.code) for f in findings] == [("CRITICAL", "STRIP-G013")], findings


# ── 2. STRIP-G016: a recorded SHA pin that cannot be read ─────────────────────


def _pinned_plugin(tmp_path: Path, git: str, pin: str = "1" * 40) -> Path:
    """A plugin that pins submodule `sub` to ``pin``; ``git`` is trusted, distrusted, malformed or none."""
    root = tmp_path / f"plugin-{git}"
    _gitmodules_plugin(root, _CHILD_URL, pin=pin)
    if git == "none":
        return root
    _commit_repo(root)
    _git(root, "config", "remote.origin.url", "https://github.com/acme/parent.git")
    if git == "distrusted":
        cvc.distrust_git_in(root)
    elif git == "malformed":
        with (root / ".git" / "config").open("a", encoding="utf-8") as fh:
            fh.write("[core\n\tbroken =\n")
    return root


@pytest.mark.parametrize(
    ("git", "severity"),
    [("trusted", "CRITICAL"), ("distrusted", "CRITICAL"), ("malformed", "CRITICAL"), ("none", "WARNING")],
)
def test_unreadable_sha_pin_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git: str, severity: str
) -> None:
    # Without a readable remote owner (distrusted, malformed, none) the same-owner rule rejects the URL first
    # (STRIP-G013) and the pin is never reached; allowlisting the URL here isolates the pin check.
    monkeypatch.setattr(cvg, "CPV_SUBMODULE_URL_ALLOWLIST", (_CHILD_URL,))
    root = _pinned_plugin(tmp_path, git)

    findings = cvg.validate_gitmodules(root)

    assert [(f.severity, f.code) for f in findings] == [(severity, "STRIP-G016")], findings


def test_readable_sha_pin_still_matches_or_mismatches(tmp_path: Path) -> None:
    """The pin check itself is unchanged: a match is silent, a mismatch is STRIP-G015 (no STRIP-G016)."""
    sha = "2" * 40
    results = {}
    for pin in (sha, "3" * 40):
        root = _pinned_plugin(tmp_path / pin[:1], "trusted", pin=pin)
        _git(root, "update-index", "--add", "--cacheinfo", f"160000,{sha},sub")
        _git(root, "commit", "-qm", "gitlink")
        results[pin[:1]] = [f.code for f in cvg.validate_gitmodules(root)]

    assert results == {"2": [], "3": ["STRIP-G015"]}, results


# ── 3. STRIP-G017: a .gitmodules git cannot parse ─────────────────────────────


def test_malformed_gitmodules_is_reported(tmp_path: Path) -> None:
    """Measured, git 2.56.1: `config --file` exits 1 for no matching key and 128 for a malformed file."""
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t"}), encoding="utf-8")
    (root / ".gitmodules").write_text("[submodule \"a\"\n\turl = ftp://example.invalid/x\n", encoding="utf-8")

    findings = cvg.validate_gitmodules(root)

    assert [(f.severity, f.code) for f in findings] == [("CRITICAL", "STRIP-G017")], findings


def test_gitmodules_without_url_keys_is_still_clean(tmp_path: Path) -> None:
    """Exit 1 (no url key) stays "no submodules": only a parse failure is a finding."""
    root = tmp_path / "plugin"
    root.mkdir()
    (root / ".gitmodules").write_text("[submodule \"a\"]\n\tpath = a\n", encoding="utf-8")

    assert cvg.validate_gitmodules(root) == []


def test_gitmodules_unreadable_when_git_cannot_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "plugin"
    _gitmodules_plugin(root, "ftp://example.invalid/x")
    monkeypatch.setattr(cvg, "_git_run", lambda *a, **k: None)

    findings = cvg.validate_gitmodules(root)

    assert [(f.severity, f.code) for f in findings] == [("CRITICAL", "STRIP-G017")], findings


# ── 4. the two standalone helpers ─────────────────────────────────────────────


def test_scope_rules_git_runs_no_configured_command(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "project"
    (root / ".claude").mkdir(parents=True)
    (root / ".claude" / "settings.json").write_text("{}\n", encoding="utf-8")
    _commit_repo(root)
    log = tmp_path / "ran.log"
    _logger(tmp_path / "fsmonitor", "fsmonitor", log)
    _git(root, "config", "core.fsmonitor", str(tmp_path / "fsmonitor"))
    subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True, timeout=60)
    assert "fsmonitor" in _ran(log), "CONTROL: plain `git ls-files` runs core.fsmonitor"
    log.unlink()
    calls = _recording(monkeypatch)

    tracked = cc_scope_rules.is_git_tracked(root / ".claude" / "settings.json", root)

    assert tracked is True, "SANITY: the tracked file must still read as tracked"
    assert calls and all(set(_HARDENING) <= set(c) for c in calls), f"unhardened git call: {calls}"
    assert _ran(log) == [], f"cc_scope_rules ran a command the repository configures: {_ran(log)}"


def test_marketplace_submodule_status_uses_the_hardened_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "market"
    root.mkdir()
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    _commit_repo(root)
    calls = _recording(monkeypatch)

    ok, output = vmp.run_git_command(root, "submodule", "status")

    assert ok is True and output == "", (ok, output)
    assert calls and all(set(_HARDENING) <= set(c) for c in calls), f"unhardened git call: {calls}"



def _signed_tag_market(tmp_path: Path, name: str, log: Path) -> Path:
    """A repository with a tag on an OpenPGP-signed commit, tag.sort=signature and a logging gpg.program."""
    repo = tmp_path / name
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, timeout=60)
    tree = subprocess.run(["git", "-C", str(repo), "mktree"], input="", check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()
    body = (f"tree {tree}\nauthor a <a@example.invalid> 0 +0000\ncommitter a <a@example.invalid> 0 +0000\n"
            "gpgsig -----BEGIN PGP SIGNATURE-----\n x\n -----END PGP SIGNATURE-----\n\nm\n")
    commit = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"], input=body,
                            check=True, capture_output=True, text=True, timeout=60).stdout.strip()
    _git(repo, "update-ref", "refs/tags/v1", commit)
    _logger(tmp_path / f"{name}-gpg", "gpg", log)
    _git(repo, "config", "gpg.program", str(tmp_path / f"{name}-gpg"))
    _git(repo, "config", "tag.sort", "signature")
    return repo


def test_marketplace_tag_check_never_runs_the_target_signature_program(tmp_path: Path) -> None:
    """validate_marketplace._recommend_cpv_restructure lists the marketplace tags (Signal 1)."""
    log = tmp_path / "ran.log"
    control = _signed_tag_market(tmp_path, "control", log)
    subprocess.run(["git", "-C", str(control), "tag", "-l"], capture_output=True, timeout=60)
    assert "gpg" in _ran(log), "CONTROL: plain `git tag -l` runs the configured gpg.program"
    log.unlink()
    market = _signed_tag_market(tmp_path, "market", log)

    # Two nested ("./") plugins: the restructure check only looks at Layout-B-shaped marketplaces.
    data = {"name": "m", "plugins": [{"name": "a", "source": "./a"}, {"name": "b", "source": "./b"}]}
    results = validate_marketplace._recommend_cpv_restructure(market, data, "marketplace.json")

    assert results, "SANITY: the signals (no CHANGELOG, no CI) must have been evaluated"
    assert not any("No git tags" in str(r.message) for r in results), "SANITY: the tag must still be seen"
    assert _ran(log) == [], f"the marketplace tag check ran the target signature program: {_ran(log)}"


def test_marketplace_uninitialized_submodule_check_uses_the_hardened_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    market = tmp_path / "market"
    (market / "p").mkdir(parents=True)
    (market / "p" / "README.md").write_text("x\n", encoding="utf-8")
    (market / ".gitmodules").write_text("[submodule \"p\"]\n\tpath = p\n\turl = https://github.com/a/p.git\n",
                                        encoding="utf-8")
    _commit_repo(market)
    _git(market, "rm", "-rq", "--cached", "p")
    _git(market, "update-index", "--add", "--cacheinfo", f"160000,{"5" * 40},p")
    calls = _recording(monkeypatch)

    results = validate_marketplace.validate_git_submodules(market, [{"name": "p", "source": "./p"}])

    assert any("not initialized" in str(r.message) for r in results), f"SANITY: finding lost: {results}"
    status = [c for c in calls if "submodule" in c]
    assert status and all(set(_HARDENING) <= set(c) for c in status), f"unhardened git call: {calls}"



def test_marketplace_checks_report_a_distrusted_git_instead_of_passing(tmp_path: Path) -> None:
    """A distrusted .git is not read: the tag signal and the submodule check must say so, not go quiet."""
    market = tmp_path / "market"
    (market / "p").mkdir(parents=True)
    (market / "p" / "README.md").write_text("x\n", encoding="utf-8")
    (market / ".gitmodules").write_text("[submodule \"p\"]\n\tpath = p\n\turl = https://github.com/a/p.git\n",
                                        encoding="utf-8")
    _commit_repo(market)
    _git(market, "tag", "v1")
    data = {"name": "m", "plugins": [{"name": "a", "source": "./a"}, {"name": "b", "source": "./b"}]}
    trusted = [str(r.message) for r in validate_marketplace._recommend_cpv_restructure(market, data, "m.json")]
    assert not any("No git tags" in m for m in trusted), "CONTROL: a trusted tagged repository has tags"
    cvc.distrust_git_in(market)

    restructure = [str(r.message) for r in validate_marketplace._recommend_cpv_restructure(market, data, "m.json")]
    submodules = [str(r.message) for r in validate_marketplace.validate_git_submodules(market, [{"name": "p"}])]

    assert any("Git tags could not be verified" in m for m in restructure), f"distrusted tags believed: {restructure}"
    assert any("could not be checked" in m for m in submodules), f"the submodule check went quiet: {submodules}"


def test_nested_plugin_validator_inherits_the_distrust_mark(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """validate_marketplace starts validate_plugin per nested plugin; the mark must cross into that child."""
    market = tmp_path / "market"
    nested = market / "plugins" / "p"
    (nested / ".claude-plugin").mkdir(parents=True)
    (nested / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "p"}), encoding="utf-8")
    seen: list[list[str]] = []

    def fake_run(cmd: list[str], *args: object, **kwargs: object) -> object:
        seen.append([str(c) for c in cmd])
        raise OSError("not started in this test")

    monkeypatch.setattr(validate_marketplace.subprocess, "run", fake_run)
    validate_marketplace._validate_nested_plugin(nested, "p", "m.json")
    assert seen and "--distrust-git" not in seen[-1], f"CONTROL: a trusted tree passes no mark: {seen}"
    cvc.distrust_git_in(market)

    validate_marketplace._validate_nested_plugin(nested, "p", "m.json")

    assert "--distrust-git" in seen[-1], f"the nested validator was not told to distrust the .git: {seen[-1]}"


def test_install_gitignore_matcher_uses_the_hardened_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "plugin"
    (root / "keep").mkdir(parents=True)
    (root / "keep" / "a.txt").write_text("x\n", encoding="utf-8")
    (root / "drop.log").write_text("x\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _commit_repo(root)
    calls = _recording(monkeypatch)

    ignored = manage_plugin._build_gitignore_matcher(root)

    assert ignored(root / "drop.log") and not ignored(root / "keep" / "a.txt"), "SANITY: matcher still works"
    aimed = [c for c in calls if "check-ignore" in c]
    assert aimed and all(set(_HARDENING) <= set(c) for c in aimed), f"unhardened git call: {calls}"



def test_install_gitignore_matcher_parses_gitignore_when_git_is_not_read(tmp_path: Path) -> None:
    """A distrusted .git is not read; the matcher must fall back to the .gitignore parser, not ignore nothing."""
    root = tmp_path / "plugin"
    root.mkdir()
    (root / "keep.txt").write_text("x\n", encoding="utf-8")
    (root / "drop.log").write_text("x\n", encoding="utf-8")
    (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
    _commit_repo(root)
    cvc.distrust_git_in(root)

    ignored = manage_plugin._build_gitignore_matcher(root)

    assert ignored(root / "drop.log"), "a .gitignore-d file would be installed when git is not read"
    assert not ignored(root / "keep.txt")


def test_repo_shape_remote_url_uses_the_hardened_helper(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "f.txt").write_text("x\n", encoding="utf-8")
    _commit_repo(root)
    _git(root, "config", "remote.origin.url", "https://github.com/acme/r.git")
    calls = _recording(monkeypatch)

    url = cpv_repo_shape._git_remote_url(root)

    assert url == "https://github.com/acme/r.git", url
    assert calls and all(set(_HARDENING) <= set(c) for c in calls), f"unhardened git call: {calls}"


# ── 6. end to end: every git call of a real scan, through a logging shim ──────


def _shim(tmp_path: Path, log: Path) -> Path:
    """A `git` first on PATH that logs its cwd and argv (US-separated, one call per line) and runs real git."""
    real = shutil.which("git")
    assert real is not None
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    shim = shim_dir / "git"
    shim.write_text(
        f"#!/bin/sh\n{{ printf '%s\\037' \"$PWD\" \"$@\"; printf '\\n'; }} >> \x27{log}\x27\n"
        f"exec \x27{Path(real).resolve()}\x27 \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    return shim_dir


def _calls(log: Path) -> list[tuple[str, list[str]]]:
    out = []
    for line in log.read_text(encoding="utf-8", errors="surrogateescape").splitlines() if log.exists() else []:
        fields = line.split("\x1f")[:-1]
        out.append((fields[0], fields[1:]))
    return out



def _trace_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Make every git process of the scan, in this process and in every child, log itself through trace2.

    WHY (lane-534, 2026-12-11): _git_run no longer searches PATH, so the PATH shim sees only bare `git` calls.
    git reads trace2.eventTarget from the global config ($XDG_CONFIG_HOME/git/config), never from repository
    config, `-c` or the GIT_* variables _git_run drops; XDG_CONFIG_HOME is inherited by the validator child and
    its workers, so the calls _git_run makes there, by a fixed install location, are logged too.
    """
    xdg = tmp_path / "xdg"
    (xdg / "git").mkdir(parents=True)
    trace = tmp_path / "git-trace.json"
    (xdg / "git" / "config").write_text(f"[trace2]\n\teventTarget = {trace}\n", encoding="utf-8")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg))
    return trace


def _traced(trace: Path) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """(calls, executables) of the top-level git processes in ``trace``: calls are ("", argv without argv[0]).

    A git started by another git has a nested sid ("parent/child") and is skipped: it is not a CPV call.
    """
    calls: list[tuple[str, list[str]]] = []
    exes: list[str] = []
    lines = trace.read_text(encoding="utf-8", errors="surrogateescape").splitlines() if trace.exists() else []
    for line in lines:
        event = json.loads(line)
        if event.get("event") != "start" or "/" in str(event.get("sid", "")):
            continue
        argv = [str(a) for a in event.get("argv", [])]
        exes.append(argv[0])
        calls.append(("", argv[1:]))
    return calls, exes


def _is_fixed_location(exe: str) -> bool:
    """``exe`` is one of the literal install locations. On macOS /usr/bin/git re-execs the developer-tools git,
    whose trace2 argv[0] is that path: only the two standard ones (Xcode.app, Command Line Tools) are accepted."""
    if exe in cvc._GIT_LOCATIONS:
        return True
    return (
        sys.platform == "darwin"
        and "/usr/bin/git" in cvc._GIT_LOCATIONS
        and exe
        in (
            "/Applications/Xcode.app/Contents/Developer/usr/bin/git",
            "/Library/Developer/CommandLineTools/usr/bin/git",
        )
    )


def _aimed_at(call: tuple[str, list[str]], targets: list[Path]) -> bool:
    """Does the call run in, or `-C` into, a target folder? (A traced call has no cwd: an empty one is skipped.)"""
    cwd, argv = call
    places = ([cwd] if cwd else []) + [argv[i + 1] for i, a in enumerate(argv[:-1]) if a == "-C"]
    for place in places:
        resolved = Path(place).resolve()
        if any(resolved == t or t in resolved.parents for t in targets):
            return True
    return False


def _e2e_repo(tmp_path: Path, kind: str) -> Path:
    """A committed repository with a .gitmodules, a gitlink pinned in plugin.json, a remote and a tag."""
    root = tmp_path / "plugin"
    pin = "4" * 40
    if kind == "marketplace":
        (root / ".claude-plugin").mkdir(parents=True)
        manifest: dict[str, object] = {"name": "m", "owner": {"name": "o"}, "plugins": []}
        (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps(manifest), encoding="utf-8")
        (root / ".gitmodules").write_text(f"[submodule \"sub\"]\n\tpath = sub\n\turl = {_CHILD_URL}\n", encoding="utf-8")
    else:
        _gitmodules_plugin(root, _CHILD_URL, pin=pin)
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: demo skill\n---\n\nHello.\n", encoding="utf-8")
    _commit_repo(root)
    _git(root, "update-index", "--add", "--cacheinfo", f"160000,{pin},sub")
    _git(root, "commit", "-qm", "gitlink")
    _git(root, "tag", "v1.0.0")
    _git(root, "config", "remote.origin.url", "https://github.com/acme/parent.git")
    return root


@pytest.mark.parametrize("kind", ["plugin", "marketplace"])
@pytest.mark.parametrize("source", ["archive", "folder"])
def test_every_git_call_of_a_scan_on_the_target_is_hardened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, kind: str
) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")
    root = _e2e_repo(tmp_path, kind)
    log = tmp_path / "git-calls.log"
    monkeypatch.setenv("PATH", f"{_shim(tmp_path, log)}{os.pathsep}{os.environ.get('PATH', '')}")
    trace = _trace_config(tmp_path, monkeypatch)
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    if source == "archive":
        tarball = tmp_path / "plugin.tar.gz"
        with tarfile.open(tarball, "w:gz") as tf:
            tf.add(root, arcname=root.name)
        fetched, _label = scan._fetch_target(str(tarball), sandbox)
    else:
        fetched, _label = scan._fetch_target(str(root), sandbox)
    targets = [root.resolve(), sandbox.resolve()]

    _rc, summary = scan._run_scan(fetched, kind)

    assert not summary.get("error"), summary
    traced_calls, traced_exes = _traced(trace)
    shim_calls = _calls(log)
    calls = shim_calls + traced_calls
    assert calls, "SANITY: no git call was logged (shim or trace2), so the test proves nothing"
    # lane-534: no git ran by bare name through PATH (the shim would have logged it), and every git CPV started,
    # in this process or in the validator child and its workers, ran from one of the literal install locations
    # (cvc._GIT_LOCATIONS, not patched here).
    assert shim_calls == [], f"git ran by bare name through PATH: {shim_calls}"
    assert traced_exes and all(_is_fixed_location(e) for e in traced_exes), traced_exes
    # A traced call carries no cwd, so it is only judged by its -C: every one must name its folder that way
    # (_git_run always passes -C), or a git started with cwd= on the target would go unseen.
    assert all("-C" in argv for _cwd, argv in traced_calls), traced_calls
    aimed = [c for c in calls if _aimed_at(c, targets)]
    if source == "archive":
        assert aimed == [], f"git ran on the .git of an unpacked archive: {aimed}"
        if kind == "plugin":
            assert any("--file" in argv for _cwd, argv in calls), "SANITY: the .gitmodules parse must still run"
    else:
        assert aimed, "SANITY: the scan must have read the target repository"
        bare = [c for c in aimed if not set(_HARDENING) <= set(c[1])]
        assert bare == [], f"git ran on the target without the _git_run hardening: {bare}"
        if kind == "plugin":
            joined = [" ".join(argv) for _cwd, argv in aimed]
            for needle in ("ls-tree HEAD sub", "tag --list", "config --get remote.origin.url"):
                assert any(needle in j for j in joined), f"SANITY: `{needle}` was not reached: {joined}"


# ── 7. zip members must land inside the extraction folder ─────────────────────


@pytest.mark.parametrize(
    "name",
    ["..\\evil.txt", "plugin\\..\\..\\evil.txt", "C:/evil.txt", "C:evil.txt", "C:\\evil.txt",
     "\\\\server\\share\\evil.txt", "\\evil.txt", "/evil.txt", "plugin/../../evil.txt"],
)
def test_zip_member_leaving_the_extraction_folder_is_refused(tmp_path: Path, name: str) -> None:
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("plugin/ok.txt", "ok")
        zf.writestr(zipfile.ZipInfo(name), "x")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    with pytest.raises(RuntimeError):
        scan._extract_archive(archive, sandbox)

    assert [p for p in sandbox.rglob("*") if p.is_file()] == [], "a member was written before the refusal"


def test_benign_zip_still_extracts(tmp_path: Path) -> None:
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("plugin/.claude-plugin/plugin.json", "{}")
        zf.writestr("plugin/skills/a/SKILL.md", "x")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    root = scan._extract_archive(archive, sandbox)

    assert root.name == "plugin"
    assert (root / "skills" / "a" / "SKILL.md").read_text(encoding="utf-8") == "x"
    assert (root / ".claude-plugin" / "plugin.json").is_file()



def test_zip_backslash_directory_entry_is_a_directory(tmp_path: Path) -> None:
    """`plugin\\` is a directory entry under Windows separators, not a file named `plugin`."""
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(zipfile.ZipInfo("plugin\\"), "")
        zf.writestr(zipfile.ZipInfo("plugin\\.claude-plugin\\plugin.json"), "{}")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    root = scan._extract_archive(archive, sandbox)

    assert (root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8") == "{}"



def test_zip_bare_dot_directory_entry_is_skipped(tmp_path: Path) -> None:
    """536fee35 accepted a `./` folder entry (extractall drops `.` parts); it names the folder itself: skip it."""
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(zipfile.ZipInfo("./"), "")
        zf.writestr("plugin/.claude-plugin/plugin.json", "{}")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    root = scan._extract_archive(archive, sandbox)

    assert root.name == "plugin"
    assert (root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8") == "{}"


@pytest.mark.parametrize("name", [".\\", "././"])
def test_zip_other_nameless_entries_are_still_refused(tmp_path: Path, name: str) -> None:
    """Only the exact `./` entry (accepted by 536fee35) is skipped; any other nameless entry is refused."""
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr(zipfile.ZipInfo(name), "")
        zf.writestr("plugin/.claude-plugin/plugin.json", "{}")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    with pytest.raises(RuntimeError, match="unsafe path"):
        scan._extract_archive(archive, sandbox)


def test_zip_member_limit_is_checked_before_any_member_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry-count limit must refuse an archive before any member name is resolved."""
    monkeypatch.setattr(scan, "_MAX_ARCHIVE_ENTRIES", 1)
    archive = tmp_path / "p.zip"
    with zipfile.ZipFile(archive, "w") as zf:
        zf.writestr("plugin/ok.txt", "ok")
        zf.writestr(zipfile.ZipInfo("..\\evil.txt"), "x")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()

    with pytest.raises(RuntimeError, match="more than the limit"):
        scan._extract_archive(archive, sandbox)
