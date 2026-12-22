"""TRDD-K7UDCVTD: a hook script named through a plugin-root operator form is still checked.

``validate_hook.extract_script_paths`` resolved only ``${CLAUDE_PLUGIN_ROOT}`` and
``$CLAUDE_PLUGIN_ROOT``. A command written ``${CLAUDE_PLUGIN_ROOT:-.}/x.sh`` kept its
``$``, so the script was dropped without a finding and never linted. The unbraced
form was a plain substring replace, so ``$CLAUDE_PLUGIN_ROOTX`` became ``<root>X``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).resolve().parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from validate_hook import extract_script_paths, validate_hooks  # noqa: E402
from validate_xref import (  # noqa: E402
    HOOK_SCRIPT_PATTERN,
    extract_script_paths_from_hooks,
)

ROOT = Path("/plug")

SAME_ROOT = [
    "bash ${CLAUDE_PLUGIN_ROOT:-.}/s/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT-.}/s/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT:=/opt/p}/s/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT=/opt/p}/s/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT?}/s/x.sh",
    'bash "${CLAUDE_PLUGIN_ROOT:?not set}"/s/x.sh',
    # The default word holds what the tokenizer splits on.
    "bash ${CLAUDE_PLUGIN_ROOT:?not set; stop}/s/x.sh",
    # One nested expansion inside the default.
    "bash ${CLAUDE_PLUGIN_ROOT:-${PWD}}/s/x.sh",
    "${CLAUDE_PLUGIN_ROOT:-.}/s/x.sh",
]

OTHER_PATH = [
    # `+` expands to the alternative word, not to the root.
    "bash ${CLAUDE_PLUGIN_ROOT:+/alt}/s/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT+/alt}/s/x.sh",
    # Other variables whose names start with the same text.
    "bash $CLAUDE_PLUGIN_ROOTX/s/x.sh",
    "bash $CLAUDE_PLUGIN_ROOT_EXTRA/s/x.sh",
    "bash ${CLAUDE_PLUGIN_ROOT_EXTRA:-.}/s/x.sh",
]


@pytest.mark.parametrize("command", SAME_ROOT)
def test_operator_form_resolves_to_the_plugin_root(command: str) -> None:
    assert [r.path for r in extract_script_paths(command, ROOT)] == [ROOT / "s/x.sh"]
    assert HOOK_SCRIPT_PATTERN.findall(command) == ["s/x.sh"]


@pytest.mark.parametrize("command", OTHER_PATH)
def test_other_expansions_are_not_resolved_to_the_plugin_root(command: str) -> None:
    assert extract_script_paths(command, ROOT) == []
    assert HOOK_SCRIPT_PATTERN.findall(command) == []


def test_plain_forms_and_a_windows_root_still_resolve() -> None:
    for command in ("bash ${CLAUDE_PLUGIN_ROOT}/x.sh", "bash $CLAUDE_PLUGIN_ROOT/x.sh"):
        # `\\1` and `\\g` would be read as group references in a re.sub string.
        refs = extract_script_paths(command, Path("C:\\1\\g"))
        assert [str(r.path) for r in refs] == ["C:\\1\\g/x.sh"]


def test_exec_form_args_are_not_expanded_by_a_shell() -> None:
    assert extract_script_paths("bash", ROOT, args=["${CLAUDE_PLUGIN_ROOT:-.}/s/x.sh"]) == []


@pytest.mark.parametrize("spelling", ["${CLAUDE_PLUGIN_ROOT}", "${CLAUDE_PLUGIN_ROOT:-.}"])
def test_a_script_named_through_either_spelling_is_checked(tmp_path: Path, spelling: str) -> None:
    script = tmp_path / "s" / "x.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    script.chmod(0o644)
    hooks_file = tmp_path / "hooks" / "hooks.json"
    hooks_file.parent.mkdir()
    hook = {"type": "command", "command": f"{spelling}/s/x.sh"}
    data = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}
    hooks_file.write_text(json.dumps(data), encoding="utf-8")
    report = validate_hooks(hooks_file, tmp_path)
    # A script run directly needs its execute bit; only a resolved script is checked for it.
    assert [r.message for r in report.results if "executable" in r.message.lower() and "x.sh" in r.message]


@pytest.mark.parametrize("spelling", ["${CLAUDE_PLUGIN_ROOT}", "${CLAUDE_PLUGIN_ROOT:-.}"])
def test_a_missing_script_is_left_to_the_cross_reference_check(tmp_path: Path, spelling: str) -> None:
    hooks_file = tmp_path / "hooks" / "hooks.json"
    hooks_file.parent.mkdir()
    hook = {"type": "command", "command": f"bash {spelling}/s/missing.sh"}
    data = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}
    hooks_file.write_text(json.dumps(data), encoding="utf-8")
    assert not [r for r in validate_hooks(hooks_file, tmp_path).results if "Script not found" in r.message]
    assert extract_script_paths_from_hooks(data) == ["s/missing.sh"]


def test_a_missing_absolute_script_beside_an_operator_form_is_still_reported(tmp_path: Path) -> None:
    root = tmp_path / "plug"
    hooks_file = root / "hooks" / "hooks.json"
    hooks_file.parent.mkdir(parents=True)
    outside = tmp_path / "elsewhere" / "b.sh"
    hook = {"type": "command", "command": f"bash ${{CLAUDE_PLUGIN_ROOT:-.}}/a.sh; bash {outside}"}
    data = {"hooks": {"PreToolUse": [{"matcher": "Bash", "hooks": [hook]}]}}
    hooks_file.write_text(json.dumps(data), encoding="utf-8")
    messages = [r.message for r in validate_hooks(hooks_file, root).results if "Script not found" in r.message]
    assert messages == [f"Script not found: {outside}"]
