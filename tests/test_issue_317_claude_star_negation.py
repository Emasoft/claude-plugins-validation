#!/usr/bin/env python3
"""Issue #317: `.claude/*` plus a negation was reported as missing coverage of the .claude cache dir.

`git check-ignore .claude` exits 1 for `.claude/*` (the rule ignores the CONTENTS,
not the directory entry), so the category probe missed a gitignore that covers every
cache file. The fix also probes a child path (`.claude/__cpv_probe__`) for the .claude
category. Controls: no rule, and a rule that ignores only some children, still fire.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_plugin import validate_gitignore  # noqa: E402

FINDING = ".gitignore missing coverage for: Claude Code cache directory (.claude/)"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=15)


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gitignore: str) -> Path:
    repo = tmp_path / "plugin"
    (repo / ".claude" / "x").mkdir(parents=True)
    (repo / ".claude" / "settings.local.json").write_text("{}", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _git(repo, "init", "--quiet", "--template=")
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
    return repo


def _messages(repo: Path) -> list[str]:
    report = ValidationReport()
    validate_gitignore(repo, report)
    return [r.message for r in report.results]


def test_claude_star_with_negation_is_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, monkeypatch, ".claude/*\n!.claude/x/\n")
    assert FINDING not in _messages(repo)


def test_claude_double_star_is_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, monkeypatch, ".claude/**\n")
    assert FINDING not in _messages(repo)


def test_no_claude_rule_still_fires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, monkeypatch, "node_modules/\n")
    assert FINDING in _messages(repo)


def test_partial_child_rule_still_fires(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, monkeypatch, ".claude/*.json\n")
    assert FINDING in _messages(repo)
