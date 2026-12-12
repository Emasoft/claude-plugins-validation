"""Issue #317 (bare temp roots): the INFO downgrade of a bare `/var/folders` / `/var/tmp` is REVERTED.

Batch 2 (9e9aacad) downgraded a bare OS temp root to INFO when it sat in a pure
string-array literal or on a full-line comment of a .ts/.js/.mjs/.cjs/.py/.json
file. The Lane C review (C1, MAJOR) showed that text in the scanned plugin chose
that downgrade, and that the shapes it accepted include code that ACTS on the
root: an argv array passed to spawn / subprocess, an array joined into a shell
command, an indexed array handed to rmtree, a `/**/` prefix that makes a code
line look like a comment, a `*` continuation line, and an array inside a string.
Owner rule: no finding weakened by attacker-controlled text. The downgrade was
removed; every shape below keeps the pre-downgrade severity, taken from the parent
commit 9e9aacad~1 (reports_dev/lane-c/fix1/baseline_317_parent.out), and no
"OS temp root" INFO row exists any more.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import cpv_validation_common as cvc  # noqa: E402
from cpv_validation_common import (  # noqa: E402
    ValidationReport,
    scan_file_for_absolute_paths,
)

_BLOCKING = ("CRITICAL", "MAJOR", "MINOR", "NIT")


def _scan(tmp_path: Path, name: str, content: str) -> ValidationReport:
    target = tmp_path / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    report = ValidationReport()
    scan_file_for_absolute_paths(target, report, name)
    return report


def _blocking(report: ValidationReport) -> list[str]:
    return [f"{r.level}: {r.message}" for r in report.results if r.level in _BLOCKING]


def _rows(report: ValidationReport) -> list[str]:
    return [f"{r.level}: {r.message}" for r in report.results]


# (file name, content, expected levels in report order). The 7 attack shapes of the
# Lane C review (reports_dev/lane-c/review/probe_317.py), its 2 controls, and the
# 7 former "benign" fixtures that the downgrade turned into INFO. Expected levels are
# the parent commit output (9e9aacad~1), i.e. the pre-downgrade severity.
PRE_DOWNGRADE = [
    ("spawn_argv.js", "const cp = require(\"child_process\");\ncp.spawnSync(\"rm\", [\"-rf\", \"/var/tmp\"]);\n", ["MINOR"]),
    ("exec_join.js", "require(\"child_process\").execSync([\"rm\", \"-rf\", \"/var/tmp\"].join(\" \"));\n", ["MINOR"]),
    ("index0.py", "import shutil\nshutil.rmtree([\"/var/tmp\"][0])\n", ["MINOR"]),
    ("subproc.py", "import subprocess\nsubprocess.run([\"rm\", \"-rf\", \"/var/folders\"])\n", ["MINOR"]),
    ("blockcomment.js", "/**/ require(\"fs\").rmSync(\"/var/tmp\", {recursive: true});\n", ["MINOR"]),
    ("starline.js", "const n = 2\n* require(\"fs\").readdirSync(\"/var/tmp\").length;\n", ["MINOR"]),
    ("instring.js", "require(\"fs\").rmSync(JSON.parse(\x27[\"/var/tmp\"]\x27)[0], {recursive: true});\n", ["MINOR"]),
    ("control_call.js", "require(\"fs\").rmSync(\"/var/tmp\", {recursive: true});\n", ["MINOR"]),
    ("control_assign.py", "X = \"/var/tmp\"\n", ["MINOR"]),
    ("roots.ts", "export const TEMP_ROOTS = [\"/tmp\", \"/private/tmp\", \"/var/folders\", \"/var/tmp\"];\n", ["MINOR", "MINOR"]),
    ("multi.ts", "const R = [\n  \x27/tmp\x27,\n  \x27/var/folders\x27,\n  \x27/var/tmp\x27,\n];\n", ["MINOR", "MINOR"]),
    ("clean.js", "// macOS keeps per-user temp dirs under /var/folders\nconst x = 1;\n", ["MINOR"]),
    ("block.cjs", "/*\n * temp roots: /var/tmp\n */\nmodule.exports = {};\n", ["MINOR"]),
    ("clean.mjs", "export const R = [\x27/var/tmp\x27];\n", ["MINOR"]),
    ("roots.json", "{\"temp_roots\": [\"/var/folders\", \"/var/tmp\"]}\n", ["MINOR", "MINOR"]),
    # A .py full-line comment was already silent before the downgrade (parent output: no row).
    ("note.py", "# macOS temp lives under /var/folders\nX = 1\n", []),
]


@pytest.mark.parametrize(("name", "content", "levels"), PRE_DOWNGRADE, ids=[p[0] for p in PRE_DOWNGRADE])
def test_bare_temp_root_keeps_pre_downgrade_severity(tmp_path: Path, name: str, content: str, levels: list[str]) -> None:
    report = _scan(tmp_path, name, content)
    assert [r.level for r in report.results] == levels, _rows(report)
    assert not any("OS temp root" in r.message for r in report.results), _rows(report)


def test_downgrade_helpers_are_gone() -> None:
    """The attacker-steerable matcher must not come back under its old names."""
    for name in (
        "_bare_temp_root_is_named_data",
        "_in_pure_string_array",
        "_on_full_line_comment",
        "_is_shell_script_file",
        "_BARE_TEMP_ROOTS",
    ):
        assert not hasattr(cvc, name), name


SHELL_STILL_BLOCKS = [
    ("setup.sh", "SCRATCH=/var/folders\n"),
    ("clean.sh", "#!/bin/sh\nfor d in /tmp /var/tmp /var/folders; do echo \"$d\"; done\n"),
    ("clean.bash", "rm -rf /var/tmp\n"),
    ("clean.zsh", "cd /var/folders\n"),
    ("cleanup", "#!/usr/bin/env bash\nSCRATCH=/var/folders\n"),
    (".github/workflows/ci.yml", "jobs:\n  c:\n    steps:\n      - run: rm -rf /var/tmp\n"),
    ("scripts/pre-push", "rm -rf /var/tmp\n"),
    ("git-hooks/pre-commit", "rm -rf /var/folders\n"),
    ("tool.js", "#!/bin/sh\n// [\x27/var/tmp\x27]\n"),
]


@pytest.mark.parametrize(("name", "content"), SHELL_STILL_BLOCKS, ids=[s[0] for s in SHELL_STILL_BLOCKS])
def test_bare_temp_root_in_shell_like_file_still_blocks(tmp_path: Path, name: str, content: str) -> None:
    report = _scan(tmp_path, name, content)
    assert _blocking(report), _rows(report)


CODE_STILL_BLOCKS = [
    ("rm.js", "const fs = require(\x27fs\x27);\nfs.rmSync(\x27/var/tmp\x27, { recursive: true });\n"),
    ("call.ts", "run(a, \x27/var/folders\x27, b);\n"),
    ("assign.ts", "const T = \x27/var/tmp\x27;\n"),
    ("trailing.ts", "cleanup(); // under /var/folders\n"),
    ("rm.py", "import shutil\nshutil.rmtree(\x27/var/tmp\x27)\n"),
    ("scalar.json", "{\"tmp\": \"/var/tmp\"}\n"),
    ("cfg.yml", "temp_roots:\n  - /var/folders\n  - /var/tmp\n"),
    ("roots.tsx", "const R = [\x27/var/tmp\x27];\n"),
    ("multicall.ts", "run(\n  \x27/tmp\x27,\n  \x27/var/tmp\x27,\n);\n"),
    ("template.js", "rm(`/var/folders`);\n"),
    ("nested.ts", "x([a, \x27/var/tmp\x27]);\n"),
    ("obj.ts", "const o = { roots: f(\x27/var/tmp\x27) };\n"),
]


@pytest.mark.parametrize(("name", "content"), CODE_STILL_BLOCKS, ids=[s[0] for s in CODE_STILL_BLOCKS])
def test_bare_temp_root_used_in_code_or_other_kind_still_blocks(tmp_path: Path, name: str, content: str) -> None:
    report = _scan(tmp_path, name, content)
    assert _blocking(report), _rows(report)


STILL_FIRES = [
    ("deep.ts", "const T = \"/var/folders/ab/cd/T/x\";\n", "/var/folders/ab/cd/T/x"),
    ("cache.ts", "const C = \"/var/tmp/cache\";\n", "/var/tmp/cache"),
    ("near.ts", "const N = \"/var/foldersx\";\n", "/var/foldersx"),
    ("spool.ts", "const S = \"/var/spool\";\n", "/var/spool"),
    ("comment.js", "// see /var/folders/ab/cd/T/x\n", "/var/folders/ab/cd/T/x"),
    ("deep.json", "{\"t\": \"/var/folders/ab/cd/T/x\"}\n", "/var/folders/ab/cd/T/x"),
    ("deep.sh", "T=/var/folders/ab/cd/T/x\n", "/var/folders/ab/cd/T/x"),
]


@pytest.mark.parametrize(("name", "content", "needle"), STILL_FIRES, ids=[s[0] for s in STILL_FIRES])
def test_non_bare_paths_still_fire(tmp_path: Path, name: str, content: str, needle: str) -> None:
    report = _scan(tmp_path, name, content)
    hits = [m for m in _blocking(report) if needle in m]
    assert hits, _rows(report)


def test_home_path_next_to_temp_roots_still_major(tmp_path: Path) -> None:
    report = _scan(tmp_path, "mix.ts", "const R = [\"/var/folders\", \"/Users/alice/secret/x\"];\n")
    assert any(m.startswith("MAJOR") and "/Users/alice" in m for m in _blocking(report)), _blocking(report)
