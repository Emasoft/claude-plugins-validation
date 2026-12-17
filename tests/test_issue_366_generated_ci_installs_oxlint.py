"""Issue 366: the generated Validate jobs must install a pinned oxlint for TypeScript plugins.

Why: CPV ships no TypeScript parser, so `--strict` reports MAJOR "oxlint is not on
PATH" for a plugin with TypeScript files. The generated ci.yml and release.yml
Validate jobs never installed it, so CI failed a plugin that passed the local gate.
"""

from __future__ import annotations

import re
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
