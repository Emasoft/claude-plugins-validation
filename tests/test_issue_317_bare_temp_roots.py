"""Issue #317: a BARE OS temp root named as plain data in a source file is not a portability finding.

`/var/folders` (macOS $TMPDIR base) and `/var/tmp` named on their own, e.g. in
an array of temp roots a cleanup script walks, or in a `//` comment, matched the
`system absolute path` pattern and raised MINOR in code files, which blocks
`--strict`. A bare temp root NAMED as data has no plugin-relative form, so it
becomes INFO.

Main-agent rulings on the Batch 2 reports (security first): the INFO downgrade
applies ONLY when
  * the file is a .ts/.js/.mjs/.cjs/.py/.json source file,
  * the file is NOT shell-like by validate_security.is_shell_like_file
    (shell suffixes, workflow/template/scripts YAML, git-hook dirs and names,
    any shell shebang), and
  * the root sits in a pure string-array literal (`['/tmp', '/var/tmp']`) or
    on a full-line comment.
Everything else keeps the old severity: shell scripts (test_issue_172 pins
`SCRATCH=/var/folders`), workflow YAML `run: rm -rf /var/tmp`, an extensionless
`scripts/pre-push`, a JS `fs.rmSync('/var/tmp')` CALL argument, a plain YAML
list, a JSON scalar value, and a trailing comment after code (conservative).

The match is EXACT: `/var/folders/ab/cd/T/x`, `/var/tmp/cache`, `/var/foldersx`
and `/var/spool` still fire, and a home path still fires MAJOR.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

from cpv_validation_common import (  # noqa: E402
    ValidationReport,
    _is_shell_script_file,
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


BENIGN = [
    ("roots.ts", 'export const TEMP_ROOTS = ["/tmp", "/private/tmp", "/var/folders", "/var/tmp"];\n'),
    ("multi.ts", "const R = [\n  '/tmp',\n  '/var/folders',\n  '/var/tmp',\n];\n"),
    ("clean.js", "// macOS keeps per-user temp dirs under /var/folders\nconst x = 1;\n"),
    ("block.cjs", "/*\n * temp roots: /var/tmp\n */\nmodule.exports = {};\n"),
    ("clean.mjs", "export const R = ['/var/tmp'];\n"),
    ("roots.json", '{"temp_roots": ["/var/folders", "/var/tmp"]}\n'),
    ("note.py", "# macOS temp lives under /var/folders\nX = 1\n"),
]


@pytest.mark.parametrize(("name", "content"), BENIGN, ids=[b[0] for b in BENIGN])
def test_bare_temp_root_is_not_blocking(tmp_path: Path, name: str, content: str) -> None:
    report = _scan(tmp_path, name, content)
    assert not _blocking(report), _blocking(report)


def test_bare_temp_root_in_ts_array_is_reported_as_info(tmp_path: Path) -> None:
    """Positive evidence the path was seen (not silently dropped): an INFO row each."""
    report = _scan(tmp_path, "roots.ts", "const R = ['/tmp', '/var/folders', '/var/tmp'];\n")
    infos = [r.message for r in report.results if r.level == "INFO"]
    assert any("/var/folders" in m for m in infos), infos
    assert any("/var/tmp" in m for m in infos), infos
    assert not _blocking(report), _blocking(report)


SHELL_STILL_BLOCKS = [
    ("setup.sh", "SCRATCH=/var/folders\n"),
    ("clean.sh", '#!/bin/sh\nfor d in /tmp /var/tmp /var/folders; do echo "$d"; done\n'),
    ("clean.bash", "rm -rf /var/tmp\n"),
    ("clean.zsh", "cd /var/folders\n"),
    ("cleanup", "#!/usr/bin/env bash\nSCRATCH=/var/folders\n"),
    (".github/workflows/ci.yml", "jobs:\n  c:\n    steps:\n      - run: rm -rf /var/tmp\n"),
    ("scripts/pre-push", "rm -rf /var/tmp\n"),
    ("git-hooks/pre-commit", "rm -rf /var/folders\n"),
    ("tool.js", "#!/bin/sh\n// ['/var/tmp']\n"),
]


@pytest.mark.parametrize(("name", "content"), SHELL_STILL_BLOCKS, ids=[s[0] for s in SHELL_STILL_BLOCKS])
def test_bare_temp_root_in_shell_like_file_still_blocks(tmp_path: Path, name: str, content: str) -> None:
    report = _scan(tmp_path, name, content)
    assert _blocking(report), [f"{r.level}: {r.message}" for r in report.results]


CODE_STILL_BLOCKS = [
    ("rm.js", "const fs = require('fs');\nfs.rmSync('/var/tmp', { recursive: true });\n"),
    ("call.ts", "run(a, '/var/folders', b);\n"),
    ("assign.ts", "const T = '/var/tmp';\n"),
    ("trailing.ts", "cleanup(); // under /var/folders\n"),
    ("rm.py", "import shutil\nshutil.rmtree('/var/tmp')\n"),
    ("scalar.json", '{"tmp": "/var/tmp"}\n'),
    ("cfg.yml", "temp_roots:\n  - /var/folders\n  - /var/tmp\n"),
    ("roots.tsx", "const R = ['/var/tmp'];\n"),
    ("multicall.ts", "run(\n  '/tmp',\n  '/var/tmp',\n);\n"),
    ("template.js", "rm(`/var/folders`);\n"),
    ("nested.ts", "x([a, '/var/tmp']);\n"),
    ("obj.ts", "const o = { roots: f('/var/tmp') };\n"),
]


@pytest.mark.parametrize(("name", "content"), CODE_STILL_BLOCKS, ids=[s[0] for s in CODE_STILL_BLOCKS])
def test_bare_temp_root_used_in_code_or_other_kind_still_blocks(tmp_path: Path, name: str, content: str) -> None:
    report = _scan(tmp_path, name, content)
    assert _blocking(report), [f"{r.level}: {r.message}" for r in report.results]


SHELL_LIKE_SAMPLES = [
    ("a.sh", None),
    ("a.KSH", None),
    ("git-hooks/x", None),
    (".git/hooks/pre-push", None),
    (".github/workflows/ci.yml", None),
    ("templates/github-workflows/r.yaml", None),
    ("skills/s/templates/ci.yml", None),
    ("skills/s/scripts/ci.yml", None),
    ("scripts/pre-push", None),
    ("tools/post-merge", None),
    ("bin/run", "#!/usr/bin/env zsh\necho\n"),
    ("bin/run2", "#!/bin/dash\necho\n"),
    ("a.js", "#!/usr/bin/env node\n"),
    ("a.ts", "const x = 1\n"),
    ("cfg.yml", "a: 1\n"),
    ("a.py", "#!/usr/bin/env python3\n"),
    ("a.BASH", None),
    ("a.zsh", None),
    ("x/workflows/w.yml", None),
    ("x/scripts/w.yaml", None),
    ("x/scripts/w.json", None),
    ("x\\git-hooks\\h", None),
    ("x/.git/hooks/h", None),
    *[
        (f"hooks/{name}", None)
        for name in (
            "pre-commit",
            "pre-push",
            "pre-rebase",
            "pre-receive",
            "post-receive",
            "post-commit",
            "post-merge",
            "post-checkout",
            "post-update",
            "commit-msg",
            "prepare-commit-msg",
            "applypatch-msg",
            "pre-applypatch",
            "post-applypatch",
            "update",
            "fsmonitor-watchman",
            "p4-pre-submit",
            "post-rewrite",
            "sendemail-validate",
            "pre-pushx",
        )
    ],
    *[
        (f"bin/s{i}", shebang)
        for i, shebang in enumerate(
            (
                "#!/bin/sh\n",
                "#!/bin/bash -e\n",
                "#!/usr/bin/zsh\n",
                "#!/bin/ksh\n",
                "#!/bin/dash\n",
                "#!/bin/ash\n",
                "#!/usr/bin/env sh\n",
                "#!/usr/bin/env bash\n",
                "#!/usr/bin/env ksh\n",
                "#!/usr/bin/env dash\n",
                "#!/usr/bin/env ash\n",
                "#!/usr/bin/env node\n",
                "#!/usr/bin/python3\n",
                "# not a shebang /bin/sh\n",
                "",
            )
        )
    ],
]


@pytest.mark.parametrize(("name", "content"), SHELL_LIKE_SAMPLES, ids=[s[0] for s in SHELL_LIKE_SAMPLES])
def test_shell_detection_equals_validate_security(name: str, content: str | None) -> None:
    """The local copy must agree with validate_security.is_shell_like_file (not importable from the
    common module: validate_security imports it)."""
    from validate_security import is_shell_like_file

    assert _is_shell_script_file(name, content or "") == is_shell_like_file(name, content or ""), name


STILL_FIRES = [
    ("deep.ts", 'const T = "/var/folders/ab/cd/T/x";\n', "/var/folders/ab/cd/T/x"),
    ("cache.ts", 'const C = "/var/tmp/cache";\n', "/var/tmp/cache"),
    ("near.ts", 'const N = "/var/foldersx";\n', "/var/foldersx"),
    ("spool.ts", 'const S = "/var/spool";\n', "/var/spool"),
    ("comment.js", "// see /var/folders/ab/cd/T/x\n", "/var/folders/ab/cd/T/x"),
    ("deep.json", '{"t": "/var/folders/ab/cd/T/x"}\n', "/var/folders/ab/cd/T/x"),
    ("deep.sh", "T=/var/folders/ab/cd/T/x\n", "/var/folders/ab/cd/T/x"),
]


@pytest.mark.parametrize(("name", "content", "needle"), STILL_FIRES, ids=[s[0] for s in STILL_FIRES])
def test_non_bare_paths_still_fire(tmp_path: Path, name: str, content: str, needle: str) -> None:
    report = _scan(tmp_path, name, content)
    hits = [m for m in _blocking(report) if needle in m]
    assert hits, [f"{r.level}: {r.message}" for r in report.results]


def test_home_path_next_to_temp_roots_still_major(tmp_path: Path) -> None:
    report = _scan(tmp_path, "mix.ts", 'const R = ["/var/folders", "/Users/alice/secret/x"];\n')
    assert any(m.startswith("MAJOR") and "/Users/alice" in m for m in _blocking(report)), _blocking(report)
