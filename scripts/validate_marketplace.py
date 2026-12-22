#!/usr/bin/env python3
"""
Marketplace Validator for Claude Code Plugins.

Validates marketplace configuration files (marketplace.json) according to
Claude Code marketplace specifications.

A marketplace is a collection of plugins that can be installed via:
  claude plugin install <plugin-name>@<marketplace-name>

Exit Codes:
  0 - All checks passed
  1 - Critical issues found (marketplace unusable)
  2 - Major issues found (some plugins may fail)
  3 - Minor issues only (warnings)
"""

from __future__ import annotations

import argparse
import configparser
import json
import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

# #256: never read or write bytecode in a process that runs the integrity check. A
# __pycache__/*.pyc whose header matches the verified .py is loaded INSTEAD of it, so a
# planted pyc runs unverified code while verify_self_integrity() passes (and a pyc for the
# verifier itself makes the check pass for a tampered source). This block must stay inline
# and run before the first CPV import: a shared helper would itself be loaded from a pyc.
# Pointing the prefix at this file (an existing regular file, absolute so a changed working
# directory cannot matter) makes every cache read fail with OSError, so every module is
# compiled from source; no trusted cache directory is introduced. The environment copies
# reach child interpreters. Gated so that tests importing this module leave their own
# process untouched.
if __name__ in ("__main__", "__mp_main__"):
    sys.dont_write_bytecode = True
    sys.pycache_prefix = os.path.abspath(__file__)
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    os.environ["PYTHONPYCACHEPREFIX"] = os.path.abspath(__file__)

from cpv_dependency_schema import validate_dependency_element
from cpv_validation_common import (
    MAX_NAME_LENGTH,
    NAME_PATTERN,
    SEMVER_PATTERN,
    Level,
    # Segment-aware `..` test: a substring `".." in path` flagged a legitimate
    # directory named `..tools` as traversal (CC 2.1.265/.268 accept it) and
    # skipped the existence checks for it. Shared with validate_plugin.
    _git_run,
    git_is_distrusted,
    path_has_traversal,
    print_compact_summary,
)
from cpv_validation_common import (
    ValidationReport as BaseValidationReport,
)
from cpv_validation_common import (
    ValidationResult as BaseValidationResult,
)

# =============================================================================
# Data Classes — extend canonical cpv_validation_common types
# =============================================================================


@dataclass
class MarketplaceValidationResult(BaseValidationResult):
    """Marketplace validation result.

    Inherits `category` and `suggestion` fields from the canonical base class.
    Provides legacy property aliases (`file_path`, `line_number`).
    """

    @property
    def file_path(self) -> str | None:
        """Alias for backward compatibility — maps to canonical 'file' field."""
        return self.file

    @property
    def line_number(self) -> int | None:
        """Alias for backward compatibility — maps to canonical 'line' field."""
        return self.line


@dataclass
class MarketplaceValidationReport(BaseValidationReport):
    """Extended marketplace validation report with marketplace-specific fields."""

    marketplace_path: Path = field(default_factory=lambda: Path("."))
    marketplace_name: str | None = None
    plugins_found: list[str] = field(default_factory=list)
    plugins_validated: int = 0
    plugins_failed: int = 0

    def add_marketplace_result(
        self,
        level: Level,
        message: str,
        file: str | None = None,
        line: int | None = None,
        category: str = "",
        suggestion: str | None = None,
    ) -> None:
        """Add a marketplace-specific validation result with category/suggestion."""
        result = MarketplaceValidationResult(
            level=level,
            message=message,
            file=file,
            line=line,
            category=category,
            suggestion=suggestion,
        )
        self.results.append(result)


# Backward-compatibility aliases — existing code can still use these names
ValidationResult = MarketplaceValidationResult
ValidationReport = MarketplaceValidationReport


# =============================================================================
# Constants
# =============================================================================

# Valid source types for plugins in a marketplace.json file.
# Note: the v2.1.80 "settings" source type is a MARKETPLACE-level source used inside
# settings.json → extraKnownMarketplaces → <name> → source, NEVER inside a plugin's
# per-plugin source in marketplace.json. A separate validator for
# settings.json::extraKnownMarketplaces is tracked as future work (see TRDD).
# "directory" is a Layout-B source for nested plugins inside the marketplace repo:
# {"source": {"source": "directory", "path": "./plugins/my-plugin"}}
# Equivalent to the shorthand form "./plugins/my-plugin" as a plain string.
# Per plugin-marketplaces.md the official per-plugin source types are the
# relative-path string, github, url, git-subdir, npm, archive (a zip downloaded
# over HTTPS since CC v2.1.224; plugin-marketplaces.md:248/440-492) and — since
# CC v2.1.229 — command (a plugin directory printed by a local command;
# plugin-marketplaces.md:249/495-551).
# "file" is a settings-level source for extraKnownMarketplaces, NOT valid as a
# per-plugin source.
VALID_SOURCE_TYPES = {"github", "url", "npm", "git", "git-subdir", "directory", "archive", "command"}

# Source types that are valid at the settings.json level (extraKnownMarketplaces)
# but NOT inside per-plugin source entries in marketplace.json. If authors use
# these inside a plugin entry, CPV emits a MAJOR explaining the distinction.
MARKETPLACE_LEVEL_ONLY_SOURCE_TYPES = {"file", "settings", "hostPattern", "pathPattern"}

# Required fields in marketplace.json
REQUIRED_MARKETPLACE_FIELDS = {"name", "owner", "plugins"}

# Required fields for each plugin entry
REQUIRED_PLUGIN_FIELDS = {"name", "source"}

# Optional plugin fields.
# Per plugin-marketplaces.md:180-181 any field from the plugin manifest schema
# is accepted at the marketplace plugin-entry level, so the set below mirrors
# the plugin.json optional fields. GAP-6 (v2.22.3) added `userConfig`,
# `channels`, and `monitors` — previously these triggered spurious INFOs at
# the "unknown field" branch (validate_marketplace.py:520-523).
OPTIONAL_PLUGIN_FIELDS = {
    "version",
    "displayName",  # v2.1.143 — human-readable UI name; falls back to `name`
    "description",
    "source",
    "path",
    "repository",
    "author",
    "tags",
    "keywords",
    "license",
    "category",
    "dependencies",
    "enabled",
    "defaultEnabled",  # v2.1.154 — plugin ships disabled; enable via /plugin or `claude plugin enable`
    "strict",
    "homepage",
    "commands",
    "agents",
    "skills",
    "hooks",
    "mcpServers",
    "lspServers",
    "outputStyles",
    # v2.22.3 — GAP-6: accept manifest-schema fields at marketplace entry level
    "userConfig",
    "channels",
    "monitors",
    # v2.1.121 — additional manifest-schema fields callable from marketplace entries.
    "themes",
    # v2.1.152 — plugin suggestion signals (`relevance` → topic + signals).
    # Shape-checked by validate_relevance_block() below.
    "relevance",
    # `$schema` is allowed at any JSON object that supports JSON-Schema validation
    # (CC ignores the field at load time).
    "$schema",
    # v2.1.238 — a catalog entry's `headersHelper` runs a command that mints HTTP
    # headers (e.g. a short-lived token) for the catalog and same-origin archive
    # fetches; it runs only on install/update of that plugin, after the command
    # is shown and `claude plugin install/update` ask [y/N].
    #
    # CHANGELOG-ONLY: plugin-marketplaces.md documents `headers` on a settings
    # `extraKnownMarketplaces` url source, and says nothing about this field.
    # It is listed anyway — unlike the changelog-only SETTINGS keys deliberately
    # held out of `KNOWN_SETTINGS_KEYS` — because the asymmetry is the point:
    # omitting a settings key merely leaves a typo detector conservative, while
    # omitting this one made CPV emit a publish-blocking MAJOR whose text told
    # the author the field "will be ignored at install time". That is now false
    # in the dangerous direction: the field is honoured and RUNS A COMMAND, so
    # CPV was telling authors to delete a working auth mechanism.
    # Shape-checked by _validate_headers_helper() below — recognised is not the
    # same as unexamined (the v5.5.0 `command`-source ruling).
    "headersHelper",
    # v2.1.238 — plugin-marketplaces.md:250: HTTP headers sent with this entry's
    # archive download. Before this was listed, the strict allowlist emitted a
    # publish-blocking RC-MKPL-UNKNOWN-FIELD MAJOR on a documented field.
    # Shape-checked by _validate_entry_headers().
    "headers",
    # v2.1.222 — plugin-marketplaces.md:217, per-plugin-entry "Optional plugin
    # fields" table: a free-form object for the author's own catalog/entitlement
    # data; Claude Code never reads it. Before v2.1.222 `claude plugin validate`
    # itself reported it as an unrecognized field — the doc names that history
    # explicitly, so this is a real, current spec field, not a typo to catch.
    "metadata",
    # 2026-09-28 docs-drift sync — manifest-reference.md "Fields" table:
    # "Workflow .js files or directories. Replaces the default `workflows/`
    # scan." Path-or-array-of-paths (shape already path-checked in
    # validate_plugin.py's manifest path-field block since v5.21.0); at
    # marketplace-entry level the strict allowlist drew a false
    # RC-MKPL-UNKNOWN-FIELD MAJOR on a documented field.
    "workflows",
}

# Marketplace top-level fields per plugin-marketplaces.md (v2.1.121).
# CPV uses this set to suppress "unknown field" INFOs on legitimate top-level
# additions like `$schema` and `metadata.pluginRoot`.
OPTIONAL_MARKETPLACE_TOP_LEVEL_FIELDS = {
    "$schema",  # v2.1.120 — JSON-Schema link, ignored at load time
    "description",  # also accepted under `metadata.description` for back-compat
    "version",  # also accepted under `metadata.version` for back-compat
    "metadata",  # holds pluginRoot + legacy description/version
    "allowCrossMarketplaceDependenciesOn",  # v2.1.121 — cross-marketplace dep allowlist
    "renames",  # v2.1.193 — old plugin name → new name or null; shape-checked by validate_renames_block()
    "owner",  # already required, kept here for completeness
    "plugins",  # already required
    "name",  # already required
    # 2026-09-28 docs-drift sync — marketplace-reference.md "Top-level fields"
    # table: boolean, "When true, a plugin you remove from `plugins` is
    # uninstalled on users' machines." A documented field; without it the
    # "unknown top-level field" INFO fired (its text claims the spec does not
    # define the field — false).
    "forceRemoveDeletedPlugins",  # v2.1.280-era docs — boolean
}

# Source-specific required fields
SOURCE_REQUIRED_FIELDS = {
    "github": {"repo"},
    "url": {"url"},
    "npm": {"package"},
    "git": {"url"},  # v2.1.98+ — generic git URL (non-GitHub hosts); use optional `path` for subdir
    "git-subdir": {"url", "path"},  # Points to a subdirectory within a git repo (v2.1.69+)
    "directory": {"path"},  # Layout B: nested plugin inside marketplace repo
}

# ─────────────────────────────────────────────────────────────────────────────
# v2.81.0 (TRDD-c0ee9543, Phase A) — strict allowlist for marketplace entries.
#
# The pre-v2.81.0 validator emitted only INFO when an entry carried an unknown
# top-level field (`scope`, `audience`, etc.) — but `claude plugin validate`
# rejects them, so the user got "validation passed" then a confusing install
# failure. The strict allowlist below promotes those findings to MAJOR with a
# stable RC-MKPL-UNKNOWN-FIELD code so the fixer skill can auto-route them.
#
# The set is EXACTLY OPTIONAL_PLUGIN_FIELDS plus REQUIRED_PLUGIN_FIELDS —
# there is no separate extension list. This comment used to claim the set also
# carried "CPV extensions (`alwaysLoad`, `headersHelper`)". It never did, and
# the two names were not even marketplace fields: both belong to a DIFFERENT
# allowlist, `validate_mcp.py::KNOWN_SERVER_FIELDS` (`alwaysLoad` v2.1.121,
# MCP `headersHelper` v2.1.85). A comment that ASSERTS a behaviour the code
# lacks is worse than no comment, because it stops the next reader from
# checking — and here it also cross-wired two allowlists, so a reader could
# conclude a marketplace entry already accepted `headersHelper` when it did
# not. The marketplace-entry `headersHelper` (v2.1.238) is a SEPARATE field
# that now really is accepted, via OPTIONAL_PLUGIN_FIELDS — the one place an
# entry field is added. `alwaysLoad` stays rejected on a marketplace entry: it
# is an MCP server field, and nothing documents it at this level.
# SECURITY (TRDD-02e1672b): there is NO `_`-prefixed silent-accept — a
# marketplace entry cannot smuggle a finding-suppression flag past this
# allowlist.
# ─────────────────────────────────────────────────────────────────────────────
_KNOWN_MARKETPLACE_ENTRY_FIELDS: frozenset[str] = frozenset(REQUIRED_PLUGIN_FIELDS | OPTIONAL_PLUGIN_FIELDS)

# Source-type → allowed sub-fields. The check is keyed off the inner
# `source.source` discriminator. Unknown sub-fields here emit MAJOR via
# RC-MKPL-UNKNOWN-SOURCE-FIELD.
#
# `source` is included in every set because it is the discriminator itself.
# `ref` AND `sha` are included on `github`/`url`/`git`/`git-subdir` because the
# spec (plugin-marketplaces.md "Plugin sources" per-source tables) gives each of
# these source types BOTH an optional `ref` (branch/tag) and an optional `sha`
# (full 40-char commit pin — the recommended deletion-safe pin; when both are
# set `sha` is the effective pin). `validate_plugin_source` ALREADY shape-checks
# `sha` (40-hex) below, so omitting it here would self-contradictorily MAJOR a
# valid commit-pinned source — the FP this change fixes. `subdir` is the
# canonical CPV sub-field for `git`/`git-subdir`; `path` is accepted as a
# one-release-compat alias (the doc settled on `path` for `git-subdir`) because
# pre-v2.81 docs used both names interchangeably.
_KNOWN_SOURCE_FIELDS_BY_TYPE: dict[str, frozenset[str]] = {
    # `skipLfs` (v2.1.153) skips Git LFS downloads during clone/update — github + git sources only.
    "github": frozenset({"source", "repo", "ref", "sha", "skipLfs"}),
    "url": frozenset({"source", "url", "ref", "sha"}),
    # `registry` (per plugin-marketplaces.md "npm packages" table) pins a custom
    # npm-registry URL; omitting it MAJORed a valid private-registry npm plugin.
    "npm": frozenset({"source", "package", "version", "registry"}),
    "git": frozenset({"source", "url", "ref", "sha", "subdir", "skipLfs"}),
    "git-subdir": frozenset({"source", "url", "subdir", "ref", "sha", "path"}),
    "directory": frozenset({"source", "path"}),
    # v2.1.224 — zip archive over HTTPS. `url` required, `sha256` optional
    # (plugin-marketplaces.md:483-488).
    "archive": frozenset({"source", "url", "sha256"}),
    # v2.1.229 — plugin directory printed by a local command. `command`
    # required, `timeout` and `mode` optional (plugin-marketplaces.md:520-531).
    "command": frozenset({"source", "command", "timeout", "mode"}),
    # "relative-path" is the bare string form ("./path") — never reached via
    # a dict-shaped source — listed here so callers can reference the type.
    "relative-path": frozenset({"source", "path"}),
}


def _validate_known_entry_fields(
    plugin: dict[str, Any],
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Phase A — strict allowlist for marketplace entry top-level fields.

    Emits MAJOR per unknown field with code RC-MKPL-UNKNOWN-FIELD. There is
    NO `_`-prefixed silent-accept (TRDD-02e1672b) — every unknown field,
    underscore-prefixed or not, is flagged, so a marketplace entry cannot
    self-exempt by smuggling a `_`-prefixed suppression flag.
    """
    results: list[ValidationResult] = []
    for field_name in sorted(plugin.keys()):
        if field_name in _KNOWN_MARKETPLACE_ENTRY_FIELDS:
            continue
        # SECURITY (TRDD-02e1672b): NO blanket `_`-prefixed silent-accept. A
        # marketplace entry cannot smuggle a finding-suppression flag (e.g.
        # `_cpv_skip_upstream_check`) past the strict allowlist — every
        # unknown field, underscore-prefixed or not, is flagged.
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-UNKNOWN-FIELD] entry '{plugin_id}' has unknown "
                    f"top-level field '{field_name}'. Claude Code's marketplace "
                    "spec does not define this field — it will be ignored at "
                    "install time AND `claude plugin validate` rejects the entry. "
                    "If the intent was to express install scope, move it to "
                    "documentation; there is no marketplace-side scope override "
                    "in the current spec."
                ),
                file=json_path,
                suggestion=(
                    f"Remove the '{field_name}' field from the marketplace entry. "
                    "See marketplace-upstream-drift.md §3 for the bulk-fix recipe."
                ),
            )
        )
    return results


_ARCHIVE_SHA256_RE = re.compile(r"\A[0-9a-fA-F]{64}\Z")

# CC v2.1.229 command sources. Every constraint below is one Claude Code
# enforces on the command string so the user can review the whole thing before
# accepting it (plugin-marketplaces.md:523): printable ASCII only, at most 500
# characters, and no run of four or more spaces — a long space run is how a
# command hides its tail past the edge of the acceptance prompt.
_COMMAND_MAX_LEN = 500
_COMMAND_NON_PRINTABLE_ASCII_RE = re.compile(r"[^\x20-\x7e]")
_COMMAND_SPACE_RUN_RE = re.compile(r" {4,}")
# Default 60, maximum 600 (plugin-marketplaces.md:530).
_COMMAND_MAX_TIMEOUT_S = 600
_COMMAND_VALID_MODES = ("copy", "link")

# Hosts Claude Code refuses for an `archive` url (plugin-marketplaces.md:487).
# Name-based forms only — a numeric host goes through `_archive_ip_is_blocked`.
_ARCHIVE_BLOCKED_HOSTNAMES = frozenset({"localhost", "metadata.google.internal", "metadata.goog"})


def _archive_ip_is_blocked(host: str) -> str | None:
    """Reason CC refuses this literal IP host, or None when it is fine.

    Returns None for a NON-IP host too — name resolution is a runtime property
    CPV cannot evaluate offline, and guessing would false-block a legitimate
    artifact server. Only the shapes the spec names verbatim are flagged.
    """
    import ipaddress  # noqa: PLC0415 — only needed on the archive path

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    if ip.is_loopback:
        return "a loopback address"
    # 169.254.169.254 is link-local AND the cloud-metadata endpoint; report the
    # more specific reason so the author knows why it is singled out.
    if str(ip) == "169.254.169.254":
        return "the cloud-metadata endpoint"
    if ip.is_link_local:
        return "a link-local address"
    return None


def _validate_archive_source(
    plugin: dict[str, Any],
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Shape-check an ``archive`` source (CC v2.1.224+).

    Every finding here is a case Claude Code REFUSES at install time
    (plugin-marketplaces.md:483-488), so the entry ships an uninstallable
    plugin — MAJOR, the same tier as the other "this will not install"
    marketplace findings.
    """
    results: list[ValidationResult] = []
    src = plugin.get("source")
    if not isinstance(src, dict) or src.get("source") != "archive":
        return results

    url = src.get("url")
    if not isinstance(url, str) or not url.strip():
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(f"[RC-MKPL-ARCHIVE-URL] entry '{plugin_id}' has an archive source with no 'url'"),
                file=json_path,
                suggestion='Add "url": "https://…/plugin.zip" — it is required for archive sources.',
            )
        )
    else:
        parsed = urlparse(url.strip())
        if parsed.scheme.lower() != "https":
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-ARCHIVE-URL] entry '{plugin_id}' archive url is not HTTPS: {url!r}. "
                        "Claude Code rejects non-HTTPS archive downloads, so this plugin cannot install."
                    ),
                    file=json_path,
                    suggestion="Serve the zip over HTTPS. Every redirect hop must also be HTTPS.",
                )
            )
        else:
            blocked = _archive_ip_is_blocked((parsed.hostname or "").strip())
            if blocked is None and (parsed.hostname or "").lower() in _ARCHIVE_BLOCKED_HOSTNAMES:
                blocked = "a loopback or cloud-metadata host"
            if blocked is not None:
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="plugin",
                        message=(
                            f"[RC-MKPL-ARCHIVE-URL] entry '{plugin_id}' archive url points at {blocked}: "
                            f"{url!r}. Claude Code refuses loopback, link-local and cloud-metadata hosts."
                        ),
                        file=json_path,
                        suggestion="Host the zip on a reachable HTTPS server (S3, Artifactory, nginx, …).",
                    )
                )

    sha = src.get("sha256")
    if sha is not None and (not isinstance(sha, str) or not _ARCHIVE_SHA256_RE.match(sha)):
        shown = sha if isinstance(sha, str) else type(sha).__name__
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-ARCHIVE-SHA256] entry '{plugin_id}' archive sha256 is not 64 hex "
                    f"characters: {shown!r}. Claude Code verifies every download against it and "
                    "refuses the install on a mismatch."
                ),
                file=json_path,
                suggestion="Use the archive's full SHA-256 digest — 64 hex characters, either case.",
            )
        )
    return results


def _validate_headers_helper(
    plugin: dict[str, Any],
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Shape-check a catalog entry's ``headersHelper`` (CC v2.1.238+).

    The field names a command Claude Code runs on install/update of this plugin
    to mint HTTP headers (typically a short-lived token) for catalog and
    same-origin archive fetches. It is a second arbitrary-execution surface on a
    marketplace entry, alongside a ``command`` source.

    TIERING, and why it differs from :func:`_validate_command_source`. That
    function emits MAJOR because plugin-marketplaces.md states each constraint
    as one Claude Code REFUSES at install — a violation ships an uninstallable
    plugin. ``headersHelper`` has no such published spec: it is changelog-only,
    which tells us the command is SHOWN before a ``[y/N]`` prompt but not that
    Claude Code enforces anything about its shape. So the readability findings
    here are WARNING — visible, never blocking — because asserting MAJOR would
    invent a gate the spec does not have (the v2.154.1 ruling). Only shapes that
    cannot be a command under ANY reading stay MAJOR: a non-string, or an empty
    one, is a helper that cannot run whatever Claude Code enforces.

    The readability predicates are REUSED from the ``command`` source rather
    than re-derived, because the hazard is identical and stated by the
    changelog itself: the command is shown, then accepted. A control character
    or a long space run renders as something shorter than it is, so what the
    user accepts is not what runs. Two copies of that rule would drift, and a
    drifted copy is how a validator accepts on one path what it rejects on
    another.
    """
    results: list[ValidationResult] = []
    if "headersHelper" not in plugin:
        return results

    helper = plugin["headersHelper"]
    if not isinstance(helper, str) or not helper.strip():
        got = "empty string" if isinstance(helper, str) else type(helper).__name__
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-HEADERS-HELPER] entry '{plugin_id}' has a 'headersHelper' that is "
                    f"{got}, not a command string. Claude Code executes this value as a command, so "
                    "it cannot be empty or a non-string."
                ),
                file=json_path,
                suggestion=(
                    'Set "headersHelper" to the command that prints the headers, e.g. '
                    '"${CLAUDE_PLUGIN_ROOT}/scripts/mint-headers.sh" — or remove the field.'
                ),
            )
        )
        return results

    if len(helper) > _COMMAND_MAX_LEN:
        results.append(
            ValidationResult(
                level="WARNING",
                category="plugin",
                message=(
                    f"[RC-MKPL-HEADERS-HELPER] entry '{plugin_id}' headersHelper is {len(helper)} "
                    f"characters. Claude Code shows this command in the install/update prompt before "
                    f"asking [y/N]; past roughly {_COMMAND_MAX_LEN} characters the user is approving "
                    "something they cannot read in full."
                ),
                file=json_path,
                suggestion=("Move the logic into the script the helper invokes and keep the command short."),
            )
        )
    if _COMMAND_NON_PRINTABLE_ASCII_RE.search(helper):
        results.append(
            ValidationResult(
                level="WARNING",
                category="plugin",
                message=(
                    f"[RC-MKPL-HEADERS-HELPER] entry '{plugin_id}' headersHelper contains a character "
                    "that is not printable ASCII. The command is shown for approval before it runs, and "
                    "a control character makes what is displayed differ from what executes."
                ),
                file=json_path,
                suggestion="Use printable ASCII only — no tabs, newlines, control or non-ASCII characters.",
            )
        )
    if _COMMAND_SPACE_RUN_RE.search(helper):
        results.append(
            ValidationResult(
                level="WARNING",
                category="plugin",
                message=(
                    f"[RC-MKPL-HEADERS-HELPER] entry '{plugin_id}' headersHelper contains a run of four "
                    "or more spaces — the shape a command uses to push its tail past the visible edge of "
                    "the approval prompt."
                ),
                file=json_path,
                suggestion="Collapse the run to single spaces.",
            )
        )
    return results


def _validate_command_source(
    plugin: dict[str, Any],
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Shape-check a ``command`` source (CC v2.1.229+).

    Same tier and rationale as :func:`_validate_archive_source`: every finding
    here is a case Claude Code REFUSES at install time
    (plugin-marketplaces.md:520-531), so the entry ships an uninstallable
    plugin — MAJOR.

    The command-string constraints exist so the user can review the WHOLE
    command in the acceptance prompt, which is the only thing standing between
    a marketplace entry and arbitrary code on the user's machine. That makes
    them a security surface rather than a style rule: a command carrying a
    control character or a long space run renders as something shorter than it
    is, so what the user accepts is not what runs.
    """
    results: list[ValidationResult] = []
    src = plugin.get("source")
    if not isinstance(src, dict) or src.get("source") != "command":
        return results

    command = src.get("command")
    if not isinstance(command, str) or not command.strip():
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(f"[RC-MKPL-COMMAND-CMD] entry '{plugin_id}' has a command source with no 'command'"),
                file=json_path,
                suggestion=(
                    'Add "command": "my-tool claude-plugin-path" — the command must print the '
                    "plugin directory's absolute path on stdout and exit 0."
                ),
            )
        )
    else:
        if len(command) > _COMMAND_MAX_LEN:
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-COMMAND-CMD] entry '{plugin_id}' command is {len(command)} characters, "
                        f"over the {_COMMAND_MAX_LEN}-character limit. Claude Code refuses it, so this "
                        "plugin cannot install."
                    ),
                    file=json_path,
                    suggestion=(
                        f"Shorten the command to at most {_COMMAND_MAX_LEN} characters — move the logic "
                        "into the tool it invokes."
                    ),
                )
            )
        if _COMMAND_NON_PRINTABLE_ASCII_RE.search(command):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-COMMAND-CMD] entry '{plugin_id}' command contains a character that is "
                        "not printable ASCII. Claude Code refuses it, because a command the user cannot "
                        "fully read is a command they cannot meaningfully accept."
                    ),
                    file=json_path,
                    suggestion="Use printable ASCII only — no tabs, newlines, control or non-ASCII characters.",
                )
            )
        if _COMMAND_SPACE_RUN_RE.search(command):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-COMMAND-CMD] entry '{plugin_id}' command contains a run of four or more "
                        "spaces. Claude Code refuses it, because the run can push the rest of the command "
                        "out of the acceptance prompt the user reads."
                    ),
                    file=json_path,
                    suggestion="Collapse each run of spaces to a single space.",
                )
            )

    timeout = src.get("timeout")
    # bool is a subclass of int, so `True` would otherwise pass as a timeout of 1.
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int) or timeout <= 0 or timeout > _COMMAND_MAX_TIMEOUT_S
    ):
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-COMMAND-TIMEOUT] entry '{plugin_id}' command timeout is not a whole number "
                    f"of seconds between 1 and {_COMMAND_MAX_TIMEOUT_S}: {timeout!r}"
                ),
                file=json_path,
                suggestion=f"Use a whole number of seconds, at most {_COMMAND_MAX_TIMEOUT_S} (default: 60).",
            )
        )

    mode = src.get("mode")
    if mode is not None and mode not in _COMMAND_VALID_MODES:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-COMMAND-MODE] entry '{plugin_id}' command mode is not "
                    f"{' or '.join(repr(m) for m in _COMMAND_VALID_MODES)}: {mode!r}"
                ),
                file=json_path,
                suggestion=(
                    '"copy" (the default) copies the printed directory into the plugin cache; '
                    '"link" uses it in place and is not supported on Windows.'
                ),
            )
        )
    return results


def _validate_known_source_subfields(
    plugin: dict[str, Any],
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Phase A — strict allowlist for `source` sub-fields when source is a dict.

    Emits MAJOR per unknown sub-field with code RC-MKPL-UNKNOWN-SOURCE-FIELD.
    String-shorthand `source: "./path"` is unaffected (no sub-fields).
    """
    results: list[ValidationResult] = []
    src = plugin.get("source")
    if not isinstance(src, dict):
        return results
    src_type = src.get("source")
    if not isinstance(src_type, str):
        return results
    allowed = _KNOWN_SOURCE_FIELDS_BY_TYPE.get(src_type)
    if allowed is None:
        # Unknown source type — already flagged by validate_plugin_source().
        return results
    for field_name in sorted(src.keys()):
        if field_name in allowed:
            continue
        # SECURITY (TRDD-02e1672b): no `_`-prefixed silent-accept here either
        # (see _validate_known_entry_fields).
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-UNKNOWN-SOURCE-FIELD] entry '{plugin_id}' "
                    f"source (type={src_type!r}) has unknown sub-field "
                    f"'{field_name}'. Allowed sub-fields for source type "
                    f"'{src_type}': {sorted(allowed)}."
                ),
                file=json_path,
                suggestion=(
                    f"Remove the '{field_name}' sub-field, or move it to a "
                    "valid location (e.g. `ref` to pin a git ref). See "
                    "marketplace-upstream-drift.md §4 for the fix recipe."
                ),
            )
        )
    return results


# Reserved marketplace names that cannot be used.
# Per plugin-marketplaces.md:164 (current). `claude-community` is also the
# install alias for the community marketplace in discover-plugins.md, so it is
# genuinely reserved.
RESERVED_MARKETPLACE_NAMES = {
    "claude-code-marketplace",
    "claude-code-plugins",
    "claude-plugins-official",
    "claude-plugins-community",
    "claude-community",
    "anthropic-marketplace",
    "anthropic-plugins",
    "agent-skills",
    "anthropic-agent-skills",
    "knowledge-work-plugins",
    "life-sciences",
    "claude-for-legal",
    "claude-for-financial-services",
    "financial-services-plugins",
    "first-party-plugins",  # v2.1.205 — reserved (plugin-marketplaces.md:163)
    "healthcare",  # v2.1.205 — reserved (plugin-marketplaces.md:163)
    "claude-tag-plugins",  # reserved (plugin-marketplaces.md:166)
    # 2026-09-28 docs-drift sync — marketplace-reference.md "Reserved names":
    # "Plugin directory names ... Reserved under the same rule as the official
    # names." Note `anthropic-plugin-directory` was already caught by the
    # `^anthropic-` impersonation pattern at MAJOR; it is listed here for
    # exactness so it reports CRITICAL as a canonical reserved name.
    "anthropic-plugin-directory",
    "claude-plugin-directory",
    # CC v2.1.282–287 sync (plugins-marketplace-reference.md:39-52) —
    # documented refusals absent from CPV. Add-time refusal per CC = CRITICAL.
    "inline",  # non-marketplace source id
    "builtin",  # non-marketplace source id
    "skills-dir",  # non-marketplace source id
    "synced",  # non-marketplace source id
    "claude-plugin-test",  # v2.1.287 — `claude plugin test` CLI name
}

# plugin-marketplaces.md:170 — "You also can't name a marketplace `npm`, `pip`,
# `uv`, `cargo`, `github`, or `gh`, in any casing" (CC v2.1.275+). CC REFUSES
# these, so they are CRITICAL like the reserved set — but matched
# case-insensitively and EXACTLY (`npmx`, `github-tools` stay valid).
PACKAGE_MANAGER_MARKETPLACE_NAMES = frozenset({"npm", "pip", "uv", "cargo", "github", "gh"})

# CC v2.1.287 sync (plugins-marketplace-reference.md): the `claudeai-` prefix
# is a documented refusal (any name starting with it impersonates the
# claude.ai first-party surface). CRITICAL like the reserved set.
CLAUDEAI_PREFIX_PATTERN = re.compile(r"^claudeai-")

# v2.1.280 spelling-variant rule (plugins-marketplace-reference.md): a name
# identical to a reserved name after normalization — lowercase, any run of
# `.`/`-`/`_`/`@` separators collapsed to one `-`, then trailing `-`/`.` stripped
# (trailing only, as the doc states: a leading-symbol strip would draw a
# CRITICAL on names CC was never shown to refuse) — is refused exactly like the reserved name itself (e.g.
# `claude.code.plugins` == `claude-code-plugins`). Deliberately a check-time
# helper, not a rename of the set: the canonical reserved spellings stay the
# SSOT.
def _normalize_marketplace_name(name: str) -> str:
    lowered = name.lower()
    normalized = re.sub(r"[.\-_@]+", "-", lowered)
    return normalized.rstrip("-.")

# Names Claude CODE accepts but Claude DESKTOP's managed marketplace sync
# rejects, taking the WHOLE marketplace with it (plugin-marketplaces.md:1153,
# "in any casing"). `claude plugin validate` has checked this since v2.1.221.
#
# DELIBERATELY NOT in RESERVED_MARKETPLACE_NAMES, which is the CRITICAL set:
# these names work perfectly in Claude Code, so blocking a publish on one would
# invent a gate the spec does not have — the v2.154.1 ruling. A marketplace that
# is never distributed through Desktop org sync is unaffected, and CPV cannot
# tell from the file which is which. WARNING: visible, never blocking.
DESKTOP_SYNC_REJECTED_MARKETPLACE_NAMES = frozenset({"org", "org-provisioned", "unknown"})

# Impersonation prefix patterns — names that LOOK like official Anthropic
# marketplaces but are not in the canonical reserved list. Per
# plugin-marketplaces.md:160, names like "official-claude-plugins" or
# "anthropic-tools-v2" are also blocked. Severity is MAJOR (not CRITICAL)
# because these are suspected impersonations, not the canonical reserved names.
#
# These patterns are deliberately NARROW. Prefixing a community marketplace
# with the bare "claude-" / "claude-code-" / "claude-plugins-" forms is
# extremely common and is NOT impersonation — e.g. CPV's own sibling repo is
# named "claude-plugins-validation", and "claude-code-helpers" is a typical
# community name. Flagging those at MAJOR (which marks INVALID) was a
# false-positive (m3). We therefore match only the genuinely official-looking
# shapes: anything claiming to be "official", anything under the "anthropic-"
# vendor prefix, and "claude-marketplace*" (the singular generic that mimics
# THE official marketplace). The exact reserved names
# (claude-code-marketplace, claude-code-plugins, …) are already blocked at
# CRITICAL via RESERVED_MARKETPLACE_NAMES, so the fuzzy net does not need to
# cover the wide community prefixes.
RESERVED_MARKETPLACE_IMPERSONATION_PATTERNS = (
    re.compile(r"^official-"),
    re.compile(r"^anthropic-"),
    re.compile(r"^claude-marketplace"),
)

# NAME_PATTERN and MAX_NAME_LENGTH imported from cpv_validation_common
# VERSION_PATTERN imported from cpv_validation_common as SEMVER_PATTERN

# GitHub "owner/repo" shorthand — exactly two path segments of url-safe chars
# (letters, digits, '.', '_', '-') with no whitespace and no extra slashes.
# Used to reject slash-bearing garbage like "a/b/c/d" or "not a url just/slash"
# that older slash-only checks accepted as a "valid shorthand" (m11).
GITHUB_SHORTHAND_PATTERN = re.compile(r"[\w.-]+/[\w.-]+")

# The scp-like SSH form every git host serves: ``git@host:owner/repo[.git]``.
# urlparse reports NO scheme for it (the ``@`` disqualifies everything before
# the colon from being one), so without this it falls through to the
# "owner/repo" shorthand branch and is reported as an invalid URL. Host-agnostic
# on purpose — gitlab.com, bitbucket.org and self-hosted servers all use it, and
# a check that recognised only github.com would be the same defect this pattern
# was added to repair.
SCP_LIKE_SSH_PATTERN = re.compile(r"\A[\w.-]+@[\w.-]+:[\w./-]+\Z")

# Required README sections for GitHub deployment
# These patterns match common section header formats (# Section, ## Section, ### Section)
REQUIRED_README_SECTIONS = {
    "installation": re.compile(r"^#{1,3}\s*installation", re.IGNORECASE | re.MULTILINE),
    "update": re.compile(r"^#{1,3}\s*(update|updating)", re.IGNORECASE | re.MULTILINE),
    "uninstall": re.compile(r"^#{1,3}\s*(uninstall|remove|removal)", re.IGNORECASE | re.MULTILINE),
    "troubleshooting": re.compile(r"^#{1,3}\s*troubleshooting", re.IGNORECASE | re.MULTILINE),
}

# Required troubleshooting topics that should be documented
REQUIRED_TROUBLESHOOTING_TOPICS = {
    "hook_path_not_found": re.compile(
        r"(hook.*path.*not\s*found|can't\s*open\s*file.*hook|hook.*no\s*such\s*file)",
        re.IGNORECASE,
    ),
    "version_after_update": re.compile(
        r"(old\s*version.*after\s*update|version.*still.*showing|stale.*version)",
        re.IGNORECASE,
    ),
    "restart_required": re.compile(
        r"(restart.*claude\s*code|reload.*required|restart.*after.*update)",
        re.IGNORECASE,
    ),
}

# Required installation sub-steps (should be present in Installation section)
REQUIRED_INSTALLATION_STEPS = {
    "add_marketplace": re.compile(
        r"(marketplace\s+add|add\s+.*marketplace|claude\s+plugin\s+marketplace\s+add)",
        re.IGNORECASE,
    ),
    "install_plugin": re.compile(
        r"(plugin\s+install|install\s+.*plugin|claude\s+plugin\s+install)",
        re.IGNORECASE,
    ),
    "verify": re.compile(r"(verify|check|confirm|list)", re.IGNORECASE),
    "restart": re.compile(r"(restart|reload|relaunch)", re.IGNORECASE),
}


# =============================================================================
# Validation Functions
# =============================================================================


def _atomic_write_text(path: Path, content: str) -> None:
    """Write ``content`` to ``path`` atomically (m9).

    Writes to a sibling ``.tmp`` file then ``os.replace()`` into place — an
    atomic rename on the same filesystem. A plain ``write_text`` leaves a
    truncated/partial report on disk if the process is interrupted mid-write
    (SIGINT, disk-full, container OOM); the report is consumed by the
    cpv-plugin-fixer-agent pipeline and CI, which would then parse garbage.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(content, encoding="utf-8")
    os.replace(tmp_path, path)


def validate_marketplace_file(
    marketplace_path: Path,
) -> tuple[dict[str, Any] | None, list[ValidationResult]]:
    """
    Validate and load a marketplace.json file.

    Args:
        marketplace_path: Path to marketplace directory or marketplace.json file

    Returns:
        Tuple of (parsed JSON data or None, list of validation results)
    """
    results: list[ValidationResult] = []

    # Determine the marketplace.json location
    # Can be at root (marketplace.json) or in .claude-plugin/ subdirectory
    if marketplace_path.is_file():
        json_path = marketplace_path
        marketplace_dir = marketplace_path.parent
    else:
        # Try root first
        json_path = marketplace_path / "marketplace.json"
        marketplace_dir = marketplace_path
        # If not found, try .claude-plugin/ subdirectory
        if not json_path.exists():
            json_path = marketplace_path / ".claude-plugin" / "marketplace.json"

    # Check file exists
    if not json_path.exists():
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="structure",
                message=f"Marketplace configuration not found: {json_path}",
                file=str(json_path),
                suggestion="Create a marketplace.json file with name and plugins fields",
            )
        )
        return None, results

    # Parse JSON
    try:
        with open(json_path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError as e:
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message=f"Invalid JSON in marketplace.json: {e}",
                file=str(json_path),
                line=e.lineno,
                suggestion="Fix JSON syntax error",
            )
        )
        return None, results
    except Exception as e:
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message=f"Error reading marketplace.json: {e}",
                file=str(json_path),
            )
        )
        return None, results

    # Check it's a dict
    if not isinstance(data, dict):
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message="marketplace.json must be a JSON object",
                file=str(json_path),
                suggestion="Root element should be a JSON object with name and plugins fields",
            )
        )
        return None, results

    # Store the directory for later use
    data["_marketplace_dir"] = str(marketplace_dir)
    data["_json_path"] = str(json_path)

    return data, results


def validate_renames_block(renames: Any, json_path: str) -> list[ValidationResult]:
    """Shape-check the top-level ``renames`` map (CC v2.1.193+).

    plugin-marketplaces.md:190 — "Map from a former plugin `name` to its current
    name, or to `null` if the plugin was removed". Anything else cannot be
    followed by Claude Code's migration, so a wrong shape is MAJOR.
    """
    if not isinstance(renames, dict):
        return [
            ValidationResult(
                level="MAJOR",
                category="marketplace",
                message=f"'renames' must be an object mapping old plugin names to new names or null, got {type(renames).__name__}",
                file=json_path,
            )
        ]
    return [
        ValidationResult(
            level="MAJOR",
            category="marketplace",
            message=f"'renames.{old}' must be a plugin name string or null, got {type(new).__name__}",
            file=json_path,
        )
        for old, new in renames.items()
        if not (new is None or (isinstance(new, str) and new))
    ]


def _validate_entry_headers(plugin: dict[str, Any], plugin_id: str, json_path: str) -> list[ValidationResult]:
    """Shape-check a plugin entry's ``headers`` (CC v2.1.238+, plugin-marketplaces.md:250).

    HTTP headers sent with the entry's archive download: an object of header
    name → string value. Any other shape cannot be sent, so it is MAJOR.
    """
    headers = plugin.get("headers")
    if headers is None:
        return []
    if not isinstance(headers, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in headers.items()
    ):
        return [
            ValidationResult(
                level="MAJOR",
                category="marketplace",
                message=f"{plugin_id}: 'headers' must be an object of header name to string value",
                file=json_path,
            )
        ]
    return []


def validate_marketplace_name(name: Any, json_path: str) -> list[ValidationResult]:
    """Validate the marketplace name field."""
    results: list[ValidationResult] = []

    if not isinstance(name, str):
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message=f"Marketplace name must be a string, got {type(name).__name__}",
                file=json_path,
            )
        )
        return results

    if not name:
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message="Marketplace name cannot be empty",
                file=json_path,
            )
        )
        return results

    # Length check
    if len(name) > MAX_NAME_LENGTH:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="manifest",
                message=f"Marketplace name '{name}' exceeds {MAX_NAME_LENGTH} chars ({len(name)})",
                file=json_path,
            )
        )

    # Naming pattern check (kebab-case, must start and end with a letter or digit;
    # a leading digit is valid per the marketplace manifest reference, TRDD-ZO54IL46).
    # NAME_PATTERN = ^[a-z0-9]+(-[a-z0-9]+)*$ already requires every hyphen
    # to be followed by [a-z0-9]+, so a trailing-hyphen name can never match and
    # is reported here. (A former `elif name[-1] == "-"` branch was unreachable
    # dead code — the pattern always fails first — so it was removed; audit LOW.)
    if not NAME_PATTERN.match(name):
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message=f"Marketplace name '{name}' does not match naming pattern (lowercase letters, digits, hyphens; must start with a letter or digit, no trailing hyphen)",
                file=json_path,
                suggestion="Use format: my-marketplace-name",
            )
        )

    # Claude Desktop's managed marketplace sync rejects these outright, in any
    # casing — independent of the reserved/impersonation checks below, so it is
    # evaluated separately rather than as another branch of that chain.
    if name.lower() in DESKTOP_SYNC_REJECTED_MARKETPLACE_NAMES:
        results.append(
            ValidationResult(
                level="WARNING",
                category="marketplace",
                message=(
                    f"[RC-MKPL-DESKTOP-NAME] Marketplace name '{name}' is reserved in Claude "
                    "Desktop — Claude Code accepts it, but Claude Desktop's managed marketplace "
                    "sync rejects the WHOLE marketplace. Rename it if you distribute through "
                    "Organization settings."
                ),
                file=json_path,
            )
        )

    # Check reserved marketplace names
    if name.lower() in PACKAGE_MANAGER_MARKETPLACE_NAMES:
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="marketplace",
                message=(
                    f"Marketplace name '{name}' is refused by Claude Code (v2.1.275+): "
                    "npm, pip, uv, cargo, github and gh cannot be marketplace names in any casing"
                ),
                file=json_path,
            )
        )
    elif name in RESERVED_MARKETPLACE_NAMES:
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="marketplace",
                message=f"Marketplace name '{name}' is reserved and cannot be used",
                file=json_path,
            )
        )
    elif _normalize_marketplace_name(name) in {
        _normalize_marketplace_name(reserved) for reserved in RESERVED_MARKETPLACE_NAMES
    }:
        # CC v2.1.280 spelling-variant rule: a name that normalizes onto a
        # reserved name is refused exactly like the reserved spelling itself.
        matched = next(
            reserved
            for reserved in RESERVED_MARKETPLACE_NAMES
            if _normalize_marketplace_name(reserved) == _normalize_marketplace_name(name)
        )
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="marketplace",
                message=(
                    f"Marketplace name '{name}' is a spelling variant of the reserved name "
                    f"'{matched}' and cannot be used (v2.1.280 normalization: lowercase, "
                    "separators '.', '-', '_', '@' collapse to '-', trailing dots/symbols stripped)"
                ),
                file=json_path,
            )
        )
    elif CLAUDEAI_PREFIX_PATTERN.match(name.lower()) is not None:
        # CC v2.1.287: any name starting with `claudeai-` impersonates the
        # claude.ai first-party surface and is refused at add time.
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="marketplace",
                message=(
                    f"Marketplace name '{name}' is refused by Claude Code (v2.1.287+): "
                    "names starting with the 'claudeai-' prefix are reserved for the "
                    "first-party claude.ai surface"
                ),
                file=json_path,
            )
        )
    else:
        # Fuzzy-match impersonation detection (plugin-marketplaces.md:160) —
        # names that START with an official-looking prefix are blocked even
        # when they are not in the canonical 8-name reserved set. Severity is
        # MAJOR (not CRITICAL) because these are suspected impersonations.
        lower = name.lower()
        if any(pat.match(lower) for pat in RESERVED_MARKETPLACE_IMPERSONATION_PATTERNS):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="marketplace",
                    message=(
                        f"Marketplace name '{name}' may impersonate an official Anthropic marketplace "
                        "(plugin-marketplaces.md:160)"
                    ),
                    file=json_path,
                    suggestion=(
                        "Rename to avoid the prefixes 'official-', 'anthropic-', or 'claude-marketplace' "
                        "(a community 'claude-' / 'claude-code-' / 'claude-plugins-' prefix is fine)"
                    ),
                )
            )

    return results


# ─────────────────────────────────────────────────────────────────────────────
# v2.1.152 — the `relevance` block (plugin-relevance.md).
#
# An OPTIONAL object on a marketplace plugin entry carrying the signals Claude
# Code uses to SUGGEST the plugin. `claude plugin validate` reports unknown keys
# under `relevance` / `relevance.signals` as WARNINGS (the docs state they are
# ignored at load time so older clients keep loading the marketplace), flags a
# non-object `relevance`, and REJECTS a `signals.hosts` entry carrying a scheme,
# a port, or a path — CPV mirrors that behaviour exactly.
#
# SEVERITY (load-bearing — do NOT promote these to MINOR):
# the docs ENUMERATE what `claude plugin validate` rejects (the three items
# above). A documented per-signal MAXIMUM is NOT among them, so Claude Code
# loads a marketplace that overruns one. A MINOR blocks `--strict`, so emitting
# MINOR here would make CPV BLOCK a publish that Claude Code accepts — inventing
# a gate the spec does not have, which is exactly the false-positive class CPV
# exists to eliminate. Limit overruns are therefore a NON-BLOCKING WARNING:
# still visible, never a publish blocker. (Same call as RC-TEST-COVERAGE.)
# ─────────────────────────────────────────────────────────────────────────────
_KNOWN_RELEVANCE_FIELDS: frozenset[str] = frozenset({"topic", "signals"})
_KNOWN_RELEVANCE_SIGNAL_FIELDS: frozenset[str] = frozenset({"cwd", "cli", "hosts", "filesRead", "manifestDeps"})

# Max characters for `relevance.topic`.
_RELEVANCE_TOPIC_MAX_LEN = 64

# signal name → (max entries in the array, max chars per entry).
# For `manifestDeps` the per-entry cap applies to EACH of its `file`/`pattern`
# regex source strings.
_RELEVANCE_SIGNAL_LIMITS: dict[str, tuple[int, int]] = {
    "cwd": (10, 256),
    "cli": (10, 64),
    "hosts": (20, 128),
    "filesRead": (10, 256),
    "manifestDeps": (10, 256),
}

# A `hosts` entry must be a BARE lowercase hostname: no scheme ("https://"), no
# port (":443"), no path ("/v1"). Checking for the three offending characters is
# exact — "://" implies both ":" and "/", so the ":" and "/" tests subsume it,
# but each is reported by name so the message can say WHICH part is illegal.
_RELEVANCE_HOST_ILLEGAL_PARTS: tuple[tuple[str, str], ...] = (
    ("://", "a scheme"),
    ("/", "a path"),
    (":", "a port"),
)


def _validate_relevance_manifest_dep(
    entry: Any,
    idx: int,
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Shape-check one `relevance.signals.manifestDeps` element.

    Each element is an object {"file": <regex str>, "pattern": <regex str>};
    both keys are required and each source string is capped at 256 chars.
    """
    results: list[ValidationResult] = []
    where = f"relevance.signals.manifestDeps[{idx}]"
    if not isinstance(entry, dict):
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' {where} must be an "
                    f'object {{"file": <regex>, "pattern": <regex>}}, got {type(entry).__name__}'
                ),
                file=json_path,
                suggestion=f'Replace {where} with {{"file": "package.json", "pattern": "react"}}.',
            )
        )
        return results

    # Unknown keys INSIDE a manifestDeps entry warn too, for the same reason they
    # do one level up: a typo'd sibling of file/pattern is silently ignored at
    # load time, and staying silent about it is how an author's intent is lost.
    for key in sorted(entry.keys()):
        if key not in ("file", "pattern"):
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-UNKNOWN] entry '{plugin_id}' {where} has unknown key "
                        f"'{key}'. A manifestDeps entry carries only 'file' and 'pattern'."
                    ),
                    file=json_path,
                    suggestion=f"Remove the '{key}' key from {where}.",
                )
            )

    _, max_len = _RELEVANCE_SIGNAL_LIMITS["manifestDeps"]
    for key in ("file", "pattern"):
        value = entry.get(key)
        if value is None:
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' {where} is missing "
                        f"the required '{key}' field (a JS RegExp source string)"
                    ),
                    file=json_path,
                    suggestion=f"Add a '{key}' regex string to {where}.",
                )
            )
        elif not isinstance(value, str):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' {where}.{key} must be "
                        f"a regex source string, got {type(value).__name__}"
                    ),
                    file=json_path,
                    suggestion=f"Quote the {where}.{key} value as a JS RegExp source string.",
                )
            )
        elif len(value) > max_len:
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-LIMIT] entry '{plugin_id}' {where}.{key} is "
                        f"{len(value)} chars, exceeding the documented {max_len}-char limit"
                    ),
                    file=json_path,
                    suggestion=f"Shorten the {where}.{key} regex to at most {max_len} chars.",
                )
            )
    return results


def _validate_relevance_signal_array(
    signal: str,
    value: Any,
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Shape-check one KNOWN `relevance.signals.<signal>` array and its entries."""
    results: list[ValidationResult] = []
    where = f"relevance.signals.{signal}"
    if not isinstance(value, list):
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' {where} must be an array, got {type(value).__name__}"
                ),
                file=json_path,
                suggestion=f"Wrap the {where} value in an array, e.g. {where}: [...].",
            )
        )
        return results

    max_entries, max_len = _RELEVANCE_SIGNAL_LIMITS[signal]
    if len(value) > max_entries:
        results.append(
            ValidationResult(
                level="WARNING",
                category="plugin",
                message=(
                    f"[RC-MKPL-RELEVANCE-LIMIT] entry '{plugin_id}' {where} has {len(value)} "
                    f"entries, exceeding the documented maximum of {max_entries}"
                ),
                file=json_path,
                suggestion=f"Keep at most {max_entries} entries in {where}.",
            )
        )

    for idx, item in enumerate(value):
        if signal == "manifestDeps":
            results.extend(_validate_relevance_manifest_dep(item, idx, plugin_id, json_path))
            continue

        if not isinstance(item, str):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' {where}[{idx}] must be a "
                        f"string, got {type(item).__name__}"
                    ),
                    file=json_path,
                    suggestion=f"Replace {where}[{idx}] with a string value.",
                )
            )
            continue

        if len(item) > max_len:
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-LIMIT] entry '{plugin_id}' {where}[{idx}] "
                        f"'{item}' is {len(item)} chars, exceeding the documented "
                        f"{max_len}-char limit"
                    ),
                    file=json_path,
                    suggestion=f"Shorten {where}[{idx}] to at most {max_len} chars.",
                )
            )

        if signal == "hosts":
            illegal = [label for part, label in _RELEVANCE_HOST_ILLEGAL_PARTS if part in item]
            if illegal:
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="plugin",
                        message=(
                            f"[RC-MKPL-RELEVANCE-HOST] entry '{plugin_id}' {where}[{idx}] "
                            f"'{item}' must be a bare hostname but includes {illegal[0]}. "
                            "Claude Code rejects a hosts entry carrying a scheme, a port, "
                            "or a path."
                        ),
                        file=json_path,
                        suggestion=(
                            f"Use the bare lowercase hostname in {where}[{idx}] "
                            '(e.g. "api.stripe.com", not "https://api.stripe.com/v1").'
                        ),
                    )
                )

    return results


def _relevance_not_suggestible(
    reason: str,
    plugin_id: str,
    json_path: str,
) -> ValidationResult:
    """The entry carries a `relevance` block that can never produce a suggestion.

    Its own code (RC-MKPL-RELEVANCE-NO-SIGNALS) rather than -UNKNOWN: this is a
    statement about the block being INERT, not about an unrecognised key, and
    conflating the two under one code makes the findings impossible to filter or
    triage apart. Advisory only — a suggestion-less `relevance` block is valid,
    just pointless.
    """
    return ValidationResult(
        level="WARNING",
        category="plugin",
        message=(
            f"[RC-MKPL-RELEVANCE-NO-SIGNALS] entry '{plugin_id}' relevance {reason}, so the plugin "
            "can never be suggested. At least one signal "
            f"({sorted(_KNOWN_RELEVANCE_SIGNAL_FIELDS)}) is needed to make it suggestible."
        ),
        file=json_path,
        suggestion=('Add e.g. "signals": {"cli": ["terraform"], "filesRead": ["**/*.tf"]}.'),
    )


def validate_relevance_block(
    relevance: Any,
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Validate a marketplace entry's optional `relevance` block (v2.1.152).

    Mirrors `claude plugin validate`: unknown keys under `relevance` and
    `relevance.signals` are WARNINGs (ignored at load time), type violations are
    MAJOR, a `hosts` entry with a scheme/port/path is MAJOR, and a documented
    count/length limit overrun is MINOR. A missing/empty `signals` object means
    the plugin can never be suggested — advisory WARNING, never an error.
    """
    results: list[ValidationResult] = []

    if not isinstance(relevance, dict):
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' 'relevance' must be an "
                    f"object with optional 'topic' and 'signals' keys, got {type(relevance).__name__}"
                ),
                file=json_path,
                suggestion=('Use the documented shape: "relevance": {"topic": "Terraform", "signals": {...}}.'),
            )
        )
        return results

    for key in sorted(relevance.keys()):
        if key not in _KNOWN_RELEVANCE_FIELDS:
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-UNKNOWN] entry '{plugin_id}' relevance has unknown "
                        f"key '{key}'. Unknown fields under 'relevance' are ignored at load time; "
                        f"known keys: {sorted(_KNOWN_RELEVANCE_FIELDS)}."
                    ),
                    file=json_path,
                    suggestion=f"Remove the '{key}' key from 'relevance', or move it under 'signals'.",
                )
            )

    topic = relevance.get("topic")
    if topic is not None:
        if not isinstance(topic, str):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' relevance.topic must be a "
                        f"string, got {type(topic).__name__}"
                    ),
                    file=json_path,
                    suggestion='Set relevance.topic to a short string, e.g. "Terraform".',
                )
            )
        elif len(topic) > _RELEVANCE_TOPIC_MAX_LEN:
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-LIMIT] entry '{plugin_id}' relevance.topic is "
                        f"{len(topic)} chars, exceeding the documented "
                        f"{_RELEVANCE_TOPIC_MAX_LEN}-char limit"
                    ),
                    file=json_path,
                    suggestion=f"Shorten relevance.topic to at most {_RELEVANCE_TOPIC_MAX_LEN} chars.",
                )
            )

    # NOTE: test membership, not `.get()`. An explicit `"signals": null` must
    # reach the isinstance check below and raise a MAJOR ("must be an object,
    # got NoneType"); `.get()` would collapse null into the missing-key branch
    # and silently downgrade that to a WARNING.
    if "signals" not in relevance:
        results.append(_relevance_not_suggestible("has no 'signals' object", plugin_id, json_path))
        return results

    signals = relevance["signals"]
    if not isinstance(signals, dict):
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"[RC-MKPL-RELEVANCE-TYPE] entry '{plugin_id}' relevance.signals must be an "
                    f"object, got {type(signals).__name__}"
                ),
                file=json_path,
                suggestion=('Use the documented shape: "signals": {"cli": ["terraform"]}.'),
            )
        )
        return results

    known_signal_count = 0
    for signal in sorted(signals.keys()):
        if signal not in _KNOWN_RELEVANCE_SIGNAL_FIELDS:
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-RELEVANCE-UNKNOWN] entry '{plugin_id}' relevance.signals has "
                        f"unknown key '{signal}'. Unknown fields under 'relevance.signals' are "
                        f"ignored at load time; known signals: {sorted(_KNOWN_RELEVANCE_SIGNAL_FIELDS)}."
                    ),
                    file=json_path,
                    suggestion=f"Remove the '{signal}' key from relevance.signals.",
                )
            )
            continue
        known_signal_count += 1
        results.extend(_validate_relevance_signal_array(signal, signals[signal], plugin_id, json_path))

    # Zero KNOWN signals means the plugin can never be suggested — whether the
    # object is empty OR carries only unknown (load-time-ignored) keys. The
    # latter was previously silent: every unknown key warned individually, but
    # nothing said the block as a whole is inert.
    if known_signal_count == 0:
        reason = "declares an empty 'signals' object" if not signals else "declares no KNOWN signal"
        results.append(_relevance_not_suggestible(reason, plugin_id, json_path))

    return results


def validate_plugin_entry(
    plugin: dict[str, Any],
    index: int,
    marketplace_dir: Path,
    json_path: str,
) -> list[ValidationResult]:
    """Validate a single plugin entry in the marketplace."""
    results: list[ValidationResult] = []
    plugin_id = plugin.get("name", f"plugins[{index}]")

    # Check required fields
    for field_name in REQUIRED_PLUGIN_FIELDS:
        if field_name not in plugin:
            results.append(
                ValidationResult(
                    level="CRITICAL",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' missing required field: {field_name}",
                    file=json_path,
                )
            )

    # Validate name format (uniform naming rules)
    name = plugin.get("name")
    if isinstance(name, str) and name:
        if len(name) > MAX_NAME_LENGTH:
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=f"Plugin name '{name}' exceeds {MAX_NAME_LENGTH} chars ({len(name)})",
                    file=json_path,
                )
            )
        # NAME_PATTERN already rejects a trailing hyphen (every '-' must be
        # followed by [a-z0-9]+), so the former `elif name[-1] == "-"` branch
        # below was unreachable dead code and was removed (audit LOW).
        if not NAME_PATTERN.match(name):
            results.append(
                ValidationResult(
                    level="CRITICAL",
                    category="plugin",
                    message=f"Plugin name '{name}' does not match naming pattern (lowercase, hyphens, must start with a letter or digit, no trailing hyphen)",
                    file=json_path,
                    suggestion="Use format: my-plugin-name",
                )
            )

    # Validate version if present
    version = plugin.get("version")
    if version is not None:
        if not isinstance(version, str):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' version must be a string",
                    file=json_path,
                )
            )
        elif not SEMVER_PATTERN.match(version):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' version '{version}' should follow semver format",
                    file=json_path,
                    suggestion="Use format: X.Y.Z (e.g., 1.0.0)",
                )
            )

    # Validate source configuration
    source = plugin.get("source")
    if source is not None:
        results.extend(validate_plugin_source(plugin, plugin_id, marketplace_dir, json_path))

    # Version duplication across manifests (plugin-marketplaces.md:696-698) —
    # the plugin manifest always wins silently when both marketplace.json and
    # plugin.json declare a version, so drift is a real risk.
    if isinstance(version, str):
        results.extend(_validate_version_consistency(plugin, plugin_id, version, marketplace_dir, json_path))

    # Validate local path if present
    local_path = plugin.get("path")
    if local_path is not None:
        results.extend(validate_local_path(local_path, plugin_id, marketplace_dir, json_path))

    # Validate repository URL if present
    repository = plugin.get("repository")
    if repository is not None:
        results.extend(validate_repository_url(repository, plugin_id, json_path))

    # Validate the optional `relevance` block (v2.1.152 — plugin suggestion
    # signals). Absent `relevance` is the overwhelmingly common case and is
    # completely unaffected.
    if "relevance" in plugin:
        results.extend(validate_relevance_block(plugin["relevance"], plugin_id, json_path))

    # v2.81.0 (TRDD-c0ee9543, Phase A) — strict allowlist enforcement.
    # Replaces the prior INFO-level unknown-field branch: `claude plugin
    # validate` REJECTS unknown fields (this is what bit the
    # ai-maestro-visual-communicator-plugin install on 2026-05-11), so CPV
    # must surface them at MAJOR severity with a stable RC-MKPL-* code that
    # the fixer skill can route on.
    results.extend(_validate_known_entry_fields(plugin, plugin_id, json_path))
    results.extend(_validate_known_source_subfields(plugin, plugin_id, json_path))
    results.extend(_validate_archive_source(plugin, plugin_id, json_path))
    results.extend(_validate_command_source(plugin, plugin_id, json_path))
    results.extend(_validate_headers_helper(plugin, plugin_id, json_path))
    results.extend(_validate_entry_headers(plugin, plugin_id, json_path))
    results.extend(validate_component_path_traversal(plugin, plugin_id, marketplace_dir, json_path))

    # Validate tags if present
    tags = plugin.get("tags")
    if tags is not None:
        if not isinstance(tags, list):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' tags must be an array",
                    file=json_path,
                )
            )
        elif not all(isinstance(t, str) for t in tags):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' tags must be strings",
                    file=json_path,
                )
            )

    # Validate dependencies if present. A marketplace plugin-entry's
    # `dependencies` field MIRRORS the plugin.json schema (GAP-6 policy,
    # plugin-marketplaces.md:180-181), so each element is validated by the
    # SHARED SSOT helper — the SAME schema validate_plugin uses (issue #106).
    # Before this, the marketplace validator rejected the object form
    # `{name, version}` that validate_plugin advises, a direct contradiction.
    # The object form is now accepted; a malformed element is still MAJOR; a
    # bare unversioned string still WARNs (schema consistency).
    deps = plugin.get("dependencies")
    if deps is not None:
        if not isinstance(deps, list):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' dependencies must be an array",
                    file=json_path,
                )
            )
        else:
            for i, dep in enumerate(deps):
                for level, message in validate_dependency_element(i, dep):
                    results.append(
                        ValidationResult(
                            level=level,
                            category="plugin",
                            message=message,
                            file=json_path,
                        )
                    )

    # Validate author structure (spec: object with name required, email optional)
    author = plugin.get("author")
    if author is not None:
        if not isinstance(author, dict):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' author must be an object with 'name' field, got {type(author).__name__}",
                    file=json_path,
                )
            )
        else:
            if "name" not in author:
                results.append(
                    ValidationResult(
                        level="MINOR",
                        category="plugin",
                        message=f"Plugin '{plugin_id}' author object missing required 'name' field",
                        file=json_path,
                    )
                )
            # v2.22.3 — GAP-13: author.url is documented at plugins-reference.md:352.
            # Accept only strings beginning with http://, https://, or git://.
            author_url = author.get("url")
            if author_url is not None:
                if not isinstance(author_url, str):
                    results.append(
                        ValidationResult(
                            level="MINOR",
                            category="plugin",
                            message=(
                                f"Plugin '{plugin_id}' author.url must be a string, got {type(author_url).__name__}"
                            ),
                            file=json_path,
                        )
                    )
                elif not (
                    author_url.startswith("http://")
                    or author_url.startswith("https://")
                    or author_url.startswith("git://")
                ):
                    results.append(
                        ValidationResult(
                            level="MINOR",
                            category="plugin",
                            message=(
                                f"Plugin '{plugin_id}' author.url '{author_url}' must start with "
                                "http://, https://, or git:// (plugins-reference.md:352)"
                            ),
                            file=json_path,
                        )
                    )

    # Validate strict field type (spec: boolean, default true)
    strict = plugin.get("strict")
    if strict is not None and not isinstance(strict, bool):
        results.append(
            ValidationResult(
                level="MINOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' strict must be a boolean, got {type(strict).__name__}",
                file=json_path,
            )
        )

    # v2.22.3 — GAP-25: when `strict: false` is declared on a local/Layout-B
    # plugin entry, plugin-marketplaces.md:464-476 requires that the nested
    # plugin MUST NOT also ship a plugin.json with component fields. Doing so
    # produces the runtime error *"Plugin ... has conflicting manifests"* at
    # install time. Detect this at validate time so authors don't ship a dead
    # marketplace. Remote sources (github/npm/url) are unverifiable here, so
    # the check is scoped to local plugin roots where we can read plugin.json.
    if strict is False:
        nested_root = _resolve_local_plugin_root(plugin, marketplace_dir)
        if nested_root is not None and nested_root.is_dir():
            for candidate in (
                nested_root / ".claude-plugin" / "plugin.json",
                nested_root / "plugin.json",
            ):
                if not candidate.is_file():
                    continue
                try:
                    manifest = json.loads(candidate.read_text(encoding="utf-8"))
                except (json.JSONDecodeError, OSError):
                    break
                if not isinstance(manifest, dict):
                    break
                # Only "component" fields matter — the runtime conflict is on
                # commands/agents/skills/hooks/mcpServers/lspServers/outputStyles
                # (everything else in plugin.json is metadata that co-exists fine).
                component_keys = {
                    "commands",
                    "agents",
                    "skills",
                    "hooks",
                    "mcpServers",
                    "lspServers",
                    "outputStyles",
                }
                present = sorted(set(manifest.keys()) & component_keys)
                if present:
                    results.append(
                        ValidationResult(
                            level="MAJOR",
                            category="plugin",
                            message=(
                                f"Plugin '{plugin_id}' has strict:false but nested plugin.json declares "
                                f"component(s): {', '.join(present)}. Per plugin-marketplaces.md:464-476 "
                                "strict:false means the marketplace entry is authoritative; the runtime error "
                                "'Plugin ... has conflicting manifests' will fire at install time."
                            ),
                            file=str(candidate),
                            suggestion=(
                                "Either remove the component fields from the nested plugin.json, "
                                "delete the plugin.json entirely, or drop `strict: false` from the marketplace entry"
                            ),
                        )
                    )
                break

    # Validate keywords type (spec: array of strings)
    keywords = plugin.get("keywords")
    if keywords is not None:
        if not isinstance(keywords, list):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' keywords must be an array",
                    file=json_path,
                )
            )
        elif not all(isinstance(k, str) for k in keywords):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' keywords must be strings",
                    file=json_path,
                )
            )

    # Validate string-typed optional fields
    for field_name in ("description", "homepage", "license", "category"):
        val = plugin.get(field_name)
        if val is not None and not isinstance(val, str):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' {field_name} must be a string, got {type(val).__name__}",
                    file=json_path,
                )
            )

    # Validate component config field types (spec: string|array for commands/agents, string|object for hooks/mcpServers/lspServers)
    for field_name in ("commands", "agents"):
        val = plugin.get(field_name)
        if val is not None and not isinstance(val, (str, list)):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' {field_name} must be a string or array, got {type(val).__name__}",
                    file=json_path,
                )
            )
    for field_name in ("hooks", "mcpServers", "lspServers"):
        val = plugin.get(field_name)
        if val is not None and not isinstance(val, (str, dict)):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' {field_name} must be a string or object, got {type(val).__name__}",
                    file=json_path,
                )
            )

    # v2.22.3 — GAP-28/101: validate userConfig and channels[].userConfig.
    # Per CPV Issue #9, Claude Code runtime REQUIRES `title` even though the
    # spec at plugins-reference.md:414-435 only documents description/sensitive.
    # Valid `type` values: string, boolean, select, number, integer.
    user_config = plugin.get("userConfig")
    if user_config is not None:
        results.extend(_validate_marketplace_userconfig(user_config, plugin_id, json_path, context="userConfig"))

    channels = plugin.get("channels")
    if channels is not None:
        if not isinstance(channels, list):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' channels must be an array, got {type(channels).__name__}",
                    file=json_path,
                )
            )
        else:
            for idx, channel in enumerate(channels):
                if not isinstance(channel, dict):
                    results.append(
                        ValidationResult(
                            level="MINOR",
                            category="plugin",
                            message=(
                                f"Plugin '{plugin_id}' channels[{idx}] must be an object, got {type(channel).__name__}"
                            ),
                            file=json_path,
                        )
                    )
                    continue
                channel_user_config = channel.get("userConfig")
                if channel_user_config is not None:
                    results.extend(
                        _validate_marketplace_userconfig(
                            channel_user_config,
                            plugin_id,
                            json_path,
                            context=f"channels[{idx}].userConfig",
                        )
                    )

    return results


# Valid `type` values for userConfig entries per plugins-reference.md runtime schema
# (empirically verified via CPV Issue #9 — the spec text itself is under-documented).
_MARKETPLACE_USERCONFIG_VALID_TYPES = frozenset({"string", "boolean", "select", "number", "integer"})


def _validate_marketplace_userconfig(
    user_config: Any,
    plugin_id: str,
    json_path: str,
    *,
    context: str,
) -> list[ValidationResult]:
    """Validate a userConfig dict (top-level or per-channel).

    v2.22.3 — GAP-28/101. `context` is the field path used in messages
    (e.g. 'userConfig' or 'channels[0].userConfig'). Same validation applies
    to both because CPV Issue #9 confirmed the runtime schema is identical.
    """
    results: list[ValidationResult] = []
    if not isinstance(user_config, dict):
        results.append(
            ValidationResult(
                level="MINOR",
                category="plugin",
                message=(
                    f"Plugin '{plugin_id}' {context} must be an object mapping keys to entries, "
                    f"got {type(user_config).__name__}"
                ),
                file=json_path,
            )
        )
        return results

    for key, entry in user_config.items():
        entry_ctx = f"{context}.{key}"
        if not isinstance(entry, dict):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=(f"Plugin '{plugin_id}' {entry_ctx} must be an object, got {type(entry).__name__}"),
                    file=json_path,
                )
            )
            continue
        # `title` is runtime-required (CPV Issue #9) even though the spec
        # at plugins-reference.md:414-435 omits it.
        if "title" not in entry:
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=(
                        f"Plugin '{plugin_id}' {entry_ctx} missing required 'title' field "
                        "(Claude Code runtime rejects userConfig without title; CPV Issue #9)"
                    ),
                    file=json_path,
                )
            )
        elif not isinstance(entry["title"], str):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=(
                        f"Plugin '{plugin_id}' {entry_ctx}.title must be a string, got {type(entry['title']).__name__}"
                    ),
                    file=json_path,
                )
            )
        # `type` is optional. When provided, it must be one of the runtime-supported set.
        entry_type = entry.get("type")
        if entry_type is not None:
            if not isinstance(entry_type, str):
                results.append(
                    ValidationResult(
                        level="MINOR",
                        category="plugin",
                        message=(
                            f"Plugin '{plugin_id}' {entry_ctx}.type must be a string, got {type(entry_type).__name__}"
                        ),
                        file=json_path,
                    )
                )
            elif entry_type not in _MARKETPLACE_USERCONFIG_VALID_TYPES:
                results.append(
                    ValidationResult(
                        level="MINOR",
                        category="plugin",
                        message=(
                            f"Plugin '{plugin_id}' {entry_ctx}.type '{entry_type}' is not a recognized "
                            f"userConfig type (valid: {', '.join(sorted(_MARKETPLACE_USERCONFIG_VALID_TYPES))})"
                        ),
                        file=json_path,
                    )
                )
        # `description` and `sensitive` are documented — type-check only.
        if "description" in entry and not isinstance(entry["description"], str):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' {entry_ctx}.description must be a string",
                    file=json_path,
                )
            )
        if "sensitive" in entry and not isinstance(entry["sensitive"], bool):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' {entry_ctx}.sensitive must be a boolean",
                    file=json_path,
                )
            )
    return results


# m10 — memo for the pluginRoot prefix, keyed on (resolved marketplace.json
# path, mtime_ns). `_read_marketplace_plugin_root` is called once per relative
# plugin-source resolution; for a 30-entry Layout-B marketplace that was 30+
# full read+json.loads of the SAME constant file. The mtime component keeps the
# memo correct across a mutate-then-revalidate of the same dir in one process
# (a naive process-lifetime cache would return a stale pluginRoot in tests).
_PLUGIN_ROOT_CACHE: dict[tuple[str, int], str] = {}


def _read_marketplace_plugin_root(marketplace_dir: Path) -> str:
    """Return the marketplace.json `metadata.pluginRoot` prefix (or empty string).

    Per plugin-marketplaces.md:176 `metadata.pluginRoot` is a base directory
    that is *prepended* to relative plugin source paths at load time. A user
    who writes `{metadata: {pluginRoot: "./plugins"}, plugins: [{source: "formatter"}]}`
    is asking Claude Code to resolve `formatter` as `./plugins/formatter`.

    v2.22.3 — GAP-34: CPV previously only type-checked pluginRoot but never
    *used* it when resolving per-plugin relative paths, which caused spurious
    MAJORs for marketplaces that relied on this prefix. Load the value here
    so downstream resolvers can apply it uniformly.

    The result is memoized per (path, mtime) so repeated resolutions within one
    validation run do not re-read and re-parse the same file (m10).
    """
    for candidate in (
        marketplace_dir / "marketplace.json",
        marketplace_dir / ".claude-plugin" / "marketplace.json",
    ):
        if not candidate.is_file():
            continue
        try:
            stat = candidate.stat()
        except OSError:
            continue
        cache_key = (str(candidate), stat.st_mtime_ns)
        cached = _PLUGIN_ROOT_CACHE.get(cache_key)
        if cached is not None:
            return cached
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return ""
        root_value = ""
        if isinstance(data, dict):
            metadata = data.get("metadata")
            if isinstance(metadata, dict):
                root = metadata.get("pluginRoot")
                if isinstance(root, str):
                    root_value = root
        _PLUGIN_ROOT_CACHE[cache_key] = root_value
        return root_value
    return ""


def _apply_plugin_root(marketplace_dir: Path, relative: str) -> Path:
    """Prepend `metadata.pluginRoot` to a relative plugin source path (GAP-34).

    `relative` may be a bare name (`formatter`), a `./` path (`./formatter`),
    or a multi-segment path (`subdir/formatter`). All forms are normalised
    before joining under `marketplace_dir / pluginRoot`.
    """
    prefix = _read_marketplace_plugin_root(marketplace_dir).strip()
    tail = relative.removeprefix("./") if relative.startswith("./") else relative
    if not prefix:
        return marketplace_dir / tail
    prefix_clean = prefix.removeprefix("./").rstrip("/")
    if not prefix_clean:
        return marketplace_dir / tail
    return marketplace_dir / prefix_clean / tail


def _resolve_local_plugin_root(
    plugin: dict[str, Any],
    marketplace_dir: Path,
) -> Path | None:
    """Return the on-disk plugin root for a marketplace entry if it is a local source, else None.

    Handles three shapes per plugin-marketplaces.md:
    - `source: "./path"` (relative string shorthand) → Layout B nested plugin
    - `source: {"source": "directory", "path": "./path"}` (dict directory source)
    - `path: "some-dir"` (legacy/explicit local path field alongside remote source)

    Returns None for remote sources (github, url, npm, git, git-subdir, file)
    so callers can distinguish "unreachable at validate-time" from "disk-local".

    v2.22.3 — GAP-34: applies `metadata.pluginRoot` prefix when resolving
    relative-string and `directory`-type sources, matching runtime behaviour.
    """
    source = plugin.get("source")
    # String shorthand: "./foo" — applies pluginRoot prefix per GAP-34.
    if isinstance(source, str) and source.startswith("./") and not path_has_traversal(source):
        return _apply_plugin_root(marketplace_dir, source)
    # Dict form with "directory" source type
    if isinstance(source, dict):
        source_type = source.get("source")
        if source_type == "directory":
            path_val = source.get("path")
            if isinstance(path_val, str) and not path_val.startswith("/") and not path_has_traversal(path_val):
                return _apply_plugin_root(marketplace_dir, path_val)
    # Legacy `path` field
    local_path = plugin.get("path")
    if isinstance(local_path, str) and not local_path.startswith("/") and not path_has_traversal(local_path):
        return _apply_plugin_root(marketplace_dir, local_path)
    return None


# CC v2.1.251 — a marketplace entry's per-plugin component path field
# (commands/agents/skills/hooks) that resolves OUTSIDE the plugin's own
# directory is rejected by Claude Code as path-traversal. Only checkable for
# a LOCAL source (the plugin directory is on disk at validate-time); a remote
# source (github/url/npm/git/git-subdir) resolves its component paths only
# after install, so this is skipped there — the installer itself performs the
# real traversal rejection at that point.
_COMPONENT_PATH_FIELDS_FOR_TRAVERSAL_CHECK = ("commands", "agents", "skills", "hooks")


def _iter_component_path_strings(plugin: dict[str, Any], field_name: str) -> list[str]:
    """Return every string path in a commands/agents/skills/hooks field.

    Per plugins-reference.md the spec shape is string|array for
    commands/agents and string|object for hooks — an object entry is an
    INLINE config (not a filesystem path) and is skipped here.
    """
    val = plugin.get(field_name)
    if isinstance(val, str):
        return [val]
    if isinstance(val, list):
        return [v for v in val if isinstance(v, str)]
    return []


def validate_component_path_traversal(
    plugin: dict[str, Any],
    plugin_id: str,
    marketplace_dir: Path,
    json_path: str,
) -> list[ValidationResult]:
    """CC v2.1.251 — reject a component path field that escapes the plugin dir.

    Resolves each ``commands``/``agents``/``skills``/``hooks`` string path
    against the entry's on-disk local plugin directory and flags CRITICAL
    when the resolved path lands outside it (absolute path, ``..``
    traversal, or a symlink whose target escapes).
    """
    results: list[ValidationResult] = []
    plugin_root = _resolve_local_plugin_root(plugin, marketplace_dir)
    if plugin_root is None:
        return results
    try:
        plugin_root_resolved = plugin_root.resolve()
    except OSError:
        return results

    for field_name in _COMPONENT_PATH_FIELDS_FOR_TRAVERSAL_CHECK:
        for raw in _iter_component_path_strings(plugin, field_name):
            if not raw:
                continue
            if raw.startswith("/"):
                results.append(
                    ValidationResult(
                        level="CRITICAL",
                        category="plugin",
                        message=(
                            f"Plugin '{plugin_id}' {field_name} path '{raw}' is absolute — "
                            "Claude Code v2.1.251+ rejects a component path resolving outside "
                            "the plugin directory as path-traversal."
                        ),
                        file=json_path,
                        suggestion=f"Use a path relative to the plugin root, e.g. './{Path(raw).name}'",
                    )
                )
                continue
            entry_path = plugin_root / raw
            try:
                candidate_resolved = entry_path.resolve()
            except OSError:
                continue
            try:
                candidate_resolved.relative_to(plugin_root_resolved)
            except ValueError:
                results.append(
                    ValidationResult(
                        level="CRITICAL",
                        category="plugin",
                        message=(
                            f"Plugin '{plugin_id}' {field_name} path '{raw}' resolves outside the "
                            f"plugin directory ({candidate_resolved}) — Claude Code v2.1.251+ "
                            "rejects this as path-traversal."
                        ),
                        file=json_path,
                        suggestion="Keep component paths inside the plugin directory (no '..' segments, no symlink escape)",
                    )
                )
                continue
            # A resolved-in-tree candidate may still be a symlink whose
            # target escapes the plugin — check the symlink itself, not just
            # where a fully-resolved path lands.
            if entry_path.is_symlink():
                try:
                    entry_path.resolve().relative_to(plugin_root_resolved)
                except (OSError, ValueError):
                    results.append(
                        ValidationResult(
                            level="CRITICAL",
                            category="plugin",
                            message=(
                                f"Plugin '{plugin_id}' {field_name} path '{raw}' is a symlink "
                                "escaping the plugin directory — Claude Code v2.1.251+ rejects "
                                "this as path-traversal."
                            ),
                            file=json_path,
                            suggestion="Replace the symlink with a real file/directory inside the plugin",
                        )
                    )
    return results


def _read_plugin_json_version(plugin_root: Path) -> tuple[str | None, Path | None]:
    """Read the `version` field from a plugin's plugin.json.

    Tries `.claude-plugin/plugin.json` first, then the legacy root `plugin.json`.
    Returns (version, path) where version is None if the file is missing or the
    field is missing/non-string; path is the file that was consulted (for error
    messages) or None if no candidate existed on disk.

    Does NOT raise on bad JSON — missing/unreadable files produce (None, path)
    so callers can treat them as "nothing to compare against".
    """
    candidates = (
        plugin_root / ".claude-plugin" / "plugin.json",
        plugin_root / "plugin.json",
    )
    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            data = json.loads(candidate.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return None, candidate
        if isinstance(data, dict):
            v = data.get("version")
            if isinstance(v, str):
                return v, candidate
        return None, candidate
    return None, None


def _validate_version_consistency(
    plugin: dict[str, Any],
    plugin_id: str,
    entry_version: str,
    marketplace_dir: Path,
    json_path: str,
) -> list[ValidationResult]:
    """Warn when version is declared both in marketplace.json and plugin.json.

    Per plugin-marketplaces.md:696-698, the plugin manifest always wins silently
    so the marketplace version can be ignored and drift becomes invisible.

    - Remote sources (github/url/npm/git/git-subdir/file): INFO fallback because
      CPV cannot fetch the plugin.json at validate-time.
    - Local sources (relative path, directory, legacy `path` field): read the
      on-disk plugin.json and compare:
        * versions match → NIT (stylistic reminder, prefer one source of truth)
        * versions differ → MINOR (explicit drift warning)
        * plugin.json missing or lacks a version field → silent (nothing to compare)
    """
    plugin_root = _resolve_local_plugin_root(plugin, marketplace_dir)
    if plugin_root is None:
        # Remote source — cannot reach plugin.json during validation.
        return [
            ValidationResult(
                level="INFO",
                category="plugin",
                message=(
                    f"Plugin '{plugin_id}' declares version='{entry_version}' in marketplace.json and has a "
                    "remote source — cannot verify version consistency at this remote source; the plugin "
                    "manifest always wins silently (plugin-marketplaces.md:696-698)"
                ),
                file=json_path,
                suggestion=(
                    "Prefer to declare the version in only one place (the plugin.json manifest) per "
                    "plugin-marketplaces.md:696"
                ),
            )
        ]

    manifest_version, manifest_path = _read_plugin_json_version(plugin_root)
    if manifest_version is None:
        # No plugin.json on disk, or no version field in it — nothing to compare.
        return []

    manifest_rel = str(manifest_path) if manifest_path is not None else str(plugin_root)
    if manifest_version == entry_version:
        return [
            ValidationResult(
                level="NIT",
                category="plugin",
                message=(
                    f"Plugin '{plugin_id}' declares version='{entry_version}' in both marketplace.json and "
                    f"plugin.json at {manifest_rel}. Prefer to set version in only one place per "
                    "plugin-marketplaces.md:696."
                ),
                file=json_path,
                suggestion="Remove the marketplace.json version and keep plugin.json as the single source of truth",
            )
        ]
    return [
        ValidationResult(
            level="MINOR",
            category="plugin",
            message=(
                f"Plugin '{plugin_id}': marketplace entry declares version='{entry_version}' while "
                f"plugin.json at {manifest_rel} declares version='{manifest_version}'. "
                "The plugin manifest wins silently (plugin-marketplaces.md:696-698)."
            ),
            file=json_path,
            suggestion="Remove the marketplace.json version or align it with plugin.json",
        )
    ]


def _validate_nested_plugin(
    nested_root: Path,
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Recursively run validate_plugin.py on a Layout-B nested plugin.

    Invokes validate_plugin.py as a subprocess (--json) and re-emits each
    finding as a marketplace-level ValidationResult prefixed with the nested
    plugin ID so the user knows which nested plugin the finding came from.

    The subprocess approach avoids brittle cross-module imports and also
    isolates any sys.exit() calls inside the plugin validator.
    """
    # n2 — self-reference guard. A `directory` source with path "." resolves to
    # the marketplace root itself. Running validate_plugin.py on a marketplace
    # root (which has marketplace.json but no plugin.json) would validate the
    # whole marketplace tree as if it were a single plugin — bounded, never an
    # infinite loop (validate_plugin.py does not call back into marketplace
    # validation), but pointless and noisy. Skip it explicitly.
    resolved_root = nested_root.resolve()
    has_plugin_manifest = (resolved_root / ".claude-plugin" / "plugin.json").is_file() or (
        resolved_root / "plugin.json"
    ).is_file()
    has_marketplace_manifest = (resolved_root / "marketplace.json").is_file() or (
        resolved_root / ".claude-plugin" / "marketplace.json"
    ).is_file()
    if has_marketplace_manifest and not has_plugin_manifest:
        return [
            ValidationResult(
                level="INFO",
                category="plugin",
                message=(
                    f"Nested plugin '{plugin_id}' resolves to a marketplace root "
                    f"({resolved_root}) with no plugin.json — skipping self-referential "
                    "recursive validation"
                ),
                file=json_path,
                suggestion="Point the source at a plugin subfolder, not the marketplace root",
            )
        ]

    scripts_dir = Path(__file__).resolve().parent
    validator = scripts_dir / "validate_plugin.py"
    if not validator.exists():
        return []

    try:
        proc = subprocess.run(
            # TRDD-AQDK6633 / TRDD-HD4ANIV5 WHY: the distrust mark lives in THIS process only; a nested plugin of an
            # unpacked marketplace archive must not have its .git believed (or read by git) in the new one.
            [
                sys.executable,
                str(validator),
                str(nested_root),
                "--json",
                *(["--distrust-git"] if git_is_distrusted(nested_root) else []),
            ],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        data = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, json.JSONDecodeError, OSError) as e:
        return [
            ValidationResult(
                level="WARNING",
                category="plugin",
                message=f"Nested plugin '{plugin_id}' could not be validated recursively: {e}",
                file=json_path,
                suggestion=f"Run 'uv run python scripts/validate_plugin.py {nested_root}' to diagnose",
            )
        ]

    translated: list[ValidationResult] = []
    valid_levels: set[str] = {"CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING", "INFO", "PASSED"}
    for r in data.get("results", []):
        level_raw = r.get("level", "INFO")
        # Skip PASSED/INFO to keep the marketplace report focused on actionable issues
        if level_raw in ("PASSED", "INFO") or level_raw not in valid_levels:
            continue
        # Cast to Level Literal via assignment-narrowing
        level: Level = "INFO"
        if level_raw == "CRITICAL":
            level = "CRITICAL"
        elif level_raw == "MAJOR":
            level = "MAJOR"
        elif level_raw == "MINOR":
            level = "MINOR"
        elif level_raw == "NIT":
            level = "NIT"
        elif level_raw == "WARNING":
            level = "WARNING"
        translated.append(
            ValidationResult(
                level=level,
                category="plugin",
                message=f"[nested '{plugin_id}'] {r.get('message', '')}",
                file=r.get("file") or str(nested_root),
                line=r.get("line"),
                suggestion=r.get("suggestion"),
            )
        )
    return translated


def validate_plugin_source(
    plugin: dict[str, Any],
    plugin_id: str,
    marketplace_dir: Path,
    json_path: str,
) -> list[ValidationResult]:
    """Validate the source configuration for a plugin."""
    results: list[ValidationResult] = []
    source = plugin.get("source")

    if not isinstance(source, dict):
        # Source can also be a string shorthand
        if isinstance(source, str):
            # Reject path traversal (../ is blocked by Claude Code)
            if path_has_traversal(source):
                results.append(
                    ValidationResult(
                        level="CRITICAL",
                        category="plugin",
                        message=f"Plugin '{plugin_id}' source contains '..' (path traversal blocked by Claude Code)",
                        file=json_path,
                        suggestion="Use paths relative to marketplace root with ./ prefix, no parent references",
                    )
                )
                return results
            # Accept relative paths (./path) as local source — Layout B nested plugin.
            # v2.22.3 — GAP-34: apply metadata.pluginRoot prefix so marketplaces
            # relying on that prefix (e.g. pluginRoot="./plugins" + source="./formatter")
            # resolve correctly instead of tripping a spurious MAJOR.
            if source.startswith("./"):
                resolved = _apply_plugin_root(marketplace_dir, source)
                if not resolved.exists():
                    results.append(
                        ValidationResult(
                            level="MAJOR",
                            category="plugin",
                            message=f"Plugin '{plugin_id}' source path does not exist: {resolved}",
                            file=json_path,
                            suggestion="Ensure the plugin directory exists at the specified path",
                        )
                    )
                else:
                    # Layout B: recursively validate the nested plugin
                    results.extend(_validate_nested_plugin(resolved, plugin_id, json_path))
            elif source in MARKETPLACE_LEVEL_ONLY_SOURCE_TYPES:
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="plugin",
                        message=(
                            f"Plugin '{plugin_id}' uses '{source}' — a settings-level source type "
                            f"(extraKnownMarketplaces/strictKnownMarketplaces), NOT valid as a per-plugin source"
                        ),
                        file=json_path,
                        suggestion=(
                            "Per plugin-marketplaces.md the only per-plugin source types are: "
                            "relative path (./path), github, url, git-subdir, npm, archive"
                        ),
                    )
                )
            elif source not in VALID_SOURCE_TYPES:
                # v2.22.3 — GAP-34: when metadata.pluginRoot is set, a bare-name
                # source like "formatter" should resolve as `<pluginRoot>/formatter`.
                # Only fall back to "invalid source type" when NO pluginRoot
                # prefix is configured or the prefixed path does not exist.
                plugin_root_prefix = _read_marketplace_plugin_root(marketplace_dir).strip()
                prefixed_root: Path | None = _apply_plugin_root(marketplace_dir, source) if plugin_root_prefix else None
                if prefixed_root is not None and prefixed_root.exists() and prefixed_root.is_dir():
                    # Treat as Layout B nested plugin via pluginRoot prefix
                    results.extend(_validate_nested_plugin(prefixed_root, plugin_id, json_path))
                else:
                    results.append(
                        ValidationResult(
                            level="MAJOR",
                            category="plugin",
                            message=f"Plugin '{plugin_id}' has invalid source type: {source}",
                            file=json_path,
                            suggestion=(
                                f"Valid source types: {', '.join(sorted(VALID_SOURCE_TYPES))} or relative path (./path)"
                            ),
                        )
                    )
        else:
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' source must be a string or object",
                    file=json_path,
                )
            )
        return results

    # Source is a dict - validate source type (Anthropic schema uses "source" key inside the object)
    source_type = source.get("source")
    if source_type is None:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' source missing 'source' field",
                file=json_path,
                suggestion=f"Add source: {', '.join(sorted(VALID_SOURCE_TYPES))}",
            )
        )
    elif source_type in MARKETPLACE_LEVEL_ONLY_SOURCE_TYPES:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=(
                    f"Plugin '{plugin_id}' uses source type '{source_type}' — a settings-level type "
                    f"(extraKnownMarketplaces/strictKnownMarketplaces), NOT valid inside a per-plugin source"
                ),
                file=json_path,
                suggestion=(
                    "Per plugin-marketplaces.md the only per-plugin source types are: "
                    "relative path (./path), github, url, git-subdir, npm, archive"
                ),
            )
        )
    elif source_type not in VALID_SOURCE_TYPES:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' has invalid source type: {source_type}",
                file=json_path,
                suggestion=f"Valid source types: {', '.join(sorted(VALID_SOURCE_TYPES))}",
            )
        )
    else:
        # v2.22.3 — GAP-2: `git` is a CPV-only alias for `url` per the spec.
        # Emit a NIT suggesting authors use the canonical `url` type. GAP-3:
        # `directory` is a CPV extension for Layout-B nested plugins. The spec
        # shorthand is the bare relative-path string — emit a NIT in both cases
        # so authors can rewrite to the canonical form without breaking today.
        if source_type == "git":
            results.append(
                ValidationResult(
                    level="NIT",
                    category="source",
                    message=(
                        f"Plugin '{plugin_id}' uses source type 'git' (CPV-only alias). "
                        "Per plugin-marketplaces.md:223-229 the spec-canonical name is 'url'."
                    ),
                    file=json_path,
                    suggestion="Rewrite to {source: 'url', url: '<url>'} for spec compatibility",
                )
            )
        elif source_type == "directory":
            path_val = source.get("path")
            path_hint = path_val if isinstance(path_val, str) else "./plugins/<name>"
            results.append(
                ValidationResult(
                    level="NIT",
                    category="source",
                    message=(
                        f"Plugin '{plugin_id}' uses source type 'directory' (CPV-only extension). "
                        "Per plugin-marketplaces.md:223-229 the canonical form is the bare relative-path string."
                    ),
                    file=json_path,
                    suggestion=f'Rewrite as `source: "{path_hint}"` (plain string shorthand)',
                )
            )

        # Check source-specific required fields.
        # A source's required sub-field (repo/url/package/path) MUST live inside
        # the `source` object — Claude Code's loader reads `source.repo`,
        # `source.url`, etc. from there. A sibling field of the same name at the
        # plugin top level does NOT satisfy the requirement (the loader never
        # consults it as the source field), so checking `field_name in plugin`
        # was a false-negative: `{"source": {"source": "github"}, "repo": "o/r"}`
        # silently passed despite the github source missing its `repo` (audit
        # LOW finding).
        # n4 — `git-subdir` documents `subdir` as canonical and `path` as a
        # one-release-compat alias (see _KNOWN_SOURCE_FIELDS_BY_TYPE), yet
        # SOURCE_REQUIRED_FIELDS lists `path` as the required sub-field. Treat
        # the two as interchangeable so a source that uses ONLY the canonical
        # `subdir` is not falsely flagged "requires 'path'". Either name
        # satisfies the requirement; neither is required when the other present.
        _SUBDIR_ALIASES = {"subdir", "path"}
        required = SOURCE_REQUIRED_FIELDS.get(source_type, set())
        for field_name in required:
            if field_name in source:
                continue
            # git-subdir: `subdir` and `path` satisfy each other (both inside source).
            if (
                source_type == "git-subdir"
                and field_name in _SUBDIR_ALIASES
                and any(alias in source for alias in _SUBDIR_ALIASES)
            ):
                continue
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' with source type '{source_type}' requires '{field_name}'",
                    file=json_path,
                )
            )

        # Validate SHA format (all source types that support it).
        # v2.22.3 — GAP-7: accept uppercase hex (git itself permits [A-F] SHAs)
        # so CPV no longer rejects `sha: "ABCDEF...".
        if "sha" in source:
            sha = source["sha"]
            if not isinstance(sha, str) or not re.match(r"^[0-9a-fA-F]{40}$", sha):
                results.append(
                    ValidationResult(
                        level="MINOR",
                        category="source",
                        message=f"Plugin '{plugin_id}' source 'sha' must be a 40-character hex string",
                        file=json_path,
                    )
                )

        # Validate ref type (all source types that support it)
        if "ref" in source and not isinstance(source["ref"], str):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="source",
                    message=f"Plugin '{plugin_id}' source 'ref' must be a string",
                    file=json_path,
                )
            )

        # Validate repo format for github sources (must be owner/repo)
        if source_type == "github" and "repo" in source:
            repo = source["repo"]
            if isinstance(repo, str) and "/" not in repo:
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="source",
                        message=f"Plugin '{plugin_id}' github source 'repo' must be in 'owner/repo' format, got '{repo}'",
                        file=json_path,
                    )
                )

        # Check if using remote source type but plugin exists locally as submodule
        if source_type in ("github", "url"):
            plugin_name = plugin.get("name", plugin_id)
            local_plugin_path = marketplace_dir / plugin_name
            # Only warn if it exists as a git submodule (has .git file), not just a directory
            git_marker = local_plugin_path / ".git"
            if local_plugin_path.exists() and local_plugin_path.is_dir() and git_marker.exists():
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="plugin",
                        message=f"Plugin '{plugin_id}' uses remote source but exists as local submodule",
                        file=json_path,
                        suggestion=(
                            f"Remove the local submodule checkout at './{plugin_name}' "
                            f"or change source to a relative path string"
                        ),
                    )
                )

        # Layout B via object form: {"source": "directory", "path": "./plugins/..."}
        # Recursively validate the nested plugin. v2.22.3 — GAP-34 applies the
        # metadata.pluginRoot prefix just like the string-shorthand branch does.
        if source_type == "directory":
            path_val = source.get("path")
            if isinstance(path_val, str) and not path_val.startswith("/") and not path_has_traversal(path_val):
                nested_root = _apply_plugin_root(marketplace_dir, path_val)
                if nested_root.exists() and nested_root.is_dir():
                    results.extend(_validate_nested_plugin(nested_root, plugin_id, json_path))
                else:
                    results.append(
                        ValidationResult(
                            level="MAJOR",
                            category="plugin",
                            message=f"Plugin '{plugin_id}' directory source path does not exist: {nested_root}",
                            file=json_path,
                        )
                    )

    return results


def validate_local_path(
    local_path: Any,
    plugin_id: str,
    marketplace_dir: Path,
    json_path: str,
) -> list[ValidationResult]:
    """Validate a local file path for a plugin."""
    results: list[ValidationResult] = []

    if not isinstance(local_path, str):
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' path must be a string",
                file=json_path,
            )
        )
        return results

    # Resolve the path
    if local_path.startswith("/"):
        # Absolute path - this is a CRITICAL issue for published marketplaces
        # as it exposes local filesystem structure and may contain usernames
        resolved = Path(local_path)
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="plugin",
                message=f"Plugin '{plugin_id}' uses absolute path: {local_path}",
                file=json_path,
                suggestion=(
                    "Absolute paths expose local filesystem structure and may contain usernames. "
                    "Use relative paths (starting with ./) for local plugin references. "
                    f"Example: './{Path(local_path).name}' instead of '{local_path}'"
                ),
            )
        )
    else:
        # Relative to marketplace directory
        resolved = marketplace_dir / local_path

    # Check path exists
    if not resolved.exists():
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' local path does not exist: {resolved}",
                file=json_path,
                suggestion="Ensure the path is relative to the marketplace directory or use absolute path",
            )
        )
    elif not resolved.is_dir():
        results.append(
            ValidationResult(
                level="MAJOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' local path is not a directory: {resolved}",
                file=json_path,
            )
        )
    else:
        # Check for plugin.json in the plugin directory
        plugin_json = resolved / ".claude-plugin" / "plugin.json"
        if not plugin_json.exists():
            # Also check root plugin.json (legacy)
            alt_plugin_json = resolved / "plugin.json"
            if not alt_plugin_json.exists():
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="plugin",
                        message=f"Plugin '{plugin_id}' directory missing plugin.json",
                        file=str(resolved),
                        suggestion="Add .claude-plugin/plugin.json to the plugin directory",
                    )
                )

    # Check for path traversal
    if path_has_traversal(local_path):
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="plugin",
                message=f"Plugin '{plugin_id}' path contains '..' (path traversal) — BLOCKED by Claude Code",
                file=json_path,
                suggestion="Use paths relative to the marketplace root without parent directory references (./path)",
            )
        )

    return results


def validate_repository_url(
    repository: Any,
    plugin_id: str,
    json_path: str,
) -> list[ValidationResult]:
    """Validate a repository URL."""
    results: list[ValidationResult] = []

    if not isinstance(repository, str):
        results.append(
            ValidationResult(
                level="MINOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' repository must be a string",
                file=json_path,
            )
        )
        return results

    # Parse as URL. urlparse() does not raise for str input — a bare try/except
    # here was unreachable dead code (n7), so the scheme checks below stand alone.
    parsed = urlparse(repository)
    if not parsed.scheme:
        # No scheme — the only accepted schemeless form is a GitHub "owner/repo"
        # shorthand. Validate the actual shape instead of accepting anything that
        # merely contains a "/": "a/b/c/d" and "not a url just/slash" used to pass
        # silently (m11). A valid shorthand is exactly two path segments of
        # url-safe chars with no whitespace.
        if not (GITHUB_SHORTHAND_PATTERN.fullmatch(repository) or SCP_LIKE_SSH_PATTERN.fullmatch(repository)):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="plugin",
                    message=f"Plugin '{plugin_id}' repository URL may be invalid: {repository}",
                    file=json_path,
                    suggestion="Use a full URL, an SSH URL (git@host:owner/repo), or GitHub shorthand (owner/repo)",
                )
            )
    elif parsed.scheme not in ("http", "https", "git", "ssh"):
        results.append(
            ValidationResult(
                level="MINOR",
                category="plugin",
                message=f"Plugin '{plugin_id}' repository has unusual scheme: {parsed.scheme}",
                file=json_path,
            )
        )

    # CC v2.1.259 fixed the client-side symptom (github.com repo URLs with a
    # trailing slash, or a dangling "?"/"#" with an empty query/fragment,
    # produced an unusable ".git" clone URL — e.g. "owner/repo/".git or
    # "owner/repo?".git). A newer Claude Code tolerates it now, but the URL
    # is still objectively malformed (breaks any client on 2.1.258 or
    # earlier, and any other git host/tool that clones it), so CPV keeps
    # flagging it. Severity is WARNING (the only tier that never blocks
    # --strict in this repo) — never MAJOR/MINOR — because CC itself no
    # longer refuses this shape, and CPV must never invent a publish gate
    # stricter than the spec it validates against.
    if parsed.scheme in ("http", "https") and "github.com" in parsed.netloc.lower():
        cleaned = repository
        reasons: list[str] = []
        if parsed.path.endswith("/"):
            reasons.append("trailing slash")
        if repository.endswith("?") and not parsed.query:
            reasons.append("dangling '?' with an empty query")
        if repository.endswith("#") and not parsed.fragment:
            reasons.append("dangling '#' with an empty fragment")
        if reasons:
            # Build the cleaned spelling mechanically: drop a dangling
            # trailing "?"/"#" first, then strip any trailing slash.
            cleaned = re.sub(r"[?#]$", "", repository).rstrip("/")
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"Plugin '{plugin_id}' repository URL has "
                        f"{' and '.join(reasons)}: {repository} — appending "
                        "'.git' to this yields an unusable clone URL on "
                        "Claude Code v2.1.258 and earlier (fixed in "
                        "v2.1.259) and on many other git hosts/tools"
                    ),
                    file=json_path,
                    suggestion=f"Use '{cleaned}' instead",
                )
            )

    return results


def _cross_validate_upstream_for_entries(
    plugins: list[dict[str, Any]],
    marketplace_dir: Path,
    json_path: str,
) -> list[ValidationResult]:
    """Phase B — fan-out plugin.json fetches across a ThreadPoolExecutor.

    For each entry that has a fetchable source AND no opt-out flag, we
    fetch the upstream plugin.json and diff fields. Each drift becomes a
    typed ValidationResult.

    Output is sorted by entry name (canonical alphabetical) regardless of
    fetch completion order, so reports are deterministic across runs.
    Reuses the v2.76.0 ThreadPoolExecutor pattern (max_workers=8).
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed  # noqa: PLC0415

    from cpv_upstream_plugin_json import (  # noqa: PLC0415
        cross_validate_enabled,
        diff_marketplace_vs_upstream,
        entry_skips_cross_check,
        fetch_upstream_plugin_json,
    )

    # Whole-marketplace opt-out gates: env var + zero-byte sentinel.
    if not cross_validate_enabled(marketplace_dir):
        return []

    # Build the work list — skip non-dict, skip per-entry opt-outs, skip
    # entries with no name (already flagged elsewhere). Keyed by index so
    # we can re-sort by name later.
    fetch_targets: list[tuple[int, str, dict[str, Any]]] = []
    for i, plugin in enumerate(plugins):
        if not isinstance(plugin, dict):
            continue
        if entry_skips_cross_check(plugin):
            continue
        name = plugin.get("name")
        if not isinstance(name, str):
            continue
        fetch_targets.append((i, name, plugin))

    if not fetch_targets:
        return []

    # Collect (entry_name, upstream_or_None) tuples — parallelised.
    upstream_by_name: dict[str, dict[str, Any] | None] = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        future_to_name = {
            pool.submit(fetch_upstream_plugin_json, entry, marketplace_dir=marketplace_dir): name
            for _, name, entry in fetch_targets
        }
        for future in as_completed(future_to_name):
            name = future_to_name[future]
            try:
                upstream_by_name[name] = future.result()
            except Exception:  # noqa: BLE001 — fetch is best-effort
                upstream_by_name[name] = None

    # Emit findings in stable name-sorted order for deterministic reports.
    results: list[ValidationResult] = []
    for _, name, entry in sorted(fetch_targets, key=lambda t: t[1]):
        upstream = upstream_by_name.get(name)
        if upstream is None:
            # Unreachable — WARNING, not MAJOR. The other validators on
            # this entry still apply (Phase A allowlist, source-format,
            # etc.).
            src = entry.get("source")
            src_descr = src.get("source") if isinstance(src, dict) else "<inline>"
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="plugin",
                    message=(
                        f"[RC-MKPL-UPSTREAM-UNREACHABLE] could not fetch "
                        f"upstream plugin.json for entry '{name}' "
                        f"(source type {src_descr!r}); cross-validation "
                        "skipped. This is expected on air-gapped CI / "
                        "private repos / network flakes. See "
                        "marketplace-upstream-drift.md §5 for the "
                        "permanent-silence opt-outs."
                    ),
                    file=json_path,
                    suggestion=(
                        "Ensure network access to the upstream source, or "
                        "host the plugin where its plugin.json is reachable. "
                        "There is no per-entry opt-out — a marketplace entry "
                        "cannot self-exempt from cross-validation "
                        "(TRDD-02e1672b)."
                    ),
                )
            )
            continue
        drifts = diff_marketplace_vs_upstream(entry, upstream)
        for drift in drifts:
            level: Level = "WARNING"
            if drift.severity == "MAJOR":
                level = "MAJOR"
            elif drift.severity == "MINOR":
                level = "MINOR"
            elif drift.severity == "NIT":
                level = "NIT"
            results.append(
                ValidationResult(
                    level=level,
                    category="plugin",
                    message=drift.message,
                    file=json_path,
                    suggestion=drift.suggestion,
                )
            )
    return results


def validate_plugins_array(
    plugins: Any,
    marketplace_dir: Path,
    json_path: str,
) -> tuple[list[str], list[ValidationResult]]:
    """Validate the plugins array in marketplace.json."""
    results: list[ValidationResult] = []
    plugin_names: list[str] = []

    if not isinstance(plugins, list):
        results.append(
            ValidationResult(
                level="CRITICAL",
                category="manifest",
                message="plugins field must be an array",
                file=json_path,
                suggestion="plugins: [{name: 'plugin-a'}, {name: 'plugin-b'}]",
            )
        )
        return plugin_names, results

    if len(plugins) == 0:
        results.append(
            ValidationResult(
                level="MINOR",
                category="manifest",
                message="plugins array is empty",
                file=json_path,
            )
        )
        return plugin_names, results

    # Validate each plugin
    seen_names: set[str] = set()
    for i, plugin in enumerate(plugins):
        if not isinstance(plugin, dict):
            results.append(
                ValidationResult(
                    level="CRITICAL",
                    category="plugin",
                    message=f"plugins[{i}] must be an object, got {type(plugin).__name__}",
                    file=json_path,
                )
            )
            continue

        # Track plugin name
        name = plugin.get("name")
        if isinstance(name, str):
            plugin_names.append(name)

            # Check for duplicates
            if name in seen_names:
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="plugin",
                        message=f"Duplicate plugin name: {name}",
                        file=json_path,
                        suggestion="Each plugin must have a unique name",
                    )
                )
            seen_names.add(name)

        # Validate the plugin entry
        results.extend(validate_plugin_entry(plugin, i, marketplace_dir, json_path))

    # v2.81.0 (TRDD-c0ee9543, Phase B) — fan-out upstream plugin.json
    # cross-validation across a ThreadPoolExecutor. Parallelised because
    # Layout B marketplaces can have 30+ entries; serialising would add
    # ~3s × N to every validate run on a flaky link.
    results.extend(_cross_validate_upstream_for_entries(plugins, marketplace_dir, json_path))

    return plugin_names, results


def validate_github_deployment(
    marketplace_dir: Path,
    plugins: list[dict[str, Any]],
) -> list[ValidationResult]:
    """
    Validate GitHub deployment structure for a marketplace.

    Checks:
    - Main README.md exists at marketplace root
    - README.md has required sections (Installation, Update, Uninstall, Troubleshooting)
    - Installation section has all required steps
    - Each plugin subfolder has its own README.md

    Args:
        marketplace_dir: Path to marketplace directory
        plugins: List of plugin entries from marketplace.json

    Returns:
        List of validation results
    """
    results: list[ValidationResult] = []

    # Check main README.md exists
    readme_path = marketplace_dir / "README.md"
    if not readme_path.exists():
        # Also check lowercase
        readme_path = marketplace_dir / "readme.md"

    if not readme_path.exists():
        results.append(
            ValidationResult(
                level="MAJOR",
                category="deployment",
                message="Missing README.md at marketplace root",
                file=str(marketplace_dir),
                suggestion="Create a README.md with installation instructions for users",
            )
        )
    else:
        # Validate README content
        results.extend(validate_readme_content(readme_path))

    # Check each plugin subfolder has README.md. Use the canonical local-root
    # resolver so `directory`-dict sources and `metadata.pluginRoot`-prefixed
    # plugins resolve to the same folder every other validator sees, and so the
    # `..` traversal guard is applied uniformly (m6 — previously a 4th divergent
    # resolution copy that ignored pluginRoot and the dict `directory` source).
    for plugin in plugins:
        plugin_name = plugin.get("name", "unknown")
        plugin_path = _resolve_local_plugin_root(plugin, marketplace_dir)

        if plugin_path and plugin_path.exists() and plugin_path.is_dir():
            plugin_readme = plugin_path / "README.md"
            if not plugin_readme.exists():
                plugin_readme = plugin_path / "readme.md"

            if not plugin_readme.exists():
                results.append(
                    ValidationResult(
                        level="MINOR",
                        category="deployment",
                        message=f"Plugin '{plugin_name}' subfolder missing README.md",
                        file=str(plugin_path),
                        suggestion="Add README.md to plugin subfolder describing the plugin",
                    )
                )

    return results


def validate_readme_content(readme_path: Path) -> list[ValidationResult]:
    """
    Validate README.md has required sections for marketplace deployment.

    Args:
        readme_path: Path to README.md file

    Returns:
        List of validation results
    """
    results: list[ValidationResult] = []

    try:
        content = readme_path.read_text(encoding="utf-8")
    except Exception as e:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="deployment",
                message=f"Could not read README.md: {e}",
                file=str(readme_path),
            )
        )
        return results

    # Check for required sections
    missing_sections: list[str] = []
    for section_name, pattern in REQUIRED_README_SECTIONS.items():
        if not pattern.search(content):
            missing_sections.append(section_name)

    if missing_sections:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="deployment",
                message=f"README.md missing required sections: {', '.join(missing_sections)}",
                file=str(readme_path),
                suggestion="Add sections: ## Installation, ## Update, ## Uninstall, ## Troubleshooting",
            )
        )

    # Check installation section has required steps
    if "installation" not in missing_sections:
        missing_steps: list[str] = []
        for step_name, pattern in REQUIRED_INSTALLATION_STEPS.items():
            if not pattern.search(content):
                missing_steps.append(step_name.replace("_", " "))

        if missing_steps:
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="deployment",
                    message=(f"README.md Installation section may be incomplete. Missing: {', '.join(missing_steps)}"),
                    file=str(readme_path),
                    suggestion=(
                        "Include steps for: add marketplace, install plugin, verify installation, restart Claude Code"
                    ),
                )
            )

    # Check for placeholder content
    placeholder_patterns = [
        r"\[TODO\]",
        r"\[INSERT",
        r"<your-",
        r"PLACEHOLDER",
        r"\bTBD\b",  # word-anchored so it can't match a substring (n6)
    ]
    for placeholder_pattern in placeholder_patterns:
        if re.search(placeholder_pattern, content, re.IGNORECASE):
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="deployment",
                    message="README.md contains placeholder content",
                    file=str(readme_path),
                    suggestion="Replace all placeholders with actual content before publishing",
                )
            )
            break

    # Check troubleshooting section has required topics
    if "troubleshooting" not in missing_sections:
        missing_topics: list[str] = []
        for topic_name, pattern in REQUIRED_TROUBLESHOOTING_TOPICS.items():
            if not pattern.search(content):
                missing_topics.append(topic_name.replace("_", " "))

        if missing_topics:
            results.append(
                ValidationResult(
                    level="MINOR",
                    category="deployment",
                    message=f"README.md Troubleshooting section missing important topics: {', '.join(missing_topics)}",
                    file=str(readme_path),
                    suggestion=(
                        "Document common issues: hook path not found after update, "
                        "old version after update, restart required after install/update"
                    ),
                )
            )

    return results


def validate_git_submodules(
    marketplace_dir: Path,
    plugins: list[dict[str, Any]],
) -> list[ValidationResult]:
    """
    Validate that all plugins are git submodules.

    For GitHub marketplace deployment, all plugins should be developed as git
    submodules of the main marketplace repository. This enables:
    - Independent version control for each plugin
    - Proper versioning and tagging
    - Clean separation of concerns

    Args:
        marketplace_dir: Path to marketplace directory
        plugins: List of plugin entries from marketplace.json

    Returns:
        List of validation results
    """
    results: list[ValidationResult] = []

    # Check if this is a git repository
    git_dir = marketplace_dir / ".git"
    if not git_dir.exists():
        results.append(
            ValidationResult(
                level="INFO",
                category="submodule",
                message="Marketplace is not a git repository, skipping submodule validation",
                file=str(marketplace_dir),
            )
        )
        return results

    # Check if .gitmodules file exists
    gitmodules_path = marketplace_dir / ".gitmodules"
    if not gitmodules_path.exists():
        # Check if all plugins use URL-based git sources (no submodules needed)
        all_url_based = True
        has_local_dirs = False
        for plugin in plugins:
            plugin_name = plugin.get("name", "")
            source = plugin.get("source", {})
            is_url_source = isinstance(source, dict) and source.get("source") in ("github", "url")
            if not is_url_source:
                all_url_based = False
            plugin_path = marketplace_dir / plugin_name
            if plugin_path.exists() and plugin_path.is_dir():
                has_local_dirs = True

        if all_url_based:
            # All plugins use URL-based git sources, submodules are not needed
            results.append(
                ValidationResult(
                    level="INFO",
                    category="submodule",
                    message="All plugins use URL-based git sources, no submodules required",
                    file=str(marketplace_dir),
                )
            )
        elif has_local_dirs:
            # Some plugins have local directories but no .gitmodules - likely misconfigured
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="submodule",
                    message="Missing .gitmodules file - local plugin directories exist but are not git submodules",
                    file=str(marketplace_dir),
                    suggestion=(
                        "Either convert local directories to git submodules with "
                        "'git submodule add <repo-url> <plugin-name>', "
                        "or switch all plugins to URL-based sources in marketplace.json"
                    ),
                )
            )
        return results

    # Parse .gitmodules file
    gitmodules_config = configparser.ConfigParser()
    try:
        gitmodules_config.read(str(gitmodules_path))
    except Exception as e:
        results.append(
            ValidationResult(
                level="MAJOR",
                category="submodule",
                message=f"Could not parse .gitmodules file: {e}",
                file=str(gitmodules_path),
            )
        )
        return results

    # Build a map of submodule paths to URLs
    submodules: dict[str, str] = {}
    for section in gitmodules_config.sections():
        if section.startswith('submodule "'):
            path = gitmodules_config.get(section, "path", fallback=None)
            url = gitmodules_config.get(section, "url", fallback=None)
            if path and url:
                submodules[path] = url

    # Resolve the actual .gitmodules submodule PATH for a plugin name. The
    # `submodules` dict is keyed by PATH (e.g. "plugins/foo"), not by plugin
    # name, so a bare `submodules.get(plugin_name)` returns None for the
    # canonical nested "plugins/<name>" layout — silently no-op'ing the URL
    # mismatch check (m-#13) and feeding `git submodule status` the wrong
    # argument (m-#45). Match by exact name OR path tail (same idiom used by
    # the "not a git submodule" guard and the final INFO summary), falling
    # back to the bare name when no submodule matches so flat layouts keyed by
    # name (submodule "foo") behave exactly as before.
    def _submod_path_for(name: str) -> str:
        for sp in submodules:
            if sp == name or sp.endswith(f"/{name}"):
                return sp
        return name

    # Check each plugin
    for plugin in plugins:
        plugin_name = plugin.get("name", "unknown")
        plugin_path = marketplace_dir / plugin_name
        source = plugin.get("source", {})
        # The submodule path git actually tracks (nested for "plugins/<name>").
        submod_path_key = _submod_path_for(plugin_name)

        # Get the expected repository URL from plugin source
        expected_repo: str | None = None
        if isinstance(source, dict):
            source_type = source.get("source")
            if source_type == "github":
                expected_repo = f"https://github.com/{source.get('repo', '')}"
            elif source_type == "url":
                expected_repo = source.get("url")
        elif isinstance(source, str) and (source.startswith("http") or source.startswith("git@")):
            expected_repo = source

        # Check if plugin directory exists
        if not plugin_path.exists():
            # Plugin is defined with git source but directory doesn't exist locally
            # This is acceptable for pure git-based marketplaces
            if expected_repo:
                results.append(
                    ValidationResult(
                        level="INFO",
                        category="submodule",
                        message=(
                            f"Plugin '{plugin_name}' has git source but no local directory (acceptable for remote-only)"
                        ),
                        file=str(plugin_path),
                    )
                )
            continue

        # Check if plugin is a submodule
        if plugin_name not in submodules and plugin_name not in [p.split("/")[-1] for p in submodules]:
            # Check if it's in a subdirectory
            found = False
            for submod_path in submodules:
                if submod_path.endswith(f"/{plugin_name}") or submod_path == plugin_name:
                    found = True
                    break

            if not found:
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="submodule",
                        message=f"Plugin '{plugin_name}' directory exists but is not a git submodule",
                        file=str(plugin_path),
                        suggestion=(
                            f"Convert to submodule: 'git rm -r {plugin_name} && "
                            f"git submodule add <repo-url> {plugin_name}'"
                        ),
                    )
                )
                continue

        # Verify submodule URL matches plugin source. Look the URL up by the
        # resolved submodule PATH, not the bare plugin name — otherwise the
        # nested "plugins/<name>" layout always misses and the mismatch check
        # silently never fires (m-#13).
        submod_url = submodules.get(submod_path_key)
        if submod_url and expected_repo:
            # Normalize URLs for comparison (remove .git suffix, normalize case)
            norm_submod = submod_url.rstrip("/").removesuffix(".git").lower()
            norm_expected = expected_repo.rstrip("/").removesuffix(".git").lower()

            if norm_submod != norm_expected:
                results.append(
                    ValidationResult(
                        level="MINOR",
                        category="submodule",
                        message=f"Plugin '{plugin_name}' submodule URL differs from source repository",
                        file=str(gitmodules_path),
                        suggestion=f"Submodule: {submod_url}, Source: {expected_repo}",
                    )
                )

        # Check submodule is initialized (has content)
        submod_git = plugin_path / ".git"
        if not submod_git.exists():
            # For submodules, .git is a file pointing to the git directory
            # Check if it's an uninitialized submodule. Pass the resolved
            # submodule PATH (e.g. "plugins/foo") — git knows submodules by
            # path, so the bare plugin name would not match a nested layout and
            # the status check would never report it uninitialized (m-#45).
            try:
                # TRDD-HD4ANIV5 WHY: this reads the marketplace under validation, whose .git/config can name
                # commands a plain git call runs; the hardened helper is the one route. `submodule status`
                # ran no clean filter through it (measured, git 2.56.1).
                result = _git_run(str(marketplace_dir), "submodule", "status", submod_path_key, timeout=10)
                if result is None:
                    # TRDD-HD4ANIV5 WHY: git was not run (a distrusted archive .git, which is treated as absent) or
                    # could not start; the check is reported as not done instead of silently passing.
                    results.append(
                        ValidationResult(
                            level="MINOR",
                            category="submodule",
                            message=(
                                f"Plugin '{plugin_name}' submodule could not be checked for initialization: "
                                "git does not read this marketplace's .git (unpacked archive) or could not start"
                            ),
                            file=str(plugin_path),
                        )
                    )
                elif result.stdout.startswith(b"-"):
                    results.append(
                        ValidationResult(
                            level="MINOR",
                            category="submodule",
                            message=f"Plugin '{plugin_name}' submodule is not initialized",
                            file=str(plugin_path),
                            suggestion="Run 'git submodule update --init --recursive' to initialize",
                        )
                    )
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass  # Git command failed, skip this check

    # Info message if all checks passed.
    # `submodules` is keyed by submodule PATH (e.g. "plugins/foo"), not by plugin
    # name, so a bare `name in submodules` membership test is ~always False for
    # the canonical "plugins/<name>" layout and the INFO never fired (m5). Match
    # by path tail using the same logic as the per-plugin submodule check above.
    if not any(r.level in ("CRITICAL", "MAJOR") for r in results):
        submod_count = sum(
            1 for p in plugins if any(sp == p.get("name") or sp.endswith("/" + str(p.get("name"))) for sp in submodules)
        )
        if submod_count > 0:
            results.append(
                ValidationResult(
                    level="INFO",
                    category="submodule",
                    message=f"Found {submod_count} plugin(s) configured as git submodules",
                    file=str(gitmodules_path),
                )
            )

    return results


def validate_marketplace_private_info(
    marketplace_dir: Path,
    plugins: list[dict[str, Any]],
) -> list[ValidationResult]:
    """
    Scan marketplace and all plugin subfolders for private information.

    Checks for:
    - Current user's home path (CRITICAL) - auto-detected from system
    - Generic home directory paths (MAJOR) - e.g., /Users/anyname/
    - Hardcoded absolute paths (MAJOR)

    This prevents accidental leaking of private home folder paths when
    publishing the marketplace to GitHub.

    Args:
        marketplace_dir: Path to marketplace directory
        plugins: List of plugin entries from marketplace.json

    Returns:
        List of validation results
    """
    results: list[ValidationResult] = []

    # Import the shared scanning functions
    try:
        from cpv_validation_common import (
            _HOME_ROOT,
            ABSOLUTE_PATH_PATTERNS,
            ALLOWED_DOC_PATH_PREFIXES,
            EXAMPLE_USERNAMES,
            PRIVATE_USERNAMES,
            _path_prefix_looks_like_regex,
            absolute_path_match_text,
            build_private_path_patterns,
            git_proves_tree,
            is_scannable_text_file,
            is_system_profile_username,
            iter_absolute_path_matches,
        )
        from gitignore_filter import GitignoreFilter
    except ImportError:
        # Fallback if cpv_validation_common is not available
        results.append(
            ValidationResult(
                level="INFO",
                category="private-info",
                message="Could not import cpv_validation_common, skipping private info scan",
                file=str(marketplace_dir),
            )
        )
        return results

    # Build patterns for private usernames
    private_patterns = build_private_path_patterns(PRIVATE_USERNAMES)
    # Store in local scope for nested function
    example_usernames = EXAMPLE_USERNAMES
    absolute_patterns = ABSOLUTE_PATH_PATTERNS
    allowed_prefixes = ALLOWED_DOC_PATH_PREFIXES

    def scan_file(filepath: Path, rel_path: str) -> None:
        """Scan a single file for private info and absolute paths."""
        try:
            content = filepath.read_text(errors="ignore")
        except Exception:
            return

        # Check for private username patterns (CRITICAL)
        for pattern, desc in private_patterns:
            for match in pattern.finditer(content):
                matched_text = match.group(0)
                line_num = content[: match.start()].count("\n") + 1
                results.append(
                    ValidationResult(
                        level="CRITICAL",
                        category="private-info",
                        message=f"Private path leaked: {desc} - '{matched_text}' "
                        "(use relative path or ${CLAUDE_PLUGIN_ROOT})",
                        file=rel_path,
                        line=line_num,
                    )
                )

        # Check for ANY absolute paths (MAJOR) - stricter check
        for pattern, desc in absolute_patterns:
            for match in iter_absolute_path_matches(pattern, desc, content):
                matched_text = absolute_path_match_text(match, desc)

                # Skip if this looks like a regex *pattern* rather than a real path.
                # Only treat unambiguous regex metacharacters as a signal: anchors
                # (^ $), quantifiers (* ? { }), alternation (|), the escape char (\),
                # and char-classes ([ ]). Deliberately EXCLUDE '.', '+', '(' and ')'
                # — those occur constantly in genuine filesystem paths
                # (file extensions, dotted dirs, 'build+test', 'my(project)') and
                # skipping on them turned this security scanner into a false-negative
                # for any real home-path leak that happened to contain one (m1).
                #
                # TRDD-59SAO13K: alone, that test hid every backslash spelling of a Windows
                # home and any login with a star in the tail. A home path is now judged by its
                # username: a POSIX one by the same characters as before, a Windows one by the
                # shared test, because a backslash is its separator.
                posix_user = re.match(r"/(?:Users|home)/([^/]+)/", matched_text)
                user_is_regex = (
                    any(c in posix_user.group(1) for c in r"[]\^$*?{}|")
                    if posix_user
                    else _path_prefix_looks_like_regex(matched_text)
                )
                if any(c in matched_text for c in r"[]\^$*?{}|") and (
                    desc == "system absolute path" or user_is_regex
                ):
                    continue

                # Skip allowed documentation paths
                if any(matched_text.startswith(prefix) for prefix in allowed_prefixes):
                    continue

                # Skip environment variable references
                if "${" in matched_text or matched_text.startswith("$"):
                    continue

                # Extract username if it's a home path
                username_match = re.search(r"/(?:Users|home)/([^/\s]+)/", matched_text)
                if "\\" in matched_text:
                    # Backslash spellings are new here (TRDD-59SAO13K), so they take the
                    # plugin scanner exemptions: a system profile or a <name> is nobody.
                    username_match = re.search(_HOME_ROOT + r"([^\\/\s]+)(?:[\\/]|$)", matched_text)
                    if username_match and (
                        username_match.group(1).startswith(("<", "$"))
                        or is_system_profile_username(
                            username_match.group(1), content[match.end() : match.end() + 16]
                        )
                    ):
                        continue
                if username_match:
                    extracted_username = username_match.group(1).lower()
                    # Skip example usernames in documentation
                    # A variable names nobody: `$USER`, or `%USERNAME%` as cmd.exe writes it. The
                    # `$` or the backslash in the test above used to skip such a path whole.
                    if "\\" in matched_text and re.fullmatch(r"%\w+%", extracted_username):
                        continue
                    if extracted_username in example_usernames or extracted_username.startswith("$"):
                        continue

                line_num = content[: match.start()].count("\n") + 1
                # Only append the ellipsis when the path was actually truncated;
                # a path <= 60 chars must not gain a spurious trailing "..."
                # (audit LOW — the ellipsis was appended unconditionally).
                shown = matched_text[:60] + "..." if len(matched_text) > 60 else matched_text
                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="private-info",
                        message=f"Absolute path found: '{shown}' "
                        "(use relative path, ${CLAUDE_PLUGIN_ROOT}, or ${HOME})",
                        file=rel_path,
                        line=line_num,
                    )
                )

    def scan_directory(root_dir: Path, base_rel: str = "") -> int:
        """Recursively scan a directory for private info.

        Uses GitignoreFilter to fully respect .gitignore patterns
        (wildcards, negations, directory-only rules, etc.).
        """
        # TRDD-AQDK6633: .gitignore may hide a file only in a repository git proves; else nothing is ignored.
        gi = GitignoreFilter(root_dir, tracked_safe=git_proves_tree(root_dir) is None)
        files_scanned = 0
        for dirpath, _dirnames, filenames in gi.walk(root_dir):
            for filename in filenames:
                filepath = Path(dirpath) / filename
                # Point 1 (v2.114.0): scan EVERY text file, not an extension
                # allowlist — a private path can leak from any text file the
                # marketplace ships. Binary files are skipped.
                if not is_scannable_text_file(filepath):
                    continue

                rel_dir = Path(dirpath).relative_to(root_dir)
                rel_path = f"{base_rel}/{rel_dir}/{filename}" if base_rel else f"{rel_dir}/{filename}"
                rel_path = rel_path.replace("./", "").lstrip("/")

                scan_file(filepath, rel_path)
                files_scanned += 1
        return files_scanned

    total_files = 0

    # Scan marketplace infrastructure dirs only (NOT the full root).
    # Plugin subdirs are scanned individually below.
    # Using scan_directory on the full marketplace_dir would recurse into
    # the entire workspace (166K+ files) when the marketplace is at repo root.
    MARKETPLACE_INFRA_DIRS = {".claude-plugin", ".github", "scripts"}
    for infra_dir_name in MARKETPLACE_INFRA_DIRS:
        infra_dir = marketplace_dir / infra_dir_name
        if infra_dir.is_dir():
            total_files += scan_directory(infra_dir, infra_dir_name)
    # Also scan known marketplace root files (README, LICENSE, CHANGELOG)
    MARKETPLACE_ROOT_FILES = {"README.md", "LICENSE", "CHANGELOG.md"}
    for root_file_name in MARKETPLACE_ROOT_FILES:
        root_file = marketplace_dir / root_file_name
        # Point 1 (v2.114.0): the extension-less LICENSE file (suffix == "")
        # was silently skipped by the old `suffix in SCANNABLE_EXTENSIONS`
        # gate; text-detection now scans it.
        if root_file.is_file() and is_scannable_text_file(root_file):
            scan_file(root_file, root_file_name)
            total_files += 1

    # Scan each plugin subfolder. Use the canonical local-root resolver so the
    # scanner covers EXACTLY the same on-disk plugins every other validator
    # covers — including Layout-B plugins shipped via a `directory` dict source,
    # the legacy `path` field, and any source relying on `metadata.pluginRoot`.
    # A bespoke resolver here was a security false-negative: a private home-path
    # leak inside a `directory`-source plugin sailed through unscanned (M3).
    for plugin in plugins:
        plugin_name = plugin.get("name", "unknown")
        plugin_path = _resolve_local_plugin_root(plugin, marketplace_dir)

        if plugin_path and plugin_path.exists() and plugin_path.is_dir():
            total_files += scan_directory(plugin_path, plugin_name)

    # Summary
    critical_count = sum(1 for r in results if r.level == "CRITICAL")
    major_count = sum(1 for r in results if r.level == "MAJOR")

    if critical_count == 0 and major_count == 0:
        results.append(
            ValidationResult(
                level="INFO",
                category="private-info",
                message=f"No private info found in marketplace ({total_files} files scanned)",
                file=str(marketplace_dir),
            )
        )

    return results


def validate_github_source_required(
    plugins: list[dict[str, Any]],
    json_path: str,
) -> list[ValidationResult]:
    """
    Advise on GitHub repository URLs for publishing.

    A canonical 'repository' GitHub URL helps users find a plugin's upstream
    repo, but it is an OPTIONAL plugin-entry field per the marketplace spec
    (plugin-marketplaces.md / marketplace_spec_official.md "Plugin Entry
    Optional Fields"). A spec-compliant marketplace whose plugins use a
    `{"source": {"source": "github", "repo": "owner/x"}}` (or local Layout-B)
    source and omit 'repository' is fully valid. The "missing repository"
    finding is therefore a non-blocking WARNING — emitting MAJOR here marked
    every such spec-compliant marketplace INVALID (audit HIGH finding).

    Args:
        plugins: List of plugin entries from marketplace.json
        json_path: Path to marketplace.json for error messages

    Returns:
        List of validation results
    """
    results: list[ValidationResult] = []

    for plugin in plugins:
        plugin_name = plugin.get("name", "unknown")
        repository = plugin.get("repository")
        source = plugin.get("source")

        # Check if repository field exists. 'repository' is OPTIONAL — absence
        # is a publishing-hygiene recommendation (WARNING, never blocks), not a
        # spec violation. WARNING does not affect the exit code or the
        # VALID/INVALID verdict (see ValidationReport.exit_code).
        if not repository:
            results.append(
                ValidationResult(
                    level="WARNING",
                    category="github-source",
                    message=f"Plugin '{plugin_name}' has no 'repository' field - "
                    "recommended (not required) so users can find the upstream repo",
                    file=json_path,
                    suggestion=f'Optionally add: "repository": "https://github.com/OWNER/{plugin_name}"',
                )
            )
            continue

        # Check repository is a valid GitHub URL
        if not isinstance(repository, str):
            results.append(
                ValidationResult(
                    level="MAJOR",
                    category="github-source",
                    message=f"Plugin '{plugin_name}' repository must be a string URL",
                    file=json_path,
                )
            )
            continue

        # Validate it looks like a repository URL — HOST-AGNOSTICALLY.
        #
        # This used to require github.com and emit a MINOR otherwise, which
        # BLOCKS `--strict`. The spec has never said that: plugins-reference.md
        # and plugin-marketplaces.md both describe `repository` as a "source
        # code repository URL", and CC v2.1.232 made bare gitlab.com marketplace
        # URLs clone exactly like github.com ones. So the old check invented a
        # publish gate the spec does not have, and it fired on precisely the
        # hosts that had just become first-class (the v2.154.1 ruling).
        #
        # Delegating to validate_repository_url rather than re-deriving a
        # host-agnostic check here is deliberate: two copies of the same rule
        # drift, and a drifted copy of a URL rule is how a validator ends up
        # accepting on one path what it rejects on another.
        results.extend(validate_repository_url(repository, plugin_name, json_path))

        # Warn if source is NOT a relative path (local submodule)
        # For published marketplaces using submodules, source should be ./plugin-name
        if isinstance(source, str) and not source.startswith("./"):
            if source.startswith(("http", "git@")):
                # Remote source - this is OK but submodule is preferred
                results.append(
                    ValidationResult(
                        level="INFO",
                        category="github-source",
                        message=f"Plugin '{plugin_name}' uses remote source instead of local submodule",
                        file=json_path,
                        suggestion="Consider using git submodules with source: './{plugin_name}'",
                    )
                )

    # Only claim "all valid" when NO repository finding of any actionable
    # severity was emitted — including the demoted missing-repository WARNING
    # and the malformed-URL MINOR. Otherwise the INFO contradicts a WARNING in
    # the same report ("all plugins have valid repository URLs" alongside
    # "Plugin X has no 'repository' field").
    if not any(r.level in ("CRITICAL", "MAJOR", "MINOR", "WARNING") for r in results):
        results.append(
            ValidationResult(
                level="INFO",
                category="github-source",
                message=f"All {len(plugins)} plugins have valid repository URLs",
                file=json_path,
            )
        )

    return results


# Regex to find inline Python blocks inside YAML: `python3 -c "..."`  or `python -c "..."`
# Captures the Python code string passed to -c.
_YAML_INLINE_PYTHON_RE = re.compile(
    r'python3?\s+-c\s+"([^"]*(?:"[^"]*"[^"]*)*)"',
    re.DOTALL,
)

# Dangerous pattern: dict["key"] or dict['key'] inside an f-string.
# In YAML inline Python the shell strips the inner quotes, causing NameError.
# Matches: {expr["key"]}, {expr['key']}, {expr.method()["key"]} etc.
_FSTRING_DICT_BRACKET_RE = re.compile(
    r"""\{[^}]*\[["'][^"']+["']\][^}]*\}""",
)


def validate_workflow_inline_python(
    marketplace_dir: Path,
) -> list[ValidationResult]:
    """
    Scan GitHub Actions workflow files for dangerous inline Python patterns.

    When a YAML workflow uses `python3 -c "..."` (double-quoted shell string),
    dict bracket access like source["repo"] inside f-strings will fail at
    runtime because the shell strips the inner double quotes before Python
    sees the code. Python then interprets the bare word as an undefined
    variable name, causing NameError.

    This validator catches that pattern and reports it as a major issue.

    Args:
        marketplace_dir: Path to marketplace (or plugin) directory

    Returns:
        List of validation results
    """
    results: list[ValidationResult] = []

    # Find all YAML workflow files
    workflows_dir = marketplace_dir / ".github" / "workflows"
    if not workflows_dir.is_dir():
        return results

    yaml_files = list(workflows_dir.glob("*.yml")) + list(workflows_dir.glob("*.yaml"))
    if not yaml_files:
        return results

    for yaml_path in yaml_files:
        try:
            content = yaml_path.read_text(encoding="utf-8")
        except Exception:
            continue

        rel_path = str(yaml_path.relative_to(marketplace_dir))

        # Find all inline Python blocks
        for match in _YAML_INLINE_PYTHON_RE.finditer(content):
            python_code = match.group(1)
            block_start_offset = match.start()

            # Search for f-strings with dict bracket access
            for bad_match in _FSTRING_DICT_BRACKET_RE.finditer(python_code):
                # Calculate line number in the YAML file
                abs_offset = block_start_offset + bad_match.start()
                line_num = content[:abs_offset].count("\n") + 1
                snippet = bad_match.group(0)

                results.append(
                    ValidationResult(
                        level="MAJOR",
                        category="workflow",
                        message=(
                            f"Inline Python uses dict bracket access in f-string: {snippet} "
                            "-- shell quoting will strip inner quotes causing NameError at runtime"
                        ),
                        file=rel_path,
                        line=line_num,
                        suggestion=(
                            "Extract dict value into a local variable before using it in an f-string. "
                            "Example: val = mydict.get('key', ''); print(f'value: {val}')"
                        ),
                    )
                )

    if not results:
        results.append(
            ValidationResult(
                level="INFO",
                category="workflow",
                message=f"No dangerous inline Python patterns found in {len(yaml_files)} workflow file(s)",
                file=str(workflows_dir),
            )
        )

    return results


def validate_dependency_cascade(marketplace_dir: Path) -> list[ValidationResult]:
    """Run the dependency-graph (cascade) validator ONCE for the whole bundle
    (TRDD-747d7bbc §5.5) — builds the graph once, then feeds every plugin's
    findings into the same result list, rather than re-parsing every
    plugin.json per plugin (O(N) re-builds).

    Runs WITH marketplace context, so an unresolvable dep reports at the
    CRITICAL tier (§2 of the TRDD) rather than the standalone MAJOR tier
    ``validate_plugin.py`` uses.
    """
    try:
        from validate_dependencies import (
            build_marketplace_context,
            validate_dependencies,
        )
    except ImportError as e:
        return [
            ValidationResult(
                level="MINOR",
                category="dependencies",
                message=f"Dependency-graph validator unavailable: {e}",
                file=str(marketplace_dir),
            )
        ]

    from cpv_validation_common import ValidationReport as _DepReport

    try:
        ctx = build_marketplace_context(marketplace_dir)
        dep_report = _DepReport()
        for name in ctx.plugins:
            node = ctx.plugins[name]
            if node.source is None:
                continue
            validate_dependencies(node.source.parent.parent, ctx, dep_report)
    except Exception as e:  # noqa: BLE001 — defensive boundary
        return [
            ValidationResult(
                level="MINOR",
                category="dependencies",
                message=f"Dependency-graph validation crashed: {type(e).__name__}: {e}",
                file=str(marketplace_dir),
            )
        ]

    return [
        ValidationResult(level=r.level, category="dependencies", message=r.message, file=r.file or str(marketplace_dir))
        for r in dep_report.results
        if r.level != "PASSED"
    ]


def validate_marketplace(marketplace_path: Path) -> ValidationReport:
    """
    Validate a complete marketplace configuration.

    Args:
        marketplace_path: Path to marketplace directory or marketplace.json

    Returns:
        ValidationReport with all findings
    """
    report = ValidationReport(marketplace_path=marketplace_path)

    # Load and validate the marketplace.json file
    data, load_results = validate_marketplace_file(marketplace_path)
    report.results.extend(load_results)

    if data is None:
        return report

    json_path = data.get("_json_path", str(marketplace_path))
    marketplace_dir = Path(data.get("_marketplace_dir", marketplace_path))

    # Check required fields
    for field_name in REQUIRED_MARKETPLACE_FIELDS:
        if field_name not in data:
            report.add_marketplace_result(
                level="CRITICAL",
                category="manifest",
                message=f"Missing required field: {field_name}",
                file=json_path,
            )

    # TRDD-NS1XJNPH item 3 — wire OPTIONAL_MARKETPLACE_TOP_LEVEL_FIELDS (dead
    # since definition). DOCUMENT-level unknown keys: CC's own validator warns
    # on them, so an INFO (never blocking) naming the key and pointing at the
    # ENTRY-level strict allowlist (RC-MKPL-UNKNOWN-FIELD, which owns entries)
    # is the right tier here. The internal _json_path/_marketplace_dir bookkeeping
    # keys are excluded.
    for key in sorted(data):
        if key.startswith("_") or key in OPTIONAL_MARKETPLACE_TOP_LEVEL_FIELDS:
            continue
        report.add_marketplace_result(
            level="INFO",
            category="manifest",
            message=(
                f"[RC-MKPL-UNKNOWN-TOP-LEVEL-FIELD] '{key}' is not a documented "
                "marketplace.json top-level field — Claude Code ignores it at load "
                "time. (Per-ENTRY unknown fields are a separate, stricter check: "
                "RC-MKPL-UNKNOWN-FIELD.)"
            ),
            file=json_path,
        )

    # Validate owner field structure
    owner = data.get("owner")
    if isinstance(owner, dict):
        if "name" not in owner:
            report.add_marketplace_result(
                level="MAJOR",
                category="marketplace",
                message="'owner' object missing required 'name' field",
                file=json_path,
            )
        elif not isinstance(owner["name"], str) or not owner["name"].strip():
            report.add_marketplace_result(
                level="MAJOR",
                category="marketplace",
                message="'owner.name' must be a non-empty string",
                file=json_path,
            )
        # Validate optional email field type
        if "email" in owner and not isinstance(owner["email"], str):
            report.add_marketplace_result(
                level="MINOR",
                category="marketplace",
                message=f"'owner.email' must be a string, got {type(owner['email']).__name__}",
                file=json_path,
            )
        # v2.22.3 — GAP-15: owner.url is not in the canonical schema at
        # plugin-marketplaces.md:165-168 (only `name` + `email` are listed).
        # Accept but emit a NIT so authors know they're carrying an unusual field.
        if "url" in owner:
            report.add_marketplace_result(
                level="NIT",
                category="marketplace",
                message=(
                    "'owner.url' is not in the documented marketplace.json owner schema "
                    "(plugin-marketplaces.md:165-168 only lists 'name' and 'email')"
                ),
                file=json_path,
            )
    elif isinstance(owner, str):
        # v2.22.3 — GAP-14: owner-as-string is not the canonical form. Some
        # authors write `"owner": "Alice"` — accept but emit MINOR pointing to
        # the documented {name, email} object shape so the field is parseable.
        report.add_marketplace_result(
            level="MINOR",
            category="marketplace",
            message=(
                f"'owner' is a bare string '{owner}' — canonical form is an object with 'name' "
                "(plugin-marketplaces.md:165-168)"
            ),
            file=json_path,
            suggestion=f'Rewrite as `"owner": {{"name": "{owner}"}}`',
        )
    elif owner is not None:
        report.add_marketplace_result(
            level="MAJOR",
            category="marketplace",
            message=f"'owner' must be an object with a 'name' field, got {type(owner).__name__}",
            file=json_path,
        )

    # Validate name
    name = data.get("name")
    if name is not None:
        report.marketplace_name = name if isinstance(name, str) else None
        report.results.extend(validate_marketplace_name(name, json_path))

    if "renames" in data:
        report.results.extend(validate_renames_block(data["renames"], json_path))

    # Validate plugins
    plugins = data.get("plugins")
    if plugins is not None:
        plugin_names, plugin_results = validate_plugins_array(plugins, marketplace_dir, json_path)
        report.plugins_found = plugin_names
        report.results.extend(plugin_results)

        # Validate GitHub deployment structure
        if isinstance(plugins, list):
            deployment_results = validate_github_deployment(marketplace_dir, plugins)
            report.results.extend(deployment_results)

            # Validate git submodules
            submodule_results = validate_git_submodules(marketplace_dir, plugins)
            report.results.extend(submodule_results)

            # Validate GitHub repository URLs for publishing
            github_source_results = validate_github_source_required(plugins, json_path)
            report.results.extend(github_source_results)

            # Scan for private info leaks (usernames, home paths)
            private_info_results = validate_marketplace_private_info(marketplace_dir, plugins)
            report.results.extend(private_info_results)

            # Scan GitHub Actions workflows for dangerous inline Python patterns
            # (dict bracket access in f-strings inside shell-quoted python3 -c blocks)
            workflow_results = validate_workflow_inline_python(marketplace_dir)
            report.results.extend(workflow_results)

            # TRDD-747d7bbc — dependency-graph (cascade) validation, once per
            # bundle: cycles, missing deps, disabled-target deps that would
            # trip CC v2.1.143's `claude plugin disable` cascade refusal.
            dependency_cascade_results = validate_dependency_cascade(marketplace_dir)
            report.results.extend(dependency_cascade_results)

    # Validate optional fields — description and version can be top-level or
    # nested under metadata. v2.22.3 — GAP-32: top-level `description` is NOT
    # documented in plugin-marketplaces.md (only `metadata.description` is
    # listed there). Accept for backward compatibility but emit a NIT so
    # authors prefer `metadata.description`.
    # NOTE: `version` is the OPPOSITE case — top-level `version` IS the
    # documented field and `metadata.version` is the backward-compatibility
    # alias. See the comment above the `version` block below.
    has_description = False
    if "description" in data:
        has_description = True
        if not isinstance(data["description"], str):
            report.add_marketplace_result(
                level="MINOR",
                category="manifest",
                message="description field must be a string",
                file=json_path,
            )
        else:
            report.add_marketplace_result(
                level="NIT",
                category="manifest",
                message=(
                    "Top-level 'description' is not documented at plugin-marketplaces.md:172-176; "
                    "prefer 'metadata.description'"
                ),
                file=json_path,
            )

    # Top-level 'version' IS the documented field (plugin-marketplaces.md,
    # Optional fields table: "version | string | Marketplace manifest
    # version"). 'metadata.version' is explicitly the backward-compatibility
    # alias ("description and version are also accepted under metadata for
    # backward compatibility"). Do NOT re-invert this: a prior revision of
    # this check told authors to prefer 'metadata.version', which is exactly
    # backwards per the spec — see the WARNING block below for the correct
    # direction.
    if "version" in data:
        version = data["version"]
        if not isinstance(version, str):
            report.add_marketplace_result(
                level="MINOR",
                category="manifest",
                message="version field must be a string",
                file=json_path,
            )
        elif not SEMVER_PATTERN.match(version):
            report.add_marketplace_result(
                level="MINOR",
                category="manifest",
                message=f"Marketplace version '{version}' should follow semver format",
                file=json_path,
            )

    # Validate metadata nested object (spec allows metadata.description, metadata.version, metadata.pluginRoot)
    metadata_version: Any = None
    has_metadata_version = False
    if "metadata" in data:
        metadata = data["metadata"]
        if not isinstance(metadata, dict):
            report.add_marketplace_result(
                level="MINOR",
                category="manifest",
                message=f"'metadata' must be an object, got {type(metadata).__name__}",
                file=json_path,
            )
        else:
            if "description" in metadata:
                has_description = True
                if not isinstance(metadata["description"], str):
                    report.add_marketplace_result(
                        level="MINOR",
                        category="manifest",
                        message="metadata.description must be a string",
                        file=json_path,
                    )
            if "version" in metadata:
                has_metadata_version = True
                metadata_version = metadata["version"]
                if not isinstance(metadata_version, str):
                    report.add_marketplace_result(
                        level="MINOR",
                        category="manifest",
                        message="metadata.version must be a string",
                        file=json_path,
                    )
            if "pluginRoot" in metadata and not isinstance(metadata["pluginRoot"], str):
                report.add_marketplace_result(
                    level="MINOR",
                    category="manifest",
                    message="metadata.pluginRoot must be a string",
                    file=json_path,
                )

    # metadata.version is a backward-compat alias for top-level 'version'
    # (plugin-marketplaces.md: "description and version are also accepted
    # under metadata for backward compatibility") — so metadata.version alone
    # is spec-conformant, NOT an error. It is only NIT-level (a migration
    # nudge), never a WARNING, precisely because the manifest is valid as-is.
    # A manifest carrying BOTH that DISAGREE is the real bug (a split source
    # of truth silently ships the wrong version) and stays WARNING below.
    has_top_level_version = "version" in data
    if has_metadata_version and not has_top_level_version:
        report.add_marketplace_result(
            level="NIT",
            category="manifest",
            message=(
                "'metadata.version' is set but there is no top-level 'version'. "
                "'metadata.version' is only a backward-compatibility alias — the "
                "canonical field is top-level 'version', and that is what "
                "Claude Code users see updated on a release."
            ),
            file=json_path,
            suggestion=f'Add "version": {metadata_version!r} at the top level of the manifest.',
        )
    elif (
        has_metadata_version
        and has_top_level_version
        and isinstance(metadata_version, str)
        and isinstance(data.get("version"), str)
        and metadata_version != data["version"]
    ):
        report.add_marketplace_result(
            level="WARNING",
            category="manifest",
            message=(
                f"Top-level 'version' ({data['version']!r}) and "
                f"'metadata.version' ({metadata_version!r}) disagree — "
                "'metadata.version' is only a backward-compatibility alias "
                "and top-level 'version' is canonical."
            ),
            file=json_path,
            suggestion="Remove 'metadata.version' or make it match the top-level 'version'.",
        )

    # Warn if marketplace has no description at all
    if not has_description:
        report.add_marketplace_result(
            level="WARNING",
            category="manifest",
            message="No marketplace description provided — add 'description' or 'metadata.description'",
            file=json_path,
        )

    # Recommend restructuring when the marketplace looks like a wshobson-style
    # "nested monorepo with no release ceremony" — structurally valid Layout B
    # but missing every discipline-enforcing piece CPV expects.
    report.results.extend(_recommend_cpv_restructure(marketplace_dir, data, json_path))

    return report


def _recommend_cpv_restructure(
    marketplace_dir: Path,
    data: dict[str, Any],
    json_path: str,
) -> list[ValidationResult]:
    """Detect non-CPV marketplace patterns and recommend migration to Layout A or B.

    Triggered when a marketplace is structurally valid but lacks CPV's
    discipline-enforcing pieces: no git tags, no CHANGELOG.md, no CI workflows,
    and/or mixed authorship across plugin entries. These are the hallmarks of
    a community-style nested monorepo (wshobson/agents being the canonical
    example) and CPV's recommendation is always to migrate to a clean Layout A
    or a clean Layout B with full release ceremony.
    """
    results: list[ValidationResult] = []
    plugins = data.get("plugins", [])
    if not isinstance(plugins, list) or len(plugins) < 2:
        return results

    # Only trigger this check for Layout-B-shaped marketplaces (nested plugins)
    nested_count = 0
    for p in plugins:
        if not isinstance(p, dict):
            continue
        src = p.get("source")
        if isinstance(src, str) and src.startswith("./"):
            nested_count += 1
        elif isinstance(src, dict) and src.get("source") == "directory":
            nested_count += 1
    if nested_count < 2:
        return results

    # Collect signals. Each entry is (short_title, why_bad, cpv_fix).
    problems: list[tuple[str, str, str]] = []

    # Signal 1: no git tags
    try:
        # TRDD-HD4ANIV5 WHY: `tag -l` on a marketplace whose .git/config sets tag.sort=signature and its own
        # gpg.program ran that program (measured, git 2.56.1, on validate_plugin._git_tags). The hardened helper
        # turns signature programs, fsmonitor, the pager and transports off.
        tag_check = _git_run(str(marketplace_dir), "tag", "-l", timeout=10)
        # A distrusted .git (unpacked archive) is absent: git is not run on it, so no tag is proven and the
        # signal is raised, worded as unverified rather than as a fact about the tags.
        no_tags = tag_check is not None and tag_check.returncode == 0 and not tag_check.stdout.strip()
        if git_is_distrusted(marketplace_dir) or no_tags:
            problems.append(
                (
                    "Git tags could not be verified (.git not read)" if not no_tags else "No git tags",
                    "Users consuming this marketplace can only track main@HEAD. "
                    "If a bad commit lands, everyone who refreshes the marketplace gets it "
                    "immediately with no way to pin or roll back to a known-good state.",
                    "CPV tags the marketplace repo atomically on every release via "
                    "`scripts/publish.py`. Users can pin to a specific tag, and "
                    "`git revert` plus a new patch tag give instant rollback.",
                )
            )
    except (subprocess.TimeoutExpired, OSError, FileNotFoundError):
        pass

    # Signal 2: no CHANGELOG
    changelog_candidates = [
        marketplace_dir / "CHANGELOG.md",
        marketplace_dir / "CHANGELOG",
        marketplace_dir / "changelog.md",
    ]
    if not any(c.exists() for c in changelog_candidates):
        problems.append(
            (
                "No CHANGELOG.md at repo root",
                "Users have no way to see what changed between versions without "
                "reading raw commit history. Contributors cannot write meaningful "
                "release notes because nothing aggregates them. Security-relevant "
                "fixes get buried in merge commits.",
                "CPV generates `CHANGELOG.md` automatically at every release via "
                "git-cliff (`cliff.toml`), parsing conventional-commit messages into "
                "grouped sections (feat/fix/docs/etc). The changelog lives in-repo "
                "so `gh release view vX.Y.Z` shows the release notes directly.",
            )
        )

    # Signal 3: no cliff.toml
    if not (marketplace_dir / "cliff.toml").exists():
        problems.append(
            (
                "No cliff.toml (git-cliff configuration)",
                "Without a cliff.toml, there is no reproducible changelog template. "
                "Release notes get written by hand (or not at all), leading to "
                "inconsistent quality and missed changes.",
                "CPV ships a canonical `cliff.toml` with groupings for feat/fix/docs/"
                "refactor/test/chore. `scripts/publish.py` invokes git-cliff during "
                "the release step, so the changelog is always current with zero "
                "manual effort.",
            )
        )

    # Signal 4: no CI workflows
    workflows_dir = marketplace_dir / ".github" / "workflows"
    has_ci = workflows_dir.exists() and any(workflows_dir.glob("*.yml"))
    if not has_ci:
        problems.append(
            (
                "No .github/workflows/ — no automated validation",
                "Every PR that lands is reviewed by hand. Broken plugin manifests, "
                "stale version drift, missing `.claude-plugin/plugin.json` files, "
                "and security issues slip through. The only defence is maintainer "
                "attention, which does not scale.",
                "CPV ships a `validate.yml` workflow that runs `validate_plugin.py` "
                "on every subfolder (Layout B) or on the marketplace root (Layout A), "
                "plus `ruff`, `mypy`, and `pytest`. PRs that break anything fail CI "
                "before merge. The pre-push hook runs the same checks locally.",
            )
        )

    # Signal 5: no publish script
    publish_candidates = [
        marketplace_dir / "scripts" / "publish.py",
        marketplace_dir / "publish.py",
    ]
    if not any(c.exists() for c in publish_candidates):
        problems.append(
            (
                "No scripts/publish.py for atomic tagged releases",
                "Version bumps happen as ad-hoc commits, often forgetting to update "
                "both the marketplace manifest AND the nested plugin.json. Drift bugs "
                "are common (wshobson's commit 8203fe11 is a real-world example of "
                "this exact drift being fixed manually).",
                "CPV's `scripts/publish.py` performs a gated pipeline: lint → test → "
                "validate → version bump → CHANGELOG regen → commit → tag → push → "
                "GitHub release. It updates plugin.json and marketplace.json in one "
                "atomic commit, eliminating drift by construction.",
            )
        )

    # Signal 6: mixed authorship across plugin entries
    authors: set[str] = set()
    for p in plugins:
        if not isinstance(p, dict):
            continue
        author = p.get("author")
        if isinstance(author, dict):
            name = author.get("name")
            if isinstance(name, str):
                authors.add(name.strip().lower())
        elif isinstance(author, str):
            authors.add(author.strip().lower())
    if len(authors) > 1:
        problems.append(
            (
                f"Mixed authorship across {len(authors)} different authors",
                "A community monorepo aggregates plugins from multiple authors into "
                "one repo, mixing their release cadences, code quality, security "
                "postures, and license terms. Users installing one plugin inherit "
                "the blast radius of all the others. Review responsibility is "
                "diffuse and broken plugins rot in place because no single owner "
                "feels responsible.",
                "CPV is a single-author workflow: one user publishes all the "
                "plugins they maintain, with a consistent quality bar. If you want "
                "to showcase a guest contributor's work, fork their plugin into "
                "your own repo (Layout A) or copy it into your monorepo with "
                "attribution (Layout B). Either way, YOU own the release and "
                "YOU review the code.",
            )
        )

    # Signal 7: plugin versions drift wildly (>3 distinct major.minor across entries)
    versions: set[str] = set()
    for p in plugins:
        if not isinstance(p, dict):
            continue
        v = p.get("version")
        if isinstance(v, str) and re.match(r"^\d+\.\d+", v):
            versions.add(".".join(v.split(".")[:2]))
    if len(versions) > 3:
        problems.append(
            (
                f"Plugins are at {len(versions)} different major.minor versions",
                "Independent per-plugin cadences inside a single repo give you "
                "the downsides of both layouts: one atomic tag does not reflect "
                "any individual plugin's version (so users can't pin), but plugins "
                "still share the same git history, CI, and release ceremony (so "
                "per-plugin issues can't be isolated). The worst of both worlds.",
                "CPV's Layout A gives every plugin its own repo, its own tags, and "
                "its own independent version cadence — each plugin can release "
                "whenever it's ready. CPV's Layout B bumps ALL plugins together "
                "in lock-step: one repo tag = one coherent snapshot. Pick one; "
                "don't mix them.",
            )
        )

    # If at least 3 signals are present, emit the recommendation
    if len(problems) >= 3:
        msg_lines = [
            "This marketplace matches the 'community nested monorepo' anti-pattern CPV discourages.",
            "Each issue below includes: (1) the finding, (2) why it is a problem, (3) how CPV solves it.",
            "",
        ]
        for i, (title, why_bad, cpv_fix) in enumerate(problems, 1):
            msg_lines.append(f"  {i}. {title}")
            msg_lines.append(f"     Why it hurts: {why_bad}")
            msg_lines.append(f"     CPV's approach: {cpv_fix}")
            msg_lines.append("")
        msg_lines.append("CPV offers two clean layouts to migrate to:")
        msg_lines.append(
            "  • Layout A (hub-and-spoke): git subtree split each plugin to "
            "its own repo, tag independently, reference via "
            "{source: 'github', repo: 'owner/name'}. Best when plugins have "
            "independent cadences or different owners."
        )
        msg_lines.append(
            "  • Layout B (nested, CPV-discipline): keep the nested layout "
            "but add the missing pieces — CI workflows running validate_plugin.py "
            "on every subfolder, scripts/publish.py + cliff.toml, CHANGELOG.md "
            "at root, and tag the marketplace repo atomically on each release. "
            "Best when all plugins are tightly coupled and released together."
        )
        msg_lines.append("")
        msg_lines.append("TO CONVERT THIS MARKETPLACE AUTOMATICALLY:")
        msg_lines.append("  Run the cpv-plugin-fixer-agent agent: /cpv-fix-validation <report.json>")
        msg_lines.append(
            "  When it sees an 'architecture' finding of this type, it will "
            "ask which layout you want and perform the conversion: for Layout A, "
            "it runs `git subtree split` per plugin + `gh repo create` + rewrites "
            "marketplace.json. For Layout B, it scaffolds the missing CI/publish/"
            "cliff/CHANGELOG files and commits them."
        )
        msg_lines.append("")
        msg_lines.append(
            "See skills/cpv-create-plugin/references/marketplace-layouts.md for the "
            "full manual migration procedure if you prefer to do it yourself."
        )
        results.append(
            ValidationResult(
                level="WARNING",
                category="architecture",
                message="\n".join(msg_lines),
                file=json_path,
                suggestion="Run /cpv-fix-validation to convert this marketplace to Layout A or Layout B automatically.",
            )
        )
    return results


# =============================================================================
# CLI Interface
# =============================================================================


def format_report(report: ValidationReport, verbose: bool = False) -> str:
    """Format the validation report for display."""
    lines: list[str] = []

    # Header
    lines.append("=" * 60)
    lines.append("Marketplace Validation Report")
    lines.append("=" * 60)
    lines.append(f"Path: {report.marketplace_path}")
    if report.marketplace_name:
        lines.append(f"Name: {report.marketplace_name}")
    lines.append(f"Plugins Found: {len(report.plugins_found)}")
    if report.plugins_found:
        lines.append(f"  - {', '.join(report.plugins_found)}")
    lines.append("")

    # Group results by level. NIT and WARNING used to be dropped entirely here —
    # a NIT or WARNING finding (e.g. the demoted missing-'repository' WARNING)
    # appeared in neither the counts nor the detail sections, so it was silently
    # invisible in the default human output (audit MEDIUM finding).
    critical = [r for r in report.results if r.level == "CRITICAL"]
    major = [r for r in report.results if r.level == "MAJOR"]
    minor = [r for r in report.results if r.level == "MINOR"]
    nit = [r for r in report.results if r.level == "NIT"]
    warning = [r for r in report.results if r.level == "WARNING"]
    info = [r for r in report.results if r.level == "INFO"]

    # Summary
    lines.append(f"Critical Issues: {len(critical)}")
    lines.append(f"Major Issues: {len(major)}")
    lines.append(f"Minor Issues: {len(minor)}")
    lines.append(f"Nits: {len(nit)}")
    lines.append(f"Warnings: {len(warning)}")
    if verbose:
        lines.append(f"Info: {len(info)}")
    lines.append("")

    # Details
    def format_result(r: BaseValidationResult) -> list[str]:
        category = getattr(r, "category", "")
        category_str = f" [{category}]" if category else ""
        result_lines = [f"  [{r.level}]{category_str} {r.message}"]
        file_val = getattr(r, "file", None) or getattr(r, "file_path", None)
        line_val = getattr(r, "line", None) or getattr(r, "line_number", None)
        if file_val:
            loc = str(file_val)
            if line_val:
                loc += f":{line_val}"
            result_lines.append(f"    Location: {loc}")
        suggestion = getattr(r, "suggestion", None)
        if suggestion:
            result_lines.append(f"    Suggestion: {suggestion}")
        return result_lines

    if critical:
        lines.append("--- CRITICAL ISSUES ---")
        for r in critical:
            lines.extend(format_result(r))
        lines.append("")

    if major:
        lines.append("--- MAJOR ISSUES ---")
        for r in major:
            lines.extend(format_result(r))
        lines.append("")

    if minor:
        lines.append("--- MINOR ISSUES ---")
        for r in minor:
            lines.extend(format_result(r))
        lines.append("")

    if nit:
        lines.append("--- NITS ---")
        for r in nit:
            lines.extend(format_result(r))
        lines.append("")

    if warning:
        lines.append("--- WARNINGS ---")
        for r in warning:
            lines.extend(format_result(r))
        lines.append("")

    if verbose and info:
        lines.append("--- INFO ---")
        for r in info:
            lines.extend(format_result(r))
        lines.append("")

    # Final status
    lines.append("=" * 60)
    if report.has_critical:
        lines.append("RESULT: FAILED (critical issues found)")
    elif report.has_major:
        lines.append("RESULT: FAILED (major issues found)")
    elif report.has_minor:
        lines.append("RESULT: PASSED with warnings")
    else:
        lines.append("RESULT: PASSED")

    # v2.81.0 (TRDD-c0ee9543, Phase E / GAP-15) — when MKPL-* findings
    # exist, point the user at /cpv-doctor for deeper diagnosis. Catches
    # the install-failure scenario before it becomes user-facing.
    has_mkpl_finding = any("RC-MKPL-" in (getattr(r, "message", "") or "") for r in report.results)
    if has_mkpl_finding:
        lines.append("")
        lines.append(
            "HINT: marketplace cross-check findings detected. Run "
            "`/cpv-doctor <marketplace-path>` (main-menu row 7) to "
            "surface install-resolver-blocking drift (name/version/"
            "unknown-field) BEFORE the next `claude plugin install` "
            "fails. Fix recipes: "
            "skills/cpv-fix-validation/references/marketplace-upstream-drift.md"
        )
    lines.append("=" * 60)

    return "\n".join(lines)


def main() -> int:
    """Main entry point for CLI.

    First action: verify CPV's own source has not been tampered with
    by checking each validator file's SHA256 against the GitHub
    canonical manifest. Exits with code 2 on mismatch.
    """
    from _plugin_verify_hashes import verify_self_integrity  # noqa: PLC0415

    verify_self_integrity(quiet=True)

    from cpv_validation_common import launcher_epilog

    parser = argparse.ArgumentParser(
        description="Validate Claude Code plugin marketplace configuration",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Exit codes:
  0 - All checks passed
  1 - Critical issues found
  2 - Major issues found
  3 - Minor issues only

Examples:
  %(prog)s ./my-marketplace
  %(prog)s ./my-marketplace/marketplace.json --verbose
  %(prog)s ./my-marketplace --json

"""
        + launcher_epilog("marketplace"),
    )
    parser.add_argument(
        "marketplace_path",
        type=Path,
        help="Path to marketplace directory or marketplace.json file",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="Show all issues including info level",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Output results as JSON",
    )
    parser.add_argument("--strict", action="store_true", help="Strict mode — NIT issues also block validation")
    parser.add_argument(
        "--report", type=str, default=None, help="Save detailed report to file, print only summary to stdout"
    )

    args = parser.parse_args()

    # Resolve to absolute path so relative_to() works correctly
    marketplace_path = args.marketplace_path.resolve()
    # lane-534 / TRDD-HD4ANIV5: the marketplace tree leaves CPV own PATH before any program starts.
    from cpv_validation_common import harden_process_path  # noqa: PLC0415

    harden_process_path([marketplace_path, args.marketplace_path])

    # Verify path exists and contains marketplace content
    early_error = None
    if not marketplace_path.exists():
        early_error = f"Error: {marketplace_path} does not exist"
    elif (
        marketplace_path.is_dir()
        and not (marketplace_path / "marketplace.json").exists()
        and not (marketplace_path / ".claude-plugin" / "marketplace.json").exists()
    ):
        early_error = f"Error: No marketplace.json found at {marketplace_path}. Expected marketplace.json at root or in .claude-plugin/"
    elif marketplace_path.is_file() and marketplace_path.name != "marketplace.json":
        early_error = f"Error: {marketplace_path} is not a marketplace.json file"

    if early_error:
        if args.report:
            report_path = Path(args.report)
            _atomic_write_text(report_path, f"# Marketplace Validation\n\nCRITICAL: {early_error}\n")
            print("Marketplace Validation: FAIL (critical)")
            print("  CRITICAL:1")
            print(f"  Report: {report_path}")
        else:
            print(early_error, file=sys.stderr)
        return 1

    # Run validation
    report = validate_marketplace(marketplace_path)

    # Output results
    if args.json:
        output = {
            "marketplace_path": str(report.marketplace_path),
            "marketplace_name": report.marketplace_name,
            "plugins_found": report.plugins_found,
            "results": [
                {
                    "level": r.level,
                    "category": r.category,
                    "message": r.message,
                    "file_path": r.file_path,
                    "line_number": r.line_number,
                    "suggestion": r.suggestion,
                }
                for r in report.results
                if isinstance(r, MarketplaceValidationResult)
            ],
            "summary": {
                "critical": sum(1 for r in report.results if r.level == "CRITICAL"),
                "major": sum(1 for r in report.results if r.level == "MAJOR"),
                "minor": sum(1 for r in report.results if r.level == "MINOR"),
                # NIT and WARNING were previously absent from the summary
                # counts even though they appear in `results` — a consumer
                # reading only `summary` could not see them (audit finding).
                "nit": sum(1 for r in report.results if r.level == "NIT"),
                "warning": sum(1 for r in report.results if r.level == "WARNING"),
                "info": sum(1 for r in report.results if r.level == "INFO"),
            },
            "exit_code": report.exit_code_strict() if args.strict else report.exit_code,
        }
        print(json.dumps(output, indent=2))
    elif args.report:
        _atomic_write_text(Path(args.report), format_report(report, args.verbose))
        print_compact_summary(report, "Marketplace Validation", Path(args.report), plugin_path=args.marketplace_path)
    else:
        print(format_report(report, args.verbose))

    return report.exit_code_strict() if args.strict else report.exit_code


if __name__ == "__main__":
    sys.exit(main())
