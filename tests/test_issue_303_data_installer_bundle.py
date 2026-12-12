#!/usr/bin/env python3
"""Issue #303: RC-DATA-INSTALLER-001 fired on a plugin whose package.json declares no runtime deps.

A plugin that inlines its runtime code in a committed bundle keeps every package
under devDependencies; it has nothing to install, so the WARNING is a false
positive. The fix reads package.json: no finding only when the file parses to an
object whose dependencies / optionalDependencies / peerDependencies are all
absent or empty. Every other shape keeps the WARNING (controls below).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import validate_plugin as vp  # noqa: E402
from cpv_validation_common import ValidationReport  # noqa: E402

RULE = "[RC-DATA-INSTALLER-001]"


def _plugin(tmp_path: Path, package_json: object | None, lock: bool = True) -> Path:
    root = tmp_path / "plug"
    root.mkdir()
    (root / ".gitignore").write_text("node_modules/\n", encoding="utf-8")
    if package_json is not None:
        text = package_json if isinstance(package_json, str) else json.dumps(package_json)
        (root / "package.json").write_text(text, encoding="utf-8")
    if lock:
        (root / "package-lock.json").write_text("{}", encoding="utf-8")
    return root


def _rows(root: Path) -> list[str]:
    report = ValidationReport()
    vp.validate_gitignore(root, report)
    return [r.message for r in report.results if RULE in r.message]


def test_bundle_plugin_with_dev_only_deps_is_clean(tmp_path: Path) -> None:
    root = _plugin(tmp_path, {"name": "x", "dependencies": {}, "devDependencies": {"esbuild": "0.27.2"}})
    assert _rows(root) == []


def test_no_dependencies_key_is_clean(tmp_path: Path) -> None:
    root = _plugin(tmp_path, {"name": "x", "devDependencies": {"esbuild": "0.27.2"}})
    assert _rows(root) == []


def test_runtime_deps_without_installer_still_fire_with_hint(tmp_path: Path) -> None:
    root = _plugin(tmp_path, {"name": "x", "dependencies": {"better-sqlite3": "12.0.0"}})
    rows = _rows(root)
    assert len(rows) == 1
    assert "devDependencies" in rows[0]


def test_optional_or_peer_deps_still_fire(tmp_path: Path) -> None:
    for key in ("optionalDependencies", "peerDependencies"):
        sub = tmp_path / key
        sub.mkdir()
        root = _plugin(sub, {"name": "x", key: {"fsevents": "2.0.0"}})
        assert len(_rows(root)) == 1, key


def test_lockfile_without_package_json_still_fires(tmp_path: Path) -> None:
    root = _plugin(tmp_path, None, lock=True)
    assert len(_rows(root)) == 1


def test_unparseable_package_json_still_fires(tmp_path: Path) -> None:
    root = _plugin(tmp_path, "{ not json", lock=False)
    assert len(_rows(root)) == 1


def test_non_object_dependencies_still_fire(tmp_path: Path) -> None:
    root = _plugin(tmp_path, {"name": "x", "dependencies": "better-sqlite3"}, lock=False)
    assert len(_rows(root)) == 1


def test_non_object_package_json_still_fires(tmp_path: Path) -> None:
    root = _plugin(tmp_path, "[]", lock=False)
    assert len(_rows(root)) == 1
