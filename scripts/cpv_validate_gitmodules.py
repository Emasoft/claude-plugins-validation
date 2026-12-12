#!/usr/bin/env python3
"""TRDD-793ac32a — `.gitmodules` URL allowlist validator.

PSS (perfect-skill-suggester) demonstrated the submodule pattern that
TRDD-793ac32a originally adopted: dev-only artefacts in a git submodule.
The pattern was believed to save megabytes per install AND to keep the
submodule URL off end-user machines — but BOTH halves are now known to
be FALSE. Claude Code recursively fetches submodule CONTENT on install
(verified empirically on PSS 3.10.8 — the installed `rust/` submodule
shipped its full source tree). So the submodule's URL IS resolved and
its content IS cloned onto every user's machine at install time. This
module's URL allowlist therefore protects the END USER too, not only
the dev/CI supply chain — a tampered `.gitmodules` URL would otherwise
be cloned onto every installer's machine (issue #175). The core defence
against `.gitmodules` URL tampering is unchanged; only its rationale is
corrected here.

Attack surface (per TRDD-793ac32a §2.2, corrected for Claude Code's
actual install-time submodule recursion):
    1. End user — AT RISK. Claude Code recurses submodules at install
       time, so a tampered URL is resolved and its content cloned onto
       the user's machine. The allowlist below is the end-user's guard.
    2. Developer — HIGH risk. `git submodule update --init` clones from
       whatever URL `.gitmodules` declares, with no built-in allowlist.
    3. CI runner — HIGH risk. `actions/checkout@v6` with
       `submodules: recursive` clones from arbitrary URLs at build time.

This module provides the allowlist + URL-shape validation that closes
the (2) and (3) attack vectors. It is invoked by:
  * `scripts/validate_plugin.py` (publish-time check, blocks releases
    with non-allowlisted submodule URLs)
  * `git-hooks/pre-push` (pre-push gate, refuses to push if
    `.gitmodules` introduces a new non-allowlisted URL)

Exit codes (CLI mode):
    0 — `.gitmodules` is absent OR every URL passes validation
    1 — at least one URL was rejected; details printed to stderr

Public API:
    `validate_gitmodules(plugin_root)` returns
        list[GitmodulesFinding]
    `parse_gitmodules_urls(plugin_root)` returns
        list[tuple[submodule_name, url, path]]

Per TRDD-793ac32a §9 risk #1: submodule URL injection is the #1
CRITICAL risk for the strip-dev-parts feature. Skipping this validator
is FORBIDDEN — `cpv strip-dev-parts` refuses to operate without it.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from cpv_validation_common import _git_run, git_is_distrusted, git_proves_tree

# ── Constants ──────────────────────────────────────────────────────────────────

# Schemes the validator accepts. SSH is allowed because some legitimate
# org workflows use deploy keys for private submodules. Anything else
# (file://, ftp://, http://) is rejected.
_ALLOWED_SCHEMES: frozenset[str] = frozenset({"https", "git+ssh", "ssh"})

# RFC3986-style userinfo (`user@host` / `user:secret@host`). Embedded
# credentials in URLs are an exfiltration vector and a credential-leak trap
# when the URL leaks to logs. This regex CAPTURES the userinfo segment so the
# shape check can distinguish the one legitimate, secret-free case — the
# canonical password-less SSH login user `git` (`ssh://git@host/…`, used by
# GitHub/GitLab/Bitbucket) — from a real credential or an arbitrary
# exfiltration user. Anything with a password (`user:secret@`) or a username
# other than `git` is still rejected.
_USERINFO_CAPTURE_RE = re.compile(r"://([^/@]+)@")
# SCP-shaped SSH (`user@host:owner/repo.git`) carries its userinfo with NO
# `://`, so _USERINFO_CAPTURE_RE above (which anchors on `://`) misses it
# entirely — that let a non-`git` SCP user (e.g. `attacker@github.com:…`)
# slip past the userinfo guard while the `ssh://attacker@…` form was
# correctly rejected. Git treats a URL as SCP-shaped when a `:` appears
# before the first `/`; capture the user segment before that `@host:`.
_SCP_USERINFO_CAPTURE_RE = re.compile(r"^([^/@:]+)@[^/]+:")
# The only userinfo permitted: the literal, secret-free git SSH user.
_ALLOWED_SSH_USER: str = "git"

# Path-traversal markers. Rejected outright — `..` in a URL path
# component opens up host-substitution attacks via misparsing.
_PATH_TRAVERSAL_RE = re.compile(r"\.\.")

# Embedded backslash or newline. Rejected outright — these don't
# legitimately appear in URLs, and their presence usually signals
# deliberate parser confusion.
_FORBIDDEN_CHARS_RE = re.compile(r"[\\\n\r]")

# The submodule-URL allowlist. Rule: SAME OWNER as the parent repo, or a URL
# matching an entry of CPV_SUBMODULE_URL_ALLOWLIST below. The list is defined
# HERE, inside CPV, and is empty: a universal validator carries no personal/vendor
# carve-out (a hardcoded owner would let ANY third-party plugin allowlist that
# owner's submodule URLs, a supply-chain hole), and since task G (issue #237) the
# scanned plugin cannot extend it or switch it off either. Per TRDD-793ac32a
# §2.2, hardened: the former `OR Emasoft` transitional carve-out was removed as a
# universal-validator leak (issue #175 follow-up).
CPV_SUBMODULE_URL_ALLOWLIST: tuple[str, ...] = ()


# ── Data classes ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class GitmodulesFinding:
    """A finding from validating a single `.gitmodules` URL.

    Severity is one of `WARNING` (recoverable / advisory) or `CRITICAL`
    (publish-blocking).
    """

    severity: str
    code: str
    submodule_name: str
    url: str
    path: str
    message: str


class GitmodulesUnreadable(RuntimeError):
    """git could not parse `.gitmodules` (or could not start), so its submodule URLs are unknown."""


# ── Internal helpers ───────────────────────────────────────────────────────────


def _unverified_pin_severity(plugin_root: Path) -> str:
    """Severity of STRIP-G016 (a recorded SHA pin git could not read).

    WHY (TRDD-HD4ANIV5, coordinator order: never soften a finding): CRITICAL whenever the tree carries a `.git`
    here or in a folder above it, trusted or not. A distrusted archive `.git` is not read at all, and a broken
    one fails to read, but in both cases the pin was declared against a repository and is now unverified; a
    mismatched pin there must not drop from blocking to advisory. Only a tree with no `.git` anywhere above it
    gets WARNING: there the pin can never be checked, and the old code reported nothing. Decided on the file
    system, never by asking git, because a malformed config makes git fail exactly where it matters.
    """
    if git_is_distrusted(plugin_root):
        return "CRITICAL"
    try:
        start = plugin_root.resolve()
    except (OSError, RuntimeError):
        return "CRITICAL"
    for folder in (start, *start.parents):
        if os.path.lexists(folder / ".git"):
            return "CRITICAL"
    return "WARNING"


def _read_remote_owner(plugin_root: Path) -> str | None:
    """Return the owner of `git config remote.origin.url` (or None).

    Used to compute the same-owner allowlist rule (the only rule besides the
    CPV-defined CPV_SUBMODULE_URL_ALLOWLIST).
    """
    # WHY (TRDD-AQDK6633 rule, lane-534 reader gates): a .git with no commit or no tracked file proves nothing and
    # is read like no git. Without this gate `git init` plus a chosen remote.origin.url made every submodule URL of
    # that owner "same owner", which dropped the CRITICAL STRIP-G013 that a tree with no git keeps (owner None).
    if git_proves_tree(plugin_root) is None:
        return None
    # WHY the hardened helper (TRDD-HD4ANIV5): this reads the config of the plugin under
    # validation, whose .git can come from an archive or a local folder. Every git call on
    # that tree goes through `_git_run` (inherited GIT_* dropped, fsmonitor and pager off),
    # never a bare subprocess call.
    result = _git_run(str(plugin_root), "config", "--get", "remote.origin.url", timeout=10)
    if result is None or result.returncode != 0:
        return None
    url = result.stdout.decode("utf-8", "surrogateescape").strip().rstrip("/")
    if url.endswith(".git"):
        url = url[:-4]
    m = re.search(r"[:/]([^:/\s]+)/[^/\s]+$", url)
    return m.group(1) if m else None


# Task G (issue #237, owner policy "url allowlist must also be not configurable
# by the user"): these strip keys used to let the scanned plugin widen or switch
# off the submodule-URL allowlist. They are dropped on read, so nothing in this
# module can honor them; validate_plugin warns about each one present.
_INERT_STRIP_KEYS: frozenset[str] = frozenset({"allowed_submodule_urls", "require_url_allowlist"})


def _read_strip_block(plugin_root: Path) -> dict[str, object]:
    """Return the `cpv.strip` block from plugin.json (or {}), minus the inert keys."""
    pj = plugin_root / ".claude-plugin" / "plugin.json"
    if not pj.is_file():
        return {}
    try:
        data = json.loads(pj.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    cpv_block = data.get("cpv") if isinstance(data, dict) else None
    if not isinstance(cpv_block, dict):
        return {}
    strip = cpv_block.get("strip")
    if not isinstance(strip, dict):
        return {}
    return {k: v for k, v in strip.items() if k not in _INERT_STRIP_KEYS}


def _scheme_of(url: str) -> str | None:
    """Return the lowercased scheme of `url` (without `://`), or None."""
    m = re.match(r"^([a-zA-Z][a-zA-Z0-9+\-.]*)://", url)
    if m:
        return m.group(1).lower()
    # Special-case SCP-shaped SSH (`git@github.com:owner/repo.git`).
    if re.match(r"^[a-zA-Z0-9_.-]+@[^:]+:", url):
        return "ssh"
    return None


def _owner_of(url: str) -> str | None:
    """Extract the owner segment from a GitHub-shaped URL.

    Recognises:
      * `https://github.com/<owner>/<repo>(.git)?`
      * `git@github.com:<owner>/<repo>(.git)?`
      * `ssh://git@github.com/<owner>/<repo>(.git)?`
    Returns None for any other shape.
    """
    # SCP-style SSH: git@github.com:owner/repo.git
    m = re.match(r"^[a-zA-Z0-9_.-]+@github\.com:([^/]+)/", url)
    if m:
        return m.group(1)
    # https or ssh URL
    m = re.match(r"^[a-z+]+://(?:[^/]+@)?github\.com/([^/]+)/", url)
    if m:
        return m.group(1)
    return None


def _matches_allowlist(url: str, allowlist: list[str]) -> bool:
    """Return True if `url` matches any glob entry in `allowlist`.

    Glob semantics: `*` matches any character except `/`; `?` matches
    one. Implemented via fnmatch (POSIX shell glob).
    """
    return any(fnmatch.fnmatchcase(url, pat) for pat in allowlist)


def _validate_url_shape(url: str) -> tuple[bool, str]:
    """Return (is_valid, reason). reason is empty when valid."""
    if not url:
        return False, "URL is empty"
    if _FORBIDDEN_CHARS_RE.search(url):
        return False, "URL contains backslash or newline"
    # Userinfo guard for BOTH URL forms:
    #   * scheme form  `ssh://user@host/…`        → _USERINFO_CAPTURE_RE
    #   * SCP form     `user@host:owner/repo.git` → _SCP_USERINFO_CAPTURE_RE
    # The SCP form has no password slot (`:` separates host from path, not
    # user from secret), so only the username is checkable there; the scheme
    # form can also embed a password (`user:secret@`), which is rejected.
    userinfo_match = _USERINFO_CAPTURE_RE.search(url) or _SCP_USERINFO_CAPTURE_RE.search(url)
    if userinfo_match is not None:
        userinfo = userinfo_match.group(1)
        # The canonical SSH URL form is `ssh://git@host/…`; `git` is a fixed,
        # password-less login user — NOT a credential. A `:` means a password
        # or token is embedded; any other username is an exfiltration vector.
        if ":" in userinfo or userinfo != _ALLOWED_SSH_USER:
            return False, (
                "URL contains embedded user info (`user@host`) — credentials "
                "in URLs are forbidden (exfiltration / credential-leak risk). "
                f"Only the secret-free SSH user `{_ALLOWED_SSH_USER}@` is permitted."
            )
    if _PATH_TRAVERSAL_RE.search(url):
        return False, "URL contains path-traversal `..`"
    scheme = _scheme_of(url)
    if scheme is None:
        return False, "URL has no recognised scheme"
    if scheme not in _ALLOWED_SCHEMES:
        return False, (f"URL scheme `{scheme}` is not allowed (only {sorted(_ALLOWED_SCHEMES)} permitted)")
    return True, ""


# ── Public API ────────────────────────────────────────────────────────────────


def parse_gitmodules_urls(
    plugin_root: Path,
) -> list[tuple[str, str, str]]:
    """Return [(submodule_name, url, path)] for every entry in
    `<plugin_root>/.gitmodules`.

    Uses `git config --file .gitmodules --get-regexp` so the parsing is
    100% git-compatible (no homegrown INI parser). Returns an empty list
    if `.gitmodules` is absent or declares no submodule URL; raises
    GitmodulesUnreadable when git cannot parse it or cannot be started.
    """
    gm = plugin_root / ".gitmodules"
    if not gm.is_file():
        return []
    # WHY the hardened helper (TRDD-HD4ANIV5): every git call CPV makes goes through `_git_run`
    # (inherited GIT_* dropped, fsmonitor and pager off).
    # WHY a fresh empty cwd, NOT the plugin: `.gitmodules` is read as a plain file, so git needs no
    # repository here. With `-C <plugin_root>` git first parses the target's own .git/config, and a
    # malformed one (attacker-written in an archive) made it exit 128 (measured, git 2.56.1); that
    # read as "no .gitmodules" and dropped every submodule finding (fail-open).
    gm_abs = str(gm.resolve())
    with tempfile.TemporaryDirectory(prefix="cpv-gitmodules-") as neutral:
        # WHY tree=plugin_root (lane-534): the cwd is a neutral temp dir, so the plugin must be named for _git_run
        # to refuse a git (or PATH entry) inside it.
        urls_result = _git_run(
            neutral, "config", "--file", gm_abs, "--get-regexp", r"^submodule\..*\.url$", timeout=10, tree=plugin_root
        )
        paths_result = _git_run(
            neutral, "config", "--file", gm_abs, "--get-regexp", r"^submodule\..*\.path$", timeout=10, tree=plugin_root
        )
    # WHY (TRDD-HD4ANIV5, measured git 2.56.1): `config --file F --get-regexp` exits 0 with matches, 1 when no key
    # matches (also an empty file), and 128 when F is malformed ("fatal: bad config line N"). Only exit 1 means
    # "no submodules". A malformed file, any other exit, or git not starting raises GitmodulesUnreadable, which
    # validate_gitmodules reports as STRIP-G017: returning [] here dropped every submodule finding (fail-open).
    if urls_result is None or paths_result is None:
        raise GitmodulesUnreadable("git could not be started to parse it")
    for result in (urls_result, paths_result):
        if result.returncode not in (0, 1):
            detail = result.stderr.decode("utf-8", "surrogateescape").strip()
            raise GitmodulesUnreadable(f"git exited {result.returncode}: {detail}")
    if urls_result.returncode == 1:
        return []
    urls_out = urls_result.stdout.decode("utf-8", "surrogateescape")
    paths_out = paths_result.stdout.decode("utf-8", "surrogateescape")
    name_to_url: dict[str, str] = {}
    name_to_path: dict[str, str] = {}
    for line in urls_out.splitlines():
        # Format: `submodule.<name>.url <url>`
        m = re.match(r"^submodule\.(.+)\.url\s+(.+)$", line)
        if m:
            name_to_url[m.group(1)] = m.group(2)
    for line in paths_out.splitlines():
        m = re.match(r"^submodule\.(.+)\.path\s+(.+)$", line)
        if m:
            name_to_path[m.group(1)] = m.group(2)
    return [(name, url, name_to_path.get(name, "")) for name, url in sorted(name_to_url.items())]


def validate_gitmodules(plugin_root: Path) -> list[GitmodulesFinding]:
    """Validate every URL in `<plugin_root>/.gitmodules` against the
    allowlist + shape rules. Returns a list of findings (empty if clean).

    Order of checks per URL:
      1. URL shape — scheme, characters, traversal, userinfo (CRITICAL)
      2. Allowlist match — same owner as the parent repo, or a URL in the
         CPV-defined ``CPV_SUBMODULE_URL_ALLOWLIST`` (CRITICAL otherwise).
         Task G (issue #237): the plugin can no longer widen this list
         (`cpv.strip.allowed_submodule_urls`) or switch it off
         (`cpv.strip.require_url_allowlist=false`); both keys are ignored
         and warned about by validate_plugin (warn_inert_cpv_keys).
      3. SHA pin match — if `cpv.strip.extract[].submodule_commit_sha`
         is provided, the actual git-tree-tracked SHA must match
         (CRITICAL on mismatch)

    The function does not enforce ANY rule when `.gitmodules` is absent.
    """
    findings: list[GitmodulesFinding] = []
    try:
        entries = parse_gitmodules_urls(plugin_root)
    except GitmodulesUnreadable as exc:
        # WHY (TRDD-HD4ANIV5): an unparseable .gitmodules used to read as "no submodules", which dropped every
        # URL finding below. git itself (and Claude Code, which runs it) decides what the file declares, so a
        # file git cannot parse is refused, not trusted.
        return [
            GitmodulesFinding(
                severity="CRITICAL",
                code="STRIP-G017",
                submodule_name="",
                url="",
                path=".gitmodules",
                message=f".gitmodules could not be read, so no submodule URL could be checked: {exc}",
            )
        ]
    if not entries:
        return findings

    strip = _read_strip_block(plugin_root)

    # Default rule: same owner as the parent repo only. Computed lazily
    # because reading `git config remote.origin.url` is one fork.
    parent_owner: str | None = None
    parent_owner_loaded: bool = False

    extract_entries = strip.get("extract", [])
    sha_pins: dict[str, str] = {}
    if isinstance(extract_entries, list):
        for entry in extract_entries:
            if not isinstance(entry, dict):
                continue
            path = entry.get("submodule_path") or entry.get("src")
            sha = entry.get("submodule_commit_sha")
            if isinstance(path, str) and isinstance(sha, str):
                sha_pins[path.rstrip("/")] = sha

    for name, url, path in entries:
        # 1. URL-shape check.
        ok, reason = _validate_url_shape(url)
        if not ok:
            findings.append(
                GitmodulesFinding(
                    severity="CRITICAL",
                    code="STRIP-G010",
                    submodule_name=name,
                    url=url,
                    path=path,
                    message=f"Submodule URL '{url}' rejected: {reason}",
                )
            )
            continue

        # 2. Allowlist match: the CPV-defined list, else same owner only.
        if not _matches_allowlist(url, list(CPV_SUBMODULE_URL_ALLOWLIST)):
            if not parent_owner_loaded:
                parent_owner = _read_remote_owner(plugin_root)
                parent_owner_loaded = True
            url_owner = _owner_of(url)
            if url_owner is None:
                findings.append(
                    GitmodulesFinding(
                        severity="CRITICAL",
                        code="STRIP-G012",
                        submodule_name=name,
                        url=url,
                        path=path,
                        message=(
                            f"Submodule URL '{url}' is not GitHub-shaped; the "
                            "allowlist rule (same owner as the parent repo) cannot "
                            "evaluate it. CPV allows no plugin-declared exception."
                        ),
                    )
                )
                continue
            if url_owner != parent_owner:
                findings.append(
                    GitmodulesFinding(
                        severity="CRITICAL",
                        code="STRIP-G013",
                        submodule_name=name,
                        url=url,
                        path=path,
                        message=(
                            f"Submodule URL '{url}' owner '{url_owner}' is not the "
                            f"parent repo owner ('{parent_owner}'). Cross-owner submodules "
                            f"are rejected; CPV allows no plugin-declared exception."
                        ),
                    )
                )
                continue

        # 3. SHA-pin verification (best-effort; needs git in working repo).
        pinned_sha = sha_pins.get(path.rstrip("/"))
        if pinned_sha is not None:
            # WHY the hardened helper (TRDD-HD4ANIV5): this runs git on the plugin under validation.
            tree_result = _git_run(str(plugin_root), "ls-tree", "HEAD", path, timeout=10)
            actual_sha = ""
            if tree_result is not None and tree_result.returncode == 0:
                # ls-tree format: `<mode> <type> <sha>\t<path>`
                m = re.search(r"\s([0-9a-f]{40})\s", tree_result.stdout.decode("utf-8", "surrogateescape"))
                if m:
                    actual_sha = m.group(1)
            if not actual_sha:
                # WHY (TRDD-HD4ANIV5): a pin that cannot be read was skipped in silence, and whoever writes the
                # tree controls every way to make it unreadable: a malformed .git/config, a tree object missing
                # from a "partial clone" (lazy fetch is refused, so ls-tree fails), a path the tree lacks, or an
                # archive whose .git is not read at all (distrusted). An unverified pin is now a finding.
                findings.append(
                    GitmodulesFinding(
                        severity=_unverified_pin_severity(plugin_root),
                        code="STRIP-G016",
                        submodule_name=name,
                        url=url,
                        path=path,
                        message=(
                            f"Submodule '{path}' has a recorded `cpv.strip.extract[].submodule_commit_sha` "
                            f"({pinned_sha[:12]}…) that CPV could not verify: git gave no commit SHA for "
                            f"that path (no readable repository, an unreadable or distrusted .git, or the "
                            f"path is not a submodule in HEAD). Commit the submodule pointer in a readable "
                            f"repository, or remove the recorded SHA."
                        ),
                    )
                )
            elif not actual_sha.startswith(pinned_sha[: len(actual_sha)]):
                findings.append(
                    GitmodulesFinding(
                        severity="CRITICAL",
                        code="STRIP-G015",
                        submodule_name=name,
                        url=url,
                        path=path,
                        message=(
                            f"Submodule '{path}' index SHA ({actual_sha[:12]}…) "
                            f"does not match recorded "
                            f"`cpv.strip.extract[].submodule_commit_sha` "
                            f"({pinned_sha[:12]}…). Either revert the submodule "
                            f"pointer change, or update the recorded SHA in "
                            f"plugin.json — and have a reviewer approve both."
                        ),
                    )
                )
    return findings


def main(argv: list[str] | None = None) -> int:
    """CLI entry point. `python cpv_validate_gitmodules.py [<plugin_root>]`."""
    args = argv if argv is not None else sys.argv[1:]
    plugin_root = Path(args[0]).resolve() if args else Path.cwd().resolve()
    if not plugin_root.is_dir():
        print(f"ERROR: plugin root not found: {plugin_root}", file=sys.stderr)
        return 1
    findings = validate_gitmodules(plugin_root)
    if not findings:
        print(f"OK: .gitmodules in {plugin_root} passed allowlist validation.")
        return 0
    rc = 0
    for f in findings:
        print(
            f"[{f.severity}] [{f.code}] submodule={f.submodule_name!r} path={f.path!r} url={f.url!r}",
            file=sys.stderr,
        )
        print(f"  {f.message}", file=sys.stderr)
        if f.severity == "CRITICAL":
            rc = 1
    return rc


if __name__ == "__main__":
    sys.exit(main())
