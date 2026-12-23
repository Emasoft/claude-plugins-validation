#!/usr/bin/env python3
"""Single-source-of-truth lint engine for CPV.

Replaces the standalone `lint_files.py` orchestrator and the inline lint
pieces of `validate_plugin.py:validate_scripts()`. The engine

  - walks the gitignore-filtered tree once via `GitignoreFilter`,
  - resolves every linter through `cpv_validation_common.resolve_tool_command`
    so missing tools auto-route via uvx / bunx / npx / docker without
    polluting the user's machine,
  - emits findings into a `ValidationReport` so downstream consumers
    (validate_plugin / publish gates / pre-push hooks) get a uniform
    severity surface (CRITICAL / MAJOR / MINOR / WARNING / INFO).

Strict-by-default: a missing linter for ANY detected language raises a
MAJOR finding and `lint_repo()` returns False. Pass
`strict_missing_tools=False` to demote those to WARNING for local dev.

Public API:

    detect_languages(plugin_root, *, gi=None) -> dict[str, list[Path]]
    lint_repo(plugin_root, report, *, strict_missing_tools=True,
              languages=None) -> bool
    lint_python(repo_root, files, report, *, strict_missing_tools=True) -> bool
    lint_javascript(...)  lint_shell(...)  lint_go(...)  lint_rust(...)
    lint_markdown(...)    lint_json(...)   lint_yaml(...) lint_dockerfile(...)
    lint_xml(...)         lint_css(...)    lint_html(...) lint_sql(...)
    lint_toml(...)        lint_powershell(...)

Each per-language helper returns True iff no MAJOR/CRITICAL finding was
added for files in that language. Tests can mock `_resolve` to simulate
unavailable tools without touching the host environment.
"""

from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from pathlib import Path
from typing import Any

# Local helpers — the scripts/ dir is on sys.path when validate_plugin.py
# imports us; tests insert it explicitly via conftest.
import cpv_lint_sandbox as lint_sandbox
from cpv_scanner_cache import (
    CacheKey,
    ScannerCache,
    get_scanner_version,
    sha256_of_args,
    tree_merkle,
    version_probe_failure,
)
from cpv_validation_common import (
    ValidationReport,
    ValidationResult,
    git_proves_tree,
    normalize_level,
    resolve_tool_command,
)
from gitignore_filter import GitignoreFilter

# markdownlint-cli2 finding shape: "<path>.md[x]:<line>[:<col>] <severity> MD<NNN>".
# Anything that does not match (uv installer chatter "Resolving dependencies",
# "Resolved, downloaded and extracted N", "Saved lockfile", etc.) is NOT a
# markdownlint finding and must not leak through as a NIT report entry.
#
# The extension alternation MUST cover every suffix `detect_languages`
# buckets into "markdown" — that is `*.md` AND `*.mdx` (see the collect()
# call below). A bare `\.md:` anchor silently DROPPED every finding on a
# `.mdx` file (the char after ".md" is "x", not ":"), so markdownlint
# complaints about `.mdx` sources never reached the report when any `.md`
# finding also surfaced (the raw-output safety net only fires when NOTHING
# matched). `\.mdx?:` matches both `.md:` and `.mdx:`; keep it in sync with
# the markdown collect() patterns if a new markdown suffix is ever added.
_MARKDOWNLINT_FINDING_RE = re.compile(r"\.mdx?:\d+(?::\d+)?\s+(?:error|warning|info)\s+MD\d+")
# Rule id of a finding line (e.g. `MD013`), for the per-rule summary (issue #252).
_MARKDOWNLINT_RULE_RE = re.compile(r"(?<=\s)MD\d+")

# htmlhint (and some other CLIs) colorize stdout with ANSI SGR escapes; strip
# them so captured finding lines are readable and prefix-matching (banner /
# summary detection) is not defeated by a leading color code (issue #132).
_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

# Content fingerprint of THIS lint-engine module, folded into every lint cache
# key (see _build_cache_key). The lint cache is content + external-tool-version
# keyed, but CPV's own output-PROCESSING logic (banner filtering, finding
# parsing, severity mapping) lives here — a fix to it (e.g. issue #132's
# htmlhint banner strip) would otherwise be MASKED for warm-cache users until
# the file content or the external tool version happened to change. Hashing the
# module invalidates the lint cache exactly when this logic changes (precise —
# unlike folding the plugin version, which would bump every release regardless
# of whether the lint logic actually moved).
try:
    _LINT_ENGINE_CODE_REV = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:16]
except OSError:
    _LINT_ENGINE_CODE_REV = "unknown"

# TRDD-Y633WUHQ S4: the sandbox module and the CPV-owned configs decide what runs as much as this module does,
# so their content is folded into every lint cache key too (a config edit must never serve a warm entry).
try:
    _SANDBOX_CODE_REV = hashlib.sha256(Path(lint_sandbox.__file__).read_bytes()).hexdigest()[:16]
    _CONFIG_CODE_REV = hashlib.sha256(
        b"".join(p.read_bytes() for p in sorted(lint_sandbox.CONFIG_DIR.iterdir()) if p.is_file())
    ).hexdigest()[:16]
except OSError:
    _SANDBOX_CODE_REV = "unknown"
    _CONFIG_CODE_REV = "unknown"

# Issue #113: MD004 (ul-style) in markdownlint's default `consistent` mode is
# poisoned by a stray MINORITY marker. A hard-wrapped prose line that happens to
# begin `+ ` (or `* `) is parsed by CommonMark as a list item, which sets the
# file's expected ul-style — then EVERY healthy bullet of the majority style is
# flagged, producing N near-identical NITs that point at the healthy bullets,
# not the one stray marker. We collapse repeated same-signature MD004 findings
# WITHIN a single file to one explanatory NIT (the inconsistency still surfaces
# ONCE — a visible NIT, never suppressed — so a genuine mixed-marker file is
# still reported). The dedup key is (file path, `[Expected: X; Actual: Y]`
# signature). Pinning MD004 to a single style was rejected: it would flag every
# `*`-style file CPV lints (its own + third-party) — a style imposition, where
# `consistent` mode (the markdownlint default) correctly leaves each file's
# marker choice alone and only flags genuine within-file inconsistency.
_MD004_DEDUP_RE = re.compile(
    r"^(?P<file>.+?\.mdx?):\d+(?::\d+)?\s+(?:error|warning|info)\s+MD004/ul-style"
    r".*?(?P<sig>\[Expected:[^\]]*\])"
)

# Tool/environment CRASH signatures (issue #84). When markdownlint-cli2 is
# launched via `bunx`/`npx` and its ESM imports fail (e.g. `bunx` resolves the
# package up into an unrelated ANCESTOR `package.json` with a broken
# `node_modules`), markdownlint never runs and emits a Node crash stack instead
# of MD### findings. That is an ENVIRONMENT failure, not a lint violation — it
# must surface as a WARNING (never blocks `--strict`), not a NIT (which does).
# This regex is consulted ONLY in the `surfaced == 0` fallback below, so a real
# MD### finding line (which matches `_MARKDOWNLINT_FINDING_RE`, surfaced > 0) can
# never reach — and so can never be suppressed by — this discriminator.
_MARKDOWNLINT_TOOL_CRASH_RE = re.compile(
    r"ERR_MODULE_NOT_FOUND|ERR_REQUIRE_ESM|Cannot find (?:module|package)"
    r"|MODULE_NOT_FOUND|node:internal/|ERR_PACKAGE_PATH_NOT_EXPORTED"
    r"|Error \[ERR_|npm error|command not found|No such file or directory",
    re.IGNORECASE,
)

# Issue #129 (reopened): xmllint now resolves via the docker fallback on a bare
# CI runner (no native `xmllint`, docker present). `docker run` auto-pulls the
# alpine image and its registry/daemon progress lands on the SAME stderr as
# xmllint's diagnostics — so `_lint_xml` must triage stderr into three kinds:
# container/tool INFRASTRUCTURE noise (never a finding), a NON-FATAL xmllint
# WARNING (surface, never block), and a GENUINE xmllint validation ERROR (a real
# MAJOR). These three regexes do that triage; they classify ONLY xmllint stderr
# and are consulted nowhere else.

# (a) Docker / registry / daemon output emitted by `docker run` while pulling
# the image (and a couple of daemon-connectivity failures). NONE of these is a
# statement about the user's XML. The final alternative matches a bare layer-id
# progress line ("<12+hex>: Pulling fs layer", "<hash>: Download complete",
# "<hash>: Already exists", …) — a 12+ hex-char id at the start of the line
# followed by ':' — which is how Docker reports per-layer pull progress.
_XMLLINT_INFRA_NOISE_RE = re.compile(
    r"Unable to find image"
    r"|Pulling from"
    r"|Pulling fs layer"
    r"|Verifying Checksum"
    r"|Download complete"
    r"|Downloading"
    r"|Already exists"
    r"|Pull complete"
    r"|Extracting"
    r"|Waiting"
    r"|Retrying"
    r"|Digest:"
    r"|Status:"
    r"|docker:"
    r"|Cannot connect to the Docker daemon"
    r"|error during connect"
    r"|^[0-9a-f]{12,}:\s",
    re.IGNORECASE,
)

# (b1) A GENUINE xmllint validation diagnostic. xmllint's real `--noout`
# findings reference the file and a line number and carry one of these markers
# (`f.xml:12: parser error : Opening and ending tag mismatch`, `Premature end of
# data`, a bare `: error :`, …). These are the only lines that fire a MAJOR.
_XMLLINT_REAL_ERROR_RE = re.compile(
    r"parser error"
    r"|:\s*error\b"
    r"|\berror:"
    r"|Opening and ending tag mismatch"
    r"|Premature end of data"
    r"|Extra content at the end"
    r"|Start tag expected"
    r"|xmlParseEntityRef"
    r"|not well-formed",
    re.IGNORECASE,
)

# (b2) A NON-FATAL xmllint WARNING — most commonly an external DTD/entity that
# an offline runner could not fetch (`warning: failed to load external entity
# "…/pom.xml"`). The document is still well-formed; this is reported but never
# blocks. Checked AFTER the real-error regex so a line carrying both an error
# and the word "warning" is still treated as the error it is.
_XMLLINT_WARNING_RE = re.compile(
    r"\bwarning:" r"|failed to load external entity",
    re.IGNORECASE,
)

# ruff concise finding shape: "<path>:<line>[:<col>]: <code> <message>".
# Group 1 captures the full path (non-greedy up to the ":<line>[:<col>]:"
# suffix), so a Windows drive letter ("C:\\…") stays attached to its path
# instead of being shorn off at the first colon, and prose lines that happen
# to contain a colon but no ":<line>:" suffix (ruff's own summary text) never
# masquerade as a file. The numeric suffix is the discriminator.
_RUFF_CONCISE_FINDING_RE = re.compile(r"^(.+?):\d+(?::\d+)?:\s")

# Issue #108: a ruff `--output-format=concise` line, fully decomposed so the
# report can show the rule code, line:col, AND the message for EVERY finding
# (the bare "<N> error(s) in <file>" count made every consumer re-run ruff to
# learn what the finding was). Groups: 1=path, 2=line, 3=col (optional),
# 4=rule code (e.g. F401 / I001 / E701), 5=the human message (which may begin
# with ruff's "[*]" auto-fixable marker — kept verbatim). The rule-code group
# is `[A-Z]{1,4}\d+` (ruff codes are an uppercase prefix + digits); a line that
# matches `_RUFF_CONCISE_FINDING_RE` but NOT this (no recognizable code, e.g. a
# future ruff format tweak) still falls back to the count path, so no finding is
# ever silently dropped. The path group is non-greedy up to the ":<line>:"
# suffix for the same Windows-drive-letter reason as the concise regex above.
_RUFF_CONCISE_FINDING_FULL_RE = re.compile(
    r"^(?P<path>.+?):(?P<line>\d+)(?::(?P<col>\d+))?:\s+(?P<code>[A-Z]{1,4}\d+)\s+(?P<msg>.*)$"
)

# Display labels for `[REPO LINT][PYTHON]` style section headers when
# the engine is invoked from validate_plugin.py — kept short so the
# output stays compact in CI logs.
_LANG_LABEL: dict[str, str] = {
    "python": "PYTHON",
    "javascript": "JS/TS",
    "shell": "SHELL",
    "go": "GO",
    "rust": "RUST",
    "markdown": "MD",
    "json": "JSON",
    "yaml": "YAML",
    "dockerfile": "DOCKER",
    "xml": "XML",
    "css": "CSS",
    "html": "HTML",
    "sql": "SQL",
    "toml": "TOML",
    "powershell": "PS",
}

# Per-language tool name passed to `resolve_tool_command` and surfaced in
# the missing-tool finding text. Some languages need >1 tool (Python uses
# ruff + mypy) — only the PRIMARY tool is recorded here; the secondary
# is reported via `report.minor(...)` from inside the lint function.
_PRIMARY_TOOL: dict[str, str] = {
    "python": "ruff",
    "javascript": "eslint",
    "shell": "shellcheck",
    "go": "gofmt",
    "rust": "cargo",
    "markdown": "markdownlint-cli2",
    "json": "json",  # stdlib — never missing
    "yaml": "yamllint",
    "dockerfile": "hadolint",
    "xml": "xmllint",
    "css": "stylelint",
    "html": "htmlhint",
    "sql": "sqlfluff",
    "toml": "tomllib",  # stdlib in Python 3.11+
    "powershell": "PSScriptAnalyzer",
}


# ---------------------------------------------------------------------------
# Tool resolution
# ---------------------------------------------------------------------------


def _resolve(tool_name: str) -> list[str] | None:
    """Resolve a tool to its argv prefix.

    Wraps `resolve_tool_command` with two safety nets:

    1. `ValueError` is raised by smart_exec for tools that aren't in TOOL_DB
       (go, gofmt, cargo, markdownlint). Catch it and fall back to
       `shutil.which` so the engine still works when those toolchains are
       installed natively.
    2. `None` is returned when no executor is available — callers either
       fail strict (MAJOR + False) or warn-skip (WARNING + True).
    """
    try:
        cmd = resolve_tool_command(tool_name)
    except ValueError:
        cmd = None
    if cmd:
        return cmd
    # Fallback for tools not in TOOL_DB but installed locally.
    local = shutil.which(tool_name)
    if local:
        return [local]
    return None


def _tool_missing(
    report: ValidationReport,
    *,
    lang: str,
    tool: str,
    file_count: int,
    strict: bool,
) -> None:
    """Emit a uniform missing-tool finding.

    Cross-platform note: tools like ``shellcheck`` aren't natively
    packaged on Windows (no homebrew/apt equivalent without scoop/WSL).
    On Windows we always demote to WARNING regardless of strict mode so
    Windows users aren't blocked from publishing — they get a
    documentation pointer instead of a hard MAJOR finding.
    """
    import sys

    msg = (
        f"Missing linter for {lang}: {tool} (needed for {file_count} file(s)) — "
        "install it locally or rely on uvx / bunx / npx / docker fallback. "
        "Pass strict_missing_tools=False (or --soft-missing-linters in publish.py) "
        "to demote to WARNING."
    )
    # Windows-specific: shellcheck has no native MSI installer. Don't
    # block Windows users on a tool that POSIX systems package by default.
    windows_only_unavailable = {"shellcheck"}
    if sys.platform == "win32" and tool in windows_only_unavailable:
        msg += (
            " (On Windows: install via `scoop install shellcheck` or run "
            "the plugin's CI under WSL/Linux — auto-demoted to WARNING here.)"
        )
        report.warning(msg)
        return
    if strict:
        report.major(msg)
    else:
        report.warning(msg)


# ---------------------------------------------------------------------------
# Hardened linter subprocess runner (issue #74)
# ---------------------------------------------------------------------------
#
# Every linter spawn in this module routes through `_run_linter`. Without it,
# a per-linter spawn on a bare CI runner (no TTY, cold tool cache) can hang
# FOREVER even though a `timeout=` is set, for two reasons:
#
#   1. No `stdin` redirect — when the linter (or the `uvx`/`npx`/`bunx`
#      first-run fetcher that `smart_exec.choose_best` falls back to) prompts,
#      it blocks on a stdin that never delivers EOF in a no-TTY environment.
#   2. A forked GRANDCHILD outlives the timeout — `subprocess.run`'s own
#      timeout kills only the DIRECT child, then `communicate()` keeps reading
#      the captured stdout/stderr pipe; a surviving grandchild (the `uvx`/`npx`
#      download process) that inherited that pipe keeps it open, so the read
#      blocks PAST the deadline. This is the exact "timeout set but it still
#      hangs + orphan `uv`/`python` children on cancel" signature in issue #74.
#
# `_run_linter` closes both holes universally:
#   * `stdin=subprocess.DEVNULL` — instant EOF, so nothing can ever block on
#     stdin (the cheapest, broadest fix).
#   * non-interactive env — `CI=1`, `DEBIAN_FRONTEND=noninteractive`,
#     `NPM_CONFIG_YES=true`, `PIP_NO_INPUT=1`, `UV_NO_PROGRESS=1`,
#     `GIT_TERMINAL_PROMPT=0` — belt-and-braces so a fetcher that consults
#     these instead of the TTY also stays silent and non-blocking.
#   * a NEW PROCESS GROUP / SESSION (`start_new_session=True`) plus, on
#     timeout, killing the WHOLE group — so a forked grandchild that inherited
#     the pipe is terminated and the read unblocks at the deadline instead of
#     hanging forever.
#
# It returns a `subprocess.CompletedProcess`-shaped object so call sites read
# `.returncode` / `.stdout` / `.stderr` exactly as before, and it re-raises
# `subprocess.TimeoutExpired` so each linter's existing
# `except subprocess.TimeoutExpired: report.warning(...)` handler keeps
# working unchanged.

# Environment overrides forced on every linter spawn so a missing tool that
# routes through a first-run fetcher (uvx / npx / bunx / pipx) can never stop
# to ask a question on a runner with no TTY.
_NONINTERACTIVE_ENV: dict[str, str] = {
    "CI": "1",
    "DEBIAN_FRONTEND": "noninteractive",
    "NPM_CONFIG_YES": "true",  # npx/npm: auto-confirm package install
    "PIP_NO_INPUT": "1",  # pip: never prompt
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PYTHONUNBUFFERED": "1",
    "UV_NO_PROGRESS": "1",  # uv/uvx: no interactive progress bar
    "GIT_TERMINAL_PROMPT": "0",  # any git fetch: fail instead of prompting
    "HOMEBREW_NO_AUTO_UPDATE": "1",
}

# Issue #235: signature of the `bunx` package-cache race seen when several
# linters first-run in parallel. "Resolving dependencies" alone is normal
# chatter, so it only counts on a failed run that produced no markdownlint
# finding line.
_BUNX_CACHE_RACE_RE = re.compile(r"EEXIST|Failed to link", re.IGNORECASE)
_BUNX_RESOLVING_RE = re.compile(r"Resolving dependencies", re.IGNORECASE)
_BUNX_RETRY_LOCK = threading.Lock()


def _bunx_cache_race_in(output: str) -> bool:
    """True when `output` carries the bunx cache-race signature (issue #235)."""
    if _BUNX_CACHE_RACE_RE.search(output):
        return True
    return bool(_BUNX_RESOLVING_RE.search(output)) and not _MARKDOWNLINT_FINDING_RE.search(output)


def _is_bunx_cache_race(cmd: list[str], result: subprocess.CompletedProcess[str]) -> bool:
    """True when a failed bunx / `bun x` spawn died on the package-cache race."""
    if not cmd or Path(cmd[0]).name not in ("bunx", "bun") or result.returncode == 0:
        return False
    return _bunx_cache_race_in(f"{result.stderr or ''}\n{result.stdout or ''}")


# Hard ceiling applied to EVERY linter spawn (issue #148). The per-linter call
# sites set the minimum deadline. A runtime override may extend it, but must
# not shorten it and turn an incomplete lint into a non-blocking warning.
# Per-spawn limits keep a stuck linter from consuming the entire CI job.
_REPO_LINT_TIMEOUT_ENV = "PLUGIN_REPO_LINT_TIMEOUT"

# Default per-linter spawn ceiling. MUST stay strictly below the smallest
# plausible outer timeout around a whole validate run (harnesses wrap
# validate_plugin in 120s; publish gates are larger) — if the two are equal,
# the outer clock, started first, always expires before this inner deadline
# and every linter's own timeout handling (the second try and its NOT CHECKED
# finding) is unreachable dead code (TRDD-1VU6Y5MS).
_LINTER_TIMEOUT_DEFAULT = 110.0
# Per-FILE linters (shellcheck/hadolint/xmllint/PSScriptAnalyzer) get a smaller
# ceiling: one file's hang should not eat the whole per-linter budget. Same
# nesting invariant applies — also strictly below the outer bound.
_LINTER_PER_FILE_TIMEOUT_DEFAULT = 60.0


def _effective_timeout(call_site_default: float) -> float:
    """Use a finite extension or the CPV-owned call-site deadline."""
    raw = os.environ.get(_REPO_LINT_TIMEOUT_ENV, "").strip()
    if not raw:
        return call_site_default
    try:
        override = float(raw)
    except ValueError:
        return call_site_default
    return override if call_site_default < override < float("inf") else call_site_default


# Aggregate wall-clock ceiling for the WHOLE REPO LINT phase (issue #162). The
# #148 per-linter ceiling bounds each linter spawn, but NOT their SUM: ~17 linters
# each capped at 60-180s is ~34 min, and on a cold CI runner uv/npm serialize the
# concurrent first-run `uvx`/`npx` fetches on a global cache lock — so the parallel
# fan-out degrades toward serial and the phase marches to ~27-34 min, past the CI
# job's own `timeout-minutes`. GitHub then SIGKILLs the job, leaving the orphaned
# `uv`/`python` children seen in #162. This budget caps the SUM so the phase can
# NEVER approach the job wall-clock, no matter how many linters go cold at once.
_REPO_LINT_PHASE_TIMEOUT_ENV = "PLUGIN_REPO_LINT_PHASE_TIMEOUT"
# 600s: ~17× the ~35s warm run and ~4× a plausibly-slow-but-healthy cold run, yet
# well under the typical 25-30 min validate-job ceiling — so it will not false-skip
# a healthy cold run, but always fires before the job timeout on a cold linter storm.
_DEFAULT_PHASE_TIMEOUT = 600.0


def _phase_timeout() -> float:
    """Resolve the aggregate wall-clock budget for the whole REPO LINT phase.

    Returns ``PLUGIN_REPO_LINT_PHASE_TIMEOUT`` (seconds, float) when set to a
    positive number; otherwise ``_DEFAULT_PHASE_TIMEOUT``. An empty, zero,
    negative, or non-numeric value falls back to the default — mirroring
    ``_effective_timeout`` so a typo can never DISABLE the guard or set a
    near-zero ceiling that skips every language.
    """
    raw = os.environ.get(_REPO_LINT_PHASE_TIMEOUT_ENV, "").strip()
    if not raw:
        return _DEFAULT_PHASE_TIMEOUT
    try:
        override = float(raw)
    except ValueError:
        return _DEFAULT_PHASE_TIMEOUT
    return override if override > 0 else _DEFAULT_PHASE_TIMEOUT


def _phase_budget_skip_message(budget: float, uncollected: list[str]) -> str:
    """Describe incomplete lint result collection (issue #162)."""
    language_names = ", ".join(uncollected)
    return (
        f"REPO LINT phase budget ({budget:g}s) exhausted (issue #162; "
        f"{_REPO_LINT_PHASE_TIMEOUT_ENV}). Validation is incomplete. "
        f"Uncollected language results: {language_names}."
    )


def _repo_lint_disabled() -> bool:
    """True when ``PLUGIN_SKIP_REPO_LINT`` opts out of the whole REPO LINT phase.

    Mirrors the ``PLUGIN_SKIP_GITHUB_INTEGRITY`` opt-out (issue #148): a
    downstream CI that already runs its own linter (e.g. Mega-Linter) sets
    ``PLUGIN_SKIP_REPO_LINT=1`` so CPV's 15-language pass is not a redundant
    second lint that can also hang on a cold runner. Any truthy value
    (``1``/``true``/``yes``/``on``, case-insensitive) disables the phase; unset
    or a falsey value keeps it ON (the default — linting still happens).
    """
    return os.environ.get("PLUGIN_SKIP_REPO_LINT", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def _run_linter(
    cmd: list[str],
    *,
    timeout: float,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a linter (see `_spawn_linter_once`), retrying once on a bunx cache race."""
    result = _spawn_linter_once(cmd, timeout=timeout, cwd=cwd)
    # Why (issue #235): parallel `bunx` first runs race on the shared package
    # cache (EEXIST / "Failed to link"). The race is transient, so retry ONCE
    # under a process-wide lock: concurrent retries cannot re-race each other
    # and the first retry warms the cache for the rest. Never loop — a
    # persistent failure is returned and reported by the caller as blocking.
    if _is_bunx_cache_race(cmd, result):
        with _BUNX_RETRY_LOCK:
            result = _spawn_linter_once(cmd, timeout=timeout, cwd=cwd)
    return result


def _spawn_linter_once(
    cmd: list[str],
    *,
    timeout: float,
    cwd: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a linter command so it can NEVER hang in a bare CI environment.

    Drop-in replacement for ``subprocess.run(cmd, capture_output=True,
    text=True, timeout=timeout[, cwd=cwd])`` with three anti-hang
    guarantees layered on (see the module section header for why each is
    load-bearing for issue #74):

      1. ``stdin=subprocess.DEVNULL`` — instant EOF; nothing can block on a
         missing TTY.
      2. ``_NONINTERACTIVE_ENV`` merged over ``os.environ`` — first-run
         tool fetchers (uvx/npx/bunx/pipx) stay non-interactive.
      3. a new process group (``start_new_session=True``); on
         ``TimeoutExpired`` the WHOLE group is killed, so a forked
         grandchild holding the captured pipe cannot keep the read alive
         past the deadline.

    Raises ``subprocess.TimeoutExpired`` on deadline (after killing the
    group) so each caller's existing ``except subprocess.TimeoutExpired``
    branch fires exactly as before.

    The effective deadline defaults to the call-site ``timeout``. A finite
    ``PLUGIN_REPO_LINT_TIMEOUT`` can extend it (issue #148), not shorten it.

    ``cwd`` is optional in the signature but NOT in spirit (issue #200):
    every call site MUST pass the tree being validated, because a linter's
    config discovery is anchored to its working directory, not to the file
    paths it is handed — pyright's project root IS its cwd, mypy reads
    ``mypy.ini`` / ``pyproject.toml`` from the current directory, hadolint
    reads ``.hadolint.yaml`` from it, and shellcheck ``-x`` resolves a
    relative ``source`` against it. Launched from a scratch dir — the normal
    case for an agent or a CI wrapper — those lookups silently find nothing
    and the target's own configuration is never applied, so the verdict
    depends on where CPV happened to be started. ``lint_markdown`` is the ONE
    deliberate exception: it runs from an isolated empty temp dir on purpose
    (issue #84, for node module resolution) and passes absolute file paths,
    so its cwd cannot change WHICH files are linted.
    ``tests/test_issue_200_lint_cwd.py`` pins the invariant at source level so
    a linter added later cannot inherit the bug by omission.
    """
    # Enforce the per-call floor before starting the child.
    timeout = _effective_timeout(timeout)
    env = {**os.environ, **_NONINTERACTIVE_ENV}
    # Windows has no POSIX process groups / killpg; `start_new_session` is a
    # no-op-equivalent there. On Windows, `Popen.kill()` already terminates
    # the child, and `subprocess` cannot guarantee grandchild teardown without
    # a Job Object — acceptable, because the bare-CI hang reported in #74 is a
    # Linux runner and the stdin=DEVNULL + non-interactive env still apply.
    new_session = os.name == "posix"
    with subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        cwd=str(cwd) if cwd is not None else None,
        env=env,
        start_new_session=new_session,
    ) as proc:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            # Kill the ENTIRE process group so a forked grandchild (uvx/npx
            # fetcher) that inherited the captured pipe dies too — otherwise
            # the post-kill drain below would itself block forever, exactly
            # the bug we are fixing.
            _kill_process_tree(proc)
            # Drain whatever is buffered so the pipes close cleanly; the group
            # is dead now, so this returns promptly. Re-raise so the caller's
            # TimeoutExpired handler runs.
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            raise
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _kill_process_tree(proc: subprocess.Popen) -> None:  # type: ignore[type-arg]
    """Best-effort kill of ``proc`` and its whole process group.

    On POSIX the child was started with ``start_new_session=True`` so it is
    the leader of its own group; ``killpg`` reaps every descendant the linter
    spawned (the uvx/npx download grandchild that causes issue #74's hang).
    Falls back to ``proc.kill()`` everywhere the group signal is unavailable
    or the group is already gone.
    """
    if os.name == "posix":
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass  # group already gone / not permitted — fall through to kill()
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


# ---------------------------------------------------------------------------
# Language detection
# ---------------------------------------------------------------------------

# Interpreter basename (version digits already stripped) -> the language bucket
# this engine lints. Deliberately SMALL: an interpreter we cannot lint must map
# to nothing, so a `#!/usr/bin/perl` file stays unlinted rather than being fed to
# ruff, which would answer with a wall of syntax errors.
_SHEBANG_INTERPRETERS = {
    "python": "python",
    "sh": "shell",
    "bash": "shell",
    "zsh": "shell",
    "dash": "shell",
    "ksh": "shell",
    "node": "javascript",
}




# --- TRDD-Y633WUHQ: every linter spawn goes through the lint sandbox -----------------------------------
# WHY (the security fix of this card): a linter loads code from the tree it is pointed at - eslint executes
# JS configs, mypy imports ``plugins=`` modules, markdownlint loads custom rules, cargo runs ``build.rs``. The
# owner decision (2026-11-29) is that CPV lints a per-tool temporary MIRROR of the files with CPV-owned configs
# and PATH binaries, from a cwd outside the plugin. ``cpv_lint_sandbox.run_tool`` is the one spawn point; this
# module only maps its rows onto the report.

# Map a sandbox row's severity onto the report API. SKIP_SEVERITY (MINOR) and a sandbox MAJOR both block under
# --strict; only an INFO exclusion is informational.
_SANDBOX_LEVELS = {
    "MAJOR": "major",
    "MINOR": "minor",
    "WARNING": "warning",
    "INFO": "info",
}


def _target_is_own_repo(plugin_root: Path) -> bool:
    """True only when ``plugin_root`` IS the CPV checkout holding the running scripts.

    WHY by inode identity (never a name, a marker file, an env var or the cwd): own_repo lifts the sys.prefix
    exemption, so it may be set for CPV's own publish gate alone; ``cpv_lint_sandbox._assert_own_repo`` enforces
    the same fact on the other side.
    """
    try:
        return os.path.samefile(plugin_root, lint_sandbox._own_repo_root())
    except OSError:
        return False


def _report_sandbox_row(report: ValidationReport, row: lint_sandbox.SandboxRow) -> None:
    """Record one sandbox row as a visible finding of the lint phase (never silence).

    WHY no default: an unmapped severity is a CPV bug, and silently downgrading it to a warning would hide the row
    (TRDD-Y633WUHQ F5). A timeout blocks like any other unchecked input, after a second try (``_run_on_mirror``).
    """
    getattr(report, _SANDBOX_LEVELS[row.severity])(row.message, row.path)

def _open_mirror(
    tool: str, plugin_root: Path, files: list[Path], report: ValidationReport
) -> tuple[lint_sandbox.Mirror | None, bool]:
    """``(mirror of files, False when one of its rows blocks)``; the rows are reported. The caller cleans it up.

    ``(None, False)`` when the sandbox refuses: the refusal is a blocking MAJOR row, never a clean 0.
    """
    try:
        mirror = lint_sandbox.build_mirror(plugin_root, [str(f) for f in files], tool)
    except lint_sandbox.SandboxError as exc:
        report.major(f"{tool}: the lint sandbox refused to run ({exc}); {len(files)} file(s) not linted (TRDD-Y633WUHQ)")
        return None, False
    ok = True
    for row in mirror.rows:
        _report_sandbox_row(report, row)
        ok = ok and row.severity not in ("MAJOR", lint_sandbox.SKIP_SEVERITY)
    return mirror, ok


def _run_on_mirror(
    tool: str,
    mirror: lint_sandbox.Mirror,
    paths: list[str],
    plugin_root: Path,
    report: ValidationReport,
    *,
    timeout: float,
    extra_args: tuple[str, ...] = (),
    own_repo: bool = False,
) -> tuple[lint_sandbox.ToolResult | None, bool]:
    """Lint ``paths`` of ``mirror`` through ``run_tool``: ``(result, ok)`` as in ``_run_sandboxed``."""
    # WHY _effective_timeout: PLUGIN_REPO_LINT_TIMEOUT (issue #148) may only EXTEND a deadline, and the sandbox is now
    # the spawn point, so the override must be resolved here or it stops applying.
    deadline = _effective_timeout(timeout)
    for tried in (deadline, deadline * lint_sandbox.SECOND_TRY_FACTOR):
        try:
            result = lint_sandbox.run_tool(
                tool,
                mirror,
                paths,
                target_root=plugin_root,
                timeout=tried,
                own_repo=own_repo,
                extra_args=extra_args,
            )
        except lint_sandbox.SandboxError as exc:
            report.major(
                f"{tool}: the lint sandbox refused to run ({exc}); {len(paths)} file(s) not linted (TRDD-Y633WUHQ)"
            )
            return None, False
        # WHY getattr: a test stand-in at the run_tool seam may not carry rows; a real ToolResult always does.
        rows = list(getattr(result, "rows", ()))
        if not any(row.code == "timed-out" for row in rows):
            break
    only = mirror.files.get(paths[0]) if len(paths) == 1 else None
    for row in rows:
        if row.code == "timed-out":
            row = dataclasses.replace(
                row,
                message=f"NOT CHECKED: {row.message}, also on a second try. This is no defect that was found: run again "
                f"on a quieter machine, or raise {_REPO_LINT_TIMEOUT_ENV}",
                path=row.path or only,
            )
        _report_sandbox_row(report, row)
    return result, not any(row.severity in ("MAJOR", lint_sandbox.SKIP_SEVERITY) for row in rows)


def _run_sandboxed(
    tool: str,
    plugin_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    timeout: float,
    extra_args: tuple[str, ...] = (),
    own_repo: bool = False,
) -> tuple[lint_sandbox.ToolResult | None, bool]:
    """Lint ``files`` of ``plugin_root`` through ``run_tool`` on a per-tool mirror.

    Returns ``(result, ok)``: ``result`` is None when nothing ran (the rows are already in ``report``), and
    ``ok`` is False when a sandbox row blocks (a refusal, a timeout, a cut-short run or an unmeasured tool).
    Every exception of the sandbox itself (``SandboxError`` from run_tool, build_mirror, ``_mirror_base``,
    ``_assert_own_repo``, ``_assert_cpv_origin`` or the drive-relative refusal) becomes a blocking MAJOR row,
    never a clean 0.
    """
    if not files:
        return None, True
    mirror, mirrored = _open_mirror(tool, plugin_root, files, report)
    if mirror is None:
        return None, False
    try:
        result, ok = _run_on_mirror(
            tool, mirror, mirror.paths(), plugin_root, report, timeout=timeout, extra_args=extra_args, own_repo=own_repo
        )
        return result, ok and mirrored
    finally:
        mirror.cleanup()


# The header of a cargo diagnostic, e.g. "warning: unused variable" or "error[E0425]: ...".
_CARGO_DIAGNOSTIC_RE = re.compile(r"^(?:error|warning)(?:\[[^\]]*\])?:")


def _silent_failure(tool: str, result: Any) -> str:
    """The finding text for a run that failed but printed no line the caller reports, so it never passes."""
    output = "\n".join((result.stderr or "", result.stdout or ""))
    detail = " | ".join(line.strip() for line in output.splitlines() if line.strip())
    return f"{tool} exited {result.returncode} without a finding line: {detail or 'no output'}"


def _sandbox_missing_tool(
    report: ValidationReport,
    *,
    lang: str,
    tool: str,
    file_count: int,
    strict: bool,
) -> None:
    """A missing tool row, then the engine's usual missing-tool finding."""
    _tool_missing(report, lang=lang, tool=tool, file_count=file_count, strict=strict)


def _lint_mypy_sandboxed(
    plugin_root: Path, files: list[Path], report: ValidationReport, *, own_repo: bool
) -> None:
    """mypy (R4): always mypy with the CPV-owned ini and the running interpreter, never pyright.

    WHY (R4, measured): the target config used to pick the type checker and mypy imported the target's
    ``plugins=`` module; ``--config-file`` plus ``--python-executable sys.executable`` removes both. The ini is
    passed through the tool policy's no-discovery args.
    """
    mypy_targets = [str(f) for f in files if _is_own_script(f, plugin_root)]
    if not mypy_targets:
        return
    resolved = _resolve("mypy")
    if not resolved:
        report.info("mypy not available locally or via uvx; skipping Python type check")
        return
    result, _ok = _run_sandboxed(
        "mypy",
        plugin_root,
        [Path(p) for p in mypy_targets],
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=("--ignore-missing-imports", "--exclude", "scripts_dev|docs_dev|builds_dev|tests_dev|tests/fixtures", "--python-executable", sys.executable),
        own_repo=own_repo,
    )
    if result is None or result.returncode is None:
        return
    if result.returncode == 0:
        report.passed(f"mypy passed for {len(mypy_targets)} script file(s)")
        return
    rows_before = len(report.results)
    for line in result.stdout.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith(("Success", "Found")):
            continue
        report.minor(f"Mypy: {stripped}")
    if len(report.results) == rows_before:
        report.minor(_silent_failure("mypy", result))


def _shebang_language(path: Path) -> str | None:
    """Return the lint bucket declared by a file's shebang, or None.

    Reads the first 256 bytes as BYTES and requires a literal `#!` at offset 0 —
    the kernel honours a shebang nowhere else, and staying in bytes means an
    arbitrary binary can never raise a decode error mid-scan.
    """
    try:
        with path.open("rb") as fh:
            head = fh.read(256)
    except OSError:
        return None  # vanished, unreadable, a device node — degrade, never explode
    if not head.startswith(b"#!"):
        return None

    line = head.split(b"\n", 1)[0].decode("utf-8", errors="replace")
    tokens = line[2:].replace("\t", " ").split()
    if not tokens:
        return None

    interpreter = tokens[0]
    if Path(interpreter).name == "env":
        # `env` is indirection, not the interpreter. Step over its own flags
        # (`env -S python3 -u`) and any VAR=value assignments (`env FOO=bar python3`).
        interpreter = ""
        for token in tokens[1:]:
            if token.startswith("-") or "=" in token:
                continue
            interpreter = token
            break
        if not interpreter:
            return None

    # `python3.12` and `python3` are both python; strip the version tail.
    name = Path(interpreter).name.rstrip("0123456789.")
    return _SHEBANG_INTERPRETERS.get(name)


def detect_languages(
    plugin_root: Path,
    *,
    gi: GitignoreFilter | None = None,
) -> dict[str, list[Path]]:
    """Walk the gitignore-filtered tree once and bucket files by language.

    Pre-filtering via `GitignoreFilter` is the only reliable way to keep
    nested .git/ trees (e.g. cloned reference repos under INPUT_DEV/) out
    of the scan — the underlying linters (ruff / eslint / gofmt) treat
    each nested .git/ as a separate root and ignore the parent .gitignore.
    """
    if gi is None:
        # TRDD-AQDK6633: .gitignore may hide a file only in a repository git proves; else nothing is ignored.
        gi = GitignoreFilter(plugin_root, tracked_safe=git_proves_tree(plugin_root) is None)

    languages: dict[str, list[Path]] = {}

    def collect(name: str, patterns: list[str]) -> None:
        out: list[Path] = []
        for pattern in patterns:
            # `rglob` yields directories too (pathlib parity, #187). These paths
            # are handed to real linters, and a directory named `Dockerfile` or
            # `vendor.py` would be invoked as if it were source.
            out.extend(p for p in gi.rglob(pattern) if p.is_file())
        if out:
            languages[name] = out

    collect("python", ["*.py"])
    collect("javascript", ["*.js", "*.ts", "*.jsx", "*.tsx"])
    collect("shell", ["*.sh", "*.bash"])
    collect("go", ["*.go"])
    collect("rust", ["*.rs"])
    collect("markdown", ["*.md", "*.mdx"])
    collect("json", ["*.json"])
    collect("yaml", ["*.yml", "*.yaml"])
    collect("dockerfile", ["Dockerfile", "Dockerfile.*", "*.dockerfile"])
    collect("xml", ["*.xml", "*.xhtml", "*.xsd", "*.xsl"])
    collect("css", ["*.css", "*.scss", "*.less"])
    collect("html", ["*.html", "*.htm"])
    collect("sql", ["*.sql"])
    collect("toml", ["*.toml"])
    collect("powershell", ["*.ps1", "*.psm1", "*.psd1"])

    # An extensionless script declares its language in a SHEBANG, not a suffix, so no
    # glob above can ever match it. That is not a corner case: `git-hooks/pre-push`
    # gates every push in this repo AND in every plugin CPV scaffolds, and one shipped
    # with a NameError while ruff, mypy, the whole suite and a full publish all reported
    # green — because `ruff check git-hooks/` found zero files and said "All checks
    # passed". A checker inspecting nothing looks exactly like a clean one.
    #
    # Scoped to suffix-less files on purpose: a `.txt` that happens to open with `#!` is
    # not a script, and widening this would feed prose to ruff. Files already claimed by
    # a glob bucket are skipped so suffix-less `Dockerfile` is not double-linted.
    already_bucketed = {p for bucket in languages.values() for p in bucket}
    for path in gi.rglob("*"):
        if path.suffix or path in already_bucketed:
            continue
        if not path.is_file():
            continue
        shebang_lang = _shebang_language(path)
        if shebang_lang is not None:
            languages.setdefault(shebang_lang, []).append(path)

    return languages


# ---------------------------------------------------------------------------
# 15 per-language linters — uniform signature
# ---------------------------------------------------------------------------


def _files_or_root(repo_root: Path, files: list[Path]) -> list[str]:
    """Return file paths for the linter, falling back to repo_root if empty.

    Tools like ruff / eslint / gofmt accept either a list of files or a
    directory; passing the gitignore-filtered file list is what blocks
    scanning into nested cloned repos. The fallback is only used when
    callers haven't done discovery (rare; the dispatcher always feeds
    a non-empty list).
    """
    if files:
        return [str(f) for f in files]
    return [str(repo_root)]


def _relpath(repo_root: Path, p: str) -> str:
    """Best-effort relative path; fall back to the original on ValueError."""
    try:
        return str(Path(p).resolve().relative_to(repo_root.resolve()))
    except (ValueError, OSError):
        return p


def _is_own_script(f: Path, repo_root: Path) -> bool:
    """True if ``f`` is a script under the repo's OWN ``scripts/`` tree.

    Test fixtures (e.g. ``tests/fixtures/<plugin>/scripts/...``) have
    ``scripts`` in their path-parts too, but they're checked-in foreign
    plugin source — their type errors are the foreign plugin author's
    responsibility, not CPV's. A file outside ``repo_root`` is never own.
    """
    # WHY root-relative: testing the ABSOLUTE parts let folders ABOVE the repo
    # (a checkout under ``.../tests/...`` or ``.../fixtures/...``, or a worktree
    # path) change the answer — same class as the CPV 5.25.0 hidden-ancestor
    # bug in validate_xref. Only components below ``repo_root`` count.
    try:
        parts = (f.parent.resolve() / f.name).relative_to(repo_root.resolve()).parent.parts
    except (ValueError, OSError):
        return False
    if "scripts" not in parts:
        return False
    if "fixtures" in parts:
        return False
    if "tests" in parts and parts.index("tests") < parts.index("scripts"):
        return False
    return True


def _canonical_python_typechecker(repo_root: Path) -> str:
    """Decide which type-checker the project canonically uses — from config ONLY.

    Deterministic and content-derived (never a plugin-declared allow-list, per
    CPV's no-self-exemption doctrine): the choice is a structural fact about the
    target's own config files, so a project that opted into pyright is not also
    forced through mypy (which mis-infers types pyright gets right → FPs, #58).

    Precedence (matches the tie-break the issue specifies):
      1. pyrightconfig.json present                 -> "pyright" (strongest; wins
         over every mypy signal — a dedicated file is an unambiguous opt-in).
      2. else any mypy signal (mypy.ini / .mypy.ini / [tool.mypy] / setup.cfg
         [mypy]) -> "mypy" (an explicit mypy config beats a bare [tool.pyright]).
      3. else [tool.pyright] in pyproject.toml      -> "pyright".
      4. else                                       -> "mypy" (status-quo default).

    Unparseable config is treated as "no signal" (fail-safe to the default).
    """
    if (repo_root / "pyrightconfig.json").is_file():
        return "pyright"

    has_tool_pyright = False
    has_tool_mypy = False
    pyproject = repo_root / "pyproject.toml"
    if pyproject.is_file():
        try:
            import tomllib as _toml
        except ModuleNotFoundError:
            try:
                import tomli as _toml  # type: ignore[no-redef,import-not-found]
            except ModuleNotFoundError:
                _toml = None  # type: ignore[assignment]
        if _toml is not None:
            try:
                with open(pyproject, "rb") as fp:
                    data = _toml.load(fp)
                tool = data.get("tool", {}) if isinstance(data, dict) else {}
                if isinstance(tool, dict):
                    has_tool_pyright = "pyright" in tool
                    has_tool_mypy = "mypy" in tool
            except (OSError, ValueError):
                pass  # unparseable -> no signal

    # A dedicated mypy config (or [tool.mypy]) beats a bare [tool.pyright];
    # only pyrightconfig.json (handled above) overrides an explicit mypy opt-in.
    if (repo_root / "mypy.ini").is_file() or (repo_root / ".mypy.ini").is_file():
        return "mypy"
    if has_tool_mypy:
        return "mypy"
    setup_cfg = repo_root / "setup.cfg"
    if setup_cfg.is_file():
        try:
            if re.search(r"(?m)^\[mypy\]", setup_cfg.read_text(encoding="utf-8", errors="replace")):
                return "mypy"
        except OSError:
            pass

    if has_tool_pyright:
        return "pyright"
    return "mypy"


def lint_python(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,  # noqa: ARG001 - the uniform lint_fn signature (lint_repo passes it to every language)
) -> bool:
    """Lint Python files with ruff (errors) and mypy (R4) as warnings.

    TRDD-Y633WUHQ: both tools run on a per-tool mirror through ``cpv_lint_sandbox.run_tool``; mypy always runs
    with the CPV-owned ini and the running interpreter, never a checker or config picked by the target (R4).
    """
    if not files:
        return True

    ruff_cmd = _resolve("ruff")
    if not ruff_cmd:
        _tool_missing(
            report,
            lang="python",
            tool="ruff",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    ok = True

    # ruff check - errors block. The mirror holds only the files to lint and ruff runs --isolated from the
    # mirror root, so no ruff config of the plugin applies; the CPV allowlist passes today's flags.
    # WHY --target-version=py312 only for CPV's own checkout: --isolated drops a target-version, and CPV
    # requires Python 3.12 or newer, so a third-party plugin keeps ruff's default instead of a CPV-only
    # assumption. See the ruff entry in cpv_lint_sandbox.TOOL_POLICY.
    result, ruff_ok = _run_sandboxed(
        "ruff",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=(
            "check",
            *(("--target-version=py312",) if own_repo else ()),
            "--select=E,F,W,I",
            "--ignore=E501,E402",
            "--output-format=concise",
        ),
        own_repo=own_repo,
    )
    if not ruff_ok:
        ok = False
    if result is None:
        return ok
    if result.returncode == 0:
        report.passed(f"ruff check passed for {len(files)} Python file(s)")
    elif result.returncode is not None:
        # ruff --output-format=concise emits "<path>:<line>[:<col>]: <code> …".
        # Splitting on the FIRST ":" mis-grouped Windows absolute paths
        # ("C:\\…\\foo.py" -> bucket "C") and turned any colon-bearing
        # summary line ("warning: …") into a bogus file bucket. Anchor on
        # the ":<line>[:<col>]:" suffix instead: the path is everything
        # before it, the leading numeric group is what distinguishes a real
        # finding from prose (a Windows drive's ":" is followed by "\\", not
        # a digit), so non-finding lines are skipped outright.
        #
        # Issue #108: keep the per-FILE MAJOR grouping (one MAJOR per file —
        # the count consumers depend on is unchanged) but ENRICH each MAJOR's
        # message to list every finding as "<code> <rel>:<line>[:<col>]
        # <message>", so the report shows the rule code, location, and message
        # the consumer would otherwise have to re-derive by re-running ruff.
        # Findings are kept in ruff's emission order per file.
        errors_by_file: dict[str, list[str]] = {}
        order: list[str] = []
        for line in (result.stdout or "").splitlines():
            m = _RUFF_CONCISE_FINDING_RE.match(line)
            if not m:
                continue
            file_part = m.group(1).strip()
            if not file_part:
                continue
            if file_part not in errors_by_file:
                errors_by_file[file_part] = []
                order.append(file_part)
            rel = _relpath(repo_root, file_part)
            full = _RUFF_CONCISE_FINDING_FULL_RE.match(line)
            if full:
                loc = f"{rel}:{full.group('line')}"
                if full.group("col"):
                    loc += f":{full.group('col')}"
                detail = f"{full.group('code')} {loc} {full.group('msg').strip()}".rstrip()
            else:
                # Recognised as a finding line by the concise regex but the
                # rule-code shape did not parse (defensive — keeps the finding
                # visible verbatim rather than dropping it).
                detail = line.strip()
            errors_by_file[file_part].append(detail)
        for file_part in order:
            details = errors_by_file[file_part]
            rel = _relpath(repo_root, file_part)
            count = len(details)
            header = f"Ruff: {count} error(s) in {rel}"
            body = "\n".join(f"  {d}" for d in details)
            report.major(f"{header}\n{body}", rel)
        if not errors_by_file:
            # P6138VNO: a non-zero ruff run with no parsed finding line used to add a row only when stdout held
            # text, so a ruff crash that wrote to stderr alone (rc 2, empty stdout) returned False with NO row.
            # Always name the run and carry the first output lines so the failure is visible, never silent.
            _detail = ((result.stdout or '').strip() or (result.stderr or '').strip())[:200]
            report.major(f"Ruff: error(s) across Python files (rc={result.returncode}): {_detail or 'no output'}")
        ok = False

    # mypy - type warnings only (non-blocking). Scope limited to files under
    # scripts/ to match the pre-v2.64 validate_scripts behaviour: type-checking
    # the whole repo (especially test files) surfaces mountains of
    # annotation-unchecked notes that have nothing to do with plugin
    # publishability. The lint_repo orchestrator's primary signal is ruff.
    # Restrict to scripts under the repo's OWN scripts/ tree (see _is_own_script).
    _lint_mypy_sandboxed(repo_root, files, report, own_repo=own_repo)

    return ok


def lint_javascript(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint JS with eslint (CPV-owned flat config) and TS with oxlint (R5).

    TRDD-Y633WUHQ R5: .js/.cjs/.mjs/.jsx go to eslint with the CPV-owned config via --no-config-lookup -c; the
    target's node_modules/.bin fallback and its config-presence gate are gone (both executed plugin code).
    .ts/.tsx/.mts/.cts go to oxlint from PATH only, never through the npx/bunx fallback (TRDD-OR8RSZOW); when
    oxlint is absent a row says TypeScript was not linted. CPV ships no TypeScript parser.
    """
    # Issue #176 precedent: fixtures under `tests/fixtures/` are deliberately
    # malformed test DATA, not shipped plugin code — the same scope the mypy
    # exclusion names (`--exclude ...|tests/fixtures`). eslint had no such
    # exclusion, so the 5.33.0 gate reported 88 no-unused-vars plus 1 no-undef
    # from `tests/fixtures/mods_native_parity/` alone. Correct the RULE here:
    # test fixtures are out of scope for the JS/TS lint phase.
    #
    # Deliberately NARROWER than lint_markdown's blanket `"fixtures" not in
    # f.parts`: a plugin under validation may legitimately ship `fixtures/*.js`
    # as real code, and silently unlinting shipped code would be a scope
    # widening, not a fix. The security scanners still walk the full tree —
    # only this style-tier phase rebinds its own list.
    #
    # The `tests` pre-check keeps the common fixture-free run free of a resolve()
    # syscall per file: only a file already under a `tests` segment is resolved.
    if any("tests" in p.parts for p in files):
        _prefix = (repo_root.resolve() / "tests" / "fixtures").parts

        def _is_test_fixture(q: Path) -> bool:
            try:
                return q.resolve().parts[: len(_prefix)] == _prefix
            except OSError:
                return False

        files = [f for f in files if not _is_test_fixture(f)]
    if not files:
        return True

    js_files = [f for f in files if f.suffix.lower() in (".js", ".cjs", ".mjs", ".jsx")]
    ts_files = [f for f in files if f.suffix.lower() in (".ts", ".tsx", ".mts", ".cts")]
    ok = True
    if js_files:
        eslint_cmd = _resolve("eslint")
        if not eslint_cmd:
            _tool_missing(
                report,
                lang="javascript",
                tool="eslint",
                file_count=len(js_files),
                strict=strict_missing_tools,
            )
            ok = not strict_missing_tools
        else:
            result, ran = _run_sandboxed(
                "eslint",
                repo_root,
                js_files,
                report,
                timeout=_LINTER_TIMEOUT_DEFAULT,
                extra_args=("--format=json",),
                own_repo=own_repo,
            )
            if not ran:
                ok = False
            if result is not None and result.returncode == 0:
                report.passed(f"eslint passed for {len(js_files)} JS file(s)")
            elif result is not None and result.returncode is not None:
                ok = _parse_eslint_json(repo_root, result, report) and ok
    if ts_files:
        if _resolve("oxlint"):
            result, ran = _run_sandboxed(
                "oxlint",
                repo_root,
                ts_files,
                report,
                timeout=_LINTER_TIMEOUT_DEFAULT,
                extra_args=("--format=json",),
                own_repo=own_repo,
            )
            if not ran:
                ok = False
            if result is not None and result.returncode == 0:
                report.passed(f"oxlint passed for {len(ts_files)} TS file(s)")
            elif result is not None and result.returncode is not None:
                ok = _parse_oxlint_json(repo_root, result, report) and ok
        else:
            msg = f"TypeScript not linted: oxlint is not on PATH ({len(ts_files)} file(s)) - CPV ships no TypeScript parser (TRDD-Y633WUHQ R5)"
            if strict_missing_tools:
                report.major(msg)
                ok = False
            else:
                report.warning(msg)
    return ok


def _parse_eslint_json(repo_root: Path, result: subprocess.CompletedProcess[str] | lint_sandbox.ToolResult, report: ValidationReport) -> bool:
    """Turn eslint's --format=json output into findings; False on a MAJOR (a finding or a broken run)."""
    # eslint exited non-zero. With --format=json it normally prints a JSON
    # ARRAY of per-file results on stdout. Two non-finding failure shapes are
    # possible and must NOT be swallowed as "clean":
    #   * empty stdout (e.g. a broken flat-config error that eslint writes to
    #     stderr and exits 2) - previously fell through to `data = []`, looped
    #     over nothing, and returned True, hiding the failure (same
    #     silent-failure class fixed for markdownlint, issue #20);
    #   * non-JSON stdout - handled below.
    if not (result.stdout or "").strip():
        err = (result.stderr or "").strip()
        report.major(
            "eslint exited non-zero "
            f"(rc={result.returncode}) with no JSON output - "
            f"likely a config/runtime error: {err[:200] or 'see logs'}"
        )
        return False
    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        report.major("eslint: produced non-JSON output - see logs")
        return False
    # eslint --format=json always yields a top-level array; guard against a
    # foreign/garbled payload (e.g. a JSON object) so iterating it can't raise
    # AttributeError and crash the whole parallel lint_repo run.
    if not isinstance(data, list):
        report.major("eslint: unexpected JSON shape (expected an array) - see logs")
        return False
    ok = True
    for file_result in data:
        if not isinstance(file_result, dict):
            continue
        rel = _relpath(repo_root, file_result.get("filePath", ""))
        for msg in file_result.get("messages", []):
            if not isinstance(msg, dict):
                continue
            severity = msg.get("severity", 1)
            text = msg.get("message", "Unknown issue")
            line = msg.get("line", 0) or None
            rule = msg.get("ruleId", "") or ""
            label = f"eslint{(' ' + rule) if rule else ''}"
            if severity >= 2:
                report.major(f"{label}: {text}", rel, line)
                ok = False
            else:
                report.minor(f"{label}: {text}", rel, line)
    return ok


# Issue #322: oxlint `eslint(no-control-regex)` flags every regex that matches a control character, including
# the deliberate checks a plugin uses to reject or strip control, zero-width or bidi characters. The default stays
# MINOR (owner order: never soften a finding; make the detector precise). A diagnostic becomes INFO only when BOTH
# hold for every labelled span:
#   1. the span is explicit escape text (`\x1f`, `\u001f`, `\u{1F}`, `\cA`, `\0`, or the doubled backslash of a
#      RegExp string), never an invisible raw control byte, AND
#   2. the regex is verifiably a deliberate control-character check (see _regex_use_is_deliberate): it is the
#      pattern of a `.replace()`/`.replaceAll()` whose replacement is a safe string literal (empty, or printable
#      with no "$" backreference and no control escape; a function or variable never counts), or of a positive
#      `.test()`/`.exec()`/`.match()`/`.search()` that is the WHOLE condition of an `if` whose body rejects
#      (throw/return/continue/break/reject/process.exit; a negation, comparison or `&&` never counts), or one whole
#      operand of an `||` chain that is that condition, or `!test` as one whole operand of `return a && b`; or every use of its
#      binding is one of those deliberate uses. Proof is by USE only: no binding-name or function-name route
#      (a name is chosen by the plugin and proves nothing). The context scans run on a copy with string and
#      comment contents blanked (_mask_js).
# A control-character regex anywhere else (a delimiter in `.split()`, a bare `.test()` whose result is only
# stored, a binding with one unrelated use) stays MINOR, and so does anything that cannot be checked (no label,
# a span outside the file, an unreadable file, a path outside the plugin root, a regex the scanner cannot bound).
# Byte offsets: oxlint reports UTF-8 byte offsets (measured on oxlint 1.51.0 with a two-byte character before
# the span); the source is read as latin-1, one character per byte, so offsets index it directly and every
# ASCII syntax character keeps its meaning.
_OXLINT_CONTROL_REGEX_CODE = "eslint(no-control-regex)"
_CONTROL_ESCAPE_SPAN_RE = re.compile(
    rb"(?:\\{1,2}(?:x[0-9A-Fa-f]{2}|u[0-9A-Fa-f]{4}|u\{[0-9A-Fa-f]{1,6}\}|c[A-Za-z]|0))+"
)


def _oxlint_control_regex_is_deliberate(
    repo_root: Path, rel: str | None, labels: object, cache: dict[str, tuple[bytes, str, str] | None]
) -> bool:
    """True only when every labelled span is escape text inside a verifiably deliberate check (issue #322)."""
    if not rel or not isinstance(labels, list) or not labels:
        return False
    if rel not in cache:
        entry: tuple[bytes, str, str] | None = None
        try:
            root = repo_root.resolve()
            target = (root / rel).resolve()
            if target.is_relative_to(root) and target.is_file():
                raw = target.read_bytes()
                text = raw.decode("latin-1")
                entry = (raw, text, _mask_js(text))
        except (OSError, ValueError):
            entry = None
        cache[rel] = entry
    entry = cache[rel]
    if entry is None:
        return False
    data, text, masked = entry
    for lab in labels:
        span = lab.get("span") if isinstance(lab, dict) else None
        if not isinstance(span, dict):
            return False
        offset, length = span.get("offset"), span.get("length")
        if not isinstance(offset, int) or not isinstance(length, int) or isinstance(offset, bool) or isinstance(length, bool):
            return False
        if offset < 0 or length <= 0 or offset + length > len(data):
            return False
        if _CONTROL_ESCAPE_SPAN_RE.fullmatch(data[offset : offset + length]) is None:
            return False
        bounds = _regex_expr_bounds(text, offset, offset + length, masked)
        if bounds is None or not _regex_use_is_deliberate(text, masked, *bounds):
            return False
    return True


_JS_IDENT = r"[A-Za-z_$][\w$]*"
_REJECTING_BODY_RE = re.compile(r"\b(?:throw|return|continue|break)\b|\breject\s*\(|\bprocess\.exit\s*\(")
# Characters after which a "/" starts a regex literal, not a division. ">" covers the arrow `=>`: after any
# binary operator or arrow a "/" begins an operand, so it cannot be a division in valid JS/TS.
_REGEX_PRECEDER = frozenset("(,=:[!&|?{};+>")


def _js_escaped(text: str, i: int) -> bool:
    """True when text[i] is preceded by an odd number of backslashes."""
    n = 0
    while i - n - 1 >= 0 and text[i - n - 1] == "\\":
        n += 1
    return n % 2 == 1


# `Foo<T> / 2`: a ">" that closes a generic type argument list ends an operand, so a "/" after it is a division,
# never a regex start. Recognised as an identifier, "<", type-like text and ">" ending at ``j`` on the same line;
# an arrow (`=>`) is not a generic close. Over-matching (for example `n<3 && a > /x/`) only refuses to bound a
# regex, which keeps the MINOR.
_GENERIC_CLOSE_RE = re.compile(r"[A-Za-z_$][\w$]*\s*<[\w$\s.,\[\]|&<>]*>$")


def _gt_closes_generic(src: str, j: int) -> bool:
    """True when src[j] is a ">" that closes a generic type argument list (see _GENERIC_CLOSE_RE)."""
    if j < 0 or j >= len(src) or src[j] != ">" or (j > 0 and src[j - 1] == "="):
        return False
    line_start = src.rfind("\n", 0, j) + 1
    return _GENERIC_CLOSE_RE.search(src[line_start : j + 1]) is not None


def _mask_js(text: str) -> str:
    """``text`` with the CONTENTS of strings, template literals and comments replaced by spaces (same length).

    WHY: the context scans below count parentheses and braces and look for `if`/`return`; a "(" or a "return"
    inside a string or comment must not steer them toward INFO. Regex literals are skipped unmasked (their
    content holds no statement) so a quote inside one does not open a string. Newlines are kept.
    """
    out = list(text)
    n, i = len(text), 0
    prev, prev_idx = "", -1
    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j < 0 else j
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if text[k] != "\n":
                    out[k] = " "
            i = j
            continue
        if c in "\"\x27`":
            j = i + 1
            while j < n and text[j] != c and not (c != "`" and text[j] == "\n"):
                j += 2 if text[j] == "\\" else 1
            for k in range(i + 1, min(j, n)):
                if text[k] != "\n":
                    out[k] = " "
            i = j + 1
            prev, prev_idx = c, j
            continue
        if c == "/" and (prev == "" or (prev in _REGEX_PRECEDER and not _gt_closes_generic(text, prev_idx))):
            j, in_class = i + 1, False
            while j < n and text[j] != "\n":
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "[":
                    in_class = True
                elif text[j] == "]":
                    in_class = False
                elif text[j] == "/" and not in_class:
                    break
                j += 1
            i = j + 1
            prev, prev_idx = "/", j
            continue
        if not c.isspace():
            prev, prev_idx = c, i
        i += 1
    return "".join(out)


def _regex_literal_at(ctx: str, i: int, line_start: int, line_end: int) -> int | None:
    """End (past the flags) of the regex literal that opens at the "/" ctx[i], or None when that "/" divides or
    the literal does not close on the line."""
    j = i - 1
    while j >= line_start and ctx[j] in " \t":
        j -= 1
    if not (
        j < line_start
        or (ctx[j] in _REGEX_PRECEDER and not _gt_closes_generic(ctx, j))
        or re.search(r"\b(?:return|typeof|case)$", ctx[line_start : j + 1])
    ):
        return None
    k, in_class = i + 1, False
    while k < line_end:
        c = ctx[k]
        if c == "\\":
            k += 2
            continue
        if c == "[":
            in_class = True
        elif c == "]":
            in_class = False
        elif c == "/" and not in_class:
            k += 1
            while k < line_end and ctx[k].isalpha():
                k += 1
            return k
        k += 1
    return None


def _regex_literal_holding(masked: str, start: int, end: int) -> tuple[int, int] | None:
    """The regex literal that holds masked[start:end], found by reading its line from the left, so a "/" inside a
    character class (`/[/\\\x00]/`) is not taken as the start."""
    line_start = masked.rfind("\n", 0, start) + 1
    line_end = masked.find("\n", end)
    line_end = len(masked) if line_end < 0 else line_end
    k = line_start
    while k < start:
        if masked[k] == "/":
            close = _regex_literal_at(masked, k, line_start, line_end)
            if close is not None:
                if close >= end and close > start:
                    return k, close
                k = close
                continue
        k += 1
    return None


def _regex_expr_bounds(text: str, start: int, end: int, masked: str | None = None) -> tuple[int, int] | None:
    """(start, end) of the regex EXPRESSION holding text[start:end]: a `/.../flags` literal or a `RegExp(...)` call.

    None when it cannot be bounded on the span line (the caller then keeps the MINOR).
    """
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", end)
    line_end = len(text) if line_end < 0 else line_end
    if masked is not None and len(masked) == len(text):
        held = _regex_literal_holding(masked, start, end)
        if held is not None:
            return held
    # Literal form: the nearest unescaped "/" before the span that a regex may start after.
    i = start - 1
    while i >= line_start and not (text[i] == "/" and not _js_escaped(text, i)):
        i -= 1
    if i >= line_start:
        # The character before the "/" is read from the masked copy when given, so a comment between an
        # operator and the regex (`log(/* note */ /\x1f/)`) is whitespace there.
        ctx = masked if masked is not None and len(masked) == len(text) else text
        j = i - 1
        while j >= line_start and ctx[j] in " \t":
            j -= 1
        prev_ok = j < line_start or (ctx[j] in _REGEX_PRECEDER and not _gt_closes_generic(ctx, j)) or re.search(
            r"\b(?:return|typeof|case)$", ctx[line_start : j + 1]
        )
        if prev_ok:
            k, in_class = i + 1, False
            while k < line_end:
                c = text[k]
                if c == "\\":
                    k += 2
                    continue
                if c == "[":
                    in_class = True
                elif c == "]":
                    in_class = False
                elif c == "/" and not in_class:
                    break
                k += 1
            if k < line_end and k >= end:
                k += 1
                while k < line_end and text[k].isalpha():
                    k += 1
                return i, k
    # String form: RegExp("...") / new RegExp(`...`).
    q = start - 1
    while q >= line_start and not (text[q] in "\"\x27`" and not _js_escaped(text, q)):
        q -= 1
    if q < line_start:
        return None
    head = re.search(r"(?:\bnew\s+)?\bRegExp\s*\(\s*$", text[line_start:q])
    if head is None:
        return None
    k, quote = q + 1, text[q]
    while k < line_end and not (text[k] == quote and not _js_escaped(text, k)):
        k += 1
    if k >= line_end or k < end:
        return None
    close = text.find(")", k + 1, line_end)
    if close < 0:
        return None
    return line_start + head.start(), close + 1


def _matching_close(masked: str, open_idx: int, limit: int = 2000) -> int | None:
    """Index just past the ")" matching masked[open_idx] == "(", or None within ``limit`` characters."""
    k, depth = open_idx + 1, 1
    while k < len(masked) and depth and k - open_idx < limit:
        if masked[k] == "/":
            # A bracket inside a regex literal is text, not code.
            line_end = masked.find("\n", k)
            literal_end = _regex_literal_at(masked, k, masked.rfind("\n", 0, k) + 1, len(masked) if line_end < 0 else line_end)
            if literal_end is not None:
                k = literal_end
                continue
        if masked[k] == "(":
            depth += 1
        elif masked[k] == ")":
            depth -= 1
        k += 1
    return k if not depth else None


def _logic_operands(masked: str, start: int, end: int, operator: str) -> list[tuple[int, int]] | None:
    """The operands of masked[start:end] split at every top-level ``operator`` (``||`` or ``&&``), trimmed.

    None when another top-level operator could change what one operand decides: a ternary, a comma, an arrow, an
    assignment, ``??`` or, for ``&&``, a ``||``. Regex literals are skipped, so their ``|`` and brackets do not count.
    """
    parts, depth, part, k = [], 0, start, start
    while k < end:
        c = masked[k]
        two = masked[k : k + 2]
        if c == "/":
            line_end = masked.find("\n", k)
            literal_end = _regex_literal_at(masked, k, masked.rfind("\n", 0, k) + 1, len(masked) if line_end < 0 else line_end)
            if literal_end is not None:
                k = literal_end
                continue
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
            if depth < 0:
                return None
        elif depth == 0:
            if two == operator:
                parts.append((part, k))
                k += 2
                part = k
                continue
            if two in {"??", "=>"} or (operator == "&&" and two == "||") or c == ",":
                return None
            if c == "?" and two != "?.":
                return None
            if c == "=" and masked[k - 1 : k] not in {"=", "!", "<", ">"} and masked[k + 1 : k + 2] != "=":
                return None
        k += 1
    if depth:
        return None
    parts.append((part, end))
    out = []
    for a, b in parts:
        while a < b and masked[a].isspace():
            a += 1
        while b > a and masked[b - 1].isspace():
            b -= 1
        out.append((a, b))
    return out


def _in_refusing_return(masked: str, call_start: int, call_end: int) -> bool:
    """True when `!call` is a whole operand of `return a && b && ...`: the result is false for every input that
    holds a control character, so the function refuses it (issue #322, literalEntryName of the report)."""
    p = call_start - 1
    while p >= 0 and masked[p] in " \t":
        p -= 1
    if p < 0 or masked[p] != "!" or (p > 0 and masked[p - 1] == "!"):
        return False
    line_start = max(masked.rfind(c, 0, p) for c in "\n;{}") + 1
    head = re.match(r"\s*return\b", masked[line_start : p + 1])
    if head is None:
        return False
    stop = min((i for i in (masked.find(c, call_end) for c in ";\n}") if i >= 0), default=len(masked))
    following = masked[stop:].lstrip() if stop < len(masked) and masked[stop] == "\n" else ""
    if following[:1] in {"&", "|", "?", "=", "!", "<", ">", "+", "-", "*", "/", ".", ","}:
        return False  # the expression goes on in the next line
    operands = _logic_operands(masked, line_start + head.end(), stop, "&&")
    return operands is not None and (p, call_end) in operands


def _in_rejecting_if(masked: str, call_start: int, call_end: int) -> bool:
    """True when masked[call_start:call_end] is the WHOLE condition of an `if (...)` whose body rejects, or one
    whole operand of an `||` chain that is the condition: any other operand can only reject more.

    Red-team #322 (section 4): the condition must be exactly the positive call. A negation (`!/re/.test(s)`), a
    comparison (`=== false`), `&&` or any other operator around the call makes this False, so a check that
    rejects CLEAN input (or proves nothing) never earns INFO. Runs on the MASKED text, so parentheses, braces and
    keywords inside strings and comments are invisible.
    """
    p = q = -1
    for head in re.finditer(r"\bif\s*\(", masked[max(0, call_start - 400) : call_start]):
        p = max(0, call_start - 400) + head.end() - 1  # the nearest `if (` before the call
    if p < 0:
        return False
    close = _matching_close(masked, p)
    if close is None or close <= call_end:
        return False
    q = close - 1
    operands = _logic_operands(masked, p + 1, q, "||")
    if operands is None or (call_start, call_end) not in operands:
        return False
    rest = masked[q + 1 : q + 2001].lstrip()
    if rest.startswith("{"):
        m, depth = 1, 1
        while m < len(rest) and depth:
            if rest[m] == "{":
                depth += 1
            elif rest[m] == "}":
                depth -= 1
            m += 1
        body = rest[:m] if not depth else ""
    else:
        stop = [i for i in (rest.find(";"), rest.find("\n")) if i >= 0]
        body = rest[: min(stop)] if stop else rest
    return _REJECTING_BODY_RE.search(body) is not None


# A replacement literal that cannot re-insert a control character: no "$" (backreferences `$&`, `$1`, `$<n>` and
# template `${`), no raw control or DEL character, and the only escapes `\uXXXX` / `\xHH` of a printable code point.
_SAFE_REPLACEMENT_ESCAPE_RE = re.compile(r"\\(?:u([0-9A-Fa-f]{4})|x([0-9A-Fa-f]{2}))")


def _replacement_literal_is_safe(body: str) -> bool:
    if "$" in body:
        return False
    rest = _SAFE_REPLACEMENT_ESCAPE_RE.sub(
        lambda m: "" if 0x20 <= int(m.group(1) or m.group(2), 16) and not 0x7F <= int(m.group(1) or m.group(2), 16) <= 0x9F else "\\BAD",
        body,
    )
    if "\\" in rest:
        return False
    return not any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F for c in rest)


def _strips_with_safe_replacement(text: str, masked: str, e: int) -> bool:
    """True when the replace argument right after the pattern (ending at ``e``) is a safe string literal, then ")".

    Red-team #322 (section 4): `.replace(/ctl/g, m => m)` keeps or injects the characters, so a function, a variable
    or a literal with a backreference never counts as stripping. The empty literal is the common case.
    """
    m = re.match(r"\s*,\s*", masked[e : e + 50])
    if m is None:
        return False
    q = e + m.end()
    if q >= len(text) or text[q] not in "\"\x27`":
        return False
    quote, k = text[q], q + 1
    while k < len(text) and text[k] != quote and text[k] != "\n":
        k += 2 if text[k] == "\\" else 1
    if k >= len(text) or text[k] != quote:
        return False
    if not _replacement_literal_is_safe(text[q + 1 : k]):
        return False
    return re.match(r"\s*\)", masked[k + 1 : k + 50]) is not None


def _deliberate_use_at(text: str, masked: str, s: int, e: int) -> bool:
    """True when the expression at [s:e] is a stripping replace (safe literal replacement) or a rejecting test/match."""
    before = masked[max(0, s - 200) : s]
    after = masked[e : e + 200]
    if re.search(r"\.replace(?:All)?\s*\(\s*$", before):
        # Review #322: a replace whose result is discarded (`s.replace(re, "");` as a whole statement) strips
        # nothing, because strings are immutable. The receiver must be a plain identifier chain (optionally with
        # empty calls such as `.trim()`) and the call must not start a statement; anything else keeps the MINOR.
        recv = re.search(
            rf"({_JS_IDENT}(?:\s*\.\s*{_JS_IDENT}(?:\s*\(\s*\))?)*)\s*\.\s*replace(?:All)?\s*\(\s*$", before
        )
        if recv is None:
            return False
        p = max(0, s - 200) + recv.start(1) - 1
        while p >= 0 and masked[p] in " \t\r\n":
            p -= 1
        if p < 0 or masked[p] in ";{}":
            return False
        return _strips_with_safe_replacement(text, masked, e)
    call = re.match(r"\s*\.\s*(?:test|exec)\s*\(", after)
    if call:
        close = _matching_close(masked, e + call.end() - 1)
        return close is not None and (_in_rejecting_if(masked, s, close) or _in_refusing_return(masked, s, close))
    recv = re.search(rf"({_JS_IDENT}(?:\s*\.\s*{_JS_IDENT})*)\s*\.\s*(?:match|search)\s*\(\s*$", before)
    if recv:
        tail = re.match(r"\s*\)", after)
        return tail is not None and _in_rejecting_if(masked, max(0, s - 200) + recv.start(1), e + tail.end())
    return False


def _regex_use_is_deliberate(text: str, masked: str, s: int, e: int) -> bool:
    """True when the regex expression text[s:e] is verifiably a deliberate control-character check (issue #322).

    Use-based proof only: a stripping replace, a rejecting test/match, or every use of its binding being one.
    No name-based route (orchestrator decision: a binding or function name is chosen by the plugin and proves
    nothing) and no enclosing-function scan.
    """
    if _deliberate_use_at(text, masked, s, e):
        return True
    before = masked[max(0, s - 200) : s]
    bound = re.search(rf"({_JS_IDENT})\s*(?::\s*RegExp\s*)?(?<![=!<>])[=:]\s*$", before)
    if bound and bound.group(1) not in {"const", "let", "var", "return", "case", "default"}:
        name = bound.group(1)
        def_pos = max(0, s - 200) + bound.start(1)
        # Raw text on purpose: an occurrence inside a string or comment must ALSO qualify, which it cannot, so
        # doubt keeps the MINOR.
        uses = [
            m
            for m in re.finditer(rf"(?<![\w$.])({re.escape(name)})(?![\w$])", text)
            if m.start() != def_pos  # only the defining occurrence is skipped; every other use must qualify
        ]
        if uses and all(_deliberate_use_at(text, masked, m.start(), m.end()) for m in uses):
            return True
    return False


def _parse_oxlint_json(repo_root: Path, result: subprocess.CompletedProcess[str] | lint_sandbox.ToolResult, report: ValidationReport) -> bool:
    """Turn oxlint --format=json output into ONE row per diagnostic; False on a MAJOR (a broken run).

    Issue #317: the old path turned every printed line of the pretty output into a MINOR row and kept only the
    first 20 lines, so 3 findings became 17 rows (code frames, help, summary) and findings past line 20 were
    silently dropped. Each diagnostic is now one MINOR row (the severity the old rows had) with its file and line,
    with no cap. oxlint only reaches here on a non-zero exit, so output that is not the documented
    ``{"diagnostics": [...]}`` object, or that holds no diagnostic at all, is a MAJOR: a failed run must never read
    as a pass.
    """
    stdout = (result.stdout or "").strip()
    if not stdout:
        err = (result.stderr or "").strip()
        report.major(
            f"oxlint exited non-zero (rc={result.returncode}) with no JSON output - "
            f"likely a config/runtime error: {err[:200] or 'see logs'}"
        )
        return False
    # run_tool splits a long file list into argv batches and joins each batch's stdout, so the text can hold
    # SEVERAL JSON documents back to back. Decode them all; every one must be a {"diagnostics": [...]} object.
    decoder = json.JSONDecoder()
    diagnostics: list[object] = []
    pos = 0
    while pos < len(stdout):
        try:
            data, end = decoder.raw_decode(stdout, pos)
        except json.JSONDecodeError:
            report.major(f"oxlint: output unparseable (rc={result.returncode}, expected --format=json) - see logs")
            return False
        batch_diags = data.get("diagnostics") if isinstance(data, dict) else None
        if not isinstance(batch_diags, list):
            report.major(f"oxlint: output unparseable (rc={result.returncode}, no diagnostics list) - see logs")
            return False
        diagnostics.extend(batch_diags)
        pos = end
        while pos < len(stdout) and stdout[pos].isspace():
            pos += 1
    rows = 0
    control_cache: dict[str, tuple[bytes, str, str] | None] = {}
    for diag in diagnostics:
        if not isinstance(diag, dict):
            continue
        filename = str(diag.get("filename") or "")
        # The cwd of the spawn is the mirror root, so a relative filename is already plugin-relative; an absolute
        # one was rewritten to the target path by the sandbox map_back and is made relative here.
        rel = _relpath(repo_root, filename) if filename and Path(filename).is_absolute() else (filename or None)
        line = None
        labels = diag.get("labels")
        if isinstance(labels, list) and labels and isinstance(labels[0], dict):
            span = labels[0].get("span")
            if isinstance(span, dict) and isinstance(span.get("line"), int) and span["line"] > 0:
                line = span["line"]
        code = str(diag.get("code") or "")
        text = str(diag.get("message") or "Unknown issue")
        label = f"oxlint {code}" if code else "oxlint"
        if code == _OXLINT_CONTROL_REGEX_CODE and _oxlint_control_regex_is_deliberate(repo_root, rel, labels, control_cache):
            # Issue #322: escape-spelled AND verifiably a deliberate control-character check (see the note on
            # _CONTROL_ESCAPE_SPAN_RE). Every other no-control-regex hit stays MINOR. Still one row, still counted.
            report.info(
                f"{label}: {text} - deliberate control-character check (escape-spelled, used to reject or strip)",
                rel,
                line,
            )
        else:
            report.minor(f"{label}: {text}", rel, line)
        rows += 1
    if rows == 0:
        report.major(f"oxlint exited non-zero (rc={result.returncode}) but reported no diagnostic - see logs")
        return False
    return True


def lint_shell(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint shell scripts with shellcheck (per-file, JSON output) on a mirror."""
    if not files:
        return True

    if not _resolve("shellcheck"):
        _tool_missing(
            report,
            lang="shell",
            tool="shellcheck",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    # WHY one mirror for all of them (TRDD-I8PQ8TJ6): -x follows a sourced file, and in a mirror of one script the
    # sourced script of the plugin "does not exist". Each script is still linted alone, with its own deadline.
    mirror, ok = _open_mirror("shellcheck", repo_root, files, report)
    if mirror is None:
        return False
    try:
        for path, mirrored in mirror.files.items():
            rel = _relpath(repo_root, str(repo_root / mirrored))
            result, ran = _run_on_mirror(
                "shellcheck",
                mirror,
                [path],
                repo_root,
                report,
                timeout=_LINTER_PER_FILE_TIMEOUT_DEFAULT,
                extra_args=("-f", "json", "-x"),
                own_repo=own_repo,
            )
            ok = ok and ran
            if result is None or result.returncode is None:
                continue
            if result.returncode == 0:
                report.passed(f"shellcheck: {rel} OK")
                continue
            try:
                issues = json.loads(result.stdout) if result.stdout else []
            except json.JSONDecodeError:
                issues = []
            if not issues:
                # A failed run without a readable finding is not a clean file.
                report.major(_silent_failure("shellcheck", result), rel)
                ok = False
            for issue in issues:
                level = issue.get("level", "warning")
                msg = issue.get("message", "Unknown issue")
                line = issue.get("line", 0) or None
                code = issue.get("code", "")
                label = f"shellcheck SC{code}"
                if level == "error":
                    report.major(f"{label}: {msg}", rel, line)
                    ok = False
                else:
                    report.minor(f"{label}: {msg}", rel, line)
    finally:
        mirror.cleanup()
    return ok


def lint_go(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint Go: gofmt -l on a mirror; go vet only with allow_compile (R3)."""
    if not files:
        return True

    if not _resolve("gofmt"):
        _tool_missing(
            report,
            lang="go",
            tool="gofmt",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    ok = True
    result, ran = _run_sandboxed(
        "gofmt",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=("-l",),
        own_repo=own_repo,
    )
    if not ran:
        ok = False
    if result is None or result.returncode is None:
        return ok

    if (result.stdout or "").strip():
        # gofmt -l prints the path of each file that needs reformatting.
        for line in result.stdout.splitlines():
            rel = _relpath(repo_root, line.strip())
            report.major(f"gofmt: {rel} needs formatting", rel)
        ok = False
    elif result.returncode != 0:
        report.minor(_silent_failure("gofmt", result))
        ok = False

    if not (repo_root / "go.mod").exists():
        return ok

    # WHY (R3, owner answer 2026-11-29): go vet compiles the package, so it runs only when the caller passed
    # allow_compile (CPV's own publish gate and pre-push hook). Outside validation gets an INFO row instead.
    if not allow_compile:
        report.info("go vet did not run: it compiles the package, so it needs allow_compile (TRDD-Y633WUHQ R3)")
        return ok
    if not _resolve("go"):
        report.info("go binary not available; skipping go vet")
        return ok
    vet_result, vet_ran = _run_sandboxed(
        "go",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=("vet",),
        own_repo=own_repo,
    )
    if not vet_ran:
        return False
    if vet_result is not None and vet_result.returncode not in (0, None):
        rows_before = len(report.results)
        for line in (vet_result.stderr or vet_result.stdout).splitlines():
            stripped = line.strip()
            if stripped:
                report.minor(f"go vet: {stripped}")
        if len(report.results) == rows_before:
            report.minor(_silent_failure("go vet", vet_result))
        # vet diagnostics are reported as MINOR (matches the validate_scripts
        # pre-refactor severity); treat any failure as a soft regression but
        # don't block strict mode.
    return ok


def _rustfmt_edition(repo_root: Path) -> str:
    """The rustfmt edition: read from Cargo.toml as DATA (default 2021).

    WHY as data: cargo would load the target's Cargo.toml as code-adjacent config; reading the one key keeps
    rustfmt's edition right without letting the plugin choose anything else.
    """
    try:
        import tomllib as _toml
    except ModuleNotFoundError:  # pragma: no cover - python < 3.11
        return "2021"
    try:
        with open(repo_root / "Cargo.toml", "rb") as fp:
            data = _toml.load(fp)
        edition = data.get("package", {}).get("edition") if isinstance(data, dict) else None
    except (OSError, ValueError):
        return "2021"
    return str(edition) if isinstance(edition, str) and edition else "2021"


def lint_rust(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint Rust: rustfmt --check on a mirror; cargo clippy only with allow_compile (R3)."""
    if not files:
        return True

    # Without Cargo.toml at the repo root we can't run cargo at all;
    # treat that as "no rust project" rather than a missing-tool failure.
    if not (repo_root / "Cargo.toml").exists():
        report.info(f"Found {len(files)} Rust file(s) but no Cargo.toml at repo root - skipping rustfmt / clippy")
        return True

    if not _resolve("rustfmt"):
        _tool_missing(
            report,
            lang="rust",
            tool="rustfmt",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    ok = True
    fmt_result, fmt_ran = _run_sandboxed(
        "rustfmt",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=("--check", "--edition", _rustfmt_edition(repo_root)),
        own_repo=own_repo,
    )
    if not fmt_ran:
        ok = False
    if fmt_result is not None and fmt_result.returncode not in (0, None):
        report.major("rustfmt --check: formatting issues found (run 'rustfmt')")
        ok = False

    # WHY (R3): cargo clippy compiles the crate (build.rs runs), so it needs allow_compile; without it an INFO
    # row says so. With it, clippy runs in place, as today.
    if not allow_compile:
        report.info("cargo clippy did not run: it compiles the crate, so it needs allow_compile (TRDD-Y633WUHQ R3)")
        return ok
    if not _resolve("cargo"):
        report.info("cargo is not available; skipping cargo clippy")
        return ok
    clippy = _resolve("cargo") + ["clippy"]  # type: ignore[operator]
    try:
        clippy_result = _run_linter(clippy, cwd=repo_root, timeout=_LINTER_TIMEOUT_DEFAULT)
    except subprocess.TimeoutExpired:
        # The second try goes on from what the first one compiled.
        second = _effective_timeout(_LINTER_TIMEOUT_DEFAULT) * lint_sandbox.SECOND_TRY_FACTOR
        try:
            clippy_result = _run_linter(clippy, cwd=repo_root, timeout=second)
        except subprocess.TimeoutExpired as _te:
            report.minor(
                f"NOT CHECKED: cargo clippy timed out after {_te.timeout}s, also on a second try; the crate was "
                "not linted (TRDD-Y633WUHQ)"
            )
            return False

    if clippy_result.returncode != 0:
        rows_before = len(report.results)
        for line in (clippy_result.stderr or "").splitlines():
            stripped = _ANSI_RE.sub("", line).strip()
            # Only diagnostic headers are findings; crate names and source paths also contain "error".
            if _CARGO_DIAGNOSTIC_RE.match(stripped):
                report.minor(f"clippy: {stripped}")
        if len(report.results) == rows_before:
            report.minor(_silent_failure("clippy", clippy_result))
    return ok


def _is_root_design_archived(repo_root: Path, path: Path) -> bool:
    """True when ``path`` lies under ``<repo_root>/design/archived/`` (issue #290).

    Anchored at the repo root: only the first two path components count, so a
    nested ``skills/x/design/archived/y.md`` is NOT matched. A path that cannot be
    expressed relative to the root (outside the tree, unresolvable) is kept.
    """
    try:
        rel = (repo_root / path).resolve().relative_to(repo_root.resolve())
    except (ValueError, OSError):
        return False
    return rel.parts[:2] == ("design", "archived")


def lint_markdown(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,  # noqa: ARG001 - the uniform lint_fn signature (lint_repo passes it to every language)
) -> bool:
    """Lint Markdown files with markdownlint-cli2 on a mirror."""
    # Issue #176: test fixtures (e.g. tests/fixtures/sample.md) are deliberate
    # parser inputs — a multi-H1 or otherwise malformed-by-design fixture is DATA
    # the tests parse, not a shipped doc. "Fixing" it (or adding a
    # markdownlint-disable comment) would corrupt the very input the tests assert
    # on. Exclude any path with a `fixtures` segment from MARKDOWN STYLE linting
    # only — this is style-tier and never touches the security scanners (which
    # scan the full tree). Mirrors the mypy fixtures-exclude precedent
    # (_is_own_script) so foreign/test data is treated consistently.
    files = [f for f in files if "fixtures" not in f.parts]
    # Issue #290 (owner ruling 2026-11-28): archived TRDD cards under the repo-root
    # `design/archived/` are immutable history (trddgrep refuses every edit), so a
    # markdownlint NIT on one (MD056 seen) could never be fixed and would block
    # `--strict` forever. Skip them as a CPV-side rule, like the fixtures skip above —
    # no plugin-side marker, no repair path. Style-tier only: this never touches the
    # security scanners, which scan the full tree. Anchored at the repo root (the #298
    # lesson): a nested `skills/x/design/archived/` is shipped content and stays linted.
    files = [f for f in files if not _is_root_design_archived(repo_root, f)]
    if not files:
        return True

    # Issue #229: markdownlint-cli2 never reads `.markdownlintignore` — it
    # reads `ignores` from `.markdownlint-cli2.jsonc`/`.yaml`/`.cjs` instead
    # (a different config file, a different key). A repo carrying only the
    # legacy `.markdownlintignore` silently gets NO exclusions applied by the
    # tool CPV invokes, and nothing told the author. This is a CONFIG gap,
    # not a tool-availability gap — it must fire even when markdownlint-cli2
    # itself is missing (checked below), so it is placed before the `_resolve`
    # early-return rather than after it. Non-blocking: WARNING only.
    #
    # The wording states only the VERIFIED fact (markdownlint-cli2 does not
    # read this file; exclusions belong in the `ignores` array) — it must
    # NOT claim the repo's exclusions "are not being applied", because a repo
    # may already carry a `.markdownlint-cli2.{jsonc,yaml,cjs}` with a working
    # `ignores` array and just have a stale/leftover `.markdownlintignore`
    # sitting alongside it; in that case the exclusions ARE applied, via the
    # file this tool actually reads.
    if (repo_root / ".markdownlintignore").is_file():
        report.warning(
            "markdownlint-cli2 does not read .markdownlintignore — "
            "exclusions must be in the `ignores` array of "
            ".markdownlint-cli2.jsonc (or .yaml/.cjs)."
        )

    cmd = _resolve("markdownlint-cli2")
    if not cmd:
        _tool_missing(
            report,
            lang="markdown",
            tool="markdownlint-cli2",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    # TRDD-Y633WUHQ S2: markdownlint-cli2 always gets the CPV-owned --config (it is only a base config, so the
    # mirror's config denylist is what closes D1-D3), and runs on a mirror of the files, from the mirror root:
    # no .markdownlint-cli2.cjs/.mjs of the plugin is ever loaded as custom rules.
    result, ran = _run_sandboxed(
        "markdownlint-cli2",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        own_repo=own_repo,
    )
    if not ran or result is None or result.returncode is None:
        return ran

    if result.returncode == 0:
        report.passed(f"markdownlint passed for {len(files)} markdown file(s)")
        return True

    # markdownlint-cli2 prints one issue per line — surface up to 20 as NIT.
    # NIT DOES block under --strict (verified: cpv_validation_common.py
    # lines 216/230 and 6082-6090) (owner policy: strictness is never lowered
    # for markdown style); the cap only bounds how many lines are listed, and
    # the summary line after the loop reports the true total (issue #252).
    output = (result.stderr or result.stdout or "").strip()
    surfaced = 0
    # Why (issue #252): the 20-line cap used to hide how many findings there
    # really were, so count EVERY finding line (per rule) while only the first
    # 20 are surfaced.
    total_findings = 0
    rule_counts: dict[str, int] = {}
    # Issue #113: track which (file, MD004-signature) pairs have already been
    # surfaced so a consistent-mode-poisoned file emits one explanatory NIT
    # instead of N near-identical ones on its healthy bullets.
    seen_md004_signatures: set[tuple[str, str]] = set()
    for line in output.splitlines():
        if not line.strip():
            continue
        # Skip non-finding lines: subprocess output also carries tool-launcher
        # chatter (uv installer "Resolving dependencies", "Resolved, downloaded
        # and extracted N", "Saved lockfile", etc.) that is NOT a markdownlint
        # finding and would otherwise leak through as a spurious NIT.
        if not _MARKDOWNLINT_FINDING_RE.search(line):
            continue
        total_findings += 1
        rule_match = _MARKDOWNLINT_RULE_RE.search(line)
        if rule_match is not None:
            rule_counts[rule_match.group(0)] = rule_counts.get(rule_match.group(0), 0) + 1
        # Issue #113: collapse repeated same-signature MD004 (ul-style) findings
        # within one file to a single, clearer NIT. A stray prose-wrap marker
        # poisons markdownlint's consistent-style check and flags every healthy
        # bullet; relaying all N is confusing noise that points at the healthy
        # bullets, not the cause. The inconsistency still surfaces ONCE (visible
        # NIT, never suppressed), with a message naming the likely cause.
        md004 = _MD004_DEDUP_RE.match(line.strip())
        if md004 is not None:
            key = (md004.group("file"), md004.group("sig"))
            if key in seen_md004_signatures:
                continue
            seen_md004_signatures.add(key)
            # Why (issue #252): the MD004 branch must obey the same 20-NIT cap as
            # plain findings, else >20 poisoned files list more than the summary
            # claims; the total is still counted above.
            if surfaced < 20:
                report.nit(
                    f"markdownlint: MD004/ul-style — {md004.group('file')} mixes "
                    f"unordered-list markers {md004.group('sig')}; standardize the file "
                    "on one marker. A hard-wrapped prose line beginning '+ ' or '* ' can "
                    "poison markdownlint's consistent-style check and flag every healthy "
                    "bullet (issue #113)."
                )
                surfaced += 1
            continue
        if surfaced < 20:
            report.nit(f"markdownlint: {line.strip()}")
            surfaced += 1
    if total_findings:
        # Why: rule ids are lowercased here so existing per-rule filters on the
        # NIT stream (`"MD004" in message`) never mistake the summary for a finding.
        per_rule = ", ".join(f"{r.lower()}: {n}" for r, n in sorted(rule_counts.items()))
        # INFO, not a finding level: informational only, never blocks or counts.
        report.info(
            f"Markdown lint summary: {total_findings} finding(s) in total, "
            f"{surfaced} listed above (cap 20); per rule — {per_rule or 'n/a'}"
        )
    # Silent-failure surface (issue #20): if markdownlint exited non-zero
    # but produced no parseable per-line output, the developer used to see
    # only "CPV blocked the push (exit 3)" with no clue what failed. Now
    # we always emit at least one finding carrying the raw stderr/stdout.
    #
    # Crash-vs-style discriminator (issue #84): non-zero with no MD### finding
    # has two distinct causes. If the output is genuine non-parseable
    # markdownlint output (NOT a Node/tool crash), keep the NIT — it is a real,
    # if unstructured, lint signal. But a TOOL CRASH (`ERR_MODULE_NOT_FOUND`
    # etc. — markdownlint could not even RUN) or EMPTY output is an
    # environment/tool failure, not a lint violation, and must be a WARNING
    # (never blocks `--strict`), never a NIT (which does). This branch is
    # reachable ONLY when surfaced == 0, so a real MD### finding (surfaced > 0)
    # can never be down-graded by this discriminator.
    if not surfaced:
        # WHY argv or args: a real ToolResult carries argv; a test stand-in may be a CompletedProcess (.args).
        _argv = getattr(result, "argv", None) or getattr(result, "args", None) or [""]
        argv0 = Path(_argv[0]).name
        if _bunx_cache_race_in(output) and argv0 in ("bunx", "bun"):
            # Why (issue #235): the retry in `_run_linter` already ran once, so a
            # race signature here means the bunx package cache is persistently
            # broken (or the run failed with only launcher chatter). Blocking
            # MAJOR with a distinct name — never a WARNING or dropped chatter,
            # which would let an unlinted tree pass --strict. The "race" label is
            # used only when EEXIST / Failed to link really matched.
            if _BUNX_CACHE_RACE_RE.search(output):
                report.major(
                    "markdownlint tool-environment error: bunx package-cache race "
                    f"(EEXIST / Failed to link) persisted after one retry — rc={result.returncode}: "
                    f"{output[:200]}"
                )
            else:
                report.major(
                    "markdownlint tool-environment error (bunx, no finding output) — "
                    f"rc={result.returncode}: {output[:200]}"
                )
            return False
        if output and not _MARKDOWNLINT_TOOL_CRASH_RE.search(output):
            report.nit(f"markdownlint: {output[:200]}")
        else:
            report.warning(
                "markdownlint could not run (tool/environment failure, no "
                f"findings produced) — rc={result.returncode}: {output[:200]}"
            )
    # Return True: the only findings this branch adds are NIT (or a lone
    # WARNING). Per the module/`lint_repo` contract — "returns True iff no
    # MAJOR/CRITICAL finding was added … MINOR/WARNING findings do not flip
    # the return value" — and issue #20 ("stylistic markdownlint findings
    # must NOT block a publish"), returning False here would make the
    # standalone `cpv_lint_engine` CLI exit 1 on a NIT-only run, treating a
    # non-blocking style nit as a hard lint failure. (audit MED #15)
    return True


# ---------------------------------------------------------------------------
# JSONC-by-definition config files (issue #210)
# ---------------------------------------------------------------------------
#
# A handful of `.json` config files are JSONC *by the definition of the tool
# that owns them*: `//` line comments and trailing commas are legal, documented
# and idiomatic. Parsing those with strict `json.loads` made CPV STRICTER THAN
# THE FORMAT'S OWN SPEC — a `pyrightconfig.json` that pyright reads with 0
# errors became a publish-blocking MAJOR here, so the only configuration that
# satisfied both tools forbade documenting the file at all.
#
# The set is deliberately NARROW. A plain `.json` is still strict JSON, so a
# stray comment in `package.json` / `plugin.json` / a marketplace manifest
# still fires MAJOR — as it must, because the tool that owns THOSE files would
# reject them too. Every entry below is here because the owning tool documents
# comment support, and each carries that owner inline.
_JSONC_BASENAMES: frozenset[str] = frozenset(
    {
        "pyrightconfig.json",  # pyright (the issue-#210 reproducer)
        "tsconfig.json",  # TypeScript — JSONC by spec
        "jsconfig.json",  # TypeScript — JSONC by spec
        ".eslintrc.json",  # ESLint legacy config: "JavaScript-style comments"
        # markdownlint(-cli2) parses its `.json` config with jsonc-parser; this
        # engine already treats the `.jsonc` spelling as the same config file
        # (see `_LANG_CONFIG_FILENAMES["markdown"]`).
        ".markdownlint.json",
        ".markdownlint-cli2.json",
    }
)

# `tsconfig.build.json`, `jsconfig.app.json`, … — the same TypeScript grammar
# under a project-suffixed name. Mirrors the `basename.startswith("tsconfig.")`
# convention already used by `validate_security._TOOLING_CONFIG_BASENAMES`.
_JSONC_BASENAME_PREFIXES: tuple[str, ...] = ("tsconfig.", "jsconfig.")

# Every `.json` under `.vscode/` — VS Code parses that directory as JSONC and
# generates commented templates there itself (settings/launch/tasks/extensions).
_JSONC_DIR_NAMES: frozenset[str] = frozenset({".vscode"})


def _is_jsonc_path(repo_root: Path, path: Path) -> bool:
    """True iff ``path`` is a config file whose OWNING TOOL defines it as JSONC.

    Membership is decided by NAME/LOCATION only — never by content — so a
    comment can never talk this function into accepting a file that is plain
    JSON. That asymmetry is the point: a false positive here would let CPV pass
    a file the owning tool rejects (a false negative in the validator), which
    is strictly worse than the over-strict MAJOR being fixed.
    """
    name = path.name.lower()
    # `.jsonc` is JSONC by extension. `detect_languages` does not bucket it
    # today (the glob is `*.json`), but `lint_json` is public API and other
    # callers feed it their own file lists.
    if name.endswith(".jsonc"):
        return True
    if name in _JSONC_BASENAMES:
        return True
    if name.endswith(".json") and name.startswith(_JSONC_BASENAME_PREFIXES):
        return True
    try:
        parts = path.resolve().relative_to(repo_root.resolve()).parts
    except (ValueError, OSError):
        # Outside the tree (or unresolvable): fall back to the full path's own
        # parts rather than silently answering "not JSONC".
        parts = path.parts
    return any(part.lower() in _JSONC_DIR_NAMES for part in parts[:-1])


def lint_json(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,  # noqa: ARG001
    own_repo: bool = False,  # noqa: ARG001
    allow_compile: bool = False,  # noqa: ARG001
) -> bool:
    """Validate JSON syntax with stdlib json (always available).

    Files the owning tool defines as JSONC (see `_is_jsonc_path`) are parsed
    with CPV's JSONC parser instead — a genuine syntax error in one of them
    (unclosed brace, missing comma between members) still fires the same MAJOR.
    """
    if not files:
        return True

    # ONE JSONC parser, not two. `cpv_management_common.load_jsonc` is the
    # implementation `validate_settings_marketplace`, `manage_doctor` and
    # `validate_cache` already use; a second copy here would drift, and a
    # drifted copy is how a validator accepts on one path what it rejects on
    # another. Imported lazily so this module's importability never depends on
    # `cpv_management_common`'s import-time `Path.home()` (same idiom as
    # `cc_scope_rules.safe_load_jsonc`).
    from cpv_management_common import load_jsonc

    ok = True
    for f in files:
        rel = _relpath(repo_root, str(f))
        jsonc = _is_jsonc_path(repo_root, f)
        try:
            if jsonc:
                load_jsonc(f)
            else:
                with open(f, encoding="utf-8") as fp:
                    json.load(fp)
        except json.JSONDecodeError as e:
            # Keep the greppable "JSON syntax error in <file>" prefix (the
            # fixer skills key on it) and name the grammar actually used, so an
            # author is never told their JSONC is bad JSON without being told
            # it was read as JSONC. The reported line is that of the
            # comment-stripped text: exact for `//` comments (the stripper
            # preserves their newlines), shifted by a multi-line `/* */` block.
            label = "JSON syntax error" + (" (parsed as JSONC)" if jsonc else "")
            report.major(f"{label} in {rel}: {e}", rel, getattr(e, "lineno", None))
            ok = False
        except UnicodeDecodeError as e:
            report.major(f"JSON encoding error in {rel}: {e}", rel)
            ok = False
        except OSError as e:
            report.warning(f"JSON I/O error reading {rel}: {e}", rel)
    if ok:
        report.passed(f"JSON syntax check passed for {len(files)} file(s)")
    return ok


def lint_yaml(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint YAML files with yamllint on a mirror, with the CPV-owned config."""
    if not files:
        return True

    if not _resolve("yamllint"):
        _tool_missing(
            report,
            lang="yaml",
            tool="yamllint",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    result, ran = _run_sandboxed(
        "yamllint",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=("--format", "parsable"),
        own_repo=own_repo,
    )
    if not ran:
        return False
    if result is None or result.returncode is None:
        return True
    if result.returncode == 0:
        report.passed(f"yamllint passed for {len(files)} YAML file(s)")
        return True

    ok = True
    rows_before = len(report.results)
    for line in (result.stdout or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if "[error]" in stripped:
            report.major(f"yamllint: {stripped}")
            ok = False
        else:
            report.minor(f"yamllint: {stripped}")
    if len(report.results) == rows_before:
        report.minor(_silent_failure("yamllint", result))
    return ok


def lint_dockerfile(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint Dockerfiles with hadolint, one file per mirror."""
    if not files:
        return True

    if not _resolve("hadolint"):
        _tool_missing(
            report,
            lang="dockerfile",
            tool="hadolint",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    ok = True
    for f in files:
        rel = _relpath(repo_root, str(f))
        result, ran = _run_sandboxed(
            "hadolint",
            repo_root,
            [f],
            report,
            timeout=_LINTER_PER_FILE_TIMEOUT_DEFAULT,
            own_repo=own_repo,
        )
        if not ran:
            ok = False
        if result is None:
            continue
        if result.returncode == 0:
            report.passed(f"hadolint: {rel} OK")
            continue
        if result.returncode is None:
            continue
        rows_before = len(report.results)
        for line in (result.stdout or result.stderr or "").splitlines():
            stripped = line.strip()
            if stripped:
                report.major(f"hadolint: {stripped}", rel)
                ok = False
        if len(report.results) == rows_before:
            report.major(_silent_failure("hadolint", result), rel)
            ok = False
    return ok


def lint_xml(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint XML files with xmllint --noout, one file per mirror.

    Issue #129 (reopened): when xmllint resolves via the docker fallback, a non-zero returncode no longer means
    "the XML is malformed". The stderr mixes THREE line kinds, only one of which is a real finding: docker/
    registry INFRASTRUCTURE noise (never a finding), a NON-FATAL xmllint WARNING (surface, never block), and a
    GENUINE xmllint validation ERROR (a real MAJOR).
    """
    if not files:
        return True

    if not _resolve("xmllint"):
        _tool_missing(
            report,
            lang="xml",
            tool="xmllint",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    ok = True
    for f in files:
        rel = _relpath(repo_root, str(f))
        result, ran = _run_sandboxed(
            "xmllint",
            repo_root,
            [f],
            report,
            timeout=_LINTER_PER_FILE_TIMEOUT_DEFAULT,
            extra_args=("--noout",),
            own_repo=own_repo,
        )
        if not ran:
            ok = False
        if result is None:
            continue
        if result.returncode == 0:
            report.passed(f"xmllint: {rel} OK")
            continue
        if result.returncode is None:
            continue

        # returncode != 0 - triage stderr line by line. `saw_error` tracks whether at least one GENUINE xmllint
        # validation error survived the infra-noise filter; if none did, the failure was infra/pull/warning-only
        # and must not flip `ok` to False (issue #129).
        saw_error = False
        for line in (result.stderr or "").splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if _XMLLINT_INFRA_NOISE_RE.search(stripped):
                continue
            if _XMLLINT_REAL_ERROR_RE.search(stripped):
                report.major(f"xmllint: {stripped}", rel)
                saw_error = True
                ok = False
            elif _XMLLINT_WARNING_RE.search(stripped):
                report.warning(f"xmllint: {stripped}", rel)
        if not saw_error:
            report.warning(f"xmllint could not run cleanly - XML not validated: {rel}")
    return ok


def lint_css(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint CSS/SCSS/Less files with stylelint on a mirror."""
    if not files:
        return True

    if not _resolve("stylelint"):
        _tool_missing(
            report,
            lang="css",
            tool="stylelint",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    result, ran = _run_sandboxed(
        "stylelint", repo_root, files, report, timeout=_LINTER_TIMEOUT_DEFAULT, own_repo=own_repo
    )
    if not ran:
        return False
    if result is None or result.returncode is None:
        return True
    if result.returncode == 0:
        report.passed(f"stylelint passed for {len(files)} CSS/SCSS file(s)")
        return True
    rows_before = len(report.results)
    for line in (result.stdout or "").splitlines():
        stripped = line.strip()
        if stripped:
            report.minor(f"stylelint: {stripped}")
    if len(report.results) == rows_before:
        report.minor(_silent_failure("stylelint", result))
    # Return True: only MINOR findings were added (audit MED #15).
    return True


def lint_html(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint HTML files with htmlhint on a mirror."""
    if not files:
        return True

    if not _resolve("htmlhint"):
        _tool_missing(
            report,
            lang="html",
            tool="htmlhint",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    result, ran = _run_sandboxed(
        "htmlhint", repo_root, files, report, timeout=_LINTER_TIMEOUT_DEFAULT, own_repo=own_repo
    )
    if not ran:
        return False
    if result is None or result.returncode is None:
        return True
    if result.returncode == 0:
        report.passed(f"htmlhint passed for {len(files)} HTML file(s)")
        return True
    # htmlhint prints an INFO banner ("Config loaded: <rc>") and a "Scanned N files" summary line to stdout -
    # neither is a lint error. Filter both BEFORE building findings so real errors are not crowded out
    # (issue #132). A real htmlhint error line still becomes a MINOR (FN-safe).
    error_lines: list[str] = []
    for raw in (result.stdout or "").splitlines():
        stripped = _ANSI_RE.sub("", raw).strip()
        if not stripped:
            continue
        if stripped.startswith("Config loaded:"):
            continue
        if stripped.startswith("Scanned ") and " file" in stripped:
            continue
        error_lines.append(stripped)
    for stripped in error_lines:
        report.minor(f"htmlhint: {stripped}")
    # A run whose own summary says it is clean carries no hidden finding (issue #132).
    if not error_lines and "no errors found" not in (result.stdout or ""):
        report.minor(_silent_failure("htmlhint", result))
    # Return True: only MINOR findings were added (audit MED #15).
    return True


def lint_sql(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint SQL files with sqlfluff on a mirror."""
    if not files:
        return True

    if not _resolve("sqlfluff"):
        _tool_missing(
            report,
            lang="sql",
            tool="sqlfluff",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    result, ran = _run_sandboxed(
        "sqlfluff",
        repo_root,
        files,
        report,
        timeout=_LINTER_TIMEOUT_DEFAULT,
        extra_args=("lint", "--dialect", "ansi"),
        own_repo=own_repo,
    )
    if not ran:
        return False
    if result is None or result.returncode is None:
        return True
    if result.returncode == 0:
        report.passed(f"sqlfluff passed for {len(files)} SQL file(s)")
        return True
    rows_before = len(report.results)
    for line in (result.stdout or "").splitlines():
        stripped = line.strip()
        if stripped:
            report.minor(f"sqlfluff: {stripped}")
    if len(report.results) == rows_before:
        report.minor(_silent_failure("sqlfluff", result))
    # Return True: only MINOR findings were added (audit MED #15).
    return True


def lint_toml(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,  # noqa: ARG001
    own_repo: bool = False,  # noqa: ARG001
    allow_compile: bool = False,  # noqa: ARG001 - the uniform lint_fn signature
) -> bool:
    """Validate TOML files using stdlib tomllib (Python 3.11+) or tomli.

    WHY no mirror (TRDD-Y633WUHQ): tomllib only PARSES bytes, it never executes the file, so reading the
    plugin's own file is safe and there is no external tool to sandbox.
    """
    if not files:
        return True

    try:
        import tomllib as _toml
    except ModuleNotFoundError:
        try:
            import tomli as _toml  # type: ignore[no-redef,import-not-found]
        except ModuleNotFoundError:
            report.warning("No TOML parser available (need Python 3.11+ or 'pip install tomli')")
            return True

    ok = True
    for f in files:
        rel = _relpath(repo_root, str(f))
        try:
            with open(f, "rb") as fp:
                _toml.load(fp)
        except _toml.TOMLDecodeError as e:
            report.major(f"TOML syntax error in {rel}: {e}", rel)
            ok = False
        except OSError as e:
            report.warning(f"TOML I/O error reading {rel}: {e}", rel)
    if ok:
        report.passed(f"TOML syntax check passed for {len(files)} file(s)")
    return ok
def lint_powershell(
    repo_root: Path,
    files: list[Path],
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    own_repo: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Lint PowerShell scripts with PSScriptAnalyzer, one file per mirror."""
    if not files:
        return True

    if not _resolve("PSScriptAnalyzer"):
        _tool_missing(
            report,
            lang="powershell",
            tool="PSScriptAnalyzer",
            file_count=len(files),
            strict=strict_missing_tools,
        )
        return not strict_missing_tools

    for f in files:
        rel = _relpath(repo_root, str(f))
        result, _ran = _run_sandboxed(
            "PSScriptAnalyzer",
            repo_root,
            [f],
            report,
            timeout=_LINTER_PER_FILE_TIMEOUT_DEFAULT,
            extra_args=("-Severity", "Error,Warning"),
            own_repo=own_repo,
        )
        if result is None:
            continue
        if result.returncode == 0 and not (result.stdout or "").strip():
            report.passed(f"PSScriptAnalyzer: {rel} OK")
            continue
        rows_before = len(report.results)
        for line in (result.stdout or result.stderr or "").splitlines():
            stripped = line.strip()
            if stripped:
                report.minor(f"PSScriptAnalyzer: {stripped}", rel)
        if result.returncode not in (0, None) and len(report.results) == rows_before:
            report.minor(_silent_failure("PSScriptAnalyzer", result), rel)
    # Return True: this linter only ever adds MINOR findings (audit MED #15).
    return True


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------

# Language → (lint function, primary tool name) — programming bug if any
# entry from `_LANG_LABEL` is missing.
_DISPATCH: dict[str, Callable[..., bool]] = {
    "python": lint_python,
    "javascript": lint_javascript,
    "shell": lint_shell,
    "go": lint_go,
    "rust": lint_rust,
    "markdown": lint_markdown,
    "json": lint_json,
    "yaml": lint_yaml,
    "dockerfile": lint_dockerfile,
    "xml": lint_xml,
    "css": lint_css,
    "html": lint_html,
    "sql": lint_sql,
    "toml": lint_toml,
    "powershell": lint_powershell,
}

# ---------------------------------------------------------------------------
# Phase D — content-hash scanner cache wiring
# ---------------------------------------------------------------------------
#
# Each per-language linter has a small set of CLI knobs (e.g. ruff's
# ``--select=E,F,W,I``, ``--ignore=E501,E402``) that are baked into
# this module's source. We capture them as a stable list-of-strings
# per language so the cache key tracks "this language was linted with
# these flags against this scanner version against these file
# contents" — change any of those three and the cache misses.
#
# This is INTENTIONALLY coarse-grained: we cache at the per-language
# level (one cache entry per <repo, language>) rather than per-file.
# Most linters (ruff, eslint, mypy, markdownlint) batch all files in
# one subprocess invocation, so per-file caching would double-count
# the spawn cost. shellcheck is the only true per-file linter, but
# its loop is small and a per-language merkle still saves all of it
# on a warm run.
#
# The scanner_name field carries both the language and the primary
# tool so a future addition of e.g. "pylint" alongside "ruff" doesn't
# accidentally hit a stale ruff entry.
_LANG_LINTER_ARGS: dict[str, list[str]] = {
    # Ruff flags from lint_python — keep in sync with the ruff_cmd
    # invocation. The python cache key's scanner_version tracks RUFF
    # ONLY (_PRIMARY_TOOL["python"] == "ruff" → _build_cache_key uses
    # get_scanner_version("ruff")); the auxiliary type-checker
    # (mypy / pyright) version is deliberately NOT modelled in the key.
    # That is safe because type-checker findings are emitted as MINOR /
    # INFO (never MAJOR/CRITICAL), so a stale cached "no type issues"
    # outcome can never flip a VALID verdict to INVALID — it is always
    # conservative. (Editing the type-checker CONFIG still invalidates
    # via _config_fingerprint, which folds pyrightconfig.json / mypy.ini
    # / [tool.mypy] / [tool.pyright] content into the key — issue #58.)
    "python": ["check", "--select=E,F,W,I", "--ignore=E501,E402", "--output-format=concise"],
    "javascript": ["--format=json"],
    "shell": ["-f", "json", "-x"],
    "go": ["-l"],
    "rust": ["--check"],
    "markdown": ["--config", "cpv-markdownlint.json"],
    "json": [],  # stdlib json — scanner_version="stdlib"
    "yaml": ["-f", "parsable"],
    "dockerfile": ["--format", "json"],
    "xml": ["--noout"],
    "css": ["--formatter", "json"],
    "html": ["--format", "json"],
    "sql": ["lint", "--format", "json"],
    "toml": [],  # stdlib tomllib — scanner_version="stdlib"
    "powershell": ["-Settings", "PSGallery"],
}

# WARNING-message fragments that mark a NON-DETERMINISTIC outcome — one that
# is NOT a function of the cached inputs (file contents + tool version), so it
# must never be written to the scanner cache. If it were cached, a transient
# failure would masquerade as a durable "clean" result for the full cache TTL
# (up to 30 days), and the affected files would silently go UNLINTED until
# their content or the tool's version changed — hiding real lint errors.
#
# Two transient classes, both emitted ONLY by this module:
#   1. "NOT CHECKED: <tool> timed out …" — a timeout, also on the second try, is
#      a property of machine load at run time or of a file that is too slow to
#      lint, never a verdict on the source; re-running on an idle box typically
#      succeeds. The marker "not linted" below catches it at any level. Caching
#      it would pin that result on files that were never actually linted.
#   2. "… possible binary or environment issue" — markdownlint exited non-zero
#      but produced no parseable output (broken binary / bad env), which is
#      likewise unrelated to the file content being scanned.
#
# A "missing tool" WARNING (soft mode / Windows shellcheck) and "No TOML parser
# available" are deliberately NOT in this set: tool absence is already captured
# by scanner_version ("unknown" / "stdlib-pyX.Y"), so the cache key self-heals
# the moment the tool appears — those WARNINGs are deterministic given the key
# and remain cacheable.
# TRDD-Y633WUHQ: the sandbox rows that mean "nothing was linted" are non-cacheable at any level (a refusal,
# a timeout, an output cap, a drain cut, a missing tool or an unverified tool), and so is the TypeScript
# not-linted row: caching them would pin "clean" on files that were never linted.
_NON_CACHEABLE_ANY_LEVEL_MARKERS: tuple[str, ...] = (
    "not linted (TRDD-Y633WUHQ)",
    "TypeScript not linted",
)
_NON_CACHEABLE_WARNING_MARKERS: tuple[str, ...] = (
    "timed out",
    "possible binary or environment issue",
)


def _report_has_non_cacheable_outcome(report: ValidationReport) -> bool:
    """True if ``report`` carries a transient (non-deterministic) finding.

    Such an outcome must not be cached — see ``_NON_CACHEABLE_WARNING_MARKERS``.
    Only WARNING-level findings are inspected because every transient marker
    above is emitted at WARNING level; scoping to WARNING avoids a false match
    on a legitimate MAJOR/MINOR message that happened to contain a fragment.
    """
    for r in report.results:
        if any(marker in r.message for marker in _NON_CACHEABLE_ANY_LEVEL_MARKERS):
            return True
        if r.level != "WARNING":
            continue
        if any(marker in r.message for marker in _NON_CACHEABLE_WARNING_MARKERS):
            return True
    return False


def _replay_results_into_report(
    serialised: list[dict],
    report: ValidationReport,
) -> None:
    """Re-inject cached findings into ``report``.

    The cache stores ``[ValidationResult.to_dict(), ...]``; this
    helper rebuilds ``ValidationResult`` instances and appends them
    to the live report so the final summary, score, and exit code
    are byte-identical to the no-cache path.
    """
    for entry in serialised:
        if not isinstance(entry, dict):
            continue
        level = entry.get("level")
        message = entry.get("message")
        if not isinstance(level, str) or not isinstance(message, str):
            continue
        # ``Level`` is a Literal alias erased at runtime, so neither
        # ValidationResult.__init__ nor ValidationReport.add() does ANY
        # runtime validation of the level string. A cross-release or
        # corrupted cache could carry a typo, a stray trailing space
        # ("CRITICAL "), or a foreign value, and the exit-code logic
        # uses exact string equality — an unknown level would be
        # silently mis-bucketed as non-blocking. Route every cached
        # level through normalize_level(): valid levels pass through
        # unchanged ("MAJOR" -> "MAJOR"); anything else collapses to
        # the safe default "INFO".
        result = ValidationResult(
            level=normalize_level(level),
            message=message,
            file=entry.get("file"),
            line=entry.get("line"),
            phase=entry.get("phase"),
            fixable=bool(entry.get("fixable", False)),
            fix_id=entry.get("fix_id"),
            category=str(entry.get("category", "")),
            suggestion=entry.get("suggestion"),
        )
        report.results.append(result)


# Per-language linter config files. Editing one of these changes the lint
# OUTPUT for the same source bytes, so its content MUST be folded into the cache
# key — otherwise an edit to `.markdownlint.json` / ruff config / `.eslintrc`
# returned stale findings for up to the 30-day TTL. (audit MAJOR cache #1)
_LANG_CONFIG_FILENAMES: dict[str, tuple[str, ...]] = {
    "markdown": (
        ".markdownlint.json",
        ".markdownlint.jsonc",
        ".markdownlint.yaml",
        ".markdownlint.yml",
        ".markdownlintrc",
        ".markdownlint-cli2.jsonc",
        ".markdownlint-cli2.yaml",
        ".markdownlint-cli2.cjs",
    ),
    "python": (
        "pyproject.toml",
        "ruff.toml",
        ".ruff.toml",
        "setup.cfg",
        "tox.ini",
        # Type-checker config — folded in so switching/editing the canonical
        # checker (pyright<->mypy) invalidates the lint cache (issue #58).
        "pyrightconfig.json",
        "mypy.ini",
        ".mypy.ini",
    ),
    "javascript": (
        ".eslintrc",
        ".eslintrc.js",
        ".eslintrc.cjs",
        ".eslintrc.json",
        ".eslintrc.yml",
        ".eslintrc.yaml",
        "eslint.config.js",
        "eslint.config.mjs",
        "eslint.config.cjs",
        "package.json",
        "tsconfig.json",
    ),
    "yaml": (".yamllint", ".yamllint.yaml", ".yamllint.yml"),
    "shell": (".shellcheckrc",),
    "rust": ("rustfmt.toml", ".rustfmt.toml", "clippy.toml", ".clippy.toml"),
    "dockerfile": (".hadolint.yaml", ".hadolint.yml"),
    "css": (".stylelintrc", ".stylelintrc.json", ".stylelintrc.yaml", "stylelint.config.js"),
    "sql": (".sqlfluff",),
}


def _config_fingerprint(lang: str, plugin_root: Path) -> str:
    """Hash the resolved linter config files for ``lang`` that exist under
    ``plugin_root`` so editing one invalidates the lint cache. (audit MAJOR cache #1)"""
    h = hashlib.sha256()
    for name in _LANG_CONFIG_FILENAMES.get(lang, ()):
        cfg = plugin_root / name
        try:
            if cfg.is_file():
                h.update(name.encode("utf-8"))
                h.update(b"\0")
                h.update(cfg.read_bytes())
                h.update(b"\0")
        except OSError:
            continue
    return h.hexdigest()


def _version_tools(lang: str) -> tuple[str, ...]:
    """The tools whose version is part of the cache key of ``lang``."""
    primary = _PRIMARY_TOOL.get(lang, lang)
    return (primary, "oxlint") if lang == "javascript" else (primary,)


def _unread_versions(lang: str) -> list[str]:
    """One line per tool of ``lang`` whose version could not be read; call it after ``_build_cache_key``.

    A tool the sandbox never runs (tool-not-verified) is left out: its own WARNING already says so.
    """
    failures = ((tool, version_probe_failure(tool)) for tool in _version_tools(lang))
    return [
        f"The version of {tool} could not be read ({why}); this lint result is not cached"
        for tool, why in failures
        if why and why != "tool-not-verified"
    ]


def _build_cache_key(
    lang: str,
    files: list[Path],
    plugin_root: Path,
    *,
    strict_missing_tools: bool,
    allow_compile: bool = False,
) -> CacheKey | None:
    """Return a CacheKey for ``lang`` over ``files`` — None if uncacheable.

    Returns None for languages we don't model in ``_LANG_LINTER_ARGS``
    (defensive — every key from ``_DISPATCH`` is mapped today, but a
    new language added without a flag-list entry should miss the
    cache rather than collide with another language's entry), and when
    the version of a tool in the key could not be read.
    """
    flag_list = _LANG_LINTER_ARGS.get(lang)
    if flag_list is None:
        return None
    if not files:
        return None

    # Tree merkle of the language's input files (relative to plugin
    # root, so the merkle is stable across machines).
    merkle = tree_merkle(files, base=plugin_root)

    # The args hash also encodes the strict_missing_tools knob —
    # a strict run vs a soft run can produce different findings
    # for the same file content (a missing tool is MAJOR vs WARNING).
    args = list(flag_list)
    args.append(f"strict_missing_tools={strict_missing_tools}")
    # Fold the resolved linter config content into the key so editing a config
    # file invalidates the cache (audit MAJOR cache #1).
    args.append(f"config_fingerprint={_config_fingerprint(lang, plugin_root)}")
    # Fold this lint engine's own code revision into the key so a CPV fix to
    # output PROCESSING (e.g. issue #132's htmlhint banner strip) invalidates
    # warm cache entries instead of serving stale findings after a CPV upgrade.
    args.append(f"lint_engine_rev={_LINT_ENGINE_CODE_REV}")
    # TRDD-Y633WUHQ S4: the cache key carries the CODE hash of every module that decides what runs (the engine,
    # the sandbox) and of the CPV-owned configs, plus allow_compile, the rustfmt edition and oxlint's version or
    # absence - a warm entry computed under another design is never served after the upgrade.
    args.append(f"sandbox_rev={_SANDBOX_CODE_REV}")
    args.append(f"lint_config_rev={_CONFIG_CODE_REV}")
    args.append(f"allow_compile={allow_compile}")
    args.append(f"rustfmt_edition={_rustfmt_edition(plugin_root) if lang == 'rust' else 'n/a'}")
    args.append(f"oxlint={get_scanner_version('oxlint', plugin_root) if lang == 'javascript' else 'n/a'}")
    args_hash = sha256_of_args(args)

    primary_tool = _PRIMARY_TOOL.get(lang, lang)
    # stdlib-backed linters (json, toml) don't have a meaningful
    # external version. Tag them with "stdlib" so a stdlib upgrade
    # (Python version bump) invalidates the cache.
    if primary_tool in ("json", "tomllib"):
        scanner_version = f"stdlib-py{sys.version_info.major}.{sys.version_info.minor}"
    else:
        scanner_version = get_scanner_version(primary_tool, plugin_root)
    if any(version_probe_failure(tool) for tool in _version_tools(lang)):
        return None  # two results of different tool versions would share the key (TRDD-DRUU15TG)

    return CacheKey(
        target_id=f"{plugin_root}::{lang}",
        content_sha256=merkle,
        scanner_name=f"cpv-lint:{lang}",
        scanner_version=scanner_version,
        args_hash=args_hash,
    )


def lint_repo(
    plugin_root: Path,
    report: ValidationReport,
    *,
    strict_missing_tools: bool = True,
    languages: list[str] | None = None,
    cache: ScannerCache | None = None,
    quiet: bool = False,
    allow_compile: bool = False,
) -> bool:
    """Run every applicable linter across the gitignore-filtered tree.

    Args:
        plugin_root: Project root.
        report: Findings sink — MAJOR for hard errors, MINOR for soft
            findings, INFO for tool unavailability in soft mode, WARNING
            for timeouts and missing tools (soft mode).
        strict_missing_tools: When True (default), a missing linter for
            any DETECTED language is recorded as MAJOR and the function
            returns False. When False, the same situation is a WARNING
            and the run continues.
        languages: When supplied, restrict the run to this subset of
            language names. Unknown names are silently skipped.
        cache: Phase D scanner-result cache. When ``None`` (default), a
            ``ScannerCache`` against the user's home cache directory is
            constructed. Tests can pass an isolated cache via
            ``ScannerCache(cache_dir=tmp_path / "cache")``. When the
            cache hits for a language, the cached findings are replayed
            into ``report`` and the linter subprocess is skipped.
        quiet: When True, suppress the two human-readable stdout writes
            this function makes (the ``Detected languages: ...`` line and
            the per-language ``[LABEL] N file(s)`` headers). Findings are
            STILL recorded into ``report`` exactly as before — only the
            decorative terminal output is muted. ``validate_plugin.py``
            passes ``quiet=True`` whenever ``--json`` is active so stdout
            ends up containing ONLY the machine-readable JSON object (the
            ``--json`` contract: stdout = JSON only, human text → stderr).

    Returns:
        True iff all language results were collected, no linter added a
        MAJOR/CRITICAL, and no missing-tool failure occurred (in strict mode).
        MINOR/WARNING findings do not flip the return value.
    """
    # Issue #148 opt-out: when PLUGIN_SKIP_REPO_LINT is set, skip the whole
    # phase. A downstream CI already running its own linter (Mega-Linter, etc.)
    # uses this to avoid a redundant second lint that — on a cold runner — can
    # also block. Return True (no findings, treated as pass) and record ONE INFO
    # so the report explains the empty result instead of looking like a clean
    # lint that never ran.
    if _repo_lint_disabled():
        if not quiet:
            print("  REPO LINT skipped (PLUGIN_SKIP_REPO_LINT set)")
        report.info("REPO LINT phase skipped via PLUGIN_SKIP_REPO_LINT")
        return True
    if cache is None:
        # Default: a real on-disk cache under the user's home dir.
        # Tests that want isolation pass their own ScannerCache.
        cache = ScannerCache()
    detected = detect_languages(plugin_root)
    if not detected:
        report.info("No source files found to lint")
        return True

    selected = (
        {lang: files for lang, files in detected.items() if lang in set(languages)}
        if languages is not None
        else detected
    )
    if not selected:
        report.info("No files matched the requested language subset: " + ", ".join(sorted(languages or [])))
        return True

    if not quiet:
        print(f"  Detected languages: {', '.join(sorted(selected.keys()))}")

    # Phase B (v2.76.0) — run every applicable linter in parallel.
    # Each lint function is essentially a series of subprocess calls
    # (ruff, eslint, shellcheck, gofmt, …); subprocesses release the
    # GIL while they wait, so a ThreadPoolExecutor gives near-linear
    # speedup without adding any new dependency.
    #
    # Output ordering must remain deterministic (alphabetical by
    # language) regardless of which linter finishes first, so each
    # task writes both its findings and its captured stdout into a
    # per-language buffer, and the main thread replays them in
    # sorted order after the pool drains.
    #
    # IMPORTANT — no `contextlib.redirect_stdout` inside the thread
    # tasks. ``redirect_stdout`` mutates the process-global
    # ``sys.stdout`` reference: with N concurrent threads the last one
    # to exit may restore a stale per-thread buffer instead of the
    # real stdout, swallowing every subsequent write made by the main
    # thread (this exact bug surfaced in early Phase B drafts). All
    # CPV lint helpers route their output through ``report.X(...)``
    # and ``capture_output=True`` subprocesses, so there is no inner
    # ``print()`` to capture. The per-language `[LABEL] N file(s)`
    # header line is the only direct stdout write — we synthesise it
    # explicitly into the per-task buffer here, and replay everything
    # in canonical order after the pool drains.
    sorted_langs = sorted(selected.keys())

    def _run_one(lang: str) -> tuple[str, ValidationReport, str, bool]:
        """Lint one language in isolation.

        Returns ``(lang, per_task_report, header_line, passed)``. The
        per-task report is merged into the caller's ``report`` in
        canonical order; the header line is replayed verbatim so the
        terminal sees exactly the same lines the serial version
        printed (just possibly re-ordered by language).

        Phase D — before invoking the linter, look up a cache entry
        keyed on (plugin_root, lang, file-content merkle, args, scanner
        version). On hit, replay the cached findings into ``local_report``
        and return without spawning any subprocess. On miss, run the
        linter and cache the resulting findings + pass flag.
        """
        local_report = ValidationReport()
        # WHY here: own_repo is a fact about THIS target (is it the checkout holding the running scripts?), so
        # it is computed once per language and never taken from a caller name, marker or env var.
        own_repo = _target_is_own_repo(plugin_root)
        files = selected[lang]
        label = _LANG_LABEL.get(lang, lang.upper())
        # The only stdout write the serial version produced per
        # language — synthesise it here so the main-thread replay
        # below can emit it in alphabetical order.
        header_line = f"  [{label}] {len(files)} file(s)\n"
        lint_fn = _DISPATCH.get(lang)
        if lint_fn is None:
            # Programming error — `detect_languages` returned a key
            # the dispatch table doesn't know about. Fail loud, into
            # this task's local report so the merge step sees it.
            local_report.major(f"No lint function registered for language '{lang}' — CPV dispatch table out of sync")
            return lang, local_report, header_line, False

        # Phase D — cache lookup. Build the key off the file contents
        # and tool versions so the entry is invalidated by ANY drift.
        cache_key = _build_cache_key(
            lang, files, plugin_root, strict_missing_tools=strict_missing_tools, allow_compile=allow_compile
        )
        for note in _unread_versions(lang):
            local_report.info(note)
        if cache_key is not None:
            cached = cache.get(cache_key)
            if cached is not None and isinstance(cached.get("findings"), list):
                # Cache hit — replay findings into the local report
                # and return WITHOUT invoking any linter subprocess.
                # This is the warm-path win that makes a re-run of
                # `validate_plugin --strict` after a single edit go
                # from ~15s to <2s.
                _replay_results_into_report(cached["findings"], local_report)
                passed = bool(cached.get("passed", True))
                return lang, local_report, header_line, passed

        passed = lint_fn(
            plugin_root,
            files,
            local_report,
            strict_missing_tools=strict_missing_tools,
            own_repo=own_repo,
            allow_compile=allow_compile,
        )

        # Phase D — write the result back to the cache for future
        # warm runs. Serialise the findings via to_dict() so the
        # cache entry is pure JSON. put() is best-effort: if the
        # write fails, the next run simply re-misses and re-scans.
        #
        # Do NOT cache a NON-DETERMINISTIC outcome (a timeout, or a
        # markdownlint binary/env failure): those depend on run-time
        # conditions, not on the cached inputs, so caching them would
        # pin a transient skip as a durable "clean" result for the full
        # cache TTL and leave the affected files silently unlinted until
        # their content or the tool version changed. Recompute next run.
        if cache_key is not None and not _report_has_non_cacheable_outcome(local_report):
            try:
                serialised = [r.to_dict() for r in local_report.results]
                cache.put(
                    cache_key,
                    {
                        "findings": serialised,
                        "passed": passed,
                        "ts": time.time(),
                    },
                )
            except Exception:
                # Cache writes must NEVER affect lint correctness —
                # swallow any unexpected error and continue.
                pass

        return lang, local_report, header_line, passed

    if not sorted_langs:
        # Defensive — `selected` is non-empty by the early return above,
        # but guard against future refactors that could reach here with
        # an empty dict and accidentally pass `max_workers=0` to the
        # executor (which raises ValueError).
        return True

    # Escape hatch (Agent B2 / task #384): `CPV_LINT_PARALLEL=0` forces
    # the serial fan-out path. Used in three places:
    #   1. Parity tests pinning that serial vs parallel produce
    #      identical findings (same content, same order).
    #   2. Debugging — if a future linter helper turns out NOT to be
    #      thread-safe, a user can fall back without editing source.
    #   3. Single-core CI runners where the ThreadPoolExecutor overhead
    #      is not worth it (rare; default still parallel).
    #
    # Any non-empty value other than "0" / "false" / "no" (case-insensitive)
    # keeps parallel ON — biased towards staying parallel since the
    # speedup is real on the typical workload (15 languages, 8-core box).
    parallel_env = os.environ.get("CPV_LINT_PARALLEL", "1").strip().lower()
    parallel_enabled = parallel_env not in {"0", "false", "no", ""}

    # Issue #162 — the aggregate wall-clock ceiling for the whole phase. Bounds
    # the SUM of the (individually #148-bounded) linters so a cold-runner linter
    # storm can never march REPO LINT past the CI job's own `timeout-minutes`.
    # Shared by both the parallel and serial paths below.
    phase_budget = _phase_timeout()

    results: list[tuple[str, ValidationReport, str, bool]] = []
    if parallel_enabled:
        # max_workers caps at 8 to keep the system responsive on machines
        # with many subprocess-heavy linters configured. Linters never
        # share state, so the pool's only contention is the subprocess
        # spawn syscall and disk IO — both of which scale well beyond 8
        # in practice but plateau in benefit past that point.
        max_workers = min(8, len(sorted_langs))
        # Manual executor lifecycle (NOT a `with` block): on a budget timeout we
        # must `shutdown(wait=False, cancel_futures=True)` to return promptly. A
        # `with` block's __exit__ calls shutdown(wait=True), which would re-block
        # on the very in-flight linters we are trying to escape (issue #162).
        ex = ThreadPoolExecutor(max_workers=max_workers)
        try:
            # `executor.map` preserves input order and yields results as they
            # arrive; `timeout=` is measured from THIS call, making it a true
            # aggregate deadline across every language. On exhaustion __next__
            # raises FuturesTimeoutError; the suffix identifies results not
            # collected, including work that may already have run.
            for outcome in ex.map(_run_one, sorted_langs, timeout=phase_budget):
                results.append(outcome)
        except FuturesTimeoutError:
            uncollected = sorted_langs[len(results) :]
            report.major(_phase_budget_skip_message(phase_budget, uncollected))
        finally:
            # cancel_futures kills the QUEUED languages immediately; the
            # ≤max_workers in-flight linters are each already per-linter-bounded,
            # so they finish/die on their own ceiling in the background — we do
            # not wait on them (wait=False), so the phase returns promptly.
            ex.shutdown(wait=False, cancel_futures=True)
    else:
        # Serial fallback — preserves byte-identical semantics by calling
        # the same per-language work function (`_run_one`) one at a time,
        # in canonical alphabetical order. Same cache, same dispatch,
        # same report merge order — only the executor is removed.
        phase_start = time.monotonic()
        for idx, lang in enumerate(sorted_langs):
            # Check BEFORE starting each language so the phase stops launching new
            # work once the budget is spent; the language already running is
            # bounded by its own per-linter ceilings, so the overrun is finite.
            # `idx > 0` guarantees at least one language always runs.
            if idx > 0 and time.monotonic() - phase_start >= phase_budget:
                report.major(_phase_budget_skip_message(phase_budget, sorted_langs[idx:]))
                break
            results.append(_run_one(lang))

    # Replay in canonical (alphabetical) order so logs are stable
    # across runs even if linters finish in different orders. Serial
    # path is already alphabetical (we iterated `sorted_langs`), but
    # the sort is cheap and keeps the contract explicit.
    results.sort(key=lambda t: t[0])

    # Collected successes alone cannot establish complete lint coverage.
    all_passed = len(results) == len(sorted_langs)
    for _lang, local_report, header_line, passed in results:
        if header_line and not quiet:
            sys.stdout.write(header_line)
        report.merge(local_report)
        if not passed:
            all_passed = False

    return all_passed


# ---------------------------------------------------------------------------
# Standalone CLI (legacy compat)
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Run lint_repo from the command line.

    Used by `cpv-remote-validate lint` (legacy alias) and any developer
    who wants to invoke linting without the surrounding plugin
    validation pipeline.
    """
    import argparse

    parser = argparse.ArgumentParser(
        prog="cpv-lint-engine",
        description="Read-only repo lint engine for CPV (15 languages).",
    )
    parser.add_argument(
        "path",
        nargs="?",
        default=".",
        help="Repository root (default: cwd)",
    )
    parser.add_argument(
        "--soft-missing-linters",
        action="store_true",
        help="Treat missing linters as WARNING instead of MAJOR (local dev only).",
    )
    args = parser.parse_args(argv)

    plugin_root = Path(args.path).resolve()
    if not plugin_root.is_dir():
        print(f"Error: {plugin_root} is not a directory", file=sys.stderr)
        return 2

    report = ValidationReport()
    print(f"=== Linting {plugin_root} ===")
    passed = lint_repo(
        plugin_root,
        report,
        strict_missing_tools=not args.soft_missing_linters,
    )

    # Issue #108: surface the actual findings, not just a count. Before the
    # compact summary, print one Detail block per non-PASSED result with its
    # severity, message (which already carries the per-finding rule-code /
    # location / text for ruff), and file:line when known. A clean run has no
    # non-PASSED results, so nothing is printed here — the summary still shows
    # PASSED=N as before.
    detail_levels = ("CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING", "INFO")
    details = [r for r in report.results if r.level in detail_levels]
    if details:
        print()
        print("Details:")
        for r in details:
            loc = ""
            if r.file:
                loc = f" ({r.file}:{r.line})" if r.line else f" ({r.file})"
            print(f"  [{r.level}] {r.message}{loc}")

    # Compact summary
    counts: dict[str, int] = {}
    for r in report.results:
        counts[r.level] = counts.get(r.level, 0) + 1
    print()
    print(
        "Summary: "
        + ", ".join(
            f"{lvl}={counts.get(lvl, 0)}" for lvl in ("CRITICAL", "MAJOR", "MINOR", "WARNING", "INFO", "PASSED")
        )
    )
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())
