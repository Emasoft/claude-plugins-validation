"""standardize_plugin: a malformed plugin.json is reported, and `--validate` is time-bounded (TRDD-Z8LSK2MB, UBS findings).

`_read_plugin_json` used to let json.JSONDecodeError escape as a bare traceback from the fix
path, and `--validate` ran validate_plugin.py with no timeout, so a hung validator hung the CLI.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import standardize_plugin as sp  # noqa: E402


def _plugin(tmp_path: Path, manifest_text: str | None) -> Path:
    root = tmp_path / "plug"
    (root / ".claude-plugin").mkdir(parents=True)
    if manifest_text is not None:
        (root / ".claude-plugin" / "plugin.json").write_text(manifest_text, encoding="utf-8")
    return root


def test_read_plugin_json_returns_the_manifest(tmp_path: Path) -> None:
    root = _plugin(tmp_path, '{"name": "plug", "version": "1.0.0"}')
    assert sp._read_plugin_json(root) == {"name": "plug", "version": "1.0.0"}


def test_read_plugin_json_missing_still_gives_empty_dict(tmp_path: Path) -> None:
    assert sp._read_plugin_json(_plugin(tmp_path, None)) == {}


# Malformed shapes: broken JSON, empty file, a list, and a bare null (none is an object).
@pytest.mark.parametrize("bad", ["{not json", "", "[1, 2]", "null"])
def test_read_plugin_json_malformed_raises_a_named_value_error(tmp_path: Path, bad: str) -> None:
    root = _plugin(tmp_path, bad)
    with pytest.raises(ValueError, match="plugin.json"):
        sp._read_plugin_json(root)


def test_fix_missing_files_reports_a_malformed_manifest_instead_of_crashing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _plugin(tmp_path, "{not json")
    results = sp.audit_standard_files(root)
    assert sp.fix_missing_files(root, results) == []
    assert "Cannot fix" in capsys.readouterr().out


def test_skills_menu_catalog_is_not_written_from_a_malformed_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _plugin(tmp_path, "{not json")
    skill = root / "skills" / "some-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: some-skill\ndescription: d\n---\n# some-skill\n", encoding="utf-8")
    rel, n_skills = sp._ensure_skills_menu_catalog(root, False)
    assert rel is None and n_skills == 0
    assert not (root / "skills" / "cpv-the-skills-menu" / "SKILL.md").exists()
    assert "WARNING" in capsys.readouterr().err


def test_validate_flag_times_out_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _plugin(tmp_path, '{"name": "plug", "version": "1.0.0", "description": "d", "author": "A"}')
    seen: dict[str, object] = {}

    def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen["timeout"] = kwargs.get("timeout")
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))  # type: ignore[arg-type]

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(sys, "argv", ["standardize_plugin.py", str(root), "--validate"])
    assert sp.main() == 1
    assert isinstance(seen["timeout"], int) and seen["timeout"] > 0
    assert "timed out" in capsys.readouterr().err
