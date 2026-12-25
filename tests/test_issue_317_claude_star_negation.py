#!/usr/bin/env python3
"""Issue #317: `.claude/*` plus a negation was reported as missing coverage of the .claude cache dir.

`git check-ignore .claude` exits 1 for `.claude/*` (the rule ignores the CONTENTS,
not the directory entry), so the category probe missed a gitignore that covers every
cache file. The fix also probes real cache children (`.claude/settings.local.json` and
`.claude/worktrees/`, each must be ignored; Lane C review C6 replaced the probe-only name
`.claude/__cpv_probe__`). Controls: no rule, and a rule that ignores only some children, still fire.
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
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=120)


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


# Lane C review C6: the child probe was the probe-only name `.claude/__cpv_probe__`, so a rule
# matching only that name (or `.claude/_*`) cleared the category while the real cache file
# `.claude/settings.local.json` stayed un-ignored. The child probes are now real Claude Code
# cache paths, and BOTH must be ignored (settings.local.json and the worktrees/ directory).
@pytest.mark.parametrize("rule", [".claude/__cpv_probe__\n", ".claude/_*\n", ".claude/__*\n", ".claude/settings.local.json\n"])
def test_rule_not_covering_the_real_cache_files_still_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rule: str
) -> None:
    repo = _repo(tmp_path, monkeypatch, rule)
    assert FINDING in _messages(repo)


def test_bare_claude_dir_rule_is_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, monkeypatch, ".claude/\n")
    assert FINDING not in _messages(repo)


def test_both_real_cache_children_listed_is_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = _repo(tmp_path, monkeypatch, ".claude/settings.local.json\n.claude/worktrees/\n")
    assert FINDING not in _messages(repo)
