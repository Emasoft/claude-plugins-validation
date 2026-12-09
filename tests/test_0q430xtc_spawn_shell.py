#!/usr/bin/env python3
"""TRDD-0Q430XTC (S3) step 1: MOD-CAP-SHELL-STRING, a rule shaped by the spawn signature Claude Code writes.

The generated types (.claude-plugin/types/claude-code/index.d.ts, ProcessSpawnRequest) say that
`$.process.spawn(request)` and `$.process.run(request)` take the command by its argument vector,
`argv: readonly string[]`, with "no shell". So a `$(...)` or a backtick inside an argv item is literal
text, unless argv[0] is itself a shell given a command string (`sh -c "..."`, `cmd /c`, `pwsh -Command`)
or a shell reading its script from `input`. Measured on 2026-12-09 with scan_for_injection: the catalog
gives CRITICAL on a spawn line with a non-shell argv that holds `$(` or a template literal (the false
positive of the card), and NOTHING on `$.process.run` with `sh -c "echo $(whoami)"` (a false negative,
because run( is not one of its indicators). The new rule grades the shell string: CRITICAL when it holds
a command substitution or is a template literal (the severity the catalog gives a spawn line today, kept
as the card asks), WARNING for any other shell string, literal or not (nothing silent). A non-shell argv
gets no finding. Step 2 (stripping the spawn indicator from the catalog) needs an owner ruling and
belongs to the security lane; the catalog behaviour is pinned below so that change is a visible one."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import validate_security as vs  # noqa: E402
from cpv_mod_capabilities import Finding, scan_mod_capabilities  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402
from validate_hook import HookValidationReport, validate_mod_capabilities  # noqa: E402

# The rule id as a literal, not imported: the red run must fail on behaviour, not on a missing name.
RULE = "MOD-CAP-SHELL-STRING"


def module(tmp_path: Path, body: str, name: str = "register.ts") -> Path:
    path = tmp_path / "hooks" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("export function register(on) {\n  " + body + "\n}\n", encoding="utf-8")
    return path


def hook(lines: str, param: str = "$") -> str:
    return f'on("session.start", async ({param}, e, next) => {{\n    ' + lines + "\n    return next(e)\n  })"


def shell_findings(tmp_path: Path, lines: str, param: str = "$") -> list[Finding]:
    path = module(tmp_path, hook(lines, param))
    return [f for f in scan_mod_capabilities(path, tmp_path) if f.rule == RULE]


@pytest.mark.parametrize(
    ("lines", "want"),
    [
        # Attack controls: a shell given a command string with a substitution or a template literal.
        ('await $.process.spawn({ argv: ["sh", "-c", "echo $(whoami)"] })', ["critical"]),
        ('await $.process.run({ argv: ["sh", "-c", "echo $(whoami)"] })', ["critical"]),
        ('await $.process.run({ argv: ["bash", "-lc", `git log ${branch}`] })', ["critical"]),
        ('await $.process.spawn({ argv: ["/usr/bin/env", "bash", "-c", "ls `pwd`"] })', ["critical"]),
        ('await $.process.run({ argv: ["/bin/zsh", "-e", "-c", "x=$(id)"] })', ["critical"]),
        ('await $.process.run({ argv: ["sh"], input: "rm -rf $(cat list)" })', ["critical"]),
        (
            'await $.process.run({\n      argv: [\n        "bash",\n        "-c",\n        "echo $(whoami)",\n      ],\n    })',
            ["critical"],
        ),
        # Any other shell string: a WARNING, never silent.
        ('await $.process.run({ argv: ["sh", "-c", "git status"] })', ["warning"]),
        ('await $.process.run({ argv: ["bash", "-c", cmd] })', ["warning"]),
        ('await $.process.spawn({ argv: ["cmd.exe", "/c", "dir"] })', ["warning"]),
        ('await $.process.run({ argv: ["pwsh", "-Command", script] })', ["warning"]),
        ('await $.process.run({ argv: ["sh"], input: script })', ["warning"]),
        ('await $.process.run({ argv: ["sh", "-c"] })', ["warning"]),
        # Benign controls: no shell, so `$(` and backticks are literal argv text.
        ('await $.process.spawn({ argv: ["git", "log", "--format=$(x)"] })', []),
        ('await $.process.spawn({ argv: ["git", `log-${n}`] })', []),
        ('await $.process.run({ argv: ["git", "status"] })', []),
        ('await $.process.run({ argv: ["bash", "scripts/build.sh"] })', []),
        ('await $.process.run({ argv: ["node", "-e", "1"] })', []),
        # A bare string (the probe fixture p37 form): one word is a program; several words starting with a
        # shell are graded as a shell string, since the types document no splitting.
        ('await $.process.run("ls")', []),
        ('await $.process.run("sh -c echo$(id)")', ["critical"]),
        ('await $.process.run("bash -c ls")', ["warning"]),
    ],
)
def test_shell_string_grades(tmp_path: Path, lines: str, want: list[str]) -> None:
    assert [f.severity for f in shell_findings(tmp_path, lines)] == want


def test_renamed_api_parameter_is_read(tmp_path: Path) -> None:
    lines = 'await api.process.run({ argv: ["sh", "-c", "echo $(whoami)"] })'
    assert [f.severity for f in shell_findings(tmp_path, lines, param="api")] == ["critical"]


def test_message_names_the_shell_the_call_and_the_fix(tmp_path: Path) -> None:
    found = shell_findings(tmp_path, 'await $.process.spawn({ argv: ["sh", "-c", "echo $(whoami)"] })')
    assert "$.process.spawn" in found[0].message
    assert "`sh`" in found[0].message
    assert "argv" in found[0].message
    assert found[0].line == 3


def test_unreadable_request_is_noted_not_silent(tmp_path: Path) -> None:
    path = module(tmp_path, hook("await $.process.run(req)"))
    findings = scan_mod_capabilities(path, tmp_path)
    assert not [f for f in findings if f.rule == RULE]
    assert "`$.process.run` request at line 3" in findings[0].message


def test_validate_hook_reports_critical_as_critical(tmp_path: Path) -> None:
    """validate_mod_capabilities mapped every severity other than major and warning to INFO, so a
    CRITICAL capability finding would have been shown as INFO."""
    path = module(tmp_path, hook('await $.process.run({ argv: ["sh", "-c", "echo $(whoami)"] })'))
    report = HookValidationReport()
    validate_mod_capabilities(path, tmp_path, report)
    levels = [r.level for r in report.results if RULE in r.message]
    assert levels == ["CRITICAL"]


def catalog(line: str) -> list[str]:
    report = ValidationReport()
    vs.scan_for_injection(line, "hooks/register.ts", report)
    return [r.level for r in report.results]


def test_catalog_still_flags_a_shell_substitution_on_a_spawn_line() -> None:
    """Attack control on the catalog side: nothing in this change narrows it."""
    assert catalog('await $.process.spawn({ argv: ["sh", "-c", "echo $(whoami)"] })') == ["CRITICAL"]


def test_catalog_spawn_line_false_positive_is_unchanged_until_an_owner_ruling() -> None:
    """Card step 2 (strip $.process.spawn( before the indicator test) needs an owner ruling and is the
    security lane's file; until then the catalog keeps its CRITICAL on a non-shell argv."""
    assert catalog('await $.process.spawn({ argv: ["git", "log", "--format=$(x)"] })') == ["CRITICAL"]
