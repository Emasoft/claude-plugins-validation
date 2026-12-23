"""Issues 333 and 335: a quoted table of command names and an args keyword inside a type name are not attacks."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_skillaudit_native as native  # noqa: E402
from _skillaudit_typescript_context import js_cannot_start_a_process  # noqa: E402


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


_NAMES = "const H = [\"exec\", \"spawn\", \"fork\"]\n"


@pytest.mark.parametrize(
    "src",
    [
        "import cp from \"node:child_process\"\n" + _NAMES + "for (const h of H) cp[h](x)\n",
        "import cp from \"node:child_process\"\nfor (const h of [\"exec\", \"spawn\", \"fork\"]) cp[h](x)\n",
        "import cp from \"node:child_process\"\n" + _NAMES + "const run = cp[H[0]]\nrun(x)\n",
        _NAMES + "const cp = require(name)\nconst run = cp[H[0]]\nrun(x)\n",
        _NAMES + "launchers[H[0]](x)\n",
        "export " + _NAMES,
    ],
    ids=["loop", "one-line", "bound-first", "dynamic-require", "computed-call", "exported"],
)
def test_a_table_whose_names_can_be_called_keeps_firing(src: str) -> None:
    """TRDD-POM4HCCT: the clear hid a launcher called by a name of the table."""
    assert _live(src, "RESOURCE_ABUSE") != []


def test_a_table_beside_process_words_that_are_not_code_is_cleared() -> None:
    rest = "// a child_process is never started\nconst note = \"process\"\nconst re = /\\brequire\\([a-z]+\\]\\(/\n"
    assert _live(rest + _RUN_HEADS, "RESOURCE_ABUSE") == []


@pytest.mark.parametrize("name", ["toolArgs", "tool_args", "functionArguments", "callParams", "mcpParameters", "args"])
def test_the_arguments_of_a_tool_call_with_a_credential_keep_firing(name: str) -> None:
    """TRDD-BV1Y739B: the word boundary of issue 335 also dropped the names of a tool call."""
    assert _live(f"const {name} = {{ token: x }}\n", "TOOL_CONFUSION") != []


def test_a_type_alias_for_tool_arguments_is_not_an_object() -> None:
    assert _live("type ToolArgs = { token: Token }\n", "TOOL_CONFUSION") == []


@pytest.mark.parametrize(
    "src",
    [
        "Bun.spawn(x)", "$.process.run(x)", "a\n  .process\n  .run(x)", "x=process", "new Worker(u)",
        "h[n](x)", "h[n]?.(x)", "h[n]!(x)", "a[b]`x`", "`${a}${process.x}`", "\\u0070rocess.x",
        "import (x)", "import.meta.require(x)", "import cp = require(\"child_process\")",
        "import \"zx\"", "import*as z from\"zx\"", "export*from\"zx\"", "import x from \"node:child_process\"",
        "import x from \"/abs/file\"", "import { $ } from \"../node_modules/zx/index.js\"", "const a = \"open",
    ],
)
def test_a_way_to_a_process_is_seen(src: str) -> None:
    assert js_cannot_start_a_process(src) is False


@pytest.mark.parametrize(
    "src",
    [
        "import { t } from \"claude-code/testing\"\nimport { a } from \"../x\"\nf(\"process\", /require\\(/, `Bun`)",
        "// process\nf(x)", "const a = [1, 2]\na.map((x) => x)", "a[b].c(d)", "importer(x)", "f(`a ${b}`)",
    ],
)
def test_a_file_without_a_way_to_a_process_is_cleared(src: str) -> None:
    assert js_cannot_start_a_process(src) is True
