#!/usr/bin/env python3
"""Silent, automatic install helpers for the external scanners CPV uses.

Every helper in this module:
  * is idempotent — `shutil.which()` probe up front; bail if already installed
  * is silent — `capture_output=True`, never prompts the user
  * never raises — all install failures collapse into a `False` return
  * respects opt-out env vars — `CPV_NO_<TOOL>_INSTALL=1` skips the install
    attempt and leaves the tool unavailable; CPV degrades gracefully (see
    `validate_security.py` — every scanner self-skips with a one-line WARNING
    when its binary is missing)
  * is platform-aware — on macOS prefers `brew`; on Linux prefers `snap` then
    `cargo`; on Windows downloads the matching GitHub release artifact

The intent is "first-run autoinstall on demand" — the user should be able to
clone CPV, run `validate_security.py <plugin>`, and have the scanners fetch
themselves on the very first invocation, with NO interactive prompts and NO
mandatory pre-flight setup. The explicit `cpv-doctor --install-scanners`
batch installer is also wired through here so a user who wants to pre-warm
their environment can do so with one command.

The fclones autoinstall is the canonical reference; the rest of the
external scanners (cc-audit, tirith, trufflehog, semgrep, Cisco) follow the
same pattern.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import IO

__all__ = [
    "ensure_fclones",
    "ensure_cc_audit",
    "ensure_trufflehog",
    "ensure_semgrep",
    "ensure_tirith",
    "ensure_cisco_skill_scanner",
    "ensure_snyk_agent_scan",
    "ensure_google_re2",
    "install_all_scanners",
]


# ── Common helpers ───────────────────────────────────────────────────


_INSTALL_TIMEOUT_SECONDS = 600  # brew/snap/cargo can be slow on a cold cache
_DOWNLOAD_TIMEOUT_SECONDS = 300


def _opt_out(env_var: str) -> bool:
    """True if the user has opted out of an autoinstall via env var."""
    return os.environ.get(env_var, "").strip().lower() in {"1", "true", "yes", "on"}


def _silent_run(argv: list[str], timeout: int = _INSTALL_TIMEOUT_SECONDS) -> bool:
    """Run argv silently. Return True on returncode == 0, False otherwise.

    Never raises. Captures stdout/stderr so the user sees no installer chatter.
    """
    try:
        result = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            # A scan can call an installer while the cwd is the scanned plugin. `python -m pip` imports
            # modules from the cwd; no installer needs the cwd, so none gets the scanned tree.
            cwd=str(Path.home()),
        )
        return result.returncode == 0
    except (subprocess.TimeoutExpired, FileNotFoundError, OSError, RuntimeError):
        return False


def _local_bin_dir() -> Path:
    """The cross-platform user-local bin dir.

    macOS / Linux: ``~/.local/bin`` (XDG-friendly; the GitHub-release download
    path installs here). NOTE: ``cargo install`` does NOT use this dir — it
    writes to ``$CARGO_HOME/bin`` (handled by ``_ensure_cargo_bin_on_path``).
    Windows: ``%USERPROFILE%\\.local\\bin`` (mirrors the Unix layout for
    consistency; we add it to ``os.environ['PATH']`` for the current process).
    """
    return Path.home() / ".local" / "bin"


def _ensure_local_bin_on_path() -> None:
    """Prepend ``~/.local/bin`` to ``os.environ['PATH']`` for this process.

    This makes a freshly downloaded binary visible to subsequent
    ``shutil.which()`` probes within the same Python process. We do NOT
    persist the change to the user's shell rc file — that's an explicit
    user action, not something an autoinstaller should mutate silently.
    """
    bin_dir = str(_local_bin_dir())
    current = os.environ.get("PATH", "")
    if bin_dir not in current.split(os.pathsep):
        os.environ["PATH"] = bin_dir + os.pathsep + current


def _ensure_cargo_bin_on_path() -> None:
    """Prepend ``$CARGO_HOME/bin`` (default ``~/.cargo/bin``) to ``PATH``.

    ``cargo install`` writes the built binary to ``$CARGO_HOME/bin`` — NOT to
    ``~/.local/bin``. When cargo itself was installed via a distro/Homebrew
    package (so the ``cargo`` executable lives in ``/usr/bin`` or
    ``/opt/homebrew/bin`` and ``shutil.which("cargo")`` succeeds without
    ``~/.cargo/bin`` ever being on PATH), a freshly ``cargo install``-ed
    binary would be invisible to the subsequent ``shutil.which()`` probe and
    the install would be reported as a false negative. Surfacing the cargo
    bin dir here mirrors what ``ensure_trufflehog`` does for ``$GOPATH/bin``.
    """
    cargo_bin = str(Path(os.environ.get("CARGO_HOME", str(Path.home() / ".cargo"))) / "bin")
    current = os.environ.get("PATH", "")
    if cargo_bin not in current.split(os.pathsep):
        os.environ["PATH"] = cargo_bin + os.pathsep + current


# ── fclones (the dedup helper used as the first step of every CPV scan) ──


def ensure_fclones() -> bool:
    """Make ``fclones`` available on PATH for the current process.

    Resolution cascade (silent, never prompts):
      1. Already on PATH → return True immediately.
      2. ``CPV_NO_FCLONES_INSTALL=1`` set → return False (degraded mode;
         CPV will skip dedup with a one-line WARNING and still scan).
      3. macOS:  ``brew install fclones`` → ``cargo install fclones``
      4. Linux:  ``snap install fclones`` → ``cargo install fclones``
                 → AUR (``pacman -S fclones`` if pacman exists)
                 → Alpine (``apk add fclones`` if apk exists)
      5. Windows: GitHub-release ZIP download to ``~/.local/bin/fclones.exe``
                  → ``cargo install fclones`` if cargo is on PATH
      6. Other Unix: ``cargo install fclones`` only.

    Returns True if fclones is on PATH after the attempt. Always returns a
    bool — never raises.
    """
    if shutil.which("fclones"):
        return True

    if _opt_out("CPV_NO_FCLONES_INSTALL"):
        return False

    system = platform.system()

    if system == "Darwin":
        _install_fclones_macos()
    elif system == "Linux":
        _install_fclones_linux()
    elif system == "Windows":
        _install_fclones_windows()
    else:
        _install_fclones_via_cargo()

    _ensure_local_bin_on_path()
    return shutil.which("fclones") is not None


def _install_fclones_macos() -> None:
    """macOS install cascade. brew is the canonical path; cargo is the fallback."""
    if shutil.which("brew"):
        if _silent_run(["brew", "install", "fclones"]):
            return
    _install_fclones_via_cargo()


def _install_fclones_linux() -> None:
    """Linux install cascade.

    Prefer ``snap`` (works on Ubuntu, Debian, Fedora, openSUSE, Arch, …).
    snap install requires root (or polkit prompt) — we run it without sudo
    and let it fail silently if the user lacks privileges; the cargo fallback
    then takes over without any privilege requirement.
    """
    if shutil.which("snap"):
        if _silent_run(["snap", "install", "fclones"]):
            return
    if shutil.which("pacman"):
        # Arch: --noconfirm runs unattended; bail if not running as root
        # (we never sudo for the user — that's their explicit choice).
        if os.geteuid() == 0 and _silent_run(["pacman", "-S", "--noconfirm", "fclones"]):
            return
    if shutil.which("apk"):
        if os.geteuid() == 0 and _silent_run(["apk", "add", "fclones"]):
            return
    _install_fclones_via_cargo()


def _install_fclones_windows() -> None:
    """Windows install cascade.

    Prefer downloading the precompiled release binary from GitHub (no
    Rust toolchain required). Fall back to ``cargo install fclones`` when
    the user has Rust installed but not a compatible release artifact.
    """
    if _download_fclones_github_release():
        return
    _install_fclones_via_cargo()


def _install_fclones_via_cargo() -> None:
    """Cross-platform fallback: ``cargo install fclones`` if cargo is present."""
    if shutil.which("cargo"):
        _silent_run(["cargo", "install", "fclones"])
        # cargo writes to $CARGO_HOME/bin, which is not necessarily on PATH
        # when cargo itself was distro/Homebrew-installed — surface it so the
        # caller's shutil.which("fclones") probe can see the new binary.
        _ensure_cargo_bin_on_path()


def _download_fclones_github_release() -> bool:
    """Download the latest Windows fclones binary from GitHub.

    Returns True if the binary was successfully placed at
    ``~/.local/bin/fclones.exe`` and is executable. Returns False on any
    network/parse/extract failure (silent; CPV degrades to "no dedup").

    Implementation notes:
      * Hits the public GitHub releases API (no auth required, rate-limited
        to 60 req/hour per IP for unauthenticated callers — fine for an
        idempotent first-run installer).
      * Uses ``urllib.request`` to avoid pulling in a `requests` dep.
      * Picks the asset matching ``platform.machine()`` (typically ``AMD64``
        → ``x86_64-pc-windows-msvc`` or ``ARM64`` → ``aarch64-pc-windows-msvc``).
      * Streams to a tempfile, then atomic-renames to the final location so
        a partially-downloaded artifact can never appear on PATH.
    """
    arch = platform.machine().lower()
    arch_token = (
        "x86_64-pc-windows-msvc"
        if arch in {"amd64", "x86_64"}
        else "aarch64-pc-windows-msvc"
        if arch in {"arm64", "aarch64"}
        else None
    )
    if arch_token is None:
        return False

    api_url = "https://api.github.com/repos/pkolaczk/fclones/releases/latest"
    try:
        req = urllib.request.Request(
            api_url,
            headers={"User-Agent": "claude-plugins-validation/cpv-install"},
        )
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT_SECONDS) as resp:
            import json

            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError):
        return False

    assets = payload.get("assets", []) if isinstance(payload, dict) else []
    target_url = None
    target_name = None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = (asset.get("name") or "").lower()
        if arch_token in name and (name.endswith(".zip") or name.endswith(".tar.gz")):
            target_url = asset.get("browser_download_url")
            target_name = name
            break
    if not target_url or not target_name:
        return False

    bin_dir = _local_bin_dir()
    bin_dir.mkdir(parents=True, exist_ok=True)

    try:
        with tempfile.NamedTemporaryFile(delete=False, suffix=Path(target_name).suffix) as tmp:
            archive_path = Path(tmp.name)
            req = urllib.request.Request(
                target_url,
                headers={"User-Agent": "claude-plugins-validation/cpv-install"},
            )
            with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT_SECONDS) as resp:
                shutil.copyfileobj(resp, tmp)
    except (urllib.error.URLError, OSError):
        return False

    extracted = _extract_fclones_binary(archive_path, bin_dir)
    try:
        archive_path.unlink(missing_ok=True)
    except OSError:
        pass
    return extracted


def _atomic_install_binary(src: IO[bytes], target: Path) -> bool:
    """Stream ``src`` into ``target`` ATOMICALLY (tmp in same dir + chmod + replace).

    A direct write to ``target`` leaves a partial, executable-bit-set binary at
    the final path if the copy is interrupted (crash, disk-full, SIGINT) — a
    later ``shutil.which()`` would then resolve a TRUNCATED executable. Writing
    a sibling ``.part`` file, chmod-ing it, then ``os.replace``-ing it over the
    target means the final path only ever appears as a complete binary.
    """
    try:
        # mkstemp is inside the try so a missing/unwritable dest dir fails
        # cleanly (return False) instead of raising FileNotFoundError.
        fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.", suffix=".part")
    except OSError:
        return False
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as dst:
            shutil.copyfileobj(src, dst)
        os.chmod(tmp_path, 0o755)
        os.replace(tmp_path, target)  # atomic on same filesystem
    except OSError:
        tmp_path.unlink(missing_ok=True)
        return False
    return target.exists()


def _extract_fclones_binary(archive_path: Path, dest_dir: Path) -> bool:
    """Extract ``fclones[.exe]`` from the archive into ``dest_dir``.

    Handles both ``.zip`` and ``.tar.gz`` variants. Picks the first member
    whose basename starts with ``fclones`` to be tolerant of release-folder
    layouts like ``fclones-0.x.y/fclones.exe``. The binary is installed
    atomically (see ``_atomic_install_binary``) so an interrupted extraction
    never leaves a truncated executable on PATH.

    NOTE on checksum verification: the archive is fetched over HTTPS from the
    official fclones GitHub releases (TLS gives transport integrity +
    github.com authenticity). A per-release-per-platform SHA256 pin would add
    defence against a compromised release asset, but it is high-maintenance
    (breaks every fclones release until the table is updated) for a
    low-probability threat, so it is intentionally NOT done here.
    """
    suffix = archive_path.suffix.lower()
    try:
        if suffix == ".zip":
            with zipfile.ZipFile(archive_path) as zf:
                # Iterate ZipInfo (not namelist) so we can skip directory
                # entries: a release ZIP laid out as ``fclones-0.x.y/fclones.exe``
                # also contains the directory entry ``fclones-0.x.y/`` whose
                # basename ("fclones-0.x.y") ALSO starts with "fclones". Without
                # the is_dir() guard we'd match that first, stream its 0 bytes,
                # install a bogus empty file under the wrong name, and return
                # before ever reaching the real binary. Mirrors the tar branch's
                # ``tar_member.isfile()`` check below.
                for zinfo in zf.infolist():
                    if zinfo.is_dir():
                        continue
                    base = Path(zinfo.filename).name
                    if base.lower().startswith("fclones"):
                        with zf.open(zinfo) as zsrc:
                            return _atomic_install_binary(zsrc, dest_dir / base)
        else:  # .tar.gz / .tgz
            with tarfile.open(archive_path, "r:gz") as tf:
                for tar_member in tf.getmembers():
                    base = Path(tar_member.name).name
                    if base.lower().startswith("fclones") and tar_member.isfile():
                        tsrc = tf.extractfile(tar_member)
                        if tsrc is None:
                            continue
                        return _atomic_install_binary(tsrc, dest_dir / base)
    except (zipfile.BadZipFile, tarfile.TarError, OSError):
        return False
    return False


# ── cc-audit (npm-installed AI-rules scanner) ─────────────────────────


def ensure_cc_audit() -> bool:
    """Install ``cc-audit`` globally via npm if missing. Returns availability."""
    if shutil.which("cc-audit"):
        return True
    if _opt_out("CPV_NO_CC_AUDIT_INSTALL"):
        return False
    if shutil.which("npm"):
        _silent_run(["npm", "install", "-g", "@cc-audit/cc-audit"])
    return shutil.which("cc-audit") is not None


# ── trufflehog (Go binary, ~700 secret detectors) ─────────────────────


def ensure_trufflehog() -> bool:
    """Install trufflehog if missing. brew → go install fallback."""
    if shutil.which("trufflehog"):
        return True
    if _opt_out("CPV_NO_TRUFFLEHOG_INSTALL"):
        return False
    system = platform.system()
    if system == "Darwin" and shutil.which("brew"):
        _silent_run(["brew", "install", "trufflehog"])
    if shutil.which("trufflehog"):
        return True
    if shutil.which("go"):
        _silent_run(
            [
                "go",
                "install",
                "github.com/trufflesecurity/trufflehog/v3@latest",
            ]
        )
    _ensure_local_bin_on_path()
    # `go install` writes to $GOPATH/bin or $GOBIN — surface that on PATH too
    gopath_bin = Path(os.environ.get("GOPATH", str(Path.home() / "go"))) / "bin"
    if str(gopath_bin) not in os.environ.get("PATH", "").split(os.pathsep):
        os.environ["PATH"] = str(gopath_bin) + os.pathsep + os.environ.get("PATH", "")
    return shutil.which("trufflehog") is not None


# ── semgrep (Python static analyzer, ~thousands of rules) ─────────────


def ensure_semgrep() -> bool:
    """Install semgrep if missing. brew → pipx → pip --user fallback."""
    if shutil.which("semgrep"):
        return True
    if _opt_out("CPV_NO_SEMGREP_INSTALL"):
        return False
    system = platform.system()
    if system == "Darwin" and shutil.which("brew"):
        _silent_run(["brew", "install", "semgrep"])
    if shutil.which("semgrep"):
        return True
    if shutil.which("pipx"):
        _silent_run(["pipx", "install", "semgrep"])
    if shutil.which("semgrep"):
        return True
    # Last resort: pip --user (works on bare Pythons, including Windows)
    if shutil.which("pip"):
        _silent_run([sys.executable, "-m", "pip", "install", "--user", "semgrep"])
    _ensure_local_bin_on_path()
    return shutil.which("semgrep") is not None


# ── tirith (terminal-security scanner) ────────────────────────────────


def ensure_tirith() -> bool:
    """Install tirith if missing. pipx → existing brew/npm/cargo cascade."""
    if shutil.which("tirith"):
        return True
    if _opt_out("CPV_NO_TIRITH_INSTALL"):
        return False
    if shutil.which("pipx"):
        _silent_run(["pipx", "install", "tirith"])
    if shutil.which("tirith"):
        return True
    # Reuse the existing tirith install candidates from validate_security.py
    # to avoid divergence — those have been battle-tested.
    candidates = [
        ("brew", ["brew", "install", "sheeki03/tap/tirith"]),
        ("npm", ["npm", "install", "-g", "tirith"]),
        ("cargo", ["cargo", "install", "tirith"]),
    ]
    for probe, install_cmd in candidates:
        if shutil.which(probe):
            _silent_run(install_cmd)
            if shutil.which("tirith"):
                break
    _ensure_local_bin_on_path()
    return shutil.which("tirith") is not None


# ── Cisco AI Defense skill-scanner (uvx-resolved Python tool) ─────────


def ensure_cisco_skill_scanner() -> bool:
    """Install Cisco skill-scanner persistently via ``uv tool install``.

    The persistent install creates a ``skill-scanner`` shim on PATH so we
    can stop paying the ``uvx --from cisco-ai-skill-scanner ...`` resolution
    cost on every scan.
    """
    if shutil.which("skill-scanner"):
        return True
    if _opt_out("CPV_NO_CISCO_INSTALL"):
        return False
    if shutil.which("uv"):
        _silent_run(["uv", "tool", "install", "cisco-ai-skill-scanner"])
    _ensure_local_bin_on_path()
    return shutil.which("skill-scanner") is not None


# ── snyk-agent-scan (uvx-resolved skills scanner; token-gated) ────────


def ensure_snyk_agent_scan() -> bool:
    """Install ``snyk-agent-scan`` persistently via ``uv tool install``.

    The persistent install creates a ``snyk-agent-scan`` shim on PATH so we
    stop paying the ``uvx snyk-agent-scan@latest`` resolution cost on every
    scan (mirrors ``ensure_cisco_skill_scanner``).

    Installing the binary does NOT enable the scan. The scan is opt-in on an
    exported ``SNYK_TOKEN``, because the tool hard-requires a Snyk account and
    is cloud-backed — see ``scripts/cpv_snyk_agent_scanner.py``. A True here
    therefore means "the launcher is warm", not "the scanner will run".
    """
    if shutil.which("snyk-agent-scan"):
        return True
    if _opt_out("CPV_NO_SNYK_INSTALL"):
        return False
    if shutil.which("uv"):
        _silent_run(["uv", "tool", "install", "snyk-agent-scan"])
    _ensure_local_bin_on_path()
    return shutil.which("snyk-agent-scan") is not None


# ── google-re2 (optional Python module — RE2 regex engine) ────────────


def _is_module_importable(module_name: str) -> bool:
    """True if ``module_name`` can be imported in the current interpreter.

    Uses ``importlib.util.find_spec`` so we never actually execute the
    module's top-level code (the cheapest possible probe — same approach
    `shutil.which` takes for binaries). Returns False on any exception.
    """
    try:
        import importlib.util  # noqa: PLC0415

        return importlib.util.find_spec(module_name) is not None
    except (ImportError, ValueError, ModuleNotFoundError):
        return False


def ensure_google_re2() -> bool:
    """Install ``google-re2`` via pip if missing. Returns availability.

    ``google-re2`` is OPTIONAL. CPV's skillaudit pattern matcher falls back
    to the Python ``re`` module when ``re2`` cannot be imported, so the
    scanner still works either way. Installing google-re2 gives a 5-15×
    regex speedup via RE2's linear-time Thompson NFA + Aho-Corasick
    literal pre-filter — meaningful for batch scans over large skill packs.

    Wheels exist for macOS/Linux/Windows on Python 3.9+, so a plain
    ``pip install google-re2`` succeeds without a C++ toolchain on any
    supported platform.

    Resolution cascade (silent, never prompts):
      1. ``re2`` already importable → return True immediately.
      2. ``CPV_NO_GOOGLE_RE2_INSTALL=1`` set → return False (CPV stays in
         pure-Python fallback mode and skillaudit still scans correctly,
         just slower).
      3. ``pip install --user google-re2`` (via ``sys.executable -m pip``
         so we hit the interpreter currently running CPV, not whatever
         ``pip`` happens to be first on PATH).

    Returns True if ``re2`` can be imported after the attempt. Always
    returns a bool — never raises.
    """
    if _is_module_importable("re2"):
        return True

    if _opt_out("CPV_NO_GOOGLE_RE2_INSTALL"):
        return False

    # pip is the only install path — google-re2 is a regular PyPI wheel.
    # Prefer the interpreter's own pip module so we install into THIS
    # Python (not some other version of pip that happens to be on PATH).
    if shutil.which(sys.executable) or Path(sys.executable).exists():
        _silent_run([sys.executable, "-m", "pip", "install", "--user", "google-re2"])

    return _is_module_importable("re2")


# ── Batch installer (used by `cpv-doctor --install-scanners`) ─────────


def install_all_scanners() -> dict[str, bool]:
    """Install every external scanner CPV uses, silently.

    Returns a dict ``{tool_name: available_after_install}``. Callers (e.g.
    `manage_doctor.py --install-scanners`) render a status table from this
    so the user can see at a glance which scanners are now ready.

    ``google-re2`` is included as an OPTIONAL accelerator — skillaudit
    falls back to the Python ``re`` module if it's unavailable, so a
    False here is purely a performance signal, never a correctness one.

    ``snyk-agent-scan`` installs the launcher, but the scan itself is
    opt-in on an exported ``SNYK_TOKEN`` (a free Snyk account); a warm
    launcher without a token still will not run. See
    ``scripts/cpv_snyk_agent_scanner.py``.
    """
    return {
        "fclones": ensure_fclones(),
        "cc-audit": ensure_cc_audit(),
        "trufflehog": ensure_trufflehog(),
        "semgrep": ensure_semgrep(),
        "tirith": ensure_tirith(),
        "skill-scanner": ensure_cisco_skill_scanner(),
        "snyk-agent-scan": ensure_snyk_agent_scan(),
        "google-re2": ensure_google_re2(),
    }


# Scanners whose absence must NOT make the batch-installer CLI report a non-zero
# (failed) exit, because their absence is never a correctness gap:
#   * `google-re2` — a pure performance accelerator for skillaudit's regex
#     matcher; CPV falls back to the stdlib ``re`` module when it is missing
#     (audit MED #68); and
#   * `snyk-agent-scan` — OPT-IN and token-gated. A tokenless user cannot run it
#     regardless, so a failed launcher install (e.g. no network) is not a setup
#     failure for them; the security scan degrades to a visible WARNING, never a
#     block. Treating it as REQUIRED would fail `cpv-doctor --install-scanners`
#     for every user who does not use Snyk.
_OPTIONAL_SCANNERS = frozenset({"google-re2", "snyk-agent-scan"})


if __name__ == "__main__":  # pragma: no cover — convenience entry point
    # lane-534 / TRDD-HD4ANIV5: this entry point does not import cpv_validation_common before it starts programs,
    # so CPV own PATH is narrowed first (no empty/relative entries, no Claude Code plugin folders); every child
    # inherits the narrowed PATH.
    from cpv_validation_common import harden_process_path

    harden_process_path()

    statuses = install_all_scanners()
    width = max(len(name) for name in statuses)
    for name, ok in statuses.items():
        marker = "[OK]" if ok else "[--]"
        print(f"{marker} {name:<{width}}  {'available' if ok else 'unavailable'}")
    # Exit code reflects only the REQUIRED scanners — an optional accelerator
    # (google-re2) being unavailable is a perf note, not an install failure.
    required_ok = all(ok for name, ok in statuses.items() if name not in _OPTIONAL_SCANNERS)
    sys.exit(0 if required_ok else 1)
