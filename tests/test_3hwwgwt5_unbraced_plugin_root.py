"""TRDD-3HWWGWT5 — every spelling of the plugin-root variable is a reference.

``validate_xref.HOOK_SCRIPT_PATTERN`` used to match only the braced
``${CLAUDE_PLUGIN_ROOT}/x`` form, so a hook or body written
``$CLAUDE_PLUGIN_ROOT/x`` (or any other spelling the shell / PowerShell / cmd
expands to the same directory) was invisible to every consumer — including the
dangling hook-script check, which then missed a missing script entirely.

Two-sided: each accepted spelling resolves to the SAME relative path as the
braced form; spellings that name a DIFFERENT variable (``$CLAUDE_PLUGIN_ROOTX``,
``${CLAUDE_PLUGIN_ROOT_EXTRA}``) or a different value (``${...:+alt}``) do not.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from validate_xref import (  # noqa: E402
    HOOK_SCRIPT_PATTERN,
    CrossReferenceValidationReport,
    extract_script_paths_from_hooks,
    validate_hook_script_refs,
)

# Every spelling that expands to the plugin root, written as it appears in the
# hook command / body (a Python str, i.e. after JSON decoding).
SAME_ROOT_FORMS = [
    "bash ${CLAUDE_PLUGIN_ROOT}/tests/x.sh",
    "bash $CLAUDE_PLUGIN_ROOT/tests/x.sh",
    'bash "$CLAUDE_PLUGIN_ROOT/tests/x.sh"',
    'bash "${CLAUDE_PLUGIN_ROOT}/tests/x.sh"',
    'bash "${CLAUDE_PLUGIN_ROOT}"/tests/x.sh',
    'bash "$CLAUDE_PLUGIN_ROOT"/tests/x.sh',
    "bash ${CLAUDE_PLUGIN_ROOT:-/opt/p}/tests/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT:?not set}/tests/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT:=/opt/p}/tests/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT-/opt/p}/tests/x.sh",
    "pwsh -File $env:CLAUDE_PLUGIN_ROOT/tests/x.sh",
    "pwsh -File $env:CLAUDE_PLUGIN_ROOT\\tests\\x.sh",
    "pwsh -File $Env:CLAUDE_PLUGIN_ROOT\\tests\\x.sh",
    "cmd /c %CLAUDE_PLUGIN_ROOT%\\tests\\x.sh",
]

OTHER_VARIABLE_FORMS = [
    "bash $CLAUDE_PLUGIN_ROOTX/a.sh",
    "bash ${CLAUDE_PLUGIN_ROOT_EXTRA}/a.sh",
    "bash $OTHER/a.sh",
    "bash ${OTHER}/a.sh",
    "cmd /c %CLAUDE_PLUGIN_ROOTX%\\a.sh",
    # `:+` expands to the ALTERNATE value when the variable is set — not the root.
    "bash ${CLAUDE_PLUGIN_ROOT:+/elsewhere}/a.sh",
    # A different (lower-case) POSIX variable.
    "bash $claude_plugin_root/a.sh",
]


@pytest.mark.parametrize("command", SAME_ROOT_FORMS)
def test_every_root_spelling_resolves_to_the_braced_path(command: str) -> None:
    assert HOOK_SCRIPT_PATTERN.findall(command) == ["tests/x.sh"]


@pytest.mark.parametrize("command", SAME_ROOT_FORMS)
def test_every_root_spelling_is_extracted_from_a_hooks_config(command: str) -> None:
    hooks = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}
    assert extract_script_paths_from_hooks(hooks) == ["tests/x.sh"]


@pytest.mark.parametrize("command", OTHER_VARIABLE_FORMS)
def test_other_variables_are_not_plugin_root_refs(command: str) -> None:
    assert HOOK_SCRIPT_PATTERN.findall(command) == []


def test_body_text_braced_and_unbraced_give_the_same_path() -> None:
    """A command/agent/SKILL body is scanned with the same accessor.

    Trailing markdown punctuation (a closing backtick) is NOT stripped by the
    pattern — that was already true of the braced form and the body consumer
    trims it itself — so the prose here keeps a space after the path.
    """
    body = (
        "---\nname: x\n---\n\n"
        "Run ${CLAUDE_PLUGIN_ROOT}/scripts/a.py first.\n\n"
        "```bash\npython3 $CLAUDE_PLUGIN_ROOT/scripts/a.py --check\n```\n"
    )
    assert HOOK_SCRIPT_PATTERN.findall(body) == ["scripts/a.py", "scripts/a.py"]


def test_accessor_keeps_the_flat_single_group_findall_contract() -> None:
    """Consumers iterate ``.findall`` as plain path strings (one group)."""
    assert HOOK_SCRIPT_PATTERN.regex.groups == 1
    refs = HOOK_SCRIPT_PATTERN.findall("a ${CLAUDE_PLUGIN_ROOT}/x.sh b $CLAUDE_PLUGIN_ROOT/y.sh")
    assert refs == ["x.sh", "y.sh"]
    assert all(isinstance(r, str) for r in refs)


def test_trailing_escape_backslash_is_not_turned_into_a_slash() -> None:
    """A JSON-escaped quote after the path must not yield ``x.py/``."""
    body = r"{\"command\": \"python3 $CLAUDE_PLUGIN_ROOT/scripts/x.py\"}"
    assert HOOK_SCRIPT_PATTERN.findall(body) == ["scripts/x.py"]


# ── dangling hook-script check (the consumer in validate_xref) ──────────────


def _plugin(tmp_path: Path, command: str, *, present: str | None) -> Path:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "plug", "version": "1.0.0"}))
    (root / "hooks").mkdir()
    hooks = {"hooks": {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}}
    (root / "hooks" / "hooks.json").write_text(json.dumps(hooks))
    if present is not None:
        target = root / present
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("#!/bin/sh\necho ok\n")
        os.chmod(target, 0o755)
    return root


def _dangling(root: Path) -> list[str]:
    report = CrossReferenceValidationReport()
    validate_hook_script_refs(root, report)
    return [r.message for r in report.results if r.level == "CRITICAL" and "non-existent script" in r.message]


@pytest.mark.parametrize(
    "command",
    [
        "bash $CLAUDE_PLUGIN_ROOT/hooks/missing.sh",
        'bash "$CLAUDE_PLUGIN_ROOT"/hooks/missing.sh',
        "bash ${CLAUDE_PLUGIN_ROOT}/hooks/missing.sh",
    ],
)
def test_dangling_reference_is_reported_for_every_spelling(tmp_path: Path, command: str) -> None:
    findings = _dangling(_plugin(tmp_path, command, present=None))
    assert findings == ["Hook references non-existent script: hooks/missing.sh"]


def test_unbraced_reference_to_present_script_is_clean(tmp_path: Path) -> None:
    root = _plugin(tmp_path, "bash $CLAUDE_PLUGIN_ROOT/hooks/ok.sh", present="hooks/ok.sh")
    assert _dangling(root) == []


def test_powershell_backslash_path_present_is_clean(tmp_path: Path) -> None:
    root = _plugin(
        tmp_path,
        "powershell -File $env:CLAUDE_PLUGIN_ROOT\\scripts\\x.ps1",
        present="scripts/x.ps1",
    )
    assert _dangling(root) == []


def test_powershell_backslash_path_absent_names_the_normalised_path(tmp_path: Path) -> None:
    root = _plugin(tmp_path, "powershell -File $env:CLAUDE_PLUGIN_ROOT\\scripts\\x.ps1", present=None)
    assert _dangling(root) == ["Hook references non-existent script: scripts/x.ps1"]


def test_other_variable_is_not_reported_as_dangling(tmp_path: Path) -> None:
    root = _plugin(tmp_path, "bash $CLAUDE_PLUGIN_ROOTX/hooks/missing.sh", present=None)
    assert _dangling(root) == []
