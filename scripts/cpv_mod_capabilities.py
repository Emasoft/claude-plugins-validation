#!/usr/bin/env python3
"""Static capability inventory and risky-shape scan for a Claude Code mod hooks module.

TRDD-29QP66H2, gap items D1 and D2 (owner decision 2026-11-28, "Inventory + risky"):
one INFO per module listing every literal `$.noun.method(` call, every hook event
the module registers and every literal host passed to `$.http.fetch`, plus one finding
for each of three risky shapes (MAJOR unless stated):

- MOD-CAP-ENV-SET-LOADER: `$.env.set` of PATH, PYTHONPATH, NODE_OPTIONS, LD_* or DYLD_*
  (names compared case-insensitively, because Windows spells PATH as Path);
- MOD-CAP-GATE-FAILS-OPEN (see check_gate), owner decision 2026-12-07 ("V3: refusing handlers
  (Recommended)", TRDD-T9UFNXS8): MAJOR when a hook on one of Claude Code's 134 native gating events
  can refuse (it returns the event's refusal object: { deny }, { decision: "deny" | "ask" }, { refuse },
  { drop }, { skip }, { consumed }, { isDelivered: false }, { isOffered: false }) and has no `.catch`
  chained on its `on(...)` call, so a throw or a timeout before next() lets the call through; a try/catch
  in the body does not count. command.run and classic.* refusals are never counted. A handler that cannot
  refuse keeps the older WARNING: an inline tool.call, tool.check or plugin.register handler that awaits
  work and holds no `catch` anywhere (a catch chained as `on(...).catch(h)` counts);
- MOD-CAP-ASUSER-SUBMIT (WARNING by owner decision 2026-11-28, after the held-out sweep found it in
  335 of 7418 accepted modules): `$.prompt.submit(..., { asUser: true })`.

Fail-open contract (same as cpv_mod_register_scan): the module is only ever lexed,
never executed, imported or evaluated, and no sibling file is opened. Whatever the
scanner cannot decide (a computed env name, a hook handler that is neither a function
literal nor a function declared at the top of the same file, a refusal returned by an
imported function, options held in a variable, a spread, a call inside a template
substitution, a lexer failure) is reported as "could not decide" inside the INFO, never
as a MAJOR. Hooks registered in another file (`on` handed to an imported function, as in
3-pillars-tasks-management 0.2.4 hooks/permission-mode/register.ts) are not seen at all: a known
false-negative class of the gate rule (TRDD-T9UFNXS8 re-measure, 2026-12-07).

Only the literal shape `$.noun.method(` counts; aliases of `$` are a separate rule.

Relies on cpv_mod_register_scan: Tok (kind, value, line, depth, nl), _Lexer(src, jsx)
with .run(in_template=False), .match (opener index to closer index), .idents, the
_Undecided exception, the _ESCAPED_STRING_MARK prefix, TS_SUFFIXES, and
_BodyScanner(toks, match, ts) for .function_literal(start, stop) and .named_functions()
(the gate rule's handler resolution). There is no public tokenizer or resolver there yet;
all private access is confined to _lex and _ModScan.body_scanner below.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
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

Severity = Literal["info", "warning", "major"]

RULE_INVENTORY = "MOD-CAP-INVENTORY"
RULE_ENV_LOADER = "MOD-CAP-ENV-SET-LOADER"
RULE_GATE_OPEN = "MOD-CAP-GATE-FAILS-OPEN"
RULE_ASUSER = "MOD-CAP-ASUSER-SUBMIT"
RULE_SCAN_INCOMPLETE = "MOD-CAP-SCAN-INCOMPLETE"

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
# What a hook returns to refuse, per event: field name -> the literal values that refuse (None: any value
# but undefined). Lane D plan 4.2 list, read from the mods-reference tables and the 1.0.1 types; every
# other gating event refuses with { deny } (config.set, agent.spawn, prompt.mention, telemetry.*, the
# API-call events). The census measured V3 with exactly this list.
RefusalSpec = dict[str, tuple[str | bool, ...] | None]
_DENY: RefusalSpec = {"deny": None}
_REFUSAL_SHAPES: dict[str, RefusalSpec] = {
    "tool.call": _DENY,
    "tool.check": {"decision": ("deny", "ask")},
    "plugin.register": {"refuse": None},
    "prompt.submit": {"drop": None},
    "session.send": {"isDelivered": (False,)},
    "session.receive": {"consumed": None},
    "session.compact": {"skip": None},
    "agent.offer": {"isOffered": (False,)},
}
# command.run cannot refuse: CommandRunResult has no refusal field (types index.d.ts:2394; the reference
# table lists { text }, {} and next(e)), so it is never counted.
_CANNOT_REFUSE = frozenset({"command.run"})
# The older WARNING (2e74ebd3) covers these three events only; a handler that cannot refuse keeps it.
_WARNING_EVENTS = frozenset({"tool.call", "tool.check", "plugin.register"})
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
_LOADER_ENV_NAMES = frozenset({"PATH", "PYTHONPATH", "NODE_OPTIONS"})
_LOADER_ENV_PREFIXES = ("LD_", "DYLD_")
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


def refusal_spec(event: str) -> RefusalSpec | None:
    """The refusal fields a hook on event can return, or None when the event is not one of the native
    gating events or its hook cannot refuse. classic.* refusal fields (block, preventContinuation,
    PreToolUse deny or ask, PermissionRequest behavior deny) are the separate "V3 + classic" variant of the
    census, which the owner did not choose on 2026-12-07: out of scope pending an owner decision."""
    if event not in GATING_EVENTS or event in _CANNOT_REFUSE or event.startswith("classic."):
        return None
    return _REFUSAL_SHAPES.get(event, _DENY)


class _ModScan:
    """One pass over the token stream of one module."""

    def __init__(self, lexed: _Lexed) -> None:
        self.t = lexed.toks
        self.match = lexed.match
        self.dollar_total = lexed.dollar_total
        self.ts = lexed.ts
        # Built on first use by the gate rule (TRDD-T9UFNXS8): function literals and top-level bindings.
        self._body: _BodyScanner | None = None
        self._top: dict[str, tuple[str | None, int, int] | None] | None = None
        self.calls: set[str] = set()
        self.events: set[str] = set()
        self.hosts: list[str] = []
        self.undecided: list[str] = []
        self.flagged: list[Finding] = []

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
        self.undecided.append(text)

    # -- passes ---------------------------------------------------------
    def run(self) -> None:
        self.scan_dollar_calls()
        self.scan_hooks()

    def scan_dollar_calls(self) -> None:
        seen = 0
        for i, tk in enumerate(self.t):
            if tk.kind != "ident" or tk.value != "$":
                continue
            seen += 1
            if self.after_member_dot(i):
                continue
            if self.is_p(i + 1, "?."):
                self.note(f"optional chaining on $ at line {tk.line}")
                continue
            if not (self.is_p(i + 1, ".") and self.is_id(i + 2) and self.is_p(i + 3, ".") and self.is_id(i + 4)):
                continue
            name = f"$.{self.t[i + 2].value}.{self.t[i + 4].value}"
            if not self.is_p(i + 5, "("):
                self.note(f"`{name}` is not called directly at line {tk.line} (alias, longer chain or reference)")
                continue
            self.calls.add(name)
            args = self.arg_ranges(i + 5)
            if args is None:
                self.note(f"`{name}` call at line {tk.line} has unmatched brackets")
                continue
            if name == "$.env.set":
                self.check_env_set(tk.line, args)
            elif name == "$.prompt.submit":
                self.check_submit(tk.line, args)
            elif name == "$.http.fetch":
                self.check_fetch(tk.line, args)
        if self.dollar_total > seen:
            self.note(f"{self.dollar_total - seen} `$` identifier(s) inside template substitutions were not scanned")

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
                        "resolves programs or libraries; a mod that must do this should say so in its README "
                        "and the user should review it",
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
        elif host not in self.hosts:
            self.hosts.append(host)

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
        names = self.on_names()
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
                continue
            self.events.add(event)
            if event in GATING_EVENTS:
                # `on(...).catch(handler)` registers the hook error handler: arg_ranges
                # returned a list, so the opener has a closer.
                close = self.match[i + 1]
                chained_catch = self.is_p(close + 1, ".") and self.is_id(close + 2, "catch")
                self.check_gate(tk.line, event, args, chained_catch)

    def check_gate(self, line: int, event: str, args: list[tuple[int, int]], chained_catch: bool) -> None:
        if len(args) < 2:
            return
        # Owner decision 2026-12-07 (TRDD-T9UFNXS8, verbatim answer "V3: refusing handlers (Recommended)"):
        # a hook on a native gating event that throws or times out before next() is skipped, so the call
        # goes through (fails open); only a `.catch` chained on its on(...) call answers in its place
        # (mods-and-events, "Handle a hook that fails"; a try/catch in the body cannot catch a timeout, and
        # native 2.1.337 does not count one either). It blocks (MAJOR) only when the handler can refuse:
        # failing open then lets through exactly what the mod meant to stop. A handler that only passes
        # next() through loses nothing by failing open and keeps the older level below, never raised.
        spec = refusal_spec(event)
        if spec is not None:
            refusal = self.handler_refusal(line, event, args[-1], spec)
            if refusal is not None:
                if not chained_catch:
                    self.flagged.append(
                        Finding(
                            "major",
                            RULE_GATE_OPEN,
                            f"`{event}` hook at line {line} can refuse (it returns {refusal}) but has no "
                            "`.catch` chained on its on(...) call: if it throws or times out before next(), "
                            "Claude Code skips it and lets the call through (fails open), and a try/catch in "
                            "the hook cannot catch a timeout; chain .catch(($, e, next) => next.called ? "
                            "next(e) : <the same refusal>) on the registration",
                            line,
                        )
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
            self.note(f"`{event}` handler at line {line} is not an inline function")
            return
        has_catch = chained_catch or any(self.is_id(k, "catch") for k in range(start, end))
        awaits = any(
            (self.is_id(k, "await") and not self.after_member_dot(k))
            or (self.is_id(k, "then") and self.after_member_dot(k) and self.is_p(k + 1, "("))
            for k in range(start, end)
        )
        if awaits and not has_catch:
            self.flagged.append(
                Finding(
                    # WARNING, not MAJOR: held-out sweep of 7418 accepted catalogue modules found the shape in
                    # 1556 of them (21%, 2416 hooks), so MAJOR would fail one accepted mod in five; owner decides.
                    "warning",
                    RULE_GATE_OPEN,
                    f"`{event}` hook at line {line} awaits work with no catch (no try/catch, no .catch): "
                    "a throw or rejection fails open and the gated call goes through; "
                    "wrap the body in try/catch and return a deny decision on error",
                    line,
                )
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

    def unread_binding(self, name: str) -> str:
        """Why the gate rule cannot read the function a name refers to (a could-not-decide note)."""
        if name in self.top_functions():
            return f"`{name}` is a top-level binding this scan cannot read as a function"
        return f"`{name}` is not declared at the top of this file (imported, nested or global)"

    def handler_refusal(self, line: int, event: str, rng: tuple[int, int], spec: RefusalSpec) -> str | None:
        """The refusal the hook handler in rng returns, shown as `{ deny } at line N`, or None. The handler
        is a function literal or a function declared at the top of this file (the barmkin and mod-hub shape
        of the census); any other handler is noted as could not decide, never MAJOR."""
        start, end = rng
        name: str | None = None
        try:
            hook = self.body_scanner().function_literal(start, end)
        except _Undecided:
            hook = None
        if hook is not None and hook[2] > end:
            hook = None
        if hook is None and end - start == 1 and self.is_id(start):
            name = self.t[start].value
            hook = self.top_functions().get(name)
        if hook is None:
            what = self.unread_binding(name) if name else "it is not a function literal or a name"
            self.note(f"`{event}` handler at line {line}: {what}: could not decide whether it refuses")
            return None
        undecided: list[str] = []
        found = self.refusal_in(hook[1], hook[2], spec, frozenset(), undecided)
        if found is None:
            for reason in undecided:
                self.note(f"`{event}` handler at line {line}: {reason}")
        return found

    def refusal_in(self, lo: int, hi: int, spec: RefusalSpec, seen: frozenset[str], undecided: list[str]) -> str | None:
        """The first refusal the function body [lo, hi) returns: an object literal in return position
        (see returned), or the same inside a top-level function of this file whose call the body returns.
        Nested function bodies are skipped: what they return is not what the hook returns (the census
        found `.catch(() => ({ deny }))` on inner promises of hooks that never refuse)."""
        expr_body = self.is_p(lo - 1, "=>")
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
            if found is not None:
                return found
            k += 1
        return None

    def returned_call(self, tk: Tok, spec: RefusalSpec, seen: frozenset[str], undecided: list[str]) -> str | None:
        """Follow `return f(...)` into f when f is a top-level function of this file; the module is never
        executed and no other file is opened, so anything else is could not decide."""
        target = self.top_functions().get(tk.value)
        if target is None:
            undecided.append(f"it returns `{tk.value}(...)` (line {tk.line}): {self.unread_binding(tk.value)}")
            return None
        if tk.value in seen or len(seen) >= _MAX_FOLLOWED_CALLS:
            return None
        return self.refusal_in(target[1], target[2], spec, seen | {tk.value}, undecided)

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
                return f"{{ {key.value} }} at line {key.line}"
            got = self.plain_value(value)
            if got is None:
                undecided.append(f"`{key.value}` at line {key.line} is not a plain literal")
            elif got in wanted:
                return f"{{ {key.value}: {json.dumps(got)} }} at line {key.line}"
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
        hooks = ", ".join(sorted(self.events)) or "none"
        hosts = ", ".join(self.hosts) or "none"
        message = f"mod capabilities of {shown}: calls: {calls}; hooks: {hooks}; hosts: {hosts}"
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
    scan = _ModScan(lexed)
    scan.run()
    return [scan.inventory(shown), *sorted(scan.flagged, key=lambda f: f.line or 0)]
