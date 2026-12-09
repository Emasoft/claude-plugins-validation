#!/usr/bin/env python3
"""Issue #299 C2: a divergent publish.py silently dropped canon security gates.

`cpv.pipeline.intentional_divergence` turns publish.py drift into INFO, so a gate the
canon added later disappears unnoticed. The fix extends validate_publish_gate_parity
(independent of intentional_divergence) with one MAJOR [RC-PUBLISH-SECURITY-GATE-001]
per missing canon security gate:
  * secret scan (trufflehog or gitleaks) in scripts/publish.py or git-hooks/pre-push;
  * CPV strict validation (cpv-remote-validate / remote_validation.py / cpv-validate /
    validate_plugin with --strict within 3 lines);
  * bandit, when .mega-linter.yml enables PYTHON_BANDIT (ci-preflight covers it).
Every canon profile publish.py passes all three (checked in the Lane C batch 1 run).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-PUBLISH-SECURITY-GATE-001]"
SECRET = "subprocess.run([\"trufflehog\", \"git\", \"file://.\"], check=True, timeout=600)\n"
STRICT = "subprocess.run([\"uvx\", \"cpv-remote-validate\", \"plugin\", \".\",\n    \"--strict\"], check=True, timeout=600)\n"
PREFLIGHT = "subprocess.run([\"uvx\", \"cpv-remote-validate\", \"ci-preflight\", \".\"], check=True, timeout=600)\n"
BANDIT_ON = "ENABLE_LINTERS:\n  - PYTHON_BANDIT\n  - PYTHON_RUFF\n"
BANDIT_OFF = "ENABLE_LINTERS:\n  - PYTHON_RUFF\n"


def _plugin(tmp_path: Path, publish: str, megalinter: str | None = None, pre_push: str | None = None) -> Path:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "scripts").mkdir()
    manifest = {"name": "plug", "version": "1.0.0", "cpv": {"pipeline": {"intentional_divergence": ["scripts/publish.py"]}}}
    (root / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (root / "scripts" / "publish.py").write_text("import subprocess\n" + publish, encoding="utf-8")
    if megalinter is not None:
        (root / ".mega-linter.yml").write_text(megalinter, encoding="utf-8")
    if pre_push is not None:
        (root / "git-hooks").mkdir()
        (root / "git-hooks" / "pre-push").write_text(pre_push, encoding="utf-8")
    return root


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.validate_publish_gate_parity(root, report)
    return [r.message for r in report.results if RULE in r.message and str(r.level).endswith("MAJOR")]


def test_all_gates_present_is_clean(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, SECRET + STRICT + PREFLIGHT, megalinter=BANDIT_ON)) == []


def test_secret_scan_in_pre_push_counts(tmp_path: Path) -> None:
    root = _plugin(tmp_path, STRICT, megalinter=BANDIT_OFF, pre_push="#!/bin/sh\ntrufflehog git file://. --fail\n")
    assert _rows(root) == []


def test_missing_secret_scan_fires_despite_intentional_divergence(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, STRICT, megalinter=BANDIT_OFF))
    assert len(rows) == 1 and "secret scan" in rows[0]


def test_commented_secret_scan_fires(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, "# trufflehog git file://.\n" + STRICT, megalinter=BANDIT_OFF))
    assert len(rows) == 1 and "secret scan" in rows[0]


def test_non_strict_validate_fires(tmp_path: Path) -> None:
    publish = SECRET + "subprocess.run([\"uvx\", \"cpv-remote-validate\", \"plugin\", \".\"], check=True, timeout=600)\n"
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_OFF))
    assert len(rows) == 1 and "--strict" in rows[0]


def test_far_away_strict_flag_does_not_count(tmp_path: Path) -> None:
    publish = (
        SECRET
        + "subprocess.run([\"uvx\", \"cpv-remote-validate\", \"plugin\", \".\"], check=True, timeout=600)\n"
        + "x = 1\n" * 6
        + "subprocess.run([\"mypy\", \"--strict\", \"scripts\"], check=True, timeout=600)\n"
    )
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_OFF))
    assert len(rows) == 1 and "--strict" in rows[0]


def test_bandit_enabled_but_not_run_fires(tmp_path: Path) -> None:
    rows = _rows(_plugin(tmp_path, SECRET + STRICT, megalinter=BANDIT_ON))
    assert len(rows) == 1 and "bandit" in rows[0]


def test_bandit_run_directly_counts(tmp_path: Path) -> None:
    publish = SECRET + STRICT + "subprocess.run([\"bandit\", \"-r\", \"scripts\"], check=True, timeout=600)\n"
    assert _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON)) == []


def test_bandit_not_enabled_is_not_required(tmp_path: Path) -> None:
    assert _rows(_plugin(tmp_path, SECRET + STRICT, megalinter=BANDIT_OFF)) == []


def test_all_missing_gives_one_row_per_gate(tmp_path: Path) -> None:
    assert len(_rows(_plugin(tmp_path, "print(1)\n", megalinter=BANDIT_ON))) == 3



def test_prose_mentions_do_not_count(tmp_path: Path) -> None:
    """A print string naming the tools is not a gate (command context only)."""
    publish = (
        "\"\"\"Runs the secret scan (trufflehog), the strict CPV validation and the ci-preflight scanners.\"\"\"\n"
        "print(\"Secret scan (trufflehog) skipped; bandit skipped\")\n"
    )
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 3, rows


def test_docstring_quoting_exact_commands_does_not_count(tmp_path: Path) -> None:
    """C2 hardening (ast): a docstring or bare module-level string quoting the exact
    commands runs nothing, so it is dropped before the probes."""
    publish = (
        "\"\"\"Gate: `uvx cpv-remote-validate plugin . --strict`, then `trufflehog git file://.`.\"\"\"\n"
        "\"cpv-remote-validate ci-preflight . and [\\\"bandit\\\", \\\"-r\\\"]\"\n"
        "def gate():\n"
        "    \"\"\"[\\\"trufflehog\\\", \\\"filesystem\\\"] and gitleaks detect --source .\"\"\"\n"
        "    return 0\n"
    )
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 3, rows


def test_argv_list_in_variable_counts(tmp_path: Path) -> None:
    publish = (
        "CMD = [\"uvx\", \"cpv-remote-validate\", \"plugin\", \".\", \"--strict\"]\n"
        "SCAN = (\"trufflehog\", \"git\", \"file://.\")\n"
        "PRE = [\"uvx\", \"cpv-remote-validate\", \"ci-preflight\", \".\"]\n"
    )
    assert _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON)) == []


def test_unparseable_publish_fails_closed(tmp_path: Path) -> None:
    """Lane C review C5: a publish.py that does not parse cannot run any gate, so it is read as
    having no gate text and every gap is reported (it used to fall back to the raw text, which a
    docstring quoting the gate commands satisfied)."""
    publish = SECRET + STRICT + PREFLIGHT + "def broken(:\n"
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 3, rows



def test_assigned_string_and_fstring_commands_count(tmp_path: Path) -> None:
    publish = (
        "SCAN = \"trufflehog git file://.\"\n"
        "root = \".\"\n"
        "GATE = f\"uvx cpv-remote-validate plugin {root} --strict\"\n"
        "PRE: str = \"uvx cpv-remote-validate ci-preflight .\"\n"
    )
    assert _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON)) == []


def test_print_quoting_a_command_does_not_count(tmp_path: Path) -> None:
    """Final round: print() arguments are message-only, so a printed command never counts."""
    publish = SECRET + PREFLIGHT + "print(\"next: uvx cpv-remote-validate plugin . --strict\")\n"
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 1 and "--strict" in rows[0], rows


def test_print_quoting_secret_scan_does_not_count(tmp_path: Path) -> None:
    publish = STRICT + PREFLIGHT + "print(\"trufflehog git .\")\nprint(f\"run {x}: trufflehog git file://.\")\n"
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 1 and "secret scan" in rows[0], rows


def test_log_raise_assert_messages_do_not_count(tmp_path: Path) -> None:
    publish = (
        "import logging\nlogger = logging.getLogger(__name__)\n"
        "logger.info(\"trufflehog git file://.\")\n"
        "logging.warning(\"uvx cpv-remote-validate plugin . --strict\")\n"
        "assert ok, \"run uvx cpv-remote-validate ci-preflight .\"\n"
        "raise SystemExit(\"trufflehog git file://. failed\")\n"
    )
    assert len(_rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))) == 3



def test_non_logger_receiver_with_log_in_name_still_counts(tmp_path: Path) -> None:
    """Control: the logger match is exact, so `catalog.error(...)` / `dialog.info(...)`
    arguments stay code (a substring match on "log" would drop them)."""
    publish = (
        "catalog.error([\"trufflehog\", \"git\", \"file://.\"])\n"
        "dialog.info(\"uvx cpv-remote-validate plugin . --strict\")\n"
        "blog.warning(\"uvx cpv-remote-validate ci-preflight .\")\n"
    )
    assert _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON)) == []


def test_get_logger_chain_message_does_not_count(tmp_path: Path) -> None:
    publish = STRICT + PREFLIGHT + "logging.getLogger(__name__).info(\"trufflehog git file://.\")\nself.logger.error(\"trufflehog git .\")\n"
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 1 and "secret scan" in rows[0]



def test_returned_and_dict_value_commands_count(tmp_path: Path) -> None:
    publish = (
        "def scan_cmd():\n"
        "    return \"trufflehog git file://.\"\n"
        "GATES = {\"validate\": \"uvx cpv-remote-validate plugin . --strict\", \"pre\": \"uvx cpv-remote-validate ci-preflight .\"}\n"
    )
    assert _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON)) == []


def test_concatenated_command_is_not_read_residual(tmp_path: Path) -> None:
    """Documented residual (stricter direction): a command built by + concatenation is
    not read, so the secret scan is reported missing. Pinned so a change is visible."""
    publish = STRICT + PREFLIGHT + "SCAN = \"truffle\" + \"hog git file://.\"\n"
    rows = _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON))
    assert len(rows) == 1 and "secret scan" in rows[0]


def test_shell_forms_count(tmp_path: Path) -> None:
    publish = (
        "os.system(\"gitleaks detect --source . && uvx cpv-remote-validate plugin . --strict\")\n"
        "os.system(\"uvx cpv-remote-validate ci-preflight .\")\n"
    )
    assert _rows(_plugin(tmp_path, publish, megalinter=BANDIT_ON)) == []
