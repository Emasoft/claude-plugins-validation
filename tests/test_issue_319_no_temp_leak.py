"""Issue #319: named test helpers and marketplace resolution must not leave cpv* folders in the temp folder.

1,699 top-level cpv* entries were found in a user temp folder. The prefixes traced to source:
cpv_b01_ (tests/test_audit_fix_b01.py), cpv-75- / cpv-75-d- (tests/test_issue_75_class3_sibling_imports.py),
cpv-62- (tests/test_issues_60_61_62_janitor_residual_fps.py), cpv-plugin-clones- (scripts/cpv_marketplace_input.py).
The helpers now create their folders under tmp_path; _expand_marketplace removes its clones when its loop raises.

The metric is the number of TOP-LEVEL entries whose name starts with "cpv" in a private TMPDIR.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

import cpv_marketplace_input as cmi  # noqa: E402

# One file per subprocess pytest run.
_HELPER_TEST_FILES = (
    "test_audit_fix_b01.py",
    "test_issue_75_class3_sibling_imports.py",
    "test_issues_60_61_62_janitor_residual_fps.py",
)


def _cpv_entries(folder: Path) -> list[str]:
    return sorted(p.name for p in folder.iterdir() if p.name.startswith("cpv"))


def _private_env(private: Path) -> dict[str, str]:
    env = dict(os.environ)
    env["TMPDIR"] = str(private)
    env.pop("PYTEST_DEBUG_TEMPROOT", None)
    env.pop("PYTEST_ADDOPTS", None)
    return env


@pytest.mark.parametrize("test_file", _HELPER_TEST_FILES)
def test_helper_test_file_leaves_no_cpv_entry(tmp_path: Path, test_file: str) -> None:
    """Running one converted helper file leaves no top-level cpv* entry in a private TMPDIR."""
    private = tmp_path / "private-tmp"
    private.mkdir()
    before = _cpv_entries(private)
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "--rootdir",
            str(REPO_ROOT),
            str(REPO_ROOT / "tests" / test_file),
        ],
        capture_output=True,
        text=True,
        env=_private_env(private),
        timeout=900,
        check=False,
    )
    after = _cpv_entries(private)  # counted after the child exited (its run-scoped cache dir is gone)
    assert before == []
    assert after == before, f"{test_file} leaked cpv* entries into the private TMPDIR: {after}"
    assert result.returncode == 0, result.stdout + result.stderr


def test_control_counter_sees_a_leaked_cpv_entry(tmp_path: Path) -> None:
    """Still-works control: the same private-TMPDIR count does detect a cpv* folder a child leaves behind."""
    private = tmp_path / "private-tmp"
    private.mkdir()
    subprocess.run(
        [sys.executable, "-c", 'import tempfile; tempfile.mkdtemp(prefix="cpv-319-ctl-")'],
        env=_private_env(private),
        timeout=60,
        check=True,
    )
    assert len(_cpv_entries(private)) == 1


def _local_marketplace(root: Path, repos: list[str]) -> Path:
    market = root / "market"
    (market / ".claude-plugin").mkdir(parents=True)
    plugins = [{"name": repo, "source": {"source": "github", "repo": f"owner/{repo}"}} for repo in repos]
    (market / ".claude-plugin" / "marketplace.json").write_text(json.dumps({"plugins": plugins}), encoding="utf-8")
    return market


def _fake_clone(dest: Path, repo: str) -> Path:
    target = dest / repo
    (target / ".claude-plugin").mkdir(parents=True)
    (target / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": repo}), encoding="utf-8")
    return target


def test_marketplace_clones_removed_when_loop_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An exception mid-loop removes the clones folder and runs the parent cleanup, then propagates."""
    private = tmp_path / "private-tmp"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    calls = {"n": 0, "parent": 0}

    def clone(owner: str, repo: str, dest: Path, branch: str | None = None) -> Path:  # noqa: ARG001
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("simulated crash during the second clone")
        return _fake_clone(dest, repo)

    def parent_cleanup() -> None:
        calls["parent"] += 1

    monkeypatch.setattr(cmi, "_shallow_clone", clone)
    market = _local_marketplace(tmp_path, ["one", "two"])
    with pytest.raises(RuntimeError, match="simulated crash"):
        cmi._expand_marketplace(market, source_url=None, parent_cleanup=parent_cleanup)
    assert _cpv_entries(private) == [], "cpv-plugin-clones-* folder leaked after an exception"
    assert calls["parent"] == 1


def test_control_marketplace_clones_kept_until_last_consumer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Still-works control: on success the clones stay until the LAST consumer cleanup runs."""
    private = tmp_path / "private-tmp"
    private.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(private))
    monkeypatch.setattr(cmi, "_shallow_clone", lambda owner, repo, dest, branch=None: _fake_clone(dest, repo))
    market = _local_marketplace(tmp_path, ["one", "two"])
    resolved = cmi._expand_marketplace(market, source_url=None, parent_cleanup=None)
    assert [r.display_name for r in resolved] == ["one", "two"]
    assert len(_cpv_entries(private)) == 1
    assert all(r.abs_path.is_dir() for r in resolved)
    resolved[0].cleanup_callback()
    assert resolved[1].abs_path.is_dir(), "a live consumer lost its clone"
    resolved[1].cleanup_callback()
    assert _cpv_entries(private) == []
