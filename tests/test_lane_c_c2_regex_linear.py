"""Lane C review C2 (MAJOR, DoS): three regexes that read scanned-plugin text must be linear.

`_PUBLISH_CPV_STRICT_RE` (publish.py, via `_publish_code_text`), `_JS_RELATIVE_SPECIFIER_RE`
(hooks module closure #305 and test relative imports #310 A) and `_WINDOWS_RUNNER_RE`
(workflow YAML, #282) were quadratic: 152 KB / 40 KB / 72 KB inputs took 24 s / 7.9 s /
5.9 s, and the #190 watchdog cannot interrupt `re.search` (it holds the GIL). The inputs
are the review probes (reports_dev/lane-c/review/probe_redos.py). Each timing case runs
in a child process with timeout=120, so a regression fails instead of hanging the suite.
The behaviour cases compare each new pattern against the OLD pattern, kept here as a
literal, on small inputs where the old one is fast.
"""

from __future__ import annotations

import itertools
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402

_CHILD = textwrap.dedent(
    """
    import json, sys, tempfile, time
    from pathlib import Path
    sys.path.insert(0, sys.argv[1])
    import validate_plugin as vp
    from cpv_validation_common import ValidationReport
    case = sys.argv[2]
    t = time.process_time()
    if case == "cpv_strict_via_ast":
        vp._PUBLISH_CPV_STRICT_RE.search(vp._publish_code_text("X = \\"" + "validate_plugin.py " * 8000 + "\\"\\n"))
    elif case == "cpv_strict_line":
        vp._PUBLISH_CPV_STRICT_RE.search("validate_plugin.py " * 8000)
    elif case == "cpv_strict_gate_gaps":
        with tempfile.TemporaryDirectory() as d:
            vp._publish_security_gate_gaps(Path(d), "X = \\"" + "validate_plugin.py " * 8000 + "\\"\\n")
    elif case == "js_import_ws":
        vp._JS_RELATIVE_SPECIFIER_RE.search("import" + " " * 40000 + "x")
    elif case == "js_import_closure":
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "hooks").mkdir()
            (root / "hooks" / "hooks.json").write_text(json.dumps({"modules": ["./index.ts"]}))
            (root / "hooks" / "index.ts").write_text("import" + " " * 40000 + "x\\n")
            vp._hooks_module_closure_text(root, root / "hooks" / "hooks.json")
    elif case == "windows_runs_on":
        vp._WINDOWS_RUNNER_RE.search("runs-on: " * 8000)
    elif case == "windows_check":
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "run.ps1").write_text("Write-Host hi\\n")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text("runs-on: " * 8000 + "\\n")
            vp.check_windows_ci_coverage(root, ValidationReport())
    print(f"{time.process_time() - t:.3f}")
    """
)

TIMING_CASES = [
    "cpv_strict_via_ast",
    "cpv_strict_line",
    "cpv_strict_gate_gaps",
    "js_import_ws",
    "js_import_closure",
    "windows_runs_on",
    "windows_check",
]


@pytest.mark.parametrize("case", TIMING_CASES)
def test_review_probe_input_finishes_fast(case: str) -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "-B", "-c", _CHILD, str(SCRIPTS), case],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    elapsed = float(proc.stdout.strip().splitlines()[-1])
    assert elapsed < 3.0, f"{case}: {elapsed:.2f}s"


# OLD patterns (e3ae53d2), kept verbatim as the behaviour oracle on small inputs.
_OLD_CPV_STRICT = re.compile(
    r"(?m)^[^#\n]*(?:[\"\x27](?:cpv-remote-validate|cpv-validate)[\"\x27]"
    r"|\b(?:cpv-remote-validate|cpv-validate)\s+plugin\b|(?:remote_validation|validate_plugin)\.py)"
    r"[^\n]*(?:\n[^\n]*){0,3}?(?:[\"\x27]--strict[\"\x27]|\s--strict\b)"
)
_OLD_JS_SPEC = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\brequire\s*\(\s*)["\x27`](\.{1,2}/[^"\x27`\s]+)["\x27`]"""
)
_OLD_WINDOWS = re.compile(
    r"(?mi)^[^#\n]*\bwindows-(?:latest|\d{4}|11-arm)\b|^[^#\n]*\bruns-on:[^#\n]*\bwindows\b"
)


def _cpv_strict_inputs() -> list[str]:
    mentions = [
        "\"cpv-remote-validate\"",
        "\"cpv-validate\"",
        "\x27cpv-validate\x27",
        "cpv-remote-validate plugin",
        "cpv-validate  plugin .",
        "cpv-validate plugins",
        "remote_validation.py",
        "validate_plugin.py",
        "xvalidate_plugin.py",
        "\"cpv-validatex\"",
    ]
    stricts = ["\"--strict\"", "\x27--strict\x27", " --strict", "--strict", " --strictx", "\t--strict"]
    out: list[str] = []
    for m, s in itertools.product(mentions, stricts):
        for gap in range(0, 6):
            out.append(m + ("," + "\n" * gap if gap else " ") + s)
            out.append("# " + m + " " + s)
            out.append(m + " # " + s)
            out.append("x = 1\n" + m + "\n" * gap + s + "\n")
            out.append(m + " " + m + "\n" * gap + s)
            out.append("CPV-VALIDATE plugin " + s)
            out.append(m + " mypy" + "\n" * gap + " # --strict")
    return out


def test_cpv_strict_matches_are_a_subset_of_old() -> None:
    """New and old agree on these inputs; the one known difference is pinned below (stricter)."""
    for s in _cpv_strict_inputs():
        assert bool(vp._PUBLISH_CPV_STRICT_RE.search(s)) == bool(_OLD_CPV_STRICT.search(s)), repr(s)
    for s in ("cpv-validate\nplugin --strict", "cpv-validate\nplugin\n--x\n --strict", "x\ncpv-validate\n plugin\n\n\n --strict"):
        assert bool(vp._PUBLISH_CPV_STRICT_RE.search(s)) == bool(_OLD_CPV_STRICT.search(s)), repr(s)


def test_cpv_strict_known_stricter_case() -> None:
    """Pinned difference (stricter: the gate is reported missing): a LATER mention on the line
    whose `\\s+plugin` crosses a newline moved the old 3-line window one line down."""
    s = "\"cpv-validate\" cpv-validate\nplugin\nfiller\nfiller\n --strict"
    assert _OLD_CPV_STRICT.search(s)
    assert not vp._PUBLISH_CPV_STRICT_RE.search(s)


def test_js_specifier_same_matches_as_old() -> None:
    heads = ["from", "import", "require", "export * from", "importx", "ximport", "Import", "require ", "from("]
    gaps = ["", " ", "  ", "(", " (", "( ", " ( ", "((", "\n(\n", "\t"]
    specs = ["\"./a\"", "\x27../b/c.js\x27", "`./d`", "\"pkg\"", "\"./\"", "\"./x y\"", "\x27./e\""]
    for h, g, sp in itertools.product(heads, gaps, specs):
        s = f"{h}{g}{sp};"
        old = [m.group(1) for m in _OLD_JS_SPEC.finditer(s)]
        new = [m.group(1) for m in vp._JS_RELATIVE_SPECIFIER_RE.finditer(s)]
        assert new == old, repr(s)


def test_windows_runner_same_matches_as_old() -> None:
    lines = [
        "runs-on: windows-latest",
        "runs-on: [self-hosted, windows]",
        "runs-on: ubuntu-latest # windows-latest",
        "# runs-on: windows",
        "os: [ubuntu-latest, windows-2022]",
        "os: windows-11-arm",
        "RUNS-ON: WINDOWS",
        "runs-on: ubuntu-latest",
        "runs-on: windowsx",
        "windows: true",
        "runs-on: runs-on: windows",
        "x runs-on: ${{ matrix.os }} windows",
        "runs-on: macos # runs-on: windows",
        "name: windows-test",
        "windows-20221",
    ]
    for a, b in itertools.product(lines, repeat=2):
        s = a + "\n" + b + "\n"
        assert bool(vp._WINDOWS_RUNNER_RE.search(s)) == bool(_OLD_WINDOWS.search(s)), repr(s)
