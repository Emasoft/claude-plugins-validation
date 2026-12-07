"""Tests for the canon `.ubsignore` (UBS 5.5.26 ignore file, TRDD-Z8LSK2MB).

The generator emits it for every profile; `standardize` creates it only when
missing and never rewrites an existing one (a plugin's own list may be stricter);
the canonical-pipeline spec doc and skill both name it.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from cpv_pipeline_profile import PROFILE_STANDARD, PROFILE_SUBMODULE_BUILD  # noqa: E402
from generate_plugin_repo import PluginParams, generate_all_files  # noqa: E402
from standardize_plugin import (  # noqa: E402
    _FORCE_TEMPLATE_FILES,
    audit_standard_files,
    fix_missing_files,
)

CANON_UBSIGNORE = (
    "# CPV canon: folders that never ship and that UBS does not already skip.\n"
    "# Shipped code, .github and .claude stay scanned. A false positive in shipped\n"
    "# code is fixed in the code, or marked on its line with a scoped ubs:ignore.\n"
    "/*_dev\n"
    "/.trashcan\n"
    "/.janitor\n"
    "/reports\n"
)

SPEC_DOC = REPO_ROOT / "skills" / "cpv-canonical-pipeline" / "references" / "detailed-standard.md"
SKILL_DOC = REPO_ROOT / "skills" / "cpv-canonical-pipeline" / "SKILL.md"


def _params(**kw: object) -> PluginParams:
    base: dict = {
        "name": "demo-plugin",
        "description": "A demo plugin",
        "author": "Emasoft",
        "author_email": "demo@example.com",
        "github_owner": "Emasoft",
    }
    base.update(kw)
    return PluginParams(**base)  # type: ignore[arg-type]


def _make_plugin(tmp_path: Path) -> Path:
    root = tmp_path / "plug"
    cp = root / ".claude-plugin"
    cp.mkdir(parents=True)
    (cp / "plugin.json").write_text(
        json.dumps({"name": "plug", "version": "0.1.0", "description": "t", "author": "X"}, indent=2),
        encoding="utf-8",
    )
    return root


@pytest.mark.parametrize("profile", [PROFILE_STANDARD, PROFILE_SUBMODULE_BUILD])
def test_generator_emits_canon_ubsignore_for_both_profiles(profile: str) -> None:
    files = {rel: content for rel, content, _x in generate_all_files(_params(), profile=profile)}
    assert files[".ubsignore"] == CANON_UBSIGNORE


@pytest.mark.parametrize("language", ["python", "rust"])
def test_generator_emits_canon_ubsignore_for_every_language(language: str) -> None:
    files = {rel: content for rel, content, _x in generate_all_files(_params(language=language))}
    assert files[".ubsignore"] == CANON_UBSIGNORE


def test_ubsignore_never_lists_shipped_folders() -> None:
    files = {rel: content for rel, content, _x in generate_all_files(_params())}
    entries = [ln for ln in files[".ubsignore"].splitlines() if ln and not ln.startswith("#")]
    assert entries == ["/*_dev", "/.trashcan", "/.janitor", "/reports"]
    # Why: UBS matches a bare name at any depth; only a leading "/" anchors to the project root.
    assert all(entry.startswith("/") for entry in entries)
    for shipped in (".github", ".claude", "scripts", "skills", "agents", "commands", "hooks"):
        assert shipped not in {entry.lstrip("/") for entry in entries}


def test_standardize_creates_missing_ubsignore(tmp_path: Path) -> None:
    root = _make_plugin(tmp_path)
    results = audit_standard_files(root)
    assert any(i.name == ".ubsignore" and i.status == "MISSING" for i in results)
    fix_missing_files(root, results, dry_run=False)
    assert (root / ".ubsignore").read_text(encoding="utf-8") == CANON_UBSIGNORE


def test_standardize_dry_run_does_not_create_ubsignore(tmp_path: Path) -> None:
    root = _make_plugin(tmp_path)
    fix_missing_files(root, audit_standard_files(root), dry_run=True)
    assert not (root / ".ubsignore").exists()


def test_ubsignore_is_not_force_templated() -> None:
    assert ".ubsignore" not in _FORCE_TEMPLATE_FILES


@pytest.mark.parametrize("force_templates", [False, True])
def test_standardize_leaves_existing_different_ubsignore_byte_identical(tmp_path: Path, force_templates: bool) -> None:
    root = _make_plugin(tmp_path)
    custom = b"# plugin-own stricter list\r\n*_dev\r\nreports\r\nfixtures\r\n"
    (root / ".ubsignore").write_bytes(custom)
    results = audit_standard_files(root)
    assert any(i.name == ".ubsignore" and i.status == "PASS" for i in results)
    fix_missing_files(root, results, dry_run=False, force_templates=force_templates)
    assert (root / ".ubsignore").read_bytes() == custom
    assert not (root / ".ubsignore.bak").exists()


def test_spec_doc_and_skill_both_mention_ubsignore() -> None:
    assert ".ubsignore" in SPEC_DOC.read_text(encoding="utf-8")
    assert ".ubsignore" in SKILL_DOC.read_text(encoding="utf-8")
