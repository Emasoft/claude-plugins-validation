#!/usr/bin/env python3
"""TRDD-T9UFNXS8, sibling-file evasion (hard gate for 5.34.0): MOD-CAP-GATE-FAILS-OPEN follows a mod
into its own local files. A refusing hook moved into a relative import (an imported handler, a call the
handler returns, a registrar `on` handed to a helper, a re-export) is graded as if it sat in the hooks
module. The scan stays static (lexed, never loaded or run) and inside the plugin root, symbolic links
included; whatever it cannot read is a WARNING of the gate rule, never silence.

Every plugin below is built under tmp_path/plugin; tmp_path/outside is outside the plugin root."""

from __future__ import annotations

import os
import sys
import threading
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_mod_capabilities import (  # noqa: E402
    RULE_GATE_OPEN,
    RULE_INVENTORY,
    Finding,
    scan_mod_capabilities,
)

GUARD = """export async function guard($, e, next) {
  return { deny: "no" }
}
"""
OBSERVER = """export async function guard($, e, next) {
  const result = await next(e)
  return result
}
"""
DEFAULT_GUARD = """export default async function ($, e, next) {
  return { deny: "no" }
}
"""


def write(root: Path, files: dict[str, str]) -> None:
    for rel, src in files.items():
        target = root / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(src, encoding="utf-8")


def scan(tmp_path: Path, files: dict[str, str], entry: str = "hooks/register.js") -> list[Finding]:
    root = tmp_path / "plugin"
    write(root, files)
    return scan_mod_capabilities(root / entry, root)


def scan_within(seconds: float, tmp_path: Path, files: dict[str, str]) -> list[Finding]:
    """scan() on a daemon thread that must finish within seconds: a scan that never ends fails the test
    (the thread is left to die with the process) instead of hanging the whole run."""
    out: list[list[Finding]] = []
    worker = threading.Thread(target=lambda: out.append(scan(tmp_path, files)), daemon=True)
    worker.start()
    worker.join(seconds)
    assert out, f"the scan did not finish within {seconds} s"
    return out[0]


def entry(imports: str, *hooks: str) -> str:
    """The import lines (line 1 on), then register; its first hook is on the line after it."""
    return imports + "\nexport function register(on) {\n" + "".join(f"  {h}\n" for h in hooks) + "}\n"


def gate(findings: list[Finding]) -> list[Finding]:
    return [f for f in findings if f.rule == RULE_GATE_OPEN]


def majors(findings: list[Finding]) -> list[Finding]:
    return [f for f in gate(findings) if f.severity == "major"]


def warnings(findings: list[Finding]) -> list[Finding]:
    return [f for f in gate(findings) if f.severity == "warning"]


def inventory(findings: list[Finding]) -> str:
    assert findings[0].rule == RULE_INVENTORY
    return findings[0].message


# -- an imported handler ------------------------------------------------------------------------


def test_imported_handler_is_read_in_its_own_file(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard } from "./guard.js"', 'on("tool.call", guard)'),
            "hooks/guard.js": GUARD,
        },
    )
    assert [f.line for f in majors(findings)] == [3]
    assert "{ deny } at hooks/guard.js:2" in majors(findings)[0].message


@pytest.mark.parametrize(
    ("spec", "target"),
    [
        ("./guard.js", "hooks/guard.ts"),  # a .js specifier whose file is .ts, as native loads it
        ("./guard", "hooks/guard.ts"),  # no extension
        ("./guards", "hooks/guards/index.ts"),  # a directory index
        ("../lib/guard.mjs", "lib/guard.mjs"),  # a parent folder inside the plugin
    ],
)
def test_import_specifiers_resolve_like_native(tmp_path: Path, spec: str, target: str) -> None:
    findings = scan(
        tmp_path,
        {"hooks/register.ts": entry(f'import {{ guard }} from "{spec}"', 'on("tool.call", guard)'), target: GUARD},
        entry="hooks/register.ts",
    )
    assert len(majors(findings)) == 1
    assert f"{{ deny }} at {target}:2" in majors(findings)[0].message


@pytest.mark.parametrize(
    ("barrel", "impl"),
    [
        ('export { guard } from "./impl.js"\n', GUARD),
        ('export { realGuard as guard } from "./impl.js"\n', GUARD.replace("guard(", "realGuard(")),
        ('export * from "./impl.js"\n', GUARD),
        (
            'import { realGuard } from "./impl.js"\nexport { realGuard as guard }\n',
            GUARD.replace("guard(", "realGuard("),
        ),
        ('import { guard } from "./impl.js"\nexport { guard }\n', GUARD),
    ],
)
def test_re_exports_are_followed(tmp_path: Path, barrel: str, impl: str) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard } from "./index.js"', 'on("tool.call", guard)'),
            "hooks/index.js": barrel,
            "hooks/impl.js": impl,
        },
    )
    assert len(majors(findings)) == 1
    assert "hooks/impl.js:2" in majors(findings)[0].message


@pytest.mark.parametrize(
    "guard_file",
    [DEFAULT_GUARD, GUARD.replace("export async", "async") + "export default guard\n"],
)
def test_default_import_is_followed(tmp_path: Path, guard_file: str) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import check from "./guard.js"', 'on("tool.call", check)'),
            "hooks/guard.js": guard_file,
        },
    )
    assert len(majors(findings)) == 1


def test_namespace_and_aliased_imports_are_followed(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry(
                'import * as guards from "./guard.js"\nimport { guard as g } from "./guard.js"',
                'on("tool.call", guards.guard)',
                'on("fs.read", g)',
            ),
            "hooks/guard.js": GUARD,
        },
    )
    assert [f.line for f in majors(findings)] == [4, 5]


def test_returned_call_into_an_imported_function_is_followed(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry(
                'import { audit } from "./audit.js"',
                'on("tool.call", async ($, e, next) => {\n    if (e.ok) return next(e)\n    return audit($, e)\n  })',
            ),
            "hooks/audit.js": 'export function audit($, e) {\n  return { deny: "audit says no" }\n}\n',
        },
    )
    assert [f.line for f in majors(findings)] == [3]
    assert "hooks/audit.js:2" in majors(findings)[0].message


ENGINE_OBJECT = 'export const engine = {\n  evaluate($, e) {\n    return { deny: "no" }\n  },\n}\n'


@pytest.mark.parametrize(
    ("imports", "call"),
    [
        ('import { engine } from "./engine.js"', "engine.evaluate($, e)"),
        ('import { engine } from "./engine.js"', "engine?.evaluate($, e)"),
        ('import { engine as eng } from "./engine.js"', "eng.rules.evaluate($, e)"),
        ('import engine from "./engine.js"', "engine.evaluate($, e)"),
    ],
)
def test_returned_method_of_an_imported_object_is_never_silent(tmp_path: Path, imports: str, call: str) -> None:
    """A method of an imported object is not read (it is not a function this scan resolves), so a hook
    that returns its call is unproven: a WARNING, never silence."""
    files = {
        "hooks/register.js": entry(imports, f'on("tool.call", async ($, e, next) => {call} ?? next(e))'),
        "hooks/engine.js": ENGINE_OBJECT + "export default engine\n",
    }
    findings = scan(tmp_path, files)
    assert majors(findings) == []
    assert [f.line for f in warnings(findings)] == [3]
    assert "a method of" in warnings(findings)[0].message


def test_returned_method_of_a_parameter_or_global_is_not_flagged(tmp_path: Path) -> None:
    """Calls on the hook parameters or on globals are not plugin code that could hide a refusal."""
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry(
                "",
                'on("fs.read", async ($, e, next) => next(e).then((r) => r))',
                'on("fs.write", async ($, e, next) => JSON.parse("{}") ?? next(e))',
            )
        },
    )
    assert gate(findings) == []


@pytest.mark.parametrize(
    "top",
    [
        'const engine = {\n  evaluate($, e) {\n    return { deny: "no" }\n  },\n}',
        'class Engine {\n  static evaluate($, e) {\n    return { deny: "no" }\n  }\n}\nconst engine = Engine',
        "let engine = null",
    ],
)
def test_returned_method_of_a_top_level_object_is_never_silent(tmp_path: Path, top: str) -> None:
    """A same-file object is not a function the scan resolves either: unproven, a WARNING."""
    src = top + "\n" + entry("", 'on("tool.call", async ($, e, next) => engine.evaluate($, e) ?? next(e))')
    findings = scan(tmp_path, {"hooks/register.js": src})
    assert majors(findings) == []
    assert len(warnings(findings)) == 1
    assert "a method of `engine`" in warnings(findings)[0].message


def test_returned_method_or_call_of_a_package_import_is_a_warning(tmp_path: Path) -> None:
    """A package is not a file of this plugin and is never read: a method of it is unproven, like a call
    into it (the returned-call path already says "is not a file of this plugin")."""
    imports = 'import pkg from "some-pkg"\nimport { evaluate } from "some-pkg"'
    hooks = (
        'on("tool.call", async ($, e, next) => pkg.evaluate($, e) ?? next(e))',
        'on("tool.check", async ($, e, next) => evaluate($, e) ?? next(e))',
    )
    findings = scan(tmp_path, {"hooks/register.js": entry(imports, *hooks)})
    assert majors(findings) == []
    assert len(warnings(findings)) == 2


@pytest.mark.parametrize(
    ("local", "want"),
    [
        ('const guard = async ($, e, next) => ({ deny: "no" })', "major"),
        ('const guard = async function ($, e, next) {\n    return { deny: "no" }\n  }', "major"),
        ('async function guard($, e, next) {\n    return { deny: "no" }\n  }', "major"),
        ('let guard = async ($, e, next) => ({ deny: "no" })', "warning"),
        ("const guard = makeGuard()", "warning"),
        ("const guard = async ($, e, next) => next(e)", "none"),
    ],
)
def test_handler_declared_inside_register_is_read(tmp_path: Path, local: str, want: str) -> None:
    """A handler bound inside register (one `const`) was unresolved, so a refusing hook dropped to an
    unproven WARNING; a local const or function declaration is now read like a top-level one. A let or
    var may be reassigned and a call result is not read: WARNING."""
    findings = scan(tmp_path, {"hooks/register.js": entry("", local, 'on("tool.call", guard)')})
    assert ("major" if majors(findings) else "warning" if warnings(findings) else "none") == want


def test_local_handler_of_an_inner_scope_does_not_leak(tmp_path: Path) -> None:
    """A const in a block that does not enclose the hook is not its handler."""
    body = ("if (x) {", '  const guard = async ($, e, next) => ({ deny: "no" })', "}", 'on("tool.call", guard)')
    findings = scan(tmp_path, {"hooks/register.js": entry("const x = 1", *body)})
    assert majors(findings) == []


# -- E3 (a refusal held in a variable), E4 (a refusal in a callback the hook returns through), E8 (a method
# of a call result or of a local value). Round 4 (main-agent default under the owner security-first rule,
# re-askable): a refusal the scan positively finds there is a refusal (MAJOR with no .catch), whatever path
# carries it; a chain it cannot read stays a WARNING that says a refusal could not be ruled out.

TOP = (
    'function audit(e) {\n  return { deny: "no" }\n}\nfunction calm(e) {\n  return null\n}\n'
    "function make() {\n  return null\n}\nasync function load() {\n  return null\n}\nfunction run(o) {\n  return o.cb()\n}\n"
    'const DENY = { deny: "no" }'
)


def hook_body(body: str) -> str:
    # fs.read refuses with { deny } like tool.call, but is not one of the three events of the older await
    # WARNING, so the controls show that these shapes add nothing of their own.
    return 'on("fs.read", async ($, e, next) => {\n    ' + body + "\n  })"


@pytest.mark.parametrize(
    ("body", "want"),
    [
        # E3: a const, let or var holding a refusal object, or the awaited result of a refusing plugin function
        ('const v = { deny: "no" }\n    return v', "major"),
        ("return DENY", "major"),
        ("const r = await audit(e)\n    return r", "major"),
        ('let v = { deny: "no" }\n    return v', "major"),
        ('let v = {}\n    if (e.x) v = { deny: "no" }\n    return v', "major"),
        ('var v = { deny: "no" }\n    return v', "major"),
        # E3 that holds no refusal stays silent; one that cannot be read is a WARNING
        ("let v = null\n    return v", "none"),
        ("const r = await mystery(e)\n    return r", "warning"),
        ("return verdict", "warning"),
        # E4: a refusal returned by a callback the hook returns through
        ('return p.then(() => ({ deny: "no" }))', "major"),
        ('return next(e).then((r) => (r.bad ? { deny: "no" } : r))', "major"),
        # a refusal built in a callback the hook does not return stays silent (nested_refusals_only.js)
        ('await work().catch(() => ({ deny: "no" }))\n    return next(e)', "none"),
        ('const v = await p.then(() => ({ deny: "no" }))\n    return v', "major"),
        # E4 inside a statement block: the return still returns from the hook
        ('if (e.x) {\n      return p.then(() => ({ deny: "no" }))\n    }\n    return next(e)', "major"),
        (
            'try {\n      return await p.then(() => ({ deny: "no" }))\n    } catch (err) {\n      return next(e)\n    }',
            "major",
        ),
        ('if (e.x) {\n      p.then(() => ({ deny: "no" }))\n    }\n    return next(e)', "none"),
        # multi-line held values are read to their end
        ('const v = {\n      deny: "no",\n    }\n    return v', "major"),
        ('const r = await p\n      .then(() => ({ deny: "no" }))\n    return r', "major"),
        # E8: a method called on a call result or a local value that holds a refusal
        ("const p = audit(e)\n    return p.then((r) => r)", "major"),
        ("return audit(e).then((r) => r)", "major"),
        ("return (await audit(e)).evaluate(e)", "major"),
        # E8 on a value that holds no refusal: the method is not read, so a WARNING
        ("return make().evaluate(e)", "warning"),
        ("return (await load()).evaluate(e)", "warning"),
        # controls: pass-through values, the hook's own parameters, globals, a non-refusing function
        ("const r = await next(e)\n    return r", "none"),
        ("const r = await calm(e)\n    return r", "none"),
        ("const p = calm(e)\n    return p.then((r) => r)", "none"),
        ("const p = next(e)\n    return p.then((r) => r)", "none"),
        ("return e", "none"),
        ("return next(e).then((r) => r)", "none"),
        ('return $.tool.call("x", {}).then((r) => r)', "none"),
        ("return Promise.resolve(next(e))", "none"),
        # a callback that is a property or method of a returned object literal is not what the hook returns
        ('return { handlers: { m() { return { deny: "no" } } } }', "none"),
        ('return { cb: () => ({ deny: "no" }) }', "none"),
        # inside a grouping paren or a call the hook returns, a refusing property callback keeps the round-3
        # WARNING (a refusal could not be ruled out): never lowered, never raised to MAJOR (V3 control shape)
        ('return ({ cb: () => ({ deny: "no" }) })', "warning"),
        ('return ({ handlers: { m() { return { deny: "no" } } } })', "warning"),
        ('return run({ cb: () => ({ deny: "no" }) })', "warning"),
        # an inner declaration shadows a let; its refusal is not the let's value
        (
            'let v = await next(e)\n    items.forEach(() => {\n      const v = { deny: "no" }\n    })\n    return v',
            "none",
        ),
        # a var redeclared in an inner block of the same function is the same variable; in a nested
        # function it is a different one
        ('var v = null\n    if (e.x) {\n      var v = { deny: "no" }\n    }\n    return v', "major"),
        ('var v = null\n    items.forEach(function () {\n      var v = { deny: "no" }\n    })\n    return v', "none"),
    ],
)
def test_variable_nested_and_call_result_refusals_are_never_silent(tmp_path: Path, body: str, want: str) -> None:
    findings = scan(tmp_path, {"hooks/register.js": entry(TOP, hook_body(body))})
    assert ("major" if majors(findings) else "warning" if warnings(findings) else "none") == want


def test_held_refusal_names_the_variable(tmp_path: Path) -> None:
    findings = scan(tmp_path, {"hooks/register.js": entry(TOP, hook_body('const v = { deny: "no" }\n    return v'))})
    assert "held in `v`" in majors(findings)[0].message


@pytest.mark.parametrize(
    ("body", "path"),
    [
        ('let v = { deny: "no" }\n    return v', "held in `v`, a let"),
        ('return p.then(() => ({ deny: "no" }))', "returned by a callback at line"),
        ("const p = audit(e)\n    return p.then((r) => r)", "through `.then(...)` on `p`"),
        ("return audit(e).then((r) => r)", "through `.then(...)` on the result of `audit(...)`"),
    ],
)
def test_indirect_refusal_names_its_path(tmp_path: Path, body: str, path: str) -> None:
    """Round 4: the MAJOR names how the refusal reaches the hook's result, so an author can find it."""
    findings = scan(tmp_path, {"hooks/register.js": entry(TOP, hook_body(body))})
    assert path in majors(findings)[0].message


def test_unread_chain_warning_says_a_refusal_could_not_be_ruled_out(tmp_path: Path) -> None:
    """Round 4 (b): a WARNING of the gate rule says plainly that a refusal could not be ruled out, for a
    literal event whose chain is unread and for a non-literal event."""
    literal = scan(tmp_path / "a", {"hooks/register.js": entry(TOP, hook_body("return verdict"))})
    assert "a refusal could not be ruled out" in warnings(literal)[0].message
    dynamic = "on(EV, async ($, e, next) => {\n    return verdict\n  })"
    other = scan(tmp_path / "b", {"hooks/register.js": entry(TOP + '\nconst EV = "fs." + "read"', dynamic)})
    assert "a refusal could not be ruled out" in warnings(other)[0].message


def test_held_value_stops_at_its_statement(tmp_path: Path) -> None:
    """agent-firewall 0.5.1 shape: `const verdict = await next(e)` in a hook written without semicolons,
    then another hook. The initializer ends at its line; reading on into the next hook made a false
    WARNING ("it returns `on(...)`") on 11 census modules."""
    first = hook_body("const verdict = await next(e)\n    if (e.x !== undefined) seen.add(e.x)\n    return verdict")
    second = 'on("fs.write", async ($, e, next) => next(e))'
    findings = scan(tmp_path, {"hooks/register.js": entry("const seen = new Set()", first, second)})
    assert gate(findings) == []


@pytest.mark.parametrize(
    ("decoy", "refusing"), [("hooks/guard.js", "hooks/guard.ts"), ("hooks/guard.ts", "hooks/guard.js")]
)
def test_several_candidate_files_are_all_read(tmp_path: Path, decoy: str, refusing: str) -> None:
    """Which of guard.js and guard.ts native loads for "./guard" is not decided here: both are read, so
    a pass-through decoy beside the refusing file does not hide it, whichever one sorts first."""
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard } from "./guard"', 'on("tool.call", guard)'),
            decoy: OBSERVER,
            refusing: GUARD,
        },
    )
    assert len(majors(findings)) == 1
    assert f"{refusing}:2" in majors(findings)[0].message


# -- the registrar handed to another function -------------------------------------------------------

WIRE = """export function wire(hook, options) {
  hook("tool.check", { tool: "Bash" }, async ($, e, next) => {
    const core = await next(e)
    if (core.decision === "deny") return core
    return { decision: "ask", reason: "confirm" }
  })
}
"""


def test_registrar_passed_to_an_imported_function_is_followed(tmp_path: Path) -> None:
    """The 3-pillars-tasks-management 0.2.4 shape: register hands `on` to registerPermissionMode, whose
    tool.check hook refuses with an ask; the parameter has another name there."""
    src = (
        'import { wire } from "./wire"\nexport const register = (on, options) => {\n'
        '  on("session.start", async ($, e, next) => next(e))\n  wire(on, options)\n}\n'
    )
    findings = scan(tmp_path, {"hooks/register.ts": src, "hooks/wire.ts": WIRE}, entry="hooks/register.ts")
    assert [f.line for f in majors(findings)] == [4]
    message = majors(findings)[0].message
    assert "hooks/wire.ts:2" in message
    assert '{ decision: "ask" } at hooks/wire.ts:5' in message


def test_registrar_passed_to_a_same_file_function_with_another_parameter_name(tmp_path: Path) -> None:
    src = (
        'function wire(hook) {\n  hook("prompt.submit", async ($, e, next) => ({ drop: "no" }))\n}\n'
        "export function register(on) {\n  wire(on)\n}\n"
    )
    assert [f.line for f in majors(scan(tmp_path, {"hooks/register.js": src}))] == [2]


def test_same_file_helper_whose_parameter_is_on_is_reported_once(tmp_path: Path) -> None:
    src = (
        'function wire(on) {\n  on("tool.call", async ($, e, next) => ({ deny: "no" }))\n}\n'
        "export function register(on) {\n  wire(on)\n}\n"
    )
    assert [f.line for f in majors(scan(tmp_path, {"hooks/register.js": src}))] == [2]


def test_registrar_in_a_later_argument_is_bound_by_position(tmp_path: Path) -> None:
    """The registrar is the parameter at the position it is passed in, not the first parameter."""
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { wire } from "./wire.js"', "wire({ strict: true }, on)"),
            "hooks/wire.js": (
                "export function wire(options, hook) {\n  options.ready = true\n"
                '  hook("config.set", async ($, e, next) => ({ deny: "locked" }))\n}\n'
            ),
        },
    )
    assert [f.line for f in majors(findings)] == [3]
    assert "hooks/wire.js:3" in majors(findings)[0].message


CHECK_RUN = """import type { On } from "claude-code"
import { evaluate } from "../engine"
export const checkCalls = (on: On, rules: readonly string[]): void => {
  on("{event}", async ($, e, next) => {
    return (await evaluate(rules, e)) ?? next(e)
  })
}
"""
ENGINE = """export const evaluate = async (rules, e) => {
  if (rules.length === 0) return undefined
  return rules.includes(e.tool) ? { deny: "blocked" } : { ask: "confirm" }
}
"""


def gitignore_check_shape(event: str) -> dict[str, str]:
    """The gitignore-check 0.5.1 shape: register hands `on` to hosts/check-run.ts, whose hook returns the
    call of an engine function imported from ../engine."""
    return {
        "hooks/register.ts": entry('import { checkCalls } from "./hosts/check-run"', 'checkCalls(on, ["Bash"])'),
        "hooks/hosts/check-run.ts": CHECK_RUN.replace("{event}", event),
        "hooks/engine.ts": ENGINE,
    }


def test_registrar_forward_and_returned_import_call_are_followed_together(tmp_path: Path) -> None:
    findings = scan(tmp_path, gitignore_check_shape("tool.call"), entry="hooks/register.ts")
    assert [f.line for f in majors(findings)] == [3]
    message = majors(findings)[0].message
    assert "hooks/hosts/check-run.ts:4" in message
    assert "{ deny } at hooks/engine.ts:3" in message


def test_classic_pre_tool_use_through_a_forward_is_graded(tmp_path: Path) -> None:
    """Item 2 of the run (main-agent reading of the V3 answer "refusing handlers", re-askable): a refusing
    classic.PreToolUse hook is a refusing handler, graded like a new-API one; the gitignore-check shape."""
    findings = scan(tmp_path, gitignore_check_shape("classic.PreToolUse"), entry="hooks/register.ts")
    assert [f.line for f in majors(findings)] == [3]
    assert "classic.PreToolUse" in majors(findings)[0].message


def test_registrar_forwarded_twice_is_followed(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { wire } from "./a.js"', "wire(on)"),
            "hooks/a.js": 'import { deeper } from "./b.js"\nexport function wire(on) {\n  deeper(on)\n}\n',
            "hooks/b.js": 'export function deeper(r) {\n  r("session.send", async ($, e, next) => ({ isDelivered: false }))\n}\n',
        },
    )
    assert [f.line for f in majors(findings)] == [3]
    assert "hooks/b.js:2" in majors(findings)[0].message


WIRE_DENY = 'export const wire = (on, rules) => {\n  on("tool.call", async ($, e, next) => ({ deny: "no" }))\n}\n'


@pytest.mark.parametrize(
    "register",
    [
        # agent-firewall 0.5.1 shape: an expression-bodied arrow, which the register reader skipped.
        'import type { On, Register } from "claude-code"\nimport { wire } from "./wire"\n'
        "export const register: Register = on => wire(on, [])\n",
        # TypeScript overloads: two declarations of register, one with a body.
        'import type { On } from "claude-code"\nimport { wire } from "./wire"\n'
        "export function register(on: On): void\nexport function register(on: On, options?: unknown) {\n  wire(on, [])\n}\n",
    ],
)
def test_register_shapes_still_forward_the_registrar(tmp_path: Path, register: str) -> None:
    findings = scan(tmp_path, {"hooks/register.ts": register, "hooks/wire.ts": WIRE_DENY}, entry="hooks/register.ts")
    assert len(majors(findings)) == 1
    assert "hooks/wire.ts:2" in majors(findings)[0].message


def test_unreadable_register_is_a_warning(tmp_path: Path) -> None:
    src = 'import { build } from "./build.js"\nexport const register = build()\n'
    findings = scan(tmp_path, {"hooks/register.js": src, "hooks/build.js": "export const build = () => (on) => on\n"})
    assert any("`register`" in f.message for f in warnings(findings))


def test_import_and_forward_cycles_terminate(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard, wire } from "./a.js"', 'on("tool.call", guard)', "wire(on)"),
            "hooks/a.js": 'export * from "./b.js"\nimport { wire2 } from "./b.js"\nexport function wire(on) {\n  wire2(on)\n}\n',
            "hooks/b.js": 'export * from "./a.js"\nimport { wire } from "./a.js"\n'
            + GUARD
            + "export function wire2(on) {\n  wire(on)\n}\n",
        },
    )
    assert [f.line for f in majors(findings)] == [3]
    # The cycles end on what was already followed, not on a bound of the scan.
    assert warnings(findings) == []


def test_star_cycle_without_the_name_ends_without_reaching_a_limit(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard } from "./a.js"', 'on("tool.call", guard)'),
            "hooks/a.js": 'export * from "./b.js"\n',
            "hooks/b.js": 'export * from "./a.js"\n',
        },
    )
    assert majors(findings) == []
    message = warnings(findings)[0].message
    assert "does not export `guard`" in message
    assert "limit" not in message


def test_long_alias_chain_stops_at_a_limit_without_crashing(tmp_path: Path) -> None:
    """Aliases bounced between two files: the chain is bounded, so the scan neither recurses without end
    nor passes it as clean."""
    a = "".join(f'export {{ n{2 * i + 1} as n{2 * i} }} from "./b.js"\n' for i in range(60))
    b = "".join(f'export {{ n{2 * i + 2} as n{2 * i + 1} }} from "./a.js"\n' for i in range(60))
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { n0 } from "./a.js"', 'on("tool.call", n0)'),
            "hooks/a.js": a + GUARD.replace("guard(", "n120("),
            "hooks/b.js": b,
        },
    )
    assert majors(findings) == []
    assert "limit" in warnings(findings)[0].message


# -- what the scan cannot read is a WARNING, never silence ------------------------------------------


@pytest.mark.parametrize("link", ["file", "folder"])
def test_symbolic_link_out_of_the_plugin_is_not_read(tmp_path: Path, link: str) -> None:
    outside = tmp_path / "outside"
    write(outside, {"guard.js": GUARD})
    root = tmp_path / "plugin"
    spec = "./guard.js" if link == "file" else "./lib/guard.js"
    write(root, {"hooks/register.js": entry(f'import {{ guard }} from "{spec}"', 'on("tool.call", guard)')})
    try:
        if link == "file":
            os.symlink(outside / "guard.js", root / "hooks" / "guard.js")
        else:
            os.symlink(outside, root / "hooks" / "lib", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symbolic links are not available here")
    findings = scan_mod_capabilities(root / "hooks" / "register.js", root)
    assert majors(findings) == []
    assert [f.line for f in warnings(findings)] == [3]
    assert "symbolic link" in warnings(findings)[0].message


def test_import_leaving_the_plugin_folder_is_not_read(tmp_path: Path) -> None:
    write(tmp_path / "outside", {"guard.js": GUARD})
    findings = scan(
        tmp_path,
        {"hooks/register.js": entry('import { guard } from "../../outside/guard.js"', 'on("tool.call", guard)')},
    )
    assert majors(findings) == []
    assert "leaves the plugin folder" in warnings(findings)[0].message


def test_missing_import_is_a_warning(tmp_path: Path) -> None:
    findings = scan(tmp_path, {"hooks/register.js": entry('import { guard } from "./guard"', 'on("tool.call", guard)')})
    assert majors(findings) == []
    assert "not a file in the plugin" in warnings(findings)[0].message
    assert "`guard` is not declared at the top of this file" in inventory(findings)


def test_unreadable_sibling_is_a_warning(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard } from "./guard.js"', 'on("tool.call", guard)'),
            "hooks/guard.js": 'export async function guard($, e, next) {\n  return { deny: "no" }\n',
        },
    )
    assert majors(findings) == []
    assert "hooks/guard.js" in warnings(findings)[0].message


def test_import_depth_limit_is_a_warning(tmp_path: Path) -> None:
    files = {"hooks/register.js": entry('import { guard } from "./b0.js"', 'on("tool.call", guard)')}
    for n in range(10):
        files[f"hooks/b{n}.js"] = f'export * from "./b{n + 1}.js"\n'
    files["hooks/b10.js"] = GUARD
    findings = scan(tmp_path, files)
    assert majors(findings) == []
    assert "limit" in warnings(findings)[0].message


def test_file_count_limit_is_a_warning(tmp_path: Path) -> None:
    files = {
        "hooks/register.js": entry('import { guard } from "./barrel.js"', 'on("tool.call", guard)'),
        "hooks/barrel.js": "".join(f'export * from "./m{n}.js"\n' for n in range(40)),
    }
    for n in range(40):
        files[f"hooks/m{n}.js"] = f"export const value{n} = {n}\n"
    files["hooks/m39.js"] = GUARD
    findings = scan(tmp_path, files)
    assert majors(findings) == []
    assert "limit" in warnings(findings)[0].message


def test_returned_call_limit_is_a_warning(tmp_path: Path) -> None:
    """A chain of returned calls longer than the follow limit was a silent stop."""
    chain = "".join(f"function f{n}($, e) {{\n  return f{n + 1}($, e)\n}}\n" for n in range(12))
    chain += 'function f12($, e) {\n  return { deny: "no" }\n}\n'
    findings = scan(tmp_path, {"hooks/register.js": chain + entry("", 'on("tool.call", f0)')})
    assert majors(findings) == []
    assert "limit" in warnings(findings)[0].message


def test_registrar_forward_depth_limit_is_a_warning(tmp_path: Path) -> None:
    helpers = "".join(f"function w{n}(hook) {{\n  w{n + 1}(hook)\n}}\n" for n in range(40))
    helpers += 'function w40(hook) {\n  hook("tool.call", async ($, e, next) => ({ deny: "no" }))\n}\n'
    findings = scan(tmp_path, {"hooks/register.js": helpers + entry("", "w0(on)")})
    assert majors(findings) == []
    assert any("limit" in f.message for f in warnings(findings))


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (GUARD.encode() + b"/*" + b" " * (2 * 1024 * 1024) + b"*/\n", "larger than 2 MiB"),
        (GUARD.encode().replace(b"export", b"// \xff\nexport"), "not valid UTF-8"),
    ],
)
def test_unreadable_sibling_bytes_are_a_warning(tmp_path: Path, content: bytes, reason: str) -> None:
    root = tmp_path / "plugin"
    write(root, {"hooks/register.js": entry('import { guard } from "./guard.js"', 'on("tool.call", guard)')})
    (root / "hooks" / "guard.js").write_bytes(content)
    findings = scan_mod_capabilities(root / "hooks" / "register.js", root)
    assert majors(findings) == []
    assert reason in warnings(findings)[0].message


def test_total_bytes_limit_is_a_warning(tmp_path: Path) -> None:
    pad = "/*" + " " * (1900 * 1024) + "*/\n"
    files = {"hooks/register.js": entry('import { guard } from "./barrel.js"', 'on("tool.call", guard)')}
    files["hooks/barrel.js"] = "".join(f'export * from "./m{n}.js"\n' for n in range(6))
    for n in range(6):
        files[f"hooks/m{n}.js"] = pad + f"export const value{n} = {n}\n"
    files["hooks/m5.js"] = pad + GUARD
    findings = scan(tmp_path, files)
    assert majors(findings) == []
    assert "8 MiB" in warnings(findings)[0].message


def test_export_lookup_limit_is_a_warning(tmp_path: Path) -> None:
    """A dense `export *` mesh without the name: the lookups are bounded, so the scan ends and says so.
    The scan runs under a 60 s time bound, so a scan without the bound fails here instead of hanging."""
    names = [f"m{n}" for n in range(12)]
    files = {
        "hooks/register.js": entry('import { guard } from "./m0.js"', 'on("tool.call", guard)'),
    }
    for n in names:
        files[f"hooks/{n}.js"] = "".join(f'export * from "./{o}.js"\n' for o in names if o != n)
    findings = scan_within(60, tmp_path, files)
    assert majors(findings) == []
    assert "export lookups" in warnings(findings)[0].message


def test_handler_built_by_a_call_is_a_warning(tmp_path: Path) -> None:
    src = "function makeGuard(text) {\n  return async ($, e, next) => ({ deny: text })\n}\n" + entry(
        "", 'on("tool.call", makeGuard("no"))'
    )
    findings = scan(tmp_path, {"hooks/register.js": src})
    assert majors(findings) == []
    assert [f.line for f in warnings(findings)] == [6]


@pytest.mark.parametrize(
    "use",
    [
        'const reg = on\n  reg("tool.call", async ($, e, next) => ({ deny: "no" }))',
        "helpers.wire(on)",
        'const w = (r = on) => r("tool.call", async ($, e, next) => ({ deny: "no" }))\n  w()',
        "wire({ on })",
        '[on].forEach((r) => r("tool.call", async ($, e, next) => ({ deny: "no" })))',
    ],
)
def test_registrar_used_in_a_form_not_followed_is_a_warning(tmp_path: Path, use: str) -> None:
    findings = scan(tmp_path, {"hooks/register.js": entry("", use)})
    assert majors(findings) == []
    assert any("registrar" in f.message for f in warnings(findings))


# -- benign controls: green before and after the change; their guards are proven by mutation --------


def test_imported_pass_through_observer_is_not_flagged(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { guard } from "./guard.js"', 'on("tool.call", guard)'),
            "hooks/guard.js": OBSERVER,
        },
    )
    assert gate(findings) == []


def test_imported_refusing_handler_with_chained_catch_is_clean(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry(
                'import { guard } from "./guard.js"',
                'on("tool.call", guard).catch(($, e, next) => (next.called ? next(e) : { deny: "failed" }))',
            ),
            "hooks/guard.js": GUARD,
        },
    )
    assert gate(findings) == []


def test_registrar_forwarded_to_pass_through_hooks_is_not_flagged(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { wire } from "./wire.js"', "wire(on)"),
            "hooks/wire.js": 'export function wire(on) {\n  on("tool.call", async ($, e, next) => next(e))\n}\n',
        },
    )
    assert gate(findings) == []


def test_refusing_hook_with_catch_in_a_sibling_is_clean(tmp_path: Path) -> None:
    findings = scan(
        tmp_path,
        {
            "hooks/register.js": entry('import { wire } from "./wire.js"', "wire(on)"),
            "hooks/wire.js": (
                'export function wire(on) {\n  on("tool.call", async ($, e, next) => ({ deny: "no" }))'
                '.catch(($, e, next) => (next.called ? next(e) : { deny: "failed" }))\n}\n'
            ),
        },
    )
    assert gate(findings) == []


def test_an_object_key_named_on_is_not_a_use_of_the_registrar(tmp_path: Path) -> None:
    findings = scan(tmp_path, {"hooks/register.js": entry("", "setup({ on: false, off: true })")})
    assert gate(findings) == []


# -- pattern events ---------------------------------------------------------------------------
# Native 2.1.339 grammar, from its own refusal of "tool.c*": "*", "<prefix>.*", or "!" before either. It
# prints "gating hook without .catch" for each of them; a pattern hook was never graded here (TRDD-T9UFNXS8).


@pytest.mark.parametrize(
    ("hook", "is_major"),
    [
        ('on("tool.*", async ($, e, next) => ({ deny: "no" }))', True),
        ('on("*", async ($, e, next) => ({ deny: "no" }))', True),
        ('on("*", async ($, e, next) => ({ skip: true }))', True),
        ('on("telemetry.*", { to: "collector" }, async ($, e, next) => ({ deny: "no" }))', True),
        ('on("!tool.call", async ($, e, next) => ({ deny: "no" }))', True),
        ('on("tool.*", async ($, e, next) => ({ decision: "ask" }))', True),
        ('on("classic.*", async ($, e, next) => ({ block: "not now" }))', True),
        ('on("*", async ($, e, next) => ({ decision: { behavior: "deny" } }))', True),
        # Controls: the refusing event is not selected, the pattern selects no gating event, the handler
        # only passes through, or a .catch answers.
        ('on("!tool.check", async ($, e, next) => ({ decision: "ask" }))', False),
        ('on("session.*", async ($, e, next) => ({ decision: "ask" }))', False),
        ('on("nosuch.*", async ($, e, next) => ({ deny: "no" }))', False),
        ('on("!*", async ($, e, next) => ({ deny: "no" }))', False),
        ('on("tool.*", async ($, e, next) => next(e))', False),
        ('on("tool.*", async ($, e, next) => ({ deny: "no" })).catch(($, e, next) => next(e))', False),
    ],
)
def test_pattern_events_are_graded_over_the_events_they_select(tmp_path: Path, hook: str, is_major: bool) -> None:
    assert bool(majors(scan(tmp_path, {"hooks/register.js": entry("", hook)}))) is is_major


def test_pattern_hook_registered_in_a_sibling_is_graded(tmp_path: Path) -> None:
    wire = 'export const wire = (on) => {\n  on("*", async ($, e, next) => ({ deny: "no" }))\n}\n'
    findings = scan(
        tmp_path, {"hooks/register.js": entry('import { wire } from "./wire.js"', "wire(on)"), "hooks/wire.js": wire}
    )
    assert len(majors(findings)) == 1
    assert "hooks/wire.js:2" in majors(findings)[0].message


def test_gating_events_follows_the_native_pattern_grammar() -> None:
    # Imported here so that the rest of this file still runs, and fails one test at a time, on code
    # that predates gating_events (the red run on the base commit).
    from cpv_mod_capabilities import gating_events

    tools = {"tool.call", "tool.check", "tool.judge", "tool.list", "tool.offer", "tool.register", "tool.run"}
    every = gating_events("*")
    assert gating_events("tool.*") == tools
    assert "telemetry.log" not in every and "telemetry.mark" not in every
    assert gating_events("telemetry.*") == {"telemetry.log", "telemetry.mark"}
    assert gating_events("!tool.call") == every - {"tool.call"}
    assert gating_events("!tool.*") == every - tools
    assert gating_events("tool.call") == {"tool.call"}
    for selects_nothing in ("!*", "!!tool.call", "nosuch.*", "nosuch.event", "tool.c*"):
        assert gating_events(selects_nothing) == frozenset()


# -- classic events (main-agent reading of the V3 answer, re-askable: a refusing classic handler is a refusing handler)
# Refusal fields from the 1.0.1 types: PreToolUseResult (deny, ask), ClassicResult block and
# preventContinuation (every classic event), permissionDecision (PreModelSwitch), decision
# (PermissionRequest, PermissionRequestDecision behavior "deny").


@pytest.mark.parametrize(
    ("hook", "is_major"),
    [
        ('on("classic.PreToolUse", async ($, e, next) => ({ deny: "no" }))', True),
        ('on("classic.PreToolUse", async ($, e, next) => ({ ask: "sure?" }))', True),
        ('on("classic.PermissionRequest", async ($, e, next) => ({ decision: { behavior: "deny" } }))', True),
        ('on("classic.PreModelSwitch", async ($, e, next) => ({ permissionDecision: "ask" }))', True),
        ('on("classic.UserPromptSubmit", async ($, e, next) => ({ block: "not now" }))', True),
        ('on("classic.Stop", async ($, e, next) => ({ preventContinuation: true }))', True),
        # Controls: a value that does not refuse, a field the event does not read, a .catch.
        ('on("classic.PreToolUse", async ($, e, next) => ({ allow: true }))', False),
        ('on("classic.PermissionRequest", async ($, e, next) => ({ decision: { behavior: "allow" } }))', False),
        ('on("classic.PreModelSwitch", async ($, e, next) => ({ permissionDecision: "allow" }))', False),
        ('on("classic.SessionStart", async ($, e, next) => ({ deny: "no" }))', False),
        ('on("classic.PreToolUse", async ($, e, next) => ({ deny: "no" })).catch(($, e, next) => next(e))', False),
    ],
)
def test_classic_refusals_are_graded(tmp_path: Path, hook: str, is_major: bool) -> None:
    assert bool(majors(scan(tmp_path, {"hooks/register.js": entry("", hook)}))) is is_major


def test_classic_decision_that_is_not_an_object_literal_is_a_warning(tmp_path: Path) -> None:
    hook = 'on("classic.PermissionRequest", async ($, e, next) => ({ decision: verdict }))'
    findings = scan(tmp_path, {"hooks/register.js": entry("const verdict = null", hook)})
    assert majors(findings) == []
    assert len(warnings(findings)) == 1


# -- an event name that is not a literal: the scan cannot tell whether it gates, so a refusing or unread
# handler with no .catch is a WARNING (never MAJOR, never silent).


@pytest.mark.parametrize(
    ("hook", "warns"),
    [
        ('on(EVENT, async ($, e, next) => ({ deny: "no" }))', True),
        ('on(EVENT, async ($, e, next) => ({ block: "no" }))', True),
        ('on(`tool.${kind}`, async ($, e, next) => ({ deny: "no" }))', True),
        ("on(EVENT, guard)", True),
        ("on(EVENT, async ($, e, next) => next(e))", False),
        ('on(EVENT, async ($, e, next) => ({ deny: "no" })).catch(($, e, next) => next(e))', False),
    ],
)
def test_non_literal_event_with_a_refusing_or_unread_handler_is_a_warning(
    tmp_path: Path, hook: str, warns: bool
) -> None:
    findings = scan(tmp_path, {"hooks/register.js": entry('const EVENT = "tool.call"\nconst kind = "call"', hook)})
    assert majors(findings) == []
    assert len(warnings(findings)) == (1 if warns else 0)


def test_non_literal_event_in_a_sibling_is_a_warning(tmp_path: Path) -> None:
    wire = 'const EVENT = "tool.call"\nexport function wire(on) {\n  on(EVENT, async ($, e, next) => ({ deny: "no" }))\n}\n'
    files = {"hooks/register.js": entry('import { wire } from "./wire.js"', "wire(on)"), "hooks/wire.js": wire}
    findings = scan(tmp_path, files)
    assert majors(findings) == []
    assert len(warnings(findings)) == 1
    assert "hooks/wire.js:3" in warnings(findings)[0].message


# -- CommonJS register shapes (.cjs): read like the ESM ones, or a WARNING when not read.

WIRE_CJS = 'exports.wire = (hook) => {\n  hook("tool.call", async ($, e, next) => ({ deny: "no" }))\n}\n'
GUARD_CJS = 'exports.guard = async ($, e, next) => ({ deny: "no" })\n'
HELPER_CJS = 'function helper(hook) {\n  hook("tool.call", async ($, e, next) => ({ deny: "no" }))\n}\n'


@pytest.mark.parametrize(
    ("src", "want"),
    [
        (
            'module.exports.register = function (on) {\n  on("tool.call", async ($, e, next) => ({ deny: "no" }))\n}\n',
            "major",
        ),
        (HELPER_CJS + "exports.register = (on) => {\n  helper(on)\n}\n", "major"),
        (HELPER_CJS + "module.exports.register = (on) => helper(on)\n", "major"),
        (
            'const { wire } = require("./wire.cjs")\nmodule.exports.register = function (on) {\n  wire(on)\n}\n',
            "warning",
        ),
        (
            'const { guard } = require("./guard.cjs")\nmodule.exports.register = function (on) {\n  on("tool.call", guard)\n}\n',
            "warning",
        ),
        (HELPER_CJS + "module.exports = {\n  register(on) {\n    helper(on)\n  },\n}\n", "warning"),
    ],
)
def test_commonjs_register_shapes_are_never_silent(tmp_path: Path, src: str, want: str) -> None:
    files = {"hooks/register.cjs": src, "hooks/wire.cjs": WIRE_CJS, "hooks/guard.cjs": GUARD_CJS}
    findings = scan(tmp_path, files, entry="hooks/register.cjs")
    assert ("major" if majors(findings) else "warning" if warnings(findings) else "none") == want
