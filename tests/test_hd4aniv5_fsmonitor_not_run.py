"""TRDD-HD4ANIV5: a pre-install scan never runs a command the scanned repository configures.

An archive or a local folder can carry its own .git, and its .git/config can name commands that a plain
`git` call runs. Measured on git 2.56.1: `git ls-files -z` (the call behind cpv_ship_canon._shipped_files)
runs core.fsmonitor, and `git status` on a stat-dirty index (any unpacked or copied tree) also runs a clean
filter. These tests build such a repository, prove on a separate copy that the configuration is live
(positive control), then run the real pre-install `_run_scan` and the ship-canon entry and assert that no
configured command ran. The configured commands only append a label to a log file in tmp_path.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import tarfile
from pathlib import Path

import cpv_pre_install_scan as scan
import cpv_ship_canon
import cpv_validate_gitmodules as cvg
import cpv_validation_common as cvc
import pytest
import validate_plugin

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("uv") is None, reason="git or uv not available"
)


def _logger(path: Path, label: str, log: Path, *, passthrough: bool = False) -> None:
    """A script that appends ``label`` to ``log``; a filter also passes stdin through."""
    tail = "cat\n" if passthrough else ""
    path.write_text(f"#!/bin/sh\necho {label} >> \x27{log}\x27\n{tail}", encoding="utf-8")
    path.chmod(0o755)


def _hostile_repo(tmp_path: Path, kind: str) -> tuple[Path, Path]:
    """A committed repository whose .git/config names logging commands. Returns (root, log)."""
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    if kind == "marketplace":
        manifest = {"name": "m", "owner": {"name": "o"}, "plugins": []}
        (root / ".claude-plugin" / "marketplace.json").write_text(json.dumps(manifest), encoding="utf-8")
    else:
        manifest = {"name": "t", "version": "1.0.0"}
        (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    skill = root / "skills" / "demo"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: demo\ndescription: demo skill\n---\n\nHello.\n", encoding="utf-8")
    (root / "notes.txt").write_text("hello\n", encoding="utf-8")
    (root / ".gitattributes").write_text("* filter=cpvlog\n", encoding="utf-8")
    for args in (
        ("init", "-q"),
        # git starts background maintenance after a commit; its short-lived lock file raced the copytree
        # in _positive_control and failed the release fork probe.
        ("config", "maintenance.auto", "false"),
        ("config", "user.email", "t@example.invalid"),
        ("config", "user.name", "t"),
        ("add", "-A"),
        ("commit", "-qm", "fixture"),
    ):
        subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True, timeout=60)

    # Configured LAST, after the commit, so building the fixture ran none of them.
    bin_dir = tmp_path / "logbin"
    bin_dir.mkdir()
    log = tmp_path / "ran.log"
    _logger(bin_dir / "fsmonitor", "fsmonitor", log)
    _logger(bin_dir / "clean", "filter-clean", log, passthrough=True)
    _logger(bin_dir / "smudge", "filter-smudge", log, passthrough=True)
    fsmonitor, clean, smudge = (bin_dir / name for name in ("fsmonitor", "clean", "smudge"))
    with (root / ".git" / "config").open("a", encoding="utf-8") as fh:
        fh.write(f"[core]\n\tfsmonitor = {fsmonitor}\n[filter \"cpvlog\"]\n\tclean = {clean}\n\tsmudge = {smudge}\n")
    return root, log


def _ran(log: Path) -> list[str]:
    return log.read_text(encoding="utf-8").split() if log.exists() else []


def _positive_control(root: Path, log: Path, tmp_path: Path) -> None:
    """On a separate copy, plain git runs each configured command: the fixture really is hostile."""
    control = tmp_path / "control"
    shutil.copytree(root, control, symlinks=True)
    subprocess.run(["git", "-C", str(control), "ls-files", "-z"], capture_output=True, check=False, timeout=60)
    assert "fsmonitor" in _ran(log), "CONTROL: plain `git ls-files -z` must run core.fsmonitor"
    subprocess.run(["git", "-C", str(control), "status", "--porcelain"], capture_output=True, check=False, timeout=60)
    assert "filter-clean" in _ran(log), f"CONTROL: plain `git status` must run the clean filter: {_ran(log)}"
    log.unlink()


def _fetch(root: Path, source: str, tmp_path: Path) -> Path:
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    if source == "archive":
        tarball = tmp_path / "plugin.tar.gz"
        with tarfile.open(tarball, "w:gz") as tf:
            tf.add(root, arcname=root.name)
        spec = str(tarball)
    else:
        spec = str(root)
    fetched, _label = scan._fetch_target(spec, sandbox)
    return fetched


@pytest.mark.parametrize("kind", ["plugin", "marketplace"])
@pytest.mark.parametrize("source", ["archive", "folder"])
def test_pre_install_scan_runs_no_configured_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, source: str, kind: str
) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")
    root, log = _hostile_repo(tmp_path, kind)
    _positive_control(root, log, tmp_path)
    fetched = _fetch(root, source, tmp_path)
    assert scan._detect_target_kind(fetched) == kind
    assert not log.exists(), "nothing may run before the scan starts"

    _rc, summary = scan._run_scan(fetched, kind)

    assert not summary.get("error"), summary
    assert _ran(log) == [], f"the scan ran commands the scanned repository configures: {_ran(log)}"


@pytest.mark.parametrize("distrusted", [False, True], ids=["trusted", "distrusted"])
def test_ship_canon_entry_runs_no_configured_command(tmp_path: Path, distrusted: bool) -> None:
    root, log = _hostile_repo(tmp_path, "plugin")
    _positive_control(root, log, tmp_path)
    if distrusted:
        cvc.distrust_git_in(root)
    assert not log.exists()

    cpv_ship_canon.main([str(root)])
    shipped = cpv_ship_canon._shipped_files(root)

    assert "notes.txt" in shipped, "SANITY: the entry must have listed the plugin files"
    assert _ran(log) == [], f"ship-canon ran commands the scanned repository configures: {_ran(log)}"



def test_gitmodules_checks_run_git_only_through_the_hardened_helper(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The .gitmodules checks read the target repository (config --file, config --get, ls-tree).

    Those three commands run no configured command even unhardened (probed, git 2.56.1), so a log
    file cannot tell a bare call from a hardened one; this test records the argv of every git call
    instead and requires the `_git_run` hardening on each one.
    """
    root, log = _hostile_repo(tmp_path, "plugin")
    manifest = {
        "name": "t",
        "version": "1.0.0",
        "cpv": {"strip": {"extract": [{"src": "sub/", "submodule_path": "sub", "submodule_commit_sha": "0" * 40}]}},
    }
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / ".gitmodules").write_text(
        "[submodule \"sub\"]\n\tpath = sub\n\turl = https://github.com/acme/child.git\n", encoding="utf-8"
    )
    subprocess.run(
        ["git", "-C", str(root), "config", "remote.origin.url", "https://github.com/acme/parent.git"],
        check=True,
        capture_output=True,
        timeout=60,
    )
    real_run = subprocess.run
    calls: list[list[str]] = []

    def recording_run(cmd: object, *args: object, **kwargs: object) -> object:
        if isinstance(cmd, (list, tuple)) and cmd and str(cmd[0]).endswith("git"):
            calls.append([str(c) for c in cmd])
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", recording_run)
    cvg.validate_gitmodules(root)
    monkeypatch.setattr(subprocess, "run", real_run)

    joined = [" ".join(c) for c in calls]
    for needle in ("config --file", "config --get remote.origin.url", "ls-tree HEAD sub"):
        assert any(needle in c for c in joined), f"SANITY: `{needle}` was not reached: {joined}"
    bare = [c for c in calls if "core.fsmonitor=false" not in c or "--no-pager" not in c]
    assert bare == [], f"git ran on the target without the _git_run hardening: {bare}"
    assert _ran(log) == []



def test_gitmodules_findings_survive_a_malformed_target_git_config(tmp_path: Path) -> None:
    """A broken .git/config in the target must not hide a bad submodule URL (fail-open guard).

    Measured, git 2.56.1: `git -C <target> config --file .gitmodules ...` exits 128 on a malformed
    target .git/config, and a parse that treats that as "no .gitmodules" drops every finding.
    """
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t", "version": "1.0.0"}), encoding="utf-8")
    (root / ".gitmodules").write_text("[submodule \"s\"]\n\tpath = s\n\turl = ftp://example.invalid/x\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(root), "init", "-q"], check=True, capture_output=True, timeout=60)
    with (root / ".git" / "config").open("a", encoding="utf-8") as fh:
        fh.write("[core\n\tbroken =\n")
    broken = subprocess.run(["git", "-C", str(root), "config", "--get", "core.bare"], capture_output=True, timeout=60)
    assert broken.returncode != 0, "CONTROL: the target .git/config must be unreadable to git"

    findings = cvg.validate_gitmodules(root)

    assert any(f.code == "STRIP-G010" for f in findings), f"bad submodule URL not reported: {findings}"



def _partial_clone_missing_tree(tmp_path: Path, name: str, log: Path) -> Path:
    """A repo that claims to be a partial clone of a local promisor and lacks its root tree at HEAD.

    Reading that tree makes git lazily fetch it, and the fetch starts the repository-configured
    remote.origin.uploadpack command, which here appends `uploadpack` to ``log``.
    """
    source = tmp_path / "promisor"
    if not source.exists():
        (source / "sub").mkdir(parents=True)
        (source / "sub" / "f.txt").write_text("hi\n", encoding="utf-8")
        for args in (("init", "-q"), ("config", "user.email", "t@example.invalid"), ("config", "user.name", "t"),
                     ("add", "-A"), ("commit", "-qm", "fixture")):
            subprocess.run(["git", "-C", str(source), *args], check=True, capture_output=True, timeout=60)
    repo = tmp_path / name
    shutil.copytree(source, repo)
    tree = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"], check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()
    (repo / ".git" / "objects" / tree[:2] / tree[2:]).unlink()
    for key, value in (("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                       ("remote.origin.url", str(source)), ("remote.origin.promisor", "true"),
                       ("protocol.file.allow", "always"),
                       ("remote.origin.uploadpack", f"echo uploadpack >> \x27{log}\x27; git-upload-pack")):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True, capture_output=True, timeout=60)
    return repo


def test_object_reads_never_lazy_fetch_through_the_target_transport(tmp_path: Path) -> None:
    """`_git_run` must not let a missing object start the target's configured fetch command."""
    log = tmp_path / "ran.log"
    control = _partial_clone_missing_tree(tmp_path, "control", log)
    subprocess.run(["git", "-C", str(control), "ls-tree", "HEAD", "sub"], capture_output=True, timeout=60)
    assert "uploadpack" in _ran(log), "CONTROL: plain `git ls-tree` must lazy-fetch through uploadpack"
    log.unlink()

    target = _partial_clone_missing_tree(tmp_path, "target", log)
    result = cvc._git_run(str(target), "ls-tree", "HEAD", "sub", timeout=60)

    assert result is not None, "SANITY: git must have run (a None here would pass the log check vacuously)"
    assert result.returncode != 0, f"the missing tree cannot have been read without a fetch: {result!r}"
    assert _ran(log) == [], f"_git_run ran the target transport command: {_ran(log)}"



_SIGNATURE_KINDS = {
    # kind: (signature header begin, end, the program key git uses to verify that kind)
    "openpgp": ("-----BEGIN PGP SIGNATURE-----", "-----END PGP SIGNATURE-----", "gpg.program"),
    "x509": ("-----BEGIN SIGNED MESSAGE-----", "-----END SIGNED MESSAGE-----", "gpg.x509.program"),
    "ssh": ("-----BEGIN SSH SIGNATURE-----", "-----END SSH SIGNATURE-----", "gpg.ssh.program"),
}


def _signed_tag_repo(tmp_path: Path, name: str, log: Path, kind: str) -> Path:
    """A repo whose tag points at a commit carrying a ``kind`` signature, with tag.sort=signature.

    Sorting tags by signature makes git verify the signature with the repository-configured
    program for that kind, which here appends `gpg` to ``log``.
    """
    begin, end, program_key = _SIGNATURE_KINDS[kind]
    repo = tmp_path / name
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True, timeout=60)
    tree = subprocess.run(["git", "-C", str(repo), "mktree"], input="", check=True, capture_output=True,
                          text=True, timeout=60).stdout.strip()
    body = (f"tree {tree}\nauthor a <a@example.invalid> 0 +0000\ncommitter a <a@example.invalid> 0 +0000\n"
            f"gpgsig {begin}\n x\n {end}\n\nm\n")
    commit = subprocess.run(["git", "-C", str(repo), "hash-object", "-t", "commit", "-w", "--stdin"], input=body,
                            check=True, capture_output=True, text=True, timeout=60).stdout.strip()
    subprocess.run(["git", "-C", str(repo), "update-ref", "refs/tags/v1", commit], check=True, capture_output=True,
                   timeout=60)
    program = tmp_path / f"{name}-gpg"
    _logger(program, "gpg", log)
    allowed = tmp_path / f"{name}-allowed-signers"
    allowed.write_text("", encoding="utf-8")
    for key, value in ((program_key, str(program)), ("tag.sort", "signature"),
                       ("gpg.ssh.allowedSignersFile", str(allowed))):
        subprocess.run(["git", "-C", str(repo), "config", key, value], check=True, capture_output=True, timeout=60)
    return repo


@pytest.mark.parametrize("kind", sorted(_SIGNATURE_KINDS))
def test_tag_listing_never_runs_the_target_signature_program(tmp_path: Path, kind: str) -> None:
    """`validate_plugin._git_tags` lists tags of the target; no signature program it names may run."""
    log = tmp_path / "ran.log"
    control = _signed_tag_repo(tmp_path, "control", log, kind)
    subprocess.run(["git", "-C", str(control), "tag", "--list"], capture_output=True, timeout=60)
    assert "gpg" in _ran(log), f"CONTROL: plain `git tag --list` must run the {kind} program"
    log.unlink()

    target = _signed_tag_repo(tmp_path, "target", log, kind)
    # Many times: "git tag --list" died in 1 of 10 runs here, when the replaced program ended before git wrote to it.
    answers = [validate_plugin._git_tags(target) for _ in range(40)]

    assert answers == [["v1"]] * 40, f"SANITY: the tag must be listed every time: {answers!r}"
    assert _ran(log) == [], f"tag listing ran the target {kind} signature program: {_ran(log)}"
