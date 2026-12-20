"""Exercise the existing CPV ESLint policy on inert input (TRDD-Y633WUHQ)."""

import json
import os
import shutil
import subprocess
from dataclasses import replace
from importlib import import_module
from pathlib import Path

import pytest


@pytest.mark.skipif(os.name != "posix", reason="requires a POSIX ESLint launcher")
def test_eslint_uses_cpv_config_without_losing_diagnostics(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    found = shutil.which("eslint")
    if found is None:
        pytest.skip("ESLint is not installed")
    launcher = Path(found).resolve(strict=True)
    scripts = Path(__file__).resolve().parents[1] / "scripts"
    monkeypatch.syspath_prepend(str(scripts))
    sb = import_module("cpv_lint_sandbox")
    assert Path(sb.__file__).resolve() == scripts / "cpv_lint_sandbox.py"
    policy = sb.TOOL_POLICY["eslint"]
    target = tmp_path / "target"
    target.mkdir()
    source = target / "sample.js"
    source.write_text("const value = missingName;\n", encoding="utf-8")
    local = target / "eslint.config.mjs"
    # The positive control contains only a literal rule, with no imports or side effects.
    local.write_text("export default [{rules: {semi: [\"error\", \"never\"]}}];\n", encoding="utf-8")
    control = subprocess.run(
        [str(launcher), "--format", "json", str(source)],
        cwd=target,
        env={"PATH": os.environ.get("PATH", os.defpath), "ESLINT_USE_FLAT_CONFIG": "true", "LC_ALL": "C"},
        capture_output=True,
        encoding="utf-8",
        check=False,
        timeout=60,  # was 10 (issue 379): one parallel run timed out here; the cause was not reproduced
    )
    assert control.returncode == 1, (control.stdout, control.stderr)
    # A failing exit code alone does not prove that the local rule ran.
    try:
        report = json.loads(control.stdout)
    except json.JSONDecodeError as exc:
        pytest.fail(f"ESLint control returned invalid JSON: {exc}")
    assert [message["ruleId"] for message in report[0]["messages"]] == ["semi"]

    monkeypatch.setattr(sb, "_resolve_tool_prefix", lambda tool: [str(launcher)])
    with sb.build_mirror(target, [source, local], "eslint") as mirror:
        files = mirror.paths()
        assert len(files) == 1 and Path(files[0]).name == source.name
        assert mirror.excluded == [local.name]
        # WHY unmeasured HERE: eslint is measured in production since commit B3, and this test covers the
        # unmeasured path (spec 2b) by un-measuring it locally.
        monkeypatch.setitem(sb.TOOL_POLICY, "eslint", replace(policy, measured=False))
        refusal = sb.run_tool("eslint", mirror, files, target_root=target, timeout=10.0)
        assert refusal.spawned == 0 and refusal.returncode is None
        assert [row.code for row in refusal.rows] == ["tool-not-verified"]
        monkeypatch.setitem(sb.TOOL_POLICY, "eslint", policy)
        result = sb.run_tool("eslint", mirror, files, target_root=target, timeout=10.0)
        assert result.spawned == 1 and result.returncode == 1 and not result.rows, result
        assert result.argv == [
            str(launcher),
            *policy.no_discovery_args,
            str(files[0]),
        ], result.argv
        assert "no-undef" in result.stdout and "Extra semicolon" not in result.stdout, result
        assert str(source) in result.stdout and str(mirror.root) not in result.stdout, result
    assert not mirror.root.exists()
