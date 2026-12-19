#!/usr/bin/env python3
"""Issue 268 item 2: a skill that registers tools may say `tool` in its name.

All cases run through validate_skill on a fixture SKILL.md, so the body that
validate_skill parses is the one the name check sees.
"""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from validate_skill_comprehensive import validate_skill  # noqa: E402

VAGUE_PREFIX = "Skill name uses vague/generic word(s)"


def _vague_messages(tmp_path: Path, name: str, body: str) -> list[str]:
    skill_dir = tmp_path / name
    skill_dir.mkdir()
    (skill_dir / "SKILL.md").write_text(
        f"---\nname: {name}\ndescription: Registers session tools for the mod runtime. Use when wiring tools.\n---\n\n"
        f"# {name}\n\n{body}\n",
        encoding="utf-8",
    )
    report = validate_skill(skill_dir)
    return [r.message for r in report.results if r.message.startswith(VAGUE_PREFIX)]


def test_tool_register_body_clears_vague_tool(tmp_path: Path) -> None:
    body = "Call `$.tool.register({ name: 'ping' })` from the mod to add a tool."
    assert _vague_messages(tmp_path, "x-tool", body) == []


def test_register_tool_body_clears_vague_tools(tmp_path: Path) -> None:
    body = "Call `server.registerTool(\"ping\", handler)` to expose the ping tool."
    assert _vague_messages(tmp_path, "x-tools", body) == []


def test_dollar_tool_api_body_clears_vague_tool(tmp_path: Path) -> None:
    body = "Read the registry with `$.tool.list()` before adding a new one."
    assert _vague_messages(tmp_path, "x-tool", body) == []


def test_mcp_only_body_still_flagged(tmp_path: Path) -> None:
    body = "Use `mcp__github__create_issue` to file the issue."
    messages = _vague_messages(tmp_path, "x-tool", body)
    assert len(messages) == 1
    assert "tool" in messages[0]


def test_no_api_body_still_flagged(tmp_path: Path) -> None:
    body = "Explain how to pick the right tool for the job."
    messages = _vague_messages(tmp_path, "x-tool", body)
    assert len(messages) == 1
    assert "tool" in messages[0]


def test_data_tools_still_flagged_for_data(tmp_path: Path) -> None:
    body = "Call `tool.register('query', handler)` to add the query tool."
    messages = _vague_messages(tmp_path, "data-tools", body)
    assert len(messages) == 1
    assert "word(s): data -" in messages[0]
    assert "tools" not in messages[0].split(" - ")[0]


def test_tool_register_without_dollar_clears_vague_tool(tmp_path: Path) -> None:
    body = "Call `ctx.tool.register(spec)` from the hook."
    assert _vague_messages(tmp_path, "x-tool", body) == []
