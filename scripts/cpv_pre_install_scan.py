#!/usr/bin/env python3
"""Pre-install security scanner for skills, plugins, and marketplaces.

WHAT IT DOES
============
Scans an untrusted skill / plugin / marketplace BEFORE it gets installed
into ``~/.claude/plugins/cache/``. The scanner uses a sandboxed
``tempfile.mkdtemp()`` work directory, runs the full CPV security
pipeline (including the MANDATORY native skillaudit Check 27 — 50
rules / 489 patterns of credential theft / data exfiltration / prompt
injection / supply-chain / crypto theft / etc.), and reports
findings.

WHY
===
Prevention is cheaper than cure. Once a plugin lands in
``~/.claude/plugins/cache/`` and the user reloads Claude Code, any
``preinstall`` / ``postinstall`` / hook script ships immediately. The
pre-install scan refuses to forward a target with CRITICAL findings to
the actual installer.

TARGETS
=======
* Local path: ``cpv-pre-install-scan /path/to/plugin``
* GitHub URL: ``cpv-pre-install-scan https://github.com/owner/repo``
* owner/repo slug: ``cpv-pre-install-scan owner/repo``
* GitHub tag / release URL: ``cpv-pre-install-scan https://github.com/owner/repo/releases/tag/v1.2.3``
* Single SKILL.md URL: ``cpv-pre-install-scan https://example.com/SKILL.md``
* Local tarball / zip: ``cpv-pre-install-scan plugin.tar.gz``

GUARANTEES
==========
* Sandboxed work dir: ``${TMPDIR}/cpv-preinstall-<uuid>/`` — never
  writes to ``~/.claude/plugins/cache/``.
* No code from the target is executed: the scanner uses static
  pattern matching only (no ``python <target>``, no ``npm install``,
  no shell execution of plugin scripts).
* No network calls during the scan itself — only ``git clone`` /
  ``curl`` to fetch the target. The scanner uses CPV's existing
  in-process Python validators thereafter.
* On exit, the sandbox is deleted (the path is reported only as
  PASSED — the user never needs to clean it up manually).
* Iron rule: the skillaudit MANDATORY scanner ALWAYS runs. No env
  var bypass, no ``--skip-skillaudit`` flag.

EXIT CODES
==========
0 — completed scan (zero CRITICAL, zero MAJOR; no blocking findings)
1 — findings (CRITICAL or MAJOR present; do NOT install)
2 — usage error (bad arguments, fetch failure, etc.)

Per CPV's pipeline convention.
"""

from __future__ import annotations

import argparse
import errno
import json
import os
import posixpath
import re
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
import unicodedata
import zipfile
from collections.abc import Callable
from pathlib import Path, PureWindowsPath
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent

# #230 follow-up: how many lines from EACH END of a failed sub-invocation's
# stderr to show in the human-readable report (head+tail, never tail-only —
# the real error can be at either end depending on the failing tool).
_STDERR_HEAD_TAIL_LINES = 10

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def _is_url(s: str) -> bool:
    return bool(re.match(r"^https?://", s, re.IGNORECASE))


def _is_owner_repo(s: str) -> bool:
    return bool(re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", s)) and "/" in s and " " not in s


# Git forges whose repo URLs must be CLONED rather than curl-downloaded. A
# forge missing from this tuple is not merely unsupported: its URL falls
# through to _curl_download and the repo is fetched as a single FILE, which
# then scans as an unrecognised blob instead of a plugin. GitLab was in that
# state until it was added here.
_GIT_FORGES: tuple[str, ...] = ("github.com", "gitlab.com")


def _forge_of(url: str) -> str | None:
    """Return the forge host this URL belongs to, or None."""
    if not _is_url(url):
        return None
    lowered = url.lower()
    return next((host for host in _GIT_FORGES if f"{host}/" in lowered), None)


def _is_forge_url(url: str) -> bool:
    return _forge_of(url) is not None


def _normalize_github_url(spec: str) -> str:
    """Turn 'owner/repo' or a forge repo URL into a clone URL.

    Bare ``owner/repo`` stays GitHub-defaulted — it is ambiguous across forges
    and GitHub is the established meaning for that shorthand. A GitLab repo
    must be given as a full URL.
    """
    if _is_owner_repo(spec):
        return f"https://github.com/{spec}.git"
    host = _forge_of(spec)
    if host is None:
        return spec

    m = re.match(rf"^https?://{re.escape(host)}/(.+?)/?$", spec, re.IGNORECASE)
    if not m:
        return spec
    path = m.group(1)

    # The two forges need DIFFERENT parsing and a single regex gets one wrong.
    # GitHub: repo is always segment 2; anything after is a web view
    # (/tree/main/...). GitLab: namespaces nest arbitrarily deep
    # (group/sub/sub2/repo), and its web views are marked by a `/-/` segment —
    # so the repo is the LAST segment before `/-/`, not the second one.
    # Parsing GitLab with GitHub's rule turns group/sub/repo into group/sub.
    if host == "gitlab.com":
        path = path.split("/-/", 1)[0]
        segments = [s for s in path.split("/") if s]
        if len(segments) < 2:
            return spec
        segments[-1] = segments[-1].removesuffix(".git")
        return f"https://{host}/{'/'.join(segments)}.git"

    segments = [s for s in path.split("/") if s]
    if len(segments) < 2:
        return spec
    owner, repo = segments[0], segments[1].removesuffix(".git")
    return f"https://{host}/{owner}/{repo}.git"


def _safe_text(s: str, limit: int) -> str:
    """Make attacker-controlled text safe to print: escape control characters, cap the length.

    WHY (TRDD-TMCJWQGK): link names, link targets and exception texts come from the untrusted
    target. Raw, they can carry ANSI/OSC escape sequences that rewrite the terminal, or text
    aimed at the model reading the output. Every C0 control character, DEL and every C1 control
    character becomes a ``\\xNN`` escape. Every format or line/paragraph-separator character
    (Unicode category Cf, Zl, Zp: bidi overrides such as U+202E, zero-width characters, U+2028,
    U+2029 - the Trojan-Source set) becomes a ``\\uXXXX`` escape. The result is cut to ``limit``
    characters plus "...".
    """
    parts: list[str] = []
    for c in s:
        code = ord(c)
        if code < 0x20 or code == 0x7F or 0x80 <= code <= 0x9F:
            parts.append(f"\\x{code:02x}")
        elif unicodedata.category(c) in ("Cf", "Zl", "Zp"):
            parts.append(f"\\u{code:04x}")
        else:
            parts.append(c)
    out = "".join(parts)
    return out if len(out) <= limit else out[:limit] + "..."


def _escaping_symlinks(root: Path) -> list[tuple[str, str]]:
    """Return ``(relative path, readlink text)`` for every link under ``root`` that must be refused.

    WHY (TRDD-TMCJWQGK): a pre-install scan of untrusted code must not read files outside the
    plugin, and a link that points outside is itself a finding. Links are never followed to read
    content: ``os.walk(followlinks=False)`` does not descend into directory links and only
    ``realpath``/``readlink`` are asked about them. Both roots are realpath'd (macOS ``/var`` is
    ``/private/var``). A dangling link counts as escaping when its resolved target is outside
    ``root`` (absolute target, or one that climbs above ``root``). A directory link whose target
    is its own parent folder or an ancestor of it (``self -> .``, ``a/up -> ..``) is refused too:
    any walker that follows directory links loops on it. Known limit: a MUTUAL directory cycle
    (``a/x -> ../b`` plus ``b/y -> ../a``) is NOT detected; both links stay inside the plugin and
    are copied as links, so downstream walkers must not follow directory links (see
    TRDD-Y633WUHQ). File-link loops (``a -> b``, ``b -> a``) stay allowed: opening them fails with
    ELOOP and nothing recurses. Windows junctions are treated like links (``os.path.isjunction``,
    Python 3.12+, which this project requires).
    """
    root_real = os.path.realpath(root)
    prefix = root_real.rstrip(os.sep) + os.sep
    found: list[tuple[str, str]] = []

    # WHY: os.walk skips a directory it cannot list unless onerror is given, and the links inside
    # a skipped directory would never be checked. Fail closed (TRDD-TMCJWQGK).
    def _raise(err: OSError) -> None:
        raise err

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=_raise):
        for name in (*dirnames, *filenames):
            link = os.path.join(dirpath, name)
            if not (os.path.islink(link) or os.path.isjunction(link)):
                continue
            real = os.path.realpath(link)
            # On a case-insensitive filesystem a differently-cased spelling of a path inside root
            # can fail this prefix test: only ever a false positive, i.e. it fails closed.
            outside = real != root_real and not real.startswith(prefix)
            looping = False
            if not outside and os.path.isdir(link):
                parent_real = os.path.realpath(dirpath)
                looping = parent_real == real or parent_real.startswith(real.rstrip(os.sep) + os.sep)
            if outside or looping:
                target = os.readlink(link) if os.path.islink(link) else real
                found.append((os.path.relpath(link, root), target))
    return sorted(found)


def _refuse_escaping_symlinks(root: Path) -> None:
    """Raise RuntimeError (main() -> exit 2) when a link under ``root`` leaves it or loops (TRDD-TMCJWQGK)."""
    escaping = _escaping_symlinks(root)
    if not escaping:
        return
    # Names and targets are attacker-controlled: print them through _safe_text.
    lines = [f"  {_safe_text(rel, 200)} -> {_safe_text(target, 200)}" for rel, target in escaping[:20]]
    more = f"\n  ... and {len(escaping) - 20} more" if len(escaping) > 20 else ""
    raise RuntimeError(
        "target contains symlink(s) that resolve outside the plugin copy or loop back into a parent folder; "
        "refusing to scan (TRDD-TMCJWQGK): "
        f"{len(escaping)} found (a local build artifact such as .venv or a linked node_modules "
        "counts too: scan a clean clone or the git URL instead)\n" + "\n".join(lines) + more
    )


def _fetch_target(spec: str, sandbox: Path) -> tuple[Path, str]:
    """Download/extract the target into the sandbox; return (root, label).

    Never writes to ``~/.claude/plugins/cache/``. Never executes target
    code. Returns the path to the work tree + a human-readable label.
    """
    label = spec

    # Local path
    src = Path(spec)
    if src.exists():
        if src.is_dir():
            dest = sandbox / "target"
            # WHY (TRDD-TMCJWQGK): symlinks=False FOLLOWED every link, so a link to an outside file
            # was copied as a regular file holding the outside content (measured with CPV 5.23.2:
            # the scan summary equalled a control plugin with the same text as a regular file, the
            # link left no trace), and a link to / or a link loop copied a huge tree or recursed.
            # A pre-install scan of untrusted code must not read files outside the plugin, and the
            # escaping link is itself the finding, so refuse (fail closed) BEFORE copying; in-plugin
            # links are then copied as links (symlinks=True) and never followed at copy time.
            _refuse_escaping_symlinks(src)
            shutil.copytree(src, dest, symlinks=True)
            # WHY: check the sandbox copy too. src can change between the check above and the copy,
            # and an absolute link into the source folder still points outside the sandbox (and
            # outside the plugin once installed), so it is refused as well (TRDD-TMCJWQGK).
            # Out of scope: a folder swapped for a link DURING copytree needs a local process that
            # is already running and able to write the source, so it is not defended here.
            _refuse_escaping_symlinks(dest)
            return dest, str(src)
        if src.is_file() and src.suffix.lower() in (".gz", ".tgz", ".zip", ".tar", ".bz2"):
            return _extract_archive(src, sandbox), str(src)
        if src.is_file() and src.name.upper() in ("SKILL.MD", "PLUGIN.JSON", "MARKETPLACE.JSON"):
            dest = sandbox / "target"
            dest.mkdir()
            shutil.copy(src, dest / src.name)
            return dest, str(src)
        # Generic file — treat as single-file skill
        dest = sandbox / "target"
        dest.mkdir()
        shutil.copy(src, dest / src.name)
        return dest, str(src)

    # GitHub / arbitrary URL
    if _is_url(spec) or _is_owner_repo(spec):
        clone_url = _normalize_github_url(spec)
        if clone_url.endswith(".git") or _is_forge_url(clone_url):
            return _git_clone(clone_url, sandbox), label
        # Direct URL to SKILL.md / file
        return _curl_download(spec, sandbox), label

    raise FileNotFoundError(
        f"Target not recognized: {spec!r}. Expected: local path, GitHub URL, owner/repo, or file URL."
    )


def _git_clone(clone_url: str, sandbox: Path) -> Path:
    dest = sandbox / "target"
    result = subprocess.run(
        [
            "git",
            "clone",
            "--depth",
            "1",
            "--no-tags",
            "-c",
            "http.lowSpeedLimit=100",
            "-c",
            "http.lowSpeedTime=300",
            clone_url,
            str(dest),
        ],
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    if result.returncode != 0:
        raise RuntimeError(f"git clone failed for {clone_url!r}: {result.stderr.strip() or result.stdout.strip()}")
    # Remove .git to prevent the scanner from walking history blobs.
    git_dir = dest / ".git"
    if git_dir.is_dir():
        shutil.rmtree(git_dir, ignore_errors=True)
    # WHY (TRDD-TMCJWQGK): git checks symlinks out AS symlinks, so an escaping link (absolute
    # target, or ../ climbing out) sits in the sandbox and a scanner that opens it would read
    # outside content. Fail closed: the escaping link is itself the finding.
    _refuse_escaping_symlinks(dest)
    return dest


def _curl_download(url: str, sandbox: Path) -> Path:
    """Fetch a single URL (SKILL.md, README.md, etc.) into the sandbox."""
    dest = sandbox / "target"
    dest.mkdir()
    # Guess a filename from the URL path.
    name = url.rstrip("/").rsplit("/", 1)[-1] or "fetched.md"
    if "?" in name:
        name = name.split("?", 1)[0]
    out = dest / name
    result = subprocess.run(
        ["curl", "-fsSL", "--max-time", "60", "-o", str(out), url],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if result.returncode != 0 or not out.is_file():
        raise RuntimeError(f"curl failed for {url!r}: {result.stderr.strip() or result.stdout.strip()}")
    return dest


# TRDD-M08JWSBM: caps for an untrusted archive, checked on its member list before anything is written. A
# zip or tar bomb (a tiny file that expands to gigabytes, or to millions of entries) would fill the disk or
# hang the scan. 2 GiB and 100,000 entries are far above any real plugin and far below a bomb. The tests
# lower both through the module attributes.
_MAX_ARCHIVE_BYTES = 2 * 1024**3
_MAX_ARCHIVE_ENTRIES = 100_000


def _member_key(name: str) -> str:
    """Where a member lands on a case-insensitive, normalizing filesystem (APFS, NTFS): ./pkg/A.txt and
    pkg/a.txt are the same file there."""
    return unicodedata.normalize("NFC", posixpath.normpath(name.replace("\\", "/"))).casefold()


def _check_members(members: list[tuple[str, int]]) -> None:
    """Refuse an archive past the entry or size cap, or with two members that land on one path. Measured on
    2026-12-08 (TRDD-M08JWSBM): on a case-insensitive filesystem pkg/A.txt and pkg/a.txt, or one name
    twice, left a single file holding the second member, so a benign first copy could hide what is
    scanned or installed."""
    if len(members) > _MAX_ARCHIVE_ENTRIES:
        raise RuntimeError(f"archive has {len(members)} entries, more than the limit of {_MAX_ARCHIVE_ENTRIES}")
    total = sum(size for _, size in members)
    if total > _MAX_ARCHIVE_BYTES:
        raise RuntimeError(
            f"archive expands to {total} bytes uncompressed, more than the limit of {_MAX_ARCHIVE_BYTES}"
        )
    seen: dict[str, str] = {}
    for name, _size in members:
        key = _member_key(name)
        if key in seen:
            raise RuntimeError(f"archive has colliding member names: {seen[key]!r} and {name!r}")
        seen[key] = name


def _zip_member_destination(dest: Path, name: str) -> Path | None:
    """Where zip member ``name`` lands under ``dest``; None for a bare `./` folder entry; RuntimeError if elsewhere.

    WHY: an archive is attacker-written, and Windows rules apply on every OS because the same archive is
    installed on Windows too. A backslash is a separator there, so `..\\x` climbs out; a drive (`C:x`, `C:\\x`)
    or UNC (`\\\\server\\share\\x`) prefix, or a leading separator, names a place outside the folder. The name
    is refused if it is anchored in either path flavour, has a `..` part or a drive-letter part, and the
    resolved destination must also stay strictly inside ``dest``. The extraction folder is new and empty
    and zip extraction creates no links, so resolving here sees what extraction will write. The one entry
    named exactly `./` (as `zip -r x.zip .` can write) names ``dest`` itself: 536fee35 accepted it (extractall
    drops `.` parts), so it is skipped, not refused. Every other nameless member (`.\\`, `././`, ...) is
    refused: a skip wider than the measured case would be a silent-drop path in a security scanner.
    """
    if name == "./":
        return None
    unified = name.replace("\\", "/")
    parts = [part for part in unified.split("/") if part not in ("", ".")]
    anchored = bool(PureWindowsPath(name).anchor) or unified.startswith("/")
    drive_part = any(len(part) >= 2 and part[1] == ":" and part[0].isalpha() for part in parts)
    if anchored or drive_part or ".." in parts or not parts:
        raise RuntimeError(f"archive contains unsafe path: {name!r}")
    root = dest.resolve()
    target = root.joinpath(*parts).resolve()
    if root not in target.parents:
        raise RuntimeError(f"archive member would be written outside the extraction folder: {name!r}")
    return target


def _extract_archive(src: Path, sandbox: Path) -> Path:
    dest = sandbox / "target"
    dest.mkdir()
    if src.suffix.lower() == ".zip":
        with zipfile.ZipFile(src) as zf:
            # WHY (TRDD-HD4ANIV5 follow-up, replaces a ubs:ignore on zf.extractall): every member destination
            # is checked BEFORE any byte is written, so a refused archive leaves nothing behind (see
            # _zip_member_destination), and each member is then written to exactly the path that was checked,
            # never through extractall, whose own name handling differs between operating systems.
            # Declared sizes: zipfile stops each member at its declared size (a lying header gets a CRC
            # error, not more bytes), so the declared total bounds what is written. Checked FIRST, so the
            # member-count limit applies before any member path is resolved.
            _check_members([(info.filename, info.file_size) for info in zf.infolist()])
            planned = [(info, _zip_member_destination(dest, info.filename)) for info in zf.infolist()]
            for info, target in planned:
                if target is None:
                    continue  # a bare "./" directory entry names the extraction folder itself
                # A trailing backslash marks a directory too: names are read with Windows separators.
                if info.is_dir() or info.filename.endswith("\\"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                # Same as zipfile.extractall: create missing parents only. A parent that exists as a FILE (a
                # symlink-mode member is written as a plain file) is never replaced, so the open below fails
                # with NotADirectoryError, as extractall did (tests/test_m08jwsbm_archive_limits.py).
                if not target.parent.exists():
                    target.parent.mkdir(parents=True)
                # "xb": never write through an existing entry (a name collision is refused above).
                with zf.open(info) as member, target.open("xb") as out:
                    shutil.copyfileobj(member, out)
    else:
        with tarfile.open(src) as tf:
            # Fast, clear pre-check for the obvious traversal shape. This only
            # covers member NAMES — it does NOT catch symlink/hardlink members
            # whose linkname escapes the sandbox, nor device/special files.
            for tar_member in tf.getmembers():
                if tar_member.name.startswith("/") or ".." in Path(tar_member.name).parts:
                    raise RuntimeError(f"archive contains unsafe path: {tar_member.name!r}")
            _check_members([(m.name, m.size if m.isfile() else 0) for m in tf.getmembers()])
            # filter="data" (Python 3.12+, which this project requires) is the
            # authoritative guard: it rejects absolute/traversing linknames,
            # special files, and out-of-tree extraction that the name-only loop
            # above misses — critical because this scanner extracts UNTRUSTED
            # archives into the sandbox. Mirrors cpv_management_common.py:564.
            # Re-raise FilterError as RuntimeError so a malicious tar fails the
            # same way as the zip path and is reported as exit 2 by main().
            try:
                tf.extractall(dest, filter="data")
            except tarfile.FilterError as exc:
                raise RuntimeError(f"archive contains unsafe entry: {exc}") from exc
    # If the archive contains a single top-level directory, descend into it.
    entries = list(dest.iterdir())
    root = entries[0] if len(entries) == 1 and entries[0].is_dir() else dest
    # TRDD-AQDK6633 WHY (scan evasion): a `.git` inside an archive is written by the archive author, so it can forge
    # which files are tracked or ignored. The scanners must not believe it: every extracted file is scanned, the
    # `.git` folder included. (A local FOLDER keeps repository scope: its `.git` is the user's own.)
    from cpv_validation_common import distrust_git_in  # noqa: PLC0415

    distrust_git_in(dest)
    # WHY (TRDD-TMCJWQGK): tarfile filter="data" checks a link against the extraction folder, not
    # against the folder returned here, so a member pkg/up -> .. passes it yet points above the
    # returned root (zip extractall never creates links, but the check is cheap). Checked after
    # the single-top-level descent, on the root the scanner will actually walk.
    _refuse_escaping_symlinks(root)
    return root


def _detect_target_kind(root: Path) -> str:
    """Heuristic classification: plugin / marketplace / skill / loose."""
    if (root / ".claude-plugin" / "marketplace.json").is_file() or (root / "marketplace.json").is_file():
        return "marketplace"
    if (root / ".claude-plugin" / "plugin.json").is_file():
        return "plugin"
    if (root / "SKILL.md").is_file():
        return "skill"
    if (root / "skills").is_dir() or (root / "agents").is_dir() or (root / "commands").is_dir():
        return "plugin"
    return "loose"


def _run_scan(root: Path, kind: str) -> tuple[int, dict[str, Any]]:
    """Invoke the right CPV validator for the detected kind.

    Returns (exit_code, summary_dict). For "skill" or "loose" we run
    the native skillaudit scanner directly. For "plugin" we run
    validate_plugin.py (which now includes Check 27 native skillaudit).
    For "marketplace" we run validate_marketplace + per-plugin scan.
    """
    if kind in ("plugin",):
        return _run_validate_plugin(root)
    if kind == "marketplace":
        # Best-effort: walk plugin entries inside the marketplace and
        # scan each. For v2.99.1 simplicity, we run validate_plugin
        # on the marketplace root with --marketplace-only.
        return _run_validate_plugin(root, marketplace_only=True)
    return _run_native_skillaudit(root, kind=kind)


def _extract_json_object(stdout: str) -> str | None:
    """Slice the trailing JSON object out of a possibly-preambled stdout.

    ``validate_plugin.py --json`` is contractually supposed to emit ONLY
    the JSON object on stdout, but older builds (and any future regression)
    can leak a human-readable preamble ahead of it — e.g. the
    ``═══ [REPO LINT] ═══`` banner and per-language lint headers (GitHub
    issue #70). To stay robust regardless of that bug, locate the first
    line whose lstrip starts with ``{`` and return everything from there to
    the end; the JSON object is always the final, top-level value so the
    tail of the buffer parses cleanly once the preamble is dropped.

    Returns the candidate JSON substring, or ``None`` when no line opens an
    object (genuinely-empty / non-JSON output — the caller then reports a
    real failure rather than masking it).
    """
    lines = stdout.splitlines(keepends=True)
    for idx, line in enumerate(lines):
        if line.lstrip().startswith("{"):
            return "".join(lines[idx:])
    return None


def _is_within(path: Path, root: Path) -> bool:
    """True iff ``path`` is ``root`` or below it (samefile, so a case-insensitive filesystem cannot fool it)."""
    for candidate in (path, *path.parents):
        try:
            if candidate.samefile(root):
                return True
        except OSError:
            continue
    return False


def _python_environment_inside(root: Path) -> bool:
    """True iff the running interpreter, its resolved target, sys.prefix, sys.base_prefix, sys.exec_prefix or $VIRTUAL_ENV is inside ``root``.

    An unknown interpreter (empty sys.executable) or a path that cannot be resolved counts as
    inside: the caller fails closed (TRDD-DH9JVMUC).
    """
    if not sys.executable:
        return True
    try:
        candidates = [
            Path(sys.executable),
            Path(sys.executable).resolve(),
            Path(sys.prefix),
            Path(sys.base_prefix),
            Path(sys.exec_prefix),
        ]
        venv = os.environ.get("VIRTUAL_ENV")
        if venv:
            candidates.append(Path(venv))
        return any(_is_within(c, root) for c in candidates)
    except (OSError, RuntimeError):
        return True


# Issue #276 (same defect class, one level up): `subprocess.run(timeout=...)` kills only its
# DIRECT child. Here that child is `uv`; the python it starts (remote_validation.py, then
# validate_plugin, which starts the external scanners) kept running, reparented to PID 1,
# after this scan had timed out. The child is therefore started as the leader of a new
# session / process group, and on timeout or on ANY exception while waiting (KeyboardInterrupt
# included) the WHOLE group is killed and the direct child reaped. A new session also detaches
# the child from the caller's group, so on POSIX it starts under cpv_orphan_guard.py (as the
# Cisco scanner does in cpv_skill_scanner.py): the guard holds the read end of a pipe whose
# write end only this process holds, and when this process dies for ANY reason (SIGKILL and
# SIGTERM included) the guard reads EOF and kills the group. The scanner, which leaves the
# group on purpose, is covered by its own guard, which fires when validate_plugin dies.
_VALIDATE_TIMEOUT_S = 600
# After the group kill, how long to keep draining the pipes before giving up on a process that
# left the group and still holds a pipe end (the direct child is dead by then either way).
_REAP_AFTER_KILL_S = 10
_ORPHAN_GUARD = SCRIPTS_DIR / "cpv_orphan_guard.py"


class _OrphanGuardMissing(FileNotFoundError):
    """The orphan-guard file is not there, so the validator was not started."""


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Kill ``proc`` and every descendant still in its process group. Never raises."""
    try:
        if sys.platform == "win32":
            # taskkill /T first, while the tree is intact; proc.kill() first would orphan it.
            subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
            proc.kill()
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
        pass


def _resolve_executable(name: str) -> str:
    """Resolve ``name`` to an absolute executable path from ABSOLUTE ``PATH`` entries only.

    ``shutil.which`` (and a plain ``Popen``) treat an empty or relative ``PATH`` entry as the current
    directory, so a ``uv`` planted in a working directory would run (#276 hardening). Empty and
    relative entries are skipped, and a ``name`` that contains a separator must itself be absolute.
    Raises ``FileNotFoundError`` when nothing qualifies, as a plain ``Popen`` would.
    """
    # lane-534 / TRDD-HD4ANIV5: a copy in the cwd (Windows Python < 3.12 searches it first), in an inspected tree
    # or in a Claude Code plugin folder counts as not found, and the search goes on through the later PATH folders.
    # The returned ABSOLUTE path is what runs, so a later accepted copy is the one started.
    from cpv_validation_common import program_may_run  # noqa: PLC0415

    found: str | None = None
    if os.sep in name or (os.altsep is not None and os.altsep in name):
        cand = shutil.which(name) if os.path.isabs(name) else None
        found = cand if cand and program_may_run(cand) else None
    else:
        for entry in os.environ.get("PATH", "").split(os.pathsep):
            if not entry or not os.path.isabs(entry):
                continue
            cand = shutil.which(name, path=entry)
            if cand and os.path.isabs(cand) and program_may_run(cand):
                found = cand
                break
    if found is None or not os.path.isabs(found):
        raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), name)
    return found


def _run_in_own_process_group(cmd: list[str], *, timeout: float, cwd: Path) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` like ``subprocess.run(capture_output=True, text=True)``, killing its whole group on timeout.

    Raises ``subprocess.TimeoutExpired`` (as ``subprocess.run`` does) only after the process
    group is killed and the direct child reaped, so no validator process outlives the call.
    On POSIX the group also dies when this process dies (cpv_orphan_guard.py). If that guard
    file is missing, ``cmd`` is not started and ``_OrphanGuardMissing`` is raised.

    Known limit: a descendant that leaves the group on purpose (``setsid``) is not reached by the
    group kill. If it also closes the pipes this call returns normally and the descendant keeps
    running; if it keeps a pipe open this call returns only after ``_REAP_AFTER_KILL_S`` more
    seconds, as a timeout, with the descendant still alive. The scanner that leaves the group
    on purpose is covered by its own guard (cpv_skill_scanner.py).
    """
    write_fd: int | None = None
    if sys.platform == "win32":
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=cwd,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )
    else:
        # Resolve in THIS process, from absolute PATH entries only: a bare name would otherwise
        # search the parent cwd for an empty or relative PATH entry. A missing binary still
        # raises FileNotFoundError.
        argv = [_resolve_executable(cmd[0]), *cmd[1:]]
        # Fail closed (#276): without the guard, a killed scan would leave the validator running
        # on untrusted input, so the validator is not started at all.
        if not _ORPHAN_GUARD.is_file():
            raise _OrphanGuardMissing(errno.ENOENT, "orphan guard missing", str(_ORPHAN_GUARD))
        read_fd, write_fd = os.pipe()  # os.pipe fds are close-on-exec: only the guard gets read_fd
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(_ORPHAN_GUARD), str(read_fd), "--", *argv],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                cwd=cwd,
                start_new_session=True,
                pass_fds=(read_fd,),
            )
        except BaseException:
            os.close(write_fd)
            raise
        finally:
            os.close(read_fd)
    try:
        with proc:  # __exit__ closes the pipes and reaps the direct child
            try:
                stdout, stderr = proc.communicate(timeout=timeout)
            except BaseException:
                _kill_process_group(proc)
                try:
                    proc.communicate(timeout=_REAP_AFTER_KILL_S)
                except subprocess.TimeoutExpired:
                    proc.kill()
                raise
    finally:
        if write_fd is not None:
            os.close(write_fd)  # a guard still running then kills its group
    return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)


def _run_validate_plugin(root: Path, *, marketplace_only: bool = False) -> tuple[int, dict[str, Any]]:
    # WHY (#230): a bare `uv run python validate_plugin.py` builds its venv from
    # whatever pyproject.toml `uv` discovers by walking UP from the current working
    # directory — and a pre-install scan is routinely invoked from an arbitrary cwd
    # with no CPV pyproject in reach (that is the whole point of a sandboxed
    # pre-install scan). Such a venv has no pyyaml, so the child died with
    # `ModuleNotFoundError: yaml` before emitting any JSON, and this function's
    # own "no stdout ⇒ usage/internal error" branch below turned that into a
    # silent exit-2/no-verdict instead of a real scan result.
    #
    # Routed through `remote_validation.py` (CPV's isolating launcher — the same
    # entry point `cpv_validate_plugin_folder.py` uses for its own sub-invocation)
    # via `uv run --with pyyaml`, matching CLAUDE.md's canonical command. This is
    # deliberately NOT the `[sys.executable, launcher, ...]` shape
    # `cpv_validate_plugin_folder.py` uses: that shape only carries pyyaml when the
    # PARENT process was itself launched with it, which is not guaranteed for
    # `cpv-pre-install-scan` (a user-facing entry point invokable via a bare
    # `python3`). `--with pyyaml` makes the child self-contained regardless of cwd,
    # of `sys.executable`, or of whether a pyproject.toml exists anywhere nearby.
    # WHY (TRDD-DH9JVMUC): `uv run` started from a cwd INSIDE the plugin under
    # validation discovers that plugin's pyproject.toml / uv.toml, builds the project
    # and imports its build backend BEFORE any CPV code starts, so untrusted plugin
    # code would run inside a pre-install scan (measured with uv 0.13.9: the fixture
    # backend wrote its marker; reports_dev/dh9jvmuc/20261129_155738+0100-measure.md,
    # cases 1-2). Further measurements, same uv, VIRTUAL_ENV unset:
    #   * a `.venv/` committed in the target, cwd inside it: `uv run --no-project
    #     --no-config --with pyyaml python` RAN the `.pth` file in that venv's
    #     site-packages (discovered by walking up from the cwd); adding `--isolated`
    #     or `--python <interpreter outside the target>` did NOT run it.
    #   * a cwd `uv.toml` with a dead `index-url` redirected `--with pyyaml` even with
    #     `--no-project`; `--no-config` stopped that.
    # So: `--no-project` stops project discovery, `--no-config` stops config
    # discovery, `--isolated` + `--python` stop venv/interpreter discovery. The fixed
    # cwd below keeps the child from starting inside the target at all; it is the
    # system temp dir, else the home dir, and on Linux the temp dir (`/tmp`) is
    # world-writable, so another local user could plant `/tmp/.venv` or
    # `/tmp/uv.toml`: that is why the flags are needed on top of the cwd. If neither
    # candidate cwd is usable (or the running interpreter is inside the target) the
    # function FAILS CLOSED with exit 2 and starts no subprocess. `--with pyyaml`
    # (#230 above) still carries the dependency the child needs. `root` is made
    # absolute FIRST: the cwd changes, so a relative root would resolve against it.
    # `--python` gets the UNRESOLVED sys.executable, so the child runs on the same
    # interpreter (version-compatible by construction) but in a FRESH uv env holding only
    # the `--with` packages: the packages of the venv CPV itself runs in are NOT visible
    # to the child (measured, uv 0.13.9: `--isolated --no-project --no-config --python
    # <CPV .venv python> --with pyyaml python -c "import pathspec"` -> ModuleNotFoundError).
    # The flags also override an inherited VIRTUAL_ENV (measured, uv 0.13.9:
    # a planted VIRTUAL_ENV holding a `.pth` ran it under `--no-project --no-config` alone
    # and did not with `--isolated`, with `--python <abs>`, or with both).
    # Measured cwd facts (uv 0.13.9): a `.python-version` in the cwd naming a planted
    # interpreter RAN it with no flags, and did not under `--no-project --no-config`.
    # Measured cwd facts (uv 0.13.9): a `.venv` (with a .pth) in the cwd ITSELF ran its .pth
    # under `--no-project --no-config`, and did not under `--isolated --no-project --no-config`.
    # NOTE: if CPV itself was started from an interpreter inside the target, that
    # interpreter's `.pth` files already ran before this guard. The guard only stops the
    # CHILD from running there; it cannot undo the parent's start (TRDD-DH9JVMUC A10 note).
    root = root.resolve()
    if _python_environment_inside(root):
        return 2, {
            "error": "the running Python interpreter or its environment is unknown or inside the scan target (TRDD-DH9JVMUC)",
            "raw_stderr": "",
        }
    uv_cwd: Path | None = None
    locators: tuple[Callable[[], str | Path], ...] = (tempfile.gettempdir, Path.home)
    for locate in locators:
        try:
            cwd_candidate = Path(locate()).resolve()
        except (OSError, RuntimeError):
            continue
        if not _is_within(cwd_candidate, root):
            uv_cwd = cwd_candidate
            break
    if uv_cwd is None:
        return 2, {
            "error": "no working directory outside the scan target is available for uv (TRDD-DH9JVMUC)",
            "raw_stderr": "",
        }
    cmd = [
        "uv",
        "run",
        "--isolated",
        "--no-project",
        "--no-config",
        "--python",
        sys.executable,
        "--with",
        "pyyaml",
        "python",
        str(SCRIPTS_DIR / "remote_validation.py"),
        "plugin",
        str(root),
        "--strict",
        "--json",
    ]
    if marketplace_only:
        cmd.append("--marketplace-only")
    # TRDD-AQDK6633: the distrust mark set at extraction lives in THIS process only; the validator is a new one.
    from cpv_validation_common import git_is_distrusted

    distrusted = git_is_distrusted(root)
    if distrusted:
        cmd.append("--distrust-git")
    try:
        result = _run_in_own_process_group(cmd, timeout=_VALIDATE_TIMEOUT_S, cwd=uv_cwd)
    except subprocess.TimeoutExpired:
        # Issue #276: a timeout is never a verdict. The validator did not finish and its whole
        # process group was killed; report the documented internal-error exit, never CLEAN.
        return 2, {
            "error": f"validate_plugin did not finish within {_VALIDATE_TIMEOUT_S} s; its process group was killed",
            "raw_stderr": "",
        }
    except _OrphanGuardMissing:
        # Broken install: the guard file is gone. Its own message, so it is not read as "uv missing".
        return 2, {
            "error": "the orphan guard (scripts/cpv_orphan_guard.py) is missing; the scan did not run",
            "raw_stderr": "",
        }
    except FileNotFoundError:
        # uv was not found in any ABSOLUTE PATH entry (_resolve_executable): the scan did not run.
        return 2, {
            "error": "uv could not be resolved from an absolute PATH entry (or the working directory is missing); the scan did not run",
            "raw_stderr": "",
        }
    except UnicodeDecodeError:
        # The validator printed bytes that are not UTF-8. Fixed text: the bytes are not echoed.
        return 2, {"error": "validate_plugin emitted invalid output (not UTF-8)", "raw_stderr": ""}

    # Only the documented finding codes of `--strict` (0 clean, 1 CRITICAL, 2 MAJOR, 3 MINOR, 4 NIT)
    # can come with a verdict. A negative code is death by a signal (SIGKILL, SIGTERM, ...); anything
    # else is a crash, the watchdog (124) or a missing interpreter. None of those is CLEAN (#276
    # hardening): the validator did not finish, whatever its stdout says.
    if result.returncode not in (0, 1, 2, 3, 4):
        how = (
            f"was killed by signal {-result.returncode}"
            if result.returncode < 0
            else f"exited with the undocumented code {result.returncode}"
        )
        return 2, {
            "error": f"validate_plugin did not finish: it {how}",
            "raw_stderr": result.stderr.strip(),
        }

    # validate_plugin.py has early-exit error paths (path-not-found, "this is a
    # marketplace not a plugin", SKILL.md-at-root, etc.) that print to stderr
    # and exit non-zero WITHOUT emitting JSON. An empty/garbage stdout therefore
    # means the validator could not complete — it must NOT be reported as
    # "CLEAN / safe to install". Map it to exit 2 (the documented usage/internal
    # error code) and surface the diagnostics so _print_report shows the failure.
    if not result.stdout.strip():
        return 2, {
            "error": "validate_plugin produced no JSON output (likely a usage/shape error)",
            "raw_stderr": result.stderr.strip(),
        }
    # Primary path: stdout is pure JSON (the --json contract). Fall back to
    # stripping a leading non-JSON preamble only if the direct parse fails —
    # this hardens against a regression where validate_plugin leaks the
    # REPO-LINT banner / lint headers onto stdout ahead of the JSON object
    # (GitHub issue #70). Genuinely-empty / unparseable output still errors
    # gracefully below; we never mask a real failure, only a preamble.
    try:
        raw = json.loads(result.stdout)
    except (ValueError, RecursionError):  # JSONDecodeError is a ValueError; absurd nesting raises RecursionError
        candidate = _extract_json_object(result.stdout)
        if candidate is None:
            return 2, {
                "error": "validate_plugin emitted unparseable JSON",
                "raw_stdout": result.stdout,
                "raw_stderr": result.stderr.strip(),
            }
        try:
            raw = json.loads(candidate)
        except (ValueError, RecursionError):
            return 2, {
                "error": "validate_plugin emitted unparseable JSON",
                "raw_stdout": result.stdout,
                "raw_stderr": result.stderr.strip(),
            }

    # validate_plugin emits counts under "counts" and per-issue records under
    # "results" with an uppercase "level". Normalise to this scanner's canonical
    # shape ("summary" counts + lowercase-"severity" "findings") so _print_report
    # renders the inline top-5 findings for plugin/marketplace targets exactly
    # as it does for the native-skillaudit skill/loose path. Without this, the
    # BLOCKED report for a plugin would silently list zero findings.
    counts = raw.get("counts") if isinstance(raw, dict) else None
    # The real report (validate_plugin.print_json) always has a `counts` dict with integer
    # critical/major and a `results` list. A missing or wrongly typed key must never read as zero
    # findings, and a non-object top level (`[]`, `null`) has no counts at all: exit 2, never CLEAN.
    if not (
        isinstance(counts, dict)
        and isinstance(raw.get("results"), list)
        and all(type(counts.get(key)) is int and counts[key] >= 0 for key in ("critical", "major"))
    ):
        return 2, {
            "error": "validate_plugin emitted invalid output (not a validation report)",
            "raw_stderr": result.stderr.strip(),
        }
    # TRDD-AQDK6633: a report that does not confirm the mark may come from a run that believed the archived .git
    # and skipped files. That is not a verdict: exit 2, never CLEAN.
    if distrusted and raw.get("git_distrusted") is not True:
        return 2, {
            "error": "validate_plugin did not confirm that it ignored the .git inside the archive; files may be unscanned",
            "raw_stderr": result.stderr.strip(),
        }
    findings = [
        {
            "severity": str(r.get("level", "")).lower(),
            "rule_id": "validate_plugin",
            "category": str(r.get("level", "")).lower(),
            "message": r.get("message", ""),
            "file": r.get("file"),
            "line": r.get("line"),
        }
        for r in raw.get("results", [])
        if isinstance(r, dict)
    ]
    summary: dict[str, Any] = {"summary": counts, "findings": findings}

    # Derive the exit code from the CRITICAL/MAJOR counts — NOT from
    # result.returncode. validate_plugin's exit code is multi-valued
    # (MAJOR=2, MINOR=3, NIT=4 under --strict), which collides with this
    # scanner's documented contract (0=clean, 1=CRITICAL/MAJOR, 2=usage error):
    # passing it through verbatim would mis-report a MAJOR plugin as exit 2
    # ("usage error") and a NIT-only plugin as a non-zero "blocked". The
    # install decision is purely about CRITICAL/MAJOR, matching the native path.
    crit = counts["critical"]
    major = counts["major"]
    # The child's exit code is only a cross-check that can make the result WORSE (#276 hardening):
    # a code that claims findings (1 = CRITICAL, 2 = MAJOR) which the counts do not show means the
    # output is not that validator's real report (planted or truncated JSON), so it is exit 2.
    if (result.returncode == 1 and crit == 0) or (result.returncode == 2 and crit == 0 and major == 0):
        return 2, {
            "error": f"validate_plugin exited {result.returncode} but its JSON reports no such finding (invalid output)",
            "raw_stderr": result.stderr.strip(),
        }
    rc = 0 if (crit == 0 and major == 0) else 1
    return rc, summary


def _run_native_skillaudit(root: Path, *, kind: str) -> tuple[int, dict[str, Any]]:
    """Run JUST the native skillaudit scanner — used for skill / loose targets."""
    from cpv_skillaudit_native import run_skillaudit_scan  # noqa: PLC0415

    result = run_skillaudit_scan(root)
    counts = {"critical": 0, "major": 0, "minor": 0, "nit": 0, "info": 0}
    findings_list: list[dict[str, Any]] = []
    for f in result.findings:
        sev = f.severity
        counts[sev] = counts.get(sev, 0) + 1
        findings_list.append(
            {
                "severity": sev,
                "rule_id": f.rule_id,
                "category": f.category,
                "message": f.message,
                "file": f.file_path,
                "line": f.line_number,
                "demoted": bool(f.raw.get("demoted")),
            }
        )
    rc = 0 if (counts["critical"] == 0 and counts["major"] == 0) else 1
    return rc, {
        "kind": kind,
        "files_scanned": result.files_scanned,
        "summary": counts,
        "findings": findings_list,
    }


def _print_report(label: str, kind: str, summary: dict[str, Any]) -> None:
    def terminal_text(value: object) -> str:
        # Keep untrusted display text on one line without changing the scan result.
        return "".join(char if char.isprintable() else ascii(char)[1:-1] for char in str(value))

    def terminal_location(finding: dict[str, Any]) -> str:
        file_loc = terminal_text(finding.get("file") or "<unknown>")
        line = finding.get("line")
        return f"{file_loc}:{terminal_text(line)}" if line else file_loc

    # The validator could not produce a verdict (e.g. it errored out before
    # emitting JSON). Report an explicit scan error (exit 2), not a verdict.
    if summary.get("error"):
        print()
        print(f"  Pre-install scan: {terminal_text(label)}")
        print(f"  Kind:             {kind}")
        print("  VERDICT:          ERROR — could not complete scan")
        print(f"  Reason:           {summary['error']}")
        # #230 follow-up: the child (remote_validation.py) can die BEFORE
        # emitting any JSON for reasons this function has no other visibility
        # into — a `uv` dependency-resolution failure, a network timeout on a
        # cold cache, an unrelated crash. Its stderr is the only diagnostic
        # trail, so it must reach the human, not just the "error" summary
        # sentence. A multi-line stderr smashed onto one "Details:" line is
        # unreadable and effectively hides the useful part; print the HEAD and
        # TAIL (never tail-only) with each line on its own indented row — the
        # actual error is not reliably at either end: `uv`/network tooling
        # often logs the real cause FIRST (e.g. a resolution failure) and then
        # retries/progress noise, while other tools log it LAST. A middle
        # ellipsis marker is printed when both windows don't cover the whole
        # stream, so the omission itself is never silent.
        stderr = summary.get("raw_stderr")
        if stderr:
            lines = stderr.splitlines()
            print("  Details (child stderr):")
            if len(lines) <= 2 * _STDERR_HEAD_TAIL_LINES:
                for line in lines:
                    print(f"    {line}")
            else:
                for line in lines[:_STDERR_HEAD_TAIL_LINES]:
                    print(f"    {line}")
                omitted = len(lines) - 2 * _STDERR_HEAD_TAIL_LINES
                print(f"    ... ({omitted} line(s) omitted) ...")
                for line in lines[-_STDERR_HEAD_TAIL_LINES:]:
                    print(f"    {line}")
        print()
        print("  DO NOT INSTALL — the scan did not finish; treat as unsafe until it does.")
        print()
        return

    counts = summary.get("summary") or summary.get("counts") or {}
    crit = counts.get("critical", 0)
    major = counts.get("major", 0)
    minor = counts.get("minor", 0)
    nit = counts.get("nit", 0)
    warn = counts.get("warning", 0)
    verdict = "NO BLOCKING FINDINGS" if crit == 0 and major == 0 else "BLOCKED"
    print()
    print(f"  Pre-install scan: {terminal_text(label)}")
    print(f"  Kind:             {kind}")
    print(f"  Files scanned:    {summary.get('files_scanned', '?')}")
    print(f"  CRITICAL:         {crit}")
    print(f"  MAJOR:            {major}")
    print(f"  MINOR:            {minor}")
    print(f"  NIT:              {nit}")
    print(f"  WARNING:          {warn}")
    print(f"  VERDICT:          {verdict}")

    findings = summary.get("findings") or []
    print()
    print("  Mod capabilities:")
    has_capabilities = False
    for finding in findings:
        message = finding.get("message")
        # Only normalized validator rows with a leading tag are capability records.
        if (
            finding.get("rule_id") == "validate_plugin"
            and isinstance(message, str)
            and re.match(r"\[MOD-CAP-[A-Z0-9-]+\] ", message)
        ):
            sev = terminal_text(str(finding.get("severity", "?")).upper())
            print(f"    [{sev}] {terminal_text(message)} — {terminal_location(finding)}")
            has_capabilities = True
    if not has_capabilities:
        print("    No mod capabilities reported.")

    print()
    if verdict == "BLOCKED":
        print("  DO NOT INSTALL — review the findings above first.")
        # Print the top 5 most severe findings inline.
        actionable = [f for f in findings if f.get("severity") in ("critical", "major")][:5]
        for finding in actionable:
            sev = terminal_text(str(finding.get("severity", "?")).upper())
            rule = terminal_text(finding.get("rule_id", "?"))
            category = terminal_text(finding.get("category", "?"))
            print(f"    [{sev}] [{category} {rule}] {terminal_location(finding)}")
    else:
        print("  Review the capabilities before installing.")
    print()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Scan any skill, plugin, or marketplace for security issues BEFORE installing. "
            "MANDATORY skillaudit native scan included. No env-var bypass."
        )
    )
    parser.add_argument(
        "target",
        help="Local path, GitHub URL, owner/repo slug, or archive (.tar.gz, .zip).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit a JSON summary on stdout (in addition to the human-readable report).",
    )
    parser.add_argument(
        "--keep-sandbox",
        action="store_true",
        help=("Keep the work directory after scanning (default: delete). Useful for debugging false positives."),
    )
    args = parser.parse_args(argv)

    # WHY (lane-534 / TRDD-HD4ANIV5): the fetch (git, curl) and every scanner start by bare name, and this module
    # imports cpv_validation_common only lazily, so CPV own PATH is narrowed here, before the first spawn: a local
    # target and the sandbox leave PATH now, the fetched root right after the fetch.
    from cpv_validation_common import harden_process_path  # noqa: PLC0415

    harden_process_path([args.target] if os.path.isdir(args.target) else [])

    sandbox = Path(tempfile.mkdtemp(prefix="cpv-preinstall-"))
    try:
        try:
            root, label = _fetch_target(args.target, sandbox)
        except (OSError, RuntimeError, tarfile.TarError, zipfile.BadZipFile) as exc:
            # Any failure to fetch/stage the target — missing path, permission
            # error, failed clone/curl, or a CORRUPT/malicious archive — is a
            # fetch error, not a finding. OSError covers shutil copy/copytree
            # failures (shutil.Error and FileNotFoundError are OSError
            # subclasses); tarfile.TarError / zipfile.BadZipFile are NOT, so they
            # are listed explicitly. Map all of them to the documented exit 2
            # instead of crashing with a traceback on untrusted input.
            # WHY (TRDD-TMCJWQGK): the exception text can carry attacker-controlled link names or
            # clone/curl stderr, so it goes through _safe_text before reaching the terminal. It is
            # cut at "\n" first so the message keeps its own line layout (a "\n" inside a link name
            # is already escaped by _refuse_escaping_symlinks); every other control character is
            # escaped.
            err_text = "\n".join(_safe_text(part, 2000) for part in str(exc).split("\n"))
            print(f"Error: {err_text}", file=sys.stderr)
            print("VERDICT: ERROR — the target was not scanned. DO NOT INSTALL.", file=sys.stderr)
            if args.json:
                # --json consumers read stdout only: give them one machine-readable verdict too.
                error_doc = {
                    "target": _safe_text(args.target, 2000),
                    "kind": None,
                    "result": None,
                    "verdict": "ERROR",
                    "error": _safe_text(str(exc), 2000),
                    "advice": "DO NOT INSTALL",
                }
                print(json.dumps(error_doc, indent=2))
            return 2

        harden_process_path([root, sandbox])
        kind = _detect_target_kind(root)
        rc, summary = _run_scan(root, kind)

        if args.json:
            print(json.dumps({"target": label, "kind": kind, "result": summary}, indent=2))
        else:
            _print_report(label, kind, summary)

        return rc
    finally:
        if not args.keep_sandbox:
            shutil.rmtree(sandbox, ignore_errors=True)
        elif sandbox.exists():
            print(f"\n(sandbox kept at {sandbox})", file=sys.stderr)


if __name__ == "__main__":
    sys.exit(main())
