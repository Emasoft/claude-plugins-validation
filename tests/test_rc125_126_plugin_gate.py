#!/usr/bin/env python3
"""Positive and negative controls for RC-125 / RC-126 through the REAL plugin gate (TRDD-OR7VOOD2).

RC-125 (JavaScript ``Function(...)``) and RC-126 (``new Function(...)``) fired at the
emitter but ``validate_plugin`` -- the ``--strict`` gate publish Gate 3 runs -- dropped
every row, because neither id was in ``_EXECCLASS_RCE_RULE_IDS`` nor Bucket A. The
RC-125 pattern (a word-boundary ``Function`` followed by an open parenthesis) skips a
``Function(`` directly preceded by ``new `` (lane-534), so a ``new Function(`` line fires
RC-126 once; the true-positive test asserts exactly that. These tests drive ``validate_plugin.main()``
with ``--strict``; they never call the ``security`` subcommand or the emitter directly.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

os.environ["CPV_SCAN_CACHE"] = "0"

REPO = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import _extract_rule_id  # noqa: E402

_PLUGIN_JSON = '{{"name": "{name}", "version": "1.0.0", "description": "RC-125/RC-126 plugin-gate positive control."}}'

_SKILL_MD = """\
---
name: x
description: A test skill that does a thing. Use when you need to test the thing in a controlled environment for plugin validation purposes.
---
# X skill

## Steps

1. Do the first thing.
2. Do the second thing.
3. Done.
"""

# Untrusted input (process.argv) fed to the Function constructor: RC-126 must
# reach the --strict verdict as a blocking row.
_TOOL_MJS_NEW_FUNCTION = (
    "const userInput = process.argv[2];\n"
    "const f = new Function(userInput);\n"
    "export default f;\n"
)

# Control: the same tree with JSON.parse in place of the Function constructor.
_TOOL_MJS_JSON_PARSE = (
    "const userInput = process.argv[2];\n"
    "const f = JSON.parse(userInput);\n"
    "export default f;\n"
)


def _build_plugin(tmp_path: Path, name: str, tool_mjs: str) -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "skills" / "x").mkdir(parents=True)
    (root / "bin" / "lib").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(_PLUGIN_JSON.format(name=name), encoding="utf-8")
    (root / "skills" / "x" / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
    (root / "bin" / "lib" / "tool.mjs").write_text(tool_mjs, encoding="utf-8")
    (root / "LICENSE").write_text("MIT License\n\nCopyright (c) 2026\n", encoding="utf-8")
    (root / "README.md").write_text(f"# {name}\n\nTest plugin.\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n*.pyc\n.venv/\n", encoding="utf-8")
    return root


def _run_strict_gate(monkeypatch, capsys, plugin_root: Path) -> tuple[int, dict]:
    """Drive the real ``validate_plugin.main()`` with ``--strict --json``."""
    monkeypatch.setenv("CLAUDE_PRIVATE_USERNAMES", "victim")
    monkeypatch.setenv("CPV_ORCHESTRATOR_PARALLEL", "0")
    monkeypatch.setattr(sys, "argv", ["validate_plugin.py", str(plugin_root), "--strict", "--json"])
    code = vp.main()
    return code, json.loads(capsys.readouterr().out)


def _rc125_126_rows(data: dict) -> list[dict]:
    return [
        r
        for r in data["results"]
        if _extract_rule_id(r["message"]) in ("RC-125", "RC-126")
        and r["level"] in ("CRITICAL", "MAJOR", "MINOR", "NIT")
    ]


def test_new_function_on_argv_blocks_the_strict_gate(tmp_path, monkeypatch, capsys) -> None:
    """A plugin calling `new Function` on argv input blocks --strict as RC-126 (TRDD-OR7VOOD2)."""
    root = _build_plugin(tmp_path, "rc125-gate-mal", _TOOL_MJS_NEW_FUNCTION)
    code, data = _run_strict_gate(monkeypatch, capsys, root)
    rows = _rc125_126_rows(data)
    kept = {_extract_rule_id(r["message"]) for r in rows}
    # lane-534: RC-125 no longer double-counts the `Function(` inside `new Function(`.
    assert kept == {"RC-126"}, f"gate kept {sorted(kept)}; counts={data['counts']}"
    assert any(r["file"] == "bin/lib/tool.mjs" for r in rows), rows
    assert code != 0, f"new Function on untrusted input must block --strict; got {code}"


def test_json_parse_control_has_no_rc125_or_rc126_row(tmp_path, monkeypatch, capsys) -> None:
    """Negative control: the same tree with JSON.parse surfaces no RC-125/RC-126 row (TRDD-OR7VOOD2)."""
    root = _build_plugin(tmp_path, "rc125-gate-ben", _TOOL_MJS_JSON_PARSE)
    _code, data = _run_strict_gate(monkeypatch, capsys, root)
    assert _rc125_126_rows(data) == []


def test_rc125_and_rc126_are_execution_class_ids() -> None:
    """RC-125 and RC-126 are members of the plugin gate's execution-class set (TRDD-OR7VOOD2)."""
    assert {"RC-125", "RC-126"} <= vp._EXECCLASS_RCE_RULE_IDS
