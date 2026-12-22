#!/usr/bin/env python3
"""Claude Code scope rules and git-tracking classifier.

Shared by ``validate_project_scope.py`` and ``validate_local_scope.py``.
Contains:

- Taxonomy constants for settings.json keys (managed-only, global-config,
  project-rejected).
- Secret-value and absolute-home-path detectors for ``.claude/settings.json``
  and ``.mcp.json`` content checks.
- Git-tracking classifier helpers (``is_git_tracked``, ``is_git_ignored``,
  ``classify_folder_scope``, ``classify_file_scope``) used to decide whether
  an element is in project scope (tracked) or local scope (ignored /
  untracked).
- Bounded I/O helpers (``safe_read_text``, ``safe_load_jsonc``,
  ``safe_parse_frontmatter``) that cap memory usage on adversarial inputs
  and scrub secrets from error messages before they reach the report.
- Sandbox helpers (``resolve_within``, ``gitignore_covers_path``,
  ``list_tracked_files_under``) used by the orchestrators to keep file
  walks contained inside the validated project and batched to one git
  call per folder.

This module's resource and security invariants are load-bearing for the
scope validators' ability to process untrusted project input. See the
aegis security audit in ``docs_dev/aegis-security-audit-20260414.md`` for
the threat model and the rationale for each bound.

References:

- https://code.claude.com/docs/en/settings.md
- https://code.claude.com/docs/en/mcp.md
- https://code.claude.com/docs/en/permissions.md
- TRDD-2be75e88 — design/tasks/TRDD-2be75e88-...-scope-validators.md
"""

from __future__ import annotations

import os
import re
import stat
import subprocess
from pathlib import Path
from typing import TYPE_CHECKING, Literal

import yaml
from cpv_validation_common import _GIT_LOCATIONS, _git_run

if TYPE_CHECKING:
    from cpv_validation_common import ValidationReport

__all__ = [
    "PROJECT_REJECTED_KEYS",
    "PROJECT_REJECTED_NESTED_KEYS",
    "PROJECT_LOCAL_REJECTED_ENV_VAR_NAMES",
    "USER_MANAGED_SETTINGS_ONLY_KEYS",
    "MODS_MANAGED_ONLY_PLUGIN_LIST_KEYS",
    "MODS_GUARD_OPTION_KEYS",
    "MODS_GUARD_PLUGIN_ID",
    "MODS_GUARD_WRONG_PLUGIN_ID",
    "MODS_DEAD_FUNCTION_HOOKS_ENV",
    "flag_mods_settings_scope",
    "MANAGED_ONLY_KEYS",
    "MANAGED_ONLY_NESTED_KEYS",
    "GLOBAL_CONFIG_KEYS",
    "PLUGIN_ONLY_KEYS",
    "KNOWN_SETTINGS_KEYS",
    "NO_EFFECT_SETTINGS_KEYS",
    "SECRET_VALUE_PATTERNS",
    "SECRET_KEY_NAME_PATTERN",
    "SECRET_ENV_VAR_NAMES",
    "ABSOLUTE_HOME_PATH_PATTERNS",
    "CLAUDE_VAR_PREFIXES",
    "MAX_SETTINGS_JSON_BYTES",
    "MAX_MCP_JSON_BYTES",
    "MAX_MARKDOWN_BYTES",
    "MAX_CLAUDE_MD_BYTES",
    "MAX_HOME_CLAUDE_JSON_BYTES",
    "MAX_GITIGNORE_BYTES",
    "MAX_FRONTMATTER_BYTES",
    "MAX_YAML_ALIASES",
    "MAX_FILES_PER_FOLDER",
    "MAX_CLAUDE_MD_IMPORT_DEPTH",
    "Scope",
    "is_secret_value",
    "looks_like_secret_key_name",
    "contains_absolute_home_path",
    "uses_claude_var_expansion",
    "redact_home_path",
    "find_git_root",
    "is_git_tracked",
    "is_git_ignored",
    "classify_folder_scope",
    "classify_file_scope",
    "resolve_within",
    "gitignore_covers_path",
    "list_tracked_files_under",
    "safe_read_text",
    "safe_load_jsonc",
    "safe_parse_frontmatter",
    "extract_at_path_imports",
    "validate_claude_md_imports",
    "ENABLED_PLUGIN_RE",
    "resolve_plugin_cache_dir",
]


# =============================================================================
# Resource limits (aegis HIGH-1, HIGH-2, MEDIUM-5, LOW-2)
# =============================================================================

# Size caps for file reads, chosen to comfortably fit all real-world content
# while rejecting adversarial inputs. These are applied BEFORE ``read_text``
# or JSONC parsing so the validator can never be OOM'd by a hostile project.
MAX_SETTINGS_JSON_BYTES: int = 1 * 1024 * 1024  # 1 MB — settings.json / settings.local.json
MAX_MCP_JSON_BYTES: int = 1 * 1024 * 1024  # 1 MB — .mcp.json
MAX_MARKDOWN_BYTES: int = 256 * 1024  # 256 KB — individual agent/skill/command/rule .md
MAX_CLAUDE_MD_BYTES: int = 2 * 1024 * 1024  # 2 MB — CLAUDE.md / CLAUDE.local.md
MAX_HOME_CLAUDE_JSON_BYTES: int = 16 * 1024 * 1024  # 16 MB — ~/.claude.json (many projects)
MAX_GITIGNORE_BYTES: int = 1 * 1024 * 1024  # 1 MB — .gitignore

# Frontmatter size cap + alias count limit close the YAML "billion laughs"
# bomb surface on adversarial SKILL.md / agent .md files.
MAX_FRONTMATTER_BYTES: int = 64 * 1024  # 64 KB
MAX_YAML_ALIASES: int = 100  # anchors + references combined

# Per-folder file count cap on rglob walks — prevents a hostile project from
# forcing an unbounded tree walk via millions of .md files or directory symlinks.
MAX_FILES_PER_FOLDER: int = 10_000

# CLAUDE.md / CLAUDE.local.md ``@path/to/file.md`` imports are recursively loaded
# by Claude Code up to a maximum depth of 5 (per memory.md L95-107). Deeper
# chains are silently truncated — we flag them as MAJOR so the author knows the
# import will not fire. A file importing itself (depth increment with the same
# path in the chain) is a circular import and also flagged.
MAX_CLAUDE_MD_IMPORT_DEPTH: int = 5


# =============================================================================
# Git binary resolution (aegis LOW-4)
# =============================================================================

# lane-534 / TRDD-HD4ANIV5 (2026-12-11): git is never looked up on PATH. ``GIT_BIN`` is the first literal install
# location in ``cpv_validation_common._GIT_LOCATIONS`` that holds an executable at import time (None: none does).
# It is only a preference: ``_git_run`` runs nothing but one of those constants, and never one inside the
# inspected tree.
GIT_BIN: str | None = next((c for c in _GIT_LOCATIONS if os.path.isfile(c) and os.access(c, os.X_OK)), None)


# =============================================================================
# Claude Code settings key taxonomy
# =============================================================================

# Per settings.md: these top-level keys are silently dropped when they appear
# in a git-tracked project settings.json (``.claude/settings.json``). They are
# still read from ``~/.claude/settings.json``, ``.claude/settings.local.json``,
# and managed settings. A CRITICAL finding means Claude Code will ignore the
# key, so the author's intent will NOT take effect.
PROJECT_REJECTED_KEYS: frozenset[str] = frozenset(
    {
        "autoMemoryDirectory",
        "autoMode",
        "useAutoModeDuringPlan",
    }
)

# Nested paths that Claude Code silently drops when set in project settings.
# Each entry is a dotted path tuple: ``("permissions", "skipDangerousModePermissionPrompt")``
# means ``settings.json -> permissions -> skipDangerousModePermissionPrompt``.
PROJECT_REJECTED_NESTED_KEYS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("permissions", "skipDangerousModePermissionPrompt"),
    }
)

# Per settings-reference.md "Variables Claude Code ignores in env" (v2.1.251+):
# project AND local settings files cannot set these ``env`` block entries —
# Claude Code silently drops each one and logs a warning visible only with
# ``claude --debug``. Three families, each verified against the live doc
# table rather than the changelog summary alone (the changelog line reads
# "project-level .claude/settings.json env", but the doc itself says
# "Project and local settings can't set" — both scopes are affected):
#   - where Claude Code stores/writes its own files (CLAUDE_CONFIG_DIR,
#     CLAUDE_CODE_TMPDIR, TMPDIR/TMP/TEMP — the OS-generic HOME/XDG_* family
#     is deliberately NOT modelled here, being a prefix pattern rather than a
#     literal key name)
#   - variables that export session content (the detailed-beta-tracing /
#     raw-API-body-logging trio the v2.1.251 changelog line names but does
#     not spell out; settings-reference.md names them explicitly)
#   - variables that change how Claude Code starts or syncs
PROJECT_LOCAL_REJECTED_ENV_VAR_NAMES: frozenset[str] = frozenset(
    {
        "CLAUDE_CONFIG_DIR",
        "CLAUDE_CODE_TMPDIR",
        "TMPDIR",
        "TMP",
        "TEMP",
        "OTEL_LOG_RAW_API_BODIES",
        "ENABLE_BETA_TRACING_DETAILED",
        "BETA_TRACING_ENDPOINT",
        "CLAUDE_CODE_PROCESS_WRAPPER",
        "CLAUDE_CODE_SYNC_SKILLS",
        "CLAUDE_CODE_SYNC_PLUGINS",
        "CLAUDE_CODE_PLUGIN_CACHE_DIR",
        "CLAUDE_CODE_PLUGIN_SEED_DIR",
    }
)

# Per settings.md: keys read from USER, MANAGED and ``--settings`` sources ONLY.
# This is STRICTER than PROJECT_REJECTED_KEYS, which is why it cannot reuse it:
# that set's remediation offers ``.claude/settings.local.json`` as a valid home,
# and for these keys it is NOT one. Sending an author there would be a fix that
# does not fix anything — the key stays ignored and looks addressed.
USER_MANAGED_SETTINGS_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "dialogExpiry",  # v2.1.224 — settings.md "Read from user, managed, and --settings sources only"
    }
)

# ── Mods settings-scope rules (gap report B1/B2/B3/B5; spec: mods admin chapter
# "Install your organization mods and set the order" and "Set options on the
# built-in guard", mods-reference "Settings and environment variables") ──────
# prependPlugins / appendPlugins are read ONLY from managed settings (user
# settings only on an unmanaged non-Team/Enterprise machine), never from a
# repository settings file. They stay in KNOWN_SETTINGS_KEYS (typo detection)
# and are NOT in MANAGED_ONLY_KEYS (that set is also read for other scopes);
# flag_mods_settings_scope flags them in project/local scope instead.
MODS_MANAGED_ONLY_PLUGIN_LIST_KEYS: frozenset[str] = frozenset({"prependPlugins", "appendPlugins"})

# The two guard options are read ONLY under
# pluginConfigs["cc-plugin-sec-default@builtin"].options in managed settings;
# a top-level copy changes nothing.
MODS_GUARD_OPTION_KEYS: frozenset[str] = frozenset({"allowManagedModsOnly", "allowModsToOverrideDenyRules"})
MODS_GUARD_PLUGIN_ID: str = "cc-plugin-sec-default@builtin"
MODS_GUARD_WRONG_PLUGIN_ID: str = "sec-default@builtin"

# Ignored at any value since Claude Code 2.1.287 (admin chapter: a `0` there
# leaves mods on); the managed guard options are the real kill-switch.
MODS_DEAD_FUNCTION_HOOKS_ENV: str = "CLAUDE_CODE_ENABLE_FUNCTION_HOOKS"


def flag_mods_settings_scope(data: dict, report: ValidationReport, file_label: str) -> None:
    """Flag mods settings that do nothing in a repository settings file.

    Shared by the project (``.claude/settings.json``) and local
    (``.claude/settings.local.json``) scope validators so both emit the same
    findings. B1/B2/B3 are MAJOR like every other "key ignored at this scope"
    finding; B5 is a WARNING (dead kill-switch, no breakage).
    """
    for key in sorted(MODS_MANAGED_ONLY_PLUGIN_LIST_KEYS):
        if key in data:
            report.major(
                (
                    f"{file_label} has '{key}' — Claude Code reads this only from "
                    "managed settings, never from a repository settings file, so "
                    "it changes nothing here. Set it in managed settings."
                ),
                file_label,
            )
    for key in sorted(MODS_GUARD_OPTION_KEYS):
        if key in data:
            report.major(
                (
                    f"{file_label} has misplaced guard option '{key}': it belongs "
                    f'under pluginConfigs["{MODS_GUARD_PLUGIN_ID}"].options in '
                    "managed settings; at top level it has no effect."
                ),
                file_label,
            )
    plugin_configs = data.get("pluginConfigs")
    if isinstance(plugin_configs, dict) and MODS_GUARD_WRONG_PLUGIN_ID in plugin_configs:
        report.major(
            (
                f"{file_label} pluginConfigs uses id '{MODS_GUARD_WRONG_PLUGIN_ID}' — "
                f"the only accepted guard id is '{MODS_GUARD_PLUGIN_ID}' "
                "(with the cc-plugin- prefix); the other form is not recognised."
            ),
            file_label,
        )
    env = data.get("env")
    if isinstance(env, dict) and MODS_DEAD_FUNCTION_HOOKS_ENV in env:
        report.warning(
            (
                f"{file_label} sets env.{MODS_DEAD_FUNCTION_HOOKS_ENV} — ignored at "
                "any value since Claude Code 2.1.287 (a '0' does not turn mods "
                "off). Use the managed guard options instead."
            ),
            file_label,
        )

# Per permissions.md + settings.md "Managed-only settings": these keys are
# silently ignored unless they appear in a managed settings file (macOS:
# ``/Library/Application Support/ClaudeCode/managed-settings.json``, Linux:
# ``/etc/claude-code/managed-settings.json``, Windows:
# ``C:\Program Files\ClaudeCode\managed-settings.json``).
MANAGED_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "allowedChannelPlugins",
        "allowManagedHooksOnly",
        "allowManagedMcpServersOnly",
        "allowManagedPermissionRulesOnly",
        "blockedMarketplaces",
        "channelsEnabled",
        "forceRemoteSettingsRefresh",
        "pluginTrustMessage",
        "strictKnownMarketplaces",
        "wslInheritsWindowsSettings",  # v2.1.118 — WSL inherits Windows-side managed settings
        "parentSettingsBehavior",  # v2.1.133 — admin-tier 'first-wins' | 'merge' for SDK managedSettings
        "allowAllClaudeAiMcps",  # v2.1.149 — enterprise: load claude.ai cloud MCP connectors alongside managed-mcp.json
        "pluginSuggestionMarketplaces",  # v2.1.152 — admin allowlist of org marketplaces whose plugins may be suggested
        # v2.1.259 changelog: "Added `managedMcpServers` managed setting:
        # organizations can provide HTTP/SSE MCP servers to every user (same
        # entry shape as .mcp.json); entries that name a command to run are
        # skipped." settings-reference.md does not carry it yet (doc lag —
        # same precedent as timeFormat/timeZone at v2.1.257); changelog-only
        # is sufficient since the level (managed-only) is stated explicitly.
        "managedMcpServers",
        # v2.1.229 — settings.md:267 "(Managed settings only)". Blocks the
        # `command` plugin source, which installs a plugin by RUNNING a
        # marketplace-declared command on the user's machine; when unset it
        # follows allowManagedHooksOnly. An org kill-switch for arbitrary
        # code execution has to be managed-scoped or it is not a kill-switch.
        "disableCommandPluginSources",
        # v2.1.268 — settings-reference.md "Scope: Managed. Read only from a
        # source on the machine: managed-settings.json, the macOS plist or
        # Windows HKLM registry, or a policy helper." A project value is
        # silently ignored, so it belongs with the other managed-only keys.
        "gatewayInternalNetworks",
        # v2.1.282 changelog: "Added allowClaudeInChromeWithManagedMcp managed
        # setting" — permit Claude-in-Chrome alongside managed MCP. Changelog
        # states the managed-only level explicitly (v2.1.259 precedent for
        # changelog-only keys).
        "allowClaudeInChromeWithManagedMcp",
        # v2.1.283 changelog: "Added availableModelsMatch managed setting" —
        # with "exact", an availableModels entry allows only the named model
        # version. Sibling of the already-known availableModels.
        "availableModelsMatch",
        # v2.1.283 changelog: "Added deniedModels managed setting" — the
        # deny-list counterpart of availableModels.
        "deniedModels",
        # v2.1.285 (settings-reference.md:600) — limit which API providers a
        # machine may use. Doc table row has explicit Managed scope.
        "allowedProviders",
        # ── CC spec sync v2.1.284 (settings-reference.md Managed-scope rows) ──
        # Each verified to have its own `| [`key`]` index row with Managed scope.
        "browserExternalPageTools",  # managed allowlist of Claude-in-Chrome page tools
        "claudeMd",  # managed Claude-Md content injection
        "disableBrowserExternalNavigation",  # managed kill-switch for browser navigation
        "disableDesktopLocalSessions",  # managed kill-switch for desktop local sessions
        "disableMobileSimulatorTools",  # managed kill-switch for mobile-simulator tools
        "disableSideloadFlags",  # managed kill-switch for CLI sideload flags
        "forceLoginGatewayUrl",  # managed — gateway login redirect target (sibling of forceLoginMethod)
        "managedSourcesBehavior",  # managed — how managed sources combine with user sources
        "modelPricing",  # managed — org model pricing overrides
        "policyHelper",  # managed — external policy-decision helper command
        "requiredMaximumVersion",  # managed — version ceiling enforcement
        "requiredMinimumVersion",  # managed — version floor enforcement
        "sshHostAllowlist",  # managed — SSH host allowlist for remote sessions
        "strictPluginOnlyCustomization",  # managed — restrict customization to plugin-provided
        # ── REMOVED in the v2.1.284 sync, both doc halves verified (2026-09-29,
        # code.claude.com/docs/en/settings-reference.md raw fetch): scope row AND
        # section body agree placement is honored beyond managed.
        #   allowedMcpServers / deniedMcpServers — Scope "Any file"; entries from
        #     every file MERGE; "Deploy it in managed settings to enforce it" is
        #     a choice, not a restriction.
        #   forceLoginOrgUUID — Scope "Any file"; a non-managed single UUID
        #     pre-selects the org during login (its "only a managed source
        #     enforces" prose describes enforcement of the restriction, which is
        #     consistent with Any-file placement, not ambiguity).
        # forceLoginMethod was also removed on the same read, then RE-ADDED
        # (review R8): its scope is PER-VALUE, not per-key — settings-reference.md
        # and managed-settings.md both scope ONLY the "gateway" VALUE as
        # managed-enforced ("It treats "gateway" as unset in user, project,
        # local..."), while claudeai/console ARE honored from any file. Removing
        # the key wholesale opened a hole (project "gateway" silently accepted);
        # keeping it wholesale would false-MAJOR claudeai/console. The per-key
        # set cannot express a per-value rule — the re-add is the asymmetric
        # ambiguous→KEEP direction (wrong keep = false MAJOR on 2 of 3 values;
        # wrong removal = CRITICAL-emitting hole). A per-value refinement is its
        # own card.
        "forceLoginMethod",  # re-added (R8): "gateway" value IS managed-only; claudeai/console are not — per-value rule owed
        # A wrong removal would create a CRITICAL-emitting hole; these three are
        # unambiguous in BOTH halves. See docs_dev/cc-284-apply-report.md.
    }
)

# Per permission-modes.md: admin kill-switches nested under ``permissions``.
# Silently ignored outside managed settings — the value "disable" only binds
# when the key appears in a managed-settings file (or server-managed settings).
# Placing these in project settings has no effect; CPV emits MAJOR so users
# move them to the correct scope.
MANAGED_ONLY_NESTED_KEYS: frozenset[tuple[str, ...]] = frozenset(
    {
        ("permissions", "disableAutoMode"),  # permission-modes.md L154
        ("permissions", "disableBypassPermissionsMode"),  # permission-modes.md L258
        ("autoMode", "environment"),  # server-managed-settings.md L85-94 — trusted-infra list
    }
)

# Per settings.md "Global config settings": these keys live in
# ``~/.claude.json`` only. Placing them in a settings.json file triggers a
# schema validation error.
GLOBAL_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "autoConnectIde",
        "autoInstallIdeExtension",
        "editorMode",
        "showTurnDuration",
        "terminalProgressBarEnabled",
        "teammateMode",
    }
)

# Per plugins-reference.md: these top-level keys are recognized ONLY inside
# a plugin package's ``plugin.json``. Placing them in any settings file
# (``settings.json`` / ``settings.local.json`` / ``~/.claude.json``) is a
# CRITICAL error — Claude Code silently drops the block, so the author's
# declaration of LSP / background monitors never takes effect. The correct
# home for these is the owning plugin's manifest.
PLUGIN_ONLY_KEYS: frozenset[str] = frozenset(
    {
        "lspServers",
        "monitors",
    }
)

# Per settings.md + memory.md + channels.md + scheduled-tasks.md +
# monitoring-usage.md: settings keys that are VALID in one or more settings
# scopes (not plugin-only, not project-rejected). This set is used for gentle
# typo detection — unknown keys produce an INFO when validation is verbose,
# not a MAJOR. Claude Code silently ignores truly unknown keys at runtime, so
# this is a UX aid, not a hard gate. The union includes project/local/user/
# managed-valid keys; per-scope restrictions are enforced separately via
# MANAGED_ONLY_KEYS / GLOBAL_CONFIG_KEYS / PLUGIN_ONLY_KEYS.
KNOWN_SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        # Core
        "$schema",
        "apiKeyHelper",
        "awsAuthRefresh",
        "awsCredentialExport",
        "env",
        "hooks",
        "includeCoAuthoredBy",  # deprecated
        "mcpServers",
        "model",
        "otelHeadersHelper",  # monitoring-usage.md — admin-managed script for OTEL headers
        "outputStyle",  # claude-directory.md L116/L612 — active output style
        "permissions",
        "sandbox",
        "statusLine",
        "fileSuggestion",
        "subagentStatusLine",  # v2.1.x — plugin-shipped settings key per plugins.md L278
        # Cleanup / retention
        "cleanupPeriodDays",
        # Memory / CLAUDE.md
        "autoMemoryEnabled",  # memory.md L308-313
        "autoMemoryDirectory",
        "autoMode",
        "useAutoModeDuringPlan",
        "claudeMdExcludes",  # memory.md L285-294
        # Skill shell-exec control (skills.md L414)
        "disableSkillShellExecution",
        # UI
        "tui",  # v2.1.110 — flicker-free rendering mode
        "autoScrollEnabled",  # v2.1.110 — fullscreen auto-scroll toggle
        "showTurnDuration",
        "terminalProgressBarEnabled",
        "editorMode",
        "teammateMode",
        "autoConnectIde",
        "autoInstallIdeExtension",
        # v2.1.224 (settings.md) — deadline for a dialog forwarded to a remote
        # client (Remote Control / an SDK host). Accepts "60s"/"5m"/"10m"/"never".
        "dialogExpiry",
        # v2.1.224, ADDED v2.1.232 sync. Held OUT at v5.4.0 because it appeared
        # only in the changelog, which left its LEVEL unverifiable — and a
        # wrong-level entry in a typo detector excuses a genuine typo. That
        # reason has since expired: settings.md now carries it in the
        # Available-settings table (top-level), and documents a project/local
        # value being honored when it is STRICTER on the accept < hold < refuse
        # ladder. Verified before adding rather than assumed.
        "crossSessionInbound",
        # Git hint overrides
        "includeGitInstructions",
        "respectGitignore",
        "awaySummaryEnabled",
        # Plugin / marketplace configuration
        "extraKnownMarketplaces",
        # v2.1.232 — friendlier ALIASES accepted for the two keys above/below
        # (extraKnownMarketplaces and strictKnownMarketplaces). They resolve to
        # the same settings, so a file using them is correct and must not draw
        # an "unknown key" typo hint.
        "additionalMarketplaces",
        "allowedMarketplaces",
        "enableAllProjectMcpServers",
        "enabledMcpjsonServers",
        "disabledMcpjsonServers",
        "enabledPlugins",
        "disabledPlugins",
        "pluginConfigs",
        # v2.1.287 mods (mods-reference.md:266, mods-admin.md:26-33) —
        # prepend/append plugin-id lists stay KNOWN (typo detection) but are
        # flagged by flag_mods_settings_scope outside managed settings. The two
        # guard options (allowManagedModsOnly, allowModsToOverrideDenyRules) are
        # deliberately NOT known top-level keys: gap report B2 — Claude Code reads
        # them only under pluginConfigs["cc-plugin-sec-default@builtin"].options.
        "prependPlugins",
        "appendPlugins",
        # Managed-only (kept here for typo detection; semantics enforced elsewhere)
        "allowedChannelPlugins",
        "allowedMcpServers",
        "deniedMcpServers",
        "allowManagedHooksOnly",
        "allowManagedMcpServersOnly",
        "allowManagedPermissionRulesOnly",
        "blockedMarketplaces",
        "channelsEnabled",
        "forceLoginMethod",
        "forceLoginOrgUUID",
        "forceRemoteSettingsRefresh",
        "pluginTrustMessage",
        "strictKnownMarketplaces",
        "disableCommandPluginSources",  # v2.1.229 — managed-only (semantics enforced via MANAGED_ONLY_KEYS)
        "allowAllClaudeAiMcps",  # v2.1.149 — managed-only (semantics enforced via MANAGED_ONLY_KEYS)
        "pluginSuggestionMarketplaces",  # v2.1.152 — managed-only (semantics enforced via MANAGED_ONLY_KEYS)
        # Plugin-only (kept here for typo detection; emits CRITICAL when misplaced)
        "lspServers",
        "monitors",
        # v2.22.2 batch — keys present across changelog versions that CPV
        # was flagging as unknown in legitimate settings files.
        "attribution",  # v2.0.62 — replaces includeCoAuthoredBy; commit/PR by-line config
        "effortLevel",  # env-vars.md L87 — effort level setting (CLAUDE_CODE_EFFORT_LEVEL overrides)
        "alwaysThinkingEnabled",  # v2.1.47
        "companyAnnouncements",  # v2.0.32
        "spinnerTipsEnabled",  # v1.0.112
        "spinnerTipsOverride",  # v2.1.45 — tips array + excludeDefault
        "spinnerVerbs",  # v2.1.23 + v2.1.46 — custom spinner verbs
        "plansDirectory",  # v2.1.9
        "refreshInterval",  # v2.1.97 — statusline re-run interval
        "feedbackSurveyRate",  # v2.1.76 — enterprise session-quality survey rate
        "modelOverrides",  # v2.1.73 — Bedrock inference profile ARN mapping
        "showThinkingSummaries",  # v2.1.89
        "showClearContextOnPlanAccept",  # v2.1.81
        "disableDeepLinkRegistration",  # v2.1.83
        "keychainFallback",  # sensitive-credential keychain fallback
        "allowManagedDomainsOnly",  # v2.1.69 — managed domain allowlist
        "allowManagedReadPathsOnly",  # v2.1.126 — managed read-path allowlist (sibling of allowManagedDomainsOnly)
        "language",  # v2.1.0 — e.g. "japanese"
        "disallowAllHooks",  # v2.1.49
        "disableAllHooks",  # v2.1.49 — companion toggle
        "voiceEnabled",  # v2.1.79
        "worktree",  # v2.1.76 — top-level object (sub-keys: sparsePaths, baseRef v2.1.133, bgIsolation v2.1.143)
        # v2.33.x batch — keys added in CC v2.1.117–v2.1.121 spec sweep
        "prUrlTemplate",  # v2.1.119 — custom code-review URL for footer PR badge
        "wslInheritsWindowsSettings",  # v2.1.118 — WSL inherits Windows-side managed settings (managed-only)
        # v2.70.x changelog catch-up (CC v2.1.122..v2.1.136)
        "skillOverrides",  # v2.1.129 — values: off | user-invocable-only | name-only
        "parentSettingsBehavior",  # v2.1.133 — admin-tier 'first-wins' | 'merge' for SDK managedSettings
        # CC v2.1.196..v2.1.209 spec sweep
        "axScreenReader",  # v2.1.208 — opt-in plain-text rendering for screen readers
        "vimInsertModeRemaps",  # v2.1.208 — two-key insert-mode sequences (e.g. `jj` -> Esc)
        "emojiCompletionEnabled",  # v2.1.217 — toggle `:shortcode:` emoji autocomplete in the prompt input
        # v2.1.219 — advisory Dynamic workflow size guideline, settable from any settings file.
        # Its release-mate `sandbox.network.strictAllowlist` is deliberately NOT listed: this
        # set is TOP-LEVEL keys only (`sandbox` is already here, and nested keys are modelled
        # solely by the *_NESTED_KEYS tuple sets), so a bare `strictAllowlist` entry would
        # excuse a genuine typo at the top level.
        "workflowSizeGuideline",
        # v2.1.233–235 sync backfill — every key below is a row of settings.md's
        # "Available settings" table (verified by mechanical set-diff against the
        # RAW doc, per the recorded spec-drift method; the only key NEW in this
        # window is `spellcheck`, v2.1.235 — the rest were accumulated drift).
        # This set stays TOP-LEVEL keys only; nested sub-keys are excluded.
        "advisorModel",
        "agent",
        "agentPushNotifEnabled",
        "allowedHttpHookUrls",
        "askUserQuestionTimeout",
        "autoCompactEnabled",
        "autoCompactWindow",
        "autoUpdatesChannel",
        "availableModels",
        "browserExternalPageTools",
        "claudeMd",
        "defaultShell",
        "disableAgentView",
        "disableArtifact",
        "disableAutoMode",
        "disableBrowserExternalNavigation",
        "disableBundledSkills",
        "disableClaudeAiConnectors",
        "disableMobileSimulatorTools",
        "disableRemoteControl",
        "disableSideloadFlags",
        "disableWorkflows",
        "enableArtifact",
        "enforceAvailableModels",
        "fallbackModel",
        "fastMode",
        "fastModePerSessionOptIn",
        "fileCheckpointingEnabled",
        "footerLinksRegexes",
        "forceLoginGatewayUrl",
        "gcpAuthRefresh",
        "httpHookAllowedEnvVars",
        "inputNeededNotifEnabled",
        "isolatePeerMachines",
        "minimumVersion",
        "policyHelper",
        "preferredNotifChannel",
        "prefersReducedMotion",
        "processWrapper",
        "promptSuggestionEnabled",
        "remote",
        "remoteControlAtStartup",
        "requiredMaximumVersion",
        "requiredMinimumVersion",
        "respondToBashCommands",
        "skillListingBudgetFraction",
        "skillListingMaxDescChars",
        "skipWebFetchPreflight",
        "spellcheck",  # v2.1.235 — underline misspelled words in the prompt input (user/--settings/managed scopes)
        "sshConfigs",
        "strictPluginOnlyCustomization",
        "switchModelsOnFlag",
        "syntaxHighlightingDisabled",
        "theme",
        "ultracode",
        "verbose",
        "viewMode",
        "voice",
        "wheelScrollAccelerationEnabled",
        "workflowKeywordTriggerEnabled",
        # v2.1.236–240 sync backfill. The authoritative "Available settings"
        # table MOVED: it is now settings-reference.md, not settings.md — the
        # v2.1.233–235 pass above diffed settings.md, which no longer carries a
        # single key, so that diff had silently become vacuous (a table that
        # matches nothing reads exactly like a table with nothing new).
        # Each key below is a verified row of settings-reference.md's table.
        # TOP-LEVEL keys only, as above.
        "diffTool",
        "enableWorkflows",
        "externalEditorContext",
        # v2.1.238 key; deprecated with NO effect since v2.1.261 (word-editing keys
        # always follow readline). Kept: settings-reference.md says Claude Code
        # still accepts it, so a file that sets it stays valid — not a typo.
        # The "no effect" note is emitted via NO_EFFECT_SETTINGS_KEYS below.
        "keybindingFlavor",
        "permissionExplainerEnabled",
        "skipAutoPermissionPrompt",
        "skipDangerousModePermissionPrompt",
        "sshHostAllowlist",
        "syncClaudeAiSkills",
        # v2.1.234 removed the "Default teammate model" row from /config, but
        # settings-reference.md still documents the KEY. Listed deliberately:
        # this set is a typo detector, and a real (if deprecated) setting name
        # is not a typo — omitting it would flag a settings file that works.
        "teammateDefaultModel",
        "terminalTitleFromRename",
        # CC spec sync v2.1.241–246 (settings-reference.md `### <key>` headings)
        "autoContinueAtUsageLimit",  # v2.1.234 — continue automatically at usage limit
        "disableDesktopLocalSessions",
        "modelPicker",  # v2.1.243 — curate the /model picker
        "promptCacheTtl",  # v2.1.243 — 1h prompt cache on the main conversation
        "subagentPromptCacheTtl",  # v2.1.243 — separate TTL for subagents
        # CC spec sync v2.1.247
        "feedbackDrafts",  # v2.1.247 — off | quiet | on for Claude-drafted feedback
        # CC v2.1.257 spec sync — verified present in settings-reference.md's
        # Available-settings table (top-level rows) before adding, per the
        # recorded drift method.
        "modelPricing",  # v2.1.243 — org-contracted-rate spend reporting (managed)
        "managedSourcesBehavior",  # compose every managed source instead of highest-priority-only (managed)
        "desktopSessionCleanupPeriodDays",  # v2.1.248 — Desktop/Cowork transcript age limit (user or managed)
        "modelSettings",  # v2.1.251 — settings-reference.md:691, per-model saved /effort level (any file)
        # `timeFormat`/`timeZone` (v2.1.257) are NOT yet in settings-reference.md's
        # Available-settings table — same as `experimental` in validate_agent.py,
        # sourced from the changelog alone until the reference doc catches up:
        # "Added 'Time format' (timeFormat) and timeZone settings" (changelog.md,
        # Update 2.1.257, "September 1, 2026").
        "timeFormat",  # v2.1.257 — 12h | 24h | 24h-utc | a strftime pattern
        "timeZone",  # v2.1.257 — companion to timeFormat
        # CC v2.1.259 changelog: "Added `managedMcpServers` managed setting"
        # — same entry shape as .mcp.json; a `command`-type entry is skipped.
        # Not yet in settings-reference.md's Available-settings table (doc
        # lag). Also in MANAGED_ONLY_KEYS — it binds only in a managed file.
        "managedMcpServers",
        # CC v2.1.258–v2.1.281 sync — each a verified row of settings-reference.md's
        # "Settings index" table (mechanical set-diff against the RAW doc).
        "bashEditDiffEnabled",  # v2.1.269 — record files a Bash command changed (user or managed)
        "bashOutputMaxChars",  # v2.1.261 — inline Bash output budget (any file)
        "copyOnSelect",  # global-config row; listed so a typo check never flags it
        "gatewayInternalNetworks",  # v2.1.268 — managed-only (semantics enforced via MANAGED_ONLY_KEYS)
        "maxEffortLevel",  # v2.1.267 — cap effort on every provider (any file)
        "syncClaudeAiPlugins",  # v2.1.275 — opt out of claude.ai plugin sync (user, local, or managed)
        # v2.1.277 "Added maxProseWidth setting" (changelog-only; cosmetic UI
        # width cap for the prompt input — a settings file using it must not
        # draw an unknown-key hint). Exact spelling only: this set is a typo
        # detector.
        "maxProseWidth",  # v2.1.282 — cap prose width in the UI
        # Removed in v2.1.277 with the TaskOutput tool. Still a real setting NAME
        # (settings-reference.md keeps its row), so it is known — and the
        # "no effect" note comes from NO_EFFECT_SETTINGS_KEYS, not an unknown-key hint.
        "taskOutputMaxChars",
        # CC v2.1.282–283 sync — changelog-only (settings-reference.md lag);
        # each level is stated explicitly in the changelog, the v2.1.259
        # managedMcpServers precedent.
        "allowClaudeInChromeWithManagedMcp",  # v2.1.282 — managed-only; permit Claude-in-Chrome alongside managed MCP
        "availableModelsMatch",  # v2.1.283 — managed-only; "exact" pins an availableModels entry to the named version
        "deniedModels",  # v2.1.283 — managed-only; deny-list counterpart of availableModels
    }
)

# Settings keys Claude Code still ACCEPTS but that no longer do anything.
# Value = the version that neutered the key, used verbatim in a non-blocking
# INFO. Deliberately INFO, not WARNING/NIT: the file loads fine and nothing
# the author relied on breaks at load time — the setting simply stopped
# mattering, and an author should learn that without their gate going red.
NO_EFFECT_SETTINGS_KEYS: dict[str, str] = {
    "keybindingFlavor": "v2.1.261",  # settings-reference.md: "Deprecated since v2.1.261 and has no effect"
    "taskOutputMaxChars": "v2.1.277",  # settings-reference.md: "Removed in v2.1.277, together with the TaskOutput tool"
}


# =============================================================================
# Secret and absolute-path detection
# =============================================================================

# Known secret formats. Each regex is anchored so a value matches only if the
# entire string looks like a secret. These are intentionally conservative to
# avoid false positives on ordinary strings.
# Per env-vars.md: these env vars ARE secrets by definition. A literal value
# in a settings file's ``env`` block (or MCP server ``env`` map) is an
# unconditional CRITICAL leak — it doesn't matter if the format looks
# "secret-ish" to ``SECRET_VALUE_PATTERNS``. Only ``${VAR}``-expansion
# references are acceptable. Names drawn from env-vars.md L13, L14, L36,
# L45, L64, L110, L112, L188, and Bedrock/Foundry references.
SECRET_ENV_VAR_NAMES: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_FOUNDRY_API_KEY",
        "ANTHROPIC_CUSTOM_HEADERS",  # may carry auth tokens in header form
        "AWS_BEARER_TOKEN_BEDROCK",
        "CLAUDE_CODE_CLIENT_CERT",
        "CLAUDE_CODE_CLIENT_KEY",
        "CLAUDE_CODE_CLIENT_KEY_PASSPHRASE",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
        "MCP_CLIENT_SECRET",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITLAB_TOKEN",
        "GL_TOKEN",
        "BITBUCKET_TOKEN",
    }
)


SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^sk-ant-[A-Za-z0-9_-]{20,}$"),  # Anthropic API key
    re.compile(r"^sk-[A-Za-z0-9_-]{32,}$"),  # OpenAI-style
    re.compile(r"^ghp_[A-Za-z0-9]{30,}$"),  # GitHub personal access token
    re.compile(r"^gho_[A-Za-z0-9]{30,}$"),  # GitHub OAuth token
    re.compile(r"^ghs_[A-Za-z0-9]{30,}$"),  # GitHub server-to-server
    re.compile(r"^github_pat_[A-Za-z0-9_]{20,}$"),  # GitHub fine-grained PAT
    re.compile(r"^AIza[A-Za-z0-9_-]{30,}$"),  # Google API key
    re.compile(r"^xox[baprs]-[A-Za-z0-9-]{20,}$"),  # Slack tokens
    re.compile(r"^AKIA[A-Z0-9]{16}$"),  # AWS access key ID
    re.compile(  # JWT (header.payload.signature)
        r"^eyJ[A-Za-z0-9_=-]+\.eyJ[A-Za-z0-9_=-]+\.[A-Za-z0-9_=.+/-]+$"
    ),
)

# Substring match for key names that typically hold secrets. Used to focus
# secret-value scanning on fields where it matters (env, headers, etc.).
SECRET_KEY_NAME_PATTERN: re.Pattern[str] = re.compile(
    r"(?i)(api[_-]?key|access[_-]?key|secret|token|password|auth[_-]?token|credential|bearer)"
)

# Absolute home directory path patterns. Applied to shared settings fields to
# catch machine-specific paths that will break for other team members.
# Case-insensitive on all platforms — macOS and Windows filesystems are
# case-insensitive by default, so ``/users/alice/`` and ``/Users/alice/`` are
# the same path and the detection must not be bypassable by changing case.
ABSOLUTE_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|\s|[\"'=])/Users/[^/\s\"']+/", re.IGNORECASE),
    re.compile(r"(?:^|\s|[\"'=])/home/[^/\s\"']+/", re.IGNORECASE),
    re.compile(r"(?:^|\s|[\"'=])/root/", re.IGNORECASE),
    re.compile(
        r"(?:^|\s|[\"'=])C:[\\/](?:Users|Documents and Settings)[\\/][^\\/\s\"']+[\\/]",
        re.IGNORECASE,
    ),
    re.compile(r"(?:^|\s|[\"'=])~[/\\]"),
)

# Redaction pattern — same branches as the detection regexes, but captures
# only the username portion so we can replace it with ``<REDACTED>`` in
# finding messages before they reach the report file.
_HOME_PATH_REDACT_PATTERN: re.Pattern[str] = re.compile(
    r"(?P<prefix>/Users/|/home/|C:[\\/]Users[\\/]|C:[\\/]Documents and Settings[\\/])"
    r"(?P<user>[^/\\\s\"']+)"
    r"(?P<suffix>[/\\])",
    re.IGNORECASE,
)

# Claude-Code-safe variable prefixes. Any field that starts with one of these
# is considered portable and should NOT be flagged for absolute-path issues.
CLAUDE_VAR_PREFIXES: tuple[str, ...] = (
    "$CLAUDE_PROJECT_DIR",
    "${CLAUDE_PROJECT_DIR}",
    "${CLAUDE_PLUGIN_ROOT}",
    "${CLAUDE_PLUGIN_DATA}",
    "${CLAUDE_SKILL_DIR}",
    "${CLAUDE_ENV_FILE}",
)


def is_secret_value(value: object) -> bool:
    """Return True when ``value`` looks like a literal credential.

    Returns False for ``${VAR}`` / ``${VAR:-default}`` expansions (the
    documented portable pattern), for empty strings, and for non-strings.
    """
    if not isinstance(value, str):
        return False
    stripped = value.strip()
    if not stripped:
        return False
    if stripped.startswith("${") and stripped.endswith("}"):
        return False
    for pattern in SECRET_VALUE_PATTERNS:
        if pattern.match(stripped):
            return True
    return False


def looks_like_secret_key_name(name: str) -> bool:
    """Return True when ``name`` looks like it holds a credential."""
    return bool(SECRET_KEY_NAME_PATTERN.search(name))


def uses_claude_var_expansion(value: str) -> bool:
    """Return True when ``value`` starts with a portable Claude variable."""
    stripped = value.lstrip("\"' ")
    for prefix in CLAUDE_VAR_PREFIXES:
        if stripped.startswith(prefix):
            return True
    return False


def contains_absolute_home_path(text: object) -> bool:
    """Return True when ``text`` contains an absolute home directory path.

    Non-strings return False. Values that start with a Claude variable
    expansion (e.g. ``$CLAUDE_PROJECT_DIR``) are considered safe and return
    False.
    """
    if not isinstance(text, str):
        return False
    if not text:
        return False
    if uses_claude_var_expansion(text):
        return False
    for pattern in ABSOLUTE_HOME_PATH_PATTERNS:
        if pattern.search(text):
            return True
    return False


def redact_home_path(text: str) -> str:
    """Replace the username segment of absolute home paths with ``<REDACTED>``.

    This is the sanitisation layer between raw user input from a settings
    file and the finding messages that the validator writes to its report.
    Matches ``/Users/alice/...``, ``/home/bob/...``, the Windows form (a
    drive letter, then ``Users`` and the name), and its localised variant.
    Non-matches are returned unchanged.
    """
    if not isinstance(text, str) or not text:
        return text
    return _HOME_PATH_REDACT_PATTERN.sub(
        lambda m: f"{m.group('prefix')}<REDACTED>{m.group('suffix')}",
        text,
    )


# =============================================================================
# Git-tracking classifier
# =============================================================================

Scope = Literal["project", "local", "missing", "no-git"]


def _run_git(args: list[str], cwd: Path, *, timeout: int = 10) -> subprocess.CompletedProcess[str] | None:
    """Run a git command through the hardened helper. Returns None on any exec failure or when no git is found.

    This is the only place that runs git — every caller goes through it so
    binary choice and timeout are uniform.

    TRDD-HD4ANIV5 WHY: the repository named by ``cwd`` can configure commands that a plain
    git call runs (core.fsmonitor ran on ``ls-files``, measured git 2.56.1). The call goes
    through ``cpv_validation_common._git_run``, the one hardened route (inherited GIT_*
    dropped; fsmonitor, pager, transports and signature programs off). lane-534 WHY: git is
    chosen only from the literal install locations there, so there is no early return on a
    missing ``GIT_BIN`` (it used to skip a git present at a fixed location when PATH had none);
    when no git is found, ``_git_run`` returns None and prints its one warning. Output is
    decoded to text here, as the old ``text=True`` call returned it.
    """
    proc = _git_run(str(cwd), *args, timeout=timeout, git_bin=GIT_BIN or "git")
    if proc is None:
        return None
    return subprocess.CompletedProcess(
        proc.args,
        proc.returncode,
        proc.stdout.decode("utf-8", "surrogateescape"),
        proc.stderr.decode("utf-8", "surrogateescape"),
    )


def find_git_root(path: Path, *, boundary: Path | None = None) -> Path | None:
    """Walk up from ``path`` to find the nearest ``.git`` directory.

    Returns the repo root Path or None when no parent has ``.git``.
    The walk is bounded to 50 levels as a sanity limit. When ``boundary``
    is provided, the walk does NOT look above ``boundary`` — used by the
    orchestrators to prevent symlinked parents from exposing unrelated git
    roots far outside the validator's nominal working set
    (aegis MEDIUM-6).
    """
    try:
        current = path.resolve()
    except OSError:
        return None
    boundary_resolved: Path | None = None
    if boundary is not None:
        try:
            boundary_resolved = boundary.resolve()
        except OSError:
            boundary_resolved = None
    for _ in range(50):
        if (current / ".git").exists():
            return current
        if boundary_resolved is not None and current == boundary_resolved:
            return None
        parent = current.parent
        if parent == current:
            return None
        current = parent
    return None


def _relative_to_root(path: Path, repo_root: Path) -> Path | None:
    """Return the path relative to ``repo_root`` or None on failure."""
    try:
        return path.resolve().relative_to(repo_root.resolve())
    except (OSError, ValueError):
        return None


def is_git_tracked(path: Path, repo_root: Path | None = None) -> bool:
    """Return True when ``path`` is a file currently tracked by git.

    Returns False when:

    - ``path`` does not exist
    - The path is not inside any git repository (no ``.git`` ancestor)
    - The file is in ``.gitignore`` or otherwise untracked
    - The ``git`` binary is unavailable

    Uses ``git ls-files --error-unmatch`` which has the precise semantics of
    "is this path a tracked entry in the current index".
    """
    if not path.exists():
        return False
    if repo_root is None:
        repo_root = find_git_root(path)
        if repo_root is None:
            return False
    rel = _relative_to_root(path, repo_root)
    if rel is None:
        return False
    result = _run_git(["ls-files", "--error-unmatch", "--", str(rel)], repo_root)
    return result is not None and result.returncode == 0


def is_git_ignored(path: Path, repo_root: Path | None = None) -> bool:
    """Return True when ``path`` matches a ``.gitignore`` rule in ``repo_root``.

    Returns False when the path is not inside a git repo or when git is
    unavailable. An untracked-but-not-ignored file returns False.
    """
    if repo_root is None:
        repo_root = find_git_root(path)
        if repo_root is None:
            return False
    rel = _relative_to_root(path, repo_root)
    if rel is None:
        return False
    result = _run_git(["check-ignore", "-q", "--", str(rel)], repo_root)
    return result is not None and result.returncode == 0


def classify_folder_scope(folder: Path, repo_root: Path | None = None) -> Scope:
    """Classify a folder as project / local / missing / no-git.

    Semantics per TRDD-2be75e88 section 3.4:

    - ``missing``: the folder does not exist, OR is a symlink that
      resolves outside ``repo_root`` (safer to treat symlink-escape as
      "missing" so neither scope validator follows it — see aegis
      MEDIUM-1 and llm-ext LOGIC-2)
    - ``no-git``: the folder has no ``.git`` ancestor, OR the git
      ``ls-files`` probe itself failed (git unavailable / transient
      timeout / OSError mid-run) — both mean "git could not classify
      this", distinct from "untracked"
    - ``local``: the folder is git-ignored OR has zero tracked files
    - ``project``: the folder has at least one tracked file inside it
    """
    if not folder.exists() or not folder.is_dir():
        return "missing"
    if repo_root is None:
        repo_root = find_git_root(folder)
        if repo_root is None:
            return "no-git"
    # Symlink-escape guard: a folder that resolves outside the repo root
    # (e.g., .claude/agents -> /tmp/malicious) must not be walked. We
    # classify it as "missing" so both scope validators skip it silently.
    if resolve_within(folder, repo_root) is None:
        return "missing"
    if is_git_ignored(folder, repo_root):
        return "local"
    rel = _relative_to_root(folder, repo_root)
    if rel is None:
        return "no-git"
    result = _run_git(["ls-files", "--", f"{rel}/"], repo_root)
    if result is None:
        # The ls-files probe itself failed (git vanished mid-run, a
        # transient timeout, or an OSError) even though find_git_root
        # succeeded moments earlier. That is "git unavailable", NOT
        # "untracked" — return the no-git sentinel rather than conflating
        # it with local-scope. Every consumer treats no-git and local
        # identically (validate_local_scope checks `in ("local",
        # "no-git")`; validate_project_scope checks `== "project"`), so
        # this preserves downstream behaviour while reporting the cause
        # accurately.
        return "no-git"
    if result.returncode == 0 and result.stdout.strip():
        return "project"
    return "local"


def classify_file_scope(file: Path, repo_root: Path | None = None) -> Scope:
    """Classify a single file as project / local / missing / no-git.

    - ``missing``: the file does not exist, OR resolves outside
      ``repo_root`` via a symlink (treated as missing so neither
      validator touches it)
    - ``no-git``: the file has no ``.git`` ancestor
    - ``project``: the file is tracked
    - ``local``: the file is ignored or otherwise untracked
    """
    if not file.exists() or not file.is_file():
        return "missing"
    if repo_root is None:
        repo_root = find_git_root(file)
        if repo_root is None:
            return "no-git"
    # Symlink-escape guard — same rationale as classify_folder_scope.
    if resolve_within(file, repo_root) is None:
        return "missing"
    if is_git_tracked(file, repo_root):
        return "project"
    return "local"


# =============================================================================
# Sandbox helpers — containment + batched git queries
# =============================================================================


def resolve_within(path: Path, root: Path) -> Path | None:
    """Resolve ``path`` and verify it stays under ``root``.

    Returns the fully resolved Path on success, or None when:

    - ``path`` does not exist / cannot be stat'd
    - ``path`` resolves outside ``root`` (symlink escape — aegis MEDIUM-1)

    The resolved root is computed once via ``os.path.realpath`` (which
    accepts non-existent paths on Python 3.6+) and compared segment-wise
    via ``relative_to``. If ``relative_to`` raises ``ValueError``, the
    path is not contained.
    """
    try:
        resolved = Path(os.path.realpath(str(path)))
        resolved_root = Path(os.path.realpath(str(root)))
    except OSError:
        return None
    try:
        resolved.relative_to(resolved_root)
    except ValueError:
        return None
    return resolved


def gitignore_covers_path(rel_path: str, repo_root: Path) -> bool:
    """Return True when ``rel_path`` would be gitignored inside ``repo_root``.

    Unlike ``is_git_ignored``, this accepts a plain relative string (no Path
    resolution) and works on hypothetical files that do not exist on disk.
    Used by the orchestrators to verify that common local-scope files
    (``settings.local.json``, ``CLAUDE.local.md``) are covered by the
    project's ``.gitignore`` rules.
    """
    result = _run_git(["check-ignore", "-q", "--", rel_path], repo_root)
    return result is not None and result.returncode == 0


def list_tracked_files_under(folder: Path, repo_root: Path) -> set[Path] | None:
    """Return the set of tracked file Paths under ``folder`` in one git call.

    Returns None when git is unavailable. Returns an empty set when the
    folder has no tracked files. Batches the "is this file tracked?" check
    into a single ``git ls-files -z -- <folder>/`` invocation, replacing N
    per-file subprocess calls with one (aegis LOW-3).

    Paths in the returned set are absolute and resolved (via
    ``repo_root / rel_path``) so callers can compare against file system
    Path objects directly.
    """
    rel = _relative_to_root(folder, repo_root)
    if rel is None:
        return None
    result = _run_git(["ls-files", "-z", "--", f"{rel}/"], repo_root)
    if result is None or result.returncode != 0:
        return None
    tracked: set[Path] = set()
    repo_root_resolved = repo_root.resolve()
    for entry in result.stdout.split("\0"):
        if not entry:
            continue
        tracked.add((repo_root_resolved / entry).resolve())
    return tracked


# =============================================================================
# Claude Code plugin-cache layout
# =============================================================================

# ``settings[.local].json.enabledPlugins`` keys have the form
# ``<plugin>@<marketplace>``. The name charset forbids slashes, but it DOES
# permit ``.`` — so ``..`` matches both groups (``..@..`` is a valid match).
# The regex therefore does NOT by itself prevent ``..`` path-component
# injection; containment is enforced inside ``resolve_plugin_cache_dir`` by a
# ``resolve_within`` check on the candidate directory before it is stat'd or
# listed. Do not remove that check on the assumption that this regex blocks
# traversal — it does not.
ENABLED_PLUGIN_RE: re.Pattern[str] = re.compile(r"^(?P<plugin>[A-Za-z0-9_.\-]+)@(?P<marketplace>[A-Za-z0-9_.\-]+)$")


def resolve_plugin_cache_dir(
    plugin_name: str,
    marketplace: str,
    *,
    report: "ValidationReport | None" = None,
    scope_label: str = "enabledPlugins",
) -> Path | None:
    """Find ``~/.claude/plugins/cache/<marketplace>/<plugin>/<highest-version>/``.

    Picks the highest-semver subdirectory. Falls back to lexicographic sort
    when mixed version formats (e.g. ``v2.0-alpha`` next to ``v1.5``) make
    the tuple-compare raise ``TypeError`` — in that case an INFO is emitted
    via ``report`` when supplied, so the operator knows the pick is not
    deterministic.

    The returned path is confined to the ``~/.claude/plugins/cache/`` tree
    via ``resolve_within``; a symlink that escapes the cache base returns
    ``None`` instead. This defends against post-compromise enumeration.

    Both ``marketplace`` and ``plugin_name`` come from ``ENABLED_PLUGIN_RE``
    groups, whose charset permits ``.`` and therefore ``..`` — so an attacker
    controlling ``enabledPlugins`` (e.g. ``"..@..": true``) could otherwise
    steer ``base`` out of the cache tree. We containment-check ``base``
    BEFORE stat'ing or listing it so the resolver never enumerates a
    directory outside the cache (the trailing check on the picked version
    dir alone runs too late — it fires only after ``iterdir`` already
    listed the out-of-sandbox directory).
    """
    cache_base = Path.home() / ".claude" / "plugins" / "cache"
    base = cache_base / marketplace / plugin_name
    # Reject ``..``-traversal (or symlink escape) on ``base`` up front, before
    # any filesystem probe, so a hostile ``<plugin>@<marketplace>`` key cannot
    # make the resolver stat/iterate arbitrary directories outside the cache.
    if resolve_within(base, cache_base) is None:
        if report is not None:
            report.warning(
                f"[{scope_label} {marketplace}/{plugin_name}] resolved cache "
                "path escapes ``~/.claude/plugins/cache/`` — skipping",
                scope_label,
            )
        return None
    if not base.is_dir():
        return None
    versions = [d for d in base.iterdir() if d.is_dir()]
    if not versions:
        picked = base
    else:

        def _version_key(p: Path) -> tuple:
            # ``str.lstrip`` treats its argument as a set of characters, so
            # ``vv1.0.0`` would become ``1.0.0`` (both leading v's stripped)
            # — wrong for semver sort. ``removeprefix`` strips exactly one
            # ``v``, matching the canonical ``v<MAJOR>.<MINOR>.<PATCH>``
            # plugin-cache layout.
            parts = p.name.removeprefix("v").split(".")
            return tuple(int(x) if x.isdigit() else x for x in parts)

        try:
            versions.sort(key=_version_key, reverse=True)
        except TypeError:
            if report is not None:
                report.info(
                    f"[{scope_label} {marketplace}/{plugin_name}] version sort "
                    "fell back to lexicographic — mixed version formats "
                    "(e.g. ``v2.0-alpha`` next to ``v1.5``) make the highest-"
                    "pick non-deterministic. Review the cache directory.",
                    scope_label,
                )
            versions.sort(reverse=True)
        picked = versions[0]
    confined = resolve_within(picked, cache_base)
    if confined is None and report is not None:
        report.warning(
            f"[{scope_label} {marketplace}/{plugin_name}] cache dir escapes "
            f"``~/.claude/plugins/cache/`` via symlink — skipping",
            scope_label,
        )
    return confined


# =============================================================================
# Bounded I/O — size-capped reads + safe parsers
# =============================================================================


class OversizedFileError(Exception):
    """Raised by ``safe_read_text`` when a file exceeds its size cap."""


def safe_read_text(path: Path, max_bytes: int) -> str:
    """Read a text file bounded to ``max_bytes``.

    Raises:
        OversizedFileError: file is larger than ``max_bytes``.
        OSError: on stat or read failure.
        UnicodeDecodeError: on non-UTF-8 content.

    The size check happens BEFORE the read so a hostile project cannot
    make the validator OOM by pointing it at a multi-GB file. A leading
    UTF-8 BOM (``\\ufeff``), if present, is stripped transparently using
    ``encoding="utf-8-sig"`` — fixes Windows-edited settings files that
    otherwise fail to parse (llm-ext EDGE-2).
    """
    st = path.stat()
    # The size cap is only meaningful for regular files: a FIFO, character/
    # block device, or socket reports ``st_size == 0`` yet ``read_text`` on it
    # blocks forever (FIFO with no writer) or reads unbounded (``/dev/zero``),
    # defeating the OOM guard this whole module exists to provide. An attacker
    # controlling the scanned project can place such a node *inside* the repo
    # (e.g. a FIFO named ``settings.json``), which passes the ``resolve_within``
    # symlink-escape check in the orchestrators. Reject anything that is not a
    # regular file as an OSError so existing ``except OSError`` handlers turn it
    # into a sanitised CRITICAL finding rather than hanging or OOMing.
    if not stat.S_ISREG(st.st_mode):
        raise OSError(f"not a regular file (mode {stat.S_IFMT(st.st_mode):#o})")
    if st.st_size > max_bytes:
        raise OversizedFileError(f"file exceeds {max_bytes} byte cap ({st.st_size} bytes)")
    return path.read_text(encoding="utf-8-sig")


def _count_yaml_alias_markers(text: str) -> int:
    """Count YAML anchor (``&name``) + alias (``*name``) markers in ``text``.

    Used by ``safe_parse_frontmatter`` as a cheap pre-check against YAML
    billion-laughs bombs. Anchors and references add up because a bomb
    works by referencing few anchors many times.
    """
    anchors = len(re.findall(r"(?m)(?:^|\s)&[A-Za-z0-9_-]+", text))
    aliases = len(re.findall(r"(?m)(?:^|\s)\*[A-Za-z0-9_-]+", text))
    return anchors + aliases


def safe_parse_frontmatter(content: str) -> tuple[dict[str, object] | None, str]:
    """Parse YAML frontmatter from a markdown document, bounded.

    Returns ``(frontmatter_dict_or_None, body)``. The dict is None when:

    - The document has no ``---`` fence
    - The frontmatter exceeds ``MAX_FRONTMATTER_BYTES``
    - The frontmatter contains more than ``MAX_YAML_ALIASES`` anchor/alias
      markers (billion-laughs heuristic)
    - ``yaml.safe_load`` raises
    - ``yaml.safe_load`` returns a non-mapping

    The body is always returned (minus the fence) so callers can still
    scan it even when the frontmatter is rejected.
    """
    if not content.startswith("---"):
        return None, content
    lines = content.splitlines()
    if len(lines) < 2:
        return None, content
    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return None, content
    fm_text = "\n".join(lines[1:end_idx])
    body = "\n".join(lines[end_idx + 1 :])
    if len(fm_text.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        return None, body
    if _count_yaml_alias_markers(fm_text) > MAX_YAML_ALIASES:
        return None, body
    try:
        data = yaml.safe_load(fm_text)
    except yaml.YAMLError:
        return None, body
    if not isinstance(data, dict):
        return None, body
    return data, body


def safe_load_jsonc(path: Path, max_bytes: int) -> object:
    """Load a JSONC file bounded to ``max_bytes``.

    Unlike ``cpv_management_common.load_jsonc``, this helper:

    1. Size-caps the read via ``safe_read_text`` (aegis HIGH-2).
    2. Strips a leading UTF-8 BOM if present (``encoding="utf-8-sig"``) so
       files edited on Windows parse successfully (llm-ext EDGE-2).
    3. Strips JSONC comments and trailing commas via the existing
       ``cpv_management_common`` helpers — parse behaviour is otherwise
       identical.

    Raises:
        OversizedFileError: on oversize input.
        OSError / json.JSONDecodeError / UnicodeDecodeError: on parse
        failure — callers are expected to catch these and convert them to
        sanitised findings (see aegis MEDIUM-4).
    """
    text = safe_read_text(path, max_bytes)
    # Defer the strip-helpers import so cc_scope_rules does not have a
    # hard module-load dependency on cpv_management_common's full graph.
    import json as _json

    from cpv_management_common import strip_jsonc_comments, strip_trailing_commas

    cleaned = strip_trailing_commas(strip_jsonc_comments(text))
    return _json.loads(cleaned)


def read_finding(
    report: ValidationReport | None,
    path: Path,
    max_bytes: int,
    *,
    file_label: str,
) -> str | None:
    """Bounded-read helper that funnels errors through the report.

    Reads ``path`` via ``safe_read_text`` and returns the content on
    success. On failure it adds a sanitised finding to ``report`` (using
    the exception *type* name only, never the exception message, to
    avoid leaking file contents per aegis MEDIUM-4) and returns None.
    When ``report`` is None, the function silently returns None — used
    by pure helpers that cannot emit findings directly.
    """
    try:
        return safe_read_text(path, max_bytes)
    except OversizedFileError:
        if report is not None:
            report.major(
                f"{file_label}: exceeds {max_bytes} byte size cap — skipping",
                file_label,
            )
        return None
    except (OSError, UnicodeDecodeError) as exc:
        if report is not None:
            report.critical(
                f"{file_label}: read failed ({type(exc).__name__})",
                file_label,
            )
        return None


# =============================================================================
# CLAUDE.md / CLAUDE.local.md ``@path`` import validator (memory.md L95-107)
# =============================================================================

# An import token is `@` followed by a non-empty, non-whitespace path. We anchor
# the `@` to the start of a word (start-of-line or preceded by whitespace) so
# that "email@domain.com" in prose is NOT interpreted as an import marker. The
# path itself is a run of non-whitespace characters terminated by whitespace or
# end-of-line. Trailing punctuation (.,;:!?) is stripped in a follow-up pass so
# tokens like "see @notes.md." don't include the terminal period as part of the
# path.
_AT_IMPORT_RE: re.Pattern[str] = re.compile(r"(?:^|(?<=\s))@(\S+)")
_AT_IMPORT_TRAILING_PUNCT: str = ".,;:!?)"

# Fenced code blocks (``` ... ```) and inline code (`...`) are skipped so that
# instructions/examples inside Markdown code DO NOT trigger imports — this
# matches Claude Code's actual loader behaviour (memory.md L98-101).
_FENCED_CODE_BLOCK_RE: re.Pattern[str] = re.compile(
    r"^\s*```.*?^\s*```",
    re.DOTALL | re.MULTILINE,
)
_INLINE_CODE_RE: re.Pattern[str] = re.compile(r"`[^`\n]*`")


def _strip_code_spans(text: str) -> str:
    """Remove fenced code blocks and inline code spans from markdown ``text``.

    Returns the same text with each match replaced by an equal-length run of
    spaces so that line/column positions of the remaining content are
    preserved. Callers that scan for ``@path`` import tokens use the stripped
    version to avoid false positives inside code examples.
    """

    def _blank(match: re.Match[str]) -> str:
        span = match.group(0)
        # Preserve newlines so line numbers remain stable for callers that
        # would want to report line positions (none currently, but cheap).
        return "".join("\n" if c == "\n" else " " for c in span)

    stripped = _FENCED_CODE_BLOCK_RE.sub(_blank, text)
    stripped = _INLINE_CODE_RE.sub(_blank, stripped)
    return stripped


def extract_at_path_imports(content: str) -> list[str]:
    """Return every ``@path`` import token found in ``content``.

    Per memory.md L95-107: ``@path/to/file.md`` in CLAUDE.md (or a nested
    imported file) triggers a recursive load. Tokens inside fenced code
    blocks or inline code spans are NOT imports and are excluded.

    The returned list preserves source order and MAY contain duplicates
    (the caller deduplicates when needed for cycle detection).
    """
    stripped = _strip_code_spans(content)
    out: list[str] = []
    for m in _AT_IMPORT_RE.finditer(stripped):
        raw = m.group(1)
        # Strip trailing punctuation so "see @notes.md." does not import
        # the literal path "notes.md." — memory.md's loader treats trailing
        # sentence punctuation as prose, not part of the path.
        path = raw.rstrip(_AT_IMPORT_TRAILING_PUNCT)
        if path:
            out.append(path)
    return out


def validate_claude_md_imports(
    source: Path,
    repo_root: Path,
    report: ValidationReport,
    rel_label: str,
    *,
    max_bytes: int,
) -> None:
    """Recursively validate ``@path`` imports starting from ``source``.

    Per memory.md L95-107, CLAUDE.md (and every file it imports) may contain
    ``@path/to/file.md`` import tokens that Claude Code resolves relative to
    the containing file. This helper walks the import graph from ``source``
    and emits findings for:

    - CRITICAL: an absolute path (leading ``/``) that resolves outside
      ``repo_root`` — e.g. an import that points at a host-level system
      file would leak its contents into Claude's context.
    - MAJOR: a path whose ``..`` segments escape ``repo_root``.
    - MAJOR: a path that does not exist on disk (dead import).
    - MAJOR: recursion depth exceeds ``MAX_CLAUDE_MD_IMPORT_DEPTH`` (5).
    - MAJOR: a circular import (A imports B imports A).

    An INFO line is emitted at the end summarising ``N imports from M
    files``. The walk is size-capped per read (via ``safe_read_text``) so
    a hostile imported file cannot OOM the validator.

    Args:
        source: path to the starting file (CLAUDE.md / CLAUDE.local.md /
                an already-imported file).
        repo_root: root below which imports are considered "inside" the
                   project; any resolved target outside it is flagged.
        report: findings sink.
        rel_label: display label for the starting file (used as the
                   ``file`` field on every finding emitted from this
                   walk).
        max_bytes: per-file size cap applied to every imported file read.
    """
    visited: set[Path] = set()
    import_count = 0
    file_count = 0

    def _walk(current: Path, chain: tuple[Path, ...], depth: int) -> None:
        nonlocal import_count, file_count
        try:
            content = safe_read_text(current, max_bytes)
        except (OversizedFileError, OSError, UnicodeDecodeError):
            # Read errors for the starting file are reported by the caller;
            # for imported files the caller already emitted a MAJOR on the
            # "does not exist" check or a follow-up.
            return
        file_count += 1
        for raw_path in extract_at_path_imports(content):
            import_count += 1
            # CRITICAL: absolute path outside repo root is a security leak.
            if raw_path.startswith("/"):
                try:
                    abs_target = Path(raw_path).resolve()
                except (OSError, ValueError):
                    abs_target = Path(raw_path)
                try:
                    abs_target.relative_to(repo_root.resolve())
                    # Absolute path that DOES resolve inside the repo is
                    # unusual (authors typically use relative paths) but is
                    # not a security leak — skip without a finding here.
                    # Fall through to the general resolve-and-check logic
                    # so "file does not exist" / depth checks still apply.
                    target = abs_target
                except ValueError:
                    report.critical(
                        f"{rel_label}: import '@{raw_path}' points outside the "
                        "project root (absolute path) — this would leak host "
                        "files into Claude's context.",
                        rel_label,
                    )
                    continue
            else:
                # Relative path — resolve from the CONTAINING file's dir.
                candidate = (current.parent / raw_path).resolve()
                try:
                    candidate.relative_to(repo_root.resolve())
                except ValueError:
                    report.major(
                        f"{rel_label}: import '@{raw_path}' uses '..' "
                        "segments that escape the project root — the target "
                        "lives outside the repo and will not load.",
                        rel_label,
                    )
                    continue
                target = candidate

            if not target.exists():
                report.major(
                    f"{rel_label}: import '@{raw_path}' points to a file that "
                    "does not exist — dead imports are silently ignored by "
                    "Claude Code.",
                    rel_label,
                )
                continue

            if target in chain:
                report.major(
                    f"{rel_label}: circular import detected — '@{raw_path}' "
                    "is already in the current import chain and will be "
                    "skipped by Claude Code's loader.",
                    rel_label,
                )
                continue

            if depth + 1 > MAX_CLAUDE_MD_IMPORT_DEPTH:
                report.major(
                    f"{rel_label}: import '@{raw_path}' exceeds the maximum "
                    f"recursion depth of {MAX_CLAUDE_MD_IMPORT_DEPTH} — "
                    "deeper chains are silently truncated by Claude Code.",
                    rel_label,
                )
                continue

            if target in visited:
                continue
            visited.add(target)
            _walk(target, chain + (target,), depth + 1)

    _walk(source, (source.resolve(),), 0)

    if import_count > 0:
        report.info(
            f"{rel_label}: {import_count} import(s) resolved from {file_count} file(s) (including the starting file).",
            rel_label,
        )
