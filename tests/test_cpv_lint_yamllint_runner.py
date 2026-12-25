"""Real-tool YAML configuration isolation regression (TRDD-Y633WUHQ)."""

import os
import shutil
import subprocess
from dataclasses import replace
from importlib import import_module
from pathlib import Path

import pytest


def test_yamllint_preserves_cpv_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = shutil.which("yamllint")
    if found is None:
        pytest.skip("yamllint is not installed")
    launcher = Path(found).resolve(strict=True)
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    sb = import_module("cpv_lint_sandbox")
    assert Path(sb.__file__).resolve() == scripts / "cpv_lint_sandbox.py"
    policy = sb.TOOL_POLICY["yamllint"]
    cpv_config = scripts / "cpv_lint_configs" / "cpv-yamllint.yaml"

    target = tmp_path / "target"
    target.mkdir()
    source = target / "sample.yaml"
    source.write_text("enabled: yes\nitem: one\nitem: two\n", encoding="utf-8")
    config = "extends: relaxed\nrules:\n  truthy:\n    level: error\n"
    local = target / ".yamllint"
    local.write_text(config, encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir()
    side = home / "control.yaml"
    side.write_text(config, encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("YAMLLINT_CONFIG_FILE", str(side))
    control_env = {"HOME": str(home), "PATH": os.defpath, "LC_ALL": "C"}
    if os.name == "nt":
        control_env["SystemRoot"] = os.environ["SystemRoot"]
    control = subprocess.run(
        [str(launcher), "--config-file", str(side), "--format", "parsable", str(source)],
        cwd=home,
        env=control_env,
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=300,
    )
    assert control.returncode == 1, (control.stdout, control.stderr)
    assert "(truthy)" in control.stdout and "(key-duplicates)" in control.stdout, control.stdout

    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda tool: [str(launcher)])
    with sb.build_mirror(target, [source, local], "yamllint") as mirror:
        assert len(mirror.paths()) == 1 and mirror.excluded == [".yamllint"]
        monkeypatch.setitem(sb.TOOL_POLICY, "yamllint", replace(policy, measured=False))
        blocked = sb.run_tool("yamllint", mirror, mirror.paths(), target_root=target, timeout=300.0)
        assert blocked.spawned == 0 and blocked.returncode is None
        assert [row.code for row in blocked.rows] == ["tool-not-verified"]

        monkeypatch.setitem(sb.TOOL_POLICY, "yamllint", replace(policy, measured=True))
        result = sb.run_tool("yamllint", mirror, mirror.paths(), target_root=target, timeout=300.0)
        assert result.spawned == 1 and result.returncode == 1, result
        assert not result.rows, result.rows
        assert result.argv is not None and str(cpv_config) in result.argv
        assert "(key-duplicates)" in result.stdout and "(truthy)" not in result.stdout, result
        assert str(source) in result.stdout and str(mirror.root) not in result.stdout, result
    assert not mirror.root.exists()
