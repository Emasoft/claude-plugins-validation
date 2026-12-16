#!/usr/bin/env python3
"""Mods native parity: CPV module-body rules C1-C9 against `claude plugin validate`.

TRDD-29QP66H2 (owner decision "Both"): the offline lexical scanner of CPV is the gate for mod
module bodies; native `claude plugin validate --json` is an extra cross-check that runs in CI only
(.github/workflows/mods-native-parity.yml). This driver runs both on every case of
tests/fixtures/mods_native_parity/cases and compares them rule by rule.

CPV side: validate_plugin.validate_manifest and validate_plugin.validate_hooks, in process, the
calls the real validator makes for these rules. Native side: `claude plugin validate <case> --json`
(static: native never executes the module).

Each message is tagged with a rule by the sentence both sides print (CPV quotes native). Per case
and rule:
  both         CPV and native report it.
  native-only  CPV under-detects (it fails open on input it cannot read): information.
  CPV-only     CPV reports a rule native does not: a false finding, it FAILS the gate.
Where both report C1, C5 or C6, the C1 sentences, the C1/C5 lines and the C6 references are compared
as well; a CPV value native does not give FAILS the gate.

Modes:
  gate    (default) the CLI must be the version the manifest names; fails on a CPV-only finding and
          on a native verdict that differs from the manifest.
  drift   any CLI version; prints every difference and exits 0; when the CLI is not the release the C1 event table is
          pinned to (EVENT_TABLE_CLAUDE_VERSION) it also prints a `::warning` annotation. The CLI exposes no event-name list
          (probed on 2.1.332: `plugin validate` and `plugin test` write no types file, which needs a
          loaded session, and the npm package ships only sdk-tools.d.ts, the tool inputs), so drift
          compares native verdicts only: an event the CLI removed or renamed shows as a verdict change
          of the case e-all-events, an event the CLI added is not seen.
  record  runs native on every case and writes the manifest (verdict and native rules per case).

Exit codes: 0 pass; 1 parity failure (gate mode only); 2 the CLI cannot be used as the oracle (not
found, asks for login, prints no validation JSON, times out, gives one verdict on every case although
the manifest has both, or in gate mode it is not the manifest version); 3 bad input (manifest,
fixtures, usage). Exit 2 outranks 1, so an unusable CLI never reads as changed verdicts, nor as a pass.

Usage: uv run python scripts/cpv_mods_native_parity.py [--mode gate|drift|record] [--jobs N] [--out FILE]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Iterable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NoReturn

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# TRDD-29QP66H2 (C1 pin): the driver reads the table's pinned release from the scanner itself, never a second copy.
from cpv_mod_register_scan import EVENT_TABLE_CLAUDE_VERSION  # noqa: E402

REPO_ROOT = SCRIPTS_DIR.parent
DEFAULT_FIXTURES = REPO_ROOT / "tests" / "fixtures" / "mods_native_parity"
MANIFEST_SCHEMA = 1

EXIT_PASS = 0
EXIT_PARITY_FAIL = 1
EXIT_CLI_UNUSABLE = 2
EXIT_BAD_INPUT = 3

RULE_CODES = ("C1", "C2", "C3", "C4", "C5", "C6", "C7", "C8", "C9")
RULE_MEANINGS = {
    "C1": "unknown event or bad pattern in on(...)",
    "C2": "telemetry hook on the \"anthropic\" stream (no collector named)",
    "C3": "hook on a streaming event that is not an async generator",
    "C4": "import a hooks module may not make (package, node:, dynamic, outside, missing, not code)",
    "C5": "$ used through an alias, a computed access or as a value",
    "C6": "$.state reference the types contract does not declare in PluginState",
    "C7": "top-level export in the types .d.ts that is not a type or interface",
    "C8": "missing or bad Client module of a ui element",
    "C9": "more than 2000 nested scopes",
}

# One sentence per rule, the words BOTH sides print: CPV quotes the native sentence in its message, so
# one table tags both (parity2.py of the batch-2 evidence, plus C2 C3 C4 C9 of batch 1). C2 differs in
# number (native "its hooks stand on", CPV "the hook on ... stands on"), so only the shared tail is used.
_RULE_SENTENCES: dict[str, re.Pattern[str]] = {
    "C1": re.compile(r"is not an event|is not a pattern:"),
    "C2": re.compile(r"on the telemetry stream \"anthropic\""),
    "C3": re.compile(r"is not an async generator"),
    "C4": re.compile(r"cannot import \"|a dynamic import\(\)"),
    "C5": re.compile(r"is used as a value|member access on \$|\$ itself is|\$\.plugin is used other than"),
    "C6": re.compile(r" is not declared: "),
    "C7": re.compile(r"`export` at the top level is followed by"),
    "C8": re.compile(r"Client module"),
    "C9": re.compile(r"nested too deep to scan"),
}
# No message family is excluded on the CPV side either: a CPV message that says a rule sentence counts
# as that rule wherever it comes from, so a mis-tag shows as a CPV-only failure, never as a quiet pass.
# CPV levels that state a finding. INFO (C3-undecided: "could not statically decide", run native) and
# PASSED claim nothing.
FINDING_LEVELS = frozenset({"CRITICAL", "MAJOR", "MINOR", "NIT", "WARNING"})

# Native prints a missing Client module as "<plugin>: <D>/hooks/x.js: no such file", without the words
# "Client module"; a missing hooks module prints the same shape, so a path listed in hooks.json is not C8.
# Either slash, so a Windows path (verified only on macOS; CI is Linux) is read the same way.
_NATIVE_NO_SUCH_FILE = re.compile(r"^[^:]+: <D>[\\/](\S+): no such file$")
_NATIVE_LINE = re.compile(r"[\\/]hooks[\\/][^:\s]+:(\d+): ")
# Native appends this reminder to its C5 messages; CPV words its own, so it is cut before comparing.
_NATIVE_C5_SUFFIX = "; $ is always spelled"
_C1_SENTENCE = re.compile(r"\"[^\"]*\" is not (?:an event name or a pattern|an event|a pattern: [^;(]+)")
_C6_REFERENCE = re.compile(r"(\S+) is not declared: ")
_VERSION = re.compile(r"\b(\d+\.\d+\.\d+)\b")
_LOGIN_HINT = re.compile(r"\blog ?in\b|/login|authenticat|api[ _-]?key|not logged|oauth|credential", re.IGNORECASE)
_SAFE_CASE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


class ManifestError(ValueError):
    """The manifest file is missing, malformed, or does not match the fixture cases."""


class CliUnusable(RuntimeError):
    """The claude CLI cannot serve as the oracle: not found, login, no JSON, timeout, wrong version."""


@dataclass(frozen=True)
class Finding:
    """One message of either side, with the rules its sentence names."""

    rules: frozenset[str]
    level: str
    message: str
    line: int | None


@dataclass(frozen=True)
class ManifestCase:
    """What native 2.1.332 (or the manifest version) reported for one case."""

    name: str
    native_verdict: str
    native_rules: tuple[str, ...]


@dataclass(frozen=True)
class Manifest:
    """The tracked record of the native verdicts the gate compares against."""

    claude_version: str
    cases: dict[str, ManifestCase]


@dataclass(frozen=True)
class NativeRun:
    """One `claude plugin validate --json` run; problem is set when the output cannot be used."""

    returncode: int | None
    data: dict[str, Any] | None
    stdout_tail: str
    stderr_tail: str
    problem: str | None


@dataclass
class CaseResult:
    """The comparison of one case."""

    name: str
    native_verdict: str
    manifest_verdict: str | None
    native_rules: tuple[str, ...]
    manifest_rules: tuple[str, ...] | None
    status: dict[str, str] = field(default_factory=dict)
    cpv_only_detail: list[str] = field(default_factory=list)
    native_only_detail: list[str] = field(default_factory=list)
    cpv_examples: dict[str, str] = field(default_factory=dict)
    native_messages: list[str] = field(default_factory=list)


def tag_message(message: str) -> frozenset[str]:
    """The rules whose sentence occurs in message."""
    return frozenset(code for code, rx in _RULE_SENTENCES.items() if rx.search(message))


def _hooks_module_paths(case_dir: Path) -> set[str]:
    """Plugin-relative paths of the hooks modules hooks/hooks.json names (both spellings native uses
    for an absolute entry: joined as written, and joined with the leading slash dropped, p32)."""
    hooks_json = case_dir / "hooks" / "hooks.json"
    try:
        data = json.loads(hooks_json.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return set()
    modules = data.get("modules") if isinstance(data, dict) else None
    if not isinstance(modules, list):
        return set()
    out: set[str] = set()
    for entry in modules:
        if isinstance(entry, str):
            out.add(os.path.normpath(os.path.join("hooks", entry)).replace(os.sep, "/"))
            out.add(os.path.normpath(os.path.join("hooks", entry.lstrip("/"))).replace(os.sep, "/"))
    return out


def native_findings(data: dict[str, Any], case_dir: Path) -> list[Finding]:
    """Tagged native errors of one `claude plugin validate --json` result (warnings name no rule)."""
    spellings = sorted({str(case_dir), str(case_dir.resolve())}, key=len, reverse=True)
    modules = _hooks_module_paths(case_dir)
    sections = [data.get("manifest"), *(data.get("contents") or [])]
    out: list[Finding] = []
    for section in sections:
        if not isinstance(section, dict):
            continue
        for error in section.get("errors") or []:
            raw = error.get("message", "") if isinstance(error, dict) else ""
            if not isinstance(raw, str):
                continue
            message = raw
            for spelling in spellings:
                message = message.replace(spelling, "<D>")
            message = message.split(_NATIVE_C5_SUFFIX)[0]
            rules = set(tag_message(message))
            missing = _NATIVE_NO_SUCH_FILE.match(message)
            if missing and missing.group(1).replace("\\", "/") not in modules and "import" not in message:
                rules.add("C8")
            line = _NATIVE_LINE.search(message)
            out.append(Finding(frozenset(rules), "ERROR", message, int(line.group(1)) if line else None))
    return out


def cpv_findings(case_dir: Path) -> list[Finding]:
    """Tagged CPV findings of one case, from the calls the real validator makes for these rules."""
    # Imported here, not at module top: the CPV validators are heavy, and the manifest parser and the
    # CLI checks must stay usable (and testable) without loading them.
    from cpv_validation_common import ValidationReport
    from validate_plugin import validate_hooks, validate_manifest

    report = ValidationReport()
    validate_manifest(case_dir, report)
    validate_hooks(case_dir, report)
    out: list[Finding] = []
    for result in report.results:
        if result.level not in FINDING_LEVELS:
            continue
        rules = tag_message(result.message)
        if rules:
            out.append(Finding(rules, result.level, result.message, result.line))
    return out


def rules_of(findings: Iterable[Finding]) -> tuple[str, ...]:
    """Sorted rule codes named by any of findings."""
    return tuple(sorted({code for f in findings for code in f.rules}))


def _details(findings: Sequence[Finding], rule: str) -> dict[str, set[str]]:
    """The values compared when both sides give a rule: C1 sentences and lines, C5 lines, C6 references."""
    own = [f for f in findings if rule in f.rules]
    out: dict[str, set[str]] = {}
    if rule in ("C1", "C5"):
        out["line"] = {str(f.line) for f in own if f.line is not None}
    if rule == "C1":
        out["sentence"] = {s for f in own for s in _C1_SENTENCE.findall(f.message)}
    if rule == "C6":
        out["reference"] = {r for f in own for r in _C6_REFERENCE.findall(f.message)}
    return out


def compare_case(
    name: str,
    native: Sequence[Finding],
    native_verdict: str,
    cpv: Sequence[Finding],
    expected: ManifestCase | None,
) -> CaseResult:
    """Rule-by-rule comparison of one case (see the module docstring for the three outcomes)."""
    result = CaseResult(
        name=name,
        native_verdict=native_verdict,
        manifest_verdict=expected.native_verdict if expected else None,
        native_rules=rules_of(native),
        manifest_rules=expected.native_rules if expected else None,
        native_messages=[f.message for f in native],
    )
    for rule in RULE_CODES:
        n_has = any(rule in f.rules for f in native)
        c_has = any(rule in f.rules for f in cpv)
        if not (n_has or c_has):
            continue
        result.status[rule] = "both" if n_has and c_has else "native-only" if n_has else "cpv-only"
        if c_has:
            result.cpv_examples[rule] = next(f.message for f in cpv if rule in f.rules)
        if not (n_has and c_has):
            continue
        n_detail, c_detail = _details(native, rule), _details(cpv, rule)
        for kind, n_values in n_detail.items():
            c_values = c_detail.get(kind, set())
            if kind == "line" and not n_values:
                continue  # native named no line for this rule: nothing to compare lines against
            result.cpv_only_detail += [f"{rule} {kind} {v}" for v in sorted(c_values - n_values)]
            result.native_only_detail += [f"{rule} {kind} {v}" for v in sorted(n_values - c_values)]
    return result


def load_manifest(path: Path) -> Manifest:
    """Parse and check the manifest; raise ManifestError on anything malformed."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"cannot read manifest {path}: {exc}") from exc
    if not isinstance(data, dict) or data.get("schema") != MANIFEST_SCHEMA:
        raise ManifestError(f"{path}: not a schema-{MANIFEST_SCHEMA} manifest object")
    version = data.get("claude_version")
    if not isinstance(version, str) or not _VERSION.fullmatch(version):
        raise ManifestError(f"{path}: claude_version must be a dotted version like 2.1.332, got {version!r}")
    raw_cases = data.get("cases")
    if not isinstance(raw_cases, list) or not raw_cases:
        raise ManifestError(f"{path}: cases must be a non-empty list")
    cases: dict[str, ManifestCase] = {}
    for item in raw_cases:
        if not isinstance(item, dict):
            raise ManifestError(f"{path}: every case must be an object, got {item!r}")
        name, verdict, rules = item.get("name"), item.get("native_verdict"), item.get("native_rules")
        if not isinstance(name, str) or not _SAFE_CASE_NAME.fullmatch(name):
            raise ManifestError(f"{path}: case name {name!r} is not a plain directory name")
        if name in cases:
            raise ManifestError(f"{path}: case {name} is listed twice")
        if verdict not in ("PASS", "ERROR"):
            raise ManifestError(f"{path}: case {name}: native_verdict must be PASS or ERROR, got {verdict!r}")
        if (
            not isinstance(rules, list)
            or any(r not in RULE_CODES for r in rules)
            or rules != sorted(set(rules))
        ):
            raise ManifestError(f"{path}: case {name}: native_rules must be a sorted list of C1-C9, got {rules!r}")
        cases[name] = ManifestCase(name, verdict, tuple(rules))
    return Manifest(version, cases)


def case_dirs(cases_root: Path) -> dict[str, Path]:
    """Every case directory under cases_root (files such as outside.js are shared targets, not cases)."""
    if not cases_root.is_dir():
        raise ManifestError(f"no fixture cases directory at {cases_root}")
    return {p.name: p for p in sorted(cases_root.iterdir()) if p.is_dir()}


def _child_env() -> dict[str, str]:
    # The gate pins a CLI version: an update in the middle of a run would change the oracle under it.
    return {**os.environ, "DISABLE_AUTOUPDATER": "1"}


def resolve_claude(claude: str) -> str:
    """Absolute path of the claude CLI (shutil.which also finds claude.cmd on Windows)."""
    found = shutil.which(claude)
    if found is None:
        raise CliUnusable(f"the claude CLI was not found ({claude!r} is not an executable on PATH)")
    return found


def cli_version(claude: str, timeout: float) -> str:
    """The dotted version `claude --version` prints."""
    try:
        proc = subprocess.run(
            [claude, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            stdin=subprocess.DEVNULL,
            env=_child_env(),
        )
    except subprocess.TimeoutExpired as exc:
        raise CliUnusable(f"`claude --version` timed out after {timeout:g}s") from exc
    except OSError as exc:
        raise CliUnusable(f"`claude --version` could not start: {exc}") from exc
    match = _VERSION.search(proc.stdout)
    if proc.returncode != 0 or match is None:
        hint = " (it asks for login)" if _LOGIN_HINT.search(proc.stdout + proc.stderr) else ""
        raise CliUnusable(
            f"`claude --version` exited {proc.returncode} without a version{hint}: {(proc.stdout + proc.stderr)[-300:]!r}"
        )
    return match.group(1)


def run_native(claude: str, case_dir: Path, timeout: float) -> NativeRun:
    """`claude plugin validate <case_dir> --json`, never raising: a problem is returned, not thrown."""
    try:
        proc = subprocess.run(
            [claude, "plugin", "validate", str(case_dir), "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            # No stdin: a CLI that wants an interactive login reads EOF instead of waiting forever.
            stdin=subprocess.DEVNULL,
            env=_child_env(),
        )
    except subprocess.TimeoutExpired:
        return NativeRun(None, None, "", "", f"timed out after {timeout:g}s")
    except OSError as exc:
        return NativeRun(None, None, "", "", f"could not start: {exc}")
    data: dict[str, Any] | None = None
    try:
        parsed = json.loads(proc.stdout)
    except json.JSONDecodeError:
        parsed = None
    if isinstance(parsed, dict) and isinstance(parsed.get("success"), bool):
        data = parsed
    problem: str | None = None
    if data is None:
        asks_login = _LOGIN_HINT.search(proc.stdout + proc.stderr)
        problem = ("asks for login" if asks_login else "printed no validation JSON") + f" (exit {proc.returncode})"
    elif proc.returncode not in (0, 1):
        problem = f"exited {proc.returncode} (validate exits 0 or 1)"
    return NativeRun(proc.returncode, data, proc.stdout[-300:], proc.stderr[-300:], problem)


def _verdict(run: NativeRun) -> str:
    return "PASS" if run.data is not None and run.data["success"] else "ERROR"


def _unusable_message(name: str, run: NativeRun) -> str:
    tail = (run.stderr_tail or run.stdout_tail).strip().replace("\n", " ")[-200:]
    return f"case {name}: the CLI {run.problem}" + (f": {tail}" if tail else "")


def preflight(claude: str, manifest: Manifest, dirs: dict[str, Path], timeout: float) -> None:
    """Run one known-PASS and one known-ERROR case before the loop and raise CliUnusable if the CLI
    gives no usable answer (login, no JSON, timeout), so a broken CLI fails fast with its own message
    instead of 239 times. Verdicts are not judged here: a single case whose verdict changed is a
    parity finding (exit 1) with the whole table, whichever case it is."""
    picks = [
        next((c for c in sorted(manifest.cases) if manifest.cases[c].native_verdict == want), None)
        for want in ("PASS", "ERROR")
    ]
    for name in picks:
        if name is None:
            continue
        run = run_native(claude, dirs[name], timeout)
        if run.problem is not None:
            raise CliUnusable(_unusable_message(name, run))


def not_checking(manifest: Manifest, runs: dict[str, NativeRun]) -> str | None:
    """A reason when the CLI answered with JSON but gave ONE verdict on every case although the manifest
    has both: no error anywhere is a CLI that skips its checks (no account, sandbox) and so passes
    everything; an error everywhere is a CLI that fails every case for its own reason (a login refusal
    reported as JSON). Either is an unusable oracle (exit 2), never a wall of changed verdicts (exit 1)
    and never a pass. One or a few changed verdicts stay parity findings."""
    expected = {v: sum(c.native_verdict == v for c in manifest.cases.values()) for v in ("PASS", "ERROR")}
    got = {_verdict(run) for run in runs.values()}
    if got == {"PASS"} and expected["ERROR"]:
        return (
            f"the CLI reported no error on any of {len(runs)} cases, where the manifest has {expected['ERROR']} "
            "ERROR cases: it is not checking (login, sandbox or platform)"
        )
    if got == {"ERROR"} and expected["PASS"]:
        data = next(iter(runs.values())).data or {}
        sections = [data.get("manifest"), *(data.get("contents") or [])]
        messages = [
            str(e.get("message", "")) for s in sections if isinstance(s, dict) for e in s.get("errors") or [] if isinstance(e, dict)
        ]
        suffix = f": {messages[0][:160]}" if messages else ""
        return (
            f"the CLI reported an error on every one of {len(runs)} cases, where the manifest has {expected['PASS']} "
            f"PASS cases: it fails every case for its own reason (login, sandbox or platform){suffix}"
        )
    return None


def _run_all_native(claude: str, dirs: dict[str, Path], timeout: float, jobs: int) -> dict[str, NativeRun]:
    names = sorted(dirs)
    with ThreadPoolExecutor(max_workers=max(1, jobs)) as pool:
        runs = list(pool.map(lambda n: run_native(claude, dirs[n], timeout), names))
    return dict(zip(names, runs, strict=True))


def render_manifest(version: str, cases: Sequence[ManifestCase]) -> str:
    """Manifest text: header fields, then one case per line so a re-record diffs case by case."""
    head = {
        "schema": MANIFEST_SCHEMA,
        "claude_version": version,
        "command": "claude plugin validate <case> --json",
        "about": (
            "Native verdict and native rules per case, recorded with scripts/cpv_mods_native_parity.py --mode record. "
            "Cases: 177 batch-2 probes (c-, d-, d2-, e-, s-, s2-, s3-, t-) and 62 mods-gap fixtures (p00-p59) of "
            "TRDD-29QP66H2; cases/outside.js is the file two cases reach outside their plugin."
        ),
        "rules": RULE_MEANINGS,
    }
    lines = ["{"]
    lines += [f"  {json.dumps(key)}: {json.dumps(value)}," for key, value in head.items()]
    lines.append("  \"cases\": [")
    rows = [
        "    " + json.dumps({"name": c.name, "native_verdict": c.native_verdict, "native_rules": list(c.native_rules)})
        for c in cases
    ]
    lines.append(",\n".join(rows))
    lines += ["  ]", "}"]
    return "\n".join(lines) + "\n"


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _print_table(counts: dict[str, dict[str, int]]) -> None:
    print("{:<5} {:>5} {:>12} {:>9}  meaning".format("rule", "both", "native-only", "CPV-only"))
    for rule in RULE_CODES:
        both, native_only, cpv_only = (counts[rule][k] for k in ("both", "native-only", "cpv-only"))
        print(f"{rule:<5} {both:>5} {native_only:>12} {cpv_only:>9}  {RULE_MEANINGS[rule]}")


def _print_list(title: str, items: Sequence[str]) -> None:
    count = len(items) if items else "none"
    print(f"{title}: {count}")
    for item in items:
        print(f"  {item}")


def summarize(results: Sequence[CaseResult]) -> dict[str, Any]:
    """Counts and the lists the gate decides on, from the per-case comparisons."""
    counts = {rule: {"both": 0, "native-only": 0, "cpv-only": 0} for rule in RULE_CODES}
    cpv_only, cpv_only_detail, native_only, native_only_detail = [], [], [], []
    verdict_changed, rules_changed = [], []
    for r in results:
        for rule, status in r.status.items():
            counts[rule][status] += 1
            if status == "cpv-only":
                cpv_only.append(f"{r.name} {rule}: {r.cpv_examples[rule][:160]}")
            elif status == "native-only":
                native_only.append(f"{r.name} {rule}")
        cpv_only_detail += [f"{r.name} {d}" for d in r.cpv_only_detail]
        native_only_detail += [f"{r.name} {d}" for d in r.native_only_detail]
        if r.manifest_verdict is not None and r.native_verdict != r.manifest_verdict:
            first = (" | ".join(m[:120] for m in r.native_messages[:2])) or "no error"
            verdict_changed.append(f"{r.name}: manifest {r.manifest_verdict}, now {r.native_verdict} ({first})")
        if r.manifest_rules is not None and r.native_rules != r.manifest_rules:
            rules_changed.append(f"{r.name}: manifest {list(r.manifest_rules)}, now {list(r.native_rules)}")
    return {
        "counts": counts,
        "cpv_only": cpv_only,
        "cpv_only_detail": cpv_only_detail,
        "verdict_changed": verdict_changed,
        "native_only": native_only,
        "native_only_detail": native_only_detail,
        "native_rules_changed": rules_changed,
    }


class _Parser(argparse.ArgumentParser):
    """argparse exits 2 on a usage error, which here means "the CLI cannot be used": use 3 instead."""

    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_BAD_INPUT, f"{self.prog}: error: {message}\n")


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = _Parser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    parser.add_argument("--mode", choices=("gate", "drift", "record"), default="gate")
    parser.add_argument("--fixtures", type=Path, default=DEFAULT_FIXTURES, help="folder holding cases/ and manifest.json")
    parser.add_argument("--manifest", type=Path, default=None, help="default: <fixtures>/manifest.json")
    parser.add_argument("--claude", default="claude", help="the claude CLI to run (default: claude on PATH)")
    parser.add_argument("--jobs", type=int, default=2, help="native runs in parallel (default 2)")
    parser.add_argument("--timeout", type=float, default=120.0, help="seconds per CLI call (default 120)")
    parser.add_argument("--out", type=Path, default=None, help="write the JSON result here")
    args = parser.parse_args(argv)
    if args.jobs < 1 or args.timeout <= 0:
        parser.error("--jobs must be at least 1 and --timeout above 0")
    return args


# TRDD-29QP66H2 (C1 pin): drift cannot see an ADDED event (the CLI exposes no event list), so the one thing it can
# do is notice that the CLI moved past the release `_EVENT_NAMES` was generated from. The drift job has
# `continue-on-error: true`, which keeps a failure from failing the workflow, and exit 2 already means "CLI unusable"
# (the coordinator decided against a new exit code); a GitHub `::warning` annotation printed unredirected by the workflow step
# is what surfaces on the run summary, with no exit-code change. Pure, so a test can run both outcomes without a CLI.
def _drift_pin_text(version: str) -> tuple[str, bool]:
    """The C1 pin text drift mode prints and whether the CLI is the pinned release; a mismatch adds a `::warning` line."""
    if version == EVENT_TABLE_CLAUDE_VERSION:
        return f"C1 event table pinned to Claude Code {EVENT_TABLE_CLAUDE_VERSION}; CLI is {version}", True
    message = (
        f"C1 event table pinned to Claude Code {EVENT_TABLE_CLAUDE_VERSION}, CLI is {version}; the CLI is NOT the "
        "pinned release: regenerate _EVENT_NAMES from its types file and re-record the manifest"
    )
    return f"{message}\n::warning title=C1 event table pin::{message}", False


def main(argv: Sequence[str] | None = None) -> int:
    """Run the mode the arguments name; return the exit code."""
    args = _parse_args(argv)
    fixtures: Path = args.fixtures.resolve()
    manifest_path: Path = (args.manifest or fixtures / "manifest.json").resolve()
    outcome: dict[str, Any] = {"mode": args.mode, "fixtures": str(fixtures), "manifest": str(manifest_path)}

    def finish(code: int, message: str | None = None) -> int:
        if message:
            print(message, file=sys.stderr if code else sys.stdout)
        outcome["exit_code"] = code
        if message:
            outcome["message"] = message
        if args.out is not None:
            _write_json(args.out, outcome)
        return code

    try:
        dirs = case_dirs(fixtures / "cases")
        manifest = None if args.mode == "record" else load_manifest(manifest_path)
    except ManifestError as exc:
        return finish(EXIT_BAD_INPUT, f"bad input: {exc}")
    if not dirs:
        return finish(EXIT_BAD_INPUT, f"bad input: no case directories under {fixtures}/cases")
    if manifest is not None and set(manifest.cases) != set(dirs):
        only_m = sorted(set(manifest.cases) - set(dirs))[:10]
        only_d = sorted(set(dirs) - set(manifest.cases))[:10]
        return finish(
            EXIT_BAD_INPUT,
            f"bad input: manifest and cases differ (only in manifest: {only_m}; only on disk: {only_d}); "
            "re-record with --mode record",
        )

    try:
        claude = resolve_claude(args.claude)
        version = cli_version(claude, args.timeout)
        outcome["claude_version"] = version
        if manifest is not None:
            outcome["manifest_claude_version"] = manifest.claude_version
            if args.mode == "gate" and version != manifest.claude_version:
                raise CliUnusable(
                    f"gate mode needs Claude Code {manifest.claude_version} (the manifest version), found {version}; "
                    "use --mode drift for any other version"
                )
            preflight(claude, manifest, dirs, args.timeout)
    except CliUnusable as exc:
        return finish(EXIT_CLI_UNUSABLE, f"CLI unusable: {exc}")

    print(f"mods native parity: mode {args.mode}, claude {version}, {len(dirs)} cases, {args.jobs} jobs")
    native_runs = _run_all_native(claude, dirs, args.timeout, args.jobs)
    unusable = [_unusable_message(n, r) for n, r in native_runs.items() if r.problem is not None]
    if unusable:
        outcome["unusable"] = unusable
        return finish(EXIT_CLI_UNUSABLE, f"CLI unusable on {len(unusable)} case(s): " + "; ".join(unusable[:3]))
    silent = not_checking(manifest, native_runs) if manifest is not None else None
    if silent is not None:
        return finish(EXIT_CLI_UNUSABLE, f"CLI unusable: {silent}")

    if args.mode == "record":
        recorded = [
            ManifestCase(n, _verdict(r), rules_of(native_findings(r.data or {}, dirs[n]))) for n, r in native_runs.items()
        ]
        manifest_path.parent.mkdir(parents=True, exist_ok=True)
        manifest_path.write_text(render_manifest(version, recorded), encoding="utf-8")
        passed = sum(c.native_verdict == "PASS" for c in recorded)
        outcome.update({"cases": len(recorded), "native_pass": passed})
        return finish(EXIT_PASS, f"recorded {len(recorded)} cases ({passed} native PASS) with claude {version} in {manifest_path}")

    assert manifest is not None  # record mode returned above
    results = [
        compare_case(
            n,
            native_findings(native_runs[n].data or {}, dirs[n]),
            _verdict(native_runs[n]),
            cpv_findings(dirs[n]),
            manifest.cases[n],
        )
        for n in sorted(dirs)
    ]
    summary = summarize(results)
    outcome.update(summary)
    outcome["cases"] = len(results)
    native_pass = sum(r.native_verdict == "PASS" for r in results)
    outcome["native_pass"] = native_pass
    print(f"native PASS {native_pass} of {len(results)} (manifest: claude {manifest.claude_version})")
    _print_table(summary["counts"])
    _print_list("CPV-only, a finding native does not give (fails in gate mode)", summary["cpv_only"])
    _print_list("CPV-only detail: a C1 sentence, C1/C5 line or C6 reference native does not give (fails in gate mode)", summary["cpv_only_detail"])
    _print_list("native verdict differs from the manifest (fails in gate mode)", summary["verdict_changed"])
    _print_list("native-only, a CPV under-detection (information)", summary["native_only"])
    _print_list("native-only detail (information)", summary["native_only_detail"])
    _print_list("native rules differ from the manifest (information)", summary["native_rules_changed"])
    if args.mode == "drift":
        print(
            "event names: the CLI exposes no event-name list without a loaded session, so drift compares native "
            "verdicts only; a removed or renamed event shows as a verdict change of e-all-events, an added one is not seen"
        )
        print(_drift_pin_text(version)[0])
        return finish(EXIT_PASS, "drift: differences printed above; drift mode never fails")
    failed = summary["cpv_only"] or summary["cpv_only_detail"] or summary["verdict_changed"]
    if failed:
        return finish(EXIT_PARITY_FAIL, "result: FAIL (CPV-only finding or changed native verdict)")
    return finish(EXIT_PASS, "result: PASS")


if __name__ == "__main__":
    # lane-534 / TRDD-HD4ANIV5: this entry point does not import cpv_validation_common before it starts programs,
    # so CPV own PATH is narrowed first (no empty/relative entries, no Claude Code plugin folders); every child
    # inherits the narrowed PATH.
    from cpv_validation_common import harden_process_path

    harden_process_path()

    sys.exit(main())
