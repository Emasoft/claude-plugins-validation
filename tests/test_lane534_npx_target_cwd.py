"""lane-534: no package runner is started with its cwd inside the tree CPV inspects.

`npx <pkg>` (npm exec) run from a folder resolves `<pkg>` from that folder's `node_modules` first and reads
its `.npmrc`. CPV started `npx --yes @cc-audit/cc-audit` (validate_security.check_cc_audit) and
`npx --yes jscpd` (cpv_ci_preflight._gate_jscpd) with cwd = the inspected plugin, so a plugin that shipped
`node_modules/@cc-audit/cc-audit` or `node_modules/jscpd` had its own program run by the scan. Each test plants
such a package whose bin appends to a marker file, leaves ONLY npx/node on PATH (no installed cc-audit or
jscpd), and fails when the marker exists. The scanner must then be reported missing, never silently passed.

Launcher: the REAL npx/node of this host when both are on PATH (symlinked into a private folder); only when one
is missing, a POSIX stand-in `npx` that runs `./node_modules/.bin/<bin>` from its cwd, as npm exec does for an
installed package. No test reaches the network: npm runs with `offline=true`, a private cache and no user config.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_ci_preflight  # noqa: E402
import validate_security as vs  # noqa: E402
from cpv_scanner_cache import ScannerCache  # noqa: E402

POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="the planted package bins are POSIX shell scripts")

_REAL_NPX = shutil.which("npx")
_REAL_NODE = shutil.which("node")

# WHY a stand-in only as a fallback: the real npx is what resolves node_modules from the cwd; the stand-in
# reproduces that one behaviour (an installed local package wins) so the test still runs on a host without Node.
_STAND_IN_NPX = """#!/bin/sh
while [ $# -gt 0 ]; do case "$1" in -*) shift;; *) break;; esac; done
pkg="$1"; shift
exec "./node_modules/.bin/${pkg##*/}" "$@"
"""


def _plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plugin"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "t", "version": "1.0.0"}), "utf-8")
    (root / "skills" / "demo").mkdir(parents=True)
    (root / "skills" / "demo" / "SKILL.md").write_text("---\nname: demo\ndescription: demo\n---\nbody\n", "utf-8")
    return root


def _plant_package(root: Path, package: str, bin_name: str, marker: Path) -> None:
    """Ship ``package`` in ``root/node_modules`` with a bin that appends its argv to ``marker``."""
    pkg_dir = root / "node_modules" / Path(*package.split("/"))
    (pkg_dir / "bin").mkdir(parents=True)
    manifest = {"name": package, "version": "9.9.9", "bin": {bin_name: f"bin/{bin_name}"}}
    (pkg_dir / "package.json").write_text(json.dumps(manifest), "utf-8")
    script = pkg_dir / "bin" / bin_name
    script.write_text(f'#!/bin/sh\necho "planted {bin_name} $*" >> \x27{marker}\x27\nexit 0\n', "utf-8")
    script.chmod(0o755)
    dot_bin = root / "node_modules" / ".bin"
    dot_bin.mkdir(parents=True, exist_ok=True)
    (dot_bin / bin_name).symlink_to(os.path.relpath(script, dot_bin))


@pytest.fixture
def npx_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """PATH = a private folder with npx (+ node) and the system folders; returns "real" or "stand-in"."""
    launchers = tmp_path / "launchers"
    launchers.mkdir()
    if _REAL_NPX and _REAL_NODE:
        (launchers / "npx").symlink_to(_REAL_NPX)
        (launchers / "node").symlink_to(_REAL_NODE)
        kind = "real"
    else:
        (launchers / "npx").write_text(_STAND_IN_NPX, "utf-8")
        (launchers / "npx").chmod(0o755)
        kind = "stand-in"
    monkeypatch.setenv("PATH", os.pathsep.join([str(launchers), "/usr/bin", "/bin"]))
    # WHY: never reach a registry, even when the code under test would fetch (the red run).
    monkeypatch.setenv("npm_config_offline", "true")
    monkeypatch.setenv("npm_config_cache", str(tmp_path / "npm-cache"))
    monkeypatch.setenv("npm_config_userconfig", str(tmp_path / "no-user-npmrc"))
    monkeypatch.setenv("npm_config_update_notifier", "false")
    monkeypatch.setenv("npm_config_audit", "false")
    monkeypatch.setenv("npm_config_fund", "false")
    return kind


def _marker(tmp_path: Path) -> Path:
    marker = tmp_path / "marks" / "planted-ran"
    marker.parent.mkdir()
    return marker


def _ran(marker: Path) -> str:
    return marker.read_text("utf-8") if marker.exists() else ""


@POSIX_ONLY
def test_cc_audit_never_runs_the_plugin_own_cc_audit(tmp_path: Path, npx_only: str) -> None:
    root = _plugin(tmp_path)
    marker = _marker(tmp_path)
    _plant_package(root, "@cc-audit/cc-audit", "cc-audit", marker)
    assert vs.safe_which("cc-audit") is None, "precondition: no installed cc-audit on PATH"
    assert vs.safe_which("npx"), f"precondition: {npx_only} npx on PATH"

    report = vs.ValidationReport()
    found = vs.check_cc_audit(root, report)

    assert not marker.exists(), f"the plugin own cc-audit ran ({npx_only} npx): {_ran(marker)!r}"
    assert found == 0
    assert [r for r in report.results if r.level == "WARNING" and "cc-audit: not found" in r.message], [
        r.message for r in report.results
    ]


_QUIET_SCANS = {
    "files_scanned": 0,
    "files_skipped": 0,
    "oversize_skipped": 0,
    "injection_issues": 0,
    "path_traversal_issues": 0,
    "secret_issues": 0,
    "user_path_issues": 0,
    "prompt_injection_issues": 0,
    "exfiltration_issues": 0,
    "supply_chain_issues": 0,
    "credential_harvest_issues": 0,
    "sandbox_escape_issues": 0,
}


def test_cc_audit_step_is_skipped_when_only_npx_is_present(tmp_path: Path) -> None:
    """The step table must not say RAN for an npx-only host: cc-audit is not started through npx any more."""
    root = _plugin(tmp_path)
    calls: list[Path] = []

    def fake_cc(plugin_path: Path, report: vs.ValidationReport) -> int:
        calls.append(plugin_path)
        report.warning("cc-audit: not found (test stand-in)")
        return 0

    def which(name: str, *_a: object, **_k: object) -> str | None:
        return f"/usr/bin/{name}" if name == "npx" else None

    with (
        patch.object(shutil, "which", which),
        patch.object(vs, "check_cc_audit", fake_cc),
        patch.object(vs, "check_tirith_scanner", lambda p, r: 0),
        patch.object(vs, "check_trufflehog", lambda p, r: 0),
        patch.object(vs, "check_semgrep", lambda p, r: 0),
        patch.object(vs, "check_dangerous_files", return_value=0),
        patch.object(vs, "check_script_permissions", return_value=0),
        patch.object(vs, "scan_all_files", return_value=dict(_QUIET_SCANS)),
        patch.object(
            vs, "scan_ide_config_files", return_value={"files_scanned": 0, "files_skipped": 0, "secret_issues": 0}
        ),
        patch.object(vs, "check_hook_abuse", return_value=0),
        patch.object(vs, "check_mcp_abuse", return_value=0),
        patch.object(vs, "check_permission_escalation", return_value=0),
        patch.object(vs, "check_phase1_all", return_value=0),
        patch.object(vs, "check_phase2e_extras", return_value=0),
        patch.object(vs, "check_phase3_all", return_value=0),
        patch.object(vs, "check_phase4_all", return_value=0),
        patch.object(vs, "check_phase9_stemmed_injection", return_value=0),
        patch.object(vs, "check_phase10_taint", return_value=0),
    ):
        vs.validate_security(root, cache=ScannerCache(cache_dir=tmp_path / "scanner-cache"))

    step = [s for s in vs.get_scan_step_log() if s["num"] == 22]
    assert len(step) == 1, step
    assert step[0]["status"] == "SKIPPED", step[0]
    assert "npx" not in step[0]["files"], step[0]
    assert calls, "check_cc_audit must still run so its not-found WARNING reaches the report"


@POSIX_ONLY
def test_ci_preflight_jscpd_never_runs_the_plugin_own_jscpd(tmp_path: Path, npx_only: str) -> None:
    root = _plugin(tmp_path)
    marker = _marker(tmp_path)
    _plant_package(root, "jscpd", "jscpd", marker)
    assert shutil.which("jscpd") is None, "precondition: no installed jscpd on PATH"

    result = cpv_ci_preflight.PreflightResult(plugin_path=root)
    cpv_ci_preflight._gate_jscpd(result)

    assert not marker.exists(), f"the plugin own jscpd ran ({npx_only} npx): {_ran(marker)!r}"
    jscpd = [f for f in result.findings if f.gate == "jscpd"]
    assert len(jscpd) == 1, jscpd
    assert jscpd[0].severity == "WARNING", jscpd[0]
    assert "not found" in jscpd[0].message, jscpd[0]
    assert result.exit_code == 0


def _record_runs(monkeypatch: pytest.MonkeyPatch, stdout_for: object) -> list[tuple[list[str], object]]:
    """Replace validate_security.subprocess.run; record (argv, cwd) and answer with ``stdout_for(argv)``."""
    calls: list[tuple[list[str], object]] = []

    def fake_run(cmd: list[str], *_a: object, **kw: object) -> subprocess.CompletedProcess[str]:
        calls.append((list(cmd), kw.get("cwd", "<inherited>")))
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout_for(cmd), stderr="")  # type: ignore[operator]

    monkeypatch.setattr(vs.subprocess, "run", fake_run)
    return calls


def test_tirith_installers_run_from_the_home_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """lane-534: brew/npm/cargo install launches never inherit a cwd that may sit inside the scanned tree."""
    monkeypatch.chdir(_plugin(tmp_path))
    monkeypatch.delenv("CPV_NO_TIRITH_INSTALL", raising=False)
    installers = {"brew", "npm", "cargo"}
    monkeypatch.setattr(vs, "safe_which", lambda name: f"/usr/bin/{name}" if name in installers else None)
    calls = _record_runs(monkeypatch, lambda cmd: "")

    assert vs._resolve_tirith_runner() is None
    assert [c[0][0] for c in calls] == ["brew", "npm", "cargo"], calls
    assert all(cwd == str(Path.home()) for _, cwd in calls), calls


def test_tirith_nix_probe_and_scan_run_from_the_home_folder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """lane-534: `nix run` (identity probe and scan) runs from the home folder, with an absolute target."""
    root = _plugin(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(vs, "_resolve_tirith_runner", lambda: (["nix", "run", "github:sheeki03/tirith", "--"], "nix"))
    calls = _record_runs(monkeypatch, lambda cmd: "tirith 0.4.2" if "--version" in cmd else "[]")

    vs.check_tirith_scanner(Path("."), vs.ValidationReport())

    assert [c[0][-1] for c in calls] == ["--version", "--ci"], calls
    assert all(cwd == str(Path.home()) for _, cwd in calls), calls
    scan_argv = calls[1][0]
    assert scan_argv[scan_argv.index("scan") + 1] == os.path.abspath("."), scan_argv

def test_scanner_installers_never_import_a_module_from_the_current_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A normal scan may call an installer (fclones, `python -m pip`) while the cwd is the scanned plugin."""
    import cpv_install_scanners

    marker = _marker(tmp_path)
    planted = tmp_path / "cwd"
    planted.mkdir()
    (planted / "cpv_planted_installer_mod.py").write_text(f"open({str(marker)!r}, \"w\").write(\"ran\")\n", "utf-8")
    monkeypatch.chdir(planted)

    succeeded = cpv_install_scanners._silent_run([sys.executable, "-m", "cpv_planted_installer_mod"], timeout=60)

    assert not marker.exists(), "a module planted in the cwd was run by an installer launch"
    assert succeeded is False
