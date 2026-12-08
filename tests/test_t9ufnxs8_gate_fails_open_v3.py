#!/usr/bin/env python3
"""TRDD-T9UFNXS8: MOD-CAP-GATE-FAILS-OPEN under the owner decision of 2026-12-07 (verbatim answer
"V3: refusing handlers (Recommended)"). A hook on one of Claude Code's 134 native gating events is a
MAJOR only when it can refuse (it returns the refusal object of its event) and has no `.catch` chained on
its on(...) call; a handler that only passes next() through stays at its older level; command.run is
never counted; classic.* refusals count (main-agent reading of the V3 answer, re-askable). Every rule is tested
two-sided, on the fixtures under tests/fixtures/t9ufnxs8_gate_v3/ and on short inline modules."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_mod_capabilities import (  # noqa: E402
    GATING_EVENTS,
    RULE_GATE_OPEN,
    RULE_INVENTORY,
    Finding,
    refusal_spec,
    scan_mod_capabilities,
)
from validate_hook import HookValidationReport, validate_hooks_data  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures" / "t9ufnxs8_gate_v3"
ALL_EVENTS = (
    Path(__file__).parent / "fixtures" / "mods_native_parity" / "cases" / "e-all-events" / "hooks" / "register.js"
)


def scan_fixture(name: str) -> list[Finding]:
    return scan_mod_capabilities(FIXTURES / name, FIXTURES)


def scan(tmp_path: Path, source: str, name: str = "register.js") -> list[Finding]:
    module = tmp_path / "hooks" / name
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(source, encoding="utf-8")
    return scan_mod_capabilities(module, tmp_path)


def gate(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.rule == RULE_GATE_OPEN]


def gate_majors(findings: list[Finding]) -> list[Finding]:
    return [f for f in gate(findings) if f.severity == "major"]


def inventory(findings: list[Finding]) -> str:
    assert findings[0].rule == RULE_INVENTORY
    return findings[0].message


def module(*hooks: str) -> str:
    return "export function register(on) {\n" + "\n".join(f"  {h}" for h in hooks) + "\n}\n"


# -- the native gating set ------------------------------------------------------------------------


def test_gating_events_are_the_134_native_events_of_the_parity_fixture() -> None:
    """The set is the 134 events native 2.1.337 prints the gating line for: all registered by the
    e-all-events parity fixture, and the non-gating ones of that fixture are left out."""
    registered = set(re.findall(r"on\(\"([^\"]+)\"", ALL_EVENTS.read_text(encoding="utf-8")))
    assert len(GATING_EVENTS) == 134
    assert registered >= GATING_EVENTS
    assert {"session.start", "turn.start", "prompt.edit", "session.end"}.isdisjoint(GATING_EVENTS)
    assert {"tool.call", "tool.check", "plugin.register", "session.compact", "telemetry.log"} <= GATING_EVENTS


def test_refusal_spec_excludes_command_run_and_non_gating() -> None:
    assert refusal_spec("command.run") is None
    assert refusal_spec("session.start") is None
    assert refusal_spec("tool.check") == {"decision": ("deny", "ask")}
    assert refusal_spec("fs.read") == {"deny": None}
    # Main-agent reading of the V3 answer, re-askable: a refusing classic handler is a refusing handler.
    assert refusal_spec("classic.PreToolUse") == {"deny": None, "ask": None}
    assert refusal_spec("classic.Stop") == {"block": None, "preventContinuation": (True,)}


# -- the six owner-named cases, on fixtures ---------------------------------------------------------


def test_refusing_session_compact_without_catch_is_major() -> None:
    majors = gate_majors(scan_fixture("refusing_skip_no_catch.js"))
    assert len(majors) == 1
    assert majors[0].line == 3
    assert "session.compact" in majors[0].message
    assert "{ skip } at line 6" in majors[0].message


def test_refusing_session_compact_with_chained_catch_is_clean() -> None:
    assert gate(scan_fixture("refusing_skip_with_catch.js")) == []


def test_pass_through_observer_without_catch_is_not_major_and_keeps_its_level() -> None:
    """Never raised: the awaiting tool.call observer keeps the older WARNING, the ui.focus one nothing."""
    found = gate(scan_fixture("passthrough_observer.js"))
    assert [(f.severity, f.line) for f in found] == [("warning", 4)]


def test_command_run_handler_is_never_counted() -> None:
    findings = scan_fixture("command_run.js")
    assert gate(findings) == []
    assert "refuses" not in inventory(findings)


def test_classic_refusals_without_catch_are_major() -> None:
    """Main-agent reading of the V3 answer "refusing handlers", re-askable: a classic PreToolUse deny and a
    classic Stop block are refusing handlers, so with no .catch they are MAJOR like the new-API ones."""
    majors = gate_majors(scan_fixture("classic_pretooluse_deny.js"))
    assert [f.line for f in majors] == [5, 9]
    assert "{ deny } at line 6" in majors[0].message
    assert "{ block } at line 9" in majors[1].message


@pytest.mark.parametrize(
    ("fixture", "marker"),
    [
        ("real_e3_let_refusal.ts", "held in `outcome`, a let"),
        ("real_e4_then_refusal.ts", "returned by a callback at line"),
        ("real_e8_local_refusal.ts", "through `.then(...)` on `pending`"),
        ("real_e3_let_benign.ts", None),
        ("real_e4_then_benign.ts", None),
        ("real_e8_local_benign.ts", None),
    ],
)
def test_round4_paths_on_real_shapes(fixture: str, marker: str | None) -> None:
    """TRDD-T9UFNXS8 round 5: each MAJOR path of round 4 (E3 let/var, E4 returned callback, E8 method on a
    local value) on a module shaped like a census mod, and its benign twin, which must stay silent. No
    census module hits these paths, so these fixtures are the only real-shape evidence; the E4 one also
    makes this file catch the E4-only mutations."""
    findings = gate(scan_fixture(fixture))
    if marker is None:
        assert findings == []
    else:
        assert [f.severity for f in findings] == ["major"]
        assert marker in findings[0].message


def test_non_gating_event_returning_deny_is_nothing() -> None:
    assert gate(scan_fixture("non_gating.js")) == []


# -- shapes of the census mods --------------------------------------------------------------------


def test_handler_passed_by_name_is_resolved_in_the_same_file() -> None:
    majors = gate_majors(scan_fixture("by_name_handler.ts"))
    assert [f.line for f in majors] == [12]
    assert "{ drop } at line 6" in majors[0].message


def test_returned_call_of_a_top_level_function_is_followed() -> None:
    majors = gate_majors(scan_fixture("returned_call.ts"))
    assert [f.line for f in majors] == [9]
    assert "{ deny } at line 4" in majors[0].message


def test_try_catch_in_the_body_does_not_count() -> None:
    majors = gate_majors(scan_fixture("trycatch_deny.js"))
    assert [f.line for f in majors] == [4]


def test_refusal_objects_that_are_not_returned_do_not_count() -> None:
    """Nested arrow, call argument, assignment and nested function: none is what the hook returns."""
    assert gate(scan_fixture("nested_refusals_only.js")) == []


# -- refusal shapes per event, inline ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("hook", "is_major"),
    [
        ('on("tool.check", async ($, e, next) => { const v = await next(e); return { decision: "ask" } })', True),
        ('on("tool.check", async ($, e, next) => ({ decision: "deny", reason: "no" }))', True),
        ('on("tool.check", async ($, e, next) => ({ decision: "allow" }))', False),
        ('on("session.send", async ($, e, next) => ({ isDelivered: false }))', True),
        ('on("session.send", async ($, e, next) => ({ isDelivered: true }))', False),
        ('on("agent.offer", async ($, e, next) => ({ isOffered: false }))', True),
        ('on("plugin.register", async ($, e, next) => ({ refuse: "not here" }))', True),
        ('on("session.receive", async ($, e, next) => ({ consumed: true }))', True),
        ('on("fs.read", async ($, e, next) => e.path ? next(e) : { deny: "no path" })', True),
        ('on("tool.call", async ($, e, next) => ({ deny: undefined }))', False),
        ('on("tool.call", async ($, e, next) => { return await ({ deny: "x" }) })', True),
        ('on("tool.call", async ($, e, next) => e.x || { deny: "x" })', True),
        ('on("tool.call", async ($, e, next) => { return x as { deny: string } })', False),
        ('on("tool.call", async ($, e, next) => { if (e.x) { deny: 1 } return next(e) })', False),
        ('on("tool.call", async ($, e, next) => [{ deny: "x" }])', False),
        ('on("tool.call", async ($, e, next) => { ({ deny: "x" }); return next(e) })', False),
        ('on("tool.call", async ($, e, next) => { return wrap({ deny: "x" }) })', False),
        ('on("tool.call", async ($, e, next) => ({ handlers: { m() { return { deny: 1 } } } }))', False),
    ],
)
def test_refusal_shapes(tmp_path: Path, hook: str, is_major: bool) -> None:
    assert bool(gate_majors(scan(tmp_path, module(hook)))) is is_major


AUDIT_HELPER = 'function audit($, e) {\n  return { deny: "audit says no" }\n}\n'


@pytest.mark.parametrize(
    ("body", "is_major"),
    [
        # A call statement after a one-line `if (...) return next(e)` is not returned, so the helper it
        # calls is not what the hook returns (assumption-tracker 0.1.4 register.ts:89-90 shape).
        ("{\n    if (!e) return next(e)\n    audit($, e)\n    return next(e)\n  }", False),
        ("{\n    if (!e) return next(e)\n    await audit($, e)\n    return next(e)\n  }", False),
        ("{\n    if (!e) return next(e)\n    return audit($, e)\n  }", True),
        # An expression continued over lines is still returned.
        ('{\n    return e.ok\n      ? next(e)\n      : { deny: "no" }\n  }', True),
        ('{\n    return e.ok &&\n      { deny: "no" }\n  }', True),
        # A line break right after `return` ends the statement (automatic semicolon insertion).
        ('{\n    if (e.ok) return next(e)\n    return\n    { deny: "no" }\n  }', False),
    ],
)
def test_line_breaks_end_statements(tmp_path: Path, body: str, is_major: bool) -> None:
    """Mods are often written without semicolons: the walk back from an object or a call stops at a
    line break that ends the statement."""
    src = AUDIT_HELPER + module(f'on("tool.call", async ($, e, next) => {body})')
    assert bool(gate_majors(scan(tmp_path, src))) is is_major


def test_decision_held_in_a_variable_is_could_not_decide_never_major(tmp_path: Path) -> None:
    findings = scan(tmp_path, module('on("tool.check", async ($, e, next) => ({ decision: verdict }))'))
    assert gate_majors(findings) == []
    assert "`decision` at line 2 is not a plain literal" in inventory(findings)


def test_imported_handler_is_could_not_decide_never_major(tmp_path: Path) -> None:
    src = 'import { guard } from "./guard"\n' + module('on("tool.call", guard)')
    findings = scan(tmp_path, src)
    assert gate_majors(findings) == []
    assert "`guard` is not declared at the top of this file" in inventory(findings)


def test_only_a_catch_chained_on_the_same_registration_clears_it(tmp_path: Path) -> None:
    refusing = 'on("tool.call", async ($, e, next) => ({ deny: "x" }))'
    assert gate_majors(scan(tmp_path, module(refusing + ".catch(($, e, next) => next(e))"))) == []
    other = module(refusing, 'on("turn.start", async ($, e, next) => next(e)).catch(($, e, next) => next(e))')
    assert len(gate_majors(scan(tmp_path, other))) == 1
    assert len(gate_majors(scan(tmp_path, module(refusing + ".finally(() => undefined)")))) == 1


def test_validate_hooks_data_reports_the_refusing_gate_as_major(tmp_path: Path) -> None:
    """Wiring: the MAJOR reaches the hooks report as MAJOR, the pass-through observer as before."""
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    (hooks / "register.js").write_text(
        module(
            'on("tool.call", { tool: "Bash" }, async ($, e, next) => ({ deny: "no shell" }))',
            'on("tool.check", async ($, e, next) => { const r = await next(e); return r })',
        ),
        encoding="utf-8",
    )
    data = {"modules": ["./register.js"]}
    (hooks / "hooks.json").write_text(json.dumps(data), encoding="utf-8")
    report = validate_hooks_data(data, tmp_path, HookValidationReport(hook_path=str(hooks / "hooks.json")))
    levels = sorted(r.level for r in report.results if f"[{RULE_GATE_OPEN}]" in r.message)
    assert levels == ["MAJOR", "WARNING"]
