#!/usr/bin/env python3
"""Lint sandbox: run linters on per-tool temporary mirrors, never on the plugin tree (TRDD-Y633WUHQ).

WHY this module exists: validating a plugin must never execute code that the plugin owns. A linter loads
code from the tree it is pointed at - eslint executes JS configs, mypy imports ``plugins=`` modules, npx and
bunx run ``node_modules/.bin`` binaries, cargo runs ``build.rs``. The owner decision (2026-11-29, TRDD-Y633WUHQ
"Owner decision (lint design)") is that every caller lints a temporary copy with CPV's own configs and binaries
from PATH, from a cwd outside the plugin.

One implementation for every caller (``cpv_lint_engine``, ``validate_hook``, ``cpv_scanner_cache``). Stdlib only:
it must stay importable before any dependency is installed and must never import anything from the target.

Contents:
  * R2 ``safe_env`` / ``filter_path``  - the spawn environment (PATH filtered, loader variables dropped)
  * R1 ``resolve_spawn_argv``          - the binary must not live in the plugin tree (refusal = a row)
  * S1 ``build_mirror``                - fd-based copy of regular files into a per-tool mirror; every skipped or excluded
                                          input is a row with its path (SKIP_SEVERITY or EXCLUDED_SEVERITY), none is silent
  * S1 ``map_back``                    - mirror paths in tool output -> the plugin's own paths
  * ``run_tool`` (the spawn choke point) lands in commit B2 (TRDD-Y633WUHQ)
  * ``config_path``                    - CPV-owned configs, always resolved from THIS file, never from a target
"""

from __future__ import annotations

import contextlib
import errno
import fnmatch
import os
import re
import shutil
import stat
import sys
import tempfile
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

__all__ = [
    "CONFIG_DIR",
    "CPV_ENV_OVERRIDES",
    "DENY_DIRS",
    "DROPPED_ENV_PATTERNS",
    "DROPPED_ENV_VARS",
    "EXCLUDED_SEVERITY",
    "RUNTIME_CONFIG_NAMES",
    "SKIP_SEVERITY",
    "TOOL_POLICY",
    "Mirror",
    "Resolved",
    "SandboxError",
    "SandboxRefusal",
    "SandboxRow",
    "ToolPolicy",
    "build_mirror",
    "config_path",
    "filter_path",
    "is_denied_file_name",
    "is_dropped_env_name",
    "map_back",
    "resolve_spawn_argv",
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
_PINNED_ENV_NAMES: frozenset[str] = frozenset({"path", "gotoolchain", "pythonsafepath", "cgo_enabled"})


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


def filter_path(path_value: str, target_root: str | os.PathLike[str]) -> str:
    """R2: drop empty and relative PATH entries and every entry inside the target that is not inside sys.prefix.

    WHY empty/relative: an empty or "." entry means the current directory, which can be the plugin. WHY
    sys.prefix stays: CPV's own venv may legitimately live inside the checkout being validated (its own gate).
    """
    real_target = _real(target_root)
    real_prefix = _real(sys.prefix)
    kept: list[str] = []
    for entry in path_value.split(os.pathsep):
        if not entry or not os.path.isabs(entry):
            continue
        real_entry = _real(entry)
        if _under(real_entry, real_target) and not _under(real_entry, real_prefix):
            continue
        kept.append(entry)
    return os.pathsep.join(kept)


def safe_env(
    target_root: str | os.PathLike[str],
    base: Mapping[str, str] | None = None,
    extra: Mapping[str, str] | None = None,
    *,
    cpv_overrides: Iterable[str] | None = None,
) -> dict[str, str]:
    """R2: the environment for a linter child. ``base`` defaults to os.environ; it is never modified.

    ``extra`` adds variables after the drop and raises ValueError when it names a dropped variable (a caller
    must not smuggle one back in) or a variable ``safe_env`` pins itself (``_PINNED_ENV_NAMES`` and the keys of
    ``CPV_ENV_OVERRIDES``, compared case-insensitively). ``cpv_overrides`` names keys of ``CPV_ENV_OVERRIDES``;
    their pinned values are set after the drop and any other key raises ValueError. A bare ``str`` raises
    TypeError: iterating it would name single characters.
    """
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
    if "PATH" in env:
        env["PATH"] = filter_path(env["PATH"], target_root)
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


def resolve_spawn_argv(argv: Sequence[str], env: Mapping[str, str], target_root: str | os.PathLike[str]) -> Resolved:
    """R1: resolve argv[0] against the spawn PATH and refuse a binary that lives in the plugin tree.

    The returned argv has an ABSOLUTE argv[0] (the file that was checked is the file that runs; a bare name
    would be looked up again at spawn). A refusal is a returned MAJOR row, never a silent skip. The one
    exemption is a binary under realpath(sys.prefix): CPV's own environment (see ``sys_prefix_warning``).
    """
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
    if _under(real_found, real_target) and not _under(real_found, _real(sys.prefix)):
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


# NOTE (owner answer A10): commit B2 turns this warning into a BLOCKING refusal when allow_compile is false;
# until then it is only a row.
def sys_prefix_warning(target_root: str | os.PathLike[str], allow_compile: bool = False) -> SandboxRow | None:
    """R1: a WARNING row when CPV's own interpreter prefix is inside the target and allow_compile was not passed.

    WHY: binaries under sys.prefix are exempt from the under-target refusal; when that prefix sits inside the
    plugin (a CPV checkout validating itself) the exemption is only safe for the author's own gate.
    """
    if allow_compile:
        return None
    if _under(_real(sys.prefix), _real(target_root)):
        return SandboxRow(
            "WARNING",
            "sys-prefix-under-target",
            "the Python environment running CPV is inside the plugin under validation; binaries from it are "
            "trusted only because allow_compile was not requested for an outside plugin (TRDD-Y633WUHQ R1)",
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
# source file hidden by the universal glob, not an environment file (see _is_env_source_name).
_ENV_SOURCE_EXTS: frozenset[str] = frozenset(
    {".js", ".mjs", ".cjs", ".ts", ".mts", ".cts", ".jsx", ".tsx", ".py", ".sh", ".bash", ".rb", ".go", ".rs"}
    | {".json", ".yaml", ".yml", ".md"}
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
    the flag that stops config lookup or names CPV's own config, or an empty tuple. ``measured``: True only
    where a test in tests/test_cpv_lint_sandbox.py proves the flag against the real tool.
    """

    config_names: tuple[str, ...] = ()
    config_globs: tuple[str, ...] = ()
    env_vars: tuple[str, ...] = ()
    no_discovery_args: tuple[str, ...] = ()
    measured: bool = False


# Names below come from each tool's documentation, from cpv_lint_engine._LANG_CONFIG_FILENAMES and from the
# commit-A denylist. UNVERIFIED against a real tool (commit B1 spawns nothing; commit B2 measures them): the
# prettier, biome and .editorconfig names, the oxlint JS/TS names, and every no_discovery_args value.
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
    "ruff": ToolPolicy(
        config_names=("ruff.toml", ".ruff.toml", "pyproject.toml"),
        no_discovery_args=("--isolated",),
    ),
    "pyright": ToolPolicy(config_names=("pyrightconfig.json", "pyproject.toml")),
    "mypy": ToolPolicy(
        config_names=("mypy.ini", ".mypy.ini", "pyproject.toml", "setup.cfg"),
        env_vars=("MYPYPATH",),
        no_discovery_args=("--config-file", str(config_path("mypy"))),
    ),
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
        no_discovery_args=("--config", str(config_path("eslint"))),
    ),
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
    ),
    "shellcheck": ToolPolicy(
        config_names=(".shellcheckrc", "shellcheckrc"),
        env_vars=("SHELLCHECK_OPTS",),
        no_discovery_args=("--norc",),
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
    ),
    "yamllint": ToolPolicy(
        config_names=(".yamllint", ".yamllint.yaml", ".yamllint.yml"),
        env_vars=("YAMLLINT_CONFIG_FILE",),
        no_discovery_args=("--config-file", str(config_path("yamllint"))),
    ),
    "hadolint": ToolPolicy(config_names=(".hadolint.yaml", ".hadolint.yml")),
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
    ),
    "htmlhint": ToolPolicy(config_names=(".htmlhintrc",), env_vars=_NODE_ENV),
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
    ``SandboxError`` when the temp dir would sit inside the target (the guarantee cannot be given).
    """
    if tool not in TOOL_POLICY:
        raise KeyError(tool)
    given_target = os.path.abspath(os.fspath(target_root))
    real_target = _real(target_root)
    safe_label = re.sub(r"[^A-Za-z0-9]+", "-", label if label is not None else tool).strip("-")[:24] or "tool"
    raw_root = tempfile.mkdtemp(prefix=f"cpv-lint-{safe_label}-")
    real_root = _real(raw_root)
    try:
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
        _row(
            mirror,
            SKIP_SEVERITY,
            "containment-unknown",
            f"{absp}: the plugin root cannot be identified, so containment of this path is unknown; not linted "
            "(TRDD-Y633WUHQ)",
            absp,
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
    with os.fdopen(fd, "rb") as src:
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
            with os.fdopen(dfd, "wb") as dst:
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
