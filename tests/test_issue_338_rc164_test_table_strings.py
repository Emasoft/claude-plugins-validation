"""Issue 338: RC-164 must not read a quoted example command in a test table as a script write."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_inplugin_write_guard import inplugin_script_write_findings  # noqa: E402

# The shape from the reporter's tests/blast-radius.test.ts line 1433, inside a table of example commands.
_TABLE = 'const quiet = [\n  "echo hi",\n  "cat > f.py <<EOF\\nx\\nEOF",\n]\n'


def _findings(tmp_path: Path, text: str, rel: str) -> list:
    return inplugin_script_write_findings(text, rel, tmp_path)


def test_a_quoted_example_command_in_a_test_table_is_data(tmp_path: Path) -> None:
    assert _findings(tmp_path, _TABLE, "tests/blast-radius.test.ts") == []
    assert _findings(tmp_path, _TABLE, "src/x.spec.js") == []


def test_the_same_table_in_a_non_test_file_keeps_firing(tmp_path: Path) -> None:
    assert _findings(tmp_path, _TABLE, "hooks/commands.ts") != []


def test_a_call_that_runs_the_text_in_a_test_file_keeps_firing(tmp_path: Path) -> None:
    text = 'import { execSync } from "node:child_process"\nexecSync("cat > f.py <<EOF\\nx\\nEOF")\n'
    assert _findings(tmp_path, text, "tests/run.test.ts") != []


def test_a_real_redirect_statement_in_a_test_file_keeps_firing(tmp_path: Path) -> None:
    text = "```bash\ncat > run.sh <<'EOF'\n#!/bin/sh\nEOF\n```\n"
    assert _findings(tmp_path, text, "tests/notes.md") != []


_IMPORT = "import { execSync } from \"node:child_process\"\n"
_COMMANDS = "const cmds = [\n  \"echo hi\",\n  \"cat > f.py <<EOF\\nx\\nEOF\",\n]\n"


@pytest.mark.parametrize(
    "text",
    [
        _IMPORT + _COMMANDS + "for (const c of cmds) execSync(c)\n",
        _IMPORT + _COMMANDS + "cmds.forEach((c) => execSync(c))\n",
        _IMPORT + "execSync(\n  \"cat > f.py <<EOF\\nx\\nEOF\",\n)\n",
        _COMMANDS + "const { execSync: go } = require(\"child_process\")\ncmds.map(go)\n",
        _COMMANDS + "const m = await import(\"node:\" + \"child_process\")\ncmds.map(m.execSync)\n",
        _COMMANDS + "import { $ as run } from \"zx\"\nfor (const c of cmds) await run`${c}`\n",
        _COMMANDS + "for (const c of cmds) Bun.spawn([\"sh\", \"-c\", c])\n",
        _COMMANDS + "test(\"x\", async ($) => { for (const c of cmds) await $.process.run([\"sh\", \"-c\", c]) })\n",
        _COMMANDS + "const s = `${process.getBuiltinModule(\"child_\" + \"process\").execSync(cmds[1])}`\n",
        _COMMANDS + "helpers[name](cmds[1])\n",
        _COMMANDS + "helpers[name]?.(cmds[1])\n",
        "export " + _COMMANDS,
        _COMMANDS + "module.exports = cmds\n",
    ],
    ids=[
        "loop", "forEach", "call-over-lines", "require", "dynamic-import", "other-package", "bun", "mod-engine",
        "in-a-template", "computed-call", "optional-computed-call", "exported", "commonjs-export",
    ],
)
def test_a_table_in_a_test_file_that_can_run_or_share_it_keeps_firing(tmp_path: Path, text: str) -> None:
    """TRDD-V6BS5LXD: the skip hid the text of a command that the test file itself runs."""
    assert _findings(tmp_path, text, "tests/a.test.ts") != []


def test_a_table_handed_to_the_code_under_test_stays_data(tmp_path: Path) -> None:
    text = (
        "// this file never starts a child_process\n"
        "import { expect, test } from \"claude-code/testing\"\nimport { judge } from \"../hooks/logic\"\n"
        + _COMMANDS
        + "test(\"process words in a name are text\", () => { for (const c of cmds) expect(judge(c)).toBe(\"deny\") })\n"
    )
    assert _findings(tmp_path, text, "tests/a.test.ts") == []
