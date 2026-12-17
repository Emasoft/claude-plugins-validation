"""Card DHS29QYD: the standardize audit says when a plugin's publisher is behind the canon.

A plugin carries a rendered COPY of the publishing pipeline. Without this audit item the
agents had no signal that a later canon change (for example the staged push, issue 363)
never reached that copy. Each test can fail: the stale, unknown and current cases must
come out differently, and the audit must never write.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest

_SCRIPTS = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import standardize_plugin as sp  # noqa: E402

CURRENT = "5.38.7"


@pytest.fixture(autouse=True)
def _pin_current_canon(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sp, "_resolved_cpv_ref", lambda: f"v{CURRENT}")


def _plugin(tmp_path: Path, publish_text: str | None, name: str = "some-plugin") -> Path:
    (tmp_path / ".claude-plugin").mkdir()
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": name}), encoding="utf-8")
    if publish_text is not None:
        (tmp_path / "scripts").mkdir()
        (tmp_path / "scripts" / "publish.py").write_text(publish_text, encoding="utf-8")
    return tmp_path


def test_stale_canon_warns_and_names_the_backup_making_fix(tmp_path: Path) -> None:
    root = _plugin(tmp_path, 'CANON_VERSION = "5.30.0"\n')
    (item,) = sp.audit_publisher_canon(root)
    assert item.status == "WARN"
    assert "5.30.0" in item.message and CURRENT in item.message
    assert "--force-templates" in item.message and ".bak" in item.message


def test_publisher_without_canon_constant_warns(tmp_path: Path) -> None:
    (item,) = sp.audit_publisher_canon(_plugin(tmp_path, "print('old publisher')\n"))
    assert item.status == "WARN" and "no CANON_VERSION" in item.message


def test_unpinned_canon_warns_as_unknown(tmp_path: Path) -> None:
    (item,) = sp.audit_publisher_canon(_plugin(tmp_path, 'CANON_VERSION = "0.0.0-unpinned"\n'))
    assert item.status == "WARN" and "UNKNOWN" in item.message


def _current_canon_text() -> str:
    """The real rendered canon publisher, labelled as the current canon."""
    canon = sp._canonical_publish_py()
    assert canon is not None, "the canon must render for this test to mean anything"
    labelled = re.sub(
        r'^CANON_VERSION\s*=\s*"[^"\n]*"', f'CANON_VERSION = "{CURRENT}"', canon, count=1, flags=re.MULTILINE
    )
    assert f'CANON_VERSION = "{CURRENT}"' in labelled
    return labelled


def test_current_canon_passes(tmp_path: Path) -> None:
    (item,) = sp.audit_publisher_canon(_plugin(tmp_path, _current_canon_text()))
    assert item.status == "PASS" and "newer" not in item.message


def test_current_label_on_a_partially_migrated_publisher_warns(tmp_path: Path) -> None:
    """A plain --fix stamps the current version into an old file. The label alone must not pass."""
    text = _current_canon_text()
    assert "def _stage_release_and_wait_for_checks(" in text
    stale = text.replace("def _stage_release_and_wait_for_checks(", "def _renamed_away(")
    (item,) = sp.audit_publisher_canon(_plugin(tmp_path, stale))
    assert item.status == "WARN"
    assert "_stage_release_and_wait_for_checks" in item.message and "partial migration" in item.message


def test_unresolvable_cpv_version_is_unverified_not_a_pass(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sp, "_resolved_cpv_ref", lambda: "master")
    (item,) = sp.audit_publisher_canon(_plugin(tmp_path, f'CANON_VERSION = "{CURRENT}"\n'))
    assert item.status == "WARN" and "UNVERIFIED" in item.message


def test_newer_publisher_passes_and_never_tells_anyone_to_regenerate(tmp_path: Path) -> None:
    (item,) = sp.audit_publisher_canon(_plugin(tmp_path, 'CANON_VERSION = "5.99.0"\n'))
    assert item.status == "PASS"
    assert "newer than this CPV" in item.message and "--force-templates" not in item.message


def test_cpv_own_tree_and_plugins_without_publisher_are_skipped(tmp_path: Path) -> None:
    own = tmp_path / "own"
    own.mkdir()
    assert sp.audit_publisher_canon(_plugin(own, 'CANON_VERSION = "1.0.0"\n', name="claude-plugins-validation")) == []
    bare = tmp_path / "bare"
    bare.mkdir()
    assert sp.audit_publisher_canon(_plugin(bare, None)) == []


def test_audit_never_writes(tmp_path: Path) -> None:
    root = _plugin(tmp_path, 'CANON_VERSION = "5.30.0"\n')
    publish = root / "scripts" / "publish.py"
    before = publish.read_bytes()
    sp.audit_publisher_canon(root)
    assert publish.read_bytes() == before
    assert not (root / "scripts" / "publish.py.bak").exists()


def test_run_audit_includes_the_publisher_category(tmp_path: Path) -> None:
    root = _plugin(tmp_path, 'CANON_VERSION = "5.30.0"\n')
    categories = {item.category for item in sp.run_audit(root)}
    assert "publisher" in categories


def test_fixer_agent_and_standardize_skill_tell_agents_to_act_on_the_row() -> None:
    """The audit row is only useful if the agents that read the audit are told what to do with it."""
    root = Path(__file__).resolve().parent.parent
    for rel in ("agents/cpv-plugin-fixer-agent.md", "skills/cpv-standardize-plugin/SKILL.md"):
        text = (root / rel).read_text(encoding="utf-8")
        assert "Publisher canon" in text, rel
        assert "--force-templates" in text, rel
