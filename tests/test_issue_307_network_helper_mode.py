#!/usr/bin/env python3
"""Issue #307: scripts/cpv_network_resilience.py carries a shebang, so it must be installed executable.

CPV warns "has shebang but is not executable" on any such file, and the helper
was reported at mode 100644 in a downstream repo that took the canon. Both write
paths are pinned here by the file MODE on disk: the scaffold generator
(generate_plugin_repo) and standardize --fix (fix_missing_files).
"""

from __future__ import annotations

import json
import stat
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from generate_plugin_repo import PluginParams, generate_plugin_repo  # noqa: E402
from standardize_plugin import audit_standard_files, fix_missing_files  # noqa: E402

HELPER_REL = "scripts/cpv_network_resilience.py"
_EXEC = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


def _assert_executable_with_shebang(path: Path) -> None:
    assert path.is_file(), path
    assert path.read_text(encoding="utf-8").startswith("#!"), "the helper is expected to carry a shebang"
    mode = path.stat().st_mode
    assert mode & _EXEC == _EXEC, f"{path} mode {oct(mode)} is not executable"


def test_generator_writes_the_helper_executable(tmp_path: Path) -> None:
    target = tmp_path / "demo-plugin"
    params = PluginParams(
        name="demo-plugin",
        description="A demo plugin",
        author="Demo Author",
        author_email="demo@example.com",
        version="0.1.0",
    )
    generate_plugin_repo(target, params)
    _assert_executable_with_shebang(target / HELPER_REL)


def test_standardize_fix_writes_the_helper_executable(tmp_path: Path) -> None:
    (tmp_path / ".claude-plugin").mkdir()
    manifest = {"name": "demo-plugin", "version": "0.1.0", "description": "Demo plugin"}
    (tmp_path / ".claude-plugin" / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "publish.py").write_text("# publish\n", encoding="utf-8")
    missing = [item for item in audit_standard_files(tmp_path) if item.name == HELPER_REL]
    assert missing, "the audit must report the helper MISSING next to publish.py"
    fix_missing_files(tmp_path, missing)
    _assert_executable_with_shebang(tmp_path / HELPER_REL)
