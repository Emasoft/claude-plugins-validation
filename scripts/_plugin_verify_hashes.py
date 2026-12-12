#!/usr/bin/env python3
"""Plugin self-integrity verification — fetched from GitHub, not local.

The CPV security validator can be tampered with by anyone with write
access to the local install. A modified `validate_security.py` could
silently neutralise rules, ignore findings, or whitelist malicious
patterns. The local `.plugin-self-hashes.json` manifest is no defense —
an attacker who modifies the validator also modifies the manifest.

This module solves that by fetching the AUTHORITATIVE hash manifest
from GitHub at startup and verifying the LOCAL CPV files against it.
Tampering with the local source is detectable because the GitHub-side
manifest is signed by the maintainer's commit, not by whoever ran the
plugin install.

This is the **canonical** module per TRDD-bbff5bc5 (publish.py auth
standard). For one release (v2.51.0) the legacy `cpv_integrity` module
still exists as a thin shim that re-exports from here. The legacy shim
is removed in v2.53.0.
Behavior:
    1. Fetch the canonical manifest of the plugin's OWN version tag,
       `https://raw.githubusercontent.com/Emasoft/claude-plugins-validation/v<version>/.plugin-self-hashes.json`
       (with a 1-hour cache at `~/.cache/cpv/github-manifest-tag-v<version>.json`).
       Falls back to the legacy filename `.cpv-self-hashes.json` at the same
       tag. There is no branch fallback (issue #255).
    2. For each file in the manifest, compute its SHA256 locally and compare
       to the canonical hash; any added shipped file is reported too.
    3. On mismatch, print a CRITICAL warning naming every modified
       file and (by default) exit with code 2 — refusing to trust the
       validator's output.
    4. On network failure, fall back to the cached manifest of the same tag.
       If the version is unreadable, or no manifest of that tag can be
       obtained, or it is malformed, the check REFUSES (exit 2 / False) and
       names the cause and the dev skip variable (issue #255). It never
       passes unverified.
       A self-located WHEEL install (issue #243: uvx / pip) is checked
       against the manifest of its exact release tag, only for the files the
       wheel ships, and REFUSES likewise; so does a root that is neither a
       wheel nor a plugin.
    5. Bytecode (issue #256): the walk skips `__pycache__/*.pyc`, which is sound
       only because the entry points that run this check never read or write
       bytecode (the no-bytecode block below the imports, in validate_plugin.py,
       validate_marketplace.py, remote_validation.py and cli.py). A sourceless
       `.pyc` / `.pyo` / `.pyd` outside `__pycache__` is reported as an added file.

Every CPV validator entry point (`validate_security.py`,
`validate_plugin.py`, `validate_skill.py`, `validate_marketplace.py`,
etc.) MUST call `verify_self_integrity()` as the first action of its
`main()`. The check is fast (one HTTP GET + SHA256 of ~100 files,
typically < 200ms) and idempotent (cached after the first call per
process).

Bypass for development:
    Set `PLUGIN_SKIP_GITHUB_INTEGRITY=1` in the environment to skip the
    check in plugin mode (ignored for package installs). Every skip prints a
    warning and appends an audit line. No other variable skips it: the
    `PYTEST_CURRENT_TEST` auto-skip was removed (issue #255).
    The legacy `CPV_SKIP_GITHUB_INTEGRITY=1` is still honoured for
    backward compatibility (a DeprecationWarning is printed once per
    process). The legacy alias will be removed in a future major release.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from http.client import HTTPException
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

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

REPO_OWNER = "Emasoft"
REPO_NAME = "claude-plugins-validation"

MANIFEST_FILE = ".plugin-self-hashes.json"
MANIFEST_FILE_LEGACY = ".cpv-self-hashes.json"  # removed in v2.53.0

# Per-version manifest URLs — fetched from the git tag matching the local
# plugin's version. Each release commits its own manifest before tagging
# (see publish.py Gate 9), so v2.51.0's manifest at the v2.51.0 tag matches
# the v2.51.0 source exactly.
REPO_RAW_TAG_URL = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/v{{version}}/{MANIFEST_FILE}"
REPO_RAW_TAG_URL_LEGACY = (
    f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/v{{version}}/{MANIFEST_FILE_LEGACY}"
)

# Issue #255: the `main`-branch fallback is REMOVED. A version's manifest comes
# only from its own tag (or the cache of that tag). This constant is no longer
# read by any verification path; it is kept ONLY because the deprecated
# `cpv_integrity` shim re-exports it by name (removing it would break that
# import). The LEGACY-filename twin had no such consumer and is gone.
REPO_RAW_MAIN_URL = f"https://raw.githubusercontent.com/{REPO_OWNER}/{REPO_NAME}/main/{MANIFEST_FILE}"

CACHE_DIR = Path.home() / ".cache" / "cpv"
CACHE_TTL = timedelta(hours=1)
HTTP_TIMEOUT_SEC = 10
USER_AGENT = f"cpv-integrity-check/2.0 ({REPO_OWNER}/{REPO_NAME})"

# Sentinels for "this process already verified / warned, don't repeat"
_VERIFIED_THIS_PROCESS: bool = False
_LEGACY_ENV_WARNED: bool = False
_LEGACY_FILENAME_WARNED: bool = False


def _sha256_of_file(path: Path) -> str | None:
    try:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except (OSError, PermissionError):
        return None


def _read_local_plugin_version(plugin_root: Path) -> str | None:
    """Read the plugin's own version from `.claude-plugin/plugin.json`."""
    pj = plugin_root / ".claude-plugin" / "plugin.json"
    if not pj.is_file():
        return None
    try:
        data = json.loads(pj.read_text(encoding="utf-8"))
        v = data.get("version")
        return str(v) if isinstance(v, str) else None
    except (OSError, json.JSONDecodeError):
        return None


# A plugin-cache install lives at <cache>/<marketplace>/<plugin>/<version>/, so a
# sibling of plugin_root is another cached version ONLY in that layout. In a dev
# checkout plugin_root.parent is an arbitrary WORKSPACE, and without the two
# gates below its unrelated sibling dirs (reports/, docs_dev/, thoughts/, ...)
# were printed as runnable `python3 .../remote_validation.py` recovery commands
# for launcher files that do not exist — in directories agents routinely write
# to, so the hint was both wrong and a place a planted script could be endorsed.
_VERSION_DIR_RE = re.compile(r"\d+(?:\.\d+)+")


def _discover_sibling_cached_versions(plugin_root: Path) -> list[Path]:
    """Sibling dirs that are REAL cached versions of this plugin, newest first.

    A sibling qualifies only when its NAME is a dotted numeric version AND it
    actually ships scripts/remote_validation.py — the hint must never suggest
    running a launcher whose existence was not verified.
    """
    out: list[Path] = []
    try:
        for p in plugin_root.parent.iterdir():
            if (
                p.is_dir()
                and p.name != plugin_root.name
                and _VERSION_DIR_RE.fullmatch(p.name)
                and (p / "scripts" / "remote_validation.py").is_file()
            ):
                out.append(p)
    except OSError:
        return []
    out.sort(key=lambda p: tuple(int(x) for x in p.name.split(".")), reverse=True)
    return out


def _cache_path_for_version(version: str) -> Path:
    """Cache of the manifest at tag `v<version>`, keyed by that exact tag.

    Issue #255: the old key was `github-manifest-v<version>.json` (or `vmain`
    for no version), and that file could hold a `main`-branch manifest written
    by the removed branch fallback. The `tag-` namespace is written ONLY from
    the tag URL (it is the same file the wheel path uses), so a stale
    branch manifest left by an older CPV is never read back as this tag.
    """
    return CACHE_DIR / f"github-manifest-tag-v{version}.json"


def _read_cached_manifest(version: str) -> dict[str, object] | None:
    cache_path = _cache_path_for_version(version)
    if not cache_path.is_file():
        return None
    try:
        parsed = json.loads(cache_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _fetch_one(url: str, version: str) -> dict[str, object] | None:
    """Fetch a single URL and cache it for the given version key."""
    try:
        req = Request(url, headers={"User-Agent": USER_AGENT})
        with urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:  # noqa: S310 - hardcoded HTTPS
            data = resp.read().decode("utf-8")
        parsed = json.loads(data)
    # Issue #255 review: an HTTPException (IncompleteRead, RemoteDisconnected, ...)
    # or a ValueError from a malformed response reads as "not fetched", never a traceback.
    except (URLError, OSError, HTTPException, ValueError, TimeoutError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_path_for_version(version).write_text(data, encoding="utf-8")
    except OSError:
        pass  # Cache write failures are non-fatal.
    return parsed


def _warn_legacy_filename_once() -> None:
    """Emit a single per-process WARNING when the legacy filename is hit."""
    global _LEGACY_FILENAME_WARNED
    if _LEGACY_FILENAME_WARNED:
        return
    _LEGACY_FILENAME_WARNED = True
    print(
        f"[CPV integrity] NOTE: Fetched legacy '{MANIFEST_FILE_LEGACY}' manifest "
        f"(new name '{MANIFEST_FILE}' returned 404 at this tag). This compat "
        "fallback is removed in v2.53.0.",
        file=sys.stderr,
    )


def _fetch_github_manifest(
    version: str | None,
    prefer_cache: bool = True,
) -> dict[str, object] | None:
    """Fetch the canonical manifest for the given plugin version, from its tag only.

    Strategy (per TRDD-bbff5bc5 §2.2, narrowed by issue #255):
        1. The per-tag URL `v<version>` with the NEW filename.
        2. The same per-tag URL with the LEGACY filename (one-release compat).
        3. The cache of that exact tag (any age) on total network failure.

    Issue #255: there is NO branch fallback. The old steps 3-4 fetched the
    `main` branch manifest, a moving target that anyone with push access
    controls (and that does not even exist here: the default branch is
    `master`), and its bytes were cached under the version key, so a later
    offline run compared the install against a different tree. A version is
    now anchored to its own immutable tag or to nothing: `version=None` (or a
    version unsafe to put in a URL) returns None WITHOUT reading any cache,
    and the caller refuses.

    `prefer_cache=True` short-circuits to the cache if the cached copy
    is younger than `CACHE_TTL`. Set False to force a fresh fetch.
    """
    if not version or not _PLUGIN_VERSION_RE.fullmatch(version):
        return None
    if prefer_cache:
        cache_path = _cache_path_for_version(version)
        if cache_path.is_file():
            try:
                mtime = datetime.fromtimestamp(cache_path.stat().st_mtime)
                if datetime.now() - mtime < CACHE_TTL:
                    cached = _read_cached_manifest(version)
                    if cached is not None:
                        return cached
            except OSError:
                pass

    # 1. Per-version tag URL with the NEW filename first.
    url = REPO_RAW_TAG_URL.format(version=version)
    m = _fetch_one(url, version)
    if m is not None:
        return m
    # 2. Per-tag URL with the LEGACY filename.
    url_legacy = REPO_RAW_TAG_URL_LEGACY.format(version=version)
    m = _fetch_one(url_legacy, version)
    if m is not None:
        _warn_legacy_filename_once()
        return m

    # 3. Last resort: the cached copy of the SAME tag, even stale.
    return _read_cached_manifest(version)


def _read_skip_env_var() -> bool:
    """Return True if either skip env var is truthy.

    Per TRDD-bbff5bc5 §6.1, the canonical name is
    `PLUGIN_SKIP_GITHUB_INTEGRITY`. The legacy `CPV_SKIP_GITHUB_INTEGRITY`
    is still honoured with a one-line DeprecationWarning per process for
    backward compatibility. The original removal target (v2.53.0) was not
    enforced; removal is now deferred until a future major bump.
    """
    truthy = ("1", "true", "yes", "on")
    new_val = os.environ.get("PLUGIN_SKIP_GITHUB_INTEGRITY", "").strip().lower()
    if new_val in truthy:
        return True
    legacy_val = os.environ.get("CPV_SKIP_GITHUB_INTEGRITY", "").strip().lower()
    if legacy_val in truthy:
        global _LEGACY_ENV_WARNED
        if not _LEGACY_ENV_WARNED:
            _LEGACY_ENV_WARNED = True
            print(
                "[CPV integrity] DEPRECATED: env var 'CPV_SKIP_GITHUB_INTEGRITY' "
                "is renamed to 'PLUGIN_SKIP_GITHUB_INTEGRITY' (TRDD-bbff5bc5). "
                "The legacy name is still honoured but will be removed in a "
                "future major release — please update.",
                file=sys.stderr,
            )
        return True
    return False


class _AddedFilesError(Exception):
    """The added-file enumeration could not run; the message is the refusal reason (issue #255)."""


def _detect_added_files(
    plugin_root: Path, manifest_files: dict[str, object], *, include_disk_walk: bool = True
) -> list[str]:
    """Shipped files present on disk but ABSENT from the canonical manifest.

    TRDD-b8c6d04f change 3 — integrity verification must be BIDIRECTIONAL.
    Besides catching manifest entries that were modified or deleted locally,
    it must catch an ADDED (inoculated) shipped file that is not in the
    canonical manifest at all — otherwise an attacker who drops a new
    `scripts/evil.py` (or a malicious skill / command / agent) into the
    install evades detection, because the manifest→local loop only iterates
    entries that are ALREADY in the manifest. "Even one file skipped is
    enough to poison the plugin" — so an extra file must be caught too.

    TRDD-DDL1C1T2: a git index found in an install dir is attacker-controllable.
    `enumerate_shipped_files` trusts `git ls-files`, so a planted `git init` (empty
    index), or an install sitting inside an unrelated ancestor work tree, made it
    return set() and a planted `scripts/evil_added.py` passed. A file nobody
    `git add`ed is invisible to the index even in a genuine clone. With
    `include_disk_walk` (the default) the answer is therefore the UNION of the git
    set and `walk_shipped_files` (what is ON DISK, never git): the index can add
    names, never hide one. Only the release-candidate path passes False: it has
    already proven HEAD == the anchored commit, the work tree top level == root
    and a clean `status --untracked-files=all`, and compares `ls-files` against
    the manifest itself; there a disk walk would flag gitignored dev files.

    Runtime cruft and caches are excluded symmetrically by both enumerators and
    the two manifest files are excluded. Returns a sorted list of relative paths.

    Issue #255: an enumeration failure RAISES `_AddedFilesError`. It used to
    return [] ("no added files"), so breaking the import or the walk made
    every added file invisible: a fail-open. Callers turn it into a refusal.
    """
    try:
        scripts_dir = Path(__file__).resolve().parent
        if str(scripts_dir) not in sys.path:
            sys.path.insert(0, str(scripts_dir))
        from _plugin_compute_hashes import enumerate_shipped_files, walk_shipped_files
    except ImportError as exc:
        raise _AddedFilesError(f"the added-file check could not load enumerate_shipped_files: {exc}") from exc
    manifest_set = {k for k in manifest_files if isinstance(k, str)}
    try:
        on_disk = enumerate_shipped_files(plugin_root)
        if include_disk_walk:
            on_disk = on_disk | walk_shipped_files(plugin_root)
    except (OSError, ValueError) as exc:
        raise _AddedFilesError(f"the added-file check could not list the files of {plugin_root}: {exc}") from exc
    return sorted(on_disk - manifest_set)


# ---------------------------------------------------------------------------
# Wheel (package-install) mode — issue #243.
#
# Under `uvx --from git+...@vX.Y.Z cpv-remote-validate`, CPV runs from a wheel
# installed into a site-packages dir. There, `Path(__file__).parent.parent` is
# site-packages itself: it has no `.claude-plugin/plugin.json`, so the plugin
# path read the version as None, fell back to the `main` manifest (now 404, so
# a stale cache was used) and reported every repository-only file the wheel
# never ships as "deleted locally" — exit 2 on every package install.
#
# Wheel mode is detected POSITIVELY (never from a missing plugin.json alone):
# this module sits in `<site-packages>/scripts/`, and exactly one
# `claude_plugins_validation-*.dist-info` beside it lists this very file in its
# RECORD. The version comes from THAT dist-info (not a sys.path lookup that
# could resolve a different install), only the manifest of the exact tag
# `v<version>` is trusted (no `main` fallback, cache keyed by the exact ref),
# and only the files the wheel ships are compared, each at its INSTALLED path.
# Anything that cannot be proven refuses: the owner's policy is "refuse to run
# if not validated by hash".
# ---------------------------------------------------------------------------

# Distribution name of the wheel. Pinned against pyproject [project].name by
# tests/test_issue_243_wheel_integrity.py so a rename updates both.
DIST_NAME = "claude-plugins-validation"

# Manifest key (repository path) -> installed path inside site-packages, for
# the files pyproject's [tool.hatch.build.targets.wheel.force-include] adds to
# the wheel. Pinned against pyproject by the same test. Everything else the
# wheel ships comes from `packages = ["scripts"]` and keeps its path.
_WHEEL_FORCE_INCLUDE: dict[str, str] = {
    ".markdownlint.json": "scripts/.markdownlint.json",
    ".markdownlintignore": "scripts/.markdownlintignore",
}

# Top-level dirs under site-packages that the wheel writes; the added-file walk
# covers exactly these.
_WHEEL_TOP_DIRS = ("scripts", "templates")

# OS-written cruft that may appear in any directory; never importable.
_WHEEL_OS_CRUFT_BASENAMES = frozenset({".DS_Store", "Thumbs.db", "desktop.ini"})

# Skip switches that plugin mode honours but a package install ignores (#243).
_WHEEL_IGNORED_SKIP_VARS = ("PLUGIN_SKIP_GITHUB_INTEGRITY", "CPV_SKIP_GITHUB_INTEGRITY", "PYTEST_CURRENT_TEST")

# Backoff before the single retry of the tag-manifest fetch (seconds).
_WHEEL_FETCH_RETRY_SLEEP_SEC = 2.0

# The module file used for wheel detection. A module attribute (not a bare
# __file__ read) so tests can point detection at a fake site-packages tree.
_MODULE_FILE = Path(__file__)

_SITE_DIR_NAMES = frozenset({"site-packages", "dist-packages"})
_SELF_RECORD_PATH = "scripts/_plugin_verify_hashes.py"
# A version string is interpolated into a URL and a cache file name.
_SAFE_VERSION_RE = re.compile(r"[0-9A-Za-z][0-9A-Za-z.+_-]*")
# Issue #255: in plugin mode the version picks the tag whose manifest is trusted,
# so it must LOOK like a release version (dotted numeric, optional -/+ suffix).
# A name such as "main" would select a ref that is not a release tag.
_PLUGIN_VERSION_RE = re.compile(r"\d+(?:\.\d+)+(?:[-+][0-9A-Za-z.+_-]+)?")

REFUSAL_HEADLINE = (
    "CPV refused to run: its own integrity could not be verified. This is not a verdict on the plugin being validated."
)


class _WheelInstall:
    """A positively-proven wheel install of CPV."""

    def __init__(self, site_packages: Path, dist_info: Path) -> None:
        self.site_packages = site_packages
        self.dist_info = dist_info


class _WheelDetectionError(Exception):
    """Wheel-shaped install whose identity cannot be proven (fail closed)."""


def _refuse(reasons: list[str], *, fail_on_mismatch: bool, audit: dict[str, object] | None = None) -> bool:
    """Refuse to run: print why (ALWAYS, even when quiet) and exit 2 / return False.

    Never memoizes success: `_VERIFIED_THIS_PROCESS` is left untouched so a
    later strict gate re-checks instead of short-circuiting (finding 141).
    Every refusal is appended to the audit log first; `audit` adds context.
    """
    _audit("refused", reasons=reasons[:50], **(audit or {}))
    print("\n" + "=" * 70 + "\n[CPV integrity] CRITICAL: " + REFUSAL_HEADLINE, file=sys.stderr)
    for reason in reasons[:50]:
        print(f"  - {reason}", file=sys.stderr)
    if len(reasons) > 50:
        print(f"  …and {len(reasons) - 50} more", file=sys.stderr)
    print(
        "Reinstall CPV from a released tag; if you are developing CPV itself, run it "
        "from a source checkout instead.\n" + "=" * 70,
        file=sys.stderr,
    )
    if fail_on_mismatch:
        sys.exit(2)
    return False


def _note_ignored_skip_vars(context: str) -> None:
    """Tell the user (always, on stderr) which skip switches are being ignored, and why."""
    ignored = [name for name in _WHEEL_IGNORED_SKIP_VARS if os.environ.get(name, "").strip()]
    if ignored:
        print(
            f"[CPV integrity] NOTE: {', '.join(ignored)} is ignored for {context}; the integrity check runs anyway.",
            file=sys.stderr,
        )


# ---------------------------------------------------------------------------
# Release-candidate anchor (owner decision 2026-10-21, "Anchor to candidate";
# directives: "never bypass security or validation or hash checks" and "make it
# as hard as possible. so that even if someone succeed, he is more likely to
# leave a trail behind").
#
# An unreleased version has no GitHub manifest yet, so CPV's own release gates
# used to switch the check OFF with the skip variables. The anchor keeps every
# file hashed and changes only the reference: the candidate's OWN manifest, bound
# to one exact commit. It is NOT a skip — setting it alone passes nothing:
#   * the value must be "<sha256 of .plugin-self-hashes.json>:<HEAD commit sha>";
#   * the plugin root must be the top level of a git work tree whose HEAD is that
#     commit, with NO tracked or untracked change;
#   * the on-disk manifest must be byte-identical to the committed one (and the
#     legacy copy, when present, identical to it);
#   * every manifest entry must hash equal, every git-tracked file must be listed,
#     every listed file must be tracked, and no unlisted shipped file may exist.
# So passing requires the tampered files AND a regenerated manifest to be
# COMMITTED, which leaves a commit behind; every use and every refusal is also
# appended to the audit log. Any git failure refuses (fail closed). Skip
# variables are ignored while the anchor is set.
# Known limits, all fail-closed: a checkout whose eol filters rewrite the
# manifest on checkout (core.autocrlf), and a SHA-256-object repository
# (64-hex commit ids), always refuse. Gitignored bytecode is not hashed, so a
# poisoned __pycache__/*.pyc is outside this check (recorded as open).
# ---------------------------------------------------------------------------
RELEASE_CANDIDATE_ENV = "PLUGIN_INTEGRITY_RELEASE_CANDIDATE"
_RELEASE_CANDIDATE_RE = re.compile(r"\A([0-9a-f]{64}):([0-9a-f]{40})\Z")
_AUDIT_LOG = CACHE_DIR / "integrity-audit.log"


def _audit(event: str, **fields: object) -> None:
    """Append one JSON line to the integrity audit log, the trail a bypass leaves.

    Best effort by necessity (a read-only home must not stop validation), but
    never silent: a write failure is reported on stderr.
    """
    record: dict[str, object] = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "event": event,
        "pid": os.getpid(),
        "ppid": os.getppid(),
        "module": str(_MODULE_FILE.resolve()),
        # A label, not a filter: the line is written either way. It lets a
        # reader separate test-suite runs (pytest exports PYTEST_VERSION to its
        # subprocesses) from real use without deleting either. The label is
        # self-reported: anyone can set PYTEST_VERSION, so a forensic review
        # must read every line and never drop the ones marked true.
        "pytest_session": "PYTEST_VERSION" in os.environ,
        **fields,
    }
    try:
        _AUDIT_LOG.parent.mkdir(parents=True, exist_ok=True)
        with open(_AUDIT_LOG, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
    except OSError as exc:
        print(f"[CPV integrity] WARNING: could not append to the audit log {_AUDIT_LOG}: {exc}", file=sys.stderr)


class _AnchorError(Exception):
    """A release-candidate precondition failed; the message is the refusal reason."""


def _git_bytes(root: Path, *args: str) -> bytes:
    """Run git inside `root` and return stdout; ANY failure raises (fail closed)."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            timeout=120,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise _AnchorError(f"git {' '.join(args)} could not run: {exc}") from exc
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()[:300]
        raise _AnchorError(f"git {' '.join(args)} failed (exit {proc.returncode}): {detail}")
    return proc.stdout


def _release_candidate_reasons(root: Path, anchor: str) -> tuple[list[str], int]:
    """Every reason the candidate at `root` fails `anchor`, and how many files hashed equal."""
    match = _RELEASE_CANDIDATE_RE.match(anchor)
    if match is None:
        return [f"{RELEASE_CANDIDATE_ENV} is malformed (expected '<64 hex>:<40 hex>', lowercase)"], 0
    manifest_sha, commit_sha = match.groups()
    reasons: list[str] = []
    checked = 0
    try:
        top = Path(_git_bytes(root, "rev-parse", "--show-toplevel").decode("utf-8").strip()).resolve()
        if top != root:
            raise _AnchorError(f"{root} is not the top level of its git work tree ({top})")
        head = _git_bytes(root, "rev-parse", "--verify", "HEAD^{commit}").decode("utf-8").strip()
        if head != commit_sha:
            raise _AnchorError(f"HEAD is {head}, not the anchored commit {commit_sha}")
        status = _git_bytes(root, "status", "--porcelain", "--untracked-files=all", "--ignore-submodules=none")
        if status.strip():
            lines = status.decode("utf-8", errors="replace").splitlines()
            raise _AnchorError(f"the working tree is not clean ({len(lines)} change(s), first: {lines[0].strip()})")
        try:
            on_disk = (root / MANIFEST_FILE).read_bytes()
        except OSError as exc:
            raise _AnchorError(f"{MANIFEST_FILE} is unreadable: {exc}") from exc
        if hashlib.sha256(on_disk).hexdigest() != manifest_sha:
            raise _AnchorError(f"{MANIFEST_FILE} does not hash to the anchored value")
        if _git_bytes(root, "show", f"{commit_sha}:{MANIFEST_FILE}") != on_disk:
            raise _AnchorError(f"{MANIFEST_FILE} differs from the copy committed in {commit_sha}")
        legacy = root / MANIFEST_FILE_LEGACY
        if legacy.exists() and legacy.read_bytes() != on_disk:
            raise _AnchorError(f"{MANIFEST_FILE_LEGACY} differs from {MANIFEST_FILE}")
        try:
            files = json.loads(on_disk).get("files")
        except (ValueError, AttributeError) as exc:
            raise _AnchorError(f"{MANIFEST_FILE} is not a JSON object: {exc}") from exc
        if not isinstance(files, dict) or not files:
            raise _AnchorError(f"{MANIFEST_FILE} has no 'files' table")
        tracked = {
            entry
            for entry in _git_bytes(root, "ls-files", "-z").decode("utf-8", errors="surrogateescape").split("\0")
            if entry and entry not in (MANIFEST_FILE, MANIFEST_FILE_LEGACY)
        }
    except _AnchorError as exc:
        return [str(exc)], 0
    for rel_path, expected in sorted(files.items()):
        if not isinstance(rel_path, str) or not isinstance(expected, str):
            reasons.append(f"malformed manifest entry: {rel_path!r}")
            continue
        if rel_path not in tracked:
            reasons.append(f"{rel_path}: listed in the manifest but not tracked by git")
        local = root / rel_path
        if not local.is_file():
            reasons.append(f"{rel_path}: missing")
            continue
        actual = _sha256_of_file(local)
        # An unreadable file refuses here; the GitHub-anchored path skips it.
        if actual is None:
            reasons.append(f"{rel_path}: unreadable")
            continue
        if actual != expected.split(":", 1)[-1]:
            reasons.append(f"{rel_path}: content differs from the committed manifest")
            continue
        checked += 1
    for rel_path in sorted(tracked - set(files)):
        reasons.append(f"{rel_path}: tracked by git but absent from the manifest")
    # Issue #255: an enumeration failure is a refusal reason, never "no added files".
    try:
        # TRDD-DDL1C1T2: git-only here on purpose. This path already proved HEAD == the
        # anchored commit, top level == root and a clean `status --untracked-files=all`, so
        # the index is not attacker-controlled; a disk walk would flag gitignored dev files.
        added_files = _detect_added_files(root, files, include_disk_walk=False)
    except _AddedFilesError as exc:
        added_files = []
        reasons.append(str(exc))
    for added in added_files:
        reasons.append(f"{added}: present but absent from the manifest")
    return reasons, checked


def _verify_release_candidate(plugin_root: Path, anchor: str, *, fail_on_mismatch: bool, quiet: bool) -> bool:
    """Verify an unreleased CPV checkout against its own committed manifest (see the block comment)."""
    global _VERIFIED_THIS_PROCESS
    root = plugin_root.resolve()
    _note_ignored_skip_vars("a release-candidate check")
    reasons, checked = _release_candidate_reasons(root, anchor)
    if reasons:
        audit: dict[str, object] = {"mode": "release-candidate", "root": str(root), "anchor": anchor}
        return _refuse(reasons, fail_on_mismatch=fail_on_mismatch, audit=audit)
    _audit("release-candidate-verified", root=str(root), anchor=anchor, files=checked)
    # Printed even when quiet: a run that did not compare against GitHub must say so.
    print(
        f"[CPV integrity] OK (release candidate) — {checked} files verified against the manifest "
        f"committed in {anchor.split(':')[1][:12]}; no GitHub anchor exists for an unreleased version.",
        file=sys.stderr,
    )
    _VERIFIED_THIS_PROCESS = True
    return True


def _record_lists_self(record: Path) -> bool:
    import csv

    try:
        with open(record, encoding="utf-8", newline="") as fh:
            return any(row and row[0] == _SELF_RECORD_PATH for row in csv.reader(fh))
    except (OSError, csv.Error, UnicodeDecodeError):
        return False


def _normalized_dist_name(name: str) -> str:
    """PEP 503/427 normalisation used in dist-info dir names: lowercase, runs of -_. -> _."""
    return re.sub(r"[-_.]+", "_", name).lower()


def _wheel_dist_info_prefix() -> str:
    """`<normalized DIST_NAME>-` — the dist-info dir is `<prefix><version>.dist-info`."""
    return _normalized_dist_name(DIST_NAME) + "-"


def _detect_wheel_install(module_file: Path) -> _WheelInstall | None:
    """Return the wheel install this module belongs to, or None if it is not one.

    Wheel mode requires ALL of: the module's dir is named `scripts`, its parent
    is a `site-packages`/`dist-packages` dir, and a `<dist>-*.dist-info` beside
    it lists this module in its RECORD. The dist-info pattern is derived from
    `DIST_NAME` (never hardcoded), so a package rename needs one edit. A dev /
    editable install (module not under site-packages) is therefore never wheel
    mode. More than one matching dist-info is ambiguous and raises
    `_WheelDetectionError`.
    """
    module_file = module_file.resolve()
    scripts_dir = module_file.parent
    site_packages = scripts_dir.parent
    if scripts_dir.name != "scripts" or site_packages.name not in _SITE_DIR_NAMES:
        return None
    prefix = _wheel_dist_info_prefix()
    try:
        candidates = sorted(
            p
            for p in site_packages.iterdir()
            if p.is_dir() and p.name.lower().startswith(prefix) and p.name.endswith(".dist-info")
        )
    except OSError:
        return None
    matches = [p for p in candidates if _record_lists_self(p / "RECORD")]
    if not matches:
        return None
    if len(matches) > 1:
        raise _WheelDetectionError("more than one dist-info claims this module: " + ", ".join(p.name for p in matches))
    return _WheelInstall(site_packages, matches[0])


def _wheel_version(install: _WheelInstall) -> str | None:
    """Version from the proven dist-info itself (its Name must normalise to DIST_NAME).

    Read via `importlib.metadata.Distribution.at(<the dist-info whose RECORD
    lists this module>)` rather than `importlib.metadata.version(DIST_NAME)`:
    the latter resolves through sys.path and could return a DIFFERENT install
    of the same distribution than the files being verified.
    """
    from importlib.metadata import Distribution

    try:
        dist = Distribution.at(install.dist_info)
        name = dist.metadata["Name"]
        version = dist.version
    except Exception:  # noqa: BLE001 - any unreadable metadata means "unknown" -> refuse
        return None
    if not isinstance(name, str) or _normalized_dist_name(name) != _normalized_dist_name(DIST_NAME):
        return None
    if not isinstance(version, str) or not _SAFE_VERSION_RE.fullmatch(version):
        return None
    return version


def _wheel_cache_path(version: str) -> Path:
    """Cache keyed by the EXACT tag ref, in its own namespace.

    Since issue #255 this is the same file `_cache_path_for_version` uses:
    both are written only from the tag URL, never from a branch.
    """
    return CACHE_DIR / f"github-manifest-tag-v{version}.json"


def _fetch_wheel_manifest(version: str) -> dict[str, object] | None:
    """Manifest at tag `v<version>` only — never `main`. Cache of that exact tag as fallback."""
    import time

    cache_path = _wheel_cache_path(version)
    url = REPO_RAW_TAG_URL.format(version=version)
    parsed: object = None
    data = ""
    # One retry with a short backoff: a single attempt is fragile on CI runners.
    for attempt in range(2):
        if attempt:
            time.sleep(_WHEEL_FETCH_RETRY_SLEEP_SEC)
        try:
            req = Request(url, headers={"User-Agent": USER_AGENT})
            with urlopen(req, timeout=HTTP_TIMEOUT_SEC) as resp:  # noqa: S310 - hardcoded HTTPS
                data = resp.read().decode("utf-8")
            parsed = json.loads(data)
        except (URLError, OSError, json.JSONDecodeError, TimeoutError, UnicodeDecodeError):
            parsed = None
        if isinstance(parsed, dict):
            break
    if isinstance(parsed, dict):
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            cache_path.write_text(data, encoding="utf-8")
        except OSError:
            pass  # Cache write failures are non-fatal.
        return parsed
    # Network/parse failure: a cached copy of the SAME immutable tag only.
    if cache_path.is_file():
        try:
            cached = json.loads(cache_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        return cached if isinstance(cached, dict) else None
    return None


def _wheel_expected_paths(files: dict[str, object]) -> dict[str, str]:
    """Installed path -> expected hash, for the manifest entries the wheel ships.

    Repository-only entries (workflows, tests, memory pages, plugin.json, ...)
    are never expected in a package install, so they are not reported deleted.
    """
    out: dict[str, str] = {}
    for key, expected in files.items():
        if not isinstance(key, str) or not isinstance(expected, str):
            continue
        if key in _WHEEL_FORCE_INCLUDE:
            out[_WHEEL_FORCE_INCLUDE[key]] = expected
        elif key.startswith("scripts/"):
            out[key] = expected
    return out


def _detect_added_wheel_files(site_packages: Path, expected: set[str]) -> list[str]:
    """Files under the wheel's top dirs that the manifest does not account for.

    The skip rule is applied HERE, without importing `_plugin_compute_hashes`
    (a file that is itself being verified — importing it first would let a
    tampered copy decide what the walk ignores). Skipped: `*.pyc` directly
    inside a `__pycache__` dir (bytecode caches Python writes) and the OS
    cruft basenames below. Everything else is reported, including a sourceless
    `*.pyc` outside `__pycache__` (importable; no legitimate wheel ships one)
    and any non-.pyc file inside `__pycache__` (a namespace-package path).
    The plugin-mode walk skip sets (`_WALK_SKIP_TOP_LEVEL` / `_WALK_SKIP_ANY_DEPTH`)
    are deliberately NOT reused: this walk has its own, narrower rule, and a skip
    list matching `build`, `dist` or `reports` at any depth would let
    `scripts/build/evil.py` hide (TRDD-Z2GGOPPX).

    Skipping `__pycache__/*.pyc` is sound only because the entry points never
    read or write bytecode (issue #256); see the no-bytecode blocks there.
    """
    added: list[str] = []
    for top in _WHEEL_TOP_DIRS:
        base = site_packages / top
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel = path.relative_to(site_packages)
            rel_path = rel.as_posix()
            if rel.parent.name == "__pycache__" and rel.suffix == ".pyc":
                continue
            if rel.name in _WHEEL_OS_CRUFT_BASENAMES:
                continue
            if rel_path not in expected:
                added.append(rel_path)
    return sorted(added)


def _verify_wheel_install(install: _WheelInstall, *, fail_on_mismatch: bool, quiet: bool) -> bool:
    """Verify a wheel install against the manifest of its exact release tag."""
    global _VERIFIED_THIS_PROCESS
    version = _wheel_version(install)
    if version is None:
        return _refuse(
            [f"the installed version of {DIST_NAME} could not be read from {install.dist_info}"],
            fail_on_mismatch=fail_on_mismatch,
        )
    manifest = _fetch_wheel_manifest(version)
    if manifest is None:
        return _refuse(
            [
                f"no hash manifest for tag v{version} could be fetched "
                f"({REPO_RAW_TAG_URL.format(version=version)}) and no cached copy of that tag "
                f"exists at {_wheel_cache_path(version)}"
            ],
            fail_on_mismatch=fail_on_mismatch,
        )
    files = manifest.get("hashed_files") or manifest.get("files")
    if not isinstance(files, dict):
        return _refuse([f"the v{version} hash manifest is malformed or empty"], fail_on_mismatch=fail_on_mismatch)
    expected = _wheel_expected_paths(files)
    if not expected:
        return _refuse(
            [f"the v{version} hash manifest lists none of the files this package ships"],
            fail_on_mismatch=fail_on_mismatch,
        )
    problems: list[str] = []
    for rel_path, expected_hash in sorted(expected.items()):
        local = install.site_packages / rel_path
        if not local.is_file():
            problems.append(f"{rel_path}  (shipped by v{version} but missing from this install)")
            continue
        actual = _sha256_of_file(local)
        expected_hex = expected_hash.split(":", 1)[-1] if expected_hash.startswith("sha256:") else expected_hash
        if actual != expected_hex:
            problems.append(
                f"{rel_path}  (changed: expected sha256:{expected_hex[:16]}…, actual sha256:{(actual or 'unreadable')[:16]}…)"
            )
    for added_rel in _detect_added_wheel_files(install.site_packages, set(expected)):
        problems.append(f"{added_rel}  (present in this install but NOT in the v{version} manifest — added file)")
    if problems:
        return _refuse(
            [f"{len(problems)} file(s) of this {DIST_NAME} v{version} install differ from its tag manifest:"]
            + problems,
            fail_on_mismatch=fail_on_mismatch,
        )
    if not quiet:
        print(
            f"[CPV integrity] OK — {len(expected)} files of the {DIST_NAME} v{version} package "
            "verified against the GitHub tag manifest.",
            file=sys.stderr,
        )
    _VERIFIED_THIS_PROCESS = True
    return True


def verify_self_integrity(
    plugin_root: Path | None = None,
    *,
    fail_on_mismatch: bool = True,
    quiet: bool = False,
) -> bool:
    """Verify local CPV files against the GitHub canonical manifest.

    Args:
        plugin_root: CPV plugin root. Defaults to the parent of this
            module's file (i.e., the validator deployment in use).
        fail_on_mismatch: When True (default), exit with code 2 if any
            CPV file differs from the canonical hash. When False, just
            return False so the caller can decide.
        quiet: When True, suppress the per-file "OK" log lines. Errors
            are still printed.

    Returns:
        True if every manifest file matches the hash of the plugin's own
        version tag and no unlisted shipped file exists (or the sanctioned
        dev skip variable is set in plugin mode). Otherwise it REFUSES:
        exit 2, or False when `fail_on_mismatch=False`. Issue #255: this
        includes an unreadable version, an unobtainable tag manifest (no
        network and no cache of that tag) and a malformed or empty one; the
        old offline fail-open is gone. A self-located WHEEL install (issue
        #243) and a root that is neither a wheel nor a plugin refuse alike.

    Side effects:
        - Writes / refreshes the cached manifest at
          `~/.cache/cpv/github-manifest-tag-v<version>.json`.
        - On mismatch with `fail_on_mismatch=True`: calls `sys.exit(2)`.
    """
    global _VERIFIED_THIS_PROCESS
    if _VERIFIED_THIS_PROCESS:
        return True

    # Issue #243: a self-located run from a wheel (uvx / pip install) is
    # verified against the files THAT PACKAGE ships, at their installed
    # paths, using only the manifest of its exact release tag. Detection runs
    # BEFORE the skip checks below: owner policy is "refuse to run if not
    # validated by hash", so no env var can turn the check off for a package
    # install. (Plugin mode keeps the sanctioned dev skip variable.)
    if plugin_root is None:
        try:
            wheel = _detect_wheel_install(_MODULE_FILE)
        except _WheelDetectionError as exc:
            return _refuse([f"wheel install could not be identified: {exc}"], fail_on_mismatch=fail_on_mismatch)
        if wheel is not None:
            _note_ignored_skip_vars("package installs")
            # The anchor is for an unreleased source checkout; a package install
            # always verifies against its exact release tag, so it is ignored here.
            if RELEASE_CANDIDATE_ENV in os.environ:
                print(
                    f"[CPV integrity] NOTE: {RELEASE_CANDIDATE_ENV} is ignored for package installs; "
                    "the release-tag check runs anyway.",
                    file=sys.stderr,
                )
                _audit("release-candidate-ignored", mode="wheel")
            return _verify_wheel_install(wheel, fail_on_mismatch=fail_on_mismatch, quiet=quiet)
        plugin_root = _MODULE_FILE.resolve().parent.parent

    # Neither a proven wheel install nor a plugin root: there is no version to
    # anchor a manifest to, and the old fallback (version None -> `main`
    # manifest) compared CPV against a different tree. Refuse instead.
    # Runs BEFORE the plugin-mode skips: this case has no version to anchor, so
    # no skip switch may let it through (owner policy, #243).
    if not (plugin_root / ".claude-plugin" / "plugin.json").is_file():
        _note_ignored_skip_vars("a root that is neither a package install nor a plugin")
        return _refuse(
            [
                f"{plugin_root} is neither a CPV plugin root (no .claude-plugin/plugin.json) "
                f"nor a proven {DIST_NAME} wheel install (no matching dist-info RECORD)"
                ". A non-standard install layout with no site-packages/dist-packages dir "
                "(e.g. some Nix or conda layouts) is not recognised as a package install."
            ],
            fail_on_mismatch=fail_on_mismatch,
        )

    # Release-candidate anchor (see its block comment). Checked BEFORE the skip
    # variable below, so it cannot override it: with the anchor set, the
    # candidate is verified against its own committed manifest or the run
    # refuses.
    anchor = os.environ.get(RELEASE_CANDIDATE_ENV)
    if anchor is not None:
        return _verify_release_candidate(plugin_root, anchor, fail_on_mismatch=fail_on_mismatch, quiet=quiet)

    # Dev escape hatch: the owner-sanctioned skip variable (development of CPV
    # itself). It ALWAYS prints a warning and writes an audit line; that is the
    # trail. No setting may redirect or disable the audit log, or it would
    # erase the trail.
    # Issue #255: the PYTEST_CURRENT_TEST auto-skip that used to sit here is
    # GONE. It was an environment variable anyone can set, i.e. a second,
    # unsanctioned bypass. The test suite sets the sanctioned skip variable
    # for its own process tree instead (tests/conftest.py), and in-process
    # tests that need a bypass monkeypatch this module.
    if _read_skip_env_var():
        _audit("skip-variable-honoured", root=str(plugin_root), skip_variable=True)
        print(
            "[CPV integrity] WARNING: integrity check SKIPPED by PLUGIN_SKIP_GITHUB_INTEGRITY (or its legacy name); "
            f"this run is unverified and was logged to {_AUDIT_LOG}.",
            file=sys.stderr,
        )
        _VERIFIED_THIS_PROCESS = True
        return True

    # Issue #255: fail CLOSED. Every case below used to print a warning and
    # return True ("the user may be offline"), so an unreadable version, an
    # unreachable or deleted tag manifest, or a malformed one all PASSED.
    # Owner policy: "refuse to run if not validated by hash". Each case now
    # refuses through `_refuse` (printed even when quiet, audited) and names
    # its own cause plus the sanctioned dev skip.
    dev_hint = (
        "if you are developing CPV itself (an unreleased version has no tag manifest yet), "
        "set PLUGIN_SKIP_GITHUB_INTEGRITY=1 for the run; the skip is logged"
    )
    audit_ctx: dict[str, object] = {"mode": "plugin", "root": str(plugin_root)}
    version = _read_local_plugin_version(plugin_root)
    if version is None or not _PLUGIN_VERSION_RE.fullmatch(version):
        return _refuse(
            [
                f"the plugin version could not be read from {plugin_root / '.claude-plugin' / 'plugin.json'} "
                f"(missing, unreadable, or not a safe version string: {version!r}); "
                "no tag manifest can be chosen without it",
                dev_hint,
            ],
            fail_on_mismatch=fail_on_mismatch,
            audit=audit_ctx,
        )
    audit_ctx["version"] = version
    user_hint = (
        f"if you are a normal user, run once with network access so the manifest of tag v{version} "
        f"is cached at {_cache_path_for_version(version)}; offline runs then verify from that cache"
    )
    manifest = _fetch_github_manifest(version)
    if manifest is None:
        return _refuse(
            [
                f"no hash manifest for tag v{version} could be fetched "
                f"({REPO_RAW_TAG_URL.format(version=version)}) and no cached copy of that tag "
                f"exists at {_cache_path_for_version(version)}",
                user_hint,
                dev_hint,
            ],
            fail_on_mismatch=fail_on_mismatch,
            audit=audit_ctx,
        )

    # Forward-compat with v2 schema: v1 uses `files`, v2 uses `hashed_files`.
    # The v2.51.0 reader handles BOTH so a v2.53.0 schema-v2 manifest is
    # readable by this v2.51.0 module without error.
    # A non-dict manifest (a JSON list, a string, ...) is malformed too: refuse, never AttributeError.
    files = (manifest.get("hashed_files") or manifest.get("files")) if isinstance(manifest, dict) else None
    # Issue #255: an empty or missing table used to verify 0 files and pass, and
    # a non-string path or hash was skipped. Both mean the manifest is malformed.
    bad_entries = (
        [repr(k) for k, v in files.items() if not isinstance(k, str) or not isinstance(v, str)]
        if isinstance(files, dict)
        else []
    )
    if not isinstance(files, dict) or not files or bad_entries:
        detail = f"; non-string entries: {', '.join(bad_entries[:5])}" if bad_entries else ""
        return _refuse(
            [
                f"the v{version} hash manifest is malformed or empty "
                f"(expected {{'files'|'hashed_files': {{path: hash}}}}){detail}",
                user_hint,
                dev_hint,
            ],
            fail_on_mismatch=fail_on_mismatch,
            audit=audit_ctx,
        )

    mismatches: list[tuple[str, str, str]] = []
    checked = 0
    for rel_path, expected in files.items():
        if not isinstance(rel_path, str) or not isinstance(expected, str):
            continue
        local = plugin_root / rel_path
        if not local.is_file():
            # File deleted locally but present in canonical manifest.
            # Could be a stale manifest (file removed in newer commit)
            # or a deletion attack. We treat it as missing and report.
            mismatches.append((rel_path, expected, "<missing>"))
            continue
        actual = _sha256_of_file(local)
        expected_hex = expected.split(":", 1)[-1] if expected.startswith("sha256:") else expected
        if actual is None:
            # Issue #255: an unreadable file used to be skipped silently (a
            # chmod 000 hid any content). It is a mismatch, as on the anchor path.
            mismatches.append((rel_path, expected_hex, "<unreadable>"))
            continue
        checked += 1
        if actual != expected_hex:
            mismatches.append((rel_path, expected_hex, actual))

    # Bidirectional check (TRDD-b8c6d04f change 3): an ADDED shipped file —
    # present locally but absent from the canonical manifest — is an
    # inoculation vector the manifest→local loop above can never see.
    try:
        added_files = _detect_added_files(plugin_root, files)
    except _AddedFilesError as exc:
        # Issue #255: an enumeration failure refuses; it is never "no added files".
        return _refuse([str(exc)], fail_on_mismatch=fail_on_mismatch, audit=audit_ctx)
    for added_rel in added_files:
        mismatches.append((added_rel, "<not-in-manifest>", "<added>"))

    if mismatches:
        _audit("github-mismatch", root=str(plugin_root), version=version, files=[m[0] for m in mismatches[:50]])
        print(
            "\n" + "=" * 70 + "\n"
            "[CPV integrity] CRITICAL: integrity manifest mismatch\n" + "=" * 70 + "\n"
            f"The following {len(mismatches)} CPV-internal file(s) differ from, "
            "are missing from, or were added beyond the canonical manifest "
            "published on GitHub:\n",
            file=sys.stderr,
        )
        for rel_path, expected_hex, actual in mismatches[:50]:
            if actual == "<missing>":
                print(f"  - {rel_path}  (deleted locally)", file=sys.stderr)
            elif actual == "<unreadable>":
                print(f"  - {rel_path}  (unreadable — cannot be hashed)", file=sys.stderr)
            elif actual == "<added>":
                print(
                    f"  - {rel_path}  (present locally but NOT in the canonical manifest — added/inoculated file)",
                    file=sys.stderr,
                )
            else:
                print(
                    f"  - {rel_path}\n"
                    f"      expected: sha256:{expected_hex[:16]}…\n"
                    f"      actual:   sha256:{actual[:16]}…",
                    file=sys.stderr,
                )
        if len(mismatches) > 50:
            print(f"  …and {len(mismatches) - 50} more", file=sys.stderr)

        # Issue #18: distinguish three drift scenarios + offer the
        # known-clean-version recovery path explicitly.
        print(
            "\nThree scenarios produce this error — distinguish them before acting:\n"
            "\n"
            "  1. RELEASE-SHIPPED DRIFT (most common on a fresh install).\n"
            "     The CPV release pipeline forgot to refresh the manifest before\n"
            "     tagging this version. Nothing on your end is wrong. Workaround:\n"
            "     run an OLDER cached version that does match its manifest:\n",
            file=sys.stderr,
        )
        # Auto-discover sibling cached versions and print exact commands.
        # Only verified real installs qualify (see _discover_sibling_cached_versions).
        siblings = _discover_sibling_cached_versions(plugin_root)
        current_version = _read_local_plugin_version(plugin_root) or "?"
        if siblings:
            print(
                f"     You have these other cached versions next to v{current_version}:",
                file=sys.stderr,
            )
            for sib in siblings[:5]:
                sib_launcher = sib / "scripts" / "remote_validation.py"
                print(
                    f'       python3 "{sib_launcher}" <subcommand> <args>',
                    file=sys.stderr,
                )
        else:
            print(
                "     (no sibling cached versions found — you only have this one)",
                file=sys.stderr,
            )

        print(
            "\n  2. LEGITIMATE LOCAL MODIFICATIONS (CPV development / fork).\n"
            "     If YOU edited any of the listed files (working on a fork, debug\n"
            "     instrumentation, etc.), set the bypass env var:\n"
            "       export PLUGIN_SKIP_GITHUB_INTEGRITY=1\n"
            "\n"
            "  3. TAMPERING (rare but possible).\n"
            "     If you didn't modify anything AND the listed files include the\n"
            "     security validator (validate_security.py, validate_plugin.py,\n"
            "     _plugin_verify_hashes.py itself), do NOT trust this install. Reinstall:\n"
            "       rm -rf ~/.claude/plugins/cache/<marketplace>/claude-plugins-validation/\n"
            "       claude plugin update claude-plugins-validation@<marketplace>\n"
            "\n"
            "Tracking: https://github.com/Emasoft/claude-plugins-validation/issues/18\n" + "=" * 70 + "\n",
            file=sys.stderr,
        )

        if fail_on_mismatch:
            sys.exit(2)
        return False

    if not quiet:
        print(
            f"[CPV integrity] OK — {checked} CPV files verified against the GitHub canonical manifest.",
            file=sys.stderr,
        )
    _VERIFIED_THIS_PROCESS = True
    return True


def fetch_canonical_manifest(version: str | None) -> dict[str, object] | None:
    """Public-facing fetcher used by the self-scan skip logic.

    Returns the canonical hash manifest for the given version from its own
    tag (new filename, then the legacy filename), then the cache of that same
    tag. There is no branch fallback (issue #255). Returns None on total
    failure (no version, no network, no cache, malformed response); the
    caller then scans every file, i.e. it fails toward flagging.

    Used by validate_security.py when the target plugin claims to be CPV
    but is NOT the running CPV. The local manifest of the target cannot
    be trusted (could be spoofed); only the GitHub-tag-anchored manifest
    can confirm whether a file is the canonical CPV file.
    """
    return _fetch_github_manifest(version)


def main() -> int:
    """CLI entry point. Run `python _plugin_verify_hashes.py [<plugin_root>]`."""
    plugin_root: Path | None = None
    if len(sys.argv) > 1:
        plugin_root = Path(sys.argv[1]).resolve()
    ok = verify_self_integrity(plugin_root, fail_on_mismatch=False, quiet=False)
    return 0 if ok else 2


if __name__ == "__main__":
    # lane-534 / TRDD-HD4ANIV5: this entry point does not import cpv_validation_common before it starts programs,
    # so CPV own PATH is narrowed first (no empty/relative entries, no Claude Code plugin folders); every child
    # inherits the narrowed PATH.
    from cpv_validation_common import harden_process_path

    harden_process_path()

    sys.exit(main())
