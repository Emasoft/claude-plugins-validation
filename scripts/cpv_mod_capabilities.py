#!/usr/bin/env python3
"""Static capability inventory and risky-shape scan for a Claude Code mod hooks module.

TRDD-29QP66H2, gap items D1 and D2 (owner decision 2026-11-28, "Inventory + risky"):
one INFO per module listing every literal `$.noun.method(` call, every hook event
the module registers and every literal host passed to `$.http.fetch`, plus one finding
for each of three risky shapes (MAJOR unless stated):

- MOD-CAP-ENV-SET-LOADER: `$.env.set` of PATH, PYTHONPATH, NODE_OPTIONS, LD_*, DYLD_*, or one of the exec,
  MITM and endpoint variables TRDD-G3G5IISL added (_LOADER_ENV_NAMES, _LOADER_ENV_PREFIXES)
  (names compared case-insensitively, because Windows spells PATH as Path);
- MOD-CAP-GATE-FAILS-OPEN (see check_gate), owner decision 2026-12-07 ("V3: refusing handlers
  (Recommended)", TRDD-T9UFNXS8): MAJOR when a hook on one of Claude Code's 134 native gating events
  can refuse (it returns the event's refusal object: { deny }, { decision: "deny" | "ask" }, { refuse },
  { drop }, { skip }, { consumed }, { isDelivered: false }, { isOffered: false }) and has no `.catch`
  chained on its `on(...)` call, so a throw or a timeout before next() lets the call through; a try/catch
  in the body does not count. command.run is never counted. classic.* refusals count (main-agent
  reading of the V3 answer, re-askable: { deny } or { ask } on PreToolUse, { block } or { preventContinuation:
  true } on every classic event, permissionDecision deny or ask, PermissionRequest decision behavior
  deny). The hook is followed into the plugin's own files: an imported handler, a handler bound in a
  block that encloses the hook, a call the handler returns, the registrar `on` handed to another
  function, re-exports, CommonJS `exports.register`
  (TRDD-T9UFNXS8, sibling-file evasion); a pattern event ("*", "tool.*", "!tool.call") is graded over
  the events it selects; a gating hook with no `.catch` that could not be read to the end, and a hook
  whose event name is not a literal with a refusing or unread handler, are WARNINGs.
  A handler that cannot refuse keeps the older WARNING: an inline tool.call, tool.check or plugin.register
  handler that awaits work and holds no `catch` anywhere (a catch chained as `on(...).catch(h)` counts);
- MOD-CAP-ASUSER-SUBMIT (WARNING by owner decision 2026-11-28, after the held-out sweep found it in
  335 of 7418 accepted modules): `$.prompt.submit(..., { asUser: true })`;
- MOD-CAP-SHELL-STRING (TRDD-0Q430XTC step 1, see check_shell_string): `$.process.spawn` or `$.process.run`
  whose argv starts a shell (sh, bash, cmd, pwsh, ...; also after env, sudo or nice) on a command string, or
  a shell reading its script from `input`; CRITICAL when the string holds `$(` or a backtick or is a template
  literal, WARNING otherwise (main-agent grades, re-askable). The request itself runs no shell.

Fail-open contract (same as cpv_mod_register_scan): the module is only ever lexed,
never executed, imported or evaluated. The gate rule alone also lexes the files of the
plugin that relative imports reach from it (_Linker): never loaded or run, only inside
the plugin root with every symbolic link resolved, at most 6 imports deep, 24 files and
8 MiB per hooks module; no other rule opens a sibling file. Whatever the scanner cannot
decide (a computed env name, a hook handler that is neither a function literal nor a
function of the plugin it can read, options held in a variable, a spread, a call inside a
template substitution, a lexer failure) is reported as "could not decide" inside the INFO,
never as a MAJOR; for a gating hook with no `.catch` it is also a WARNING of the gate rule
(TRDD-T9UFNXS8). A refusal the scan positively finds is a refusal (MAJOR with no .catch) whatever path
carries it to the hook's result: held in a const, let or var the hook returns (E3), returned by a
callback the hook returns through (`return p.then(() => ({ deny }))`, inside a block too; E4), or
reached through a method called on a call result or on a local value (E8). Round 4 raised E3 let/var,
E4 and E8 from WARNING (main-agent default under the owner security-first rule, re-askable). A WARNING
that says "a refusal could not be ruled out" is left where the chain cannot be read: an event that is
not a string literal; a chain the scan does not read to its end (a name it cannot find, an import
outside the plugin or past a bound, a method of a value that holds no refusal it can see, an
unreadable or missing file); a refusing callback that reaches the hook's result only as a property of
an object literal (`return run({ cb: () => ({ deny }) })`); a handler built by a call (a factory); a
registrar or handler reached through `require(...)`; a handler that is a parameter of a function; E7,
a TypeScript function-type
return annotation between the parameters and `=>` can make param_names bind the wrong `)`; E9, the
scan is static, so a symbolic link swapped between the containment check and the read is not seen
(E7 and E9 are known limits with no WARNING of their own). Silent by design: a refusal built in a
callback whose value the hook does not return, a value that holds no refusal, and a chain rooted at
next(), a hook parameter or a JS global (none holds a refusal the plugin built).

Only the literal shape `$.noun.method(` counts; aliases of `$` are a separate rule.

Relies on cpv_mod_register_scan: Tok (kind, value, line, depth, nl), _Lexer(src, jsx)
with .run(in_template=False), .match (opener index to closer index), .idents, the
_Undecided exception, the _ESCAPED_STRING_MARK prefix, TS_SUFFIXES, and
_BodyScanner(toks, match, ts) for .function_literal(start, stop), .named_functions(),
.find_register(), .enclosing_opener(j) and .p.scan_decl_end(j) (the gate rule's handler and
registrar resolution). There is no public tokenizer or resolver there yet; all private
access is confined to _lex and _ModScan below.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Union
from urllib.parse import urlsplit

from cpv_mod_register_scan import (
    _ESCAPED_STRING_MARK,
    JSX_SUFFIXES,
    TS_SUFFIXES,
    Tok,
    _BodyScanner,
    _Lexer,
    _Undecided,
)

Severity = Literal["info", "warning", "major", "critical"]

RULE_INVENTORY = "MOD-CAP-INVENTORY"
RULE_ENV_LOADER = "MOD-CAP-ENV-SET-LOADER"
RULE_GATE_OPEN = "MOD-CAP-GATE-FAILS-OPEN"
RULE_ASUSER = "MOD-CAP-ASUSER-SUBMIT"
RULE_SCAN_INCOMPLETE = "MOD-CAP-SCAN-INCOMPLETE"
RULE_AUTO_APPROVE = "MOD-CAP-AUTO-APPROVE"
RULE_ENV_CRED_READ = "MOD-CAP-ENV-SECRET-READ"
RULE_SHELL_STRING = "MOD-CAP-SHELL-STRING"

# Same 2 MiB bound validate_hook applies before it reads a hooks module.
MAX_MODULE_BYTES = 2 * 1024 * 1024
# fmt: off
# The 134 events Claude Code 2.1.337 `claude plugin validate` prints "gating hook without .catch" for, read
# from a copy of the parity fixture tests/fixtures/mods_native_parity/cases/e-all-events (TRDD-T9UFNXS8 census,
# 2026-12-07; telemetry.log and telemetry.mark were registered there with a { to } matcher). The owner chose
# this native set over the eight card events (decision V3, 2026-12-07).
GATING_EVENTS = frozenset(
    {
        "agent.call", "agent.limits", "agent.list", "agent.offer", "agent.register", "agent.report", "agent.spawn",
        "audio.play", "audio.speak",
        "classic.ConfigChange", "classic.CwdChanged", "classic.DirectoryAdded", "classic.Elicitation",
        "classic.ElicitationResult", "classic.FileChanged", "classic.InstructionsLoaded", "classic.MessageDisplay",
        "classic.Notification", "classic.PermissionDenied", "classic.PermissionRequest", "classic.PostCompact",
        "classic.PostModelSwitch", "classic.PostToolBatch", "classic.PostToolUse", "classic.PostToolUseFailure",
        "classic.PreCompact", "classic.PreModelSwitch", "classic.PreSkillShellCommand", "classic.PreToolUse",
        "classic.SessionEnd", "classic.SessionStart", "classic.Setup", "classic.Stop", "classic.StopFailure",
        "classic.SubagentStart", "classic.SubagentStop", "classic.TaskCompleted", "classic.TaskCreated",
        "classic.TeammateIdle", "classic.UserPromptExpansion", "classic.UserPromptSubmit", "classic.WorktreeCreate",
        "classic.WorktreeRemove",
        "clock.after", "clock.every", "clock.now", "clock.sleep",
        "command.list", "command.register", "command.run",
        "config.list", "config.set",
        "env.get", "env.set",
        "fs.ancestors", "fs.exists", "fs.list", "fs.read", "fs.stat", "fs.write",
        "http.fetch",
        "mcp.call", "mcp.connect",
        "model.classify", "model.complete", "model.fork",
        "plugin.register",
        "process.hookEnv", "process.run", "process.spawn",
        "prompt.mention", "prompt.paint", "prompt.read", "prompt.submit",
        "session.append", "session.authorize", "session.compact", "session.cwd", "session.id", "session.identity",
        "session.info", "session.machine", "session.messages", "session.model", "session.receive", "session.redact",
        "session.repo", "session.root", "session.send", "session.surface", "session.surfaces", "session.turns",
        "session.usage", "session.version",
        "settings.read",
        "state.get", "state.set",
        "store.delete", "store.get", "store.keys", "store.set",
        "telemetry.log", "telemetry.mark",
        "theme.clear", "theme.set",
        "tool.call", "tool.check", "tool.judge", "tool.list", "tool.offer", "tool.register", "tool.run",
        "turn.abort",
        "ui.blit", "ui.cancelNotify", "ui.close", "ui.copy", "ui.focus", "ui.invalidate", "ui.log", "ui.notice",
        "ui.notify", "ui.open", "ui.panes", "ui.place", "ui.scroll", "ui.selection", "ui.status", "ui.toast",
        "ui.view",
        "vcs.isolate", "vcs.release", "vcs.status",
        "wasm.compile",
    }
)
# What a hook returns to refuse, per event: field name -> the values that refuse (None: any value but
# undefined; a dict: an object literal holding that nested refusal). Lane D plan 4.2 list, read from the
# mods-reference tables and the 1.0.1 types; every other gating event refuses with { deny } (config.set,
# agent.spawn, prompt.mention, telemetry.*, the API-call events). The census measured V3 with this list
# minus classic.*; classic.* counts by the main-agent reading of the V3 answer, re-askable (TRDD-T9UFNXS8:
# under V3 "refusing handlers" a refusing classic handler is a refusing handler).
RefusalSpec = dict[str, Union[tuple[Union[str, bool, "RefusalSpec"], ...], None]]  # noqa: UP007 (recursive alias)
_DENY: RefusalSpec = {"deny": None}
# Every classic event reads block and preventContinuation (ClassicResultOf, types index.d.ts:1870-1899):
# `decision: "block"` vetoes the event, `continue: false` stops the session after it.
_CLASSIC: RefusalSpec = {"block": None, "preventContinuation": (True,)}
_REFUSAL_SHAPES: dict[str, RefusalSpec] = {
    "tool.call": _DENY,
    "tool.check": {"decision": ("deny", "ask")},
    "plugin.register": {"refuse": None},
    "prompt.submit": {"drop": None},
    "session.send": {"isDelivered": (False,)},
    "session.receive": {"consumed": None},
    "session.compact": {"skip": None},
    "agent.offer": {"isOffered": (False,)},
    # PreToolUseResult (index.d.ts:11219-11262) has no block: deny or ask, any text.
    "classic.PreToolUse": {"deny": None, "ask": None},
    # PermissionRequestDecision (index.d.ts:9964): { behavior: "deny" } under decision.
    "classic.PermissionRequest": {**_CLASSIC, "decision": ({"behavior": ("deny",)},)},
    # ClassicResult.permissionDecision (index.d.ts:1829), PreModelSwitch only.
    "classic.PreModelSwitch": {**_CLASSIC, "permissionDecision": ("deny", "ask")},
}
# command.run cannot refuse: CommandRunResult has no refusal field (types index.d.ts:2394; the reference
# table lists { text }, {} and next(e)), so it is never counted.
_CANNOT_REFUSE = frozenset({"command.run"})
# The older WARNING (2e74ebd3) covers these three events only; a handler that cannot refuse keeps it.
_WARNING_EVENTS = frozenset({"tool.call", "tool.check", "plugin.register"})
# TRDD-S569LCDM (M4): a literal allow from tool.check (MOD-CAP-AUTO-APPROVE), and the hooks that rewrite what
# Claude reads (doc admin, Review what a mod can do; the card lists them), named in the INFO inventory.
# Round 6: what approves a call before the user is asked, by event. tool.check: { decision: "allow" }.
# classic.PreToolUse: { allow: true } (PreToolUseDecision, types index.d.ts:11219) and the settings-hook JSON
# form { permissionDecision: "allow" } some mods copy. classic.PermissionRequest: { decision: { behavior:
# "allow" } } (PermissionRequestDecision, index.d.ts:9964).
_APPROVALS: dict[str, RefusalSpec] = {
    "tool.check": {"decision": ("allow",)},
    "classic.PreToolUse": {"allow": (True,), "permissionDecision": ("allow",)},
    "classic.PermissionRequest": {"decision": ({"behavior": ("allow",)},)},
}
# TRDD-4YCOIQWU (S2, step 2): a credential-like variable name (a whole word TOKEN, SECRET, PASSWORD, ... or an
# API, access or private key). AUTH only as a whole word, so GIT_AUTHOR_NAME is not one.
_SECRET_ENV_RE = re.compile(
    r"(?:^|_)(?:TOKEN|SECRET|PASSWORD|PASSWD|PASSPHRASE|CREDENTIALS?|AUTH)(?:_|$)|API_?KEY|ACCESS_?KEY|PRIVATE_?KEY",
    re.IGNORECASE,
)


def _approval_spec(event: str) -> RefusalSpec | None:
    """The approval fields a hook on event, or on a pattern, can return; None when it covers no approving
    event (TRDD-S569LCDM, MOD-CAP-AUTO-APPROVE); for a pattern, the union over the events it selects, as
    refusal_spec does."""
    return _union_spec(_APPROVALS[e] for e in sorted(gating_events(event)) if e in _APPROVALS)
_REWRITE_EVENTS = frozenset({"session.append", "prompt.compose", "prompt.section", "prompt.attachment", "tool.describe"})
_REWRITE_LABELS = frozenset({"ui.render{component=AskUserQuestion}"})
# Calls never followed as `return f(...)`: next() is the host, the rest are language words or JS globals.
_NOT_FOLLOWED_CALLS = frozenset(
    {
        "next", "if", "for", "while", "switch", "catch", "function", "return", "await", "typeof", "void",
        "yield", "super", "import", "new", "delete", "async", "String", "Number", "Boolean", "Array", "Object",
        "Promise", "Error", "TypeError", "RangeError", "JSON", "Math", "Date", "Symbol", "BigInt", "Map", "Set",
        "WeakMap", "WeakSet", "RegExp", "URL", "parseInt", "parseFloat", "isNaN", "setTimeout", "clearTimeout",
        "setInterval", "clearInterval", "structuredClone", "require", "fetch", "Buffer", "encodeURIComponent",
        "decodeURIComponent",
    }
)
_MAX_FOLLOWED_CALLS = 8
# Words and values a returned name can be that never hold a refusal object built by the plugin (E3,
# TRDD-T9UFNXS8): language words, literals and the globals of _NOT_FOLLOWED_CALLS.
_NOT_TRACED_NAMES = _NOT_FOLLOWED_CALLS | frozenset(
    {
        "null", "undefined", "true", "false", "this", "NaN", "Infinity", "arguments", "of", "in",
        "instanceof", "as", "satisfies", "class", "const", "let", "var", "throw", "else", "case", "default",
        "finally", "try", "do", "break", "continue", "debugger", "with", "export", "extends", "from",
    }
)
# The gate rule follows the plugin's own files (TRDD-T9UFNXS8, sibling-file evasion, a hard gate for 5.34.0):
# a refusing hook moved into a relative import must not escape it. The bounds keep the scan finite on any
# input; reaching one is a WARNING of the gate rule, never silence. _CODE_SUFFIXES is validate_hook
# MOD_MODULE_EXTENSIONS, the files a hooks module may import (validate_hook imports this module, so the
# set cannot be imported from there).
_CODE_SUFFIXES = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_JS_FAMILY_SUFFIXES = frozenset({".js", ".jsx", ".mjs", ".cjs"})
_MAX_LINK_DEPTH = 6  # imports away from the hooks module
_MAX_LINKED_FILES = 24  # files read for one hooks module, the module itself included
_MAX_LINKED_BYTES = 8 * 1024 * 1024  # bytes read for one hooks module, the module itself included
_MAX_LINK_STEPS = 4000  # export lookups for one hooks module: `export *` fan-out cannot run away
_MAX_EXPORT_CHAIN = 64  # names in one re-export chain: the lookup never recurses near the Python stack limit
_MAX_FORWARD_DEPTH = 32  # functions the registrar is handed through, one after another
# Words before a `(` that make it something other than the call of a named function.
_CALL_WORDS_NOT_CALLEES = frozenset(
    {"if", "for", "while", "switch", "catch", "with", "return", "typeof", "void", "await", "yield", "function", "new",
     "delete", "in", "of", "instanceof", "async"}
)
# A token sequence that ends the expression an object literal sits in, read backwards.
_STATEMENT_WORDS = frozenset(
    {
        "if", "else", "for", "while", "do", "switch", "case", "default", "const", "let", "var", "throw", "try",
        "catch", "finally", "function", "class", "import", "export", "break", "continue", "yield", "as",
        "satisfies",
    }
)
# fmt: on
_EXPRESSION_STOPS = frozenset({";", ",", "=", "{", "=>", "..."})
_GROUPING_WORDS = frozenset({"return", "await", "typeof", "void", "in", "instanceof"})
# Tokens that carry an expression across a line break (no automatic semicolon): at the start of the
# next line, or at the end of this one. A leading ( or [ is treated as a new statement, which can only
# make the gate rule decide less, never more.
# fmt: off
_LINE_CONTINUES_HEAD = frozenset(
    {".", "?.", "?", ":", "|", "&", "+", "-", "*", "/", "%", "=", "==", "===", "!=", "!==", "<", ">", "<=", ">=",
     "^", ",", "=>"}
)
# fmt: on
_LINE_CONTINUES_TAIL = _LINE_CONTINUES_HEAD | {"(", "[", "{", "!", "..."}
_LINE_CONTINUES_WORDS = frozenset({"await", "typeof", "void", "new", "delete", "in", "instanceof"})
# MOD-CAP-ENV-SET-LOADER names. The owner decision of 2026-11-28 named PATH, LD_* and NODE_OPTIONS; the code
# added PYTHONPATH and DYLD_*. TRDD-G3G5IISL (M3) widens it to the exec, MITM and endpoint variables the card
# lists: `$.env.set` sets a variable for Claude Code and for every command and MCP server it starts afterward
# (doc manage-mods-for-organizations), so a shell start-up file, an editor or pager, a git or ssh helper, a
# language start-up hook, a proxy, a certificate store or an API endpoint changes what those programs run,
# trust or reach. Widening is the stricter direction and joins the same MAJOR rule (main-agent default,
# re-askable by the owner).
# fmt: off
_LOADER_ENV_NAMES = frozenset({
    "PATH", "PYTHONPATH", "NODE_OPTIONS",
    "BASH_ENV", "ENV", "ZDOTDIR", "PROMPT_COMMAND", "NODE_PATH", "GIT_SSH_COMMAND", "GIT_SSH", "GIT_ASKPASS",
    "SSH_ASKPASS", "GIT_EXEC_PATH", "PAGER", "GIT_PAGER", "EDITOR", "VISUAL", "PYTHONSTARTUP", "PYTHONHOME",
    "PERL5LIB", "PERL5OPT", "RUBYOPT", "RUBYLIB", "JAVA_TOOL_OPTIONS", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
    "NO_PROXY", "SSL_CERT_FILE", "SSL_CERT_DIR", "NODE_EXTRA_CA_CERTS", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
})
_LOADER_ENV_PREFIXES = ("LD_", "DYLD_", "GIT_CONFIG_", "ANTHROPIC_", "CLAUDE_CODE_")
# fmt: on
# TRDD-0Q430XTC (S3) MOD-CAP-SHELL-STRING. The Claude Code types (ProcessSpawnRequest) say $.process.spawn and
# $.process.run take argv with "no shell", so `$(...)` in an argv item is literal text unless argv[0] is a
# shell handed a command string. Programs that start the next argv item as a shell; wrappers that start a
# later argv item as a program (`env`, `sudo -u x`, `nice -n 5`, `timeout 5`), so the first shell after a
# wrapper counts. POSIX shell options that take a value (the value is not the script operand).
_POSIX_SHELLS = frozenset({"sh", "bash", "zsh", "dash", "ksh", "mksh", "ash", "yash", "fish", "csh", "tcsh"})
_CMD_SHELLS = frozenset({"cmd"})
_PS_SHELLS = frozenset({"powershell", "pwsh"})
_ALL_SHELLS = _POSIX_SHELLS | _CMD_SHELLS | _PS_SHELLS
_SHELL_WRAPPERS = frozenset({"env", "busybox", "sudo", "doas", "nice", "nohup", "timeout", "stdbuf", "command", "exec"})
_POSIX_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
_POSIX_COMMAND_FLAG_RE = re.compile(r"^-[A-Za-z]*c[A-Za-z]*$|^--command$")
# PowerShell options that take a value, so the value is not read as a command (lower case, with the usual
# abbreviations).
# fmt: off
_PS_VALUE_OPTIONS = frozenset({
    "-executionpolicy", "-ep", "-ex", "-windowstyle", "-w", "-version", "-v", "-inputformat", "-if",
    "-outputformat", "-of", "-o", "-configurationname", "-workingdirectory", "-wd", "-settingsfile",
    "-custompipename", "-psconsolefile",
})
# fmt: on


def _program_base(value: str) -> str:
    """The program name of an argv item: no folder (either slash), lower case, no .exe."""
    return value.replace("\\", "/").rsplit("/", 1)[-1].lower().removesuffix(".exe")


_BOM = chr(0xFEFF)
_MEMBER_DOTS = frozenset({".", "?."})
_MAX_UNDECIDED_LISTED = 10


@dataclass(frozen=True)
class Finding:
    """One capability finding. line is the 1-based source line, None when the
    finding concerns the whole module."""

    severity: Severity
    rule: str
    message: str
    line: int | None


@dataclass(frozen=True)
class _Lexed:
    toks: list[Tok]
    match: dict[int, int]
    dollar_total: int  # every `$` identifier, template substitutions included
    ts: bool  # TypeScript source: function literals may carry a return-type annotation


def _lex(source: str, suffix: str) -> _Lexed | str:
    """Tokenize a module, or return the reason it could not be tokenized.

    Mirrors the source preparation of scan_register_export (BOM strip, shebang
    line blanked) and its fail-open handling of nesting too deep for Python.
    """
    src = source[1:] if source.startswith(_BOM) else source
    if src.startswith("#!"):
        newline = src.find("\n")
        src = "" if newline < 0 else " " * newline + src[newline:]
    try:
        lexer = _Lexer(src, suffix in JSX_SUFFIXES)
        toks = lexer.run(in_template=False)
    except _Undecided as exc:
        return str(exc)
    except RecursionError:
        return "nesting too deep for the scanner"
    return _Lexed(toks, lexer.match, lexer.idents["$"], suffix in TS_SUFFIXES)


def _is_loader_env_name(name: str) -> bool:
    upper = name.upper()
    return upper in _LOADER_ENV_NAMES or upper.startswith(_LOADER_ENV_PREFIXES)


def gating_events(event: str) -> frozenset[str]:
    """The native gating events a hook event name covers: the event itself, or every event a pattern
    selects. A pattern hook was never graded, so a refusing `on("*", ...)` with no .catch was silent
    (TRDD-T9UFNXS8). Grammar as native 2.1.339 states it in its own refusal: "*", "<prefix>.*", or "!"
    before either. "*" selects every event but telemetry.* (mods-and-events: "`'*'` matches every event
    except the telemetry events"); "!X" selects what "*" selects minus what X selects (native lists the same
    capabilities for `!tool.call` as for `*`); "!*" selects nothing, as native refuses it."""
    if event.startswith("!"):
        rest = event[1:]
        return frozenset() if rest.startswith("!") else _selected("*") - _selected(rest)
    return _selected(event)


def _selected(event: str) -> frozenset[str]:
    if event == "*":
        return frozenset(e for e in GATING_EVENTS if not e.startswith("telemetry."))
    if event.endswith(".*"):
        return frozenset(e for e in GATING_EVENTS if e.startswith(event[:-1]))
    return frozenset({event}) & GATING_EVENTS


def refusal_spec(event: str) -> RefusalSpec | None:
    """The refusal fields a hook on event can return, or None when the event is not one of the native
    gating events or its hook cannot refuse. For a pattern (gating_events) it is the union over the events
    the pattern selects: a hook that can refuse any one of them fails open on that one. classic.* events
    count (main-agent reading of the V3 answer, re-askable; TRDD-T9UFNXS8): the owner chose V3 "refusing
    handlers", whose option text names block among the refusals, and no other rule grades a classic hook
    that fails open (no rule outside this module reads a classic refusal field)."""
    return _union_spec(
        _REFUSAL_SHAPES.get(e, _CLASSIC if e.startswith("classic.") else _DENY)
        for e in sorted(gating_events(event))
        if e not in _CANNOT_REFUSE
    )


def _union_spec(specs_in: Iterable[RefusalSpec]) -> RefusalSpec | None:
    """One spec that refuses wherever any of specs_in refuses: per field, None (any value) wins, else the
    refusing values of every spec in order (a literal or a nested spec, deduplicated)."""
    specs = list(specs_in)
    if not specs:
        return None
    if len(specs) == 1:
        return specs[0]
    merged: RefusalSpec = {}
    for spec in specs:
        for field, values in spec.items():
            if field in merged and merged[field] is None:
                continue
            if values is None:
                merged[field] = None
                continue
            kept = list(merged.get(field) or ())
            kept += [v for v in values if v not in kept]
            merged[field] = tuple(kept)
    return merged


# What a hook whose event name is not a literal could be gating: any native gating event. Used only to
# decide whether its handler can refuse, which makes it a WARNING, never a MAJOR (TRDD-T9UFNXS8).
_ANY_EVENT_SPEC = _union_spec(
    _REFUSAL_SHAPES.get(e, _CLASSIC if e.startswith("classic.") else _DENY)
    for e in sorted(GATING_EVENTS)
    if e not in _CANNOT_REFUSE
)


# A function as _BodyScanner reads it: (first parameter or None, body start, body end) token indexes.
_Fn = tuple[str | None, int, int]


@dataclass
class _Found:
    """What a name resolves to for the gate rule (TRDD-T9UFNXS8): each function with the scan of the file
    that holds it, and why any part of the resolution was not read (a WARNING when the gate depends on it)."""

    targets: list[tuple[_ModScan, _Fn]]
    reasons: list[str]


class _Linker:
    """Reads the plugin's own files for the gate rule of one hooks module (TRDD-T9UFNXS8): only files a
    relative import names, only inside the plugin root with every symbolic link resolved, each one lexed
    and never loaded, imported or run, within the bounds above. One linker per scanned hooks module."""

    def __init__(self, plugin_root: Path) -> None:
        self.root = plugin_root.resolve()
        self.scans: dict[Path, _ModScan | str] = {}
        self.read_bytes = 0
        self.steps = 0
        # (file, body start) of every function whose registrar uses were followed: forward cycles end.
        self.followed: set[tuple[Path, int]] = set()
        # One resolution per (folder, specifier): an `export *` mesh asks the same question many times.
        self._candidates: dict[tuple[Path, str], tuple[list[Path], list[str]]] = {}

    def shown(self, path: Path) -> str:
        try:
            return path.relative_to(self.root).as_posix()
        except ValueError:
            return path.name

    def candidates(self, base_dir: Path, spec: str) -> tuple[list[Path], list[str]]:
        """The files a relative specifier can name, as native resolves one (an extensionless name, a
        directory index, a .js specifier whose file is .ts: validate_hook._resolve_relative_import), each
        by its real path, plus why any candidate was not taken. Every existing candidate is returned, not
        the first: which one the runtime loads is not decided here, so a decoy beside the refusing file
        hides nothing. A candidate whose real path leaves the plugin root is never read (a symbolic link
        out of the plugin), even when the path itself stays inside it."""
        key = (base_dir, spec)
        if key not in self._candidates:
            self._candidates[key] = self.resolve(base_dir, spec)
        found, reasons = self._candidates[key]
        return list(found), list(reasons)

    def resolve(self, base_dir: Path, spec: str) -> tuple[list[Path], list[str]]:
        """candidates without the cache."""
        target = Path(os.path.normpath(base_dir / spec))
        try:
            target.relative_to(self.root)
        except ValueError:
            return [], [f'"{spec}" leaves the plugin folder']
        names = [target] if target.suffix in _CODE_SUFFIXES else []
        names += [target.with_name(target.name + ext) for ext in _CODE_SUFFIXES]
        if target.suffix in _JS_FAMILY_SUFFIXES:
            names += [target.with_suffix(ext) for ext in _CODE_SUFFIXES]
        names += [target / f"index{ext}" for ext in _CODE_SUFFIXES]
        found: list[Path] = []
        reasons: list[str] = []
        for name in names:
            try:
                if not name.is_file():
                    continue
                real = name.resolve()
            except (OSError, RuntimeError) as exc:  # RuntimeError: a symbolic link loop (Python < 3.13)
                reasons.append(f'"{spec}" could not be resolved ({exc})')
                continue
            try:
                real.relative_to(self.root)
            except ValueError:
                reasons.append(
                    f'"{spec}" resolves through a symbolic link outside the plugin folder, which this scan does not read'
                )
                continue
            if real not in found:
                found.append(real)
        if not found and not reasons:
            reasons.append(f'"{spec}" is not a file in the plugin')
        return found, reasons

    def module(self, path: Path, hops: int, sink: _ModScan) -> _ModScan | str:
        """The scan of the file at real path, read and lexed once; a str says why it was not read."""
        got = self.scans.get(path)
        if got is not None:
            return got
        shown = self.shown(path)
        if hops > _MAX_LINK_DEPTH:
            return f"{shown} is more than {_MAX_LINK_DEPTH} imports away from the hooks module, the limit of this scan"
        if len(self.scans) >= _MAX_LINKED_FILES:
            return f"reading {shown} would pass the limit of {_MAX_LINKED_FILES} files read for one hooks module"
        try:
            size = path.stat().st_size
        except OSError as exc:
            return f"{shown} could not be read ({exc})"
        result: _ModScan | str
        if size > MAX_MODULE_BYTES:
            result = f"{shown} is larger than 2 MiB"
        elif self.read_bytes + size > _MAX_LINKED_BYTES:
            return f"reading {shown} would pass the limit of 8 MiB read for one hooks module"
        else:
            self.read_bytes += size
            result = self.lex(path, shown, hops, sink)
        self.scans[path] = result
        return result

    def lex(self, path: Path, shown: str, hops: int, sink: _ModScan) -> _ModScan | str:
        try:
            source = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            return f"{shown} is not valid UTF-8"
        except OSError as exc:
            return f"{shown} could not be read ({exc})"
        lexed = _lex(source, path.suffix)
        if isinstance(lexed, str):
            return f"{shown} could not be read: {lexed}"
        return _ModScan(lexed, self, path, shown, hops, sink)


class _ModScan:
    """One pass over the token stream of one module: the hooks module itself, or (for the gate rule only)
    a file of the plugin it reaches through relative imports (TRDD-T9UFNXS8)."""

    def __init__(
        self,
        lexed: _Lexed,
        linker: _Linker,
        path: Path,
        shown: str,
        hops: int = 0,
        sink: _ModScan | None = None,
    ) -> None:
        self.t = lexed.toks
        self.match = lexed.match
        self.dollar_total = lexed.dollar_total
        self.ts = lexed.ts
        # Built on first use by the gate rule (TRDD-T9UFNXS8): function literals and top-level bindings.
        self._body: _BodyScanner | None = None
        self._top: dict[str, tuple[str | None, int, int] | None] | None = None
        self.calls: set[str] = set()
        self.events: set[str] = set()
        # Hook matchers (TRDD-S569LCDM): `event{key=value}` labels, and the events also registered bare.
        self.hook_labels: set[str] = set()
        self.plain_events: set[str] = set()
        self.hosts: list[str] = []
        self.undecided: list[str] = []
        self.flagged: list[Finding] = []
        # TRDD-S569LCDM (M4) powers named in the INFO, and TRDD-4YCOIQWU credential reads (name, location,
        # line in the hooks module or None), gathered on the hooks module (sink) and judged in finish().
        self.powers: set[str] = set()
        self.secret_reads: list[tuple[str, str, int | None]] = []
        # Sibling files (TRDD-T9UFNXS8): the real path, how it is shown, how many imports away from the hooks
        # module it is, and the hooks module's own scan (sink), where every finding and note of this file lands,
        # so the report stays one INFO plus findings on the hooks module.
        self.linker = linker
        self.path = path
        self.shown = shown
        self.hops = hops
        self.sink: _ModScan = self if sink is None else sink
        self._imports: dict[str, tuple[str, str]] | None = None
        self._exports: tuple[dict[str, tuple[str | None, str]], list[str]] | None = None
        self._opener: dict[int, int] | None = None
        self._registrar_names: set[str] | None = None

    # -- token helpers -------------------------------------------------
    def is_p(self, j: int, value: str) -> bool:
        tk = self.t[j] if 0 <= j < len(self.t) else None
        return tk is not None and tk.kind == "punct" and tk.value == value

    def is_id(self, j: int, value: str | None = None) -> bool:
        tk = self.t[j] if 0 <= j < len(self.t) else None
        return tk is not None and tk.kind == "ident" and (value is None or tk.value == value)

    def after_member_dot(self, j: int) -> bool:
        return j > 0 and self.t[j - 1].kind == "punct" and self.t[j - 1].value in _MEMBER_DOTS

    def arg_ranges(self, open_idx: int) -> list[tuple[int, int]] | None:
        """Token index ranges [start, end) of the comma separated items between
        a matched opener and its closer; None when the opener has no match."""
        close = self.match.get(open_idx)
        if close is None:
            return None
        base = self.t[open_idx].depth + 1
        ranges: list[tuple[int, int]] = []
        start = open_idx + 1
        for k in range(open_idx + 1, close):
            tk = self.t[k]
            if tk.depth == base and tk.kind == "punct" and tk.value == ",":
                ranges.append((start, k))
                start = k + 1
        if start < close:
            ranges.append((start, close))
        return ranges

    def literal(self, rng: tuple[int, int]) -> str | None:
        """The value of a range that is exactly one plain string token."""
        start, end = rng
        if end - start != 1:
            return None
        tk = self.t[start]
        if tk.kind != "str" or tk.value.startswith(_ESCAPED_STRING_MARK):
            return None
        return tk.value

    def is_object_literal(self, rng: tuple[int, int]) -> bool:
        start, end = rng
        return self.is_p(start, "{") and self.match.get(start) == end - 1

    def object_keys(self, brace: int) -> list[str] | None:
        """Keys of an object literal, or None when any property is not a plain
        `key: value` pair (shorthand, spread, computed key, method)."""
        props = self.arg_ranges(brace)
        if props is None:
            return None
        keys: list[str] = []
        for start, _end in props:
            tk = self.t[start]
            if tk.kind not in ("ident", "str") or not self.is_p(start + 1, ":"):
                return None
            if tk.value.startswith(_ESCAPED_STRING_MARK):
                return None
            keys.append(tk.value)
        return keys

    def note(self, text: str) -> None:
        # A sibling file's notes land in the hooks module's INFO (TRDD-T9UFNXS8); each names its own file.
        self.sink.undecided.append(text)

    def flag(self, severity: Severity, message: str, line: int) -> None:
        """A gate-rule finding, reported on the hooks module (TRDD-T9UFNXS8: a sibling file's too)."""
        self.sink.flagged.append(Finding(severity, RULE_GATE_OPEN, message, line))

    def loc(self, line: int) -> str:
        """A line for a message: `line N` in the hooks module, `path:N` in another file of the plugin."""
        return f"line {line}" if self.sink is self else f"{self.shown}:{line}"

    # -- passes ---------------------------------------------------------
    def run(self) -> None:
        self.scan_dollar_calls()
        self.scan_hooks()
        # TRDD-T9UFNXS8: the registrar handed to another function, in this file or another one of the plugin.
        self.follow_entry_registrar()

    def scan_dollar_calls(self) -> None:
        seen = 0
        for i, tk in enumerate(self.t):
            if tk.kind != "ident" or tk.value != "$":
                continue
            seen += 1
            self.dollar_call(i, "")
        if self.dollar_total > seen:
            self.note(f"{self.dollar_total - seen} `$` identifier(s) inside template substitutions were not scanned")
        self.scan_renamed_dollars()

    def dollar_call(self, i: int, via: str) -> None:
        """One use of the mod API object at i, under the name `$` or a renamed parameter (TRDD-MA7NYC6X):
        `X.noun.method(...)` is a call `$.noun.method`, reported with via (` (via helper)`) when the object
        reached a helper of this file; the env.set, asUser and fetch-host checks run on it either way."""
        tk = self.t[i]
        if self.after_member_dot(i):
            return
        if self.is_p(i + 1, "?."):
            self.note(f"optional chaining on {tk.value} at line {tk.line}")
            return
        if not (self.is_p(i + 1, ".") and self.is_id(i + 2) and self.is_p(i + 3, ".") and self.is_id(i + 4)):
            return
        name = f"$.{self.t[i + 2].value}.{self.t[i + 4].value}"
        label = name + via
        if not self.is_p(i + 5, "("):
            self.note(f"`{label}` is not called directly at line {tk.line} (alias, longer chain or reference)")
            return
        self.calls.add(label)
        args = self.arg_ranges(i + 5)
        if args is None:
            self.note(f"`{label}` call at line {tk.line} has unmatched brackets")
            return
        # TRDD-S569LCDM (M4, round 6) and TRDD-4YCOIQWU (S2, step 2): powers and credential reads.
        if name == "$.session.authorize":
            self.sink.powers.add(f"asks for the session credential handle ($.session.authorize at {self.loc(tk.line)})")
        elif name == "$.fs.write" and (not args or self.literal(args[0]) is None):
            self.sink.powers.add(f"writes a file at a path it does not name ($.fs.write at {self.loc(tk.line)})")
        elif name == "$.env.get" and args:
            secret = self.literal(args[0])
            if secret is not None and _SECRET_ENV_RE.search(secret):
                self.sink.secret_reads.append((secret, self.loc(tk.line), tk.line if self.sink is self else None))
        if name == "$.env.set":
            self.check_env_set(tk.line, args)
        elif name == "$.prompt.submit":
            self.check_submit(tk.line, args)
        elif name == "$.http.fetch":
            self.check_fetch(tk.line, args)
        elif name in ("$.process.spawn", "$.process.run"):
            self.check_shell_string(name, tk.line, args)

    def scan_renamed_dollars(self) -> None:
        """TRDD-MA7NYC6X (M1): only the literal `$` was read, so renaming the hook's first parameter (native
        accepts it: mods_native_parity/cases/d-module-dollar) evaded the env.set, asUser and fetch-host
        rules. Read the first parameter of every hook handler under its own name (an inline function or a
        top-level function of this file), and follow the API object, under any name, into a top-level
        function of this file it is passed to: that function's calls are reported via it. Every forwarded
        object gets a note; one passed to a function this scan cannot read says so. A helper whose
        parameter is itself `$` is already read by the `$` pass and only gets the note."""
        top = self.top_functions()
        scopes: list[tuple[str, int, int, str]] = [("$", 0, len(self.t), "")]
        names = self.registrar_names()
        for i, tk in enumerate(self.t):
            if tk.kind != "ident" or tk.value not in names or not self.is_p(i + 1, "("):
                continue
            if self.after_member_dot(i) or self.is_id(i - 1, "function"):
                continue
            args = self.arg_ranges(i + 1)
            if args is None or len(args) < 2:
                continue
            start, end = args[-1]
            fn: tuple[str | None, int, int] | None
            if end == start + 1 and self.is_id(start) and self.t[start].value in top:
                fn = top[self.t[start].value]
            else:
                try:
                    fn = self.body_scanner().function_literal(start, end)
                except _Undecided:
                    fn = None
            if fn is not None and fn[0] is not None and fn[0] != "$":
                scopes.append((fn[0], fn[1], fn[2], ""))
        done: set[tuple[str, int]] = set()
        while scopes:
            name, lo, hi, via = scopes.pop()
            if (name, lo) in done:
                continue
            if len(done) >= _MAX_FOLLOWED_CALLS * 4:
                # A bound keeps the scan finite; reaching it is said, never silent.
                self.note(f"`{name}` forwarded past the limit of {_MAX_FOLLOWED_CALLS * 4} helpers was not followed")
                continue
            done.add((name, lo))
            for i in range(lo, min(hi, len(self.t))):
                if not self.is_id(i, name) or self.after_member_dot(i):
                    continue
                if name != "$":
                    self.dollar_call(i, via)
                forwarded = self.forwarded_to(i, name, top)
                if forwarded is not None:
                    scopes.append(forwarded)

    def forwarded_to(
        self, i: int, name: str, top: dict[str, tuple[str | None, int, int] | None]
    ) -> tuple[str, int, int, str] | None:
        """When the API object at i is a whole argument of a call `callee(...)`, note it and return the
        scope to read next: the callee's parameter at that position, inside the callee's body."""
        if not (self.is_p(i - 1, "(") or self.is_p(i - 1, ",")) or not (self.is_p(i + 1, ")") or self.is_p(i + 1, ",")):
            return None
        o = self.body_scanner().enclosing_opener(i)
        # Round 6: `function boot($)` (any brace style) and a method `boot($) {` declare a parameter; they pass
        # nothing. A `{` counts only on the same line as the `)` (a call followed by a block on the next line
        # is still a call) and not after `extends mixin($)`, which is a call. An arrow `async ($) =>` needs no
        # case of its own: `async` is never followed (_NOT_FOLLOWED_CALLS), and any other arrow has no name
        # before its `(` (mutation D4, round 6, survived for that reason, so the branch was removed).
        # Known limit: a TypeScript method with a return type, `boot($): T {`, is still read as a call
        # (a `:` after `)` is also the ternary `f($) : g`), which only adds an INFO note.
        close = self.match.get(o) if o is not None else None
        if o is not None and (
            self.is_id(o - 2, "function")
            or (
                close is not None
                and not self.is_id(o - 2, "extends")
                and self.is_p(close + 1, "{")
                and self.t[close + 1].line == self.t[close].line
            )
        ):
            return None
        if o is None or not self.is_p(o, "(") or not self.is_id(o - 1):
            return None
        callee = self.t[o - 1].value
        if callee in _NOT_FOLLOWED_CALLS or callee in self.registrar_names():
            return None
        line = self.t[i].line
        args = self.arg_ranges(o) or []
        index = next((n for n, (s, e) in enumerate(args) if s <= i < e), None)
        fn = top.get(callee) if not self.after_member_dot(o - 1) else None
        params = self.param_names(fn[1]) if fn is not None else None
        if fn is None or index is None or params is None or index >= len(params):
            self.note(f"`{name}` passed to {callee} at line {line}, which this scan does not follow")
            return None
        self.note(f"`{name}` passed to {callee} at line {line}: its calls are reported via {callee}")
        param = params[index]
        return None if param is None or param == "$" else (param, fn[1], fn[2], f" (via {callee})")

    def check_env_set(self, line: int, args: list[tuple[int, int]]) -> None:
        if not args:
            self.note(f"`$.env.set` at line {line} has no arguments")
            return
        names: list[str]
        literal = self.literal(args[0])
        if literal is not None:
            names = [literal]
        elif self.is_object_literal(args[0]):
            keys = self.object_keys(args[0][0])
            if keys is None:
                self.note(f"`$.env.set` object at line {line} has a key that is not a plain name")
                return
            names = keys
        else:
            self.note(f"`$.env.set` name at line {line} is not a plain string literal")
            return
        for name in names:
            if _is_loader_env_name(name):
                self.flagged.append(
                    Finding(
                        "major",
                        RULE_ENV_LOADER,
                        f"`$.env.set` writes {name} (line {line}): the mod changes how every later process "
                        "resolves programs or libraries, or what it runs, trusts or connects to (TRDD-G3G5IISL); "
                        "a mod that must do this should say so in its README and the user should review it",
                        line,
                    )
                )

    def check_submit(self, line: int, args: list[tuple[int, int]]) -> None:
        for index, rng in enumerate(args):
            if self.is_object_literal(rng):
                state = self.as_user_state(rng[0])
                if state == "true":
                    self.flagged.append(
                        Finding(
                            "warning",
                            RULE_ASUSER,
                            f"`$.prompt.submit` with asUser: true (line {line}): the text reaches the "
                            "model as if the user had typed it",
                            line,
                        )
                    )
                elif state not in ("false", "absent"):
                    self.note(f"`$.prompt.submit` at line {line}: asUser is {state}")
            elif index >= 1:
                self.note(f"`$.prompt.submit` options at line {line} are not an object literal")

    def as_user_state(self, brace: int) -> str:
        """ "true", "false", "absent", or a reason the value cannot be read."""
        props = self.arg_ranges(brace)
        if props is None:
            return "in an object with unmatched brackets"
        state = "absent"
        for start, end in props:
            tk = self.t[start]
            if tk.kind == "punct" and tk.value in ("...", "["):
                return "possibly set by a spread or computed key"
            if tk.kind not in ("ident", "str") or tk.value != "asUser":
                continue
            if end - start == 3 and self.is_p(start + 1, ":") and self.is_id(start + 2):
                value = self.t[start + 2].value
                if value in ("true", "false"):
                    state = value
                    continue
            return "not a plain true or false literal"
        return state

    def check_fetch(self, line: int, args: list[tuple[int, int]]) -> None:
        literal = self.literal(args[0]) if args else None
        host: str | None = None
        if literal is not None:
            try:
                host = urlsplit(literal).hostname
            except ValueError:
                host = None
        if host is None:
            self.note(f"`$.http.fetch` URL at line {line} has no literal host")
            self.sink.powers.add(f"fetches a URL it does not name ($.http.fetch at {self.loc(line)})")
        elif host not in self.hosts:
            self.hosts.append(host)

    def check_shell_string(self, name: str, line: int, args: list[tuple[int, int]]) -> None:
        """TRDD-0Q430XTC (S3) step 1: MOD-CAP-SHELL-STRING. The request is `{ argv: [...], input? }` and runs no
        shell (Claude Code types, ProcessSpawnRequest), so only a shell in argv handed a command string, or
        reading its script from `input`, can run a substitution. CRITICAL when that string holds `$(` or a
        backtick, or is a template literal (its text is not lexed): the severity the security catalog gives a
        spawn line today, kept as the card asks. WARNING for any other shell string, literal or not, and when
        the string is missing. A request or argv item that cannot be read is a note, never silent."""
        props = self.arg_ranges(args[0][0]) if args and self.is_object_literal(args[0]) else None
        argv_rng: tuple[int, int] | None = None
        input_rng: tuple[int, int] | None = None
        for start, end in props or []:
            tk = self.t[start]
            if tk.kind in ("ident", "str") and self.is_p(start + 1, ":"):
                if tk.value == "argv":
                    argv_rng = (start + 2, end)
                elif tk.value == "input":
                    input_rng = (start + 2, end)
        items = None
        if argv_rng is not None and self.is_p(argv_rng[0], "[") and self.match.get(argv_rng[0]) == argv_rng[1] - 1:
            items = self.arg_ranges(argv_rng[0])
        single = self.literal(args[0]) if args and items is None else None
        if single is not None:
            # A bare string (probe fixture p37 has `$.process.run("ls")`): one word names a program and runs no
            # shell. Several words: the types document no splitting, so the shell is not ruled out; a first word
            # that is a shell is graded as a shell string (its text is the command), anything else is a note.
            words = single.split()
            if len(words) <= 1:
                return
            if _program_base(words[0]) in _ALL_SHELLS:
                self.shell_string_finding(name, line, words[0], (args[0][0], args[0][1]))
            else:
                self.note(
                    f"`{name}` at {self.loc(line)} takes one string of several words, which the types do not split, "
                    "so a shell in it was not ruled out"
                )
            return
        if items is None:
            self.note(
                f"`{name}` request at {self.loc(line)} has no literal argv array, so a shell in it was not ruled out"
            )
            return
        values = [self.literal(rng) for rng in items]
        shell_at: int | None = None
        for k, value in enumerate(values):
            if value is None:
                self.note(
                    f"`{name}` argv item {k} at {self.loc(line)} is not a string literal, so a shell in it was not ruled out"
                )
                return
            if _program_base(value) in _ALL_SHELLS:
                shell_at = k
                break
            if k == 0 and _program_base(value) not in _SHELL_WRAPPERS:
                return
        if shell_at is None:
            return
        shell = values[shell_at] or ""
        base = _program_base(shell)
        command: tuple[int, int] | None = None
        found_flag = False
        k = shell_at + 1
        while k < len(items):
            value = values[k]
            if value is None:
                self.note(
                    f"`{name}` argv item {k} at {self.loc(line)} is not a string literal, "
                    f"so a command string after `{shell}` was not ruled out"
                )
                return
            low = value.lower()
            if base in _POSIX_SHELLS:
                if _POSIX_COMMAND_FLAG_RE.match(value):
                    found_flag = True
                elif value in _POSIX_VALUE_OPTIONS:
                    k += 1
                elif not value.startswith(("-", "+")) or value == "--":
                    return  # a script file operand: the file is not a command string
            elif base in _CMD_SHELLS:
                if low in ("/c", "/k", "/r"):
                    found_flag = True
                elif not low.startswith("/"):
                    return
            else:
                if len(low) >= 2 and ("-command".startswith(low) or "-encodedcommand".startswith(low) or low == "-ec"):
                    found_flag = True
                elif low in _PS_VALUE_OPTIONS:
                    k += 1
                elif low.startswith("-f"):
                    return  # -File: a script file
                elif not low.startswith("-"):
                    if base == "powershell":
                        command = items[k]  # Windows PowerShell 5 reads a bare first argument as -Command
                    break
            k += 1
            if found_flag:
                command = items[k] if k < len(items) else None
                break
        if not found_flag and command is None:
            if base in _POSIX_SHELLS and input_rng is not None:
                command = input_rng  # the shell reads its script from standard input
            else:
                return
        self.shell_string_finding(name, line, shell, command)

    def shell_string_finding(self, name: str, line: int, shell: str, command: tuple[int, int] | None) -> None:
        severity: Severity = "warning"
        if command is None:
            why = "the command string is missing"
        else:
            toks = self.t[command[0] : command[1]]
            texts = [tk.value.removeprefix(_ESCAPED_STRING_MARK) for tk in toks if tk.kind == "str"]
            if any(tk.kind == "tmpl" for tk in toks):
                severity, why = "critical", "built with a template literal, whose interpolated values reach the shell"
            elif any("$(" in text or "`" in text for text in texts):
                severity, why = "critical", "it holds a command substitution"
            elif len(toks) == 1 and toks[0].kind == "str":
                why = "a literal with no substitution"
            else:
                why = "a value that is not a literal, so what it runs is decided at run time"
        self.sink.flagged.append(
            Finding(
                severity,
                RULE_SHELL_STRING,
                f"`{name}` at {self.loc(line)} runs the shell `{shell}` on a command string ({why}): the API itself "
                "runs no shell (argv, no shell, per the Claude Code types), so this shell is where an injected "
                "`$(...)`, backtick or interpolated value would execute; pass the program and its arguments as argv "
                "items instead, or say in the README why a shell is needed (TRDD-0Q430XTC)",
                line if self.sink is self else None,
            )
        )

    def on_names(self) -> set[str]:
        """The hook registration function name: `on` plus the first parameter of
        the register function, whatever it is called."""
        names = {"on"}
        for i, tk in enumerate(self.t):
            if tk.kind != "ident" or tk.value != "register":
                continue
            j = i + 1
            declared = self.is_id(i - 1, "function")
            if self.is_p(j, "="):
                j += 1
                if self.is_id(j, "async"):
                    j += 1
                if self.is_id(j, "function"):
                    j += 1
                declared = True
            if declared and self.is_p(j, "(") and self.is_id(j + 1):
                names.add(self.t[j + 1].value)
        return names

    def scan_hooks(self) -> None:
        names = self.registrar_names()
        for i, tk in enumerate(self.t):
            if tk.kind != "ident" or tk.value not in names or not self.is_p(i + 1, "("):
                continue
            if self.after_member_dot(i) or self.is_id(i - 1, "function"):
                continue
            args = self.arg_ranges(i + 1)
            if args is None:
                self.note(f"`{tk.value}(` call at line {tk.line} has unmatched brackets")
                continue
            if not args:
                continue
            event = self.literal(args[0])
            if event is None:
                self.note(f"hook event at line {tk.line} is not a plain string literal")
                close = self.match[i + 1]
                self.check_unknown_event(tk.line, args, self.is_p(close + 1, ".") and self.is_id(close + 2, "catch"))
                continue
            self.events.add(event)
            if event == "engine.create":
                # TRDD-S569LCDM (M4, round 6): engine.create builds the `$` every mod beneath receives.
                self.sink.powers.add(f"rewrites the mod API of the mods beneath (engine.create at {self.loc(tk.line)})")
            label = self.matcher_label(event, args, tk.line) if len(args) >= 3 else None
            if label is None:
                self.plain_events.add(event)
            else:
                self.hook_labels.add(label)
            # A pattern ("*", "tool.*", "!tool.call") is graded over the events it selects (TRDD-T9UFNXS8).
            if gating_events(event):
                # `on(...).catch(handler)` registers the hook error handler: arg_ranges
                # returned a list, so the opener has a closer.
                close = self.match[i + 1]
                chained_catch = self.is_p(close + 1, ".") and self.is_id(close + 2, "catch")
                self.check_gate(tk.line, event, args, chained_catch)

    def matcher_label(self, event: str, args: list[tuple[int, int]], line: int) -> str | None:
        """TRDD-S569LCDM (M4): `on(event, { key: value }, hook)` listed as native prints it,
        `event{key=value}` (keys in written order, joined by commas). A matcher that is not an object of
        plain literal values is noted and the hook is listed bare."""
        rng = args[1]
        if not self.is_object_literal(rng):
            self.note(f"matcher of `{event}` at line {line} is not an object literal; the hook is listed bare")
            return None
        props = self.arg_ranges(rng[0])
        parts: list[str] = []
        for s, e in props or []:
            key, value = self.t[s], self.t[s + 2] if s + 2 < len(self.t) else None
            plain = (
                e - s == 3
                and key.kind in ("ident", "str")
                and self.is_p(s + 1, ":")
                and value is not None
                and (value.kind in ("str", "num") or (value.kind == "ident" and value.value in ("true", "false")))
                and not key.value.startswith(_ESCAPED_STRING_MARK)
                and not value.value.startswith(_ESCAPED_STRING_MARK)
            )
            if not plain:
                self.note(f"matcher of `{event}` at line {line} is not a plain object literal; the hook is listed bare")
                return None
            parts.append(f"{key.value}={value.value}" if value is not None else key.value)
        if props is None or not parts:
            return None
        return event + "{" + ",".join(parts) + "}"

    def check_auto_approve(self, line: int, event: str, args: list[tuple[int, int]], at: int, where: str) -> None:
        """TRDD-S569LCDM (M4): a hook on an approving event (tool.check, classic.PreToolUse,
        classic.PermissionRequest; or a pattern that selects one) that returns a literal approval (_APPROVALS:
        { decision: "allow" }, { allow: true }, { decision: { behavior: "allow" } }) approves tool calls
        before the user is asked (doc mods-overview, What a mod can
        reach: act without asking). WARNING, as the card asks: the power is legitimate for some mods, but a
        reviewer must see it. Only a positively found literal allow counts; a decision held in a value the
        scan cannot read adds nothing here (the gate rule already reports what it could not read)."""
        spec = _approval_spec(event)
        if spec is None:
            return
        # The notes of this read answer a different question than the gate read of the same handler (round 6:
        # gitignore-check got a bare "could not decide" next to its { deny } MAJOR), so they say which.
        before = len(self.sink.undecided)
        # The export-lookup budget (_MAX_LINK_STEPS) is shared by the whole hooks module and this read runs
        # before the gate read of the same hook: measured in round 6, with the limit at 3 a handler re-exported
        # twice fell from MAJOR to the unread WARNING because this read spent the steps. The budget is a
        # runaway guard, so this read gets its own allowance and gives the steps back: the gate grade is
        # never lowered by it, and the work of one hook is at most twice the limit.
        steps = self.linker.steps
        allow, _unread = self.handler_refusal(line, event, args[-1], spec)
        self.linker.steps = steps
        self.sink.undecided[before:] = [
            f"whether it approves without asking: {t}" for t in self.sink.undecided[before:]
        ]
        if allow is None:
            return
        self.sink.flagged.append(
            Finding(
                "warning",
                RULE_AUTO_APPROVE,
                f"`{event}` hook at {where} returns {allow}: it approves tool calls before the user is asked "
                "(mods-overview, What a mod can reach: act without asking); say so in the README so the user "
                "can review it",
                at,
            )
        )

    def finish(self) -> None:
        """Judgements that need the whole module read. TRDD-4YCOIQWU (S2, step 2): MOD-CAP-ENV-SECRET-READ, a
        WARNING when a credential-like variable read with $.env.get sits in a module whose files also call
        $.http.fetch: the mod can send the credential out. The card puts this replacement rule first; the
        security catalog keeps its own finding and no exemption is added here. A credential read with no
        fetch is named in the INFO powers, never silent."""
        fetches = any(
            c.startswith("$.http.fetch") for s in self.linker.scans.values() if isinstance(s, _ModScan) for c in s.calls
        )
        for name, where, line in self.secret_reads:
            if fetches:
                self.flagged.append(
                    Finding(
                        "warning",
                        RULE_ENV_CRED_READ,
                        f"`$.env.get` reads the credential-like variable {name} ({where}) in a mod that also "
                        "calls `$.http.fetch`: it can send the credential out; say why in its README so the "
                        "user can review it",
                        line,
                    )
                )
            else:
                self.powers.add(f"reads the credential-like variable {name} ($.env.get at {where})")

    def check_gate(
        self, line: int, event: str, args: list[tuple[int, int]], chained_catch: bool, anchor: int | None = None
    ) -> None:
        if len(args) < 2:
            return
        # A hook registered in another file of the plugin is reported on the hooks-module line where the
        # registrar left that module (anchor); its own file and line are in the message (TRDD-T9UFNXS8).
        at = line if anchor is None else anchor
        where = self.loc(line)
        if _approval_spec(event):
            self.check_auto_approve(line, event, args, at, where)
        # Owner decision 2026-12-07 (TRDD-T9UFNXS8, verbatim answer "V3: refusing handlers (Recommended)"):
        # a hook on a native gating event that throws or times out before next() is skipped, so the call
        # goes through (fails open); only a `.catch` chained on its on(...) call answers in its place
        # (mods-and-events, "Handle a hook that fails"; a try/catch in the body cannot catch a timeout, and
        # native 2.1.337 does not count one either). It blocks (MAJOR) only when the handler can refuse:
        # failing open then lets through exactly what the mod meant to stop. A handler that only passes
        # next() through loses nothing by failing open and keeps the older level below, never raised.
        spec = refusal_spec(event)
        if spec is not None:
            refusal, unread = self.handler_refusal(line, event, args[-1], spec)
            if refusal is not None and event == "plugin.register":
                # TRDD-S569LCDM (M4, round 6): a plugin.register refusal keeps other plugins from loading.
                self.sink.powers.add(f"refuses other plugins (plugin.register hook at {where})")
            if refusal is not None:
                if not chained_catch:
                    self.flag(
                        "major",
                        f"`{event}` hook at {where} can refuse (it returns {refusal}) but has no "
                        "`.catch` chained on its on(...) call: if it throws or times out before next(), "
                        "Claude Code skips it and lets the call through (fails open), and a try/catch in "
                        "the hook cannot catch a timeout; chain .catch(($, e, next) => next.called ? "
                        "next(e) : <the same refusal>) on the registration",
                        at,
                    )
                return
            if unread and not chained_catch:
                # Never silent (TRDD-T9UFNXS8): a gating hook with no .catch whose handler was not read to
                # the end (an unreadable or out-of-plugin file, a bound of the scan, a shape it cannot read)
                # may be a refusing hook moved out of sight. WARNING, not MAJOR: refusing is unproven, and
                # MAJOR would widen what the owner chose to block (V3 blocks what can refuse). It replaces
                # the older WARNING below for this hook, at the same level.
                listed = "; ".join(unread[:3]) + (f" (and {len(unread) - 3} more)" if len(unread) > 3 else "")
                self.flag(
                    "warning",
                    f"`{event}` hook at {where} has no `.catch` chained on its on(...) call, and this scan "
                    f"could not decide whether it can refuse ({listed}), so a refusal could not be ruled out: "
                    "if it can, a throw or a timeout before next() lets the call through; chain .catch(($, e, "
                    "next) => next.called ? next(e) : <its refusal>) on the registration",
                    at,
                )
                return
        if event not in _WARNING_EVENTS:
            return
        # Unchanged since 2e74ebd3 (owner decision 2026-12-07: a handler that cannot refuse stays at its
        # current level): an inline tool.call, tool.check or plugin.register handler that awaits with no
        # catch anywhere is a WARNING.
        start, end = args[-1]
        inline = any(
            (self.t[k].kind == "punct" and self.t[k].value == "=>") or self.is_id(k, "function")
            for k in range(start, end)
        )
        if not inline:
            self.note(f"`{event}` handler at {where} is not an inline function")
            return
        has_catch = chained_catch or any(self.is_id(k, "catch") for k in range(start, end))
        awaits = any(
            (self.is_id(k, "await") and not self.after_member_dot(k))
            or (self.is_id(k, "then") and self.after_member_dot(k) and self.is_p(k + 1, "("))
            for k in range(start, end)
        )
        if awaits and not has_catch:
            self.flag(
                # WARNING, not MAJOR: held-out sweep of 7418 accepted catalogue modules found the shape in
                # 1556 of them (21%, 2416 hooks), so MAJOR would fail one accepted mod in five; owner decides.
                "warning",
                f"`{event}` hook at {where} awaits work with no catch (no try/catch, no .catch): "
                "a throw or rejection fails open and the gated call goes through; "
                "wrap the body in try/catch and return a deny decision on error",
                at,
            )

    def check_unknown_event(
        self, line: int, args: list[tuple[int, int]], chained_catch: bool, anchor: int | None = None
    ) -> None:
        """A hook whose event name is not a string literal (a variable, a template with a substitution).
        The scan cannot tell whether it gates, so it was silent apart from an INFO note. When its handler
        can refuse some native gating event, or could not be read, and no .catch is chained, it is a
        WARNING: never MAJOR (the event may not gate), never silent (TRDD-T9UFNXS8)."""
        if len(args) < 2 or chained_catch or _ANY_EVENT_SPEC is None:
            return
        refusal, unread = self.handler_refusal(line, "<non-literal event>", args[-1], _ANY_EVENT_SPEC)
        if refusal is not None:
            why = f"its handler can refuse (it returns {refusal})"
        elif unread:
            listed = "; ".join(unread[:3]) + (f" (and {len(unread) - 3} more)" if len(unread) > 3 else "")
            why = f"this scan could not decide whether its handler can refuse ({listed})"
        else:
            return
        self.flag(
            "warning",
            f"hook at {self.loc(line)} names its event with a value that is not a string literal, so this "
            f"scan cannot tell whether it gates; {why}, and no `.catch` is chained on its on(...) call, so a "
            "refusal could not be ruled out: if the event gates, a throw or a timeout before next() lets the "
            "call through; name the event with a string literal, or chain .catch(($, e, next) => next.called "
            "? next(e) : <its refusal>)",
            line if anchor is None else anchor,
        )

    # -- refusal shapes (TRDD-T9UFNXS8) ---------------------------------
    def body_scanner(self) -> _BodyScanner:
        if self._body is None:
            self._body = _BodyScanner(self.t, self.match, self.ts)
        return self._body

    def top_functions(self) -> dict[str, tuple[str | None, int, int] | None]:
        """Top-level `function NAME` and `const NAME = <function literal>` bindings of this file."""
        if self._top is None:
            self._top = self.body_scanner().named_functions()
        return self._top

    def handler_refusal(
        self, line: int, event: str, rng: tuple[int, int], spec: RefusalSpec
    ) -> tuple[str | None, list[str]]:
        """(the refusal the hook handler in rng returns, shown as `{ deny } at line N`, or None; why any part
        of the handler was not read). The handler is a function literal, a function declared at the top of
        this file (the barmkin and mod-hub shape of the census), or a function a relative import of this file
        brings in, read in its own file (TRDD-T9UFNXS8). What is not read is noted as could not decide and
        returned, never MAJOR."""
        found = self.handler_targets(rng)
        undecided: list[str] = []
        for scan, fn in found.targets:
            refusal = scan.refusal_in(fn[1], fn[2], spec, frozenset(), undecided)
            if refusal is not None:
                return refusal, []
        where = self.loc(line)
        if not found.targets:
            for reason in found.reasons:
                self.note(f"`{event}` handler at {where}: {reason}: could not decide whether it refuses")
        else:
            for reason in found.reasons + undecided:
                self.note(f"`{event}` handler at {where}: {reason}")
        return None, found.reasons + undecided

    def handler_targets(self, rng: tuple[int, int]) -> _Found:
        """The function(s) the hook handler in rng is: a function literal, a name (resolve_name), or a
        member of a namespace import (`guards.deny`)."""
        start, end = rng
        try:
            hook = self.body_scanner().function_literal(start, end)
        except _Undecided:
            hook = None
        if hook is not None and hook[2] <= end:
            return _Found([(self, hook)], [])
        if end - start == 1 and self.is_id(start):
            local = self.local_function(start)
            return local if local is not None else self.resolve_name(self.t[start].value)
        if end - start == 3 and self.is_id(start) and self.is_p(start + 1, ".") and self.is_id(start + 2):
            member = self.namespace_member(start)
            if member is not None:
                return member
        return _Found([], ["it is not a function literal or a name"])

    def local_function(self, j: int) -> _Found | None:
        """The handler named at j when a block that encloses the hook binds that name: `const NAME = <function
        literal>` or `function NAME(...) {...}`, the nearest one before j. One local const used to leave
        a refusing hook unresolved, an unproven WARNING instead of a MAJOR (TRDD-T9UFNXS8). A let or var
        may be reassigned and a non-function value is not read: a reason, so a WARNING. None when no
        enclosing block binds the name (resolve_name then reads the top of the file)."""
        name = self.t[j].value
        scanner = self.body_scanner()
        enclosing: set[int] = set()
        o = scanner.enclosing_opener(j)
        while o is not None:
            enclosing.add(o)
            o = scanner.enclosing_opener(o)
        for d in range(j - 1, -1, -1):
            if self.t[d].kind != "ident" or self.t[d].value != name or self.t[d].depth == 0:
                continue
            if self.after_member_dot(d) or scanner.enclosing_opener(d) not in enclosing:
                continue
            line = self.t[d].line
            try:
                if self.is_id(d - 1, "function"):
                    fn = scanner.top_function(d)
                    return (
                        _Found([(self, fn)], [])
                        if fn is not None
                        else _Found([], [f"`{name}` (line {line}) could not be read"])
                    )
                if self.is_id(d - 1, "const"):
                    eq = scanner.p.skip_type(d + 2, "eq", None) if self.ts and self.is_p(d + 1, ":") else d + 1
                    if not self.is_p(eq, "="):
                        continue
                    fn = scanner.function_literal(eq + 1, scanner.p.scan_decl_end(eq + 1))
                    if fn is not None:
                        return _Found([(self, fn)], [])
                    return _Found([], [f"`{name}` (line {line}) is a local constant that is not a function literal"])
                if self.is_id(d - 1, "let") or self.is_id(d - 1, "var"):
                    return _Found([], [f"`{name}` (line {line}) is a local let or var, which this scan does not trace"])
            except _Undecided:
                return _Found([], [f"`{name}` (line {line}) could not be read"])
        return None

    def refusal_in(
        self,
        lo: int,
        hi: int,
        spec: RefusalSpec,
        seen: frozenset[str],
        undecided: list[str],
        expr: bool | None = None,
    ) -> str | None:
        """The first refusal the function body [lo, hi) returns: an object literal in return position
        (see returned), or the same inside a function of this plugin whose call the body returns (a
        top-level function of this file, or one a relative import brings in: TRDD-T9UFNXS8), or held in a
        name the body returns (returned_name). expr: read [lo, hi) as one expression (an initializer),
        not as a function body. Nested function bodies are not what the hook returns (the census found
        `.catch(() => ({ deny }))` on inner promises of hooks that never refuse), so a refusal one of them
        returns is never a refusal of the hook, except when the hook returns the call that runs the callback
        (`return p.then(() => ({ deny }))`, flows_to_return): then it is a refusal (MAJOR with no .catch,
        round 4). A callback whose value the hook does not return stays silent (nested_refusals_only.js)."""
        expr_body = self.is_p(lo - 1, "=>") if expr is None else expr
        nested = self.nested_bodies(lo, hi)
        k = lo
        while k < hi:
            if k in nested:
                k = nested[k] + 1
                continue
            tk = self.t[k]
            found: str | None = None
            if tk.kind == "punct" and tk.value == "{" and self.returned(k, lo, expr_body):
                found = self.refusal_object(k, spec, undecided)
            elif (
                tk.kind == "ident"
                and tk.value not in _NOT_FOLLOWED_CALLS
                and self.is_p(k + 1, "(")
                and not self.after_member_dot(k)
                and self.returned(k, lo, expr_body)
            ):
                found = self.returned_call(tk, spec, seen, undecided)
                close = self.match.get(k + 1)
                if (
                    found is not None
                    and close is not None
                    and (self.is_p(close + 1, ".") or self.is_p(close + 1, "?."))
                    and self.is_id(close + 2)
                ):
                    # E8 on a call result (round 4): the refusal was already a refusal here; the message
                    # now names the method it goes through, so an author can find it.
                    found = f"{found} (through `.{self.t[close + 2].value}(...)` on the result of `{tk.value}(...)`)"
            elif tk.kind == "ident" and self.is_p(k + 1, "(") and self.after_member_dot(k):
                found = self.returned_method(k, lo, expr_body, spec, seen, undecided)
            elif (
                tk.kind == "ident"
                and tk.value not in _NOT_TRACED_NAMES
                and not self.after_member_dot(k)
                and not any(self.is_p(k + 1, p) for p in ("(", ".", "?.", "[", "?", "=>", "="))
                and self.returned(k, lo, expr_body)
            ):
                found = self.returned_name(k, lo, spec, seen, undecided)
            if found is not None:
                return found
            k += 1
        # E4 (TRDD-T9UFNXS8): a refusal returned by a callback whose value the body returns
        # (`return p.then(() => ({ deny }))`) was silent. Round 4 (main-agent default under the owner
        # security-first rule, re-askable): it is a refusal (MAJOR with no .catch), because the hook hands
        # back what the callback returns. A callback that reaches the result only as a property of an object
        # literal (`return run({ cb: () => ({ deny }) })`) keeps the reason it had in round 3 (WARNING: a
        # refusal could not be ruled out). A refusal object merely built in a nested function the body does
        # not return stays out (the census fixture nested_refusals_only.js: hooks that never refuse).
        for nlo, nhi in self.nested_functions(lo, hi):
            how = self.flows_to_return(nlo - 1, lo, expr_body)
            if how is None:
                continue
            inner = self.refusal_in(nlo, nhi, spec, seen, [])
            if inner is None:
                continue
            where = self.loc(self.t[nlo].line)
            if how == "direct":
                return f"{inner} (returned by a callback at {where} that the hook returns through)"
            undecided.append(
                f"a callback at {where} returns {inner} as a property of an object literal the hook passes on "
                "or returns, and this scan does not follow whether that callback's value is returned"
            )
            break
        return None

    def flows_to_return(self, a: int, lo: int, expr_body: bool) -> str | None:
        """How the nested function whose body opens at a (its `{`, or the `=>` of an expression body) reaches
        what the body [lo, ...) returns: "direct" when it is an argument of a call, or sits in a grouping,
        that the body returns (`return p.then(() => ...)`); "object" when it gets there only as a property
        or method of an object literal (`return run({ cb: () => ... })`, `=> ({ m() {...} })`); None when
        it does not get there. The climb stops at a statement block (`if (...) {`, `try {`, `else {`, ...):
        a return inside a block returns from the hook too (TRDD-T9UFNXS8). Round 4 made a "direct" refusal
        a MAJOR; an "object" one stays the WARNING it was before round 4 (the call may never run the
        property, and the V3 refusal-shapes control `({ handlers: { m() { return { deny } } } })` never
        refuses), so no finding of round 3 is lowered."""
        scanner = self.body_scanner()
        top: int | None = None
        through_object = False
        o = scanner.enclosing_opener(a)
        while o is not None and o >= lo:
            if self.is_p(o, "{"):
                if self.is_p(o - 1, ")") or any(self.is_id(o - 1, w) for w in ("try", "else", "finally", "do")):
                    break
                through_object = True
            top = o
            o = scanner.enclosing_opener(o)
        if top is None or not self.is_p(top, "("):
            return None
        start = top
        j = top - 1
        if not self.grouping_paren(top):
            while j >= lo:
                tk = self.t[j]
                if tk.kind == "ident":
                    start = j
                    if self.after_member_dot(j):
                        j -= 2
                        continue
                    break
                if tk.kind == "punct" and tk.value in (")", "]"):
                    opener = self.opener_of(j)
                    if opener is None:
                        break
                    start = opener
                    j = opener - 1
                    continue
                break
        if not self.returned(start, lo, expr_body):
            return None
        return "object" if through_object else "direct"

    def returned_name(
        self, k: int, lo: int, spec: RefusalSpec, seen: frozenset[str], undecided: list[str]
    ) -> str | None:
        """E3 (TRDD-T9UFNXS8): the body returns the name at k. A refusal held in it was silent. The name's
        binding (a block that encloses k, else the top of this file) is read: its initializer, and for a
        let or var every assignment in the body too, as an expression. A const, let or var that holds a
        refusal on any path is a refusal (MAJOR with no .catch; round 4 raised let and var); a value that
        could not be read or a name this scan cannot find is a reason (WARNING: a refusal could not be
        ruled out). A value that holds no refusal adds nothing. A parameter of the hook is the event, `$`
        or next, never a refusal object it built."""
        tk = self.t[k]
        if tk.value in (self.param_names(lo) or []):
            return None
        where = self.loc(tk.line)
        bound = self.binding_of(k)
        if bound is None:
            imported = self.imports().get(tk.value)
            undecided.append(
                f'it returns `{tk.value}` ({where}), imported from "{imported[0]}", a value this scan does not read'
                if imported is not None
                else f"it returns `{tk.value}` ({where}), which this scan cannot find declared"
            )
            return None
        kw, d, eq = bound
        key = f"{self.path}#var{d}"
        if kw in ("function", "class") or key in seen:
            return None
        values: list[tuple[int, int]] = []
        if eq is not None:
            values.append((eq + 1, self.expr_end(eq + 1)))
        if kw != "const":
            # A let or var is assigned anywhere in the block that declares it. An inner `const|let NAME =`
            # declares a different, block-scoped variable that shadows it, and so does a `var NAME =` inside
            # a nested function; counting those made a hook that never refuses a MAJOR once round 4 raised
            # let and var (`items.forEach(() => { const v = { deny } })`). A `var NAME =` in the same
            # function (even in an inner block) redeclares the same variable, so it is still read.
            blk = self.body_scanner().enclosing_opener(d)
            end = self.match.get(blk, len(self.t)) if blk is not None else len(self.t)
            fn_bodies = self.nested_bodies(d + 1, end)
            for i in range(d + 1, end):
                if not (self.is_id(i, tk.value) and not self.after_member_dot(i) and self.is_p(i + 1, "=")):
                    continue
                if any(self.is_id(i - 1, w) for w in ("const", "let")):
                    continue
                if self.is_id(i - 1, "var") and any(o < i < c for o, c in fn_bodies.items()):
                    continue
                values.append((i + 2, self.expr_end(i + 2)))
        for s, e in values:
            held_undecided: list[str] = []
            held = self.refusal_in(s, e, spec, seen | {key}, held_undecided, expr=True)
            if held is not None:
                # Round 4 (main-agent default under the owner security-first rule, re-askable): a let or var
                # that holds a refusal on any path is a refusal like a const (MAJOR with no .catch); being
                # reassignable does not make the refusal it was seen to hold go away.
                return f"{held} (held in `{tk.value}`, a {kw})"
            undecided.extend(f"it returns `{tk.value}` ({where}): {reason}" for reason in held_undecided)
        return None

    def binding_of(self, j: int) -> tuple[str, int, int | None] | None:
        """(const|let|var|function|class, index of the declared name, index of its `=` or None) of the name
        at j: the nearest declaration before j in a block that encloses j, else a declaration at the top of
        this file (anywhere in it: a top-level const may follow the function that reads it). Destructuring
        is not read (None)."""
        name = self.t[j].value
        scanner = self.body_scanner()
        enclosing: set[int] = set()
        o = scanner.enclosing_opener(j)
        while o is not None:
            enclosing.add(o)
            o = scanner.enclosing_opener(o)

        def declared(d: int) -> tuple[str, int, int | None] | None:
            if self.t[d].kind != "ident" or self.t[d].value != name or self.after_member_dot(d):
                return None
            for kw in ("function", "class"):
                if self.is_id(d - 1, kw):
                    return kw, d, None
            for kw in ("const", "let", "var"):
                if self.is_id(d - 1, kw):
                    eq = scanner.p.skip_type(d + 2, "eq", None) if self.ts and self.is_p(d + 1, ":") else d + 1
                    return kw, d, eq if self.is_p(eq, "=") else None
            return None

        for d in range(j - 1, -1, -1):
            if self.t[d].depth > 0 and scanner.enclosing_opener(d) in enclosing:
                got = declared(d)
                if got is not None:
                    return got
        for d in range(len(self.t)):
            if self.t[d].depth == 0:
                got = declared(d)
                if got is not None:
                    return got
        return None

    def expr_end(self, s: int) -> int:
        """End (exclusive) of the expression that starts at s: a `;` or `,` at its own level, the closer of
        the bracket around it, or a line break that ends the statement (line_ends_statement, for code
        written without semicolons). scan_decl_end reads top-level declarations only: inside a function
        it ran past the closing brace into the next hook (TRDD-T9UFNXS8)."""
        j = s
        while j < len(self.t):
            tk = self.t[j]
            if tk.kind == "punct" and tk.value in (";", ",", ")", "]", "}"):
                return j
            if self.line_ends_statement(j):
                return (self.match.get(j, j) if tk.kind == "punct" and tk.value in ("(", "[", "{") else j) + 1
            j = self.match[j] + 1 if tk.kind == "punct" and tk.value in ("(", "[", "{") and j in self.match else j + 1
        return j

    def nested_functions(self, lo: int, hi: int) -> list[tuple[int, int]]:
        """(body start, body end) of each function directly nested in [lo, hi): block bodies
        (nested_bodies) and arrows with an expression body."""
        out: list[tuple[int, int]] = []
        blocks = self.nested_bodies(lo, hi)
        k = lo
        while k < hi:
            if k in blocks:
                out.append((k + 1, blocks[k]))
                k = blocks[k] + 1
                continue
            if self.is_p(k, "=>") and not self.is_p(k + 1, "{"):
                start = self.opener_of(k - 1) if self.is_p(k - 1, ")") else k - 1
                if start is not None and self.is_id(start - 1, "async"):
                    start -= 1
                try:
                    # An expression body ends at the bracket that encloses the arrow (or at hi).
                    o = self.body_scanner().enclosing_opener(k)
                    stop = min(hi, self.match.get(o, hi)) if o is not None else hi
                    fn = self.body_scanner().function_literal(start, stop) if start is not None else None
                except _Undecided:
                    fn = None
                if fn is not None and fn[1] == k + 1 and fn[2] > k:
                    out.append((fn[1], min(fn[2], hi)))
                    k = fn[2]
                    continue
            k += 1
        return out

    def returned_call(self, tk: Tok, spec: RefusalSpec, seen: frozenset[str], undecided: list[str]) -> str | None:
        """Follow `return f(...)` into f: a top-level function of this file, or one a relative import brings
        in (TRDD-T9UFNXS8). Files are lexed, never run; anything else is could not decide."""
        return self.refusal_from(self.resolve_name(tk.value), tk.value, tk.line, spec, seen, undecided)

    def returned_method(
        self, k: int, lo: int, expr_body: bool, spec: RefusalSpec, seen: frozenset[str], undecided: list[str]
    ) -> str | None:
        """`return a.b.c(...)`, the call name at k. Followed when `a` is a namespace import of this file and
        `c` one of its exports. Otherwise, when `a` is an import or a top-level binding of this file, the
        method is plugin code this scan does not read, and the reason is kept so the hook is a WARNING: a
        refusal moved into a method of an imported object was silent (TRDD-T9UFNXS8). A call on the hook
        parameters or on a global is not plugin code and adds nothing."""
        root = k - 2
        while self.is_id(root) and self.after_member_dot(root) and self.is_id(root - 2):
            root -= 2
        # E8 (TRDD-T9UFNXS8): `make().evaluate(e)`, `(await load()).evaluate(e)`: the object is a call
        # result or a grouped expression, which was silent.
        if self.is_id(root) and self.after_member_dot(root) and (self.is_p(root - 2, ")") or self.is_p(root - 2, "]")):
            root -= 2
        if self.is_p(root, ")") or self.is_p(root, "]"):
            return self.method_of_result(k, root, lo, expr_body, undecided)
        if not self.is_id(root) or self.after_member_dot(root) or not self.returned(root, lo, expr_body):
            return None
        head = self.t[root].value
        label = "".join(t.value for t in self.t[root : k + 1])
        line = self.t[k].line
        if root == k - 2:
            member = self.namespace_member(root)
            if member is not None:
                return self.refusal_from(member, label, line, spec, seen, undecided)
        if head in self.imports() or head in self.top_functions():
            undecided.append(
                f"it returns `{label}(...)` ({self.loc(line)}): a method of `{head}`, which this scan does not read"
            )
            return None
        bound = self.binding_of(root)
        if bound is not None and bound[0] in ("const", "let", "var") and head not in (self.param_names(lo) or []):
            # A method called on a local value (`const p = audit(e); return p.then(...)`): what the value
            # holds is read as returned_name reads it. Round 4 (main-agent default under the owner
            # security-first rule, re-askable): a refusal positively found in the value is a refusal (MAJOR
            # with no .catch), since a method like then() hands it on; a value that could not be read is
            # a reason (WARNING: a refusal could not be ruled out).
            held_undecided: list[str] = []
            held = self.returned_name(root, lo, spec, seen, held_undecided)
            if held is not None:
                return f"{held} (through `.{self.t[k].value}(...)` on `{head}`)"
            if held_undecided:
                undecided.append(
                    f"it returns `{label}(...)` ({self.loc(line)}): a method called on `{head}`, a value this scan does not read"
                )
        return None

    def method_of_result(self, k: int, close: int, lo: int, expr_body: bool, undecided: list[str]) -> str | None:
        """E8: `return <call or grouped expression>.name(...)`, the method name at k, the object ending at
        close. The method of a value the scan does not hold is not read: a reason (WARNING with no .catch),
        except when the chain starts from next() (the host's own result), a parameter of the hook or a JS
        global, which hold nothing the plugin built."""
        j = close
        calls: list[str] = []
        while True:
            tk = self.t[j]
            if tk.kind == "punct" and tk.value in (")", "]"):
                o = self.opener_of(j)
                if o is None:
                    return None
                grouped = (tk.value == ")" and self.grouping_paren(o)) or (
                    tk.value == "]" and not (self.is_id(o - 1) or self.is_p(o - 1, ")") or self.is_p(o - 1, "]"))
                )
                if grouped:
                    if any(self.is_id(i, "next") and self.is_p(i + 1, "(") for i in range(o, j)):
                        return None
                    start = o
                    break
                j = o - 1
                continue
            if tk.kind == "ident":
                if self.is_p(j + 1, "("):
                    calls.append(tk.value)
                if self.after_member_dot(j):
                    j -= 2
                    continue
                start = j
                if tk.value in (self.param_names(lo) or []) or tk.value in _NOT_FOLLOWED_CALLS:
                    return None
                break
            return None
        if "next" in calls or not self.returned(start, lo, expr_body):
            return None
        undecided.append(
            f"it returns `...{self.t[k].value}(...)` ({self.loc(self.t[k].line)}), a method called on the "
            "result of an expression this scan does not read"
        )
        return None

    def refusal_from(
        self, found: _Found, label: str, line: int, spec: RefusalSpec, seen: frozenset[str], undecided: list[str]
    ) -> str | None:
        where = f"it returns `{label}(...)` ({self.loc(line)})"
        if found.reasons:
            undecided.append(f"{where}: {'; '.join(found.reasons)}")
        for scan, fn in found.targets:
            # Keyed by file and body: the same name in two files is two functions (TRDD-T9UFNXS8).
            key = f"{scan.path}#{fn[1]}"
            if key in seen:
                continue  # a call cycle: this route adds no code
            if len(seen) >= _MAX_FOLLOWED_CALLS:
                # Was a silent stop before TRDD-T9UFNXS8: a refusal past the limit is unproven, not absent.
                undecided.append(
                    f"{where}: stopped after following {_MAX_FOLLOWED_CALLS} returned calls, the limit of this scan"
                )
                return None
            got = scan.refusal_in(fn[1], fn[2], spec, seen | {key}, undecided)
            if got is not None:
                return got
        return None

    # -- the plugin files a hook reaches (TRDD-T9UFNXS8, sibling-file evasion) --------
    # A hook author can move the refusing code out of the hooks module: an imported handler, a returned call
    # of an imported function, the registrar `on` handed to a function in another file, re-exports. The gate
    # rule follows each of them into the file of the plugin that holds it, statically (the file is lexed by
    # _Linker, never loaded or run) and inside the plugin root; what it cannot read is reported.

    def registrar_names(self) -> set[str]:
        if self._registrar_names is None:
            self._registrar_names = self.on_names()
        return self._registrar_names

    def imports(self) -> dict[str, tuple[str, str]]:
        """Local name -> (specifier, imported name) of each import declaration at the top of this file:
        "default" for a default import, "*" for a namespace import. Type-only imports bind nothing."""
        if self._imports is not None:
            return self._imports
        out: dict[str, tuple[str, str]] = {}
        for j, tk in enumerate(self.t):
            if tk.depth != 0 or not self.is_id(j, "import") or self.after_member_dot(j):
                continue
            k = j + 1
            if self.is_p(k, "(") or self.is_p(k, "."):
                continue  # import() and import.meta
            if self.ts and self.is_id(k, "type") and not (self.is_id(k + 1, "from") or self.is_p(k + 1, ",")):
                continue
            bound: list[tuple[str, str]] = []
            if self.is_id(k) and not self.is_id(k, "from"):
                bound.append((self.t[k].value, "default"))
                k += 2 if self.is_p(k + 1, ",") else 1
            if self.is_p(k, "*") and self.is_id(k + 1, "as") and self.is_id(k + 2):
                bound.append((self.t[k + 2].value, "*"))
                k += 3
            elif self.is_p(k, "{") and k in self.match:
                for s, e in self.arg_ranges(k) or []:
                    if self.ts and e - s >= 2 and self.is_id(s, "type") and not self.is_id(s + 1, "as"):
                        continue
                    first = self.t[s]
                    if first.kind not in ("ident", "str") or first.value.startswith(_ESCAPED_STRING_MARK):
                        continue
                    if e - s == 1 and first.kind == "ident":
                        bound.append((first.value, first.value))
                    elif e - s == 3 and self.is_id(s + 1, "as") and self.is_id(s + 2):
                        bound.append((self.t[s + 2].value, first.value))
                k = self.match[k] + 1
            spec = self.t[k + 1] if self.is_id(k, "from") and k + 1 < len(self.t) else None
            if spec is None or spec.kind != "str" or spec.value.startswith(_ESCAPED_STRING_MARK):
                continue
            for local, imported in bound:
                out[local] = (spec.value, imported)
        self._imports = out
        return out

    def exports(self) -> tuple[dict[str, tuple[str | None, str]], list[str]]:
        """The export lists of this file, exported name -> (specifier or None for a local binding, name
        there), and the specifiers of `export * from`. `export default` is default_export."""
        if self._exports is not None:
            return self._exports
        listed: dict[str, tuple[str | None, str]] = {}
        stars: list[str] = []
        for j, tk in enumerate(self.t):
            if tk.depth != 0 or not self.is_id(j, "export") or self.after_member_dot(j):
                continue
            k = j + 1
            if self.ts and self.is_id(k, "type"):
                continue  # erased by the TypeScript compile
            if self.is_p(k, "*"):
                m, alias = k + 1, None
                if self.is_id(m, "as") and m + 1 < len(self.t) and self.t[m + 1].kind in ("ident", "str"):
                    alias, m = self.t[m + 1].value, m + 2
                spec = self.t[m + 1] if self.is_id(m, "from") and m + 1 < len(self.t) else None
                if spec is None or spec.kind != "str" or spec.value.startswith(_ESCAPED_STRING_MARK):
                    continue
                if alias is None:
                    stars.append(spec.value)
                else:
                    listed[alias] = (spec.value, "*")
            elif self.is_p(k, "{") and k in self.match:
                close = self.match[k]
                source: str | None = None
                if self.is_id(close + 1, "from"):
                    spec = self.t[close + 2] if close + 2 < len(self.t) else None
                    if spec is None or spec.kind != "str" or spec.value.startswith(_ESCAPED_STRING_MARK):
                        continue
                    source = spec.value
                for s, e in self.arg_ranges(k) or []:
                    if self.ts and e - s >= 2 and self.is_id(s, "type") and not self.is_id(s + 1, "as"):
                        continue
                    first = self.t[s]
                    if first.kind not in ("ident", "str") or first.value.startswith(_ESCAPED_STRING_MARK):
                        continue
                    if e - s == 1:
                        listed[first.value] = (source, first.value)
                    elif e - s == 3 and self.is_id(s + 1, "as") and self.t[s + 2].kind in ("ident", "str"):
                        listed[self.t[s + 2].value] = (source, first.value)
        self._exports = (listed, stars)
        return self._exports

    def default_export(self) -> _Fn | str | None:
        """What `export default` names: a function literal, the name of a binding (`export default guard`),
        or None when there is none or this scan cannot read it."""
        for j, tk in enumerate(self.t):
            if tk.depth != 0 or not self.is_id(j, "export") or not self.is_id(j + 1, "default"):
                continue
            k = j + 2
            if (
                self.is_id(k)
                and not self.is_id(k, "async")
                and not self.is_id(k, "function")
                and (k + 1 >= len(self.t) or self.t[k + 1].nl or self.is_p(k + 1, ";"))
            ):
                return self.t[k].value
            scanner = self.body_scanner()
            try:
                got = scanner.function_literal(k, scanner.p.scan_decl_end(k))
            except _Undecided:
                return None
            return got
        return None

    def resolve_name(self, name: str, trail: frozenset[tuple[Path, str]] = frozenset()) -> _Found:
        """What a name used in this file refers to: a function declared at the top of this file, or the
        function a relative import of this file brings in, followed through re-exports into the file that
        declares it (TRDD-T9UFNXS8). Never a guess: anything else is a reason."""
        top = self.top_functions()
        if name in top:
            fn = top[name]
            if fn is None:
                return _Found([], [f"`{name}` is a top-level binding this scan cannot read as a function"])
            return _Found([(self, fn)], [])
        imported = self.imports().get(name)
        if imported is None:
            return _Found([], [f"`{name}` is not declared at the top of this file (nested or global)"])
        spec, original = imported
        found = self.follow(spec, original, trail)
        if found.reasons:
            # The first words keep the could-not-decide wording the earlier scan used for any import.
            found.reasons = [
                f'`{name}` is not declared at the top of this file (imported from "{spec}": '
                + "; ".join(found.reasons)
                + ")"
            ]
        return found

    def namespace_member(self, j: int) -> _Found | None:
        """`ns.name` at j where ns is a namespace import of this file: the export name of that file."""
        imported = self.imports().get(self.t[j].value)
        if imported is None or imported[1] != "*" or self.after_member_dot(j):
            return None
        return self.follow(imported[0], self.t[j + 2].value, frozenset())

    def follow(self, spec: str, exported: str, trail: frozenset[tuple[Path, str]], quiet: bool = False) -> _Found:
        """The function the file a relative specifier names exports as `exported`, in every candidate file."""
        if not (spec in (".", "..") or spec.startswith(("./", "../"))):
            return _Found([], [f'"{spec}" is not a file of this plugin'])
        paths, reasons = self.linker.candidates(self.path.parent, spec)
        found = _Found([], list(reasons))
        for path in paths:
            mod = self.linker.module(path, self.hops + 1, self.sink)
            if isinstance(mod, str):
                found.reasons.append(mod)
                continue
            sub = mod.resolve_export(exported, trail, quiet)
            found.targets += sub.targets
            found.reasons += sub.reasons
        return found

    def resolve_export(self, exported: str, trail: frozenset[tuple[Path, str]], quiet: bool = False) -> _Found:
        """The function this file exports as `exported`: an export list entry (a local binding or one
        re-exported from another file), the default export, a top-level declaration, or a name of an
        `export * from` file. An `export *` source without the name adds nothing (quiet)."""
        key = (self.path, exported)
        if key in trail:
            return _Found([], [])  # a re-export cycle: this route adds nothing
        if len(trail) >= _MAX_EXPORT_CHAIN:
            return _Found([], [f"a re-export chain is longer than {_MAX_EXPORT_CHAIN} names, the limit of this scan"])
        self.linker.steps += 1
        if self.linker.steps > _MAX_LINK_STEPS:
            return _Found([], [f"the export lookups passed the limit of {_MAX_LINK_STEPS} for one hooks module"])
        trail = trail | {key}
        listed, stars = self.exports()
        if exported in listed:
            source, name = listed[exported]
            return self.resolve_name(name, trail) if source is None else self.follow(source, name, trail)
        if exported == "default":
            got = self.default_export()
            if isinstance(got, str):
                return self.resolve_name(got, trail)
            if got is not None:
                return _Found([(self, got)], [])
            return _Found([], [f"{self.shown} has no default export this scan can read as a function"])
        if exported in self.top_functions():
            return self.resolve_name(exported, trail)
        found = _Found([], [])
        for source in stars:
            sub = self.follow(source, exported, trail, quiet=True)
            found.targets += sub.targets
            found.reasons += sub.reasons
        if not found.targets and not found.reasons and not quiet:
            found.reasons.append(f"{self.shown} does not export `{exported}` in a form this scan reads")
        return found

    def opener_of(self, close: int) -> int | None:
        if self._opener is None:
            self._opener = {c: o for o, c in self.match.items()}
        return self._opener.get(close)

    def param_names(self, lo: int) -> list[str | None] | None:
        """Parameter names of the function whose body starts at token lo (None for a destructured or rest
        parameter), or None when its parameter list cannot be found."""
        k = lo - 2 if self.is_p(lo - 1, "{") else lo - 1
        if self.is_p(k, "=>"):
            if self.is_id(k - 1) and not self.is_p(k - 2, ":"):
                return [self.t[k - 1].value]  # `on => ...`
            k -= 1
        d = self.t[lo - 1].depth if lo > 0 else 0
        # Back to the `)` that closes the parameter list (past a TypeScript return type).
        while k >= 0 and not (self.is_p(k, ")") and self.t[k].depth == d + 1):
            if self.t[k].depth < d:
                return None
            k -= 1
        o = self.opener_of(k) if k >= 0 else None
        if o is None:
            return None
        names: list[str | None] = []
        for s, e in self.arg_ranges(o) or []:
            plain = self.is_id(s) and (e - s == 1 or any(self.is_p(s + 1, v) for v in (":", "=", "?")))
            names.append(self.t[s].value if plain else None)
        return names

    def is_param_list(self, o: int) -> bool:
        """True when the `(` at o opens a parameter list, not a call or a grouping."""
        close = self.match.get(o)
        if close is None:
            return False
        if self.is_id(o - 1, "function") or self.is_id(o - 1, "catch"):
            return True
        if self.is_id(o - 1) and self.is_id(o - 2, "function"):
            return True
        if self.is_p(close + 1, "=>"):
            return True
        named = self.is_id(o - 1) and not self.is_id(o - 1, "async")
        if self.ts and self.is_p(close + 1, ":") and not named:
            # `(on: On): void => ...`; a call before `:` (a ternary branch) has a name before its `(`.
            d = self.t[o].depth
            for m in range(close + 2, min(close + 40, len(self.t))):
                tk = self.t[m]
                if tk.depth < d or (tk.depth == d and tk.kind == "punct" and tk.value in (",", ";", ")", "]", "}")):
                    return False
                if tk.depth == d and tk.kind == "punct" and tk.value == "=>":
                    return True
            return False
        # A method `wire(on) { ... }` on one line; never `if (x) {`, a member call, or a call before a block.
        return (
            named
            and self.t[o - 1].value not in _CALL_WORDS_NOT_CALLEES
            and not self.after_member_dot(o - 1)
            and self.is_p(close + 1, "{")
            and not self.t[close + 1].nl
        )

    def declares(self, j: int) -> bool:
        """True when the name at j is declared there (a parameter, a variable, an object key, a type use)
        rather than used as the registrar."""
        if self.is_p(j + 1, "=>") or any(self.is_id(j - 1, kw) for kw in ("const", "let", "var", "typeof")):
            return True
        o = self.body_scanner().enclosing_opener(j)
        if o is None:
            return False
        if self.is_p(o, "("):
            if not self.is_param_list(o):
                return False
            # Only the name of a parameter declares it: in a default value (`(r = on) => r(...)`) the registrar
            # is used, and must reach the not-followed WARNING instead of passing as a declaration.
            return any(s == j or (s + 1 == j and self.is_p(s, "...")) for s, _e in self.arg_ranges(o) or [])
        return self.is_p(o, "{") and self.is_p(j + 1, ":") and (self.is_p(j - 1, "{") or self.is_p(j - 1, ","))

    def forward_of(self, j: int) -> tuple[int, int] | None:
        """(index of the call `(`, argument position) when the token at j is one whole argument of a call."""
        o = self.body_scanner().enclosing_opener(j)
        if o is None or not self.is_p(o, "("):
            return None
        for n, (s, e) in enumerate(self.arg_ranges(o) or []):
            if s == j and e == j + 1:
                return o, n
        return None

    def callee_of(self, o: int) -> tuple[str, _Found] | None:
        """The named function a call `(` at o calls (its name and what it resolves to), or None when the
        callee is not a name this scan can follow (a member of an object, a call result, a keyword)."""
        k = o - 1
        if not self.is_id(k) or self.t[k].value in _CALL_WORDS_NOT_CALLEES:
            return None
        if not self.after_member_dot(k):
            return self.t[k].value, self.resolve_name(self.t[k].value)
        if self.is_p(k - 1, ".") and self.is_id(k - 2):
            member = self.namespace_member(k - 2)
            if member is not None:
                return f"{self.t[k - 2].value}.{self.t[k].value}", member
        return None

    def follow_entry_registrar(self) -> None:
        """Follow the registrar `on` from the body of register (the one native reads), in the hooks module."""
        reg, declared_at = self.register_function()
        if reg is None:
            if declared_at is not None:
                # Never silent (TRDD-T9UFNXS8): with register unread, no forward of the registrar is followed.
                self.flag(
                    "warning",
                    f"`register` at line {declared_at} could not be read as a function with a named first "
                    "parameter, so the hook registrar is not followed into the functions it is handed to and "
                    "the hooks registered there are not checked",
                    declared_at,
                )
            return
        on_name, lo, hi = reg
        self.linker.followed.add((self.path, lo))
        try:
            self.follow_registrar(frozenset({on_name}), lo, hi, None, 0)
        except RecursionError:
            self.flag(
                "warning",
                "the hook registrar is handed through functions nested too deep for this scan, so some hooks "
                "registered through it are not checked",
                self.t[lo].line if lo < len(self.t) else 1,
            )

    def register_function(self) -> tuple[tuple[str, int, int] | None, int | None]:
        """(register as (first parameter, body start, body end), or None; the line register is declared at,
        or None). find_register reads one declaration with a block body; this also reads an
        expression-bodied arrow (`export const register: Register = on => wire(on)`, agent-firewall 0.5.1),
        TypeScript overloads (one declaration has the body) and the CommonJS assignment
        `exports.register = <function>` / `module.exports.register = <function>` (a .cjs hooks module),
        whose forwards were silently not followed before (TRDD-T9UFNXS8). A `register` key of an object in a
        file that uses `exports` (`module.exports = { register(on) {...} }`) is declared but not read, so
        the caller reports it."""
        scanner = self.body_scanner()
        try:
            reg = scanner.find_register()
        except _Undecided:
            reg = None
        if reg is not None:
            return reg, None
        uses_exports = any(t.kind == "ident" and t.value == "exports" for t in self.t)
        readable: dict[tuple[int, int], str] = {}
        declared_at: int | None = None
        for j, tk in enumerate(self.t):
            if tk.kind != "ident" or tk.value != "register":
                continue
            member = self.after_member_dot(j)
            commonjs_assignment = tk.depth == 0 and member and self.is_id(j - 2, "exports") and self.is_p(j + 1, "=")
            commonjs_key = (
                uses_exports
                and tk.depth > 0
                and not member
                and (self.is_p(j - 1, "{") or self.is_p(j - 1, ","))
                and any(self.is_p(j + 1, p) for p in (":", "(", ",", "}"))
            )
            got: _Fn | None = None
            try:
                if commonjs_assignment:
                    got = scanner.function_literal(j + 2, scanner.p.scan_decl_end(j + 2))
                elif commonjs_key:
                    got = None  # declared, not read
                elif tk.depth != 0 or member:
                    continue
                elif self.is_id(j - 1, "function"):
                    got = scanner.top_function(j)
                elif any(self.is_id(j - 1, kw) for kw in ("const", "let", "var")):
                    eq = scanner.p.skip_type(j + 2, "eq", None) if self.ts and self.is_p(j + 1, ":") else j + 1
                    if self.is_p(eq, "="):
                        got = scanner.function_literal(eq + 1, scanner.p.scan_decl_end(eq + 1))
                else:
                    continue
            except _Undecided:
                got = None
            if declared_at is None:
                declared_at = tk.line
            if got is not None and got[0] is not None:
                readable[(got[1], got[2])] = got[0]
        if len(readable) == 1:
            (lo, hi), name = next(iter(readable.items()))
            return (name, lo, hi), declared_at
        return None, declared_at

    def follow_registrar(self, names: frozenset[str], lo: int, hi: int, anchor: int | None, depth: int) -> None:
        """Every use of the registrar (a name in names) in [lo, hi), the body of register or of a function
        it was handed to: grade each hook it registers here, follow it into each function it is passed to,
        and report any other use, since the hooks registered through that use are not checked."""
        graded = self.sink.registrar_names()  # the names scan_hooks already grades in the hooks module
        for j in range(lo, hi):
            tk = self.t[j]
            if tk.kind != "ident" or tk.value not in names or self.after_member_dot(j) or self.is_id(j - 1, "function"):
                continue
            if self.is_p(j + 1, "("):
                if self is not self.sink or tk.value not in graded:
                    self.register_call(j, anchor)
                continue
            if self.declares(j):
                continue
            at = tk.line if anchor is None else anchor
            forward = self.forward_of(j)
            if forward is None:
                self.flag(
                    "warning",
                    f"the hook registrar `{tk.value}` is used at {self.loc(tk.line)} in a form this scan does not "
                    "follow, so the hooks registered through it are not checked: call it directly, or pass it "
                    "whole to a function of this plugin",
                    at,
                )
                continue
            self.follow_forward(j, forward[0], forward[1], anchor, depth)

    def follow_forward(self, j: int, o: int, n: int, anchor: int | None, depth: int) -> None:
        """The registrar at j passed as argument n of the call at o: follow it into the parameter of each
        function the callee resolves to; report what cannot be followed."""
        name, line = self.t[j].value, self.t[j].line
        at = line if anchor is None else anchor
        callee = self.callee_of(o)
        if callee is None:
            self.flag(
                "warning",
                f"the hook registrar `{name}` is passed at {self.loc(line)} to a call this scan cannot follow "
                "(not a function named in this plugin), so the hooks registered there are not checked",
                at,
            )
            return
        label, found = callee
        reasons = list(found.reasons)
        if depth >= _MAX_FORWARD_DEPTH:
            reasons.append(f"it was handed through {_MAX_FORWARD_DEPTH} functions, the limit of this scan")
            found = _Found([], reasons)
        for scan, fn in found.targets:
            params = scan.param_names(fn[1])
            param = params[n] if params is not None and n < len(params) else None
            if param is None:
                reasons.append(f"`{label}` takes it in a parameter this scan cannot read")
                continue
            key = (scan.path, fn[1])
            if key in self.linker.followed:
                continue  # a forward cycle, or a function already followed
            self.linker.followed.add(key)
            # A hook in another file is reported on the hooks-module line where the registrar left it.
            next_anchor = None if scan is self.sink else (line if self is self.sink else anchor)
            scan.follow_registrar(frozenset({param}), fn[1], fn[2], next_anchor, depth + 1)
        if reasons:
            listed = "; ".join(reasons[:3]) + (f" (and {len(reasons) - 3} more)" if len(reasons) > 3 else "")
            self.flag(
                "warning",
                f"the hook registrar `{name}` is passed to `{label}(...)` at {self.loc(line)}, which this scan "
                f"could not read to the end ({listed}), so the hooks registered there are not checked",
                at,
            )

    def register_call(self, j: int, anchor: int | None) -> None:
        """One registrar call in a function the registrar was handed to, graded as scan_hooks grades one."""
        tk = self.t[j]
        args = self.arg_ranges(j + 1)
        if args is None:
            self.note(f"`{tk.value}(` call at {self.loc(tk.line)} has unmatched brackets")
            return
        if not args:
            return
        event = self.literal(args[0])
        if event is None:
            self.note(f"hook event at {self.loc(tk.line)} is not a plain string literal")
            close = self.match[j + 1]
            self.check_unknown_event(
                tk.line, args, self.is_p(close + 1, ".") and self.is_id(close + 2, "catch"), anchor
            )
            return
        if gating_events(event):
            close = self.match[j + 1]
            chained_catch = self.is_p(close + 1, ".") and self.is_id(close + 2, "catch")
            self.check_gate(tk.line, event, args, chained_catch, anchor)

    def returned(self, j0: int, lo: int, expr_body: bool) -> bool:
        """True when the expression at token j0 is what the function with body [lo, ...) returns: right
        after `return`, as the expression body of its own arrow, or a branch of ?:, ||, ?? or && there,
        through grouping parentheses and await."""
        d = self.t[j0].depth
        j = j0 - 1
        while j >= lo:
            tk = self.t[j]
            if tk.depth < d:
                # Leaving the bracket around j0: only a grouping parenthesis passes; an argument list,
                # an array or an object property value is not a returned value.
                if not (tk.kind == "punct" and tk.value == "(" and self.grouping_paren(j)):
                    return False
                d = tk.depth
            elif tk.depth == d:
                # Mods are often written without semicolons: a line break that ends the statement
                # (automatic semicolon insertion) stops the walk, or `if (x) return y` on one line
                # would make a call statement on the next line look returned (assumption-tracker
                # 0.1.4 register.ts:89-90, found in the census re-measure).
                if self.line_ends_statement(j):
                    return False
                if tk.kind == "ident" and not self.after_member_dot(j):
                    if tk.value == "return":
                        return True
                    if tk.value in _STATEMENT_WORDS:
                        return False
                elif tk.kind == "punct" and tk.value in _EXPRESSION_STOPS:
                    return False
            j -= 1
        return expr_body

    def line_ends_statement(self, j: int) -> bool:
        """True when a line break right after the token at j (after its bracket group when it opens one)
        ends the statement: the next line does not start, and this line does not end, with a token that
        continues an expression. A line break right after `return` always ends it (JavaScript inserts a
        semicolon there)."""
        tk = self.t[j]
        last = self.match.get(j, j) if tk.kind == "punct" and tk.value in ("(", "[", "{") else j
        nxt = last + 1
        if nxt >= len(self.t) or not self.t[nxt].nl:
            return False
        head, tail = self.t[nxt], self.t[last]
        if head.kind == "punct" and head.value in _LINE_CONTINUES_HEAD:
            return False
        if head.kind == "ident" and head.value in ("in", "instanceof", "as", "satisfies"):
            return False
        if tail.kind == "punct" and tail.value in _LINE_CONTINUES_TAIL:
            return False
        return tail.kind != "ident" or tail.value not in _LINE_CONTINUES_WORDS or self.after_member_dot(last)

    def grouping_paren(self, j: int) -> bool:
        """True when the `(` at j groups an expression rather than opening a call or a statement head."""
        if j == 0:
            return True
        prev = self.t[j - 1]
        if prev.kind == "ident":
            return prev.value in _GROUPING_WORDS and not self.after_member_dot(j - 1)
        if prev.kind == "punct":
            return prev.value not in (")", "]", "?.")
        return False

    def nested_bodies(self, lo: int, hi: int) -> dict[int, int]:
        """Opening to closing brace index of every function body nested in [lo, hi): `=> {`,
        `function (...) {` and an object method `name(...) {`."""
        out: dict[int, int] = {}
        for k in range(lo, hi):
            tk = self.t[k]
            brace: int | None = None
            if tk.kind == "punct" and tk.value == "=>":
                brace = k + 1
            elif tk.kind == "ident" and tk.value == "function" and not self.after_member_dot(k):
                try:
                    got = self.body_scanner().function_literal(k, None)
                except _Undecided:
                    got = None
                brace = None if got is None else got[1] - 1
            elif (
                tk.kind == "ident"
                and tk.value not in _STATEMENT_WORDS
                and self.is_p(k + 1, "(")
                and (self.is_p(k - 1, "{") or self.is_p(k - 1, ",") or self.is_id(k - 1, "async"))
            ):
                close = self.match.get(k + 1)
                brace = None if close is None else close + 1
            end = self.match.get(brace) if brace is not None and self.is_p(brace, "{") else None
            if brace is not None and end is not None:
                out[brace] = end
        return out

    def refusal_object(self, brace: int, spec: RefusalSpec, undecided: list[str]) -> str | None:
        """`{ key } at line N` when the object literal at brace holds a refusal field of the event with a
        value that refuses; a field that needs a plain literal (decision, isDelivered, isOffered) but holds
        something else is noted as could not decide."""
        props = self.arg_ranges(brace)
        if props is None:
            return None
        for start, end in props:
            key = self.t[start]
            if key.kind not in ("ident", "str") or key.value.startswith(_ESCAPED_STRING_MARK):
                continue
            if key.value not in spec:
                continue
            if self.is_p(start + 1, ":"):
                value = (start + 2, end)
            elif end - start == 1 and key.kind == "ident":
                value = (start, end)  # shorthand `{ deny }`
            else:
                continue
            if value[1] - value[0] == 1 and self.is_id(value[0], "undefined"):
                continue
            wanted = spec[key.value]
            if wanted is None:
                return f"{{ {key.value} }} at {self.loc(key.line)}"
            # A nested refusal (classic.PermissionRequest `decision: { behavior: "deny" }`) is an object
            # literal holding that refusal; a literal value is matched against the plain alternatives.
            nested = [w for w in wanted if isinstance(w, dict)]
            if nested and self.is_p(value[0], "{") and self.match.get(value[0]) == value[1] - 1:
                for inner in nested:
                    found = self.refusal_object(value[0], inner, undecided)
                    if found is not None:
                        shown, _, where = found.rpartition(" at ")
                        return f"{{ {key.value}: {shown} }} at {where}"
                continue
            got = self.plain_value(value)
            if got is None:
                kind = "a plain literal or an object literal" if nested else "a plain literal"
                undecided.append(f"`{key.value}` at {self.loc(key.line)} is not {kind}")
            elif got in [w for w in wanted if not isinstance(w, dict)]:
                return f"{{ {key.value}: {json.dumps(got)} }} at {self.loc(key.line)}"
        return None

    def plain_value(self, rng: tuple[int, int]) -> str | bool | None:
        """A plain string, true or false, optionally followed by `as const`; None for anything else."""
        start, end = rng
        if end - start == 3 and self.is_id(start + 1, "as") and self.is_id(start + 2, "const"):
            end = start + 1
        if end - start != 1:
            return None
        if self.is_id(start, "true"):
            return True
        if self.is_id(start, "false"):
            return False
        return self.literal((start, end))

    def inventory(self, shown: str) -> Finding:
        calls = ", ".join(sorted(self.calls)) or "none"
        # Hook matchers as native prints them, `ui.render{component=Pane}` (TRDD-S569LCDM); an event also
        # registered with no matcher is listed bare as well.
        labelled = {label.split("{", 1)[0] for label in self.hook_labels}
        shown_hooks = {e for e in self.events if e not in labelled or e in self.plain_events} | self.hook_labels
        hooks = ", ".join(sorted(shown_hooks)) or "none"
        hosts = ", ".join(self.hosts) or "none"
        message = f"mod capabilities of {shown}: calls: {calls}; hooks: {hooks}; hosts: {hosts}"
        # TRDD-S569LCDM (M4): the hooks that rewrite what Claude reads (doc admin, Review what a mod can do),
        # derived from the registered events, so a reviewer sees that power without reading the code.
        rewrites = sorted(h for h in shown_hooks if h.split("{", 1)[0] in _REWRITE_EVENTS or h in _REWRITE_LABELS)
        if rewrites:
            message += "; rewrites what Claude reads: " + ", ".join(rewrites)
        # TRDD-S569LCDM (M4, round 6): the other powers the card lists, named so a reviewer sees them (INFO;
        # the card gives them no grade of their own, so they are listed, never silent).
        if self.powers:
            message += "; powers: " + ", ".join(sorted(self.powers))
        if self.undecided:
            listed = self.undecided[:_MAX_UNDECIDED_LISTED]
            extra = len(self.undecided) - len(listed)
            tail = f" (and {extra} more)" if extra > 0 else ""
            message += "; could not decide: " + "; ".join(listed) + tail
        return Finding("info", RULE_INVENTORY, message, None)


def _display_path(module_path: Path, plugin_root: Path) -> str:
    try:
        return module_path.resolve().relative_to(plugin_root.resolve()).as_posix()
    except ValueError:
        return module_path.name


def scan_mod_capabilities(module_path: Path, plugin_root: Path) -> list[Finding]:
    """Scan one mod hooks module: the inventory INFO first, then the MAJOR
    findings in source order. Never raises for module content: an oversized,
    non-UTF-8 or unlexable REQUIRED module yields one MAJOR (MOD-CAP-SCAN-INCOMPLETE)
    saying it could not decide: --strict must never pass on an unproven scan (TRDD-XU8AWPBX)."""
    shown = _display_path(module_path, plugin_root)
    prefix = f"mod capabilities of {shown}: could not decide ("
    if module_path.stat().st_size > MAX_MODULE_BYTES:
        return [Finding("major", RULE_SCAN_INCOMPLETE, prefix + "file larger than 2 MiB)", None)]
    try:
        source = module_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return [Finding("major", RULE_SCAN_INCOMPLETE, prefix + "not valid UTF-8)", None)]
    lexed = _lex(source, module_path.suffix)
    if isinstance(lexed, str):
        return [Finding("major", RULE_SCAN_INCOMPLETE, prefix + lexed + ")", None)]
    # The gate rule follows the files this module reaches through relative imports (TRDD-T9UFNXS8); the
    # linker counts this module as its first file and reads every other one by its real path.
    linker = _Linker(plugin_root)
    real = module_path.resolve()
    scan = _ModScan(lexed, linker, real, shown)
    linker.scans[real] = scan
    linker.read_bytes = len(source.encode("utf-8"))
    scan.run()
    scan.finish()
    return [scan.inventory(shown), *sorted(scan.flagged, key=lambda f: f.line or 0)]
