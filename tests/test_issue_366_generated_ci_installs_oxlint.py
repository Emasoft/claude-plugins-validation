"""Issue 366: the generated Validate jobs must install a pinned oxlint for TypeScript plugins.

Why: CPV ships no TypeScript parser, so `--strict` reports MAJOR "oxlint is not on
PATH" for a plugin with TypeScript files. The generated ci.yml and release.yml
Validate jobs never installed it, so CI failed a plugin that passed the local gate.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, gen_ci_yml, gen_release_yml  # noqa: E402

_PARAMS = PluginParams(
    name="probe-plugin",
    description="probe",
    author="probe",
    author_email="probe@example.com",
    license="MIT",
    python_version="3.12",
    github_owner="probe-owner",
    marketplace="probe-marketplace",
)
_STEP = "Install oxlint (pinned, TypeScript plugins only)"


def _validate_steps(text: str) -> list[dict]:
    doc = yaml.safe_load(text)
    job = doc["jobs"]["validate"]
    return job["steps"]


@pytest.mark.parametrize("render", [gen_ci_yml, gen_release_yml])
def test_validate_job_installs_pinned_oxlint_before_validation(render) -> None:
    steps = _validate_steps(render(_PARAMS))
    names = [s.get("name", "") for s in steps]
    assert _STEP in names
    install = steps[names.index(_STEP)]
    validate_idx = next(i for i, n in enumerate(names) if "validation" in n.lower() and "oxlint" not in n.lower())
    assert names.index(_STEP) < validate_idx
    script = install["run"]
    assert "oxlint@1.51.0" in script
    assert "--ignore-scripts" in script
    assert re.search(r"want='sha512-[A-Za-z0-9+/=]+'", script)
    assert "exit 1" in script
    assert "GITHUB_PATH" in script


@pytest.mark.parametrize("render", [gen_ci_yml, gen_release_yml])
def test_install_only_when_the_plugin_has_typescript(render) -> None:
    steps = _validate_steps(render(_PARAMS))
    install = next(s for s in steps if s.get("name") == _STEP)
    cond = install["if"]
    assert "hashFiles(" in cond
    for ext in ("*.ts", "*.tsx", "*.mts", "*.cts"):
        assert ext in cond


# A stand-in for npm: it answers the integrity question from an environment variable and records every call.
_FAKE_NPM = """#!/bin/sh
echo "$*" >> "$NPM_LOG"
if [ "$1" = view ]; then echo "$NPM_INTEGRITY"; exit "$NPM_VIEW_EXIT"; fi
"""


def _run_step(render, tmp_path: Path, integrity: str | None, view_exit: int = 0) -> tuple[int, str, str, str]:
    """Run the generated step in bash; returns (exit code, output, npm calls, GITHUB_PATH content)."""
    script = next(s for s in _validate_steps(render(_PARAMS)) if s.get("name") == _STEP)["run"]
    pinned = re.search(r"want='([^']+)'", script)
    assert pinned is not None
    tools = tmp_path / "bin"
    tools.mkdir()
    npm = tools / "npm"
    npm.write_text(_FAKE_NPM, encoding="utf-8")
    npm.chmod(0o755)
    log, path_file = tmp_path / "npm.log", tmp_path / "github_path"
    log.touch()
    path_file.touch()
    env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "RUNNER_TEMP": str(tmp_path / "runner temp"),
        "GITHUB_PATH": str(path_file),
        "NPM_LOG": str(log),
        "NPM_INTEGRITY": pinned.group(1) if integrity is None else integrity,
        "NPM_VIEW_EXIT": str(view_exit),
    }
    bash = shutil.which("bash")
    assert bash is not None
    done = subprocess.run([bash, "-c", script], env=env, capture_output=True, text=True, timeout=60)
    return done.returncode, done.stdout + done.stderr, log.read_text("utf-8"), path_file.read_text("utf-8")


@pytest.mark.skipif(sys.platform == "win32", reason="the generated job runs on ubuntu-latest")
@pytest.mark.parametrize("render", [gen_ci_yml, gen_release_yml])
def test_the_step_installs_and_puts_oxlint_on_the_path(render, tmp_path) -> None:
    code, _out, calls, path_file = _run_step(render, tmp_path, integrity=None)
    assert code == 0
    target = tmp_path / "runner temp" / "oxlint"
    assert f"install --ignore-scripts --no-fund --prefix {target} oxlint@1.51.0" in calls
    assert path_file.strip() == str(target / "node_modules" / ".bin")


@pytest.mark.skipif(sys.platform == "win32", reason="the generated job runs on ubuntu-latest")
@pytest.mark.parametrize("render", [gen_ci_yml, gen_release_yml])
@pytest.mark.parametrize(
    ("integrity", "view_exit"),
    [("sha512-other", 0), ("", 0), (None, 1)],
    ids=["changed", "empty", "registry-error-with-the-right-value"],
)
def test_the_step_installs_nothing_when_the_package_cannot_be_trusted(render, integrity, view_exit, tmp_path) -> None:
    code, _out, calls, path_file = _run_step(render, tmp_path, integrity, view_exit)
    assert code != 0
    assert "install" not in calls
    assert path_file == ""
