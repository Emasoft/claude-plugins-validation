"""Issue 297 item 3: CPV's own scripts/publish.py is clean under the canonical .bandit.yml.

The canonical config keeps B607 (partial executable path) on, so every external tool call goes
through `_exe`. The test renders the config from the generator, so it cannot drift from it.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import generate_plugin_repo as gpr  # noqa: E402

BANDIT = shutil.which("bandit")
if BANDIT is None:
    pytest.skip("bandit is not installed on PATH", allow_module_level=True)


def _canonical_bandit_config(tmp_path: Path) -> Path:
    params = gpr.PluginParams(
        name="x",
        description="d",
        author="a",
        author_email="a@example.com",
        license="MIT",
        python_version="3.12",
        github_owner="o",
        marketplace="m",
        version="0.1.0",
    )
    cfg = tmp_path / ".bandit.yml"
    cfg.write_text(gpr.gen_bandit_yml(params), encoding="utf-8")
    return cfg


def _bandit(cfg: Path, target: Path) -> list[dict]:
    proc = subprocess.run(  # noqa: S603
        [str(BANDIT), "-c", str(cfg), "-f", "json", "-q", str(target)],
        capture_output=True,
        text=True,
        check=False,
    )
    results: list[dict] = json.loads(proc.stdout)["results"]
    return results


def test_own_publish_py_has_no_bandit_findings_under_the_canonical_config(tmp_path: Path) -> None:
    results = _bandit(_canonical_bandit_config(tmp_path), ROOT / "scripts" / "publish.py")
    assert results == [], [(r["line_number"], r["test_id"]) for r in results]


def test_the_check_can_fail_on_a_bare_tool_name(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text('import subprocess\nsubprocess.run(["git", "status"], check=False)\n', encoding="utf-8")
    ids = {r["test_id"] for r in _bandit(_canonical_bandit_config(tmp_path), planted)}
    assert "B607" in ids
