#!/usr/bin/env python3
"""The ruff --target-version=py312 flag is for CPV's own checkout only (lint_python and TOOL_POLICY["ruff"]).

WHY: --isolated drops a target-version, and CPV requires Python 3.12, so lint_python passes the flag only when
own_repo is True. A third-party plugin keeps ruff's default, and run_tool refuses any other ruff target version.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_lint_engine as cle  # noqa: E402
import cpv_lint_sandbox as sb  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _ruff_argv(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, own_repo: bool) -> tuple[str, ...]:
    """Run lint_python with the sandbox faked and return the extra_args that ruff would receive."""
    calls: list[tuple[str, tuple[str, ...]]] = []

    def fake_run_sandboxed(tool, *_args, **kwargs):
        calls.append((tool, tuple(kwargs.get("extra_args", ()))))
        return None, True

    monkeypatch.setattr(cle, "_run_sandboxed", fake_run_sandboxed)
    monkeypatch.setattr(cle, "_resolve", lambda tool_name: [tool_name])
    target = tmp_path / "plugin"
    target.mkdir()
    source = target / "a.py"
    source.write_text("x = 1\n", encoding="utf-8")
    cle.lint_python(target, [source], ValidationReport(), own_repo=own_repo)
    ruff = [argv for tool, argv in calls if tool == "ruff"]
    assert len(ruff) == 1, f"control failed: expected exactly one ruff call, saw {calls}"
    return ruff[0]


def test_own_repo_passes_py312_target_right_after_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    argv = _ruff_argv(monkeypatch, tmp_path, own_repo=True)
    assert argv[:2] == ("check", "--target-version=py312"), (
        f"own_repo=True must pass --target-version=py312 right after 'check', got {argv}"
    )


def test_third_party_plugin_gets_no_target_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    argv = _ruff_argv(monkeypatch, tmp_path, own_repo=False)
    assert argv[0] == "check", f"control failed: ruff argv should start with 'check', got {argv}"
    targets = [arg for arg in argv if arg.startswith("--target-version")]
    assert not targets, f"own_repo=False must not pass a target version, got {targets}"


def test_run_tool_refuses_a_ruff_target_version_off_the_allowlist(tmp_path: Path) -> None:
    target = tmp_path / "plugin"
    target.mkdir()
    (target / "a.py").write_text("x = 1\n", encoding="utf-8")
    assert "--target-version=py312" in sb.TOOL_POLICY["ruff"].allowed_extra_args, (
        "control failed: --target-version=py312 is not on the ruff allowlist"
    )
    with sb.build_mirror(target, [target / "a.py"], "ruff") as mirror:
        with pytest.raises(sb.SandboxError, match="allowlist"):
            sb.run_tool(
                "ruff",
                mirror,
                mirror.paths(),
                target_root=target,
                timeout=5,
                extra_args=("--target-version=py39",),
            )
