#!/usr/bin/env python3
"""Issue #318 item 4: a fresh scaffold never leaves an empty component folder.

Why: the generator mkdir-ed agents/ and commands/ (optional components) so every
scaffold carried two empty folders (git does not track empty dirs, so they also
vanished on clone). A component dir now exists only when a generated file lands
in it.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

scripts_dir = Path(__file__).parent.parent / "scripts"
if str(scripts_dir) not in sys.path:
    sys.path.insert(0, str(scripts_dir))

from generate_plugin_repo import (  # noqa: E402
    COMPONENT_DIRS,
    PROFILE_STANDARD,
    PROFILE_SUBMODULE_BUILD,
    PluginParams,
    generate_plugin_repo,
)


def _params() -> PluginParams:
    return PluginParams(
        name="sample-mod",
        description="A sample plugin",
        author="Jane Doe",
        author_email="jane@example.com",
        github_owner="janedoe",
        marketplace="my-market",
    )


def _empty_optional_component_dirs(root: Path) -> list[str]:
    """agents/, commands/ and skills/ (the dirs issue #318 names) that exist but hold nothing."""
    return [
        name for name in ("agents", "commands", "skills") if (root / name).is_dir() and not any((root / name).iterdir())
    ]


@pytest.mark.parametrize("profile", [PROFILE_STANDARD, PROFILE_SUBMODULE_BUILD])
def test_scaffold_has_no_empty_optional_component_dir(tmp_path: Path, profile: str) -> None:
    target = tmp_path / "plugin"
    target.mkdir()
    generate_plugin_repo(target, _params(), profile=profile)
    assert _empty_optional_component_dirs(target) == []


@pytest.mark.parametrize("profile", [PROFILE_STANDARD, PROFILE_SUBMODULE_BUILD])
def test_optional_component_dirs_absent_without_files(tmp_path: Path, profile: str) -> None:
    target = tmp_path / "plugin"
    target.mkdir()
    generate_plugin_repo(target, _params(), profile=profile)
    assert not (target / "agents").exists()
    assert not (target / "commands").exists()
    # skills/ exists only because a generated file (cpv-the-skills-menu) lands in it.
    assert any((target / "skills").rglob("*.md"))


def test_component_dirs_list_excludes_optional_components() -> None:
    for name in ("agents", "commands", "skills"):
        assert name not in COMPONENT_DIRS
