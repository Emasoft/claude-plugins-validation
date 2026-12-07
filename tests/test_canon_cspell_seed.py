#!/usr/bin/env python3
"""Canon cspell seed: a generated plugin must pass its own cspell gate.

Why: cpv_ci_preflight fails a generated plugin on unknown words. Two gaps were
measured on a fresh scaffold: the submodule-build publish.py section words
(submod, submods, gitlink, gitlinks, docstrings) and a github_owner that differs
from the author/name tokens (README badge URLs).
"""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from generate_plugin_repo import (  # noqa: E402
    PROFILE_SUBMODULE_BUILD,
    PluginParams,
    gen_cspell_json,
    generate_plugin_repo,
)
from standardize_plugin import _CSPELL_BASE_WORDS  # noqa: E402


def _params() -> PluginParams:
    return PluginParams(
        name="sample-sub",
        description="A sample plugin",
        author="Jane Doe",
        author_email="jane@example.com",
        github_owner="janedoe",
        marketplace="my-market",
    )


def test_gen_cspell_json_seeds_github_owner_and_author() -> None:
    words = json.loads(gen_cspell_json(_params(), []))["words"]
    assert "janedoe" in words
    assert "jane" in words


def test_base_words_include_submodule_build_stems() -> None:
    for stem in ("submod", "submods", "gitlink", "gitlinks", "docstrings"):
        assert stem in _CSPELL_BASE_WORDS


def test_submodule_build_publish_py_passes_cspell(tmp_path: Path) -> None:
    cspell = shutil.which("cspell")
    if cspell is None:
        pytest.skip("cspell is not on PATH")
    target = tmp_path / "plugin"
    target.mkdir()
    generate_plugin_repo(target, _params(), profile=PROFILE_SUBMODULE_BUILD)
    publish = target / "scripts" / "publish.py"
    assert "submodule-build profile section" in publish.read_text(encoding="utf-8")
    proc = subprocess.run(  # noqa: S603
        [
            cspell,
            "lint",
            "--no-progress",
            "--no-summary",
            "--config",
            ".cspell.json",
            "scripts/publish.py",
        ],
        cwd=target,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
