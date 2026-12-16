"""Issue 334: a variable named target is not request forgery in a file that makes no network call."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

import cpv_skillaudit_native as native  # noqa: E402


def _live(src: str) -> list[dict]:
    # A cleared finding stays in the list with suppressed=True; only live ones count.
    return [
        f
        for f in native.scan_content(src, "hooks/judge.tsx")
        if f["ruleId"] == "SSRF_ADVANCED" and not f.get("suppressed")
    ]


# The shape from the reporter's hooks/register.tsx line 755: a file path computed from the tool input.
_TARGET = "const target = writeTarget(context.tool, context.input, env) ?? toolPathTarget(context.input, env)\n"


def test_a_path_target_in_a_file_without_a_network_call_is_cleared() -> None:
    assert _live(_TARGET) == []


def test_a_word_fetch_in_a_comment_does_not_count_as_a_network_call() -> None:
    assert _live("// it turns off web fetch and search backgrounding\n" + _TARGET) == []


def test_the_same_line_in_a_file_that_calls_fetch_keeps_firing() -> None:
    assert _live(_TARGET + "const r = await fetch(target)\n") != []


def test_the_same_line_in_a_file_that_imports_an_http_client_keeps_firing() -> None:
    assert _live('import https from "node:https"\n' + _TARGET) != []


def test_a_url_assigned_from_request_input_before_a_fetch_keeps_firing() -> None:
    assert _live("const url = req.query.u\nawait fetch(url)\n") != []
