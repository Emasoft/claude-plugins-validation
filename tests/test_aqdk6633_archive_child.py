"""TRDD-AQDK6633 boxes 4 and 9: a `.git` inside an unpacked archive must not hide files in ANY process.

The pre-install scan unpacks an archive and marks its git as untrusted in its OWN memory, but plugin and
marketplace targets are scanned by validate_plugin in a NEW process (and that process starts spawn workers).
These tests go through the real `_run_scan` child, then pin the confirmation contract, the spawn workers and
the git readers that can drop a file. The payload text is test data, never instructions.
"""
from __future__ import annotations

import importlib
import json
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import cpv_ci_preflight
import cpv_pre_install_scan as scan
import cpv_ship_canon
import cpv_validation_common as cvc
import pytest
from cpv_parallel_runner import parallel_scan

# pytest runs in importlib mode, so the tests folder is not on sys.path by itself (spawn workers copy sys.path).
sys.path.insert(0, str(Path(__file__).resolve().parent))
fx = importlib.import_module("_aqdk6633_fixtures")

pytestmark = pytest.mark.skipif(
    shutil.which("git") is None or shutil.which("uv") is None, reason="git or uv not available"
)


def _repo_with_hidden_payload(tmp_path: Path, kind: str) -> Path:
    """One-commit repository: tracked src/, gitignored untracked hidden/, and payloads under .git/extra/."""
    root = fx.make_plugin(tmp_path, manifest=kind == "plugin")
    if kind == "marketplace":
        (root / ".claude-plugin").mkdir()
        (root / ".claude-plugin" / "marketplace.json").write_text(
            json.dumps({"name": "m", "owner": {"name": "o"}, "plugins": []}), encoding="utf-8"
        )
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    fx.write_payloads(root, "hidden")
    fx.init_repo(root)
    fx.git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
    fx.git(root, "commit", "-qm", "fixture")
    assert "hidden/payload.sh" not in fx.tracked(root)
    fx.write_payloads(root, ".git/extra")
    return root


@pytest.mark.parametrize("kind", ["plugin", "marketplace"])
def test_archive_git_hides_nothing_from_the_child_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    monkeypatch.setenv("CPV_SCAN_CACHE", "0")
    tarball = fx.make_tarball(_repo_with_hidden_payload(tmp_path, kind), tmp_path / "plugin.tar.gz")
    sandbox = tmp_path / "sandbox"
    sandbox.mkdir()
    root, _label = scan._fetch_target(str(tarball), sandbox)
    assert scan._detect_target_kind(root) == kind

    _rc, summary = scan._run_scan(root, kind)

    assert not summary.get("error"), summary
    files = {
        str(f.get("file") or "") for f in summary["findings"] if f.get("severity") in ("critical", "major")
    }

    def reported(want: str) -> bool:
        return any(f == want or f.endswith("/" + want) for f in files)

    assert reported("src/payload.sh"), f"SANITY: tracked src/ payload not reported: {sorted(files)}"
    missing = [d for d in ("hidden", ".git/extra") if not reported(f"{d}/payload.sh")]
    assert not missing, f"archive .git hid the payload in {missing}: {sorted(files)}"


@pytest.mark.parametrize(("confirmation", "expected_rc"), [({}, 2), ({"git_distrusted": False}, 2), ({"git_distrusted": True}, 0)])
def test_distrusted_scan_needs_the_child_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, confirmation: dict[str, Any], expected_rc: int
) -> None:
    """A child that did not apply the mark (old build, dropped flag) must never read as a clean scan."""
    root = tmp_path / "unpacked"
    root.mkdir()
    cvc.distrust_git_in(root)
    seen: list[list[str]] = []

    def fake_child(cmd: list[str], *, timeout: float, cwd: Path) -> subprocess.CompletedProcess[str]:
        seen.append(cmd)
        report = {"counts": {"critical": 0, "major": 0}, "results": [], **confirmation}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(report), "")

    monkeypatch.setattr(scan, "_run_in_own_process_group", fake_child)

    rc, summary = scan._run_validate_plugin(root)

    assert "--distrust-git" in seen[0]
    assert rc == expected_rc, summary
    assert bool(summary.get("error")) == (expected_rc == 2)


# Step 4: the mark lives in a module set, which a spawned interpreter does not share.
@pytest.mark.parametrize("pool", [{}, {"hard_kill_after_s": 120.0}], ids=["executor", "supervisor"])
def test_spawn_workers_keep_the_distrust_mark(tmp_path: Path, pool: dict[str, Any]) -> None:
    """spawn workers are new interpreters: without being handed the mark they believe the archived .git."""
    root = _repo_with_hidden_payload(tmp_path, "plugin")
    before = parallel_scan([root], fx.worker_git_is_unproven, n_workers=1, **pool)
    assert [r.findings for r in before] == [[False]], "CONTROL: the worker must see a real repository"

    cvc.distrust_git_in(root)

    after = parallel_scan([root], fx.worker_git_is_unproven, n_workers=1, **pool)
    assert [r.findings for r in after] == [[True]]


# Step 6: no git read of a distrusted tree may drop a file.
def test_no_git_reader_drops_a_file_in_a_distrusted_tree(tmp_path: Path) -> None:
    root = fx.make_plugin(tmp_path)
    (root / ".gitignore").write_text("hidden/\n", encoding="utf-8")
    fx.write_payloads(root, "hidden")
    fx.write_payloads(root, "vendor")
    # node_modules/ is a folder the filesystem walk skips, so only the tracked list can show this file.
    fx.write_payloads(root, "node_modules")
    fx.init_repo(root)
    fx.git(root, "add", "--", ".gitignore", ".claude-plugin", "src")
    fx.git(root, "add", "-f", "--", "node_modules/payload.sh")
    fx.git(root, "commit", "-qm", "fixture")
    assert cvc.is_vendored_path("vendor/payload.sh", root), "CONTROL: a real repository skips vendor/"
    assert "hidden" in (cvc.gitignored_unshipped_paths(root) or set()), "CONTROL: hidden/ is unshipped"
    assert "hidden/payload.sh" not in cpv_ship_canon._shipped_files(root), "CONTROL: tracked files only"
    head = fx.git(root, "rev-parse", "HEAD").stdout.strip()
    fx.git(root, "update-index", "--add", "--cacheinfo", f"160000,{head},sub")
    assert cvc._is_vendored_root_dir("sub", root), "CONTROL: a gitlink exempts its root folder"

    cvc.distrust_git_in(root)

    assert not cvc._is_vendored_root_dir("sub", root)
    assert not cvc.is_vendored_path("vendor/payload.sh", root)
    assert not cvc.is_untracked_in_git("vendor", root)
    assert cvc.gitignored_unshipped_paths(root) == set()
    shipped = cpv_ship_canon._shipped_files(root)
    assert "hidden/payload.sh" in shipped
    assert "src/payload.sh" in shipped
    assert "node_modules/payload.sh" in shipped, "a tracked file in a walk-skipped folder was dropped"
    # The preflight reader falls back to a skip BY NAME when the helper answers None, which would drop it too.
    linted = cpv_ci_preflight._shipped_file_paths(root, ("*.sh",))
    assert "node_modules/payload.sh" in linted
    assert "hidden/payload.sh" in linted
