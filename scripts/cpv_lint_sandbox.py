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
  * S1 ``build_mirror``                - fd-based copy of regular files; a row for each skipped symlink, non-regular,
                                          unreadable or outside path; denylisted names are excluded without a row (A6 open)
  * S1 ``map_back``                    - mirror paths in tool output -> the plugin's own paths
  * ``run_tool`` (the spawn choke point) lands in commit B together with the review fixes (TRDD-Y633WUHQ)
  * ``config_path``                    - CPV-owned configs, always resolved from THIS file, never from a target
"""

from __future__ import annotations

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
    "DENY_DIRS",
    "DROPPED_ENV_VARS",
    "Mirror",
    "Resolved",
    "SandboxError",
    "SandboxRefusal",
    "SandboxRow",
    "build_mirror",
    "config_path",
    "filter_path",
    "is_denied_file_name",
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
# WHY these names: each one makes a child load code or a compiler wrapper chosen by whoever set it
# (TRDD-Y633WUHQ S1 R2). GOTOOLCHAIN=local stops the go command downloading and running a toolchain named by
# the target's go.mod.
DROPPED_ENV_VARS: tuple[str, ...] = (
    "NODE_OPTIONS",
    "NODE_PATH",
    "MYPYPATH",
    "PYTHONPATH",
    "RUSTC_WRAPPER",
    "RUSTC_WORKSPACE_WRAPPER",
    "CARGO_BUILD_RUSTC_WRAPPER",
    "CARGO_BUILD_RUSTC_WORKSPACE_WRAPPER",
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

    ``severity`` is "MAJOR", "WARNING" or "INFO"; the engine maps it onto its own report API.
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


def _under(path: str, root: str) -> bool:
    """True when realpath ``path`` is ``root`` or inside it (separator-aware, never a bare prefix match)."""
    return path == root or path.startswith(root.rstrip(os.sep) + os.sep)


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
) -> dict[str, str]:
    """R2: the environment for a linter child. ``base`` defaults to os.environ; the input is never modified."""
    env = dict(os.environ if base is None else base)
    for name in DROPPED_ENV_VARS:
        env.pop(name, None)
    env["GOTOOLCHAIN"] = "local"  # WHY: never let go fetch and run a toolchain the target names
    if "PATH" in env:
        env["PATH"] = filter_path(env["PATH"], target_root)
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
# WHY whole directories: dependency trees and VCS data are tool-owned code or data the lint never needs,
# and several of them hold executables (node_modules/.bin, .venv/bin) that a tool could pick up.
DENY_DIRS: frozenset[str] = frozenset(
    {"node_modules", ".yarn", "bower_components", ".venv", "venv", "__pypackages__", ".git", ".cargo"}
)

# WHY a config denylist even though each tool also gets a no-lookup/explicit-config option: two layers, so a
# flag that a tool version ignores still finds no target config in the mirror (TRDD-Y633WUHQ S1).
# The union of cpv_lint_engine._LANG_CONFIG_FILENAMES (a test pins it) plus the card's list; names are
# matched case-folded because the macOS filesystem is case-insensitive while fnmatch is not.
_DENY_FILE_NAMES: frozenset[str] = frozenset(
    name.lower()
    for name in (
        ".pnp.cjs",
        ".pnp.loader.mjs",
        "package.json",
        ".npmrc",
        "bunfig.toml",
        "deno.json",
        "deno.jsonc",
        ".tool-versions",
        ".nvmrc",
        ".node-version",
        ".python-version",
        "mypy.ini",
        ".mypy.ini",
        "setup.cfg",
        "tox.ini",
        "pyproject.toml",
        "pyrightconfig.json",
        "ruff.toml",
        ".ruff.toml",
        ".shellcheckrc",
        ".sqlfluff",
        ".htmlhintrc",
        "rustfmt.toml",
        ".rustfmt.toml",
        "clippy.toml",
        ".clippy.toml",
        "rust-toolchain",
        "rust-toolchain.toml",
        "Cargo.toml",
        "go.mod",
        "go.work",
        ".eslintignore",
        ".stylelintignore",
        ".prettierignore",
        ".oxlintignore",
        ".markdownlintignore",
    )
)
_DENY_FILE_GLOBS: tuple[str, ...] = (
    "eslint.config.*",  # js, cjs, mjs, ts, mts, cts (a superset of the card list; eslint executes JS configs)
    ".eslintrc*",
    "tsconfig*.json",
    ".yarnrc*",
    ".env*",
    ".markdownlint*",  # .markdownlint.*, .markdownlintrc, .markdownlint-cli2.*, .markdownlintignore
    ".yamllint*",
    ".hadolint.y*ml",
    ".stylelintrc*",
    "stylelint.config.*",
    ".oxlintrc*",
    "oxlint.config.*",  # newer oxlint JS/TS configs (added beyond the card list for the same reason as eslint)
)


def is_denied_file_name(name: str) -> bool:
    """True when a file with this base name must never be copied into a mirror (tool config / ignore file)."""
    low = name.lower()
    return low in _DENY_FILE_NAMES or any(fnmatch.fnmatchcase(low, pat) for pat in _DENY_FILE_GLOBS)


_O_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)


def _before_open(path: str) -> None:
    """Test seam: called right before each source file is opened (see the swap test). No-op in production."""


@dataclass
class Mirror:
    """A temporary copy of the files to lint. ``root`` is a realpath outside the target; use it as the cwd."""

    root: Path
    target: Path  # the target spelling the caller gave (absolute); map_back writes this spelling
    files: dict[str, str] = field(default_factory=dict)  # mirror absolute path -> plugin-relative path
    rows: list[SandboxRow] = field(default_factory=list)
    excluded: list[str] = field(default_factory=list)  # denylisted, silently not copied (by design)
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


def _rel_under(path: str, root: str) -> str | None:
    return os.path.relpath(path, root) if _under(path, root) else None


def _has_denied_part(rel: str, *, include_leaf: bool = True) -> bool:
    parts = rel.split(os.sep)
    dirs = parts[:-1]
    if any(p.lower() in DENY_DIRS for p in dirs):
        return True
    return include_leaf and is_denied_file_name(parts[-1])


def build_mirror(
    target_root: str | os.PathLike[str],
    files: Iterable[str | os.PathLike[str]],
    tool: str,
) -> Mirror:
    """Copy ``files`` of ``target_root`` into a fresh temp dir and return it (caller must ``cleanup``).

    Every skipped thing is a row: a symlink (never followed), a non-regular file, a path that escapes the
    target through a symlinked directory, an unreadable file. Tool configs and dependency dirs are excluded by
    name without a row (they are not lint inputs). Raises ``SandboxError`` when the temp dir would sit inside
    the target (the guarantee cannot be given).
    """
    given_target = os.path.abspath(os.fspath(target_root))
    real_target = _real(target_root)
    safe_tool = re.sub(r"[^A-Za-z0-9]+", "-", tool).strip("-")[:24] or "tool"
    raw_root = tempfile.mkdtemp(prefix=f"cpv-lint-{safe_tool}-")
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
        for item in files:
            _copy_one(mirror, os.fspath(item), given_target, real_target, by_real)
        return mirror
    except BaseException:
        shutil.rmtree(raw_root, ignore_errors=True)
        raise


def _row(mirror: Mirror, severity: str, code: str, message: str, display: str) -> None:
    mirror.rows.append(SandboxRow(severity, code, message, display))


def _copy_one(mirror: Mirror, item: str, given_target: str, real_target: str, by_real: dict[str, str]) -> None:
    absp = os.path.abspath(item if os.path.isabs(item) else os.path.join(given_target, item))
    lex_rel = _rel_under(absp, given_target) or _rel_under(absp, real_target)
    display = lex_rel or absp
    # WHY the PARENT is resolved and the leaf is not: a symlinked DIRECTORY must be detected here (its
    # realpath leaves the target), while a symlinked LEAF is caught by O_NOFOLLOW below and reported as a row.
    cand = os.path.join(_real(os.path.dirname(absp)), os.path.basename(absp))
    real_rel = _rel_under(cand, real_target)
    if real_rel is None:
        _row(
            mirror,
            "WARNING",
            "path-outside-target",
            f"{display}: path leaves the plugin (symlinked directory or outside file); not linted (TRDD-Y633WUHQ)",
            display,
        )
        return
    # WHY both spellings are checked: `link -> node_modules` has a clean lexical path but a denied real one.
    if _has_denied_part(lex_rel or real_rel) or _has_denied_part(real_rel):
        mirror.excluded.append(display)
        return
    dest_rel = lex_rel or real_rel
    if dest_rel.startswith("..") or os.path.isabs(dest_rel):
        _row(mirror, "WARNING", "path-outside-target", f"{display}: path leaves the plugin; not linted", display)
        return
    if real_rel in by_real:  # WHY dedupe by realpath: a symlinked dir inside the target lists a file twice
        mirror.aliases[display] = by_real[real_rel]
        return
    if _O_FLAGS & getattr(os, "O_NOFOLLOW", 0) == 0 and os.path.islink(cand):
        _row(mirror, "INFO", "symlink-skipped", f"{display}: symlink not followed, not linted (TRDD-Y633WUHQ)", display)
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
                "WARNING",
                "non-regular-file",
                f"{display}: not a regular file (fifo, socket or device), not linted (TRDD-Y633WUHQ)",
                display,
            )
            return
        dest = os.path.join(str(mirror.root), dest_rel)
        os.makedirs(os.path.dirname(dest), mode=0o700, exist_ok=True)
        dfd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
        with os.fdopen(dfd, "wb") as dst:
            shutil.copyfileobj(src, dst)
    by_real[real_rel] = display
    mirror.files[dest] = dest_rel


def _open_failed_row(mirror: Mirror, cand: str, display: str, exc: OSError) -> None:
    try:
        mode = os.lstat(cand).st_mode
    except OSError:
        mode = 0
    if stat.S_ISLNK(mode) or exc.errno in {errno.ELOOP, getattr(errno, "EMLINK", -1)}:
        _row(mirror, "INFO", "symlink-skipped", f"{display}: symlink not followed, not linted (TRDD-Y633WUHQ)", display)
    elif mode and not stat.S_ISREG(mode):
        _row(
            mirror, "WARNING", "non-regular-file", f"{display}: not a regular file, not linted (TRDD-Y633WUHQ)", display
        )
    else:
        _row(
            mirror,
            "WARNING",
            "unreadable",
            f"{display}: cannot be opened ({exc.strerror or exc.errno}); not linted",
            display,
        )
