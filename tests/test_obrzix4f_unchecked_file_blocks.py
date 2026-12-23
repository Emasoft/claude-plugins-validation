"""TRDD-OBRZIX4F: a file that a linter never read must not pass a strict scan."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_lint_engine as engine  # noqa: E402
import cpv_lint_sandbox as sandbox  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402


def _stand_in(monkeypatch: pytest.MonkeyPatch, timeouts: int) -> list[float]:
    """run_tool that times out ``timeouts`` times and then finds nothing; returns the deadlines it was given."""
    seen: list[float] = []

    def run(tool, _mirror, paths, **kwargs):
        seen.append(kwargs["timeout"])
        if len(seen) > timeouts:
            return sandbox.ToolResult(tool, 0)
        text = f"{tool} timed out after {kwargs['timeout']}s; {len(paths)} file(s) not linted (TRDD-Y633WUHQ)"
        return sandbox.ToolResult(tool, None, rows=[sandbox.SandboxRow(sandbox.SKIP_SEVERITY, "timed-out", text, None, tool)])

    monkeypatch.setattr(sandbox, "run_tool", run)
    monkeypatch.setattr(engine, "_resolve", lambda name: [name])
    monkeypatch.delenv("PLUGIN_REPO_LINT_TIMEOUT", raising=False)
    return seen


def _lint(tmp_path: Path) -> tuple[bool, ValidationReport]:
    script = tmp_path / "bin" / "slow.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/bash\necho hi\n", encoding="utf-8")
    report = ValidationReport()
    return engine.lint_shell(tmp_path, [script], report), report


def test_one_timeout_leaves_no_trace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _stand_in(monkeypatch, 1)
    ok, report = _lint(tmp_path)
    assert ok is True
    assert [r.level for r in report.results] == ["PASSED"]
    assert seen == [60.0, 180.0], "the second try must get more time than the first"


def test_two_timeouts_block_and_name_the_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _stand_in(monkeypatch, 9)
    ok, report = _lint(tmp_path)
    assert ok is False
    assert len(seen) == 2, "no third try"
    assert [(r.level, r.file) for r in report.results] == [("MINOR", "bin/slow.sh")]
    assert "NOT CHECKED" in report.results[0].message and "180.0s" in report.results[0].message
    assert report.exit_code_strict() != 0


def test_an_unchecked_file_is_never_cached(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _stand_in(monkeypatch, 9)
    _, report = _lint(tmp_path)
    assert engine._report_has_non_cacheable_outcome(report)


@pytest.mark.parametrize(("timeouts", "level"), [(1, "PASSED"), (2, "MINOR")])
def test_cargo_clippy_follows_the_same_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeouts: int, level: str
) -> None:
    (tmp_path / "Cargo.toml").write_text("[package]\nname = \"p\"\nversion = \"0.1.0\"\n", encoding="utf-8")
    (tmp_path / "main.rs").write_text("fn main() {}\n", encoding="utf-8")
    seen: list[float] = []

    def clippy(cmd, *, cwd, timeout):
        seen.append(timeout)
        if len(seen) <= timeouts:
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(sandbox, "run_tool", lambda tool, *_a, **_k: sandbox.ToolResult(tool, 0))
    monkeypatch.setattr(engine, "_resolve", lambda name: [name])
    monkeypatch.setattr(engine, "_run_linter", clippy)
    monkeypatch.delenv("PLUGIN_REPO_LINT_TIMEOUT", raising=False)
    report = ValidationReport()
    ok = engine.lint_rust(tmp_path, [tmp_path / "main.rs"], report, allow_compile=True)
    assert seen == [110.0, 330.0]
    assert ok is (level == "PASSED")
    assert any("NOT CHECKED" in r.message and r.level == "MINOR" for r in report.results) is (level == "MINOR")


@pytest.mark.skipif(sys.platform == "win32", reason="the slow tool is a shell script")
def test_a_real_tool_that_is_slow_once_is_read_on_the_second_try(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """End to end through the sandbox: the first run hangs and is killed, the second one reports its finding."""
    tool = tmp_path / "tools" / "shellcheck"
    tool.parent.mkdir()
    row = "[{\"file\": \"a.sh\", \"line\": 2, \"level\": \"error\", \"code\": 1, \"message\": \"found\"}]"
    tool.write_text(
        f"#!/bin/sh\nif [ -e {tmp_path}/again ]; then echo '{row}'; exit 1; fi\n: > {tmp_path}/again\nsleep 30\n",
        encoding="utf-8",
    )
    tool.chmod(0o755)
    monkeypatch.setattr(sandbox, "_resolve_tool_prefix", lambda _tool: [str(tool)])
    monkeypatch.setattr(engine, "_resolve", lambda _tool: [str(tool)])
    monkeypatch.setattr(engine, "_LINTER_PER_FILE_TIMEOUT_DEFAULT", 2.0)
    monkeypatch.delenv("PLUGIN_REPO_LINT_TIMEOUT", raising=False)
    plugin = tmp_path / "plugin"
    plugin.mkdir()
    (plugin / "a.sh").write_text("#!/bin/bash\necho hi\n", encoding="utf-8")
    report = ValidationReport()
    assert engine.lint_shell(plugin, [plugin / "a.sh"], report) is False
    assert [(r.level, r.file) for r in report.results] == [("MAJOR", "a.sh")]
