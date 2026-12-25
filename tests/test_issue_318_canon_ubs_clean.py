#!/usr/bin/env python3
"""The canon publish.py must pass UBS (Ultimate Bug Scanner) cleanly.

Plugin authors who run UBS from a commit hook must be able to commit the
publish.py that ``gen_publish_py`` renders. Two failures blocked that:

* a ``headers=`` keyword on the canon-version request made the UBS header
  detector trace the whole file, which ran past its step limit, so the Python
  scan ended ``partial`` (a non-zero exit no marker can clear);
* seven critical command findings: four came from ``base_cmd + [...]`` argv
  concatenation (now list literals) and three from the shared ``run()`` helper
  and the trufflehog call. The trufflehog call carries a scoped ``ubs:ignore``
  marker with its reason. The callers that pass a version, a tag or a tag
  message now call ``run_program()`` (``_submod_run_program()`` in the
  submodule-build section), which takes the program apart from its arguments,
  so neither shared wrapper carries a marker.

The positive controls plant a caller that hands each wrapper a program read
from the environment and require UBS to report it: a marker inside a wrapper
would hide that caller, as it hid every caller before.

The scan runs the real ``ubs`` binary with a private module and cache dir under
``tmp_path``: UBS shares one cache per machine otherwise, and a test must never
touch it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import generate_plugin_repo as gen  # noqa: E402

UBS_TIMEOUT_S = 3600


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


def _run_ubs(tmp_path: Path, targets: list[Path]) -> dict:
    """Scan `targets` with a private module and cache dir under `tmp_path`."""
    ubs = shutil.which("ubs")
    if ubs is None:
        pytest.skip("ubs is not installed on this machine")
    module_dir = tmp_path / "ubs-modules"
    cache_dir = tmp_path / "ubs-cache"
    module_dir.mkdir()
    cache_dir.mkdir()
    proc = subprocess.run(
        [ubs, "--module-dir", str(module_dir), "--cache-dir", str(cache_dir),
         "--ci", "--format=json", "--files", *(str(t) for t in targets)],
        capture_output=True, text=True, timeout=UBS_TIMEOUT_S, check=False,
        # UBS ends a module after 900 s; on a loaded host the Python module took 910 s for these two files.
        env={**os.environ, "UBS_MODULE_TIMEOUT": str(UBS_TIMEOUT_S)},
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


@pytest.fixture(scope="module")
def ubs_report(tmp_path_factory: pytest.TempPathFactory) -> dict:
    tmp_path = tmp_path_factory.mktemp("ubs_canon")
    return _run_ubs(tmp_path, [_render(tmp_path, profile) for profile in PROFILES])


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


# Positive controls: each planted caller hands a shared wrapper a program read
# from the environment, and UBS must report it at that wrapper's subprocess call.
# They get their own scan: the clean scan above must stay at zero findings, and
# UBS shows one trace per sink, so a planted file must not share a scan with a
# render that may still carry a real tainted caller.
_PLANTS = {
    gen.PROFILE_STANDARD: ("run", "result = subprocess.run(cmd, "),
    "submodule-build": ("_submod_run", "return _sub.run(cmd, "),
}


@pytest.fixture(scope="module")
def planted(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict, dict[str, tuple[Path, int]]]:
    tmp_path = tmp_path_factory.mktemp("ubs_canon_planted")
    sinks: dict[str, tuple[Path, int]] = {}
    for profile, (wrapper, sink) in _PLANTS.items():
        target = _render(tmp_path, profile)
        text = target.read_text(encoding="utf-8")
        lines = [n for n, line in enumerate(text.splitlines(), 1) if sink in line]
        assert len(lines) == 1, (profile, sink, lines)
        planted_caller = f'\n\ndef _planted_caller():\n    {wrapper}([os.environ["X"], "x"])\n'
        target.write_text(text + planted_caller, encoding="utf-8")
        sinks[profile] = (target, lines[0])
    return _run_ubs(tmp_path, [target for target, _ in sinks.values()]), sinks


@pytest.mark.parametrize("profile", tuple(_PLANTS))
def test_planted_environ_program_is_reported(
    planted: tuple[dict, dict[str, tuple[Path, int]]], profile: str
) -> None:
    report, sinks = planted
    target, sink_line = sinks[profile]
    criticals = [f for f in report.get("findings", []) if f.get("severity") == "critical"]
    hits = [
        f for f in criticals
        if f.get("rule_id") == "python.taint.command"
        and Path(f.get("file", "")).resolve() == target.resolve()
        and f.get("line") == sink_line
    ]
    assert hits, [(f.get("rule_id"), f.get("file"), f.get("line")) for f in criticals]
