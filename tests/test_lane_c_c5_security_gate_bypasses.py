"""Lane C review C5: the #299 C2 security gate must not be satisfied without running a gate.

Probes from reports_dev/lane-c/review/probe_305_c2.py and probe_misc.py:
  * a publish.py that does not parse (a docstring quoting every gate, then a syntax
    error) gave 0 rows: _publish_code_text fell back to the raw text. It now fails closed;
  * git-hooks/pre-push had no filter: `echo "run trufflehog git file://. yourself"` and a
    no-op heredoc `: <<\x27X\x27 ... trufflehog git file://. ... X` satisfied the secret-scan
    probe. echo / printf commands and no-op heredoc bodies are now removed first.
Documented residual (pinned below so a change is visible): a dead list literal
`_UNUSED = ["trufflehog", "cpv-validate", "--strict", "bandit"]` still counts, because a
list literal is how the canon holds a real argv.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-PUBLISH-SECURITY-GATE-001]"
PUB_STRICT_ONLY = "import subprocess\nsubprocess.run([\"uvx\", \"cpv-remote-validate\", \"plugin\", \".\", \"--strict\"], check=True)\n"


def _plugin(tmp_path: Path, name: str, publish: str, pre_push: str | None = None, bandit: bool = False) -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "scripts").mkdir()
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "p", "version": "1.0.0"}), encoding="utf-8")
    (root / "scripts" / "publish.py").write_text(publish, encoding="utf-8")
    if bandit:
        (root / ".mega-linter.yml").write_text("ENABLE_LINTERS:\n  - PYTHON_BANDIT\n", encoding="utf-8")
    if pre_push is not None:
        (root / "git-hooks").mkdir()
        (root / "git-hooks" / "pre-push").write_text(pre_push, encoding="utf-8")
    return root


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.validate_publish_gate_parity(root, report)
    return [r.message for r in report.results if RULE in r.message]


def _secret_rows(root: Path) -> list[str]:
    return [m for m in _rows(root) if "secret scan" in m]


def test_control_print_only_gives_three_rows(tmp_path: Path) -> None:
    assert len(_rows(_plugin(tmp_path, "c0", "print(1)\n", bandit=True))) == 3


def test_docstring_plus_syntax_error_fails_closed(tmp_path: Path) -> None:
    publish = "\"\"\"\n[\"trufflehog\"] \"cpv-validate\" \"--strict\" \"bandit\"\n\"\"\"\ndef broken(:\n"
    assert len(_rows(_plugin(tmp_path, "c2", publish, bandit=True))) == 3


def test_publish_code_text_of_unparseable_source_is_empty() -> None:
    assert vp._publish_code_text("\"trufflehog git file://.\"\ndef broken(:\n") == ""


def test_dead_list_literal_still_counts_residual(tmp_path: Path) -> None:
    """Documented residual (lenient): a list literal is read as an argv even when unused."""
    publish = "_UNUSED = [\"trufflehog\", \"cpv-validate\", \"--strict\", \"bandit\"]\nprint(1)\n"
    assert _rows(_plugin(tmp_path, "c1", publish, bandit=True)) == []


PRE_PUSH_BYPASSES = [
    ("heredoc_noop", "#!/bin/sh\n: <<\x27X\x27\ntrufflehog git file://.\nX\nexit 0\n"),
    ("heredoc_noop_dash", "#!/bin/sh\n: <<-EOF\n\ttrufflehog git file://.\n\tEOF\nexit 0\n"),
    ("heredoc_noop_unterminated", "#!/bin/sh\n: << \"END\"\ntrufflehog git file://.\n"),
    ("echo", "#!/bin/sh\necho \"run trufflehog git file://. yourself\"\nexit 0\n"),
    ("printf", "#!/bin/sh\nprintf \x27%s\\n\x27 \"trufflehog git file://.\"\nexit 0\n"),
    ("echo_after_and", "#!/bin/sh\ntrue && echo \"trufflehog git file://.\"\n"),
    ("echo_after_semicolon", "#!/bin/sh\nset -e; echo trufflehog git file://.\n"),
    ("echo_in_then", "#!/bin/sh\nif true; then echo \"trufflehog git file://.\"; fi\n"),
    ("control_no_scan", "#!/bin/sh\nexit 0\n"),
]


@pytest.mark.parametrize(("name", "pre_push"), PRE_PUSH_BYPASSES, ids=[p[0] for p in PRE_PUSH_BYPASSES])
def test_pre_push_text_that_runs_no_scan_does_not_count(tmp_path: Path, name: str, pre_push: str) -> None:
    assert len(_secret_rows(_plugin(tmp_path, name, PUB_STRICT_ONLY, pre_push=pre_push))) == 1


PRE_PUSH_REAL = [
    ("plain", "#!/bin/sh\ntrufflehog git file://. --fail\n"),
    ("or_echo", "#!/bin/sh\ntrufflehog git file://. --fail || echo \"secret scan failed\"\n"),
    ("after_heredoc", "#!/bin/sh\n: <<\x27X\x27\nnotes\nX\ntrufflehog git file://. --fail\n"),
    ("after_echo_line", "#!/bin/sh\necho \"scanning\"\ngitleaks detect --source .\n"),
    ("indented_in_if", "#!/bin/sh\nif [ -n \"$x\" ]; then\n  trufflehog git file://. --fail\nfi\n"),
    ("echo_word_inside_arg", "#!/bin/sh\ntrufflehog git file://. --exclude-paths echo.txt\n"),
]


@pytest.mark.parametrize(("name", "pre_push"), PRE_PUSH_REAL, ids=[p[0] for p in PRE_PUSH_REAL])
def test_pre_push_real_scan_still_counts(tmp_path: Path, name: str, pre_push: str) -> None:
    assert _secret_rows(_plugin(tmp_path, name, PUB_STRICT_ONLY, pre_push=pre_push)) == []


def test_canon_pre_push_still_counts(tmp_path: Path) -> None:
    """The canon pre-push (generator output) and CPV own git-hooks/pre-push keep satisfying the probe."""
    from generate_plugin_repo import PluginParams, gen_pre_push_hook

    params = PluginParams(
        name="demo-plugin", description="demo", author="Emasoft", author_email="demo@example.com", github_owner="Emasoft"
    )
    texts = [("generated", gen_pre_push_hook(params))]
    own = Path(__file__).resolve().parent.parent / "git-hooks" / "pre-push"
    if own.is_file():
        texts.append(("cpv-own", own.read_text(encoding="utf-8", errors="replace")))
    for label, text in texts:
        root = _plugin(tmp_path, "canon-" + label, PUB_STRICT_ONLY, pre_push=text)
        assert _secret_rows(root) == [], label
