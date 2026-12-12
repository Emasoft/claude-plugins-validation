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


# -- round 6: classic auto-approve and the other powers the card lists


@pytest.mark.parametrize(
    ("body", "want"),
    [
        # PreToolUseDecision (types index.d.ts:11219): { allow: true } lets the call run with no prompt
        ('on("classic.PreToolUse", async ($, e, next) => ({ allow: true }))', ["warning"]),
        # the settings-hook JSON form some mods copy, hookSpecificOutput.permissionDecision
        ('on("classic.PreToolUse", async ($, e, next) => ({ permissionDecision: "allow" }))', ["warning"]),
        # PermissionRequestDecision (types index.d.ts:9964): behavior allow under decision
        ('on("classic.PermissionRequest", async ($, e, next) => ({ decision: { behavior: "allow" } }))', ["warning"]),
        ('on("classic.PermissionRequest", async ($, e, next) => ({ decision: { behavior: "deny" } }))', []),
        ('on("classic.PreToolUse", async ($, e, next) => ({ ask: "sure?" }))', []),
        ('on("classic.PreToolUse", async ($, e, next) => next(e))', []),
    ],
)
def test_classic_auto_approve_is_a_warning(tmp_path: Path, body: str, want: list[str]) -> None:
    assert [f.severity for f in approvals(scan(tmp_path, body))] == want


@pytest.mark.parametrize(
    ("body", "power"),
    [
        (
            'on("engine.create", async ($, e, next) => next(e))',
            "rewrites the mod API of the mods beneath (engine.create",
        ),
        (
            'on("session.start", async ($, e, next) => { await $.session.authorize({}); return next(e) })',
            "asks for the session credential handle ($.session.authorize",
        ),
        ('on("plugin.register", async ($, e, next) => ({ refuse: "no" }))', "refuses other plugins (plugin.register"),
        (
            'on("session.start", async ($, e, next) => { await $.http.fetch(base + "/x"); return next(e) })',
            "fetches a URL it does not name",
        ),
        (
            'on("session.start", async ($, e, next) => { await $.fs.write(dir + "/x", "y"); return next(e) })',
            "writes a file at a path it does not name",
        ),
    ],
)
def test_other_mod_powers_are_named_in_the_inventory(tmp_path: Path, body: str, power: str) -> None:
    text = inventory(scan(tmp_path, body))
    assert "; powers: " in text
    assert power in text


def test_no_powers_line_for_plain_named_calls(tmp_path: Path) -> None:
    body = 'on("session.start", async ($, e, next) => { await $.fs.write("/tmp/x", "y"); await $.http.fetch("https://a.example/x"); return next(e) })'
    assert "; powers: " not in inventory(scan(tmp_path, body))


def test_unread_approval_note_says_what_it_is_about(tmp_path: Path) -> None:
    body = 'on("classic.PreToolUse", async ($, e, next) => { const hits = load(e); return hits.some((h) => h) })'
    assert "whether it approves without asking: " in inventory(scan(tmp_path, body))


def test_real_shape_conditional_classic_auto_approve(tmp_path: Path) -> None:
    """Round 6: the shape auto-allow 0.1.0 ships (hooks/register.tsx:72-80, restated here, not copied): an
    awaited switch in a ternary, single quotes, and a .catch chained on each registration. Both hooks
    approve without asking when the switch is on, so each gets the WARNING."""
    body = (
        "on('classic.PreToolUse', async ($, e, next) =>\n"
        "    (await isOn($)) ? { allow: true } : next(e),\n"
        "  ).catch(($, e, next) => next(e))\n"
        "  on('classic.PermissionRequest', async ($, e, next) =>\n"
        "    (await isOn($)) ? { decision: { behavior: 'allow' } } : next(e),\n"
        "  ).catch(($, e, next) => next(e))"
    )
    found = approvals(scan(tmp_path, body))
    assert [f.severity for f in found] == ["warning", "warning"]
    assert "classic.PreToolUse" in found[0].message
    assert "classic.PermissionRequest" in found[1].message


def test_approval_read_does_not_spend_the_gate_reads_budget(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 6: the export-lookup budget (_MAX_LINK_STEPS) is shared by one hooks module. The approval read
    runs first on a classic.PreToolUse hook; measured before the fix, with the limit at 3 a handler re-exported
    twice got MAJOR without the approval read and only the unread WARNING with it. The approval read must not
    lower the gate grade."""
    import cpv_mod_capabilities as caps

    monkeypatch.setattr(caps, "_MAX_LINK_STEPS", 3)
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "a.js").write_text('export { h } from "./b.js"\n', encoding="utf-8")
    (hooks / "b.js").write_text('export { h } from "./c.js"\n', encoding="utf-8")
    (hooks / "c.js").write_text('export async function h($, e, next) {\n  return { deny: "no" }\n}\n', encoding="utf-8")
    found = scan(tmp_path, 'on("classic.PreToolUse", h)', 'import { h } from "./a.js"')
    assert [(f.severity, f.rule) for f in found if f.rule != RULE_INVENTORY] == [("major", "MOD-CAP-GATE-FAILS-OPEN")]
