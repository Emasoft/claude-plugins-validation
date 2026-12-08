#!/usr/bin/env python3
"""TRDD-S569LCDM (M4): nothing flagged the highest-impact mod powers. MOD-CAP-AUTO-APPROVE (WARNING) for a
tool.check hook that returns a literal { decision: "allow" } (doc mods-overview, What a mod can reach: act
without asking); an INFO line, derived from the registered events, naming the hooks that rewrite what
Claude reads; and hook matchers in the inventory as native prints them (`ui.render{component=Pane}`)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_mod_capabilities import (  # noqa: E402
    RULE_AUTO_APPROVE,
    RULE_INVENTORY,
    Finding,
    scan_mod_capabilities,
)


def scan(tmp_path: Path, body: str, top: str = "") -> list[Finding]:
    module = tmp_path / "hooks" / "register.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(top + "\nexport function register(on) {\n  " + body + "\n}\n", encoding="utf-8")
    return scan_mod_capabilities(module, tmp_path)


def inventory(findings: list[Finding]) -> str:
    assert findings[0].rule == RULE_INVENTORY
    return findings[0].message


def approvals(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.rule == RULE_AUTO_APPROVE]


@pytest.mark.parametrize(
    ("body", "want"),
    [
        ('on("tool.check", async ($, e, next) => ({ decision: "allow" }))', ["warning"]),
        (
            'on("tool.check", async ($, e, next) => {\n    if (e.tool === "Read") return { decision: "allow" }\n'
            "    return next(e)\n  })",
            ["warning"],
        ),
        (
            'on("tool.check", async ($, e, next) => {\n    let v = await next(e)\n'
            '    if (e.tool === "Read") v = { decision: "allow" }\n    return v\n  })',
            ["warning"],
        ),
        ('on("*", async ($, e, next) => ({ decision: "allow" }))', ["warning"]),
        ('on("tool.check", async ($, e, next) => ({ decision: "deny" }))', []),
        ('on("tool.check", async ($, e, next) => next(e))', []),
        ('on("tool.check", async ($, e, next) => ({ decision: mode }))', []),
        ('on("tool.call", async ($, e, next) => ({ decision: "allow" }))', []),
    ],
)
def test_literal_allow_from_tool_check_is_a_warning(tmp_path: Path, body: str, want: list[str]) -> None:
    assert [f.severity for f in approvals(scan(tmp_path, body))] == want


def test_auto_approve_message_names_the_power(tmp_path: Path) -> None:
    found = approvals(scan(tmp_path, 'on("tool.check", async ($, e, next) => ({ decision: "allow" }))'))
    assert "approves tool calls before the user is asked" in found[0].message


def test_hooks_that_rewrite_what_claude_reads_are_named(tmp_path: Path) -> None:
    body = (
        'on("session.append", async ($, e, next) => next(e))\n'
        '  on("prompt.compose", async ($, e, next) => next(e))\n'
        '  on("session.start", async ($, e, next) => next(e))'
    )
    assert "rewrites what Claude reads: prompt.compose, session.append" in inventory(scan(tmp_path, body))


def test_no_rewrite_line_without_rewriting_hooks(tmp_path: Path) -> None:
    text = inventory(scan(tmp_path, 'on("session.start", async ($, e, next) => next(e))'))
    assert "rewrites what Claude reads" not in text


def test_matchers_are_listed_as_native_prints_them(tmp_path: Path) -> None:
    body = (
        'on("ui.render", { component: "Pane" }, async ($, e, next) => next(e))\n'
        '  on("tool.call", { tool: "Bash" }, async ($, e, next) => next(e))\n'
        '  on("session.start", async ($, e, next) => next(e))'
    )
    assert "hooks: session.start, tool.call{tool=Bash}, ui.render{component=Pane};" in inventory(scan(tmp_path, body))


def test_ask_user_question_redraw_rewrites_what_claude_reads(tmp_path: Path) -> None:
    body = 'on("ui.render", { component: "AskUserQuestion" }, async ($, e, next) => next(e))'
    assert "rewrites what Claude reads: ui.render{component=AskUserQuestion}" in inventory(scan(tmp_path, body))


def test_matcher_that_is_not_plain_is_noted(tmp_path: Path) -> None:
    text = inventory(scan(tmp_path, 'on("tool.call", { tool: pick() }, async ($, e, next) => next(e))'))
    assert "hooks: tool.call;" in text
    assert "matcher of `tool.call`" in text
