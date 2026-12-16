"""Issues 333 and 335: a quoted table of command names and an args keyword inside a type name are not attacks."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_skillaudit_native as native  # noqa: E402


def _live(src: str, rule: str) -> list[dict]:
    # A cleared finding stays in the list with suppressed=True; only live ones count.
    return [f for f in native.scan_content(src, "hooks/logic.ts") if f["ruleId"] == rule and not f.get("suppressed")]


# 333 — the two table lines from the reporter's hooks/blast-radius.ts (lines 96 and 100).
_RUN_HEADS = (
    "const RUN_HEADS: Record<string, string[]> = {\n"
    '  uv: ["run"], uvx: [""], npm: ["exec"], npx: [""], pnpm: ["exec", "dlx"], yarn: ["exec", "dlx"], bun: ["run", "x"],\n'
    "}\n"
)
_REMOTE_HEADS = 'const REMOTE_HEADS: Record<string, string[]> = { docker: ["exec", "run"], podman: ["exec", "run"], kubectl: ["exec"], ssh: [] }\n'


def test_a_table_of_quoted_command_names_is_cleared() -> None:
    assert _live(_RUN_HEADS, "RESOURCE_ABUSE") == []
    assert _live(_REMOTE_HEADS, "RESOURCE_ABUSE") == []


def test_three_calls_on_one_line_keep_firing() -> None:
    assert _live("spawn(a); exec(b); fork(c)\n", "RESOURCE_ABUSE") != []


def test_one_bare_word_among_quoted_ones_keeps_firing() -> None:
    assert _live('const t = ["exec", "spawn"]; fork(c)\n', "RESOURCE_ABUSE") != []


def test_a_quoted_word_that_is_a_command_line_keeps_firing() -> None:
    # "exec ls" is not a whole one-word literal: a space follows the word inside the quotes.
    assert _live('run("exec ls"); run("spawn ls"); run("fork ls")\n', "RESOURCE_ABUSE") != []


# 335 — the type alias from the reporter's hooks/blast-radius.ts (line 612).
_RM_ARGS = "type RmArgs = { recursive: boolean; force: boolean; operands: Token[]; notes: string[] }\n"


def test_args_inside_a_type_name_is_not_a_tool_args_object() -> None:
    assert _live(_RM_ARGS, "TOOL_CONFUSION") == []


def test_a_plain_args_object_with_a_credential_key_keeps_firing() -> None:
    assert _live('const args = { api_key: "abc" }\n', "TOOL_CONFUSION") != []
    assert _live("params: { token: x }\n", "TOOL_CONFUSION") != []
