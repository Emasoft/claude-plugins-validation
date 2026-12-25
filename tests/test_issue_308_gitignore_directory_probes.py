"""Issue #308: probe absent directory names as directories for gitignore checks."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

# Add scripts directory to path for imports
scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from cpv_validation_common import ValidationReport  # noqa: E402
from validate_plugin import (  # noqa: E402
    _DIRECTORY_GITIGNORE_PROBES,
    _gitignore_covers_category,
    validate_gitignore,
)

_PYTHON_CACHE_FINDING = ".gitignore missing coverage for: Python cache files (__pycache__ or *.pyc)"


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True, timeout=120)


def _init_repo(repo: Path, monkeypatch: pytest.MonkeyPatch, gitignore: str) -> None:
    # The disposable repo must not inherit machine-wide templates or ignore configuration.
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    _git(repo, "init", "--quiet", "--template=")
    (repo / ".gitignore").write_text(gitignore, encoding="utf-8")


def _coverage(repo: Path, patterns: list[str]) -> bool:
    lines = [line.strip() for line in (repo / ".gitignore").read_text(encoding="utf-8").splitlines()]
    return _gitignore_covers_category(repo, patterns, lines)


@pytest.mark.parametrize("directory", ["__pycache__", ".venv"])
def test_directory_only_rule_covers_absent_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str) -> None:
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, f"{directory}/\n")

    assert not (repo / directory).exists()
    assert _coverage(repo, [directory])


def test_absent_directory_without_matching_rule_is_not_covered(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, "node_modules/\n")

    assert not _coverage(repo, ["__pycache__"])



@pytest.mark.parametrize("directory", sorted(_DIRECTORY_GITIGNORE_PROBES))
def test_every_probed_directory_rule_covers_its_absent_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str
) -> None:
    """A clean clone has none of these directories; a directory-only rule must still count as coverage."""
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, f"{directory}/\n")

    assert not (repo / directory).exists()
    assert _coverage(repo, [directory])


@pytest.mark.parametrize("directory", sorted(_DIRECTORY_GITIGNORE_PROBES))
def test_every_probed_directory_without_a_rule_is_not_covered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, directory: str
) -> None:
    """Control: the directory probe never invents coverage when no rule names the directory."""
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, "unrelated.txt\n")

    assert not _coverage(repo, [directory])


@pytest.mark.parametrize("patterns", [[".env"], ["*.env"]])
def test_directory_only_env_rule_does_not_cover_file_patterns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, patterns: list[str]
) -> None:
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, ".env/\n")

    assert not _coverage(repo, patterns)


def test_directory_only_node_modules_rule_does_not_cover_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, "node_modules/\n")
    (repo / "node_modules").write_text("ordinary file\n", encoding="utf-8")

    assert not _coverage(repo, ["node_modules"])


@pytest.mark.parametrize("gitignore, expected_present", [("__pycache__/\n", False), ("", True)])
def test_nested_python_cache_requires_directory_only_coverage(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    gitignore: str,
    expected_present: bool,
) -> None:
    repo = tmp_path / "plugin"
    repo.mkdir()
    _init_repo(repo, monkeypatch, gitignore)
    cache = repo / "pkg" / "__pycache__"
    cache.mkdir(parents=True)
    (cache / "cached.pyc").write_bytes(b"inert cache fixture\n")
    assert not (repo / "__pycache__").exists()

    report = ValidationReport()
    validate_gitignore(repo, report)
    messages = [result.message for result in report.results]

    assert (_PYTHON_CACHE_FINDING in messages) is expected_present
