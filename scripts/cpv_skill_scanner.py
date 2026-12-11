#!/usr/bin/env python3
"""Cisco AI Defense skill-scanner wrapper.

Invokes https://github.com/cisco-ai-defense/skill-scanner via `uvx` and
adapts its findings into CPV's ValidationReport. Programmatic-only mode:
NO API-key-requiring engines (no LLM, no Meta, no VirusTotal, no AI Defense
cloud). Uses the local engines: Static (YAML+YARA), Bytecode, Pipeline,
and Behavioral (AST dataflow).

Why uvx and not pip-install: keeps the dependency surface zero in the CPV
repo, runs the scanner in an isolated env, and the Cisco package and its
~90 transitive deps stay out of the CPV install surface. Cached after
first invocation.

Reference scan command (assembled by `build_scan_command()`):
    uvx --from cisco-ai-skill-scanner skill-scanner scan-all <plugin>
        --recursive
        --lenient                  # tolerate Claude Code .claude/commands/*.md
        --policy balanced          # default risk preset
        --format json
        --output-json <path>       # findings written here, then parsed
        --use-behavioral           # AST dataflow (no API key); default on
        --use-trigger              # trigger analysis (no API key); default on

        Process cleanup (issue #276): the scanner runs in its own process group, which is
        killed on timeout, by the validate watchdog, at interpreter exit and by SIGTERM/SIGINT
        handlers (installed lazily from the main thread at the first scanner start). On POSIX
        the scanner is started through scripts/cpv_orphan_guard.py, which kills the group when
        the CPV process dies for any reason, SIGKILL included (pipe EOF, no handler needed).
        Known limit: on Windows a hard kill of the CPV process still orphans the scanner.

"""

from __future__ import annotations

import atexit
import errno
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cpv_validation_common import safe_which

# Severity mapping from Cisco (lowercase) to CPV ValidationReport levels.
# Cisco uses: critical / high / medium / low / info.
# CPV uses: critical / major / minor / nit / info.
_CISCO_TO_CPV_SEVERITY: dict[str, str] = {
    "critical": "critical",
    "high": "major",
    "medium": "minor",
    "low": "nit",
    "info": "info",
}

# Bounded execution: the scanner clones, indexes, runs YARA, etc.
# Default 10 minutes covers most plugin sizes (cold-start uvx download
# of the ~90 transitive deps eats the first 60-120s on a fresh machine).
# Override via CPV_CISCO_SCAN_TIMEOUT_S=<seconds> for very large trees.
DEFAULT_TIMEOUT_SECONDS = int(os.environ.get("CPV_CISCO_SCAN_TIMEOUT_S", "600"))

# Pinned to a major-version range. Bumping this is an explicit decision so
# that a Cisco breaking change doesn't silently alter scan behaviour.
_CISCO_PACKAGE_SPEC = "cisco-ai-skill-scanner"


@dataclass(frozen=True)
class CiscoFinding:
    """One normalised finding from skill-scanner JSON output."""

    severity: str  # CPV-canonical: critical/major/minor/nit/info
    rule_id: str  # Cisco rule ID (e.g. "static.prompt_injection.v1")
    message: str  # Human-readable finding text
    file_path: str  # Relative path inside the scanned plugin
    line_number: int | None  # 1-indexed line, None if not applicable
    raw: dict[str, Any]  # Original Cisco finding object (for debugging)


@dataclass(frozen=True)
class CiscoScanResult:
    """Aggregate result of one `skill-scanner scan-all` invocation."""

    invoked: bool  # True iff uvx ran the scanner to completion
    findings: tuple[CiscoFinding, ...]
    skipped_reason: str  # Empty when invoked; explains why otherwise
    raw_stdout: str  # Captured stdout (JSON when invoked OK)
    raw_stderr: str  # Captured stderr (diagnostics)
    exit_code: int  # subprocess exit code; -1/-2/-3 when not started or timed out; the real code when it exited non-zero with no report


# Issue #276: subprocess.run(timeout=...) kills only the direct child (uvx). The
# Python scanner it spawned kept running for 1h25m at 4.4 GB / 327% CPU after
# CPV had given up on it. The scanner is therefore started as the leader of its
# own process group / session, tracked here, and the WHOLE group is killed on
# timeout, on watchdog expiry (cpv_watchdog._reap_children) and at interpreter exit.
_live_scanners: set[subprocess.Popen[str]] = set()
# RLock, not Lock: the SIGTERM/SIGINT handler runs in the main thread and calls
# kill_live_scanner_groups(); if the signal lands while the main thread already holds this
# lock (registering/discarding a child), a plain Lock would self-deadlock.
_live_scanners_lock = threading.RLock()
# Issue #276 (SIGKILL): the guard that kills the scanner group when this process dies (POSIX).
_ORPHAN_GUARD = Path(__file__).resolve().with_name("cpv_orphan_guard.py")
_UNGUARDED_NOTICE = (
    "cpv_skill_scanner: orphan guard missing; the scanner runs without protection against a killed CPV process"
)


def _kill_process_group(proc: subprocess.Popen[str]) -> None:
    """Kill ``proc`` and every descendant that stayed in its process group."""
    if sys.platform == "win32":
        proc.kill()
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, check=False)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _path_is_inside(child: str | Path, parent: str | Path) -> bool:
    """True when ``child`` is ``parent`` or below it, after resolving symlinks on both."""
    c = os.path.realpath(child)
    p = os.path.realpath(parent)
    return c == p or c.startswith(p.rstrip(os.sep) + os.sep)


def _run_in_own_process_group(
    cmd: list[str], timeout: float, *, cwd: str | None = None
) -> subprocess.CompletedProcess[str]:
    """Run ``cmd`` like ``subprocess.run`` but kill its whole process tree on timeout.

    Raises ``subprocess.TimeoutExpired`` (carrying the partial output) exactly as
    ``subprocess.run`` does, so callers keep their existing handling.

    ``cwd`` is the working directory of the child (TRDD-DH9JVMUC). run_cisco_scan always
    passes a temp dir outside the scanned plugin: `uv run` discovers project files and a .venv
    from its cwd, so a launcher whose cwd is inside the plugin could let the plugin steer it.
    """
    # Issue #276: install the SIGTERM/SIGINT reapers before the first child exists.
    _install_signal_reapers()
    write_fd: int | None = None
    if sys.platform == "win32":
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
            cwd=cwd,
        )
    elif _ORPHAN_GUARD.is_file():
        # Issue #276 (SIGKILL): no handler runs when this process is SIGKILLed, so the scanner is
        # started through cpv_orphan_guard.py as leader of a new session. The guard holds the read
        # end of a pipe whose write end only this process holds (os.pipe fds are close-on-exec, so
        # no other child inherits it); when this process dies for any reason the kernel closes it,
        # the guard reads EOF and kills the whole group. The guard is the group leader, so
        # killpg(proc.pid) below still kills guard + scanner + descendants on timeout/atexit/signal.
        # The guard always starts, so resolve the binary here to keep FileNotFoundError (exit -3), and
        # hand the guard an ABSOLUTE path: the guard refuses anything else before exec.
        resolved = safe_which(cmd[0])
        if resolved is None:
            raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), cmd[0])
        guarded_cmd = [os.path.abspath(resolved), *cmd[1:]]
        read_fd, write_fd = os.pipe()
        try:
            proc = subprocess.Popen(
                [sys.executable, "-I", str(_ORPHAN_GUARD), str(read_fd), "--", *guarded_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
                pass_fds=(read_fd,),
                cwd=cwd,
            )
        except BaseException:
            os.close(write_fd)
            raise
        finally:
            os.close(read_fd)
    else:
        # Guard file missing (broken install): run the scan unguarded, as before #276 SIGKILL fix,
        # rather than skip it; the timeout/atexit/signal group kill still applies. Say so on stderr
        # (fixed text, no path) so the lost SIGKILL protection is not silent.
        print(_UNGUARDED_NOTICE, file=sys.stderr)
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            start_new_session=True,
            cwd=cwd,
        )
    # Known window (issue #276): a SIGTERM/SIGINT delivered after Popen returns but before the
    # add() below runs the reaper with this child still unregistered. When the guard is in use the
    # process then dies, its pipe end closes and the guard kills the group anyway.
    with _live_scanners_lock:
        _live_scanners.add(proc)
    try:
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_process_group(proc)
            stdout, stderr = proc.communicate()
            raise subprocess.TimeoutExpired(cmd, timeout, output=stdout, stderr=stderr) from None
        return subprocess.CompletedProcess(cmd, proc.returncode, stdout, stderr)
    finally:
        with _live_scanners_lock:
            _live_scanners.discard(proc)
        if write_fd is not None:
            # If the guard is still running, closing our end makes it kill its group.
            os.close(write_fd)


def kill_live_scanner_groups() -> None:
    """Kill every scanner process group still running. Never raises.

    Called from ``atexit``, from the SIGTERM/SIGINT handlers and from the validate
    watchdog's reaper so a normal exit, an exception exit, a terminating signal or a
    watchdog abort leaves no scanner grandchild behind (issue #276).
    """
    with _live_scanners_lock:
        procs = list(_live_scanners)
    for proc in procs:
        try:
            _kill_process_group(proc)
        except Exception:  # noqa: BLE001, S110 — exit path, must not raise
            pass


atexit.register(kill_live_scanner_groups)

# Issue #276: atexit does not run when the process is killed by the default SIGTERM action,
# so a SIGTERM left the scanner group orphaned (PPID 1). The handlers below reap the groups,
# then let the signal take its normal effect (never swallowed). SIGKILL cannot be caught at
# all: on POSIX cpv_orphan_guard.py covers it (see _run_in_own_process_group). Installed lazily
# from the first scanner start, not at import, so importing this module has no side effect.
_signal_handlers_installed = False
_previous_signal_handlers: dict[int, Any] = {}


def _reap_then_chain_signal(signum: int, frame: Any) -> None:
    """Signal handler: kill live scanner groups, then run the previous disposition."""
    kill_live_scanner_groups()
    previous = _previous_signal_handlers.get(signum, signal.SIG_DFL)
    if callable(previous):
        # SIGINT: the default handler raises KeyboardInterrupt; any other chained handler runs as before.
        previous(signum, frame)
        return
    # Previous was SIG_DFL: restore it and re-send so the exit status is the normal signal death.
    signal.signal(signum, signal.SIG_DFL)
    os.kill(os.getpid(), signum)


def _install_signal_reapers() -> None:
    """Install the SIGTERM/SIGINT reaper handlers once, from the main thread only."""
    global _signal_handlers_installed  # noqa: PLW0603
    if _signal_handlers_installed or threading.current_thread() is not threading.main_thread():
        return
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(signum)
        if previous is signal.SIG_IGN or previous is None:
            continue  # deliberately ignored (or not installed from Python): leave it alone
        _previous_signal_handlers[signum] = previous
        signal.signal(signum, _reap_then_chain_signal)
    _signal_handlers_installed = True


def is_uvx_available() -> bool:
    """True iff a launcher for the Cisco skill-scanner is available.

    v2.48 — accepts EITHER the persistent ``skill-scanner`` binary (created
    by ``uv tool install cisco-ai-skill-scanner``) OR the ephemeral ``uvx``
    fallback. The persistent path skips the ~5-10s uvx resolution cost on
    every scan, which dominates the per-target startup overhead in
    marketplace bulk scans.
    """
    return safe_which("skill-scanner") is not None or safe_which("uvx") is not None


def build_scan_command(
    plugin_path: Path,
    *,
    json_output_path: Path,
    policy: str = "balanced",
    use_behavioral: bool = True,
    use_trigger: bool = True,
    package_spec: str = _CISCO_PACKAGE_SPEC,
) -> list[str]:
    """Build the argv for the programmatic-only scan.

    Programmatic-only means:
    - NO --use-llm (needs SKILL_SCANNER_LLM_API_KEY)
    - NO --enable-meta (needs an LLM key)
    - NO --use-virustotal (needs VIRUSTOTAL_API_KEY)
    - NO --use-aidefense (needs AI_DEFENSE_API_KEY)

    The `--lenient` flag is REQUIRED for Claude Code plugins because they
    don't ship a `SKILL.md`; the scanner falls back to scanning markdown
    files in the directory.

    v2.48 — prefers the persistent ``skill-scanner`` binary (installed via
    ``uv tool install cisco-ai-skill-scanner``) over the ephemeral
    ``uvx --from cisco-ai-skill-scanner skill-scanner`` resolution. The
    persistent path saves ~5-10s of resolve cost per invocation, which
    matters in marketplace bulk scans that spawn N invocations.
    """
    if safe_which("skill-scanner"):
        # Persistent install path — direct binary call.
        prefix: list[str] = ["skill-scanner"]
    else:
        # Ephemeral uvx fallback — slower but works without a prior install.
        prefix = ["uvx", "--from", package_spec, "skill-scanner"]

    cmd: list[str] = prefix + [
        "scan-all",
        str(plugin_path),
        "--recursive",
        "--lenient",
        "--policy",
        policy,
        "--format",
        "json",
        "--output-json",
        str(json_output_path),
    ]
    if use_behavioral:
        cmd.append("--use-behavioral")
    if use_trigger:
        cmd.append("--use-trigger")
    return cmd


def parse_findings(json_blob: str | bytes | dict[str, Any]) -> tuple[CiscoFinding, ...]:
    """Convert skill-scanner JSON output into ordered CiscoFinding tuples.

    The scanner's JSON shape is `{"results": [{"skill_name": ..., "findings": [...]}, ...]}`.
    Each finding has at minimum: severity, rule_id, message, location.file, location.line.
    Older builds may emit `severity_level` instead of `severity`; both forms are read.
    """
    if isinstance(json_blob, (str, bytes)):
        data = json.loads(json_blob)
    else:
        data = json_blob

    findings: list[CiscoFinding] = []
    for result in _iter_results(data):
        for raw_finding in result.get("findings", ()):
            findings.append(_normalise_finding(raw_finding))
    return tuple(findings)


def _iter_results(data: dict[str, Any]) -> Iterable[dict[str, Any]]:
    """Yield per-skill result dicts regardless of top-level shape variation."""
    if not isinstance(data, dict):
        return
    if isinstance(data.get("results"), list):
        yield from data["results"]
        return
    # Single-skill scan emits a flat result without the "results" wrapper.
    if "findings" in data:
        yield data


def _normalise_finding(raw: dict[str, Any]) -> CiscoFinding:
    """Map one Cisco finding object to a CiscoFinding dataclass."""
    severity_raw = (raw.get("severity") or raw.get("severity_level") or "info").lower()
    severity = _CISCO_TO_CPV_SEVERITY.get(severity_raw, "minor")

    rule_id = raw.get("rule_id") or raw.get("ruleId") or raw.get("id") or "cisco.unknown"

    message = raw.get("message") or raw.get("description") or raw.get("title") or ""
    if not isinstance(message, str):
        message = str(message)

    location = raw.get("location") or {}
    file_path = location.get("file") or location.get("file_path") or raw.get("file") or ""
    line_raw = location.get("line") or location.get("line_number") or raw.get("line")
    try:
        line_number: int | None = int(line_raw) if line_raw is not None else None
    except (TypeError, ValueError):
        line_number = None

    return CiscoFinding(
        severity=severity,
        rule_id=str(rule_id),
        message=message,
        file_path=str(file_path),
        line_number=line_number,
        raw=raw,
    )


def run_cisco_scan(
    plugin_path: Path,
    *,
    timeout_seconds: int = DEFAULT_TIMEOUT_SECONDS,
    policy: str = "balanced",
    use_behavioral: bool = True,
    use_trigger: bool = True,
) -> CiscoScanResult:
    """Invoke the Cisco scanner and return parsed findings.

    Returns a CiscoScanResult.invoked == False when uvx is missing or the
    invocation crashes — the caller should treat that as "scanner skipped",
    NOT as "no findings". Distinguishing those two cases is critical for
    CI gating decisions.
    """
    if not is_uvx_available():
        return CiscoScanResult(
            invoked=False,
            findings=(),
            skipped_reason="uvx not on PATH; install uv to enable Cisco skill-scanner",
            raw_stdout="",
            raw_stderr="",
            exit_code=-1,
        )

    # The scanner's JSON output goes to a temp dir OUTSIDE the scanned tree.
    # It used to be written to <plugin>/.cpv-cisco-scan.json and then read and
    # unlinked, so a file the target shipped under that name was parsed as
    # scanner findings and deleted from the target. Nothing inside plugin_path
    # is ever read, written or deleted here (TRDD-N4GLZXZ6).
    # ignore_cleanup_errors: uvx's grandchild can outlive the timeout kill and still
    # hold files in this dir; a failed cleanup must not turn a skipped scan into a crash.
    # TRDD-DH9JVMUC: `uv run` discovers project files (pyproject.toml, uv.toml, .python-version,
    # .venv) from its working directory. Measured on uv 0.13.9 with VIRTUAL_ENV unset: `uv run`
    # executes an interpreter planted in the cwd's .venv, even with --isolated --no-project
    # --no-config; uvx does not, and was measured ignoring a planted uv.toml and .python-version.
    # So never let the plugin under scan be the launcher cwd: the scanner is started in
    # tmp_dir instead, so the target goes in as an ABSOLUTE path (os.path.abspath, not resolve(),
    # to keep the path the caller named): a relative target such as "." would point at tmp_dir
    # once the cwd moves.
    abs_plugin_path = Path(os.path.abspath(plugin_path))
    if _path_is_inside(tempfile.gettempdir(), abs_plugin_path):
        # TMPDIR points inside the target: no launch cwd outside it is available, and
        # creating the temp dir would write into the target. Checked BEFORE anything is created.
        return CiscoScanResult(
            invoked=False,
            findings=(),
            skipped_reason="the temp dir is inside the scanned plugin; set TMPDIR outside it to run the scan",
            raw_stdout="",
            raw_stderr="",
            exit_code=-1,
        )
    with tempfile.TemporaryDirectory(prefix="cpv-cisco-", ignore_cleanup_errors=True) as tmp_dir:
        json_path = Path(tmp_dir) / "cisco-scan.json"
        cmd = build_scan_command(
            abs_plugin_path,
            json_output_path=json_path,
            policy=policy,
            use_behavioral=use_behavioral,
            use_trigger=use_trigger,
        )

        try:
            # issue #276: subprocess.run killed only uvx on timeout, leaving the
            # Python scanner grandchild running for hours; run it in its own
            # process group so the whole tree is killed. TRDD-DH9JVMUC: cwd=tmp_dir, never
            # the caller cwd, which may sit inside the plugin under scan.
            completed = _run_in_own_process_group(cmd, timeout_seconds, cwd=tmp_dir)
        except subprocess.TimeoutExpired as exc:
            return CiscoScanResult(
                invoked=False,
                findings=(),
                skipped_reason=f"Cisco scan timed out after {timeout_seconds}s",
                raw_stdout=exc.stdout.decode() if isinstance(exc.stdout, bytes) else (exc.stdout or ""),
                raw_stderr=exc.stderr.decode() if isinstance(exc.stderr, bytes) else (exc.stderr or ""),
                exit_code=-2,
            )
        except FileNotFoundError as exc:
            return CiscoScanResult(
                invoked=False,
                findings=(),
                skipped_reason=f"uvx invocation failed: {exc}",
                raw_stdout="",
                raw_stderr=str(exc),
                exit_code=-3,
            )

        findings: tuple[CiscoFinding, ...] = ()
        report_parsed = False
        if json_path.is_file():
            try:
                findings = parse_findings(json_path.read_text(encoding="utf-8"))
                report_parsed = True
            except (json.JSONDecodeError, OSError):
                findings = ()
        elif completed.stdout.strip().startswith("{"):
            # Some skill-scanner builds emit JSON to stdout when --output-json
            # is set but the file write fails (e.g. read-only fs); fall back.
            try:
                findings = parse_findings(completed.stdout)
                report_parsed = True
            except json.JSONDecodeError:
                findings = ()

        if completed.returncode != 0 and not report_parsed:
            # Lane C review C3: a non-zero exit with no parsable report means the scan did not
            # run. Through cpv_orphan_guard.py (issue #276) a scanner that cannot be exec-ed
            # exits 127 and a refused argv exits 3; a killed guard gives a negative code; a
            # crashed scanner exits non-zero without writing JSON. Reporting any of these as
            # invoked=True with no findings made validate_security record the step as RAN with
            # 0 findings. invoked=False gives the INFO "skipped" row (step SKIPPED), as the
            # FileNotFoundError path did before the guard. A non-zero exit WITH a report keeps
            # its findings (the scanner may exit non-zero when it finds something). Fixed text:
            # scanner stderr is never copied into the report (it may carry host paths).
            hints = {3: " (orphan guard refused the command)", 127: " (the scanner could not be started)"}
            hint = hints.get(completed.returncode, "")
            return CiscoScanResult(
                invoked=False,
                findings=(),
                skipped_reason=f"scanner invocation failed: exited {completed.returncode} with no report{hint}",
                raw_stdout=completed.stdout,
                raw_stderr=completed.stderr,
                exit_code=completed.returncode,
            )

        return CiscoScanResult(
            invoked=True,
            findings=findings,
            skipped_reason="",
            raw_stdout=completed.stdout,
            raw_stderr=completed.stderr,
            exit_code=completed.returncode,
        )


def report_findings(
    result: CiscoScanResult,
    plugin_path: Path,
    report: Any,
    should_skip: "Callable[[str, int | None], bool] | None" = None,
) -> int:
    """Adapt a CiscoScanResult into ValidationReport.<severity>(...) calls.

    Returns the count of findings appended (0 if the scanner was skipped
    or if `should_skip` filtered every finding out).

    The `report` argument is duck-typed against ValidationReport — only
    `.critical(msg, file, line)`, `.major(...)`, `.minor(...)`, `.nit(...)`,
    `.info(...)` are required, matching the existing CPV report API.

    `should_skip` is the per-finding filter callback. Signature:
    `(absolute_or_relative_file_path: str, line: int | None) -> bool`.
    Return True to drop the finding. Used by CPV's main() to wire in the
    self-scan / vendored-dep / dev-scratch / test-file / corpus filters
    so the Cisco scanner doesn't surface CPV's own rule catalogs as
    findings when CPV is scanning itself. The callback receives the
    finding's REPORTED file path verbatim (already a string); CPV's
    helpers handle abs↔rel normalisation internally.

    Without a callback every finding is reported — keeps the wrapper
    stand-alone usable outside CPV.
    """
    if not result.invoked:
        # Scanner was unavailable or timed out: surface as INFO so the
        # operator knows external coverage was missing for this run. No source
        # line is passed because this is a run-level diagnostic, not a
        # finding anchored to a file line (info() does accept an optional
        # line for findings that have one — see the loop below).
        report.info(
            f"Cisco skill-scanner skipped — {result.skipped_reason}",
            "<external-scanner>",
        )
        return 0

    appended = 0
    for finding in result.findings:
        line = finding.line_number
        rel_file = _relativise(finding.file_path, plugin_path)
        # Apply the host's filter chain. The full reported file path
        # (which may be absolute) is passed first because CPV's
        # cpv_self_scan_skip uses substring matching that works on
        # both abs and rel forms.
        if should_skip is not None and should_skip(finding.file_path or rel_file, line):
            continue
        message = f"[cisco {finding.rule_id}] {finding.message}".strip()
        if finding.severity == "info":
            # info() is called with (message, file) only — NOT because it
            # rejects a line (the real ValidationReport.info() does accept an
            # optional ``line``), but to stay compatible with duck-typed
            # report objects whose info() omits the line parameter. Cisco
            # info-severity findings are run-level/coverage notes where the
            # source line carries little value, so dropping it is acceptable.
            # (Unifying this with the getattr path below would let info
            # findings keep their line, but requires every duck-typed report
            # to accept the 3-arg info() — see cross-file finding.)
            report.info(message, rel_file)
        else:
            method = getattr(report, finding.severity, None) or report.minor
            method(message, rel_file, line)
        appended += 1
    return appended


def _relativise(file_path: str, plugin_root: Path) -> str:
    """Return a path relative to plugin_root if possible, else the original."""
    if not file_path:
        return "<unknown>"
    candidate = Path(file_path)
    try:
        return str(candidate.relative_to(plugin_root))
    except ValueError:
        pass
    # TRDD-DH9JVMUC: the scanner now gets an absolute target, so it reports absolute
    # paths even when the caller named the plugin relatively (e.g. "."). Retry against
    # the absolute root so the report keeps the plugin-relative path, not a host path.
    try:
        return str(candidate.relative_to(os.path.abspath(plugin_root)))
    except ValueError:
        pass
    # The caller may name the plugin through a symlink while the scanner reports real
    # paths (or the reverse): compare both sides resolved, or the host path would leak.
    # relative_to never yields a ".." path, so a file outside the plugin stays as given.
    try:
        return str(Path(os.path.realpath(candidate)).relative_to(os.path.realpath(plugin_root)))
    except (ValueError, OSError):
        return file_path
