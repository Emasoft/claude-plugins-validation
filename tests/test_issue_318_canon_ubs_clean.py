#!/usr/bin/env python3
"""The canon publish.py must pass UBS (Ultimate Bug Scanner) cleanly.

Plugin authors who run UBS from a commit hook must be able to commit the
publish.py that ``gen_publish_py`` renders. Two failures blocked that:

* a ``headers=`` keyword on the canon-version request made the UBS header
  detector trace the whole file, which ran past its step limit, so the Python
  scan ended ``partial`` (a non-zero exit no marker can clear);
* seven critical command findings: four came from ``base_cmd + [...]`` argv
  concatenation (now list literals) and three from the shared ``run()`` helper
  and the trufflehog call (now carrying scoped ``ubs:ignore`` markers with
  their reasons).

The scan runs the real ``ubs`` binary with a private module and cache dir under
``tmp_path``: UBS shares one cache per machine otherwise, and a test must never
touch it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import generate_plugin_repo as gen  # noqa: E402

UBS_TIMEOUT_S = 1800


# Both profiles: submodule-build appends its own section (with its own
# subprocess helper) to the standard body.
PROFILES = (gen.PROFILE_STANDARD, "submodule-build")


def _render(tmp_path: Path, profile: str) -> Path:
    params = gen.PluginParams(
        name="sample-mod",
        description="d",
        author="T",
        author_email="t@example.com",
        github_owner="acme",
        marketplace="acme-market",
        github_repo="sample-repo",
    )
    target = tmp_path / profile / "scripts" / "publish.py"
    target.parent.mkdir(parents=True)
    target.write_text(gen.gen_publish_py(params, profile), encoding="utf-8")
    return target


@pytest.fixture(scope="module")
def ubs_report(tmp_path_factory: pytest.TempPathFactory) -> dict:
    ubs = shutil.which("ubs")
    if ubs is None:
        pytest.skip("ubs is not installed on this machine")
    tmp_path = tmp_path_factory.mktemp("ubs_canon")
    targets = [str(_render(tmp_path, profile)) for profile in PROFILES]
    module_dir = tmp_path / "ubs-modules"
    cache_dir = tmp_path / "ubs-cache"
    module_dir.mkdir()
    cache_dir.mkdir()
    proc = subprocess.run(
        [ubs, "--module-dir", str(module_dir), "--cache-dir", str(cache_dir),
         "--ci", "--format=json", "--files", *targets],
        capture_output=True, text=True, timeout=UBS_TIMEOUT_S, check=False,
    )
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError:
        report = None
    if not isinstance(report, dict) or "status" not in report:
        # Skip ONLY when ubs could not fetch its language modules (for example
        # offline). Any other missing report is a UBS failure on this file, and a
        # non-zero exit or a partial status is exactly what this file catches.
        if not any(module_dir.iterdir()):
            pytest.skip(f"ubs fetched no modules (exit {proc.returncode}): {proc.stderr.strip()[-500:]}")
        pytest.fail(f"ubs produced no usable report (exit {proc.returncode}): {proc.stderr.strip()[-2000:]}")
    report["_exit_code"] = proc.returncode
    return report


def test_scan_completes(ubs_report: dict) -> None:
    """No detector may stop early: a partial scan fails a UBS commit hook."""
    assert ubs_report["status"] == "ok", ubs_report.get("failed_modules")
    assert ubs_report.get("failed_modules") == []


def test_no_critical_findings(ubs_report: dict) -> None:
    criticals = [
        (f.get("rule_id"), f.get("line"), f.get("message"))
        for f in ubs_report.get("findings", [])
        if f.get("severity") == "critical"
    ]
    assert ubs_report["totals"]["critical"] == 0, criticals
    assert criticals == []


def test_ubs_exit_code_is_clean(ubs_report: dict) -> None:
    """What a commit hook actually checks."""
    assert ubs_report["_exit_code"] == 0
