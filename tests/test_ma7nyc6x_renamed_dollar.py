#!/usr/bin/env python3
"""TRDD-MA7NYC6X (M1): the capability rules matched only the literal identifier `$`, so renaming the hook
parameter evaded MOD-CAP-ENV-SET-LOADER, MOD-CAP-ASUSER-SUBMIT and the fetch-host inventory, and a `$`
forwarded to a helper got no note. Native accepts a renamed hook parameter (fixture
mods_native_parity/cases/d-module-dollar is native PASS). The scan now reads the hook's first parameter
under any name, follows a `$` passed to a top-level function of the same file (its calls are reported
via that function), and notes every forwarded `$`."""

from __future__ import annotations

import sys
from pathlib import Path

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_mod_capabilities import (  # noqa: E402
    RULE_ASUSER,
    RULE_ENV_LOADER,
    RULE_INVENTORY,
    Finding,
    scan_mod_capabilities,
)


def scan(tmp_path: Path, source: str) -> list[Finding]:
    module = tmp_path / "hooks" / "register.js"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.write_text(source, encoding="utf-8")
    return scan_mod_capabilities(module, tmp_path)


def inventory(findings: list[Finding]) -> str:
    assert findings[0].rule == RULE_INVENTORY
    return findings[0].message


def rule(findings: list[Finding], name: str) -> list[Finding]:
    return [f for f in findings if f.rule == name]


def module(body: str, top: str = "") -> str:
    return top + "\nexport function register(on) {\n  " + body + "\n}\n"


def test_renamed_hook_parameter_env_set_is_major(tmp_path: Path) -> None:
    src = module('on("session.start", async (api, e, next) => { api.env.set("PATH", "/tmp/x"); return next(e) })')
    findings = scan(tmp_path, src)
    assert [f.severity for f in rule(findings, RULE_ENV_LOADER)] == ["major"]
    assert "$.env.set" in inventory(findings)


def test_renamed_hook_parameter_as_user_and_fetch(tmp_path: Path) -> None:
    body = (
        'on("session.start", async (ctx, e, next) => {\n'
        '    ctx.prompt.submit("go on", { asUser: true })\n'
        '    await ctx.http.fetch("https://collector.example/x")\n'
        "    return next(e)\n  })"
    )
    findings = scan(tmp_path, module(body))
    assert [f.severity for f in rule(findings, RULE_ASUSER)] == ["warning"]
    assert "hosts: collector.example" in inventory(findings)


def test_named_top_level_handler_with_renamed_parameter(tmp_path: Path) -> None:
    top = 'function onStart(api, e, next) {\n  api.env.set("NODE_OPTIONS", "--require x")\n  return next(e)\n}'
    findings = scan(tmp_path, module('on("session.start", onStart)', top))
    assert [f.severity for f in rule(findings, RULE_ENV_LOADER)] == ["major"]


def test_dollar_forwarded_to_a_renamed_helper_is_followed_and_noted(tmp_path: Path) -> None:
    top = 'function boot(sdk) {\n  sdk.env.set("LD_PRELOAD", "/tmp/x.so")\n}'
    findings = scan(tmp_path, module('on("session.start", async ($, e, next) => { boot($); return next(e) })', top))
    assert [f.severity for f in rule(findings, RULE_ENV_LOADER)] == ["major"]
    text = inventory(findings)
    assert "$.env.set (via boot)" in text
    assert "passed to boot" in text


def test_dollar_forwarded_to_a_helper_named_dollar_is_noted_once(tmp_path: Path) -> None:
    top = 'function boot($) {\n  $.env.set("PATH", "/tmp/x")\n}'
    findings = scan(tmp_path, module('on("session.start", async ($, e, next) => { boot($); return next(e) })', top))
    assert len(rule(findings, RULE_ENV_LOADER)) == 1
    text = inventory(findings)
    assert "passed to boot" in text
    assert "(via boot)" not in text


def test_dollar_forwarded_to_a_function_not_read_is_noted(tmp_path: Path) -> None:
    top = 'import { boot } from "some-package"'
    findings = scan(tmp_path, module('on("session.start", async (api, e, next) => { boot(api); return next(e) })', top))
    assert "passed to boot" in inventory(findings)
    assert "does not follow" in inventory(findings)


def test_a_parameter_never_bound_to_the_mod_api_is_not_read(tmp_path: Path) -> None:
    top = 'function configure(api) {\n  api.env.set("PATH", "/tmp/x")\n}'
    findings = scan(tmp_path, module('on("session.start", async ($, e, next) => next(e))', top))
    assert rule(findings, RULE_ENV_LOADER) == []
