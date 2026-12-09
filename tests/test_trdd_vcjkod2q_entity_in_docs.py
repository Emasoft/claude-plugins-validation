"""TRDD-VCJKOD2Q: INVISIBLE_TEXT HTML-entity spellings in doc-only Markdown prose stay visible."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import cpv_skillaudit_native as native  # noqa: E402
from cpv_validation_common import EXIT_CRITICAL, EXIT_MAJOR, EXIT_MINOR, EXIT_NIT

RULE = "INVISIBLE_TEXT"
BS = "\\"  # one backslash: the backslash-u spelling is TRDD-FMTALCP3 territory, not touched here
DEC = "&#8203;"
HEX = "&#x200B;"


def _dispatch(file_path: str, lines: list[str], match: str) -> str:
    idx = next(i for i, ln in enumerate(lines) if match in ln)
    return native._context_classifier_dispatch(file_path, lines, idx, match, RULE)


def _finding(file_path: str, lines: list[str]) -> dict:
    found = [f for f in native.scan_content("\n".join(lines), file_path) if f["ruleId"] == RULE]
    assert len(found) == 1
    return found[0]


def test_readme_prose_decimal_entity_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: README prose with &#8203; gets the SKILL.md verdict, not suppress."""
    lines = [f"Hello{DEC}world"]
    assert _dispatch("README.md", lines, DEC) == "demote"
    f = _finding("README.md", lines)
    assert f["suppressed"] is False
    assert f["demoted"] is True
    assert f["severity"] == _finding("SKILL.md", lines)["severity"]


def test_docs_prose_hex_entity_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: docs/guide.md prose with &#x200B; is not suppressed."""
    lines = [f"Hello{HEX}world"]
    assert _dispatch("docs/guide.md", lines, HEX) == "demote"
    f = _finding("docs/guide.md", lines)
    assert f["suppressed"] is False
    assert f["demoted"] is True


def test_readme_inline_code_entity_keeps_suppress() -> None:
    """TRDD-VCJKOD2Q: an entity inside an inline code span in README keeps today's suppress. Pinned current behaviour, to be converted by TRDD-P8ZK615R, not a requirement."""
    lines = [f"Use `{DEC}` here"]
    assert _dispatch("README.md", lines, DEC) == "suppress"
    f = _finding("README.md", lines)
    assert f["suppressed"] is True


def test_readme_text_fence_entity_keeps_suppress() -> None:
    """TRDD-VCJKOD2Q: an entity inside a text fence in README keeps today's suppress. Pinned current behaviour, to be converted by TRDD-P8ZK615R, not a requirement."""
    lines = ["```text", f"a{DEC}b", "```"]
    assert _dispatch("README.md", lines, DEC) == "suppress"
    assert _finding("README.md", lines)["suppressed"] is True


@pytest.mark.parametrize("lang", ["html", "xml", "svg"])
def test_readme_markup_fence_entity_not_suppressed(lang: str) -> None:
    """TRDD-VCJKOD2Q: an entity inside an html/xml/svg fence in README is not suppressed."""
    lines = [f"```{lang}", f"a{DEC}b", "```"]
    assert _dispatch("README.md", lines, DEC) == "demote"
    f = _finding("README.md", lines)
    assert f["suppressed"] is False
    assert f["demoted"] is True


def test_readme_backslash_u_spelling_unchanged() -> None:
    """TRDD-VCJKOD2Q: the backslash-u spelling in README prose keeps today's suppress. Pinned current behaviour, to be converted by TRDD-P8ZK615R, not a requirement."""
    spelled = BS + "u200b"
    lines = [f"Hello{spelled}world"]
    assert _dispatch("README.md", lines, spelled) == "suppress"
    assert _finding("README.md", lines)["suppressed"] is True


def test_skill_md_entity_unchanged_demote() -> None:
    """TRDD-VCJKOD2Q: the same entity line in SKILL.md stays demote."""
    lines = [f"Hello{DEC}world"]
    assert _dispatch("SKILL.md", lines, DEC) == "demote"
    assert _finding("SKILL.md", lines)["demoted"] is True


def test_readme_mixed_inline_code_and_prose_entity_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: a line with the entity in a code span AND in prose stays visible."""
    lines = [f"`{DEC}` and a{DEC}b"]
    assert _dispatch("README.md", lines, DEC) == "demote"
    assert _finding("README.md", lines)["suppressed"] is False


def test_readme_tilde_fences_follow_fence_language() -> None:
    """TRDD-VCJKOD2Q: tilde fences behave like backtick fences (text suppressed, html demoted)."""
    assert _dispatch("README.md", ["~~~text", f"a{DEC}b", "~~~"], DEC) == "suppress"
    assert _dispatch("README.md", ["~~~html", f"a{DEC}b", "~~~"], DEC) == "demote"


def test_readme_html_comment_entity_demoted() -> None:
    """TRDD-VCJKOD2Q: an entity inside an HTML comment in README is demoted, not suppressed."""
    lines = [f"<!-- a{DEC}b -->"]
    assert _dispatch("README.md", lines, DEC) == "demote"


def test_readme_mixed_case_entity_spellings_not_suppressed() -> None:
    """TRDD-VCJKOD2Q: upper-case entity in a code span plus lower-case in prose stays visible."""
    lines = ["`&#x200B;` and a&#x200b;b"]
    assert _dispatch("README.md", lines, "&#x200B;") == "demote"
    assert _finding("README.md", lines)["suppressed"] is False


# Pinned decision (main-agent 2026-11-29, TRDD-VCJKOD2Q): every shape below reports the entity as the
# demoted NIT, genuine top-level indented code blocks included. That is the decision, not CommonMark
# behaviour, and TRDD-P8ZK615R is to change it. On the merge-base every shape was suppressed.
_INDENTED_SHAPES = [
    pytest.param("README.md", ["Text:", "", f"    a{DEC}b"], id="top-level-after-paragraph"),
    pytest.param("README.md", ["# Title", "", f"    a{DEC}b"], id="after-heading"),
    pytest.param("README.md", ["Text:", "", f"\ta{DEC}b"], id="tab-indented"),
    pytest.param("README.md", ["Text:", f"    a{DEC}b"], id="lazy-paragraph-continuation"),
    pytest.param("README.md", ["- item", "", "  second para", "", f"    a{DEC}b"], id="list-2-space-paragraph"),
    pytest.param("README.md", ["1. item", "", "   second para", "", f"    a{DEC}b"], id="ordered-3-space-paragraph"),
    pytest.param("README.md", ["- item", "lazy continuation", "", f"    a{DEC}b"], id="list-lazy-continuation"),
    pytest.param("README.md", ["[^1]: note", "", f"    a{DEC}b"], id="footnote-continuation"),
    pytest.param("README.md", ["<pre>", "", f"    a{DEC}b", "</pre>"], id="pre-block"),
    pytest.param("README.md", ["<textarea>", "", f"    a{DEC}b", "</textarea>"], id="textarea-block"),
    pytest.param("README.md", ["<!--", "", f"    a{DEC}b", "-->"], id="html-comment"),
    pytest.param("docs/guide.md", ["Text:", "", f"    a{DEC}b"], id="docs-top-level"),
]


@pytest.mark.parametrize(("file_path", "lines"), _INDENTED_SHAPES)
def test_indented_entity_reported_by_decision(file_path: str, lines: list[str]) -> None:
    """TRDD-VCJKOD2Q: an entity on an indented line outside a fence is demoted, never suppressed (pinned decision, to be changed by TRDD-P8ZK615R, not CommonMark behaviour)."""
    assert _dispatch(file_path, lines, DEC) == "demote"
    assert _finding(file_path, lines)["suppressed"] is False


_PLUGIN_JSON = '{{"name": "{name}", "version": "1.0.0", "description": "VCJKOD2Q entity-in-docs strict-gate control."}}'

_SKILL_MD = """\
---
name: x
description: A test skill that does a thing. Use when you need to test the thing in a controlled environment for plugin validation purposes.
---
# X skill

## Steps

1. Do the first thing.
2. Do the second thing.
3. Done.
"""


def _build_plugin(tmp_path: Path, name: str, readme_line: str) -> Path:
    root = tmp_path / name
    (root / ".claude-plugin").mkdir(parents=True)
    (root / "skills" / "x").mkdir(parents=True)
    (root / ".claude-plugin" / "plugin.json").write_text(_PLUGIN_JSON.format(name=name), encoding="utf-8")
    (root / "skills" / "x" / "SKILL.md").write_text(_SKILL_MD, encoding="utf-8")
    (root / "LICENSE").write_text("MIT License\n\nCopyright (c) 2026\n", encoding="utf-8")
    (root / "README.md").write_text(f"# {name}\n\n{readme_line}\n", encoding="utf-8")
    (root / ".gitignore").write_text("__pycache__/\n*.pyc\n.venv/\n", encoding="utf-8")
    return root


def _run_strict_gate(monkeypatch, capsys, plugin_root: Path) -> tuple[int, dict]:
    """Drive the real ``validate_plugin.main()`` with ``--strict --json``."""
    import validate_plugin as vp

    monkeypatch.setenv("CPV_SCAN_CACHE", "0")
    monkeypatch.setenv("CLAUDE_PRIVATE_USERNAMES", "victim")
    monkeypatch.setenv("CPV_ORCHESTRATOR_PARALLEL", "0")
    monkeypatch.setattr(sys, "argv", ["validate_plugin.py", str(plugin_root), "--strict", "--json"])
    code = vp.main()
    return code, json.loads(capsys.readouterr().out)


_SKILLAUDIT_RULE_RE = re.compile(r"\[skillaudit:\S+ ([A-Za-z0-9_]+)\]")


def _invisible_rows(data: dict) -> list[dict]:
    """Blocking-level rows whose skillaudit rule id is exactly INVISIBLE_TEXT (not rows that only mention it)."""
    rows = []
    for r in data["results"]:
        m = _SKILLAUDIT_RULE_RE.search(r["message"])
        if m and m.group(1) == "INVISIBLE_TEXT" and r["level"] in ("CRITICAL", "MAJOR", "MINOR", "NIT"):
            rows.append(r)
    return rows


def _add_ci_canon_files(root: Path) -> None:
    """Give an e2e fixture the pre-push hook and CI workflow the plugin gate asks for, so the control can pass --strict."""
    hook = root / ".githooks" / "pre-push"
    hook.parent.mkdir(parents=True)
    hook.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    hook.chmod(0o755)
    workflow = root / ".github" / "workflows" / "ci.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(
        "name: ci\non: [push]\npermissions: {}\njobs:\n  noop:\n    runs-on: ubuntu-latest\n    timeout-minutes: 5\n    steps:\n      - run: echo ok\n",
        encoding="utf-8",
    )


_STRICT_EXIT = {"CRITICAL": EXIT_CRITICAL, "MAJOR": EXIT_MAJOR, "MINOR": EXIT_MINOR, "NIT": EXIT_NIT}


@pytest.mark.parametrize("bad_line", ["Use {} here", "Hello{}world"], ids=["spaced", "glued"])
def test_readme_prose_entity_blocks_strict_gate_and_inline_code_does_not(
    bad_line, tmp_path, monkeypatch, capsys
) -> None:
    """TRDD-VCJKOD2Q end to end: the inline-code control passes --strict; the same plugin with the entity in README prose fails it with the exit code of its INVISIBLE_TEXT rows, which are its only blocking rows and sit on the README entity line."""
    blocking_levels = ("CRITICAL", "MAJOR", "MINOR", "NIT")
    # Ordering only: the control runs before the bad plugin, so the bad run cannot leave state that empties the control's result; earlier tests in this process still run before both.
    good = _build_plugin(tmp_path, "vcjk-gate-ctl", f"Use `{DEC}` here")
    _add_ci_canon_files(good)
    ctl_code, ctl = _run_strict_gate(monkeypatch, capsys, good)
    assert _invisible_rows(ctl) == [], _invisible_rows(ctl)
    # The fixture must pass --strict on its own, or the bad plugin's verdict says nothing about the entity.
    assert ctl_code == 0, (ctl_code, [r for r in ctl["results"] if r["level"] in blocking_levels])
    # The two plugins differ only in their name and in the README line around the entity.
    bad = _build_plugin(tmp_path, "vcjk-gate-bad", bad_line.format(DEC))
    _add_ci_canon_files(bad)
    entity_line = next(
        i for i, text in enumerate((bad / "README.md").read_text(encoding="utf-8").splitlines(), 1) if DEC in text
    )
    code, data = _run_strict_gate(monkeypatch, capsys, bad)
    rows = _invisible_rows(data)
    assert rows, f"INVISIBLE_TEXT never reached the plugin gate; counts={data['counts']}"
    # Every INVISIBLE_TEXT row is the README entity line.
    assert all(Path(r["file"]).name == "README.md" and r["line"] == entity_line for r in rows), rows
    # No other rule may explain the verdict: the blocking rows are exactly the INVISIBLE_TEXT rows.
    assert [r for r in data["results"] if r["level"] in blocking_levels] == rows, data["results"]
    # The exit code is the one --strict gives for the most severe of those rows.
    highest = next(level for level in blocking_levels if any(r["level"] == level for r in rows))
    assert code == _STRICT_EXIT[highest], (code, highest)


def test_invisible_text_remediation_names_the_text_fence_fix() -> None:
    """TRDD-VCJKOD2Q box 4: the INVISIBLE_TEXT remediation the scanner loads names the fix for a code example, a fenced block tagged text."""
    rule = next(r for r in native._get_rules() if r["id"] == RULE)
    remediation = rule["remediation"]
    assert "fenced code block tagged text" in remediation, remediation
    assert "```text" in remediation, remediation
