#!/usr/bin/env python3
"""Lint sandbox: run linters on per-tool temporary mirrors, never on the plugin tree (TRDD-Y633WUHQ).

WHY this module exists: validating a plugin must never execute code that the plugin owns. A linter loads
code from the tree it is pointed at - eslint executes JS configs, mypy imports ``plugins=`` modules, npx and
bunx run ``node_modules/.bin`` binaries, cargo runs ``build.rs``. The owner decision (2026-11-29, TRDD-Y633WUHQ
"Owner decision (lint design)") is that every caller lints a temporary copy with CPV's own configs and binaries
from PATH, from a cwd outside the plugin.

One implementation for every caller (``cpv_lint_engine``, ``validate_hook``, ``cpv_scanner_cache``). Stdlib only
at import time: it must stay importable before any dependency is installed and must never import anything from
the target (``run_tool`` imports CPV's own ``cpv_validation_common`` lazily for the engine resolver route).

Contents:
  * R2 ``safe_env`` / ``filter_path``  - the spawn environment (PATH filtered, loader variables dropped)
  * R1 ``resolve_spawn_argv``          - the binary must not live in the plugin tree (refusal = a row)
  * S1 ``build_mirror``                - fd-based copy of regular files into a per-tool mirror; every skipped or excluded
                                          input is a row with its path (SKIP_SEVERITY or EXCLUDED_SEVERITY), none is silent
  * S1 ``_mirror_base``                - the mirror root: the first candidate (temp dir, $XDG_RUNTIME_DIR, per-user
                                          cache dir) whose every ancestor no other user can write (F2, commit B2a)
  * S1 ``map_back``                    - mirror paths in tool output -> the plugin's own paths
  * S1 ``run_tool``                    - the spawn choke point (commit B2a): measured tools only, argv contract,
                                          safe_env, cwd = mirror root, timeout / output cap / argv batches, rows
  * ``config_path``                    - CPV-owned configs, always resolved from THIS file, never from a target
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import importlib.util
import ntpath
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType

__all__ = [
    "CONFIG_DIR",
    "CPV_ENV_OVERRIDES",
    "DENY_DIRS",
    "DROPPED_ENV_PATTERNS",
    "DROPPED_ENV_VARS",
    "EXCLUDED_SEVERITY",
    "NONINTERACTIVE_ENV",
    "OUTPUT_CAP_BYTES",
    "RUNTIME_CONFIG_NAMES",
    "SECOND_TRY_FACTOR",
    "SKIP_SEVERITY",
    "TOOL_POLICY",
    "Mirror",
    "Resolved",
    "SandboxError",
    "SandboxRefusal",
    "SandboxRow",
    "ToolPolicy",
    "ToolResult",
    "build_mirror",
    "config_path",
    "filter_path",
    "is_denied_file_name",
    "is_dropped_env_name",
    "map_back",
    "resolve_spawn_argv",
    "run_tool",
    "safe_env",
    "sys_prefix_warning",
]
# --- CPV-owned configs ----------------------------------------------------------------------------------
# WHY resolved from __file__: a config path built from the target (or the cwd) would let the plugin under
# validation substitute its own config - the exact attack this module closes.
CONFIG_DIR: Path = Path(__file__).resolve().parent / "cpv_lint_configs"

_CONFIG_FILES: dict[str, str] = {
    "eslint": "cpv-eslint.config.mjs",  # NOT eslint.config.* so eslint can never auto-discover it
    "oxlint": "cpv-oxlintrc.json",
    "mypy": "cpv-mypy.ini",
    "markdownlint": "cpv-markdownlint.json",
    "yamllint": "cpv-yamllint.yaml",
    "stylelint": "cpv-stylelint.json",
    "htmlhint": "cpv-htmlhint.json",
    "hadolint": "cpv-hadolint.yaml",
    "rustfmt": "rustfmt.toml",  # rustfmt --config-path takes this file
}


def config_path(tool: str) -> Path:
    """Absolute path of the CPV-owned config for ``tool`` (KeyError for an unknown tool)."""
    return CONFIG_DIR / _CONFIG_FILES[tool]


# --- R2: the spawn environment --------------------------------------------------------------------------
# WHY these names: each one makes a child load code, run a compiler wrapper, read a config file or pick an
# interpreter or toolchain chosen by whoever set it (TRDD-Y633WUHQ S1 R2, A1, A4). GOTOOLCHAIN=local stops the go
# command downloading and running a toolchain named by the target's go.mod; PYTHONSAFEPATH=1 stops a python
# child putting the script directory or the cwd on sys.path (python 3.11+; older pythons ignore it).
# Out of reach by design: LD_PRELOAD and DYLD_* already affect CPV itself before this module runs, so dropping
# them from a child would protect nothing.
# NOT dropped in commit B1 (decision of commit B2, with the rustfmt real-tool test as the positive control):
# CARGO_HOME and RUSTUP_TOOLCHAIN. Dropping them can make a rustup proxy fail to find a toolchain, which turns
# rustfmt off silently.
DROPPED_ENV_VARS: tuple[str, ...] = (
    "NODE_OPTIONS",
    "NODE_PATH",
    "MYPYPATH",
    "PYTHONPATH",
    "PYTHONHOME",
    "PYTHONUSERBASE",
    "RUSTC",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "RUSTFLAGS",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
    "GOFLAGS",
    "GOENV",
    "CC",
    "CXX",
    "NPM_CONFIG_USERCONFIG",
    "SHELLCHECK_OPTS",
    "YAMLLINT_CONFIG_FILE",
    "ESLINT_USE_FLAT_CONFIG",
    # WHY (CI-only failure 2026-12-04): a hosted-runner environment variable must never change a linter's
    # output format. With GITHUB_ACTIONS set, yamllint auto-switches to `--format github`, which renders a rule
    # as `[key-duplicates]` instead of `(key-duplicates)`. CPV parses parsable/JSON, never GitHub's annotation
    # format, so these are dropped: test_yamllint_preserves_cpv_diagnostics failed on CI alone before this.
    "GITHUB_ACTIONS",
    "GITHUB_STEP_SUMMARY",
    "GITHUB_OUTPUT",
    "GITHUB_ENV",
    # A4: toolchain and cache roots that select a compiler, a linker, a runner or a registry (a plugin can ship
    # a cargo config that points at its own). Dropped because a plugin must not steer them; a rustup proxy still
    # finds the default toolchain and $HOME/.cargo when they are unset (measured: cargo build succeeds unset).
    "CARGO_HOME",
    "RUSTUP_TOOLCHAIN",
)

# fnmatch patterns, matched case-insensitively (npm reads npm_config_* in any case): whole families of tool
# options that can name a config, a registry, a linker or a runner.
DROPPED_ENV_PATTERNS: tuple[str, ...] = (
    "CGO_*",
    "npm_config_*",
    "CARGO_TARGET_*_LINKER",
    "CARGO_TARGET_*_RUNNER",
    "HADOLINT_*",
    "markdownlint_*",
)

# The only values CPV itself puts back after the drop, chosen by name by the caller through
# ``safe_env(cpv_overrides=...)``; ``extra`` can never carry a dropped name.
CPV_ENV_OVERRIDES: dict[str, str] = {
    "ESLINT_USE_FLAT_CONFIG": "true",
    "YAMLLINT_CONFIG_FILE": str(config_path("yamllint")),
    # the pinned channel for NPM_CONFIG_YES: every npm_config_* inherited variable is dropped, so the first-run
    # fetcher answer (issue #74) can only come back through here (the value in NONINTERACTIVE_ENV stays as is)
    "NPM_CONFIG_YES": "true",
}


# Names ``safe_env`` sets itself (lowercase): ``extra`` may not name them. See ``safe_env`` (F6).
_PINNED_ENV_NAMES: frozenset[str] = frozenset(
    {"path", "gotoolchain", "pythonsafepath", "cgo_enabled", "pythondontwritebytecode", "ruff_no_cache", "mypy_cache_dir"}
)


# NOTE: the drop is case-insensitive, so on POSIX it also removes lowercase look-alikes of a dropped name (cc,
# rustc). Harmless: no tool of the policy reads them.
def is_dropped_env_name(name: str) -> bool:
    """True when ``safe_env`` removes an inherited variable of this name (exact name or pattern, any case)."""
    low = name.lower()
    return any(low == n.lower() for n in DROPPED_ENV_VARS) or any(
        fnmatch.fnmatchcase(low, pat.lower()) for pat in DROPPED_ENV_PATTERNS
    )


# Same values as cpv_lint_engine._NONINTERACTIVE_ENV (a test pins the equality): a first-run fetcher must never
# stop to ask a question on a runner with no TTY (issue #74).
NONINTERACTIVE_ENV: dict[str, str] = {
    "CI": "1",
    "DEBIAN_FRONTEND": "noninteractive",
    "NPM_CONFIG_YES": "true",
    "PIP_NO_INPUT": "1",
    "PIP_DISABLE_PIP_VERSION_CHECK": "1",
    "PYTHONUNBUFFERED": "1",
    "UV_NO_PROGRESS": "1",
    "GIT_TERMINAL_PROMPT": "0",
    "HOMEBREW_NO_AUTO_UPDATE": "1",
}


class SandboxError(RuntimeError):
    """The sandbox cannot give its guarantee (for example the temp dir is inside the target)."""


@dataclass(frozen=True)
class SandboxRow:
    """One visible finding of the sandbox itself; never silence (TRDD-Y633WUHQ: a refusal is a row).

    ``severity`` is "MAJOR", "WARNING", "MINOR" or "INFO" (see SKIP_SEVERITY and EXCLUDED_SEVERITY); the engine
    maps it onto its own report API.
    """

    severity: str
    code: str
    message: str
    path: str | None = None
    tool: str | None = None


class SandboxRefusal(SandboxError):
    """A spawn was refused; ``rows`` holds the visible reason."""

    def __init__(self, rows: Sequence[SandboxRow]) -> None:
        super().__init__("; ".join(r.message for r in rows) or "refused")
        self.rows: list[SandboxRow] = list(rows)


def _real(path: str | os.PathLike[str]) -> str:
    return os.path.realpath(os.fspath(path))


def _rel_under_folded(path: str, root: str) -> str | None:
    """Fallback of ``_rel_under`` when ``root`` cannot be stat'ed: case-folded, separator-aware text compare."""
    p, r = path.lower(), root.lower().rstrip(os.sep)
    if p == r:
        return "."
    if p.startswith(r + os.sep):
        return path[len(r) + 1 :]
    return None


def _rel_under(path: str, root: str) -> str | None:
    """Path of ``path`` relative to ``root`` ("." for ``root`` itself), or None when it is not inside ``root``.

    WHY identity and not text (TRDD-Y633WUHQ A2, MEASURED 2026-11-29): macOS APFS is case-insensitive and
    realpath keeps the spelling the caller gave, so `/x/PLUGIN/bin` and `/x/plugin` are one directory with two
    spellings and a string compare called the first one "outside the plugin". We walk ``path`` and its
    ancestors and compare each with ``root`` by (st_dev, st_ino); the names walked past are the relative path.
    The leaf is lstat'ed (a symlink leaf is never followed to decide containment), ancestors are stat'ed. An
    ancestor that cannot be stat'ed (a PATH entry that does not exist yet) is skipped, not an answer.
    WHY the fallback: when ``root`` itself cannot be stat'ed (or the filesystem reports inode 0) identity is
    unavailable, so a case-folded compare is used: it fails toward "inside", the safe side for every caller.
    """
    try:
        root_st = os.stat(root)
    except OSError:
        return _rel_under_folded(path, root)
    if root_st.st_ino == 0:
        return _rel_under_folded(path, root)
    ident = (root_st.st_dev, root_st.st_ino)
    tail: list[str] = []
    cur = path
    leaf = True
    while True:
        try:
            st = os.lstat(cur) if leaf else os.stat(cur)
        except OSError:
            pass
        else:
            if st.st_ino != 0 and (st.st_dev, st.st_ino) == ident:
                return os.sep.join(reversed(tail)) or "."
        leaf = False
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        tail.append(os.path.basename(cur))
        cur = parent


def _under(path: str, root: str) -> bool:
    """True when ``path`` is ``root`` or inside it (by identity, see ``_rel_under``; never a bare prefix match).

    The one containment helper for filter_path, resolve_spawn_argv, sys_prefix_warning and the temp-dir check
    in build_mirror.
    """
    return _rel_under(path, root) is not None


def _own_repo_root() -> Path:
    """Test seam: the CPV checkout that holds the running scripts (the only target own_repo may name)."""
    return Path(__file__).resolve().parents[1]


def _assert_own_repo(target_root: str | os.PathLike[str]) -> None:
    """Raise SandboxError unless ``target_root`` is the same file as the CPV checkout running this code.

    WHY enforced and not only documented (round 2, item 3): own_repo lifts the sys.prefix exclusion; a caller
    that set it for an outside plugin would trust plugin-owned binaries. The fact checked is one no plugin
    controls (inode identity with Path(__file__).parents[1]); a target that cannot be stat-ed is refused.
    """
    try:
        same = os.path.samefile(os.fspath(target_root), _own_repo_root())
    except OSError:
        same = False
    if not same:
        raise SandboxError("own_repo was set for a target that is not the CPV checkout running this code; refusing")


def filter_path(path_value: str, target_root: str | os.PathLike[str], *, own_repo: bool = False) -> str:
    """R2: drop empty and relative PATH entries and every entry inside the target (sys.prefix kept for own_repo).

    WHY empty/relative: an empty or "." entry means the current directory, which can be the plugin. WHY
    sys.prefix stays only with ``own_repo`` (commit B2a rule): CPV's own venv may live inside its own checkout
    (the publish gate); anywhere else a venv inside the target is plugin-owned and is dropped.
    """
    real_target = _real(target_root)
    if own_repo:
        _assert_own_repo(target_root)
    real_prefix = _real(sys.prefix)
    kept: list[str] = []
    for entry in path_value.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        real_entry = _real(entry)
        if _under(real_entry, real_target) and not (own_repo and _under(real_entry, real_prefix)):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def safe_env(
    target_root: str | os.PathLike[str],
    base: Mapping[str, str] | None = None,
    extra: Mapping[str, str] | None = None,
    *,
    cpv_overrides: Iterable[str] | None = None,
    own_repo: bool = False,
) -> dict[str, str]:
    """R2: the environment for a linter child. ``base`` defaults to os.environ; it is never modified.

    ``own_repo`` is passed to ``filter_path`` (see ``run_tool`` for who may set it).

    ``extra`` adds variables after the drop and raises ValueError when it names a dropped variable (a caller
    must not smuggle one back in) or a variable ``safe_env`` pins itself (``_PINNED_ENV_NAMES`` and the keys of
    ``CPV_ENV_OVERRIDES``, compared case-insensitively). ``cpv_overrides`` names keys of ``CPV_ENV_OVERRIDES``;
    their pinned values are set after the drop and any other key raises ValueError. A bare ``str`` raises
    TypeError: iterating it would name single characters.
    """
    if own_repo:
        _assert_own_repo(target_root)
    # WHY an explicit isinstance check (item 6): a bare name passed by mistake would otherwise be read as one
    # one-character name per letter and fail with a confusing message, or worse pass for a one-letter key.
    if isinstance(cpv_overrides, str):
        raise TypeError("cpv_overrides must be an iterable of names, not a str")
    wanted = list(cpv_overrides) if cpv_overrides is not None else []
    for key in wanted:
        if key not in CPV_ENV_OVERRIDES:
            raise ValueError(f"cpv_overrides names {key!r}, which is not in CPV_ENV_OVERRIDES")
    # WHY (F6): `extra` is applied last, so a caller naming PATH, GOTOOLCHAIN, PYTHONSAFEPATH, CGO_ENABLED or a
    # CPV override would silently undo the pin or the PATH filter this function exists to apply.
    reserved = _PINNED_ENV_NAMES | {k.lower() for k in CPV_ENV_OVERRIDES}
    for key in extra or ():
        if is_dropped_env_name(key):
            raise ValueError(f"extra names {key!r}, a variable safe_env drops")
        if key.lower() in reserved:
            raise ValueError(f"extra names {key!r}, a variable safe_env pins itself")
    env = {k: v for k, v in (os.environ if base is None else base).items() if not is_dropped_env_name(k)}
    env["GOTOOLCHAIN"] = "local"  # WHY: never let go fetch and run a toolchain the target names
    # WHY unconditional (F1): the drop removes the whole CGO_* family, including an explicit CGO_ENABLED=0 of
    # the user; go then defaults to cgo ON when a C compiler is on PATH, and cgo runs the C toolchain on #cgo
    # directives the target controls. With cgo off, files that import "C" are skipped by build constraints:
    # commit B2 must make that a visible row.
    env["CGO_ENABLED"] = "0"
    env["PYTHONSAFEPATH"] = "1"  # WHY: a python child must not import from its script dir or the cwd
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # WHY (A9): a python child must not write __pycache__ into the mirror
    # WHY (A9): a lint tool's cache inside the mirror (the cwd) can serve a stale result and hide an error. ruff
    # takes no cache flag in argv here, so it is switched off; mypy's cache goes to the user cache dir, outside
    # the mirror. Both are pinned by safe_env, so `extra` may not override them (_PINNED_ENV_NAMES).
    env["RUFF_NO_CACHE"] = "true"
    env["MYPY_CACHE_DIR"] = os.path.join(_user_cache_mirror_dir(), "tool-caches", "mypy")
    if "PATH" in env:
        env["PATH"] = filter_path(env["PATH"], target_root, own_repo=own_repo)
    for key in wanted:
        env[key] = CPV_ENV_OVERRIDES[key]
    if extra:
        env.update(extra)
    return env


# --- R1: the binary must not come from the plugin tree --------------------------------------------------
@dataclass(frozen=True)
class Resolved:
    """Outcome of ``resolve_spawn_argv``: ``status`` is "ok", "refused" or "not-found"; argv is set only for "ok"."""

    status: str
    argv: list[str] | None
    rows: list[SandboxRow] = field(default_factory=list)


def resolve_spawn_argv(
    argv: Sequence[str], env: Mapping[str, str], target_root: str | os.PathLike[str], *, own_repo: bool = False
) -> Resolved:
    """R1: resolve argv[0] against the spawn PATH and refuse a binary that lives in the plugin tree.

    The returned argv has an ABSOLUTE argv[0] (the file that was checked is the file that runs; a bare name
    would be looked up again at spawn). A refusal is a returned MAJOR row, never a silent skip. The one
    exemption is a binary under realpath(sys.prefix) when ``own_repo`` is set: CPV's own environment in its own
    checkout (see ``run_tool`` for who may set it).
    """
    if own_repo:
        _assert_own_repo(target_root)
    if not argv:
        raise ValueError("empty argv")
    tool = argv[0]
    name = os.path.basename(tool) or tool
    if (os.sep in tool or (os.altsep is not None and os.altsep in tool)) and not os.path.isabs(tool):
        # WHY refused: a relative path with a slash would be resolved against the cwd of the spawn.
        row = SandboxRow(
            "MAJOR", "relative-argv0", f"{name}: relative tool path {tool!r} refused (TRDD-Y633WUHQ)", None, name
        )
        return Resolved("refused", None, [row])
    found = shutil.which(tool, path=env.get("PATH", os.defpath))
    if found is None:
        row = SandboxRow("WARNING", "tool-not-found", f"{name} not found on the sanitised PATH", None, name)
        return Resolved("not-found", None, [row])
    real_found = _real(found)
    real_target = _real(target_root)
    # WHY own_repo only (commit B2a rule): the sys.prefix exemption holds for the own-repo gate alone.
    if _under(real_found, real_target) and not (own_repo and _under(real_found, _real(sys.prefix))):
        rel = os.path.relpath(real_found, real_target)
        row = SandboxRow(
            "MAJOR",
            "tool-under-target",
            f"{name} resolves to a binary inside the plugin under validation ({rel}); refused (TRDD-Y633WUHQ R1)",
            rel,
            name,
        )
        return Resolved("refused", None, [row])
    return Resolved("ok", [found, *argv[1:]], [])


# NOTE (owner answer A10, commit B2a): run_tool turns this row into a BLOCKING refusal (interpreter-inside-target)
# unless own_repo is set; own_repo is the ONE exemption, shared with filter_path, R1 and run_tool (amendment A4).
def sys_prefix_warning(target_root: str | os.PathLike[str], own_repo: bool = False) -> SandboxRow | None:
    """R1: a WARNING row when CPV's own interpreter prefix is inside the target and own_repo was not passed.

    WHY: binaries under sys.prefix are exempt from the under-target refusal only for the own-repo gate (a CPV
    checkout validating itself, see ``run_tool`` for who may set it); anywhere else that prefix inside the plugin
    would make the exemption one for plugin-owned binaries.
    """
    if own_repo:
        _assert_own_repo(target_root)
        return None
    if _under(_real(sys.prefix), _real(target_root)):
        return SandboxRow(
            "WARNING",
            "sys-prefix-under-target",
            "the Python environment running CPV is inside the plugin under validation; binaries from it are "
            "trusted only for CPV's own publish gate (own_repo), never for an outside plugin (TRDD-Y633WUHQ R1)",
        )
    return None


# --- S1: the mirror --------------------------------------------------------------------------------------
# WHY two levels (TRDD-Y633WUHQ A6, amendment A of commit B1): a shipped lint input that cannot be linted (a
# symlink, a non-regular or unreadable file, a path outside the target, a copy failure) must not pass --strict,
# so its row is SKIP_SEVERITY, which blocks. An exact-name tool config or a denied dependency or cache directory
# is excluded by design and is only INFO. Neither is silent: every row carries a path. Both levels are
# revisited with the census before commit B3.
SKIP_SEVERITY = "MINOR"
EXCLUDED_SEVERITY = "INFO"
# A linter that ran out of time is tried once more with this many times its deadline (TRDD-OBRZIX4F). WHY: the first
# timeout mostly measures the load of the host (issue 221). WHY a second one blocks: no linter has read the file, and a
# file that is made to be slow would otherwise pass --strict on every machine.
SECOND_TRY_FACTOR = 3.0

# WHY whole directories: dependency trees, VCS data and tool caches are tool-owned code or data the lint never
# needs, and several of them hold executables (node_modules/.bin, .venv/bin) or loadable code that a tool could
# pick up. A file under one of them gets one row per directory, not one per file.
DENY_DIRS: frozenset[str] = frozenset(
    {
        "node_modules",
        ".yarn",
        "bower_components",
        ".venv",
        "venv",
        "__pypackages__",
        ".git",
        ".cargo",
        ".mypy_cache",
        ".ruff_cache",
        ".pytest_cache",
        ".eslintcache",
        "__pycache__",
    }
)

# The cache directories among DENY_DIRS (lowercase): a lintable file listed under one is anomalous, so it gets a
# per-file SKIP_SEVERITY row (under-cache-dir) instead of the one INFO row the dependency directories get.
_CACHE_DIRS: frozenset[str] = frozenset({"__pycache__", ".mypy_cache", ".ruff_cache", ".pytest_cache", ".eslintcache"})

# Extensions of lintable source files (lowercase, with the dot): an `.env.*` name that carries one is a shipped
# source file hidden by the universal glob, not an environment file (see _is_env_source_name). It must cover every
# extension cpv_lint_engine.detect_languages collects (a parity test reads the engine globs).
_ENV_SOURCE_EXTS: frozenset[str] = frozenset(
    {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".py", ".sh", ".bash", ".rb", ".go", ".rs"}
    | {".json", ".yaml", ".yml", ".md", ".mdx", ".xml", ".xhtml", ".xsd", ".xsl", ".css", ".scss", ".less"}
    | {".html", ".htm", ".sql", ".toml", ".ps1", ".psm1", ".psd1", ".dockerfile"}
)
# WHY a config denylist even though each tool also gets a no-lookup/explicit-config option: two layers, so a
# flag that a tool version ignores still finds no target config in the mirror (TRDD-Y633WUHQ S1). Names are
# matched case-folded because the macOS filesystem is case-insensitive while fnmatch is not.
# WHY EXACT names (amendment B of commit B1): a prefix glob such as `eslint.config.*` or `.env*` also hides a
# shipped lint input (`eslint.config.helpers.js`, `.env-x.js`) behind an INFO row, which is a way to dodge the
# lint; a decoy that no tool discovers is COPIED and linted.
# Universal deny, every tool: the environment files, plus the version-manager, package-manager and runtime
# files that select or configure the interpreter a shim would start. Kept from commit A for every tool (this is
# stricter than "DENY_DIRS and .env" alone): .tool-versions, .nvmrc, .node-version and .python-version steer
# asdf/mise/nvm/pyenv shims from the cwd; the rest steer node, yarn, bun and deno resolution.
RUNTIME_CONFIG_NAMES: tuple[str, ...] = (
    ".tool-versions",
    ".nvmrc",
    ".node-version",
    ".python-version",
    "package.json",
    ".npmrc",
    ".yarnrc",
    ".yarnrc.yml",
    ".pnp.cjs",
    ".pnp.loader.mjs",
    "bunfig.toml",
    "deno.json",
    "deno.jsonc",
)
_UNIVERSAL_NAMES: frozenset[str] = frozenset({".env", *(n.lower() for n in RUNTIME_CONFIG_NAMES)})
_UNIVERSAL_GLOBS: tuple[str, ...] = (".env.*",)


@dataclass(frozen=True)
class ToolPolicy:
    """What one linter reads from its working tree and what can steer it (TRDD-Y633WUHQ A11).

    ``config_names``: exact base names the tool auto-discovers (case-folded when matched); a name that executes
    JavaScript is always listed. ``config_globs``: open patterns, only where the tool really discovers by
    pattern. ``env_vars``: option variables of the tool; each is dropped by ``safe_env``. ``no_discovery_args``:
    the flag that stops config lookup or names CPV's own config, or an empty tuple. ``allowed_extra_args``: the
    only extra arguments ``run_tool`` accepts for the tool, constants chosen by CPV (amendment A2). ``measured``:
    True only where a test in tests/test_cpv_lint_sandbox.py proves the flag against the real tool; ``run_tool``
    spawns nothing for an unmeasured tool. An entry may be marked measured only when its real-tool test plants a
    config in an ancestor of the mirror root (HOME is an ancestor when the cache-dir candidate is used) and in
    the user config dir, and both are ignored. Invariant of ``allowed_extra_args``: an allowed extra must never
    take a relative path value (a static test checks that no dotless relative word in it is a config name), and
    must never hand a word to a flag that takes a folder or module path (--resolve-plugins-relative-to,
    --cache-dir, a --config-dir and the like), in either ``--flag=value`` or two-item form (a static guard).
    """

    config_names: tuple[str, ...] = ()
    config_globs: tuple[str, ...] = ()
    env_vars: tuple[str, ...] = ()
    no_discovery_args: tuple[str, ...] = ()
    allowed_extra_args: tuple[str, ...] = ()
    measured: bool = False


# Names below come from each tool's documentation, from cpv_lint_engine._LANG_CONFIG_FILENAMES and from the
# commit-A denylist. UNVERIFIED against a real tool (only ruff --isolated is measured, commit B2a): the
# prettier, biome and .editorconfig names, the oxlint JS/TS names, and every other no_discovery_args value.
# WHY the prettier and .editorconfig names sit under eslint and stylelint: their plugins (prettier, stylistic)
# load these files and the .prettierrc.js family is executed.
_PRETTIER_NAMES: tuple[str, ...] = (
    ".prettierrc",
    ".prettierrc.json",
    ".prettierrc.yml",
    ".prettierrc.yaml",
    ".prettierrc.json5",
    ".prettierrc.toml",
    ".prettierrc.js",
    ".prettierrc.cjs",
    ".prettierrc.mjs",
    ".prettierrc.ts",
    ".prettierrc.cts",
    ".prettierrc.mts",
    "prettier.config.js",
    "prettier.config.cjs",
    "prettier.config.mjs",
    "prettier.config.ts",
    "prettier.config.cts",
    "prettier.config.mts",
    ".prettierignore",
    ".editorconfig",
)
_BIOME_NAMES: tuple[str, ...] = ("biome.json", "biome.jsonc")
_NODE_ENV: tuple[str, ...] = ("NODE_OPTIONS", "NODE_PATH")
_CARGO_ENV: tuple[str, ...] = (
    "RUSTC",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "RUSTFLAGS",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
)
_RUST_TOOLCHAIN_NAMES: tuple[str, ...] = ("rust-toolchain", "rust-toolchain.toml")

# WHY no entry for cspell although cspell.config.* and .cspell* are executed JS configs: the engine does not run
# cspell. If it ever does, add an entry with cspell.config.js/.cjs/.mjs/.ts, cspell.json, .cspell.json and
# the other names cspell discovers BEFORE the first spawn.
# config_globs is empty everywhere: no tool of this table discovers its config by an open pattern.
TOOL_POLICY: dict[str, ToolPolicy] = {
    # measured=True (commit B2a): test_b2a_ruff_isolated_ignores_ancestor_and_user_configs, ruff 0.17.3 on macOS:
    # an ancestor ruff.toml and a $XDG_CONFIG_HOME/ruff/ruff.toml each fire E501 without --isolated (positive
    # controls) and neither applies with it. ~/Library/Application Support/ruff was planted too and was not read
    # by 0.17.3 while XDG_CONFIG_HOME was set. allowed_extra_args: the engine's own ruff arguments (lint_python).
    # WHY --target-version=py312: this reason applies to a CPV self-lint only. --isolated drops a target-version,
    # and CPV requires Python 3.12 or newer, so without the flag an older Ruff default can classify
    # tomllib as third-party (it joined the stdlib in Python 3.11) and emit spurious I001 that CI's
    # project-config ruff rejects. 3.12 is CPV's own supported Python, a constant, never read from the
    # plugin under validation, so the no-discovery guarantee is unchanged. A third-party plugin gets
    # ruff's default target instead: 3.12 is not its assumption, and the flag goes only to a CPV checkout.
    "ruff": ToolPolicy(
        config_names=("ruff.toml", ".ruff.toml", "pyproject.toml"),
        no_discovery_args=("--isolated",),
        allowed_extra_args=(
            "check",
            "--target-version=py312",
            "--select=E,F,W,I",
            "--ignore=E501,E402",
            "--output-format=concise",
"--output-format=json",
            # WHY --version: cpv_scanner_cache probes the tool version through run_tool for the lint cache key;
            # it prints a version string and reads no target content.
            "--version",
        ),
        measured=True,
    ),
    "pyright": ToolPolicy(config_names=("pyrightconfig.json", "pyproject.toml")),
    # measured=True (commit B3): test_b3_mypy_ignores_ancestor_config. allowed_extra_args: the engine's own mypy
    # arguments (lint_python) and the hook linter's (validate_hook); --python-executable names the RUNNING
    # interpreter, chosen by CPV, never a plugin file.
    "mypy": ToolPolicy(
        config_names=("mypy.ini", ".mypy.ini", "pyproject.toml", "setup.cfg"),
        env_vars=("MYPYPATH",),
        no_discovery_args=("--config-file", str(config_path("mypy"))),
        allowed_extra_args=(
            "--ignore-missing-imports",
            "--exclude",
            "scripts_dev|docs_dev|builds_dev|tests_dev|tests/fixtures",
            "--python-executable",
            "--no-error-summary",
            "--version",
        ),
        measured=True,
    ),
    # measured=True (commit B3): test_b3_eslint_ignores_ancestor_config. --no-config-lookup: eslint 10 no longer
    # discovers a config above the cwd when -c is given, but the flag states the intent and older versions need it.
    "eslint": ToolPolicy(
        config_names=(
            "eslint.config.js",
            "eslint.config.mjs",
            "eslint.config.cjs",
            "eslint.config.ts",
            "eslint.config.mts",
            "eslint.config.cts",
            ".eslintrc",
            ".eslintrc.js",
            ".eslintrc.cjs",
            ".eslintrc.json",
            ".eslintrc.yaml",
            ".eslintrc.yml",
            ".eslintignore",
            "tsconfig.json",
            *_PRETTIER_NAMES,
            *_BIOME_NAMES,
        ),
        env_vars=("ESLINT_USE_FLAT_CONFIG", *_NODE_ENV),
        no_discovery_args=("--no-config-lookup", "--config", str(config_path("eslint"))),
        allowed_extra_args=("--format=json", "--version"),
        measured=True,
    ),
    # measured=True (commit B3): test_b3_oxlint_ignores_ancestor_config. NOTE oxlint 1.51 rejects
    # --no-config-lookup, so only -c is passed, from a cwd outside the plugin (the mirror root).
    "oxlint": ToolPolicy(
        config_names=(
            ".oxlintrc.json",
            ".oxlintrc.jsonc",
            "oxlint.config.js",
            "oxlint.config.mjs",
            "oxlint.config.cjs",
            "oxlint.config.ts",
            "oxlint.config.mts",
            "oxlint.config.cts",
            ".oxlintignore",
            "tsconfig.json",
            *_BIOME_NAMES,
        ),
        no_discovery_args=("--config", str(config_path("oxlint"))),
        # Issue #317: --format=json so the engine reads one finding per diagnostic (a CPV constant, no path value).
        allowed_extra_args=("--format=json", "--version"),
        measured=True,
    ),
    # measured=True (commit B3): test_b3_real_tool_ignores_ancestor_config[shellcheck]. allowed_extra_args: the
    # engine's and the hook linter's shellcheck arguments.
    "shellcheck": ToolPolicy(
        config_names=(".shellcheckrc", "shellcheckrc"),
        env_vars=("SHELLCHECK_OPTS",),
        no_discovery_args=("--norc",),
        allowed_extra_args=("-f", "json", "-x", "--version"),
        measured=True,
    ),
    "gofmt": ToolPolicy(),
    "go": ToolPolicy(
        config_names=("go.mod", "go.work", ".golangci.yml", ".golangci.yaml", ".golangci.toml", ".golangci.json"),
        env_vars=("GOFLAGS", "GOENV", "CC", "CXX"),
    ),
    "cargo": ToolPolicy(
        config_names=("Cargo.toml", "clippy.toml", ".clippy.toml", *_RUST_TOOLCHAIN_NAMES),
        env_vars=_CARGO_ENV,
    ),
    "rustfmt": ToolPolicy(
        config_names=("rustfmt.toml", ".rustfmt.toml", *_RUST_TOOLCHAIN_NAMES),
        no_discovery_args=("--config-path", str(config_path("rustfmt"))),
    ),
    # measured=True (commit B3): test_b3_real_tool_ignores_ancestor_config[markdownlint-cli2].
    "markdownlint-cli2": ToolPolicy(
        config_names=(
            ".markdownlint-cli2.jsonc",
            ".markdownlint-cli2.yaml",
            ".markdownlint-cli2.cjs",
            ".markdownlint-cli2.mjs",
            ".markdownlint.json",
            ".markdownlint.jsonc",
            ".markdownlint.yaml",
            ".markdownlint.yml",
            ".markdownlint.cjs",
            ".markdownlint.mjs",
            ".markdownlintrc",
            ".markdownlintignore",
        ),
        env_vars=_NODE_ENV,
        no_discovery_args=("--config", str(config_path("markdownlint"))),
        allowed_extra_args=("--version",),
        measured=True,
    ),
    # measured=True (commit B3): test_b3_real_tool_ignores_ancestor_config[yamllint]. allowed_extra_args: the
    # engine's own yamllint arguments.
    "yamllint": ToolPolicy(
        config_names=(".yamllint", ".yamllint.yaml", ".yamllint.yml"),
        env_vars=("YAMLLINT_CONFIG_FILE",),
        no_discovery_args=("--config-file", str(config_path("yamllint"))),
        # -d is not allowed: yamllint refuses -d together with --config-file, and the CPV config already extends relaxed.
        allowed_extra_args=("--format", "parsable", "--version"),
        measured=True,
    ),
    # measured=True (commit B2b): test_b3_hadolint_ignores_ancestor_and_home_config, hadolint 2.15.1 on macOS:
    # hadolint reads NO config above the cwd (an ancestor .hadolint.yaml is not discovered), but it does read
    # $HOME/.hadolint.yaml, an ancestor of a cache-rooted mirror: without --config that config applies its
    # "override" section (positive control); with --config <CPV config> it does not. HADOLINT_CONFIG is dropped.
    "hadolint": ToolPolicy(
        config_names=(".hadolint.yaml", ".hadolint.yml"),
        no_discovery_args=("--config", str(config_path("hadolint"))),
        allowed_extra_args=("-f", "json", "--version"),
        measured=True,
    ),
    "xmllint": ToolPolicy(),
    "stylelint": ToolPolicy(
        config_names=(
            "stylelint.config.js",
            "stylelint.config.cjs",
            "stylelint.config.mjs",
            ".stylelintrc",
            ".stylelintrc.json",
            ".stylelintrc.yaml",
            ".stylelintrc.yml",
            ".stylelintrc.js",
            ".stylelintrc.cjs",
            ".stylelintrc.mjs",
            ".stylelintignore",
            *_PRETTIER_NAMES,
        ),
        env_vars=_NODE_ENV,
        # measured=True (commit B2b): test_b3_stylelint_ignores_ancestor_config, stylelint 18.2.0 on macOS:
        # without -c an ancestor .stylelintrc applies its "rules" (positive control); with -c the CPV config
        # ({"rules": {}}) it does not. stylelint reads no config from $HOME or $XDG_CONFIG_HOME (measured).
        no_discovery_args=("-c", str(config_path("stylelint"))),
        allowed_extra_args=("--formatter=json", "--version"),
        measured=True,
    ),
    # measured=True (commit B2b): test_b3_htmlhint_ignores_ancestor_config, htmlhint 1.9.2 on macOS: without -c
    # an ancestor .htmlhintrc applies its "head-script-disabled" rule (positive control); with -c the CPV config
    # it does not. htmlhint reads no config from $HOME (measured). --version is needed for the cache-key probe;
    # it exits 0 with no file even after "-c <config>" (probed).
    "htmlhint": ToolPolicy(
        config_names=(".htmlhintrc",),
        env_vars=_NODE_ENV,
        no_discovery_args=("-c", str(config_path("htmlhint"))),
        allowed_extra_args=("--formatter=json", "--version"),
        measured=True,
    ),
    "sqlfluff": ToolPolicy(
        config_names=(".sqlfluff", ".sqlfluffignore", "setup.cfg", "tox.ini", "pep8.ini", "pyproject.toml"),
        no_discovery_args=("--ignore-local-config",),
    ),
    "PSScriptAnalyzer": ToolPolicy(config_names=("PSScriptAnalyzerSettings.psd1",)),
}

_TOOL_NAMES_LOWER: dict[str, frozenset[str]] = {
    tool: frozenset(n.lower() for n in policy.config_names) for tool, policy in TOOL_POLICY.items()
}


def is_denied_file_name(name: str, tool: str | None = None) -> bool:
    """True when a file with this base name must never be copied into a mirror.

    Without ``tool`` only the universal deny applies (environment files and runtime selectors); with a
    ``tool`` (a TOOL_POLICY key, KeyError otherwise) that tool's own config and ignore names are added.
    """
    low = name.lower()
    if low in _UNIVERSAL_NAMES or any(fnmatch.fnmatchcase(low, pat) for pat in _UNIVERSAL_GLOBS):
        return True
    if tool is None:
        return False
    policy = TOOL_POLICY[tool]
    return low in _TOOL_NAMES_LOWER[tool] or any(fnmatch.fnmatchcase(low, pat.lower()) for pat in policy.config_globs)


# WHY O_BINARY (A8a): on Windows a descriptor opened without it translates line endings and stops at ^Z, so the mirror
# copy would differ from the file in the plugin; it does not exist on POSIX, hence getattr.
_O_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
    | getattr(os, "O_CLOEXEC", 0)
    | getattr(os, "O_BINARY", 0)
)
_DEST_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)


def _before_open(path: str) -> None:
    """Test seam: called right before each source file is opened (see the swap test). No-op in production."""


@dataclass
class Mirror:
    """A temporary copy of the files to lint. ``root`` is a realpath outside the target; use it as the cwd."""

    root: Path
    target: Path  # the target spelling the caller gave (absolute); map_back writes this spelling
    files: dict[str, str] = field(default_factory=dict)  # mirror absolute path -> plugin-relative path
    rows: list[SandboxRow] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)  # every file excluded by name or denied dir (each has a row)
    aliases: dict[str, str] = field(default_factory=dict)  # listed path -> first listed path of the same file
    _spellings: tuple[str, ...] = ()

    def paths(self) -> list[str]:
        """Mirror file paths to hand to the tool, in listing order."""
        return list(self.files)

    def map_back(self, text: str) -> str:
        return map_back(text, self)

    def cleanup(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def __enter__(self) -> Mirror:
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()


def _spellings(root: str) -> tuple[str, ...]:
    """Every spelling a tool may print for ``root``: realpath, and the /private variant of /var, /tmp, /etc.

    WHY by string logic: macOS reports /private/var/... for what mkdtemp returned as /var/...; the swap is
    derived from the text so the behaviour is the same on every OS.
    """
    out = {root}
    if root.startswith("/private/"):
        out.add(root[len("/private") :])
    elif root.startswith(("/var/", "/tmp/", "/etc/")):
        out.add("/private" + root)
    return tuple(sorted(out, key=len, reverse=True))


def map_back(text: str, mirror: Mirror) -> str:
    """Rewrite mirror paths in tool output to the TARGET's own absolute path (both /var and /private/var).

    Contract (matches the engine's parsers, which call ``_relpath(repo_root, p)``): an absolute mirror path
    becomes the absolute target path; a relative path is left as it is (it is already plugin-relative because
    the cwd is the mirror root); message text is rewritten the same way. No temp prefix survives.
    """
    if not mirror._spellings:
        return text
    pattern = re.compile(r"(?<![\w.\-])(?:" + "|".join(re.escape(s) for s in mirror._spellings) + r")(?![\w.\-])")
    target = str(mirror.target)
    return pattern.sub(lambda _m: target, text)


def _denied_dir(rel: str) -> str | None:
    """Relative path of the first denied directory among the directories of ``rel`` (not its leaf), or None."""
    parts = rel.split(os.sep)
    for i, part in enumerate(parts[:-1]):
        if part.lower() in DENY_DIRS:
            return os.sep.join(parts[: i + 1])
    return None


def _identity_known(root: str) -> bool:
    """True when ``root`` can be stat-ed and reports a usable inode (the precondition of identity containment)."""
    try:
        return os.stat(root).st_ino != 0
    except OSError:
        return False


def _is_env_source_name(name: str) -> bool:
    """True for an `.env.*` glob match whose extension is a lintable source extension (F3b)."""
    low = name.lower()
    return fnmatch.fnmatchcase(low, ".env.*") and os.path.splitext(low)[1] in _ENV_SOURCE_EXTS


# --- S1: the mirror root (ancestor-config gate, TRDD-Y633WUHQ F2, commit B2a) -------------------------------
# WHY a gate on the mirror's ANCESTORS: tools read config from every ancestor of their cwd (MEASURED 2026-11-29:
# cargo 1.100.0 resolved an alias from <parent>/.cargo/config.toml), so a directory another user can write above
# the mirror lets that user plant a config the linter loads. The candidate and every ancestor up to / must be
# owned by the current user or root and must not be writable by anyone else (lstat walk on the realpath chain,
# fail closed). Candidate order (amendment A1): the temp dir, $XDG_RUNTIME_DIR, then the per-user cache dir.
# WHY the cache dir comes last: under it HOME becomes an ancestor of the mirror, so the user's own
# ~/node_modules/.bin or ~/.markdownlint-cli2.* could change results. That is trusted config (the user's, not the
# plugin's), so it is a reproducibility note, not a hole; the temp dirs have no such ancestor.
_MIRROR_CACHE_PARTS: tuple[str, ...] = ("cpv", "lint-mirrors")


def _os_name() -> str:
    """Test seam: the platform switch of the mirror gate and of the spawn (os.name)."""
    return os.name


def _user_cache_mirror_dir() -> str:
    """Per-user cache candidate: macOS ~/Library/Caches, else $XDG_CACHE_HOME (absolute only) or ~/.cache."""
    home = os.path.expanduser("~")
    if sys.platform == "darwin":
        base = os.path.join(home, "Library", "Caches")
    else:
        xdg = os.environ.get("XDG_CACHE_HOME", "")
        base = xdg if os.path.isabs(xdg) else os.path.join(home, ".cache")
    return os.path.join(base, *_MIRROR_CACHE_PARTS)


def _group_is_private(gid: int) -> bool:
    """True when group ``gid`` can hold nobody but the current user (amendment A1).

    It must be the user's primary group, list no other member, and be no other user's primary group. WHY the
    last check: on macOS every user has the primary group staff with an empty member list. Any lookup failure
    answers False (fail closed). Known gap: an account the passwd database does not enumerate.
    """
    if gid != os.getgid():
        return False
    try:
        import grp
        import pwd

        me = pwd.getpwuid(os.getuid()).pw_name
        members = list(grp.getgrgid(gid).gr_mem)
        others = [p.pw_name for p in pwd.getpwall() if p.pw_gid == gid and p.pw_name != me]
    except (ImportError, KeyError, OSError):
        return False
    return all(m == me for m in members) and not others


def _candidate_fault(path: str) -> str | None:
    """None when ``path`` (a realpath) may hold mirrors, else why not, naming the failing directory (POSIX)."""
    uid = os.getuid()
    try:
        st = os.lstat(path)
    except OSError as exc:
        return f"{path} cannot be inspected ({exc.strerror or exc.errno})"
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
        return f"{path} is not a directory owned by the current user"
    cur = path
    while True:
        try:
            st = os.lstat(cur)
        except OSError as exc:
            return f"{cur} cannot be inspected ({exc.strerror or exc.errno})"
        if stat.S_ISLNK(st.st_mode):
            return f"{cur} is a symlink in the resolved chain"
        if st.st_uid not in (0, uid):
            return f"{cur} is owned by uid {st.st_uid}"
        # WHY no sticky exception: in a sticky world-writable dir another user can still CREATE a config dir.
        if st.st_mode & stat.S_IWOTH:
            return f"{cur} is world-writable (mode {stat.S_IMODE(st.st_mode):o})"
        if st.st_mode & stat.S_IWGRP and not _group_is_private(st.st_gid):
            return f"{cur} is writable by group {st.st_gid}, which other users can hold"
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _makedirs_private(path: str) -> None:
    """Create ``path`` and every missing parent, each 0700 regardless of the umask.

    WHY not os.makedirs (round 2, item 7): it applies the mode to the leaf only, so under umask 002 a new
    ~/.cache/cpv is left 0775, group-writable, and the gate would then refuse (or, worse, trust) our own dir.
    Only directories this call creates are chmod-ed; an existing one is left to the gate to judge.
    """
    missing: list[str] = []
    cur = os.path.abspath(path)
    while not os.path.lexists(cur):
        missing.append(cur)
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            # WHY continue (round 4): another process created this component between the lexists walk and the
            # mkdir. It is not ours, so it is not chmod-ed; the gate re-checks ownership and mode of every
            # component afterwards and refuses it if it is unsafe.
            continue
        os.chmod(directory, 0o700)


def _mirror_base() -> str:
    """The directory mirrors are created in: the first candidate that passes the ancestor gate.

    Raises SandboxError naming every candidate and its failing directory when none passes (the caller turns it
    into a blocking row in commit B3). Windows (os.name != "posix"): the temp dir, unchecked: lstat reports
    synthesized modes there and the profile ACLs are the control (deliberate, recorded gap).
    """
    if _os_name() != "posix":
        return _real(tempfile.gettempdir())
    candidates: list[tuple[str, bool]] = [(tempfile.gettempdir(), False)]
    runtime = os.environ.get("XDG_RUNTIME_DIR", "")
    if os.path.isabs(runtime):
        candidates.append((runtime, False))
    candidates.append((_user_cache_mirror_dir(), True))
    faults: list[str] = []
    for raw, create in candidates:
        if create:
            try:
                os.lstat(raw)
            except FileNotFoundError:
                try:
                    _makedirs_private(raw)
                except OSError as exc:
                    faults.append(f"{raw}: cannot be created ({exc.strerror or exc.errno})")
                    continue
            except OSError:
                pass  # _candidate_fault reports it
        cand = _real(raw)
        fault = _candidate_fault(cand)
        if fault is None:
            return cand
        faults.append(f"{cand}: {fault}")
    raise SandboxError("no safe directory for the lint mirror (TRDD-Y633WUHQ F2): " + "; ".join(faults))


def build_mirror(
    target_root: str | os.PathLike[str],
    files: Iterable[str | os.PathLike[str]],
    tool: str,
    label: str | None = None,
) -> Mirror:
    """Copy ``files`` of ``target_root`` into a fresh temp dir and return it (caller must ``cleanup``).

    ``tool`` is a TOOL_POLICY key (KeyError otherwise): that tool's config and ignore names, plus the universal
    deny, are not copied. ``label`` (default ``tool``) only names the temp dir.

    Nothing is dropped silently, every skipped or excluded input is a row with its path: a symlink (never
    followed), a non-regular file, a path that escapes the target through a symlinked directory, an unreadable
    file and a copy failure at SKIP_SEVERITY; an exact-name tool config at EXCLUDED_SEVERITY; a denied dependency
    or cache directory at EXCLUDED_SEVERITY, ONE row per directory with the number of files under it. Raises
    ``SandboxError`` when no mirror root passes the ancestor gate (``_mirror_base``), when the new temp dir is
    not a private directory of the current user, or when it would sit inside the target (the guarantee cannot be
    given).
    """
    if tool not in TOOL_POLICY:
        raise KeyError(tool)
    given_target = os.path.abspath(os.fspath(target_root))
    real_target = _real(target_root)
    safe_label = re.sub(r"[^A-Za-z0-9]+", "-", label if label is not None else tool).strip("-")[:24] or "tool"
    raw_root = tempfile.mkdtemp(prefix=f"cpv-lint-{safe_label}-", dir=_mirror_base())
    real_root = _real(raw_root)
    try:
        # WHY re-check the new root (item 1d): mkdtemp promises 0700, but the gate is only as good as the dir it
        # hands to the tool; a root another user can enter or a root not ours is refused before any copy.
        if _os_name() == "posix":
            st = os.lstat(real_root)
            if not stat.S_ISDIR(st.st_mode) or st.st_uid != os.getuid() or st.st_mode & 0o077:
                raise SandboxError(
                    "the mirror directory is not a private directory of the current user; refusing to lint"
                )
        # WHY an explicit raise, not assert: python -O strips asserts, and this is a security boundary.
        if _under(real_root, real_target):
            raise SandboxError("temporary directory is inside the plugin under validation; refusing to lint")
        mirror = Mirror(
            root=Path(real_root),
            target=Path(given_target),
            _spellings=tuple(sorted(set(_spellings(real_root)) | set(_spellings(raw_root)), key=len, reverse=True)),
        )
        by_real: dict[str, str] = {}
        denied: dict[str, int] = {}
        for item in files:
            _copy_one(mirror, tool, os.fspath(item), given_target, real_target, by_real, denied)
        for dir_rel, count in denied.items():
            _row(
                mirror,
                EXCLUDED_SEVERITY,
                "excluded-dir",
                f"{dir_rel}: dependency or cache directory excluded, {count} file(s) not linted (TRDD-Y633WUHQ)",
                dir_rel,
            )
        return mirror
    except BaseException:
        shutil.rmtree(raw_root, ignore_errors=True)
        raise


def _row(mirror: Mirror, severity: str, code: str, message: str, display: str) -> None:
    mirror.rows.append(SandboxRow(severity, code, message, display))


def _copy_one(
    mirror: Mirror,
    tool: str,
    item: str,
    given_target: str,
    real_target: str,
    by_real: dict[str, str],
    denied: dict[str, int],
) -> None:
    absp = os.path.abspath(item if os.path.isabs(item) else os.path.join(given_target, item))
    # WHY (F7): containment is decided by identity (st_dev, st_ino). When the target root cannot be stat-ed, or
    # reports inode 0, `_rel_under` would answer from its case-folded text fallback, which fails toward "inside";
    # for a copy that is the unsafe side, so the item gets a row and is not copied.
    if not (_identity_known(real_target) and _identity_known(given_target)):
        # WHY the item as given (A7): a relative item is shown relative, like every other row; absp only when the
        # caller passed an absolute path.
        shown = absp if os.path.isabs(item) else item
        _row(
            mirror,
            SKIP_SEVERITY,
            "containment-unknown",
            f"{shown}: the plugin root cannot be identified, so containment of this path is unknown; not linted "
            "(TRDD-Y633WUHQ)",
            shown,
        )
        return
    lex_rel = _rel_under(absp, given_target) or _rel_under(absp, real_target)
    display = lex_rel or absp
    # WHY the PARENT is resolved and the leaf is not: a symlinked DIRECTORY must be detected here (its
    # realpath leaves the target), while a symlinked LEAF is caught by O_NOFOLLOW below and reported as a row.
    cand = os.path.join(_real(os.path.dirname(absp)), os.path.basename(absp))
    real_rel = _rel_under(cand, real_target)
    if real_rel is None:
        _row(
            mirror,
            SKIP_SEVERITY,
            "path-outside-target",
            f"{display}: path leaves the plugin (symlinked directory or outside file); not linted (TRDD-Y633WUHQ)",
            display,
        )
        return
    # WHY both spellings are checked: `link -> node_modules` has a clean lexical path but a denied real one.
    lex_dir = _denied_dir(lex_rel) if lex_rel else None
    real_dir = _denied_dir(real_rel)
    if lex_dir or (lex_rel is None and real_dir):
        # one row per denied directory, written by build_mirror once the count is known
        key = lex_dir or real_dir or ""
        if os.path.basename(key).lower() in _CACHE_DIRS:
            # WHY a per-file SKIP row (F3a): a shipped lint input inside a cache directory is anomalous and must
            # block under --strict; the dependency directories keep one INFO row each. This level is decided at
            # the census before commit B3.
            _row(
                mirror,
                SKIP_SEVERITY,
                "under-cache-dir",
                f"{display}: file inside the cache directory {key}; not linted (TRDD-Y633WUHQ)",
                display,
            )
            return
        denied[key] = denied.get(key, 0) + 1
        mirror.excluded.append(display)
        return
    if real_dir:
        _row(
            mirror,
            SKIP_SEVERITY,
            "denied-via-symlink",
            f"{display}: reaches the denied directory {real_dir} through a symlinked directory; not linted "
            "(TRDD-Y633WUHQ)",
            display,
        )
        return
    if is_denied_file_name(os.path.basename(absp), tool):
        mirror.excluded.append(display)
        # WHY SKIP_SEVERITY for a .env.* glob match with a lintable source extension (F3b): `.env.helpers.js` is
        # a shipped source file the universal glob hides; no tool discovers it, so only the exact `.env` and the
        # `.env.WORD` forms are excluded by design (INFO). Decided at the census before commit B3.
        env_source = _is_env_source_name(os.path.basename(absp))
        _row(
            mirror,
            SKIP_SEVERITY if env_source else EXCLUDED_SEVERITY,
            "excluded-env-source" if env_source else "excluded-config",
            f"{display}: {tool} config or ignore file excluded by exact name, not linted (TRDD-Y633WUHQ)"
            if not env_source
            else f"{display}: environment-file name with a source extension excluded, source not linted (TRDD-Y633WUHQ)",
            display,
        )
        return
    dest_rel = lex_rel or real_rel
    if dest_rel.startswith("..") or os.path.isabs(dest_rel):
        _row(mirror, SKIP_SEVERITY, "path-outside-target", f"{display}: path leaves the plugin; not linted", display)
        return
    if real_rel in by_real:  # WHY dedupe by realpath: a symlinked dir inside the target lists a file twice
        mirror.aliases[display] = by_real[real_rel]
        return
    if _O_FLAGS & getattr(os, "O_NOFOLLOW", 0) == 0 and os.path.islink(cand):
        _row(
            mirror,
            SKIP_SEVERITY,
            "symlink-skipped",
            f"{display}: symlink not followed, not linted (TRDD-Y633WUHQ)",
            display,
        )
        return
    _before_open(cand)
    try:
        fd = os.open(cand, _O_FLAGS)
    except OSError as exc:
        _open_failed_row(mirror, cand, display, exc)
        return
    # WHY copy from THIS fd and never by path: a path copy reopens the name and would follow a symlink swapped in
    # after the checks above (TRDD-Y633WUHQ S1). fstat decides regular-file-ness on the object we hold.
    # WHY close on failure (UBS finding, commit B2a): os.fdopen can raise before it owns fd; fstat below runs
    # inside the with, which closes it.
    try:
        src_file = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with src_file as src:
        st = os.fstat(src.fileno())
        if not stat.S_ISREG(st.st_mode):
            _row(
                mirror,
                SKIP_SEVERITY,
                "non-regular-file",
                f"{display}: not a regular file (fifo, socket or device), not linted (TRDD-Y633WUHQ)",
                display,
            )
            return
        dest = os.path.join(str(mirror.root), dest_rel)
        created = False
        # WHY a row and not an exception (A7): one file that cannot be copied (name collision on a
        # case-insensitive filesystem, ENOSPC, a failing mkdir) must not abort the mirror of all the others, and
        # must not vanish: it is a shipped lint input that was not linted.
        try:
            os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
            dfd = os.open(dest, _DEST_FLAGS, 0o600)
            created = True
            # WHY close on failure (UBS finding, commit B2a): os.fdopen can raise before it owns dfd.
            try:
                dst_file = os.fdopen(dfd, "wb")
            except BaseException:
                os.close(dfd)
                raise
            with dst_file as dst:
                shutil.copyfileobj(src, dst)
        except OSError as exc:
            if created:  # never remove a file this call did not create (FileExistsError: it is another copy)
                with contextlib.suppress(OSError):
                    os.unlink(dest)
            _row(
                mirror,
                SKIP_SEVERITY,
                "copy-failed",
                f"{display}: cannot be copied into the mirror ({exc.strerror or exc.errno}); not linted "
                "(TRDD-Y633WUHQ)",
                display,
            )
            return
    by_real[real_rel] = display
    mirror.files[dest] = dest_rel


def _open_failed_row(mirror: Mirror, cand: str, display: str, exc: OSError) -> None:
    try:
        mode = os.lstat(cand).st_mode
    except OSError:
        mode = 0
    if stat.S_ISLNK(mode) or exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
        _row(
            mirror,
            SKIP_SEVERITY,
            "symlink-skipped",
            f"{display}: symlink not followed, not linted (TRDD-Y633WUHQ)",
            display,
        )
    elif mode and not stat.S_ISREG(mode):
        _row(
            mirror,
            SKIP_SEVERITY,
            "non-regular-file",
            f"{display}: not a regular file, not linted (TRDD-Y633WUHQ)",
            display,
        )
    else:
        _row(
            mirror,
            SKIP_SEVERITY,
            "unreadable",
            f"{display}: cannot be opened ({exc.strerror or exc.errno}); not linted",
            display,
        )


# --- S1: the spawn choke point (commit B2a) --------------------------------------------------------------
# WHY 16 MiB: a linter's real output on a plugin is kilobytes; a child that floods its pipes must not exhaust
# CPV's memory, and the files it was given were not linted, so the stop is a blocking row (amendment A5).
OUTPUT_CAP_BYTES = 16 * 1024 * 1024
# WHY these bounds (A5): POSIX ARG_MAX is far larger, but 100000 bytes stays clear of every platform limit
# with the environment counted; CreateProcess caps the whole command line at 32767 characters.
_ARGV_LIMIT_POSIX = 100_000
_ARGV_LIMIT_WINDOWS = 32_000
# cmd.exe re-parses the command line of a .cmd/.bat shim, so these characters in an argument can start a
# second command (A3); a shim is never given one.
_CMD_METACHARS = frozenset('&|<>^%!"()\n\r')
_DRAIN_SECONDS = 5.0
_READ_CHUNK = 65536


@dataclass
class ToolResult:
    """Outcome of ``run_tool``. ``returncode`` is None when nothing ran to completion (refusal, timeout,
    output cap), and then ``rows`` says why. stdout and stderr are already mapped back to the plugin paths."""

    tool: str
    returncode: int | None
    stdout: str = ""
    stderr: str = ""
    rows: list[SandboxRow] = field(default_factory=list)
    argv: list[str] | None = None  # argv of the last spawn, argv[0] absolute
    spawned: int = 0  # number of processes started (one per argv batch)


def _assert_cpv_module(module: object) -> None:
    """Raise SandboxError unless ``module`` was loaded from the directory of this file (CPV's scripts/)."""
    mod_file = getattr(module, "__file__", None)
    name = getattr(module, "__name__", "?")
    if not mod_file or Path(mod_file).resolve().parent != Path(__file__).resolve().parent:
        raise SandboxError(f"{name} was not loaded from CPV's own scripts directory; refusing to resolve a tool")


def _assert_cpv_origin(name: str) -> None:
    """Before a by-name import of ``name``: raise SandboxError unless it would load from this file's directory.

    WHY before the import (round 4): checking ``__file__`` after the import is too late, because a shadowing
    module has already run its top level. ``importlib.util.find_spec`` locates the file without executing it. A
    module already in sys.modules is checked by its ``__file__``. On refusal the name is popped from sys.modules.
    """
    loaded = sys.modules.get(name)
    if loaded is not None:
        try:
            _assert_cpv_module(loaded)
        except SandboxError:
            sys.modules.pop(name, None)
            raise
        return
    try:
        spec = importlib.util.find_spec(name)
    except (ImportError, ValueError):
        spec = None
    origin = spec.origin if spec is not None else None
    if not origin or Path(origin).resolve().parent != Path(__file__).resolve().parent:
        sys.modules.pop(name, None)
        raise SandboxError(f"{name} would not load from CPV's own scripts directory; refusing to resolve a tool")


# Executors that run a JS package instead of a binary already installed on PATH (see _is_fetch_shim_prefix).
_JS_FETCH_EXECUTORS: frozenset[str] = frozenset({"npx", "npm", "yarn", "pnpm", "bunx", "bun", "deno"})


def _is_fetch_shim_prefix(tool: str, argv: Sequence[str]) -> bool:
    """True when ``argv`` runs ``tool`` through a JS package fetcher instead of the installed binary itself.

    WHY (CI-only failure 2026-12-04, shard 1): with no hadolint on PATH, smart_exec fetched the npm package
    named ``hadolint`` through ``npx``. That npm package is a SHIM, not the upstream binary: on a GitHub runner
    it died with ``ENOENT ... package.json`` before linting anything, while the measured policy still claimed the
    binary's behaviour held. Only a NATIVE-ecosystem tool is refused this way (shellcheck and hadolint, whose
    npm packages are wrappers); a node tool such as eslint or stylelint is genuinely its own npm package, and a
    python tool fetched by uvx is the same program. The refused case falls through to ``shutil.which``, so an
    absent binary becomes the honest ``tool-not-found`` row instead of a shim's exit code.
    """
    if not argv:
        return False
    if os.path.basename(argv[0]) not in _JS_FETCH_EXECUTORS:
        return False
    module = sys.modules.get("smart_exec")
    if module is None:
        return False
    try:
        spec = module.resolve_tool(tool)
    except ValueError:  # unknown tool: keep the conservative refusal (an unresolvable spec cannot be measured)
        return True
    return spec.ecosystem == "native" and spec.package is not None


def _resolve_tool_prefix(tool: str) -> list[str] | None:
    """The argv prefix of ``tool`` through the same route as ``cpv_lint_engine._resolve``.

    smart_exec (through ``cpv_validation_common.resolve_tool_command``) first, then ``shutil.which``. WHY a lazy
    import: this module stays stdlib-only at import time. cpv_validation_common is CPV's own module next to this
    file, never one from the target. The result is only a candidate: R1 and ``_check_argv`` decide whether it
    may run.
    """
    # WHY (round 2 item 4, round 4 item 3): both modules are imported by name, so a module of that name earlier
    # on sys.path would run in their place; a shadowing module is an attack, not a fallback. The origin is
    # checked BEFORE each import (smart_exec is imported by name inside resolve_tool_command), and the loaded
    # module is checked again after.
    _assert_cpv_origin("cpv_validation_common")
    import cpv_validation_common as common

    _assert_cpv_module(common)
    _assert_cpv_origin("smart_exec")
    cmd: list[str] | None
    try:
        cmd = common.resolve_tool_command(tool)
    except ValueError:  # smart_exec raises it for tools outside its database (go, cargo, ...)
        cmd = None
    if "smart_exec" in sys.modules:
        _assert_cpv_module(sys.modules["smart_exec"])
    if cmd and not _is_fetch_shim_prefix(tool, cmd):
        return list(cmd)
    # WHY the shim route falls through to the plain PATH lookup: an installed native binary is the measured
    # thing; a fetch of an npm wrapper is not (see _is_fetch_shim_prefix), and an absent one is reported by
    # resolve_spawn_argv as tool-not-found rather than run through a shim whose failure mode differs.
    local = shutil.which(tool)
    return [local] if local else None


def _noninteractive_extra() -> dict[str, str]:
    """NONINTERACTIVE_ENV minus NPM_CONFIG_YES, which only comes back through ``cpv_overrides`` (it matches the
    npm_config_* drop, so ``safe_env(extra=...)`` refuses it)."""
    return {k: v for k, v in NONINTERACTIVE_ENV.items() if k != "NPM_CONFIG_YES"}


def _cpv_overrides_for(tool: str) -> list[str]:
    names = ["NPM_CONFIG_YES"]
    if tool == "eslint":
        names.append("ESLINT_USE_FLAT_CONFIG")
    if tool == "yamllint":
        names.append("YAMLLINT_CONFIG_FILE")
    return names


def _path_pieces(arg: str) -> list[str]:
    """The parts of an argument that may name a path: the argument, and the value of a ``--flag=value`` form."""
    pieces = [arg]
    if "=" in arg:
        pieces.append(arg.split("=", 1)[1])
    return [p for p in pieces if p]


def _pathmod() -> ModuleType:
    """The path module of the target platform: ntpath when ``_os_name()`` is "nt", else os.path (round 6)."""
    return ntpath if _os_name() == "nt" else os.path


def _is_path_token(piece: str) -> bool:
    """True when ``piece`` reads as a path: absolute or holding a separator, by the platform path module; on
    Windows also a piece with a drive (``C:x``, ``C:\\x``; a drive-relative one resolves against that drive's cwd,
    rounds 4 and 6). ``a.py:E501`` has no drive, so it is not a path by this test."""
    pathmod = _pathmod()
    if pathmod.isabs(piece) or pathmod.sep in piece or bool(pathmod.altsep and pathmod.altsep in piece):
        return True
    return _os_name() == "nt" and bool(ntpath.splitdrive(piece)[0])


def _check_argv(
    argv: Sequence[str], mirror: Mirror, target_root: str, file_args: Sequence[str], own_repo: bool
) -> None:
    """Raise SandboxError unless argv obeys the spawn contract (TRDD-Y633WUHQ, amendment A2).

    argv[0] is absolute and outside the target (sys.prefix exempt only for the own-repo gate); every file
    argument is a path under the mirror root; no later argument names a path outside the mirror except a
    CPV-owned config file, and no later argument names an existing mirrored file or directory unless it is a
    file argument or a CPV config. Relative tokens are read against the mirror root (the cwd of the spawn).
    Pure-word pieces (no "." and no separator, such as a subcommand, a flag or a flag value) are constants from
    the allowlist: they are refused only when they name a mirrored regular file that is not a file argument;
    folders are ignored. Every other piece is refused when it names any existing mirrored entry. WHY raise and not
    a row: a breach is a CPV bug, and a security boundary must not degrade; the caller turns the error into a
    blocking row (commit B3).
    """
    real_target = _real(target_root)
    root = _real(mirror.root)
    if _under(root, real_target):
        raise SandboxError("the mirror is inside the plugin under validation; refusing to spawn")
    exe = argv[0]
    real_exe = _real(exe)
    if not os.path.isabs(exe):
        raise SandboxError(f"argv[0] {exe!r} is not absolute; refusing to spawn")
    if _under(real_exe, real_target) and not (own_repo and _under(real_exe, _real(sys.prefix))):
        raise SandboxError("argv[0] is inside the plugin under validation; refusing to spawn")
    file_set: set[str] = set()
    for item in file_args:
        cand = item if os.path.isabs(item) else os.path.join(root, item)
        real_item = _real(cand)
        if not _under(real_item, root):
            raise SandboxError(f"file argument {item!r} is not a mirror path; refusing to spawn")
        file_set.add(real_item)
    configs = {_real(CONFIG_DIR / name) for name in _CONFIG_FILES.values()}
    # WHY sys.executable: --python-executable names the RUNNING interpreter (R4), chosen by CPV, not a plugin file.
    configs.add(_real(sys.executable))
    pathmod = _pathmod()
    for arg in argv[1:]:
        flag_form = arg.startswith("-") and "=" in arg
        # NOTE: _path_pieces returns the whole argument first, then the value of a --flag=value form; both are
        # checked the same way, except the drive rule below.
        for index, piece in enumerate(_path_pieces(arg)):
            is_path = _is_path_token(piece)
            # WHY (rounds 5-6): on Windows a drive-relative token such as C:evil resolves against that drive's
            # cwd, not the mirror root, so it can never be proven to be a mirror path. Only that SHAPE is refused
            # (a drive and not absolute, by ntpath), and only on the value of a --flag=value form or on a whole
            # argument that is not one: `--config=C:\x\ruff.toml` (absolute) and `--per-file-ignores=a.py:E501`
            # (no drive) go through the normal checks below.
            drive_piece = index == 1 or not flag_form
            if _os_name() == "nt" and drive_piece and ntpath.splitdrive(piece)[0] and not ntpath.isabs(piece):
                raise SandboxError(f"argument {arg!r} holds a drive-relative path; refusing to spawn")
            pure_word = "." not in piece and not is_path
            real = _real(piece if pathmod.isabs(piece) else os.path.join(root, piece))
            if real in configs or real in file_set:
                continue
            if (is_path or piece == "..") and (_under(real, real_target) or not _under(real, root)):
                raise SandboxError(f"argument {arg!r} names a path outside the mirror; refusing to spawn")
            if not _under(real, root):
                continue
            if pure_word:
                # WHY (rounds 3-4): a pure word (no "." and no separator: a subcommand such as ruff `check`, a
                # flag, a value such as `concise`) is a constant from the allowlist. Each tool's mirror holds only
                # its file arguments and their parent folders, so a word can collide with a FOLDER (a plugin folder
                # `check/` must not block forever): folders are ignored. A mirrored REGULAR FILE of that name that
                # is not a file argument would be loaded through the word, so it is refused.
                if os.path.isfile(real):
                    raise SandboxError(f"argument {arg!r} names a mirrored file that is not a file argument; refusing")
            elif os.path.lexists(real):
                # WHY (round 2, item 6): a dotted or separator-bearing token naming any existing mirrored entry that
                # is not a file argument would let a plugin-shipped file be loaded (as config, say), so it is refused.
                raise SandboxError(f"argument {arg!r} names a mirrored file that is not a file argument; refusing")


def _is_python_exe(path: str) -> bool:
    """True when ``path`` names a python interpreter (python, python3, python3.12, on any OS).

    WHY by base name (A1): the resolved argv[0] is the interpreter that runs a python child, and such a child
    needs -I before -c/-m so the mirror cwd is never searched for a module. A versioned name (python3.12,
    python.exe) counts; a wrapper such as uvx does not.
    """
    name = os.path.basename(path).lower()
    if name.endswith(".exe"):
        name = name[:-4]
    return re.fullmatch(r"python(\d+(\.\d+)*)?", name) is not None
def _argv_bytes(argv: Sequence[str]) -> int:
    return sum(len(os.fsencode(a)) + 1 for a in argv)


def _batches(head: Sequence[str], files: Sequence[str]) -> list[list[str]]:
    """Split ``files`` so that head + each batch stays under the argv bound (A5); one batch when it all fits."""
    limit = _ARGV_LIMIT_WINDOWS if _os_name() == "nt" else _ARGV_LIMIT_POSIX
    if not files:
        return [[]]
    base = _argv_bytes(head)
    out: list[list[str]] = []
    cur: list[str] = []
    size = base
    for item in files:
        extra = len(os.fsencode(item)) + 1
        if cur and size + extra > limit:
            out.append(cur)
            cur, size = [], base
        cur.append(item)
        size += extra
    out.append(cur)
    return out


def _kill_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill the child and, on POSIX, its whole process group (it was started in a new session).

    NOTE: killpg cannot reach a grandchild that calls setsid() itself: it leaves the group. On Windows there is
    no group kill here; proc.kill() ends the direct child only (A3).
    """
    if _os_name() == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
            return
        except OSError:
            pass  # group already gone or not permitted: fall back to the child itself
    with contextlib.suppress(OSError):
        proc.kill()


def _spawn(
    argv: list[str], env: Mapping[str, str], cwd: str, timeout: float
) -> tuple[int | None, bytes, bytes, str | None]:
    """Run argv; return (returncode, stdout, stderr, failure) where failure is None, "timed-out",
    "output-too-large", "output-read-failed" or "output-drain-cut" (then the group was killed and returncode is
    None)."""
    posix = _os_name() == "posix"
    # WHY the UBS marker on the Popen line (UBS python.taint.command, os.environ -> argv): argv[0] is a PATH
    # lookup, so it derives from the environment by nature and no argv built only from constant pieces exists
    # (an alternate shape was measured and still fired). owner answer 2026-11-29 Marker
    # after fixes: containment fixed first with tests; argv[0] absolute and outside the plugin; every file argument
    # a mirror path; tests pin these (run_tool and _check_argv enforce them; tests/test_cpv_lint_sandbox.py
    # test_b2a_run_tool_*, the fetcher route included). This is the only spawn of the module.
    proc = subprocess.Popen(  # ubs:ignore
        argv,
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        close_fds=True,
        start_new_session=posix,
        creationflags=0 if posix else getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    bufs = (bytearray(), bytearray())
    total = [0]
    lock = threading.Lock()
    over = threading.Event()
    read_failed = threading.Event()

    def pump(pipe: object, buf: bytearray) -> None:
        fd = pipe.fileno()  # type: ignore[attr-defined]
        try:
            while True:
                chunk = os.read(fd, _READ_CHUNK)
                if not chunk:
                    return
                with lock:
                    room = OUTPUT_CAP_BYTES - total[0]
                    if room > 0:
                        buf += chunk[:room]
                    total[0] += len(chunk)
                    if total[0] > OUTPUT_CAP_BYTES:
                        over.set()
                        return
        except OSError:
            # WHY an event and not a silent return (round 2, item 2): output that could not be read is a lint
            # result that was lost, so the run is cut short with a row.
            read_failed.set()
            return

    readers = [
        threading.Thread(target=pump, args=(proc.stdout, bufs[0]), daemon=True),
        threading.Thread(target=pump, args=(proc.stderr, bufs[1]), daemon=True),
    ]
    for t in readers:
        t.start()
    failure: str | None = None
    deadline = time.monotonic() + timeout
    while proc.poll() is None:
        if over.is_set():
            failure = "output-too-large"
            break
        if read_failed.is_set():
            failure = "output-read-failed"
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            failure = "timed-out"
            break
        over.wait(min(0.05, remaining))
    if failure is not None:
        _kill_tree(proc)
    for t in readers:
        t.join(_DRAIN_SECONDS)
    drain_cut = any(t.is_alive() for t in readers)
    if drain_cut:
        # WHY a cut-short run (round 5): a process left in the group (a grandchild) still holds the pipe after
        # the child exited. The group is killed so the drain ends (issue #74), but output it had not yet written
        # is lost, so the lint result is incomplete: returncode None and an output-drain-cut row, never a clean 0.
        _kill_tree(proc)
        for t in readers:
            t.join(_DRAIN_SECONDS)
    if failure is None and read_failed.is_set():
        failure = "output-read-failed"
    if failure is None and over.is_set():
        failure = "output-too-large"
    if failure is None and drain_cut:
        failure = "output-drain-cut"
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(_DRAIN_SECONDS)
    for pipe, reader in zip((proc.stdout, proc.stderr), readers, strict=True):
        # WHY not while its reader is alive (round 5): closing frees the fd number, which the next batch or a
        # mirror file could reuse, and the stale thread would then read (steal) from it. A pipe whose reader is
        # still alive (a grandchild that left the group with setsid) is left to the thread and the GC.
        if pipe is not None and not reader.is_alive():
            with contextlib.suppress(OSError):
                pipe.close()
    return (None if failure else proc.returncode), bytes(bufs[0]), bytes(bufs[1]), failure


def run_tool(
    tool: str,
    mirror: Mirror,
    file_args: Sequence[str | os.PathLike[str]],
    *,
    target_root: str | os.PathLike[str],
    timeout: float,
    own_repo: bool = False,
    extra_args: Sequence[str] = (),
) -> ToolResult:
    """The one place a linter is spawned (TRDD-Y633WUHQ S1). Every refusal or cut-short run is a row.

    ``tool`` is a TOOL_POLICY key (KeyError otherwise). Nothing spawns when the policy is not ``measured`` (a
    WARNING row: the condition is CPV-side and constant, no plugin can trigger it, owner ruling 2026-11-29).
    The argv is the engine's resolver route through R1, then the policy's ``no_discovery_args``, then
    ``extra_args`` (each must be on the policy's ``allowed_extra_args``), then ``file_args`` (mirror paths
    only). The env is ``safe_env`` with NONINTERACTIVE_ENV; the cwd is the mirror root; stdin is /dev/null.
    A timeout or more than OUTPUT_CAP_BYTES of output kills the process group and gives a SKIP_SEVERITY row.
    An argv longer than the platform bound is split into batches whose results are merged.

    ``own_repo=True`` may be set ONLY by CPV's own publish gate, from facts no plugin controls: the target is
    the same file as the checkout holding the running scripts (``os.path.samefile(target,
    Path(__file__).resolve().parents[1])``). It is never set from plugin.json, a marker file, an env var or
    the cwd. ``_assert_own_repo`` enforces it: every function taking own_repo=True raises SandboxError for any
    other target. It is the one exemption for the interpreter prefix: ``sys_prefix_warning``, ``filter_path`` and
    R1 read the same flag (amendment A4).
    """
    policy = TOOL_POLICY[tool]
    if own_repo:
        _assert_own_repo(target_root)
    files = [os.fspath(f) for f in file_args]
    n = len(files)
    # WHY the allowlist before the zero-files return (round 4): an invalid extra is a CPV bug even when there is
    # nothing to lint. Only for a measured tool (spec 2b): an unmeasured tool spawns nothing, so its extras cannot
    # matter yet and its visible WARNING must not turn into a blocking error while its allowlist is still empty.
    if policy.measured:
        # WHY the flag/value pair check: an allowlisted FLAG may take a value chosen at run time
        # (--python-executable sys.executable is the running interpreter, never a plugin file), so the flag is
        # checked and its value is checked by _check_argv like any other argument.
        _valued = {"--python-executable"}
        skip = False
        for arg in extra_args:
            if skip:
                skip = False
                continue
            if arg not in policy.allowed_extra_args:
                raise SandboxError(f"extra argument {arg!r} is not on the {tool} allowlist; refusing to spawn")
            skip = arg in _valued
    if n == 0:
        return ToolResult(tool, 0)  # WHY (round 2, item 8): nothing to lint, so nothing is spawned or lost
    if not policy.measured:
        msg = f"{tool} is not yet sandbox-verified; {n} file(s) not linted (TRDD-Y633WUHQ)"
        return ToolResult(tool, None, rows=[SandboxRow("WARNING", "tool-not-verified", msg, None, tool)])
    if sys_prefix_warning(target_root, own_repo=own_repo) is not None:
        # WHY blocking (owner answer A10): outside the own-repo gate an interpreter inside the plugin would make
        # every exemption for sys.prefix an exemption for plugin-owned binaries.
        msg = (
            f"the Python environment running CPV is inside the plugin under validation; {tool} not run, {n} file(s) "
            "not linted (TRDD-Y633WUHQ)"
        )
        return ToolResult(tool, None, rows=[SandboxRow(SKIP_SEVERITY, "interpreter-inside-target", msg, None, tool)])
    env = safe_env(
        target_root, extra=_noninteractive_extra(), cpv_overrides=_cpv_overrides_for(tool), own_repo=own_repo
    )
    prefix = _resolve_tool_prefix(tool)
    if not prefix:
        msg = f"{tool} not found; {n} file(s) not linted (TRDD-Y633WUHQ)"
        return ToolResult(tool, None, rows=[SandboxRow("WARNING", "tool-not-found", msg, None, tool)])
    resolved = resolve_spawn_argv(prefix, env, target_root, own_repo=own_repo)
    if resolved.status != "ok" or resolved.argv is None:
        return ToolResult(tool, None, rows=list(resolved.rows))
    head = [*resolved.argv, *policy.no_discovery_args, *extra_args]
    if _is_python_exe(head[0]):
        # WHY -I (A1): python -c and -m put the cwd first on sys.path, and the cwd here is the mirror root, so a
        # plugin file named like a stdlib or tool module (json.py) would be imported. -I also ignores PYTHON*
        # variables and user site; PYTHONSAFEPATH in the env covers a python child whose argv[0] we cannot see.
        # Inserted right after argv[0] so it precedes -c/-m and the script path.
        head = [head[0], "-I", *head[1:]]
    _check_argv([*head, *files], mirror, os.fspath(target_root), files, own_repo)
    if _os_name() == "nt" and head[0].lower().endswith((".cmd", ".bat")):
        if any(ch in _CMD_METACHARS for arg in [*head[1:], *files] for ch in arg):
            msg = f"{tool} is a cmd shim and an argument holds a cmd metacharacter; {n} file(s) not linted (TRDD-Y633WUHQ)"
            return ToolResult(tool, None, rows=[SandboxRow(SKIP_SEVERITY, "cmd-shim-unsafe-arg", msg, None, tool)])
    result = ToolResult(tool, 0)
    out_parts: list[str] = []
    err_parts: list[str] = []
    for batch in _batches(head, files):
        argv = [*head, *batch]
        # WHY the spawn is safe: argv[0] is absolute and outside the plugin (R1 and _check_argv), every file
        # argument is a mirror path, every other path argument is a mirror path or a CPV config, and the extras
        # come from a per-tool constant allowlist; tests pin these (tests/test_cpv_lint_sandbox.py, test_b2a_run_tool_*).
        try:
            code, out, err, failure = _spawn(argv, env, str(mirror.root), timeout)
        except OSError as exc:
            code, out, err, failure = None, b"", b"", None
            msg = f"{tool} could not be started ({exc.strerror or exc.errno}); {len(batch)} file(s) not linted (TRDD-Y633WUHQ)"
            result.rows.append(SandboxRow(SKIP_SEVERITY, "spawn-failed", msg, None, tool))
        else:
            result.spawned += 1
        result.argv = argv
        out_parts.append(map_back(out.decode("utf-8", errors="replace"), mirror))
        err_parts.append(map_back(err.decode("utf-8", errors="replace"), mirror))
        if failure == "timed-out":
            msg = f"{tool} timed out after {timeout}s; {len(batch)} file(s) not linted (TRDD-Y633WUHQ)"
            result.rows.append(SandboxRow(SKIP_SEVERITY, "timed-out", msg, None, tool))
        elif failure == "output-too-large":
            msg = (
                f"{tool} wrote more than {OUTPUT_CAP_BYTES} bytes of output and was stopped; {len(batch)} file(s) "
                "not linted (TRDD-Y633WUHQ)"
            )
            result.rows.append(SandboxRow(SKIP_SEVERITY, "output-too-large", msg, None, tool))
        elif failure == "output-drain-cut":
            msg = f"{tool} left a process holding its output; {len(batch)} file(s) not linted (TRDD-Y633WUHQ)"
            result.rows.append(SandboxRow(SKIP_SEVERITY, "output-drain-cut", msg, None, tool))
        elif failure == "output-read-failed":
            msg = f"{tool} output could not be read; {len(batch)} file(s) not linted (TRDD-Y633WUHQ)"
            result.rows.append(SandboxRow(SKIP_SEVERITY, "output-read-failed", msg, None, tool))
        if failure is None and code is not None and code < 0:
            # WHY (round 2, item 1): a negative code is a child killed by a signal (a crash or an outside kill);
            # max() with 0 would report it clean, so it is a cut-short run like a timeout.
            try:
                sig = signal.Signals(-code).name
            except ValueError:
                sig = f"signal {-code}"
            msg = f"{tool} was killed by {sig}; {len(batch)} file(s) not linted (TRDD-Y633WUHQ)"
            result.rows.append(SandboxRow(SKIP_SEVERITY, "killed-by-signal", msg, None, tool))
            code = None
        if code is None or result.returncode is None:
            result.returncode = None
        else:
            result.returncode = max(result.returncode, code)
    result.stdout = "".join(out_parts)
    result.stderr = "".join(err_parts)
    return result
