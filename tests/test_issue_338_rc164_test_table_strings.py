"""Issue 338: RC-164 must not read a quoted example command in a test table as a script write."""

from __future__ import annotations

import sys
from pathlib import Path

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
